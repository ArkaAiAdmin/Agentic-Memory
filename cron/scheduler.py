#!/usr/bin/env python3
"""Consolidated cron scheduler — replaces 39 crontab entries with 1.

Runs every 5 minutes via a single crontab entry. Determines which jobs
are due based on their frequency tier and current time, then runs them
sequentially as subprocesses.

Usage:
    python cron/scheduler.py              # run due jobs
    python cron/scheduler.py --dry-run    # show what would run
    python cron/scheduler.py --list       # list all jobs and next run times
    python cron/scheduler.py --status     # show recent cron_runs summary
    python cron/scheduler.py --no-flock   # skip process-singleton lock
                                            (observability via pipeline-coverage)
    MEMORY_CRON_NO_FLOCK=1 python cron/scheduler.py  # same, via env
"""

from __future__ import annotations

import json
import logging
from logging.handlers import RotatingFileHandler
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

# Ensure repo root is on sys.path
SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(REPO_ROOT))

from cron._timestamps import parse_utc_timestamp as _parse_utc_timestamp
from cron.jobs import JOBS

# Lock to prevent overlapping scheduler instances
try:
    from cron._flock import acquire_lock_or_exit as _sched_lock
except ImportError:
    _sched_lock = None  # flock module not available; continue without lock


# ---------------------------------------------------------------------------
# Frequency matching
# ---------------------------------------------------------------------------

def _is_due(job: dict, now: datetime) -> bool:
    """Check if a job is due to run at the given time."""
    freq = job.get("freq", "5m")
    offset_min = job.get("offset_min", 0)
    current_minute = now.hour * 60 + now.minute

    if freq == "5m":
        # Run every 5 minutes, offset by offset_min
        return current_minute % 5 == (offset_min % 5)

    elif freq == "15m":
        # Run every 15 minutes
        return current_minute % 15 == (offset_min % 15)

    elif freq == "30m":
        return current_minute % 30 == (offset_min % 30)

    elif freq == "1h":
        # Run once per hour at the specified minute offset
        return now.minute == (offset_min % 60)

    elif freq == "6h":
        # Run every 6 hours at the specified minute
        return now.minute == (offset_min % 60) and now.hour % 6 == 0

    elif freq == "1d":
        # Run once per day at the specified minute offset (from midnight)
        target_minute = offset_min % 1440
        return current_minute == target_minute

    elif freq == "1w":
        # Run once per week on the specified day-of-week
        dow = job.get("dow", 0)  # 0=Sunday
        if now.weekday() != dow:
            return False
        target_minute = offset_min % 1440
        return current_minute == target_minute

    elif freq == "1m":
        # Run once per month on the specified day-of-month
        dom = job.get("dom", 1)
        if now.day != dom:
            return False
        target_minute = offset_min % 1440
        return current_minute == target_minute

    return False


def get_due_jobs(now: datetime | None = None) -> list[str]:
    """Return list of job names that are due to run at the given time."""
    if now is None:
        now = datetime.now(timezone.utc)
    return [name for name, job in JOBS.items() if _is_due(job, now)]


# ---------------------------------------------------------------------------
# Job execution
# ---------------------------------------------------------------------------

def _check_debounce_inproc(conn, task_type: str, debounce_seconds: int) -> tuple[bool, str]:
    """Return (is_debounced, reason_str) using UTC-aware SQLite/ISO timestamps.

    Uses SQLite ``julianday()`` filtering/ordering so mixed ISO-8601 and SQLite
    timestamps or malformed rows cannot mask newer completions, and explicitly
    filters out legacy ``completed_at IS NULL`` rows.
    """
    if debounce_seconds <= 0:
        return False, ""
    row = conn.execute(
        "SELECT completed_at FROM task_queue "
        "WHERE task_type = ? AND status = 'completed' "
        "AND completed_at IS NOT NULL "
        "AND julianday(completed_at) IS NOT NULL "
        "ORDER BY julianday(completed_at) DESC LIMIT 1",
        (task_type,),
    ).fetchone()
    if not row or not row[0]:
        return False, ""
    completed_ts = _parse_utc_timestamp(row[0])
    if completed_ts is None:
        return False, ""
    elapsed = time.time() - completed_ts
    if elapsed < debounce_seconds:
        return True, f"last_completed={elapsed:.1f}s ago, debounce={debounce_seconds}s"
    return False, ""


_UNHANDLED_INPROC_ENV_KEYS: frozenset[str] = frozenset({
    "MEMORY_CRON_TENANT_ID",
    "MEMORY_TENANT_ID",
    "MEMORY_WRITE_QUEUE_SESSION_TIMEOUT",
    "MEMORY_WRITE_QUEUE_RESP_TIMEOUT_S",
    "MEMORY_WRITE_QUEUE_IDLE_S",
})

