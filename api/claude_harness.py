"""Claude Agent SDK harness for claude-webui (Phase 1).

Replaces the Hermes agent seam (``_run_agent_streaming``) with a
``claude-agent-sdk`` ``ClaudeSDKClient`` turn-runner — Claude becomes the
harness. SDK messages are mapped onto hermes-webui's *existing* SSE event
vocabulary (``token`` / ``reasoning`` / ``tool`` / ``tool_complete`` /
``approval`` / ``metering`` / ``done`` / ``stream_end`` / ``apperror``) so the
unmodified frontend renders streaming text, tool cards, approval prompts and
token/cost metering.

Async strategy
--------------
The webui server is a synchronous ``ThreadingHTTPServer`` and each chat turn
already runs in its own daemon thread (see ``api/routes.py``). We therefore run
the async SDK turn with ``asyncio.run()`` *inside that thread* — no sidecar
process. ``StreamChannel`` is synchronous and thread-safe, so the async loop
pushes events to it directly.

Approval gate
-------------
Write/Edit/Bash are gated through a **PreToolUse hook** (``can_use_tool`` does
NOT fire in the SDK's embedded/headless mode — proven in the Claude Hub MVP).
The hook parks on an ``asyncio.Future`` and emits an ``approval`` SSE event plus
a pending entry in the existing UI queue. ``/api/approval/respond`` resolves the
future cross-thread via ``loop.call_soon_threadsafe`` (see ``resolve_approval``).

Auth
----
Subscription / OAuth by default (Max Agent SDK credit) — any stray
``ANTHROPIC_API_KEY`` is popped so usage never silently bills per-token. Opt into
API-key billing with ``AGENT_AUTH_MODE=api_key``.
"""

import asyncio
import logging
import os
import threading
import time
import uuid

from api.agent_memory import (
    build_memory_preamble,
    discover_workspace_claude_md,
    load_agent_context,
    load_approval_rules,
    load_sessions,
    save_approval_rules,
    save_sessions,
)

logger = logging.getLogger(__name__)

# ── Models ──────────────────────────────────────────────────────────────────
# Default Claude model, env-overridable. The hermes-webui model picker still
# lists non-Claude models in Phase 1, so any non-Claude id is coerced to this
# default until the Claude picker fully lands (Phase 4). Phase-1 decision:
# Sonnet 4.6 default, with Opus/Haiku selectable via the new dropdown.
def _resolve_default_model() -> str:
    env = os.environ.get("CLAUDE_WEBUI_MODEL", "")
    if env:
        return env
    try:
        import json, pathlib
        sf = pathlib.Path.home() / ".hermes" / "webui" / "settings.json"
        m = json.loads(sf.read_text(encoding="utf-8")).get("claude_model", "")
        if m:
            return m
    except Exception:
        pass
    return "claude-sonnet-4-6"

DEFAULT_MODEL = _resolve_default_model()

# Canonical Claude model ids the dropdown offers. Fable 5 leads — Anthropic's
# latest flagship.
CLAUDE_MODELS = ("claude-fable-5", "claude-opus-4-8", "claude-sonnet-4-6", "claude-haiku-4-5-20251001")
_MODEL_LABELS = {
    "claude-fable-5": "Fable 5",
    "claude-opus-4-8": "Claude Opus 4.8",
    "claude-sonnet-4-6": "Claude Sonnet 4.6",
    "claude-haiku-4-5-20251001": "Claude Haiku 4.5",
}


def available_models_catalog() -> dict:
    """Model-picker catalog in hermes-webui's ``/api/models`` shape.

    Always offers the Claude models. When an OpenRouter key is configured
    (``OPENROUTER_API_KEY`` / ``~/.hermes/.env``) a curated OpenRouter group is
    appended so non-Anthropic models are selectable. ``default_model`` and
    ``active_provider`` reflect the REAL configured default (``config.yaml``
    ``model.default`` / ``model.provider``) — the same source ``/api/settings``
    and the active session read — computed fresh per request, NOT a frozen
    Claude-only constant. This keeps the Settings "Default model" dropdown
    truthful: it was hard-pinned to Sonnet while DeepSeek was actually the
    configured default. Falls back to a Claude model only when the configured
    default is not in the offered list. ``aliases`` is present-but-empty for the
    slash-command suggestion consumer that expects the key.
    """
    store = _load_managed_models()
    claude_models = [dict(m) for m in store.get("claude", [])]
    groups = [{"provider": "Claude", "models": claude_models}]
    if _openrouter_api_key() and store.get("openrouter"):
        groups.append({"provider": "OpenRouter", "models": [dict(m) for m in store["openrouter"]]})
    # Resolve the REAL default + provider from config.yaml. Lazy import avoids a
    # module-load cycle and reads the live cfg, so a saved default reflects
    # without a restart (the module-level DEFAULT_MODEL is frozen at import and
    # stays the Claude-SDK turn fallback — we deliberately don't touch it here).
    real_default = ""
    real_provider = ""
    try:
        from api.config import get_effective_default_model, cfg as _hermes_cfg
        real_default = (get_effective_default_model() or "").strip()
        _mc = (_hermes_cfg or {}).get("model")
        if isinstance(_mc, dict):
            real_provider = str(_mc.get("provider") or "").strip()
    except Exception:
        pass
    all_ids = {m["id"] for g in groups for m in g.get("models", [])}
    claude_ids = {m["id"] for m in claude_models}
    if real_default and real_default in all_ids:
        default_model = real_default
    else:
        # Configured default isn't offered (e.g. OpenRouter key absent) — fall
        # back to a Claude model so the picker always has a valid selection.
        default_model = DEFAULT_MODEL if DEFAULT_MODEL in claude_ids else (
            claude_models[0]["id"] if claude_models else DEFAULT_MODEL)
    # active_provider must own default_model so the dropdown's provider-mismatch
    # warning and live-model fetch target the right provider.
    or_ids = {m["id"] for m in (store.get("openrouter") or [])}
    if default_model in claude_ids:
        active_provider = "anthropic"
    elif real_provider:
        active_provider = real_provider
    elif default_model in or_ids:
        active_provider = "openrouter"
    else:
        active_provider = "anthropic"
    return {
        "active_provider": active_provider,
        "default_model": default_model,
        "aliases": {},
        "groups": groups,
    }

