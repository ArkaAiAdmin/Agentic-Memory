"""Belief assertions schema for agentic-memory.

The ``belief_assertions`` table stores the agent's model of its own
knowledge state — distinguishing "what is true" (kg_facts) from
"what I believe" (belief_assertions) and the evidence that connects them.

Every kg_facts row MAY have a corresponding belief_assertions row
(the belief layer is additive — does not change kg_facts semantics).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from knowledge_graph.kg_schema import _UNSET, DbKey, _SchemaInitGuard, _UnsetType

if TYPE_CHECKING:
    from infra.db import AnyConnection

_BELIEF_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS belief_assertions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fact_id INTEGER REFERENCES kg_facts(id) ON DELETE CASCADE,
    memory_id TEXT REFERENCES memories(id) ON DELETE SET NULL,
    belief_status TEXT NOT NULL DEFAULT 'active',
    confidence REAL DEFAULT 1.0,
    epistemic_source TEXT NOT NULL DEFAULT 'agent',
    asserting_agent_id TEXT,
    evidence_chain TEXT,
    rationale TEXT,
    certainty_tier TEXT DEFAULT 'likely',
    last_reviewed_at REAL,
    review_count INTEGER DEFAULT 0,
    created_at REAL,
    updated_at REAL,
    tenant_id TEXT NOT NULL DEFAULT 'default',
    UNIQUE(fact_id)
);

CREATE INDEX IF NOT EXISTS idx_belief_assertions_source ON belief_assertions(epistemic_source);
CREATE INDEX IF NOT EXISTS idx_belief_assertions_certainty ON belief_assertions(certainty_tier);
CREATE INDEX IF NOT EXISTS idx_belief_assertions_confidence ON belief_assertions(confidence);
CREATE INDEX IF NOT EXISTS idx_belief_assertions_agent ON belief_assertions(asserting_agent_id);
"""


_BELIEF_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS belief_assertions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        fact_id INTEGER REFERENCES kg_facts(id) ON DELETE CASCADE,
        memory_id TEXT REFERENCES memories(id) ON DELETE SET NULL,
        belief_status TEXT NOT NULL DEFAULT 'active',
        confidence REAL DEFAULT 1.0,
        epistemic_source TEXT NOT NULL DEFAULT 'agent',
        asserting_agent_id TEXT,
        evidence_chain TEXT,
        rationale TEXT,
        certainty_tier TEXT DEFAULT 'likely',
        last_reviewed_at REAL,
        review_count INTEGER DEFAULT 0,
        created_at REAL,
        updated_at REAL,
        tenant_id TEXT NOT NULL DEFAULT 'default',
        UNIQUE(fact_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_belief_assertions_source ON belief_assertions(epistemic_source)",
    "CREATE INDEX IF NOT EXISTS idx_belief_assertions_certainty ON belief_assertions(certainty_tier)",
    "CREATE INDEX IF NOT EXISTS idx_belief_assertions_confidence ON belief_assertions(confidence)",
    "CREATE INDEX IF NOT EXISTS idx_belief_assertions_agent ON belief_assertions(asserting_agent_id)",
)

_BELIEF_SCHEMA_GUARD = _SchemaInitGuard(
    (
        "belief_assertions",
        "idx_belief_assertions_source",
        "idx_belief_assertions_certainty",
        "idx_belief_assertions_confidence",
        "idx_belief_assertions_agent",
    )
)


def clear_beliefs_schema_cache() -> None:
    """Clear the initialized-DB guard cache for ``ensure_beliefs_schema``."""
    _BELIEF_SCHEMA_GUARD.clear()


def _init_beliefs_schema_unlocked(conn: AnyConnection) -> bool:
    for stmt in _BELIEF_SCHEMA_STATEMENTS:
        conn.execute(stmt)
    return True


def ensure_beliefs_schema(
    conn: AnyConnection,
    *,
    _db_key: DbKey | None | _UnsetType = _UNSET,
    _db_size: int | None | _UnsetType = _UNSET,
) -> None:
    """Create the ``belief_assertions`` table and indexes if they don't exist.

    Idempotent and guarded per ``(resolved_db_path, st_dev, st_ino, schema_version)``.
    Executes individual statements instead of ``executescript()`` so active
    transactions and sagas are never implicitly committed.
    """
    _BELIEF_SCHEMA_GUARD.run(
        conn, _init_beliefs_schema_unlocked, db_key=_db_key, db_size=_db_size
    )
