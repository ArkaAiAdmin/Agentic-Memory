#!/usr/bin/env bash
# Kernel API server supervisor for the desktop harness (agentic-memory-ide).
# Durability rules:
#   1. long-running supervisor owned by launchd (com.agentic-memory.kernel-api),
#      so there is always a launchd-managed process guarding port 9876.
#   2. Reads the live Bearer token from memory/.api_token (the same file the
#      harness's get_or_create_api_token() uses), so auth always matches.
#   3. If 127.0.0.1:9876 already answers /healthz, does nothing and re-checks
#      in a few seconds (no double-bind, no fight with a harness-owned kernel).
#   4. When the port is dead (harness died/never started/crashed), spawns the
#      kernel exactly like the harness would (same --db, --port, env) and
#      foreground-waits on it, respawning on every crash.
#   5. On SIGTERM/SIGINT (launchctl bootout / shutdown), tears down the child
#      and exits cleanly -> no fighting launchd teardown.
set -euo pipefail

HOST=127.0.0.1
PORT=9876
REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
DB_PATH="$REPO_DIR/memory/memory.db"
TOKEN_FILE="$REPO_DIR/memory/.api_token"
CHECK_INTERVAL=15

cleanup() {
    if [[ -n "${CHILD_PID:-}" ]] && kill -0 "$CHILD_PID" 2>/dev/null; then
        kill "$CHILD_PID" 2>/dev/null || true
        wait "$CHILD_PID" 2>/dev/null || true
    fi
    exit 0
}
trap cleanup SIGTERM SIGINT SIGHUP

resolve_token() {
    # Token: use the harness-owned 0600 regular file only (never symlinks).
    if [[ -L "$TOKEN_FILE" ]]; then
        echo "ERROR: refusing symlink token file: $TOKEN_FILE" >&2
        return 1
    fi
    if [[ -f "$TOKEN_FILE" ]]; then
        tr -d '[:space:]' < "$TOKEN_FILE"
    fi
}

port_healthy() {
    local tok="$1"
    [[ -n "$tok" ]] || return 1
    # Reject control characters before feeding into curl -K - config.
    [[ "$tok" != *$'\n'* && "$tok" != *$'\r'* ]] || return 1
    local escaped_tok
    escaped_tok="${tok//\\/\\\\}"
    escaped_tok="${escaped_tok//\"/\\\"}"
    printf 'header = "Authorization: Bearer %s"\n' "$escaped_tok" | curl -sf -m 2 -K - "http://$HOST:$PORT/healthz" >/dev/null 2>&1
}

while true; do
    if [[ -L "$TOKEN_FILE" ]]; then
        echo "ERROR: refusing symlink token file: $TOKEN_FILE" >&2
        exit 1
    fi
    TOKEN="$(resolve_token || true)"
    if [[ -z "$TOKEN" ]]; then
        /usr/bin/python3 -c '
import os, secrets, sys
path = sys.argv[1]
if os.path.islink(path):
    raise SystemExit(1)
tok = secrets.token_urlsafe(48)
os.makedirs(os.path.dirname(path), exist_ok=True)
flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
try:
    fd = os.open(path, flags, 0o600)
    try:
        os.write(fd, tok.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
except FileExistsError:
    pass
' "$TOKEN_FILE"
        TOKEN="$(resolve_token || true)"
    fi

    if port_healthy "$TOKEN"; then
        sleep "$CHECK_INTERVAL" &
        wait $! || true
        continue
    fi

    umask 077
    export AGENTIC_MEMORY_DIR="$REPO_DIR"
    export MEMORY_AGENT_ID=ami
    export MEMORY_SYNC_LISTEN_PORT=9880
    export MEMORY_AUTH_MODE=closed
    export MEMORY_API_TOKEN="$TOKEN"
    export MEMORY_KERNEL_SOCKET="${MEMORY_KERNEL_SOCKET:-$REPO_DIR/memory/run/kernel.sock}"
    export MEMORY_EMBEDDING_DAEMON_SERVER=1
    export PYTHONUNBUFFERED=1
    export OBJC_DISABLE_INITIALIZE_FORK_SAFETY=YES
    export HF_HUB_OFFLINE=1
    export RAYON_NUM_THREADS="${RAYON_NUM_THREADS:-1}"
    export OMP_NUM_THREADS="${OMP_NUM_THREADS:-1}"
    export OPENBLAS_NUM_THREADS="${OPENBLAS_NUM_THREADS:-1}"
    export MKL_NUM_THREADS="${MKL_NUM_THREADS:-1}"
    export VECLIB_MAXIMUM_THREADS="${VECLIB_MAXIMUM_THREADS:-1}"
    export NUMEXPR_NUM_THREADS="${NUMEXPR_NUM_THREADS:-1}"
    export TOKENIZERS_PARALLELISM="${TOKENIZERS_PARALLELISM:-false}"
    export PYTHONPATH="$REPO_DIR"

    "$REPO_DIR/venv/bin/python" "$REPO_DIR/cli.py" api \
        --db "$DB_PATH" --port "$PORT" --host "$HOST" \
        --unix-socket "$MEMORY_KERNEL_SOCKET" &
    CHILD_PID=$!
    wait "$CHILD_PID" || true
    unset CHILD_PID
    sleep 2
done