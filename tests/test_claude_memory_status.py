from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse
from unittest.mock import patch


REPO = Path(__file__).resolve().parents[1]


def _write(path: Path, text: str = "# Synthetic\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _synthetic_vault(tmp_path: Path) -> Path:
    """Build a vault that mirrors the real ~/my-vault shape."""
    vault = tmp_path / "my-vault"
    _write(vault / "AGENTS.md", "# Agents\n## Secret project name\n- Details stay private\n")
    _write(vault / "Projects" / "alpha" / "index.md", "# Alpha\nSensitive body text must not ship.\n")
    _write(vault / "Projects" / "beta" / "index.md", "# Beta\nMore private text\n")
    _write(vault / "Projects" / "gamma" / "notes.md", "# No index here, not a counted project\n")
    # Graph output must NOT be counted as a note, but its summary IS parsed.
    _write(
        vault / "graphify-out" / "GRAPH_REPORT.md",
        "# Graph Report\n## Summary\n- 59 nodes · 72 edges · 13 communities detected\n",
    )
    # graphify wiki: index links to a real article and a missing one.
    _write(
        vault / "graphify-out" / "wiki" / "index.md",
        "# Knowledge Graph Index\n\n- [[Alpha Topic]]\n- [[Missing One]]\n",
    )
    _write(
        vault / "graphify-out" / "wiki" / "Alpha_Topic.md",
        "# Alpha Topic\n\n**bold** and `code` here.\n",
    )
    # Dot-dirs are ignored.
    _write(vault / ".obsidian" / "workspace.md", "hidden\n")
    return vault


def test_memory_status_reads_synthetic_vault_without_exposing_content(tmp_path, monkeypatch):
    """Status summarizes counts/graph/mtime without leaking note bodies or paths."""
    import api.routes as routes

    vault = _synthetic_vault(tmp_path)
    monkeypatch.setenv("MEMORY_VAULT_PATH", str(vault))
    monkeypatch.setenv("HOME", str(tmp_path))  # isolate auto-memory from the real home
    _write(tmp_path / ".claude" / "projects" / "proj" / "memory" / "MEMORY.md", "index\n")
    _write(tmp_path / ".claude" / "projects" / "proj" / "memory" / "fact.md", "a fact\n")

    status = routes._build_claude_memory_status()

    assert status["available"] is True
    assert status["enabled"] is True
    assert status["status"] == "ready"
    # AGENTS.md + 2 project index.md + 1 gamma/notes.md = 4 notes; graph + dotdir excluded.
    assert status["note_count"] == 4
    assert status["project_count"] == 2          # alpha + beta have index.md; gamma does not
    assert status["automemory_count"] == 2
    assert status["graph_available"] is True
    assert status["graph_nodes"] == 59
    assert status["graph_edges"] == 72
    assert status["graph_communities"] == 13
    assert status["wiki_available"] is True
    assert status["last_updated"] is not None
    assert status["docs_url"] == "https://docs.claude.com/en/docs/claude-code"

    serialized = repr(status)
    assert "Sensitive body text" not in serialized
    assert "Secret project name" not in serialized
    assert str(vault) not in serialized          # no absolute path leakage


def test_memory_status_reports_unavailable_when_vault_missing(tmp_path, monkeypatch):
    import api.routes as routes

    missing = tmp_path / "does-not-exist"
    monkeypatch.setenv("MEMORY_VAULT_PATH", str(missing))

    status = routes._build_claude_memory_status()

    assert status["available"] is False
    assert status["enabled"] is False
    assert status["note_count"] == 0
    assert status["project_count"] == 0
    assert status["graph_available"] is False
    assert status["wiki_available"] is False
    assert status["last_updated"] is None
    assert status["status"] == "missing"
    assert status["docs_url"] == "https://docs.claude.com/en/docs/claude-code"


def test_empty_vault_reports_empty(tmp_path, monkeypatch):
    import api.routes as routes

    vault = tmp_path / "my-vault"
    vault.mkdir(parents=True)
    monkeypatch.setenv("MEMORY_VAULT_PATH", str(vault))

    status = routes._build_claude_memory_status()

    assert status["available"] is True
    assert status["status"] == "empty"
    assert status["note_count"] == 0


def test_api_memory_status_route_and_wiki_alias_are_registered(tmp_path, monkeypatch):
    import api.routes as routes

    vault = tmp_path / "my-vault"
    _write(vault / "note.md")
    monkeypatch.setenv("MEMORY_VAULT_PATH", str(vault))

    for path in ("/api/memory/status", "/api/wiki/status"):
        captured = {}

        def fake_j(handler, payload, status=200, extra_headers=None):
            captured["status"] = status
            captured["payload"] = payload

        with patch("api.routes.j", side_effect=fake_j):
            handled = routes.handle_get(SimpleNamespace(), urlparse(path))

        assert handled is True, path
        assert captured["status"] == 200, path
        assert captured["payload"]["note_count"] == 1, path
        assert captured["payload"]["docs_url"].endswith("/claude-code"), path


def test_insights_panel_fetches_and_renders_memory_status_card():
    panels_src = (REPO / "static" / "panels.js").read_text(encoding="utf-8")
    index_src = (REPO / "static" / "index.html").read_text(encoding="utf-8")
    style_src = (REPO / "static" / "style.css").read_text(encoding="utf-8")

    assert "api('/api/memory/status')" in panels_src
    assert "function _renderClaudeMemoryStatus" in panels_src
    assert "claudeMemoryStatusCard" in index_src
    assert "wiki-status-card" in style_src          # styling reused
    # In-app wiki link, shown only when wiki_available.
    assert "/api/memory/wiki" in panels_src
    assert "status.wiki_available" in panels_src
    # No Hermes leftovers in the repurposed card / docs links.
    assert "_renderLlmWikiStatus" not in panels_src
    assert "hermes-agent.nousresearch.com" not in panels_src
    assert "nesquena/hermes-webui" not in panels_src


def test_wiki_viewer_renders_index_with_resolved_and_dead_links(tmp_path, monkeypatch):
    import api.routes as routes

    vault = _synthetic_vault(tmp_path)
    monkeypatch.setenv("MEMORY_VAULT_PATH", str(vault))

    captured = {}

    def fake_t(handler, payload, status=200, content_type="text/plain; charset=utf-8"):
        captured["status"] = status
        captured["payload"] = payload
        captured["content_type"] = content_type

    with patch("api.routes.t", side_effect=fake_t):
        handled = routes.handle_get(SimpleNamespace(), urlparse("/api/memory/wiki"))

    assert handled is True
    assert captured["status"] == 200
    assert "text/html" in captured["content_type"]
    html = captured["payload"]
    # Real article link resolved to a query param; missing one is a dead span.
    assert 'href="/api/memory/wiki?article=Alpha_Topic"' in html
    assert "wiki-deadlink" in html
    assert ">Missing One<" in html


def test_wiki_viewer_renders_article_markdown(tmp_path, monkeypatch):
    import api.routes as routes

    vault = _synthetic_vault(tmp_path)
    monkeypatch.setenv("MEMORY_VAULT_PATH", str(vault))

    captured = {}

    def fake_t(handler, payload, status=200, content_type="text/plain; charset=utf-8"):
        captured["payload"] = payload
        captured["status"] = status

    with patch("api.routes.t", side_effect=fake_t):
        routes.handle_get(SimpleNamespace(), urlparse("/api/memory/wiki?article=Alpha_Topic"))

    assert captured["status"] == 200
    assert "<strong>bold</strong>" in captured["payload"]
    assert "<code>code</code>" in captured["payload"]


def test_wiki_viewer_rejects_path_traversal(tmp_path, monkeypatch):
    import api.routes as routes

    vault = _synthetic_vault(tmp_path)
    monkeypatch.setenv("MEMORY_VAULT_PATH", str(vault))

    captured = {}

    def fake_t(handler, payload, status=200, content_type="text/plain; charset=utf-8"):
        captured["payload"] = payload
        captured["status"] = status

    with patch("api.routes.t", side_effect=fake_t):
        routes.handle_get(
            SimpleNamespace(),
            urlparse("/api/memory/wiki?article=..%2F..%2F..%2Fetc%2Fpasswd"),
        )

    # Unknown article falls back to the index whitelist — never reads outside the wiki dir.
    assert captured["status"] == 200
    assert "root:" not in captured["payload"]
    assert "Knowledge Graph Index" in captured["payload"]


def test_wiki_viewer_404_when_no_wiki(tmp_path, monkeypatch):
    import api.routes as routes

    vault = tmp_path / "my-vault"
    _write(vault / "note.md")  # vault exists but no graphify wiki
    monkeypatch.setenv("MEMORY_VAULT_PATH", str(vault))

    captured = {}

    def fake_t(handler, payload, status=200, content_type="text/plain; charset=utf-8"):
        captured["payload"] = payload
        captured["status"] = status

    with patch("api.routes.t", side_effect=fake_t):
        routes.handle_get(SimpleNamespace(), urlparse("/api/memory/wiki"))

    assert captured["status"] == 404
    assert "No graphify wiki" in captured["payload"]


def test_no_hermes_docs_url_in_routes():
    routes_src = (REPO / "api" / "routes.py").read_text(encoding="utf-8")
    assert "hermes-agent.nousresearch.com" not in routes_src
    assert "_CLAUDE_DOCS_URL" in routes_src
