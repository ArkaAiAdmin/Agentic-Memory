-- Migration 090: Add non-partial indexes for all 12 unindexed FOREIGN KEY columns (10WH AM W7-A)
--
-- SQLite ignores partial indexes during FOREIGN KEY enforcement, so every
-- referenced FK column needs a non-partial index whose leading column matches
-- the FK column to prevent full table scans on parent DELETE/UPDATE.
--
-- Rule 19: strictly additive index changes. Zero table drops, row deletions,
-- or data rewrites.

-- belief_assertions -> belief_assertions(id) ON DELETE SET NULL
CREATE INDEX IF NOT EXISTS idx_belief_assertions_superseded_by
    ON belief_assertions(superseded_by);

CREATE INDEX IF NOT EXISTS idx_belief_assertions_supersedes
    ON belief_assertions(supersedes);

-- belief_review_queue -> belief_assertions(id) ON DELETE CASCADE
CREATE INDEX IF NOT EXISTS idx_belief_review_queue_belief_id
    ON belief_review_queue(belief_id);

-- decision_threads -> decision_threads(id) ON DELETE NO ACTION
CREATE INDEX IF NOT EXISTS idx_decision_threads_superseded_by
    ON decision_threads(superseded_by);

-- kg_facts -> kg_facts(id) ON DELETE SET NULL
CREATE INDEX IF NOT EXISTS idx_kg_facts_supersedes
    ON kg_facts(supersedes);

-- session_compaction_log -> memories(id) ON DELETE NO ACTION
CREATE INDEX IF NOT EXISTS idx_session_compaction_log_summary_note_id
    ON session_compaction_log(summary_note_id);

-- sessions -> memories(id) ON DELETE NO ACTION
CREATE INDEX IF NOT EXISTS idx_sessions_summary_note_id
    ON sessions(summary_note_id);

-- sessions -> sessions(id) ON DELETE NO ACTION
CREATE INDEX IF NOT EXISTS idx_sessions_parent_session_id
    ON sessions(parent_session_id);

-- shared_memories -> memories(id) ON DELETE SET NULL
CREATE INDEX IF NOT EXISTS idx_shared_memories_source_note_id
    ON shared_memories(source_note_id);

-- shared_tasks -> shared_tasks(id) ON DELETE NO ACTION
CREATE INDEX IF NOT EXISTS idx_shared_tasks_depends_on
    ON shared_tasks(depends_on);

-- thread_events -> memories(id) ON DELETE NO ACTION
CREATE INDEX IF NOT EXISTS idx_thread_events_memory_id
    ON thread_events(memory_id);

-- thread_events -> sessions(id) ON DELETE NO ACTION
CREATE INDEX IF NOT EXISTS idx_thread_events_session_id
    ON thread_events(session_id);
