"""Rolling TTL retention and daily rollup for unbounded telemetry/log tables.

Manages the 9 high-churn kernel telemetry/log tables:
  * ``cron_runs`` (30d default)
  * ``memory_ctr_feedback`` (30d default)
  * ``memory_search_interaction`` (30d default)
  * ``search_phase_stats`` (14d default)
  * ``user_access_log`` (30d default)
  * ``task_queue`` — completed/failed rows only (14d default)
  * ``memory_events`` (14d default)
  * ``memory_audit_log`` (90d default)
  * ``memory_revision_log`` (90d default)

Key properties:
  * Batched DELETEs by ``rowid`` (default 500 rows/commit) so SQLite write
    locks are released between batches.
  * Preserves daily aggregate statistics in ``telemetry_daily_rollup`` before
    deleting aged rows (disable with ``rollup=False``).
  * Supports ``dry_run=True`` (counts eligible rows without modifying the DB).
  * Configurable per-table TTLs in days.
  * Optional ``PRAGMA incremental_vacuum(N)`` / ``VACUUM`` and ``PRAGMA optimize``.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

logger = logging.getLogger(__name__)

DEFAULT_BATCH_SIZE = 500

DEFAULT_TTLS: dict[str, int] = {
    "cron_runs": 30,
    "memory_ctr_feedback": 30,
    "memory_search_interaction": 30,
    "search_phase_stats": 14,
    "user_access_log": 30,
    "task_queue": 14,
    "memory_events": 14,
    "memory_audit_log": 90,
    "memory_revision_log": 90,
}

_ROLLUP_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS telemetry_daily_rollup (
    day            TEXT NOT NULL,
    source_table   TEXT NOT NULL,
    bucket         TEXT NOT NULL DEFAULT 'all',
    total_count    INTEGER NOT NULL DEFAULT 0,
    error_count    INTEGER NOT NULL DEFAULT 0,
    latency_sum_ms REAL NOT NULL DEFAULT 0.0,
    latency_count  INTEGER NOT NULL DEFAULT 0,
    max_latency_ms REAL,
    updated_at     TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (day, source_table, bucket)
)
"""

_ROLLUP_UPSERT_SQL = """
INSERT INTO telemetry_daily_rollup (
    day, source_table, bucket, total_count, error_count,
    latency_sum_ms, latency_count, max_latency_ms, updated_at
)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
ON CONFLICT(day, source_table, bucket) DO UPDATE SET
    total_count    = telemetry_daily_rollup.total_count + excluded.total_count,
    error_count    = telemetry_daily_rollup.error_count + excluded.error_count,
    latency_sum_ms = telemetry_daily_rollup.latency_sum_ms + excluded.latency_sum_ms,
    latency_count  = telemetry_daily_rollup.latency_count + excluded.latency_count,
    max_latency_ms = CASE
        WHEN telemetry_daily_rollup.max_latency_ms IS NULL THEN excluded.max_latency_ms
        WHEN excluded.max_latency_ms IS NULL THEN telemetry_daily_rollup.max_latency_ms
        ELSE MAX(telemetry_daily_rollup.max_latency_ms, excluded.max_latency_ms)
    END,
    updated_at     = datetime('now')
"""


@dataclass(frozen=True)
class _RetentionSpec:
    table: str
    is_epoch: bool
    where_sql: str
    rollup_sql: str


