-- Down migration for 088_w4_covering_indexes.
-- Drops the 5 additive covering/partial indexes. Pure index rollback (zero data loss).

DROP INDEX IF EXISTS idx_audit_tenant_ts;
DROP INDEX IF EXISTS idx_memories_tenant_created_active;
DROP INDEX IF EXISTS idx_memories_tenant_access_active;
DROP INDEX IF EXISTS idx_memories_tenant_fitness_active;
DROP INDEX IF EXISTS idx_kg_facts_tenant_conf_active;
