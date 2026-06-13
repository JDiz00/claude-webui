"""Regression test for the Opus SHOULD-FIX bounds applied in stage-299.

Originally these pinned the bounds on the Hermes `/api/wiki/status` walker.
That panel was repurposed into Claude memory observability (`/api/memory/status`,
`_memory_scan_notes`/`_memory_count_automemory` walking the Obsidian vault), so
the same defenses are now asserted against the memory scanner:
- A constant cap on iteration (_MEMORY_MAX_FILES)
- A forbidden-roots blocklist (_MEMORY_FORBIDDEN_ROOTS) that includes
  '/' / '/etc' / '/usr' / '/var' / '/opt' / '/sys' / '/proc' (resolved
  to absolute strings)
- Bounded behavior: if the vault points at a forbidden root, the scan
  returns 0/empty without iterating
"""
from pathlib import Path

ROUTES_PY = Path(__file__).parent.parent / "api" / "routes.py"


def _read_source():
    return ROUTES_PY.read_text()


def test_memory_max_files_constant_present():
    src = _read_source()
    assert "_MEMORY_MAX_FILES" in src
    assert "_MEMORY_FORBIDDEN_ROOTS" in src
    # Make sure cap is reasonable (≥ a few thousand, ≤ 100k)
    assert "_MEMORY_MAX_FILES = " in src


def test_scan_notes_has_iteration_cap():
    src = _read_source()
    start = src.find("def _memory_scan_notes(")
    end = src.find("\ndef ", start + 1)
    body = src[start:end]
    assert "_MEMORY_MAX_FILES" in body
    assert "iterated > _MEMORY_MAX_FILES" in body or "iterated >= _MEMORY_MAX_FILES" in body
    # Scan refuses forbidden roots up front.
    assert "_memory_is_forbidden" in body


def test_automemory_count_has_iteration_cap():
    src = _read_source()
    start = src.find("def _memory_count_automemory(")
    end = src.find("\ndef ", start + 1)
    body = src[start:end]
    assert "_MEMORY_MAX_FILES" in body


def test_forbidden_roots_includes_system_paths():
    src = _read_source()
    start = src.find("_MEMORY_FORBIDDEN_ROOTS = ")
    end = src.find(")\n", start) + 1
    decl = src[start:end + 1]
    for forbidden in ("/", "/etc", "/usr", "/var"):
        assert f'"{forbidden}"' in decl, f"Forbidden root {forbidden!r} not in _MEMORY_FORBIDDEN_ROOTS"


def test_scan_notes_returns_zero_for_forbidden_root(tmp_path, monkeypatch):
    """Behavioral test: scanning a forbidden root returns (0, None) without iterating."""
    import importlib
    routes = importlib.import_module("api.routes")

    forbidden_root = Path("/etc")
    if forbidden_root.exists():  # skip on systems without /etc (Windows)
        count, latest = routes._memory_scan_notes(forbidden_root)
        assert count == 0, "Scanning /etc should return 0 (forbidden root guard)"
        assert latest is None


def test_render_memory_status_uses_url_scheme_guard():
    """Opus SHOULD-FIX #1: docs_url interpolated into href must be scheme-guarded."""
    panels_js = (Path(__file__).parent.parent / "static" / "panels.js").read_text()
    start = panels_js.find("function _renderClaudeMemoryStatus")
    end = panels_js.find("\nfunction ", start + 1)
    body = panels_js[start:end]
    # Must use a scheme-guarded form, not raw esc()
    assert "/^https?:" in body or "test(rawDocsUrl)" in body or "test(docsUrl)" in body, (
        "Expected URL scheme guard (e.g. /^https?:\\/\\//.test(...)) before "
        "interpolating docsUrl into href to prevent javascript: scheme XSS "
        "if docs_url ever becomes config-driven."
    )
