#!/usr/bin/env bash
# Install launchd agent so the agentic-memory kernel API server (9876, the
# Desktop IDE harness bridge) starts at login and restarts on crash
# (reboot-stable).
#
#   ./scripts/install_launchagents.sh       # load agent
#   ./scripts/install_launchagents.sh stop  # unload agent
#
# Note: only com.agentic-memory.kernel-api.plist is shipped in scripts/launchd/.
# Launch the Streamlit dashboard manually with `agentic-memory-dashboard`.
#
# The old com.agentic-memory.rest-api launchd job instance is retired to prevent
# supervisor contention with the harness kernel for the memory.db flock (this retires
# the persistent background service instance, not the port itself; 9879 remains the
# standalone REST/WS API server port). Its plist is kept on disk as
# com.agentic-memory.rest-api.plist.disabled.
set -euo pipefail
cd "$(dirname "$0")/.."

AGENT_DIR="$HOME/Library/LaunchAgents"
SRC_DIR="scripts/launchd"
PLISTS=(
    "com.agentic-memory.kernel-api.plist"
)

if [[ "${1:-load}" == "stop" ]]; then
    for p in "${PLISTS[@]}"; do
        launchctl unload "$AGENT_DIR/$p" 2>/dev/null || true
        echo "unloaded $p"
    done
    exit 0
fi

for p in "${PLISTS[@]}"; do
    if [[ -f "$SRC_DIR/$p" ]]; then
        cp "$SRC_DIR/$p" "$AGENT_DIR/$p"
        echo "installed $p (from scripts/launchd)"
    elif [[ ! -f "$AGENT_DIR/$p" ]]; then
        echo "ERROR: $AGENT_DIR/$p not found" >&2
        exit 1
    fi
    launchctl unload "$AGENT_DIR/$p" 2>/dev/null || true
    launchctl load "$AGENT_DIR/$p"
    echo "loaded $p"
done
echo "Done. Services will start now and at every login."