_ALLOWED_RECONCILER_ENV_KEYS: frozenset[str] = frozenset({
    "MEMORY_DB_PATH",
    "MEMORY_CRON_JOURNAL_FASTPATH",
})


def _is_supported_reconciler_drain_args(args: list[str]) -> bool:
    """Return True iff *args* are a supported one-shot ``--drain`` invocation."""
    drain = False
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--drain":
            drain = True
            i += 1
        elif tok.startswith("--max-entries="):
            raw = tok.split("=", 1)[1]
            if not (raw and raw.isascii() and raw.isdigit()):
                return False
            i += 1
        elif tok == "--max-entries":
            if i + 1 >= len(args):
                return False
            raw = args[i + 1]
            if not (raw and raw.isascii() and raw.isdigit()):
                return False
            i += 2
        else:
            return False
    return drain


def _run_journal_reconciler_precheck(
    name: str,
    args: list[str],
    env_extra: dict[str, str],
) -> dict | None:
    """Fail-closed read-only pre-check skipping idle ``journal_reconciler`` spawns.

    Returns a completed result dict when a strictly read-only check proves every
    ``write_journal`` row has ``status = 'applied'``.  Returns ``None`` on any
    opt-out flag, unhandled args/env, unapplied row (including ``pending``,
    ``processing``, ``in_progress``, ``retrying``, ``failed``, ``staged``, or
    ``NULL``), missing file/table, unexpected schema, lock, or SQLite error so
    the caller falls through to spawning the normal subprocess.
    """
    if not _is_fastpath_enabled("MEMORY_CRON_JOURNAL_FASTPATH", env_extra):
        return None
    if any(k not in _ALLOWED_RECONCILER_ENV_KEYS for k in env_extra):
        return None
    if not _is_supported_reconciler_drain_args(args[1:]):
        return None

    t0 = time.perf_counter()
    try:
        from background.journal_reconciler import _resolve_paths, has_unapplied_entries

        cron_db_path: Path | None = None
        if "MEMORY_DB_PATH" in env_extra:
            env_db = env_extra["MEMORY_DB_PATH"].strip()
            if not env_db:
                return None
            resolved_db = _resolve_repo_path(env_db).resolve()
            target_base = resolved_db.parent
            if not (target_base / "memory.db").is_file():
                return None
            journal_path = target_base / "journal.db"
            cron_db_path = target_base / "memory.db"
        else:
            target_base, journal_path = _resolve_paths()
            if cron_db_path is None:
                cron_db_path = target_base / "memory.db"

        if has_unapplied_entries(journal_path):
            return None
    except Exception:
        return None

    duration_ms = int((time.perf_counter() - t0) * 1000)
    output = "skipped: no unapplied journal entries"
    try:
        from cron.cron_runs import record_complete, record_start

        row_id = record_start(name, db_path=cron_db_path)
        record_complete(
            row_id,
            status="completed",
            duration_ms=duration_ms,
            error=None,
            output=output,
            db_path=cron_db_path,
        )
    except Exception:
        pass
    return {
        "status": "completed",
        "duration_ms": duration_ms,
        "returncode": 0,
        "output": output,
    }


def _resolve_repo_path(raw: str) -> Path:
    """Resolve a path string against REPO_ROOT when relative."""
    p = Path(raw)
    return p if p.is_absolute() else (REPO_ROOT / p)


_TRUTHY_FASTPATH_VALUES: frozenset[str] = frozenset({"", "1", "true", "yes", "on"})

_ALLOWED_DAEMON_WATCHDOG_ENV_KEYS: frozenset[str] = frozenset({
    "MEMORY_CRON_DAEMON_WATCHDOG_FASTPATH",
})
_ALLOWED_SYNC_USAGE_ENV_KEYS: frozenset[str] = frozenset({
    "MEMORY_DB_PATH",
    "MEMORY_CRON_SYNC_USAGE_FASTPATH",
})
_ALLOWED_REAP_STALE_ENV_KEYS: frozenset[str] = frozenset({
    "MEMORY_DB_PATH",
    "MEMORY_CRON_REAP_STALE_FASTPATH",
})

# Mirror cron/cron_reap_stale_tasks.py + coordination/{durability,messaging}.py
_REAP_TASK_ABANDON_TIMEOUT_S = 600  # 10 minutes
_REAP_STALE_PENDING_DAYS = 7
_REAP_DEAD_LETTER_DAYS = 7
_REAP_HEARTBEAT_TIMEOUT_S = 300  # coordination.durability.HEARTBEAT_TIMEOUT

