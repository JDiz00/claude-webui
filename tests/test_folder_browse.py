"""
Tests for the folder-picker backend: ``list_workspace_dirs``.

The folder picker lets the user click through real folders instead of typing a
path. It must stay confined to the same trusted roots as the autocomplete
(``list_workspace_suggestions``): home, the boot default workspace, and saved
workspaces. These tests pin the confinement, the dirs-only / hidden-skip
listing, the ``parent`` ceiling, and the truncation flag.
"""
from pathlib import Path

import pytest

import api.workspace as ws
from api.workspace import list_workspace_dirs, _FOLDER_BROWSE_CAP


@pytest.fixture
def home_tree(tmp_path, monkeypatch):
    """Point the trusted-root home at an isolated tmp dir with known children."""
    home = tmp_path / "home"
    (home / "Projects" / "alpha").mkdir(parents=True)
    (home / "Projects" / "beta").mkdir()
    (home / "Projects" / ".hidden").mkdir()
    (home / "Documents").mkdir()
    (home / "afile.txt").write_text("x")
    monkeypatch.setattr(ws.Path, "home", classmethod(lambda cls: home))
    # No saved workspaces / boot default leaking real host dirs into the roots.
    monkeypatch.setattr(ws, "load_workspaces", lambda: [])
    monkeypatch.setattr(ws, "_BOOT_DEFAULT_WORKSPACE", home, raising=False)
    return home


class TestTopLevel:
    def test_empty_path_returns_trusted_roots(self, home_tree):
        out = list_workspace_dirs("")
        assert out["path"] == ""
        assert out["parent"] is None
        assert str(home_tree) in out["roots"]
        assert any(d["path"] == str(home_tree) for d in out["dirs"])


class TestListing:
    def test_lists_child_dirs_only(self, home_tree):
        out = list_workspace_dirs(str(home_tree / "Projects"))
        names = {d["name"] for d in out["dirs"]}
        assert names == {"alpha", "beta"}  # files and .hidden excluded

    def test_hidden_dirs_skipped(self, home_tree):
        out = list_workspace_dirs(str(home_tree / "Projects"))
        assert ".hidden" not in {d["name"] for d in out["dirs"]}

    def test_files_excluded(self, home_tree):
        out = list_workspace_dirs(str(home_tree))
        assert "afile.txt" not in {d["name"] for d in out["dirs"]}
        assert {"Projects", "Documents"} <= {d["name"] for d in out["dirs"]}


class TestParentCeiling:
    def test_parent_within_root_is_returned(self, home_tree):
        out = list_workspace_dirs(str(home_tree / "Projects"))
        assert out["parent"] == str(home_tree)

    def test_parent_none_at_trusted_root(self, home_tree):
        out = list_workspace_dirs(str(home_tree))
        assert out["parent"] is None


class TestConfinement:
    def test_system_dir_rejected(self, home_tree):
        out = list_workspace_dirs("/etc")
        assert "error" in out and "dirs" not in out

    def test_path_outside_home_rejected(self, home_tree, tmp_path):
        outside = tmp_path / "outside"
        outside.mkdir()
        out = list_workspace_dirs(str(outside))
        assert "error" in out

    def test_missing_folder_rejected(self, home_tree):
        out = list_workspace_dirs(str(home_tree / "nope"))
        assert "error" in out


class TestTruncation:
    def test_truncated_flag_past_cap(self, home_tree):
        big = home_tree / "many"
        big.mkdir()
        for i in range(_FOLDER_BROWSE_CAP + 5):
            (big / f"d{i:04d}").mkdir()
        out = list_workspace_dirs(str(big))
        assert out["truncated"] is True
        assert len(out["dirs"]) == _FOLDER_BROWSE_CAP
