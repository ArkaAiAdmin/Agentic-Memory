-- Migration 088: Add Wave-4 covering/partial indexes for tenant-scoped sorts
--
-- Adds 5 additive indexes eliminating TEMP B-TREE sorts on hot 50k tenant-scoped
-- queries across memory_audit_log, memories, and kg_facts.
--
-- Rule 19: strictly additive index changes. Zero table drops, row deletions,
-- or data rewrites.

-- 1. Tenant-scoped audit log chronological reads
CREATE INDEX IF NOT EXISTS idx_audit_tenant_ts
    ON memory_audit_log(tenant_id, ts DESC);

-- 2. Tenant-scoped active memories ordered by creation time
CREATE INDEX IF NOT EXISTS idx_memories_tenant_created_active
    ON memories(tenant_id, created_at DESC)
    WHERE deleted_at IS NULL;

-- 3. Tenant-scoped active memories ordered by access count
CREATE INDEX IF NOT EXISTS idx_memories_tenant_access_active
    ON memories(tenant_id, access_count DESC)
    WHERE deleted_at IS NULL;

-- 4. Tenant-scoped active memories ordered by fitness score
CREATE INDEX IF NOT EXISTS idx_memories_tenant_fitness_active
    ON memories(tenant_id, fitness_score DESC)
    WHERE deleted_at IS NULL;

-- 5. Tenant-scoped active KG facts ordered by confidence (without superseded_by filter)
CREATE INDEX IF NOT EXISTS idx_kg_facts_tenant_conf_active
    ON kg_facts(tenant_id, confidence DESC)
    WHERE invalid_at IS NULL;
