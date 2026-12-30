"""SQLite-backed background task queue for agentic-memory.

Provides a lightweight, persistent task queue for offloading expensive
operations (entity resolution, fact consolidation, contradiction checks)
to a background worker. All operations are idempotent and crash-safe.

Rate limiting and backpressure are enforced via ``infra.rate_limiter``.

Schema:
    task_queue: pending/processing/completed/failed tasks with payloads

Usage:
    from background.background_queue import init_task_queue, enqueue_task
    init_task_queue(conn)
    enqueue_task(conn, 'entity_resolution', {'memory_id': 'lessons/foo'})
"""

from __future__ import annotations

import logging
import json
from collections.abc import Sequence
from typing import Any

logger = logging.getLogger(__name__)

__all__ = [
    "init_task_queue",
    "enqueue_task",
    "enqueue_tasks_batch",
    "dequeue_task",
    "complete_task",
    "fail_task",
    "pending_count",
    "worker_status",
    "cleanup_old_tasks",
    "RejectPolicy",
]

from enum import Enum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from infra.db import AnyConnection



class RejectPolicy(str, Enum):
    """Backpressure policy when the queue is at capacity."""

    REJECT_NEW = "reject_new"
    REJECT_OLD = "reject_old"
    BLOCK = "block"


# Default queue cap (can be overridden via config at runtime).
# Set to 0 to disable the cap entirely.
DEFAULT_MAX_QUEUE_SIZE: int = 200

# Default backpressure policy when the cap is reached.
# REJECT_OLD evicts the lowest-priority / oldest pending task to make
# room — this is safer than REJECT_NEW when the caller's task is
# idempotent and the queue backs up because the worker is slow, not
# because the task is unwanted. Cron health-monitor tasks will
# naturally re-enqueue on the next tick if evicted.
DEFAULT_REJECT_POLICY: RejectPolicy = RejectPolicy.REJECT_OLD

# Backpressure wait timeout for BLOCK policy (seconds).
BLOCK_TIMEOUT_S: float = 5.0

# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

_TASK_QUEUE_DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS task_queue (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        task_type   TEXT NOT NULL,
        payload     TEXT NOT NULL DEFAULT '{}',
        status      TEXT NOT NULL DEFAULT 'pending',
        priority    INTEGER NOT NULL DEFAULT 0,
        created_at  TEXT NOT NULL DEFAULT (datetime('now')),
        started_at  TEXT,
        completed_at TEXT,
        error       TEXT,
        attempts    INTEGER NOT NULL DEFAULT 0,
        max_attempts INTEGER NOT NULL DEFAULT 3
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_task_queue_status ON task_queue(status)",
    "CREATE INDEX IF NOT EXISTS idx_task_queue_priority ON task_queue(priority DESC, created_at ASC)",
)

_TASK_QUEUE_DDL = ";\n".join(s.strip() for s in _TASK_QUEUE_DDL_STATEMENTS) + ";\n"


def init_task_queue(conn: AnyConnection) -> None:
    """Create the task_queue table if it doesn't exist. Idempotent.

    Uses individual ``execute()`` calls instead of ``executescript()`` so
    calling inside an active transaction (e.g. ``enqueue_transaction``)
    does not trigger SQLite's implicit COMMIT.
    """
    in_outer = bool(getattr(conn, "in_transaction", False))
    for stmt in _TASK_QUEUE_DDL_STATEMENTS:
        conn.execute(stmt)
    if not in_outer:
        conn.commit()


# ---------------------------------------------------------------------------
# Enqueue
# ---------------------------------------------------------------------------


