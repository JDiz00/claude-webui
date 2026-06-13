"""Quick-delete (hover ✕) on session rows with a deferred-delete undo window.

Static-asset assertions in the repo's UI-test convention: the feature lives in
plain browser globals (sessions.js / ui.js) that can't be `require()`d under
node, so we assert the wiring is present and the bundle still parses.
"""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SESSIONS_JS = (ROOT / "static" / "sessions.js").read_text(encoding="utf-8")
UI_JS = (ROOT / "static" / "ui.js").read_text(encoding="utf-8")
STYLE_CSS = (ROOT / "static" / "style.css").read_text(encoding="utf-8")
I18N_JS = (ROOT / "static" / "i18n.js").read_text(encoding="utf-8")
NODE = shutil.which("node")


def test_quick_delete_button_rendered_in_row():
    # A hover-revealed ✕ button is appended to each row's .session-actions,
    # before the kebab trigger, and wired to quickDeleteSession.
    assert "session-quick-delete" in SESSIONS_JS
    assert "quickDeleteSession(s.session_id)" in SESSIONS_JS
    assert "li('x',14)" in SESSIONS_JS


def test_quick_delete_uses_deferred_delete_with_undo():
    # Optimistic hide + timer-deferred server delete + client-side undo restore.
    assert "function quickDeleteSession" in SESSIONS_JS
    assert "function _undoQuickDelete" in SESSIONS_JS
    assert "async function _commitQuickDelete" in SESSIONS_JS
    assert "_optimisticallyRemoveSessionFromList(sid)" in SESSIONS_JS
    assert "SESSION_UNDO_MS" in SESSIONS_JS
    # The real DELETE must only fire from the commit path, not on click.
    assert "'/api/session/delete'" in SESSIONS_JS


def test_active_session_switch_helper_is_shared():
    # Extracted so confirm-delete and quick-delete behave identically when the
    # currently-open conversation is the one removed.
    assert "async function _switchAwayFromDeletedSession" in SESSIONS_JS
    assert SESSIONS_JS.count("_switchAwayFromDeletedSession()") >= 2


def test_undo_toast_helpers_present():
    assert "function showUndoToast" in UI_JS
    assert "function hideUndoToast" in UI_JS
    assert "undo-toast-btn" in UI_JS


def test_quick_delete_styles_present():
    assert ".session-quick-delete" in STYLE_CSS
    assert ".undo-toast" in STYLE_CSS
    # ✕ turns red on hover via the error token.
    assert "var(--error)" in STYLE_CSS


def test_undo_i18n_keys_present():
    assert "session_delete_undo:" in I18N_JS
    assert "session_delete_undone:" in I18N_JS


@pytest.mark.parametrize("rel", ["static/sessions.js", "static/ui.js", "static/i18n.js"])
def test_bundle_parses(rel):
    if NODE is None:
        pytest.skip("node not on PATH")
    result = subprocess.run(
        [NODE, "--check", str(ROOT / rel)],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
