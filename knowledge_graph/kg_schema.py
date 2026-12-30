from __future__ import annotations

import contextlib
import logging
import os
import sqlite3
import threading
import weakref
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from infra.db import AnyConnection

logger = logging.getLogger(__name__)

_SCHEMA_CACHE_MAX = 256

DbKey = tuple[str, int, int, int]


class _UnsetType:
    pass


_UNSET = _UnsetType()


def _current_schema_version() -> int:
    try:
        from infra.migration_runner import SCHEMA_VERSION

        return int(SCHEMA_VERSION)
    except Exception:
        return 0


def _resolve_db_key_and_size(conn: AnyConnection) -> tuple[DbKey, int] | None:
    """Return ``((resolved_path, st_dev, st_ino, schema_version), st_size)`` for file-backed DBs, else ``None``."""
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
    except Exception:
        return None
    db_file = ""
    for row in rows:
        if len(row) >= 3 and row[1] == "main":
            db_file = str(row[2] or "")
            break
    if not db_file and rows and len(rows[0]) >= 3:
        db_file = str(rows[0][2] or "")
    if not db_file or db_file == ":memory:":
        return None
    try:
        resolved = os.path.realpath(db_file)
        st = os.stat(resolved)
    except OSError:
        return None
    return (
        (resolved, int(st.st_dev), int(st.st_ino), _current_schema_version()),
        int(st.st_size),
    )


def _resolve_db_key(conn: AnyConnection) -> DbKey | None:
    """Return ``(resolved_path, st_dev, st_ino, schema_version)`` for file-backed DBs, else ``None``."""
    pair = _resolve_db_key_and_size(conn)
    return None if pair is None else pair[0]


def _read_sqlite_schema_version(conn: AnyConnection) -> int | None:
    """Read SQLite's page-1 schema cookie (reusing txn-scoped worker snapshot when active)."""
    if bool(getattr(conn, "in_transaction", False)):
        sv_cell = getattr(conn, "_txn_schema_version_cell", None)
        if isinstance(sv_cell, list) and len(sv_cell) == 1:
            sv = sv_cell[0]
            if type(sv) is int:
                return sv
    try:
        row = conn.execute("PRAGMA schema_version").fetchone()
    except Exception:
        return None
    if row is None or len(row) < 1:
        return None
    try:
        return int(row[0])
    except (TypeError, ValueError):
        return None


