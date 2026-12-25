-- Down migration for 084_repair_backlinks_kg_entities_json_idx.
--
-- Reverts the index and trigger additions from migration 084 while preserving
-- all data rows, backlinks FK/tenant_id, and kg_entities.centrality column
-- (matching repo additive rollback precedent in 076_add_missing_columns.down.sql).

DROP INDEX IF EXISTS idx_memories_project;
CREATE INDEX IF NOT EXISTS idx_memories_project
    ON memories(tenant_id, json_extract(metadata, '$.project'))
    WHERE deleted_at IS NULL AND json_valid(metadata);

DROP TRIGGER IF EXISTS kg_entities_fts_ai;
DROP TRIGGER IF EXISTS kg_entities_fts_ad;
DROP TRIGGER IF EXISTS kg_entities_fts_au;

DROP INDEX IF EXISTS idx_kg_entities_name;
DROP INDEX IF EXISTS idx_kg_entities_type;
DROP INDEX IF EXISTS idx_kg_entities_community_id;
DROP INDEX IF EXISTS idx_kg_entities_betweenness;
DROP INDEX IF EXISTS idx_kg_entities_fingerprint;
DROP INDEX IF EXISTS idx_kg_entities_centrality;