def enqueue_task(
    conn: AnyConnection,
    task_type: str,
    payload: dict[str, Any] | None = None,
    priority: int = 0,
    *,
    max_queue_size: int | None = None,
    reject_policy: str | RejectPolicy | None = None,
) -> int | dict[str, Any]:
    """Insert a pending task into the queue. Returns the task id.

    Duplicate task_type + payload combinations are deduplicated:
    if an identical pending task already exists, its id is returned
    without inserting a new row.

    Backpressure (when enabled):
        If the pending queue is at or above ``max_queue_size`` the
        ``reject_policy`` determines the outcome:

        ``reject_new``
            Return ``{"queued": False, "reason": "queue_full", ...}``
            immediately (default).
        ``reject_old``
            Evict the oldest pending task(s) to make room, then enqueue.
        ``block``
            Wait up to ``BLOCK_TIMEOUT_S`` for space to free up. If
            timeout is exceeded return ``{"queued": False, "reason": "timeout", ...}``.

    Set ``max_queue_size=0`` (or ``None``) to disable the cap.
    """
    payload_json = json.dumps(payload or {}, sort_keys=True, default=str)

    # Resolve backpressure parameters
    _max_qs = max_queue_size if max_queue_size is not None else DEFAULT_MAX_QUEUE_SIZE
    if isinstance(reject_policy, str):
        try:
            _policy = RejectPolicy(reject_policy)
        except ValueError:
            _policy = DEFAULT_REJECT_POLICY
    else:
        _policy = reject_policy or DEFAULT_REJECT_POLICY

    in_outer = bool(getattr(conn, "in_transaction", False))

    # --- backpressure check ---
    if _max_qs > 0:
        pending_row = conn.execute(
            "SELECT COUNT(*) FROM task_queue WHERE status = 'pending'"
        ).fetchone()
        pending = pending_row[0] if pending_row is not None else 0
        if pending >= _max_qs:
            if _policy == RejectPolicy.REJECT_NEW:
                retry_after = 0.0
                try:
                    from infra.rate_limiter import get_retry_after
                    retry_after = get_retry_after(task_type)
                except Exception as e:
                    logger.warning("enqueue_task failed: %s", e)
                return {
                    "queued": False,
                    "reason": "queue_full",
                    "pending": pending,
                    "max_queue_size": _max_qs,
                    "retry_after": retry_after,
                }
            if _policy == RejectPolicy.REJECT_OLD:
                conn.execute(
                    "DELETE FROM task_queue WHERE id = ("
                    "  SELECT id FROM task_queue "
                    "  WHERE status = 'pending' "
                    "  ORDER BY priority ASC, created_at ASC LIMIT 1"
                    ")"
                )
                if not in_outer:
                    conn.commit()
            if _policy == RejectPolicy.BLOCK:
                import time as _time

                deadline = _time.monotonic() + BLOCK_TIMEOUT_S
                sleep_s = 0.05
                while pending >= _max_qs:
                    if _time.monotonic() > deadline:
                        return {
                            "queued": False,
                            "reason": "timeout",
                            "pending": pending,
                            "max_queue_size": _max_qs,
                            "retry_after": 0.0,
                        }
                    _time.sleep(sleep_s)
                    sleep_s = min(sleep_s * 2, BLOCK_TIMEOUT_S)
                    pending_row = conn.execute(
                        "SELECT COUNT(*) FROM task_queue WHERE status = 'pending'"
                    ).fetchone()
                    pending = pending_row[0] if pending_row is not None else 0

    if in_outer:
        conn.execute("SAVEPOINT enqueue_sp")
        sp_open = True
    else:
        conn.execute("BEGIN IMMEDIATE")
        sp_open = False

    try:
        existing = conn.execute(
            "SELECT id FROM task_queue "
            "WHERE task_type = ? AND payload = ? AND status = 'pending' "
            "LIMIT 1",
            (task_type, payload_json),
        ).fetchone()
        if existing:
            if sp_open:
                conn.execute("RELEASE SAVEPOINT enqueue_sp")
            else:
                conn.commit()
            return int(existing[0])
        cur = conn.execute(
            "INSERT INTO task_queue (task_type, payload, priority) VALUES (?, ?, ?)",
            (task_type, payload_json, priority),
        )
        if sp_open:
            conn.execute("RELEASE SAVEPOINT enqueue_sp")
        else:
            conn.commit()
    except Exception as e:
        logger.warning("enqueue_task failed: %s", e)
        if sp_open:
            conn.execute("ROLLBACK TO SAVEPOINT enqueue_sp")
        else:
            conn.rollback()
        raise
    task_id = cur.lastrowid or 0
    logger.debug("enqueued task %d: %s", task_id, task_type)
    return task_id


def _resolve_backpressure(
    max_queue_size: int | None,
    reject_policy: str | RejectPolicy | None,
) -> tuple[int, RejectPolicy]:
    """Normalize max_queue_size and reject_policy arguments."""
    max_qs = max_queue_size if max_queue_size is not None else DEFAULT_MAX_QUEUE_SIZE
    if isinstance(reject_policy, str):
        try:
            policy = RejectPolicy(reject_policy)
        except ValueError:
            policy = DEFAULT_REJECT_POLICY
    else:
        policy = reject_policy or DEFAULT_REJECT_POLICY
    return max_qs, policy


