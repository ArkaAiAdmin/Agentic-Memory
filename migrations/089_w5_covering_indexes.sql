-- Migration 089: Add Wave-5 covering/partial/expression indexes (10WH AM W5-E)
--
-- Adds 6 additive indexes eliminating full table scans on hot queries across
-- kg_entities, file_locks, memory_skills, review_schedule, and sessions:
--   1. knowledge_graph/kg_db.py:319         (LOWER(entity_type) lookup)
--   2. save/indexers.py:236                  (mentions > 0 covering scan)
--   3. hooks/memory-coordination.py:163      (active file locks by expires_at)
--   4. skill_extractor.py:890                (content_hash exact dedup lookup)
--   5. spaced_repetition.py:270,285          (due review count & ordering)
--   6. mcp_surface/mcp_session.py:159        (active session fallback lookup)
--
-- Rule 19: strictly additive index changes. Zero table drops, row deletions,
-- or data rewrites.

-- 1. Expression covering index for case-insensitive KG entity type lookups
CREATE INDEX IF NOT EXISTS idx_kg_entities_lower_type
    ON kg_entities(LOWER(entity_type), id, name);

-- 2. Partial covering index for positive-mention KG entities (CRDT sync)
CREATE INDEX IF NOT EXISTS idx_kg_entities_mentions_pos
    ON kg_entities(id, name, entity_type)
    WHERE mentions > 0;

-- 3. Covering index for unexpired file lock checks in coordination hook
CREATE INDEX IF NOT EXISTS idx_file_locks_expires
    ON file_locks(expires_at, locked_by, file_path);

-- 4. Partial covering index for skill content_hash deduplication
CREATE INDEX IF NOT EXISTS idx_memory_skills_content_hash
    ON memory_skills(content_hash, id)
    WHERE content_hash IS NOT NULL;

-- 5. Index for due spaced-repetition review counts and ordered listing
CREATE INDEX IF NOT EXISTS idx_review_schedule_next_review
    ON review_schedule(next_review);

-- 6. Partial index for active session lookups
CREATE INDEX IF NOT EXISTS idx_sessions_active
    ON sessions(id)
    WHERE status = 'active';
