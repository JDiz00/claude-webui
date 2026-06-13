"""Approval allow-rules: "Allow for session" / "Always allow" actually persist.

Unit-level (no live server): exercises rule-key derivation, matching, the
record/consult round trip in api.claude_harness, and persistence to
approval_rules.json via api.agent_memory.
"""
import importlib

import api.agent_memory as mem
import api.claude_harness as harness


def _patch_rules_file(tmp_path, monkeypatch):
    monkeypatch.setattr(mem, "_STATE_DIR", tmp_path)
    monkeypatch.setattr(mem, "APPROVAL_RULES_FILE", tmp_path / "approval_rules.json")


def _fresh_state(monkeypatch):
    monkeypatch.setattr(harness, "_SESSION_ALLOW", {})
    monkeypatch.setattr(harness, "_PERSISTENT_ALLOW", set())


# ── rule key derivation ───────────────────────────────────────────────────────

def test_bash_rule_key_uses_first_token_basename():
    assert harness._approval_rule_key("Bash", {"command": "git status -sb"}) == "Bash:git"
    assert harness._approval_rule_key("Bash", {"command": "/usr/bin/git push"}) == "Bash:git"
    assert harness._approval_rule_key("Bash", {"command": ""}) == ""


def test_write_rule_key_is_directory():
    key = harness._approval_rule_key("Write", {"file_path": "/home/u/proj/src/a.py"})
    assert key == "Write:/home/u/proj/src"


# ── matching semantics ────────────────────────────────────────────────────────

def test_bash_match_is_exact_first_token():
    rules = {"Bash:git"}
    assert harness._matches_allow_rule(rules, "Bash", {"command": "git push --force"})
    assert not harness._matches_allow_rule(rules, "Bash", {"command": "rm -rf /"})
    assert not harness._matches_allow_rule(rules, "Bash", {"command": "gitk"})


def test_write_match_covers_subdirectories_only():
    rules = {"Write:/home/u/proj"}
    assert harness._matches_allow_rule(rules, "Write", {"file_path": "/home/u/proj/deep/b.py"})
    assert not harness._matches_allow_rule(rules, "Write", {"file_path": "/home/u/projx/b.py"})
    assert not harness._matches_allow_rule(rules, "Edit", {"file_path": "/home/u/proj/b.py"})


# ── record / consult round trip ───────────────────────────────────────────────

def test_session_choice_allows_future_matching_calls(tmp_path, monkeypatch):
    _patch_rules_file(tmp_path, monkeypatch)
    _fresh_state(monkeypatch)
    harness._record_allow_rule("sess-1", "session", "Bash", {"command": "git status"})

    assert harness._matches_allow_rule(
        harness._allow_rules_for("sess-1"), "Bash", {"command": "git diff"})
    # Other sessions are NOT covered by a session rule.
    assert not harness._matches_allow_rule(
        harness._allow_rules_for("sess-2"), "Bash", {"command": "git diff"})
    # And nothing was persisted.
    assert mem.load_approval_rules() == []


def test_always_choice_persists_across_reload(tmp_path, monkeypatch):
    _patch_rules_file(tmp_path, monkeypatch)
    _fresh_state(monkeypatch)
    harness._record_allow_rule("sess-1", "always", "Bash", {"command": "git status"})

    # Persisted to disk…
    assert mem.load_approval_rules() == ["Bash:git"]
    # …and applies to every session.
    assert harness._matches_allow_rule(
        harness._allow_rules_for("any-other-session"), "Bash", {"command": "git log"})


def test_clear_rules(tmp_path, monkeypatch):
    _patch_rules_file(tmp_path, monkeypatch)
    _fresh_state(monkeypatch)
    harness._record_allow_rule("s1", "always", "Bash", {"command": "git status"})
    harness._record_allow_rule("s1", "session", "Bash", {"command": "ls -la"})

    listed = harness.list_approval_rules()
    assert listed["always"] == ["Bash:git"]
    assert harness.clear_approval_rules() >= 2
    assert harness.list_approval_rules() == {"always": [], "session": {}}
    assert mem.load_approval_rules() == []
    assert not harness._matches_allow_rule(
        harness._allow_rules_for("s1"), "Bash", {"command": "git log"})


def test_resolve_approval_once_records_no_rule(tmp_path, monkeypatch):
    """A plain 'once' approval must NOT create a standing rule."""
    import asyncio
    _patch_rules_file(tmp_path, monkeypatch)
    _fresh_state(monkeypatch)

    loop = asyncio.new_event_loop()
    try:
        fut = loop.create_future()
        harness._APPROVALS[("s9", "ap1")] = (loop, fut, "Bash", {"command": "git push"})
        assert harness.resolve_approval("s9", "ap1", "once")
        loop.run_until_complete(asyncio.sleep(0))  # let call_soon_threadsafe land
        assert fut.result() == "allow"
    finally:
        loop.close()
    assert harness._allow_rules_for("s9") == set()


def test_resolve_approval_session_choice_records_rule(tmp_path, monkeypatch):
    import asyncio
    _patch_rules_file(tmp_path, monkeypatch)
    _fresh_state(monkeypatch)

    loop = asyncio.new_event_loop()
    try:
        fut = loop.create_future()
        harness._APPROVALS[("s9", "ap2")] = (loop, fut, "Bash", {"command": "pytest -q"})
        assert harness.resolve_approval("s9", "ap2", "session")
        loop.run_until_complete(asyncio.sleep(0))
        assert fut.result() == "allow"
    finally:
        loop.close()
    assert harness._matches_allow_rule(
        harness._allow_rules_for("s9"), "Bash", {"command": "pytest tests/"})
