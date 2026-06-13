"""Plan-mode toggle: the per-turn `plan_mode` flag must reach the SDK as
``permission_mode="plan"`` (and default to ``"default"`` when off).

Mirrors the live path: /api/chat/start -> _start_chat_stream_for_session ->
run_claude_turn -> _async_turn -> ClaudeAgentOptions(permission_mode=...).
We patch the SDK so no real Claude turn runs; we only assert the option wiring.
"""
import asyncio
import sys
import types

import pytest

import api.claude_harness as harness


class _FakeClient:
    """Async context manager that yields no response messages."""

    def __init__(self, *, options=None):
        self.options = options

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def query(self, _text):
        return None

    async def receive_response(self):
        if False:  # pragma: no cover - generator with no yields
            yield None
        return


def _run_turn_capture(monkeypatch, plan_mode):
    """Run one _async_turn with the SDK faked; return the captured options."""
    captured = {}

    def _fake_options(**kwargs):
        captured.update(kwargs)
        return types.SimpleNamespace(**kwargs)

    fake_sdk = types.ModuleType("claude_agent_sdk")
    fake_sdk.ClaudeSDKClient = _FakeClient
    fake_sdk.ClaudeAgentOptions = _fake_options
    fake_sdk.HookMatcher = lambda **kw: ("hook", kw)
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", fake_sdk)

    # _finalize does disk/session work irrelevant to option wiring.
    monkeypatch.setattr(harness, "_finalize", lambda *a, **k: None)

    cancel = asyncio.Event()
    asyncio.run(harness._async_turn(
        "sess-1", "hello", "anthropic/claude-sonnet-4.6", "/tmp",
        "stream-1", lambda *a, **k: None, cancel, False, plan_mode,
    ))
    return captured


def test_plan_mode_on_sets_permission_mode_plan(monkeypatch):
    captured = _run_turn_capture(monkeypatch, plan_mode=True)
    assert captured["permission_mode"] == "plan"


def test_plan_mode_off_defaults(monkeypatch):
    captured = _run_turn_capture(monkeypatch, plan_mode=False)
    assert captured["permission_mode"] == "default"


def test_run_claude_turn_accepts_plan_mode_kwarg():
    """The public entrypoint must accept plan_mode without raising TypeError."""
    import inspect
    sig = inspect.signature(harness.run_claude_turn)
    assert "plan_mode" in sig.parameters
    assert sig.parameters["plan_mode"].default is False
