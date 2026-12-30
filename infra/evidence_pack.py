"""SOC 2 Evidence Pack builder & Ed25519 verifier (Wave 2).

Produces a deterministic, canonically hashed, Ed25519-signed JSON evidence pack
containing:
  - Schema version and timestamp
  - Per-tenant audit hash-chain verification summary
  - Latest signed audit chain checkpoints
  - Immutability trigger & retention control gate status
  - Explicit audit DB + sink drop metrics
  - Retention & backup policy snapshot (no secrets or internal paths)
  - Auth/RBAC/encryption/signing-key posture (booleans & key_id only)
  - GDPR ledger counts (requests, active holds, tombstones; zero PII)

Rule 18: never includes secret values, tokens, private keys, or internal
filesystem paths in the pack output.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from infra.audit import (
    _canonical_json,
    _db_has_table,
    _resolve_signing_key_path,
    create_audit_checkpoint,
    get_audit_drop_metrics,
    verify_audit_chain,
    verify_audit_checkpoint,
)


def _canonical_sha256(obj: Any) -> str:
    return hashlib.sha256(_canonical_json(obj).encode("utf-8")).hexdigest()


def _safe_int(value: Any, default: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return value


def _collect_retention_policy() -> dict[str, Any]:
    defaults = {
        "audit_hot_days": 90,
        "audit_archive_days": 365,
        "dead_letter_days": 90,
    }
    try:
        from infra.config import get_config

        cfg = get_config()
        ret = getattr(cfg, "retention", None)
        if ret is not None:
            return {
                "audit_hot_days": _safe_int(
                    getattr(ret, "audit_hot_days", getattr(ret, "audit_log_days", 90)),
                    90,
                ),
                "audit_archive_days": _safe_int(
                    getattr(ret, "audit_retention_days", getattr(ret, "audit_archive_days", 365)),
                    365,
                ),
                "dead_letter_days": _safe_int(
                    getattr(ret, "dead_letter_days", 90),
                    90,
                ),
            }
    except Exception:
        pass
    return defaults


def _collect_immutability_status(conn: Any) -> dict[str, Any]:
    triggers = set()
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='memory_audit_log'"
        ).fetchall()
        triggers = {str(r[0]) for r in rows}
    except Exception:
        pass
    allow_delete_gate_closed = False
    control_table_exists = _db_has_table(conn, "audit_retention_control")
    if control_table_exists:
        try:
            row = conn.execute(
                "SELECT allow_delete FROM audit_retention_control WHERE id = 1"
            ).fetchone()
            allow_delete_gate_closed = row is not None and int(row[0]) == 0
        except Exception:
            allow_delete_gate_closed = False
    return {
        "no_delete_trigger": "trg_memory_audit_log_no_delete" in triggers,
        "no_update_trigger": "trg_memory_audit_log_no_update" in triggers,
        "control_table_present": control_table_exists,
        "allow_delete_gate_closed": allow_delete_gate_closed,
    }


def _collect_security_posture(key_path: Path | None, conn: Any) -> dict[str, Any]:
    api_token_configured = bool(os.environ.get("MEMORY_API_TOKEN", "").strip())
    auth_mode = (os.environ.get("MEMORY_AUTH_MODE") or "closed").strip().lower()
    if auth_mode not in ("closed", "open", "strict"):
        auth_mode = "unknown"

    master_key_env = bool(os.environ.get("MEMORY_MASTER_KEY", "").strip())
    master_key_file_present = False
    master_key_mode_0600 = False
    signing_key_env = bool(os.environ.get("MEMORY_GDPR_SIGNING_KEY", "").strip())
    signing_key_file_present = False
    signing_key_mode_0600 = False

    if key_path is not None:
        kek_file = key_path.parent / ".master_key"
        if kek_file.exists():
            master_key_file_present = True
            try:
                master_key_mode_0600 = (stat.S_IMODE(kek_file.stat().st_mode) & 0o077) == 0
            except OSError:
                master_key_mode_0600 = False
        if key_path.exists():
            signing_key_file_present = True
            try:
                signing_key_mode_0600 = (stat.S_IMODE(key_path.stat().st_mode) & 0o077) == 0
            except OSError:
                signing_key_mode_0600 = False

    rbac_tables = {
        "principals": _db_has_table(conn, "principals"),
        "roles": _db_has_table(conn, "roles"),
        "role_bindings": _db_has_table(conn, "role_bindings"),
        "policies": _db_has_table(conn, "policies"),
    }
    rbac_counts: dict[str, int] = {}
    for tbl, exists in rbac_tables.items():
        if exists:
            try:
                rbac_counts[tbl] = int(conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])
            except Exception:
                rbac_counts[tbl] = 0

    return {
        "auth_mode": auth_mode,
        "api_token_configured": api_token_configured,
        "encryption_configured": master_key_env or master_key_file_present,
        "master_key_mode_0600": master_key_mode_0600 if master_key_file_present else master_key_env,
        "signing_key_configured": signing_key_env or signing_key_file_present,
        "signing_key_mode_0600": signing_key_mode_0600 if signing_key_file_present else signing_key_env,
        "rbac_tables_present": all(rbac_tables.values()),
        "rbac_counts": rbac_counts,
    }


def _collect_gdpr_posture(conn: Any, tenant_id: str) -> dict[str, Any]:
    out = {
        "requests_count": 0,
        "active_legal_holds": 0,
        "erasure_tombstones": 0,
    }
    if _db_has_table(conn, "gdpr_requests"):
        try:
            out["requests_count"] = int(
                conn.execute(
                    "SELECT COUNT(*) FROM gdpr_requests WHERE tenant_id = ?",
                    (tenant_id,),
                ).fetchone()[0]
            )
        except Exception:
            pass
    if _db_has_table(conn, "gdpr_legal_holds"):
        try:
            out["active_legal_holds"] = int(
                conn.execute(
                    "SELECT COUNT(*) FROM gdpr_legal_holds WHERE tenant_id = ? AND status = 'active'",
                    (tenant_id,),
                ).fetchone()[0]
            )
        except Exception:
            pass
    if _db_has_table(conn, "gdpr_erasure_tombstones"):
        try:
            out["erasure_tombstones"] = int(
                conn.execute(
                    "SELECT COUNT(*) FROM gdpr_erasure_tombstones WHERE tenant_id = ?",
                    (tenant_id,),
                ).fetchone()[0]
            )
        except Exception:
            pass
    return out


def _collect_checkpoints(
    conn: Any,
    tenant_id: str,
    *,
    key_path: Path | None,
) -> list[dict[str, Any]]:
    if not _db_has_table(conn, "audit_chain_checkpoints"):
        return []
    rows = conn.execute(
        "SELECT id, tenant_id, up_to_seq_no, root_hash, key_id, signature_algorithm, created_at "
        "FROM audit_chain_checkpoints WHERE tenant_id = ? "
        "ORDER BY up_to_seq_no DESC, created_at DESC LIMIT 5",
        (tenant_id,),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for chk_id, t_id, up_to_seq, root_hash, key_id, sig_alg, created_at in rows:
        ver = verify_audit_checkpoint(conn, checkpoint_id=str(chk_id), key_path=key_path)
        out.append(
            {
                "id": str(chk_id),
                "tenant_id": str(t_id),
                "up_to_seq_no": int(up_to_seq),
                "root_hash": str(root_hash),
                "key_id": str(key_id),
                "signature_algorithm": str(sig_alg),
                "created_at": str(created_at),
                "verified": bool(ver.get("valid", False)),
            }
        )
    return out


def _schema_version_value(conn: Any) -> int:
    try:
        if _db_has_table(conn, "schema_version"):
            row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
            if row and row[0] is not None:
                return int(row[0])
    except Exception:
        pass
    try:
        from infra.migration_runner import SCHEMA_VERSION

        return int(SCHEMA_VERSION)
    except Exception:
        return 0


def build_evidence_pack(
    conn: Any,
    *,
    tenant_id: str = "default",
    key_path: Path | str | None = None,
    create_checkpoint: bool = False,
    create_key: bool = True,
) -> dict[str, Any]:
    """Build and Ed25519-sign a deterministic SOC 2 evidence pack."""
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise ValueError("tenant_id must be a non-empty string")
    t_id = tenant_id.strip()
    if not isinstance(create_checkpoint, bool):
        raise ValueError("create_checkpoint must be a boolean")
    if not isinstance(create_key, bool):
        raise ValueError("create_key must be a boolean")

    resolved_key_path = _resolve_signing_key_path(conn, key_path)
    chain_res = verify_audit_chain(conn, tenant_id=t_id)

    if create_checkpoint and chain_res.get("valid"):
        t_info = chain_res.get("tenants", {}).get(t_id, {})
        if int(t_info.get("head_seq_no", 0)) > 0:
            create_audit_checkpoint(conn, tenant_id=t_id, key_path=resolved_key_path)

    generated_at = datetime.now(timezone.utc).isoformat()
    payload: dict[str, Any] = {
        "schema_version": _schema_version_value(conn),
        "tenant_id": t_id,
        "generated_at": generated_at,
        "audit_chain": {
            "valid": bool(chain_res.get("valid", False)),
            "checked": int(chain_res.get("checked", 0)),
            "first_broken_seq_no": chain_res.get("first_broken_seq_no"),
            "reason": chain_res.get("reason"),
            "tenant_summary": chain_res.get("tenants", {}).get(t_id, {}),
        },
        "checkpoints": _collect_checkpoints(conn, t_id, key_path=resolved_key_path),
        "immutability": _collect_immutability_status(conn),
        "audit_drop_metrics": get_audit_drop_metrics(),
        "retention_policy": _collect_retention_policy(),
        "security_posture": _collect_security_posture(resolved_key_path, conn),
        "gdpr_posture": _collect_gdpr_posture(conn, t_id),
    }

    manifest_sha256 = _canonical_sha256(payload)
    from infra.crypto import load_or_create_ed25519_signing_key, sign_ed25519

    priv_pem, _pub_pem, key_id = load_or_create_ed25519_signing_key(
        key_path=resolved_key_path, create=create_key
    )
    signed_bytes = _canonical_json(
        {
            "version": "1.0",
            "tenant_id": t_id,
            "generated_at": generated_at,
            "key_id": key_id,
            "manifest_sha256": manifest_sha256,
            "signature_algorithm": "Ed25519",
        }
    ).encode("utf-8")
    signature = sign_ed25519(signed_bytes, priv_pem)

    return {
        "version": "1.0",
        "tenant_id": t_id,
        "generated_at": generated_at,
        "manifest_sha256": manifest_sha256,
        "key_id": key_id,
        "signature_algorithm": "Ed25519",
        "signature": signature,
        "payload": payload,
    }


def verify_evidence_pack(
    pack: dict[str, Any],
    *,
    public_pem: bytes | None = None,
    key_path: Path | str | None = None,
) -> dict[str, Any]:
    """Verify canonical manifest SHA-256 and Ed25519 signature of an evidence pack."""
    if not isinstance(pack, dict):
        return {
            "valid": False,
            "manifest_sha256_match": False,
            "signature_valid": False,
            "reason": "evidence pack must be a dict",
        }
    required = (
        "version",
        "tenant_id",
        "generated_at",
        "manifest_sha256",
        "key_id",
        "signature_algorithm",
        "signature",
        "payload",
    )
    for field in required:
        if field not in pack or pack[field] is None:
            return {
                "valid": False,
                "manifest_sha256_match": False,
                "signature_valid": False,
                "reason": f"missing required field: {field}",
            }
    if str(pack["signature_algorithm"]) != "Ed25519":
        return {
            "valid": False,
            "manifest_sha256_match": False,
            "signature_valid": False,
            "reason": f"unsupported signature algorithm: {pack['signature_algorithm']}",
        }
    if not isinstance(pack["payload"], dict):
        return {
            "valid": False,
            "manifest_sha256_match": False,
            "signature_valid": False,
            "reason": "payload must be a dict",
        }
    if str(pack["tenant_id"]) != str(pack["payload"].get("tenant_id")):
        return {
            "valid": False,
            "manifest_sha256_match": False,
            "signature_valid": False,
            "reason": "tenant_id mismatch between envelope and payload",
        }
    if str(pack["generated_at"]) != str(pack["payload"].get("generated_at")):
        return {
            "valid": False,
            "manifest_sha256_match": False,
            "signature_valid": False,
            "reason": "generated_at mismatch between envelope and payload",
        }

    computed_sha = _canonical_sha256(pack["payload"])
    manifest_match = hmac.compare_digest(computed_sha, str(pack["manifest_sha256"]))
    if not manifest_match:
        return {
            "valid": False,
            "manifest_sha256_match": False,
            "signature_valid": False,
            "reason": "manifest_sha256 mismatch (payload tampered)",
        }

    from infra.crypto import (
        CryptoError,
        ed25519_key_id,
        load_or_create_ed25519_signing_key,
        verify_ed25519,
    )

    pub_bytes: bytes
    if public_pem is not None:
        pub_bytes = bytes(public_pem)
    else:
        try:
            _priv, pub_bytes, _kid = load_or_create_ed25519_signing_key(
                key_path=Path(key_path) if key_path is not None else None,
                create=False,
            )
        except CryptoError:
            return {
                "valid": False,
                "manifest_sha256_match": True,
                "signature_valid": False,
                "reason": "signing key unavailable",
            }

    try:
        actual_key_id = ed25519_key_id(pub_bytes)
    except CryptoError:
        return {
            "valid": False,
            "manifest_sha256_match": True,
            "signature_valid": False,
            "reason": "invalid public key",
        }

    if not hmac.compare_digest(actual_key_id, str(pack["key_id"])):
        return {
            "valid": False,
            "manifest_sha256_match": True,
            "signature_valid": False,
            "reason": "key_id mismatch (untrusted key)",
        }

    signed_bytes = _canonical_json(
        {
            "version": str(pack["version"]),
            "tenant_id": str(pack["tenant_id"]),
            "generated_at": str(pack["generated_at"]),
            "key_id": str(pack["key_id"]),
            "manifest_sha256": str(pack["manifest_sha256"]),
            "signature_algorithm": str(pack["signature_algorithm"]),
        }
    ).encode("utf-8")
    sig_ok = verify_ed25519(signed_bytes, str(pack["signature"]), pub_bytes)
    return {
        "valid": bool(manifest_match and sig_ok),
        "manifest_sha256_match": manifest_match,
        "signature_valid": bool(sig_ok),
        "key_id": str(pack["key_id"]),
        "reason": None if sig_ok else "invalid Ed25519 signature",
    }


__all__ = ["build_evidence_pack", "verify_evidence_pack"]
