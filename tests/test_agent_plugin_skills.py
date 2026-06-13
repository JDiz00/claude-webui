"""Agent plugin skill integrity.

The SDK loads `agent_plugin/` as a local plugin. Skills are **bring-your-own** —
the repo ships an empty `agent_plugin/skills/` and users populate it with their
own Claude Code skills (manually or via `scripts/import-skills.sh`). These tests
guard that the plugin manifest is valid and that whatever skills a user adds are
well-formed, so plugin load never breaks for a turn.
"""
import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PLUGIN = REPO / "agent_plugin"
SKILLS = PLUGIN / "skills"


def test_plugin_manifest_parses():
    manifest = PLUGIN / ".claude-plugin" / "plugin.json"
    assert manifest.is_file(), "plugin.json missing — plugin won't load"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    assert data.get("name"), "plugin.json must carry a name"


def test_any_present_skill_entry_resolves_to_a_skill():
    """Skills are bring-your-own; the dir may be empty in a fresh clone. Whatever
    skill folders ARE present must each contain a SKILL.md so plugin load is safe.
    (A README.md placeholder file is ignored — only directories are skills.)"""
    if not SKILLS.is_dir():
        return
    entries = [p for p in SKILLS.iterdir() if p.is_dir() and not p.name.startswith(".")]
    broken = [p.name for p in entries if not (p / "SKILL.md").is_file()]
    assert not broken, f"invalid skill entries (no SKILL.md): {broken}"
