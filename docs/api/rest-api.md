# REST API Reference

## Overview

The REST API lets any HTTP client — `curl`, Postman, browser JS, scripts — interact with Agentic Memory without installing any SDK. The server runs as a standalone process and exposes endpoints for CRUD operations, search, knowledge graph traversal, system health, and maintenance. All responses are JSON.

## Quick Reference

### Core Memories & Search
| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/v1/memories` | Create a new memory |
| GET / POST | `/api/v1/memories/search` | Search memories (`mode=fts` default, `rerank=false` default) |
| GET / PATCH / DELETE | `/api/v1/memories/{id}` | Get, update, or soft-delete a memory |
| GET | `/api/v1/memories` | List memories (paginated) |
| POST | `/api/v1/memories/{id}/feedback` | Record CTR / quality feedback |
| GET | `/api/v1/memories/quality` | Quality & staleness overview |
| POST | `/api/v1/memories/merge` | Merge duplicate memories |
| GET | `/api/v1/memories/stats` | System statistics |
| POST | `/api/v1/memories/clear` | Clear all SDK-created memories |
| POST | `/api/v1/query` | **Deprecated** read-only SELECT (`Deprecation: true`; RBAC + allowlist authorizer over tenant TEMP VIEWs) |

### Knowledge Graph
| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/v1/kg/nodes` | List KG entities |
| GET | `/api/v1/kg/edges` | List KG edges |
| GET | `/api/v1/kg/facts` | List KG facts |
| GET | `/api/v1/kg/embeddings-2d` | 2D embedding projection |

### Auth, Observability & UI
| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/v1/auth/login` | Exchange token for `HttpOnly` `am_token` + `am_csrf` cookies (`403` on invalid token or disallowed Origin) |
| GET | `/api/v1/auth/me` | Current principal, tenant, and roles |
| POST | `/api/v1/auth/logout` | Clear session and CSRF cookies |
| GET | `/api/v1/observability/summary` | Live SLI and subsystem summary |
| GET / HEAD | `/metrics` | Prometheus 0.0.4 metrics (auth-gated) |
| GET / HEAD | `/healthz` | Liveness probe (200) |
| GET / HEAD | `/readyz` | Readiness probe (200 ready / `503` degraded) |
| GET | `/health` | Legacy kernel v1 health check |
| GET / HEAD | `/ui` | Same-origin React + TypeScript operator SPA |
| WS | `ws://localhost:9876/ws` | Real-time events |

### Compliance, GDPR, RBAC & Audit
| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/v1/compliance/posture` | SOC 2 & encryption posture |
| GET | `/api/v1/compliance/drift` | Config drift findings |
| GET | `/api/v1/compliance/policy-hash` | Local & peer fleet policy hash |
| GET / POST | `/api/v1/compliance/evidence-pack` | Signed SOC 2 evidence JSON bundle export |
| GET | `/api/v1/compliance/gdpr/subjects` | Tenant-scoped subject index |
| GET / POST | `/api/v1/compliance/gdpr/export` | Art. 15/20 DSAR export |
| GET | `/api/v1/compliance/gdpr/requests` | Append-only GDPR request ledger |
| POST | `/api/v1/compliance/gdpr/erase` | Art. 17 erasure (`confirm=True`, Ed25519 cert) |
| POST | `/api/v1/compliance/gdpr/verify` | Verify Ed25519 certificate / export manifest |
| GET / POST / DELETE | `/api/v1/compliance/gdpr/holds[/<id>]` | Art. 18 legal holds |
| GET / POST / DELETE | `/api/v1/rbac/{principals,roles,bindings,matrix,policies}` | RBAC management & matrix (`DELETE /api/v1/rbac/bindings?principal_id=...&role_id=...`) |
| GET / POST | `/api/v1/acl/rules` | Explicit allow/deny ACL overrides |
| GET | `/api/v1/audit/logs` | Filtered, redacted audit log explorer |
| GET | `/api/v1/audit/verify-chain` | Verify migration `094` SHA-256 hash chain |
| GET | `/api/v1/audit/sinks` | Sink health and circuit-breaker status |
| GET | `/api/v1/audit/dead-letter` | Inspect redacted `audit_sink_dead_letter.jsonl` |
| POST | `/api/v1/audit/dead-letter/replay` | Replay dead-lettered audit events |

### Operations, Coordination & Config
| Method | Endpoint | Description |
|--------|----------|-------------|
| GET / POST | `/api/v1/operations/jobs` | Batched job queue listing & actions |
| GET / POST | `/api/v1/operations/backups` | Encrypted `.db.gz.enc` backup create/list/restore |
| GET / POST | `/api/v1/coordination/{agents,tasks,tasks/reclaim,locks,messages,audit}` | Multi-agent coordination control plane |
| GET | `/api/v1/config` | Effective non-secret configuration (`ops:admin`, global admin) |
| PATCH | `/api/v1/config/flags` | Audited feature-flag toggles (`ops:admin`) |
| POST | `/api/v1/maintenance/{rebuild,compact,integrity}` | Maintenance operations |

## Base URL

```
http://localhost:9876
```
*(Default `api.listen_port` / `MEMORY_API_LISTEN_PORT` is `9876`; legacy examples sometimes use `9879`.)*

## Authentication

All API endpoints default to **fail-closed authentication** (`DEFAULT_NETWORK_AUTH_MODE = "closed"`, `insecure_loopback = False`). Clients authenticate with either `Authorization: Bearer <token>` or the `HttpOnly; SameSite=Strict` `am_token` cookie issued by `POST /api/v1/auth/login` (paired with `X-CSRF-Token` on mutating browser requests). The `insecure_loopback=True` bypass is strictly for local development and must never be enabled in production.

```bash
export MEMORY_API_TOKEN=your-token-here

