"""Adaptive Retention for agentic-memory.

Auto-tunes decay half-life based on access patterns.
Notes with high access rates get longer retention; low-access notes decay faster.

Opt-in via MEMORY_ADAPTIVE_RETENTION=1.
"""

from __future__ import annotations

import logging
logger = logging.getLogger(__name__)

import json
import sqlite3
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from infra.db import AnyConnection
import threading
import time
from collections import Counter, OrderedDict
from pathlib import Path
from typing import Any, Optional

from infra.memory_common import safe_close_db, connection_pool

__all__ = [
    "ADAPTIVE_RETENTION_ENABLED",  # noqa: F822 — dynamically resolved via __getattr__
    "ensure_adaptive_schema",
    "compute_adaptive_halflife",
    "batch_update_retention",
    "retention_stats",
    "invalidate_audit_hits_cache",
    "get_last_access_query",
    "get_last_access_queries_batch",
]

# ADAPTIVE_RETENTION_ENABLED is dynamically resolved via __getattr__

_DEFAULT_HALF_LIFE_DAYS = 180
_MIN_HALF_LIFE_DAYS = 30
_MAX_HALF_LIFE_DAYS = 730  # 2 years
_ACCESS_BOOST_FACTOR = 0.75  # each access event extends half-life by this factor
_MAX_BOOST_MULTIPLIER = 4.0  # max multiplier on base half-life

# Module-level cache for memory_audit_log → note_id hit counts.
# Keyed by db_path so multiple DBs are tracked independently.
# Bypasses the O(N×M) re-scan of memory_audit_log when compute_adaptive_halflife
# is called once per note (e.g. inside a per-note loop).
# Callers that mutate memory_audit_log (e.g. crons) should call
# invalidate_audit_hits_cache() to drop the stale entry.
_AUDIT_HITS_CACHE_MAX = 32
_audit_hits_cache_by_db: OrderedDict[str, dict[str, int]] = OrderedDict()
_audit_hits_cache_lock = threading.Lock()


def _cache_put_audit_hits(db_key: str, hits: dict[str, int]) -> None:
    """Insert/refresh db_key in the LRU audit-hits cache (caller holds lock)."""
    _audit_hits_cache_by_db[db_key] = hits
    _audit_hits_cache_by_db.move_to_end(db_key)
    while len(_audit_hits_cache_by_db) > _AUDIT_HITS_CACHE_MAX:
        _audit_hits_cache_by_db.popitem(last=False)