# Tools that require explicit per-call user approval.
GATED = {"Write", "Edit", "Bash"}
# Core agentic toolset. TodoWrite (visible planning/tracking) and Task
# (subagents) bring the webui agent up to Claude Code parity; NotebookEdit lets
# it work with Jupyter notebooks.
ALLOWED_TOOLS = ["Read", "Write", "Edit", "Bash", "Glob", "Grep", "WebSearch",
                 "WebFetch", "TodoWrite", "Task", "NotebookEdit"]

# ── MCP servers ──────────────────────────────────────────────────────────────
# Each server is enabled only when its command/files exist, so a machine missing
# a dependency degrades gracefully instead of erroring the whole turn. Tools are
# allow-listed at server granularity (``mcp__<server>``).
import pathlib as _pathlib
import shutil as _shutil
_REPO = _pathlib.Path(__file__).resolve().parent.parent
_HERMES_PY = os.environ.get("HERMES_AGENT_PYTHON") or str(
    _pathlib.Path.home() / ".hermes" / "hermes-agent" / "venv" / "bin" / "python")
_GOOGLE_TOKEN = _pathlib.Path.home() / ".hermes" / "google_token.json"
MCP_SERVERS: dict = {}
EXTRA_TOOLS: list = []

# Google Workspace (Gmail read+draft · Calendar read+create · Drive read) —
# reuses the existing Hermes OAuth token (refresh_token → permanent).
_google_server = _REPO / "mcp_servers" / "google_workspace.py"
if _google_server.exists() and _GOOGLE_TOKEN.exists() and _pathlib.Path(_HERMES_PY).exists():
    MCP_SERVERS["google"] = {"type": "stdio", "command": _HERMES_PY, "args": [str(_google_server)]}
    EXTRA_TOOLS.append("mcp__google")

# semble — semantic code search across repos (big token savings).
if _shutil.which("uvx"):
    MCP_SERVERS["semble"] = {"type": "stdio", "command": "uvx",
                             "args": ["--from", "semble[mcp]", "semble"]}
    EXTRA_TOOLS.append("mcp__semble")

# scrapling — robust web fetch / scraping.
_scrapling = _shutil.which("scrapling")
if _scrapling:
    MCP_SERVERS["scrapling"] = {"type": "stdio", "command": _scrapling, "args": ["mcp"]}
    EXTRA_TOOLS.append("mcp__scrapling")

# context7 — up-to-date library / framework documentation.
if _shutil.which("npx"):
    MCP_SERVERS["context7"] = {"type": "stdio", "command": "npx",
                               "args": ["-y", "@upstash/context7-mcp"]}
    EXTRA_TOOLS.append("mcp__context7")


def _perplexity_api_key() -> str:
    """Perplexity key from env or a gitignored file (never hardcoded in-repo).

    Order: ``PERPLEXITY_API_KEY`` env, then ``~/.hermes/webui/perplexity.key``.
    Returns ``""`` when unset so the server is simply skipped.
    """
    key = os.environ.get("PERPLEXITY_API_KEY", "").strip()
    if key:
        return key
    try:
        return (_pathlib.Path.home() / ".hermes" / "webui" / "perplexity.key").read_text(
            encoding="utf-8").strip()
    except Exception:
        return ""


# perplexity — real-time web search / ask / research / reason (official server).
# The `perplexity` skill wraps these `mcp__perplexity__*` tools; enabled only
# when a key is present so it degrades gracefully without one.
_pplx_key = _perplexity_api_key()
if _pplx_key and _shutil.which("npx"):
    MCP_SERVERS["perplexity"] = {
        "type": "stdio", "command": "npx", "args": ["-y", "@perplexity-ai/mcp-server"],
        "env": {"PERPLEXITY_API_KEY": _pplx_key},
    }
    EXTRA_TOOLS.append("mcp__perplexity")

# ── System prompt ────────────────────────────────────────────────────────────
# Without a system prompt the SDK runs a "bare" Claude with none of Claude
# Code's agentic scaffolding, which flails (over-delegates, hunts for tools,
# gives terminal-only advice). Use the claude_code preset for full agent
# behavior + an append that teaches it THIS environment and its extra tools.
SYSTEM_PROMPT_APPEND = """\
## This environment
You are Claude running inside a web chat UI (the Claude WebUI), not a terminal. \
Your replies render as Markdown. There is NO interactive TTY: never run commands \
that block waiting for input — use non-interactive flags (e.g. `--yes`, \
`--no-edit`, `git commit -m`). If a CLI needs interactive login/auth, tell the \
user to run it in the WebUI's Terminal panel rather than attempting it here.

## Your extra tools (use them — don't say you lack them)
- `mcp__google__*` — Gmail (search / read / list_labels / create_draft; drafts \
ONLY, you cannot send), Calendar (list / create events), Drive (search / read). \
Use these for the user's Google Workspace requests. **To look at an IMAGE or file \
attached to an email** (photo, screenshot, color palette, chart, scan, PDF, etc.) \
the text tools are not enough — call `mcp__google__gmail_save_attachments(message_id)` \
to download the attachments to disk, then use the **Read** tool on each returned \
`path` to actually SEE the image and report what it shows (Read renders images). \
IMPORTANT: ignore any `mcp__claude_ai_*` tools — they are a duplicate, half-configured \
connector; `mcp__google__*` is the correct, working Google integration. Go straight to it.
- `mcp__semble__*` — fast semantic code search across the repo; prefer it over \
Grep/Glob for "how does X work / where is Y" questions.
- `mcp__scrapling__*` — robust web fetch / scraping.
- `mcp__context7__*` — up-to-date library / framework documentation.

## Working style
- Be concise and direct; lead with the answer. The user dislikes filler and long recaps.
- Do simple tasks yourself with direct tool calls. Only use the Task tool to spawn \
subagents for genuinely large, parallelizable work — never for a single lookup."""