class _SchemaInitGuard:
    """Thread-safe bounded cache preventing redundant DDL per ``(path, st_dev, st_ino, schema_version)``.

    Transactional safety:
    - When ``init_fn`` completes with ``conn.in_transaction == True``, the key
      is staged in ``_pending`` instead of ``_initialized`` so a subsequent
      ``ROLLBACK`` cannot leave a stale cache entry.
    - When ``init_fn`` returns ``False`` (e.g. a guarded DDL/backfill block
      caught an error), nothing is cached so subsequent calls retry.
    - On the next call while a key is ``_pending``, a short-lived read-only
      connection checks committed ``sqlite_master``; only when all required
      objects are durably committed is the key promoted to ``_initialized``.
    - A monotonic ``_generation`` counter prevents an in-flight ``run()`` from
      re-inserting a key after a concurrent ``clear()``.
    - ``:memory:`` / unstat-able connections never alias via ``id(conn)``.
      Weakref-able wrappers (e.g. ``ProxyConnection``) are tracked in a bounded
      ``WeakKeyDictionary`` only when outside an active transaction.
    """

    _ALL_GUARDS: weakref.WeakSet[_SchemaInitGuard] = weakref.WeakSet()
    _ALL_GUARDS_LOCK = threading.Lock()

    def __init__(
        self,
        required_objects: tuple[str, ...],
        max_size: int = _SCHEMA_CACHE_MAX,
    ) -> None:
        self._required_objects = required_objects
        self._max_size = max_size
        self._lock = threading.Lock()
        self._generation = 0
        self._initialized: set[DbKey] = set()
        self._schema_versions: dict[DbKey, int] = {}
        self._pending: set[DbKey] = set()
        self._mem_initialized: weakref.WeakKeyDictionary[Any, set[int]] = (
            weakref.WeakKeyDictionary()
        )
        with _SchemaInitGuard._ALL_GUARDS_LOCK:
            _SchemaInitGuard._ALL_GUARDS.add(self)

    def invalidate_key(self, key: DbKey) -> None:
        with self._lock:
            present = (
                key in self._initialized
                or key in self._pending
                or key in self._schema_versions
            )
            if not present:
                return
            self._generation += 1
            self._initialized.discard(key)
            self._schema_versions.pop(key, None)
            self._pending.discard(key)

    @classmethod
    def _invalidate_key_all(cls, key: DbKey) -> None:
        with cls._ALL_GUARDS_LOCK:
            guards = list(cls._ALL_GUARDS)
        for guard in guards:
            guard.invalidate_key(key)

    def clear(self) -> None:
        with self._lock:
            self._generation += 1
            self._initialized.clear()
            self._schema_versions.clear()
            self._pending.clear()
            self._mem_initialized.clear()

    def _objects_present_on_conn(self, conn: AnyConnection) -> bool:
        if not self._required_objects:
            return False
        placeholders = ",".join("?" for _ in self._required_objects)
        try:
            rows = conn.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type IN ('table', 'index', 'trigger') "
                f"AND name IN ({placeholders})",
                self._required_objects,
            ).fetchall()
            present = {str(r[0]) for r in rows}
            return all(name in present for name in self._required_objects)
        except Exception:
            return False

    def _committed_objects_present(self, resolved_path: str) -> bool:
        if not self._required_objects:
            return False
        uri = f"{Path(resolved_path).as_uri()}?mode=ro"
        placeholders = ",".join("?" for _ in self._required_objects)
        try:
            with contextlib.closing(
                sqlite3.connect(uri, uri=True, timeout=0.1)
            ) as ro_conn:
                rows = ro_conn.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type IN ('table', 'index', 'trigger') "
                    f"AND name IN ({placeholders})",
                    self._required_objects,
                ).fetchall()
            present = {str(r[0]) for r in rows}
            return all(name in present for name in self._required_objects)
        except Exception:
            return False

    def run(
        self,
        conn: AnyConnection,
        init_fn: Callable[[AnyConnection], bool | None],
        *,
        db_key: DbKey | None | _UnsetType = _UNSET,
        db_size: int | None | _UnsetType = _UNSET,
        in_outer: bool | None = None,
    ) -> None:
        outer_txn = (
            bool(getattr(conn, "in_transaction", False))
            if in_outer is None
            else in_outer
        )
        st_size: int | None = None
        if isinstance(db_key, _UnsetType):
            pair = _resolve_db_key_and_size(conn)
            if pair is None:
                key: DbKey | None = None
            else:
                key, st_size = pair
        else:
            key = db_key
            if key is not None:
                if isinstance(db_size, _UnsetType):
                    try:
                        st = os.stat(key[0])
                        if int(st.st_dev) == key[1] and int(st.st_ino) == key[2]:
                            st_size = int(st.st_size)
                    except OSError:
                        st_size = None
                else:
                    st_size = db_size
        if key is not None:
            # A 0-byte DB file cannot already hold committed schema objects;
            # evicting across all guards prevents immediate POSIX inode-reuse
            # hits where the first guard grows the file before later guards run.
            if st_size == 0:
                self._invalidate_key_all(key)
                with self._lock:
                    gen = self._generation
            else:
                with self._lock:
                    gen = self._generation
                    is_initialized = key in self._initialized
                    stored_ver = (
                        self._schema_versions.get(key) if is_initialized else None
                    )
                    is_pending = key in self._pending
                if is_initialized:
                    if stored_ver is None:
                        return
                    cur_ver = _read_sqlite_schema_version(conn)
                    if cur_ver is None or cur_ver == stored_ver:
                        return
                    # Schema cookie changed (another guard ran DDL or a non-empty
                    # DB reused the same inode). Confirm required objects exist
                    # once without re-running DDL; evict all guards if missing.
                    if self._objects_present_on_conn(conn):
                        with self._lock:
                            if self._generation == gen and key in self._initialized:
                                self._schema_versions[key] = cur_ver
                        return
                    self._invalidate_key_all(key)
                    with self._lock:
                        gen = self._generation
                elif is_pending and self._committed_objects_present(key[0]):
                    cur_ver = _read_sqlite_schema_version(conn)
                    with self._lock:
                        if self._generation != gen:
                            return
                        self._pending.discard(key)
                        if len(self._initialized) >= self._max_size:
                            self._initialized.clear()
                            self._schema_versions.clear()
                        self._initialized.add(key)
                        if cur_ver is not None:
                            self._schema_versions[key] = cur_ver
                    return
                elif is_pending:
                    with self._lock:
                        if self._generation == gen:
                            self._pending.discard(key)
            if init_fn(conn) is False:
                return
            still_in_txn = bool(getattr(conn, "in_transaction", False))
            cur_ver = None if still_in_txn else _read_sqlite_schema_version(conn)
            with self._lock:
                if self._generation != gen:
                    return
                if still_in_txn:
                    if len(self._pending) >= self._max_size:
                        self._pending.clear()
                    self._pending.add(key)
                else:
                    self._pending.discard(key)
                    if len(self._initialized) >= self._max_size:
                        self._initialized.clear()
                        self._schema_versions.clear()
                    self._initialized.add(key)
                    if cur_ver is not None:
                        self._schema_versions[key] = cur_ver
            return

        # :memory: or unstat-able connection — never alias via id(conn).
        schema_ver = _current_schema_version()
        with self._lock:
            gen = self._generation
            if not outer_txn:
                try:
                    versions = self._mem_initialized.get(conn)
                except TypeError:
                    versions = None
                if versions is not None and schema_ver in versions:
                    return
        if init_fn(conn) is False:
            return
        if not bool(getattr(conn, "in_transaction", False)):
            with self._lock:
                if self._generation != gen:
                    return
                try:
                    versions = self._mem_initialized.get(conn)
                    if versions is None:
                        if len(self._mem_initialized) >= self._max_size:
                            self._mem_initialized.clear()
                        versions = set()
                        self._mem_initialized[conn] = versions
                    versions.add(schema_ver)
                except TypeError:
                    pass

