"""Phase 14 Telemetry functions with bounded async write buffering (F-010 / P-005).

Read searches enqueue telemetry (``last_accessed`` bumps, CTR impressions,
search interactions, adaptive-retention access logs, and sampled
``search_phase_stats``) into a bounded in-memory ring buffer so read paths
execute **zero** synchronous SQLite write commits.  A background daemon thread
drains the ring in batched transactions (one transaction per ``(db_path,
tenant_id)``); callers and shutdown hooks can invoke
:func:`flush_telemetry_buffer` explicitly.
"""

from __future__ import annotations

import atexit
import collections
import json
import logging
import os
import random
import sqlite3
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from infra.error_counter import increment as _phase_inc

if TYPE_CHECKING:
    from infra.db import AnyConnection

logger = logging.getLogger(__name__)

# Backward-compatible phase latency tracking (pre-error_counter API).
_phase_latencies: dict[str, float] = {}
_phase_latencies_lock = threading.Lock()

# Bounded async telemetry buffer settings.
_MAX_BUFFER_SIZE = max(64, int(os.environ.get("MEMORY_TELEMETRY_BUFFER_MAX", "4096")))
_FLUSH_INTERVAL_SEC = max(0.5, float(os.environ.get("MEMORY_TELEMETRY_FLUSH_INTERVAL", "5.0")))
_PHASE_STATS_SAMPLE_RATE = min(
    1.0, max(0.0, float(os.environ.get("MEMORY_PHASE_STATS_SAMPLE_RATE", "1.0")))
)

_buffer_lock = threading.Lock()
_flush_exec_lock = threading.Lock()
_telemetry_ring: collections.deque[tuple[str, str, int | None, str, tuple[Any, ...]]] = (
    collections.deque(maxlen=_MAX_BUFFER_SIZE)
)
_flusher_started = False
_flusher_thread: threading.Thread | None = None
_flusher_stop = threading.Event()


_PATH_INODE_CACHE_MAX = 128
_PATH_INODE_CACHE_TTL_S = max(
    0.0, float(os.environ.get("MEMORY_TELEMETRY_PATH_CACHE_TTL", "5.0"))
)
_path_inode_lock = threading.Lock()
_path_inode_cache: collections.OrderedDict[str, tuple[float, str, int | None]] = (
    collections.OrderedDict()
)


def clear_path_inode_cache() -> None:
    """Clear the bounded TTL memo used by :func:`_resolve_path_and_inode`."""
    with _path_inode_lock:
        _path_inode_cache.clear()


def _resolve_path_and_inode(db_path: str | Path) -> tuple[str, int | None]:
    """Resolve filesystem path and capture st_ino to detect DB replacement.

    Uses a bounded TTL memo keyed by raw path string to eliminate ~45-50
    ``Path.resolve()`` + ``os.stat()`` calls per search. ``flush_telemetry_buffer``
    always re-stats the file fresh at flush time before writing.
    """
    raw_key = str(db_path)
    ttl = _PATH_INODE_CACHE_TTL_S
    if ttl > 0.0:
        now = time.monotonic()
        with _path_inode_lock:
            entry = _path_inode_cache.get(raw_key)
            if entry is not None:
                if (now - entry[0]) <= ttl:
                    _path_inode_cache.move_to_end(raw_key)
                    return entry[1], entry[2]
                _path_inode_cache.pop(raw_key, None)
    try:
        resolved = str(Path(db_path).resolve())
    except OSError:
        resolved = raw_key
    try:
        inode: int | None = os.stat(resolved).st_ino
    except OSError:
        inode = None
    if ttl > 0.0:
        with _path_inode_lock:
            _path_inode_cache[raw_key] = (time.monotonic(), resolved, inode)
            _path_inode_cache.move_to_end(raw_key)
            while len(_path_inode_cache) > _PATH_INODE_CACHE_MAX:
                _path_inode_cache.popitem(last=False)
    return resolved, inode


def _record_phase_latency(name: str, start_time: float) -> None:
    """Record elapsed wall-clock latency for *name* into _phase_latencies."""
    elapsed_ms = (time.time() - start_time) * 1000.0
    with _phase_latencies_lock:
        _phase_latencies[name] = elapsed_ms


