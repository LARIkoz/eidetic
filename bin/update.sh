#!/bin/bash
# MLX embed engine: route python3 through the eidetic-mlx venv when present.
[ -d "$HOME/.venvs/eidetic-mlx/bin" ] && export PATH="$HOME/.venvs/eidetic-mlx/bin:$PATH"
# Eidetic — update to latest version
# Preserves: db/, rules/memory-context.md, settings.json hooks
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
INSTALLED_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
if [ -n "${EIDETIC_MEMORY_SYSTEM:-}" ]; then
    MEMORY_SYSTEM="$EIDETIC_MEMORY_SYSTEM"
elif [ -f "$INSTALLED_ROOT/.installed.json" ]; then
    MEMORY_SYSTEM="$INSTALLED_ROOT"
else
    MEMORY_SYSTEM="$HOME/.claude/memory-system"
fi
META="$MEMORY_SYSTEM/.installed.json"
REPO="https://github.com/LARIkoz/eidetic.git"
TMP_DIR=$(mktemp -d)

trap 'rm -rf "$TMP_DIR"' EXIT

echo "=== Eidetic — Update ==="

if [ -f "$META" ]; then
    OLD_VER=$(
python3 - "$META" 2>/dev/null << 'PYEOF' || echo "unknown"
import json
import sys

with open(sys.argv[1], encoding="utf-8") as f:
    print(json.load(f).get("version", "unknown"))
PYEOF
)
    echo "Current: v$OLD_VER"
else
    OLD_VER="unknown"
    echo "Current: not tracked"
fi

echo "Fetching latest from GitHub..."
# Full-history clone (no --depth 1; the repo is small): the fast-forward guard
# below needs the installed sha reachable in history to detect upstream rewrites.
git clone "$REPO" "$TMP_DIR/eidetic" 2>/dev/null

NEW_VER=$(sed -n 's/.*version-\([0-9][0-9.]*\)-.*/\1/p' "$TMP_DIR/eidetic/README.md" | head -1)
[ -z "$NEW_VER" ] && NEW_VER="unknown"
NEW_SHA=$(git -C "$TMP_DIR/eidetic" rev-parse HEAD 2>/dev/null || echo "unknown")
echo "Latest:  v$NEW_VER ($NEW_SHA)"

LOCAL_SHA=""
if [ -f "$META" ]; then
    LOCAL_SHA=$(
python3 - "$META" 2>/dev/null << 'PYEOF' || echo ""
import json
import sys

with open(sys.argv[1], encoding="utf-8") as f:
    print(json.load(f).get("git_sha", ""))
PYEOF
)
    if [ "$LOCAL_SHA" = "$NEW_SHA" ] && [ "$(cat "$MEMORY_SYSTEM/.refresh-pending" 2>/dev/null || echo 0)" != "1" ]; then
        echo "Already up to date."
        rm -f "$MEMORY_SYSTEM/.update-available"
        exit 0
    fi
fi

# Integrity guard: this script installs the fetched HEAD into auto-executed
# hooks. If we know the installed sha, require the update to be a fast-forward
# of it — a non-ancestor HEAD means upstream history was rewritten (force-push
# or repo takeover) and must not be installed silently.
if [ -n "$LOCAL_SHA" ] && [ "$LOCAL_SHA" != "unknown" ]; then
    if git -C "$TMP_DIR/eidetic" cat-file -e "$LOCAL_SHA^{commit}" 2>/dev/null; then
        if git -C "$TMP_DIR/eidetic" merge-base --is-ancestor "$LOCAL_SHA" "$NEW_SHA" 2>/dev/null; then
            : # fast-forward — proceed
        elif [ "${EIDETIC_UPDATE_FORCE:-}" = "1" ]; then
            echo "WARNING: non-fast-forward update accepted because EIDETIC_UPDATE_FORCE=1."
        else
            echo "ERROR: refusing non-fast-forward update (history rewritten upstream)." >&2
            echo "Installed sha $LOCAL_SHA is not an ancestor of fetched $NEW_SHA." >&2
            echo "Inspect upstream, then rerun with EIDETIC_UPDATE_FORCE=1 to accept." >&2
            exit 3
        fi
    else
        echo "Notice: installed sha $LOCAL_SHA not found in upstream history (old shallow install?) — proceeding as first tracked update."
    fi
fi

echo ""
echo "Updating bin/ and mcp_server.py (preserving db/, rules, hooks registration)..."

atomic_install() {
    src="$1"
    dst="$2"
    mode="${3:-}"
    mkdir -p "$(dirname "$dst")"
    tmp=$(mktemp "${dst}.tmp.XXXXXX")
    if ! cp "$src" "$tmp"; then
        rm -f "$tmp"
        return 1
    fi
    if [ -n "$mode" ]; then
        chmod "$mode" "$tmp"
    fi
    if ! mv -f "$tmp" "$dst"; then
        rm -f "$tmp"
        return 1
    fi
}

