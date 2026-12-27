-- Down migration for 090_fk_indexes.
-- Drops the 12 additive non-partial FK indexes.
-- Pure index rollback (zero data loss).

DROP INDEX IF EXISTS idx_belief_assertions_superseded_by;
DROP INDEX IF EXISTS idx_belief_assertions_supersedes;
DROP INDEX IF EXISTS idx_belief_review_queue_belief_id;
DROP INDEX IF EXISTS idx_decision_threads_superseded_by;
DROP INDEX IF EXISTS idx_kg_facts_supersedes;
DROP INDEX IF EXISTS idx_session_compaction_log_summary_note_id;
DROP INDEX IF EXISTS idx_sessions_summary_note_id;
DROP INDEX IF EXISTS idx_sessions_parent_session_id;
DROP INDEX IF EXISTS idx_shared_memories_source_note_id;
DROP INDEX IF EXISTS idx_shared_tasks_depends_on;
DROP INDEX IF EXISTS idx_thread_events_memory_id;
DROP INDEX IF EXISTS idx_thread_events_session_id;
