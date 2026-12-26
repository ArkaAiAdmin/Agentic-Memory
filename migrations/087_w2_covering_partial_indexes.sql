-- Migration 087: Add Wave-2 covering/partial indexes and scope kg_facts_fts_au
--
-- Adds 3 additive indexes for hot recall and belief lookup queries and scopes
-- the kg_facts_fts_au trigger so non-FTS column updates (confidence,
-- belief_status, invalid_at, etc.) skip FTS5 delete+reinsert work.
--
-- Rule 19: strictly additive index/trigger changes. Zero table drops, row
-- deletions, or data rewrites.

-- 1. High-importance active memories (tenant-scoped, ordered DESC)
CREATE INDEX IF NOT EXISTS idx_memories_high_imp_active
    ON memories(tenant_id, importance DESC, fitness_score DESC)
    WHERE deleted_at IS NULL AND importance >= 4;

-- 2. Pinned active memories (tenant-scoped, ordered DESC)
CREATE INDEX IF NOT EXISTS idx_memories_pinned_active
    ON memories(tenant_id, importance DESC, fitness_score DESC)
    WHERE pinned = 1 AND deleted_at IS NULL;

-- 3. Belief assertion lookup by (memory_id, tenant_id)
CREATE INDEX IF NOT EXISTS idx_belief_assertions_memory_tenant
    ON belief_assertions(memory_id, tenant_id);

-- 4. Scope kg_facts_fts_au trigger to FTS-indexed columns plus rowid key `id`
--    (kg_facts_fts uses content='kg_facts', content_rowid='id', matching
--    migration 086's kg_entities_fts_au convention). Non-FTS updates such as
--    confidence, belief_status, and invalid_at no longer fire FTS5 writes.
DROP TRIGGER IF EXISTS kg_facts_fts_au;

CREATE TRIGGER IF NOT EXISTS kg_facts_fts_au
AFTER UPDATE OF id, subject, predicate, object, context ON kg_facts BEGIN
    INSERT INTO kg_facts_fts(kg_facts_fts, rowid, subject, predicate, object, context)
    VALUES('delete', old.id, old.subject, old.predicate, old.object, old.context);
    INSERT INTO kg_facts_fts(rowid, subject, predicate, object, context)
    VALUES (new.id, new.subject, new.predicate, new.object, new.context);
END;
