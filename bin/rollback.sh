#!/bin/bash
# Eidetic — take the memory system out of Claude Code. Notes, database and programs stay.
# Only our own hook entries leave settings.json: the copy made at install time may be older
# than other changes to that file, and after a second install it holds our hooks itself.
set -euo pipefail
BIN="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(dirname "$BIN")"

echo "Taking Eidetic out of Claude Code..."

# The entries first: a hook entry without its script would fail in every session.
if ! STILL_USED=$(python3 "$BIN/maintenance_hooks.py" rollback "$ROOT"); then
    echo "NOTHING CHANGED. Repair ~/.claude/settings.json and run this again." >&2
    exit 1
fi
echo "  Hook entries are out of settings.json (copy, if it changed: settings.json.before-rollback)"

bash "$BIN/maintenance.sh" remove-agent 2>/dev/null || true

for f in smart-memory-inject.sh session-signals.sh semantic-maintenance.sh lifecycle-signals.sh; do
    if printf '%s\n' "$STILL_USED" | grep -qx "$f"; then
        echo "  Kept ~/.claude/hooks/$f: a command of your own in settings.json still names it"
    else
        rm -f "$HOME/.claude/hooks/$f"
    fi
done
rm -f "$HOME/.claude/rules/memory-context.md"

if crontab -l 2>/dev/null | grep -q "memory-system/bin/export-vault.sh"; then
    echo "  Your crontab still has the daily vault export; take the line out with: crontab -e"
fi
echo ""
echo "DONE. Eidetic is switched off."
echo "Notes, database and programs stay in $ROOT. Install again at any time."
echo "Restart Claude Code to take effect."
