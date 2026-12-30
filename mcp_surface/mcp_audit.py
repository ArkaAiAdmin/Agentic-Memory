from __future__ import annotations
"""
Audit subsystem MCP tools — audit, audit_query, check_integrity.

Extracted from mcp_maintenance.py to reduce module size.
"""

import json
import math
import sqlite3
from datetime import datetime, timezone
from typing import Any, Optional, Union

from mcp_surface.mcp_common import (
    _resolve_memory_dir,
    _err,
    ErrorCode,
    GLOBAL_MEM_DIR,
    logger,
    with_audit,
)
from mcp_surface.mcp_instance import mcp


@with_audit("memory_audit")
def memory_audit() -> str:
    """Audit memory system health using SRMA-inspired metrics."""
    active_dir = _resolve_memory_dir()
    db_path = active_dir / "memory.db"
    if not db_path.exists():
        return _err(
            ErrorCode.DB_ERROR,
            f"No memory database found. Looked at:\n  - local:  {db_path} (cwd resolves to a project with no `memory/`)\n  - global: {GLOBAL_MEM_DIR / 'memory.db'}\nRun memory_rebuild first, or pass is_global=True to memory_save.",
        )
    try:
        from infra.db import open_db
        with open_db(db_path, timeout=30.0, pooled=True, row_factory=sqlite3.Row, write=False) as db:
            rows = db.execute(
                "SELECT id, LENGTH(COALESCE(content, '')) AS content_len, "
                "SUBSTR(COALESCE(content, ''), 1, 80) AS content_preview, "
                "created_at, updated_at, access_count, pinned FROM memories"
            ).fetchall()
        if not rows:
            return "No memories found to audit."
        now = datetime.now(timezone.utc)
        metrics = []
        corrupted_dates = 0
        for row in rows:
            content_len = row["content_len"] or 0
            raw_preview = row["content_preview"] or ""
            if isinstance(raw_preview, (bytes, bytearray)):
                raw_preview = raw_preview.decode("utf-8", errors="replace")
            content_preview = (
                str(raw_preview)
                .replace("\x00", "")
                .replace("\n", " ")
                .replace("\r", "")
            )
            access_count = row["access_count"] or 0
            created_at = row["created_at"]
            updated_at = row["updated_at"]
            try:
                created = datetime.fromisoformat(str(created_at))
                updated = datetime.fromisoformat(str(updated_at))
                if created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
                if updated.tzinfo is None:
                    updated = updated.replace(tzinfo=timezone.utc)
            except (ValueError, TypeError):
                corrupted_dates += 1
                continue
            days_since_creation = max(1.0, (now - created).total_seconds() / 86400)
            days_since_updated = max(0.0, (now - updated).total_seconds() / 86400)
            rho = access_count / days_since_creation
            psi = days_since_updated / max(1, access_count)
            omega = content_len / max(1, access_count)
            metrics.append(
                {
                    "id": row["id"],
                    "pinned": row["pinned"],
                    "access_count": access_count,
                    "rho": rho,
                    "psi": psi,
                    "omega": omega,
                    "content_preview": content_preview,
                }
            )
        n = len(metrics)
        max_rho = max(m["rho"] for m in metrics) or 1.0
        max_psi = max(m["psi"] for m in metrics) or 1.0
        max_omega = max(m["omega"] for m in metrics) or 1.0
        health_scores = []
        for m in metrics:
            n_rho = m["rho"] / max_rho
            n_psi = m["psi"] / max_psi
            n_omega = m["omega"] / max_omega
            health_scores.append((n_rho + (1 - n_psi) + (1 - n_omega)) / 3)
        overall_health = sum(health_scores) / n if n else 0
        drifted = sorted(metrics, key=lambda m: m["psi"], reverse=True)[:5]
        efficient = sorted(metrics, key=lambda m: m["omega"])[:5]
        never_accessed = [m for m in metrics if m["access_count"] == 0]
        lines = [
            "=== Memory Audit Report ===",
            f"Scope: {'global' if active_dir == GLOBAL_MEM_DIR else 'local'} ({active_dir})",
            f"Total memories: {n}",
            f"Overall health score: {overall_health:.3f} (0=worst, 1=best)",
            "",
            "--- Top 5 Most Drifted (candidates for archival) ---",
        ]
        for m in drifted:
            lines.append(
                f"  [{m['id']}] psi={m['psi']:.1f}  accesses={m['access_count']}  {m['content_preview']}"
            )
        lines.append("")
        lines.append("--- Top 5 Most Efficient (core knowledge) ---")
        for m in efficient:
            lines.append(
                f"  [{m['id']}] omega={m['omega']:.1f}  accesses={m['access_count']}  {m['content_preview']}"
            )
        lines.append("")
        max_never_shown = 25
        lines.append(
            f"--- Never Accessed ({len(never_accessed)} memories, candidates for deletion) ---"
        )
        for m in never_accessed[:max_never_shown]:
            lines.append(f"  [{m['id']}] {m['content_preview']}")
        omitted_never = len(never_accessed) - max_never_shown
        if omitted_never > 0:
            lines.append(f"  ... ({omitted_never} more omitted)")
        if corrupted_dates:
            lines.append("")
            lines.append(
                f"--- Skipped {corrupted_dates} memories with corrupt created_at/updated_at ---"
            )
        return "\n".join(lines)
    except Exception:
        logger.exception("during audit")
        return _err(ErrorCode.DB_ERROR, "during audit")


