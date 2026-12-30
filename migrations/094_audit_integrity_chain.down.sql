-- Rollback for migration 094: Audit integrity hash chain, checkpoints, and triggers
--
-- Rule 19: rebuilds memory_audit_log without the 5 chain columns preserving
-- 100% of existing rows.

-- 1. Drop triggers and indexes introduced in 094.
DROP TRIGGER IF EXISTS trg_memory_audit_log_no_delete;
DROP TRIGGER IF EXISTS trg_memory_audit_log_no_update;
DROP INDEX IF EXISTS idx_memory_audit_log_tenant_seq;
DROP INDEX IF EXISTS idx_audit_chain_checkpoints_tenant_seq;

-- 2. Drop checkpoint, watermark, and retention control tables.
DROP TABLE IF EXISTS audit_chain_checkpoints;
DROP TABLE IF EXISTS audit_chain_watermarks;
DROP TABLE IF EXISTS audit_retention_control;

-- 3. Rebuild memory_audit_log to migration 044 schema preserving all rows.
CREATE TABLE memory_audit_log_old (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ts              REAL    NOT NULL,
    tool            TEXT    NOT NULL,
    args            TEXT,
    results_count   INTEGER,
    top1_id         TEXT,
    latency_ms      REAL    NOT NULL,
    error           TEXT,
    request_id      TEXT,
    tenant_id       TEXT    DEFAULT 'default',
    principal_id    TEXT
);

INSERT INTO memory_audit_log_old (
    id, ts, tool, args, results_count, top1_id,
    latency_ms, error, request_id, tenant_id, principal_id
)
SELECT
    id, ts, tool, args, results_count, top1_id,
    latency_ms, error, request_id, tenant_id, principal_id
FROM memory_audit_log;

DROP TABLE memory_audit_log;
ALTER TABLE memory_audit_log_old RENAME TO memory_audit_log;

CREATE INDEX IF NOT EXISTS idx_audit_log_tool_ts ON memory_audit_log(tool, ts);
CREATE INDEX IF NOT EXISTS idx_audit_log_ts ON memory_audit_log(ts);
CREATE INDEX IF NOT EXISTS idx_audit_tenant ON memory_audit_log(tenant_id);
CREATE INDEX IF NOT EXISTS idx_audit_tenant_ts ON memory_audit_log(tenant_id, ts DESC);
