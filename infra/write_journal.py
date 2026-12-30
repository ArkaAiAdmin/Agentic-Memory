"""CQRS write-ahead journal for lock-free multi-agent writes.

The journal is a separate SQLite database (``journal.db``) that agents
append writes to without locking.  A reconciliation daemon (see
``background/background_worker.py``) polls the journal and applies
entries to the main DB via the existing saga.

Schema
------
``write_journal`` table::

    id              INTEGER PRIMARY KEY AUTOINCREMENT
    note_id         TEXT NOT NULL
    agent_id        TEXT NOT NULL
    category        TEXT NOT NULL
    title_slug      TEXT NOT NULL
    content         TEXT NOT NULL
    tags            TEXT                 -- JSON list
    pinned          INTEGER DEFAULT 0
    is_global       INTEGER DEFAULT 0
    importance      INTEGER DEFAULT 3
    tenant_id       TEXT DEFAULT 'default'
    epistemic_source TEXT DEFAULT 'agent'
    belief_status   TEXT DEFAULT 'active'
    asserting_agent_id TEXT DEFAULT ''
    fact_type       TEXT DEFAULT 'observation'
    defer_expensive INTEGER DEFAULT 1
    context         TEXT DEFAULT 'generic'
    status          TEXT NOT NULL DEFAULT 'pending'
                    -- pending | processing | applied | failed
    error           TEXT
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
    processed_at    TEXT

Indexes: ``idx_journal_status``, ``idx_journal_agent``.

Thread safety
-------------
Each thread gets its own connection via ``threading.local()``.
SQLite WAL mode handles concurrent INSERTs with minimal serialisation.
"""

from __future__ import annotations

import logging

import hashlib
import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Optional

from save.pipeline import SaveRequest

logger = logging.getLogger(__name__)

# Maximum journal DB size (bytes). When the on-disk journal DB (including
# its WAL/SHM sidecars) exceeds this, the enqueue/init guards prune applied
# entries or refuse new enqueues to prevent unbounded growth
# (OWASP LLM10-001). Configurable module constant.
# L2: Note: journal size checks in enqueue/init are a best-effort TOCTOU optimization.
JOURNAL_MAX_SIZE_BYTES = 50 * 1024 * 1024  # 50 MB

# W5: threshold (seconds) after which an entry stuck in 'processing' is
# re-dispatched.  Bumped from the original 60s to 120s so a legitimate but
# slow materialization (large embedding batch, KG extraction, etc.) is not
# mistaken for a crashed daemon and re-enqueued mid-flight.  Re-dispatch is
# gated on ``started_at`` (set when the entry is claimed), not just
# ``processed_at``.
STUCK_PROCESSING_MAX_AGE_SECONDS = int(os.environ.get("MEMORY_JOURNAL_STUCK_AGE", "120"))

# W3: maximum number of transient-failure retries before an entry is
# dead-lettered to ``journal_failed``.
JOURNAL_MAX_RETRIES = int(os.environ.get("MEMORY_JOURNAL_MAX_RETRIES", "3"))

# Overflow guard: maximum pending entries in the journal before new
# enqueues are refused.  When the background worker is dead or
# backlogged, pending rows accumulate silently — this caps the backlog
# and surfaces the condition with a clear error so callers can retry
# or fall back to synchronous saves.  Configurable via env var.
JOURNAL_PENDING_THRESHOLD = int(os.environ.get("MEMORY_WRITE_JOURNAL_MAX_PENDING", "1000"))

# Thread-local connections to the journal DB — zero lock contention.
_local = threading.local()


# Maximum time we wait for SUCCESSIVE busy_timeout errors before dropping
# a thread-local connection. The bug we hit before this fix: when an
# exception left a thread-local connection's transaction open (e.g. the
# reconciler thread's ``UPDATE`` threw and never committed), every
# subsequent ``BEGIN IMMEDIATE`` on the same conn failed with
# "cannot start a transaction within a transaction". All ``save_memory_journal``
# calls on OTHER threads then blocked on the held RESERVED lock for 30 s
# before failing with SQLITE_BUSY. ``_get_journal_conn`` now detects and
# recovers stale transactions before returning the cached connection.
_STALE_CONN_MAX_FAILURES = 3


def _is_stale_transaction(conn: sqlite3.Connection) -> bool:
    """True if the connection has an active transaction that needs clearing.

    Uses sqlite3.Connection.in_transaction (the documented public API) —
    more reliable than probing via ``BEGIN IMMEDIATE`` which either
    raises "cannot start a transaction within a transaction" (silent)
    or commits unwanted state.
    """
    try:
        return bool(getattr(conn, "in_transaction", False))
    except Exception:
        return False


def _clear_stale_transaction(conn: sqlite3.Connection) -> None:
    """Rollback any half-open transaction on ``conn`` so it can be reused.

    Best-effort: any exception is swallowed because the purpose of this
    helper is to DISARM a broken state, not to assert correctness.
    """
    try:
        conn.rollback()
    except Exception:
        pass