def _build_audit_hits_index(conn: AnyConnection) -> dict[str, int]:
    """Scan memory_audit_log once and return a {note_id: hit_count} map.

    Catches sqlite3.OperationalError (table doesn't exist) and returns {}.
    """
    try:
        rows = conn.execute(
            "SELECT top1_id FROM memory_audit_log "
            "WHERE tool = 'memory_search' AND top1_id IS NOT NULL"
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    hits: dict[str, int] = {}
    for row in rows:
        raw = row[0]
        if not raw or not isinstance(raw, str):
            continue
        raw = raw.strip()
        if not raw:
            continue
        if raw.startswith("{"):
            try:
                preview = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                continue
            if isinstance(preview, dict):
                for k in preview:
                    if isinstance(k, str):
                        hits[k] = hits.get(k, 0) + 1
                continue
        if len(raw) < 200:
            hits[raw] = hits.get(raw, 0) + 1
    return hits


def invalidate_audit_hits_cache(db_path: str | None = None) -> None:
    """Drop the audit_hits cache. If db_path is given, drop only that entry.

    Call this after writing to memory_audit_log to ensure the next
    compute_adaptive_halflife call sees fresh data.
    """
    with _audit_hits_cache_lock:
        if db_path is None:
            _audit_hits_cache_by_db.clear()
        else:
            _audit_hits_cache_by_db.pop(str(db_path), None)


def ensure_adaptive_schema(conn: AnyConnection) -> None:
    """Create user_access_log table if it doesn't exist."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS user_access_log (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            note_id    TEXT    NOT NULL,
            access_ts  REAL    NOT NULL,
            source     TEXT    NOT NULL DEFAULT 'unknown',
            FOREIGN KEY (note_id) REFERENCES memories(id) ON DELETE CASCADE
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_user_access_note ON user_access_log(note_id)"
    )
    # TTL cleanup: drop rows older than 30 days to prevent unbounded growth (F-009)
    try:
        import time

        cutoff = time.time() - (30 * 86400)
        conn.execute("DELETE FROM user_access_log WHERE access_ts < ?", (cutoff,))
    except sqlite3.OperationalError:
        pass


def record_access(
    conn: AnyConnection, note_id: str, source: str = "search"
) -> None:
    """Record a user access event for a note.

    Args:
        conn: database connection
        note_id: the note that was accessed
        source: how it was accessed ('search', 'read', 'list', etc.)
    """
    import sys

    if not sys.modules[__name__].ADAPTIVE_RETENTION_ENABLED:
        return
    try:
        # Live schema column is `access_ts` (not `accessed_at` as
        # originally assumed in the 2026-06-14 audit). The earlier
        # "fix" flow unintentionally inverted this and reintroduced
        # the silent-swallowed-OperationalError class. Reverted to
        # access_ts which is the actual live column.
        conn.execute(
            "INSERT INTO user_access_log (note_id, access_ts, source) VALUES (?, ?, ?)",
            (note_id, time.time(), source),
        )
        # Do NOT commit here — let the caller manage the transaction.
        # Explicit commits break the Saga coordinator's rollback semantics.
    except (sqlite3.OperationalError, sqlite3.IntegrityError):
        pass  # table may not exist yet or note_id is a synthetic/virtual result


def compute_adaptive_halflife(
    note_id: str,
    base_halflife: float = _DEFAULT_HALF_LIFE_DAYS,
    db_path: str | None = None,
    conn: AnyConnection | None = None,
    audit_hits: int | None = None,
    access_count: int | None = None,
) -> float:
    """Compute adaptive half-life for a note based on its access history.

    High access count → longer half-life (slower decay).
    Low access count → shorter half-life (faster decay).

    Args:
        note_id: the note to evaluate
        base_halflife: default half-life in days
        db_path: optional path to memory.db
        conn: optional active connection
        audit_hits: optional pre-computed audit log hits for this note
        access_count: optional pre-computed user_access_log count for this note

    Returns:
        adapted half-life in days
    """
    if access_count is not None:
        if isinstance(access_count, bool) or not isinstance(access_count, int) or access_count < 0:
            raise ValueError("access_count must be a non-negative int")

    import sys

    if not sys.modules[__name__].ADAPTIVE_RETENTION_ENABLED:
        return base_halflife

    try:
        from infra._lazy_imports import get_memory_paths

        _, local_mem, global_mem = get_memory_paths()
        actual_db = db_path or str(local_mem / "memory.db")
        if not actual_db:
            return base_halflife
    except ImportError:
        return base_halflife

    try:
        should_close = conn is None
        if conn is None:
            conn = connection_pool.get(actual_db)
        try:
            # Count access events for this note (use pre-computed value if provided)
            if access_count is None:
                total_access = 0
                try:
                    row = conn.execute(
                        "SELECT COUNT(*) FROM user_access_log WHERE note_id = ?", (note_id,)
                    ).fetchone()
                    if row is not None:
                        total_access = row[0]
                except sqlite3.OperationalError:
                    pass  # table doesn't exist yet
            else:
                total_access = access_count

            # Count search hits (via audit log) — use pre-computed value if available
            if audit_hits is not None:
                total_access += audit_hits
            else:
                # Use module-level cache to avoid O(N×M) memory_audit_log re-scan when
                # called once per note. Cache is per-db_path and invalidated on
                # writes via invalidate_audit_hits_cache().
                cache_key = actual_db
                with _audit_hits_cache_lock:
                    cached_hits_map = _audit_hits_cache_by_db.get(cache_key)
                    if cached_hits_map is not None:
                        _audit_hits_cache_by_db.move_to_end(cache_key)
                    else:
                        cached_hits_map = _build_audit_hits_index(conn)
                        _cache_put_audit_hits(cache_key, cached_hits_map)
                total_access += cached_hits_map.get(note_id, 0)
        finally:
            if should_close:
                safe_close_db(conn)

        # Compute multiplier: each access boosts half-life
        multiplier = min(
            1.0 + (total_access * _ACCESS_BOOST_FACTOR), _MAX_BOOST_MULTIPLIER
        )
        adapted = base_halflife * multiplier
        return max(_MIN_HALF_LIFE_DAYS, min(_MAX_HALF_LIFE_DAYS, adapted))
    except Exception as e:
        logger.warning("compute_adaptive_halflife failed: %s", e)
        return base_halflife


def batch_update_retention(
    base_halflife: float = _DEFAULT_HALF_LIFE_DAYS,
    dry_run: bool = False,
    db_path: str | None = None,
    conn: AnyConnection | None = None,
) -> dict:
    """Batch compute and optionally store adaptive half-lives for all notes.

    Stores the adapted half-life in each note's metadata under "adaptive_halflife_days".

    Args:
        base_halflife: default half-life in days
        dry_run: if True, don't write anything
        db_path: optional explicit path to the database. If not provided,
                 resolves via get_memory_paths() (CWD-dependent).
        conn: optional active Connection/ProxyConnection to use.
              If provided, prevents opening a new session.

    Returns:
        dict with stats
    """
    import sys

    if not sys.modules[__name__].ADAPTIVE_RETENTION_ENABLED:
        return {"enabled": False}

    try:
        if db_path is None:
            from infra.memory_common import get_memory_paths

            _, local_mem, global_mem = get_memory_paths()
            actual_db = str(local_mem / "memory.db")
        else:
            actual_db = str(db_path)
        if not actual_db:
            return {"enabled": True, "error": "db_path not found"}
    except ImportError:
        return {"enabled": True, "error": "memory_common not found"}

    conn_to_use: AnyConnection | None = None
    should_close = False
    try:
        if conn is None:
            from infra.db_write_queue import sqlite_write_queue
            conn_to_use = sqlite_write_queue.start_session(Path(actual_db))
            should_close = True
        else:
            conn_to_use = conn
            should_close = False

        ensure_adaptive_schema(conn_to_use)
        try:
            rows = conn_to_use.execute(
                "SELECT id, metadata FROM memories WHERE deleted_at IS NULL"
            ).fetchall()

            # Pre-compute audit log search hits once (O(M) instead of O(N*M))
            # and stash in the module-level cache so compute_adaptive_halflife
            # can reuse it without re-scanning.
            _audit_hits_cache = _build_audit_hits_index(conn_to_use)
            with _audit_hits_cache_lock:
                _cache_put_audit_hits(actual_db, _audit_hits_cache)

            # Pre-compute user_access_log counts once (avoids N+1 queries).
            access_counts: dict[str, int] = {}
            try:
                for nid, cnt in conn_to_use.execute(
                    "SELECT note_id, COUNT(*) FROM user_access_log GROUP BY note_id"
                ).fetchall():
                    access_counts[nid] = int(cnt)
            except sqlite3.OperationalError:
                access_counts = {}

            updated = 0
            halflife_dist: Counter[str] = Counter()

            for note_id, meta_json in rows:
                halflife = compute_adaptive_halflife(
                    note_id,
                    base_halflife,
                    actual_db,
                    conn=conn_to_use,
                    audit_hits=_audit_hits_cache.get(note_id, 0),
                    access_count=access_counts.get(note_id, 0),
                )

                # Bucket for distribution
                if halflife <= 60:
                    halflife_dist["30-60d"] += 1
                elif halflife <= 180:
                    halflife_dist["61-180d"] += 1
                elif halflife <= 365:
                    halflife_dist["181-365d"] += 1
                else:
                    halflife_dist["365d+"] += 1

                if not dry_run:
                    try:
                        meta = json.loads(meta_json or "{}")
                    except (json.JSONDecodeError, TypeError):
                        meta = {}
                    if not isinstance(meta, dict):
                        meta = {}
                    new_adaptive = round(halflife, 1)
                    old_adaptive = meta.get("adaptive_halflife_days")
                    old_base = meta.get("base_halflife_days")
                    if (
                        isinstance(old_adaptive, (int, float))
                        and not isinstance(old_adaptive, bool)
                        and old_adaptive == new_adaptive
                        and isinstance(old_base, (int, float))
                        and not isinstance(old_base, bool)
                        and old_base == base_halflife
                    ):
                        continue
                    meta["adaptive_halflife_days"] = new_adaptive
                    meta["base_halflife_days"] = base_halflife
                    from save.pipeline import update_memory_columns

                    update_memory_columns(
                        conn_to_use, note_id, {"metadata": json.dumps(meta)}
                    )
                    updated += 1

            if conn_to_use is not None and not dry_run:
                conn_to_use.commit()
        finally:
            if should_close and conn_to_use:
                try:
                    conn_to_use.close()
                except Exception as e:
                    logger.warning("batch_update_retention failed: %s", e)
        return {
            "enabled": True,
            "total_notes": len(rows),
            "updated": updated,
            "halflife_distribution": dict(halflife_dist),
            "dry_run": dry_run,
        }
    except Exception as e:
        logger.warning("batch_update_retention failed: %s", e)
        return {"enabled": True, "error": str(e)}


def retention_stats(db_path: str | None = None) -> dict:
    """Return retention statistics."""
    import sys

    if not sys.modules[__name__].ADAPTIVE_RETENTION_ENABLED:
        return {"enabled": False}

    try:
        from infra._lazy_imports import get_memory_paths

        _, local_mem, global_mem = get_memory_paths()
        actual_db = db_path or str(local_mem / "memory.db")
        if not actual_db:
            return {"enabled": True, "error": "db_path not found"}
    except ImportError:
        return {"enabled": True, "error": "memory_common not found"}

    try:
        conn = connection_pool.get(actual_db)
        try:
            row = conn.execute(
                "SELECT COUNT(hl), AVG(hl), MIN(hl), MAX(hl) FROM ("
                "  SELECT CASE"
                "    WHEN metadata IS NOT NULL AND json_valid(metadata)"
                "    THEN CASE"
                "      WHEN json_type(metadata) = 'object'"
                "       AND json_type(metadata, '$.adaptive_halflife_days') IN ('integer', 'real')"
                "       AND typeof(json_extract(metadata, '$.adaptive_halflife_days')) IN ('integer', 'real')"
                "      THEN json_extract(metadata, '$.adaptive_halflife_days')"
                "    END"
                "  END AS hl"
                "  FROM memories"
                "  WHERE deleted_at IS NULL"
                ")"
            ).fetchone()
        finally:
            safe_close_db(conn)

        count = int(row[0] or 0) if row else 0
        if count == 0:
            return {
                "enabled": True,
                "notes_with_adaptive_halflife": 0,
                "mean_halflife_days": _DEFAULT_HALF_LIFE_DAYS,
            }

        return {
            "enabled": True,
            "notes_with_adaptive_halflife": count,
            "mean_halflife_days": round(float(row[1]), 1),
            "min_halflife_days": round(float(row[2]), 1),
            "max_halflife_days": round(float(row[3]), 1),
        }
    except Exception as e:
        logger.warning("retention_stats failed: %s", e)
        return {"enabled": True, "error": "stats unavailable"}


def get_last_access_query(
    note_id: str,
    db_path: str | None = None,
) -> Optional[str]:
    """Return the most recent search query that returned this note.

    Looks up ``memory_audit_log`` for the most recent ``memory_search``
    entry whose ``top1_id`` matches ``note_id``.  Returns the query
    string extracted from ``args`` (JSON), or ``None`` if no such
    search exists.

    P1-10 fix (2026-06-24): this function was previously missing from
    ``adaptive_retention``, causing the N+1 caller in
    ``search/scoring.py::_apply_neural_forget_curve`` to be a silent
    no-op.  The batch version ``get_last_access_queries_batch`` is the
    preferred interface for callers that need to look up many note_ids
    at once.

    Args:
        note_id: The note id to look up.
        db_path: Optional explicit path to the database.  If not given,
            resolves via ``get_memory_paths()``.

    Returns:
        The query string, or ``None`` if no matching audit entry exists.
    """
    result = get_last_access_queries_batch([note_id], db_path=db_path)
    return result.get(note_id)


def _get_last_access_queries_batch_with_status(
    note_ids: list[str],
    db_path: str | None = None,
    *,
    conn: Any = None,
) -> tuple[dict[str, Optional[str]], bool]:
    """Return ``(result, cacheable)`` for ``memory_audit_log`` last-access lookups.

    ``cacheable`` is ``True`` only when the query succeeded cleanly or
    ``memory_audit_log`` genuinely does not exist yet (``no such table``).
    Pool checkout failures, lock/busy errors, and unexpected SQLite errors
    return ``cacheable=False`` so callers never negative-cache transient faults.
    """
    if not note_ids:
        return {}, True

    result: dict[str, Optional[str]] = {nid: None for nid in note_ids}
    owns_conn = False
    if conn is None:
        try:
            from infra._lazy_imports import get_memory_paths

            _, local_mem, _ = get_memory_paths()
            actual_db = db_path or str(local_mem / "memory.db")
            if not actual_db:
                return result, False
        except ImportError:
            return result, False

        try:
            conn = connection_pool.get(actual_db)
        except Exception as e:
            logger.warning("get_last_access_queries_batch failed: %s", e)
            return result, False
        owns_conn = True

    cacheable = True
    try:
        # Use a single query that picks the most recent memory_search
        # per top1_id in the given set.  Window functions (ROW_NUMBER
        # OVER) are supported in SQLite 3.25+; if the table doesn't
        # exist, treat missing table as cacheable while marking transient
        # errors (locked/busy/I/O) non-cacheable.
        placeholders = ",".join("?" * len(note_ids))
        try:
            rows = conn.execute(
                f"""
                SELECT top1_id, args FROM (
                    SELECT top1_id, args, ts,
                           ROW_NUMBER() OVER (
                               PARTITION BY top1_id ORDER BY ts DESC
                           ) AS rn
                    FROM memory_audit_log
                    WHERE tool = 'memory_search'
                      AND top1_id IN ({placeholders})
                ) WHERE rn = 1
                """,
                tuple(note_ids),
            ).fetchall()
            for top1_id, args_json in rows:
                if not top1_id or top1_id not in result:
                    continue
                try:
                    args = json.loads(args_json) if args_json else {}
                except (json.JSONDecodeError, TypeError):
                    continue
                # The query is typically in args["query"] for memory_search
                if isinstance(args, dict):
                    q = args.get("query")
                    if isinstance(q, str):
                        result[top1_id] = q
        except sqlite3.OperationalError as e:
            if "no such table" not in str(e).lower():
                cacheable = False
                logger.warning("get_last_access_queries_batch failed: %s", e)
    except Exception as e:
        cacheable = False
        logger.warning("get_last_access_queries_batch failed: %s", e)
    finally:
        if owns_conn:
            safe_close_db(conn)

    return result, cacheable


def get_last_access_queries_batch(
    note_ids: list[str],
    db_path: str | None = None,
) -> dict[str, Optional[str]]:
    """Batch version of ``get_last_access_query``.

    P1-10 fix (2026-06-24): replaces the N+1 pattern in
    ``search/scoring.py::_apply_neural_forget_curve`` which called
    ``_galq(note_id)`` once per result row.  Now we do a single
    query against ``memory_audit_log`` that joins on the most recent
    ``memory_search`` per note_id via a window function, returning
    all results in one round trip.

    Args:
        note_ids: List of note ids to look up.  Empty list returns {}.
        db_path: Optional explicit path to the database.

    Returns:
        ``{note_id: query_string_or_None}`` dict.  Note ids that have
        no matching audit entry map to ``None``.
    """
    result, _cacheable = _get_last_access_queries_batch_with_status(
        note_ids, db_path=db_path
    )
    return result


_ORIG_GET_LAST_ACCESS_QUERIES_BATCH = get_last_access_queries_batch


from infra.memory_common import make_lazy_getattr

__getattr__ = make_lazy_getattr({"ADAPTIVE_RETENTION_ENABLED": "adaptive_retention"})
