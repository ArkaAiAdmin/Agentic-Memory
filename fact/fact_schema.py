"""Fact schema management for agentic-memory.

Creates and migrates the ``kg_facts`` table, indexes, FTS5 virtual table,
and sync triggers.  Idempotent — safe to call on every connection open.
"""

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


def _current_schema_version() -> int:
    try:
        from infra.migration_runner import SCHEMA_VERSION

        return int(SCHEMA_VERSION)
    except Exception:
        return 0


def _resolve_db_key(conn: AnyConnection) -> tuple[str, int, int] | None:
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
        st_ino = os.stat(resolved).st_ino
    except OSError:
        return None
    return (resolved, int(st_ino), _current_schema_version())


class _SchemaInitGuard:
    """Thread-safe bounded cache preventing redundant DDL per ``(path, st_ino, schema_version)``."""

    def __init__(
        self,
        required_objects: tuple[str, ...],
        max_size: int = _SCHEMA_CACHE_MAX,
    ) -> None:
        self._required_objects = required_objects
        self._max_size = max_size
        self._lock = threading.Lock()
        self._initialized: set[tuple[str, int, int]] = set()
        self._pending: set[tuple[str, int, int]] = set()
        self._mem_initialized: weakref.WeakKeyDictionary[Any, set[int]] = (
            weakref.WeakKeyDictionary()
        )

    def clear(self) -> None:
        with self._lock:
            self._initialized.clear()
            self._pending.clear()
            self._mem_initialized.clear()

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
        init_fn: Callable[[AnyConnection], None],
        *,
        db_key: tuple[str, int, int] | None = None,
    ) -> None:
        key = db_key if db_key is not None else _resolve_db_key(conn)
        if key is not None:
            with self._lock:
                if key in self._initialized:
                    return
                is_pending = key in self._pending
            if is_pending and self._committed_objects_present(key[0]):
                with self._lock:
                    self._pending.discard(key)
                    if len(self._initialized) >= self._max_size:
                        self._initialized.clear()
                    self._initialized.add(key)
                return
            if is_pending:
                with self._lock:
                    self._pending.discard(key)
            init_fn(conn)
            still_in_txn = bool(getattr(conn, "in_transaction", False))
            with self._lock:
                if still_in_txn:
                    if len(self._pending) >= self._max_size:
                        self._pending.clear()
                    self._pending.add(key)
                else:
                    self._pending.discard(key)
                    if len(self._initialized) >= self._max_size:
                        self._initialized.clear()
                    self._initialized.add(key)
            return

        # :memory: or unstat-able connection — never alias via id(conn).
        in_txn = bool(getattr(conn, "in_transaction", False))
        schema_ver = _current_schema_version()
        if not in_txn:
            with self._lock:
                try:
                    versions = self._mem_initialized.get(conn)
                except TypeError:
                    versions = None
                if versions is not None and schema_ver in versions:
                    return
        init_fn(conn)
        if not bool(getattr(conn, "in_transaction", False)):
            with self._lock:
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

_FACTS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS kg_facts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subject TEXT NOT NULL,
    predicate TEXT NOT NULL,
    object TEXT NOT NULL,
    confidence REAL DEFAULT 1.0,
    locked INTEGER DEFAULT 0,
    first_seen REAL,
    last_seen REAL,
    mention_count INTEGER DEFAULT 1,
    source_memory TEXT,
    context TEXT,
    subject_entity_id INTEGER REFERENCES kg_entities(id) ON DELETE SET NULL,
    object_entity_id INTEGER REFERENCES kg_entities(id) ON DELETE SET NULL,
    event_time REAL,
    event_time_granularity TEXT,
    transaction_time REAL,
    valid_at REAL,
    invalid_at REAL,
    superseded_by INTEGER REFERENCES kg_facts(id) ON DELETE SET NULL,
    supersedes INTEGER REFERENCES kg_facts(id) ON DELETE SET NULL,
    contradiction_score REAL DEFAULT 0.0,
    invalidation_reason TEXT,
    belief_status TEXT DEFAULT 'active',
    epistemic_source TEXT DEFAULT 'agent',
    asserting_agent_id TEXT,
    evidence_chain TEXT,
    embedding BLOB,
    fact_type TEXT DEFAULT 'observation',
    is_entailed BOOLEAN DEFAULT 0,
    tenant_id TEXT NOT NULL DEFAULT 'default',
    UNIQUE(subject, predicate, object)
);

