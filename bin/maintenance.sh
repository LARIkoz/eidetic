#!/bin/bash
# Usage: maintenance.sh run|status|warn|health|on|off|capture [on|off]|install-agent|remove-agent
set -euo pipefail
export PATH="${PATH:-/usr/bin:/bin}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
[ -d "$HOME/.venvs/eidetic-mlx/bin" ] && export PATH="$HOME/.venvs/eidetic-mlx/bin:$PATH"
exec python3 "$(cd "$(dirname "$0")" && pwd)/maintenance_runner.py" "$@"
