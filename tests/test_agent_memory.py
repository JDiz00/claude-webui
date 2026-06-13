"""Memory + grounding for the WebUI agent harness (api/agent_memory.py).

Covers the two layers added to fix the "doesn't remember / doesn't know its
capabilities" gap:
  * persistent SDK resume map (survives restarts),
  * first-turn memory preamble injection + the editable AGENT_CONTEXT grounding,
  * the harness wiring that actually puts the preamble onto the SDK query.

The harness tests fake the SDK exactly like test_plan_mode.py — no real Claude
turn runs; we assert what reaches ``client.query`` / ``ClaudeAgentOptions``.
"""
import asyncio
import importlib
import sys
import types

import pytest

import api.agent_memory as mem
import api.claude_harness as harness


# ── agent_memory unit tests ───────────────────────────────────────────────────

def test_save_then_load_sessions_roundtrips(tmp_path, monkeypatch):
    # Arrange: point the state file at a temp dir.
    sessions_file = tmp_path / "sdk_sessions.json"
    monkeypatch.setattr(mem, "_STATE_DIR", tmp_path)
    monkeypatch.setattr(mem, "SESSIONS_FILE", sessions_file)

    # Act
    mem.save_sessions({"sess-a": "sdk-1", "sess-b": "sdk-2"})
    loaded = mem.load_sessions()

    # Assert
    assert loaded == {"sess-a": "sdk-1", "sess-b": "sdk-2"}


def test_load_sessions_returns_empty_when_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(mem, "SESSIONS_FILE", tmp_path / "nope.json")
    assert mem.load_sessions() == {}


def test_load_sessions_survives_corrupt_file(tmp_path, monkeypatch):
    bad = tmp_path / "sdk_sessions.json"
    bad.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(mem, "SESSIONS_FILE", bad)
    assert mem.load_sessions() == {}


def test_build_memory_preamble_includes_readable_sources(tmp_path, monkeypatch):
    now = tmp_path / "now.md"
    now.write_text("## working on the harness", encoding="utf-8")
    idx = tmp_path / "MEMORY.md"
    idx.write_text("- [Project X] notes", encoding="utf-8")
    monkeypatch.setattr(mem, "_MEMORY_SOURCES", (
        ("Right now", now, 1500),
        ("Project memory index", idx, 4000),
    ))

    out = mem.build_memory_preamble()

    assert "<memory>" in out and "</memory>" in out
    assert "working on the harness" in out
    assert "Project X" in out
    # Framed as context, not a user instruction.
    assert "NOT a new instruction" in out


def test_build_memory_preamble_empty_when_no_sources(tmp_path, monkeypatch):
    monkeypatch.setattr(mem, "_MEMORY_SOURCES", (
        ("Right now", tmp_path / "absent.md", 1500),
    ))
    assert mem.build_memory_preamble() == ""


def test_build_memory_preamble_caps_long_source(tmp_path, monkeypatch):
    big = tmp_path / "recent.md"
    big.write_text("x" * 9000, encoding="utf-8")
    monkeypatch.setattr(mem, "_MEMORY_SOURCES", (("Recent", big, 3000),))

    out = mem.build_memory_preamble()

    assert "truncated" in out
    # The 9000-char body is capped to its 3000-char limit (header text may add a
    # stray "x", e.g. in the word "context", so allow a small margin).
    assert out.count("x") <= 3005


def test_load_agent_context_reads_file(tmp_path, monkeypatch):
    f = tmp_path / "CLAUDE.md"
    f.write_text("# Be a great peer", encoding="utf-8")
    monkeypatch.setattr(mem, "AGENT_CONTEXT_FILE", f)
    assert "great peer" in mem.load_agent_context()


def test_load_agent_context_empty_when_absent(tmp_path, monkeypatch):
    monkeypatch.setattr(mem, "AGENT_CONTEXT_FILE", tmp_path / "absent.md")
    assert mem.load_agent_context() == ""


# ── workspace CLAUDE.md discovery ──────────────────────────────────────────────

def test_discover_workspace_claude_md_finds_in_dir(tmp_path):
    ws = tmp_path / "proj"
    ws.mkdir()
    (ws / "CLAUDE.md").write_text("Use 2-space indent here.", encoding="utf-8")
    out = mem.discover_workspace_claude_md(ws)
    assert "2-space indent" in out
    assert "workspace CLAUDE.md" in out


def test_discover_workspace_claude_md_walks_up(tmp_path):
    root = tmp_path / "proj"
    sub = root / "src" / "deep"
    sub.mkdir(parents=True)
    (root / "CLAUDE.md").write_text("project root rules", encoding="utf-8")
    out = mem.discover_workspace_claude_md(sub)
    assert "project root rules" in out