def _queue_full_result(task_type: str, pending: int, max_qs: int, retry_cache: dict[str, float]) -> dict[str, Any]:
    """Build the standardized REJECT_NEW rejection dict with cached retry_after."""
    if task_type not in retry_cache:
        retry_after = 0.0
        try:
            from infra.rate_limiter import get_retry_after
            retry_after = get_retry_after(task_type)
        except Exception as e:
            logger.warning("enqueue_tasks_batch retry_after lookup failed: %s", e)
        retry_cache[task_type] = retry_after
    return {
        "queued": False,
        "reason": "queue_full",
        "pending": pending,
        "max_queue_size": max_qs,
        "retry_after": retry_cache[task_type],
    }


def enqueue_tasks_batch(
    conn: AnyConnection,
    tasks: Sequence[tuple[Any, ...]],
    *,
    max_queue_size: int | None = None,
    reject_policy: str | RejectPolicy | None = None,
) -> list[int | dict[str, Any]]:
    """Insert multiple pending tasks in a single transaction with one depth check and executemany.

    Each entry in ``tasks`` is ``(task_type, payload)`` or ``(task_type, payload, priority)``.
    Preserves exact ``enqueue_task`` semantics:
      - Deduplicates identical ``(task_type, canonical_payload_json)`` against
        existing pending rows AND within the same batch (returning the task id).
      - Applies ``max_queue_size`` and ``reject_policy`` (``reject_new``,
        ``reject_old``, ``block``) using a single queue-depth query.
      - Uses ``SAVEPOINT`` when already inside a transaction so outer
        transactions (such as ``enqueue_transaction``) remain atomic.
    """
    if not tasks:
        return []

    normalized: list[tuple[str, str, int]] = []
    for item in tasks:
        if len(item) == 2:
            task_type, payload = item
            priority = 0
        elif len(item) == 3:
            task_type, payload, priority = item
        else:
            raise ValueError(
                f"Expected task tuple of length 2 or 3, got {len(item)}"
            )
        if not isinstance(task_type, str) or not task_type.strip():
            raise ValueError(
                f"task_type must be a non-empty string, got {task_type!r}"
            )
        payload_json = json.dumps(payload or {}, sort_keys=True, default=str)
        normalized.append((task_type, payload_json, int(priority)))

    max_qs, policy = _resolve_backpressure(max_queue_size, reject_policy)
    in_outer = bool(getattr(conn, "in_transaction", False))
    retry_cache: dict[str, float] = {}

    if max_qs > 0 and policy == RejectPolicy.BLOCK:
        pending_row = conn.execute(
            "SELECT COUNT(*) FROM task_queue WHERE status = 'pending'"
        ).fetchone()
        pending = int(pending_row[0]) if pending_row is not None else 0
        if pending >= max_qs:
            if in_outer:
                # Never sleep while holding an outer BEGIN IMMEDIATE + flock +
                # frozen WAL snapshot; fail fast so the caller can retry outside.
                return [
                    {
                        "queued": False,
                        "reason": "timeout",
                        "pending": pending,
                        "max_queue_size": max_qs,
                        "retry_after": 0.0,
                    }
                    for _ in normalized
                ]
            import time as _time

            deadline = _time.monotonic() + BLOCK_TIMEOUT_S
            sleep_s = 0.05
            while pending >= max_qs:
                remaining = deadline - _time.monotonic()
                if remaining <= 0.0:
                    return [
                        {
                            "queued": False,
                            "reason": "timeout",
                            "pending": pending,
                            "max_queue_size": max_qs,
                            "retry_after": 0.0,
                        }
                        for _ in normalized
                    ]
                _time.sleep(min(sleep_s, remaining))
                sleep_s = min(sleep_s * 2, BLOCK_TIMEOUT_S)
                pending_row = conn.execute(
                    "SELECT COUNT(*) FROM task_queue WHERE status = 'pending'"
                ).fetchone()
                pending = int(pending_row[0]) if pending_row is not None else 0

    if in_outer:
        conn.execute("SAVEPOINT enqueue_batch_sp")
        sp_open = True
    else:
        conn.execute("BEGIN IMMEDIATE")
        sp_open = False

    try:
        pending = 0
        if max_qs > 0:
            pending_row = conn.execute(
                "SELECT COUNT(*) FROM task_queue WHERE status = 'pending'"
            ).fetchone()
            pending = int(pending_row[0]) if pending_row is not None else 0

        # Single batch dedup lookup scoped to task_types present in this batch.
        unique_types = list(dict.fromkeys(t for t, _, _ in normalized))
        existing_map: dict[tuple[str, str], int] = {}
        for i in range(0, len(unique_types), 900):
            type_chunk = unique_types[i : i + 900]
            ph = ",".join("?" for _ in type_chunk)
            for row_id, row_type, row_payload in conn.execute(
                f"SELECT id, task_type, payload FROM task_queue "
                f"WHERE status = 'pending' AND task_type IN ({ph}) "
                f"ORDER BY id ASC",
                type_chunk,
            ).fetchall():
                existing_map.setdefault((row_type, row_payload), int(row_id))

        results: list[int | dict[str, Any]] = [0] * len(normalized)
        to_insert: list[tuple[str, str, int]] = []
        batch_key_to_slot: dict[tuple[str, str], int] = {}
        pending_slot_refs: list[tuple[int, int]] = []

        if max_qs > 0 and policy == RejectPolicy.REJECT_NEW:
            current_pending = pending
            for idx, (ttype, pjson, prio) in enumerate(normalized):
                if current_pending >= max_qs:
                    results[idx] = _queue_full_result(ttype, current_pending, max_qs, retry_cache)
                    continue
                key = (ttype, pjson)
                if key in existing_map:
                    results[idx] = existing_map[key]
                    continue
                if key in batch_key_to_slot:
                    pending_slot_refs.append((idx, batch_key_to_slot[key]))
                    continue
                slot = len(to_insert)
                batch_key_to_slot[key] = slot
                to_insert.append((ttype, pjson, prio))
                pending_slot_refs.append((idx, slot))
                current_pending += 1
        elif max_qs > 0 and policy == RejectPolicy.BLOCK:
            # Enforce capacity inside the transaction so multi-item batches and
            # post-poll races never overflow max_queue_size.
            current_pending = pending
            for idx, (ttype, pjson, prio) in enumerate(normalized):
                if current_pending >= max_qs:
                    results[idx] = {
                        "queued": False,
                        "reason": "timeout",
                        "pending": current_pending,
                        "max_queue_size": max_qs,
                        "retry_after": 0.0,
                    }
                    continue
                key = (ttype, pjson)
                if key in existing_map:
                    results[idx] = existing_map[key]
                    continue
                if key in batch_key_to_slot:
                    pending_slot_refs.append((idx, batch_key_to_slot[key]))
                    continue
                slot = len(to_insert)
                batch_key_to_slot[key] = slot
                to_insert.append((ttype, pjson, prio))
                pending_slot_refs.append((idx, slot))
                current_pending += 1
        elif max_qs > 0 and policy == RejectPolicy.REJECT_OLD:
            # Fast path when existing pending + all unique new batch items fit.
            unique_new_keys: list[tuple[str, str]] = []
            seen_new: set[tuple[str, str]] = set()
            for ttype, pjson, _prio in normalized:
                key = (ttype, pjson)
                if key not in existing_map and key not in seen_new:
                    seen_new.add(key)
                    unique_new_keys.append(key)

            if pending + len(unique_new_keys) <= max_qs:
                for idx, (ttype, pjson, prio) in enumerate(normalized):
                    key = (ttype, pjson)
                    if key in existing_map:
                        results[idx] = existing_map[key]
                        continue
                    if key in batch_key_to_slot:
                        pending_slot_refs.append((idx, batch_key_to_slot[key]))
                        continue
                    slot = len(to_insert)
                    batch_key_to_slot[key] = slot
                    to_insert.append((ttype, pjson, prio))
                    pending_slot_refs.append((idx, slot))
            else:
                # Select surviving top `max_qs` unique tasks over combined
                # existing pending rows + incoming unique batch items ranked by
                # (priority DESC, recency DESC). Prevents both overflow (> max_qs)
                # and priority-inversion cascades when an existing row matches an
                # incoming duplicate key.
                existing_rows = conn.execute(
                    "SELECT id, task_type, payload, priority FROM task_queue "
                    "WHERE status = 'pending' "
                    "ORDER BY priority ASC, created_at ASC, id ASC"
                ).fetchall()
                # Tuple: (priority, src_order, rank, kind, key, existing_id_or_None)
                candidates: dict[tuple[str, str], tuple[int, int, int, str, tuple[str, str], int | None]] = {}
                for rank, (row_id, row_type, row_payload, row_prio) in enumerate(existing_rows):
                    key = (row_type, row_payload)
                    if key not in candidates:
                        candidates[key] = (int(row_prio), 0, rank, "existing", key, int(row_id))
                for rank, (ttype, pjson, prio) in enumerate(normalized):
                    key = (ttype, pjson)
                    if key not in candidates:
                        candidates[key] = (int(prio), 1, rank, "new", key, None)

                ranked = sorted(
                    candidates.values(),
                    key=lambda item: (item[0], item[1], item[2]),
                    reverse=True,
                )
                surviving = ranked[:max_qs]
                evicted = ranked[max_qs:]

                evict_ids = [
                    item[5] for item in evicted if item[3] == "existing" and item[5] is not None
                ]
                if evict_ids:
                    for i in range(0, len(evict_ids), 900):
                        id_chunk = evict_ids[i : i + 900]
                        ph = ",".join("?" for _ in id_chunk)
                        conn.execute(
                            f"DELETE FROM task_queue WHERE id IN ({ph})",
                            id_chunk,
                        )

                surviving_existing: dict[tuple[str, str], int] = {
                    item[4]: item[5]
                    for item in surviving
                    if item[3] == "existing" and item[5] is not None
                }
                surviving_new_keys: set[tuple[str, str]] = {
                    item[4] for item in surviving if item[3] == "new"
                }

                for idx, (ttype, pjson, prio) in enumerate(normalized):
                    key = (ttype, pjson)
                    if key in surviving_existing:
                        results[idx] = surviving_existing[key]
                        continue
                    if key in surviving_new_keys:
                        if key in batch_key_to_slot:
                            pending_slot_refs.append((idx, batch_key_to_slot[key]))
                            continue
                        slot = len(to_insert)
                        batch_key_to_slot[key] = slot
                        to_insert.append((ttype, pjson, prio))
                        pending_slot_refs.append((idx, slot))
                        continue
                    results[idx] = {
                        "queued": False,
                        "reason": "evicted",
                        "pending": max_qs,
                        "max_queue_size": max_qs,
                        "retry_after": 0.0,
                    }
        else:
            for idx, (ttype, pjson, prio) in enumerate(normalized):
                key = (ttype, pjson)
                if key in existing_map:
                    results[idx] = existing_map[key]
                    continue
                if key in batch_key_to_slot:
                    pending_slot_refs.append((idx, batch_key_to_slot[key]))
                    continue
                slot = len(to_insert)
                batch_key_to_slot[key] = slot
                to_insert.append((ttype, pjson, prio))
                pending_slot_refs.append((idx, slot))

        if to_insert:
            max_id_row = conn.execute(
                "SELECT COALESCE(MAX(id), 0) FROM task_queue"
            ).fetchone()
            prev_max_id = int(max_id_row[0]) if max_id_row is not None else 0
            conn.executemany(
                "INSERT INTO task_queue (task_type, payload, priority) VALUES (?, ?, ?)",
                to_insert,
            )
            inserted_rows = conn.execute(
                "SELECT id FROM task_queue WHERE id > ? ORDER BY id ASC",
                (prev_max_id,),
            ).fetchall()
            inserted_ids = [int(r[0]) for r in inserted_rows]
            if len(inserted_ids) != len(to_insert):
                # Fallback lookup by (task_type, payload) if unexpected id gap/mismatch
                id_by_key: dict[tuple[str, str], int] = {}
                for i in range(0, len(unique_types), 900):
                    type_chunk = unique_types[i : i + 900]
                    ph = ",".join("?" for _ in type_chunk)
                    for row_id, row_type, row_payload in conn.execute(
                        f"SELECT id, task_type, payload FROM task_queue "
                        f"WHERE status = 'pending' AND task_type IN ({ph}) "
                        f"ORDER BY id DESC",
                        type_chunk,
                    ).fetchall():
                        id_by_key.setdefault((row_type, row_payload), int(row_id))
                inserted_ids = [id_by_key[(t, p)] for t, p, _ in to_insert]
            for res_idx, slot in pending_slot_refs:
                results[res_idx] = inserted_ids[slot]

        if sp_open:
            conn.execute("RELEASE SAVEPOINT enqueue_batch_sp")
        else:
            conn.commit()
    except Exception as e:
        logger.warning("enqueue_tasks_batch failed: %s", e)
        if sp_open:
            try:
                conn.execute("ROLLBACK TO SAVEPOINT enqueue_batch_sp")
                conn.execute("RELEASE SAVEPOINT enqueue_batch_sp")
            except Exception:
                pass
        else:
            try:
                if getattr(conn, "in_transaction", True):
                    conn.rollback()
            except Exception:
                pass
        raise

    logger.debug("batch-enqueued %d task(s) (%d new)", len(normalized), len(to_insert))
    return results


