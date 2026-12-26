#!/usr/bin/env python3
"""Cron: log retention — keep log files and telemetry tables under control.

Archives and truncates any log > 1MB (keeping at most 2 archive generations)
and runs rolling TTL retention + daily rollups across the 10 unbounded SQLite
telemetry/log tables via ``infra.telemetry_retention``, ephemeral table pruning,
and sibling ``journal.db`` applied-row purging.

Usage:
    venv/bin/python cron/cron_log_retention.py [--dry-run] [--batch-size N]
                                               [--ttl TABLE=DAYS ...]
                                               [--allow-audit-floor-override]
                                               [--db-path PATH] [--vacuum]
"""

from __future__ import annotations

import argparse
import json
import logging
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
from infra.config import get_config
from infra.infrastructure import resolve_active_memory_dir
from infra.telemetry_retention import DEFAULT_BATCH_SIZE, DEFAULT_TTLS, run_telemetry_retention

logger = logging.getLogger(__name__)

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


def _get_retention_config() -> Any:
    return get_config().retention


def _validate_positive_int(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer, got {value!r}")
    return value


def _wal_checkpoint_truncate(db_path: Path) -> dict[str, Any]:
    """Run non-fatal ``PRAGMA wal_checkpoint(TRUNCATE)`` on a SQLite DB."""
    result: dict[str, Any] = {
        "checkpointed": False,
        "busy": None,
        "auto_vacuum_mode": None,
        "auto_vacuum_warning": None,
    }
    if not db_path.exists():
        return result
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(db_path), timeout=10.0)
        conn.execute("PRAGMA busy_timeout=10000")
        av = conn.execute("PRAGMA auto_vacuum").fetchone()
        av_mode = int(av[0]) if av and av[0] is not None else None
        result["auto_vacuum_mode"] = av_mode
        if av_mode == 0:
            result["auto_vacuum_warning"] = (
                "PRAGMA auto_vacuum=0 (NONE) — incremental vacuum reclaims 0 pages "
                "until a one-time maintenance `PRAGMA auto_vacuum = INCREMENTAL; VACUUM;` is run."
            )
        row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        busy = int(row[0]) if row and row[0] is not None else 0
        result["busy"] = busy
        result["checkpointed"] = busy == 0
        if busy != 0:
            logger.warning("wal_checkpoint(TRUNCATE) busy on %s (busy=%s)", db_path.name, busy)
    except sqlite3.Error as exc:
        result["error"] = str(exc)
        logger.warning("wal_checkpoint(TRUNCATE) failed on %s: %s", db_path.name, exc)
    finally:
        if conn is not None:
            conn.close()
    return result


