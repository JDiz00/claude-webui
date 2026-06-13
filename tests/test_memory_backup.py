"""Backup-before-overwrite guard for the Memory panel (api/claude_memory.py).

The Memory panel overwrites three files from a textarea on save. The global
``~/.claude/CLAUDE.md`` is not version-controlled, so a timestamped snapshot
before every write is its only undo. These tests exercise the guard against a
``tmp_path`` so they never touch the real home files.
"""
import api.claude_memory as cm


def test_backup_noop_when_file_absent(tmp_path):
    # Arrange: a path that does not exist yet.
    target = tmp_path / "MEMORY.md"

    # Act
    cm._backup_before_write(target)

    # Assert: nothing is created for a first-ever write.
    assert list(tmp_path.glob("*.bak-*")) == []


def test_backup_snapshots_existing_content(tmp_path):
    # Arrange
    target = tmp_path / "CLAUDE.md"
    target.write_text("original contract", encoding="utf-8")

    # Act
    cm._backup_before_write(target)

    # Assert: exactly one snapshot holding the pre-write content.
    backups = list(tmp_path.glob("CLAUDE.md.bak-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "original contract"


def test_prune_keeps_only_newest(tmp_path, monkeypatch):
    # Arrange: shrink the cap and fabricate 5 stamped backups (names sort
    # chronologically because the stamp is YYYYMMDD-HHMMSS).
    monkeypatch.setattr(cm, "_BACKUP_KEEP", 3)
    target = tmp_path / "MEMORY.md"
    target.write_text("live", encoding="utf-8")
    stamps = [
        "20260101-000000", "20260102-000000", "20260103-000000",
        "20260104-000000", "20260105-000000",
    ]
    for s in stamps:
        (tmp_path / f"MEMORY.md.bak-{s}").write_text(s, encoding="utf-8")

    # Act
    cm._prune_backups(target)

    # Assert: only the 3 newest survive.
    remaining = sorted(p.name for p in tmp_path.glob("MEMORY.md.bak-*"))
    assert remaining == [
        "MEMORY.md.bak-20260103-000000",
        "MEMORY.md.bak-20260104-000000",
        "MEMORY.md.bak-20260105-000000",
    ]


def test_write_helpers_call_backup(tmp_path, monkeypatch):
    # Arrange: redirect all three target files into tmp_path so the real
    # ~/.claude/CLAUDE.md is never touched, and seed an existing file.
    user = tmp_path / "CLAUDE.md"
    user.write_text("v1", encoding="utf-8")
    monkeypatch.setattr(cm, "user_file", lambda: user)

    # Act: overwrite via the public helper.
    cm.write_user("v2")

    # Assert: new content written AND the old content preserved in a backup.
    assert user.read_text(encoding="utf-8") == "v2"
    backups = list(tmp_path.glob("CLAUDE.md.bak-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "v1"
