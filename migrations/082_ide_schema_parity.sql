-- Migration 082: Align belief_assertions and memory_skills with Rust ami-memory-local v5 schema (Gate 4 = A).
--
-- Notes:
--   - On a fresh 000..081 DB, belief_assertions lacks content, pinned, superseded_by,
--     supersedes, and source_sessions, and memory_skills lacks epistemic_source and
--     fitness_score (memory_skills.tenant_id already exists from migration 056).
--   - On an already-altered DB where pre-082 belief_lifecycle.py ran raw ALTER TABLE
--     ADD COLUMN with superseded_by TEXT, migration_runner pre-flight skips existing
--     columns, then the Rule-19 CREATE + INSERT INTO ... SELECT rebuild coerces
--     superseded_by and supersedes to INTEGER REFERENCES belief_assertions(id)
--     ON DELETE SET NULL while preserving every row (non-numeric, empty, or dangling
--     references become NULL so PRAGMA foreign_key_check stays clean).

ALTER TABLE belief_assertions ADD COLUMN content TEXT;
ALTER TABLE belief_assertions ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0;
ALTER TABLE belief_assertions ADD COLUMN superseded_by INTEGER REFERENCES belief_assertions(id) ON DELETE SET NULL;
ALTER TABLE belief_assertions ADD COLUMN supersedes INTEGER REFERENCES belief_assertions(id) ON DELETE SET NULL;
ALTER TABLE belief_assertions ADD COLUMN source_sessions TEXT;

CREATE TABLE IF NOT EXISTS belief_assertions_v82 (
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
    pinned INTEGER NOT NULL DEFAULT 0,
    supersedes INTEGER REFERENCES belief_assertions(id) ON DELETE SET NULL,
    superseded_by INTEGER REFERENCES belief_assertions(id) ON DELETE SET NULL,
    content TEXT,
    source_sessions TEXT,
    UNIQUE(fact_id)
);

INSERT INTO belief_assertions_v82 (
    id, fact_id, memory_id, belief_status, confidence, epistemic_source,
    asserting_agent_id, evidence_chain, rationale, certainty_tier,
    last_reviewed_at, review_count, created_at, updated_at, tenant_id,
    pinned, supersedes, superseded_by, content, source_sessions
)
SELECT
    ba.id,
    ba.fact_id,
    ba.memory_id,
    ba.belief_status,
    ba.confidence,
    ba.epistemic_source,
    ba.asserting_agent_id,
    ba.evidence_chain,
    ba.rationale,
    ba.certainty_tier,
    ba.last_reviewed_at,
    ba.review_count,
    ba.created_at,
    ba.updated_at,
    ba.tenant_id,
    COALESCE(ba.pinned, 0),
    CASE
        WHEN ba.supersedes IS NOT NULL
         AND TRIM(CAST(ba.supersedes AS TEXT)) <> ''
         AND TRIM(CAST(ba.supersedes AS TEXT)) NOT GLOB '*[^0-9]*'
         AND EXISTS (
             SELECT 1 FROM belief_assertions target
             WHERE target.id = CAST(TRIM(CAST(ba.supersedes AS TEXT)) AS INTEGER)
         )
        THEN CAST(TRIM(CAST(ba.supersedes AS TEXT)) AS INTEGER)
        ELSE NULL
    END,
    CASE
        WHEN ba.superseded_by IS NOT NULL
         AND TRIM(CAST(ba.superseded_by AS TEXT)) <> ''
         AND TRIM(CAST(ba.superseded_by AS TEXT)) NOT GLOB '*[^0-9]*'
         AND EXISTS (
             SELECT 1 FROM belief_assertions target
             WHERE target.id = CAST(TRIM(CAST(ba.superseded_by AS TEXT)) AS INTEGER)
         )
        THEN CAST(TRIM(CAST(ba.superseded_by AS TEXT)) AS INTEGER)
        ELSE NULL
    END,
    ba.content,
    ba.source_sessions
FROM belief_assertions ba;

DROP TABLE belief_assertions;
ALTER TABLE belief_assertions_v82 RENAME TO belief_assertions;

CREATE INDEX IF NOT EXISTS idx_belief_assertions_status ON belief_assertions(belief_status);
CREATE INDEX IF NOT EXISTS idx_belief_assertions_source ON belief_assertions(epistemic_source);
CREATE INDEX IF NOT EXISTS idx_belief_assertions_certainty ON belief_assertions(certainty_tier);
CREATE INDEX IF NOT EXISTS idx_belief_assertions_confidence ON belief_assertions(confidence);
CREATE INDEX IF NOT EXISTS idx_belief_assertions_agent ON belief_assertions(asserting_agent_id);
CREATE INDEX IF NOT EXISTS idx_belief_assertions_fact ON belief_assertions(fact_id);
CREATE INDEX IF NOT EXISTS idx_belief_assertions_tenant ON belief_assertions(tenant_id);
CREATE INDEX IF NOT EXISTS idx_belief_assertions_tenant_review
    ON belief_assertions (tenant_id, belief_status, confidence, last_reviewed_at);

ALTER TABLE memory_skills ADD COLUMN epistemic_source TEXT NOT NULL DEFAULT 'agent';
ALTER TABLE memory_skills ADD COLUMN fitness_score REAL DEFAULT 1.0;
