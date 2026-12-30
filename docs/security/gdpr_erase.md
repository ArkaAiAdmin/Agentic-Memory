# GDPR Right-to-Be-Forgotten: `gdpr_erase`

One-shot cascading wipe for data subject erasure requests
(Article 17 — Right to Erasure / Right to be Forgotten).

## Surface

| Layer | Entry point |
|---|---|
| **MCP (admin)** | `memory_maintenance(operation="gdpr_erase", principal_id=..., data_subject_sub=..., tenant_id=..., confirm=True)` |
| **REST (erase)** | `POST /api/v1/compliance/gdpr/erase` (`confirm=True`; tenant/principal bound from auth context) |
| **REST (DSAR export)** | `GET` / `POST /api/v1/compliance/gdpr/export` (Article 15/20 export) |
| **REST (holds)** | `GET` / `POST /api/v1/compliance/gdpr/holds`, `DELETE /api/v1/compliance/gdpr/holds[/<id>]` (Article 18 legal holds) |
| **REST (ledger/verify)** | `GET /api/v1/compliance/gdpr/requests`, `POST /api/v1/compliance/gdpr/verify` |
| **Python** | `infra.gdpr.gdpr_erase(conn, principal_id, data_subject_sub, tenant_id)` |

## What it deletes / anonymizes

Scoped to a single `tenant_id` (and blocked fail-closed with `held_legal_hold` if an active Article 18 hold exists in `gdpr_legal_holds`):

| Store / Table | Action |
|---|---|
| `memories` | Deleted (`tenant_id = ? AND data_subject_sub = ?`) |
| `kg_facts` | Deleted (facts sourced from erased memories) |
| `kg_entities` | Orphaned entities deleted; shared multi-tenant entities preserved |
| `kg_edges` | Edges referencing deleted entities removed |
| `backlinks` | Links referencing erased memory IDs removed |
| `memory_chunks`, `memory_chunk_embeddings`, `memory_chunk_vec_keys` | Erased memory chunks and vectors removed |
| `memory_embeddings`, `memory_vec_keys`, USearch index | Erased memory embeddings and vector index entries invalidated |
| `colbert_tokens`, `splade_tokens` | Late-interaction / sparse token rows removed |
| `memory_revision_log` | Revision history for erased memories removed |
| `memory_events` | Purged **after** deleting `memories` (scrubs migration `093` tombstone events too) |
| CRDT state & `journal.db` | Matching pending/CRDT entries purged; tombstones written to `gdpr_erasure_tombstones` |
| `memory_audit_log` | **Anonymized** (subject replaced with `erased-subject-<hmac>` and args redacted) to preserve the migration `094` append-only SHA-256 hash chain — rows are NOT deleted |
| `.md` & `.conflict-*` files | Single-domain contained files stage-renamed inside `flock` before signing and unlinked after commit |

Shared KG entities (referenced by multiple tenants) are preserved:
an entity is only deleted when *no* facts reference it after the
tenant's facts are removed.

## Authorization

- **Role:** `compliance:gdpr-erase-admin` (`role_gdpr_erase`), which grants `('gdpr-erase', 'compliance')` (re-pointed from `memory:admin` by migration `092`). It does **not** grant `memory:admin`.
- **MCP & REST gate:** `mcp_authorize(principal, "compliance", "gdpr-erase", tenant_id=...)` — fails closed with `401` when unauthenticated and `403` on missing role or caller-supplied tenant/principal mismatch.

## Deletion Certificate

Every call produces an **Ed25519-signed** `DeletionCertificate` (private key encrypted at rest via `infra/crypto.py` AES-256-GCM; deterministic tenant-salted HMAC-SHA256 `data_subject_hash`):

```json
{
  "request_id": "gdpr-abc123def456",
  "principal_id": "admin",
  "data_subject_hash": "<tenant-salted hmac-sha256 of subject sub>",
  "tenant_id": "tenant-a",
  "requested_at": "2026-07-11T10:00:00Z",
  "completed_at": "2026-07-11T10:00:01Z",
  "status": "completed",
  "rows_deleted": {"memories": 5, "kg_facts": 3, "memory_events": 5},
  "md_files_deleted": 2,
  "certificate_hash": "<sha256 of canonical fields>",
  "signature_algorithm": "ed25519",
  "signature": "<ed25519 signature>",
  "key_id": "<signing key id>"
}
```

The certificate is appended to `gdpr_requests`. Call `verify_certificate(cert)` (or `POST /api/v1/compliance/gdpr/verify`) for fail-closed cryptographic verification; tampering any field invalidates the certificate.

## Migrations

- **049:** Creates the `gdpr_requests` tracking table (`migrations/049_gdpr_requests.down.sql`).
- **092:** Re-points `role_gdpr_erase` to `('gdpr-erase', 'compliance')` and permits `'compliance'` actions in `policies` / `acl_overrides`.
- **093:** Adds `after_delete_memories_events` trigger, `gdpr_legal_holds` (Art. 18), and `gdpr_erasure_tombstones` (CRDT anti-resurrection and DP-6 restore-time tombstone replay via `replay_erasure_tombstones()`).

## Test coverage

| File | Scope |
|---|---|
| `eval/test_gdpr_erase_full_cascade.py` | Multi-store cascade, tenant isolation |
| `eval/test_gdpr_erase_certificate.py` | Certificate structure, Ed25519 verification, failure recording |
| `eval/test_gdpr_erase_refuses_cross_tenant.py` | Cross-tenant data preservation |

## Security considerations

- **Destructive:** requires `confirm=True`, active-hold clearance, and `compliance:gdpr-erase-admin` RBAC role.
- **Fail-closed on error:** partial erasure records a `failed` certificate before re-raising; legal holds block erasure without mutating rows.
- **Anti-resurrection (DP-6):** `gdpr_erasure_tombstones` replay automatically during backup restore and sync to prevent erased subjects from reappearing.
- **Audit-chain integrity (DP-4):** `memory_audit_log` rows are anonymized in place rather than deleted so migration `094` append-only triggers and SHA-256 chains stay intact.
- **Shared entities:** KG entities co-owned by multiple tenants are not deleted; only tenant-specific facts and edges are removed.