def _parse_ts(val: Any) -> Optional[float]:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        val_str = val.strip()
        try:
            return float(val_str)
        except ValueError:
            pass
        try:
            from datetime import datetime
            dt = datetime.fromisoformat(val_str.replace("Z", "+00:00"))
            return dt.timestamp()
        except Exception:
            return None
    return None


@mcp.tool()
@with_audit("memory_audit_query")
def memory_audit_query(
    tool_name: Optional[str] = None,
    since_ts: Optional[Union[float, str]] = None,
    until_ts: Optional[Union[float, str]] = None,
    only_errors: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> str:
    """Query the memory_audit_log table for observability."""
    active_dir = _resolve_memory_dir()
    db_path = active_dir / "memory.db"
    if not db_path.exists():
        return _err(ErrorCode.DB_ERROR, f"No memory database found at {db_path}.")
    if limit < 1 or limit > 500:
        return _err(ErrorCode.INVALID_PARAMS, "limit must be 1..500")
    if offset < 0:
        return _err(ErrorCode.INVALID_PARAMS, "offset must be >= 0")

    parsed_since = _parse_ts(since_ts)
    parsed_until = _parse_ts(until_ts)
    if parsed_since is not None and parsed_until is not None and parsed_since > parsed_until:
        return _err(ErrorCode.INVALID_PARAMS, "since_ts must be <= until_ts")

    where: list[str] = []
    params: list[Any] = []
    if tool_name is not None:
        tname = tool_name.strip()
        if tname.startswith("memory_"):
            alt_name = tname[7:]
        else:
            alt_name = "memory_" + tname
        where.append("(tool = ? OR tool = ?)")
        params.extend([tname, alt_name])
    if parsed_since is not None:
        where.append("ts >= ?")
        params.append(parsed_since)
    if parsed_until is not None:
        where.append("ts <= ?")
        params.append(parsed_until)
    if only_errors:
        where.append("error IS NOT NULL")
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    try:
        from infra._lazy_imports import open_db

        with open_db(db_path, timeout=5.0, row_factory=sqlite3.Row, write=False) as db:
            total = db.execute(
                f"SELECT COUNT(*) FROM memory_audit_log {where_sql}", params
            ).fetchone()[0]
            error_count = db.execute(
                f"SELECT COUNT(*) FROM memory_audit_log {where_sql + (' AND' if where_sql else 'WHERE')} error IS NOT NULL",
                params,
            ).fetchone()[0]
            if total == 0:
                return json.dumps(
                    {
                        "ok": True,
                        "rows": [],
                        "summary": {
                            "total": 0,
                            "errors": 0,
                            "returned": 0,
                            "limit": limit,
                            "offset": offset,
                        },
                    }
                )
            ts_min, ts_max = db.execute(
                f"SELECT MIN(ts), MAX(ts) FROM memory_audit_log {where_sql}", params
            ).fetchone()
            rows = db.execute(
                f"SELECT id, ts, tool, args, results_count, top1_id, latency_ms, error, request_id FROM memory_audit_log {where_sql} ORDER BY id DESC LIMIT ? OFFSET ?",
                params + [limit, offset],
            ).fetchall()
            out_rows = []
            for r in rows:
                out_rows.append(
                    {
                        "id": r["id"],
                        "ts": r["ts"],
                        "tool": r["tool"],
                        "args": json.loads(r["args"]) if r["args"] else None,
                        "results_count": r["results_count"],
                        "top1_id": r["top1_id"],
                        "latency_ms": r["latency_ms"],
                        "error": r["error"],
                        "request_id": r["request_id"],
                    }
                )
            return json.dumps(
                {
                    "ok": True,
                    "rows": out_rows,
                    "summary": {
                        "total": total,
                        "errors": error_count,
                        "returned": len(out_rows),
                        "limit": limit,
                        "offset": offset,
                        "ts_min": ts_min,
                        "ts_max": ts_max,
                    },
                }
            )
    except sqlite3.OperationalError:
        logger.exception("Query failed")
        return _err(ErrorCode.DB_ERROR, "Query failed")


@mcp.tool()
@with_audit("memory_circuit_breaker_status")
def memory_circuit_breaker_status(
    limit: int = 20,
    since_ts: Optional[float] = None,
) -> str:
    """Return the most recent auto-save circuit-breaker events.

    Audit-gap fix (2026-06-22 follow-up): the breaker state used to
    live only in process memory.  ``_persist_circuit_state`` now
    appends ``auto_save_circuit_open`` and ``auto_save_circuit_close``
    events to ``memory_audit_log`` (see ``auto_save.py``).  This
    function surfaces them so an operator can see the open/close
    history across process restarts.

    Args:
        limit: Maximum number of events to return (1..200, default 20).
        since_ts: Optional Unix-epoch lower bound; only events at or
            after this timestamp are returned.

    Returns:
        JSON with:
          - events: list of {ts, tool, args} dicts, newest first.
            ``args`` is the JSON-encoded details dict written by
            ``_persist_circuit_state`` (open: n_failures / window_s /
            cb_seconds / open_until; close: open_until_was /
            recovered_at).
          - summary: {total_events, open_count, close_count,
            ts_min, ts_max, limit}
    """
    try:
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or limit < 1
            or limit > 200
        ):
            return _err(ErrorCode.INVALID_PARAMS, "limit must be 1..200")
        since_ts_param: float | None = None
        if since_ts is not None:
            if isinstance(since_ts, bool) or not isinstance(since_ts, (int, float)):
                return _err(
                    ErrorCode.INVALID_PARAMS,
                    "since_ts must be a finite number (not bool)",
                )
            try:
                since_ts_param = float(since_ts)
            except OverflowError:
                return _err(
                    ErrorCode.INVALID_PARAMS,
                    "since_ts must be a finite number (not bool)",
                )
            if not math.isfinite(since_ts_param):
                return _err(
                    ErrorCode.INVALID_PARAMS,
                    "since_ts must be a finite number (not bool)",
                )
        active_dir = _resolve_memory_dir()
        db_path = active_dir / "memory.db"
        if not db_path.exists():
            return _err(
                ErrorCode.DB_ERROR,
                f"memory.db not found at {db_path} -- run memory_rebuild first.",
            )
        # Intentionally exclude auto_save_circuit_skip (unwired helper
        # _record_circuit_skip) so total_events == open_count + close_count.
        where_parts = [
            "tool IN ('auto_save_circuit_open', 'auto_save_circuit_close')"
        ]
        params: list[Any] = []
        if since_ts_param is not None:
            where_parts.append("ts >= ?")
            params.append(since_ts_param)
        where_sql = "WHERE " + " AND ".join(where_parts)
        from infra._lazy_imports import open_db

        with open_db(db_path, timeout=5.0, row_factory=sqlite3.Row, write=False) as db:
            total, open_count, close_count, ts_min, ts_max = db.execute(
                "SELECT "
                "  COUNT(*), "
                "  COALESCE(SUM(CASE WHEN tool = 'auto_save_circuit_open' THEN 1 ELSE 0 END), 0), "
                "  COALESCE(SUM(CASE WHEN tool = 'auto_save_circuit_close' THEN 1 ELSE 0 END), 0), "
                "  MIN(ts), "
                "  MAX(ts) "
                f"FROM memory_audit_log {where_sql}",
                params,
            ).fetchone()
            if total == 0:
                return json.dumps(
                    {
                        "ok": True,
                        "events": [],
                        "summary": {
                            "total_events": 0,
                            "open_count": 0,
                            "close_count": 0,
                            "ts_min": None,
                            "ts_max": None,
                            "limit": limit,
                        },
                    }
                )
            rows = db.execute(
                f"SELECT id, ts, tool, args FROM memory_audit_log {where_sql} "
                f"ORDER BY id DESC LIMIT ?",
                params + [limit],
            ).fetchall()
            out = []
            for r in rows:
                out.append(
                    {
                        "id": r["id"],
                        "ts": r["ts"],
                        "tool": r["tool"],
                        "args": json.loads(r["args"]) if r["args"] else None,
                    }
                )
            return json.dumps(
                {
                    "ok": True,
                    "events": out,
                    "summary": {
                        "total_events": total,
                        "open_count": open_count,
                        "close_count": close_count,
                        "ts_min": ts_min,
                        "ts_max": ts_max,
                        "limit": limit,
                    },
                }
            )
    except sqlite3.OperationalError:
        logger.exception("circuit_breaker_status query failed")
        return _err(ErrorCode.DB_ERROR, "circuit_breaker_status query failed")