def _infer_db_path(db: AnyConnection | None, db_path: str | Path | None = None) -> str | None:
    """Resolve the filesystem DB path from an explicit arg or SQLite connection."""
    if db_path is not None:
        s = str(db_path)
        return s if s and s != ":memory:" else None
    if db is None:
        return None
    try:
        # Check common attributes on pooled/proxy connections first.
        for attr in ("db_path", "_db_path"):
            val = getattr(db, attr, None)
            if val:
                s = str(val)
                return s if s != ":memory:" else None
        row = db.execute("PRAGMA database_list").fetchone()
        if row and len(row) >= 3 and row[2]:
            return str(row[2])
    except Exception:
        return None
    return None


def _infer_tenant_id(db: AnyConnection | None, tenant_id: str | None = None) -> str:
    if tenant_id:
        return tenant_id
    if db is None:
        return "default"
    try:
        row = db.execute("SELECT tenant_id()").fetchone()
        if row and row[0]:
            return str(row[0])
    except Exception as exc:
        logger.debug("telemetry _infer_tenant_id failed: %s", exc)
    return "default"


def _ensure_flusher_started() -> None:
    global _flusher_started, _flusher_thread
    if _flusher_started:
        return
    with _buffer_lock:
        if _flusher_started:
            return
        _flusher_started = True
        _flusher_stop.clear()

        def _loop() -> None:
            while not _flusher_stop.wait(_FLUSH_INTERVAL_SEC):
                try:
                    flush_telemetry_buffer()
                except Exception as exc:
                    logger.debug("telemetry background flush failed: %s", exc)

        _flusher_thread = threading.Thread(
            target=_loop, name="telemetry-flusher", daemon=True
        )
        _flusher_thread.start()


def _enqueue(
    kind: str,
    db_path: str,
    tenant_id: str,
    payload: tuple[Any, ...],
    *,
    _resolved: tuple[str, int | None] | None = None,
) -> None:
    """Push one telemetry record into the bounded ring (drops oldest on overflow)."""
    if not db_path:
        return
    resolved_path, inode = (
        _resolved if _resolved is not None else _resolve_path_and_inode(db_path)
    )
    _ensure_flusher_started()
    with _buffer_lock:
        _telemetry_ring.append((kind, resolved_path, inode, tenant_id or "default", payload))


def _re_enqueue_front(items: list[tuple[str, str, int | None, str, tuple[Any, ...]]]) -> None:
    """Re-queue transient SQLITE_BUSY events up to ring maxlen without overflowing."""
    if not items:
        return
    with _buffer_lock:
        available = _MAX_BUFFER_SIZE - len(_telemetry_ring)
        if available <= 0:
            return
        to_restore = items[-available:]
        _telemetry_ring.extendleft(reversed(to_restore))


def get_buffered_count() -> int:
    """Return the number of currently buffered telemetry events."""
    with _buffer_lock:
        return len(_telemetry_ring)


def enqueue_last_accessed(
    db_path: str | Path | None,
    ids: list[str],
    now_iso: str,
    tenant_id: str = "default",
) -> None:
    """Buffer a ``last_accessed`` bump batch for async flushing."""
    if not db_path or not ids:
        return
    s = str(db_path)
    if s == ":memory:":
        return
    _enqueue("last_accessed", s, tenant_id or "default", (tuple(ids), now_iso))


