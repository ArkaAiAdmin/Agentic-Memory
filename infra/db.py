"""SQLite connection pool, open_db context manager, WAL checkpoint, count_rows.

Extracted from memory_common.py during the 6-module refactor.

Provides:
  * ``class _ConnectionPool`` and module-level ``connection_pool`` singleton.
  * ``open_db(path, timeout, row_factory, pooled)`` — context manager.
  * ``safe_close_db(conn)`` — commit + return-to-pool / close.
  * ``wal_checkpoint_idle(db_path, threshold)`` — passive WAL checkpoint.
  * ``_maybe_checkpoint_on_startup(path)`` — one-shot startup checkpoint.
  * ``count_rows(db_dir) -> int``.

Migration helpers (``_migrate_ensure_columns``, ``_migrate_ensure_indexes``,
``_migrate_memory_embeddings``, ``_migrate_memory_audit_log``,
``_migrate_memory_vec_idx``, ``_migrate_kg_tables``,
``_migrate_ensure_chunks_table``, ``_migrate_memory_ctr_feedback``,
``_migrate_concept_drift``) and the SQL-migration runner
(``run_db_migrations``) live in ``db_migrations.py``, which both
``db.py`` and ``memory_common.py`` import — no circular dependency.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading

logger = logging.getLogger(__name__)
from collections import OrderedDict
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional, Union, cast

from infra.db_write_queue import ProxyConnection


AnyConnection = Union[sqlite3.Connection, ProxyConnection]

# Gate saga crash recovery so that N open_db calls in one process only run
# the orphan scan on the first open (per DB path). Previously every open_db
# re-ran recover_incomplete_sagas (infra/db.py:904), and with an unindexed
# saga_log that query took ~3s each call — enough for cron jobs that open
# one session per work item (e.g. cron_resolve_contradictions) to blow
# past the background-worker 300s timeout and wedge in a respawn loop.
_saga_recovery_paths: set = set()
_saga_recovery_lock = threading.Lock()

# Column list for the memories table (used by the INSTEAD OF UPDATE trigger
# on the tenant_memories view).  Kept in sync with the migration schema.
_MEMORIES_COLUMNS = (
    "id", "content", "source_file", "tags", "created_at", "updated_at",
    "observed_at", "pinned", "importance", "decay", "score", "supersedes",
    "repo_id", "access_count", "success_score", "fitness_score",
    "conflict_policy", "version_vector", "logical_clock",
    "consolidation_state", "tenant_id", "valid_from", "valid_to",
    "superseded_by", "last_accessed", "deleted_at", "deleted_by",
    "context_prefix", "category", "tier", "importance_score", "metadata",
    "data_subject_sub",
)

# Thread-local flag for tenant_memories view: when True, the view returns
# the active tenant's rows plus global ('default') rows — never another
# tenant's private rows. Set via set_include_global().
_tenant_local = threading.local()


def get_include_global() -> bool:
    """Return the current thread's include_global flag."""
    return bool(getattr(_tenant_local, "include_global", False))


def set_include_global(enabled: bool) -> None:
    """Set the thread-local flag for the tenant_memories view.

    When enabled=True on the current thread, tenant_memories returns the
    active tenant's rows plus global ('default') rows.
    Must be reset to False after the query completes.
    """
    _tenant_local.include_global = bool(enabled)


def _validate_db_path(path: Any) -> str:
    """Reject None, empty, or literal 'None' DB paths before sqlite3.connect."""
    if path is None:
        raise ValueError("Refusing to open SQLite database for db_path=None")
    s = str(path).strip()
    if not s:
        raise ValueError("Refusing to open SQLite database for empty db_path")
    if s == ":memory:":
        return s
    if s == "None" or Path(s).name == "None":
        raise ValueError(f"Refusing to open SQLite database for invalid db_path: {path!r}")
    return str(path)


def _setup_tenant_view(conn: Any, tenant_id: str, *, fail_closed: bool | None = None) -> None:
    """Register tenant_id() UDF and create the tenant_memories view.

    Creates an INSTEAD OF UPDATE trigger so that helpers like
    ``_crdt_bump_version`` and ``_enrich_context`` can write through
    the view transparently (SQLite views are not directly writable).

    The view respects thread-local ``set_include_global()``: when enabled,
    it returns the active tenant's memories plus global (``'default'``)
    memories, never another tenant's private rows.
    """
    effective_tenant = str(tenant_id or "default")
    should_fail_closed = (
        fail_closed
        if fail_closed is not None
        else (os.environ.get("MEMORY_AUTH_MODE", "").strip().lower() == "closed")
    )
    try:
        conn.create_function("tenant_id", 0, lambda: effective_tenant)
        conn.create_function("is_global", 0, lambda: int(get_include_global()))
        conn.execute("DROP VIEW IF EXISTS tenant_memories")
        conn.execute(
            "CREATE TEMP VIEW tenant_memories AS "
            "SELECT * FROM memories "
            "WHERE tenant_id = tenant_id() OR (is_global() = 1 AND tenant_id = 'default')"
        )
        # INSTEAD OF UPDATE trigger: redirect writes to the base table.
        cols = ", ".join(f"NEW.{c}" for c in _MEMORIES_COLUMNS)
        col_list = ", ".join(_MEMORIES_COLUMNS)
        conn.execute("DROP TRIGGER IF EXISTS _tenant_memories_update")
        conn.execute(
            f"CREATE TEMP TRIGGER _tenant_memories_update "
            f"INSTEAD OF UPDATE ON tenant_memories BEGIN "
            f"UPDATE memories SET "
            f"({col_list}) = (SELECT {cols}) "
            f"WHERE id = OLD.id; END"
        )

        # Engine-level defense-in-depth: BEFORE INSERT/UPDATE triggers enforcing non-empty tenant_id
        for tbl in ("memories", "kg_facts", "kg_entities", "kg_edges", "sessions", "belief_assertions"):
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tbl,)).fetchone():
                conn.execute(
                    f"CREATE TEMP TRIGGER IF NOT EXISTS _guard_tenant_insert_{tbl} "
                    f"BEFORE INSERT ON {tbl} FOR EACH ROW "
                    f"WHEN NEW.tenant_id IS NULL OR NEW.tenant_id = '' "
                    f"BEGIN SELECT RAISE(ABORT, 'tenant_id isolation violation'); END;"
                )
                conn.execute(
                    f"CREATE TEMP TRIGGER IF NOT EXISTS _guard_tenant_update_{tbl} "
                    f"BEFORE UPDATE ON {tbl} FOR EACH ROW "
                    f"WHEN NEW.tenant_id IS NULL OR NEW.tenant_id = '' "
                    f"BEGIN SELECT RAISE(ABORT, 'tenant_id isolation violation'); END;"
                )
    except Exception as exc:
        logger.warning(
            "_setup_tenant_view failed for tenant=%s on %s: %s",
            effective_tenant,
            type(conn).__name__,
            exc,
        )
        if should_fail_closed:
            raise

