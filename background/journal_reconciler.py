#!/usr/bin/env python3
"""Standalone journal reconciler daemon.

Extracted from the inline thread in memory_mcp.py to eliminate
in-process competition between the journal reconciler and MCP tool
calls for the single SQLiteWriteQueue thread.

Runs as a separate process with its own flock, draining the CQRS
write-journal in batches.  Can be invoked:

* As a one-shot drain: ``python -m background.journal_reconciler --drain``
* As a cron task (every 5 min): same command with ``--max-entries=50``
* As a persistent daemon: ``python -m background.journal_reconciler``
"""
from __future__ import annotations

import argparse
import logging
import math
import os
import signal
import sqlite3
import sys
import time
from pathlib import Path

logger = logging.getLogger(__name__)

# Unapplied-entry predicate shared with cron/scheduler.py's RO pre-check.
# Using ``IS NOT`` (rather than ``!=``) ensures NULL status rows are treated
# as unapplied (fail-closed) alongside pending/processing/in_progress/retrying/
# failed/staged entries.
APPLIED_STATUS = "applied"
UNAPPLIED_ENTRY_SQL = "SELECT 1 FROM write_journal WHERE status IS NOT ? LIMIT 1"
REQUIRED_JOURNAL_COLUMNS: frozenset[str] = frozenset({"id", "note_id", "status"})


def _journal_ro_uri(journal_path: Path) -> str:
    """Build a strictly read-only SQLite URI for *journal_path*."""
    return f"{journal_path.resolve().as_uri()}?mode=ro"


def has_unapplied_entries(journal_path: Path, timeout: float = 0.5) -> bool:
    """Return True if *journal_path* may contain unapplied rows (fail-closed).

    Opens ``journal.db`` strictly read-only (``uri=True``, ``mode=ro``,
    ``PRAGMA query_only=ON``) and never mutates the file.  Returns ``False``
    **only** when the file exists, ``write_journal`` is a table containing the
    expected minimal columns, and every row has ``status = 'applied'``.
    Any missing file, lock, corruption, unexpected schema, or SQLite error
    returns ``True`` so callers fall through to the reconciler subprocess.
    """
    if not journal_path.is_file():
        return True
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or timeout < 0
    ):
        return True
    conn: sqlite3.Connection | None = None
    try:
        timeout_ms_raw = float(timeout) * 1000.0
        if not math.isfinite(timeout_ms_raw):
            return True
        busy_ms = min(2_147_483_647, max(1, int(timeout_ms_raw)))
        conn = sqlite3.connect(
            _journal_ro_uri(journal_path),
            uri=True,
            timeout=timeout,
        )
        conn.execute(f"PRAGMA busy_timeout={busy_ms}")
        conn.execute("PRAGMA query_only=ON")
        table_row = conn.execute(
            "SELECT type FROM sqlite_master WHERE name='write_journal' AND type='table'"
        ).fetchone()
        if table_row is None:
            return True
        cols = {
            str(row[1])
            for row in conn.execute("PRAGMA table_info(write_journal)").fetchall()
        }
        if not REQUIRED_JOURNAL_COLUMNS.issubset(cols):
            return True
        row = conn.execute(UNAPPLIED_ENTRY_SQL, (APPLIED_STATUS,)).fetchone()
        return row is not None
    except (sqlite3.Error, OSError, ValueError, OverflowError):
        return True
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

# ── Path bootstrap ────────────────────────────────────────────────────
_THIS = Path(__file__).resolve().parent
_REPO_ROOT = _THIS.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))


