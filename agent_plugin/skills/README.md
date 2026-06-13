# Skills — bring your own

claude-webui does **not** bundle third-party skills. This folder is where the
agent's skills live; it ships empty so you supply your own.

Two ways to add them:

1. **Importer (easiest).** From the repo root, run:
   ```bash
   scripts/import-skills.sh
   ```
   It symlinks every skill in your `~/.claude/skills` into this folder. To use a
   different source: `scripts/import-skills.sh /path/to/your/skills`.

2. **Manual.** Drop a skill folder (one that contains a `SKILL.md`) in here.

The **Settings → Skills** panel additionally lists every skill found in your
`~/.claude/skills` automatically — independent of this folder.

> Anything you add here is git-ignored, so your personal skills are never
> committed or published.

**Where to find skills:** the Claude Code skills/plugins ecosystem (e.g. the
`everything-claude-code` plugin and other community marketplaces). Always check
each skill's own license before redistributing it.