# Include in every request
curl -H "Authorization: Bearer $MEMORY_API_TOKEN" http://localhost:9876/api/v1/memories
```

---

## Endpoints

### Health, Liveness, Readiness & Metrics

```
GET /healthz   # Liveness probe (200 OK, no auth required)
GET /readyz    # Readiness probe (200 OK or 503 Service Unavailable when degraded, no auth required)
GET /health    # Legacy kernel v1 health check (no auth required)
GET /metrics   # Strict Prometheus 0.0.4 exposition (auth-gated Bearer token; also on standalone port 9464)
```

> SEC (LOW-2): unauthenticated `/health` intentionally omits `agent_id` and
> `version` so deployment identity is not leaked to localhost callers.

---

### Create Memory

```
POST /api/v1/memories
Content-Type: application/json
```

**Request Body:**

| Field | Type | Required | Default | Description |
|-------|------|----------|---------|-------------|
| `content` | string | Yes | — | Text content to store |
| `tags` | string[] | No | `[]` | Tag strings |
| `category` | string | No | `"sdk"` | Memory category |
| `is_global` | boolean | No | `false` | Store at global scope |
| `pinned` | boolean | No | `false` | Boost in recall |

**curl:**
```bash
curl -X POST http://localhost:9879/api/v1/memories \
  -H "Authorization: Bearer $MEMORY_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "content": "User prefers dark mode",
    "tags": ["ui", "preferences"],
    "category": "preferences",
    "is_global": true,
    "pinned": false
  }'
```

**Response (201):**
```json
{
  "id": "preferences/user-prefers-dark-mode",
  "status": "success"
}
```

**Errors:**

| Status | Meaning |
|--------|---------|
| 400 | Missing `content` field or invalid JSON |
| 401 | Authorization required (missing or invalid Bearer token / session cookie) |
| 403 | Forbidden (authenticated principal lacks required RBAC permission) |
| 500 | Internal server error |

---

### Search Memories (GET)

```
GET /api/v1/memories/search?query=...&limit=10&rerank=false
```

**Query Parameters:**

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `query` | string | (required) | Search query |
| `limit` | int | `10` | Max results |
| `rerank` | bool | `false` | Enable cross-encoder reranking |
| `mode` | string | `"fts"` | Search mode (`fts`, `hybrid`, `semantic`) |
| `tags` | string | — | Comma-separated tag filter |

**curl:**
```bash
curl "http://localhost:9879/api/v1/memories/search?query=dark+mode&limit=5&rerank=true" \
  -H "Authorization: Bearer $MEMORY_API_TOKEN"
```

**Response (200):**
```json
{
  "results": [
    {
      "id": "preferences/user-prefers-dark-mode",
      "content": "User prefers dark mode",
      "score": 0.95,
      "tags": ["ui", "preferences"],
      "category": "preferences",
      "created_at": "2026-07-10T04:00:00Z"
    }
  ]
}
```

**Errors:**

| Status | Meaning |
|--------|---------|
| 400 | Missing `query` parameter |
| 401 | Authorization required |
| 500 | Search pipeline failure |

---

### Search Memories (POST)

```
POST /api/v1/memories/search
Content-Type: application/json
```

Use for complex queries with body parameters instead of query strings.

**Request Body:**

| Field | Type | Required | Default | Description |
|-------|------|----------|---------|-------------|
| `query` | string | Yes | — | Search query |
| `limit` | int | No | `10` | Max results |
| `rerank` | boolean | No | `false` | Enable reranking |
| `mode` | string | No | `"fts"` | Search mode (`fts`, `hybrid`, `semantic`) |
| `tags` | string[] | No | — | Tag filter |

**curl:**
```bash
curl -X POST http://localhost:9879/api/v1/memories/search \
  -H "Authorization: Bearer $MEMORY_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"query": "dark mode", "limit": 10, "rerank": true, "tags": ["ui"]}'
