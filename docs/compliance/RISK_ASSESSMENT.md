# Risk Assessment

**Version:** 1.0
**Effective Date:** 2026-07-19
**Owner:** System Administrator
**Review Cycle:** Quarterly

---

## 1. Purpose

This document identifies, assesses, and documents risks to the agentic-memory system, along with corresponding controls and mitigations.

## 2. Risk Matrix

| Likelihood | Impact | Risk Level | Response |
|------------|--------|------------|----------|
| Rare | Negligible | Low | Accept |
| Unlikely | Minor | Low | Accept |
| Possible | Moderate | Medium | Mitigate |
| Likely | Significant | High | Mitigate |
| Almost Certain | Severe | Critical | Mitigate/Eliminate |

## 3. Identified Risks

### 3.1 Unauthorized Access

| Attribute | Value |
|-----------|-------|
| **Likelihood** | Possible |
| **Impact** | Significant |
| **Risk Level** | High |
| **Description** | Unauthorized principal accesses memory data or performs unauthorized operations |
| **Controls** | RBAC enforcement (`infra/rbac.py`), ACL overrides (deny > allow), fail-closed network default (`DEFAULT_NETWORK_AUTH_MODE = "closed"`, `insecure_loopback = False`), zero hardcoded bypass principal IDs |
| **Mitigation** | Regular access reviews, principal lifecycle management |
| **Residual Risk** | Medium (depends on access review frequency) |

### 3.2 Data Breach / Exfiltration

| Attribute | Value |
|-----------|-------|
| **Likelihood** | Unlikely |
| **Impact** | Severe |
| **Risk Level** | High |
| **Description** | Memory data extracted without authorization |
| **Controls** | Tenant isolation, access logging, audit trail |
| **Mitigation** | **Main SQLite database is unencrypted at the application layer** and relies on OS full-disk encryption (FileVault on macOS, LUKS on Linux) plus `0600` file permissions. Backups (`.db.gz.enc`) and SSO signing keys (`idem_token_key.private_jwk`) **are** encrypted at rest with **AES-256-GCM** (via `infra/crypto.py`). |
| **Residual Risk** | Low (single-user deployment limits exposure) |

### 3.3 Configuration Drift

| Attribute | Value |
|-----------|-------|
| **Likelihood** | Likely |
| **Impact** | Moderate |
| **Risk Level** | Medium |
| **Description** | Agent configurations diverge, causing inconsistent behavior |
| **Controls** | Policy hash verification, config drift detection |
| **Mitigation** | Automated drift alerts, configuration management |
| **Residual Risk** | Low (automated detection) |

### 3.4 Audit Trail Gap

| Attribute | Value |
|-----------|-------|
| **Likelihood** | Possible |
| **Impact** | Significant |
| **Risk Level** | High |
| **Description** | Failed audit sink deliveries not captured |
| **Controls** | Append-only SHA-256 hash-chained `memory_audit_log` with SQLite triggers (migration `094`), `audit_sink_drops_total` metric, redacted `audit_sink_dead_letter.jsonl`, and controlled replay (`POST /api/v1/audit/dead-letter/replay`) |
| **Mitigation** | Dead-letter monitoring, `GET /api/v1/audit/verify-chain` tamper verification, and HTTP sink circuit breaker |
| **Residual Risk** | Low (dead letter log provides safety net) |

### 3.5 Backup Failure

| Attribute | Value |
|-----------|-------|
| **Likelihood** | Possible |
| **Impact** | Moderate |
| **Risk Level** | Medium |
| **Description** | Automated backups fail, leaving no recovery point |
| **Controls** | Backup validation, backup monitoring |
| **Mitigation** | Manual backup capability, backup retention policy |
| **Residual Risk** | Low (multiple backup mechanisms) |

### 3.6 GDPR Non-Compliance

| Attribute | Value |
|-----------|-------|
| **Likelihood** | Unlikely |
| **Impact** | Severe |
| **Risk Level** | Medium |
| **Description** | Failure to honor data subject erasure requests |
| **Controls** | Automated multi-store GDPR erasure (`infra/gdpr.py`), Art. 18 legal holds (`gdpr_legal_holds`, migration `093`), Ed25519-signed deletion certificates (`verify_certificate()`), DSAR Art. 15/20 export, and CRDT/restore erasure tombstones (`gdpr_erasure_tombstones`) |
| **Mitigation** | Regular GDPR compliance checks, anonymized `memory_audit_log` entries preserving hash-chain integrity, and restore-time tombstone replay |
| **Residual Risk** | Low (automated erasure with certificates) |

### 3.7 Insider Threat

| Attribute | Value |
|-----------|-------|
| **Likelihood** | Unlikely |
| **Impact** | Severe |
| **Risk Level** | Medium |
| **Description** | Authorized user misuses access privileges |
| **Controls** | RBAC, audit logging, access reviews |
| **Mitigation** | Least privilege, regular access reviews, monitoring |
| **Residual Risk** | Low (single-user deployment limits exposure) |

### 3.8 Service Availability

| Attribute | Value |
|-----------|-------|
| **Likelihood** | Possible |
| **Impact** | Moderate |
| **Risk Level** | Medium |
| **Description** | Memory system unavailable due to failure or overload |
| **Controls** | Background worker monitoring, task queue management |
| **Mitigation** | Redundancy, monitoring, auto-restart |
| **Residual Risk** | Low (background worker with auto-restart) |

## 4. Risk Register Summary

| Risk | Level | Controls | Residual |
|------|-------|----------|----------|
| Unauthorized Access | High | RBAC, ACL, fail-closed | Medium |
| Data Breach | High | Tenant isolation, logging | Low |
| Configuration Drift | Medium | Policy hash, drift detection | Low |
| Audit Trail Gap | High | Dead letter log | Low |
| Backup Failure | Medium | Validation, monitoring | Low |
| GDPR Non-Compliance | Medium | Automated erasure | Low |
| Insider Threat | Medium | RBAC, audit logging | Low |
| Service Availability | Medium | Worker monitoring | Low |

## 5. Risk Treatment

### 5.1 Accept
- Low residual risks with existing controls
- Document acceptance with rationale

### 5.2 Mitigate
- Implement additional controls for medium+ risks
- Regular testing of control effectiveness
- Monitoring and alerting

### 5.3 Transfer
- Consider cyber insurance for high-impact risks
- Document any risk transfer arrangements

### 5.4 Avoid
- Eliminate risky activities where possible
- Document any activities avoided

## 6. Review Cycle

| Review Type | Frequency | Owner |
|-------------|-----------|-------|
| Full risk assessment | Quarterly | System administrator |
| Control effectiveness | Monthly | System administrator |
| Incident response | After each incident | System administrator |
| Regulatory changes | As needed | System administrator |

---

*Risk assessment is supported by the Compliance dashboard's health check feature, which verifies control effectiveness across all identified risk areas.*