CREATE INDEX IF NOT EXISTS idx_kg_facts_predicate ON kg_facts(predicate);
CREATE INDEX IF NOT EXISTS idx_kg_facts_object ON kg_facts(object);
"""


_FACTS_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS kg_facts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        subject TEXT NOT NULL,
        predicate TEXT NOT NULL,
        object TEXT NOT NULL,
        confidence REAL DEFAULT 1.0,
        locked INTEGER DEFAULT 0,
        first_seen REAL,
        last_seen REAL,
        mention_count INTEGER DEFAULT 1,
        source_memory TEXT,
        context TEXT,
        subject_entity_id INTEGER REFERENCES kg_entities(id) ON DELETE SET NULL,
        object_entity_id INTEGER REFERENCES kg_entities(id) ON DELETE SET NULL,
        event_time REAL,
        event_time_granularity TEXT,
        transaction_time REAL,
        valid_at REAL,
        invalid_at REAL,
        superseded_by INTEGER REFERENCES kg_facts(id) ON DELETE SET NULL,
        supersedes INTEGER REFERENCES kg_facts(id) ON DELETE SET NULL,
        contradiction_score REAL DEFAULT 0.0,
        invalidation_reason TEXT,
        belief_status TEXT DEFAULT 'active',
        epistemic_source TEXT DEFAULT 'agent',
        asserting_agent_id TEXT,
        evidence_chain TEXT,
        embedding BLOB,
        fact_type TEXT DEFAULT 'observation',
        is_entailed BOOLEAN DEFAULT 0,
        tenant_id TEXT NOT NULL DEFAULT 'default',
        UNIQUE(subject, predicate, object)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_kg_facts_predicate ON kg_facts(predicate)",
    "CREATE INDEX IF NOT EXISTS idx_kg_facts_object ON kg_facts(object)",
    "CREATE INDEX IF NOT EXISTS idx_kg_facts_fact_type ON kg_facts(fact_type)",
    "CREATE INDEX IF NOT EXISTS idx_kg_facts_belief_status ON kg_facts(belief_status)",
    "CREATE INDEX IF NOT EXISTS idx_kg_facts_epistemic_source ON kg_facts(epistemic_source)",
    "CREATE INDEX IF NOT EXISTS idx_kg_facts_subject_entity ON kg_facts(subject_entity_id)",
    "CREATE INDEX IF NOT EXISTS idx_kg_facts_object_entity ON kg_facts(object_entity_id)",
    "CREATE INDEX IF NOT EXISTS idx_kg_facts_validity ON kg_facts(valid_at, invalid_at)",
    "CREATE INDEX IF NOT EXISTS idx_kg_facts_superseded_by ON kg_facts(superseded_by)",
    "CREATE INDEX IF NOT EXISTS idx_kg_facts_event_time ON kg_facts(event_time)",
    "CREATE INDEX IF NOT EXISTS idx_kg_facts_tenant ON kg_facts(tenant_id)",
    # T20 (2026-06-23): kg_facts FTS5 index (idempotent with migration 020_kg_facts_fts.sql).
    (
        "CREATE VIRTUAL TABLE IF NOT EXISTS kg_facts_fts USING fts5("
        "subject, predicate, object, context, "
        "content='kg_facts', content_rowid='id', "
        "tokenize='porter unicode61'"
        ")"
    ),
    (
        "CREATE TRIGGER IF NOT EXISTS kg_facts_fts_ai AFTER INSERT ON kg_facts BEGIN "
        "INSERT INTO kg_facts_fts(rowid, subject, predicate, object, context) "
        "VALUES (new.id, COALESCE(new.subject, ''), COALESCE(new.predicate, ''), "
        "COALESCE(new.object, ''), COALESCE(new.context, '')); "
        "END"
    ),
    (
        "CREATE TRIGGER IF NOT EXISTS kg_facts_fts_ad AFTER DELETE ON kg_facts BEGIN "
        "INSERT INTO kg_facts_fts(kg_facts_fts, rowid, subject, predicate, object, context) "
        "VALUES('delete', old.id, COALESCE(old.subject, ''), COALESCE(old.predicate, ''), "
        "COALESCE(old.object, ''), COALESCE(old.context, '')); "
        "END"
    ),
    (
        "CREATE TRIGGER IF NOT EXISTS kg_facts_fts_au AFTER UPDATE ON kg_facts BEGIN "
        "INSERT INTO kg_facts_fts(kg_facts_fts, rowid, subject, predicate, object, context) "
        "VALUES('delete', old.id, COALESCE(old.subject, ''), COALESCE(old.predicate, ''), "
        "COALESCE(old.object, ''), COALESCE(old.context, '')); "
        "INSERT INTO kg_facts_fts(rowid, subject, predicate, object, context) "
        "VALUES (new.id, COALESCE(new.subject, ''), COALESCE(new.predicate, ''), "
        "COALESCE(new.object, ''), COALESCE(new.context, '')); "
        "END"
    ),
)

_FACTS_SCHEMA_GUARD = _SchemaInitGuard(
    (
        "kg_facts",
        "idx_kg_facts_predicate",
        "idx_kg_facts_object",
        "idx_kg_facts_fact_type",
        "idx_kg_facts_belief_status",
        "idx_kg_facts_epistemic_source",
        "idx_kg_facts_subject_entity",
        "idx_kg_facts_object_entity",
        "idx_kg_facts_validity",
        "idx_kg_facts_superseded_by",
        "idx_kg_facts_event_time",
        "idx_kg_facts_tenant",
        "kg_facts_fts",
        "kg_facts_fts_ai",
        "kg_facts_fts_ad",
        "kg_facts_fts_au",
    )
)


def clear_facts_schema_cache() -> None:
    """Clear the initialized-DB guard cache for ``ensure_facts_schema``."""
    _FACTS_SCHEMA_GUARD.clear()


def _init_facts_schema_unlocked(conn: AnyConnection) -> None:
    for stmt in _FACTS_SCHEMA_STATEMENTS:
        conn.execute(stmt)


def ensure_facts_schema(
    conn: AnyConnection,
    *,
    _db_key: tuple[str, int, int] | None = None,
) -> None:
    """Create the ``kg_facts`` table and indexes if they don't exist.

    Idempotent and guarded per ``(resolved_db_path, st_ino, schema_version)``.
    Executes individual statements instead of ``executescript()`` so active
    transactions and sagas are never implicitly committed.
    """
    _FACTS_SCHEMA_GUARD.run(conn, _init_facts_schema_unlocked, db_key=_db_key)
