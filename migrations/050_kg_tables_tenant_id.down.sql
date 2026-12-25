-- 050 down: Remove tenant_id from KG tables.
-- SQLite 3.42+ supports DROP COLUMN. Drop dependent indexes first,
-- then drop the columns — SQLite refuses to drop a column that is
-- still referenced by a live index.

DROP INDEX IF EXISTS idx_kg_entities_tenant;
DROP INDEX IF EXISTS idx_kg_facts_tenant;
DROP TRIGGER IF EXISTS kg_entities_fts_ai;
DROP TRIGGER IF EXISTS kg_entities_fts_ad;
DROP TRIGGER IF EXISTS kg_entities_fts_au;
DROP TABLE IF EXISTS kg_entities_fts;
ALTER TABLE kg_entities DROP COLUMN tenant_id;
ALTER TABLE kg_facts DROP COLUMN tenant_id;

-- Recreate kg_entities_fts virtual table, rebuild index, and restore sync triggers
-- (dropped above only because SQLite blocks DROP COLUMN while triggers reference the table).
CREATE VIRTUAL TABLE IF NOT EXISTS kg_entities_fts USING fts5(
    name, entity_type, content='kg_entities', content_rowid='id'
);
INSERT INTO kg_entities_fts(kg_entities_fts) VALUES('rebuild');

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