```

**Response (200):**
```json
{
  "results": [
    {
      "id": "preferences/user-prefers-dark-mode",
      "content": "User prefers dark mode",
      "score": 0.95,
      "tags": ["ui", "preferences"],
      "category": "preferences",
      "created_at": "2026-07-10T04:00:00Z"
    }
  ]
}
```

---

### Get Memory

```
GET /api/v1/memories/{id}
```

**curl:**
```bash
curl http://localhost:9879/api/v1/memories/preferences/user-prefers-dark-mode \
  -H "Authorization: Bearer $MEMORY_API_TOKEN"
```

**Response (200):**
```json
{
  "id": "preferences/user-prefers-dark-mode",
  "content": "User prefers dark mode",
  "tags": ["ui", "preferences"],
  "category": "preferences",
  "created_at": "2026-07-10T04:00:00Z",
  "updated_at": null,
  "deleted_at": null
}
```

**Errors:**

| Status | Meaning |
|--------|---------|
| 401 | Authorization required |
| 404 | Memory not found |
| 410 | Memory soft-deleted (recoverable) |

---

### List Memories

```
GET /api/v1/memories?limit=50&offset=0
```

**Query Parameters:**

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `limit` | int | `50` | Max results per page |
| `offset` | int | `0` | Skip first N results |

**curl:**
```bash
curl "http://localhost:9879/api/v1/memories?limit=10&offset=0" \
  -H "Authorization: Bearer $MEMORY_API_TOKEN"
```

**Response (200):**
```json
{
  "memories": [
    {
      "id": "preferences/user-prefers-dark-mode",
      "content": "User prefers dark mode",
      "tags": ["ui", "preferences"],
      "category": "preferences",
      "created_at": "2026-07-10T04:00:00Z",
      "pinned": false,
      "importance": 3
    }
  ]
}
```

**Errors:**

| Status | Meaning |
|--------|---------|
| 401 | Authorization required |
| 500 | Database query failure |

---

### Delete Memory

```
DELETE /api/v1/memories/{id}
```

Performs a soft-delete by default. The note is recoverable for 30 days.

**curl:**
```bash
curl -X DELETE http://localhost:9879/api/v1/memories/preferences/user-prefers-dark-mode \
  -H "Authorization: Bearer $MEMORY_API_TOKEN"
```

**Response (200):**
```json
{
  "success": true
}
```

**Errors:**

| Status | Meaning |
|--------|---------|
| 401 | Authorization required |
| 404 | Memory not found or already deleted |

---

### Clear Memories

```
POST /api/v1/memories/clear
```

Deletes all memories created via the SDK (source_file LIKE `sdk-%`).

**curl:**
```bash
curl -X POST http://localhost:9879/api/v1/memories/clear \
  -H "Authorization: Bearer $MEMORY_API_TOKEN"
```

**Response (200):**
```json
{
  "cleared": 42
}
```

---

### Statistics

```
GET /api/v1/memories/stats
```

**curl:**
```bash
curl http://localhost:9879/api/v1/memories/stats \
  -H "Authorization: Bearer $MEMORY_API_TOKEN"
```

**Response (200):**
```json
{
  "memories": 1234,
  "vector_keys": 1200,
  "chunks": 3456,
  "facts": 89,
  "entities": 45,
  "relations": 120
}
```

---

### Knowledge Graph — Nodes

```
GET /api/v1/kg/nodes?limit=100
```

**Query Parameters:**

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `limit` | int | `100` | Max entities to return |

**curl:**
```bash
curl "http://localhost:9879/api/v1/kg/nodes?limit=50" \
  -H "Authorization: Bearer $MEMORY_API_TOKEN"
```

**Response (200):**
```json
{
  "nodes": [
    {
      "id": 1,
      "name": "dark_mode",
      "type": "preference",
      "properties": {"source": "user"}
    }
  ]
}
```

---

### Knowledge Graph — Edges

```
GET /api/v1/kg/edges?limit=100
```

**Query Parameters:**

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `limit` | int | `100` | Max edges to return |

**curl:**
```bash
curl "http://localhost:9879/api/v1/kg/edges?limit=50" \
  -H "Authorization: Bearer $MEMORY_API_TOKEN"
