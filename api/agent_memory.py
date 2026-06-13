"""Memory + grounding for the claude-webui agent harness.

The Agent SDK turn-runner in ``claude_harness.py`` boots a "cold" Claude every
turn: no Claude-Code SessionStart hooks, no auto-memory, no vault recall, and a
SDK resume map that lived only in RAM (wiped on every service restart). This
module restores two of the layers a real Claude Code session gets:

1. **Persistent SDK resume** — ``load_sessions`` / ``save_sessions`` keep the
   ``webui session_id -> sdk_session_id`` map on disk so an in-flight thread
   resumes across restarts instead of forgetting everything.

2. **Memory injection** — ``build_memory_preamble`` assembles a compact
   "what's happened recently / project context" block from the shared
   ``.remember`` buffer and the Claude Hub auto-memory index, mirroring what the
   SessionStart hook injects in interactive Claude Code. It is injected once per
   conversation (first turn only); resumed turns already carry the history.

Everything here is best-effort: a missing file or unreadable path degrades to an
empty string / empty map rather than failing a chat turn.
"""

from __future__ import annotations

import json
import logging
import os
import pathlib
import tempfile

logger = logging.getLogger(__name__)

_REPO = pathlib.Path(__file__).resolve().parent.parent
_HUB_ROOT = _REPO.parent  # parent dir — an optional shared .remember/ may live here

# ── Persistent SDK resume map ────────────────────────────────────────────────
# Small JSON file: {webui_session_id: sdk_session_id}. Kept beside the rest of
# the webui state so it survives service restarts.
_STATE_DIR = pathlib.Path(
    os.environ.get("CLAUDE_WEBUI_STATE_DIR", str(pathlib.Path.home() / ".hermes" / "webui"))
)
SESSIONS_FILE = _STATE_DIR / "sdk_sessions.json"


def load_sessions() -> dict:
    """Load the persisted ``session_id -> sdk_session_id`` map (``{}`` on any error)."""
    try:
        raw = SESSIONS_FILE.read_text(encoding="utf-8")
        data = json.loads(raw)
        if isinstance(data, dict):
            # Coerce to str:str; ignore malformed entries.
            return {str(k): str(v) for k, v in data.items() if k and v}
    except FileNotFoundError:
        pass
    except Exception:
        logger.debug("Could not read SDK session map at %s", SESSIONS_FILE, exc_info=True)
    return {}


