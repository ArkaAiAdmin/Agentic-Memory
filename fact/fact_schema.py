"""Fact schema management for agentic-memory.

Creates and migrates the ``kg_facts`` table, indexes, FTS5 virtual table,
and sync triggers.  Idempotent — safe to call on every connection open.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from knowledge_graph.kg_schema import _UNSET, DbKey, _SchemaInitGuard, _UnsetType

if TYPE_CHECKING:
    from infra.db import AnyConnection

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


def _init_facts_schema_unlocked(conn: AnyConnection) -> bool:
    for stmt in _FACTS_SCHEMA_STATEMENTS:
        conn.execute(stmt)
    return True


def ensure_facts_schema(
    conn: AnyConnection,
    *,
    _db_key: DbKey | None | _UnsetType = _UNSET,
    _db_size: int | None | _UnsetType = _UNSET,
) -> None:
    """Create the ``kg_facts`` table and indexes if they don't exist.

    Idempotent and guarded per ``(resolved_db_path, st_dev, st_ino, schema_version)``.
    Executes individual statements instead of ``executescript()`` so active
    transactions and sagas are never implicitly committed.
    """
    _FACTS_SCHEMA_GUARD.run(
        conn, _init_facts_schema_unlocked, db_key=_db_key, db_size=_db_size
    )