def flush_telemetry_buffer(db_path: str | Path | None = None) -> int:
    """Drain buffered telemetry events in one transaction per ``(db_path, inode, tenant_id)``.

    Args:
        db_path: Optional filter to flush only events targeting this DB path.
            When ``None``, flushes all buffered DB paths.

    Returns:
        Number of telemetry events drained and persisted.
    """
    target_filter = str(Path(db_path).resolve()) if db_path else None
    batch: list[tuple[str, str, int | None, str, tuple[Any, ...]]] = []
    kept: list[tuple[str, str, int | None, str, tuple[Any, ...]]] = []
    with _buffer_lock:
        if not _telemetry_ring:
            return 0
        while _telemetry_ring:
            item = _telemetry_ring.popleft()
            if target_filter is None:
                batch.append(item)
            else:
                if item[1] == target_filter or item[1] == str(db_path):
                    batch.append(item)
                else:
                    kept.append(item)
        if kept:
            _telemetry_ring.extendleft(reversed(kept))

    if not batch:
        return 0

    # Group by (resolved_path, inode, tenant_id) to preserve strict tenant isolation
    # and prevent stale hits from flushing into a recreated DB at the same path.
    grouped: dict[
        tuple[str, int | None, str],
        list[tuple[str, str, int | None, str, tuple[Any, ...]]],
    ] = {}
    for entry in batch:
        _, path_str, inode, tenant_id, _ = entry
        grouped.setdefault((path_str, inode, tenant_id), []).append(entry)

    flushed = 0
    retry_items: list[tuple[str, str, int | None, str, tuple[Any, ...]]] = []
    # Serialize flushes and use a dedicated short-lived connection per DB path
    # so the background daemon thread never shares a sqlite3.Connection with
    # connection_pool.clear() or another thread.
    with _flush_exec_lock:
        for (path_str, expected_inode, tenant_id), raw_entries in grouped.items():
            if not Path(path_str).exists():
                continue
            try:
                current_inode: int | None = os.stat(path_str).st_ino
            except OSError:
                continue
            if expected_inode is not None and current_inode != expected_inode:
                logger.debug(
                    "flush_telemetry_buffer skipped %s (inode changed %s -> %s)",
                    path_str,
                    expected_inode,
                    current_inode,
                )
                continue
            events = [(entry[0], entry[4]) for entry in raw_entries]
            conn: sqlite3.Connection | None = None
            try:
                conn = sqlite3.connect(path_str, timeout=5.0)
                conn.execute("PRAGMA busy_timeout = 5000")
                conn.create_function("tenant_id", 0, lambda _t=tenant_id: _t)
                _flush_group(conn, tenant_id, events)
                conn.commit()
                flushed += len(events)
            except Exception as exc:
                if conn is not None:
                    try:
                        conn.rollback()
                    except Exception as rb_exc:
                        logger.debug("flush_telemetry_buffer rollback failed: %s", rb_exc)
                if isinstance(exc, sqlite3.OperationalError) and (
                    "locked" in str(exc).lower() or "busy" in str(exc).lower()
                ):
                    logger.debug("flush_telemetry_buffer busy/locked; re-enqueueing %d events: %s", len(raw_entries), exc)
                    retry_items.extend(raw_entries)
                else:
                    logger.warning("flush_telemetry_buffer failed for %s: %s", path_str, exc)
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception as close_exc:
                        logger.debug("flush_telemetry_buffer close failed: %s", close_exc)
    if retry_items:
        _re_enqueue_front(retry_items)
    return flushed


def _flush_group(
    db: AnyConnection,
    tenant_id: str,
    events: list[tuple[str, tuple[Any, ...]]],
) -> None:
    """Apply all grouped telemetry events inside the caller's single transaction.

    Raises on failure so the caller rolls back atomically instead of committing
    partial batches.
    """
    last_accessed_by_id: dict[str, str] = {}
    ctr_rows: list[tuple[Any, ...]] = []
    interaction_rows: list[tuple[Any, ...]] = []
    access_events: list[tuple[str, str]] = []
    phase_rows: list[tuple[Any, ...]] = []

    for kind, payload in events:
        if kind == "last_accessed":
            ids_tuple, now_iso = payload
            for note_id in ids_tuple:
                prev = last_accessed_by_id.get(note_id, "")
                if now_iso > prev:
                    last_accessed_by_id[note_id] = now_iso
        elif kind == "ctr_feedback":
            ctr_rows.append(payload)
        elif kind == "search_interaction":
            interaction_rows.append(payload)
        elif kind == "access_log":
            access_events.append((str(payload[0]), str(payload[1])))
        elif kind == "phase_stats":
            phase_rows.append(payload)

    if last_accessed_by_id:
        try:
            from save.pipeline import bump_memory_access_batch

            ids_by_iso: dict[str, list[str]] = {}
            for note_id, iso_ts in last_accessed_by_id.items():
                ids_by_iso.setdefault(iso_ts, []).append(note_id)
            for iso_ts, ids in ids_by_iso.items():
                bump_memory_access_batch(
                    db, sorted(ids), last_accessed=iso_ts, tenant_scoped=True
                )
        except Exception as e:
            _phase_inc("search.record_last_accessed", e)
            logger.debug("flush last_accessed failed: %s", e)
            raise

    if ctr_rows:
        try:
            db.executemany(
                "INSERT INTO memory_ctr_feedback "
                "(query_id, id, returned_at, source, ranking_params) "
                "VALUES (?, ?, ?, 'search', ?) "
                "ON CONFLICT(query_id, id) DO UPDATE SET "
                "returned_at=excluded.returned_at, "
                "ranking_params=excluded.ranking_params",
                ctr_rows,
            )
        except Exception as e:
            _phase_inc("search.telemetry.ctr_feedback", e)
            logger.debug("flush ctr_feedback failed: %s", e)
            raise

    if interaction_rows:
        try:
            db.executemany(
                "INSERT INTO memory_search_interaction "
                "(query_id, memory_id, action, tenant_id, rank, query_type) "
                "VALUES (?, ?, 'impression', ?, ?, ?) "
                "ON CONFLICT(query_id, memory_id, action) "
                "DO UPDATE SET ts=excluded.ts, rank=excluded.rank, "
                "query_type=coalesce(excluded.query_type, memory_search_interaction.query_type)",
                interaction_rows,
            )
        except Exception as e:
            _phase_inc("search.telemetry.search_interaction", e)
            logger.debug("flush search_interaction failed: %s", e)
            raise

    if access_events:
        try:
            from adaptive_retention import record_access

            for note_id, source in access_events:
                if note_id:
                    record_access(db, note_id, source)
        except Exception as e:
            _phase_inc("search.telemetry.adaptive_retention", e)
            logger.debug("flush adaptive_retention failed: %s", e)
            raise

    if phase_rows:
        try:
            db.executemany(
                "INSERT INTO search_phase_stats (query_id, phase_name, latency_ms, created_at) "
                "VALUES (?, ?, ?, ?)",
                phase_rows,
            )
        except Exception as e:
            logger.debug("flush search_phase_stats failed: %s", e)
            raise