# NOTE (schema v91 frozen): agent_messages (indexes: to_agent+status, from_agent, tenant_id)
# and agent_heartbeats (PK: agent_id) perform table scans here, matching the subprocess
# cron_reap_stale_tasks.py; acceptable residual on small coordination tables without a new migration.
# shared_tasks uses idx_shared_tasks_status; file_locks uses covering idx_file_locks_expires.
_REAP_HAS_WORK_SQL = """
SELECT EXISTS (
    SELECT 1 FROM shared_tasks WHERE status = 'active' AND updated_at < ?
    UNION ALL
    SELECT 1 FROM shared_tasks WHERE status = 'pending' AND created_at < ?
    UNION ALL
    SELECT 1 FROM agent_messages WHERE status = 'pending' AND created_at < ?
    UNION ALL
    SELECT 1 FROM file_locks WHERE expires_at < ?
    UNION ALL
    SELECT 1 FROM agent_heartbeats WHERE last_heartbeat < ?
)
"""


def _is_fastpath_enabled(flag_name: str, env_extra: dict[str, str]) -> bool:
    """Return True iff *flag_name* is unset/blank or explicitly truthy.

    Values are normalized with ``.strip().lower()``; falsey or unknown values
    fail closed (return ``False``) so the caller falls through to subprocess.
    """
    for raw in (os.environ.get(flag_name), env_extra.get(flag_name)):
        if raw is not None and raw.strip().lower() not in _TRUTHY_FASTPATH_VALUES:
            return False
    return True


def _resolve_memory_dir_for_precheck(env_extra: dict[str, str]) -> Path | None:
    """Resolve the active memory directory for a read-only cron pre-check."""
    if "MEMORY_DB_PATH" in env_extra:
        raw = env_extra["MEMORY_DB_PATH"].strip()
        if not raw:
            return None
        return _resolve_repo_path(raw).parent
    env_db = os.environ.get("MEMORY_DB_PATH", "").strip()
    if env_db:
        return _resolve_repo_path(env_db).parent
    from infra.infrastructure import resolve_active_memory_dir

    # Subprocesses spawned by _run_job execute with cwd=REPO_ROOT.
    # Avoid letting a foreign caller cwd with a local memory/memory.db diverge.
    if Path.cwd().resolve() != REPO_ROOT.resolve():
        repo_local = REPO_ROOT / "memory"
        if (repo_local / "memory.db").is_file():
            return repo_local
        cwd_local = Path.cwd() / "memory"
        if (cwd_local / "memory.db").is_file():
            from infra.infrastructure import get_memory_paths

            _, _, global_mem = get_memory_paths()
            return Path(global_mem)
    return resolve_active_memory_dir()


def _resolve_cron_db_path_for_precheck(
    env_extra: dict[str, str],
    mem_dir: Path | None,
) -> Path | None:
    """Resolve the exact ``cron_runs`` DB path for a pre-check, preserving custom filenames."""
    if "MEMORY_DB_PATH" in env_extra:
        raw = env_extra["MEMORY_DB_PATH"].strip()
        return _resolve_repo_path(raw) if raw else None
    env_db = os.environ.get("MEMORY_DB_PATH", "").strip()
    if env_db:
        return _resolve_repo_path(env_db)
    return (mem_dir / "memory.db") if mem_dir is not None else None


def _record_precheck_complete(
    name: str,
    cron_db_path: Path | None,
    duration_ms: int,
    output: str,
) -> dict:
    """Record a completed pre-check run in ``cron_runs`` and return result dict."""
    try:
        from cron.cron_runs import record_complete, record_start

        row_id = record_start(name, db_path=cron_db_path)
        record_complete(
            row_id,
            status="completed",
            duration_ms=duration_ms,
            error=None,
            output=output,
            db_path=cron_db_path,
        )
    except Exception:
        pass
    return {
        "status": "completed",
        "duration_ms": duration_ms,
        "returncode": 0,
        "output": output,
    }


def _open_readonly_sqlite(db_path: Path, *, timeout: float = 5.0):
    """Open *db_path* strictly read-only via ``mode=ro`` URI + ``query_only=1``."""
    import sqlite3 as _sqlite3

    conn = _sqlite3.connect(
        f"{db_path.resolve().as_uri()}?mode=ro",
        uri=True,
        timeout=timeout,
    )
    try:
        conn.execute("PRAGMA query_only=1")
    except Exception:
        conn.close()
        raise
    return conn