_KG_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS kg_entities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    entity_type TEXT,
    mentions INTEGER DEFAULT 1,
    centrality REAL DEFAULT 0.0,
    community_id INTEGER DEFAULT 0,
    betweenness REAL DEFAULT 0.0,
    created_at TEXT,
    updated_at TEXT,
    fingerprint TEXT,
    tenant_id TEXT NOT NULL DEFAULT 'default',
    UNIQUE(tenant_id, name, entity_type)
);

CREATE INDEX IF NOT EXISTS idx_kg_entities_name ON kg_entities(name);
CREATE INDEX IF NOT EXISTS idx_kg_entities_type ON kg_entities(entity_type);

CREATE TABLE IF NOT EXISTS kg_entity_aliases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_id INTEGER NOT NULL REFERENCES kg_entities(id) ON DELETE CASCADE,
    alias TEXT NOT NULL,
    tenant_id TEXT NOT NULL DEFAULT 'default',
    UNIQUE(tenant_id, entity_id, alias)
);

CREATE INDEX IF NOT EXISTS idx_kg_entity_aliases_alias ON kg_entity_aliases(alias);

CREATE TABLE IF NOT EXISTS kg_edges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id INTEGER NOT NULL REFERENCES kg_entities(id),
    target_id INTEGER NOT NULL REFERENCES kg_entities(id),
    relation TEXT NOT NULL DEFAULT 'related_to',
    weight REAL DEFAULT 1.0,
    created_at TEXT,
    -- M34: valid_at/invalid_at here are TEXT ISO timestamps (SQLite datetime),
    -- while kg_facts uses REAL epoch seconds.  Inconsistency preserved for
    -- backward compat; new columns should use TEXT ISO timestamps.
    valid_at TEXT,
    invalid_at TEXT,
    tenant_id TEXT NOT NULL DEFAULT 'default'
    -- M38: Replaced blanket UNIQUE(source_id, target_id, relation) with a
    -- partial index on current (non-invalidated) edges only. This allows
    -- temporal versioning: after invalidating an edge (setting invalid_at),
    -- a new version of the same (source, target, relation) can be inserted.
    -- The partial index prevents duplicate current edges while allowing
    -- historical versions to coexist.
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_kg_edges_current
    ON kg_edges(tenant_id, source_id, target_id, relation)
    WHERE invalid_at IS NULL;

CREATE INDEX IF NOT EXISTS idx_kg_edges_target ON kg_edges(target_id);
CREATE INDEX IF NOT EXISTS idx_kg_edges_relation ON kg_edges(relation);
CREATE INDEX IF NOT EXISTS idx_kg_edges_valid_at ON kg_edges(valid_at);
CREATE INDEX IF NOT EXISTS idx_kg_edges_invalid_at ON kg_edges(invalid_at);
"""

_KG_FTS5_DDL = """
CREATE VIRTUAL TABLE IF NOT EXISTS kg_entities_fts USING fts5(
    name, entity_type, content='kg_entities', content_rowid='id'
);

CREATE TRIGGER IF NOT EXISTS kg_entities_fts_ai AFTER INSERT ON kg_entities BEGIN
    INSERT INTO kg_entities_fts(rowid, name, entity_type)
        VALUES (new.id, new.name, new.entity_type);
END;