# ---------------------------------------------------------------------------
# Dequeue
# ---------------------------------------------------------------------------


def dequeue_task(conn: AnyConnection,
    task_type: str | None = None,
) -> dict | None:
    """Atomically fetch and lock the next pending task.

    Uses BEGIN IMMEDIATE to acquire a write lock before SELECT + UPDATE,
    preventing double-processing in multi-worker setups. Returns None if
    no pending tasks exist.

    If task_type is specified, only tasks of that type are returned.

    Nested-transaction safety (2026-06-19): when the caller already has
    a transaction open (e.g. inside a multi-step process_one_task that
    started its own BEGIN), calling BEGIN IMMEDIATE raises
    "cannot start a transaction within a transaction". We detect this
    via ``conn.in_transaction`` and fall back to a SAVEPOINT so the
    dequeue can still run atomically without corrupting the outer
    transaction. The savepoint is released on success and rolled back
    on failure (the outer transaction is left untouched).
    """
    where = "WHERE status = 'pending'"
    params: list[Any] = []
    if task_type:
        where += " AND task_type = ?"
        params.append(task_type)
    # Choose transaction primitive based on outer state.
    #   - No outer txn: BEGIN IMMEDIATE (full reserved lock, serializes workers)
    #   - Outer txn: SAVEPOINT (nested, no lock upgrade)
    in_outer = bool(getattr(conn, "in_transaction", False))
    if in_outer:
        conn.execute("SAVEPOINT dequeue_sp")
        sp_open = True
    else:
        try:
            conn.execute("PRAGMA busy_timeout = 30000")
        except Exception:
            pass
        conn.execute("BEGIN IMMEDIATE")
        sp_open = False
    try:
        row = conn.execute(
            f"SELECT id, task_type, payload, priority, attempts, max_attempts "
            f"FROM task_queue {where} "
            f"ORDER BY priority DESC, created_at ASC LIMIT 1",
            params,
        ).fetchone()
        if not row:
            if sp_open:
                conn.execute("RELEASE SAVEPOINT dequeue_sp")
            else:
                conn.commit()
            return None
        task_id, ttype, payload_json, priority, attempts, max_attempts = row
        conn.execute(
            "UPDATE task_queue SET status = 'processing', started_at = datetime('now'), "
            "attempts = attempts + 1 WHERE id = ?",
            (task_id,),
        )
        if sp_open:
            conn.execute("RELEASE SAVEPOINT dequeue_sp")
        else:
            conn.commit()
    except Exception as e:
        logger.warning("dequeue_task failed: %s", e)
        if sp_open:
            try:
                conn.execute("ROLLBACK TO SAVEPOINT dequeue_sp")
                conn.execute("RELEASE SAVEPOINT dequeue_sp")
            except Exception as e:
                logger.warning("dequeue_task failed: %s", e)
        else:
            conn.rollback()
        raise
    return {
        "id": task_id,
        "task_type": ttype,
        "payload": json.loads(payload_json),
        "priority": priority,
        "attempts": attempts + 1,
        "max_attempts": max_attempts,
    }