__all__ = [
    "connection_pool",
    "safe_close_db",
    "open_db",
    "wal_checkpoint_idle",
    "count_rows",
    "AnyConnection",
]


def _resolve_cache_size() -> int:
    """Return SQLite PRAGMA cache_size (negative = KiB). Default -16384 (16 MiB)."""
    raw = os.environ.get("MEMORY_SQLITE_CACHE_SIZE", "").strip()
    if raw:
        try:
            parsed = int(raw)
            if parsed != 0:
                return parsed
        except ValueError:
            logger.warning("db: invalid MEMORY_SQLITE_CACHE_SIZE=%r; using -16384", raw)
    return -16384


def _has_memories_table(conn: Any) -> bool:
    """Return True if the attached database contains a ``memories`` table."""
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'"
    ).fetchone()
    return row is not None


def _is_journal_db_path(path: str | Path) -> bool:
    return Path(path).name == "journal.db"


class _ConnectionPool:
    """Thread-safe per-path connection pool for SQLite.

    Reuses connections within a single thread. Connections are validated
    with a lightweight PRAGMA check before reuse. Dead connections are
    silently replaced. Enforces a max pool size with LRU eviction.
    """

    def __init__(self, max_size: int | None = None) -> None:
        if max_size is None:
            max_size = int(os.environ.get("MEMORY_DB_POOL_SIZE", "24"))
        self._lock = threading.Lock()
        self._pool: OrderedDict[tuple[str, int, str], sqlite3.Connection] = OrderedDict()
        self._conn_key: dict[int, tuple[str, int, str]] = {}
        self._pooled_ids: set[int] = set()
        self._max_size = max_size
        self._migrated: set[tuple[str, int]] = set()  # (db_path, conn_id) pairs with full schema
        self._depth: dict[tuple[str, int, str], int] = {}
        self._tenant_stack: dict[tuple[str, int, str], list[str]] = {}
        self._active_by_path_thread: dict[tuple[str, int], list[str]] = {}
        self._migration_locks: dict[str, threading.Lock] = {}
        self._migration_locks_lock = threading.Lock()
        # 2026-06-26 fix: track the inode each connection was opened
        # against. If memory.db is replaced (e.g. rebuild_index.py
        # os.replace()s the tmp db into place), connections in long-
        # lived daemons would otherwise keep pointing at the old
        # inode forever. get() compares the stored inode against the
        # current st_ino and evicts + reopens on mismatch.
        self._inodes: dict[tuple[str, int, str], int] = {}
        # Intra-process serialization is handled by per-thread connection
        # keys in the pool; inter-process serialization uses flock files.
        self._reval_thread = threading.Thread(target=self._revalidate_loop, daemon=True)
        self._reval_thread.start()
        # H6: tracked journal connections for pool-lifecycle cleanup.
        # Journal connections are thread-local (one per request thread).
        # Track the owning thread alongside the connection and prune entries
        # whose owner died, so short-lived REST request threads release their
        # FDs promptly. An unbounded strong-ref dict with no pruning leaked
        # 2 FDs per request until EMFILE killed the whole process.
        # NOTE: sqlite3.Connection is not weak-referenceable on Python 3.14,
        # so owner-thread pruning is used instead of a WeakValueDictionary.
        # Dedicated read-only pool so query_only=ON connections never collide
        # with writable connections in self._pool.
        self._ro_pool: OrderedDict[tuple[str, int, str], sqlite3.Connection] = OrderedDict()
        self._ro_conn_key: dict[int, tuple[str, int, str]] = {}
        self._ro_depth: dict[tuple[str, int, str], int] = {}
        self._ro_detached_depth: dict[int, int] = {}
        self._ro_detached_conns: dict[int, tuple[str, sqlite3.Connection]] = {}
        self._ro_inodes: dict[tuple[str, int, str], int] = {}
        self._journal_conns: dict[int, tuple[threading.Thread, sqlite3.Connection]] = {}

    def _revalidate_loop(self) -> None:
        import time
        while True:
            time.sleep(30)
            with self._lock:
                keys = list(self._pool.keys())
                for key in keys:
                    if key not in self._pool:
                        continue
                    conn = self._pool[key]
                    if self._depth.get(key, 0) == 0 and self._inode_mismatch(key, conn):
                        self._pool.pop(key, None)
                        conn_id = id(conn)
                        self._conn_key.pop(conn_id, None)
                        self._pooled_ids.discard(conn_id)
                        self._migrated.discard((key[0], conn_id))
                        self._inodes.pop(key, None)
                        self._depth.pop(key, None)
                        self._tenant_stack.pop(key, None)
                        try:
                            conn.close()
                            logger.info("db pool: evicted connection for %s in background due to inode drift", key[0])
                        except Exception:
                            pass
                ro_keys = list(self._ro_pool.keys())
                for rkey in ro_keys:
                    if rkey not in self._ro_pool:
                        continue
                    rconn = self._ro_pool[rkey]
                    stored_ino = self._ro_inodes.get(rkey, 0)
                    cur_ino = self._inode_of(rkey[0]) if stored_ino else 0
                    if self._ro_depth.get(rkey, 0) == 0 and (
                        (stored_ino and cur_ino and stored_ino != cur_ino)
                        or not os.path.exists(rkey[0])
                    ):
                        self._ro_pool.pop(rkey, None)
                        self._ro_conn_key.pop(id(rconn), None)
                        self._ro_depth.pop(rkey, None)
                        self._ro_inodes.pop(rkey, None)
                        try:
                            rconn.close()
                        except Exception:
                            pass

    @staticmethod
    def _inode_of(path: str) -> int:
        """Return the current inode of *path*, or 0 if it can't be determined.

        Returning 0 (a value no real inode will match) means "inode
        tracking is unavailable" — callers should treat that as a
        no-op rather than a forced reopen.
        """
        try:
            return os.stat(path).st_ino
        except OSError:
            return 0

    def _inode_mismatch(self, key: tuple[str, int, str], conn: AnyConnection) -> bool:
        """True if *conn*'s stored inode no longer matches the current file.

        A mismatch means the on-disk file was replaced (e.g. via
        os.replace by rebuild_index.py). The old conn is still valid
        for the old inode but is stale relative to the live data.
        """
        stored = self._inodes.get(key)
        if not stored:
            return False
        current = self._inode_of(key[0])
        if current == 0:
            return False  # can't stat — don't churn
        return stored != current

    @staticmethod
    def _optimize_and_close(conn: AnyConnection, context: str) -> None:
        """Run bounded best-effort PRAGMA optimize on writable connections before closing."""
        try:
            ro_row = conn.execute("PRAGMA query_only").fetchone()
            is_query_only = bool(ro_row and ro_row[0])
            if not is_query_only:
                conn.execute("PRAGMA busy_timeout=500")
                conn.execute("PRAGMA analysis_limit=400")
                conn.execute("PRAGMA optimize")
        except Exception:
            pass
        try:
            conn.close()
        except Exception as close_exc:
            logger.warning("db: connection close_failed during %s: %s", context, close_exc)

    def _evict_lru(self) -> list[sqlite3.Connection]:
        """Pop least recently used idle connections; caller must close them outside self._lock."""
        snapshot = list(self._pool.keys())
        scanned = 0
        evicted = 0
        to_close: list[sqlite3.Connection] = []
        for key in snapshot:
            if len(self._pool) < self._max_size:
                break  # pool no longer at max — done
            if key not in self._pool:
                continue
            if self._depth.get(key, 0) > 0:
                continue
            conn = self._pool.pop(key)
            conn_id = id(conn)
            self._conn_key.pop(conn_id, None)
            self._pooled_ids.discard(conn_id)
            self._migrated.discard((key[0], conn_id))
            self._depth.pop(key, None)
            self._inodes.pop(key, None)
            self._tenant_stack.pop(key, None)
            to_close.append(conn)
            evicted += 1
            scanned += 1
            if scanned >= self._max_size:
                break
        if evicted == 0 and len(self._pool) >= self._max_size:
            raise PoolExhaustedError(
                f"connection pool exhausted: {self._max_size} connections "
                f"all active, cannot allocate another"
            )
        return to_close

    def _prune_journal_conns(self) -> None:
        """Close and drop tracked journal connections whose owner thread died.

        ThreadingHTTPServer request threads exit after each request; their
        thread-local journal connections would otherwise pin the FDs forever
        (the 2026-08-10 EMFILE incident). Must be called with self._lock held.
        """
        dead: list[int] = []
        for key, (owner, conn) in self._journal_conns.items():
            if not owner.is_alive():
                try:
                    conn.close()
                except Exception:
                    logger.warning("db: journal connection close_failed during prune")
                dead.append(key)
        for key in dead:
            self._journal_conns.pop(key, None)

    def _track_journal_conn(self, conn: sqlite3.Connection) -> None:
        """Register a journal connection for pool-lifecycle cleanup."""
        with self._lock:
            self._prune_journal_conns()
            if id(conn) not in self._journal_conns:
                self._journal_conns[id(conn)] = (threading.current_thread(), conn)

    def _untrack_journal_conn(self, conn: sqlite3.Connection) -> None:
        """Remove a journal connection from lifecycle tracking."""
        with self._lock:
            self._journal_conns.pop(id(conn), None)

    def get_write_journal_conn(self, journal_path: Path, timeout: float = 10.0) -> sqlite3.Connection:
        """Get a journal DB connection, tracked by the pool for lifecycle cleanup."""
        from infra.write_journal import _get_journal_conn
        conn = _get_journal_conn(journal_path, timeout=timeout)
        self._track_journal_conn(conn)
        return conn

    def _close_journal_conns(self) -> None:
        """Close all tracked journal connections."""
        for _owner, conn in self._journal_conns.values():
            try:
                conn.close()
            except Exception:
                logger.warning("db: journal connection close_failed during pool cleanup")
                pass
        self._journal_conns.clear()

    def clear(self, *, optimize: bool = True) -> None:
        """Close all pooled connections. Used by test fixtures.

        When ``optimize=False``, skips best-effort ``PRAGMA optimize`` so test
        teardown does not spend time optimizing ephemeral temp DBs about to be
        deleted. Production callers retain the default ``optimize=True``.
        """
        with self._lock:
            to_close = list(self._pool.values())
            ro_to_close = list(self._ro_pool.values()) + [
                d_conn for _d_path, d_conn in self._ro_detached_conns.values()
            ]
            self._pool.clear()
            self._conn_key.clear()
            self._pooled_ids.clear()
            self._migrated.clear()
            self._depth.clear()
            self._inodes.clear()
            self._tenant_stack.clear()
            self._active_by_path_thread.clear()
            self._ro_pool.clear()
            self._ro_conn_key.clear()
            self._ro_depth.clear()
            self._ro_detached_depth.clear()
            self._ro_detached_conns.clear()
            self._ro_inodes.clear()
        for conn in to_close:
            if optimize:
                self._optimize_and_close(conn, "clear()")
            else:
                try:
                    conn.close()
                except Exception as close_exc:
                    logger.warning("db: connection close_failed during clear(): %s", close_exc)
        for rconn in ro_to_close:
            try:
                rconn.close()
            except Exception:
                pass
        self._close_journal_conns()

    def _ensure_full_schema(self, conn: AnyConnection) -> None:
        """Run all Python schema migrations on a new connection.

        This is the single source of truth for schema setup on pooled
        connections. Previously only open_db() ran these, causing drift
        when save_pipeline.py used connection_pool.get() directly.

        Migration helpers live in ``db_migrations.py``.

        Thread safety: Always invoked *after* ``self._lock`` has been
        released by ``get()`` (see line ~191). To prevent deadlock,
        callers must NEVER call this method while holding self._lock.
        """
        try:
            db_path_row = conn.execute("PRAGMA database_list").fetchone()
            db_path = db_path_row[2] if db_path_row is not None else ""
        except Exception:
            logger.warning("db: db_path resolve_failed from PRAGMA database_list")
            db_path = ""

        conn_id = id(conn)
        migrated_key = (db_path, conn_id)
        if migrated_key in self._migrated:
            return

        # Resolve or create the per-path migration lock. We hold
        # _migration_locks_lock just long enough to look up / allocate.
        if db_path:
            with self._migration_locks_lock:
                if db_path not in self._migration_locks:
                    self._migration_locks[db_path] = threading.Lock()
                path_lock = self._migration_locks[db_path]
        else:
            path_lock = None

        # Use context manager on the lock to guarantee release even if
        # run_schema_setup raises. Previously the code used a bare
        # .acquire()/.release() pair that would leak the lock on any
        # exception raised between them.
        def _run_schema_with_retry() -> None:
            import time as _time

            for _retry in range(3):
                try:
                    if db_path and Path(db_path).name == "journal.db":
                        from infra.write_journal import _ensure_journal_schema_on_conn

                        _ensure_journal_schema_on_conn(conn)
                    else:
                        from infra.db_migrations import run_schema_setup

                        run_schema_setup(conn)
                    break
                except sqlite3.OperationalError as _oe:
                    if "locked" in str(_oe).lower() and _retry < 2:
                        _time.sleep(0.1 * (2 ** _retry))
                        continue
                    raise

        if path_lock:
            with path_lock:
                # Re-check after acquiring: another thread may have
                # already completed migrations for this path.
                # The pool's _migrated set is sufficient.
                if migrated_key in self._migrated:
                    return
                try:
                    _run_schema_with_retry()

                    # Perform one-shot startup checkpoint if needed
                    if db_path and Path(db_path).name != "journal.db":
                        _maybe_checkpoint_on_startup(Path(db_path))
                    self._migrated.add(migrated_key)
                except (TimeoutError, RuntimeError, sqlite3.Error):
                    raise
                except Exception as exc:
                    logger.warning(
                        "_ensure_full_schema failed: %s", exc
                    )  # best-effort; callers can retry via open_db()
        else:
            # No path lock (e.g. :memory: DB) — proceed without serialisation.
            if migrated_key in self._migrated:
                return
            try:
                _run_schema_with_retry()
                self._migrated.add(migrated_key)
            except (TimeoutError, RuntimeError, sqlite3.Error):
                raise
            except Exception as exc:
                logger.warning("db: schema ensure_failed: %s", exc)

    def _pop_active_tenant_locked(self, pt_key: tuple[str, int], tenant: str) -> None:
        """Pop the most recent (LIFO) entry matching *tenant* from active stack."""
        active = self._active_by_path_thread.get(pt_key)
        if not active:
            return
        for idx in range(len(active) - 1, -1, -1):
            if active[idx] == tenant:
                active.pop(idx)
                break
        if not active:
            self._active_by_path_thread.pop(pt_key, None)

    def _evict_and_close_conn(self, key: tuple[str, int, str], conn: AnyConnection) -> None:
        """Close and purge a connection from all pool bookkeeping structures."""
        conn_id = id(conn)
        with self._lock:
            # R3-N2: only clear key-level bookkeeping if *conn* still occupies *key*,
            # so evicting a stale handle never wipes a replacement connection's state.
            if self._pool.get(key) is conn:
                self._pool.pop(key, None)
                self._depth.pop(key, None)
                self._inodes.pop(key, None)
                self._tenant_stack.pop(key, None)
                self._pop_active_tenant_locked((key[0], key[1]), key[2])
            if self._conn_key.get(conn_id) == key:
                self._conn_key.pop(conn_id, None)
            self._pooled_ids.discard(conn_id)
            self._migrated.discard((key[0], conn_id))
        try:
            conn.close()
        except Exception as close_exc:
            logger.warning("db: connection close_failed during eviction: %s", close_exc)

    def get(self, path: str, timeout: float = 30.0, tenant_id: str | None = None) -> sqlite3.Connection:
        """Return a live connection for *(path, thread, tenant_id)*, creating one if needed.

        Connections are keyed by ``(path, thread_ident, effective_tenant)`` so
        different threads AND concurrent cross-tenant checkouts on the same
        thread always receive separate isolated connections without mutating
        an outer caller's live ``tenant_memories`` view.
        """
        path = _validate_db_path(path)
        current_thread = threading.current_thread().ident or 0
        pt_key = (path, current_thread)
        bind_conn: sqlite3.Connection | None = None
        bind_tenant: str = "default"
        evicted_conns: list[sqlite3.Connection] = []
        key: tuple[str, int, str]

        with self._lock:
            if tenant_id is not None and str(tenant_id).strip():
                effective_tenant = str(tenant_id).strip()
            else:
                active = self._active_by_path_thread.get(pt_key)
                effective_tenant = active[-1] if active else "default"
            key = (path, current_thread, effective_tenant)

            conn = self._pool.get(key)
            if conn is not None:
                prev_depth = self._depth.get(key, 0)
                self._depth[key] = prev_depth + 1
                conn_id = id(conn)
                self._pool.move_to_end(key)
                try:
                    conn.execute("SELECT 1")
                except Exception as stale_exc:
                    logger.warning(
                        "db: connection stale_detected during pool get, closing: %s",
                        stale_exc,
                    )
                    try:
                        conn.close()
                    except Exception as close_exc:
                        logger.warning(
                            "db: connection stale_close_failed during pool get: %s",
                            close_exc,
                        )
                    self._conn_key.pop(conn_id, None)
                    self._pooled_ids.discard(conn_id)
                    self._migrated.discard((path, conn_id))
                    self._pool.pop(key, None)
                    self._depth.pop(key, None)
                    self._inodes.pop(key, None)
                    self._tenant_stack.pop(key, None)
                else:
                    if self._inode_mismatch(key, conn) or (path != ":memory:" and not os.path.exists(path)):
                        logger.warning(
                            "memory.db inode changed under pooled connection "
                            "(%s) — reopening against new file",
                            path,
                        )
                        try:
                            conn.close()
                        except Exception as close_exc:
                            logger.warning("db: inode_evict close_failed: %s", close_exc)
                        self._conn_key.pop(conn_id, None)
                        self._pooled_ids.discard(conn_id)
                        self._migrated.discard((path, conn_id))
                        self._pool.pop(key, None)
                        self._depth.pop(key, None)
                        self._inodes.pop(key, None)
                        self._tenant_stack.pop(key, None)
                    else:
                        self._active_by_path_thread.setdefault(pt_key, []).append(effective_tenant)
                        if prev_depth == 0:
                            # Idle connection reuse: bind tenant view outside self._lock.
                            self._tenant_stack[key] = [effective_tenant]
                            bind_conn = conn
                            bind_tenant = effective_tenant
                        else:
                            # Same-tenant re-entrant checkout: keep existing view intact.
                            self._tenant_stack.setdefault(key, []).append(effective_tenant)
                            return conn

            if bind_conn is None:
                # Reuse an idle connection holding the same path (any thread/tenant key).
                for other_key in list(self._pool):
                    if other_key[0] == path and self._depth.get(other_key, 0) == 0:
                        candidate = self._pool.pop(other_key)
                        cand_id = id(candidate)
                        self._conn_key.pop(cand_id, None)
                        cand_inode = self._inodes.pop(other_key, None)
                        self._depth.pop(other_key, None)
                        self._tenant_stack.pop(other_key, None)
                        stale = False
                        try:
                            candidate.execute("SELECT 1")
                        except Exception:
                            stale = True
                        current_inode = self._inode_of(path) if not stale else 0
                        if not stale and (
                            (cand_inode and current_inode and cand_inode != current_inode)
                            or (path != ":memory:" and not os.path.exists(path))
                        ):
                            stale = True
                        if stale:
                            try:
                                candidate.close()
                            except Exception as close_exc:
                                logger.warning("db: stale candidate close_failed: %s", close_exc)
                            self._pooled_ids.discard(cand_id)
                            self._migrated.discard((path, cand_id))
                            continue

                        self._pool[key] = candidate
                        self._pool.move_to_end(key)
                        self._conn_key[cand_id] = key
                        self._depth[key] = 1
                        self._inodes[key] = current_inode or cand_inode or self._inode_of(path)
                        self._tenant_stack[key] = [effective_tenant]
                        self._active_by_path_thread.setdefault(pt_key, []).append(effective_tenant)
                        bind_conn = candidate
                        bind_tenant = effective_tenant
                        break

            if bind_conn is None:
                evicted_conns = self._evict_lru()
                conn = sqlite3.connect(path, timeout=timeout, check_same_thread=False)
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute(f"PRAGMA busy_timeout={int(timeout * 1000)}")
                conn.execute("PRAGMA foreign_keys=ON")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("PRAGMA wal_autocheckpoint=500")
                conn.execute(f"PRAGMA cache_size={_resolve_cache_size()}")
                conn.execute("PRAGMA analysis_limit=400")
                conn.execute("PRAGMA temp_store=MEMORY")
                mmap_bytes = _resolve_mmap_size()
                if mmap_bytes > 0:
                    try:
                        conn.execute(f"PRAGMA mmap_size={int(mmap_bytes)}")
                    except sqlite3.OperationalError as e:
                        logger.debug(
                            "mmap_size=%d not applied for %s: %s",
                            mmap_bytes,
                            path,
                            e,
                        )
                self._pool[key] = conn
                self._pool.move_to_end(key)
                self._depth[key] = 1
                self._inodes[key] = self._inode_of(path)
                conn_id = id(conn)
                self._conn_key[conn_id] = key
                self._pooled_ids.add(conn_id)
                self._tenant_stack[key] = [effective_tenant]
                self._active_by_path_thread.setdefault(pt_key, []).append(effective_tenant)
                bind_conn = conn
                bind_tenant = effective_tenant
                is_new_conn = True
            else:
                is_new_conn = False

        # Optimize/close evicted connections outside self._lock so PRAGMA optimize
        # cannot stall concurrent pool checkouts.
        for evicted_conn in evicted_conns:
            self._optimize_and_close(evicted_conn, "LRU eviction")

        # Run full schema & tenant view DDL outside self._lock; fail closed on view error.
        if is_new_conn:
            try:
                self._ensure_full_schema(bind_conn)
            except Exception:
                self._evict_and_close_conn(key, bind_conn)
                raise
        if not _is_journal_db_path(path):
            try:
                _setup_tenant_view(bind_conn, bind_tenant, fail_closed=True)
            except Exception:
                self._evict_and_close_conn(key, bind_conn)
                raise
        return bind_conn

    def get_readonly(
        self,
        path: str | Path,
        timeout: float = 30.0,
        tenant_id: str | None = None,
    ) -> sqlite3.Connection:
        """Return a true read-only (``mode=ro`` + ``PRAGMA query_only=ON``) pooled connection.

        Stored in ``_ro_pool`` completely separate from writable ``_pool`` so a
        ``query_only=1`` handle can never be returned to a writable caller.
        """
        validated = _validate_db_path(path)
        resolved = str(Path(validated).resolve())
        current_thread = threading.current_thread().ident or 0
        effective_tenant = (
            str(tenant_id).strip()
            if tenant_id is not None and str(tenant_id).strip()
            else "default"
        )
        key = (resolved, current_thread, effective_tenant)
        evicted: list[sqlite3.Connection] = []
        conn: sqlite3.Connection | None = None

        with self._lock:
            existing = self._ro_pool.get(key)
            if existing is not None:
                stale = False
                try:
                    existing.execute("SELECT 1")
                except Exception:
                    stale = True
                if not stale:
                    stored_ino = self._ro_inodes.get(key, 0)
                    cur_ino = self._inode_of(resolved) if stored_ino else 0
                    if (
                        (stored_ino and cur_ino and stored_ino != cur_ino)
                        or not os.path.exists(resolved)
                    ):
                        stale = True
                if stale:
                    # Detach without closing immediately if an outer re-entrant
                    # caller still holds this handle; put_readonly() will close it
                    # once all nested holders return it.
                    stale_depth = self._ro_depth.pop(key, 0)
                    self._ro_pool.pop(key, None)
                    self._ro_conn_key.pop(id(existing), None)
                    self._ro_inodes.pop(key, None)
                    if stale_depth > 0:
                        self._ro_detached_depth[id(existing)] = stale_depth
                        self._ro_detached_conns[id(existing)] = (resolved, existing)
                    else:
                        evicted.append(existing)
                else:
                    self._ro_depth[key] = self._ro_depth.get(key, 0) + 1
                    self._ro_pool.move_to_end(key)
                    conn = existing

            if conn is None:
                # Reuse an idle RO handle for the same (path, tenant) across threads.
                for other_key in list(self._ro_pool.keys()):
                    if (
                        other_key[0] == resolved
                        and other_key[2] == effective_tenant
                        and self._ro_depth.get(other_key, 0) == 0
                    ):
                        cand = self._ro_pool.pop(other_key)
                        cand_ino = self._ro_inodes.pop(other_key, 0)
                        self._ro_conn_key.pop(id(cand), None)
                        self._ro_depth.pop(other_key, None)
                        cand_stale = False
                        try:
                            cand.execute("SELECT 1")
                        except Exception:
                            cand_stale = True
                        cur_ino = self._inode_of(resolved) if not cand_stale else 0
                        if not cand_stale and (
                            (cand_ino and cur_ino and cand_ino != cur_ino)
                            or not os.path.exists(resolved)
                        ):
                            cand_stale = True
                        if cand_stale:
                            evicted.append(cand)
                            continue
                        self._ro_pool[key] = cand
                        self._ro_pool.move_to_end(key)
                        self._ro_conn_key[id(cand)] = key
                        self._ro_depth[key] = 1
                        self._ro_inodes[key] = cur_ino or cand_ino or self._inode_of(resolved)
                        conn = cand
                        break

            if conn is None:
                for cand_key in list(self._ro_pool.keys()):
                    if len(self._pool) + len(self._ro_pool) < self._max_size:
                        break
                    if self._ro_depth.get(cand_key, 0) > 0:
                        continue
                    cand = self._ro_pool.pop(cand_key)
                    self._ro_conn_key.pop(id(cand), None)
                    self._ro_depth.pop(cand_key, None)
                    self._ro_inodes.pop(cand_key, None)
                    evicted.append(cand)

        for old_conn in evicted:
            try:
                old_conn.close()
            except Exception:
                pass

        if conn is not None:
            conn.execute(f"PRAGMA busy_timeout={int(timeout * 1000)}")
            return conn

        ro_uri = f"{Path(resolved).as_uri()}?mode=ro"
        new_conn = sqlite3.connect(ro_uri, uri=True, timeout=timeout, check_same_thread=False)
        try:
            new_conn.execute(f"PRAGMA busy_timeout={int(timeout * 1000)}")
            new_conn.execute(f"PRAGMA cache_size={_resolve_cache_size()}")
            new_conn.execute("PRAGMA temp_store=MEMORY")
            mmap_bytes = _resolve_mmap_size()
            if mmap_bytes > 0:
                try:
                    new_conn.execute(f"PRAGMA mmap_size={int(mmap_bytes)}")
                except sqlite3.OperationalError as e:
                    logger.debug("mmap_size=%d not applied for ro %s: %s", mmap_bytes, resolved, e)
            if not _is_journal_db_path(resolved) and _has_memories_table(new_conn):
                _setup_tenant_view(new_conn, effective_tenant, fail_closed=True)
            new_conn.execute("PRAGMA query_only=ON")
        except Exception:
            try:
                new_conn.close()
            except Exception:
                pass
            raise

        with self._lock:
            self._ro_pool[key] = new_conn
            self._ro_pool.move_to_end(key)
            self._ro_conn_key[id(new_conn)] = key
            self._ro_depth[key] = 1
            self._ro_inodes[key] = self._inode_of(resolved)
        return new_conn

    def put_readonly(self, conn: sqlite3.Connection) -> None:
        """Return a read-only connection to ``_ro_pool`` without commit or optimize."""
        conn_id = id(conn)
        close_now = False
        with self._lock:
            key = self._ro_conn_key.get(conn_id)
            if key is not None and self._ro_pool.get(key) is conn:
                d = self._ro_depth.get(key, 0)
                if d > 1:
                    self._ro_depth[key] = d - 1
                else:
                    self._ro_depth[key] = 0
            else:
                dd = self._ro_detached_depth.get(conn_id, 0)
                if dd > 1:
                    self._ro_detached_depth[conn_id] = dd - 1
                else:
                    self._ro_detached_depth.pop(conn_id, None)
                    self._ro_detached_conns.pop(conn_id, None)
                    close_now = True
        if close_now:
            try:
                conn.close()
            except Exception:
                pass

    def put(self, conn: AnyConnection) -> None:
        """Return a pooled connection for reuse. Resets tenant view outside lock on idle return."""
        conn_id = id(conn)
        reset_key: tuple[str, int, str] | None = None
        reset_inode: int = 0
        with self._lock:
            key = self._conn_key.get(conn_id)
            if key is not None and self._pool.get(key) is conn:
                d = self._depth.get(key, 0)
                self._pop_active_tenant_locked((key[0], key[1]), key[2])
                if d > 1:
                    self._depth[key] = d - 1
                    stack = self._tenant_stack.get(key)
                    if stack:
                        stack.pop()
                    return
                # Detach from pool while resetting tenant view outside self._lock
                # so no other thread can observe a stale tenant binding.
                self._pool.pop(key, None)
                self._conn_key.pop(conn_id, None)
                self._depth.pop(key, None)
                self._tenant_stack.pop(key, None)
                reset_inode = self._inodes.pop(key, 0)
                reset_key = key
            else:
                key = None
            if conn_id not in self._pooled_ids:
                try:
                    conn.close()
                except Exception as close_exc:
                    logger.warning("db: connection non_pooled_close_failed during put: %s", close_exc)
                if reset_key is not None:
                    self._migrated.discard((reset_key[0], conn_id))
                return

        if reset_key is None:
            return

        try:
            conn.execute("SELECT 1")
        except Exception as stale_exc:
            logger.warning("db: connection stale_detected during pool put, closing: %s", stale_exc)
            self._evict_and_close_conn(reset_key, conn)
            return

        # Reset tenant view/context before the connection becomes idle;
        # evict and close on failure so a stale tenant binding can never leak.
        if not _is_journal_db_path(reset_key[0]):
            try:
                _setup_tenant_view(conn, "default", fail_closed=True)
            except Exception as reset_exc:
                logger.error(
                    "db: tenant view reset failed during put for %s — evicting connection: %s",
                    reset_key[0],
                    reset_exc,
                )
                self._evict_and_close_conn(reset_key, conn)
                return

        with self._lock:
            if (
                reset_key in self._pool
                or len(self._pool) >= self._max_size
                or not isinstance(conn, sqlite3.Connection)
            ):
                # Slot already replaced or pool full: close cleanly.
                self._conn_key.pop(conn_id, None)
                self._pooled_ids.discard(conn_id)
                self._migrated.discard((reset_key[0], conn_id))
                close_rejected = True
            else:
                close_rejected = False
                self._pool[reset_key] = conn
                self._pool.move_to_end(reset_key)
                self._conn_key[conn_id] = reset_key
                self._depth[reset_key] = 0
                self._inodes[reset_key] = reset_inode or self._inode_of(reset_key[0])
        if close_rejected:
            self._optimize_and_close(conn, "returning reset conn")

    def close(self, path: str) -> None:
        """Close and remove the pooled connection for *path*."""
        to_close: list[sqlite3.Connection] = []
        ro_to_close: list[sqlite3.Connection] = []
        resolved_path = str(Path(path).resolve()) if path != ":memory:" else path
        with self._lock:
            for key in list(self._pool):
                if key[0] == path:
                    conn = self._pool.pop(key)
                    conn_id = id(conn)
                    self._conn_key.pop(conn_id, None)
                    self._pooled_ids.discard(conn_id)
                    self._migrated.discard((key[0], conn_id))
                    self._depth.pop(key, None)
                    self._inodes.pop(key, None)
                    self._tenant_stack.pop(key, None)
                    to_close.append(conn)
            for key in list(self._tenant_stack):
                if key[0] == path:
                    self._tenant_stack.pop(key, None)
            for pt_key in list(self._active_by_path_thread):
                if pt_key[0] == path:
                    self._active_by_path_thread.pop(pt_key, None)
            for rkey in list(self._ro_pool):
                if rkey[0] == resolved_path or rkey[0] == path:
                    rconn = self._ro_pool.pop(rkey)
                    self._ro_conn_key.pop(id(rconn), None)
                    self._ro_depth.pop(rkey, None)
                    self._ro_inodes.pop(rkey, None)
                    ro_to_close.append(rconn)
            for d_id, (d_path, d_conn) in list(self._ro_detached_conns.items()):
                if d_path == resolved_path or d_path == path:
                    self._ro_detached_conns.pop(d_id, None)
                    self._ro_detached_depth.pop(d_id, None)
                    ro_to_close.append(d_conn)
        for conn in to_close:
            self._optimize_and_close(conn, "clear_by_path")
        for rconn in ro_to_close:
            try:
                rconn.close()
            except Exception:
                pass

    def close_all(self) -> None:
        """Close every pooled connection."""
        with self._lock:
            to_close = list(self._pool.values())
            ro_to_close = list(self._ro_pool.values()) + [
                d_conn for _d_path, d_conn in self._ro_detached_conns.values()
            ]
            self._pool.clear()
            self._conn_key.clear()
            self._pooled_ids.clear()
            self._migrated.clear()
            self._depth.clear()
            self._inodes.clear()
            self._tenant_stack.clear()
            self._active_by_path_thread.clear()
            self._ro_pool.clear()
            self._ro_conn_key.clear()
            self._ro_depth.clear()
            self._ro_detached_depth.clear()
            self._ro_detached_conns.clear()
            self._ro_inodes.clear()
        for conn in to_close:
            self._optimize_and_close(conn, "close_all")
        for rconn in ro_to_close:
            try:
                rconn.close()
            except Exception:
                pass
        self._close_journal_conns()

    def get_state(self) -> dict:
        """Return a snapshot of pool state for monitoring."""
        with self._lock:
            active = sum(1 for depth in self._depth.values() if depth > 0)
            idle = len(self._pool) - active
            ro_pool_active = sum(1 for depth in self._ro_depth.values() if depth > 0)
            ro_idle = len(self._ro_pool) - ro_pool_active
            ro_active = ro_pool_active + len(self._ro_detached_depth)
            return {
                "active": active + ro_active,
                "idle": idle + ro_idle,
                "max_size": self._max_size,
            }

    def get_depth(self, conn: AnyConnection) -> int:
        """Return current checkout depth for a connection."""
        with self._lock:
            key = self._conn_key.get(id(conn))
            if key is not None and self._pool.get(key) is conn:
                return self._depth.get(key, 0)
            return 0

    @property
    def _lru(self) -> Any:
        """Read/remove compatibility view backed by the O(1) OrderedDict pool."""
        pool = self

        class _PoolLruView:
            def __len__(self) -> int:
                return len(pool._pool)

            def __iter__(self) -> Iterator[tuple[str, int, str]]:
                return iter(pool._pool)

            def __contains__(self, key: object) -> bool:
                return key in pool._pool

            def remove(self, key: tuple[str, int, str]) -> None:
                with pool._lock:
                    if key not in pool._pool:
                        raise ValueError(f"{key!r} not in pool LRU")
                    conn = pool._pool.pop(key)
                    conn_id = id(conn)
                    pool._conn_key.pop(conn_id, None)
                    pool._pooled_ids.discard(conn_id)
                    pool._migrated.discard((key[0], conn_id))
                    pool._depth.pop(key, None)
                    pool._inodes.pop(key, None)
                    pool._tenant_stack.pop(key, None)
                    pool._pop_active_tenant_locked((key[0], key[1]), key[2])
                pool._optimize_and_close(conn, "_PoolLruView.remove")

        return _PoolLruView()