CREATE TRIGGER IF NOT EXISTS kg_entities_fts_ad AFTER DELETE ON kg_entities BEGIN
    INSERT INTO kg_entities_fts(kg_entities_fts, rowid, name, entity_type)
        VALUES('delete', old.id, old.name, old.entity_type);
END;

CREATE TRIGGER IF NOT EXISTS kg_entities_fts_au
AFTER UPDATE OF id, name, entity_type ON kg_entities BEGIN
    INSERT INTO kg_entities_fts(kg_entities_fts, rowid, name, entity_type)
        VALUES('delete', old.id, old.name, old.entity_type);
    INSERT INTO kg_entities_fts(rowid, name, entity_type)
        VALUES (new.id, new.name, new.entity_type);
END;
"""


_KG_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS kg_entities (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        entity_type TEXT,
        mentions INTEGER DEFAULT 1,
        centrality REAL DEFAULT 0.0,
        community_id INTEGER DEFAULT 0,
        betweenness REAL DEFAULT 0.0,
        created_at TEXT,
        updated_at TEXT,
        fingerprint TEXT,
        tenant_id TEXT NOT NULL DEFAULT 'default',
        UNIQUE(tenant_id, name, entity_type)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_kg_entities_name ON kg_entities(name)",
    "CREATE INDEX IF NOT EXISTS idx_kg_entities_type ON kg_entities(entity_type)",
    """
    CREATE TABLE IF NOT EXISTS kg_entity_aliases (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        entity_id INTEGER NOT NULL REFERENCES kg_entities(id) ON DELETE CASCADE,
        alias TEXT NOT NULL,
        tenant_id TEXT NOT NULL DEFAULT 'default',
        UNIQUE(tenant_id, entity_id, alias)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_kg_entity_aliases_alias ON kg_entity_aliases(alias)",
    """
    CREATE TABLE IF NOT EXISTS kg_edges (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_id INTEGER NOT NULL REFERENCES kg_entities(id),
        target_id INTEGER NOT NULL REFERENCES kg_entities(id),
        relation TEXT NOT NULL DEFAULT 'related_to',
        weight REAL DEFAULT 1.0,
        created_at TEXT,
        valid_at TEXT,
        invalid_at TEXT,
        tenant_id TEXT NOT NULL DEFAULT 'default'
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_kg_edges_current
        ON kg_edges(tenant_id, source_id, target_id, relation)
        WHERE invalid_at IS NULL
    """,
    "CREATE INDEX IF NOT EXISTS idx_kg_edges_target ON kg_edges(target_id)",
    "CREATE INDEX IF NOT EXISTS idx_kg_edges_relation ON kg_edges(relation)",
    "CREATE INDEX IF NOT EXISTS idx_kg_edges_valid_at ON kg_edges(valid_at)",
    "CREATE INDEX IF NOT EXISTS idx_kg_edges_invalid_at ON kg_edges(invalid_at)",
)