def _get_journal_conn(journal_path: Path, timeout: float = 10.0) -> sqlite3.Connection:
    """Get or create a thread-local connection to the journal DB.

    Connection reuse guard (2026-07-08): if a previously-cached
    connection has a half-open transaction (e.g. from a prior
    exception between ``BEGIN IMMEDIATE`` and ``conn.commit()``),
    we rollback before returning — otherwise subsequent calls on
    the same thread see "cannot start a transaction within a
    transaction" and the held RESERVED lock blocks every other
    thread's writes for ``busy_timeout`` seconds.
    """
    key = str(journal_path)
    if not hasattr(_local, "conns"):
        _local.conns = {}
    conn: sqlite3.Connection | None = _local.conns.get(key)
    # Detect closed connections: if the cached conn was closed externally
    # (e.g. by mark_applied's finally block), rebuild it.
    if conn is not None:
        try:
            conn.execute("SELECT 1")
        except Exception:
            conn = None
            _local.conns.pop(key, None)
    if conn is not None and _is_stale_transaction(conn):
        # 2026-07-08: stale transaction detected. Roll back before returning
        # so subsequent BEGIN IMMEDIATE on the same cached conn doesn't
        # raise "transaction within a transaction" and silently leave a
        # RESERVED lock held for busy_timeout seconds.
        _clear_stale_transaction(conn)
    if conn is None or _is_stale_transaction(conn):
        # Either no cached conn, or still in transaction after rollback
        # (rollback itself failed) → rebuild the conn entirely.
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            _local.conns.pop(key, None)
        is_fresh_db = not journal_path.exists() or journal_path.stat().st_size == 0
        new_conn: sqlite3.Connection = sqlite3.connect(
            str(journal_path), timeout=timeout, check_same_thread=False
        )
        if is_fresh_db:
            try:
                new_conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
            except sqlite3.OperationalError:
                pass
        new_conn.execute("PRAGMA journal_mode=WAL")
        new_conn.execute("PRAGMA busy_timeout=30000")
        sync_mode = os.environ.get("MEMORY_JOURNAL_SYNCHRONOUS", "NORMAL").upper()
        if sync_mode not in ("OFF", "NORMAL", "FULL", "EXTRA"):
            sync_mode = "NORMAL"
        new_conn.execute(f"PRAGMA synchronous={sync_mode}")
        new_conn.row_factory = sqlite3.Row
        _local.conns[key] = new_conn
        conn = new_conn
        # H6: register new journal connections with the connection pool
        # so they participate in pool-lifecycle cleanup (clear/close_all).
        try:
            from infra.db import connection_pool
            connection_pool._track_journal_conn(conn)
        except Exception:
            pass
    # idempotent schema bootstrap — safe on every return path so that
    # threads/processes reusing a pooled conn always see the schema.
    try:
        init_journal_db(journal_path)
    except Exception:
        pass
    return conn


def _clear_local_conns() -> None:
    """Test helper: close and discard all thread-local connections."""
    if hasattr(_local, "conns"):
        for conn in _local.conns.values():
            try:
                conn.close()
            except Exception as e:
                logger.warning("_clear_local_conns failed: %s", e)
        _local.conns = {}


def _pending_count(journal_path: Path) -> int:
    """Count pending entries in the journal DB."""
    try:
        conn = _get_journal_conn(journal_path)
        row = conn.execute(
            "SELECT COUNT(*) FROM write_journal WHERE status = 'pending'"
        ).fetchone()
        return row[0] if row else 0
    except Exception:
        return 0


# Process-level memoization of journal schema initialization (2026-08-21).
# init_journal_db used to run CREATE TABLE/INDEX IF NOT EXISTS + full column
# verification + an empty COMMIT on EVERY enqueue (~1,500 internal calls,
# 22k posix.stats, ~40ms per save). Schema is immutable once created for a
# given path within this process, so we verify once and skip afterwards.
# A cheap os.stat re-validates the file still exists (tests recreate temp
# DBs; a vanished journal re-initializes from scratch).
_INITIALIZED_JOURNAL_PATHS: set[str] = set()
# RLock, not Lock: _get_journal_conn -> init_journal_db is a re-entrant
# call chain on the same thread; a plain Lock self-deadlocks there.
_INIT_JOURNAL_LOCK = threading.RLock()


def init_journal_db(journal_path: Path) -> None:
    """Create the write_journal table if not exists. Idempotent."""
    key = str(journal_path)
    if key in _INITIALIZED_JOURNAL_PATHS:
        try:
            os.stat(key)
            return
        except OSError:
            with _INIT_JOURNAL_LOCK:
                _INITIALIZED_JOURNAL_PATHS.discard(key)
    with _INIT_JOURNAL_LOCK:
        if key in _INITIALIZED_JOURNAL_PATHS:
            return
        _init_journal_db_uncached(journal_path)
        _INITIALIZED_JOURNAL_PATHS.add(key)