_RETENTION_SPECS: tuple[_RetentionSpec, ...] = (
    _RetentionSpec(
        table="cron_runs",
        is_epoch=False,
        where_sql="started_at < ?",
        rollup_sql=(
            "SELECT substr(started_at, 1, 10), 'cron_runs', "
            "COALESCE(job_name, 'unknown') || ':' || COALESCE(status, 'unknown'), "
            "COUNT(*), "
            "SUM(CASE WHEN status = 'failed' OR error IS NOT NULL THEN 1 ELSE 0 END), "
            "COALESCE(SUM(CASE WHEN duration_ms IS NOT NULL THEN duration_ms ELSE 0 END), 0.0), "
            "SUM(CASE WHEN duration_ms IS NOT NULL THEN 1 ELSE 0 END), "
            "MAX(duration_ms) "
            "FROM cron_runs WHERE rowid IN ({placeholders}) "
            "GROUP BY 1, 3"
        ),
    ),
    _RetentionSpec(
        table="memory_ctr_feedback",
        is_epoch=True,
        where_sql="returned_at < ?",
        rollup_sql=(
            "SELECT date(returned_at, 'unixepoch'), 'memory_ctr_feedback', "
            "COALESCE(source, 'default'), "
            "COUNT(*), "
            "SUM(CASE WHEN dismissed_at IS NOT NULL THEN 1 ELSE 0 END), "
            "0.0, "
            "SUM(CASE WHEN clicked_at IS NOT NULL THEN 1 ELSE 0 END), "
            "NULL "
            "FROM memory_ctr_feedback WHERE rowid IN ({placeholders}) "
            "GROUP BY 1, 3"
        ),
    ),
    _RetentionSpec(
        table="memory_search_interaction",
        is_epoch=True,
        where_sql="ts < ?",
        rollup_sql=(
            "SELECT date(ts, 'unixepoch'), 'memory_search_interaction', "
            "COALESCE(action, 'unknown'), "
            "COUNT(*), 0, 0.0, 0, NULL "
            "FROM memory_search_interaction WHERE rowid IN ({placeholders}) "
            "GROUP BY 1, 3"
        ),
    ),
    _RetentionSpec(
        table="search_phase_stats",
        is_epoch=True,
        where_sql="created_at < ?",
        rollup_sql=(
            "SELECT date(created_at, 'unixepoch'), 'search_phase_stats', "
            "COALESCE(phase_name, 'unknown'), "
            "COUNT(*), 0, "
            "COALESCE(SUM(latency_ms), 0.0), "
            "SUM(CASE WHEN latency_ms IS NOT NULL THEN 1 ELSE 0 END), "
            "MAX(latency_ms) "
            "FROM search_phase_stats WHERE rowid IN ({placeholders}) "
            "GROUP BY 1, 3"
        ),
    ),
    _RetentionSpec(
        table="user_access_log",
        is_epoch=True,
        where_sql="access_ts < ?",
        rollup_sql=(
            "SELECT date(access_ts, 'unixepoch'), 'user_access_log', "
            "COALESCE(source, 'unknown'), "
            "COUNT(*), 0, 0.0, 0, NULL "
            "FROM user_access_log WHERE rowid IN ({placeholders}) "
            "GROUP BY 1, 3"
        ),
    ),
    _RetentionSpec(
        table="task_queue",
        is_epoch=False,
        where_sql=(
            "status IN ('completed', 'failed') "
            "AND COALESCE(completed_at, started_at, created_at) < ?"
        ),
        rollup_sql=(
            "SELECT substr(COALESCE(completed_at, started_at, created_at), 1, 10), 'task_queue', "
            "COALESCE(task_type, 'unknown') || ':' || COALESCE(status, 'unknown'), "
            "COUNT(*), "
            "SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END), "
            "0.0, 0, NULL "
            "FROM task_queue WHERE rowid IN ({placeholders}) "
            "GROUP BY 1, 3"
        ),
    ),
    _RetentionSpec(
        table="memory_events",
        is_epoch=False,
        where_sql="created_at < ?",
        rollup_sql=(
            "SELECT substr(created_at, 1, 10), 'memory_events', "
            "COALESCE(event_type, 'unknown'), "
            "COUNT(*), 0, 0.0, 0, NULL "
            "FROM memory_events WHERE rowid IN ({placeholders}) "
            "GROUP BY 1, 3"
        ),
    ),
    _RetentionSpec(
        table="memory_audit_log",
        is_epoch=True,
        where_sql="ts < ?",
        rollup_sql=(
            "SELECT date(ts, 'unixepoch'), 'memory_audit_log', "
            "COALESCE(tool, 'unknown'), "
            "COUNT(*), "
            "SUM(CASE WHEN error IS NOT NULL THEN 1 ELSE 0 END), "
            "COALESCE(SUM(latency_ms), 0.0), "
            "SUM(CASE WHEN latency_ms IS NOT NULL THEN 1 ELSE 0 END), "
            "MAX(latency_ms) "
            "FROM memory_audit_log WHERE rowid IN ({placeholders}) "
            "GROUP BY 1, 3"
        ),
    ),
    _RetentionSpec(
        table="memory_revision_log",
        is_epoch=True,
        where_sql="created_at < ?",
        rollup_sql=(
            "SELECT date(created_at, 'unixepoch'), 'memory_revision_log', "
            "COALESCE(revision_type, 'unknown'), "
            "COUNT(*), 0, 0.0, 0, NULL "
            "FROM memory_revision_log WHERE rowid IN ({placeholders}) "
            "GROUP BY 1, 3"
        ),
    ),
)


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    return row is not None


