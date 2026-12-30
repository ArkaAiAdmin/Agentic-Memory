# Data Retention Policy

**Version:** 1.0
**Effective Date:** 2026-07-19
**Owner:** System Administrator
**Review Cycle:** Annual

---

## 1. Purpose

This policy defines how long data is retained in the agentic-memory system, when it is deleted, and who authorizes retention and deletion actions.

## 2. Scope

This policy applies to all data stored in the agentic-memory system:
- Memory notes (content, metadata, embeddings)
- Knowledge graph entities and edges
- Audit logs
- Backup files
- Configuration data

## 3. Retention Periods

### 3.1 Memory Notes

| Category | Retention | Auto-Archive | Auto-Delete |
|----------|-----------|--------------|-------------|
| Lessons | Indefinite | After 180 days, fitness < 0.3 | Never |
| Decisions | Indefinite | After 180 days, fitness < 0.3 | Never |
| Projects | Project lifecycle + 90 days | After project completion | After 1 year |
| Sessions | 90 days | After 30 days | After 90 days |
| Preferences | Indefinite | Never | Never |

### 3.2 Knowledge Graph

| Data Type | Retention | Action |
|-----------|-----------|--------|
| Entities | Indefinite (unless orphaned) | Orphan cleanup after 90 days |
| Edges | Indefinite (unless orphaned) | Orphan cleanup after 90 days |
| Facts | Indefinite (unless superseded) | Superseded facts retained for audit |

### 3.3 Audit Data

Default retention settings live in `[retention]` (`infra/config.py`):

| Data Type | Config Key / Default | Action |
|-----------|----------------------|--------|
| Audit log (hot) | `audit_hot_days = 90` (`audit_log_min_days = 90`) | Retained online in hash-chained `memory_audit_log` (migration `094`) |
| Audit log (archive) | `audit_archive_days = 365` / `audit_retention_days = 365` | Archived after 1 year; append-only triggers protect live rows |
| Dead letter log | `dead_letter_days = 90` | Purged after 90 days (`audit_sink_dead_letter.jsonl`) |
| GDPR requests | 7 years (policy requirement) | Append-only `gdpr_requests` ledger + Ed25519-signed certificates |

### 3.4 Backups

| Backup Type | Retention | Notes |
|-------------|-----------|-------|
| Automated backups | `backup_retention_days = 30` (`[retention]`) | Encrypted `.db.gz.enc` (AES-256-GCM, mode `0600`, SHA-256 verified) |
| Daily / weekly / monthly tiers | 7 daily / 4 weekly / 12 monthly | Managed by backup validation & retention jobs |

## 4. Auto-Archive Process

### 4.1 Staleness Detection
Memories are flagged for archival when:
- `fitness_score < 0.3` (low relevance)
- `created_at > 90 days ago` (age threshold)
- `access_count = 0` (never accessed)

### 4.2 Archive Workflow
1. Stale memories moved to `memory_archive` table
2. Original memories deleted from `memories` table
3. Archive entry includes: original ID, content, metadata, archived_at, reason
4. Archive is irreversible (no restore capability)

### 4.3 Manual Override
Administrators can:
- Pin memories to prevent archival
- Manually archive memories before threshold
- Adjust staleness thresholds in `memory.toml`

## 5. Backup Management

### 5.1 Automated Backups
- Daily backup via `cron_backup` job (`cron/jobs.py`, `freq: "1d"`, `offset_min: 120`)
- Stored as AES-256-GCM encrypted, gzip-compressed SQLite (`.db.gz.enc`, file mode `0600`) with SHA-256 integrity verification (distinct from the live main SQLite file, which relies on OS full-disk encryption such as FileVault/LUKS)
- Validated via `cron_backup_validate` job (`freq: "1d"`, `offset_min: 135`)

### 5.2 Backup Location
Backups stored in `memory/backups/` directory (or configured backup path resolved by `infra/api_control_plane_ops.py`).

### 5.3 Backup Verification & Restore Safety
Each backup is validated for:
- AES-256-GCM decryption & gzip decompression integrity
- SHA-256 digest match and SQLite format validity
- Schema version match (`SCHEMA_VERSION = 94`) and table completeness
- Restore-time GDPR tombstone replay (`replay_erasure_tombstones()` from `gdpr_erasure_tombstones`, DP-6) so erased subjects cannot resurrect from older snapshots

## 6. Deletion Procedures

### 6.1 Soft Delete
Most deletions are soft deletes:
- `deleted_at` timestamp set
- `deleted_by` principal recorded
- Data retained for 30 days before hard delete

### 6.2 Hard Delete
Hard deletion occurs:
- After 30-day soft delete period
- Via GDPR erasure request
- Via manual administrator action

### 6.3 GDPR Erasure & Legal Holds
Right-to-be-forgotten requests (Article 17) and processing restrictions (Article 18):
1. Active legal holds in `gdpr_legal_holds` (migration `093`) block erasure fail-closed (`held_legal_hold`)
2. Memories, KG facts/orphans, chunks, embeddings, `memory_events`, CRDT state, `journal.db`, and contained `.md` + `.conflict-*` files are wiped; `memory_audit_log` rows are **anonymized** (not deleted) to preserve the migration `094` hash chain
3. Erasure tombstones are persisted in `gdpr_erasure_tombstones` for CRDT anti-resurrection and backup restore replay
4. An Ed25519-signed `DeletionCertificate` is recorded in `gdpr_requests` and verifiable via `verify_certificate()` / `POST /api/v1/compliance/gdpr/verify`

## 7. Retention Cleanup Jobs

### 7.1 Automated Jobs
- `cron_purge_expired` (`freq: "1m"`, monthly day 1) purges expired soft-deleted memories
- `cron_log_retention` (`freq: "1d"`, `offset_min: 195`) archives aged logs and enforces ephemeral/dead-letter retention
- `cron_backup` (`freq: "1d"`, `offset_min: 120`) and `cron_backup_validate` (`freq: "1d"`, `offset_min: 135`) maintain and verify encrypted backup sets

### 7.2 Manual Operations
Administrators can manage retention and backups via:
- Operator console: `/ui` → `Memories` → `Quality` and `Operations` → `Backups & Restore`
- REST API: `GET/POST /api/v1/operations/backups` and `GET /api/v1/memories/quality`
- CLI / admin router: `memory_maintenance(operation="purge_expired")`

## 8. Exceptions

Data retention exceptions require:
- Written business justification
- Legal review (for GDPR/CCPA compliance)
- Approval from system administrator
- Documentation in compliance records

## 9. Monitoring

The compliance dashboard monitors:
- Backup age and count
- Memory staleness distribution
- Archive growth rate
- Retention policy compliance

---

*Retention policies are enforced by cron jobs and the background worker. The Quality tab provides visibility into data lifecycle status.*