def _run_daemon_watchdog_precheck(
    name: str,
    args: list[str],
    env_extra: dict[str, str],
) -> dict | None:
    """Skip spawning ``cron_daemon_watchdog.py`` when daemon is already running.

    Fails closed (returns ``None``) on opt-out/unknown env flag, unhandled env
    or CLI args, ``is_daemon_running()`` returning ``False``, or any exception.
    """
    if not _is_fastpath_enabled("MEMORY_CRON_DAEMON_WATCHDOG_FASTPATH", env_extra):
        return None
    if any(k not in _ALLOWED_DAEMON_WATCHDOG_ENV_KEYS for k in env_extra):
        return None
    if args:
        return None
    env_db = os.environ.get("MEMORY_DB_PATH", "").strip()
    if env_db and not Path(env_db).is_absolute() and Path.cwd().resolve() != REPO_ROOT.resolve():
        return None

    t0 = time.perf_counter()
    try:
        from cron.cron_daemon_watchdog import is_daemon_running

        if not is_daemon_running():
            return None
        mem_dir = _resolve_memory_dir_for_precheck(env_extra)
        cron_db_path = _resolve_cron_db_path_for_precheck(env_extra, mem_dir)
    except Exception:
        return None

    duration_ms = int((time.perf_counter() - t0) * 1000)
    return _record_precheck_complete(
        name,
        cron_db_path,
        duration_ms,
        "skipped: daemon already running",
    )


def _run_sync_usage_precheck(
    name: str,
    args: list[str],
    env_extra: dict[str, str],
) -> dict | None:
    """Skip spawning ``cron_sync_usage.py`` when no cloud deployments exist.

    Opens ``cloud_state.db`` read-only (``mode=ro`` URI + ``PRAGMA query_only=1``)
    and skips only when the DB is missing or ``deployments`` is empty (and no
    active ``subscriptions`` exist when that table is present). Fails closed on
    any deployment, active subscription, or SQLite error.
    """
    if not _is_fastpath_enabled("MEMORY_CRON_SYNC_USAGE_FASTPATH", env_extra):
        return None
    if any(k not in _ALLOWED_SYNC_USAGE_ENV_KEYS for k in env_extra):
        return None
    if args:
        return None

    t0 = time.perf_counter()
    try:
        mem_dir = _resolve_memory_dir_for_precheck(env_extra)
        if mem_dir is None:
            return None
        cloud_db = mem_dir / "cloud_state.db"
        cron_db_path = _resolve_cron_db_path_for_precheck(env_extra, mem_dir)

        if not cloud_db.exists():
            output = "skipped: cloud_state.db not found"
        else:
            conn = _open_readonly_sqlite(cloud_db)
            try:
                if conn.execute("SELECT 1 FROM deployments LIMIT 1").fetchone() is not None:
                    return None
                has_subs = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='subscriptions'"
                ).fetchone()
                if has_subs is not None:
                    if (
                        conn.execute(
                            "SELECT 1 FROM subscriptions WHERE status = 'active' LIMIT 1"
                        ).fetchone()
                        is not None
                    ):
                        return None
            finally:
                conn.close()
            output = "skipped: no cloud deployments"
    except Exception:
        return None

    duration_ms = int((time.perf_counter() - t0) * 1000)
    return _record_precheck_complete(name, cron_db_path, duration_ms, output)


def _run_reap_stale_tasks_precheck(
    name: str,
    args: list[str],
    env_extra: dict[str, str],
) -> dict | None:
    """Skip spawning ``cron_reap_stale_tasks.py`` when no stale rows exist.

    Opens ``memory.db`` read-only (``mode=ro`` URI + ``PRAGMA query_only=1``)
    and evaluates a single ``SELECT EXISTS(...)`` matching all 5 predicates in
    ``cron_reap_stale_tasks.py`` verbatim. Fails closed on missing DB, any
    matching row, missing table, lock, or SQLite error.
    """
    if not _is_fastpath_enabled("MEMORY_CRON_REAP_STALE_FASTPATH", env_extra):
        return None
    if any(k not in _ALLOWED_REAP_STALE_ENV_KEYS for k in env_extra):
        return None
    if args:
        return None

    t0 = time.perf_counter()
    try:
        mem_dir = _resolve_memory_dir_for_precheck(env_extra)
        if mem_dir is None:
            return None
        memory_db = _resolve_cron_db_path_for_precheck(env_extra, mem_dir)
        if memory_db is None or not memory_db.exists():
            return None

        now = time.time()
        stale_active_cutoff = now - _REAP_TASK_ABANDON_TIMEOUT_S
        stale_pending_cutoff = now - (_REAP_STALE_PENDING_DAYS * 86400)
        dead_letter_cutoff = now - (_REAP_DEAD_LETTER_DAYS * 86400)
        stale_agent_cutoff = now - (_REAP_HEARTBEAT_TIMEOUT_S * 2)

        conn = _open_readonly_sqlite(memory_db)
        try:
            row = conn.execute(
                _REAP_HAS_WORK_SQL,
                (
                    stale_active_cutoff,
                    stale_pending_cutoff,
                    dead_letter_cutoff,
                    now,
                    stale_agent_cutoff,
                ),
            ).fetchone()
            if not row or row[0]:
                return None
        finally:
            conn.close()
    except Exception:
        return None

    duration_ms = int((time.perf_counter() - t0) * 1000)
    return _record_precheck_complete(
        name,
        memory_db,
        duration_ms,
        "skipped: no stale tasks, messages, locks, or agents",
    )


