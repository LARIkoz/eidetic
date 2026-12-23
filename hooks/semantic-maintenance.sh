#!/bin/bash
# Stop hook: leave a mark, do no work. bin/maintenance_runner.py turns any
# number of marks into one run for the whole machine.
set -euo pipefail
MEMORY_SYSTEM="${EIDETIC_MEMORY_SYSTEM:-$HOME/.claude/memory-system}"
[ -d "$MEMORY_SYSTEM" ] || exit 0
/usr/bin/touch "$MEMORY_SYSTEM/.maintenance-wanted"
[ ! -e "$MEMORY_SYSTEM/.maintenance-off" ] || exit 0
[ -f "$MEMORY_SYSTEM/bin/maintenance.sh" ] || exit 0

# No scheduler has started the runner for 15 minutes (no LaunchAgent, or it is
# not loaded): start it from here, detached. Touching the heartbeat first keeps
# simultaneous hooks from starting many; the runner's own lock settles the rest.
BEAT="$MEMORY_SYSTEM/.maintenance-heartbeat"
if [ ! -e "$BEAT" ] || [ -n "$(/usr/bin/find "$BEAT" -mmin +15 2>/dev/null)" ]; then
    /usr/bin/touch "$BEAT"
    EIDETIC_MEMORY_SYSTEM="$MEMORY_SYSTEM" /usr/bin/nohup /bin/bash \
        "$MEMORY_SYSTEM/bin/maintenance.sh" run </dev/null >/dev/null 2>&1 &
fi
exit 0
