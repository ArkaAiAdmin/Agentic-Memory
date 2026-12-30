-- Migration 093: GDPR lifecycle, legal holds, erasure tombstones, and outbox scrub
--
-- Fixes P0-06 (outbox trigger leaks OLD.content/tags/category on hard DELETE)
-- and P3-01 (gdpr_requests lacks lifecycle/hold/signature metadata columns).
-- Rule 19: purely additive on gdpr_requests; zero data loss.

-- 1. Replace after_delete_memories_events trigger so DELETE FROM memories emits
--    tombstone metadata only (NEVER OLD.content, OLD.tags, or OLD.category).
DROP TRIGGER IF EXISTS after_delete_memories_events;
CREATE TRIGGER after_delete_memories_events
AFTER DELETE ON memories
FOR EACH ROW
BEGIN
    INSERT INTO memory_events (event_type, note_id, payload)
    VALUES (
        'memory_deleted',
        OLD.id,
        json_object('id', OLD.id, 'tenant_id', OLD.tenant_id, 'deleted', json('true'))
    );
END;

-- 2. Extend gdpr_requests with lifecycle, hold, and Ed25519 signature columns.
ALTER TABLE gdpr_requests ADD COLUMN request_type TEXT NOT NULL DEFAULT 'erase'
    CHECK(request_type IN ('erase', 'access', 'export', 'restrict', 'rectify'));
ALTER TABLE gdpr_requests ADD COLUMN due_at TEXT;
ALTER TABLE gdpr_requests ADD COLUMN legal_basis TEXT;
ALTER TABLE gdpr_requests ADD COLUMN hold_flag INTEGER NOT NULL DEFAULT 0;
ALTER TABLE gdpr_requests ADD COLUMN signature_algorithm TEXT;
ALTER TABLE gdpr_requests ADD COLUMN key_id TEXT;
ALTER TABLE gdpr_requests ADD COLUMN signature TEXT;
ALTER TABLE gdpr_requests ADD COLUMN prev_cert_hash TEXT;

CREATE INDEX IF NOT EXISTS idx_gdpr_requests_type_status
    ON gdpr_requests(tenant_id, request_type, status);

-- 3. Art. 17(3) / Art. 18 restriction & legal holds table.
CREATE TABLE IF NOT EXISTS gdpr_legal_holds (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL CHECK(tenant_id != ''),
    data_subject_hash TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    expires_at TEXT,
    released_at TEXT,
    released_by TEXT,
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'released'))
);

CREATE INDEX IF NOT EXISTS idx_gdpr_holds_lookup
    ON gdpr_legal_holds(tenant_id, data_subject_hash, status);

-- 4. Erasure tombstones for CRDT anti-resurrection & backup-restore replay.
CREATE TABLE IF NOT EXISTS gdpr_erasure_tombstones (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL CHECK(tenant_id != ''),
    note_id TEXT,
    data_subject_hash TEXT NOT NULL,
    request_id TEXT NOT NULL,
    erased_at TEXT NOT NULL DEFAULT (datetime('now')),
    origin_agent_id TEXT
);

CREATE INDEX IF NOT EXISTS idx_gdpr_tombstones_tenant_note
    ON gdpr_erasure_tombstones(tenant_id, note_id);

CREATE INDEX IF NOT EXISTS idx_gdpr_tombstones_subject
    ON gdpr_erasure_tombstones(tenant_id, data_subject_hash);
