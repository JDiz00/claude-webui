"""
Workspace default activation: sessions created without an explicit workspace
inherit the last-used workspace instead of landing in the dead "No workspace"
state (Files/Git/Terminal tabs disabled).

Backend half of the "dead workspace chip" fix; the frontend half (the
promptWorkspacePath silent-return) is exercised by browser_smoke.
"""
import json
import pathlib
import urllib.error
import urllib.request

from tests._pytest_port import BASE, TEST_STATE_DIR


def _post(path, body=None):
    data = json.dumps(body or {}).encode()
    req = urllib.request.Request(BASE + path, data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read()), r.status
    except urllib.error.HTTPError as e:
        return json.loads(e.read()), e.code


def _delete_session(sid):
    _post("/api/session/delete", {"session_id": sid})


def test_session_new_inherits_last_workspace():
    """POST /api/session/new with no workspace inherits the last-used one."""
    ws = pathlib.Path(TEST_STATE_DIR) / "test-default-ws"
    ws.mkdir(parents=True, exist_ok=True)
    created = []
    try:
        # Arrange: make `ws` the last-used workspace via an explicit session
        # plus a session/update (which calls set_last_workspace).
        d, status = _post("/api/session/new", {"workspace": str(ws)})
        assert status == 200, d
        created.append(d["session"]["session_id"])
        d2, status2 = _post("/api/session/update", {
            "session_id": created[0], "workspace": str(ws),
        })
        assert status2 == 200, d2

        # Act: create a session with NO workspace in the body.
        d3, status3 = _post("/api/session/new", {})
        assert status3 == 200, d3
        created.append(d3["session"]["session_id"])

        # Assert: the new session has a non-null workspace (the inherited one),
        # so the workspace panel activates instead of "No workspace".
        got = d3["session"].get("workspace")
        assert got, "session/new without workspace should inherit last workspace"
        assert pathlib.Path(got).resolve() == ws.resolve()
    finally:
        for sid in created:
            _delete_session(sid)


def test_session_new_explicit_workspace_still_wins():
    """An explicit workspace in the request body is never overridden."""
    ws = pathlib.Path(TEST_STATE_DIR) / "test-explicit-ws"
    ws.mkdir(parents=True, exist_ok=True)
    created = []
    try:
        d, status = _post("/api/session/new", {"workspace": str(ws)})
        assert status == 200, d
        created.append(d["session"]["session_id"])
        got = d["session"].get("workspace")
        assert got and pathlib.Path(got).resolve() == ws.resolve()
    finally:
        for sid in created:
            _delete_session(sid)