# ---------------------------------------------------------------------------
# Complete / Fail
# ---------------------------------------------------------------------------


def complete_task(conn: AnyConnection, task_id: int) -> None:
    """Mark a task as successfully completed."""
    conn.execute(
        "UPDATE task_queue SET status = 'completed', completed_at = datetime('now') "
        "WHERE id = ?",
        (task_id,),
    )
    conn.commit()
    logger.debug("completed task %d", task_id)


def fail_task(conn: AnyConnection, task_id: int, error: str, *, exhaust: bool = False) -> None:
    """Mark a task as failed. Re-enables it if attempts < max_attempts.

    ``exhaust=True`` (watchdog timeouts) permanently fails the task
    instead of re-enabling it: a task that hung the watchdog will hang
    again on retry, burning a full timeout of CPU per attempt.
    """
    row = conn.execute(
        "SELECT attempts, max_attempts FROM task_queue WHERE id = ?",
        (task_id,),
    ).fetchone()
    if row and row[0] < row[1] and not exhaust:
        # Retryable: set back to pending
        conn.execute(
            "UPDATE task_queue SET status = 'pending', error = ? WHERE id = ?",
            (error, task_id),
        )
        logger.warning(
            "task %d failed (retryable, attempt %d/%d): %s",
            task_id,
            row[0],
            row[1],
            error,
        )
    else:
        # Exhausted (or exhaust=True): mark as permanently failed with completion timestamp
        conn.execute(
            "UPDATE task_queue SET status = 'failed', error = ?, "
            "completed_at = COALESCE(completed_at, datetime('now')) WHERE id = ?",
            (error, task_id),
        )
        attempts_limit = row[1] if row else 0
        reason = (
            f"exhausting all {attempts_limit} retry attempts"
            if (row and not exhaust)
            else "watchdog exhaust (non-retryable)"
        )
        logger.warning(
            "task %d permanently failed after %s: %s",
            task_id,
            reason,
            error,
        )
    conn.commit()


