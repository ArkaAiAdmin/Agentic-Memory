#!/usr/bin/env bash
#
# install_launchagent.sh — install the agentic-memory background worker
# as a macOS launchd LaunchAgent.
#
# Why: the task_queue is drained by background_worker.py. The cron
# scheduler runs background_worker --drain every 5 min as the primary
# path. The launchd agent provides an independent fallback: it also runs
# --drain with a 300s throttle between invocations, so the queue keeps
# draining even if the cron scheduler is temporarily down.
#
# Design: --drain mode uses the "background_worker_drain" lock (mode-
# specific, separate from the cron scheduler's drain lock, so both paths
# coexist without contention). The old --interval=N persistent mode was
# removed because it held the background_worker flock permanently,
# starving all cron drain ticks and blocking enqueue_task.py inserts
# while a slow task was processing.
#
# Usage:
#     bash cron/install_launchagent.sh           # install + load
#     bash cron/install_launchagent.sh --uninstall
#     bash cron/install_launchagent.sh --show       # print resolved plist path
#     bash cron/install_launchagent.sh --dry-run   # print plist, don't install
#
set -euo pipefail

SCRIPT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" >/dev/null 2>&1 && pwd )"
ROOT="$( cd "$SCRIPT_DIR/.." >/dev/null 2>&1 && pwd )"
if [ -x "$HOME/.local/bin/agentic-memory-python" ]; then
    VENV_PY="$HOME/.local/bin/agentic-memory-python"
else
    VENV_PY="$ROOT/venv/bin/python"
fi
DB_PATH="$ROOT/memory/memory.db"
LOG_DIR="$ROOT/memory"

TOKEN_FILE="$ROOT/memory/.api_token"

PLISTS=(
    "com.agentic-memory.background-worker"
    "com.agentic-memory.journal-reconciler"
)

# NEVER extract or embed memory.toml tokens into a world-readable (chmod 644)
# launchd plist. Instead strip MEMORY_API_TOKEN and pass MEMORY_API_TOKEN_FILE
# pointing at the 0600 token file read at runtime. Also hoist ThrottleInterval
# to the top level of the plist dict if nested under KeepAlive.
render_plist() {
    local plist_name="$1"
    python3 -c '
import plistlib, re, sys
from pathlib import Path
from xml.sax.saxutils import escape

tmpl, venv_py, db_path, log_dir, root, token_file = sys.argv[1:7]
text = Path(tmpl).read_text(encoding="utf-8")
for key, val in (
    ("__VENV_PY__", venv_py),
    ("__DB_PATH__", db_path),
    ("__LOG_DIR__", log_dir),
    ("__ROOT__", root),
    ("__SYNC_TOKEN__", ""),
):
    text = text.replace(key, escape(val, {"\"": "&quot;"}))
raw = re.sub(rb"<!--.*?-->", b"", text.encode("utf-8"), flags=re.DOTALL)
data = plistlib.loads(raw)
env = data.get("EnvironmentVariables")
if isinstance(env, dict):
    env.pop("MEMORY_API_TOKEN", None)
    env["MEMORY_API_TOKEN_FILE"] = token_file
ka = data.get("KeepAlive")
if isinstance(ka, dict) and "ThrottleInterval" in ka:
    data.setdefault("ThrottleInterval", ka.pop("ThrottleInterval"))
sys.stdout.buffer.write(plistlib.dumps(data, fmt=plistlib.FMT_XML))
' "$SCRIPT_DIR/$plist_name.plist.in" "$VENV_PY" "$DB_PATH" "$LOG_DIR" "$ROOT" "$TOKEN_FILE"
}

case "${1:-install}" in
    --uninstall|uninstall)
        for p in "${PLISTS[@]}"; do
            plist_dst="$HOME/Library/LaunchAgents/$p.plist"
            echo "Unloading + removing $plist_dst"
            launchctl unload "$plist_dst" 2>/dev/null || true
            rm -f "$plist_dst"
        done
        echo "Done. Workers will stop at next launchd cycle."
        ;;
    --show)
        for p in "${PLISTS[@]}"; do
            echo "$HOME/Library/LaunchAgents/$p.plist"
        done
        ;;
    --dry-run)
        for p in "${PLISTS[@]}"; do
            echo "# Would install to: $HOME/Library/LaunchAgents/$p.plist"
            render_plist "$p"
        done
        ;;
    install|"")
        # Validate python + worker exist before installing a wedged agent.
        if [ ! -x "$VENV_PY" ]; then
            echo "ERROR: venv python not found at $VENV_PY" >&2
            echo "       Run the project's venv bootstrap first." >&2
            exit 1
        fi
        if [ ! -f "$ROOT/background/background_worker.py" ]; then
            echo "ERROR: worker not found at $ROOT/background/background_worker.py" >&2
            exit 1
        fi
        mkdir -p "$HOME/Library/LaunchAgents"
        for p in "${PLISTS[@]}"; do
            plist_dst="$HOME/Library/LaunchAgents/$p.plist"
            if [ -L "$plist_dst" ]; then
                echo "ERROR: refusing symlink destination: $plist_dst" >&2
                exit 1
            fi
            render_plist "$p" > "$plist_dst"
            chmod 644 "$plist_dst"
            # Load (or reload if already loaded). Errors here are non-fatal.
            if launchctl load "$plist_dst" 2>/dev/null; then
                echo "Loaded $plist_dst — service starts now + on login/boot."
            else
                # Already loaded? Try unload→load to pick up changes.
                launchctl unload "$plist_dst" 2>/dev/null || true
                if launchctl load "$plist_dst" 2>/dev/null; then
                    echo "Re-loaded $plist_dst."
                else
                    echo "WARN: launchctl load failed for $plist_dst." >&2
                fi
            fi
        done
        ;;
    *)
        echo "Unknown arg: $1" >&2
        echo "Usage: bash cron/install_launchagent.sh [install|--uninstall|--show|--dry-run]" >&2
        exit 1
        ;;
esac