@mcp.tool()
@with_audit("memory_check_integrity")
def memory_check_integrity(deep: bool = False) -> str:
    """Run a health check on the memory DB.

    G6 fix (2026-06-22): this is the *index / data* integrity check.
    Compare with the internal ``run_db_migrations`` (mcp_common.py)
    which only runs the schema migration forward — it does NOT
    check that the data is consistent.

    * ``memory_check_integrity`` (this tool) — calls
      ``memory_integrity.check_index_integrity``.  Reports FTS5
      drift, missing embeddings, dangling backlinks, FK violations,
      corrupt date columns, and a summary count of orphans.  Use
      this when an operator asks "is the DB healthy?".

    * ``run_db_migrations`` (mcp_common.py) — applies any pending
      migrations.  The ``memory_audit`` tool calls it implicitly
      before reading the audit data, so a fresh-migration DB is
      upgraded on the first audit call.  Use ``migration_runner.py``
      for explicit, operator-driven migration control.

    Both are safe to run repeatedly.  The two paths share an
    implicit dependency: ``check_integrity`` may report
    "schema_version out of date" if a migration was never applied;
    the fix is to run ``memory_audit`` (which triggers
    ``run_db_migrations``) or to call ``migration_runner.py
    upgrade`` directly.
    """
    try:
        from memory_integrity import check_index_integrity

        try:
            active_dir = _resolve_memory_dir()
        except Exception:
            active_dir = None
        if active_dir is None:
            return _err(ErrorCode.DB_ERROR, "No active memory directory found.")
        db_path = active_dir / "memory.db"
        if not db_path.exists():
            return _err(
                ErrorCode.DB_ERROR,
                f"memory.db not found at {db_path} -- run memory_rebuild first.",
            )
        report = check_index_integrity(db_path, deep=deep)
        lines = [
            f"Integrity check ({report['summary']})",
            f"  ok: {report['ok']}",
            "  findings:",
        ]
        for f in report["findings"]:
            lines.append(
                f"    [{f['severity']:8s}] {f.get('check', ''):20s} {f['message']}"
            )
            if f.get("fix_hint"):
                lines.append(f"               fix: {f['fix_hint']}")
        return "\n".join(lines)
    except Exception:
        logger.exception("memory_check_integrity failed")
        return _err(ErrorCode.DB_ERROR, "Integrity check failed")