# Install backward-compatible dependencies before new callers and launchers.
for src in "$TMP_DIR/eidetic/bin/"resource_budget.py "$TMP_DIR/eidetic/bin/"maintenance_status.py "$TMP_DIR/eidetic/bin/"bounded_worker.py "$TMP_DIR/eidetic/bin/"maintenance_hooks.py "$TMP_DIR/eidetic/bin/"vector_maintenance.py "$TMP_DIR/eidetic/bin/"*.py; do
    mode=644
    [ -x "$src" ] && mode=755
    atomic_install "$src" "$MEMORY_SYSTEM/bin/$(basename "$src")" "$mode"
done
for src in "$TMP_DIR/eidetic/bin/"*.sh; do
    atomic_install "$src" "$MEMORY_SYSTEM/bin/$(basename "$src")" 755
done
atomic_install "$TMP_DIR/eidetic/mcp_server.py" "$MEMORY_SYSTEM/mcp_server.py" 644
if [ -d "$TMP_DIR/eidetic/schemas/sdk/engine/v1" ]; then
    mkdir -p "$MEMORY_SYSTEM/contracts/engine/v1"
    for src in "$TMP_DIR/eidetic/schemas/sdk/engine/v1/"*.json; do
        atomic_install "$src" "$MEMORY_SYSTEM/contracts/engine/v1/$(basename "$src")" 644
    done
fi

if [ -d "$TMP_DIR/eidetic/hooks" ]; then
    for hook in "$TMP_DIR/eidetic/hooks/"*.sh; do
        HOOK_NAME=$(basename "$hook")
        TARGET="$HOME/.claude/hooks/$HOOK_NAME"
        if [ -f "$TARGET" ]; then
            cp "$TARGET" "$TARGET.pre-update"
        fi
        atomic_install "$hook" "$TARGET" 755
    done
    echo "Hooks updated (pre-update backups saved)"
fi

SETTINGS="$HOME/.claude/settings.json"
if [ -d "$(dirname "$SETTINGS")" ]; then
    EIDETIC_INSTALL_MEMORY_SYSTEM="$MEMORY_SYSTEM" python3 << 'PYEOF'
import json, os, shlex, sys, tempfile

settings_path = os.path.expanduser("~/.claude/settings.json")
try:
    with open(settings_path, encoding="utf-8") as f:
        settings = json.load(f)
except FileNotFoundError:
    settings = {}

hooks = settings.setdefault("hooks", {})
memory_system = os.environ.get("EIDETIC_INSTALL_MEMORY_SYSTEM", "")
default_memory_system = os.path.expanduser("~/.claude/memory-system")
sys.path.insert(0, os.path.join(memory_system or default_memory_system, "bin"))
from lifecycle_signals import ensure_lifecycle_hook
from maintenance_hooks import ensure_maintenance_hook

hook_prefix = ""
if memory_system and os.path.abspath(os.path.expanduser(memory_system)) != os.path.abspath(default_memory_system):
    hook_prefix = "EIDETIC_MEMORY_SYSTEM={} ".format(shlex.quote(memory_system))

session_start = hooks.setdefault("SessionStart", [])
inject_hook = {
    "type": "command",
    "command": hook_prefix + "~/.claude/hooks/smart-memory-inject.sh",
    "timeout": 60,  # seconds (Claude Code hook timeouts are seconds, not ms)
}
inject_updated = False
for entry in session_start:
    for hook in entry.get("hooks", []) if isinstance(entry, dict) else []:
        if "smart-memory-inject" in str(hook.get("command", "")):
            hook.update(inject_hook)
            inject_updated = True
if not inject_updated:
    session_start.append({"hooks": [inject_hook]})

stop = hooks.setdefault("Stop", [])
signal_entry = {
    "type": "command",
    "command": hook_prefix + "~/.claude/hooks/session-signals.sh",
    "timeout": 300,  # seconds (Claude Code hook timeouts are seconds, not ms)
    "async": True,
}
signal_updated = False
for entry in stop:
    for hook in entry.get("hooks", []) if isinstance(entry, dict) else []:
        if "session-signals" in str(hook.get("command", "")):
            hook.update(signal_entry)
            signal_updated = True
if not signal_updated:
    if stop and isinstance(stop[0], dict) and "hooks" in stop[0]:
        stop[0]["hooks"].append(signal_entry)
    else:
        stop.append({"hooks": [signal_entry]})

ensure_lifecycle_hook(settings, memory_system)
ensure_maintenance_hook(settings, memory_system)

settings_dir = os.path.dirname(settings_path) or "."
fd, tmp = tempfile.mkstemp(dir=settings_dir, prefix=os.path.basename(settings_path) + ".tmp.")
with os.fdopen(fd, "w", encoding="utf-8") as f:
    json.dump(settings, f, indent=2)
