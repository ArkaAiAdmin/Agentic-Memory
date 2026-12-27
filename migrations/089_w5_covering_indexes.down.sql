-- Down migration for 089_w5_covering_indexes.
-- Drops the 6 additive covering/partial/expression indexes.
-- Pure index rollback (zero data loss).

DROP INDEX IF EXISTS idx_kg_entities_lower_type;
DROP INDEX IF EXISTS idx_kg_entities_mentions_pos;
DROP INDEX IF EXISTS idx_file_locks_expires;
DROP INDEX IF EXISTS idx_memory_skills_content_hash;
DROP INDEX IF EXISTS idx_review_schedule_next_review;
DROP INDEX IF EXISTS idx_sessions_active;
