#!/bin/bash
# Eidetic — Installer (with auto-update support)
# Zero external deps: bash + python3 + sqlite3 (all pre-installed on macOS/Linux)
set -euo pipefail

MEMORY_SYSTEM="${EIDETIC_MEMORY_SYSTEM:-$HOME/.claude/memory-system}"
HOOKS_DIR="$HOME/.claude/hooks"
SKILLS_DIR="$HOME/.claude/skills/memory-recall"
RULES_DIR="$HOME/.claude/rules"
SETTINGS="$HOME/.claude/settings.json"
META="$MEMORY_SYSTEM/.installed.json"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_URL="https://github.com/LARIkoz/eidetic.git"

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

# Interactive choose-at-install. Prompts ONLY on a TTY when the env var is unset, so
# piped installs (curl|bash), CI, and agent-driven installs stay non-interactive —
# they take the env value or the default and never block (5b.2). Echoes the choice.
# Force non-interactive with EIDETIC_NONINTERACTIVE=1.
_prompt_choice() {
    local prompt="$1" def="$2"; shift 2
    local ans="" o ok=0
    if [ -t 0 ] && [ "${EIDETIC_NONINTERACTIVE:-0}" != "1" ]; then
        printf '   %s\n     options: %s   [default: %s]: ' "$prompt" "$*" "$def" >&2
        IFS= read -r ans 2>/dev/null || ans=""
    fi
    ans="$(printf '%s' "$ans" | tr -d '[:space:]')"
    [ -z "$ans" ] && ans="$def"
    for o in "$@"; do [ "$ans" = "$o" ] && ok=1; done
    [ "$ok" = "1" ] || ans="$def"
    printf '%s' "$ans"
}

echo "=== Eidetic Memory System — Install ==="
echo ""

# Check prerequisites
command -v python3 >/dev/null || { echo "ERROR: python3 required"; exit 1; }
command -v sqlite3 >/dev/null || { echo "ERROR: sqlite3 required"; exit 1; }
[ -d "$HOME/.claude" ] || { echo "ERROR: ~/.claude/ not found. Install Claude Code first."; exit 1; }

# Backup current state
echo "1. Creating backup..."
if [ -f "$SETTINGS" ]; then
    cp "$SETTINGS" "$SETTINGS.pre-memory-system"
    echo "   Backed up settings.json"
