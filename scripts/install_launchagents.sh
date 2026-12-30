#!/usr/bin/env bash
# Install launchd agent so the agentic-memory kernel API server (canonical port
# 9876) starts at login and restarts on crash (reboot-stable).
#
#   ./scripts/install_launchagents.sh            # render + load agent
#   ./scripts/install_launchagents.sh --dry-run  # print rendered plist only
#   ./scripts/install_launchagents.sh stop       # unload agent
#
# Renders scripts/launchd/com.agentic-memory.kernel-api.plist.in with XML
# escaping; never embeds secrets in the plist.
set -euo pipefail
cd "$(dirname "$0")/.."

ROOT="$(pwd)"
AGENT_DIR="$HOME/Library/LaunchAgents"
SRC_DIR="scripts/launchd"
KERNEL_SCRIPT="$ROOT/scripts/kernel_api_server.sh"
LOG_DIR="$ROOT/memory"
SOCKET_PATH="${MEMORY_KERNEL_SOCKET:-$ROOT/memory/run/kernel.sock}"
PLISTS=(
    "com.agentic-memory.kernel-api.plist"
)

render_plist() {
    local template="$1"
    python3 -c '
import sys
from pathlib import Path
from xml.sax.saxutils import escape

tmpl, root, script, sock, log_dir = sys.argv[1:6]
text = Path(tmpl).read_text(encoding="utf-8")
for key, val in (
    ("__ROOT__", root),
    ("__KERNEL_SCRIPT__", script),
    ("__SOCKET_PATH__", sock),
    ("__LOG_DIR__", log_dir),
):
    text = text.replace(key, escape(val, {"\"": "&quot;"}))
sys.stdout.write(text)
' "$template" "$ROOT" "$KERNEL_SCRIPT" "$SOCKET_PATH" "$LOG_DIR"
}

case "${1:-load}" in
    stop|--uninstall|uninstall)
        for p in "${PLISTS[@]}"; do
            launchctl unload "$AGENT_DIR/$p" 2>/dev/null || true
            echo "unloaded $p"
        done
        exit 0
        ;;
    --dry-run)
        for p in "${PLISTS[@]}"; do
            tmpl="$SRC_DIR/$p.in"
            if [[ ! -f "$tmpl" ]]; then
                echo "ERROR: $tmpl not found" >&2
                exit 1
            fi
            echo "# Would install to: $AGENT_DIR/$p"
            render_plist "$tmpl"
        done
        exit 0
        ;;
    load|"")
        mkdir -p "$AGENT_DIR"
        for p in "${PLISTS[@]}"; do
            tmpl="$SRC_DIR/$p.in"
            dst="$AGENT_DIR/$p"
            if [[ -L "$dst" ]]; then
                echo "ERROR: refusing symlink destination: $dst" >&2
                exit 1
            fi
            if [[ -f "$tmpl" ]]; then
                render_plist "$tmpl" > "$dst"
                chmod 644 "$dst"
                echo "installed $p (rendered from $tmpl)"
            elif [[ ! -f "$dst" ]]; then
                echo "ERROR: $tmpl and $dst not found" >&2
                exit 1
            fi
            launchctl unload "$dst" 2>/dev/null || true
            launchctl load "$dst"
            echo "loaded $p"
        done
        echo "Done. Services will start now and at every login."
        ;;
    *)
        echo "Usage: $0 [load|--dry-run|stop]" >&2
        exit 1
        ;;
esac