```

**Response (200):**
```json
{
  "edges": [
    {
      "source": 1,
      "target": 2,
      "relation": "PREFERS",
      "weight": 0.9,
      "properties": {}
    }
  ]
}
```

---

### Maintenance — Rebuild

```
POST /api/v1/maintenance/rebuild
```

Rebuilds the FTS5 full-text search index from scratch.

**curl:**
```bash
curl -X POST http://localhost:9879/api/v1/maintenance/rebuild \
  -H "Authorization: Bearer $MEMORY_API_TOKEN"
```

**Response (200):**
```json
{
  "success": true
}
```

**Errors:**

| Status | Meaning |
|--------|---------|
| 500 | Index rebuild failed |

---

### Maintenance — Compact

```
POST /api/v1/maintenance/compact
```

Compacts the database (VACUUM + index optimization).

**curl:**
```bash
curl -X POST http://localhost:9879/api/v1/maintenance/compact \
  -H "Authorization: Bearer $MEMORY_API_TOKEN"
```

**Response (200):**
```json
{
  "success": true,
  "result": "Compacted: 1200 pages freed"
}
```

---

### Maintenance — Integrity Check

```
POST /api/v1/maintenance/integrity
```

Runs a database integrity check.

**curl:**
```bash
curl -X POST http://localhost:9879/api/v1/maintenance/integrity \
  -H "Authorization: Bearer $MEMORY_API_TOKEN"
```

**Response (200):**
```json
{
  "success": true,
  "errors": []
}
```

**Response with errors (200):**
```json
{
  "success": false,
  "errors": ["FTS5 index out of sync", "vec_key count mismatch"]
}
```

---

### GDPR Erase

```
POST /api/v1/compliance/gdpr/erase
Content-Type: application/json
```

GDPR Article 17 Right-to-Be-Forgotten. The target tenant and acting principal are resolved strictly from the authenticated context (caller-supplied mismatches fail closed with `403`). Active Article 18 legal holds (`gdpr_legal_holds`) block erasure fail-closed (`held_legal_hold`).

**Request Body:**

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `data_subject_sub` | string | Yes | External subject identifier |
| `confirm` | boolean | Yes | Must be `true` |

**curl:**
```bash
curl -X POST http://localhost:9876/api/v1/compliance/gdpr/erase \
  -H "Authorization: Bearer $MEMORY_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"data_subject_sub": "user-12345", "confirm": true}'
```

**Response (200):**
Returns an Ed25519-signed `DeletionCertificate` JSON object (`request_id`, `principal_id`, `data_subject_hash`, `tenant_id`, `requested_at`, `completed_at`, `status`, `rows_deleted`, `md_files_deleted`, `certificate_hash`, `signature_algorithm` (`"ed25519"`), `signature`, `key_id`). Verify via `POST /api/v1/compliance/gdpr/verify`.

**Errors:**

| Status | Meaning |
|--------|---------|
| 400 | Missing `data_subject_sub` or `confirm` not `true` |
| 401 | Authorization required (missing or invalid token) |
| 403 | Requires `compliance:gdpr-erase-admin` (`('gdpr-erase', 'compliance')`) or tenant/principal mismatch |
| 409 | Active Article 18 legal hold blocks erasure (`held_legal_hold`) |

---

## WebSocket Events

Connect to `ws://localhost:9879/ws` for real-time events:

```bash
# Connect — token via RFC 6455 Sec-WebSocket-Protocol subprotocol
# (browser-safe: the chosen subprotocol is echoed in the 101 handshake)
curl -i -N \
  -H "Upgrade: websocket" \
  -H "Connection: Upgrade" \
  -H "Sec-WebSocket-Protocol: $MEMORY_API_TOKEN" \
  "http://localhost:9879/ws"

# Or via Authorization header (programmatic clients)
curl -i -N \
  -H "Upgrade: websocket" \
  -H "Connection: Upgrade" \
  -H "Authorization: Bearer $MEMORY_API_TOKEN" \
  "http://localhost:9879/ws"
```

Auth-in-URL (`?token=`) is **not** supported for WebSocket — credentials must
never appear in request URLs (access logs, proxies). If a subprotocol is
offered but none match the configured token, the handshake fails closed
with `401`.

**Event format:**
```json
{
  "event": "memory_event",
  "data": {
    "id": 1,
    "event_type": "saved",
    "note_id": "preferences/user-prefers-dark-mode",
    "payload": {"content": "User prefers dark mode"},
    "created_at": "2026-07-10T04:00:00Z"
  }
}
```

**Supported WebSocket actions (client → server):**
```json
{"action": "ping"}
{"action": "search", "query": "dark mode", "limit": 10}
```

