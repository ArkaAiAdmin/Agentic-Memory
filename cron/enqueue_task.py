#!/usr/bin/env python3
"""Cron enqueue wrapper: enqueue a worker task instead of running a cron
script directly.

Usage (from cron):
    python cron/enqueue_task.py --task-type embedding_recompute --payload '{"once": true}'

This is the Phase B consolidation primitive.  Instead of each cron script
running its logic inline (with its own flock, DB connection, etc.), the
cron entry becomes a thin enqueue call and the background worker picks up
the actual work with its existing locking and timeout guarantees.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import datetime as _dt
from pathlib import Path
_repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_repo_root)
_parent = os.path.dirname(os.path.abspath(__file__))
if os.path.basename(_parent) == "cron":
    _parent = os.path.dirname(_parent)
sys.path.insert(0, _parent)

from infra.infrastructure import resolve_active_memory_dir
from infra.db_write_queue import sqlite_write_queue
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from infra.db import AnyConnection



def _parse_utc_timestamp(raw: str) -> float | None:
    """Parse a SQLite ``datetime('now')`` or UTC ISO-8601 timestamp into epoch seconds."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        dt = _dt.datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=_dt.timezone.utc)
        return dt.timestamp()
    except ValueError:
        pass
    try:
        iso = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = _dt.datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_dt.timezone.utc)
        return dt.timestamp()
    except (ValueError, TypeError):
        return None


def _check_debounce(
    conn: AnyConnection, task_type: str, debounce_seconds: int
) -> tuple:
    """Return (is_debounced, reason_str).

    Uses UTC-aware parsing because SQLite ``datetime('now')`` stores UTC, and
    explicitly ignores legacy rows where ``completed_at IS NULL``.
    """
    if debounce_seconds <= 0:
        return False, ""
    row = conn.execute(
        "SELECT completed_at FROM task_queue "
        "WHERE task_type = ? AND status = 'completed' AND completed_at IS NOT NULL "
        "ORDER BY completed_at DESC LIMIT 1",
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


def main() -> int:
    parser = argparse.ArgumentParser(description="Enqueue a background worker task")
    parser.add_argument(
        "--task-type",
        required=True,
        help="Task type string (must match a HANDLERS entry in background_worker.py)",
    )
    parser.add_argument(
        "--payload",
        default="{}",
        help="JSON payload for the task (string or @filepath to load from file)",
    )
    parser.add_argument(
        "--db-path",
        default=None,
        help="Path to memory.db (defaults to MEMORY_DB_PATH or active memory dir)",
    )
    parser.add_argument(
        "--priority",
        type=int,
        default=0,
        help="Task priority (higher runs first; default 0)",
    )
    parser.add_argument(
        "--max-queue-size",
        type=int,
        default=500,
        help="Max pending tasks before rejecting new ones (0=disable; default 500)",
    )
    parser.add_argument(
        "--debounce-seconds",
        type=int,
        default=0,
        help="Skip enqueue if a task of this type completed within this many seconds",
    )
    args = parser.parse_args()

    payload_str = args.payload
    if payload_str.startswith("@"):
        payload_path = Path(payload_str[1:])
        if not payload_path.exists():
            print(f"Error: payload file not found: {payload_path}", file=sys.stderr)
            return 1
        payload_str = payload_path.read_text()

    try:
        payload = json.loads(payload_str) if payload_str.strip() else {}
    except json.JSONDecodeError as exc:
        print(f"Error: invalid JSON payload: {exc}", file=sys.stderr)
        return 1

    db_path = (
        Path(args.db_path)
        if args.db_path
        else (
            Path(os.environ["MEMORY_DB_PATH"])
            if os.environ.get("MEMORY_DB_PATH")
            else resolve_active_memory_dir() / "memory.db"
        )
    )

    if not db_path.exists():
        print(f"Error: database not found at {db_path}", file=sys.stderr)
        return 1

    max_qs = args.max_queue_size

    import sqlite3 as _sqlite3
    import time as _time

    _last_exc = None
    for _attempt in range(3):
        _last_exc = None
        try:
            conn = sqlite_write_queue.start_session(db_path)
            try:
                debounced, debounce_reason = _check_debounce(
                    conn, args.task_type, args.debounce_seconds
                )
                if debounced:
                    print(f"skipped: debounce ({debounce_reason})")
                    return 0

                from background.background_queue import init_task_queue, enqueue_task

                init_task_queue(conn)
                task_id = enqueue_task(
                    conn,
                    args.task_type,
                    payload=payload,
                    priority=args.priority,
                    max_queue_size=max_qs,
                )
                if isinstance(task_id, dict):
                    print(
                        f"queued=False reason={task_id.get('reason','?')} "
                        f"pending={task_id.get('pending','?')}"
                    )
                    return 0
                print(f"enqueued task_id={task_id} type={args.task_type}")
                return 0
            except Exception:
                raise
            finally:
                conn.close()
        except _sqlite3.OperationalError as _exc:
            _last_exc = _exc
            _wait = 1.0 * (2 ** _attempt)
            print(f"DB locked (attempt {_attempt + 1}/3), retrying in {_wait:.0f}s: {_exc}", file=sys.stderr)
            _time.sleep(_wait)
    if _last_exc is not None:
        print(f"Error enqueuing task after 3 retries: {_last_exc}", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