connection_pool = _ConnectionPool()


def _resolve_mmap_size() -> int:
    """Return the configured mmap_size in bytes (0 disables mmap).

    S4.1 (2026-06-23): pulled from MemoryConfig.mmap_size.
    S4.9 safety: if the configured value is larger than the
    system's available virtual memory, the OS may either succeed
    (overcommit) or refuse the mmap call. We don't try to detect
    this in advance (the host's available memory is hard to
    measure portably) — we just trust the operator. A misconfigured
    large value will surface as a failed PRAGMA which is logged
    by ``open_db``.

    Note: we read the env var directly here to avoid importing
    ``config.py`` from ``db.py`` (circular-import risk in the
    6-module refactor — ``config.py`` imports nothing from
    ``db`` but historically the chain broke).
    """
    import os

    raw = os.environ.get("MEMORY_SQLITE_MMAP_SIZE", "268435456")
    try:
        return int(raw)
    except ValueError:
        return 268_435_456  # 256 MiB safe default


_startup_checkpoint_lock = threading.Lock()
_STARTUP_CHECKPOINT_DONE: bool = False


class PoolExhaustedError(Exception):
    """Raised when every pooled connection is active (depth > 0).

    P0-3 fix (2026-06-22): previously the pool would close the
    least-recently-used conn regardless of whether the caller was still
    using it.  Now we skip active conns during LRU eviction; if every
    conn is active, we fail fast with this error rather than silently
    corrupting the caller's transaction.
    """