def _shutdown_telemetry_flusher() -> None:
    _flusher_stop.set()
    t = _flusher_thread
    if t is not None and t.is_alive() and t is not threading.current_thread():
        t.join(timeout=1.0)
    flush_telemetry_buffer()


atexit.register(_shutdown_telemetry_flusher)


def _record_search_telemetry(
    *,
    db: AnyConnection | None,
    query_id: str,
    result_items: list,
    ctr_weights: Optional[dict],
    query_type: Optional[str] = None,
    db_path: str | Path | None = None,
    tenant_id: Optional[str] = None,
) -> None:
    """Enqueue CTR feedback, search interaction, and access telemetry asynchronously.

    Performs **zero** synchronous SQLite writes on the read-search connection.
    Call :func:`flush_telemetry_buffer` to drain immediately (e.g. in tests).
    """
    if not result_items:
        return
    resolved_path = _infer_db_path(db, db_path)
    if not resolved_path:
        return
    _resolved_pair = _resolve_path_and_inode(resolved_path)
    effective_tenant = _infer_tenant_id(db, tenant_id)
    now_ts = time.time()
    ranking = json.dumps({"weights": ctr_weights}) if ctr_weights else "{}"
    qtype = query_type or "general"

    for i, item in enumerate(result_items):
        if not isinstance(item, dict):
            continue
        rid = item.get("id")
        if not rid:
            continue
        _enqueue(
            "ctr_feedback",
            resolved_path,
            effective_tenant,
            (query_id, rid, now_ts, ranking),
            _resolved=_resolved_pair,
        )
        _enqueue(
            "search_interaction",
            resolved_path,
            effective_tenant,
            (query_id, rid, effective_tenant, i + 1, qtype),
            _resolved=_resolved_pair,
        )
        _enqueue(
            "access_log",
            resolved_path,
            effective_tenant,
            (rid, "search"),
            _resolved=_resolved_pair,
        )


def _record_search_phase_latencies(
    *,
    db: AnyConnection | None,
    query_id: str,
    phase_latencies: dict[str, float],
    db_path: str | Path | None = None,
    tenant_id: Optional[str] = None,
) -> None:
    """Enqueue sampled per-phase latency stats asynchronously.

    Performs **zero** synchronous SQLite writes on the read-search connection.
    """
    if not phase_latencies:
        return
    if _PHASE_STATS_SAMPLE_RATE <= 0.0:
        return
    if _PHASE_STATS_SAMPLE_RATE < 1.0 and random.random() >= _PHASE_STATS_SAMPLE_RATE:
        return
    resolved_path = _infer_db_path(db, db_path)
    if not resolved_path:
        return
    _resolved_pair = _resolve_path_and_inode(resolved_path)
    effective_tenant = _infer_tenant_id(db, tenant_id)
    now_ts = time.time()
    for name, latency_ms in phase_latencies.items():
        _enqueue(
            "phase_stats",
            resolved_path,
            effective_tenant,
            (query_id, name, latency_ms, now_ts),
            _resolved=_resolved_pair,
        )
