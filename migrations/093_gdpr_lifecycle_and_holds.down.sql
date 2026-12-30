-- Rollback for migration 093: GDPR lifecycle, legal holds, and erasure tombstones
--
-- Rule 19: preserves 100% of gdpr_requests rows across rebuild.

-- 1. Restore after_delete_memories_events to 031/042 definition.
DROP TRIGGER IF EXISTS after_delete_memories_events;
CREATE TRIGGER after_delete_memories_events
AFTER DELETE ON memories
FOR EACH ROW
BEGIN
    INSERT INTO memory_events (event_type, note_id, payload)
    VALUES (
        'memory_deleted',
        OLD.id,
        json_object(
            'id', OLD.id,
            'content', OLD.content,
            'tags', OLD.tags,
            'category', OLD.category,
            'created_at', OLD.created_at
        )
    );
END;

-- 2. Rebuild gdpr_requests back to 049's 8 columns preserving all rows.
CREATE TABLE gdpr_requests_old (
    id TEXT PRIMARY KEY,
    principal_id TEXT NOT NULL,
    data_subject_hash TEXT NOT NULL,
    requested_at TEXT NOT NULL DEFAULT (datetime('now')),
    completed_at TEXT,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN ('pending', 'completed', 'failed')),
    deletion_certificate_json TEXT,
    tenant_id TEXT NOT NULL DEFAULT 'default'
);

INSERT INTO gdpr_requests_old (
    id, principal_id, data_subject_hash, requested_at,
    completed_at, status, deletion_certificate_json, tenant_id
)
SELECT
    id, principal_id, data_subject_hash, requested_at,
    completed_at, status, deletion_certificate_json, tenant_id
FROM gdpr_requests;

DROP TABLE gdpr_requests;
ALTER TABLE gdpr_requests_old RENAME TO gdpr_requests;

CREATE INDEX IF NOT EXISTS idx_gdpr_requests_subject_hash
    ON gdpr_requests(data_subject_hash);

CREATE INDEX IF NOT EXISTS idx_gdpr_requests_principal
    ON gdpr_requests(principal_id);

CREATE INDEX IF NOT EXISTS idx_gdpr_requests_tenant
    ON gdpr_requests(tenant_id);

-- 3. Drop tables introduced in 093.
DROP TABLE IF EXISTS gdpr_legal_holds;
DROP TABLE IF EXISTS gdpr_erasure_tombstones;