def _ensure_journal_schema_on_conn(conn: Any) -> None:
    """Create ONLY write_journal + journal_failed tables on *conn* (P-018).

    Used both by ``_init_journal_db_uncached`` and by ``infra/db.py`` when
    short-circuiting ``run_schema_setup()`` on ``journal.db`` so the journal
    never bloats from 1–2 tables to the full 93-table main schema.
    """
    conn.execute(
        """CREATE TABLE IF NOT EXISTS write_journal (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            note_id         TEXT NOT NULL,
            agent_id        TEXT NOT NULL,
            category        TEXT NOT NULL,
            title_slug      TEXT NOT NULL,
            content         TEXT NOT NULL,
            tags            TEXT,
            pinned          INTEGER DEFAULT 0,
            is_global       INTEGER DEFAULT 0,
            importance      INTEGER DEFAULT 3,
            tenant_id       TEXT DEFAULT 'default',
            epistemic_source TEXT DEFAULT 'agent',
            belief_status   TEXT DEFAULT 'active',
            asserting_agent_id TEXT DEFAULT '',
            fact_type       TEXT DEFAULT 'observation',
            defer_expensive INTEGER DEFAULT 1,
            context         TEXT DEFAULT 'generic',
            data_subject_sub TEXT,
            status          TEXT NOT NULL DEFAULT 'pending',
            error           TEXT,
            created_at      TEXT NOT NULL DEFAULT (datetime('now')),
            processed_at    TEXT
        )"""
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_journal_status ON write_journal(status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_journal_agent ON write_journal(agent_id)")
    _ensure_journal_columns(conn)
    conn.commit()


def _ensure_incremental_auto_vacuum(conn: sqlite3.Connection, *, allow_vacuum: bool = True) -> bool:
    """Ensure ``PRAGMA auto_vacuum = INCREMENTAL`` (mode 2).

    Returns True if incremental auto-vacuum is active after the call.
    For pre-existing DBs with ``auto_vacuum != 2``, SQLite requires a
    one-time ``VACUUM`` for the change to take effect.
    """
    try:
        row = conn.execute("PRAGMA auto_vacuum").fetchone()
        if row and int(row[0]) == 2:
            return True
        if conn.in_transaction:
            conn.commit()
        conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
        if allow_vacuum:
            conn.execute("VACUUM")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        row = conn.execute("PRAGMA auto_vacuum").fetchone()
        return bool(row and int(row[0]) == 2)
    except sqlite3.OperationalError as exc:
        logger.warning("write_journal: auto_vacuum=INCREMENTAL migration deferred: %s", exc)
        return False


def _init_journal_db_uncached(journal_path: Path) -> None:
    """Create the write_journal table if not exists. Idempotent."""
    conn = _get_journal_conn(journal_path)
    _ensure_journal_schema_on_conn(conn)
    _ensure_incremental_auto_vacuum(conn, allow_vacuum=True)
    # Size guard: prune applied entries if the DB has grown past the limit.
    _enforce_journal_size_limit(journal_path, conn=conn)


def _ensure_journal_columns(conn: sqlite3.Connection) -> None:
    """Idempotently add the W3/W5/W6 columns + dead-letter table.

    The journal DB is a separate SQLite file (``journal.db``) that is NOT
    managed by the numbered SQL migration runner in
    ``infra/migration_runner.py`` (that runner only targets the main
    ``memory.db``).  All journal schema evolution happens here so an
    existing journal.db transparently gains the new columns on first
    open, and a fresh one gets them at creation.  Every statement is
    guarded by a ``PRAGMA table_info`` column-existence check so the
    function is safe to call on every ``init_journal_db``.
    """
    cols = {
        r[1]
        for r in conn.execute("PRAGMA table_info(write_journal)").fetchall()
    }
    if "retry_count" not in cols:
        conn.execute(
            "ALTER TABLE write_journal ADD COLUMN retry_count INTEGER DEFAULT 0"
        )
    if "content_hash" not in cols:
        conn.execute("ALTER TABLE write_journal ADD COLUMN content_hash TEXT")
    if "started_at" not in cols:
        # W5: set when an entry is claimed for materialization.  Re-dispatch
        # of stuck entries is gated on this timestamp so a genuinely slow
        # (but live) materialization is not reset mid-flight.
        conn.execute("ALTER TABLE write_journal ADD COLUMN started_at TEXT")
    if "hooks_completed" not in cols:
        # W7: tracks whether post-save hooks ran for this entry.  When
        # a daemon crash occurs between saga success and hook completion,
        # the entry is re-dispatched on restart and _check_already_materialized
        # can decide whether to re-run hooks or skip them.
        conn.execute("ALTER TABLE write_journal ADD COLUMN hooks_completed INTEGER DEFAULT 0")
    if "data_subject_sub" not in cols:
        # C3 fix: GDPR subject tag for per-subject erasure via the CQRS
        # journal path.
        conn.execute("ALTER TABLE write_journal ADD COLUMN data_subject_sub TEXT")
    if "metadata" not in cols:
        conn.execute("ALTER TABLE write_journal ADD COLUMN metadata TEXT")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS journal_failed (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            original_id     INTEGER,
            note_id         TEXT NOT NULL,
            agent_id        TEXT NOT NULL,
            category        TEXT NOT NULL,
            title_slug      TEXT NOT NULL,
            content         TEXT NOT NULL,
            tags            TEXT,
            pinned          INTEGER DEFAULT 0,
            is_global       INTEGER DEFAULT 0,
            importance      INTEGER DEFAULT 3,
            tenant_id       TEXT DEFAULT 'default',
            epistemic_source TEXT DEFAULT 'agent',
            belief_status   TEXT DEFAULT 'active',
            asserting_agent_id TEXT DEFAULT '',
            fact_type       TEXT DEFAULT 'observation',
            defer_expensive INTEGER DEFAULT 1,
            context         TEXT DEFAULT 'generic',
            data_subject_sub TEXT,
            metadata        TEXT,
            error           TEXT,
            retry_count     INTEGER DEFAULT 0,
            content_hash    TEXT,
            failed_at       TEXT NOT NULL DEFAULT (datetime('now'))
        )"""
    )
    failed_cols = {
        r[1]
        for r in conn.execute("PRAGMA table_info(journal_failed)").fetchall()
    }
    for _failed_col in ("data_subject_sub", "metadata"):
        if _failed_col not in failed_cols:
            conn.execute(f"ALTER TABLE journal_failed ADD COLUMN {_failed_col} TEXT")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_journal_failed_note ON journal_failed(note_id)"
    )


def _journal_file_size(journal_path: Path) -> int:
    """Return current on-disk size of the journal DB + WAL/SHM sidecars."""
    total = 0
    for suffix in ("", "-wal", "-shm"):
        sidecar = journal_path.parent / (journal_path.name + suffix)
        try:
            total += sidecar.stat().st_size
        except OSError:
            pass
    return total


def _enforce_journal_size_limit(
    journal_path: Path,
    conn: sqlite3.Connection | None = None,
    size_limit: int = JOURNAL_MAX_SIZE_BYTES,
) -> None:
    """Keep the journal DB under ``size_limit`` by pruning applied entries and reclaiming pages.

    Commits inside the batch delete loop so WAL does not balloon, runs
    ``PRAGMA incremental_vacuum`` + ``PRAGMA wal_checkpoint(TRUNCATE)``,
    and triggers a single ``VACUUM`` fallback if the DB still exceeds
    ``size_limit`` before callers reject new enqueues (F-008 / P-002).
    """
    if _journal_file_size(journal_path) <= size_limit:
        return
    local_conn = conn if conn is not None else _get_journal_conn(journal_path)
    av_row = local_conn.execute("PRAGMA auto_vacuum").fetchone()
    incremental_active = bool(av_row and int(av_row[0]) == 2)
    deleted = 0
    while _journal_file_size(journal_path) > size_limit:
        cur = local_conn.execute(
            "SELECT id FROM write_journal WHERE status='applied' "
            "AND processed_at IS NOT NULL ORDER BY processed_at ASC LIMIT 500"
        ).fetchall()
        if not cur:
            break
        ids = [r["id"] for r in cur]
        placeholders = ",".join("?" * len(ids))
        local_conn.execute(
            f"DELETE FROM write_journal WHERE id IN ({placeholders})", ids
        )
        local_conn.commit()
        deleted += len(ids)
        if incremental_active:
            try:
                local_conn.execute("PRAGMA incremental_vacuum(512)")
            except sqlite3.OperationalError:
                pass
        try:
            local_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.OperationalError:
            pass
    if _journal_file_size(journal_path) > size_limit:
        try:
            fl_row = local_conn.execute("PRAGMA freelist_count").fetchone()
            freelist_count = int(fl_row[0]) if fl_row else 0
        except sqlite3.OperationalError:
            freelist_count = 0
        if deleted > 0 or freelist_count > 0:
            try:
                if not incremental_active:
                    _ensure_incremental_auto_vacuum(local_conn, allow_vacuum=False)
                if local_conn.in_transaction:
                    local_conn.commit()
                local_conn.execute("VACUUM")
                local_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.OperationalError as exc:
                logger.warning("write_journal: VACUUM fallback failed: %s", exc)
    if deleted:
        logger.info(
            "write_journal: pruned %d applied entries (size now %d bytes, limit %d)",
            deleted,
            _journal_file_size(journal_path),
            size_limit,
        )


def materialize_security_scan(content: str, category: str, title_slug: str) -> None:
    """Re-run prompt-injection validation on a journal entry before the
    reconciliation daemon materializes it into the main memory DB.

    The enqueue path (``save_memory_journal``) already scans content once,
    but a journal entry can sit ``pending`` for a long time and the rule set
    or model can change in the meantime, so we re-validate at materialization
    time. Raises :class:`SaveValidationError` to quarantine the entry
    (``mark_failed`` inside ``materialize_journal_entry``) when it fails.

    Fails closed: if the scanner itself raises a non-validation error the
    exception propagates and the entry is quarantined rather than persisted.
    """
    from infra._lazy_imports import scan_for_injection
    from save.pipeline import SaveValidationError, ErrorCode

    inj = scan_for_injection(content)
    if inj["is_suspicious"] and inj["risk_score"] >= 0.5:
        raise SaveValidationError(
            ErrorCode.INJECTION_DETECTED,
            f"Journal entry rejected: injection risk score {inj['risk_score']:.2f} "
            f"(category: {inj['category']}). "
            f"If this is legitimate, rephrase to avoid instruction-like patterns.",
        )
    elif inj["is_suspicious"]:
        logger.info(
            "write_journal: low-risk injection patterns in %s/%s "
            "(risk_score=%.2f, matches=%s) — allowing materialization",
            category,
            title_slug,
            inj["risk_score"],
            inj["matches"],
        )


def _note_id(category: str, title_slug: str) -> str:
    """Return the canonical note_id for the journal entry.

    Uses the deterministic ``category/title_slug`` format — the same
    ID that the DB uses.  The journal's auto-increment ``id`` column
    provides de-duplication; dequeue returns the row ``id`` for
    atomic ``BEGIN IMMEDIATE`` claiming.
    """
    return f"{category}/{title_slug}"


def enqueue_write(
    journal_path: Path,
    req: SaveRequest,
    agent_id: str,
) -> str:
    """Append a write to the journal. Returns note_id immediately.

    No lock contention: each INSERT is an independent row append.
    SQLite WAL mode handles concurrent INSERTs with minimal serialisation.

    Args:
        journal_path: Path to the journal DB.
        req: The validated SaveRequest.
        agent_id: The CRDT agent id of the caller.

    Returns:
        The pre-allocated ``note_id`` string.
    """
    note_id = f"{req.category}/{req.title_slug}"
    conn = _get_journal_conn(journal_path)

    # Overflow guard: refuse new enqueues if pending entries exceed the
    # threshold.  This caps backlog growth when the worker is dead or
    # stalled, and surfaces the condition with a clear error so callers
    # can retry or fall back to synchronous saves.
    pending = _pending_count(journal_path)
    if pending >= JOURNAL_PENDING_THRESHOLD:
        raise RuntimeError(
            f"write_journal backlog at {pending} pending entries "
            f"(threshold={JOURNAL_PENDING_THRESHOLD}). "
            "Worker may be down — check background_worker and drain "
            "journal.db, or raise MEMORY_WRITE_JOURNAL_MAX_PENDING."
        )

    # Size guard: refuse new enqueues if the journal DB is still over the
    # limit after pruning applied entries. This bounds disk usage and
    # surfaces the condition with a clear error instead of silently
    # growing without bound (OWASP LLM10-001).
    if _journal_file_size(journal_path) > JOURNAL_MAX_SIZE_BYTES:
        _enforce_journal_size_limit(journal_path, conn=conn)
        if _journal_file_size(journal_path) > JOURNAL_MAX_SIZE_BYTES:
            current = _journal_file_size(journal_path)
            raise RuntimeError(
                f"write_journal is full: size {current} bytes exceeds "
                f"JOURNAL_MAX_SIZE_BYTES ({JOURNAL_MAX_SIZE_BYTES}). "
                "Refusing new enqueue. Drain pending entries via the "
                "reconciliation daemon, raise JOURNAL_MAX_SIZE_BYTES, or "
                "rebuild the journal DB."
            )
    # W6: per-row SHA256 integrity.  Stored at enqueue time and verified
    # at materialization so a corrupted journal row is detected (and
    # dead-lettered) rather than silently materialized into memory.db.
    content_hash = hashlib.sha256(req.content.encode("utf-8")).hexdigest()
    meta_dict: dict[str, Any] = {}
    if isinstance(req.metadata, dict):
        meta_dict.update(req.metadata)
    elif isinstance(req.metadata, str) and req.metadata.strip():
        try:
            parsed_meta = json.loads(req.metadata)
            if isinstance(parsed_meta, dict):
                meta_dict.update(parsed_meta)
        except (json.JSONDecodeError, TypeError):
            pass
    if req.project and "project" not in meta_dict:
        meta_dict["project"] = req.project
    metadata_json = json.dumps(meta_dict) if meta_dict else None
    conn.execute(
        """INSERT INTO write_journal
           (note_id, agent_id, category, title_slug, content, tags,
             pinned, is_global, importance, tenant_id,
             epistemic_source, belief_status, asserting_agent_id, fact_type,
             defer_expensive, context, data_subject_sub, metadata, content_hash, retry_count)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)""",
        (
            note_id,
            agent_id,
            req.category,
            req.title_slug,
            req.content,
            json.dumps(req.tags or []),
            1 if req.pinned else 0,
            1 if req.is_global else 0,
            req.importance,
            req.tenant_id,
            req.epistemic_source,
            req.belief_status,
            req.asserting_agent_id,
            req.fact_type,
            1 if req.defer_expensive else 0,
            req.context,
            req.data_subject_sub,
            metadata_json,
            content_hash,
        ),
    )
    conn.commit()
    return note_id


def dequeue_pending_for_worker(
    journal_path: Path,
    batch_size: int = 10,
    *,
    worker_id: int = 0,
    n_workers: int = 1,
    tenant_id: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Claim a sharded slice of pending entries for a specific worker.

    Uses ``(id % n_workers) = worker_id`` to partition the journal so
    N concurrent workers claim disjoint sets of rows without collisions.

    Returns:
        A list of row dicts with status='processing'.  Empty list
        if nothing is pending for this shard.
    """
    if not (0 <= worker_id < n_workers):
        raise ValueError(f"worker_id {worker_id} out of range [0, {n_workers})")
    conn = _get_journal_conn(journal_path)
    conn.execute("BEGIN IMMEDIATE")
    params: tuple[Any, ...]
    if tenant_id:
        sql = (
            "SELECT id, note_id, agent_id, category, title_slug, content, "
            "tags, pinned, is_global, importance, tenant_id, "
            "epistemic_source, belief_status, asserting_agent_id, fact_type, "
            "defer_expensive, context, data_subject_sub, metadata, status, created_at "
            "FROM write_journal WHERE status='pending' AND tenant_id = ? "
            "AND (id % ?) = ? "
            "ORDER BY id LIMIT ?"
        )
        params = (tenant_id, n_workers, worker_id, batch_size)
    else:
        sql = (
            "SELECT id, note_id, agent_id, category, title_slug, content, "
            "tags, pinned, is_global, importance, tenant_id, "
            "epistemic_source, belief_status, asserting_agent_id, fact_type, "
            "defer_expensive, context, data_subject_sub, metadata, status, created_at "
            "FROM write_journal WHERE status='pending' "
            "AND (id % ?) = ? "
            "ORDER BY id LIMIT ?"
        )
        params = (n_workers, worker_id, batch_size)
    rows = conn.execute(sql, params).fetchall()
    if rows:
        ids = [r["id"] for r in rows]
        placeholders = ",".join("?" * len(ids))
        conn.execute(
            f"UPDATE write_journal SET status='processing', processed_at=datetime('now'), "
            f"started_at=datetime('now') WHERE id IN ({placeholders})",
            ids,
        )
    conn.commit()
    entries = [dict(r) for r in rows]
    for e in entries:
        e["status"] = "processing"
        e["worker_id"] = worker_id
    return entries


def dequeue_pending(
    journal_path: Path,
    batch_size: int = 10,
) -> list[dict[str, Any]]:
    """Read and claim the next batch of pending entries (atomic UPDATE).

    Uses ``BEGIN IMMEDIATE`` to claim entries so two concurrent
    daemon processes don't race on the same batch.  New callers
    should prefer ``dequeue_pending_for_worker`` for sharded
    multi-worker deployments.

    Returns:
        A list of row dicts with status='processing'.  Empty list
        if nothing is pending.
    """
    return dequeue_pending_for_worker(journal_path, batch_size, worker_id=0, n_workers=1)


def mark_applied(journal_path: Path, entry_id: int) -> None:
    """Mark a journal entry as successfully applied."""
    conn = _get_journal_conn(journal_path)
    conn.execute(
        "UPDATE write_journal SET status='applied', processed_at=datetime('now') WHERE id=?",
        (entry_id,),
    )
    conn.commit()


def mark_hooks_completed(journal_path: Path, entry_id: int) -> None:
    """Mark a journal entry's hooks as completed.

    Called after post-save hooks finish successfully so the reconciler
    knows not to re-run them on crash recovery.
    """
    conn = _get_journal_conn(journal_path)
    conn.execute(
        "UPDATE write_journal SET hooks_completed=1 WHERE id=?",
        (entry_id,),
    )
    conn.commit()


def mark_applied_and_hooks_completed(journal_path: Path, entry_id: int) -> None:
    """Atomically mark a journal entry applied AND hooks-completed in one
    transaction.

    Replaces the two separate commits that ``mark_applied`` +
    ``mark_hooks_completed`` performed, so a crash between the two writes
    can no longer leave an entry in the ``applied`` but
    ``hooks_completed=0`` state that crash-recovery would then re-run.
    """
    conn = _get_journal_conn(journal_path)
    conn.execute(
        "UPDATE write_journal "
        "SET status='applied', processed_at=datetime('now'), hooks_completed=1 "
        "WHERE id=?",
        (entry_id,),
    )
    conn.commit()


def mark_applied_and_hooks_completed_batch(journal_path: Path, entry_ids: list[int]) -> int:
    """Atomically mark multiple journal entries applied AND hooks-completed in one transaction.

    Chunks at 500 IDs to stay well under SQLite's bind-parameter limit while
    collapsing N per-row commits into a single commit.
    """
    if not entry_ids:
        return 0
    conn = _get_journal_conn(journal_path)
    conn.execute("BEGIN IMMEDIATE")
    updated = 0
    try:
        for start in range(0, len(entry_ids), 500):
            chunk = entry_ids[start : start + 500]
            placeholders = ",".join("?" for _ in chunk)
            cur = conn.execute(
                f"UPDATE write_journal "
                f"SET status='applied', processed_at=datetime('now'), hooks_completed=1 "
                f"WHERE id IN ({placeholders})",
                chunk,
            )
            updated += max(0, cur.rowcount or 0)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return updated


def mark_failed(journal_path: Path, entry_id: int, error: str) -> None:
    """Mark a journal entry as failed with an error message.

    Kept for backward compatibility.  New callers should prefer
    :func:`mark_retry` (transient) or :func:`mark_dead_letter` (permanent)
    so the entry is either retried or moved to ``journal_failed`` rather
    than left in a terminal ``failed`` state that the daemon never
    re-visits (W3).
    """
    conn = _get_journal_conn(journal_path)
    conn.execute(
        "UPDATE write_journal SET status='failed', error=? WHERE id=?",
        (error[:500], entry_id),
    )
    conn.commit()


def mark_retry(journal_path: Path, entry_id: int, error: str) -> int:
    """Record a transient failure and return the new retry_count.

    Increments ``retry_count`` and resets the entry to ``pending`` so the
    reconciliation loop picks it up again (W3).  The daemon applies
    backoff between attempts based on the returned count.
    """
    conn = _get_journal_conn(journal_path)
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "UPDATE write_journal SET status='pending', error=?, "
            "retry_count = retry_count + 1, started_at=NULL, "
            "processed_at=datetime('now') WHERE id=?",
            (error[:500], entry_id),
        )
        row = conn.execute(
            "SELECT retry_count FROM write_journal WHERE id=?", (entry_id,)
        ).fetchone()
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return int(row["retry_count"]) if row is not None else 0


