-- Migration 094: Audit integrity hash chain, checkpoints, and append-only triggers
--
-- Wave 2 SOC 2 / DP-4(A):
--   * Extends memory_audit_log with per-tenant SHA-256 chain columns:
--     (seq_no, prev_hash, entry_hash, key_id, args_sha256).
--   * Backfills NULL/blank tenant_id to 'default' before adding immutability triggers.
--   * Creates audit_chain_checkpoints (Ed25519-signed chain roots).
--   * Creates audit_retention_control (id=1 gate for authorized archival purges).
--   * Enforces BEFORE DELETE and BEFORE UPDATE triggers preserving GDPR
--     anonymization updates to (principal_id, args, error, top1_id) only.
--
-- Rule 19: purely additive on memory_audit_log; zero data loss.

-- 1. Add hash-chain columns to memory_audit_log.
ALTER TABLE memory_audit_log ADD COLUMN seq_no INTEGER;
ALTER TABLE memory_audit_log ADD COLUMN prev_hash TEXT;
ALTER TABLE memory_audit_log ADD COLUMN entry_hash TEXT;
ALTER TABLE memory_audit_log ADD COLUMN key_id TEXT;
ALTER TABLE memory_audit_log ADD COLUMN args_sha256 TEXT;

-- 2. Backfill NULL or blank tenant_id to 'default'.
UPDATE memory_audit_log
SET tenant_id = 'default'
WHERE tenant_id IS NULL OR trim(tenant_id) = '';

CREATE UNIQUE INDEX IF NOT EXISTS idx_memory_audit_log_tenant_seq
    ON memory_audit_log(tenant_id, seq_no) WHERE seq_no IS NOT NULL;

-- 2b. Per-tenant authorized purge watermarks for retention continuity.
CREATE TABLE IF NOT EXISTS audit_chain_watermarks (
    tenant_id TEXT PRIMARY KEY,
    pruned_up_to_seq_no INTEGER NOT NULL,
    pruned_tail_hash TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 3. Ed25519-signed audit chain checkpoints table.
CREATE TABLE IF NOT EXISTS audit_chain_checkpoints (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    up_to_seq_no INTEGER NOT NULL,
    root_hash TEXT NOT NULL,
    key_id TEXT NOT NULL,
    signature TEXT NOT NULL,
    signature_algorithm TEXT NOT NULL DEFAULT 'Ed25519',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_chain_checkpoints_tenant_seq
    ON audit_chain_checkpoints(tenant_id, up_to_seq_no);

-- 4. Single-row control gate permitting authorized archival deletes only.
CREATE TABLE IF NOT EXISTS audit_retention_control (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    allow_delete INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT
);

INSERT OR IGNORE INTO audit_retention_control (id, allow_delete, updated_at)
VALUES (1, 0, datetime('now'));

-- 5. Append-only delete trigger (allows purge only when allow_delete = 1).
DROP TRIGGER IF EXISTS trg_memory_audit_log_no_delete;
CREATE TRIGGER trg_memory_audit_log_no_delete
BEFORE DELETE ON memory_audit_log
WHEN NOT EXISTS (
    SELECT 1 FROM audit_retention_control WHERE id = 1 AND allow_delete = 1
)
BEGIN
    SELECT RAISE(ABORT, 'memory_audit_log is append-only');
END;

-- 6. Immutable-column update trigger.
--    Blocks modification of chain/event metadata while allowing GDPR
--    anonymization updates to (principal_id, args, error, top1_id) only.
DROP TRIGGER IF EXISTS trg_memory_audit_log_no_update;
CREATE TRIGGER trg_memory_audit_log_no_update
BEFORE UPDATE ON memory_audit_log
WHEN (
    OLD.id IS NOT NEW.id
    OR OLD.seq_no IS NOT NEW.seq_no
    OR OLD.ts IS NOT NEW.ts
    OR OLD.tool IS NOT NEW.tool
    OR OLD.tenant_id IS NOT NEW.tenant_id
    OR OLD.prev_hash IS NOT NEW.prev_hash
    OR OLD.entry_hash IS NOT NEW.entry_hash
    OR OLD.key_id IS NOT NEW.key_id
    OR OLD.args_sha256 IS NOT NEW.args_sha256
    OR OLD.results_count IS NOT NEW.results_count
    OR OLD.latency_ms IS NOT NEW.latency_ms
    OR OLD.request_id IS NOT NEW.request_id
)
BEGIN
    SELECT RAISE(ABORT, 'memory_audit_log immutable columns cannot be modified');
END;
