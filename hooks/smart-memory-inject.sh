#!/bin/bash
# MLX embed engine: route python3 through the eidetic-mlx venv when present.
[ -d "$HOME/.venvs/eidetic-mlx/bin" ] && export PATH="$HOME/.venvs/eidetic-mlx/bin:$PATH"
# AI Memory System v1 — Smart Memory Inject (SessionStart hook)
# Writes assembled memories to ~/.claude/rules/memory-context.md
# Claude auto-loads rules/ files — no 10K stdout cap.
# P3: ALL feedback rules always included. P9: only relevant, not dump.
set -euo pipefail

MEMORY_SYSTEM="${EIDETIC_MEMORY_SYSTEM:-$HOME/.claude/memory-system}"

# Per-machine switches from $MEMORY_SYSTEM/local.env (for example EIDETIC_FEEDBACK_OVERFLOW=pointer). The repo
# never ships that file, so update.sh never overwrites it. Only EIDETIC_* KEY=VALUE lines are read; nothing in the
# file is executed, and a variable already set in the environment wins.
if [ -f "$MEMORY_SYSTEM/local.env" ]; then
    while IFS='=' read -r _eidetic_k _eidetic_v; do
        case "$_eidetic_k" in
            EIDETIC_SIGNALS) ;;   # the runner reads it itself: `capture off` must reach a round started here
            EIDETIC_[A-Z0-9_]*)
                _eidetic_v="${_eidetic_v%\"}"; _eidetic_v="${_eidetic_v#\"}"
                if [ -z "${!_eidetic_k:-}" ]; then export "$_eidetic_k=$_eidetic_v"; fi
                ;;
        esac
    done < <(grep -aE '^EIDETIC_[A-Z0-9_]+=' "$MEMORY_SYSTEM/local.env" 2>/dev/null || true)
fi

# Claude Code's session_id from the hook payload lets value-telemetry join this
# SessionStart inject_log row to the SessionEnd session_value row. The non-tty
# guard prevents blocking on manual runs; fully fail-open.
if [ ! -t 0 ]; then
    _EIDETIC_HOOK_INPUT="$(cat 2>/dev/null || true)"
    export EIDETIC_SESSION_ID="$(printf '%s' "$_EIDETIC_HOOK_INPUT" | python3 -c '
import json, sys
try:
    print(json.load(sys.stdin).get("session_id") or "")
except Exception:
    pass' 2>/dev/null || true)"
fi

# No shared lock here. This hook only reads the last committed index (SQLite WAL
# readers never wait for a writer) and replaces the rules file atomically, so a
# session gets its context while maintenance is running.

DB="$MEMORY_SYSTEM/db/index.db"
RULES_FILE="$HOME/.claude/rules/memory-context.md"
SEARCH="$MEMORY_SYSTEM/bin/search.sh"

find_project_memory_fallback() {
    local sanitized project_dir project_name candidate suffix
    sanitized="$(pwd)"
    sanitized="${sanitized%/}"
    sanitized="${sanitized//\//-}"
    sanitized="${sanitized#-}"

    for project_dir in "$HOME"/.claude/projects/*; do
        [ -d "$project_dir" ] || continue
        project_name="$(basename "$project_dir")"
        candidate="$project_dir/memory/MEMORY.md"
        [ -f "$candidate" ] || continue
        if [ "$project_name" = "$sanitized" ] || [ "$project_name" = "-$sanitized" ]; then
            printf '%s\n' "$candidate"
            return 0
        fi
    done

    for project_dir in "$HOME"/.claude/projects/*; do
        [ -d "$project_dir" ] || continue
        project_name="$(basename "$project_dir")"
        candidate="$project_dir/memory/MEMORY.md"
        [ -f "$candidate" ] || continue
        suffix="${project_name#-}"
        if [ "${#suffix}" -gt 10 ] && [[ "$sanitized" = *"$suffix" ]]; then
            printf '%s\n' "$candidate"
            return 0
        fi
    done

    return 1
}

# Text index, drift check and vectors belong to bin/maintenance_runner.py. Ask
# for a run (the Stop hook does the same) and go on with the last good index.
if [ -f "$HOME/.claude/hooks/semantic-maintenance.sh" ]; then
    EIDETIC_MEMORY_SYSTEM="$MEMORY_SYSTEM" /bin/bash "$HOME/.claude/hooks/semantic-maintenance.sh" </dev/null >/dev/null 2>&1 || true
fi

# Not ready yet: keep the last good context; without one, use the CWD-matching
# project MEMORY.md.
if [ ! -f "$DB" ] || [ ! -f "$SEARCH" ]; then
    if [ -s "$RULES_FILE" ]; then
        echo "⚠️  Eidetic index is missing; using the last good context"
        exit 0
    fi
    fallback_memory="$(find_project_memory_fallback || true)"
    if [ -n "$fallback_memory" ]; then
        mkdir -p "$(dirname "$RULES_FILE")"
        if fallback_tmp="$(mktemp "$RULES_FILE.XXXXXX")" && head -200 "$fallback_memory" > "$fallback_tmp"; then
            # A link never replaces a full context another session just published.
            ln "$fallback_tmp" "$RULES_FILE" 2>/dev/null || true
            rm -f "$fallback_tmp"
        fi
        echo "Memory context: fallback to project MEMORY.md (index not ready)"
        exit 0
    fi
    echo "Memory context: no index, no project MEMORY.md"
    exit 0
fi

# Code index for the CWD project (if tree-sitter is available), detached: it
# needs this session's directory, but the session does not wait for it.
if [ ! -e "$MEMORY_SYSTEM/.maintenance-off" ] && python3 -c "import tree_sitter" 2>/dev/null; then
    ( python3 "$MEMORY_SYSTEM/bin/code_index.py" "$DB" "$(pwd)" </dev/null >/dev/null 2>&1 & )
fi

# Record session + get phase-adaptive hint
SESSION_HINT=$(python3 "$MEMORY_SYSTEM/bin/session_counter.py" "$(pwd)" "record-and-hint" 2>/dev/null || echo "")

# Assemble the context, hint included, in one atomic replacement (crash-guarded —
# B6/H4: must not kill injection). On failure the last good file stays in place.
RESULT="Memory context updated (with session hint)"
if ! EIDETIC_SESSION_HINT="$SESSION_HINT" python3 "$MEMORY_SYSTEM/bin/assemble_context.py" "$DB" "$RULES_FILE" "$(pwd)"; then
    RESULT="⚠️  Eidetic context not rebuilt; using the last good one"
fi

# LOUD when the index is old, vectors lag or a step keeps failing (W5: the
# 2026-06 vector outage stayed invisible for 16 days); silent when healthy.
bash "$MEMORY_SYSTEM/bin/maintenance.sh" warn 2>/dev/null || true

# Check for updates (background, non-blocking)
UPDATE_CHECK="$MEMORY_SYSTEM/bin/check-update.sh"
if [ -f "$UPDATE_CHECK" ]; then
    bash "$UPDATE_CHECK" 2>/dev/null &
fi

echo "$RESULT"