def _run_enqueue_in_process(
    name: str,
    args: list[str],
    env_extra: dict[str, str],
) -> dict | None:
    """Fast in-process enqueue path avoiding Python subprocess spawn overhead.

    Returns a job result dict when handled in-process, or ``None`` to fall back
    to the subprocess path (e.g. disabled via env flag, unhandled env keys, or
    unrecognized CLI args).
    """
    if os.environ.get("MEMORY_CRON_IN_PROCESS_ENQUEUE", "1") == "0":
        return None
    if env_extra.get("MEMORY_CRON_IN_PROCESS_ENQUEUE") == "0":
        return None
    if any(k in env_extra for k in _UNHANDLED_INPROC_ENV_KEYS):
        return None

    import argparse
    import sqlite3 as _sqlite3

    class _SilentParser(argparse.ArgumentParser):
        def error(self, message: str):  # type: ignore[override]
            raise ValueError(message)

    parser = _SilentParser(add_help=False)
    parser.add_argument("--task-type", required=True)
    parser.add_argument("--payload", default="{}")
    parser.add_argument("--db-path", default=None)
    parser.add_argument("--priority", type=int, default=0)
    parser.add_argument("--max-queue-size", type=int, default=500)
    parser.add_argument("--debounce-seconds", type=int, default=0)
    try:
        parsed, unknown = parser.parse_known_args(args)
    except (argparse.ArgumentError, SystemExit, ValueError):
        return None
    if unknown:
        return None

    t0 = time.perf_counter()

    from infra.infrastructure import resolve_active_memory_dir

    db_env = env_extra.get("MEMORY_DB_PATH") or os.environ.get("MEMORY_DB_PATH")
    db_path = (
        _resolve_repo_path(parsed.db_path)
        if parsed.db_path
        else (_resolve_repo_path(db_env) if db_env else resolve_active_memory_dir() / "memory.db")
    )

    def _record_early_failure(err: str) -> dict:
        duration_ms = int((time.perf_counter() - t0) * 1000)
        if db_path.exists():
            try:
                from cron.cron_runs import record_start, record_complete

                early_row_id = record_start(name, db_path=db_path)
                record_complete(
                    early_row_id,
                    status="failed",
                    duration_ms=duration_ms,
                    error=err,
                    db_path=db_path,
                )
            except Exception:
                pass
        return {
            "status": "failed",
            "returncode": 1,
            "duration_ms": duration_ms,
            "error": err,
        }

    payload_str = parsed.payload
    if payload_str.startswith("@"):
        payload_path = _resolve_repo_path(payload_str[1:])
        if not payload_path.exists():
            return _record_early_failure(f"payload file not found: {payload_path}")
        try:
            payload_str = payload_path.read_text()
        except OSError as exc:
            return _record_early_failure(f"failed to read payload file {payload_path}: {exc}")

    try:
        payload = json.loads(payload_str) if payload_str.strip() else {}
    except json.JSONDecodeError as exc:
        return _record_early_failure(f"invalid JSON payload: {exc}")

    if not db_path.exists():
        duration_ms = int((time.perf_counter() - t0) * 1000)
        return {
            "status": "failed",
            "returncode": 1,
            "duration_ms": duration_ms,
            "error": f"database not found at {db_path}",
        }

    try:
        from cron.cron_runs import record_start, record_complete

        row_id = record_start(name, db_path=db_path)
    except Exception:
        record_complete = None  # type: ignore[assignment]
        row_id = 0

    try:
        from background.background_queue import enqueue_task, init_task_queue
        from infra.db_write_queue import sqlite_write_queue

        last_exc: Exception | None = None
        output = ""
        for attempt in range(3):
            last_exc = None
            try:
                conn = sqlite_write_queue.start_session(db_path)
                try:
                    init_task_queue(conn)
                    debounced, reason = _check_debounce_inproc(
                        conn, parsed.task_type, parsed.debounce_seconds
                    )
                    if debounced:
                        output = f"skipped: debounce ({reason})"
                        break
                    task_id = enqueue_task(
                        conn,
                        parsed.task_type,
                        payload=payload,
                        priority=parsed.priority,
                        max_queue_size=parsed.max_queue_size,
                    )
                    if isinstance(task_id, dict):
                        output = (
                            f"queued=False reason={task_id.get('reason', '?')} "
                            f"pending={task_id.get('pending', '?')}"
                        )
                    else:
                        output = f"enqueued task_id={task_id} type={parsed.task_type}"
                    break
                finally:
                    conn.close()
            except _sqlite3.OperationalError as exc:
                last_exc = exc
                if attempt < 2:
                    time.sleep(0.05 * (2 ** attempt))
        if last_exc is not None:
            raise last_exc

        duration_ms = int((time.perf_counter() - t0) * 1000)
        if record_complete is not None:
            try:
                record_complete(
                    row_id,
                    status="completed",
                    duration_ms=duration_ms,
                    error=None,
                    output=output,
                    db_path=db_path,
                )
            except Exception:
                pass
        return {
            "status": "completed",
            "duration_ms": duration_ms,
            "returncode": 0,
            "output": output,
        }
    except Exception as exc:
        duration_ms = int((time.perf_counter() - t0) * 1000)
        err = str(exc)
        if record_complete is not None:
            try:
                record_complete(
                    row_id,
                    status="failed",
                    duration_ms=duration_ms,
                    error=err,
                    db_path=db_path,
                )
            except Exception:
                pass
        return {
            "status": "failed",
            "returncode": 1,
            "error": err,
            "duration_ms": duration_ms,
        }