os.replace(tmp, settings_path)
PYEOF
    echo "Hook routing updated"
fi

EIDETIC_MEMORY_SYSTEM="$MEMORY_SYSTEM" bash "$MEMORY_SYSTEM/bin/maintenance.sh" install-agent || true

if [ -d "$TMP_DIR/eidetic/skill" ]; then
    mkdir -p "$HOME/.claude/skills/memory-recall"
    atomic_install "$TMP_DIR/eidetic/skill/SKILL.md" "$HOME/.claude/skills/memory-recall/SKILL.md" 644
    if [ "$MEMORY_SYSTEM" != "$HOME/.claude/memory-system" ]; then
        python3 - "$HOME/.claude/skills/memory-recall/SKILL.md" "$MEMORY_SYSTEM" << 'PYEOF'
import os, pathlib, shlex, sys, tempfile

path = pathlib.Path(sys.argv[1])
memory_system = sys.argv[2]
text = path.read_text(encoding="utf-8")
fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".tmp.")
with os.fdopen(fd, "w", encoding="utf-8") as f:
    f.write(text.replace("~/.claude/memory-system", shlex.quote(memory_system)))
os.replace(tmp, path)
PYEOF
    fi
    echo "Skill updated"
fi

echo "Refreshing derived indexes..."
REFRESH_FAILED=0
printf '1\n' > "$MEMORY_SYSTEM/.refresh-pending"
run_refresh_step() {
    local label="$1"
    shift
    if "$@" 2>&1; then
        return 0
    else
        local rc=$?
    fi
    echo "WARNING: refresh step failed ($label, exit $rc)"
    REFRESH_FAILED=1
    return 0
}

run_refresh_step "fts-index" "$MEMORY_SYSTEM/bin/index.sh" --incremental
if python3 -c "import tree_sitter" 2>/dev/null; then
    run_refresh_step "code-index" python3 "$MEMORY_SYSTEM/bin/code_index.py" "$MEMORY_SYSTEM/db/index.db" "$MEMORY_SYSTEM" --slug claude-memory-system
fi
if [ -f "$MEMORY_SYSTEM/db/vectors.db" ]; then
    run_refresh_step "vectors" python3 "$MEMORY_SYSTEM/bin/vector_maintenance.py" "$MEMORY_SYSTEM/bin/embed.py" "$MEMORY_SYSTEM/db/index.db" "$MEMORY_SYSTEM/db/vectors.db" "$MEMORY_SYSTEM/embed-last.log"
fi
run_refresh_step "memory-context" python3 "$MEMORY_SYSTEM/bin/assemble_context.py" "$MEMORY_SYSTEM/db/index.db" "$HOME/.claude/rules/memory-context.md" "$(pwd)"

python3 - "$META" "$NEW_VER" "$NEW_SHA" "$REPO" << 'PYEOF'
import json, os, sys, tempfile, time

meta_path, new_ver, new_sha, repo = sys.argv[1:5]
installed_at = ""
if os.path.exists(meta_path):
    with open(meta_path, encoding="utf-8") as f:
        installed_at = json.load(f).get("installed_at", "")
meta = {
    "version": new_ver,
    "git_sha": new_sha,
    "repo": repo,
    "installed_at": installed_at,
    "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    "update_method": "auto",
}
os.makedirs(os.path.dirname(meta_path), exist_ok=True)
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(meta_path), prefix=os.path.basename(meta_path) + ".tmp.")
with os.fdopen(fd, "w", encoding="utf-8") as f:
    json.dump(meta, f, indent=2)
os.replace(tmp, meta_path)
PYEOF

# Record the update on the greppable op-log (best-effort — never fail the update).
EIDETIC_MEMORY_SYSTEM="$MEMORY_SYSTEM" python3 "$MEMORY_SYSTEM/bin/oplog.py" \
    update "v$OLD_VER(${LOCAL_SHA:-unknown}) -> v$NEW_VER($NEW_SHA)" 2>/dev/null || true

rm -f "$MEMORY_SYSTEM/.update-available"

echo ""
echo "=== Updated to v$NEW_VER ==="
echo "Preserved: db/ (index + vectors), rules/memory-context.md, settings.json hooks"
COMMAND_MEMORY_SYSTEM=$(printf '%q' "$MEMORY_SYSTEM")
if [ "$REFRESH_FAILED" -eq 0 ]; then
    printf '0\n' > "$MEMORY_SYSTEM/.refresh-pending"
    echo "Derived indexes and memory context refreshed. Run $COMMAND_MEMORY_SYSTEM/bin/index.sh --full only if you need a full rebuild."
else
    echo "WARNING: Runtime files updated, but one or more derived refresh steps failed."
    echo "Run $COMMAND_MEMORY_SYSTEM/bin/health.sh and refresh the failing derived artifact before trusting recall."
    exit 2
fi
