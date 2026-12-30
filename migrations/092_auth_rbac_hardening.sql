-- Migration 092: Auth, RBAC, and schema parity hardening (Wave 0 P1-22)
--
-- Rule 19: Additive / data-preserving rebuilds only (CREATE _new + INSERT + DROP + RENAME).
-- Zero row deletions of user or custom role data.
--
-- Changes:
--   1. Rebuild `policies`: add `effect TEXT NOT NULL DEFAULT 'allow' CHECK(effect IN ('allow','deny'))`
--      and allow `'compliance'` in `action` CHECK.
--   2. Rebuild `acl_overrides`: allow `'compliance'` in `action` CHECK.
--   3. Re-point built-in `role_gdpr_erase` (`compliance:gdpr-erase-admin`) from
--      `('memory','admin')` to `('gdpr-erase','compliance')` while preserving all custom roles.
--   4. Rebuild `principal_roles_audit`: add `tenant_id`, `resource_id`, `effect`
--      (`action` already exists since 045) and widen `action` CHECK to cover ACL audits.
--   5. Formalize `memory_archive`, `sso_idp_cache`, and `sso_oidc_states` tables (`CREATE TABLE IF NOT EXISTS`).
--   6. Recreate `kg_entities_fts` triggers (`CREATE TRIGGER IF NOT EXISTS`) if missing.

-- 1. Rebuild policies (add effect + 'compliance' action)
CREATE TABLE policies_new (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    role_id TEXT NOT NULL REFERENCES roles(id) ON DELETE CASCADE,
    resource TEXT NOT NULL,
    action TEXT NOT NULL CHECK(action IN ('read','write','delete','admin','export','compliance')),
    effect TEXT NOT NULL DEFAULT 'allow' CHECK(effect IN ('allow','deny')),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(role_id, resource, action)
);

INSERT INTO policies_new (id, role_id, resource, action, effect, created_at)
SELECT id, role_id, resource, action, 'allow', created_at
FROM policies;

DROP TABLE policies;
ALTER TABLE policies_new RENAME TO policies;
CREATE INDEX IF NOT EXISTS idx_policies_resource ON policies(resource);

-- 2. Rebuild acl_overrides (allow 'compliance' action)
CREATE TABLE acl_overrides_new (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    principal_id TEXT NOT NULL REFERENCES principals(id) ON DELETE CASCADE,
    resource_id TEXT NOT NULL,
    action TEXT NOT NULL CHECK(action IN ('read','write','delete','admin','export','compliance')),
    effect TEXT NOT NULL DEFAULT 'deny' CHECK(effect IN ('allow','deny')),
    granted_at TEXT NOT NULL DEFAULT (datetime('now')),
    granted_by TEXT,
    UNIQUE(principal_id, resource_id, action)
);

INSERT INTO acl_overrides_new (id, principal_id, resource_id, action, effect, granted_at, granted_by)
SELECT id, principal_id, resource_id, action, effect, granted_at, granted_by
FROM acl_overrides;

DROP TABLE acl_overrides;
ALTER TABLE acl_overrides_new RENAME TO acl_overrides;

-- 3. Re-point built-in role_gdpr_erase policy to ('gdpr-erase','compliance')
INSERT OR IGNORE INTO policies (role_id, resource, action, effect)
SELECT id, 'gdpr-erase', 'compliance', 'allow'
FROM roles
WHERE id = 'role_gdpr_erase';

DELETE FROM policies
WHERE role_id = 'role_gdpr_erase'
  AND resource = 'memory'
  AND action = 'admin';

-- 4. Rebuild principal_roles_audit (add tenant_id, resource_id, effect; action already exists)
CREATE TABLE principal_roles_audit_new (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    principal_id TEXT NOT NULL,
    role_id TEXT NOT NULL,
    action TEXT NOT NULL CHECK(action IN ('grant','revoke','acl_upsert','acl_delete','acl_allow','acl_deny')),
    performed_by TEXT,
    performed_at TEXT NOT NULL DEFAULT (datetime('now')),
    reason TEXT,
    tenant_id TEXT,
    resource_id TEXT,
    effect TEXT
);

INSERT INTO principal_roles_audit_new (id, principal_id, role_id, action, performed_by, performed_at, reason)
SELECT id, principal_id, role_id, action, performed_by, performed_at, reason
FROM principal_roles_audit;

DROP TABLE principal_roles_audit;
ALTER TABLE principal_roles_audit_new RENAME TO principal_roles_audit;
CREATE INDEX IF NOT EXISTS idx_principal_roles_audit_principal ON principal_roles_audit(principal_id);

-- 5. Formalize memory_archive and sso_idp_cache (idempotent)
CREATE TABLE IF NOT EXISTS memory_archive (
    id TEXT,
    content TEXT,
    source_file TEXT,
    tags TEXT,
    created_at TEXT,
    updated_at TEXT,
    observed_at TEXT,
    pinned INTEGER,
    importance INTEGER,
    decay REAL,
    score REAL,
    supersedes TEXT,
    repo_id TEXT,
    access_count INTEGER,
    success_score REAL,
    fitness_score REAL,
    conflict_policy TEXT,
    version_vector TEXT,
    logical_clock INTEGER,
    consolidation_state TEXT,
    tenant_id TEXT,
    valid_from TEXT,
    valid_to TEXT,
    superseded_by TEXT,
    last_accessed TEXT,
    deleted_at TEXT,
    deleted_by TEXT,
    context_prefix TEXT,
    category TEXT,
    tier TEXT,
    importance_score REAL,
    metadata TEXT,
    data_subject_sub TEXT
);

CREATE TABLE IF NOT EXISTS sso_idp_cache (
    id TEXT PRIMARY KEY,
    metadata_xml TEXT NOT NULL,
    fetched_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_sso_idp_cache_fetched ON sso_idp_cache(fetched_at);

CREATE TABLE IF NOT EXISTS sso_oidc_states (
    state TEXT PRIMARY KEY,
    nonce TEXT NOT NULL,
    provider TEXT NOT NULL,
    redirect_uri TEXT NOT NULL,
    expires_at REAL NOT NULL,
    consumed_at REAL
);

-- 6. Recreate kg_entities_fts triggers dropped by migration 078 (scoped per 086)
CREATE TRIGGER IF NOT EXISTS kg_entities_fts_ai AFTER INSERT ON kg_entities BEGIN
    INSERT INTO kg_entities_fts(rowid, name, entity_type)
    VALUES (new.id, new.name, new.entity_type);
END;

CREATE TRIGGER IF NOT EXISTS kg_entities_fts_ad AFTER DELETE ON kg_entities BEGIN
    INSERT INTO kg_entities_fts(kg_entities_fts, rowid, name, entity_type)
    VALUES ('delete', old.id, old.name, old.entity_type);
END;

CREATE TRIGGER IF NOT EXISTS kg_entities_fts_au
AFTER UPDATE OF id, name, entity_type ON kg_entities BEGIN
    INSERT INTO kg_entities_fts(kg_entities_fts, rowid, name, entity_type)
    VALUES ('delete', old.id, old.name, old.entity_type);
    INSERT INTO kg_entities_fts(rowid, name, entity_type)
    VALUES (new.id, new.name, new.entity_type);
END;