def mark_dead_letter(journal_path: Path, entry_id: int, error: str) -> None:
    """Permanently fail an entry: copy it to ``journal_failed`` and remove it.

    Used when an entry exhausts its retries (W3) or fails a hard
    validation (e.g. content-hash mismatch in W6).  The original row is
    deleted so it is never re-dispatched; the copy in ``journal_failed``
    preserves the payload, GDPR ``data_subject_sub``, ``metadata``, and error
    for operator inspection.
    """
    conn = _get_journal_conn(journal_path)
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            """INSERT INTO journal_failed
               (original_id, note_id, agent_id, category, title_slug, content,
                tags, pinned, is_global, importance, tenant_id,
                epistemic_source, belief_status, asserting_agent_id, fact_type,
                defer_expensive, context, data_subject_sub, metadata, error, retry_count, content_hash)
               SELECT id, note_id, agent_id, category, title_slug, content,
                      tags, pinned, is_global, importance, tenant_id,
                      epistemic_source, belief_status, asserting_agent_id, fact_type,
                      defer_expensive, context, data_subject_sub, metadata, ?, retry_count, content_hash
               FROM write_journal WHERE id=?""",
            (error[:500], entry_id),
        )
        conn.execute("DELETE FROM write_journal WHERE id=?", (entry_id,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def verify_content_hash(content: str, stored_hash: str | None) -> bool:
    """Return True if *content*'s SHA256 matches *stored_hash* (W6).

    A ``None``/empty stored hash (legacy rows written before W6) is
    treated as a pass so we don't dead-letter historical entries that
    were never hashed.
    """
    if not stored_hash:
        return True
    return hashlib.sha256(content.encode("utf-8")).hexdigest() == stored_hash


def get_pending_by_agent(journal_path: Path, agent_id: str) -> list[dict[str, Any]]:
    """Return pending+processing entries for a specific agent.

    Used by the optional journal-aware read supplement so agents can
    see their own writes before the daemon processes them.
    """
    conn = _get_journal_conn(journal_path)
    rows = conn.execute(
        "SELECT id, note_id, agent_id, category, title_slug, content, "
        "tags, pinned, is_global, importance, tenant_id, "
        "epistemic_source, belief_status, asserting_agent_id, fact_type, "
        "defer_expensive, context, data_subject_sub, metadata, status, created_at "
        "FROM write_journal WHERE agent_id=? AND status IN ('pending','processing') "
        "ORDER BY id",
        (agent_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def get_entry_by_note_id(journal_path: Path, note_id: str) -> dict[str, Any] | None:
    """Return the latest entry by note_id, or None."""
    conn = _get_journal_conn(journal_path)
    row = conn.execute(
        "SELECT id, note_id, agent_id, category, title_slug, content, "
        "tags, pinned, is_global, importance, tenant_id, "
        "epistemic_source, belief_status, asserting_agent_id, fact_type, "
        "defer_expensive, context, data_subject_sub, metadata, "
        "retry_count, content_hash, status, error, created_at, processed_at "
        "FROM write_journal WHERE note_id=? ORDER BY id DESC LIMIT 1",
        (note_id,),
    ).fetchone()
    return dict(row) if row else None


def wait_for_note_id(
    journal_path: Path,
    note_id: str,
    timeout: float = 5.0,
    poll_interval: float = 0.02,
) -> dict[str, Any]:
    """Poll the journal until an entry reaches 'applied' or 'failed'.

    Args:
        journal_path: Path to the journal DB.
        note_id: The note ID to wait for.
        timeout: Maximum wait time in seconds.
        poll_interval: Seconds between polls.

    Returns:
        The entry dict.

    Raises:
        TimeoutError: if the entry is not applied within timeout.
        RuntimeError: if the entry reached 'failed' status.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        entry = get_entry_by_note_id(journal_path, note_id)
        if entry is None:
            time.sleep(poll_interval)
            continue
        if entry["status"] == "applied":
            return entry
        if entry["status"] == "failed":
            raise RuntimeError(f"save {note_id} failed: {entry.get('error', 'unknown')}")
        time.sleep(poll_interval)
    raise TimeoutError(f"save {note_id} not applied within {timeout}s")


def reset_stuck_processing(
    journal_path: Path, max_age_seconds: int | None = None
) -> int:
    """Reset entries stuck in 'processing' back to 'pending'.

    Handles the case where the daemon crashes mid-batch.  Entries whose
    ``started_at`` timestamp is older than ``max_age_seconds`` are reset
    so a new daemon can pick them up.

    W5: gated on ``started_at`` (set when the entry is claimed) rather
    than ``processed_at`` so a legitimate but slow materialization is not
    re-dispatched while it is still making progress.  The default
    threshold is :data:`STUCK_PROCESSING_MAX_AGE_SECONDS` (120s), raised
    from the original 60s.

    Returns the number of entries reset.
    """
    if max_age_seconds is None:
        max_age_seconds = STUCK_PROCESSING_MAX_AGE_SECONDS
    conn = _get_journal_conn(journal_path)
    try:
        reset = conn.execute(
            "UPDATE write_journal SET status='pending', error=NULL, started_at=NULL "
            "WHERE status='processing' "
            "AND (started_at IS NULL "
            "OR datetime(started_at, ?) <= datetime('now'))",
            (f"+{max_age_seconds} seconds",),
        ).rowcount
        if reset:
            logger.info(
                "write_journal: reset %d stuck processing entries (age>=%ds)",
                reset,
                max_age_seconds,
            )
    finally:
        # 2026-07-08: unconditionally close any open transaction on this
        # thread-local connection. Without this, a previous failure could
        # leave BEGIN IMMEDIATE active and block every other thread's
        # save_memory_journal call for busy_timeout seconds.
        # Always COMMIT if we have a transaction (durable; safer than
        # rolling back UPDATE work that's already visible to readers).
        try:
            if _is_stale_transaction(conn):
                conn.commit()
            else:
                conn.rollback()
        except Exception:
            logger.warning("write_journal: commit/rollback in reset_stuck_processing failed")
    return reset


def purge_applied(journal_path: Path, max_age_days: int = 7) -> int:
    """Delete applied entries older than max_age_days.

    Prevents unbounded journal growth.  Run via cron.
    """
    conn = _get_journal_conn(journal_path)
    try:
        purged = conn.execute(
            "DELETE FROM write_journal WHERE status='applied' "
            "AND processed_at IS NOT NULL "
            "AND datetime(processed_at, ?) <= datetime('now')",
            (f"+{max_age_days} days",),
        ).rowcount
        if purged:
            logger.info("write_journal: purged %d applied entries older than %d days", purged, max_age_days)
    finally:
        # 2026-07-08: same defensive cleanup as reset_stuck_processing.
        try:
            if _is_stale_transaction(conn):
                conn.commit()
            else:
                conn.rollback()
        except Exception:
            logger.warning("write_journal: commit/rollback in purge_applied failed")
    return purged


def _journal_payload_matches(
    raw_json: Any,
    subject: str,
    memory_id_set: set[str],
) -> bool:
    """Return True if a JSON metadata/payload value references *subject* or *memory_id_set*."""
    if not raw_json:
        return False
    try:
        parsed = json.loads(raw_json) if isinstance(raw_json, str) else raw_json
    except (TypeError, ValueError):
        return False
    needles = set(memory_id_set)
    if subject:
        needles.add(subject)
    if not needles:
        return False
    stack: list[Any] = [parsed]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            for k, v in cur.items():
                if k in ("data_subject_sub", "subject", "memory_id", "note_id", "id") and v is not None:
                    if str(v) in needles:
                        return True
                stack.append(v)
        elif isinstance(cur, list):
            stack.extend(cur)
        elif cur is not None and str(cur) in memory_id_set:
            return True
    return False


def purge_journal_for_subject(
    journal_path: Path | str | None,
    tenant_id: str,
    data_subject_sub: str,
    memory_ids: list[str] | None = None,
) -> int:
    """Delete pending/applied/failed journal rows belonging to a GDPR subject.

    Matches rows in ``write_journal`` and ``journal_failed`` scoped to
    *tenant_id* where ``data_subject_sub`` matches (when the column exists),
    ``note_id`` is in *memory_ids*, or JSON ``metadata``/``payload``
    references *data_subject_sub* or an erased ``memory_id``.
    """
    if journal_path is None:
        return 0
    tenant = str(tenant_id or "").strip()
    if not tenant:
        raise ValueError("tenant_id is required")
    jp = Path(journal_path)
    if not jp.exists():
        return 0
    sub = str(data_subject_sub or "").strip()
    mem_set = {str(m) for m in (memory_ids or []) if m}
    if not sub and not mem_set:
        return 0

    conn = _get_journal_conn(jp)
    total_deleted = 0
    try:
        for table in ("write_journal", "journal_failed"):
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table,),
            ).fetchone()
            if not exists:
                continue
            cols = {
                r[1]
                for r in conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
            if "id" not in cols:
                continue
            has_tid = "tenant_id" in cols and bool(tenant)
            has_sub = "data_subject_sub" in cols
            has_note = "note_id" in cols
            json_cols = [c for c in ("metadata", "payload") if c in cols]

            matched_ids: set[int] = set()
            if has_sub and sub:
                sql = f"SELECT id FROM {table} WHERE data_subject_sub = ?"
                params: list[Any] = [sub]
                if has_tid:
                    sql += " AND tenant_id = ?"
                    params.append(tenant)
                matched_ids.update(int(r[0]) for r in conn.execute(sql, params).fetchall())

            if has_note and mem_set:
                mem_list = list(mem_set)
                for i in range(0, len(mem_list), 900):
                    chunk = mem_list[i : i + 900]
                    ph = ",".join("?" for _ in chunk)
                    sql = f"SELECT id FROM {table} WHERE note_id IN ({ph})"
                    params = list(chunk)
                    if has_tid:
                        sql += " AND tenant_id = ?"
                        params.append(tenant)
                    matched_ids.update(int(r[0]) for r in conn.execute(sql, params).fetchall())

            if json_cols:
                sel_cols = ", ".join(["id", *json_cols])
                sql = f"SELECT {sel_cols} FROM {table}"
                params = []
                if has_tid:
                    sql += " WHERE tenant_id = ?"
                    params.append(tenant)
                for row in conn.execute(sql, params).fetchall():
                    rid = int(row[0])
                    if rid in matched_ids:
                        continue
                    for jval in row[1:]:
                        if _journal_payload_matches(jval, sub, mem_set):
                            matched_ids.add(rid)
                            break

            if matched_ids:
                id_list = sorted(matched_ids)
                for i in range(0, len(id_list), 900):
                    chunk = id_list[i : i + 900]
                    ph = ",".join("?" for _ in chunk)
                    sql = f"DELETE FROM {table} WHERE id IN ({ph})"
                    params = list(chunk)
                    if has_tid:
                        sql += " AND tenant_id = ?"
                        params.append(tenant)
                    cur = conn.execute(sql, params)
                    if cur.rowcount and cur.rowcount > 0:
                        total_deleted += int(cur.rowcount)
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    return total_deleted


def journal_stats(journal_path: Path) -> dict[str, int]:
    """Return counts by status for monitoring."""
    conn = _get_journal_conn(journal_path)
    rows = conn.execute(
        "SELECT status, COUNT(*) AS cnt FROM write_journal GROUP BY status"
    ).fetchall()
    stats: dict[str, int] = {r["status"]: r["cnt"] for r in rows}
    stats["total"] = sum(stats.values())
    return stats


def process_pending_journal_entries(
    journal_path: Path,
    target_base: Path,
    worker_id: int = 0,
    n_workers: int = 1,
) -> int:
    """Dequeue and process pending entries in journal."""
    from save.pipeline import materialize_journal_entry

    entries = dequeue_pending_for_worker(
        journal_path, batch_size=50, worker_id=worker_id, n_workers=n_workers
    )
    processed = 0
    applied_ids: list[int] = []
    last_flush_ts = time.monotonic()

    def _flush_applied_ids() -> None:
        nonlocal last_flush_ts
        if not applied_ids:
            return
        batch = applied_ids[:]
        applied_ids.clear()
        last_flush_ts = time.monotonic()
        try:
            mark_applied_and_hooks_completed_batch(journal_path, batch)
        except Exception as _batch_exc:
            logger.error(
                "reconciler worker %d/%d: batch mark_applied failed for %d entries: %s",
                worker_id,
                n_workers,
                len(batch),
                _batch_exc,
            )
            for _eid in batch:
                try:
                    mark_applied_and_hooks_completed(journal_path, _eid)
                except Exception as _row_exc:
                    logger.error(
                        "reconciler worker %d/%d: fallback mark_applied failed for entry id=%s: %s",
                        worker_id,
                        n_workers,
                        _eid,
                        _row_exc,
                    )

    try:
        for entry in entries:
            try:
                try:
                    materialize_journal_entry(
                        entry, target_base, journal_path, _defer_mark_applied=True
                    )
                    entry_id = entry.get("id")
                    if entry_id is not None:
                        applied_ids.append(int(entry_id))
                except TypeError as _te:
                    if "_defer_mark_applied" in str(_te):
                        materialize_journal_entry(entry, target_base, journal_path)
                    else:
                        raise
                processed += 1
            except Exception as exc:
                logger.exception(
                    "reconciler worker %d/%d: entry %s failed: %s",
                    worker_id,
                    n_workers,
                    entry.get("note_id", "?"),
                    exc,
                )
            if applied_ids and (
                len(applied_ids) >= 10 or (time.monotonic() - last_flush_ts) >= 0.25
            ):
                _flush_applied_ids()
    finally:
        _flush_applied_ids()
    return processed

