"""YOLO / dangerously-skip-permissions for the Claude harness.

When a session is in YOLO, the PreToolUse gate must auto-approve GATED tools
(Write/Edit/Bash) with NO prompt — the WebUI equivalent of
--dangerously-skip-permissions. Previously this was a dead stub (the Hermes
tools.approval module is absent), so it never skipped anything.
"""
import asyncio

import pytest

import api.claude_harness as harness


def teardown_function(_):
    with harness._YOLO_LOCK:
        harness._YOLO_SESSIONS.clear()


def test_yolo_toggle_roundtrip():
    assert harness.is_session_yolo_enabled("s1") is False
    harness.set_session_yolo("s1", True)
    assert harness.is_session_yolo_enabled("s1") is True
    harness.set_session_yolo("s1", False)
    assert harness.is_session_yolo_enabled("s1") is False


def test_yolo_is_per_session():
    harness.set_session_yolo("a", True)
    assert harness.is_session_yolo_enabled("a") is True
    assert harness.is_session_yolo_enabled("b") is False


def _run_hook(session_id, tool_name):
    """Invoke the PreToolUse hook once and return its decision dict."""
    loop = asyncio.new_event_loop()
    try:
        hook = harness._make_pretool_hook(session_id, lambda *a, **k: None, loop,
                                          cancel_event=__import__("threading").Event())
        return loop.run_until_complete(
            hook({"tool_name": tool_name, "tool_input": {"command": "ls"}}, "tid", None))
    finally:
        loop.close()


def test_yolo_auto_approves_gated_tool_without_prompt():
    harness.set_session_yolo("ses", True)
    out = _run_hook("ses", "Bash")
    assert out["hookSpecificOutput"]["permissionDecision"] == "allow"
    # Auto-approved → no pending approval was ever registered.
    assert not any(k[0] == "ses" for k in harness._APPROVALS)


def test_non_yolo_gated_tool_registers_a_pending_approval():
    # Without YOLO, the hook parks on a Future (we don't resolve it here); it
    # should register a pending approval. Run it briefly then cancel.
    loop = asyncio.new_event_loop()
    cancel = __import__("threading").Event()
    hook = harness._make_pretool_hook("ses2", lambda *a, **k: None, loop, cancel)
    task = loop.create_task(hook({"tool_name": "Bash", "tool_input": {"command": "ls"}}, "tid", None))
    loop.run_until_complete(asyncio.sleep(0.05))
    assert any(k[0] == "ses2" for k in harness._APPROVALS)
    # Unblock via cancel so the task can finish, then clean up.
    cancel.set()
    loop.run_until_complete(asyncio.sleep(0.3))
    task.cancel()
    loop.close()
    with harness._APPROVALS_LOCK:
        for k in [k for k in harness._APPROVALS if k[0] == "ses2"]:
            harness._APPROVALS.pop(k, None)


def test_resolve_all_approvals_clears_pending(monkeypatch):
    # Register two fake pending approvals for a session and resolve them all.
    loop = asyncio.new_event_loop()
    f1, f2 = loop.create_future(), loop.create_future()
    with harness._APPROVALS_LOCK:
        harness._APPROVALS[("sx", "a1")] = (loop, f1)
        harness._APPROVALS[("sx", "a2")] = (loop, f2)
    n = harness.resolve_all_approvals("sx", "allow")
    loop.run_until_complete(asyncio.sleep(0))
    assert n == 2
    assert f1.result() == "allow" and f2.result() == "allow"
    loop.close()