def _run_job(name: str, job: dict, dry_run: bool = False) -> dict:
    """Run a single job (with in-process fast-paths where safe, subprocess otherwise)."""
    script = job.get("script", "")
    args = job.get("args", [])
    env_extra = job.get("env", {})
    timeout = job.get("timeout", 300)

    # Support "-m" module invocation (e.g. script="-m", args=["background.journal_reconciler", ...])
    if script == "-m":
        cmd = [sys.executable, "-m"] + args
    else:
        script_path = REPO_ROOT / script
        if not script_path.exists():
            return {"status": "failed", "error": f"Script not found: {script}"}
        cmd = [sys.executable, str(script_path)] + args

    if dry_run:
        return {"status": "dry_run", "command": " ".join(cmd)}

    # Fast path: run enqueue_task.py in-process to avoid ~45ms Python spawn per job.
    if script == "cron/enqueue_task.py":
        inproc_res = _run_enqueue_in_process(name, args, env_extra)
        if inproc_res is not None:
            return inproc_res

    # Fast path: skip spawning journal_reconciler when read-only pre-check
    # proves every journal row is 'applied' (fails closed on any error).
    if script == "-m" and args and args[0] == "background.journal_reconciler":
        inproc_res = _run_journal_reconciler_precheck(name, args, env_extra)
        if inproc_res is not None:
            return inproc_res

    # Fast paths (R2-K4): skip spawning idle watchdog / usage sync / reaper subprocesses.
    if script == "cron/cron_daemon_watchdog.py":
        inproc_res = _run_daemon_watchdog_precheck(name, args, env_extra)
        if inproc_res is not None:
            return inproc_res

    if script == "cron/cron_sync_usage.py":
        inproc_res = _run_sync_usage_precheck(name, args, env_extra)
        if inproc_res is not None:
            return inproc_res

    if script == "cron/cron_reap_stale_tasks.py":
        inproc_res = _run_reap_stale_tasks_precheck(name, args, env_extra)
        if inproc_res is not None:
            return inproc_res

    # Build environment
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT)
    for k, v in env_extra.items():
        env[k] = v

    # Record start
    try:
        from cron.cron_runs import record_start, record_complete

        row_id = record_start(name)
    except Exception:
        row_id = 0

    t0 = time.time()
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            cwd=str(REPO_ROOT),
        )
        duration_ms = int((time.time() - t0) * 1000)
        output = (result.stdout + result.stderr)[-500:] if result.stdout or result.stderr else ""

        if result.returncode == 0:
            status = "completed"
            error = None
        else:
            status = "failed"
            error = f"exit code {result.returncode}: {output[-200:]}"

        try:
            record_complete(
                row_id,
                status=status,
                duration_ms=duration_ms,
                error=error,
                output=output,
            )
        except Exception:
            pass

        res = {
            "status": status,
            "duration_ms": duration_ms,
            "returncode": result.returncode,
            "output": output,
        }
        if error is not None:
            res["error"] = error
        return res

    except subprocess.TimeoutExpired:
        duration_ms = int((time.time() - t0) * 1000)
        try:
            record_complete(
                row_id,
                status="failed",
                duration_ms=duration_ms,
                error=f"timeout after {timeout}s",
            )
        except Exception:
            pass
        return {
            "status": "failed",
            "duration_ms": duration_ms,
            "error": f"timeout after {timeout}s",
        }

    except Exception as e:
        duration_ms = int((time.time() - t0) * 1000)
        try:
            record_complete(
                row_id,
                status="failed",
                duration_ms=duration_ms,
                error=str(e),
            )
        except Exception:
            pass
        return {"status": "failed", "duration_ms": duration_ms, "error": str(e)}


