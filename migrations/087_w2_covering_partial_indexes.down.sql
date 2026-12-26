-- Down migration for 087_w2_covering_partial_indexes.
-- Drops the 3 additive indexes and restores the unscoped kg_facts_fts_au
-- trigger from v86 (migration 020). Pure index/trigger rollback (zero data
-- loss).

DROP INDEX IF EXISTS idx_memories_high_imp_active;
DROP INDEX IF EXISTS idx_memories_pinned_active;
DROP INDEX IF EXISTS idx_belief_assertions_memory_tenant;

DROP TRIGGER IF EXISTS kg_facts_fts_au;

CREATE TRIGGER IF NOT EXISTS kg_facts_fts_au AFTER UPDATE ON kg_facts BEGIN
    INSERT INTO kg_facts_fts(kg_facts_fts, rowid, subject, predicate, object, context)
    VALUES('delete', old.id, old.subject, old.predicate, old.object, old.context);
    INSERT INTO kg_facts_fts(rowid, subject, predicate, object, context)
    VALUES (new.id, new.subject, new.predicate, new.object, new.context);
END;
