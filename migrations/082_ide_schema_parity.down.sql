-- Roll back migration 082: restore exact v81 belief_assertions and memory_skills schemas
-- while preserving all pre-082 columns and rows (memory_skills.tenant_id stays from migration 056).

CREATE TABLE IF NOT EXISTS belief_assertions_pre082 (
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

INSERT INTO belief_assertions_pre082 (
    id, fact_id, memory_id, belief_status, confidence, epistemic_source,
    asserting_agent_id, evidence_chain, rationale, certainty_tier,
    last_reviewed_at, review_count, created_at, updated_at, tenant_id
)
SELECT
    id, fact_id, memory_id, belief_status, confidence, epistemic_source,
    asserting_agent_id, evidence_chain, rationale, certainty_tier,
    last_reviewed_at, review_count, created_at, updated_at, tenant_id
FROM belief_assertions;

DROP TABLE belief_assertions;
ALTER TABLE belief_assertions_pre082 RENAME TO belief_assertions;

CREATE INDEX IF NOT EXISTS idx_belief_assertions_status ON belief_assertions(belief_status);
CREATE INDEX IF NOT EXISTS idx_belief_assertions_source ON belief_assertions(epistemic_source);
CREATE INDEX IF NOT EXISTS idx_belief_assertions_certainty ON belief_assertions(certainty_tier);
CREATE INDEX IF NOT EXISTS idx_belief_assertions_confidence ON belief_assertions(confidence);
CREATE INDEX IF NOT EXISTS idx_belief_assertions_agent ON belief_assertions(asserting_agent_id);
CREATE INDEX IF NOT EXISTS idx_belief_assertions_fact ON belief_assertions(fact_id);
CREATE INDEX IF NOT EXISTS idx_belief_assertions_tenant ON belief_assertions(tenant_id);
CREATE INDEX IF NOT EXISTS idx_belief_assertions_tenant_review
    ON belief_assertions (tenant_id, belief_status, confidence, last_reviewed_at);

CREATE TABLE IF NOT EXISTS memory_skills_pre082 (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL UNIQUE,
    source_memory_id TEXT,
    topic           TEXT,
    description     TEXT,
    triggers        TEXT DEFAULT '[]',
    steps           TEXT DEFAULT '[]',
    content_hash    TEXT,
    hit_count       INTEGER DEFAULT 0,
    last_used_at    REAL,
    created_at      REAL NOT NULL,
    updated_at      REAL NOT NULL,
    hit_vector      TEXT DEFAULT '{}',
    last_used_vector TEXT DEFAULT '{}',
    logical_clock   INTEGER DEFAULT 0,
    tenant_id       TEXT NOT NULL DEFAULT 'default'
);

INSERT INTO memory_skills_pre082 (
    id, name, source_memory_id, topic, description, triggers, steps,
    content_hash, hit_count, last_used_at, created_at, updated_at,
    hit_vector, last_used_vector, logical_clock, tenant_id
)
SELECT
    id, name, source_memory_id, topic, description, triggers, steps,
    content_hash, hit_count, last_used_at, created_at, updated_at,
    hit_vector, last_used_vector, logical_clock, tenant_id
FROM memory_skills;

DROP TABLE memory_skills;
ALTER TABLE memory_skills_pre082 RENAME TO memory_skills;

CREATE INDEX IF NOT EXISTS idx_memory_skills_topic ON memory_skills(topic);
CREATE INDEX IF NOT EXISTS idx_memory_skills_hit ON memory_skills(hit_count DESC);
CREATE INDEX IF NOT EXISTS idx_memory_skills_tenant ON memory_skills(tenant_id);