fi
for f in "$HOOKS_DIR"/*.sh; do
    [ -f "$f" ] && cp "$f" "$f.bak"
done
echo "   Backed up existing hooks"

# Install memory system
echo "2. Installing memory system..."
mkdir -p "$MEMORY_SYSTEM"/{bin,db}
# Install backward-compatible dependencies before new callers and launchers.
for src in bin/resource_budget.py bin/maintenance_status.py bin/bounded_worker.py bin/maintenance_hooks.py bin/vector_maintenance.py bin/*.py; do
    mode=644
    [ -x "$src" ] && mode=755
    atomic_install "$src" "$MEMORY_SYSTEM/bin/$(basename "$src")" "$mode"
done
for src in bin/*.sh; do
    atomic_install "$src" "$MEMORY_SYSTEM/bin/$(basename "$src")" 755
done
atomic_install mcp_server.py "$MEMORY_SYSTEM/mcp_server.py" 644
if [ -d "schemas/sdk/engine/v1" ]; then
    mkdir -p "$MEMORY_SYSTEM/contracts/engine/v1"
    for src in schemas/sdk/engine/v1/*.json; do
        atomic_install "$src" "$MEMORY_SYSTEM/contracts/engine/v1/$(basename "$src")" 644
    done
fi

# --- The three models that define the system (5b.1) ------------------------------
# Each: env var (if set, wins — the CI/agent path) > interactive prompt on a TTY
# (enter = default) > the default. Persisted to a config file the runtime reads, so
# the choice survives restarts and is visible in `doctor.sh` (Models — who does what).
echo "   Models (enter = default; pre-set via env or EIDETIC_NONINTERACTIVE=1 for non-interactive):"

# 1) Embedder — multilingual = multilingual-e5-large (1024d, ~100 langs, ~2.2GB);
#    english = bge-small-en-v1.5 (384d, ~130MB, ~5x faster, English-only, equal EN recall@3).
#    Switching later: write the name to .embed_profile, then `bin/index.sh --full`
#    (the model/dim stamp guard forces a clean rebuild).
EMBED_PROFILE="${EIDETIC_EMBED_PROFILE:-}"
if [ -z "$EMBED_PROFILE" ] && [ -f "$MEMORY_SYSTEM/.embed_profile" ]; then
    previous=$(tr -d '[:space:]' < "$MEMORY_SYSTEM/.embed_profile")
    case "$previous" in multilingual|english) EMBED_PROFILE="$previous" ;; esac
fi
[ -z "$EMBED_PROFILE" ] && EMBED_PROFILE="$(_prompt_choice "Embedder — multilingual (RU/EN/~100 langs) | english (smaller+faster, English-only)" multilingual multilingual english)"
case "$EMBED_PROFILE" in multilingual|english) ;; *) EMBED_PROFILE=multilingual ;; esac
printf '%s\n' "$EMBED_PROFILE" > "$MEMORY_SYSTEM/.embed_profile"
echo "   • Embedder: $EMBED_PROFILE"

# 1b) Embed ENGINE — which runtime produces the vectors. mlx = native Apple-Silicon
#     GPU (no onnx/CoreML, no compile-temp leak, ~18x faster). fastembed = portable
#     onnxruntime default (any CPU). mlx only works on Apple Silicon + multilingual.
EMBED_ENGINE="${EIDETIC_EMBED_ENGINE:-}"
if [ -z "$EMBED_ENGINE" ] && [ -f "$MEMORY_SYSTEM/.embed_engine" ]; then
    previous=$(tr -d '[:space:]' < "$MEMORY_SYSTEM/.embed_engine")
    case "$previous" in mlx|fastembed) EMBED_ENGINE="$previous" ;; esac
fi
MLX_READY=0
if "$HOME/.venvs/eidetic-mlx/bin/python3" -c "import mlx.core" >/dev/null 2>&1; then
    MLX_READY=1
elif python3 -c "import sys; sys.exit(sys.version_info < (3, 12))"; then
    MLX_READY=1
fi
if [ -z "$EMBED_ENGINE" ]; then
    if [ "$(uname)" = "Darwin" ] && [ "$(uname -m)" = "arm64" ] && [ "$EMBED_PROFILE" = "multilingual" ] && [ "$MLX_READY" = "1" ]; then
        EMBED_ENGINE="$(_prompt_choice "Embed engine — mlx (Apple Silicon GPU, fast) | fastembed (portable CPU)" mlx mlx fastembed)"
    else
        EMBED_ENGINE="fastembed"
    fi
fi
case "$EMBED_ENGINE" in mlx|fastembed) ;; *) EMBED_ENGINE="fastembed" ;; esac
printf '%s\n' "$EMBED_ENGINE" > "$MEMORY_SYSTEM/.embed_engine"
echo "   • Embed engine: $EMBED_ENGINE"

# Bootstrap the MLX venv if mlx was chosen
if [ "$EMBED_ENGINE" = "mlx" ]; then
    MLX_VENV="$HOME/.venvs/eidetic-mlx"
    if ! "$MLX_VENV/bin/python3" -c "import mlx.core" >/dev/null 2>&1; then
        if ! python3 -c "import sys; sys.exit(sys.version_info < (3, 12))"; then
            echo "ERROR: MLX bootstrap requires Python 3.12+ on PATH. Use a supported Python or EIDETIC_EMBED_ENGINE=fastembed for the optional-vector/FTS installation." >&2
            exit 1
        fi
        echo "   Installing MLX venv at $MLX_VENV ..."
        python3 -m venv "$MLX_VENV"
        "$MLX_VENV/bin/pip3" install --quiet -r "$SCRIPT_DIR/requirements-mlx.txt"
        echo "   ✓ MLX venv ready"
    else
        echo "   ✓ MLX venv already installed"
    fi
fi

# 2) Query translation (cross-lingual, opt-in): off | auto | apple | opusmt | cli.
#    A non-English query is translated to English and dual-queried (min-rank fused) —
#    adds recall, never regresses (5/8 -> 7/8 @3). All backends fail-open.
#    apple = Apple Translation NMT (macOS 26+, on-device); opusmt = Opus-MT/CTranslate2 (portable).
TRANSLATE_BACKEND="${EIDETIC_QUERY_TRANSLATE:-}"
if [ -z "$TRANSLATE_BACKEND" ] && [ -f "$MEMORY_SYSTEM/.translate_backend" ]; then
    previous=$(tr -d '[:space:]' < "$MEMORY_SYSTEM/.translate_backend")
    case "$previous" in off|auto|apple|opusmt|cli) TRANSLATE_BACKEND="$previous" ;; esac
fi
[ -z "$TRANSLATE_BACKEND" ] && TRANSLATE_BACKEND="$(_prompt_choice "Query translation (cross-lingual recall) — off | auto | apple | opusmt | cli" off off auto apple opusmt cli)"
case "$TRANSLATE_BACKEND" in off|auto|apple|opusmt|cli) ;; *) TRANSLATE_BACKEND=off ;; esac
printf '%s\n' "$TRANSLATE_BACKEND" > "$MEMORY_SYSTEM/.translate_backend"
echo "   • Query translation: $TRANSLATE_BACKEND"

# 2b) Apple ru→en pack guidance (5b.1.2 / §3.4) — the macOS language pack is GUI-only,
#     the one step that cannot be scripted. Guide it; never block (apple fails open).
if [ "$TRANSLATE_BACKEND" = "apple" ] || { [ "$TRANSLATE_BACKEND" = "auto" ] && [ "$(uname)" = "Darwin" ]; }; then
    APPLE_OK=$(python3 -c "import sys; sys.path.insert(0,'$MEMORY_SYSTEM/bin'); import translate; print('Y' if translate.backend_status().get('apple') else 'n')" 2>/dev/null || echo "n")
    if [ "$APPLE_OK" = "Y" ]; then
        echo "     ✓ Apple ru→en translation pack already installed."
    else
        echo "     ⚠ Apple ru→en pack NOT installed (one-time, GUI-only — cannot be scripted):"
        echo "        System Settings → General → Translation Languages → add Russian (~tens of MB)."
        echo "        Until then, queries are searched untranslated (auto takes opusmt if it is there)."
    fi
fi

# 3) Card-extraction model (session-end signal LLM): sonnet (quality) | haiku (economy).
#    Persisted to .signal_model; the Stop hook + doctor resolve it via bin/signal_model.py.
#    Runtime override (full id): EIDETIC_SIGNAL_CLAUDE_MODEL.
SIGNAL_MODEL="${EIDETIC_SIGNAL_MODEL:-}"
if [ -z "$SIGNAL_MODEL" ] && [ -f "$MEMORY_SYSTEM/.signal_model" ]; then
    previous=$(tr -d '[:space:]' < "$MEMORY_SYSTEM/.signal_model")
    case "$previous" in sonnet|haiku) SIGNAL_MODEL="$previous" ;; esac
fi
[ -z "$SIGNAL_MODEL" ] && SIGNAL_MODEL="$(_prompt_choice "Card-extraction model (used only once automatic capture is switched on) — sonnet (quality) | haiku (cheaper)" sonnet sonnet haiku)"
case "$SIGNAL_MODEL" in sonnet|haiku) ;; *) SIGNAL_MODEL=sonnet ;; esac
printf '%s\n' "$SIGNAL_MODEL" > "$MEMORY_SYSTEM/.signal_model"
echo "   • Card-extraction model: $SIGNAL_MODEL"

# Install hooks
echo "3. Installing hooks..."
mkdir -p "$HOOKS_DIR"
for src in hooks/*.sh; do
    atomic_install "$src" "$HOOKS_DIR/$(basename "$src")" 755
done

# Install skill
echo "4. Installing skills (recall + topic-base)..."
mkdir -p "$SKILLS_DIR"
atomic_install skill/SKILL.md "$SKILLS_DIR/SKILL.md" 644
if [ "$MEMORY_SYSTEM" != "$HOME/.claude/memory-system" ]; then
    python3 - "$SKILLS_DIR/SKILL.md" "$MEMORY_SYSTEM" << 'PYEOF'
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

# Install topic-base skill (/eidetic-base)
BASE_SKILL_DIR="$HOME/.claude/skills/eidetic-base"
mkdir -p "$BASE_SKILL_DIR"
atomic_install skill/eidetic-base/SKILL.md "$BASE_SKILL_DIR/SKILL.md" 644
if [ "$MEMORY_SYSTEM" != "$HOME/.claude/memory-system" ]; then
    python3 - "$BASE_SKILL_DIR/SKILL.md" "$MEMORY_SYSTEM" << 'PYEOF'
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

# Create rules directory
mkdir -p "$RULES_DIR"

# Register hooks in settings.json
echo "5. Registering hooks..."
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

# Add SessionStart hook (after existing ones)
session_start = hooks.setdefault("SessionStart", [])
inject_hook = {
    "hooks": [{
        "type": "command",
        "command": hook_prefix + "~/.claude/hooks/smart-memory-inject.sh",
        "timeout": 60  # seconds (Claude Code hook timeouts are seconds, not ms)
    }]
}
inject_updated = False
for entry in session_start:
    for hook in entry.get("hooks", []) if isinstance(entry, dict) else []:
        if "smart-memory-inject" in str(hook.get("command", "")):
            hook.update(inject_hook["hooks"][0])
            inject_updated = True
if inject_updated:
    print("   Updated smart-memory-inject in SessionStart")
elif not any("smart-memory-inject" in str(h) for h in session_start):
    session_start.append(inject_hook)
    print("   Added smart-memory-inject to SessionStart")
else:
    print("   smart-memory-inject already registered")

# Add Stop hook (async)
stop = hooks.setdefault("Stop", [])
signal_entry = {
    "type": "command",
    "command": hook_prefix + "~/.claude/hooks/session-signals.sh",
    "timeout": 300,  # seconds (Claude Code hook timeouts are seconds, not ms)
    "async": True
}
signal_updated = False
for entry in stop:
    for hook in entry.get("hooks", []) if isinstance(entry, dict) else []:
        if "session-signals" in str(hook.get("command", "")):
            hook.update(signal_entry)
            signal_updated = True
if signal_updated:
    print("   Updated session-signals in Stop")
elif not any("session-signals" in str(h) for h in stop):
    if stop and "hooks" in stop[0]:
        stop[0]["hooks"].append(signal_entry)
    else:
        stop.append({"hooks": [signal_entry]})
    print("   Added session-signals to Stop")
else:
    print("   session-signals already registered")

ensure_maintenance_hook(settings, memory_system)

lifecycle_updated = ensure_lifecycle_hook(settings, memory_system)
if lifecycle_updated:
    print("   Updated lifecycle-signals in PostToolUse")
else:
    print("   Added lifecycle-signals to PostToolUse")

settings_dir = os.path.dirname(settings_path) or "."
fd, tmp = tempfile.mkstemp(dir=settings_dir, prefix=os.path.basename(settings_path) + ".tmp.")
with os.fdopen(fd, "w") as f:
    json.dump(settings, f, indent=2)
os.replace(tmp, settings_path)
PYEOF
fi

# One maintenance runner for the machine. Only a hint if it cannot be loaded: the
# Stop hook starts the runner itself when no scheduler has done so lately.
EIDETIC_MEMORY_SYSTEM="$MEMORY_SYSTEM" bash "$MEMORY_SYSTEM/bin/maintenance.sh" install-agent || true

# Write install metadata (for auto-updates)
echo "6. Writing install metadata..."
GIT_SHA=$(git -C "$SCRIPT_DIR" rev-parse HEAD 2>/dev/null || echo "unknown")
VERSION=$(sed -n 's/.*version-\([0-9][0-9.]*\)-.*/\1/p' "$SCRIPT_DIR/README.md" 2>/dev/null | head -1)
[ -z "$VERSION" ] && VERSION="unknown"
python3 - "$META" "$VERSION" "$GIT_SHA" "$REPO_URL" << 'PYEOF'
import json, os, sys, tempfile, time