def test_discover_workspace_claude_md_absent(tmp_path):
    ws = tmp_path / "empty"
    ws.mkdir()
    assert mem.discover_workspace_claude_md(ws) == ""


def test_discover_workspace_claude_md_skips_global_and_repo(tmp_path, monkeypatch):
    # A workspace whose walk-up would hit the repo's own CLAUDE.md must not echo it.
    fake_repo = tmp_path / "repo"
    fake_repo.mkdir()
    (fake_repo / "CLAUDE.md").write_text("REPO_OWN_GROUNDING", encoding="utf-8")
    monkeypatch.setattr(mem, "_REPO", fake_repo)
    ws = fake_repo / "workspace"
    ws.mkdir()
    # No CLAUDE.md in ws; walking up reaches the repo's — which must be skipped.
    assert mem.discover_workspace_claude_md(ws) == ""


# ── grounding: AGENT_CONTEXT folds into the system prompt ──────────────────────

def test_system_prompt_includes_agent_context(tmp_path, monkeypatch):
    f = tmp_path / "CLAUDE.md"
    f.write_text("SENTINEL_CONTEXT_LINE", encoding="utf-8")
    monkeypatch.setattr(mem, "AGENT_CONTEXT_FILE", f)

    sp = harness._build_system_prompt()

    assert sp["preset"] == "claude_code"
    assert "SENTINEL_CONTEXT_LINE" in sp["append"]
    # Code-owned tool facts are still present.
    assert "mcp__google" in sp["append"]


def test_system_prompt_includes_workspace_claude_md(tmp_path, monkeypatch):
    monkeypatch.setattr(mem, "AGENT_CONTEXT_FILE", tmp_path / "none.md")  # no repo grounding
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "CLAUDE.md").write_text("WORKSPACE_RULE_42", encoding="utf-8")

    sp = harness._build_system_prompt(ws)

    assert "WORKSPACE_RULE_42" in sp["append"]


# ── harness wiring: preamble reaches the SDK query ─────────────────────────────

class _CapturingClient:
    """Async ctx-manager that records the query text + options, yields nothing."""
    last_query = None
    last_options = None

    def __init__(self, *, options=None):
        self.options = options
        _CapturingClient.last_options = options

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def query(self, text):
        _CapturingClient.last_query = text

    async def receive_response(self):
        if False:  # pragma: no cover - empty async generator
            yield None
        return


def _run_turn(monkeypatch, *, session_id, ephemeral):
    fake_sdk = types.ModuleType("claude_agent_sdk")
    fake_sdk.ClaudeSDKClient = _CapturingClient
    fake_sdk.ClaudeAgentOptions = lambda **kw: types.SimpleNamespace(**kw)
    fake_sdk.HookMatcher = lambda **kw: ("hook", kw)
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", fake_sdk)
    monkeypatch.setattr(harness, "_finalize", lambda *a, **k: None)
    monkeypatch.setattr(harness, "build_memory_preamble", lambda workspace=None: "<memory>PREAMBLE</memory>\n\n")

    _CapturingClient.last_query = None
    cancel = asyncio.Event()
    asyncio.run(harness._async_turn(
        session_id, "hello world", "claude-sonnet-4-6", "/tmp",
        "stream-x", lambda *a, **k: None, cancel, ephemeral,
    ))
    return _CapturingClient.last_query


def test_fresh_conversation_gets_memory_preamble(monkeypatch):
    monkeypatch.setattr(harness, "_SDK_SESSIONS", {})
    q = _run_turn(monkeypatch, session_id="brand-new", ephemeral=False)
    assert q.startswith("<memory>PREAMBLE</memory>")
    assert q.endswith("hello world")


def test_resumed_conversation_skips_preamble(monkeypatch):
    monkeypatch.setattr(harness, "_SDK_SESSIONS", {"resumed": "sdk-99"})
    q = _run_turn(monkeypatch, session_id="resumed", ephemeral=False)
    assert q == "hello world"


def test_ephemeral_run_skips_preamble(monkeypatch):
    monkeypatch.setattr(harness, "_SDK_SESSIONS", {})
    q = _run_turn(monkeypatch, session_id="btw-1", ephemeral=True)
    assert q == "hello world"


# ── SAFETY: skills come via plugin, NOT user settings ─────────────────────────

