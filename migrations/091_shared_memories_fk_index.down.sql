-- Down migration for 091_shared_memories_fk_index.
-- Drops the additive non-partial FK index on shared_memories(source_note_id).
-- Leaves source_note_id column intact because it originates in
-- 000_base_schema.sql / 006_check_constraints_and_indexes.sql (zero data loss).

DROP INDEX IF EXISTS idx_shared_memories_source_note_id;