**Event Types:**
- `saved` — New memory created
- `updated` — Memory updated
- `deleted` — Memory deleted
- `entity_added` — New KG entity extracted
- `relation_added` — New KG relation extracted

---

## Error Responses

All error responses follow this format:

```json
{
  "error": "Not found",
  "status": 404
}
```

**Status Codes:**

| Code | Meaning |
|------|---------|
| 200 | Success |
| 201 | Created |
| 400 | Bad request (missing fields, invalid JSON) |
| 401 | Unauthorized (missing or invalid Bearer token / session cookie) |
| 403 | Forbidden (authenticated principal lacks required RBAC permission or tenant mismatch) |
| 404 | Resource not found |
| 410 | Resource soft-deleted (recoverable) |
| 500 | Internal server error |

---

## Configuration

The API server reads these environment variables:

| Variable | Default | Description |
|----------|---------|-------------|
| `MEMORY_API_TOKEN` | (none) | Bearer token for auth |
| `MEMORY_API_CORS_ORIGINS` | (empty) | Allowed CORS origins (comma-separated; `*` and `null` are rejected) |
| `MEMORY_DB_PATH` | `./memory.db` | Database path |
| `MEMORY_AUTH_MODE` | `closed` | Network auth mode (`DEFAULT_NETWORK_AUTH_MODE = "closed"`) |
| `MEMORY_API_STRICT_TOKEN` | `true` | Fail closed on weak tokens (`infra/config.py`) |
| `API_LISTEN_HOST` | `127.0.0.1` | Bind address |
| `MEMORY_API_LISTEN_PORT` | `9876` | Bind port (legacy alias: `API_LISTEN_PORT`) |

## CORS

Configure allowed origins:

```bash
export MEMORY_API_CORS_ORIGINS="http://localhost:3000,http://localhost:8080"
```

## Stripe Webhooks

The API server supports receiving Stripe webhook events at `/api/v1/cloud/webhooks/stripe`.

### Webhook Verification Policy (Fail-Closed)
Webhook signature verification is strictly enforced across all environments. Every incoming webhook request must provide the `Stripe-Signature` header and match the configured `STRIPE_WEBHOOK_SECRET`.
- If `STRIPE_WEBHOOK_SECRET` is not configured in the server environment, the request is rejected with **HTTP 500** (`Webhook secret not configured`).
- If the `Stripe-Signature` header is missing or verification fails, the request is rejected with **HTTP 400** (`Missing Stripe-Signature header` or `Invalid webhook signature`).

### Local Development & Testing with Stripe CLI
To test Stripe webhook integration locally with signature verification:

1. Install the Stripe CLI (`brew install stripe/stripe-cli/stripe` or from stripe.com).
2. Forward webhook events to your local API server:
   ```bash
   stripe listen --forward-to localhost:9879/api/v1/cloud/webhooks/stripe
   ```
3. Copy the webhook signing secret output by the CLI (format: `whsec_...`):
   ```
   > Ready! Your webhook signing secret is whsec_1234567890abcdef...
   ```
4. Set `STRIPE_WEBHOOK_SECRET` in your environment before running the server:
   ```bash
   export STRIPE_WEBHOOK_SECRET=whsec_1234567890abcdef...
   ```
5. In another terminal, trigger a test event:
   ```bash
   stripe trigger checkout.session.completed
   ```

## Rate Limiting

The API server includes built-in rate limiting (if configured):

```bash
export MEMORY_API_RATE_LIMIT=600  # requests per minute per IP/principal (default: 600; set to 0 to disable)
```

## Troubleshooting

### `401 Unauthorized` on every request

**Cause**: The server requires a token but the client isn't sending it.

**Fix**: Include the header: `curl -H "Authorization: Bearer $MEMORY_API_TOKEN" http://localhost:9879/api/v1/memories`.

### CORS errors from browser JavaScript

**Cause**: `MEMORY_API_CORS_ORIGINS` is empty or doesn't include your origin.

**Fix**: `export MEMORY_API_CORS_ORIGINS="http://localhost:3000"` and restart the server.

### Empty search results when data exists

**Cause**: FTS5 or vector index out of sync.

**Fix**: `curl -X POST http://localhost:9879/api/v1/maintenance/rebuild -H "Authorization: Bearer $MEMORY_API_TOKEN"`

---

## Related

- [Python SDK](python-sdk.md) — Programmatic Python access
- [TypeScript SDK](typescript-sdk.md) — TypeScript/Node.js client
- [MCP Tools Reference](../reference/mcp-tools.md) — MCP tool equivalents
- [Configuration Reference](../reference/configuration.md) — All server config options