# ---------------------------------------------------------------------------
# Query
# ---------------------------------------------------------------------------


def pending_count(conn: AnyConnection, task_type: str | None = None) -> int:
    """Return the number of pending tasks, optionally filtered by type."""
    if task_type:
        row = conn.execute(
            "SELECT COUNT(*) FROM task_queue WHERE status = 'pending' AND task_type = ?",
            (task_type,),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT COUNT(*) FROM task_queue WHERE status = 'pending'",
        ).fetchone()
    return row[0] if row else 0


def worker_status(conn: AnyConnection) -> dict:
    """Return aggregate task counts by status and type."""
    rows = conn.execute(
        "SELECT status, task_type, COUNT(*) FROM task_queue GROUP BY status, task_type"
    ).fetchall()
    result: dict[str, Any] = {
        "total": 0,
        "by_status": {},
        "by_type": {},
    }
    for status, ttype, cnt in rows:
        result["total"] += cnt
        result["by_status"].setdefault(status, 0)
        result["by_status"][status] += cnt
        result["by_type"].setdefault(ttype, {})
        result["by_type"][ttype][status] = cnt
    return result


def cleanup_old_tasks(conn: AnyConnection, max_age_days: int = 7) -> int:
    """Delete completed/failed tasks older than max_age_days. Returns count deleted."""
    cur = conn.execute(
        "DELETE FROM task_queue "
        "WHERE status IN ('completed', 'failed') "
        "AND COALESCE(completed_at, started_at, created_at) < datetime('now', ?)",
        (f"-{max_age_days} days",),
    )
    deleted = cur.rowcount or 0
    if deleted:
        conn.commit()
        logger.debug("cleaned up %d old tasks", deleted)
    return deleted


def reset_stuck_processing_tasks(conn: AnyConnection, max_age_minutes: int = 10) -> int:
    """Reset tasks stuck in 'processing' status back to 'pending'.

    Workers can crash or be killed while processing a task, leaving it
    stuck in 'processing' forever. Since dequeue only picks up 'pending'
    tasks, a single stuck task blocks all subsequent tasks in the queue.

    Args:
        conn: Database connection.
        max_age_minutes: Tasks processing longer than this are reset.

    Returns:
        Number of tasks reset.
    """
    cur = conn.execute(
        "UPDATE task_queue "
        "SET status = 'pending', started_at = NULL, error = ? "
        "WHERE status = 'processing' "
        "AND started_at IS NOT NULL "
        "AND started_at < datetime('now', ?)",
        (
            f"reset after {max_age_minutes}m stuck (worker likely crashed)",
            f"-{max_age_minutes} minutes",
        ),
    )
    reset_count = cur.rowcount or 0
    if reset_count:
        conn.commit()
        logger.warning(
            "reset %d stuck processing tasks (older than %dm)",
            reset_count,
            max_age_minutes,
        )
    return reset_count
