#!/usr/bin/env bash
# Start the agentic-memory REST API server (canonical port 9876, serving unified
# /metrics, /healthz, /readyz) + Streamlit dashboard for local dev.
# Optionally starts standalone Prometheus exporter on MEMORY_METRICS_PORT (e.g. 9464).
# For reboot-stable operation, use scripts/install_launchagents.sh instead.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."

export OBJC_DISABLE_INITIALIZE_FORK_SAFETY=YES
export HF_HUB_OFFLINE=1
export PYTHONPATH="$(pwd)"
export MEMORY_DB_PATH="${MEMORY_DB_PATH:-$(pwd)/memory/memory.db}"

MEM_DIR="$(dirname "$MEMORY_DB_PATH")"
API_PORT="${MEMORY_API_PORT:-9876}"
DASH_PORT="${MEMORY_DASHBOARD_PORT:-8501}"
METRICS_PORT="${MEMORY_METRICS_PORT:-}"
TOKEN_FILE="$MEM_DIR/.api_token"
API_PID_FILE="$MEM_DIR/.api_server.pid"
DASH_PID_FILE="$MEM_DIR/.dashboard.pid"
METRICS_PID_FILE="$MEM_DIR/.metrics_server.pid"

for f in "$TOKEN_FILE" "$API_PID_FILE" "$DASH_PID_FILE" "$METRICS_PID_FILE"; do
    if [[ -L "$f" ]]; then
        echo "ERROR: refusing symlink file: $f" >&2
        exit 1
    fi
done

mkdir -p "$MEM_DIR"

API_PID=""
DASH_PID=""
METRICS_PID=""

pid_alive() {
    local pid="$1"
    [[ -n "$pid" ]] || return 1
    kill -0 "$pid" 2>/dev/null || return 1
    local stat
    stat="$(ps -o stat= -p "$pid" 2>/dev/null | tr -d '[:space:]')" || return 1
    [[ -n "$stat" && "$stat" != Z* ]]
}

cleanup() {
    local pid
    for pid in "$METRICS_PID" "$DASH_PID" "$API_PID"; do
        if pid_alive "$pid"; then
            kill "$pid" 2>/dev/null || true
            wait "$pid" 2>/dev/null || true
        fi
    done
    rm -f "$API_PID_FILE" "$DASH_PID_FILE" "$METRICS_PID_FILE"
    exit 0
}
trap cleanup SIGTERM SIGINT SIGHUP

echo "Starting REST API server on 127.0.0.1:${API_PORT} (unified /metrics enabled) ..."
venv/bin/python cli.py api --port "$API_PORT" --host 127.0.0.1 --db "$MEMORY_DB_PATH" > "$MEM_DIR/rest_api.manual.log" 2>&1 &
API_PID=$!
printf '%s\n' "$API_PID" > "$API_PID_FILE"

if [[ -n "$METRICS_PORT" ]]; then
    echo "Starting standalone metrics server on 127.0.0.1:${METRICS_PORT} ..."
    METRICS_ARGS=(--host 127.0.0.1 --port "$METRICS_PORT" --db "$MEMORY_DB_PATH")
    if [[ -f "$TOKEN_FILE" && ! -L "$TOKEN_FILE" ]]; then
        METRICS_ARGS+=(--token-file "$TOKEN_FILE")
    fi
    venv/bin/python metrics_server.py "${METRICS_ARGS[@]}" > "$MEM_DIR/metrics_server.manual.log" 2>&1 &
    METRICS_PID=$!
    printf '%s\n' "$METRICS_PID" > "$METRICS_PID_FILE"
fi

echo "Starting Streamlit dashboard on 127.0.0.1:${DASH_PORT} ..."
venv/bin/python venv/bin/streamlit run dashboard.py \
    --server.port "$DASH_PORT" --server.address 127.0.0.1 --server.headless true > "$MEM_DIR/dashboard.manual.log" 2>&1 &
DASH_PID=$!
printf '%s\n' "$DASH_PID" > "$DASH_PID_FILE"

echo "Done. API: http://127.0.0.1:${API_PORT} (/metrics, /healthz, /readyz)  Dashboard: http://127.0.0.1:${DASH_PORT}"
while true; do
    for pid in "$API_PID" "$DASH_PID" ${METRICS_PID:+"$METRICS_PID"}; do
        if ! pid_alive "$pid"; then
            cleanup
        fi
    done
    sleep 1
done
