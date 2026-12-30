# Evidence Collection Guide

**Version:** 1.0
**Effective Date:** 2026-07-19
**Owner:** System Administrator
**Review Cycle:** Annual

---

## 1. Purpose

This guide describes how to collect, organize, and present compliance evidence for SOC 2 audits and internal reviews.

## 2. Evidence Categories

### 2.1 Access Control Evidence (CC6.1)

| Evidence | Source | How to Collect |
|----------|--------|----------------|
| Principal list | `principals` table | `/ui` → Compliance → Access Control |
| Role bindings | `role_bindings` table | `/ui` → Compliance → Access Control |
| ACL overrides | `acl_overrides` table | `/ui` → Compliance → Access Control |
| Access review records | `memory_audit_log` | `/ui` → Audit & SIEM → Explorer (`tool = 'rbac_authorize'`) |

**Export Command:**
```sql
SELECT * FROM principals;
SELECT * FROM role_bindings;
SELECT * FROM acl_overrides;
SELECT ts, tool, principal_id, tenant_id, args, error
FROM memory_audit_log
WHERE tool = 'rbac_authorize' OR error LIKE '%AUTHORIZATION_DENIED%'
ORDER BY ts DESC;
```

### 2.2 System Operations Evidence (CC7.2)

| Evidence | Source | How to Collect |
|----------|--------|----------------|
| Audit log entries | `memory_audit_log` | `/ui` → Audit & SIEM → Explorer (Export CSV/JSON) |
| Audit chain verification | `audit_chain_checkpoints` / triggers (`094`) | `GET /api/v1/audit/verify-chain` or `/ui` → Audit & SIEM → Verify Chain |
| Dead letter log | `audit_sink_dead_letter.jsonl` | `GET /api/v1/audit/dead-letter` or `/ui` → Audit & SIEM → SIEM |
| Failed operations | `task_queue` (`status = 'failed'`) | `/ui` → Operations → Jobs & Queue |
| System health & SLIs | `/readyz`, `/metrics`, observability summary | `GET /api/v1/observability/summary` |

**Export Command:**
```sql
SELECT ts, tool, principal_id, tenant_id, latency_ms, error
FROM memory_audit_log
ORDER BY ts DESC;
SELECT * FROM task_queue WHERE status = 'failed';
```

### 2.3 Data Protection Evidence

| Evidence | Source | How to Collect |
|----------|--------|----------------|
| GDPR erasure requests | `gdpr_requests` table | `GET /api/v1/compliance/gdpr/requests` or `/ui` → Compliance → GDPR Hub |
| Legal holds (Art. 18) | `gdpr_legal_holds` table (`093`) | `GET /api/v1/compliance/gdpr/holds` |
| Deletion certificates | Signed Ed25519 certs in `gdpr_requests` | `POST /api/v1/compliance/gdpr/verify` |
| Signed evidence pack | Signed JSON envelope (`version`, `tenant_id`, `generated_at`, `manifest_sha256`, `key_id`, `signature_algorithm`, `signature`, `payload`) | `GET` / `POST /api/v1/compliance/evidence-pack` (signed JSON) |
| Backup verification | `cron_backup_validate` logs & `.db.gz.enc` metadata | `/ui` → Operations → Backups & Restore |
| Data retention compliance | `memory_archive` table | `/ui` → Memories → Quality |

### 2.4 Tenant Isolation Evidence

| Evidence | Source | How to Collect |
|----------|--------|----------------|
| Tenant data distribution | `memories` table (`tenant_id`) | `SELECT tenant_id, COUNT(*) FROM memories GROUP BY tenant_id;` |
| Denied access / cross-tenant attempts | `memory_audit_log` | Query `rbac_authorize` denials (`json_extract(args, '$.allowed') = 0`) |
| Isolation posture | `/api/v1/compliance/posture` | `/ui` → Compliance → Posture & SOC 2 |

**Export Command:**
```sql
SELECT tenant_id, COUNT(*) FROM memories GROUP BY tenant_id;
SELECT ts, tool, principal_id, tenant_id, args, error
FROM memory_audit_log
WHERE tool = 'rbac_authorize' AND json_extract(args, '$.allowed') = 0
ORDER BY ts DESC;
```

### 2.5 Configuration Evidence

| Evidence | Source | How to Collect |
|----------|--------|----------------|
| Policy hash status | `cron_policy_hash_status` | `GET /api/v1/compliance/policy-hash` or `/ui` → Compliance → Drift & Policy Hash |
| Config drift | `cron_check_config_drift` | `GET /api/v1/compliance/drift` |
| Feature flags | `memory.toml` (audited via `PATCH /api/v1/config/flags`) | `GET /api/v1/config` (`ops:admin`, global admin) or `/ui` → System |
| Schema version | `schema_version` table (`94`) | `SELECT * FROM schema_version;` |