def _build_system_prompt(workspace=None) -> dict:
    """claude_code preset + the code-owned tool facts + the editable ``CLAUDE.md``
    grounding + (when given) the user's own workspace ``CLAUDE.md``.

    Tool specifics stay hardcoded above (they track the code); the editable docs
    are appended after, so a missing/edited file degrades gracefully. ``workspace``
    is passed per-turn so an end-user project's CLAUDE.md is honored regardless of
    the agent's working directory.
    """
    parts = [SYSTEM_PROMPT_APPEND]
    context = load_agent_context()
    if context:
        parts.append(context)
    if workspace is not None:
        ws_md = discover_workspace_claude_md(workspace)
        if ws_md:
            parts.append(ws_md)
    return {"type": "preset", "preset": "claude_code", "append": "\n\n".join(parts)}


# Import-time default (no workspace); the live turn rebuilds this with the
# session workspace so a project CLAUDE.md is included.
SYSTEM_PROMPT = _build_system_prompt()

# ── Skills plugin ─────────────────────────────────────────────────────────────
# A LOCAL plugin bundling a curated skill set, loaded via the SDK's ``plugins``
# option (``--plugin-dir``). This is independent of ``setting_sources``: it does
# NOT read ``~/.claude/settings.json``, so none of the user's interactive hooks
# (GateGuard, ingest-gate, SessionStart consolidation) run in the WebUI and the
# user's private skill library / memory stay untouched. Paired with
# ``skills="all"`` below, which enables the ``Skill`` tool and exposes exactly
# the skills discovered here (the plugin's), nothing else.
_PLUGIN_DIR = _REPO / "agent_plugin"
PLUGINS: list = []
if (_PLUGIN_DIR / ".claude-plugin" / "plugin.json").exists():
    PLUGINS.append({"type": "local", "path": str(_PLUGIN_DIR)})
# Enable skills only when the plugin is present (else leave CLI defaults alone).
SKILLS = "all" if PLUGINS else None


def coerce_model(model: str) -> str:
    """Resolve the requested model to a Claude model id.

    Accept any explicit ``claude-*`` id (so the new dropdown's selections pass
    through), otherwise fall back to the configured default.
    """
    m = (model or "").strip()
    if m.startswith("claude-"):
        return m
    # bare CLI aliases the SDK understands
    if m in ("opus", "sonnet", "haiku"):
        return m
    return DEFAULT_MODEL


# ── OpenRouter routing ────────────────────────────────────────────────────────
# Stopgap multi-provider support: when the Anthropic balance is unavailable, the
# picker also offers OpenRouter-hosted models. They run through the SAME
# claude-agent-sdk runtime — we just point the bundled ``claude`` CLI at
# OpenRouter's Anthropic-compatible endpoint via a per-turn ``env`` override.
#
# Proven facts (see tests/test_openrouter_routing.py):
#   * Base URL MUST be the ``/api`` root, NOT ``/api/v1`` — the CLI appends
#     ``/v1/messages`` itself, so ``/api/v1`` doubles to ``/api/v1/v1/messages``
#     → 404, which the CLI mis-reports as "model may not exist or no access".
#   * The OpenRouter key is supplied as ``ANTHROPIC_AUTH_TOKEN`` (sent as Bearer);
#     ``ANTHROPIC_API_KEY`` is blanked so a stray key can't shadow it.
#   * Reasoning models (DeepSeek V4, etc.) need thinking disabled or the final
#     text block comes back empty — handled in ``_async_turn`` (max_thinking_tokens=0).
OPENROUTER_BASE_URL = "https://openrouter.ai/api"

# Curated OpenRouter models surfaced in the picker (live-verified slugs).
# DeepSeek V4 Flash leads — cheapest capable option (1M ctx, ~$0.10/$0.20 per M).
OPENROUTER_MODELS = [
    {"id": "deepseek/deepseek-v4-flash", "label": "DeepSeek V4 Flash"},
    {"id": "deepseek/deepseek-v4-pro",   "label": "DeepSeek V4 Pro"},
    {"id": "openai/gpt-5.1",             "label": "GPT-5.1"},
    {"id": "openai/gpt-5-mini",          "label": "GPT-5 Mini"},
    {"id": "google/gemini-2.5-pro",      "label": "Gemini 2.5 Pro"},
    {"id": "google/gemini-2.5-flash",    "label": "Gemini 2.5 Flash"},
    {"id": "x-ai/grok-4.20",             "label": "Grok 4.20"},
    {"id": "qwen/qwen3-coder",           "label": "Qwen3 Coder"},
]
_OPENROUTER_IDS = frozenset(m["id"] for m in OPENROUTER_MODELS)


def _openrouter_api_key() -> str:
    """OpenRouter key from ``OPENROUTER_API_KEY`` env, else ``~/.hermes/.env``.

    The webui's existing provider system already writes the key to that file, so
    configuring it through Settings → Providers makes OpenRouter models appear
    with no extra wiring. Returns ``""`` when unset (OpenRouter group is hidden).
    """
    key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if key:
        return key
    try:
        env_path = _pathlib.Path.home() / ".hermes" / ".env"
        for line in env_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped.startswith("OPENROUTER_API_KEY=") and "=" in stripped:
                return stripped.split("=", 1)[1].strip().strip('"').strip("'")
    except Exception:
        pass
    return ""


# ── User-managed model store ──────────────────────────────────────────────────
# The picker shows EXACTLY this list (no upstream provider auto-detection / live
# fetch). The user manages it from the dropdown's +/× buttons via POST /api/models/manage.
# Persisted as JSON; seeded from the hardcoded defaults on first run so a fresh
# machine still works out of the box.
import json as _json

_MODELS_STORE = _pathlib.Path.home() / ".hermes" / "webui" / "models.json"


def _default_model_store() -> dict:
    return {
        "claude": [{"id": m, "label": _MODEL_LABELS.get(m, m)} for m in CLAUDE_MODELS],
        "openrouter": [dict(m) for m in OPENROUTER_MODELS],
    }


def _load_managed_models() -> dict:
    """Return the managed model store, falling back to seeded defaults."""
    try:
        data = _json.loads(_MODELS_STORE.read_text(encoding="utf-8"))
        if (isinstance(data, dict)
                and isinstance(data.get("claude"), list)
                and isinstance(data.get("openrouter"), list)):
            return data
    except Exception:
        pass
    return _default_model_store()


