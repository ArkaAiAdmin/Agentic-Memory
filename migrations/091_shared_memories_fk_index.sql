-- Migration 091: Add non-partial FK index on shared_memories(source_note_id)
--
-- Split out of merged migration 090 so existing v90 databases preserve
-- their recorded migration 090 SHA256 checksum and upgrade cleanly to v91.
-- SQLite ignores partial indexes during FOREIGN KEY enforcement, so the
-- FK column needs a non-partial leading index to prevent full table scans
-- on parent DELETE/UPDATE.
--
-- Pre-000 legacy DBs may have shared_memories without source_note_id because
-- 000/006 use CREATE TABLE IF NOT EXISTS; migration_runner._ADD_COLUMN_RE
-- skips this additive column guard cleanly when the column already exists.
--
-- Rule 19: strictly additive changes. Zero table drops, row deletions,
-- or data rewrites.

ALTER TABLE shared_memories ADD COLUMN source_note_id TEXT;

-- shared_memories -> memories(id) ON DELETE SET NULL
CREATE INDEX IF NOT EXISTS idx_shared_memories_source_note_id
    ON shared_memories(source_note_id);
