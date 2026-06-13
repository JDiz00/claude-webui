"""True mid-turn steering for the Claude harness.

Steering injects a user's message into a RUNNING turn (via the SDK's
client.query()) without cancelling it — verified empirically that the SDK
absorbs it into the same turn. These tests cover the three backend pieces:
  * submit_steer() — the cross-thread entry point /api/chat/steer calls,
  * the in-turn pump that injects a queued steer into client.query(),
  * _finalize() persisting steers as user messages so they survive reload.
SDK is faked (no real turn), mirroring tests/test_plan_mode.py.
"""
import asyncio
import sys
import types

import pytest

import api.claude_harness as harness


# ── submit_steer (the cross-thread entry point) ───────────────────────────────

def test_submit_steer_false_when_no_active_turn():
    assert harness.submit_steer("no-such-session", "hi") is False


def test_submit_steer_false_on_empty_text():
    assert harness.submit_steer("whatever", "   ") is False


def test_submit_steer_pushes_to_registered_queue():
    async def run():
        loop = asyncio.get_event_loop()
        q: asyncio.Queue = asyncio.Queue()
        with harness._STEER_LOCK:
            harness._STEER["sess"] = (loop, q)
        try:
            assert harness.submit_steer("sess", "hello steer") is True
            await asyncio.sleep(0)  # let call_soon_threadsafe run
            assert q.get_nowait() == "hello steer"
        finally:
            with harness._STEER_LOCK:
                harness._STEER.pop("sess", None)

    asyncio.run(run())


# ── _finalize persists steers as user messages ────────────────────────────────

class _FakeSession:
    def __init__(self):
        self.messages = []
        self.input_tokens = self.output_tokens = 0
        self.cache_read_tokens = self.cache_write_tokens = 0
        self.estimated_cost = 0.0
        self.pending_user_message = None
        self.pending_attachments = []
        self.active_stream_id = "x"

    def compact(self):
        return {}

    def save(self):
        pass


def test_finalize_persists_steered_messages(monkeypatch):
    s = _FakeSession()
    monkeypatch.setattr(harness, "_SDK_SESSIONS", {})
    import api.models as models
    import api.helpers as helpers
    monkeypatch.setattr(models, "get_session", lambda sid: s)
    monkeypatch.setattr(helpers, "redact_session_data", lambda d: d)

    harness._finalize(
        "sess", "original prompt", "the answer", [], {}, 0.0, [], None, False,
        lambda e, d: None, cancelled=False, steered_texts=["steer A", "steer B"],
    )

    rows = [(m["role"], m.get("content"), m.get("steered")) for m in s.messages]
    assert ("user", "original prompt", None) in rows
    assert ("user", "steer A", True) in rows
    assert ("user", "steer B", True) in rows
    assert any(r == "assistant" for r, _, _ in rows)
    # Steers come after the original prompt, before the assistant reply.
    assert rows.index(("user", "steer A", True)) < next(
        i for i, (r, _, _) in enumerate(rows) if r == "assistant")


# ── the in-turn pump injects a steer into the live client.query() ─────────────

def test_steer_pump_injects_into_running_turn(monkeypatch):
    captured: dict = {"queries": []}

    class _Client:
        def __init__(self, *, options=None):
            self.options = options

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def query(self, text):
            captured["queries"].append(text)

        async def receive_response(self):
            # Mid-turn: simulate a steer arriving from /api/chat/steer (another
            # thread), then yield control so the pump task can inject it.
            await asyncio.sleep(0)
            harness.submit_steer("sess-pump", "MID_STEER")
            for _ in range(8):
                await asyncio.sleep(0)
            return
            yield  # pragma: no cover - make this an async generator

    fake = types.ModuleType("claude_agent_sdk")
    fake.ClaudeSDKClient = _Client
    fake.ClaudeAgentOptions = lambda **kw: types.SimpleNamespace(**kw)
    fake.HookMatcher = lambda **kw: ("hook", kw)
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", fake)
    monkeypatch.setattr(harness, "_SDK_SESSIONS", {})

    fin: dict = {}
    monkeypatch.setattr(harness, "_finalize", lambda *a, **k: fin.update(k))

    cancel = asyncio.Event()
    asyncio.run(harness._async_turn(
        "sess-pump", "hello", "claude-sonnet-4-6", "/tmp", "stream-p",
        lambda *a, **k: None, cancel, False,
    ))

    qs = captured["queries"]
    assert qs and "hello" in qs[0]          # the original prompt was sent
    assert "MID_STEER" in qs                # the steer was injected mid-turn
    assert fin.get("steered_texts") == ["MID_STEER"]
    # Registry is cleaned up after the turn.
    assert "sess-pump" not in harness._STEER


def test_steer_registry_cleaned_up_when_not_ephemeral(monkeypatch):
    # A bare turn with no steer should still register then unregister cleanly.
    class _Client:
        def __init__(self, *, options=None): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *exc): return False
        async def query(self, text): pass
        async def receive_response(self):
            if False:  # pragma: no cover
                yield None
            return

    fake = types.ModuleType("claude_agent_sdk")
    fake.ClaudeSDKClient = _Client
    fake.ClaudeAgentOptions = lambda **kw: types.SimpleNamespace(**kw)
    fake.HookMatcher = lambda **kw: ("hook", kw)
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", fake)
    monkeypatch.setattr(harness, "_SDK_SESSIONS", {})
    monkeypatch.setattr(harness, "_finalize", lambda *a, **k: None)

    cancel = asyncio.Event()
    asyncio.run(harness._async_turn(
        "sess-clean", "hi", "claude-sonnet-4-6", "/tmp", "stream-c",
        lambda *a, **k: None, cancel, False,
    ))
    assert "sess-clean" not in harness._STEER
