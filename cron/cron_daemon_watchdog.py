#!/usr/bin/env python3
"""Cron daemon watchdog — restart the auto-save daemon if it is dead.

The auto-save daemon (background/auto_save.py daemon) drains the async
inbox. If it crashes or is killed, new tool-complete events queue up in
the inbox but are never persisted. This watchdog:

  1. Checks the daemon PID file via inbox._is_daemon_running().
  2. If the daemon is not running, starts a new one as a background
     subprocess (no shell, no venv activation needed because this
     script runs inside the venv).
  3. Logs to memory/watchdog-daemon.log.

Usage (in crontab, every 5 minutes):
  */5 * * * * $VENV_PY $ROOT/cron/cron_daemon_watchdog.py >> $LOG_DIR/watchdog-daemon.log 2>&1
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from typing import cast

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from infra.infrastructure import resolve_active_memory_dir
from infra.log import setup_logging
logger = setup_logging("cron_daemon_watchdog")
LOG_FILE = resolve_active_memory_dir() / "watchdog-daemon.log"
STATE_FILE = resolve_active_memory_dir() / ".daemon_watchdog_state.json"

BACKOFF_BASE_S = 30.0
BACKOFF_MAX_S = 900.0
ALERT_FAILURE_THRESHOLD = 3
STABLE_RESET_S = 1800.0


def _load_state() -> dict[str, float | int]:
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {
                "consecutive_restarts": int(data.get("consecutive_restarts", 0)),
                "last_restart_ts": float(data.get("last_restart_ts", 0.0)),
            }
    except (OSError, ValueError, TypeError):
        pass
    return {"consecutive_restarts": 0, "last_restart_ts": 0.0}


def _save_state(state: dict[str, float | int]) -> None:
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps(state), encoding="utf-8")
    except OSError:
        pass


def _backoff_seconds(consecutive_restarts: int) -> float:
    if consecutive_restarts <= 0:
        return 0.0
    return float(min(BACKOFF_MAX_S, BACKOFF_BASE_S * (2 ** min(consecutive_restarts - 1, 10))))


def _acquire_lock_or_fail() -> None:
    try:
        from _flock import acquire_lock_or_exit
    except ImportError:
        try:
            from cron._flock import acquire_lock_or_exit
        except ImportError:
            log("ERROR: _flock module unavailable — refusing to run unlocked")
            sys.exit(1)
    acquire_lock_or_exit("cron_daemon_watchdog")


def log(msg: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"{ts} cron_daemon_watchdog: {msg}"
    print(line, flush=True)
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def is_daemon_running() -> bool:
    from background.inbox import _is_daemon_running, _is_daemon_lock_held

    # Use flock as the primary liveness signal. The PID file has a race
    # window: between writing the PID and the daemon actually starting,
    # the watchdog can see a stale or missing PID and spawn a duplicate.
    # The flock is held immediately at daemon startup, so it is the
    # authoritative signal. Only fall back to PID check if the flock
    # file doesn't exist yet (no daemon ever started).
    if _is_daemon_lock_held():
        return True
    return cast(bool, _is_daemon_running())


def start_daemon() -> bool:
    daemon_script = REPO / "background" / "auto_save.py"
    python_exe = sys.executable
    try:
        subprocess.Popen(
            [python_exe, str(daemon_script), "daemon"],
            cwd=str(REPO),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
        )
        log("started auto-save daemon")
        return True
    except OSError as e:
        log(f"failed to start daemon: {e}")
        return False


def main() -> int:
    if "--help" in sys.argv[1:] or "-h" in sys.argv[1:]:
        print("usage: %s [-h|--help]" % sys.argv[0], file=sys.stderr)
        print("Watchdog — restarts the auto-save daemon with bounded backoff.", file=sys.stderr)
        return 0

    now = time.time()
    state = _load_state()
    restarts = int(state["consecutive_restarts"])
    last_ts = float(state["last_restart_ts"])

    if is_daemon_running():
        if restarts > 0 and (now - last_ts) >= STABLE_RESET_S:
            _save_state({"consecutive_restarts": 0, "last_restart_ts": 0.0})
        return 0

    delay = _backoff_seconds(restarts)
    if restarts > 0 and (now - last_ts) < delay:
        remaining = int(delay - (now - last_ts))
        log(f"daemon down — restart suppressed by backoff ({remaining}s remaining, count={restarts})")
        return 0

    log("daemon is NOT running — restarting")
    ok = start_daemon()
    restarts += 1
    _save_state({"consecutive_restarts": restarts, "last_restart_ts": now})
    if restarts >= ALERT_FAILURE_THRESHOLD:
        try:
            from infra.alert import alert

            next_backoff = int(_backoff_seconds(restarts))
            alert(
                "error",
                "Auto-save daemon repeated crashes",
                f"restart_attempts={restarts}, next_backoff_s={next_backoff}, last_start_ok={ok}",
            )
        except Exception:
            log("failed to emit repeated-crash alert")
    return 0 if ok else 1


if __name__ == "__main__":
    if "--help" in sys.argv[1:] or "-h" in sys.argv[1:]:
        sys.exit(main())
    setup_logging("cron_daemon_watchdog", level="INFO", fmt="%(asctime)s %(name)s %(levelname)s %(message)s")
    _acquire_lock_or_fail()
    sys.exit(main())
