-- Down migration for 086_perf_covering_partial_indexes.
-- Drops the 7 covering/partial/expression indexes and restores the unscoped
-- kg_entities_fts_au trigger from v85. Pure index/trigger rollback (zero data
-- loss; canonical NULL values in kg_facts.invalid_at are intentionally kept).

DROP INDEX IF EXISTS idx_memories_concepts_active;
DROP INDEX IF EXISTS idx_kg_facts_active_conf_mentions;
DROP INDEX IF EXISTS idx_kg_facts_source_memory;
DROP INDEX IF EXISTS idx_kg_entities_tenant_lower_name_type;
DROP INDEX IF EXISTS idx_belief_due_review;
DROP INDEX IF EXISTS idx_kg_facts_txn_time;
DROP INDEX IF EXISTS idx_kg_facts_invalid_at;

DROP TRIGGER IF EXISTS kg_entities_fts_au;

CREATE TRIGGER IF NOT EXISTS kg_entities_fts_au AFTER UPDATE ON kg_entities BEGIN
    INSERT INTO kg_entities_fts(kg_entities_fts, rowid, name, entity_type)
    VALUES ('delete', old.id, old.name, old.entity_type);
    INSERT INTO kg_entities_fts(rowid, name, entity_type)
    VALUES (new.id, new.name, new.entity_type);
END;