def _resolve_ttls(overrides: Mapping[str, int] | None = None) -> dict[str, int]:
    resolved = dict(DEFAULT_TTLS)
    for table in DEFAULT_TTLS:
        env_key = f"MEMORY_TTL_{table.upper()}_DAYS"
        raw = os.environ.get(env_key)
        if raw is not None:
            try:
                val = int(raw)
                if val > 0:
                    resolved[table] = val
            except ValueError:
                logger.warning("Ignoring invalid %s=%r", env_key, raw)
    if overrides:
        for table, days in overrides.items():
            if table not in resolved:
                raise ValueError(f"unknown telemetry table for TTL override: {table!r}")
            if isinstance(days, bool) or not isinstance(days, int) or days <= 0:
                raise ValueError(f"TTL days for {table!r} must be a positive integer, got {days!r}")
            resolved[table] = days
    return resolved


def _cutoff_param(spec: _RetentionSpec, ttl_days: int, now_ts: float) -> Any:
    cutoff_ts = now_ts - (ttl_days * 86400.0)
    if spec.is_epoch:
        return cutoff_ts
    return datetime.fromtimestamp(cutoff_ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _rollup_batch_rows(
    conn: sqlite3.Connection,
    spec: _RetentionSpec,
    rowids: list[int],
) -> int:
    placeholders = ",".join("?" for _ in rowids)
    sql = spec.rollup_sql.format(placeholders=placeholders)
    rows = conn.execute(sql, rowids).fetchall()
    upserted = 0
    for r in rows:
        day = r[0] or "unknown"
        conn.execute(
            _ROLLUP_UPSERT_SQL,
            (
                str(day),
                r[1],
                str(r[2]),
                int(r[3] or 0),
                int(r[4] or 0),
                float(r[5] or 0.0),
                int(r[6] or 0),
                float(r[7]) if r[7] is not None else None,
            ),
        )
        upserted += 1
    return upserted


def _batched_rollup_and_delete(
    conn: sqlite3.Connection,
    spec: _RetentionSpec,
    cutoff: Any,
    batch_size: int,
    *,
    rollup: bool = True,
    commit_batches: bool = True,
) -> tuple[int, int, int]:
    """Atomically roll up and delete matching rows in ``batch_size`` chunks.

    Each batch selects candidate ``rowid``s, rolls up and deletes that exact
    set inside a ``SAVEPOINT``, and commits only when ``commit_batches`` is
    True (i.e., when the caller owns the connection).

    Returns ``(total_deleted, batches, total_rollup_buckets)``.
    """
    chunk_limit = min(batch_size, 900)
    select_sql = f"SELECT rowid FROM {spec.table} WHERE {spec.where_sql} LIMIT ?"
    total_deleted = 0
    batches = 0
    total_rollup_buckets = 0
    while True:
        rowids = [int(r[0]) for r in conn.execute(select_sql, (cutoff, chunk_limit)).fetchall()]
        if not rowids:
            break
        placeholders = ",".join("?" for _ in rowids)
        delete_sql = f"DELETE FROM {spec.table} WHERE rowid IN ({placeholders})"
        conn.execute("SAVEPOINT telemetry_batch_sp")
        try:
            batch_buckets = _rollup_batch_rows(conn, spec, rowids) if rollup else 0
            cur = conn.execute(delete_sql, rowids)
            deleted = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
            conn.execute("RELEASE SAVEPOINT telemetry_batch_sp")
        except sqlite3.Error:
            try:
                conn.execute("ROLLBACK TO SAVEPOINT telemetry_batch_sp")
                conn.execute("RELEASE SAVEPOINT telemetry_batch_sp")
            except sqlite3.Error:
                pass
            if commit_batches:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
            raise
        if commit_batches:
            conn.commit()
        total_deleted += deleted
        total_rollup_buckets += batch_buckets
        batches += 1
        if len(rowids) < chunk_limit or deleted == 0:
            break
    return total_deleted, batches, total_rollup_buckets


def run_telemetry_retention(
    db_path_or_conn: str | Path | sqlite3.Connection,
    *,
    dry_run: bool = False,
    batch_size: int = DEFAULT_BATCH_SIZE,
    ttls: Mapping[str, int] | None = None,
    rollup: bool = True,
    optimize: bool = True,
    incremental_vacuum_pages: int = 0,
    vacuum: bool = False,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Run rolling TTL retention and daily rollup across all 9 telemetry tables.

    Args:
        db_path_or_conn: Path to ``memory.db`` or an open ``sqlite3.Connection``.
        dry_run: If True, report eligible row counts without mutating the DB.
        batch_size: Max rows deleted per statement/commit (prevents long locks).
        ttls: Optional mapping overriding default per-table TTL days.
        rollup: If True, persist daily aggregates into ``telemetry_daily_rollup``
            before deleting expired rows.
        optimize: If True, run ``PRAGMA optimize`` after pruning (skipped on dry_run).
        incremental_vacuum_pages: If > 0 and ``auto_vacuum == 2`` (INCREMENTAL),
            run ``PRAGMA incremental_vacuum(N)``.
        vacuum: If True, run full ``VACUUM`` after pruning (skipped on dry_run).
        now_ts: Optional epoch timestamp override for deterministic tests.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be >= 1")

    if not isinstance(db_path_or_conn, sqlite3.Connection):
        owns_conn = True
        db_path = Path(db_path_or_conn)
        if not db_path.exists():
            return {"error": f"database not found: {db_path}", "tables": {}, "total_deleted": 0}
        conn = sqlite3.connect(str(db_path), timeout=30.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
    else:
        owns_conn = False
        conn = db_path_or_conn

    resolved_ttls = _resolve_ttls(ttls)
    ref_ts = time.time() if now_ts is None else float(now_ts)
    report: dict[str, Any] = {
        "dry_run": dry_run,
        "batch_size": batch_size,
        "tables": {},
        "total_eligible": 0,
        "total_deleted": 0,
        "rollup_rows_upserted": 0,
        "optimized": False,
        "incremental_vacuum": False,
        "vacuumed": False,
    }

    try:
        if not dry_run and rollup:
            conn.execute(_ROLLUP_TABLE_SQL)
            if owns_conn:
                conn.commit()

        for spec in _RETENTION_SPECS:
            if not _table_exists(conn, spec.table):
                report["tables"][spec.table] = {"skipped": "table_missing", "ttl_days": resolved_ttls[spec.table]}
                continue

            ttl_days = resolved_ttls[spec.table]
            cutoff = _cutoff_param(spec, ttl_days, ref_ts)
            eligible = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM {spec.table} WHERE {spec.where_sql}",
                    (cutoff,),
                ).fetchone()[0]
            )
            report["total_eligible"] += eligible

            entry: dict[str, Any] = {
                "ttl_days": ttl_days,
                "eligible": eligible,
                "deleted": 0,
                "batches": 0,
                "rollup_buckets": 0,
            }
            if dry_run or eligible == 0:
                report["tables"][spec.table] = entry
                continue

            try:
                deleted, batches, rollup_buckets = _batched_rollup_and_delete(
                    conn,
                    spec,
                    cutoff,
                    batch_size,
                    rollup=rollup,
                    commit_batches=owns_conn,
                )
                entry["deleted"] = deleted
                entry["batches"] = batches
                entry["rollup_buckets"] = rollup_buckets
                report["rollup_rows_upserted"] += rollup_buckets
                report["total_deleted"] += deleted
            except sqlite3.Error as exc:
                logger.warning("telemetry_retention failed for %s: %s", spec.table, exc)
                entry["error"] = str(exc)

            report["tables"][spec.table] = entry

        if not dry_run:
            # Only commit when this function owns the connection; caller-owned
            # connections retain control of their transaction boundary.
            if owns_conn and conn.in_transaction:
                conn.commit()
            if incremental_vacuum_pages > 0:
                try:
                    av = conn.execute("PRAGMA auto_vacuum").fetchone()
                    if av and int(av[0]) == 2:
                        conn.execute(f"PRAGMA incremental_vacuum({int(incremental_vacuum_pages)})")
                        report["incremental_vacuum"] = True
                except sqlite3.Error as exc:
                    logger.warning("telemetry_retention incremental_vacuum failed: %s", exc)

            if vacuum:
                try:
                    if owns_conn and conn.in_transaction:
                        conn.commit()
                    conn.execute("VACUUM")
                    report["vacuumed"] = True
                except sqlite3.Error as exc:
                    logger.warning("telemetry_retention VACUUM failed: %s", exc)

            if optimize:
                try:
                    conn.execute("PRAGMA optimize")
                    report["optimized"] = True
                except sqlite3.Error as exc:
                    logger.warning("telemetry_retention PRAGMA optimize failed: %s", exc)

        return report
    finally:
        if owns_conn:
            conn.close()


__all__ = [
    "DEFAULT_BATCH_SIZE",
    "DEFAULT_TTLS",
    "run_telemetry_retention",
]