**Export Command:**
```sql
SELECT * FROM schema_version;
```

## 3. Evidence Export Procedures

### 3.1 One-Click Operator Console Exports

The `/ui` operator console provides signed and redacted exports:
- **SOC 2 Evidence Pack (signed JSON)**: `/ui` → Compliance → Evidence Pack (`POST /api/v1/compliance/evidence-pack`) returning a canonical Ed25519-signed JSON bundle (`version`, `tenant_id`, `generated_at`, `manifest_sha256`, `key_id`, `signature_algorithm`, `signature`, `payload`)
- **Audit Log**: `/ui` → Audit & SIEM → Explorer → Export CSV/JSON (secrets redacted)
- **DSAR Export (Art. 15/20)**: `/ui` → Compliance → GDPR Hub (`GET/POST /api/v1/compliance/gdpr/export`)

### 3.2 SQL Exports

From the repository root (or configured `MEMORY_DATA_DIR`):
```bash
cd "${AGENTIC_MEMORY_HOME:-.}"
sqlite3 memory/memory.db ".mode csv" ".headers on" \
  "SELECT * FROM memory_audit_log" > audit_log_export.csv

sqlite3 memory/memory.db ".mode csv" ".headers on" \
  "SELECT * FROM principals" > principals_export.csv

sqlite3 memory/memory.db ".mode csv" ".headers on" \
  "SELECT * FROM role_bindings" > bindings_export.csv
```

### 3.3 Log Exports

Dead-letter path resolution (`resolve_dead_letter_path()` in `infra/audit_sink.py`) checks, in order:
1. `MEMORY_AUDIT_DEAD_LETTER_PATH`
2. `<MEMORY_DATA_DIR>/audit_sink_dead_letter.jsonl`
3. `<GLOBAL_MEM_DIR>/audit_sink_dead_letter.jsonl`
4. `<MEMORY_HOME>/data/audit_sink_dead_letter.jsonl`
5. Default `<memory_dir>/audit_sink_dead_letter.jsonl`

```bash
# Export dead letter log (adjust path if env override is set)
cp "${MEMORY_AUDIT_DEAD_LETTER_PATH:-memory/audit_sink_dead_letter.jsonl}" evidence/dead_letter_export.jsonl

# Export recent worker and scheduler logs
tail -1000 memory/worker.log > evidence/worker_log_export.log
tail -1000 memory/scheduler.log > evidence/scheduler_log_export.log
```

## 4. Evidence Organization

### 4.1 Directory Structure
```
evidence/
├── access_control/
│   ├── principals.csv
│   ├── role_bindings.csv
│   └── acl_overrides.csv
├── audit_trail/
│   ├── audit_log_export.csv
│   └── dead_letter_export.jsonl
├── data_protection/
│   ├── gdpr_requests.csv
│   └── deletion_certificates/
├── tenant_isolation/
│   ├── tenant_distribution.csv
│   └── isolation_config.json
├── configuration/
│   ├── schema_version.csv
│   ├── feature_flags.json
│   └── policy_hash_status.json
└── evidence_index.md
```

### 4.2 Evidence Index

Create an `evidence_index.md` file documenting:
- Date of collection
- Collection method
- Data range covered
- Any anomalies found
- Collector identity

## 5. SOC 2 Mapping

### 5.1 Trust Service Criteria Mapping

| Criteria | Controls | Evidence |
|----------|----------|----------|
| CC6.1 | RBAC, ACL, tenant isolation | Principals, bindings, ACL rules, tenant data |
| CC6.2 | Authentication | Principal identity resolution |
| CC7.1 | Change management | Git history, migration files |
| CC7.2 | Audit logging | Audit log, dead letter log |
| CC8.1 | Configuration management | Policy hash, feature flags |

### 5.2 Evidence Retention

| Evidence Type | Retention Period |
|---------------|------------------|
| Access control records | 1 year |
| Audit logs | 1 year |
| GDPR requests | 7 years |
| Backup records | 1 year |
| Configuration snapshots | 1 year |
| Incident reports | 3 years |

## 6. Audit Preparation Checklist

### 6.1 Pre-Audit (2 weeks before)
- [ ] Run compliance health check
- [ ] Export all evidence categories
- [ ] Review access control matrix
- [ ] Verify backup integrity
- [ ] Check audit trail completeness
- [ ] Review GDPR request history

### 6.2 During Audit
- [ ] Provide evidence exports on request
- [ ] Demonstrate dashboard functionality
- [ ] Show live control operation
- [ ] Answer auditor questions
- [ ] Provide system access for review

### 6.3 Post-Audit
- [ ] Address any findings
- [ ] Update controls as needed
- [ ] Document lessons learned
- [ ] Schedule follow-up review

---

*Evidence collection is supported by the Compliance dashboard, which provides real-time access to all control data and one-click export functionality.*