def wal_checkpoint_idle(db_path: Path, wal_size_threshold_mb: float = 10.0) -> dict:
    """Run ``PRAGMA wal_checkpoint(PASSIVE)`` when the WAL exceeds *wal_size_threshold_mb*.

    PASSIVE checkpoint writes dirty pages from the WAL into the main DB
    file without acquiring a write lock — safe under concurrent readers
    and writers.  Called from:
      1. ``open_db()`` on first invocation per process (startup),
      2. ``memory_compact`` (post-rebuild).

    Returns a dict with checkpoint status.  ``status`` is one of
    ``"skipped"``, ``"done"``, or ``"error"``; the actual state is
    reported in ``reason`` (for ``"skipped"`` cases) so callers can
    distinguish an expected no-op (WAL below threshold) from an
    anomalous one (missing parent, ":memory:" path, etc.).  ``ok``
    mirrors the old contract: ``True`` for expected skips and
    successful checkpoints, ``False`` for busy checkpoints, errors,
    and anomalous skip conditions (missing parent dir, missing db).
    """
    db_path = Path(db_path)
    if not db_path.name or str(db_path) == ":memory:":
        return {
            "status": "skipped",
            "ok": True,
            "reason": "in_memory_db",
            "wal_size_mb": 0.0,
            "threshold_mb": wal_size_threshold_mb,
        }
    if not db_path.parent or not db_path.parent.exists():
        return {
            "status": "skipped",
            "ok": True,
            "reason": "parent_dir_missing",
            "wal_size_mb": 0.0,
            "threshold_mb": wal_size_threshold_mb,
        }
    wal_path = db_path.parent / (db_path.name + "-wal")
    wal_size_mb = 0.0
    if wal_path.exists():
        try:
            wal_size_mb = wal_path.stat().st_size / (1024 * 1024)
        except OSError as exc:
            logger.debug("db: wal stat_failed %s: %s", wal_path, exc)
            wal_size_mb = 0.0
    if wal_size_mb < wal_size_threshold_mb:
        return {
            "status": "skipped",
            "ok": True,
            "reason": "wal_below_threshold",
            "wal_size_mb": round(wal_size_mb, 2),
            "threshold_mb": wal_size_threshold_mb,
        }
    conn = None
    try:
        conn = sqlite3.connect(str(db_path), timeout=30.0)
        conn.execute("PRAGMA busy_timeout = 30000;")
        row = conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        if row and len(row) >= 4:
            busy, log_pages, ckpt_pages, wal_pages = row[0], row[1], row[2], row[3]
        elif row:
            busy = row[0] if row else 0
            log_pages = ckpt_pages = wal_pages = 0
        else:
            busy = log_pages = ckpt_pages = wal_pages = 0
        return {
            "status": "done",
            "ok": busy == 0,
            "busy": bool(busy),
            "log_pages": log_pages,
            "checkpointed_pages": ckpt_pages,
            "wal_pages": wal_pages,
            "wal_size_mb": round(wal_size_mb, 2),
            "threshold_mb": wal_size_threshold_mb,
        }
    except Exception as e:
        return {
            "status": "error",
            "ok": False,
            "error": str(e),
            "wal_size_mb": round(wal_size_mb, 2),
        }
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                logger.warning(
                    "Failed to close connection in wal_checkpoint_idle finally"
                )
                pass


