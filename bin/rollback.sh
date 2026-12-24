#!/bin/bash
# Eidetic — take the memory system out of Claude Code. Notes, database and programs stay.
# Only our own entries and scripts go (bin/maintenance_hooks.py says which). The copy of
# settings.json made at install time is not put back: later changes would be lost.
set -euo pipefail
BIN="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(dirname "$BIN")"

echo "Taking Eidetic out of Claude Code..."
if ! python3 "$BIN/maintenance_hooks.py" rollback "$ROOT"; then
    echo "NOT DONE. Repair what is named above and run this again." >&2
    exit 1
fi
bash "$BIN/maintenance.sh" remove-agent 2>/dev/null || true
rm -f "$HOME/.claude/rules/memory-context.md"

if crontab -l 2>/dev/null | grep -q "memory-system/bin/export-vault.sh"; then
    echo "  Your crontab still has the daily vault export; take the line out with: crontab -e"
fi
echo ""
echo "DONE. Eidetic is switched off."
echo "Notes, database, programs and the two skills stay. $ROOT has the programs; install again at any time."
echo "Restart Claude Code to take effect."
