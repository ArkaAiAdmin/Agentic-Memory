#!/usr/bin/env python3
"""Cron: log retention — keep log files and telemetry tables under control.

Archives and truncates any log > 1MB (keeping at most 2 archive generations)
and runs rolling TTL retention + daily rollups across the 9 unbounded SQLite
telemetry/log tables via ``infra.telemetry_retention``.

Usage:
    venv/bin/python cron/cron_log_retention.py [--dry-run] [--batch-size N]
                                               [--ttl TABLE=DAYS ...]
                                               [--db-path PATH] [--vacuum]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from _flock import acquire_lock_or_exit
except ImportError:
    from cron._flock import acquire_lock_or_exit

_parent = Path(__file__).resolve().parent.parent
if str(_parent) not in sys.path:
    sys.path.insert(0, str(_parent))
from infra.infrastructure import resolve_active_memory_dir
from infra.telemetry_retention import DEFAULT_BATCH_SIZE, DEFAULT_TTLS, run_telemetry_retention

MEMORY_DIR = resolve_active_memory_dir()
ARCHIVE_DIR = MEMORY_DIR / "log-archive"
MAX_LOG_BYTES = 1_000_000
MAX_GENERATIONS = 2


def rotate_log(log_path: Path) -> bool:
    """Archive and truncate a log file if it exceeds MAX_LOG_BYTES."""
    if not log_path.exists() or log_path.stat().st_size < MAX_LOG_BYTES:
        return False

    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    base = log_path.name

    # Shift generations: gen2 -> discard, gen1 -> gen2, current -> gen1
    gen2 = ARCHIVE_DIR / f"{base}.2"
    gen1 = ARCHIVE_DIR / f"{base}.1"
    if gen2.exists():
        gen2.unlink()
    if gen1.exists():
        shutil.move(str(gen1), str(gen2))
        gen2.stat().st_size

    shutil.copy2(str(log_path), str(gen1))
    gen1.stat().st_size

    with open(log_path, "w") as f:
        f.truncate(0)

    return True


def _parse_ttl_args(raw_ttls: list[str] | None) -> dict[str, int]:
    overrides: dict[str, int] = {}
    for spec in raw_ttls or []:
        if "=" not in spec:
            raise ValueError(f"Invalid --ttl {spec!r}: expected TABLE=DAYS")
        table, days_s = spec.split("=", 1)
        table = table.strip()
        if table not in DEFAULT_TTLS:
            raise ValueError(
                f"Unknown table {table!r} in --ttl; valid: {', '.join(sorted(DEFAULT_TTLS))}"
            )
        try:
            days = int(days_s.strip())
        except ValueError as exc:
            raise ValueError(f"Invalid days in --ttl {spec!r}: must be a positive integer") from exc
        if days <= 0:
            raise ValueError(f"Invalid days in --ttl {spec!r}: must be > 0")
        overrides[table] = days
    return overrides


def _batched_delete_where(
    conn: sqlite3.Connection,
    table: str,
    where_sql: str,
    params: tuple[object, ...],
    *,
    batch_size: int,
    dry_run: bool,
    owns_conn: bool,
) -> tuple[int, int]:
    """Delete rows matching *where_sql* in bounded rowid batches."""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    if not exists:
        return 0, 0
    eligible = int(
        conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where_sql}", params).fetchone()[0]
    )
    if dry_run or eligible == 0:
        return eligible, 0
    chunk_limit = min(max(batch_size, 1), 900)
    deleted_total = 0
    while True:
        rowids = [
            int(r[0])
            for r in conn.execute(
                f"SELECT rowid FROM {table} WHERE {where_sql} LIMIT ?",
                (*params, chunk_limit),
            ).fetchall()
        ]
        if not rowids:
            break
        placeholders = ",".join("?" for _ in rowids)
        cur = conn.execute(f"DELETE FROM {table} WHERE rowid IN ({placeholders})", rowids)
        deleted_total += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        if owns_conn:
            conn.commit()
        if len(rowids) < chunk_limit:
            break
    return eligible, deleted_total


def prune_ephemeral_tables(
    db_path_or_conn: str | Path | sqlite3.Connection,
    *,
    dry_run: bool = False,
    batch_size: int = DEFAULT_BATCH_SIZE,
    task_queue_hours: int = 24,
    saga_log_hours: int = 24,
    user_profile_days: int = 30,
    now_ts: float | None = None,
) -> dict[str, dict[str, int]]:
    """Prune tables not covered by ``infra.telemetry_retention`` (F-009 / P-003).

    Enforces:
      * ``user_profile_access_log``: rolling ``user_profile_days`` (default 30d).
      * ``task_queue`` (``completed``/``failed``): rolling ``task_queue_hours`` (default 24h).
      * ``saga_log`` (completed sagas whose rows are all ``done``/``intent`` with at least one
        ``done`` row): rolling ``saga_log_hours`` (default 24h).
    """
    if not isinstance(db_path_or_conn, sqlite3.Connection):
        owns_conn = True
        db_path = Path(db_path_or_conn)
        if not db_path.exists():
            return {}
        conn = sqlite3.connect(str(db_path), timeout=30.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
    else:
        owns_conn = False
        conn = db_path_or_conn

    ref_ts = time.time() if now_ts is None else float(now_ts)
    profile_cutoff = ref_ts - (user_profile_days * 86400.0)
    task_cutoff_iso = datetime.fromtimestamp(
        ref_ts - (task_queue_hours * 3600.0), tz=timezone.utc
    ).strftime("%Y-%m-%d %H:%M:%S")
    saga_cutoff_ts = ref_ts - (saga_log_hours * 3600.0)

    results: dict[str, dict[str, int]] = {}
    try:
        elig, deleted = _batched_delete_where(
            conn,
            "user_profile_access_log",
            "accessed_at < ?",
            (profile_cutoff,),
            batch_size=batch_size,
            dry_run=dry_run,
            owns_conn=owns_conn,
        )
        results["user_profile_access_log"] = {"eligible": elig, "deleted": deleted}

        elig, deleted = _batched_delete_where(
            conn,
            "task_queue",
            "status IN ('completed', 'failed') AND COALESCE(completed_at, started_at, created_at) < ?",
            (task_cutoff_iso,),
            batch_size=batch_size,
            dry_run=dry_run,
            owns_conn=owns_conn,
        )
        results["task_queue_24h"] = {"eligible": elig, "deleted": deleted}

        # saga_log.ts is stored as REAL Unix epoch seconds (infra/saga.py).
        # Compare numerically (converting legacy TEXT timestamps via strftime)
        # and require MAX(ts) < cutoff across the whole saga plus no open
        # 'intent' step lacking a matching done/undone row (Rules 14 & 19).
        saga_where = (
            "saga_id IN ("
            "  SELECT s.saga_id FROM saga_log s "
            "  GROUP BY s.saga_id "
            "  HAVING SUM(CASE WHEN s.status = 'done' THEN 1 ELSE 0 END) > 0 "
            "     AND SUM(CASE WHEN s.status NOT IN ('done', 'intent', 'undone') THEN 1 ELSE 0 END) = 0 "
            "     AND MAX("
            "       CASE "
            "         WHEN typeof(s.ts) IN ('integer', 'real') THEN CAST(s.ts AS REAL) "
            "         WHEN typeof(s.ts) = 'text' AND strftime('%s', s.ts) IS NOT NULL "
            "           THEN CAST(strftime('%s', s.ts) AS REAL) "
            "         ELSE ? "
            "       END"
            "     ) < ?"
            ") "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM saga_log i "
            "  WHERE i.saga_id = saga_log.saga_id "
            "    AND i.status = 'intent' "
            "    AND NOT EXISTS ("
            "      SELECT 1 FROM saga_log t "
            "      WHERE t.saga_id = i.saga_id "
            "        AND t.step_idx = i.step_idx "
            "        AND t.status IN ('done', 'undone')"
            "    )"
            ")"
        )
        elig, deleted = _batched_delete_where(
            conn,
            "saga_log",
            saga_where,
            (ref_ts, saga_cutoff_ts),
            batch_size=batch_size,
            dry_run=dry_run,
            owns_conn=owns_conn,
        )
        results["saga_log_done_24h"] = {"eligible": elig, "deleted": deleted}
        return results
    finally:
        if owns_conn:
            conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Rotate oversized log files and run SQLite telemetry TTL retention."
    )
    parser.add_argument("--dry-run", action="store_true", help="Report eligible actions without mutating files or DB.")
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE, help="Rows per DELETE batch.")
    parser.add_argument("--ttl", action="append", default=[], metavar="TABLE=DAYS", help="Override TTL for a telemetry table.")
    parser.add_argument("--db-path", default=None, help="Explicit path to memory.db.")
    parser.add_argument("--no-rollup", action="store_true", help="Skip daily rollup aggregation.")
    parser.add_argument("--vacuum", action="store_true", help="Run full VACUUM after pruning.")
    parser.add_argument("--incremental-vacuum", type=int, default=0, metavar="PAGES", help="Run PRAGMA incremental_vacuum(PAGES) if enabled.")
    args = parser.parse_args(argv)

    try:
        ttl_overrides = _parse_ttl_args(args.ttl)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if not args.dry_run:
        acquire_lock_or_exit("cron_log_retention")

    default_db_path = (
        Path(os.environ["MEMORY_DB_PATH"])
        if os.environ.get("MEMORY_DB_PATH")
        else MEMORY_DIR / "memory.db"
    )
    db_path = Path(args.db_path) if args.db_path else default_db_path
    explicit_other_db = (
        bool(args.db_path) and db_path.resolve() != default_db_path.resolve()
    )

    root_dir = Path(__file__).resolve().parent.parent
    rotated = 0
    pruned_drift = 0

    if not explicit_other_db:
        # Match both *.log and *.jsonl log sinks
        log_patterns = list(MEMORY_DIR.glob("*.log")) + list(MEMORY_DIR.glob("*.jsonl"))

        # Also check system root logs
        for p in list(root_dir.glob("*.log")) + list(root_dir.glob("*.jsonl")):
            if p not in log_patterns:
                log_patterns.append(p)

        for log_path in sorted(log_patterns):
            if args.dry_run:
                if log_path.exists() and log_path.stat().st_size >= MAX_LOG_BYTES:
                    rotated += 1
                    print(f"  [dry-run] Would rotate: {log_path.name}")
                continue
            if rotate_log(log_path):
                rotated += 1
                size_mb = log_path.stat().st_size / 1_000_000
                print(f"  Rotated: {log_path.name} (now {size_mb:.1f} MB)")

        # Prune old .drift_cron_*.json files older than 14 days in cron/
        cron_dir = root_dir / "cron"
        now = time.time()
        if cron_dir.exists():
            for df in cron_dir.glob(".drift_cron_*.json"):
                try:
                    if now - df.stat().st_mtime > 14 * 86400:
                        if not args.dry_run:
                            df.unlink(missing_ok=True)
                        pruned_drift += 1
                except Exception:
                    pass

    ephemeral_report = prune_ephemeral_tables(
        db_path,
        dry_run=args.dry_run,
        batch_size=args.batch_size,
    )
    retention_report = run_telemetry_retention(
        db_path,
        dry_run=args.dry_run,
        batch_size=args.batch_size,
        ttls=ttl_overrides,
        rollup=not args.no_rollup,
        optimize=True,
        incremental_vacuum_pages=args.incremental_vacuum,
        vacuum=args.vacuum,
    )
    audit_gz_report: dict[str, Any] = {
        "compressed": [],
        "bytes_before": 0,
        "bytes_after": 0,
        "errors": [],
    }
    if not explicit_other_db:
        from infra.audit import compress_rotated_audit_sinks

        audit_gz_report = compress_rotated_audit_sinks(MEMORY_DIR, dry_run=args.dry_run)

    ephemeral_deleted = sum(v.get("deleted", 0) for v in ephemeral_report.values())
    print(
        f"Log retention: {rotated} files rotated, "
        f"{len(audit_gz_report['compressed'])} audit archives gzipped, "
        f"{pruned_drift} old drift snapshots pruned, "
        f"telemetry deleted={retention_report.get('total_deleted', 0)}, "
        f"ephemeral deleted={ephemeral_deleted} "
        f"(eligible={retention_report.get('total_eligible', 0)}, dry_run={args.dry_run})"
    )
    if args.dry_run:
        print(json.dumps(retention_report, indent=2))

    table_errors = {
        t: info["error"]
        for t, info in (retention_report.get("tables") or {}).items()
        if isinstance(info, dict) and info.get("error")
    }
    if retention_report.get("error") or table_errors:
        if retention_report.get("error"):
            print(f"Retention error: {retention_report['error']}", file=sys.stderr)
        for t, err in table_errors.items():
            print(f"Retention error ({t}): {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    main()