def _save_managed_models(data: dict) -> None:
    _MODELS_STORE.parent.mkdir(parents=True, exist_ok=True)
    tmp = _MODELS_STORE.with_suffix(".json.tmp")
    tmp.write_text(_json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(_MODELS_STORE)  # atomic


def _prettify_model_label(model_id: str) -> str:
    """Derive a readable label from a slug tail (``openai/gpt-5.1`` → ``Gpt 5.1``)."""
    tail = (model_id or "").split("/")[-1].replace("_", " ").replace("-", " ").strip()
    return tail.title() if tail else (model_id or "")


def manage_model(action: str, group: str, model_id: str, label: str | None = None) -> dict:
    """Add or remove a model from the managed store. Returns ``{ok, error?}``."""
    group = "claude" if str(group).strip().lower() == "claude" else "openrouter"
    model_id = (model_id or "").strip()
    if not model_id:
        return {"ok": False, "error": "id is required"}
    store = _load_managed_models()
    lst = list(store.get(group, []))
    if action == "remove":
        store[group] = [m for m in lst if m.get("id") != model_id]
    elif action == "add":
        if not any(m.get("id") == model_id for m in lst):  # idempotent
            lst.append({"id": model_id, "label": (label or "").strip() or _prettify_model_label(model_id)})
            store[group] = lst
    else:
        return {"ok": False, "error": "action must be add|remove"}
    _save_managed_models(store)
    return {"ok": True}


def is_openrouter_model(model) -> bool:
    """True when *model* should route through OpenRouter (a managed OpenRouter
    entry, or any ``provider/model`` slug that is not a Claude id / bare alias)."""
    m = (model or "").strip()
    if not m or m.startswith("claude-") or m in ("opus", "sonnet", "haiku"):
        return False
    if any(x.get("id") == m for x in _load_managed_models().get("openrouter", [])):
        return True
    return "/" in m


def resolve_model_routing(model):
    """Resolve *model* to ``(model_to_use, env_overrides | None)``.

    OpenRouter slug + key present → ``(raw_slug, {base_url, auth_token, ...})`` so
    the SDK turn talks to OpenRouter. Everything else → ``(coerce_model(model),
    None)``, leaving the normal Claude/subscription path completely unchanged.
    """
    if is_openrouter_model(model):
        key = _openrouter_api_key()
        if key:
            return model.strip(), {
                "ANTHROPIC_BASE_URL": OPENROUTER_BASE_URL,
                "ANTHROPIC_AUTH_TOKEN": key,
                "ANTHROPIC_API_KEY": "",  # don't let a stray key shadow the token
            }
    return coerce_model(model), None


def _detect_auth() -> str:
    if os.environ.get("AGENT_AUTH_MODE") == "api_key" and os.environ.get("ANTHROPIC_API_KEY"):
        return "api_key"
    # Force subscription OAuth: ensure no stray API key routes usage to per-token billing.
    os.environ.pop("ANTHROPIC_API_KEY", None)
    return "subscription"


AUTH_MODE = _detect_auth()

# ── Approval registry ─────────────────────────────────────────────────────────
# (session_id, approval_id) -> (event_loop, asyncio.Future). A parked PreToolUse
# hook awaits the future; /api/approval/respond resolves it via resolve_approval.
_APPROVALS: dict = {}
_APPROVALS_LOCK = threading.Lock()

# SDK resume ids: session_id -> sdk_session_id. Loaded from disk at import and
# persisted on each finalize, so threads resume across service restarts instead
# of losing all working memory when the service bounces.
_SDK_SESSIONS: dict = load_sessions()

# ── Steer registry (true mid-turn steering) ───────────────────────────────────
# session_id -> (event_loop, asyncio.Queue). While a turn runs, its pump task
# awaits the queue; /api/chat/steer pushes the user's mid-turn text in, and the
# pump injects it into the LIVE SDK turn via client.query() WITHOUT cancelling —
# the SDK absorbs it into the same turn (verified: one ResultMessage, agent does
# original + steered work). Registry presence = "this session can be steered now".
_STEER: dict = {}
_STEER_LOCK = threading.Lock()


def submit_steer(session_id: str, text: str) -> bool:
    """Inject ``text`` into the running turn for ``session_id`` (mid-turn steer).

    Called cross-thread from /api/chat/steer. Returns True iff a live Claude turn
    is registered and the text was handed to its event loop; False otherwise so
    the caller falls back to interrupt/queue.
    """
    text = (text or "").strip()
    if not text:
        return False
    with _STEER_LOCK:
        entry = _STEER.get(session_id)
    if not entry:
        return False
    loop, queue = entry
    try:
        loop.call_soon_threadsafe(queue.put_nowait, text)
        return True
    except RuntimeError:
        # Loop already closed (turn just ended) — let the caller fall back.
        return False


# ── YOLO / "dangerously skip permissions" ─────────────────────────────────────
# Per-session set: while a session is in YOLO, the PreToolUse gate auto-approves
# every GATED tool (Write/Edit/Bash) without prompting — the WebUI equivalent of
# `--dangerously-skip-permissions`, scoped to the session. In-memory by design:
# it resets to OFF on service restart, which is the safe default.
_YOLO_SESSIONS: set = set()
_YOLO_LOCK = threading.Lock()


def set_session_yolo(session_id: str, enabled: bool) -> None:
    """Enable/disable dangerously-skip-permissions for a session."""
    with _YOLO_LOCK:
        if enabled:
            _YOLO_SESSIONS.add(session_id)
        else:
            _YOLO_SESSIONS.discard(session_id)


def is_session_yolo_enabled(session_id: str) -> bool:
    with _YOLO_LOCK:
        return session_id in _YOLO_SESSIONS


# ── Approval allow-rules ("Allow for session" / "Always allow") ───────────────
# Session rules live in memory and die with the service (safe default).
# "Always" rules persist to approval_rules.json and apply to every session.
# Rule keys are deliberately narrow: "Bash:<first-command-token>" (basename, so
# /usr/bin/git == git) and "<Write|Edit>:<directory>" (matches files under it).
_SESSION_ALLOW: dict = {}  # session_id -> set of rule keys
_PERSISTENT_ALLOW: set = set(load_approval_rules())
_ALLOW_RULES_LOCK = threading.Lock()


def _approval_rule_key(tool_name: str, tool_input: dict) -> str:
    """Derive the allow-rule key for an approved tool call ('' = no rule)."""
    if tool_name == "Bash":
        parts = str((tool_input or {}).get("command", "")).strip().split()
        first = parts[0].rsplit("/", 1)[-1] if parts else ""
        return f"Bash:{first}" if first else ""
    if tool_name in ("Write", "Edit"):
        path = str((tool_input or {}).get("file_path", "")).strip()
        if not path:
            return ""
        directory = os.path.dirname(path) or path
        return f"{tool_name}:{directory}"
    return ""


def _matches_allow_rule(rules: set, tool_name: str, tool_input: dict) -> bool:
    """True when a saved rule covers this tool call.

    Bash matches on the exact first-token key. Write/Edit match when the file
    sits in (or under) a rule's directory, so one approval covers the project
    tree it was granted for without leaking outside it.
    """
    if not rules:
        return False
    if tool_name == "Bash":
        return _approval_rule_key(tool_name, tool_input) in rules
    if tool_name in ("Write", "Edit"):
        path = str((tool_input or {}).get("file_path", "")).strip()
        if not path:
            return False
        prefix = tool_name + ":"
        for rule in rules:
            if not rule.startswith(prefix):
                continue
            directory = rule[len(prefix):]
            if path == directory or path.startswith(directory.rstrip("/") + "/"):
                return True
    return False


def _allow_rules_for(session_id: str) -> set:
    with _ALLOW_RULES_LOCK:
        return set(_SESSION_ALLOW.get(session_id, ())) | set(_PERSISTENT_ALLOW)


def _record_allow_rule(session_id: str, choice: str, tool_name: str, tool_input: dict) -> None:
    rule = _approval_rule_key(tool_name, tool_input)
    if not rule:
        return
    with _ALLOW_RULES_LOCK:
        _SESSION_ALLOW.setdefault(session_id, set()).add(rule)
        if choice == "always":
            _PERSISTENT_ALLOW.add(rule)
            save_approval_rules(_PERSISTENT_ALLOW)


def list_approval_rules() -> dict:
    """Snapshot of saved allow-rules for the UI/API."""
    with _ALLOW_RULES_LOCK:
        return {
            "always": sorted(_PERSISTENT_ALLOW),
            "session": {sid: sorted(rules) for sid, rules in _SESSION_ALLOW.items() if rules},
        }


def clear_approval_rules(session_id: str | None = None) -> int:
    """Clear saved allow-rules. With a session_id: that session's rules only;
    without: everything including the persisted always-rules. Returns count."""
    with _ALLOW_RULES_LOCK:
        if session_id:
            cleared = len(_SESSION_ALLOW.pop(session_id, set()))
        else:
            cleared = len(_PERSISTENT_ALLOW) + sum(len(v) for v in _SESSION_ALLOW.values())
            _SESSION_ALLOW.clear()
            _PERSISTENT_ALLOW.clear()
            save_approval_rules(_PERSISTENT_ALLOW)
    return cleared


def resolve_approval(session_id: str, approval_id: str, choice: str) -> bool:
    """Wake a parked PreToolUse hook. Called from /api/approval/respond.

    Returns True iff a live Claude turn owned this (session_id, approval_id).
    Choices: once/session/always/deny. "session" and "always" additionally
    record an allow-rule so matching future calls skip the prompt entirely
    ("always" persists across restarts via approval_rules.json).
    """
    with _APPROVALS_LOCK:
        entry = _APPROVALS.pop((session_id, approval_id), None)
    if not entry:
        return False
    loop, fut = entry[0], entry[1]
    tool_name = entry[2] if len(entry) > 2 else ""
    tool_input = entry[3] if len(entry) > 3 else {}
    decision = "deny" if choice == "deny" else "allow"
    if choice in ("session", "always"):
        try:
            _record_allow_rule(session_id, choice, tool_name, tool_input)
        except Exception:
            logger.debug("Could not record allow rule", exc_info=True)
    try:
        loop.call_soon_threadsafe(fut.set_result, decision)
    except RuntimeError:
        # Loop already closed (turn ended) — nothing to wake.
        pass
    return True


def resolve_all_approvals(session_id: str, choice: str = "allow") -> int:
    """Resolve every pending approval for a session. Called when YOLO is turned
    on mid-approval so the card the user clicked "skip all" on also clears."""
    with _APPROVALS_LOCK:
        ids = [k[1] for k in _APPROVALS if k[0] == session_id]
    return sum(1 for aid in ids if resolve_approval(session_id, aid, choice))


def _approval_text(tool_name: str, tool_input: dict) -> tuple[str, str]:
    """(description, command) shown on the approval card."""
    if tool_name == "Bash":
        return "Run a shell command", str(tool_input.get("command", ""))
    if tool_name == "Write":
        return "Write a file", str(tool_input.get("file_path", ""))
    if tool_name == "Edit":
        return "Edit a file", str(tool_input.get("file_path", ""))
    return f"Use {tool_name}", ""


# ── SDK message → SSE mapping ──────────────────────────────────────────────────

def _stringify(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            (x.get("text", "") if isinstance(x, dict) else getattr(x, "text", "")) for x in content
        )
    return str(content) if content is not None else ""


def _usage_dict(u) -> dict:
    def g(k):
        return (u.get(k) if isinstance(u, dict) else getattr(u, k, None))
    return {k: (g(k) or 0) for k in (
        "input_tokens", "output_tokens",
        "cache_creation_input_tokens", "cache_read_input_tokens",
    )}


def _map(msg) -> list:
    """Translate one SDK message into a list of (event_name, data) tuples.

    Real SDK content blocks expose no ``.type`` attribute — match on class name.
    Verified against claude-agent-sdk 0.2.87 (Claude Hub MVP live smoke).
    """
    cls = type(msg).__name__
    out: list = []
    if cls == "StreamEvent":
        ev = getattr(msg, "event", {}) or {}
        if ev.get("type") == "content_block_delta":
            delta = ev.get("delta", {}) or {}
            dtype = delta.get("type")
            if dtype == "text_delta" and delta.get("text"):
                out.append(("token", {"text": delta["text"]}))
            elif dtype == "thinking_delta" and delta.get("thinking"):
                out.append(("reasoning", {"text": delta["thinking"]}))
    elif cls == "ResultMessage":
        out.append(("result", {
            "total_cost_usd": getattr(msg, "total_cost_usd", 0.0) or 0.0,
            "usage": _usage_dict(getattr(msg, "usage", {}) or {}),
        }))
    elif cls in ("AssistantMessage", "UserMessage"):
        for block in getattr(msg, "content", []) or []:
            bname = type(block).__name__
            if bname == "ToolUseBlock":
                out.append(("tool", {
                    "tid": getattr(block, "id", ""),
                    "name": getattr(block, "name", "tool"),
                    "input": getattr(block, "input", {}) or {},
                }))
            elif bname == "ToolResultBlock":
                out.append(("tool_result", {
                    "tid": getattr(block, "tool_use_id", ""),
                    "content": _stringify(getattr(block, "content", "")),
                    "is_error": bool(getattr(block, "is_error", False)),
                }))
        usage = getattr(msg, "usage", None)
        if usage:
            out.append(("metering", {"usage": _usage_dict(usage)}))
    return out


def _make_pretool_hook(session_id, put, loop, cancel_event):
    """PreToolUse hook factory — gates GATED tools behind user approval.

    The decision is awaited *cancel-awarely*: if the turn is cancelled (Stop)
    while an approval is still pending, we treat it as a denial so the SDK turn
    can unwind instead of parking the worker thread on a Future that will never
    resolve.
    """
    async def pretool(input_data, tool_use_id, context):
        tool_name = (input_data or {}).get("tool_name", "")
        if tool_name not in GATED:
            return {}
        # YOLO / dangerously-skip-permissions: auto-approve GATED tools with no
        # prompt. Checked per call so it honors a mid-turn toggle.
        if is_session_yolo_enabled(session_id):
            return {"hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "allow",
                "permissionDecisionReason": "Dangerously-skip-permissions enabled for this session",
            }}
        tool_input = (input_data or {}).get("tool_input", {}) or {}
        # Saved allow-rules ("Allow for session" / "Always allow"): a matching
        # rule skips the prompt entirely. Checked per call so a rule recorded
        # mid-turn covers the very next matching tool use.
        if _matches_allow_rule(_allow_rules_for(session_id), tool_name, tool_input):
            return {"hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "allow",
                "permissionDecisionReason": "Allowed by saved approval rule",
            }}
        approval_id = uuid.uuid4().hex
        fut = loop.create_future()
        with _APPROVALS_LOCK:
            _APPROVALS[(session_id, approval_id)] = (loop, fut, tool_name, tool_input)
        description, command = _approval_text(tool_name, tool_input)
        payload = {
            "approval_id": approval_id,
            "description": description,
            "command": command,
            "tool_name": tool_name,
        }
        # Populate the existing UI pending queue (poll + dedicated approval SSE)
        # so a page reload mid-approval still restores the card.
        try:
            from api.routes import submit_pending
            submit_pending(session_id, dict(payload))
        except Exception:
            logger.debug("submit_pending failed for approval %s", approval_id, exc_info=True)
        # Inline event — the primary path while the chat stream is live.
        put("approval", payload)
        # Await the user's decision, polling the cancel flag (shield keeps the
        # Future alive across wait_for timeouts) so Stop-during-approval unblocks.
        decision = "deny"
        while True:
            try:
                decision = await asyncio.wait_for(asyncio.shield(fut), timeout=0.25)
                break
            except asyncio.TimeoutError:
                if cancel_event.is_set():
                    with _APPROVALS_LOCK:
                        _APPROVALS.pop((session_id, approval_id), None)
                    decision = "deny"
                    break
        allowed = decision == "allow"
        return {"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow" if allowed else "deny",
            "permissionDecisionReason": "User approved" if allowed else "User denied",
        }}
    return pretool


