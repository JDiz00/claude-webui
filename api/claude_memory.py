"""Claude Code memory helpers — replaces Hermes ~/.hermes/memories/ paths."""
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path

CLAUDE_HOME = Path.home() / ".claude"

# How many timestamped backups to keep per file. The Memory panel overwrites
# these files from a textarea on save; the global ~/.claude/CLAUDE.md in
# particular is not version-controlled, so a snapshot before every write is the
# only undo it has.
_BACKUP_KEEP = 10

# This app's directory, used to derive sensible per-project defaults.
_REPO = Path(__file__).resolve().parent.parent

# Project memory dir (Claude Code's per-project memory store). Override via the
# CLAUDE_WEBUI_MEMORY_DIR env var; the default derives from this app's path the
# way Claude Code names project dirs (path separators → dashes).
_HUB_MEMORY_DIR = Path(
    os.environ.get("CLAUDE_WEBUI_MEMORY_DIR")
    or (CLAUDE_HOME / "projects" / str(_REPO).replace("/", "-") / "memory")
)

# Global user instructions
_USER_CLAUDE_MD = CLAUDE_HOME / "CLAUDE.md"

# Project soul/instructions — this app's own CLAUDE.md if present.
# Override via CLAUDE_WEBUI_SOUL_MD.
_SOUL_CLAUDE_MD = Path(os.environ.get("CLAUDE_WEBUI_SOUL_MD") or (_REPO / "CLAUDE.md"))


def memory_file() -> Path:
    return _HUB_MEMORY_DIR / "MEMORY.md"


def user_file() -> Path:
    return _USER_CLAUDE_MD


def soul_file() -> Path:
    return _SOUL_CLAUDE_MD


def read_memory() -> str:
    p = memory_file()
    return p.read_text(encoding="utf-8", errors="replace") if p.exists() else ""


def read_user() -> str:
    p = user_file()
    return p.read_text(encoding="utf-8", errors="replace") if p.exists() else ""


def read_soul() -> str:
    p = soul_file()
    return p.read_text(encoding="utf-8", errors="replace") if p.exists() else ""


def _prune_backups(path: Path) -> None:
    """Keep only the newest ``_BACKUP_KEEP`` ``<name>.bak-*`` snapshots.

    The timestamp suffix (YYYYMMDD-HHMMSS) sorts lexicographically in
    chronological order, so the oldest snapshots are at the front.
    """
    backups = sorted(path.parent.glob(f"{path.name}.bak-*"), key=lambda p: p.name)
    for old in backups[:-_BACKUP_KEEP]:
        try:
            old.unlink()
        except OSError:
            pass


def _backup_before_write(path: Path) -> None:
    """Snapshot an existing file before it is overwritten.

    Best-effort: a failed backup is reported to stderr but never blocks the
    save (the write handler has its own error reporting). The happy path —
    which is effectively always — produces ``<name>.bak-YYYYMMDD-HHMMSS``
    next to the file and prunes to the newest ``_BACKUP_KEEP``.
    """
    try:
        if not path.exists():
            return
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        shutil.copy2(path, path.with_name(f"{path.name}.bak-{stamp}"))
        _prune_backups(path)
    except OSError as exc:
        print(f"claude_memory: backup of {path} failed: {exc}", file=sys.stderr)


def write_memory(content: str) -> None:
    memory_file().parent.mkdir(parents=True, exist_ok=True)
    _backup_before_write(memory_file())
    memory_file().write_text(content, encoding="utf-8")


def write_user(content: str) -> None:
    user_file().parent.mkdir(parents=True, exist_ok=True)
    _backup_before_write(user_file())
    user_file().write_text(content, encoding="utf-8")


def write_soul(content: str) -> None:
    soul_file().parent.mkdir(parents=True, exist_ok=True)
    _backup_before_write(soul_file())
    soul_file().write_text(content, encoding="utf-8")
