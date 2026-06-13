# Slash commands — bring your own

claude-webui ships **no** built-in slash commands. This folder is where command
prompt files live; it ships empty so you supply your own.

A command is a single Markdown file (`<name>.md`) whose body is the prompt that
gets expanded when you type `/<name>` in the composer. Optional YAML frontmatter
with a `description:` field shows up in the Commands panel.

Add them by either:

1. **Importer.** `scripts/import-skills.sh` also links command files from your
   `~/.claude/commands` into this folder.
2. **Manual.** Drop a `<name>.md` file in here.

> Anything you add here is git-ignored, so your personal commands are never
> committed or published.
