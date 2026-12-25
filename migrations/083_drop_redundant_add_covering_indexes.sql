-- Migration 083: Drop exact-duplicate & left-prefix redundant indexes (F-027 / P-009)
-- and add covering/partial/expression indexes for hot queries (P-012, P-019).
--
-- Net index count shrinks strictly:
--   - Drops up to 28 redundant indexes (24 exact/prefix redundant on fresh v82 DB,
--     1 legacy duplicate idx_task_queue_type on older live DBs, and 3 strict
--     left-prefix indexes superseded by wider covering indexes below).
--   - Adds 9 covering/partial/expression indexes.
--   - Rule 19: pure index changes — zero table or row mutations.

-- 1. Drop exact-duplicate and left-prefix-redundant indexes (P-009)
DROP INDEX IF EXISTS idx_acl_overrides_principal;
DROP INDEX IF EXISTS idx_arc_memory;
DROP INDEX IF EXISTS idx_backlinks_source_id;
DROP INDEX IF EXISTS idx_belief_assertions_fact;
DROP INDEX IF EXISTS idx_belief_assertions_tenant;
DROP INDEX IF EXISTS idx_belief_review_queue_tenant;
DROP INDEX IF EXISTS idx_ct_memory;
DROP INDEX IF EXISTS idx_cron_task_timeouts_type;
DROP INDEX IF EXISTS idx_file_locks_path;
DROP INDEX IF EXISTS idx_kg_edges_source;
DROP INDEX IF EXISTS idx_kg_entities_tenant;
DROP INDEX IF EXISTS idx_kg_facts_spo;
DROP INDEX IF EXISTS idx_kg_facts_subject;
DROP INDEX IF EXISTS idx_audit_log_tenant_id;
DROP INDEX IF EXISTS idx_memory_chunks_parent_id;
DROP INDEX IF EXISTS idx_ctr_query_id;
DROP INDEX IF EXISTS idx_memory_embeddings_memory_id;
DROP INDEX IF EXISTS idx_memory_field_crdt_memory;
DROP INDEX IF EXISTS idx_msi_query;
DROP INDEX IF EXISTS idx_vec_keys_memory_id;
DROP INDEX IF EXISTS idx_policies_role;
DROP INDEX IF EXISTS idx_project_state_project;
DROP INDEX IF EXISTS idx_role_bindings_principal;
DROP INDEX IF EXISTS idx_thread_events_thread;
DROP INDEX IF EXISTS idx_task_queue_type;

-- 2. Drop strict left-prefix indexes superseded by covering indexes below
DROP INDEX IF EXISTS idx_st_vocab;
DROP INDEX IF EXISTS idx_belief_assertions_status;
DROP INDEX IF EXISTS idx_saga_log_saga_step;

-- 3. Add 9 covering, partial, and expression indexes (P-012, P-019)
CREATE INDEX IF NOT EXISTS idx_search_phase_stats_created_phase_lat
    ON search_phase_stats(created_at, phase_name, latency_ms);

CREATE INDEX IF NOT EXISTS idx_ctr_returned_clicked
    ON memory_ctr_feedback(returned_at)
    WHERE clicked_at IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_user_profile_access_log_accessed_at
    ON user_profile_access_log(accessed_at);

CREATE INDEX IF NOT EXISTS idx_st_vocab_covering
    ON splade_tokens(tenant_id, vocab_id, memory_id, weight);

CREATE INDEX IF NOT EXISTS idx_belief_assertions_status_conf
    ON belief_assertions(tenant_id, belief_status, confidence DESC);

CREATE INDEX IF NOT EXISTS idx_task_queue_pending_priority
    ON task_queue(priority DESC, created_at ASC)
    WHERE status = 'pending';

CREATE INDEX IF NOT EXISTS idx_saga_log_saga_step_status
    ON saga_log(saga_id, step_idx, status);

CREATE INDEX IF NOT EXISTS idx_memories_project
    ON memories(tenant_id, json_extract(metadata, '$.project'))
    WHERE deleted_at IS NULL;

CREATE INDEX IF NOT EXISTS idx_memories_tenant_updated
    ON memories(tenant_id, updated_at)
    WHERE deleted_at IS NULL;
