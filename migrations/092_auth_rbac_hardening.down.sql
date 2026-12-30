-- Rollback for migration 092: Auth, RBAC, and schema parity hardening
--
-- Rule 19: preserves existing rows across table rebuilds.
-- `sso_idp_cache` (created in 047), `memory_archive` (may hold archived memories),
-- and `kg_entities_fts_*` triggers (expected by 084/086) are preserved.

-- 1. Restore built-in role_gdpr_erase policy to ('memory','admin')
DELETE FROM policies
WHERE role_id = 'role_gdpr_erase'
  AND resource = 'gdpr-erase'
  AND action = 'compliance';

INSERT OR IGNORE INTO policies (role_id, resource, action, effect)
SELECT id, 'memory', 'admin', 'allow'
FROM roles
WHERE id = 'role_gdpr_erase';

-- 2. Rebuild policies back to v45 schema (no effect column, no 'compliance' action)
CREATE TABLE policies_old (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    role_id TEXT NOT NULL REFERENCES roles(id) ON DELETE CASCADE,
    resource TEXT NOT NULL,
    action TEXT NOT NULL CHECK(action IN ('read','write','delete','admin','export')),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(role_id, resource, action)
);

INSERT INTO policies_old (id, role_id, resource, action, created_at)
SELECT id, role_id, resource, action, created_at
FROM policies
WHERE action IN ('read','write','delete','admin','export');

DROP TABLE policies;
ALTER TABLE policies_old RENAME TO policies;
CREATE INDEX IF NOT EXISTS idx_policies_resource ON policies(resource);

-- 3. Rebuild acl_overrides back to v45 schema (no 'compliance' action)
CREATE TABLE acl_overrides_old (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    principal_id TEXT NOT NULL REFERENCES principals(id) ON DELETE CASCADE,
    resource_id TEXT NOT NULL,
    action TEXT NOT NULL CHECK(action IN ('read','write','delete','admin','export')),
    effect TEXT NOT NULL DEFAULT 'deny' CHECK(effect IN ('allow','deny')),
    granted_at TEXT NOT NULL DEFAULT (datetime('now')),
    granted_by TEXT,
    UNIQUE(principal_id, resource_id, action)
);

INSERT INTO acl_overrides_old (id, principal_id, resource_id, action, effect, granted_at, granted_by)
SELECT id, principal_id, resource_id, action, effect, granted_at, granted_by
FROM acl_overrides
WHERE action IN ('read','write','delete','admin','export');

DROP TABLE acl_overrides;
ALTER TABLE acl_overrides_old RENAME TO acl_overrides;

-- 4. Rebuild principal_roles_audit back to v45 schema (drop tenant_id, resource_id, effect)
CREATE TABLE principal_roles_audit_old (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    principal_id TEXT NOT NULL,
    role_id TEXT NOT NULL,
    action TEXT NOT NULL CHECK(action IN ('grant','revoke')),
    performed_by TEXT,
    performed_at TEXT NOT NULL DEFAULT (datetime('now')),
    reason TEXT
);

INSERT INTO principal_roles_audit_old (id, principal_id, role_id, action, performed_by, performed_at, reason)
SELECT id, principal_id, role_id, action, performed_by, performed_at, reason
FROM principal_roles_audit
WHERE action IN ('grant','revoke');

DROP TABLE principal_roles_audit;
ALTER TABLE principal_roles_audit_old RENAME TO principal_roles_audit;
CREATE INDEX IF NOT EXISTS idx_principal_roles_audit_principal ON principal_roles_audit(principal_id);

-- 5. Drop sso_oidc_states introduced in 092.
-- Note: memory_archive (may hold archived memories), sso_idp_cache (created in 047),
-- and kg_entities_fts_* triggers (084/086) are preserved per Rule 19.
DROP TABLE IF EXISTS sso_oidc_states;
