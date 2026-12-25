-- Roll back migration 083: drop the 9 new covering/partial/expression indexes
-- and restore the previous v82 indexes verbatim. Pure index rollback (zero data loss).

DROP INDEX IF EXISTS idx_search_phase_stats_created_phase_lat;
DROP INDEX IF EXISTS idx_ctr_returned_clicked;
DROP INDEX IF EXISTS idx_user_profile_access_log_accessed_at;
DROP INDEX IF EXISTS idx_st_vocab_covering;
DROP INDEX IF EXISTS idx_belief_assertions_status_conf;
DROP INDEX IF EXISTS idx_task_queue_pending_priority;
DROP INDEX IF EXISTS idx_saga_log_saga_step_status;
DROP INDEX IF EXISTS idx_memories_project;
DROP INDEX IF EXISTS idx_memories_tenant_updated;

-- Restore superseded left-prefix indexes
CREATE INDEX IF NOT EXISTS idx_st_vocab ON splade_tokens(vocab_id);
CREATE INDEX IF NOT EXISTS idx_belief_assertions_status ON belief_assertions(belief_status);
CREATE INDEX IF NOT EXISTS idx_saga_log_saga_step ON saga_log(saga_id, step_idx);

-- Restore dropped redundant indexes
CREATE INDEX IF NOT EXISTS idx_acl_overrides_principal ON acl_overrides(principal_id);
CREATE INDEX IF NOT EXISTS idx_arc_memory ON answer_rerank_cache(memory_id);
CREATE INDEX IF NOT EXISTS idx_backlinks_source_id ON backlinks(source_id);
CREATE INDEX IF NOT EXISTS idx_belief_assertions_fact ON belief_assertions(fact_id);
CREATE INDEX IF NOT EXISTS idx_belief_assertions_tenant ON belief_assertions(tenant_id);
CREATE INDEX IF NOT EXISTS idx_belief_review_queue_tenant ON belief_review_queue(tenant_id);
CREATE INDEX IF NOT EXISTS idx_ct_memory ON colbert_tokens(memory_id);
CREATE INDEX IF NOT EXISTS idx_cron_task_timeouts_type ON cron_task_timeouts(task_type);
CREATE INDEX IF NOT EXISTS idx_file_locks_path ON file_locks(file_path);
CREATE INDEX IF NOT EXISTS idx_kg_edges_source ON kg_edges(source_id);
CREATE INDEX IF NOT EXISTS idx_kg_entities_tenant ON kg_entities(tenant_id);
CREATE INDEX IF NOT EXISTS idx_kg_facts_spo ON kg_facts(subject, predicate, object);
CREATE INDEX IF NOT EXISTS idx_kg_facts_subject ON kg_facts(subject);
CREATE INDEX IF NOT EXISTS idx_audit_log_tenant_id ON memory_audit_log(tenant_id);
CREATE INDEX IF NOT EXISTS idx_memory_chunks_parent_id ON memory_chunks(parent_id);
CREATE INDEX IF NOT EXISTS idx_ctr_query_id ON memory_ctr_feedback(query_id);
CREATE INDEX IF NOT EXISTS idx_memory_embeddings_memory_id ON memory_embeddings(memory_id);
CREATE INDEX IF NOT EXISTS idx_memory_field_crdt_memory ON memory_field_crdt(memory_id);
CREATE INDEX IF NOT EXISTS idx_msi_query ON memory_search_interaction(query_id);
CREATE INDEX IF NOT EXISTS idx_vec_keys_memory_id ON memory_vec_keys(memory_id);
CREATE INDEX IF NOT EXISTS idx_policies_role ON policies(role_id);
CREATE INDEX IF NOT EXISTS idx_project_state_project ON project_state(project_id);
CREATE INDEX IF NOT EXISTS idx_role_bindings_principal ON role_bindings(principal_id);
CREATE INDEX IF NOT EXISTS idx_thread_events_thread ON thread_events(thread_id, seq);