# ── Turn runner ────────────────────────────────────────────────────────────────

def run_claude_turn(
    session_id,
    msg_text,
    model,
    workspace,
    stream_id,
    attachments=None,
    *,
    ephemeral=False,
    model_provider=None,
    goal_related=False,
    plan_mode=False,
):
    """Drop-in replacement for ``_run_agent_streaming`` — Claude as the harness.

    Runs in the caller's daemon worker thread. Sets up the same stream
    infrastructure the rest of the app relies on (active-run registry, cancel
    flag, run journal for reconnect), then drives one async SDK turn.
    """
    from api.config import (
        STREAMS, STREAMS_LOCK, CANCEL_FLAGS,
        register_active_run, unregister_active_run,
    )

    q = STREAMS.get(stream_id)
    if q is None:
        return
    register_active_run(
        stream_id, session_id=session_id, started_at=time.time(), phase="running",
        workspace=str(workspace), model=model, provider=model_provider, ephemeral=bool(ephemeral),
    )

    run_journal = None
    try:
        from api.streaming import RunJournalWriter
        run_journal = RunJournalWriter(session_id, stream_id)
    except Exception:
        logger.debug("Run journal unavailable for stream %s", stream_id, exc_info=True)

    cancel_event = threading.Event()
    with STREAMS_LOCK:
        CANCEL_FLAGS[stream_id] = cancel_event

    def put(event, data):
        if cancel_event.is_set() and event not in ("cancel", "error", "apperror", "stream_end"):
            return
        if run_journal is not None:
            try:
                run_journal.append_sse_event(event, data)
            except Exception:
                logger.debug("run journal append failed (%s)", event, exc_info=True)
        try:
            q.put_nowait((event, data))
        except Exception:
            logger.debug("queue put failed (%s)", event, exc_info=True)

    cli_stderr: list = []
    try:
        asyncio.run(_async_turn(
            session_id, msg_text, model, workspace, stream_id, put, cancel_event, ephemeral,
            plan_mode, stderr_sink=cli_stderr,
        ))
    except Exception as e:
        tail = "\n".join(cli_stderr[-40:]).strip()
        if tail:
            # Real CLI stderr beats a bare traceback for diagnosing MCP/spawn failures.
            logger.error("Claude turn failed for session %s; claude CLI stderr:\n%s",
                         session_id, "\n".join(cli_stderr))
        else:
            logger.exception("Claude turn failed for session %s", session_id)
        message = str(e)
        placeholder = "Error output: Check stderr output for details"
        if tail and placeholder in message:
            message = message.replace(placeholder, f"Error output:\n{tail}")
        elif tail:
            message = f"{message}\n\nclaude CLI stderr (last 40 lines):\n{tail}"
        put("apperror", {"session_id": session_id, "message": message})
        put("stream_end", {"session_id": session_id})
    finally:
        # Mirror the original worker's cleanup so STREAMS doesn't grow unbounded.
        # The SSE subscriber holds its own queue, so popping the channel here is
        # safe once stream_end has been queued. cancel_stream() also pops these,
        # and the .pop(None) default makes the double-pop a no-op.
        with STREAMS_LOCK:
            STREAMS.pop(stream_id, None)
            CANCEL_FLAGS.pop(stream_id, None)
        unregister_active_run(stream_id)