def _maybe_checkpoint_on_startup(path: Path) -> None:
    """One-shot PASSIVE checkpoint on first ``open_db()`` call per process.

    Runs only once (guarded by ``_STARTUP_CHECKPOINT_DONE``) and only
    when ``MEMORY_WAL_CHECKPOINT_STARTUP=1`` env var is set.
    Errors are swallowed — startup must never fail because of a checkpoint.
    """

    global _STARTUP_CHECKPOINT_DONE
    # Resolve the config flag *before* claiming the one-shot so that
    # workers whose config has wal_checkpoint_startup=False don't
    # accidentally mark the global as "done" and skip later processes'
    # checkpoints. This was the bug classified as H3 in the audit:
    # the previous code set _STARTUP_CHECKPOINT_DONE outside the
    # config check, causing one process to silently disarm the
    # checkpoint for the entire daemon lifecycle.
    from infra._lazy_imports import get_config

    if not get_config().wal_checkpoint_startup:
        return
    with _startup_checkpoint_lock:
        if _STARTUP_CHECKPOINT_DONE:
            return
        _STARTUP_CHECKPOINT_DONE = True
    try:
        result = wal_checkpoint_idle(path, wal_size_threshold_mb=10.0)
        if result.get("status") != "skipped":
            logging.getLogger(__name__).info("startup WAL checkpoint: %s", result)
    except Exception:
        logger.warning("db: wal checkpoint_startup_failed")
        pass


