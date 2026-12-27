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
import sys
import threading
import weakref

logger = logging.getLogger(__name__)
from collections import OrderedDict
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional, Union, cast

from infra.db_write_queue import (
    ProxyConnection,
    _NON_TXN_START_KEYWORDS,
    _leading_sql_keyword,
)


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

    If this thread currently holds checked-out writable pooled connections
    whose ``tenant_memories`` view mode differs from *enabled*, swap their view
    DDL immediately so callers that toggle ``include_global`` after
    ``connection_pool.get()`` (e.g. ``search/orchestrator.py``) never read a
    stale view mode.
    """
    new_val = bool(enabled)
    old_val = bool(getattr(_tenant_local, "include_global", False))
    _tenant_local.include_global = new_val
    active_map: dict[int, tuple[Any, Any, list[str]]] | None = getattr(
        _tenant_local, "active_pool_conns", None
    )
    if not active_map:
        return
    cur_tid = threading.current_thread().ident or 0
    for conn_id, (pool_ref, active_conn, t_stack) in list(active_map.items()):
        is_live, owner_tenant, view_state = pool_ref._get_checked_out_state(
            conn_id, active_conn, cur_tid
        )
        if not is_live:
            active_map.pop(conn_id, None)
            continue
        saved_ig: bool | None = view_state[1] if view_state is not None else None
        if saved_ig is new_val:
            continue
        cur_tenant = t_stack[-1] if t_stack else (owner_tenant or "default")
        was_in_txn = bool(getattr(active_conn, "in_transaction", False))
        try:
            cur_sv = _get_schema_versions(active_conn)
            post_sv = pool_ref._bind_tenant_view_from_pool(
                active_conn,
                cur_tenant,
                cur_sv,
                view_only=(view_state is not None),
            )
            if was_in_txn or post_sv is None:
                # Fail closed: never leave cached view metadata across an open
                # transaction whose ROLLBACK could revert the temp view DDL.
                pool_ref._clear_view_state(conn_id)
            else:
                pool_ref._set_view_state(
                    conn_id, (cur_tenant, new_val, post_sv[0], post_sv[1])
                )
        except sqlite3.ProgrammingError as exc:
            if "closed" in str(exc).lower():
                pool_ref._clear_view_state(conn_id)
                active_map.pop(conn_id, None)
            else:
                _tenant_local.include_global = old_val
                pool_ref._clear_view_state(conn_id)
                raise
        except Exception:
            _tenant_local.include_global = old_val
            pool_ref._clear_view_state(conn_id)
            raise


def _register_thread_pool_conn(pool: Any, conn: AnyConnection, tenant_id: str) -> None:
    """Track a checked-out pooled connection on the current thread."""
    active_map: dict[int, tuple[Any, Any, list[str]]] | None = getattr(
        _tenant_local, "active_pool_conns", None
    )
    if active_map is None:
        active_map = {}
        _tenant_local.active_pool_conns = active_map
    conn_id = id(conn)
    existing = active_map.get(conn_id)
    if existing is not None and existing[1] is conn:
        existing[2].append(tenant_id)
    else:
        active_map[conn_id] = (pool, conn, [tenant_id])


def _unregister_thread_pool_conn(conn: AnyConnection, *, full: bool = False) -> None:
    """Remove a returned pooled connection from thread-local tracking."""
    active_map: dict[int, tuple[Any, Any, list[str]]] | None = getattr(
        _tenant_local, "active_pool_conns", None
    )
    if not active_map:
        return
    conn_id = id(conn)
    existing = active_map.get(conn_id)
    if existing is None or existing[1] is not conn:
        return
    if full or len(existing[2]) <= 1:
        active_map.pop(conn_id, None)
    else:
        existing[2].pop()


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


def _stat_inode_and_exists(path: str) -> tuple[bool, int]:
    """Return ``(exists, st_ino)`` using a single ``os.stat`` syscall."""
    if path == ":memory:":
        return True, 0
    try:
        return True, os.stat(path).st_ino
    except OSError:
        return False, 0


def _get_schema_versions(conn: Any) -> tuple[int, int] | None:
    """Return ``(PRAGMA schema_version, PRAGMA temp.schema_version)`` or ``None`` (fail-closed)."""
    try:
        main_row = conn.execute("PRAGMA schema_version").fetchone()
        temp_row = conn.execute("PRAGMA temp.schema_version").fetchone()
        if (
            main_row is None
            or main_row[0] is None
            or temp_row is None
            or temp_row[0] is None
        ):
            return None
        return (int(main_row[0]), int(temp_row[0]))
    except Exception:
        return None


_GUARDED_TENANT_TABLES: tuple[str, ...] = (
    "memories",
    "kg_facts",
    "kg_entities",
    "kg_edges",
    "sessions",
    "belief_assertions",
)
_GUARDED_TABLES_PLACEHOLDERS = ",".join("?" for _ in _GUARDED_TENANT_TABLES)
_GUARDED_TABLES_QUERY = (
    f"SELECT name FROM sqlite_master WHERE type='table' AND name IN ({_GUARDED_TABLES_PLACEHOLDERS})"
)
_TENANT_MEMORIES_UPDATE_COLS = ", ".join(f"NEW.{c}" for c in _MEMORIES_COLUMNS)
_TENANT_MEMORIES_UPDATE_COL_LIST = ", ".join(_MEMORIES_COLUMNS)
_TENANT_MEMORIES_UPDATE_SQL = (
    f"CREATE TEMP TRIGGER _tenant_memories_update "
    f"INSTEAD OF UPDATE ON tenant_memories BEGIN "
    f"UPDATE memories SET "
    f"({_TENANT_MEMORIES_UPDATE_COL_LIST}) = (SELECT {_TENANT_MEMORIES_UPDATE_COLS}) "
    f"WHERE id = OLD.id; END"
)
_GUARD_TENANT_TRIGGER_SQL: tuple[tuple[str, str, str, str, str], ...] = tuple(
    (
        tbl,
        f"_guard_tenant_insert_{tbl}",
        f"_guard_tenant_update_{tbl}",
        (
            f"CREATE TEMP TRIGGER IF NOT EXISTS _guard_tenant_insert_{tbl} "
            f"BEFORE INSERT ON {tbl} FOR EACH ROW "
            f"WHEN NEW.tenant_id IS NULL OR NEW.tenant_id = '' "
            f"BEGIN SELECT RAISE(ABORT, 'tenant_id isolation violation'); END;"
        ),
        (
            f"CREATE TEMP TRIGGER IF NOT EXISTS _guard_tenant_update_{tbl} "
            f"BEFORE UPDATE ON {tbl} FOR EACH ROW "
            f"WHEN NEW.tenant_id IS NULL OR NEW.tenant_id = '' "
            f"BEGIN SELECT RAISE(ABORT, 'tenant_id isolation violation'); END;"
        ),
    )
    for tbl in _GUARDED_TENANT_TABLES
)

# Thread-local binding context passed from _ConnectionPool.get()/put() into
# _setup_tenant_view() without altering _setup_tenant_view's public signature.
# Keeps tenant cells pool-owned (no module-global id(conn) registry) and avoids
# redundant PRAGMA schema_version queries on zero-DDL switches.
_POOL_BIND_LOCAL = threading.local()
_UNSET_SV = object()


def _fast_tenant_switch_enabled() -> bool:
    """Return True unless ``MEMORY_POOL_FAST_TENANT_SWITCH`` disables zero-DDL switching."""
    raw = os.environ.get("MEMORY_POOL_FAST_TENANT_SWITCH", "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _verify_tenant_view_objects(
    conn: Any,
    expected_triggers: frozenset[str],
    expected_tables: frozenset[str],
) -> bool:
    """Return True iff temp view, all guard triggers, and guarded table set match."""
    try:
        view_row = conn.execute(
            "SELECT 1 FROM sqlite_temp_master WHERE type='view' AND name='tenant_memories'"
        ).fetchone()
        if view_row is None:
            return False
        existing_triggers = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_temp_master WHERE type='trigger'"
            ).fetchall()
        }
        if not expected_triggers.issubset(existing_triggers):
            return False
        existing_tables = {
            r[0]
            for r in conn.execute(
                _GUARDED_TABLES_QUERY,
                _GUARDED_TENANT_TABLES,
            ).fetchall()
        }
        if existing_tables != expected_tables:
            return False
        return True
    except Exception:
        return False


def _setup_tenant_view(
    conn: Any,
    tenant_id: str,
    *,
    fail_closed: bool | None = None,
    _from_pool: bool = False,
    view_only: bool | None = None,
) -> tuple[int, int] | None:
    """Register tenant_id() UDF and create the tenant_memories view.

    Creates an INSTEAD OF UPDATE trigger so that helpers like
    ``_crdt_bump_version`` and ``_enrich_context`` can write through
    the view transparently (SQLite views are not directly writable).

    For pooled connections (``_from_pool=True``) with
    ``MEMORY_POOL_FAST_TENANT_SWITCH`` enabled (default ``"1"``), subsequent
    tenant switches update a pool-owned per-connection mutable cell in-place
    with zero DDL once the view and temp triggers are verified intact against
    ``(PRAGMA schema_version, PRAGMA temp.schema_version)`` and object identity
    (``stored_conn is conn``). Any temp schema change or missing object fails
    closed and runs a full DDL rebuild.

    When ``view_only=True`` (or omitted while ``_bind_tenant_view_from_pool``
    sets ``view_only=True`` on ``_POOL_BIND_LOCAL``) and ``include_global``
    changed on a pooled connection with ``MEMORY_POOL_FAST_TENANT_SWITCH``
    enabled, the swap skips ``_GUARDED_TABLES_QUERY`` and ``_guard_tenant_*``
    trigger DDL only if the exact ``(saved_main_sv, saved_temp_sv)`` tuple
    matches before the swap and ``main.schema_version`` remains unchanged
    (``post_sv[0] == saved_main_sv``) after the swap. If ``view_only=False``
    (explicitly or via ``_POOL_BIND_LOCAL``), either schema version diverges,
    ``post_sv`` is ``None``, or the swap raises, it clears the cached cell
    (when failing closed on drift/error) and falls back to a full guard-trigger
    rebuild.

    The view respects thread-local ``set_include_global()``: when enabled,
    it returns the active tenant's memories plus global (``'default'``)
    memories, never another tenant's private rows.

    Returns the post-call ``(main_schema_version, temp_schema_version)`` tuple
    when available on the pooled fast-switch path (else ``None``).
    """
    conn_id = id(conn) if _from_pool else 0
    bind_ctx = getattr(_POOL_BIND_LOCAL, "active", None) if _from_pool else None
    active_pool = bind_ctx[0] if bind_ctx is not None else None
    supplied_sv: Any = bind_ctx[1] if bind_ctx is not None else _UNSET_SV
    pool_view_only = bool(bind_ctx[2]) if bind_ctx is not None else False
    use_view_only = bool(view_only) if view_only is not None else pool_view_only

    if not _from_pool:
        _pool_ref = globals().get("connection_pool")
        if _pool_ref is not None:
            _pool_ref.invalidate_view_state(conn)

    effective_tenant = str(tenant_id or "default")
    cur_ig = get_include_global()
    should_fail_closed = (
        fail_closed
        if fail_closed is not None
        else (os.environ.get("MEMORY_AUTH_MODE", "").strip().lower() == "closed")
    )
    fast_enabled = (
        _fast_tenant_switch_enabled()
        if (_from_pool and active_pool is not None)
        else False
    )
    if fast_enabled and active_pool is not None:
        entry = active_pool._get_tenant_cell(conn_id)
        if entry is not None:
            (
                stored_conn,
                cell,
                saved_main_sv,
                saved_temp_sv,
                expected_triggers,
                expected_tables,
                saved_ig,
            ) = entry
            if stored_conn is conn:
                cur_sv = (
                    _get_schema_versions(conn)
                    if supplied_sv is _UNSET_SV
                    else supplied_sv
                )
                if cur_ig == saved_ig:
                    if cur_sv is not None:
                        if cur_sv == (saved_main_sv, saved_temp_sv):
                            cell[0] = effective_tenant
                            if bind_ctx is not None:
                                _POOL_BIND_LOCAL.post_sv = cur_sv
                            return cur_sv
                        if (
                            cur_sv[1] == saved_temp_sv
                            and cur_sv[0] != saved_main_sv
                            and _verify_tenant_view_objects(
                                conn, expected_triggers, expected_tables
                            )
                        ):
                            cell[0] = effective_tenant
                            active_pool._set_tenant_cell(
                                conn_id,
                                (
                                    conn,
                                    cell,
                                    cur_sv[0],
                                    cur_sv[1],
                                    expected_triggers,
                                    expected_tables,
                                    saved_ig,
                                ),
                                expected_entry=entry,
                            )
                            if bind_ctx is not None:
                                _POOL_BIND_LOCAL.post_sv = cur_sv
                            return cur_sv
                elif (
                    use_view_only
                    and cur_sv is not None
                    and cur_sv == (saved_main_sv, saved_temp_sv)
                ):
                    # W5-A view_only fast path: guard triggers and UDFs are
                    # already verified for (saved_main_sv, saved_temp_sv), so
                    # toggling include_global only swaps the temp view and its
                    # INSTEAD OF UPDATE trigger (skipping _GUARDED_TABLES_QUERY
                    # and all _guard_tenant_* trigger DDLs).
                    try:
                        cell[0] = effective_tenant
                        conn.execute("DROP VIEW IF EXISTS tenant_memories")
                        if _from_pool and not cur_ig:
                            conn.execute(
                                "CREATE TEMP VIEW tenant_memories AS "
                                "SELECT * FROM memories "
                                "WHERE tenant_id = tenant_id()"
                            )
                        else:
                            conn.execute(
                                "CREATE TEMP VIEW tenant_memories AS "
                                "SELECT * FROM memories "
                                "WHERE tenant_id IN (tenant_id(), tenant_id_global())"
                            )
                        conn.execute(_TENANT_MEMORIES_UPDATE_SQL)
                        post_sv = _get_schema_versions(conn)
                        if post_sv is None:
                            active_pool._clear_tenant_cell(conn_id)
                            if bind_ctx is not None:
                                _POOL_BIND_LOCAL.post_sv = None
                            return None
                        if post_sv[0] == saved_main_sv:
                            active_pool._set_tenant_cell(
                                conn_id,
                                (
                                    conn,
                                    cell,
                                    post_sv[0],
                                    post_sv[1],
                                    expected_triggers,
                                    expected_tables,
                                    cur_ig,
                                ),
                                expected_entry=entry,
                            )
                            if bind_ctx is not None:
                                _POOL_BIND_LOCAL.post_sv = post_sv
                            return post_sv
                        # Concurrent main.schema_version drift between cur_sv
                        # capture and post_sv read: clear the stale cell and
                        # fall through to the full rebuild path below so newly
                        # added guarded tables receive _guard_tenant_* triggers.
                        active_pool._clear_tenant_cell(conn_id)
                        logger.debug(
                            "_setup_tenant_view view_only detected concurrent "
                            "main schema drift (%s -> %s); falling back to full rebuild",
                            saved_main_sv,
                            post_sv[0],
                        )
                    except Exception as exc:
                        active_pool._clear_tenant_cell(conn_id)
                        logger.warning(
                            "_setup_tenant_view view_only swap failed for tenant=%s on %s: %s",
                            effective_tenant,
                            type(conn).__name__,
                            exc,
                        )
                        if should_fail_closed:
                            raise
                        return None
            else:
                active_pool._clear_tenant_cell(conn_id)
    try:
        cell = [effective_tenant]
        # SQLITE_DETERMINISTIC lets SQLite evaluate each 0-arg UDF once per
        # statement execution (guarded by bytecode Once, reset on sqlite3_reset)
        # instead of per row, and enables index seeks on the equality/IN predicate.
        conn.create_function(
            "tenant_id", 0, lambda _c=cell: _c[0], deterministic=True
        )
        conn.create_function(
            "is_global", 0, lambda: int(get_include_global()), deterministic=True
        )
        conn.create_function(
            "tenant_id_global",
            0,
            lambda _c=cell: "default" if get_include_global() else _c[0],
            deterministic=True,
        )
        conn.execute("DROP VIEW IF EXISTS tenant_memories")
        # Gate the equality view strictly to writable pooled connections
        # (_from_pool=True and include_global=False) so SQLite streams ORDER BY
        # updated_at DESC directly off idx_memories_tenant_updated with zero
        # TEMP B-TREE. Keep IN (tenant_id(), tenant_id_global()) for pooled
        # include_global=True (never UNION ALL inside the view, which measured
        # 8.42 ms/q on 50k rows) and for raw, unpooled, :memory:,
        # db_write_queue, and query_only get_readonly() handles so live
        # set_include_global() toggles remain effective on untracked connections.
        if _from_pool and not cur_ig:
            conn.execute(
                "CREATE TEMP VIEW tenant_memories AS "
                "SELECT * FROM memories "
                "WHERE tenant_id = tenant_id()"
            )
        else:
            conn.execute(
                "CREATE TEMP VIEW tenant_memories AS "
                "SELECT * FROM memories "
                "WHERE tenant_id IN (tenant_id(), tenant_id_global())"
            )
        # INSTEAD OF UPDATE trigger: redirect writes to the base table.
        conn.execute("DROP TRIGGER IF EXISTS _tenant_memories_update")
        conn.execute(_TENANT_MEMORIES_UPDATE_SQL)

        # Engine-level defense-in-depth: BEFORE INSERT/UPDATE triggers enforcing non-empty tenant_id
        existing_guarded = {
            r[0]
            for r in conn.execute(
                _GUARDED_TABLES_QUERY,
                _GUARDED_TENANT_TABLES,
            ).fetchall()
        }
        track_pool_state = active_pool is not None and fast_enabled
        created_tables: set[str] | None = set() if track_pool_state else None
        created_triggers: set[str] | None = (
            {"_tenant_memories_update"} if track_pool_state else None
        )
        for tbl, ins_trig, upd_trig, ins_sql, upd_sql in _GUARD_TENANT_TRIGGER_SQL:
            if tbl in existing_guarded:
                conn.execute(ins_sql)
                conn.execute(upd_sql)
                if created_tables is not None and created_triggers is not None:
                    created_tables.add(tbl)
                    created_triggers.add(ins_trig)
                    created_triggers.add(upd_trig)
        post_sv: tuple[int, int] | None = None
        if active_pool is not None:
            post_sv = _get_schema_versions(conn)
            if (
                fast_enabled
                and post_sv is not None
                and created_triggers is not None
                and created_tables is not None
            ):
                active_pool._set_tenant_cell(
                    conn_id,
                    (
                        conn,
                        cell,
                        post_sv[0],
                        post_sv[1],
                        frozenset(created_triggers),
                        frozenset(created_tables),
                        cur_ig,
                    ),
                )
            else:
                active_pool._clear_tenant_cell(conn_id)
            if bind_ctx is not None:
                _POOL_BIND_LOCAL.post_sv = post_sv
        return post_sv
    except Exception as exc:
        if active_pool is not None:
            active_pool._clear_tenant_cell(conn_id)
        logger.warning(
            "_setup_tenant_view failed for tenant=%s on %s: %s",
            effective_tenant,
            type(conn).__name__,
            exc,
        )
        if should_fail_closed:
            raise
        return None

__all__ = [
    "connection_pool",
    "safe_close_db",
    "open_db",
    "wal_checkpoint_idle",
    "schedule_startup_wal_checkpoint",
    "stop_startup_wal_checkpoint",
    "count_rows",
    "AnyConnection",
    "resolve_process_role",
    "resolve_pool_size",
    "configure_pool_for_role",
]

# Role-sized SQLite pool defaults: (max_pool_size, pragma_cache_size_kib_negative).
# Explicit MEMORY_DB_POOL_SIZE / MEMORY_SQLITE_CACHE_SIZE env vars always take
# precedence over role defaults.
_ROLE_POOL_DEFAULTS: dict[str, tuple[int, int]] = {
    "mcp": (6, -4096),
    "stdio": (6, -4096),
    "auto_save": (6, -4096),
    "autosave": (6, -4096),
    "http": (24, -16384),
    "api": (24, -16384),
    "kernel_api_server": (24, -16384),
    "default": (24, -16384),
}


def resolve_process_role(role: str | None = None) -> str:
    """Resolve the active process role for SQLite pool sizing.

    Precedence: explicit *role* argument -> ``MEMORY_PROCESS_ROLE`` env var ->
    lightweight ``sys.argv`` inspection for known stdio/HTTP entrypoints ->
    ``"default"`` (HTTP/24/-16384).
    """
    candidate = (role if role is not None else os.environ.get("MEMORY_PROCESS_ROLE", "")).strip().lower()
    if candidate in _ROLE_POOL_DEFAULTS:
        return candidate
    if candidate:
        logger.warning("db: unknown MEMORY_PROCESS_ROLE=%r; using 'default'", candidate)
    if sys.argv:
        script_name = Path(sys.argv[0]).name.lower()
        subcmd = sys.argv[1].strip().lower() if len(sys.argv) > 1 else ""
        if script_name == "auto_save.py":
            return "auto_save"
        if script_name in ("memory_mcp.py", "mcp_server.py"):
            return "mcp"
        if script_name == "cli.py" and subcmd in ("server", "mcp"):
            return "mcp"
        if script_name == "cli.py" and subcmd == "api":
            return "http"
        if script_name == "kernel_api_server.py":
            return "http"
    return "default"


def resolve_pool_size(role: str | None = None) -> int:
    """Return SQLite pool max_size. Explicit MEMORY_DB_POOL_SIZE always wins."""
    raw = os.environ.get("MEMORY_DB_POOL_SIZE", "").strip()
    if raw:
        try:
            parsed = int(raw)
            if parsed > 0:
                return parsed
        except ValueError:
            pass
        default_size = _ROLE_POOL_DEFAULTS[resolve_process_role(role)][0]
        logger.warning("db: invalid MEMORY_DB_POOL_SIZE=%r; using %d", raw, default_size)
        return default_size
    return _ROLE_POOL_DEFAULTS[resolve_process_role(role)][0]


def _resolve_cache_size(role: str | None = None) -> int:
    """Return SQLite PRAGMA cache_size (negative = KiB).

    Explicit ``MEMORY_SQLITE_CACHE_SIZE`` always wins over role defaults
    (``-4096`` for stdio MCP/auto_save, ``-16384`` for HTTP/default).
    """
    raw = os.environ.get("MEMORY_SQLITE_CACHE_SIZE", "").strip()
    if raw:
        try:
            parsed = int(raw)
            if parsed != 0:
                return parsed
        except ValueError:
            pass
        default_cache = _ROLE_POOL_DEFAULTS[resolve_process_role(role)][1]
        logger.warning("db: invalid MEMORY_SQLITE_CACHE_SIZE=%r; using %d", raw, default_cache)
        return default_cache
    return _ROLE_POOL_DEFAULTS[resolve_process_role(role)][1]


def configure_pool_for_role(role: str) -> tuple[int, int]:
    """Apply role-sized defaults to the singleton ``connection_pool``.

    Does not override explicit ``MEMORY_DB_POOL_SIZE`` / ``MEMORY_SQLITE_CACHE_SIZE``
    env vars. Returns the effective ``(pool_size, cache_size)`` tuple.
    """
    resolved_role = resolve_process_role(role)
    os.environ["MEMORY_PROCESS_ROLE"] = resolved_role
    pool_size = resolve_pool_size(resolved_role)
    cache_size = _resolve_cache_size(resolved_role)
    connection_pool.configure_for_role(resolved_role)
    return (pool_size, cache_size)


def _has_memories_table(conn: Any) -> bool:
    """Return True if the attached database contains a ``memories`` table."""
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'"
    ).fetchone()
    return row is not None


def _is_journal_db_path(path: str | Path) -> bool:
    return os.path.basename(str(path)) == "journal.db"


class _ConnectionPool:
    """Thread-safe per-path connection pool for SQLite.

    Reuses connections within a single thread. Connections are validated
    with a lightweight PRAGMA check before reuse. Dead connections are
    silently replaced. Enforces a max pool size with LRU eviction.
    """

    def __init__(self, max_size: int | None = None) -> None:
        if max_size is None:
            max_size = resolve_pool_size()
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
        # Cache last applied (tenant_id, include_global, main_schema_version, temp_schema_version)
        # per conn id so idle pool checkout/return skips redundant _setup_tenant_view DDL while
        # remaining strictly fail-closed on tenant, scope, main/temp schema, or external change.
        self._view_lock = threading.Lock()
        self._view_state: dict[int, tuple[str, bool, int, int]] = {}
        # Pool-owned tenant UDF cells keyed by id(conn), storing
        # (conn, [tenant_id], main_sv, temp_sv, expected_triggers, expected_tables, include_global).
        # Storing the owning conn lets fast-switch verify `stored_conn is conn`
        # so recycled Python object IDs can never alias another handle, and
        # storing include_global keeps zero-DDL swaps when unchanged while
        # cleanly rebuilding the view DDL when include_global flips.
        self._tenant_cells: dict[
            int, tuple[Any, list[str], int, int, frozenset[str], frozenset[str], bool]
        ] = {}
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
                        self._clear_view_state(conn_id)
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
                    exists, cur_ino = _stat_inode_and_exists(rkey[0])
                    if self._ro_depth.get(rkey, 0) == 0 and (
                        not exists or (stored_ino and cur_ino and stored_ino != cur_ino)
                    ):
                        self._ro_pool.pop(rkey, None)
                        self._ro_conn_key.pop(id(rconn), None)
                        self._ro_depth.pop(rkey, None)
                        self._ro_inodes.pop(rkey, None)
                        try:
                            rconn.close()
                        except Exception:
                            pass

    def _clear_tenant_cell(self, conn_id: int) -> None:
        with self._view_lock:
            self._tenant_cells.pop(conn_id, None)

    def _get_tenant_cell(
        self, conn_id: int
    ) -> tuple[Any, list[str], int, int, frozenset[str], frozenset[str], bool] | None:
        with self._view_lock:
            return self._tenant_cells.get(conn_id)

    def _set_tenant_cell(
        self,
        conn_id: int,
        entry: tuple[Any, list[str], int, int, frozenset[str], frozenset[str], bool],
        *,
        expected_entry: tuple[Any, list[str], int, int, frozenset[str], frozenset[str], bool] | None = None,
    ) -> None:
        with self._lock:
            if conn_id not in self._pooled_ids:
                return
            with self._view_lock:
                if expected_entry is not None and self._tenant_cells.get(conn_id) is not expected_entry:
                    return
                self._tenant_cells[conn_id] = entry

    def _clear_view_state(self, conn_id: int) -> None:
        with self._view_lock:
            self._view_state.pop(conn_id, None)
            self._tenant_cells.pop(conn_id, None)

    def _get_view_state(self, conn_id: int) -> tuple[str, bool, int, int] | None:
        with self._view_lock:
            return self._view_state.get(conn_id)

    def _set_view_state(self, conn_id: int, state: tuple[str, bool, int, int]) -> None:
        with self._view_lock:
            self._view_state[conn_id] = state

    def _get_checked_out_state(
        self, conn_id: int, conn: AnyConnection, thread_ident: int
    ) -> tuple[bool, str | None, tuple[str, bool, int, int] | None]:
        """Return ``(is_live_owner, owner_tenant, view_state)`` under ``self._lock``."""
        with self._lock:
            if conn_id not in self._pooled_ids:
                return False, None, None
            key = self._conn_key.get(conn_id)
            if (
                key is None
                or key[1] != thread_ident
                or self._pool.get(key) is not conn
                or self._depth.get(key, 0) <= 0
            ):
                return False, None, None
            stack = self._tenant_stack.get(key)
            owner_tenant = stack[-1] if stack else key[2]
            return True, owner_tenant, self._get_view_state(conn_id)

    def invalidate_view_state(self, conn: AnyConnection) -> None:
        """Drop cached tenant view metadata for *conn* (fail-closed on external mutation)."""
        self._clear_view_state(id(conn))

    @staticmethod
    def _inode_of(path: str) -> int:
        """Return the current inode of *path*, or 0 if it can't be determined.

        Returning 0 (a value no real inode will match) means "inode
        tracking is unavailable" — callers should treat that as a
        no-op rather than a forced reopen.
        """
        _exists, ino = _stat_inode_and_exists(path)
        return ino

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
            self._clear_view_state(conn_id)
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

    def _bind_tenant_view_from_pool(
        self,
        conn: AnyConnection,
        tenant_id: str,
        cur_sv: tuple[int, int] | None,
        *,
        view_only: bool = False,
    ) -> tuple[int, int] | None:
        prev_active = getattr(_POOL_BIND_LOCAL, "active", None)
        prev_post_sv = getattr(_POOL_BIND_LOCAL, "post_sv", _UNSET_SV)
        _POOL_BIND_LOCAL.active = (self, cur_sv, bool(view_only))
        _POOL_BIND_LOCAL.post_sv = _UNSET_SV
        try:
            _setup_tenant_view(
                conn,
                tenant_id,
                fail_closed=True,
                _from_pool=True,
            )
            post_sv = getattr(_POOL_BIND_LOCAL, "post_sv", _UNSET_SV)
            if post_sv is _UNSET_SV:
                return _get_schema_versions(conn)
            return cast("tuple[int, int] | None", post_sv)
        finally:
            if prev_active is None:
                if hasattr(_POOL_BIND_LOCAL, "active"):
                    delattr(_POOL_BIND_LOCAL, "active")
            else:
                _POOL_BIND_LOCAL.active = prev_active
            if prev_post_sv is _UNSET_SV:
                if hasattr(_POOL_BIND_LOCAL, "post_sv"):
                    delattr(_POOL_BIND_LOCAL, "post_sv")
            else:
                _POOL_BIND_LOCAL.post_sv = prev_post_sv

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
            with self._view_lock:
                self._view_state.clear()
                self._tenant_cells.clear()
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
            from contextlib import nullcontext
            from infra.migration_runner import _is_file_db_path

            if _is_file_db_path(db_path):
                from infra.db_path_flock import db_path_flock

                flock_ctx: Any = db_path_flock(Path(db_path))
            else:
                flock_ctx = nullcontext()
            # Strict global lock order: db_path_flock FIRST, then per-path
            # _migration_locks[db_path] (prevents AB-BA deadlock between
            # open_db(write=True) and direct connection_pool.get() callers).
            with flock_ctx:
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
            self._clear_view_state(conn_id)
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
        bind_view_state: tuple[str, bool, int, int] | None = None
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
                    self._clear_view_state(conn_id)
                else:
                    exists, current_inode = _stat_inode_and_exists(path)
                    stored_inode = self._inodes.get(key, 0)
                    if (
                        not exists
                        or (stored_inode and current_inode and stored_inode != current_inode)
                    ):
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
                        self._clear_view_state(conn_id)
                    else:
                        self._active_by_path_thread.setdefault(pt_key, []).append(effective_tenant)
                        if prev_depth == 0:
                            # Idle connection reuse: bind tenant view outside self._lock.
                            self._tenant_stack[key] = [effective_tenant]
                            bind_conn = conn
                            bind_tenant = effective_tenant
                            bind_view_state = self._get_view_state(conn_id)
                        else:
                            # Same-tenant re-entrant checkout: keep existing view intact.
                            self._tenant_stack.setdefault(key, []).append(effective_tenant)
                            if not _is_journal_db_path(path):
                                _register_thread_pool_conn(self, conn, effective_tenant)
                            return conn

            if bind_conn is None:
                # Reuse an idle connection holding the same path (any thread/tenant key),
                # preferring one whose cached include_global mode (and tenant) already matches.
                idle_keys = [
                    ok
                    for ok in self._pool
                    if ok[0] == path and self._depth.get(ok, 0) == 0
                ]
                if len(idle_keys) > 1:
                    want_ig = get_include_global()

                    def _idle_rank(ok: tuple[str, int, str]) -> int:
                        vs = self._get_view_state(id(self._pool[ok]))
                        if vs is not None and vs[1] == want_ig:
                            return 0 if vs[0] == effective_tenant else 1
                        return 2

                    idle_keys.sort(key=_idle_rank)
                for other_key in idle_keys:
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
                    exists, current_inode = _stat_inode_and_exists(path) if not stale else (False, 0)
                    if not stale and (
                        not exists
                        or (cand_inode and current_inode and cand_inode != current_inode)
                    ):
                        stale = True
                    if stale:
                        try:
                            candidate.close()
                        except Exception as close_exc:
                            logger.warning("db: stale candidate close_failed: %s", close_exc)
                        self._pooled_ids.discard(cand_id)
                        self._migrated.discard((path, cand_id))
                        self._clear_view_state(cand_id)
                        continue

                    self._pool[key] = candidate
                    self._pool.move_to_end(key)
                    self._conn_key[cand_id] = key
                    self._depth[key] = 1
                    self._inodes[key] = current_inode or cand_inode or 0
                    self._tenant_stack[key] = [effective_tenant]
                    self._active_by_path_thread.setdefault(pt_key, []).append(effective_tenant)
                    bind_conn = candidate
                    bind_tenant = effective_tenant
                    bind_view_state = self._get_view_state(cand_id)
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
            if is_new_conn:
                self._clear_view_state(id(bind_conn))
            cur_ig = get_include_global()
            cur_sv = _get_schema_versions(bind_conn)
            prev_state = None if is_new_conn else bind_view_state
            if (
                prev_state is None
                or cur_sv is None
                or prev_state != (bind_tenant, cur_ig, cur_sv[0], cur_sv[1])
            ):
                try:
                    post_sv = self._bind_tenant_view_from_pool(
                        bind_conn,
                        bind_tenant,
                        cur_sv,
                        view_only=(prev_state is not None),
                    )
                    if post_sv is not None:
                        self._set_view_state(
                            id(bind_conn), (bind_tenant, cur_ig, post_sv[0], post_sv[1])
                        )
                    else:
                        self._clear_view_state(id(bind_conn))
                except Exception:
                    self._evict_and_close_conn(key, bind_conn)
                    raise
            _register_thread_pool_conn(self, bind_conn, bind_tenant)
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
                    exists, cur_ino = _stat_inode_and_exists(resolved)
                    if (
                        not exists
                        or (stored_ino and cur_ino and stored_ino != cur_ino)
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
                        exists, cur_ino = _stat_inode_and_exists(resolved) if not cand_stale else (False, 0)
                        if not cand_stale and (
                            not exists
                            or (cand_ino and cur_ino and cand_ino != cur_ino)
                        ):
                            cand_stale = True
                        if cand_stale:
                            evicted.append(cand)
                            continue
                        self._ro_pool[key] = cand
                        self._ro_pool.move_to_end(key)
                        self._ro_conn_key[id(cand)] = key
                        self._ro_depth[key] = 1
                        self._ro_inodes[key] = cur_ino or cand_ino or 0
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
        reset_view_state: tuple[str, bool, int, int] | None = None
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
                    _unregister_thread_pool_conn(conn, full=False)
                    return
                _unregister_thread_pool_conn(conn, full=True)
                # Detach from pool while resetting tenant view outside self._lock
                # so no other thread can observe a stale tenant binding.
                self._pool.pop(key, None)
                self._conn_key.pop(conn_id, None)
                self._depth.pop(key, None)
                self._tenant_stack.pop(key, None)
                reset_inode = self._inodes.pop(key, 0)
                reset_view_state = self._get_view_state(conn_id)
                reset_key = key
            else:
                key = None
            if conn_id not in self._pooled_ids:
                _unregister_thread_pool_conn(conn, full=True)
                try:
                    conn.close()
                except Exception as close_exc:
                    logger.warning("db: connection non_pooled_close_failed during put: %s", close_exc)
                if reset_key is not None:
                    self._migrated.discard((reset_key[0], conn_id))
                self._clear_view_state(conn_id)
                return

        if reset_key is None:
            return

        try:
            conn.execute("SELECT 1")
        except Exception as stale_exc:
            logger.warning("db: connection stale_detected during pool put, closing: %s", stale_exc)
            self._evict_and_close_conn(reset_key, conn)
            return

        # Roll back any uncommitted transaction before inspecting/resetting temp
        # views so temp DDL cannot be rolled back later while _view_state stays cached.
        if getattr(conn, "in_transaction", False):
            try:
                conn.rollback()
            except Exception as rb_exc:
                logger.warning(
                    "db: rollback failed during pool put for %s — evicting connection: %s",
                    reset_key[0],
                    rb_exc,
                )
                self._evict_and_close_conn(reset_key, conn)
                return

        # Reset tenant view/context before the connection becomes idle;
        # evict and close on failure so a stale tenant binding can never leak.
        if not _is_journal_db_path(reset_key[0]):
            cur_ig = get_include_global()
            cur_sv = _get_schema_versions(conn)
            if (
                reset_view_state is None
                or cur_sv is None
                or reset_view_state != ("default", cur_ig, cur_sv[0], cur_sv[1])
            ):
                try:
                    post_sv = self._bind_tenant_view_from_pool(
                        conn,
                        "default",
                        cur_sv,
                        view_only=(reset_view_state is not None),
                    )
                    if post_sv is not None:
                        self._set_view_state(
                            conn_id, ("default", cur_ig, post_sv[0], post_sv[1])
                        )
                    else:
                        self._clear_view_state(conn_id)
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
                conn_id not in self._pooled_ids
                or reset_key in self._pool
                or len(self._pool) >= self._max_size
                or not isinstance(conn, sqlite3.Connection)
            ):
                # Slot already replaced, pool cleared/closed, or pool full: close cleanly.
                self._conn_key.pop(conn_id, None)
                self._pooled_ids.discard(conn_id)
                self._migrated.discard((reset_key[0], conn_id))
                self._clear_view_state(conn_id)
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
                    self._clear_view_state(conn_id)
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
            with self._view_lock:
                self._view_state.clear()
                self._tenant_cells.clear()
        for conn in to_close:
            self._optimize_and_close(conn, "close_all")
        for rconn in ro_to_close:
            try:
                rconn.close()
            except Exception:
                pass
        self._close_journal_conns()

    def configure_for_role(self, role: str | None = None) -> int:
        """Update pool ``_max_size`` for *role* unless overridden by env.

        Evicts excess already-idle connections and refreshes ``PRAGMA cache_size``
        on remaining idle handles so memory savings take effect immediately.
        """
        new_max = resolve_pool_size(role)
        new_cache = _resolve_cache_size(role)
        evicted: list[AnyConnection] = []
        ro_evicted: list[sqlite3.Connection] = []
        with self._lock:
            self._max_size = new_max
            # Evict excess idle writable connections (oldest first)
            while len(self._pool) > new_max:
                idle_key = next(
                    (k for k in self._pool if self._depth.get(k, 0) <= 0),
                    None,
                )
                if idle_key is None:
                    break
                conn = self._pool.pop(idle_key)
                conn_id = id(conn)
                self._depth.pop(idle_key, None)
                self._inodes.pop(idle_key, None)
                self._tenant_stack.pop(idle_key, None)
                self._conn_key.pop(conn_id, None)
                self._pooled_ids.discard(conn_id)
                self._migrated.discard((idle_key[0], conn_id))
                self._clear_view_state(conn_id)
                evicted.append(conn)
            # Evict excess idle read-only connections (oldest first)
            while len(self._ro_pool) > new_max:
                ro_idle_key = next(
                    (k for k in self._ro_pool if self._ro_depth.get(k, 0) <= 0),
                    None,
                )
                if ro_idle_key is None:
                    break
                rconn = self._ro_pool.pop(ro_idle_key)
                self._ro_conn_key.pop(id(rconn), None)
                self._ro_depth.pop(ro_idle_key, None)
                self._ro_inodes.pop(ro_idle_key, None)
                ro_evicted.append(rconn)
            # Refresh PRAGMA cache_size on remaining idle handles
            for k, conn in self._pool.items():
                if self._depth.get(k, 0) <= 0:
                    try:
                        conn.execute(f"PRAGMA cache_size={int(new_cache)}")
                    except sqlite3.Error:
                        pass
            for k, rconn in self._ro_pool.items():
                if self._ro_depth.get(k, 0) <= 0:
                    try:
                        rconn.execute(f"PRAGMA cache_size={int(new_cache)}")
                    except sqlite3.Error:
                        pass
        for evicted_conn in evicted:
            self._optimize_and_close(evicted_conn, "configure_for_role shrink")
        for rconn in ro_evicted:
            try:
                rconn.close()
            except Exception:
                pass
        return new_max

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
                    pool._clear_view_state(conn_id)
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
_startup_checkpoint_shutdown: bool = False
_startup_checkpoint_stop: threading.Event | None = None
_startup_checkpoint_thread: threading.Thread | None = None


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
    if not db_path.is_file():
        return {
            "status": "skipped",
            "ok": False,
            "reason": "db_missing",
            "wal_size_mb": 0.0,
            "threshold_mb": wal_size_threshold_mb,
        }
    conn = None
    try:
        db_uri = f"{db_path.resolve().as_uri()}?mode=rw"
        conn = sqlite3.connect(db_uri, uri=True, timeout=30.0)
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


def _wal_exceeds_threshold(path: Path, wal_size_threshold_mb: float) -> bool:
    """Fast stat-only check to skip spawning a checkpoint thread for tiny/absent WALs."""
    if not path.name or str(path) == ":memory:":
        return False
    if not path.parent or not path.parent.exists():
        return False
    wal_path = path.parent / (path.name + "-wal")
    if not wal_path.exists():
        return False
    try:
        wal_size_mb = wal_path.stat().st_size / (1024 * 1024)
    except OSError:
        return False
    return wal_size_mb >= wal_size_threshold_mb


def schedule_startup_wal_checkpoint(
    path: Path,
    *,
    wal_size_threshold_mb: float = 10.0,
) -> threading.Thread | None:
    """Schedule a one-shot PASSIVE WAL checkpoint on a background daemon thread.

    Sets ``_STARTUP_CHECKPOINT_DONE`` atomically before returning so startup
    and the first tool call (``memory_session_start`` / ``memory_search``)
    never block on checkpointing or hold ``db_path_flock`` during I/O.
    Returns the spawned thread, or ``None`` if disabled, already run, or
    skipped because the WAL is absent/below threshold.
    """
    global _STARTUP_CHECKPOINT_DONE, _startup_checkpoint_stop, _startup_checkpoint_thread
    # Resolve the config flag *before* claiming the one-shot so that
    # workers whose config has wal_checkpoint_startup=False don't
    # accidentally mark the global as "done" and skip later processes'
    # checkpoints (audit H3).
    from infra._lazy_imports import get_config

    if not get_config().wal_checkpoint_startup:
        return None

    target = Path(path)
    with _startup_checkpoint_lock:
        if _STARTUP_CHECKPOINT_DONE or _startup_checkpoint_shutdown:
            return None
        _STARTUP_CHECKPOINT_DONE = True

    if not _wal_exceeds_threshold(target, wal_size_threshold_mb):
        return None

    stop_event = threading.Event()

    def _worker() -> None:
        if stop_event.is_set():
            return
        try:
            result = wal_checkpoint_idle(target, wal_size_threshold_mb=wal_size_threshold_mb)
            if result.get("status") != "skipped":
                logging.getLogger(__name__).info("startup WAL checkpoint: %s", result)
        except Exception:
            logger.warning("db: wal checkpoint_startup_failed")

    with _startup_checkpoint_lock:
        if _startup_checkpoint_shutdown:
            return None
        _startup_checkpoint_stop = stop_event
        thread = threading.Thread(
            target=_worker,
            name="wal-checkpoint-startup",
            daemon=True,
        )
        _startup_checkpoint_thread = thread
        thread.start()
        return thread


def stop_startup_wal_checkpoint(timeout_s: float = 0.5) -> None:
    """Signal the startup WAL checkpoint thread to skip/stop and join briefly."""
    global _startup_checkpoint_shutdown
    with _startup_checkpoint_lock:
        _startup_checkpoint_shutdown = True
        if _startup_checkpoint_stop is not None:
            _startup_checkpoint_stop.set()
        thread = _startup_checkpoint_thread
    if thread is not None and thread.is_alive():
        thread.join(timeout=max(0.0, float(timeout_s)))


def _maybe_checkpoint_on_startup(path: Path) -> None:
    """One-shot non-blocking PASSIVE checkpoint on first ``open_db()`` call per process.

    Runs only once (guarded by ``_STARTUP_CHECKPOINT_DONE``) and only
    when ``wal_checkpoint_startup`` config / ``MEMORY_WAL_CHECKPOINT_STARTUP=1``
    is enabled. Dispatches on a background daemon thread so callers never
    block while holding ``db_path_flock``.
    """
    schedule_startup_wal_checkpoint(path, wal_size_threshold_mb=10.0)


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


class _WeakRLock:
    """Weak-referenceable wrapper around ``threading.RLock``."""

    __slots__ = ("_lock", "__weakref__")

    def __init__(self) -> None:
        self._lock = threading.RLock()

    def __enter__(self) -> "_WeakRLock":
        self._lock.acquire()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self._lock.release()


# Per-DB-path re-entrant writer checkout lock to serialize pooled write
# sessions in-process without exhausting small role-sized pools (e.g.
# pool_size=6 for stdio MCP/auto_save). Always acquired AFTER db_path_flock
# so lock order matches callers that already hold db_path_flock.
# Stored in a WeakValueDictionary so ephemeral/tmp_path DB keys are reclaimed
# automatically once no thread holds a checkout reference.
_writer_rlocks: weakref.WeakValueDictionary[str, _WeakRLock] = (
    weakref.WeakValueDictionary()
)
_writer_rlocks_lock = threading.Lock()


def _get_writer_rlock(path: Path) -> _WeakRLock:
    key = str(path.resolve()) if str(path) != ":memory:" else ":memory:"
    with _writer_rlocks_lock:
        lock = _writer_rlocks.get(key)
        if lock is None:
            lock = _WeakRLock()
            _writer_rlocks[key] = lock
        return lock


class _NoOpCursor:
    """Minimal cursor returned for redundant BEGIN inside an active writer txn."""

    __slots__ = ("description", "lastrowid", "rowcount")

    def __init__(self) -> None:
        self.description: Optional[tuple] = None
        self.lastrowid: Optional[int] = None
        self.rowcount: int = -1

    def fetchone(self) -> None:
        return None

    def fetchall(self) -> list:
        return []

    def close(self) -> None:
        pass

    def __iter__(self) -> Iterator[Any]:
        return iter(())


class _PooledWriterCursor:
    """Cursor shim routing execute/executemany through ``_PooledWriterConnection``."""

    def __init__(self, writer: "_PooledWriterConnection") -> None:
        self._writer = writer
        self._inner: Any = None
        self.description: Optional[tuple] = None
        self.lastrowid: Optional[int] = None
        self.rowcount: int = -1

    def execute(self, sql: str, params: Any = ()) -> "_PooledWriterCursor":
        cur = self._writer.execute(sql, params)
        self._inner = cur
        self.description = cur.description
        self.lastrowid = cur.lastrowid
        self.rowcount = cur.rowcount
        return self

    def executemany(self, sql: str, params_seq: Any) -> "_PooledWriterCursor":
        cur = self._writer.executemany(sql, params_seq)
        self._inner = cur
        self.description = cur.description
        self.lastrowid = cur.lastrowid
        self.rowcount = cur.rowcount
        return self

    def fetchone(self) -> Any:
        return self._inner.fetchone() if self._inner is not None else None

    def fetchall(self) -> list:
        return self._inner.fetchall() if self._inner is not None else []

    def close(self) -> None:
        if self._inner is not None:
            self._inner.close()

    def __iter__(self) -> Iterator[Any]:
        return iter(self._inner) if self._inner is not None else iter(())


class _PooledWriterConnection:
    """Context-scoped wrapper over a pooled SQLite writer connection.

    Preserves ``open_db(write=True)`` transaction, rollback (including DDL via
    ``BEGIN IMMEDIATE``), and per-DB-path flock invariants while reusing the
    pooled connection with zero duplicate ``run_schema_setup()`` calls and
    zero cross-thread write-queue hop overhead.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        db_path: Path | None,
        *,
        outer_flock_held: bool = False,
    ) -> None:
        self._conn = conn
        self._db_path = db_path
        self._outer_flock_held = outer_flock_held
        self._lock = threading.RLock()
        self._closed = False
        self._txn_flock_held = False
        self._txn_flock_token: str | None = None
        self._txn_flock_owner: int | None = None

    @property
    def row_factory(self) -> Any:
        return self._conn.row_factory

    @row_factory.setter
    def row_factory(self, value: Any) -> None:
        self._conn.row_factory = value

    @property
    def in_transaction(self) -> bool:
        return bool(self._conn.in_transaction)

    @property
    def isolation_level(self) -> Any:
        return self._conn.isolation_level

    @isolation_level.setter
    def isolation_level(self, value: Any) -> None:
        self._conn.isolation_level = value

    @property
    def total_changes(self) -> int:
        return int(self._conn.total_changes)

    def cursor(self) -> _PooledWriterCursor:
        return _PooledWriterCursor(self)

    def _check_closed(self) -> None:
        if self._closed:
            raise sqlite3.ProgrammingError("Cannot operate on a closed connection.")

    def _acquire_txn_flock(self) -> None:
        if self._db_path is None or self._outer_flock_held or self._txn_flock_held:
            return
        from infra.db_path_flock import acquire_db_path_flock

        owner_tid = threading.get_ident()
        self._txn_flock_token = acquire_db_path_flock(
            self._db_path,
            owner_tid=owner_tid,
            delegate_tid=owner_tid,
        )
        self._txn_flock_owner = owner_tid
        self._txn_flock_held = True

    def _release_txn_flock(self) -> None:
        if not self._txn_flock_held:
            return
        from infra.db_path_flock import release_db_path_flock

        tok = self._txn_flock_token
        owner = self._txn_flock_owner
        self._txn_flock_held = False
        self._txn_flock_token = None
        self._txn_flock_owner = None
        if self._db_path is not None:
            release_db_path_flock(self._db_path, token=tok, owner_tid=owner)

    def _begin_immediate_with_retry(self) -> None:
        import time as _time

        for _retry in range(5):
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                return
            except sqlite3.OperationalError as _oe:
                if "locked" in str(_oe).lower() and _retry < 4:
                    _time.sleep(0.05 * (2 ** _retry))
                    continue
                self._release_txn_flock()
                raise
            except BaseException:
                self._release_txn_flock()
                raise

    def execute(self, sql: str, params: Any = ()) -> Any:
        with self._lock:
            self._check_closed()
            lead_kw = _leading_sql_keyword(sql)
            if lead_kw == "BEGIN":
                if self._conn.in_transaction:
                    return _NoOpCursor()
                self._acquire_txn_flock()
                try:
                    return self._conn.execute(sql, params)
                except BaseException:
                    if not self._conn.in_transaction:
                        self._release_txn_flock()
                    raise
            if lead_kw == "PRAGMA":
                if self._outer_flock_held or self._txn_flock_held or self._db_path is None:
                    return self._conn.execute(sql, params)
                from infra.db_path_flock import db_path_flock

                with db_path_flock(self._db_path):
                    return self._conn.execute(sql, params)
            if lead_kw in _NON_TXN_START_KEYWORDS:
                try:
                    return self._conn.execute(sql, params)
                finally:
                    if not self._conn.in_transaction:
                        self._release_txn_flock()
            if not self._conn.in_transaction:
                self._acquire_txn_flock()
                self._begin_immediate_with_retry()
            try:
                return self._conn.execute(sql, params)
            except BaseException:
                if not self._conn.in_transaction:
                    self._release_txn_flock()
                raise

    def executemany(self, sql: str, params_seq: Any) -> Any:
        with self._lock:
            self._check_closed()
            lead_kw = _leading_sql_keyword(sql)
            if not self._conn.in_transaction and lead_kw != "BEGIN":
                self._acquire_txn_flock()
                self._begin_immediate_with_retry()
            try:
                return self._conn.executemany(sql, params_seq)
            except BaseException:
                if not self._conn.in_transaction:
                    self._release_txn_flock()
                raise

    def executescript(self, sql_script: str) -> "_PooledWriterConnection":
        with self._lock:
            self._check_closed()
            self._acquire_txn_flock()
            try:
                self._conn.executescript(sql_script)
                return self
            finally:
                if not self._conn.in_transaction:
                    self._release_txn_flock()

    def create_function(
        self,
        name: str,
        num_params: int,
        func: Any,
        *,
        deterministic: bool = False,
    ) -> None:
        with self._lock:
            self._check_closed()
            self._conn.create_function(
                name,
                num_params,
                func,
                deterministic=deterministic,
            )

    def commit(self) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                if self._conn.in_transaction:
                    self._conn.commit()
            finally:
                if not self._conn.in_transaction:
                    self._release_txn_flock()

    def rollback(self) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                if self._conn.in_transaction:
                    self._conn.rollback()
            finally:
                if not self._conn.in_transaction:
                    self._release_txn_flock()

    def close(self) -> None:
        """Mark wrapper closed and release any held txn lock without closing the pooled conn."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                if self._conn.in_transaction:
                    try:
                        self._conn.commit()
                    except Exception:
                        try:
                            self._conn.rollback()
                        except Exception:
                            pass
            finally:
                self._release_txn_flock()

    def __enter__(self) -> "_PooledWriterConnection":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if exc_type is not None:
            self.rollback()
        else:
            self.commit()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


def _apply_writer_pragmas(conn: sqlite3.Connection, timeout: float, path_label: str) -> None:
    """Apply canonical write-path SQLite PRAGMAs to a newly opened connection."""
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
            logger.debug("mmap_size=%d not applied for %s: %s", mmap_bytes, path_label, e)


def _maybe_run_saga_recovery(conn: AnyConnection, path: Path) -> None:
    """Run saga crash recovery once per process (per DB path)."""
    if path.name == "journal.db" or str(path) == ":memory:":
        return
    recovery_key = str(path.resolve())
    with _saga_recovery_lock:
        run_recovery = recovery_key not in _saga_recovery_paths
        if run_recovery:
            _saga_recovery_paths.add(recovery_key)
    if not run_recovery:
        return
    was_in_txn = bool(getattr(conn, "in_transaction", False))
    try:
        from infra.saga import recover_incomplete_sagas

        n = recover_incomplete_sagas(conn)
        if n:
            logger.info("saga recovery: recovered %d incomplete sagas", n)
    except Exception:
        if not was_in_txn and getattr(conn, "in_transaction", False):
            try:
                conn.rollback()
            except Exception:
                pass
    else:
        if not was_in_txn and getattr(conn, "in_transaction", False):
            try:
                conn.commit()
            except Exception:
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

    Write path reuses a pooled ``sqlite3.Connection`` (wrapped in
    ``_PooledWriterConnection``) so ``run_schema_setup()`` runs once per
    connection/DB generation instead of redundantly on every write open, while
    preserving WAL, ``synchronous=NORMAL``, ``temp_store=MEMORY``,
    ``foreign_keys=ON``, ``busy_timeout``, ``BEGIN IMMEDIATE`` rollback
    atomicity (including DDL), and per-DB-path flock lock ordering.
    """
    from contextlib import nullcontext
    from infra.db_migrations import run_schema_setup

    path = Path(_validate_db_path(path))
    is_memory = str(path) == ":memory:"
    if write and not is_memory:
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
        if is_memory:
            raw_conn = sqlite3.connect(":memory:", timeout=timeout, check_same_thread=False)
            try:
                raw_conn.execute(f"PRAGMA busy_timeout={int(timeout * 1000)}")
                raw_conn.execute("PRAGMA foreign_keys=ON")
                raw_conn.execute("PRAGMA temp_store=MEMORY")
                if row_factory is not None:
                    raw_conn.row_factory = row_factory
                run_schema_setup(raw_conn)
                if not _is_journal_db_path(path):
                    _setup_tenant_view(raw_conn, tenant_id or "default")
                mem_writer = _PooledWriterConnection(raw_conn, None)
                yield mem_writer  # type: ignore[misc]
            except BaseException:
                try:
                    if raw_conn.in_transaction:
                        raw_conn.rollback()
                except Exception:
                    pass
                raise
            else:
                try:
                    if raw_conn.in_transaction:
                        raw_conn.commit()
                except Exception:
                    pass
            finally:
                try:
                    raw_conn.close()
                except Exception:
                    pass
            return

        if not pooled:
            from infra.db_path_flock import db_path_flock

            with db_path_flock(path):
                raw_conn = sqlite3.connect(str(path), timeout=timeout, check_same_thread=False)
                unpooled_writer: Optional[_PooledWriterConnection] = None
                try:
                    _apply_writer_pragmas(raw_conn, timeout, str(path))
                    if row_factory is not None:
                        raw_conn.row_factory = row_factory
                    if path.name == "journal.db":
                        from infra.write_journal import _ensure_journal_schema_on_conn

                        _ensure_journal_schema_on_conn(raw_conn)
                    else:
                        run_schema_setup(raw_conn)
                    _maybe_run_saga_recovery(raw_conn, path)
                    if not _is_journal_db_path(path):
                        _setup_tenant_view(raw_conn, tenant_id or "default")
                    unpooled_writer = _PooledWriterConnection(raw_conn, path, outer_flock_held=True)
                    yield unpooled_writer  # type: ignore[misc]
                except BaseException:
                    if unpooled_writer is not None:
                        try:
                            unpooled_writer.rollback()
                        except Exception:
                            pass
                    raise
                else:
                    if unpooled_writer is not None:
                        try:
                            unpooled_writer.commit()
                        except Exception:
                            pass
                finally:
                    if unpooled_writer is not None:
                        unpooled_writer._release_txn_flock()
                        unpooled_writer._closed = True
                    try:
                        if raw_conn.in_transaction:
                            raw_conn.rollback()
                    except Exception:
                        pass
                    try:
                        raw_conn.close()
                    except Exception:
                        pass
            return

        # Fast path: pooled writer connection.
        # Strict lock order: db_path_flock FIRST, then per-path writer RLock
        # (prevents AB-BA deadlock with callers already holding db_path_flock
        # and prevents PoolExhaustedError under small role-sized pools).
        from infra.db_path_flock import db_path_flock

        writer_rlock = _get_writer_rlock(path)
        with db_path_flock(path):
            with writer_rlock:
                raw_conn = connection_pool.get(str(path), timeout=timeout, tenant_id=tenant_id)
                original_row_factory = raw_conn.row_factory
                original_isolation_level = raw_conn.isolation_level
                depth_at_entry = connection_pool.get_depth(raw_conn)
                writer = _PooledWriterConnection(raw_conn, path, outer_flock_held=True)
                sp_name: str | None = None
                was_in_txn = False
                try:
                    raw_conn.execute(f"PRAGMA busy_timeout={int(timeout * 1000)}")
                    if row_factory is not None:
                        raw_conn.row_factory = row_factory
                    # P1-1: Run schema setup & OWASP A08-002 integrity checks on
                    # reused pooled connections too. Clean DBs hit
                    # _CLEAN_MIGRATION_CACHE in microseconds; tampered or changed
                    # migrations fail closed before any write executes.
                    if depth_at_entry <= 1 and path.name != "journal.db":
                        run_schema_setup(raw_conn)
                    _maybe_run_saga_recovery(raw_conn, path)
                    was_in_txn = bool(raw_conn.in_transaction)
                    if depth_at_entry > 1 and was_in_txn:
                        sp_name = f"_open_db_sp_{depth_at_entry}_{id(writer) & 0xFFFFFFFF:x}"
                        raw_conn.execute(f"SAVEPOINT {sp_name}")
                    yield writer  # type: ignore[misc]
                except BaseException:
                    if sp_name is not None:
                        if raw_conn.in_transaction:
                            try:
                                raw_conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                                raw_conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                            except sqlite3.OperationalError:
                                pass
                            except Exception:
                                pass
                    else:
                        try:
                            writer.rollback()
                        except Exception:
                            pass
                    raise
                else:
                    if sp_name is not None:
                        if raw_conn.in_transaction:
                            try:
                                raw_conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                            except sqlite3.OperationalError:
                                pass
                            except Exception:
                                pass
                    else:
                        try:
                            writer.commit()
                        except Exception:
                            pass
                finally:
                    writer._release_txn_flock()
                    writer._closed = True
                    if sp_name is None:
                        try:
                            if raw_conn.in_transaction:
                                raw_conn.rollback()
                        except Exception:
                            pass
                    try:
                        raw_conn.row_factory = original_row_factory
                    except Exception:
                        pass
                    try:
                        raw_conn.isolation_level = original_isolation_level
                    except Exception:
                        pass
                    connection_pool.put(raw_conn)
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
