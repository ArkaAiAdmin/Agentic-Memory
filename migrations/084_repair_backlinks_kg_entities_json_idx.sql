-- Migration 084: Repair backlinks, kg_entities, and idx_memories_project (Wave 1 P0).
--
-- Fixes three P0 migration/schema defects found in the 2026-12-25 audit:
--   1. P0-M1: Recover any rows stranded in backlinks_backup by the deleted
--      _migrate_add_fk_constraints() FK-stripping block, drop backlinks_backup,
--      remove orphan backlinks whose source_id is missing from memories, and
--      rebuild backlinks with source_id -> memories(id) ON DELETE CASCADE,
--      tenant_id NOT NULL DEFAULT 'default', idx_backlinks_target_id, and
--      idx_backlinks_tenant. Works identically on both 2-col damaged v83 DBs
--      and 3-col fresh SQL-only v83 DBs.
--   2. P0-M3: Restore kg_entities.centrality (dropped by migration 078),
--      recreate the 6 lost kg_entities indexes, and recreate the 3
--      kg_entities_fts sync triggers in SQL.
--   3. P0-M2: Normalize memories.metadata = '' to NULL and rebuild
--      idx_memories_project with AND json_valid(metadata) so empty or
--      malformed JSON metadata never crashes upgrades or writes.
--
-- Rule 19: Data-preserving rebuilds only (CREATE + INSERT OR IGNORE INTO ... SELECT).

-- ---------------------------------------------------------------------------
-- 1. backlinks recovery & canonical rebuild (P0-M1)
-- ---------------------------------------------------------------------------
-- Ensure backlinks_backup exists so SELECT FROM backlinks_backup works on
-- fresh SQL-only v83 DBs that never ran the buggy Python FK-stripping block.
CREATE TABLE IF NOT EXISTS backlinks_backup (
    source_id TEXT,
    target_id TEXT,
    tenant_id TEXT
);

-- Ensure backlinks_backup.tenant_id exists for pre-078 damaged 2-col backups
-- (migration_runner pre-flight skips this when tenant_id is already present).
ALTER TABLE backlinks_backup ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default';

-- Ensure backlinks.tenant_id exists before copying from a damaged 2-col table
-- (migration_runner pre-flight skips this when tenant_id is already present).
ALTER TABLE backlinks ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default';

CREATE TABLE IF NOT EXISTS backlinks_v84 (
    source_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    target_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL DEFAULT 'default',
    PRIMARY KEY (source_id, target_id)
);

-- Copy existing valid (non-orphan) backlinks rows.
INSERT OR IGNORE INTO backlinks_v84 (source_id, target_id, tenant_id)
SELECT source_id, target_id, COALESCE(NULLIF(tenant_id, ''), 'default')
FROM backlinks
WHERE source_id IS NOT NULL
  AND target_id IS NOT NULL
  AND source_id IN (SELECT id FROM memories);

-- Always merge valid (non-orphan) rows stranded in backlinks_backup, even
-- if post-wipe writes already populated backlinks.
INSERT OR IGNORE INTO backlinks_v84 (source_id, target_id, tenant_id)
SELECT source_id, target_id, COALESCE(NULLIF(tenant_id, ''), 'default')
FROM backlinks_backup
WHERE source_id IS NOT NULL
  AND target_id IS NOT NULL
  AND source_id IN (SELECT id FROM memories);

-- On PK collision where live backlinks holds 'default' and backlinks_backup
-- preserves a non-default tenant_id, keep the non-default tenant_id.
UPDATE backlinks_v84
SET tenant_id = (
    SELECT b.tenant_id
    FROM backlinks_backup b
    WHERE b.source_id = backlinks_v84.source_id
      AND b.target_id = backlinks_v84.target_id
      AND NULLIF(b.tenant_id, '') IS NOT NULL
      AND b.tenant_id != 'default'
    LIMIT 1
)
WHERE tenant_id = 'default'
  AND EXISTS (
      SELECT 1
      FROM backlinks_backup b
      WHERE b.source_id = backlinks_v84.source_id
        AND b.target_id = backlinks_v84.target_id
        AND NULLIF(b.tenant_id, '') IS NOT NULL
        AND b.tenant_id != 'default'
  );

DROP TABLE IF EXISTS backlinks_backup;
DROP TABLE backlinks;
ALTER TABLE backlinks_v84 RENAME TO backlinks;

CREATE INDEX IF NOT EXISTS idx_backlinks_target_id ON backlinks(target_id);
CREATE INDEX IF NOT EXISTS idx_backlinks_tenant ON backlinks(tenant_id);

-- ---------------------------------------------------------------------------
-- 2. kg_entities column, indexes, and FTS5 sync triggers restoration (P0-M3)
-- ---------------------------------------------------------------------------
ALTER TABLE kg_entities ADD COLUMN centrality REAL DEFAULT 0.0;

CREATE INDEX IF NOT EXISTS idx_kg_entities_name ON kg_entities(name);
CREATE INDEX IF NOT EXISTS idx_kg_entities_type ON kg_entities(entity_type);
CREATE INDEX IF NOT EXISTS idx_kg_entities_community_id ON kg_entities(community_id);
CREATE INDEX IF NOT EXISTS idx_kg_entities_betweenness ON kg_entities(betweenness);
CREATE INDEX IF NOT EXISTS idx_kg_entities_fingerprint ON kg_entities(fingerprint);
CREATE INDEX IF NOT EXISTS idx_kg_entities_centrality ON kg_entities(centrality);

CREATE VIRTUAL TABLE IF NOT EXISTS kg_entities_fts USING fts5(
    name, entity_type, content='kg_entities', content_rowid='id'
);

DROP TRIGGER IF EXISTS kg_entities_fts_ai;
DROP TRIGGER IF EXISTS kg_entities_fts_ad;
DROP TRIGGER IF EXISTS kg_entities_fts_au;

CREATE TRIGGER IF NOT EXISTS kg_entities_fts_ai AFTER INSERT ON kg_entities BEGIN
    INSERT INTO kg_entities_fts(rowid, name, entity_type)
    VALUES (new.id, new.name, new.entity_type);
END;

CREATE TRIGGER IF NOT EXISTS kg_entities_fts_ad AFTER DELETE ON kg_entities BEGIN
    INSERT INTO kg_entities_fts(kg_entities_fts, rowid, name, entity_type)
    VALUES ('delete', old.id, old.name, old.entity_type);
END;

CREATE TRIGGER IF NOT EXISTS kg_entities_fts_au AFTER UPDATE ON kg_entities BEGIN
    INSERT INTO kg_entities_fts(kg_entities_fts, rowid, name, entity_type)
    VALUES ('delete', old.id, old.name, old.entity_type);
    INSERT INTO kg_entities_fts(rowid, name, entity_type)
    VALUES (new.id, new.name, new.entity_type);
END;

-- Resync external-content FTS5 index with any kg_entities rows written while
-- triggers were absent in v78-v83.
INSERT INTO kg_entities_fts(kg_entities_fts) VALUES('rebuild');

-- ---------------------------------------------------------------------------
-- 3. idx_memories_project JSON safety guard (P0-M2)
-- ---------------------------------------------------------------------------
UPDATE memories SET metadata = NULL WHERE metadata = '';

DROP INDEX IF EXISTS idx_memories_project;

CREATE INDEX IF NOT EXISTS idx_memories_project
    ON memories(tenant_id, json_extract(metadata, '$.project'))
    WHERE deleted_at IS NULL AND json_valid(metadata);
