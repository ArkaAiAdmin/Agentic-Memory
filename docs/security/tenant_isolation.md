# Tenant Isolation

Phase 0 hardening — prevents cross-tenant data leakage.

## Architecture

Every connection gets a `tenant_memories` TEMP VIEW that filters by `tenant_id()`:

```sql
CREATE TEMP VIEW tenant_memories AS
  SELECT * FROM memories WHERE tenant_id = tenant_id()
```

The `tenant_id()` SQLite function is registered per-connection via `connection_pool.get(tenant_id=...)`.

## Enforcement Points

| Layer | Mechanism | Files |
|-------|-----------|-------|
| Search | FTS JOIN via `tenant_memories` | `search/orchestrator.py` |
| Save | `tenant_id` column on insert | `save/pipeline.py` |
| Delete | `tenant_id` param on all delete ops | `memory_delete.py` |
| REST API | `is_global` default `False` | `infra/api_server.py` |
| Client | `get_db_connection` detects agent ctx | `agentic_memory/utils.py` |
| Background worker | `tenant_memories` view | `background/background_worker.py` |
| Sync server/client | `tenant_memories` view | `infra/sync_server.py`, `infra/sync_client.py` |

## Schema (Migrations 042–094)

- **042**: `memories.tenant_id TEXT NOT NULL DEFAULT 'default' CHECK(tenant_id != '')`
- **043**: `principals` + `principal_identities` tables (SSO round-tripping)
- **044**: `memory_audit_log` gets `tenant_id` + `principal_id` columns
- **050**: `kg_facts`, `kg_entities` get `tenant_id` column
- **052**: backfills `kg_facts`/`kg_entities` `tenant_id` from parent memory
- **055**: `kg_entity_crdt`, `kg_edge_crdt` get `tenant_id` column
- **066**: `kg_entity_crdt`/`kg_edge_crdt` get `applied` + `kg_entity_crdt.fingerprint`
- **092**: RBAC hardening (`policies.effect`, `'compliance'` action, `role_gdpr_erase` re-point, `principal_roles_audit` tenant columns, `sso_oidc_states`)
- **093**: `gdpr_legal_holds` + `gdpr_erasure_tombstones` (tenant-scoped holds and anti-resurrection tombstones)
- **094**: Append-only SHA-256 hash-chained `memory_audit_log` triggers & checkpoints
- `memory_field_crdt` carries `tenant_id` + `last_writer_agent` (field-level LWWES)

## Enforcement Guarantees (Wave 0–5)

- **Audit tenant binding:** `enqueue_audit()` populates `tenant_id` and `principal_id` reliably from the active principal/agent context (no longer best-effort).
- **Thread-local `_include_global`:** Search scope isolation is stored per-thread so concurrent requests cannot leak global visibility across tenants.
- **`/api/v1/query` fail-closed:** Deprecated in favor of typed `/api/v1/*` endpoints (`Deprecation: true`), enforces `('read', 'memory')` RBAC, and restricts SQL via an allowlist authorizer over tenant TEMP VIEWs.
- **No `X-Tenant-ID` spoofing:** Closed network auth (`DEFAULT_NETWORK_AUTH_MODE = "closed"`) derives tenant identity strictly from the authenticated principal; caller-supplied `tenant_id` / `X-Tenant-ID` mismatches on legacy or non-admin tokens fail closed with `403`.
- **Worker & cron tenant context:** `background_worker.py` reads `tenant_id` from each task payload and passes `MEMORY_CRON_TENANT_ID` into cron subprocesses; cron scripts call `install_tenant_context(conn, tenant_id)`.

## Known Scope Notes

- Some maintenance crons intentionally iterate all tenants on the host (e.g., integrity checks and global backup validation).

## Test Coverage

`eval/test_tenant_isolation_exhaustive.py` — 75 tests, ~200 assertions covering:
- Search isolation (8 tests)
- Write isolation (8 tests)
- Delete isolation (7 tests)
- REST API isolation (9 tests)
- KG isolation (5 tests)
- Vector index isolation (5 tests)
- FTS isolation (5 tests)
- Audit log tenant (7 tests)
- CRDT isolation (8 tests)
- Sync isolation (10 tests)