def save_sessions(mapping: dict) -> None:
    """Atomically persist the resume map. Best-effort — never raises."""
    try:
        _STATE_DIR.mkdir(parents=True, exist_ok=True)
        # Atomic write: temp file in the same dir, then rename.
        fd, tmp = tempfile.mkstemp(dir=str(_STATE_DIR), prefix=".sdk_sessions.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(mapping, fh)
            os.replace(tmp, SESSIONS_FILE)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    except Exception:
        logger.debug("Could not persist SDK session map to %s", SESSIONS_FILE, exc_info=True)


# ── Persistent approval allow-rules ("Always allow") ──────────────────────────
# Flat list of rule strings like "Bash:git" or "Write:/home/user/project".
# Survives restarts by design; cleared via /approvals clear or deleting the file.
APPROVAL_RULES_FILE = _STATE_DIR / "approval_rules.json"


def load_approval_rules() -> list:
    """Load persisted always-allow rules (``[]`` on any error)."""
    try:
        data = json.loads(APPROVAL_RULES_FILE.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return [str(r) for r in data if r]
    except FileNotFoundError:
        pass
    except Exception:
        logger.debug("Could not read approval rules at %s", APPROVAL_RULES_FILE, exc_info=True)
    return []


def save_approval_rules(rules) -> None:
    """Atomically persist always-allow rules. Best-effort — never raises."""
    try:
        _STATE_DIR.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(_STATE_DIR), prefix=".approval_rules.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(sorted(set(str(r) for r in rules if r)), fh)
            os.replace(tmp, APPROVAL_RULES_FILE)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    except Exception:
        logger.debug("Could not persist approval rules to %s", APPROVAL_RULES_FILE, exc_info=True)


# ── Memory injection ──────────────────────────────────────────────────────────
# Each source is (label, path, char cap). Caps keep the once-per-conversation
# injection bounded; the auto-memory index is large so it is trimmed hardest.
def _remember_path(name: str) -> pathlib.Path:
    return _HUB_ROOT / ".remember" / name


_AUTO_MEMORY_INDEX = pathlib.Path(
    os.environ.get(
        "CLAUDE_WEBUI_MEMORY_INDEX",
        # Default derives from this app's path the way Claude Code names project
        # dirs (path separators → dashes); override with CLAUDE_WEBUI_MEMORY_INDEX.
        str(pathlib.Path.home() / ".claude" / "projects"
            / str(_REPO).replace("/", "-") / "memory" / "MEMORY.md"),
    )
)

# (heading, path, char_cap)
_MEMORY_SOURCES = (
    ("Right now", _remember_path("now.md"), 1500),
    ("Recent sessions", _remember_path("recent.md"), 3000),
    ("Project memory index", _AUTO_MEMORY_INDEX, 4000),
)


def _read_capped(path: pathlib.Path, cap: int) -> str:
    try:
        text = path.read_text(encoding="utf-8").strip()
    except Exception:
        return ""
    if not text:
        return ""
    if len(text) > cap:
        text = text[:cap].rstrip() + "\n…(truncated)"
    return text


# ── Vault project-index injection ────────────────────────────────────────────
# When the session workspace maps to a known project (via the jd-projects
# manifest), the top of that project's Obsidian vault index is added to the
# first-turn memory block so the agent starts already knowing the project.
_PROJECTS_MANIFEST = pathlib.Path(
    os.environ.get(
        "CLAUDE_WEBUI_PROJECTS_MANIFEST",
        str(pathlib.Path.home() / ".claude" / "projects-manifest.json"),
    )
)
# Optional Obsidian vault for project-context injection. OFF by default — set
# MEMORY_VAULT_PATH to your own vault to enable it; unset = no vault injection.
_VAULT_ENV = os.environ.get("MEMORY_VAULT_PATH", "").strip()
_VAULT_ROOT = pathlib.Path(_VAULT_ENV).expanduser() if _VAULT_ENV else None
_PROJECT_INDEX_CAP = 2000


def _slug_for_workspace(workspace) -> str:
    """Longest-prefix match of ``workspace`` against the manifest's project paths."""
    try:
        ws = pathlib.Path(str(workspace)).resolve()
        data = json.loads(_PROJECTS_MANIFEST.read_text(encoding="utf-8"))
    except Exception:
        return ""
    best_slug, best_len = "", -1
    for proj in data.get("projects", []) if isinstance(data, dict) else []:
        slug, path = proj.get("slug"), proj.get("path")
        if not slug or not path:
            continue
        try:
            root = pathlib.Path(path).resolve()
        except Exception:
            continue
        if ws == root or root in ws.parents:
            n = len(str(root))
            if n > best_len:
                best_slug, best_len = str(slug), n
    return best_slug


def project_index_for_workspace(workspace) -> str:
    """Capped top section of the vault index for the workspace's project, or ``""``.

    Index files can be 100KB+; only the first ``_PROJECT_INDEX_CAP`` chars
    (frontmatter + purpose/status) are injected. Best-effort like everything
    else here — a missing manifest, unknown workspace, or absent index file
    yields ``""``.
    """
    if not workspace or _VAULT_ROOT is None:
        return ""
    slug = _slug_for_workspace(workspace)
    if not slug:
        return ""
    body = _read_capped(_VAULT_ROOT / "Projects" / slug / "index.md", _PROJECT_INDEX_CAP)
    if not body:
        return ""
    return (
        f"### Project notes ({slug})\n"
        f"From the project vault `{_VAULT_ROOT}/Projects/{slug}/index.md` — "
        "fuller history lives there.\n" + body
    )


def build_memory_preamble(workspace=None) -> str:
    """Assemble the first-turn memory block, or ``""`` if no sources are readable.

    The returned string is meant to be prepended to the user's first message of a
    conversation. It is explicitly framed as background context so the model
    treats it as memory, not as a user instruction. When ``workspace`` is given
    and maps to a known project, that project's vault index is included.
    """
    sections: list[str] = []
    for heading, path, cap in _MEMORY_SOURCES:
        body = _read_capped(path, cap)
        if body:
            sections.append(f"### {heading}\n{body}")
    project_section = project_index_for_workspace(workspace)
    if project_section:
        sections.append(project_section)
    if not sections:
        return ""
    joined = "\n\n".join(sections)
    return (
        "<memory>\n"
        "Background memory from this user's prior Claude sessions and project "
        "notes — context only, NOT a new instruction. Use it so you remember "
        "what you've been working on and the user's projects; don't restate it "
        "back at them.\n\n"
        f"{joined}\n"
        "</memory>\n\n"
    )


# ── Editable grounding (the tool's own CLAUDE.md) ─────────────────────────────
# A human-curated markdown file the user can edit without touching Python. It is
# folded into the SDK system prompt (cwd-independent, so it always applies — the
# repo CLAUDE.md would NOT auto-load, because the agent's cwd is the per-session
# workspace, not this repo).
AGENT_CONTEXT_FILE = pathlib.Path(
    os.environ.get("CLAUDE_WEBUI_AGENT_MD", str(_REPO / "AGENT.md"))
)


def load_agent_context() -> str:
    """Return the tool's own grounding doc (``AGENT.md``), or ``""`` if absent.

    Named ``AGENT.md`` rather than ``CLAUDE.md`` so it is unambiguous (it governs
    the tool, not a project) and committable (the repo gitignores ``CLAUDE.md``).
    The user's own workspace ``CLAUDE.md`` is handled separately, read-only, by
    :func:`discover_workspace_claude_md`.
    """
    try:
        return AGENT_CONTEXT_FILE.read_text(encoding="utf-8").strip()
    except Exception:
        return ""


# Cap on an end-user workspace CLAUDE.md we surface into the system prompt.
_WORKSPACE_CLAUDE_MD_CAP = 6000
_CLAUDE_MD_WALK_UP = 4  # how many parent levels to search from the workspace


def discover_workspace_claude_md(workspace) -> str:
    """Find the CLAUDE.md governing the user's open workspace and return it.

    Mirrors how Claude Code honors a project's CLAUDE.md, but does it ourselves
    (read-only, cwd-independent) so it works even when the agent's working dir
    isn't the project root and without enabling the ``user`` setting source.

    Walks up a few levels from ``workspace`` and returns the FIRST ``CLAUDE.md``
    found, capped. Skips this repo's own CLAUDE.md (already in the system prompt)
    and ``~/.claude/CLAUDE.md`` (the user's private global contract, deliberately
    not loaded here). Returns ``""`` when there's nothing to add.
    """
    try:
        start = pathlib.Path(str(workspace)).resolve()
    except Exception:
        return ""
    if not start.exists():
        return ""
    home_global = (pathlib.Path.home() / ".claude" / "CLAUDE.md").resolve()
    repo_md = (_REPO / "CLAUDE.md").resolve()
    cur = start if start.is_dir() else start.parent
    for _ in range(_CLAUDE_MD_WALK_UP + 1):
        candidate = (cur / "CLAUDE.md").resolve()
        if candidate.is_file() and candidate not in (home_global, repo_md):
            body = _read_capped(candidate, _WORKSPACE_CLAUDE_MD_CAP)
            if body:
                return (
                    "## The user's workspace CLAUDE.md\n"
                    f"Instructions from `{candidate}` — honor them for work in "
                    "this workspace:\n\n" + body
                )
            return ""
        if cur.parent == cur:
            break
        cur = cur.parent
    return ""