async def _async_turn(session_id, msg_text, model, workspace, stream_id, put, cancel_event, ephemeral,
                      plan_mode=False, stderr_sink=None):
    from claude_agent_sdk import ClaudeSDKClient, ClaudeAgentOptions, HookMatcher

    loop = asyncio.get_event_loop()
    resume_id = _SDK_SESSIONS.get(session_id)

    # Capture the `claude` CLI child's stderr so a failed turn surfaces a real
    # cause. The SDK only pipes the child's stderr when a stderr callback is
    # registered; without one it raises ProcessError carrying the useless
    # placeholder "Check stderr output for details" and the true error (e.g. an
    # MCP server failing to spawn) is lost. We tee into stderr_sink so the outer
    # worker's exception handler can log it and show it to the user.
    sink = stderr_sink if stderr_sink is not None else []

    def _capture_stderr(line):
        sink.append((line or "").rstrip("\n"))
        if len(sink) > 300:                      # keep only the tail, bound memory
            del sink[: len(sink) - 300]

    # Resolve the requested model: Claude ids keep the normal subscription path;
    # an OpenRouter slug (with a key configured) returns a per-turn env override
    # that points the SDK's CLI at OpenRouter's Anthropic-compatible endpoint.
    target_model, _or_env = resolve_model_routing(model)
    _is_openrouter = _or_env is not None
    # OpenRouter turns run LEAN: no MCP servers / skills plugin (their large tool
    # schemas balloon cost and non-Claude models choke on them) and thinking is
    # disabled so reasoning models return a real text block instead of empty.
    _extra = {"env": _or_env, "max_thinking_tokens": 0} if _is_openrouter else {}

    opts = ClaudeAgentOptions(
        model=target_model,
        cwd=str(workspace),
        stderr=_capture_stderr,
        # Rebuilt per-turn so the user's workspace CLAUDE.md (if any) is included.
        system_prompt=_build_system_prompt(workspace),
        allowed_tools=ALLOWED_TOOLS if _is_openrouter else ALLOWED_TOOLS + EXTRA_TOOLS,
        mcp_servers={} if _is_openrouter else MCP_SERVERS,
        # Curated skills via a LOCAL plugin (NOT user settings) → the Skill tool
        # is enabled and scoped to the bundled set; no user hooks are loaded.
        plugins=[] if _is_openrouter else PLUGINS,
        skills=None if _is_openrouter else SKILLS,
        # Use ONLY the servers above — don't inherit the user's account-level
        # claude.ai connectors (a duplicate, half-authed Gmail/Calendar/Drive
        # that made the agent flail between two of every tool).
        strict_mcp_config=True,
        include_partial_messages=True,
        resume=resume_id,
        hooks={"PreToolUse": [
            HookMatcher(matcher=t, hooks=[_make_pretool_hook(session_id, put, loop, cancel_event)]) for t in GATED
        ]},
        # Plan mode: Claude researches and proposes a plan without executing
        # edits/commands. The approval-gate hook still applies to any tool the
        # SDK does run while planning (Read/Glob/etc. stay free).
        permission_mode="plan" if plan_mode else "default",
        # Full settings isolation: load NO settings.json from disk — not user,
        # not project. "project" was unsafe because <cwd>/.claude resolves to the
        # user's global ~/.claude/settings.json whenever the workspace is the home
        # dir, dragging the user's hooks (GateGuard/ingest-gate/SessionStart) into
        # the WebUI. With [] there are zero hooks and nothing can touch the user's
        # memory/vault. CLAUDE.md is instead injected read-only via the system
        # prompt (tool grounding + the workspace's own CLAUDE.md); skills come from
        # the local plugin above, which is independent of setting_sources.
        setting_sources=[],
        # OpenRouter turns only: env redirect + thinking disabled (no-op for Claude).
        **_extra,
    )

    assistant_text = ""
    tool_calls: list = []         # persisted on the assistant message
    tool_results: list = []       # tool outputs, persisted so finalized cards keep them
    tool_names: dict = {}         # tool_id -> name (to label tool_complete)
    steered: list = []            # mid-turn steer texts, persisted as user messages
    usage: dict = {}
    cost = 0.0
    new_sdk_session_id = resume_id

    # First turn of a real conversation gets a memory preamble (recent activity
    # + project notes), mirroring the SessionStart hook in interactive Claude
    # Code. Resumed threads already carry the history; ephemeral btw/background
    # runs copy their parent's messages, so neither needs re-injection.
    query_text = msg_text
    if resume_id is None and not ephemeral:
        preamble = build_memory_preamble(workspace)
        if preamble:
            query_text = preamble + msg_text

    async with ClaudeSDKClient(options=opts) as client:
        # Mid-turn steering: a pump task injects /api/chat/steer text into THIS
        # live turn via client.query() without cancelling it (the SDK absorbs it
        # into the same turn — one ResultMessage). Registered only for real
        # conversations; ephemeral btw/background runs aren't user-steerable.
        steer_queue: asyncio.Queue = asyncio.Queue()

        async def _steer_pump():
            while True:
                steer_text = await steer_queue.get()
                if steer_text is None:
                    return
                steered.append(steer_text)
                try:
                    await client.query(steer_text)
                except Exception:
                    logger.debug("steer injection failed for %s", session_id, exc_info=True)

        steer_pump_task = None
        if not ephemeral:
            with _STEER_LOCK:
                _STEER[session_id] = (loop, steer_queue)
            steer_pump_task = asyncio.create_task(_steer_pump())

        try:
            await client.query(query_text)
            async for msg in client.receive_response():
                if cancel_event.is_set():
                    break
                name = type(msg).__name__
                if name == "SystemMessage":
                    data = getattr(msg, "data", {}) or {}
                    sid = data.get("session_id")
                    if sid:
                        new_sdk_session_id = sid
                    continue
                if name == "ResultMessage":
                    rsid = getattr(msg, "session_id", None)
                    if rsid:
                        new_sdk_session_id = rsid
                for event_name, data in _map(msg):
                    if event_name == "token":
                        assistant_text += data["text"]
                        put("token", {"text": data["text"]})
                    elif event_name == "reasoning":
                        put("reasoning", {"text": data["text"]})
                    elif event_name == "tool":
                        tool_names[data["tid"]] = data["name"]
                        preview = _approval_text(data["name"], data["input"])[1]
                        # Persist `id` (OpenAI shape) so the reload/finalize card
                        # rebuild in static/ui.js can match this call to its result.
                        tc = {"name": data["name"], "args": data["input"], "tid": data["tid"], "id": data["tid"], "preview": preview}
                        tool_calls.append(tc)
                        put("tool", {"name": data["name"], "args": data["input"], "tid": data["tid"], "preview": preview})
                    elif event_name == "tool_result":
                        tname = tool_names.get(data["tid"], "tool")
                        # Record the output so _finalize can persist it as a role=tool
                        # message — otherwise the tool card rebuilds empty after the
                        # turn finalizes and any URL/code in the output disappears.
                        tool_results.append({
                            "tid": data["tid"],
                            "content": data["content"],
                            "is_error": data["is_error"],
                        })
                        put("tool_complete", {
                            "name": tname,
                            "tid": data["tid"],
                            "snippet": data["content"],
                            "is_error": data["is_error"],
                        })
                    elif event_name == "metering":
                        usage = data.get("usage", usage) or usage
                        put("metering", {"session_id": session_id, "usage": usage})
                    elif event_name == "result":
                        cost = data.get("total_cost_usd", 0.0) or 0.0
                        usage = data.get("usage", usage) or usage
        finally:
            # Stop accepting steers for this session and tear the pump down before
            # the client closes, so a late steer can't write to a dead transport.
            if steer_pump_task is not None:
                with _STEER_LOCK:
                    _STEER.pop(session_id, None)
                try:
                    steer_queue.put_nowait(None)
                except Exception:
                    pass
                steer_pump_task.cancel()
                try:
                    await steer_pump_task
                except BaseException:
                    pass

    _finalize(session_id, msg_text, assistant_text, tool_calls, usage, cost, tool_results,
              new_sdk_session_id, ephemeral, put, cancelled=cancel_event.is_set(),
              steered_texts=steered)