def maintain_sibling_journal(
    db_path: Path,
    *,
    max_age_days: int | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Purge aged applied rows from sibling ``journal.db`` and checkpoint its WAL.

    Strictly scoped to ``db_path.parent / "journal.db"`` inside the memory dir.
    """
    journal_path = Path(db_path).parent / "journal.db"
    eff_days = (
        max(1, int(_get_retention_config().journal_applied_days))
        if max_age_days is None
        else _validate_positive_int("max_age_days", max_age_days)
    )
    report: dict[str, Any] = {
        "present": journal_path.exists(),
        "path": str(journal_path),
        "max_age_days": eff_days,
        "eligible": 0,
        "purged": 0,
        "checkpointed": False,
    }
    if not journal_path.exists():
        return report

    if dry_run:
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(
                f"{journal_path.resolve().as_uri()}?mode=ro",
                uri=True,
                timeout=10.0,
            )
            conn.execute("PRAGMA query_only=ON")
            conn.execute("PRAGMA busy_timeout=10000")
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='write_journal'"
            ).fetchone()
            if has_table:
                row = conn.execute(
                    "SELECT COUNT(*) FROM write_journal WHERE status='applied' "
                    "AND processed_at IS NOT NULL "
                    "AND datetime(processed_at, ?) <= datetime('now')",
                    (f"+{eff_days} days",),
                ).fetchone()
                report["eligible"] = int(row[0]) if row else 0
        except sqlite3.Error as exc:
            report["error"] = str(exc)
            logger.warning("journal.db dry-run count failed: %s", exc)
        finally:
            if conn is not None:
                conn.close()
        return report

    try:
        from infra.write_journal import purge_applied

        purged = int(purge_applied(journal_path, max_age_days=eff_days))
        report["eligible"] = purged
        report["purged"] = purged
    except sqlite3.Error as exc:
        report["error"] = str(exc)
        logger.warning("journal.db purge_applied failed: %s", exc)
        return report

    if report["purged"] > 0:
        ckpt = _wal_checkpoint_truncate(journal_path)
        report["checkpointed"] = ckpt["checkpointed"]
        if ckpt.get("error"):
            report["checkpoint_error"] = ckpt["error"]
    return report


def prune_ephemeral_tables(
    db_path_or_conn: str | Path | sqlite3.Connection,
    *,
    dry_run: bool = False,
    batch_size: int = DEFAULT_BATCH_SIZE,
    task_queue_hours: int | None = None,
    saga_log_hours: int | None = None,
    user_profile_days: int | None = None,
    include_task_queue: bool = True,
    now_ts: float | None = None,
) -> dict[str, dict[str, int]]:
    """Prune tables not covered by ``infra.telemetry_retention`` (F-009 / P-003).

    Enforces (defaulting from ``get_config().retention``):
      * ``user_profile_access_log``: rolling ``user_profile_days`` (default 30d).
      * ``task_queue`` (``completed``/``failed``): rolling ``task_queue_hours`` (default 24h)
        when ``include_task_queue=True``.
      * ``saga_log`` (completed sagas whose rows are all ``done``/``intent`` with at least one
        ``done`` row): rolling ``saga_log_hours`` (default 24h).
    """
    retention_cfg = _get_retention_config()
    eff_task_hours = (
        max(1, int(retention_cfg.task_queue_days) * 24)
        if task_queue_hours is None
        else _validate_positive_int("task_queue_hours", task_queue_hours)
    )
    eff_saga_hours = (
        max(1, int(retention_cfg.saga_log_days) * 24)
        if saga_log_hours is None
        else _validate_positive_int("saga_log_hours", saga_log_hours)
    )
    eff_profile_days = (
        max(1, int(retention_cfg.user_profile_access_log_days))
        if user_profile_days is None
        else _validate_positive_int("user_profile_days", user_profile_days)
    )

    prev_query_only: int | None = None
    if not isinstance(db_path_or_conn, sqlite3.Connection):
        owns_conn = True
        db_path = Path(db_path_or_conn)
        if not db_path.exists():
            return {}
        if dry_run:
            conn = sqlite3.connect(
                f"{db_path.resolve().as_uri()}?mode=ro",
                uri=True,
                timeout=30.0,
            )
            conn.execute("PRAGMA query_only=ON")
        else:
            conn = sqlite3.connect(str(db_path), timeout=30.0)
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
    else:
        owns_conn = False
        conn = db_path_or_conn
        if dry_run:
            qo_row = conn.execute("PRAGMA query_only").fetchone()
            prev_query_only = int(qo_row[0]) if qo_row and qo_row[0] is not None else 0
            conn.execute("PRAGMA query_only=ON")

    ref_ts = time.time() if now_ts is None else float(now_ts)
    profile_cutoff = ref_ts - (eff_profile_days * 86400.0)
    task_cutoff_iso = datetime.fromtimestamp(
        ref_ts - (eff_task_hours * 3600.0), tz=timezone.utc
    ).strftime("%Y-%m-%d %H:%M:%S")
    saga_cutoff_ts = ref_ts - (eff_saga_hours * 3600.0)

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

        if include_task_queue:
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
        elif prev_query_only is not None:
            try:
                conn.execute(f"PRAGMA query_only={prev_query_only}")
            except sqlite3.Error:
                pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Rotate oversized log files and run SQLite telemetry TTL retention."
    )
    parser.add_argument("--dry-run", action="store_true", help="Report eligible actions without mutating files or DB.")
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE, help="Rows per DELETE batch.")
    parser.add_argument("--ttl", action="append", default=[], metavar="TABLE=DAYS", help="Override TTL for a telemetry table.")
    parser.add_argument(
        "--allow-audit-floor-override",
        action="store_true",
        help="Allow memory_audit_log TTL below the 90-day compliance floor.",
    )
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

    # Run telemetry retention FIRST so task_queue rows are rolled up into
    # telemetry_daily_rollup and honor --ttl task_queue=N; exclude task_queue
    # from the ephemeral pass in main() to prevent bypass and double-counting.
    retention_report = run_telemetry_retention(
        db_path,
        dry_run=args.dry_run,
        batch_size=args.batch_size,
        ttls=ttl_overrides,
        allow_audit_floor_override=args.allow_audit_floor_override,
        rollup=not args.no_rollup,
        optimize=True,
        incremental_vacuum_pages=args.incremental_vacuum,
        vacuum=args.vacuum,
    )
    ephemeral_report = prune_ephemeral_tables(
        db_path,
        dry_run=args.dry_run,
        batch_size=args.batch_size,
        include_task_queue=False,
    )
    journal_report = maintain_sibling_journal(
        db_path,
        dry_run=args.dry_run,
    )
    memory_ckpt: dict[str, Any] = {}
    if not args.dry_run and db_path.exists() and not retention_report.get("error"):
        memory_ckpt = _wal_checkpoint_truncate(db_path)
        if retention_report.get("auto_vacuum_mode") is None:
            retention_report["auto_vacuum_mode"] = memory_ckpt.get("auto_vacuum_mode")
        if not retention_report.get("auto_vacuum_warning") and memory_ckpt.get("auto_vacuum_warning"):
            retention_report["auto_vacuum_warning"] = memory_ckpt["auto_vacuum_warning"]

    av_warning = retention_report.get("auto_vacuum_warning")
    if av_warning:
        print(f"WARNING: {av_warning}", file=sys.stderr)

    audit_clamp = retention_report.get("audit_floor_clamped")
    if isinstance(audit_clamp, dict):
        print(
            f"WARNING: memory_audit_log TTL {audit_clamp.get('requested_days')}d clamped to "
            f"compliance floor {audit_clamp.get('effective_days')}d "
            f"(pass --allow-audit-floor-override to override)",
            file=sys.stderr,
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
        f"ephemeral deleted={ephemeral_deleted}, "
        f"journal purged={journal_report.get('purged', 0)} "
        f"(eligible={retention_report.get('total_eligible', 0)}, "
        f"journal_eligible={journal_report.get('eligible', 0)}, dry_run={args.dry_run})"
    )
    if args.dry_run:
        combined_report = dict(retention_report)
        combined_report["journal"] = journal_report
        combined_report["ephemeral"] = ephemeral_report
        print(json.dumps(combined_report, indent=2))

    table_errors = {
        t: info["error"]
        for t, info in (retention_report.get("tables") or {}).items()
        if isinstance(info, dict) and info.get("error")
    }
    journal_error = journal_report.get("error")
    if retention_report.get("error") or table_errors or journal_error:
        if retention_report.get("error"):
            print(f"Retention error: {retention_report['error']}", file=sys.stderr)
        for t, err in table_errors.items():
            print(f"Retention error ({t}): {err}", file=sys.stderr)
        if journal_error:
            print(f"Journal retention error: {journal_error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    main()
