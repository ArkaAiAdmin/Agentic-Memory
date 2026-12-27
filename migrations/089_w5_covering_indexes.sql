-- Migration 089: Add Wave-5 covering/partial/expression indexes (10WH AM W5-E)
--
-- Adds 6 additive indexes eliminating full table scans and TEMP B-TREE sorts
-- on hot queries across kg_entities, file_locks, memory_skills,
-- review_schedule, and sessions:
--   1. knowledge_graph/kg_db.py:114,128,319,335  (tenant + LOWER(entity_type) + mentions DESC)
--   2. save/indexers.py:236                      (mentions > 0 covering scan)
--   3. hooks/memory-coordination.py:163          (active file locks by expires_at)
--   4. skill_extractor.py:890                    (content_hash exact dedup lookup)
--   5. spaced_repetition.py:270,285              (due review count & ordering)
--   6. mcp_surface/mcp_session.py:159            (active session latest lookup)
--
-- Rule 19: strictly additive index changes. Zero table drops, row deletions,
-- or data rewrites.

-- 1. Tenant-scoped expression covering index for case-insensitive KG entity type lookups
--    (eliminates table lookups and TEMP B-TREE sort; SQLite appends INTEGER PRIMARY KEY id).
CREATE INDEX IF NOT EXISTS idx_kg_entities_lower_type
    ON kg_entities(tenant_id, LOWER(entity_type), mentions DESC, name);

-- 2. Partial covering index for positive-mention KG entities (CRDT sync;
--    SQLite appends INTEGER PRIMARY KEY id).
CREATE INDEX IF NOT EXISTS idx_kg_entities_mentions_pos
    ON kg_entities(name, entity_type)
    WHERE mentions > 0;

-- 3. Covering index for unexpired file lock checks in coordination hook
CREATE INDEX IF NOT EXISTS idx_file_locks_expires
    ON file_locks(expires_at, locked_by, file_path);

-- 4. Partial covering index for skill content_hash deduplication
--    (SQLite appends INTEGER PRIMARY KEY id).
CREATE INDEX IF NOT EXISTS idx_memory_skills_content_hash
    ON memory_skills(content_hash)
    WHERE content_hash IS NOT NULL;

-- 5. Index for due spaced-repetition review counts and ordered listing
CREATE INDEX IF NOT EXISTS idx_review_schedule_next_review
    ON review_schedule(next_review);

-- 6. Partial covering index for active session latest lookups
--    (eliminates table lookups and TEMP B-TREE sort for both agent="" and agent=X).
CREATE INDEX IF NOT EXISTS idx_sessions_active
    ON sessions(started_at DESC, agent_id, id)
    WHERE status = 'active';