# ---------------------------------------------------------------------------
# Status output
# ---------------------------------------------------------------------------

def _write_status(due_jobs: list[str], results: dict[str, dict]) -> None:
    """Write consolidated status to .cron_status.json."""
    from infra.infrastructure import resolve_active_memory_dir
    status_path = resolve_active_memory_dir() / ".cron_status.json"
    try:
        from cron.cron_runs import query_recent

        recent = query_recent(hours=24)
    except Exception:
        recent = {}

    status = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "scheduler_run": {
            "due_jobs": due_jobs,
            "results": {k: {"status": v.get("status"), "duration_ms": v.get("duration_ms")} for k, v in results.items()},
        },
        "recent_24h": recent,
    }

    try:
        status_path.parent.mkdir(parents=True, exist_ok=True)
        status_path.write_text(json.dumps(status, indent=2, default=str))
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Logging hygiene (CW-R1-K8)
# ---------------------------------------------------------------------------

SCHEDULER_LOG_MAX_BYTES = 1_000_000
SCHEDULER_LOG_BACKUP_COUNT = 3
SCHEDULER_SLOW_TICK_MS = 1000


def _parse_int_env(name: str, default: int, *, minimum: int) -> int:
    """Parse an integer env var safely, falling back to *default* on bad input."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        return default
    return value if value >= minimum else default


def _resolve_scheduler_log_path() -> Path:
    """Return the path to scheduler.log (honoring MEMORY_SCHEDULER_LOG_PATH)."""
    override = os.environ.get("MEMORY_SCHEDULER_LOG_PATH", "").strip()
    if override:
        return Path(override).expanduser()
    from infra.infrastructure import resolve_active_memory_dir

    return resolve_active_memory_dir() / "scheduler.log"


def _close_and_clear_logger_handlers(target_logger: logging.Logger) -> None:
    """Close and detach existing handlers from *target_logger*."""
    for handler in list(target_logger.handlers):
        target_logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass


def _configure_logging(
    *,
    console_only: bool,
    log_path: Path | None = None,
    max_bytes: int | None = None,
    backup_count: int | None = None,
    debug_enabled: bool | None = None,
) -> logging.Handler:
    """Configure scheduler logging.

    Interactive read-only modes (--list / --status / --dry-run) write plain
    messages to stderr. Scheduled runs write to a bounded RotatingFileHandler
    so scheduler.log cannot grow without bound.
    """
    if not console_only:
        if max_bytes is not None:
            if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1:
                raise ValueError(
                    f"max_bytes must be a positive int (not bool), got {max_bytes!r}"
                )
            eff_max_bytes = max_bytes
        else:
            eff_max_bytes = _parse_int_env(
                "MEMORY_SCHEDULER_LOG_MAX_BYTES",
                SCHEDULER_LOG_MAX_BYTES,
                minimum=1,
            )
        if backup_count is not None:
            if (
                isinstance(backup_count, bool)
                or not isinstance(backup_count, int)
                or backup_count < 1
            ):
                raise ValueError(
                    f"backup_count must be a positive int (not bool), got {backup_count!r}"
                )
            eff_backup_count = backup_count
        else:
            eff_backup_count = _parse_int_env(
                "MEMORY_SCHEDULER_LOG_BACKUP_COUNT",
                SCHEDULER_LOG_BACKUP_COUNT,
                minimum=1,
            )

    _close_and_clear_logger_handlers(logger)
    logger.propagate = False

    if debug_enabled is None:
        debug_enabled = os.environ.get("MEMORY_SCHEDULER_DEBUG", "").strip() == "1"

    level = logging.DEBUG if debug_enabled else logging.INFO
    handler: logging.Handler

    if console_only:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(message)s"))
    else:
        try:
            target_path = (
                log_path if log_path is not None else _resolve_scheduler_log_path()
            )
            target_path.parent.mkdir(parents=True, exist_ok=True)
            handler = RotatingFileHandler(
                str(target_path),
                maxBytes=eff_max_bytes,
                backupCount=eff_backup_count,
                encoding="utf-8",
            )
            handler.setFormatter(
                logging.Formatter("%(asctime)s %(levelname)s %(message)s")
            )
        except (OSError, ValueError):
            handler = logging.StreamHandler(sys.stderr)
            handler.setFormatter(
                logging.Formatter("%(asctime)s %(levelname)s %(message)s")
            )

    handler.setLevel(level)
    logger.setLevel(level)
    logger.addHandler(handler)
    return handler


def _log_job_result(
    name: str,
    result: dict,
    *,
    slow_threshold_ms: int = SCHEDULER_SLOW_TICK_MS,
) -> None:
    """Log job outcomes: fast completed ticks at DEBUG, slow at INFO, failures at WARNING."""
    status = result.get("status", "unknown")
    raw_dur = result.get("duration_ms")
    dur = (
        int(raw_dur)
        if isinstance(raw_dur, (int, float)) and not isinstance(raw_dur, bool)
        else 0
    )
    if status != "completed":
        err = result.get("error") or ""
        suffix = f" — {err}" if err else ""
        logger.warning("[scheduler] %s: %s (%dms)%s", name, status, dur, suffix)
    elif dur >= slow_threshold_ms:
        logger.info(
            "[scheduler] %s: %s (%dms, slow>=%dms)",
            name,
            status,
            dur,
            slow_threshold_ms,
        )
    else:
        logger.debug("[scheduler] %s: %s (%dms)", name, status, dur)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> int:
    args = sys.argv[1:]
    no_flock = "--no-flock" in args
    dry_run = "--dry-run" in args
    list_mode = "--list" in args
    status_mode = "--status" in args

    _console_only = list_mode or status_mode or dry_run
    # Configure stderr immediately for interactive read-only modes; defer
    # RotatingFileHandler creation until after _sched_lock for scheduled runs.
    if _console_only:
        _configure_logging(console_only=True)

    # Step 8 (cron-pipeline-no-flock): when the process-singleton lock is
    # skipped, overlapping scheduler instances are observable + recoverable
    # via the pipeline-coverage health check (cron_pipeline_health.py) instead
    # of being hard-gated by flock. Default behaviour keeps the lock.
    # Read-only modes (--list, --status) skip the lock since they don't mutate.
    _skip_sched_lock = no_flock or list_mode or status_mode or os.environ.get("MEMORY_CRON_NO_FLOCK", "") == "1"
    if _sched_lock is not None and not _skip_sched_lock:
        lock_wait_s = int(os.environ.get("MEMORY_SCHEDULER_LOCK_WAIT_S", "0"))
        if lock_wait_s > 0:
            _sched_lock(
                "cron_pipeline_scheduler",
                max_attempts=max(5, lock_wait_s + 5),
            )
        else:
            _sched_lock("cron_pipeline_scheduler")

    if not _console_only:
        _configure_logging(console_only=False)

    now = datetime.now(timezone.utc)

    if list_mode:
        logger.info(f"{'Job':<30} {'Freq':<8} {'Next offset':<12} {'Due now':<8}")
        logger.info("-" * 60)
        for name, job in sorted(JOBS.items()):
            freq = job.get("freq", "?")
            offset = job.get("offset_min", 0)
            due = _is_due(job, now)
            logger.info(f"{name:<30} {freq:<8} +{offset:<10}m {'YES' if due else '':<8}")
        return 0

    if status_mode:
        try:
            from cron.cron_runs import query_recent

            recent = query_recent(hours=24)
            logger.info("Last 24h: %d runs, %d ok, %d failed", recent['total_runs'], recent['successful'], recent['failed'])
            if recent.get("last_failure"):
                lf = recent["last_failure"]
                logger.info("Last failure: %s at %s", lf.get('job'), lf.get('at'))
            for name, info in recent.get("jobs", {}).items():
                logger.info("  %s: %d runs, %d failed, last=%s", name, info['runs'], info['failed'], info.get('last_run', '?'))
        except Exception as e:
            logger.error("Error reading cron_runs: %s", e)
        return 0

    due_jobs = get_due_jobs(now)

    if not due_jobs:
        if not dry_run:
            return 0
        logger.info("No jobs due at %s", now.isoformat())
        return 0

    if dry_run:
        logger.info("Jobs due at %s:", now.isoformat())
        for name in due_jobs:
            job = JOBS[name]
            logger.info("  %s: %s %s", name, job.get('script', '?'), ' '.join(job.get('args', [])))
        return 0

    slow_threshold_ms = _parse_int_env(
        "MEMORY_SCHEDULER_SLOW_TICK_MS",
        SCHEDULER_SLOW_TICK_MS,
        minimum=0,
    )
    results: dict[str, dict] = {}
    for name in due_jobs:
        job = JOBS[name]
        logger.debug("[scheduler] running %s...", name)
        result = _run_job(name, job)
        results[name] = result
        _log_job_result(name, result, slow_threshold_ms=slow_threshold_ms)

    _write_status(due_jobs, results)
    return 0


if __name__ == "__main__":
    sys.exit(main())