@mcp.tool()
@with_audit("memory_temporal_contradictions")
def memory_temporal_contradictions(
    since_ts: Optional[float] = None,
    until_ts: Optional[float] = None,
    reason: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
) -> str:
    """T3.6: list fact-level supersession events in a time window.

    A "supersession event" is when one fact is marked as replaced by
    another (via the temporal KG's auto-detector or via manual override).
    Each row in the result includes:

      * the OLD fact (id, subject, predicate, object, event_time, invalid_at)
      * the NEW fact (id, subject, predicate, object, event_time)
      * reason (e.g. 'contradicted' / 'superseded' / 'expired' / 'manual')
      * contradiction_score (1.0 for deterministic auto-detection)
      * transaction_time — when the supersession was recorded

    Args:
      since_ts: Filter to events with transaction_time >= since_ts.
        Default: no lower bound.
      until_ts: Filter to events with transaction_time <= until_ts.
        Default: no upper bound.
      reason: Filter by invalidation_reason (e.g. 'contradicted'). Default: all.
      limit: Max rows to return (1..500). Default: 50.
      offset: Skip first N rows (for paging). Default: 0.

    Returns:
      JSON with ok, summary (total/returned/limit/offset), and rows.

    Use case: audit a window of time for fact changes — e.g. "what
    facts changed in the last 7 days?" or "show me all auto-detected
    contradictions this week".
    """
    active_dir = _resolve_memory_dir()
    db_path = active_dir / "memory.db"
    if not db_path.exists():
        return _err(ErrorCode.DB_ERROR, f"No memory database found at {db_path}.")
    if limit < 1 or limit > 500:
        return _err(ErrorCode.INVALID_PARAMS, "limit must be 1..500")
    if offset < 0:
        return _err(ErrorCode.INVALID_PARAMS, "offset must be >= 0")
    if since_ts is not None and until_ts is not None and since_ts > until_ts:
        return _err(ErrorCode.INVALID_PARAMS, "since_ts must be <= until_ts")

    where: list[str] = ["old.superseded_by IS NOT NULL"]
    params: list[Any] = []
    if since_ts is not None:
        where.append("old.transaction_time >= ?")
        params.append(since_ts)
    if until_ts is not None:
        where.append("old.transaction_time <= ?")
        params.append(until_ts)
    if reason is not None:
        where.append("old.invalidation_reason = ?")
        params.append(reason)
    where_sql = " AND ".join(where)

    try:
        # Read-only URI bypasses the flock — WAL allows concurrent reads
        # alongside the live auto-save daemon.  This is a read-only query
        # so no flock protection is needed.
        ro_uri = f"file:{db_path}?mode=ro"
        with sqlite3.connect(ro_uri, uri=True) as db:
            db.row_factory = sqlite3.Row
            tables = {
                row[0]
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "kg_facts" not in tables:
                return _err(
                    ErrorCode.DB_ERROR,
                    "kg_facts table not found (pre-temporal-KG schema).",
                )
            total = db.execute(
                f"SELECT COUNT(*) FROM kg_facts AS old WHERE {where_sql}",
                params,
            ).fetchone()[0]
            rows = db.execute(
                f"""
                SELECT
                    old.id AS old_id,
                    old.subject AS old_subject,
                    old.predicate AS old_predicate,
                    old.object AS old_object,
                    old.event_time AS old_event_time,
                    old.event_time_granularity AS old_granularity,
                    old.invalid_at AS old_invalid_at,
                    new.id AS new_id,
                    new.subject AS new_subject,
                    new.predicate AS new_predicate,
                    new.object AS new_object,
                    new.event_time AS new_event_time,
                    new.event_time_granularity AS new_granularity,
                    old.invalidation_reason AS reason,
                    old.contradiction_score AS score,
                    old.transaction_time AS ts
                FROM kg_facts AS old
                JOIN kg_facts AS new ON old.superseded_by = new.id
                WHERE {where_sql}
                ORDER BY old.transaction_time DESC
                LIMIT ? OFFSET ?
                """,
                params + [limit, offset],
            ).fetchall()
            out = []
            for r in rows:
                out.append(
                    {
                        "old": {
                            "id": r["old_id"],
                            "subject": r["old_subject"],
                            "predicate": r["old_predicate"],
                            "object": r["old_object"],
                            "event_time": r["old_event_time"],
                            "event_time_granularity": r["old_granularity"],
                            "invalid_at": r["old_invalid_at"],
                        },
                        "new": {
                            "id": r["new_id"],
                            "subject": r["new_subject"],
                            "predicate": r["new_predicate"],
                            "object": r["new_object"],
                            "event_time": r["new_event_time"],
                            "event_time_granularity": r["new_granularity"],
                        },
                        "reason": r["reason"],
                        "contradiction_score": r["score"],
                        "transaction_time": r["ts"],
                    }
                )
            return json.dumps(
                {
                    "ok": True,
                    "summary": {
                        "total": total,
                        "returned": len(out),
                        "limit": limit,
                        "offset": offset,
                    },
                    "rows": out,
                },
                indent=2,
            )
    except Exception as e:
        logger.exception("memory_temporal_contradictions failed")
        return _err(ErrorCode.DB_ERROR, f"temporal_contradictions failed: {e}")


@mcp.tool()
@with_audit("memory_temporal_query")
def memory_temporal_query(
    operation: str,
    as_of: Optional[float] = None,
    fact_id: Optional[int] = None,
    since_ts: Optional[float] = None,
    query: Optional[str] = None,
    limit: int = 100,
) -> str:
    """T4.5: time-aware queries on the fact-level knowledge graph.

    Single entry point for three time-aware operations:

      * ``operation="at_time"``      — facts valid at epoch ``as_of``.
                                       ``query`` (optional) adds a
                                       case-insensitive substring
                                       filter on subject/predicate/object.
      * ``operation="chain"``        — walk the ``superseded_by`` chain
                                       for ``fact_id`` (oldest first).
      * ``operation="changed_since"``— facts inserted or invalidated
                                       since epoch ``since_ts``.

    Args:
      operation: one of 'at_time' / 'chain' / 'changed_since'.
      as_of: epoch seconds (for at_time).
      fact_id: int (for chain).
      since_ts: epoch seconds (for changed_since).
      query: optional case-insensitive substring filter (at_time only).
      limit: max rows (at_time and changed_since; default 100).

    Returns:
      JSON with ok, operation, and the rows.
    """
    active_dir = _resolve_memory_dir()
    db_path = active_dir / "memory.db"
    if not db_path.exists():
        return _err(ErrorCode.DB_ERROR, f"No memory database found at {db_path}.")
    if operation not in ("at_time", "chain", "changed_since"):
        return _err(
            ErrorCode.INVALID_PARAMS,
            f"operation must be 'at_time', 'chain', or 'changed_since' (got {operation!r})",
        )
    if limit < 1 or limit > 1000:
        return _err(ErrorCode.INVALID_PARAMS, "limit must be 1..1000")
    if operation == "at_time" and as_of is None:
        return _err(
            ErrorCode.INVALID_PARAMS,
            "as_of (epoch seconds) is required for operation='at_time'",
        )
    if operation == "chain" and fact_id is None:
        return _err(
            ErrorCode.INVALID_PARAMS,
            "fact_id is required for operation='chain'",
        )
    if operation == "changed_since" and since_ts is None:
        return _err(
            ErrorCode.INVALID_PARAMS,
            "since_ts (epoch seconds) is required for operation='changed_since'",
        )
    try:
        from fact.fact_temporal import (
            query_facts_at_time,
            query_fact_supersession_chain,
            query_facts_changed_since,
        )

        # Read-only URI bypasses the flock — same as
        # memory_temporal_contradictions above.
        ro_uri = f"file:{db_path}?mode=ro"
        with sqlite3.connect(ro_uri, uri=True) as db:
            db.row_factory = sqlite3.Row
            if operation == "at_time":
                assert as_of is not None  # validated above
                rows = query_facts_at_time(db, as_of, query=query, limit=limit)
            elif operation == "chain":
                assert fact_id is not None  # validated above
                rows = query_fact_supersession_chain(db, fact_id)
            else:  # changed_since
                assert since_ts is not None  # validated above
                rows = query_facts_changed_since(db, since_ts, limit=limit)
            return json.dumps(
                {
                    "ok": True,
                    "operation": operation,
                    "count": len(rows),
                    "rows": rows,
                },
                indent=2,
            )
    except Exception as e:
        logger.exception("memory_temporal_query failed")
        return _err(ErrorCode.DB_ERROR, f"temporal_query failed: {e}")


def _run_compliance_check(
    session_id: str = "",
    *,
    db_path: str | Path | None = None,
    tenant_id: str | None = None,
) -> str:
    """Internal implementation for compliance posture checks with DB/tenant scoping."""
    try:
        import os
        import stat
        from pathlib import Path
        from infra.audit import (
            get_audit_drop_metrics,
            verify_audit_chain,
            verify_audit_checkpoint,
        )

        if tenant_id is not None and (not isinstance(tenant_id, str) or not tenant_id.strip()):
            return _err(ErrorCode.INVALID_PARAMS, "invalid tenant_id")
        scope_tenant = tenant_id.strip() if tenant_id is not None else None

        if db_path is not None:
            db_file = Path(db_path)
            mem_dir = db_file.parent
        else:
            mem_dir = GLOBAL_MEM_DIR
            db_file = mem_dir / "memory.db"
        marker_file = mem_dir / ".last_session_save.json"
        health_file = mem_dir / ".health_status.json"
        kek_file = mem_dir / ".master_key"
        signing_key_file = mem_dir / ".gdpr_signing_key"

        checks: list[dict] = []
        findings: list[str] = []
        score = 1.0

        # 1. Audit DB presence, chain integrity, immutability triggers, and checkpoint readiness
        if not db_file.exists():
            checks.append(
                {
                    "control": "CC7.2",
                    "name": "audit_database",
                    "status": "fail",
                    "detail": "memory database missing",
                }
            )
            findings.append("Audit database missing (fail-closed)")
            score -= 0.35
        else:
            ro_uri = f"file:{db_file}?mode=ro"
            try:
                with sqlite3.connect(ro_uri, uri=True) as conn:
                    chain_res = verify_audit_chain(conn, tenant_id=scope_tenant)
                    chain_ok = bool(chain_res.get("valid", False))
                    checks.append(
                        {
                            "control": "CC7.2",
                            "name": "audit_chain_integrity",
                            "status": "ok" if chain_ok else "fail",
                            "detail": (
                                f"checked={chain_res.get('checked', 0)}"
                                if chain_ok
                                else str(chain_res.get("reason") or "chain verification failed")
                            ),
                        }
                    )
                    if not chain_ok:
                        findings.append("Audit hash chain failed verification")
                        score -= 0.25

                    triggers = {
                        str(r[0])
                        for r in conn.execute(
                            "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='memory_audit_log'"
                        ).fetchall()
                    }
                    has_no_del = "trg_memory_audit_log_no_delete" in triggers
                    has_no_upd = "trg_memory_audit_log_no_update" in triggers
                    ctrl_row = None
                    try:
                        ctrl_row = conn.execute(
                            "SELECT allow_delete FROM audit_retention_control WHERE id = 1"
                        ).fetchone()
                    except sqlite3.Error:
                        ctrl_row = None
                    gate_closed = ctrl_row is not None and int(ctrl_row[0]) == 0
                    trig_ok = has_no_del and has_no_upd and gate_closed
                    checks.append(
                        {
                            "control": "CC7.2",
                            "name": "audit_immutability_triggers",
                            "status": "ok" if trig_ok else "fail",
                            "detail": (
                                f"no_delete={has_no_del}, no_update={has_no_upd}, gate_closed={gate_closed}"
                            ),
                        }
                    )
                    if not trig_ok:
                        findings.append("Audit immutability triggers or control gate misconfigured")
                        score -= 0.15

                    chk_id_arg: str | None = None
                    if scope_tenant is not None:
                        try:
                            chk_row = conn.execute(
                                "SELECT id FROM audit_chain_checkpoints "
                                "WHERE tenant_id = ? "
                                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                                (scope_tenant,),
                            ).fetchone()
                            chk_id_arg = str(chk_row[0]) if chk_row is not None else "__none__"
                        except sqlite3.Error:
                            chk_id_arg = "__none__"
                    if chk_id_arg == "__none__":
                        chk_res = {"valid": False, "reason": "no verified checkpoint for tenant"}
                    else:
                        chk_res = verify_audit_checkpoint(
                            conn,
                            checkpoint_id=chk_id_arg,
                            key_path=signing_key_file,
                        )
                    chk_ok = bool(chk_res.get("valid", False))
                    checks.append(
                        {
                            "control": "CC7.2",
                            "name": "evidence_checkpoint_ready",
                            "status": "ok" if chk_ok else "warn",
                            "detail": (
                                f"checkpoint={chk_res.get('checkpoint_id')}, seq={chk_res.get('up_to_seq_no')}"
                                if chk_ok
                                else str(chk_res.get("reason") or "no verified checkpoint")
                            ),
                        }
                    )
                    if not chk_ok:
                        score -= 0.05
            except sqlite3.Error:
                checks.append(
                    {
                        "control": "CC7.2",
                        "name": "audit_database",
                        "status": "fail",
                        "detail": "unable to inspect audit database",
                    }
                )
                findings.append("Unable to inspect audit database")
                score -= 0.35

        # 2. Auth / strict token posture (booleans only, never print secret values)
        raw_auth_mode = (os.environ.get("MEMORY_AUTH_MODE") or "closed").strip().lower()
        auth_mode = raw_auth_mode if raw_auth_mode in ("closed", "open", "strict") else "unknown"
        api_token_set = bool(os.environ.get("MEMORY_API_TOKEN", "").strip())
        if auth_mode in ("closed", "strict"):
            auth_status = "ok" if api_token_set else "warn"
        else:
            auth_status = "fail"
        checks.append(
            {
                "control": "CC6.1",
                "name": "auth_posture",
                "status": auth_status,
                "detail": f"mode={auth_mode}, token_configured={api_token_set}",
            }
        )
        if auth_mode in ("open", "unknown") or not api_token_set:
            findings.append("Auth mode is open/unknown or API token is not configured")
            score -= 0.15 if auth_mode in ("open", "unknown") else 0.1

        # 3. Encryption & signing key posture
        kek_env = bool(os.environ.get("MEMORY_MASTER_KEY", "").strip())
        kek_file_ok = False
        if kek_file.exists():
            try:
                kek_file_ok = (stat.S_IMODE(kek_file.stat().st_mode) & 0o077) == 0
            except OSError:
                kek_file_ok = False
        enc_ok = kek_env or kek_file_ok
        sig_env = bool(os.environ.get("MEMORY_GDPR_SIGNING_KEY", "").strip())
        sig_file_ok = False
        if signing_key_file.exists():
            try:
                sig_file_ok = (stat.S_IMODE(signing_key_file.stat().st_mode) & 0o077) == 0
            except OSError:
                sig_file_ok = False
        sig_ok = sig_env or sig_file_ok
        checks.append(
            {
                "control": "CC6.7",
                "name": "encryption_and_signing",
                "status": "ok" if (enc_ok and sig_ok) else "fail",
                "detail": f"kek_ready={enc_ok}, signing_key_ready={sig_ok}",
            }
        )
        if not (enc_ok and sig_ok):
            findings.append("Encryption KEK or Ed25519 signing key missing or insecure permissions")
            score -= 0.15

        # 4. Drop metrics
        drops = get_audit_drop_metrics()
        total_drops = int(drops.get("total_drops", 0))
        checks.append(
            {
                "control": "CC7.2",
                "name": "audit_drop_metrics",
                "status": "ok" if total_drops == 0 else "warn",
                "detail": f"total_drops={total_drops}",
            }
        )
        if total_drops > 0:
            score -= 0.05

        # 5. Session marker & health status (fail-closed: missing files deduct score)
        if marker_file.exists():
            try:
                marker = json.loads(marker_file.read_text(encoding="utf-8"))
                saved_at = marker.get("saved_at", 0)
                tool_count = marker.get("tool_count", 0)
                if saved_at > 0:
                    checks.append(
                        {"rule": "#7", "name": "session_end_save", "status": "ok", "detail": f"saved_at={saved_at}, tools={tool_count}"}
                    )
                elif tool_count > 0:
                    checks.append(
                        {"rule": "#7", "name": "session_end_save", "status": "skipped", "detail": f"{tool_count} tool calls without session-end save"}
                    )
                    findings.append("Rule #7: session-end memory_save not performed")
                    score -= 0.1
                else:
                    checks.append(
                        {"rule": "#7", "name": "session_end_save", "status": "no_activity", "detail": "no tool calls recorded"}
                    )
            except (json.JSONDecodeError, OSError):
                checks.append(
                    {"rule": "#7", "name": "session_end_save", "status": "error", "detail": "unreadable session marker"}
                )
                score -= 0.05
        else:
            checks.append(
                {"rule": "#7", "name": "session_end_save", "status": "missing", "detail": "session marker not found"}
            )
            score -= 0.05

        if health_file.exists():
            try:
                health = json.loads(health_file.read_text(encoding="utf-8"))
                overall = bool(health.get("overall_healthy", False))
                alerts = health.get("alerts", [])
                ts = health.get("timestamp", "unknown")
                checks.append(
                    {
                        "rule": "#5,#9-11",
                        "name": "system_health",
                        "status": "ok" if overall else "unhealthy",
                        "detail": f"timestamp={ts}, alerts={len(alerts)}, healthy={overall}",
                    }
                )
                if not overall:
                    score -= 0.1
                    findings.append(f"System health check reported {len(alerts)} alert(s)")
            except (json.JSONDecodeError, OSError):
                checks.append(
                    {"rule": "#5,#9-11", "name": "system_health", "status": "error", "detail": "unreadable health status"}
                )
                score -= 0.05
        else:
            checks.append(
                {"rule": "#5,#9-11", "name": "system_health", "status": "missing", "detail": "health status file not found"}
            )
            score -= 0.05

        score = max(0.0, min(1.0, score))
        has_failures = any(c.get("status") == "fail" for c in checks)

        return json.dumps(
            {
                "ok": not has_failures,
                "compliance_score": round(score, 2),
                "checks": checks,
                "skipped": findings,
                "findings": findings,
                "recommendation": (
                    findings[0] if findings else "All checked compliance controls are satisfied."
                ),
            },
            indent=2,
        )
    except Exception:
        logger.exception("memory_compliance_check failed")
        return _err(ErrorCode.DB_ERROR, "compliance_check failed")


@mcp.tool()
@with_audit("memory_compliance_check")
def memory_compliance_check(session_id: str = "") -> str:
    """Run live SOC 2 & AGENTS.md compliance posture checks.

    Fail-closed: missing databases, missing immutability triggers, broken
    audit hash chains, missing auth/encryption keys, or unhealthy status
    files deduct from ``compliance_score`` and flag ``ok: false``.
    Never leaks secret values or internal filesystem paths (Rule 18).
    """
    return _run_compliance_check(session_id=session_id)