def _resolve_paths() -> tuple[Path, Path]:
    """Return (target_base, journal_path)."""
    env_path = os.environ.get("MEMORY_DB_PATH", "").strip()
    if env_path:
        target_base = Path(env_path).resolve().parent
    elif (
        os.environ.get("GLOBAL_MEM_DIR", "").strip()
        or os.environ.get("MEMORY_HOME", "").strip()
        or os.environ.get("MEMORY_DATA_DIR", "").strip()
    ):
        from infra.memory_config import get_global_memory_dir

        target_base = get_global_memory_dir().resolve()
    else:
        # Check kernel discovery file runtime/kernel.json first
        from infra.memory_config import get_memory_home
        try:
            home = get_memory_home()
            disc = home / "runtime" / "kernel.json"
            if disc.exists():
                import json
                data = json.loads(disc.read_text(encoding="utf-8"))
                db_p = data.get("db_path")
                if db_p and Path(db_p).exists():
                    target_base = Path(db_p).resolve().parent
                elif (home / "data" / "memory.db").exists():
                    target_base = (home / "data").resolve()
                else:
                    from infra.infrastructure import resolve_active_memory_dir
                    target_base = resolve_active_memory_dir()
            elif (home / "data" / "memory.db").exists():
                target_base = (home / "data").resolve()
            else:
                from infra.infrastructure import resolve_active_memory_dir
                target_base = resolve_active_memory_dir()
        except Exception:
            from infra.infrastructure import resolve_active_memory_dir
            target_base = resolve_active_memory_dir()

    target_db = target_base / "memory.db"
    if not target_db.exists():
        logger.error("journal_reconciler: resolved DB does not exist at %s", target_db)
        raise FileNotFoundError(f"Resolved DB does not exist at {target_db}")

    journal_path = target_base / "journal.db"
    logger.info("journal_reconciler: resolved target_base=%s, target_db=%s, journal=%s", target_base, target_db, journal_path)
    return target_base, journal_path


def _drain_once(target_base: Path, journal_path: Path, batch_size: int) -> int:
    """Process one batch of pending journal entries.  Returns count processed."""
    from infra.write_journal import dequeue_pending, reset_stuck_processing

    if not journal_path.exists():
        return 0

    reset_stuck_processing(journal_path)
    entries = dequeue_pending(journal_path, batch_size=batch_size)
    if not entries:
        return 0

    from save.pipeline import materialize_journal_entry

    processed = 0
    for entry in entries:
        try:
            materialize_journal_entry(entry, target_base, journal_path)
            processed += 1
        except Exception as exc:
            logger.exception(
                "reconciler: entry %s failed: %s",
                entry.get("note_id", "?"),
                exc,
            )
    return processed


def main() -> None:
    parser = argparse.ArgumentParser(description="Journal reconciler")
    parser.add_argument(
        "--drain", action="store_true",
        help="Run in one-shot drain mode (process pending and exit).",
    )
    parser.add_argument(
        "--max-entries", type=int, default=50,
        help="Maximum entries to process in drain mode (default 50).",
    )
    parser.add_argument(
        "--idle-seconds", type=float, default=5.0,
        help="Idle sleep between drain batches in daemon mode (default 5).",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )

    # Graceful shutdown on SIGTERM/SIGINT.
    _shutdown = False

    def _handle_signal(signum: int, _frame: object) -> None:
        nonlocal _shutdown
        _shutdown = True

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    # Flock guard — only one reconciler process at a time.
    try:
        from cron._flock import acquire_lock_or_exit
        acquire_lock_or_exit("journal_reconciler")
    except SystemExit:
        return
    except Exception as exc:
        logger.warning("flock guard skipped: %s", exc)

    target_base, journal_path = _resolve_paths()

    if args.drain:
        # One-shot: process up to --max-entries and exit.
        remaining = args.max_entries
        total = 0
        while remaining > 0 and not _shutdown:
            batch = min(remaining, 10)
            n = _drain_once(target_base, journal_path, batch)
            total += n
            if n == 0:
                break
            remaining -= n
        logger.info("journal_reconciler --drain: processed %d entries", total)
        return

    # Persistent daemon mode.
    logger.info(
        "journal_reconciler: daemon started (journal=%s)", journal_path
    )
    while not _shutdown:
        try:
            n = _drain_once(target_base, journal_path, batch_size=10)
            if n == 0:
                time.sleep(args.idle_seconds)
        except Exception as loop_exc:
            logger.error("reconciler loop error: %s", loop_exc)
            time.sleep(1.0)
    logger.info("journal_reconciler: shutdown complete")


if __name__ == "__main__":
    main()
