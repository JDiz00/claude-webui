"""Claude command pack: /api/claude-commands endpoint + pack file integrity.

The pack lives in agent_plugin/commands/*.md (frontmatter `description:` +
markdown prompt body). The frontend expands the body client-side at send time,
so the endpoint must return name + description + body for every file.
"""
import json
import urllib.request
from pathlib import Path

from tests._pytest_port import BASE

REPO = Path(__file__).resolve().parents[1]
PACK_DIR = REPO / "agent_plugin" / "commands"

EXPECTED = {
    "jd-standup", "jd-wrap-up", "obsidian-save", "obsidian-find",
    "research", "commit", "code-review", "verify",
}


def _get(path):
    with urllib.request.urlopen(BASE + path, timeout=10) as r:
        return json.loads(r.read()), r.status


def test_pack_files_exist_with_frontmatter():
    names = {f.stem for f in PACK_DIR.glob("*.md")}
    missing = EXPECTED - names
    assert not missing, f"pack commands missing on disk: {missing}"
    for f in PACK_DIR.glob("*.md"):
        text = f.read_text(encoding="utf-8")
        assert text.startswith("---"), f"{f.name}: missing frontmatter"
        assert "description:" in text.split("\n---", 1)[0], \
            f"{f.name}: frontmatter has no description"


def test_endpoint_returns_pack_with_bodies():
    data, status = _get("/api/claude-commands")
    assert status == 200
    cmds = {c["name"]: c for c in data.get("commands", [])}
    missing = EXPECTED - set(cmds)
    assert not missing, f"endpoint missing commands: {missing}"
    for name in EXPECTED:
        c = cmds[name]
        assert c.get("description"), f"{name}: empty description"
        body = c.get("body", "")
        assert body and "---" not in body[:4], f"{name}: body empty or includes frontmatter"
        assert len(body) > 100, f"{name}: body suspiciously short"
