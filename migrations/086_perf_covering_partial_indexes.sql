-- Migration 086: Add perf covering/partial indexes, normalize invalid_at, and scope kg_entities_fts_au
--
-- Adds 7 covering/partial/expression indexes for hot KG, fact, belief, and
-- concept queries, normalizes legacy empty-string kg_facts.invalid_at to NULL,
-- and scopes kg_entities_fts_au trigger to OF id, name, entity_type.
--
-- Rule 19: strictly additive index/trigger changes plus canonical NULL
-- normalization for legacy invalid_at='' rows (column type is REAL). Zero
-- table drops or row deletions.

-- 1. Normalize legacy empty-string invalid_at values (REAL column) to NULL so
--    partial indexes on invalid_at IS NULL match every active fact row and
--    ORDER BY COALESCE(invalid_at, transaction_time) DESC never sorts '' above
--    epoch timestamps.
UPDATE kg_facts SET invalid_at = NULL WHERE invalid_at = '';

-- 2. Concept map loader (search/enrichment.py:_load_concept_map)
--    Covering partial index eliminates full memories table scan.
CREATE INDEX IF NOT EXISTS idx_memories_concepts_active
    ON memories(tenant_id, id, metadata)
    WHERE category = 'concepts' AND deleted_at IS NULL;

-- 3. Active facts list sorted by confidence DESC, mention_count DESC
--    (fact/fact_search.py:facts_list)
CREATE INDEX IF NOT EXISTS idx_kg_facts_active_conf_mentions
    ON kg_facts(tenant_id, confidence DESC, mention_count DESC)
    WHERE superseded_by IS NULL AND invalid_at IS NULL;

-- 4. Facts by source_memory (fact/fact_temporal.py:invalidate_stale_facts AND
--    cron/cron_promote_drafts.py:_has_kg_or_backlinks). Composite
--    (source_memory, invalid_at) serves both invalid_at IS NULL and unfiltered
--    COUNT(*) lookups via covering index seek.
CREATE INDEX IF NOT EXISTS idx_kg_facts_source_memory
    ON kg_facts(source_memory, invalid_at);

-- 5. Case-insensitive entity lookup (knowledge_graph/kg_db.py:_upsert_entity)
CREATE INDEX IF NOT EXISTS idx_kg_entities_tenant_lower_name_type
    ON kg_entities(tenant_id, LOWER(name), LOWER(entity_type));

-- 6. Coverage-first belief review ordering
--    (belief/belief_lifecycle.py:get_beliefs_due_for_review)
CREATE INDEX IF NOT EXISTS idx_belief_due_review
    ON belief_assertions(
        tenant_id,
        belief_status,
        (last_reviewed_at IS NOT NULL) ASC,
        last_reviewed_at ASC,
        confidence ASC
    );

-- 7. Temporal fact change feed (fact/fact_temporal.py:query_facts_changed_since)
CREATE INDEX IF NOT EXISTS idx_kg_facts_txn_time
    ON kg_facts(transaction_time DESC, invalid_at);

CREATE INDEX IF NOT EXISTS idx_kg_facts_invalid_at
    ON kg_facts(invalid_at DESC)
    WHERE invalid_at IS NOT NULL;

-- 8. Scope kg_entities_fts_au trigger so centrality/betweenness/community_id/
--    mentions updates skip delete+reinsert into FTS5.
DROP TRIGGER IF EXISTS kg_entities_fts_au;

CREATE TRIGGER IF NOT EXISTS kg_entities_fts_au
AFTER UPDATE OF id, name, entity_type ON kg_entities BEGIN
    INSERT INTO kg_entities_fts(kg_entities_fts, rowid, name, entity_type)
    VALUES ('delete', old.id, old.name, old.entity_type);
    INSERT INTO kg_entities_fts(rowid, name, entity_type)
    VALUES (new.id, new.name, new.entity_type);
END;
