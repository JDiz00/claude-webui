"""Claude Code skills helpers — replaces Hermes agent.skill_utils + tools.skills_tool."""
import re
from pathlib import Path

CLAUDE_HOME = Path.home() / ".claude"
SKILLS_DIR = CLAUDE_HOME / "skills"
PLUGINS_CACHE_DIR = CLAUDE_HOME / "plugins" / "cache"

MAX_DESCRIPTION_LENGTH = 200
_EXCLUDED_SKILL_DIRS = {"__pycache__", ".git", "node_modules", ".venv", "venv", "dist", "build"}
_FM_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)


def iter_skill_index_files(scan_dir: Path, index_name: str = "SKILL.md"):
    """Yield all SKILL.md files under scan_dir, skipping excluded dirs."""
    for skill_md in scan_dir.rglob(index_name):
        if not any(part in _EXCLUDED_SKILL_DIRS for part in skill_md.parts):
            yield skill_md


def parse_frontmatter(content: str) -> tuple[dict, str]:
    """Parse YAML-style --- frontmatter from a skill file, return (fm_dict, body)."""
    m = _FM_RE.match(content)
    if not m:
        return {}, content
    fm: dict = {}
    for line in m.group(1).splitlines():
        if ":" in line:
            key, _, val = line.partition(":")
            k = key.strip()
            v = val.strip().strip('"').strip("'")
            if k:
                fm[k] = v
    body = content[m.end():]
    return fm, body


def sort_skills(skills: list) -> list:
    return sorted(skills, key=lambda s: ((s.get("category") or ""), (s.get("name") or "").lower()))


def skill_matches_platform(frontmatter: dict) -> bool:
    """True if the skill has no platform restriction or includes claude/claude-code/all."""
    raw = frontmatter.get("platforms", "") or frontmatter.get("platform", "")
    if not raw:
        return True
    tags = [t.strip().lower() for t in re.split(r"[,\s]+", str(raw)) if t.strip()]
    return not tags or any(t in ("all", "claude", "claude-code") for t in tags)


def active_skills_dir() -> Path:
    return SKILLS_DIR


def plugin_skills_dirs() -> list:
    """Enumerate skills/ directories inside every installed plugin version."""
    dirs = []
    if not PLUGINS_CACHE_DIR.exists():
        return dirs
    for vendor_dir in PLUGINS_CACHE_DIR.iterdir():
        if not vendor_dir.is_dir() or vendor_dir.name.startswith("temp_"):
            continue
        for plugin_dir in vendor_dir.iterdir():
            if not plugin_dir.is_dir():
                continue
            for version_dir in plugin_dir.iterdir():
                skills_subdir = version_dir / "skills"
                if skills_subdir.is_dir():
                    dirs.append(skills_subdir)
    return dirs


def parse_tags(raw) -> list:
    """Parse a comma/space-separated tags string into a list."""
    if not raw:
        return []
    return [t.strip() for t in re.split(r"[,\s]+", str(raw)) if t.strip()]


def all_skill_search_dirs() -> list:
    """Return the primary skills dir plus all plugin skills dirs that exist."""
    dirs = [active_skills_dir()]
    dirs.extend(plugin_skills_dirs())
    return [d for d in dirs if d.exists()]
