# Access Control Policy

**Version:** 1.0
**Effective Date:** 2026-07-19
**Owner:** System Administrator
**Review Cycle:** Annual

---

## 1. Purpose

This policy defines how access to the agentic-memory system is controlled, including authentication, authorization, role assignment, and access review procedures.

## 2. Scope

This policy applies to all principals (agents, users, services) that access the agentic-memory system, including:
- AI agents (Agentic Memory IDE, MCP clients, and future agents)
- Dashboard operators (`/ui` control-plane SPA)
- API consumers
- Background workers

## 3. Authentication

### 3.1 Principal Identity
Every entity accessing the system must have a registered principal identity in the `principals` table. Principals are categorized as:
- **agent**: Automated AI agents
- **user**: Human operators
- **service**: Background processes and integrations

### 3.2 Identity Resolution
Principal identity is resolved via:
- `MEMORY_AGENT_ID` environment variable (local MCP context)
- API bearer token mapping (`[api.principals]` in `memory.toml` or `principal_identities`)
- SSO/OIDC/SAML locally minted JWTs signed by `idem_token_key` (AES-256-GCM encrypted private JWK at rest)
- Dashboard `HttpOnly; SameSite=Strict` session cookie (`am_token`) paired with `am_csrf` / `X-CSRF-Token` double-submit CSRF protection

Zero hardcoded bypass principal IDs exist in production code (removed in Wave 0).

### 3.3 Fail-Closed Default
Network listeners default to **fail-closed** mode (`DEFAULT_NETWORK_AUTH_MODE = "closed"` in `infra/api_server.py`, with `insecure_loopback = False`). Unauthenticated or unmapped requests fail closed with `401 Unauthorized`; insufficient permissions fail closed with `403 Forbidden`. The `insecure_loopback=True` bypass is strictly opt-in for local development and must never be enabled in production.

## 4. Authorization

### 4.1 Role-Based Access Control (RBAC)
Access is controlled through built-in and custom roles assigned to principals (seeded in migrations `046`, `054`, and hardened in migration `092`):

| Role | Role ID | Permissions `(resource, action)` |
|------|---------|----------------------------------|
| `memory:read` | `role_memory_read` | `('memory', 'read')` |
| `memory:write` | `role_memory_write` | `('memory', 'write')` |
| `memory:delete` | `role_memory_delete` | `('memory', 'delete')` |
| `memory:admin` | `role_memory_admin` | `('memory', 'read' \| 'write' \| 'delete' \| 'admin')` |
| `memory:export` | `role_memory_export` | `('memory', 'export')` |
| `ops:read` | `role_ops_read` | `('ops', 'read')` |
| `ops:delete` | `role_ops_delete` | `('ops', 'delete')` |
| `ops:admin` | `role_ops_admin` | `('ops', 'read' \| 'write' \| 'delete' \| 'admin')` |
| `compliance:gdpr-erase-admin` | `role_gdpr_erase` | `('gdpr-erase', 'compliance')` (re-pointed from `memory:admin` by migration `092`) |

Migration `092` also adds `effect` (`allow` / `deny`) to `policies`, permits `'compliance'` actions in `policies` and `acl_overrides`, formalizes `sso_oidc_states`, and extends `principal_roles_audit` with `tenant_id`, `resource_id`, and `effect`.

### 4.2 Role Bindings
Roles are assigned to principals via the `role_bindings` table. Each binding includes:
- `principal_id`: The entity being granted access
- `role_id`: The role being assigned
- `granted_at`: Timestamp of grant
- `granted_by`: Who authorized the grant

### 4.3 ACL Overrides
Per-principal access overrides can be set via `acl_overrides`:
- **allow**: Explicitly grant access (overrides role denial)
- **deny**: Explicitly deny access (overrides role allowance)

ACL rules are evaluated in order: deny > allow > role default.

## 5. Least Privilege

### 5.1 Default Deny
All access is denied by default. Access is only granted through explicit role assignment or ACL override.

### 5.2 Role Scoping
Roles and permissions are scoped to specific resource domains:
- `memory:*` — Memory CRUD, search, and export operations
- `ops:*` — Operational, audit, metrics, backup, and control-plane endpoints
- `compliance:gdpr-erase-admin` — GDPR Art. 17 erasure and Art. 18 hold/export workflows (`('gdpr-erase', 'compliance')`, never grants `memory:admin`)
- `audit` / `ops:read` — Audit log explorer, hash-chain verification, sink health, and dead-letter inspection

### 5.3 Tenant Isolation
Principals are scoped to tenants. A principal in tenant A cannot access data in tenant B unless explicitly granted cross-tenant admin privileges. The REST control plane (`infra/api_control_plane.py`) binds tenant context from the authenticated principal and rejects caller-supplied `tenant_id` mismatches with `403`.

## 6. Access Review

### 6.1 Quarterly Review
All role bindings and ACL overrides are reviewed quarterly:
- Verify all principals still require their assigned roles
- Remove stale bindings for decommissioned agents
- Review ACL overrides for necessity

### 6.2 Automated Monitoring
The `/ui` operator console (`Compliance → Access Control` workspace, backed by `infra/api_control_plane.py` `/api/v1/rbac/*` and `/api/v1/acl/rules`) provides:
- Live permission matrix view
- Role binding audit trail (`principal_roles_audit`)
- ACL override management and history

## 7. Enforcement

### 7.1 MCP & REST Enforcement
Every MCP tool call and REST control-plane endpoint passes through `mcp_authorize()` (`infra/authorizer.py`) and `_cp_auth_gate()` (`infra/api_control_plane.py`), which:
1. Resolve the authenticated principal and tenant identity
2. Evaluate explicit ACL overrides (deny > allow)
3. Evaluate role-binding policies
4. Grant or fail-closed deny (`AUTHORIZATION_DENIED` / HTTP `403`)

### 7.2 Audit Trail
Authorization decisions are logged via `enqueue_audit()` to the append-only, hash-chained `memory_audit_log` (migration `094`) with `tool = 'rbac_authorize'`, recording:
- `principal_id`
- `tenant_id`
- `action` and `resource`
- `allowed` decision (`true`/`false`)
- `ts` timestamp and chain fields (`seq_no`, `prev_hash`, `entry_hash`)

## 8. Exceptions

Any exception to this policy must be:
- Documented with business justification
- Approved by the system administrator
- Time-limited with automatic expiration
- Logged in the audit trail

## 9. Enforcement Actions

Violations of this policy result in:
1. Immediate access revocation
2. Audit log review
3. Principal suspension pending investigation
4. Permanent revocation for repeated violations

---

*This policy is enforced by the technical controls in `infra/rbac.py` and `infra/authorizer.py`. The compliance dashboard provides visibility into policy adherence.*