_KG_FTS5_STATEMENTS: tuple[str, ...] = (
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS kg_entities_fts USING fts5(
        name, entity_type, content='kg_entities', content_rowid='id'
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS kg_entities_fts_ai AFTER INSERT ON kg_entities BEGIN
        INSERT INTO kg_entities_fts(rowid, name, entity_type)
            VALUES (new.id, new.name, new.entity_type);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS kg_entities_fts_ad AFTER DELETE ON kg_entities BEGIN
        INSERT INTO kg_entities_fts(kg_entities_fts, rowid, name, entity_type)
            VALUES('delete', old.id, old.name, old.entity_type);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS kg_entities_fts_au
    AFTER UPDATE OF id, name, entity_type ON kg_entities BEGIN
        INSERT INTO kg_entities_fts(kg_entities_fts, rowid, name, entity_type)
            VALUES('delete', old.id, old.name, old.entity_type);
        INSERT INTO kg_entities_fts(rowid, name, entity_type)
            VALUES (new.id, new.name, new.entity_type);
    END
    """,
)

_KG_EXTRACTION_STATS_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS kg_extraction_stats (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        memory_id TEXT NOT NULL,
        entities_extracted INTEGER DEFAULT 0,
        regex_count INTEGER DEFAULT 0,
        llm_count INTEGER DEFAULT 0,
        duration_ms REAL DEFAULT 0,
        error TEXT,
        created_at REAL NOT NULL DEFAULT (strftime('%s', 'now'))
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_kg_extraction_stats_memory
        ON kg_extraction_stats(memory_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_kg_extraction_stats_created
        ON kg_extraction_stats(created_at)
    """,
)

_KG_SCHEMA_REQUIRED_OBJECTS: tuple[str, ...] = (
    "kg_entities",
    "idx_kg_entities_name",
    "idx_kg_entities_type",
    "kg_entity_aliases",
    "idx_kg_entity_aliases_alias",
    "kg_edges",
    "idx_kg_edges_current",
    "idx_kg_edges_target",
    "idx_kg_edges_relation",
    "idx_kg_edges_valid_at",
    "idx_kg_edges_invalid_at",
    "kg_entities_fts",
    "kg_entities_fts_ai",
    "kg_entities_fts_ad",
    "kg_entities_fts_au",
    "kg_extraction_stats",
    "idx_kg_extraction_stats_memory",
    "idx_kg_extraction_stats_created",
)

_KG_SCHEMA_GUARD = _SchemaInitGuard(_KG_SCHEMA_REQUIRED_OBJECTS)


def clear_kg_schema_cache() -> None:
    """Clear the initialized-DB guard cache for ``ensure_kg_schema``."""
    _KG_SCHEMA_GUARD.clear()


def _init_kg_schema_unlocked(conn: AnyConnection) -> bool:
    """Execute KG DDL using individual ``execute()`` calls (never ``executescript()``).

    Returns ``False`` if any guarded DDL/backfill block catches an exception so
    the caller does not permanently cache a partial initialization.
    """
    ok = True
    for stmt in _KG_SCHEMA_STATEMENTS:
        conn.execute(stmt)
    # Schema evolution is managed exclusively by numbered SQL migrations (Rule 4).
    try:
        cols_edges = {
            row[1] for row in conn.execute("PRAGMA table_info(kg_edges)").fetchall()
        }
        missing_edges = {"valid_at", "invalid_at", "tenant_id"} - cols_edges
        if missing_edges:
            logger.debug(
                "ensure_kg_schema: kg_edges missing columns %s; run migrations",
                sorted(missing_edges),
            )

        cols_entities = {
            row[1] for row in conn.execute("PRAGMA table_info(kg_entities)").fetchall()
        }
        missing_entities = {
            "centrality",
            "community_id",
            "betweenness",
            "fingerprint",
            "tenant_id",
        } - cols_entities
        if missing_entities:
            logger.debug(
                "ensure_kg_schema: kg_entities missing columns %s; run migrations",
                sorted(missing_entities),
            )
    except Exception as exc:
        ok = False
        logger.debug("KG schema column check skipped: %s", exc)

    # FTS5 entity search index
    try:
        for stmt in _KG_FTS5_STATEMENTS:
            conn.execute(stmt)
    except Exception as exc:
        ok = False
        logger.debug("KG FTS5 DDL skipped: %s", exc)

    # Backfill FTS if table exists but FTS is empty (first migration)
    try:
        fts_count_row = conn.execute("SELECT COUNT(*) FROM kg_entities_fts").fetchone()
        fts_count = int(fts_count_row[0]) if fts_count_row is not None else 0
        entity_count_row = conn.execute("SELECT COUNT(*) FROM kg_entities").fetchone()
        entity_count = int(entity_count_row[0]) if entity_count_row is not None else 0
        if fts_count == 0 and entity_count > 0:
            conn.execute(
                "INSERT INTO kg_entities_fts(rowid, name, entity_type) "
                "SELECT id, name, entity_type FROM kg_entities"
            )
    except Exception:
        ok = False
        logger.warning("FTS5 table doesn't exist, skipping KG entities FTS backfill")

    # Extraction stats (P2a.2). The migration runner also creates this
    # table, but we create it defensively here so a fresh DB that has
    # not run the migration yet still gets the table when the KG is
    # enabled via ensure_kg_schema().
    try:
        for stmt in _KG_EXTRACTION_STATS_STATEMENTS:
            conn.execute(stmt)
    except Exception as exc:
        ok = False
        logger.debug("kg_extraction_stats table creation skipped: %s", exc)
    return ok


def ensure_kg_schema(
    conn: AnyConnection,
    *,
    _db_key: DbKey | None | _UnsetType = _UNSET,
    _db_size: int | None | _UnsetType = _UNSET,
) -> None:
    """Create KG tables if they don't exist. Also add temporal columns to existing tables.

    Guarded per ``(resolved_db_path, st_dev, st_ino, schema_version)`` and executes
    individual statements without ``executescript()`` so active transactions
    and sagas are never implicitly committed.
    """
    _KG_SCHEMA_GUARD.run(
        conn, _init_kg_schema_unlocked, db_key=_db_key, db_size=_db_size
    )
