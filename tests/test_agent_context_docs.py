from pathlib import Path


def test_root_does_not_shadow_agents_md_with_hermes_context_file():
    repo_root = Path(__file__).resolve().parents[1]

    for name in ("HERMES.md", ".hermes.md"):
        assert not (repo_root / name).exists(), (
            f"{name} at the repository root is auto-loaded as project context "
            "before AGENTS.md; long human-facing overview docs belong under docs/."
        )
