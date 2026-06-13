#!/usr/bin/env bash
#
# import-skills.sh — bring your own Claude Code skills (and slash commands) into
# claude-webui so the agent can use them.
#
# Skills and commands are NOT bundled with claude-webui. This script symlinks
# YOUR existing library into agent_plugin/ so the agent picks it up. Nothing
# leaves your machine, and the imported links are git-ignored.
#
# Usage:
#   scripts/import-skills.sh                       # from ~/.claude/skills + ~/.claude/commands
#   scripts/import-skills.sh /path/to/skills       # custom skills source
#   scripts/import-skills.sh /path/to/skills /path/to/commands
#
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC_SKILLS="${1:-$HOME/.claude/skills}"
SRC_COMMANDS="${2:-$HOME/.claude/commands}"
DEST_SKILLS="$REPO_ROOT/agent_plugin/skills"
DEST_COMMANDS="$REPO_ROOT/agent_plugin/commands"

mkdir -p "$DEST_SKILLS" "$DEST_COMMANDS"

# --- skills (each is a folder containing SKILL.md) ---------------------------
skills=0
if [ -d "$SRC_SKILLS" ]; then
  for d in "$SRC_SKILLS"/*/; do
    [ -e "$d" ] || continue
    [ -f "${d}SKILL.md" ] || continue
    ln -sfn "${d%/}" "$DEST_SKILLS/$(basename "$d")"
    skills=$((skills + 1))
  done
  echo "✓ linked $skills skill(s) from $SRC_SKILLS"
else
  echo "• no skills directory at $SRC_SKILLS — skipping"
  echo "  (pass one explicitly: scripts/import-skills.sh /path/to/skills)"
fi

# --- commands (each is a <name>.md prompt file) ------------------------------
commands=0
if [ -d "$SRC_COMMANDS" ]; then
  for f in "$SRC_COMMANDS"/*.md; do
    [ -e "$f" ] || continue
    ln -sfn "$f" "$DEST_COMMANDS/$(basename "$f")"
    commands=$((commands + 1))
  done
  echo "✓ linked $commands command(s) from $SRC_COMMANDS"
else
  echo "• no commands directory at $SRC_COMMANDS — skipping"
fi

echo
echo "Done. Restart claude-webui, then open Settings → Skills."
echo "To undo: delete the symlinks under agent_plugin/skills and agent_plugin/commands."