meta_path, version, git_sha, repo_url = sys.argv[1:5]
meta_path = os.path.expanduser(meta_path)
meta = {
    "version": version,
    "git_sha": git_sha,
    "repo": repo_url,
    "installed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    "update_method": "install"
}
os.makedirs(os.path.dirname(meta_path), exist_ok=True)
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(meta_path), prefix=os.path.basename(meta_path) + ".tmp.")
with os.fdopen(fd, "w", encoding="utf-8") as f:
    json.dump(meta, f, indent=2)
os.replace(tmp, meta_path)
print(f"   Version: {meta['version']} ({meta['git_sha'][:7]})")
PYEOF

# Build initial index
echo "7. Building FTS5 index..."
"$MEMORY_SYSTEM/bin/index.sh" --full 2>&1

# Run health check
echo ""
echo "8. Health check..."
"$MEMORY_SYSTEM/bin/health.sh"

# Optional daily vault export cron.
# Keep install non-interactive; opt in with EIDETIC_SETUP_CRON=1.
echo ""
echo "9. Optional daily vault export (cron)..."
if [ "${EIDETIC_SETUP_CRON:-0}" = "1" ]; then
    VAULT_DIR="${VAULT_DIR:-$HOME/Documents/eidetic-vault}"
    CRON_EXPORT_CMD=$(printf 'bash %q %q --delta --no-polish --no-synthesize --no-open' "$MEMORY_SYSTEM/bin/export-vault.sh" "$VAULT_DIR")
    (
        crontab -l 2>/dev/null | grep -Ev "memory-system/bin/export-vault\\.sh|eidetic-vault-cron\\.log" || true
        echo "0 3 * * * $CRON_EXPORT_CMD >> /tmp/eidetic-vault-cron.log 2>&1"
    ) | crontab -
    echo "   Cron job added: daily at 3am -> $VAULT_DIR"