def get_db_connection(
    db_path: str | Path,
    timeout: float = 10.0,
    tenant_id: str | None = None,
) -> Any:
    """Get a connection from the pool for *db_path*.

    Returns the connection object; the caller is responsible for
    calling ``safe_close_db()`` when done.

    Resolves tenant_id from *tenant_id* or agent context (never conflating
    agent_id with tenant_id) and passes it to the pool so tenant_memories
    filters correctly.
    """
    from infra._lazy_imports import connection_pool
    from infra.tenant_query import resolve_tenant_id

    validated_path = _validate_db_path(db_path)
    resolved_tenant = resolve_tenant_id(None, tenant_id)
    return connection_pool.get(validated_path, timeout=timeout, tenant_id=resolved_tenant)


def safe_close_db(conn: AnyConnection, *, should_commit: bool = True) -> None:
    """Commit or rollback, then close or return to pool. Never raises.

    ...

    Phase 4 (2026-06-11): ``should_commit`` parameter.  When False
    (exception is active), rollback instead of commit to avoid
    committing partial/corrupted writes.

    NOTE: catches Exception, NOT BaseException, so that KeyboardInterrupt
    and SystemExit propagate rather than being silently swallowed during
    shutdown.
    """
    try:
        depth = connection_pool.get_depth(conn)
        if depth <= 1:
            try:
                if should_commit:
                    conn.commit()
                else:
                    conn.rollback()
            except Exception:
                logger.warning("db: commit_or_rollback_failed in safe_close_db")
                pass
        connection_pool.put(conn)
    except Exception:
        logger.warning("db: pool_return_failed in safe_close_db")
        pass