def test_options_never_load_user_settings(monkeypatch):
    """The turn must load NO settings.json from disk (setting_sources == []).
    Anything else risks pulling the user's hooks (GateGuard/ingest-gate touch
    memory) — including "project" when the workspace is the home dir, where
    <cwd>/.claude resolves to the user's global ~/.claude/settings.json."""
    monkeypatch.setattr(harness, "_SDK_SESSIONS", {})
    _run_turn(monkeypatch, session_id="safety", ephemeral=False)
    opts = _CapturingClient.last_options
    assert opts.setting_sources == []
    assert "user" not in (opts.setting_sources or [])
    assert "project" not in (opts.setting_sources or [])


def test_options_wire_plugin_and_skills(monkeypatch):
    """When the plugin is present, skills are enabled via plugins + skills='all'
    (the Skill tool path) rather than via setting_sources."""
    monkeypatch.setattr(harness, "_SDK_SESSIONS", {})
    monkeypatch.setattr(harness, "PLUGINS", [{"type": "local", "path": "/x/agent_plugin"}])
    monkeypatch.setattr(harness, "SKILLS", "all")
    _run_turn(monkeypatch, session_id="skills", ephemeral=False)
    opts = _CapturingClient.last_options
    assert opts.skills == "all"
    assert opts.plugins == [{"type": "local", "path": "/x/agent_plugin"}]


def test_plugin_constants_are_wired_when_bundle_present():
    """The real repo ships the agent_plugin bundle, so PLUGINS is populated and
    SKILLS is enabled (regression guard against accidentally dropping either)."""
    assert harness.PLUGINS, "agent_plugin bundle not discovered"
    assert harness.SKILLS == "all"


# ── Vault project-index injection (Items 2: phone-WebUI upgrade) ──────────────

def _manifest(tmp_path, projects):
    import json as _json
    mf = tmp_path / "projects-manifest.json"
    mf.write_text(_json.dumps({"projects": projects}), encoding="utf-8")
    return mf


def test_project_index_for_workspace_matches_and_caps(tmp_path, monkeypatch):
    # Arrange: fake manifest + fake vault index for slug "demo-proj".
    proj_root = tmp_path / "code" / "demo"
    (proj_root / "sub").mkdir(parents=True)
    mf = _manifest(tmp_path, [{"slug": "demo-proj", "path": str(proj_root)}])
    vault = tmp_path / "vault"
    idx_dir = vault / "Projects" / "demo-proj"
    idx_dir.mkdir(parents=True)
    (idx_dir / "index.md").write_text("---\nstatus: active\n---\n" + "x" * 5000,
                                      encoding="utf-8")
    monkeypatch.setattr(mem, "_PROJECTS_MANIFEST", mf)
    monkeypatch.setattr(mem, "_VAULT_ROOT", vault)

    # Act: workspace is a SUBDIR of the project root (longest-prefix match).
    section = mem.project_index_for_workspace(proj_root / "sub")

    # Assert
    assert "Project notes (demo-proj)" in section
    assert "status: active" in section
    assert len(section) < 2600  # capped at _PROJECT_INDEX_CAP + framing


def test_project_index_unknown_workspace_is_empty(tmp_path, monkeypatch):
    mf = _manifest(tmp_path, [{"slug": "demo-proj", "path": str(tmp_path / "elsewhere")}])
    monkeypatch.setattr(mem, "_PROJECTS_MANIFEST", mf)
    monkeypatch.setattr(mem, "_VAULT_ROOT", tmp_path / "vault")
    assert mem.project_index_for_workspace(tmp_path / "unrelated") == ""


def test_project_index_missing_manifest_is_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(mem, "_PROJECTS_MANIFEST", tmp_path / "nope.json")
    monkeypatch.setattr(mem, "_VAULT_ROOT", tmp_path / "vault")
    assert mem.project_index_for_workspace(tmp_path) == ""


def test_build_memory_preamble_includes_project_section(tmp_path, monkeypatch):
    # No .remember/MEMORY.md sources; only the project section should appear.
    monkeypatch.setattr(mem, "_MEMORY_SOURCES", ())
    proj_root = tmp_path / "proj"
    proj_root.mkdir()
    mf = _manifest(tmp_path, [{"slug": "p1", "path": str(proj_root)}])
    vault = tmp_path / "vault"
    (vault / "Projects" / "p1").mkdir(parents=True)
    (vault / "Projects" / "p1" / "index.md").write_text("purpose: testing",
                                                        encoding="utf-8")
    monkeypatch.setattr(mem, "_PROJECTS_MANIFEST", mf)
    monkeypatch.setattr(mem, "_VAULT_ROOT", vault)

    out = mem.build_memory_preamble(proj_root)
    assert "<memory>" in out and "Project notes (p1)" in out

    # And without a workspace, nothing → empty preamble.
    assert mem.build_memory_preamble(None) == ""