else
    echo "   Skipped. Enable with: EIDETIC_SETUP_CRON=1 bash install.sh"
fi

echo ""
echo "=== Installation complete ==="
echo ""
COMMAND_MEMORY_SYSTEM=$(printf '%q' "$MEMORY_SYSTEM")
echo "What happens now:"
echo "  - Every session start: rules auto-injected + update check (background)"
CAPTURE=$(EIDETIC_MEMORY_SYSTEM="$MEMORY_SYSTEM" bash "$MEMORY_SYSTEM/bin/maintenance.sh" capture 2>/dev/null || echo unknown)
echo "  - Automatic capture of decisions and lessons from conversations: $CAPTURE. Switch it with:"
echo "      bash $COMMAND_MEMORY_SYSTEM/bin/maintenance.sh capture on|off"
echo "  - Search: $COMMAND_MEMORY_SYSTEM/bin/search.sh \"your query\""
echo "  - Recall skill: /memory-recall in Claude Code"
echo "  - Health: $COMMAND_MEMORY_SYSTEM/bin/health.sh"
echo "  - Maintenance: $COMMAND_MEMORY_SYSTEM/bin/maintenance.sh status|off|on"
echo "  - Update: $COMMAND_MEMORY_SYSTEM/bin/update.sh"
echo "  - Rollback: bash $COMMAND_MEMORY_SYSTEM/bin/rollback.sh"
echo ""
echo "Auto-updates:"
echo "  - Checks for updates every 6 hours (at session start, background)"
echo "  - Shows a one-line notice when an update is available"
echo "  - Run 'bash $COMMAND_MEMORY_SYSTEM/bin/update.sh' to apply"
echo ""
echo "Obsidian vault export (v4.2):"
echo "  - Export: bash $COMMAND_MEMORY_SYSTEM/bin/export-vault.sh ~/my-vault/"
echo "  - Delta:  bash $COMMAND_MEMORY_SYSTEM/bin/export-vault.sh ~/my-vault/ --delta"
echo ""
echo "Optional v2 features:"
echo "  - Semantic vector search (fastembed): python3 -m pip install --user 'fastembed==0.8.0'"
echo "  - Apple Silicon? MLX engine (default): re-run with EIDETIC_EMBED_ENGINE=mlx (no onnx/CoreML, ~18x faster)"
echo "  - English-only corpus? Smaller/faster embedder: re-run with EIDETIC_EMBED_PROFILE=english, then bin/index.sh --full"
echo "  - Cross-lingual search? Translate non-English queries: re-run with EIDETIC_QUERY_TRANSLATE=auto (Apple NMT on macOS 26, else Opus-MT/CTranslate2)"
echo "  - Usage telemetry: which cards get surfaced — python3 bin/usage_stats.py --top 20 (dead cards = prune candidates); opt out with EIDETIC_USAGE_LOG=off"
echo "  - Code-aware indexing: python3 -m pip install --user tree-sitter tree-sitter-python tree-sitter-javascript tree-sitter-bash"
echo "  - Without these packages, core FTS5 search still works."