def _finalize(session_id, user_text, assistant_text, tool_calls, usage, cost,
              tool_results, sdk_session_id, ephemeral, put, cancelled=False,
              steered_texts=None):
    """Persist the turn, clear pending state, and emit the terminal events.

    On cancellation we still persist whatever streamed so far, then emit
    ``cancel`` + ``stream_end`` (instead of ``done``) so the UI shows the turn
    as interrupted rather than completed. ``steered_texts`` are mid-turn user
    steers, persisted as user messages so they survive reload.
    """
    if sdk_session_id:
        _SDK_SESSIONS[session_id] = sdk_session_id
        # Persist so the thread resumes after a service restart.
        save_sessions(_SDK_SESSIONS)

    from api.models import get_session
    from api.helpers import redact_session_data

    try:
        s = get_session(session_id)
    except Exception:
        logger.debug("Session %s vanished before finalize", session_id, exc_info=True)
        put("done", {"session": {"session_id": session_id}, "usage": usage})
        put("stream_end", {"session_id": session_id})
        return

    if not ephemeral:
        msgs = list(s.messages or [])
        # In deferred save mode the user turn isn't yet in messages — append it
        # unless eager mode already did (guard on the last message).
        last = msgs[-1] if msgs else None
        already_user = bool(last) and last.get("role") == "user" and (last.get("content") or "") == user_text
        if user_text and not already_user:
            msgs.append({"role": "user", "content": user_text})
        # Persist mid-turn steers as user messages (after the original prompt,
        # before the assistant reply) so they show on reload, not just live.
        for _steer in (steered_texts or []):
            if _steer:
                msgs.append({"role": "user", "content": _steer, "steered": True})
        if assistant_text.strip() or tool_calls:
            amsg = {"role": "assistant", "content": assistant_text}
            if tool_calls:
                amsg["tool_calls"] = tool_calls
            msgs.append(amsg)
            # Persist each tool output as a role=tool message (OpenAI shape).
            # The frontend filters these from the visible chat but uses them to
            # rebuild each tool card's output on finalize/reload — without this
            # the card (and any URL/code the command printed) renders empty.
            for r in (tool_results or []):
                if not r or not r.get("tid"):
                    continue
                msgs.append({
                    "role": "tool",
                    "tool_call_id": r["tid"],
                    "content": r.get("content") or "",
                    "is_error": bool(r.get("is_error")),
                })
        s.messages = msgs
        s.input_tokens = (s.input_tokens or 0) + (usage.get("input_tokens") or 0)
        s.output_tokens = (s.output_tokens or 0) + (usage.get("output_tokens") or 0)
        s.cache_read_tokens = (s.cache_read_tokens or 0) + (usage.get("cache_read_input_tokens") or 0)
        s.cache_write_tokens = (s.cache_write_tokens or 0) + (usage.get("cache_creation_input_tokens") or 0)
        s.estimated_cost = (s.estimated_cost or 0.0) + cost
        s.pending_user_message = None
        s.pending_attachments = []
    s.active_stream_id = None
    try:
        s.save()
    except Exception:
        logger.debug("session save failed at finalize for %s", session_id, exc_info=True)

    if cancelled:
        # The put() guard suppresses done/metering once cancel_event is set;
        # emit the terminal cancel/stream_end pair the frontend listens for.
        put("cancel", {"session_id": session_id, "message": "Cancelled by user"})
        put("stream_end", {"session_id": session_id})
        return

    raw = s.compact() | {"messages": s.messages, "tool_calls": tool_calls}
    put("done", {"session": redact_session_data(raw), "usage": usage})
    put("metering", {"session_id": session_id, "usage": usage,
                     "tps_available": False, "estimated": False})
    put("stream_end", {"session_id": session_id})