@contextmanager
def open_db(
    path: Path,
    timeout: float = 30.0,
    row_factory: Optional[Any] = None,
    pooled: bool = True,
    write: bool = True,
    tenant_id: str | None = None,
) -> Iterator[AnyConnection]:
    """Open a sqlite3 connection as a context manager with sane defaults.

    ...
    """
    from infra.db_migrations import run_schema_setup
    from contextlib import nullcontext



    path = Path(_validate_db_path(path))
    if write and str(path) != ":memory:":
        try:
            if not path.exists():
                path.touch(mode=0o600)
            elif path.stat().st_mode & 0o777 != 0o600:
                path.chmod(0o600)
        except OSError:
            logger.debug("Could not set permissions on %s", path)
        except Exception as exc:
            logger.warning("Unexpected error on %s: %s", path, exc)
    if write:
        from infra.db_write_queue import sqlite_write_queue

        conn = cast(AnyConnection, sqlite_write_queue.start_session(path))
        exc_info = None
        try:
            if row_factory is not None:
                conn.row_factory = row_factory
            if path.name == "journal.db":
                from infra.write_journal import _ensure_journal_schema_on_conn

                _ensure_journal_schema_on_conn(conn)
            else:
                run_schema_setup(conn)
            # Run saga crash recovery once per process (per DB path).
            # gated: see _saga_recovery_paths docstring above.
            recovery_key = str(path.resolve()) if str(path) != ":memory:" else ":memory:"
            with _saga_recovery_lock:
                run_recovery = recovery_key not in _saga_recovery_paths
                if run_recovery:
                    _saga_recovery_paths.add(recovery_key)
            if run_recovery and path.name != "journal.db":
                try:
                    from infra.saga import recover_incomplete_sagas
                    n = recover_incomplete_sagas(conn)
                    if n:
                        logger.info("saga recovery: recovered %d incomplete sagas", n)
                except Exception:
                    pass  # non-fatal: saga_log table may not exist yet
            if not _is_journal_db_path(path):
                t_id = tenant_id or "default"
                _setup_tenant_view(conn, t_id)
            yield conn
        except BaseException as exc:
            exc_info = exc
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        else:
            try:
                conn.commit()
            except Exception:
                pass
        finally:
            try:
                conn.close()
            except Exception:
                pass
        return

    # Write path returns above; only read-only reaches here.
    # For file-backed DBs, open a true read-only connection (mode=ro URI +
    # PRAGMA query_only=ON) with zero chmod, zero write DDL, zero commit,
    # and zero PRAGMA optimize. Read-only pooled connections live in a
    # separate _ro_pool so query_only=1 handles never mix with writable ones.
    if str(path) != ":memory:":
        if pooled:
            conn = connection_pool.get_readonly(str(path), timeout=timeout, tenant_id=tenant_id)
            original_row_factory = conn.row_factory
            try:
                if row_factory is not None:
                    conn.row_factory = row_factory
                yield conn
            finally:
                conn.row_factory = original_row_factory
                connection_pool.put_readonly(conn)
            return
        ro_uri = f"{path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(ro_uri, uri=True, timeout=timeout)
        try:
            conn.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)};")
            conn.execute(f"PRAGMA cache_size={_resolve_cache_size()}")
            conn.execute("PRAGMA temp_store=MEMORY")
            _mmap = _resolve_mmap_size()
            if _mmap > 0:
                try:
                    conn.execute(f"PRAGMA mmap_size={int(_mmap)}")
                except sqlite3.OperationalError as e:
                    logging.getLogger(__name__).debug(
                        f"mmap_size={_mmap} not applied on {path}: {e}"
                    )
            if not _is_journal_db_path(path) and _has_memories_table(conn):
                t_id = tenant_id or "default"
                _setup_tenant_view(conn, t_id, fail_closed=True)
            conn.execute("PRAGMA query_only=ON")
            if row_factory is not None:
                conn.row_factory = row_factory
            yield conn
        finally:
            try:
                conn.close()
            except Exception:
                pass
        return

    with nullcontext():
        conn = sqlite3.connect(":memory:", timeout=timeout)
        try:
            conn.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)};")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA temp_store=MEMORY")
            if row_factory is not None:
                conn.row_factory = row_factory
            run_schema_setup(conn)
            _setup_tenant_view(conn, tenant_id or "default")
            conn.execute("PRAGMA query_only=ON")
            yield conn
        finally:
            try:
                conn.close()
            except Exception:
                pass


def count_rows(db_dir: Path) -> int:
    """Return the row count of ``db_dir/memory.db``, or -1 on any error.

    M4 fix: replaces the private ``_row_count`` helper that lived in
    memory_mcp.py. Used by the smart-routing layer to choose between the
    local and global memory DBs without having to duplicate the
    connect/close dance.

    Args:
        db_dir: Directory containing ``memory.db``.

    Returns:
        Row count as int, or -1 if the DB is missing or unreadable.
    """
    db = Path(db_dir) / "memory.db"
    if not db.exists():
        return -1
    try:
        with open_db(db, timeout=5.0) as conn:
            row = conn.execute("SELECT COUNT(*) FROM memories").fetchone()
            n = row[0] if row is not None else 0
            return n
    except Exception:
        logger.warning("db: row_count_failed in %s", db)
        return -1


# Thread-local state to prevent deadlock during save/telemetry operations
_local_state = threading.local()
