"""GDPR lifecycle engine: Right-to-Be-Forgotten (Art. 17), Legal Holds (Art. 18),
DSAR Export (Art. 15/20), Ed25519 Signed Certificates, and Tombstone Replay.

Security & invariants:
  - Fail-closed validation on ``data_subject_sub``, ``tenant_id``, and ``confirm``.
  - Active legal holds are checked inside the ``BEGIN IMMEDIATE`` erase transaction
    (no TOCTOU window); held requests return ``held_legal_hold`` with 0 deletions.
  - Strict Rule 9 lock order: ``db_path_flock`` acquired *before* DB mutation.
  - Rule 1 AST ratchet: raw content-table SQL writes stay <= 2 (derived-table
    cascades delegate to ``save.cleanup.purge_subject_derived_rows``).
  - Atomic rollback on any mid-erase error (never commits partial deletes).
  - Single-domain path containment for ``.md`` and ``.conflict-*`` cleanup;
    unlinks execute ONLY after SQL commit succeeds.
  - Append-only ``gdpr_requests`` ledger signed with Ed25519 (encrypted key via
    ``infra.crypto``).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import time
import uuid
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from infra.crypto import (
    ed25519_key_id,
    load_or_create_ed25519_signing_key,
    sign_ed25519,
    verify_ed25519,
)
from infra.pii import redact_payload

logger = logging.getLogger(__name__)

_MAX_SUBJECT_LEN = 512
_MAX_TENANT_LEN = 128
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
_WIN_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
_UNC_RE = re.compile(r"^(?:\\\\|//)([^\\/]+)[\\/]([^\\/]+)")
_SIGNATURE_ALG = "ed25519"
_REDACTED_ARGS = '{"redacted": true}'


def _has_control_chars(value: str) -> bool:
    """Return True if *value* contains ASCII control characters (< 0x20 or 0x7F)."""
    return any(ord(c) < 0x20 or ord(c) == 0x7F for c in value)


class DuplicateRequestError(ValueError):
    """Raised when a GDPR request_id already exists in the append-only ledger."""


class HoldNotFoundError(ValueError):
    """Raised when an active legal hold is not found for the tenant."""


class LegalHoldActiveError(RuntimeError):
    """Raised when callers require raising on an active Art. 18 legal hold."""


@dataclass
class DeletionCertificate:
    request_id: str
    principal_id: str
    data_subject_hash: str
    tenant_id: str
    requested_at: str
    completed_at: str
    status: str
    rows_deleted: dict[str, int]
    md_files_deleted: int
    certificate_hash: str
    signature_algorithm: str = _SIGNATURE_ALG
    key_id: str = ""
    signature: str = ""
    prev_cert_hash: str = ""


def _utc_now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def validate_data_subject_sub(value: Any) -> str:
    """Validate and trim *value* strictly before touching the database.

    Rejects non-``str`` (including ``bool``/``int``), ASCII control characters
    (including NUL, CR, LF, DEL), empty or whitespace-only values, and strings
    longer than 512 characters.
    """
    if not isinstance(value, str):
        raise ValueError("data_subject_sub must be a non-empty string")
    if _has_control_chars(value):
        raise ValueError("data_subject_sub must not contain control characters")
    trimmed = value.strip()
    if not trimmed:
        raise ValueError("data_subject_sub must not be empty or whitespace-only")
    if len(trimmed) > _MAX_SUBJECT_LEN:
        raise ValueError(f"data_subject_sub exceeds maximum length of {_MAX_SUBJECT_LEN}")
    return trimmed


def validate_tenant_id(value: Any) -> str:
    """Validate and trim *value* strictly before touching the database."""
    if not isinstance(value, str):
        raise ValueError("tenant_id must be a non-empty string")
    if _has_control_chars(value):
        raise ValueError("tenant_id must not contain control characters")
    trimmed = value.strip()
    if not trimmed:
        raise ValueError("tenant_id must not be empty or whitespace-only")
    if len(trimmed) > _MAX_TENANT_LEN:
        raise ValueError(f"tenant_id exceeds maximum length of {_MAX_TENANT_LEN}")
    return trimmed


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        ).fetchone()
        is not None
    )


def _has_column(conn: sqlite3.Connection, table_name: str, column_name: str) -> bool:
    try:
        cols = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
        return any(r[1] == column_name for r in cols)
    except sqlite3.OperationalError:
        return False


def _infer_db_path(conn: sqlite3.Connection, db_path: Path | str | None) -> Path | None:
    if db_path is not None:
        raw = str(db_path).strip()
        if raw and raw != ":memory:" and not raw.startswith("file:"):
            return Path(raw).resolve()
        return None
    try:
        for _seq, name, file_path in conn.execute("PRAGMA database_list").fetchall():
            if name == "main" and file_path and file_path != ":memory:":
                return Path(file_path).resolve()
    except sqlite3.Error:
        pass
    return None


def _resolve_signing_key_path(
    conn: sqlite3.Connection | None,
    db_path: Path | str | None,
    key_path: Path | str | None,
) -> Path | None:
    if key_path is not None:
        return Path(key_path)
    resolved_db = _infer_db_path(conn, db_path) if conn is not None else (
        Path(db_path).resolve() if db_path is not None else None
    )
    if resolved_db is not None:
        return resolved_db.parent / ".gdpr_signing_key"
    return None


def _default_subject_alias(tenant_id: str, subject: str) -> str:
    """Match ``save.pipeline._default_data_subject_sub(tenant_id, subject)``."""
    seed = subject or tenant_id or "anonymous"
    return "sub_" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]


def _hash_subject(
    data_subject_sub: str,
    tenant_id: str,
    *,
    conn: sqlite3.Connection | None = None,
    db_path: Path | str | None = None,
    key_path: Path | str | None = None,
) -> str:
    """Return a deterministic tenant-salted HMAC-SHA256 digest of the subject.

    Fails closed: propagates ``CryptoError`` if the signing key cannot be loaded.
    """
    resolved_key_path = _resolve_signing_key_path(conn, db_path, key_path)
    priv_pem, _pub_pem, _kid = load_or_create_ed25519_signing_key(
        key_path=resolved_key_path,
        create=True,
    )
    pepper = hashlib.sha256(b"gdpr-subject-salt-v1:" + priv_pem).digest()
    msg = f"{tenant_id}\x00{data_subject_sub}".encode("utf-8")
    return hmac.new(pepper, msg, hashlib.sha256).hexdigest()


def subject_hash_if_key_exists(
    data_subject_sub: str,
    tenant_id: str,
    *,
    conn: sqlite3.Connection | None = None,
    db_path: Path | str | None = None,
    key_path: Path | str | None = None,
) -> str | None:
    """Return the HMAC-SHA256 subject hash only if the signing key already exists.

    Never creates a new key on disk; returns ``None`` when no key is available.
    Used by cross-lane consumers (``memory_delete``, ``sync_server``,
    ``sync_client``) to match holds/tombstones produced by :func:`gdpr_erase`.
    """
    resolved_key_path = _resolve_signing_key_path(conn, db_path, key_path)
    try:
        priv_pem, _pub_pem, _kid = load_or_create_ed25519_signing_key(
            key_path=resolved_key_path,
            create=False,
        )
    except Exception:
        return None
    pepper = hashlib.sha256(b"gdpr-subject-salt-v1:" + priv_pem).digest()
    msg = f"{tenant_id}\x00{data_subject_sub}".encode("utf-8")
    return hmac.new(pepper, msg, hashlib.sha256).hexdigest()


def _path_domain(raw: str) -> tuple[str, str]:
    """Classify *raw* path into a single domain: ('unc', '//h/s'), ('win', 'c:'), or ('posix', '')."""
    m_unc = _UNC_RE.match(raw)
    if m_unc:
        return ("unc", f"//{m_unc.group(1).lower()}/{m_unc.group(2).lower()}")
    if _WIN_DRIVE_RE.match(raw):
        return ("win", raw[:2].lower())
    return ("posix", "")


def resolve_safe_source_path(source_file: str, mem_root: Path | str | None) -> Path | None:
    """Resolve *source_file* strictly inside *mem_root* (single domain, no symlinks).

    Returns ``None`` if the path escapes *mem_root*, crosses path domains,
    contains traversal/NUL, or traverses/targets a symlink.
    """
    if not isinstance(source_file, str) or not source_file or "\x00" in source_file:
        return None
    if mem_root is None:
        return None
    raw_root = str(mem_root)
    if "\x00" in raw_root or not raw_root:
        return None
    if source_file.strip() != source_file:
        source_file = source_file.strip()
        if not source_file:
            return None

    # Reject cross-domain absolute/relative paths.
    root_domain = _path_domain(raw_root)
    if root_domain[0] == "posix":
        if "\\" in source_file or _WIN_DRIVE_PREFIX_RE.match(source_file):
            return None
    is_win_abs = bool(_WIN_DRIVE_RE.match(source_file))
    is_unc_abs = bool(_UNC_RE.match(source_file))
    if is_win_abs or is_unc_abs:
        if _path_domain(source_file) != root_domain:
            return None
    elif os.path.isabs(source_file) and root_domain[0] != "posix":
        return None

    # Reject any explicit '..' traversal segment before resolving.
    parts = re.split(r"[\\/]+", source_file)
    if ".." in parts:
        return None

    try:
        root_resolved = Path(os.path.realpath(raw_root))
        candidate_raw = Path(source_file) if os.path.isabs(source_file) else (root_resolved / source_file)

        # Reject symlinks anywhere along the path inside root_resolved.
        rel_check = candidate_raw
        if os.path.isabs(source_file):
            norm_cand = Path(os.path.normpath(str(candidate_raw)))
            if norm_cand == root_resolved:
                return None
            if os.path.commonpath([str(root_resolved), str(norm_cand)]) != str(root_resolved):
                return None
            rel_parts = norm_cand.relative_to(root_resolved).parts
            cur = root_resolved
            for seg in rel_parts:
                cur = cur / seg
                if os.path.islink(str(cur)):
                    return None
            rel_check = cur
        else:
            cur = root_resolved
            for seg in parts:
                if not seg or seg == ".":
                    continue
                cur = cur / seg
                if os.path.islink(str(cur)):
                    return None
            rel_check = cur

        resolved = Path(os.path.realpath(str(rel_check)))
        if resolved == root_resolved:
            return None
        if os.path.commonpath([str(root_resolved), str(resolved)]) != str(root_resolved):
            return None
        if not resolved.is_relative_to(root_resolved):
            return None
        return resolved
    except (ValueError, OSError):
        return None


def _collect_safe_md_and_conflicts(
    source_files: list[str],
    mem_root: Path | None,
) -> list[Path]:
    """Collect validated in-root ``.md`` files and matching ``.conflict-*`` siblings."""
    if mem_root is None:
        return []
    found: list[Path] = []
    seen: set[Path] = set()
    for sf in source_files:
        safe = resolve_safe_source_path(sf, mem_root)
        if safe is None:
            logger.warning("gdpr: skipping unsafe or out-of-root source_file")
            continue
        if safe.exists() and not safe.is_symlink() and safe.is_file():
            if safe not in seen:
                seen.add(safe)
                found.append(safe)
        # Collect matching '<name>.conflict-*' siblings strictly inside mem_root.
        parent = safe.parent
        prefix = safe.name + ".conflict-"
        try:
            if parent.is_dir() and not parent.is_symlink():
                for entry in parent.iterdir():
                    if entry.name.startswith(prefix) and not entry.is_symlink() and entry.is_file():
                        resolved_sibling = resolve_safe_source_path(str(entry), mem_root)
                        if resolved_sibling is not None and resolved_sibling not in seen:
                            seen.add(resolved_sibling)
                            found.append(resolved_sibling)
        except OSError as exc:
            logger.warning("gdpr: failed scanning conflict siblings: %s", exc)
    return found


def _canonical_cert_bytes(cert_dict: dict[str, Any]) -> bytes:
    """Serialize certificate payload excluding ``certificate_hash`` and ``signature``."""
    body = {k: v for k, v in cert_dict.items() if k not in ("certificate_hash", "signature")}
    return json.dumps(body, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")


def _latest_cert_hash(conn: sqlite3.Connection, tenant_id: str) -> str:
    """Return the latest stored certificate_hash for *tenant_id* (chain link)."""
    if not _table_exists(conn, "gdpr_requests"):
        return ""
    try:
        row = conn.execute(
            "SELECT deletion_certificate_json FROM gdpr_requests "
            "WHERE tenant_id = ? AND status = 'completed' AND deletion_certificate_json IS NOT NULL "
            "ORDER BY rowid DESC LIMIT 1",
            (tenant_id,),
        ).fetchone()
        if row and row[0]:
            parsed = json.loads(row[0])
            if isinstance(parsed, dict):
                return str(parsed.get("certificate_hash") or "")
    except Exception:
        pass
    return ""


def _sign_certificate_ed25519(
    cert: DeletionCertificate,
    *,
    conn: sqlite3.Connection | None = None,
    db_path: Path | str | None = None,
    key_path: Path | str | None = None,
) -> DeletionCertificate:
    """Populate ``key_id``, ``signature_algorithm``, ``certificate_hash``, and ``signature``."""
    resolved_key_path = _resolve_signing_key_path(conn, db_path, key_path)
    priv_pem, _pub_pem, kid = load_or_create_ed25519_signing_key(
        key_path=resolved_key_path,
        create=True,
    )
    cert.signature_algorithm = _SIGNATURE_ALG
    cert.key_id = kid
    canonical = _canonical_cert_bytes(asdict(cert))
    cert.certificate_hash = hashlib.sha256(canonical).hexdigest()
    cert.signature = sign_ed25519(canonical, priv_pem)
    return cert


def verify_certificate(
    cert: dict[str, Any],
    *,
    public_pem: bytes | None = None,
    key_path: Path | str | None = None,
) -> bool:
    """Verify an Ed25519-signed GDPR deletion cert or export manifest. Fail-closed."""
    if not isinstance(cert, dict):
        return False
    alg = cert.get("signature_algorithm")
    if alg != _SIGNATURE_ALG:
        return False
    sig = cert.get("signature")
    cert_hash = cert.get("certificate_hash")
    key_id = cert.get("key_id")
    if (
        not isinstance(sig, str) or not sig.strip()
        or not isinstance(cert_hash, str) or len(cert_hash) != 64
        or not isinstance(key_id, str) or not key_id.strip()
    ):
        return False
    try:
        if public_pem is not None:
            pub = bytes(public_pem)
            expected_kid = ed25519_key_id(pub)
        else:
            _priv, pub, expected_kid = load_or_create_ed25519_signing_key(
                key_path=key_path,
                create=False,
            )
    except Exception:
        return False
    if not hmac.compare_digest(expected_kid, key_id):
        return False
    try:
        canonical = _canonical_cert_bytes(cert)
    except (TypeError, ValueError):
        return False
    actual_hash = hashlib.sha256(canonical).hexdigest()
    if not hmac.compare_digest(actual_hash, cert_hash):
        return False
    return verify_ed25519(canonical, sig, pub)


def _record_request(
    conn: sqlite3.Connection,
    cert: DeletionCertificate,
    *,
    request_type: str = "erase",
    legal_basis: str | None = None,
    due_at: str | None = None,
    hold_flag: int = 0,
) -> None:
    """Append-only INSERT into ``gdpr_requests``. Never swallows DB errors."""
    if not _table_exists(conn, "gdpr_requests"):
        raise RuntimeError("gdpr_requests table does not exist")
    cert_json = json.dumps(asdict(cert), sort_keys=True, separators=(",", ":"), default=str)
    has_v93 = _has_column(conn, "gdpr_requests", "request_type")
    try:
        if has_v93:
            conn.execute(
                "INSERT INTO gdpr_requests "
                "(id, principal_id, data_subject_hash, requested_at, completed_at, "
                " status, deletion_certificate_json, tenant_id, request_type, due_at, "
                " legal_basis, hold_flag, signature_algorithm, key_id, signature, prev_cert_hash) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    cert.request_id,
                    cert.principal_id,
                    cert.data_subject_hash,
                    cert.requested_at,
                    cert.completed_at,
                    cert.status,
                    cert_json,
                    cert.tenant_id,
                    request_type,
                    due_at,
                    legal_basis,
                    int(bool(hold_flag)),
                    cert.signature_algorithm,
                    cert.key_id,
                    cert.signature,
                    cert.prev_cert_hash,
                ),
            )
        else:
            conn.execute(
                "INSERT INTO gdpr_requests "
                "(id, principal_id, data_subject_hash, requested_at, completed_at, "
                " status, deletion_certificate_json, tenant_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    cert.request_id,
                    cert.principal_id,
                    cert.data_subject_hash,
                    cert.requested_at,
                    cert.completed_at,
                    cert.status,
                    cert_json,
                    cert.tenant_id,
                ),
            )
    except sqlite3.IntegrityError as exc:
        raise DuplicateRequestError(f"GDPR request_id already exists: {cert.request_id}") from exc


def has_active_legal_hold(
    conn: sqlite3.Connection,
    tenant_id: str,
    data_subject_sub: str,
    *,
    db_path: Path | str | None = None,
    key_path: Path | str | None = None,
) -> dict[str, Any] | None:
    """Return the active Art. 18 legal hold row for *(tenant_id, data_subject_sub)*, or None."""
    tenant = validate_tenant_id(tenant_id)
    sub = validate_data_subject_sub(data_subject_sub)
    if not _table_exists(conn, "gdpr_legal_holds"):
        return None
    sub_hash = _hash_subject(sub, tenant, conn=conn, db_path=db_path, key_path=key_path)
    row = conn.execute(
        "SELECT id, tenant_id, data_subject_hash, reason, created_by, created_at, expires_at, status "
        "FROM gdpr_legal_holds "
        "WHERE tenant_id = ? AND data_subject_hash = ? AND status = 'active' "
        "AND (expires_at IS NULL OR datetime(expires_at) IS NULL OR datetime(expires_at) > datetime('now')) "
        "ORDER BY created_at DESC LIMIT 1",
        (tenant, sub_hash),
    ).fetchone()
    if row is None:
        return None
    return {
        "id": row[0],
        "tenant_id": row[1],
        "data_subject_hash": row[2],
        "reason": row[3],
        "created_by": row[4],
        "created_at": row[5],
        "expires_at": row[6],
        "status": row[7],
    }


def place_legal_hold(
    conn: sqlite3.Connection,
    tenant_id: str,
    data_subject_sub: str,
    reason: str,
    created_by: str,
    *,
    expires_at: str | None = None,
    hold_id: str | None = None,
    db_path: Path | str | None = None,
    key_path: Path | str | None = None,
) -> dict[str, Any]:
    """Place an active Art. 18 legal hold preventing erasure for a data subject."""
    tenant = validate_tenant_id(tenant_id)
    sub = validate_data_subject_sub(data_subject_sub)
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("reason must be a non-empty string")
    if not isinstance(created_by, str) or not created_by.strip():
        raise ValueError("created_by must be a non-empty string")
    if expires_at is not None:
        if not isinstance(expires_at, str) or not expires_at.strip() or "\x00" in expires_at:
            raise ValueError("expires_at must be a non-empty ISO timestamp string or None")
        expires_at = expires_at.strip()
        if conn.execute("SELECT datetime(?)", (expires_at,)).fetchone()[0] is None:
            raise ValueError("expires_at must be a valid SQLite/ISO-8601 timestamp")
    hid = hold_id.strip() if isinstance(hold_id, str) and hold_id.strip() else f"hold-{uuid.uuid4().hex[:16]}"
    sub_hash = _hash_subject(sub, tenant, conn=conn, db_path=db_path, key_path=key_path)
    created_at = _utc_now_iso()
    conn.execute(
        "INSERT INTO gdpr_legal_holds "
        "(id, tenant_id, data_subject_hash, reason, created_by, created_at, expires_at, status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'active')",
        (hid, tenant, sub_hash, reason.strip()[:1024], created_by.strip()[:256], created_at, expires_at),
    )
    conn.commit()
    return {
        "id": hid,
        "tenant_id": tenant,
        "data_subject_hash": sub_hash,
        "reason": reason.strip()[:1024],
        "created_by": created_by.strip()[:256],
        "created_at": created_at,
        "expires_at": expires_at,
        "status": "active",
    }


def release_legal_hold(
    conn: sqlite3.Connection,
    tenant_id: str,
    hold_id: str,
    released_by: str,
) -> dict[str, Any]:
    """Release an active legal hold scoped to *tenant_id*."""
    tenant = validate_tenant_id(tenant_id)
    if not isinstance(hold_id, str) or not hold_id.strip():
        raise ValueError("hold_id must be a non-empty string")
    if not isinstance(released_by, str) or not released_by.strip():
        raise ValueError("released_by must be a non-empty string")
    released_at = _utc_now_iso()
    cur = conn.execute(
        "UPDATE gdpr_legal_holds "
        "SET status = 'released', released_at = ?, released_by = ? "
        "WHERE id = ? AND tenant_id = ? AND status = 'active'",
        (released_at, released_by.strip()[:256], hold_id.strip(), tenant),
    )
    conn.commit()
    if cur.rowcount == 0:
        raise HoldNotFoundError("Active legal hold not found for tenant")
    return {
        "id": hold_id.strip(),
        "tenant_id": tenant,
        "status": "released",
        "released_at": released_at,
        "released_by": released_by.strip()[:256],
    }


def list_legal_holds(
    conn: sqlite3.Connection,
    tenant_id: str,
    *,
    status: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """List legal holds scoped strictly to *tenant_id*."""
    tenant = validate_tenant_id(tenant_id)
    if not _table_exists(conn, "gdpr_legal_holds"):
        return []
    capped = max(1, min(int(limit), 500))
    if status in ("active", "released"):
        rows = conn.execute(
            "SELECT id, tenant_id, data_subject_hash, reason, created_by, created_at, "
            "expires_at, released_at, released_by, status "
            "FROM gdpr_legal_holds WHERE tenant_id = ? AND status = ? "
            "ORDER BY created_at DESC LIMIT ?",
            (tenant, status, capped),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT id, tenant_id, data_subject_hash, reason, created_by, created_at, "
            "expires_at, released_at, released_by, status "
            "FROM gdpr_legal_holds WHERE tenant_id = ? "
            "ORDER BY created_at DESC LIMIT ?",
            (tenant, capped),
        ).fetchall()
    return [
        {
            "id": r[0],
            "tenant_id": r[1],
            "data_subject_hash": r[2],
            "reason": r[3],
            "created_by": r[4],
            "created_at": r[5],
            "expires_at": r[6],
            "released_at": r[7],
            "released_by": r[8],
            "status": r[9],
        }
        for r in rows
    ]


def _anonymize_audit_log(
    conn: sqlite3.Connection,
    tenant_id: str,
    data_subject_sub: str,
    data_subject_hash: str,
    memory_ids: list[str],
) -> int:
    """Anonymize matching ``memory_audit_log`` rows without deleting evidence."""
    if not _table_exists(conn, "memory_audit_log"):
        return 0
    tombstone = f"erased-subject-{data_subject_hash}"
    alias = _default_subject_alias(tenant_id, data_subject_sub)
    has_tenant = _has_column(conn, "memory_audit_log", "tenant_id")
    has_top1 = _has_column(conn, "memory_audit_log", "top1_id")
    has_error = _has_column(conn, "memory_audit_log", "error")

    set_clauses = ["principal_id = ?", "args = ?"]
    params: list[Any] = [tombstone, _REDACTED_ARGS]
    if has_error:
        set_clauses.append("error = CASE WHEN error IS NOT NULL THEN '[REDACTED]' ELSE NULL END")
    if has_top1 and memory_ids:
        ph = ",".join("?" * len(memory_ids))
        set_clauses.append(f"top1_id = CASE WHEN top1_id IN ({ph}) THEN NULL ELSE top1_id END")
        params.extend(memory_ids)

    set_sql = ", ".join(set_clauses)
    if has_tenant:
        cur = conn.execute(
            f"UPDATE memory_audit_log SET {set_sql} "
            "WHERE (tenant_id = ? OR tenant_id IS NULL) "
            "AND (principal_id = ? OR principal_id = ?)",
            params + [tenant_id, data_subject_sub, alias],
        )
    else:
        cur = conn.execute(
            f"UPDATE memory_audit_log SET {set_sql} "
            "WHERE principal_id = ? OR principal_id = ?",
            params + [data_subject_sub, alias],
        )
    affected = max(0, int(cur.rowcount or 0))
    # Clear erased memory_id references from top1_id on admin/agent search rows too.
    if has_top1 and memory_ids:
        for i in range(0, len(memory_ids), 900):
            chunk = memory_ids[i : i + 900]
            ph = ",".join("?" * len(chunk))
            if has_tenant:
                c2 = conn.execute(
                    f"UPDATE memory_audit_log SET top1_id = NULL "
                    f"WHERE (tenant_id = ? OR tenant_id IS NULL) AND top1_id IN ({ph})",
                    [tenant_id, *chunk],
                )
            else:
                c2 = conn.execute(
                    f"UPDATE memory_audit_log SET top1_id = NULL WHERE top1_id IN ({ph})",
                    list(chunk),
                )
            affected += max(0, int(c2.rowcount or 0))
    return affected


def _record_erasure_tombstones(
    conn: sqlite3.Connection,
    tenant_id: str,
    data_subject_hash: str,
    request_id: str,
    memory_ids: list[str],
    origin_agent_id: str,
) -> int:
    """Persist erasure tombstones for CRDT anti-resurrection and restore replay."""
    if not _table_exists(conn, "gdpr_erasure_tombstones"):
        return 0
    erased_at = _utc_now_iso()
    rows: list[tuple[Any, ...]] = []
    if memory_ids:
        for mid in memory_ids:
            rows.append((
                f"tomb-{uuid.uuid4().hex}",
                tenant_id,
                mid,
                data_subject_hash,
                request_id,
                erased_at,
                origin_agent_id,
            ))
    else:
        rows.append((
            f"tomb-{uuid.uuid4().hex}",
            tenant_id,
            None,
            data_subject_hash,
            request_id,
            erased_at,
            origin_agent_id,
        ))
    conn.executemany(
        "INSERT INTO gdpr_erasure_tombstones "
        "(id, tenant_id, note_id, data_subject_hash, request_id, erased_at, origin_agent_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    return len(rows)


def _invalidate_usearch_db_rows(conn: sqlite3.Connection) -> bool:
    """Clear persisted USearch index blobs in SQLite if present. Returns True if cleared."""
    cleared = False
    for tbl in ("memory_vec_idx", "memory_chunk_vec_idx"):
        if _table_exists(conn, tbl):
            cur = conn.execute(f"DELETE FROM {tbl}")
            if (cur.rowcount or 0) > 0:
                cleared = True
    return cleared


def _invalidate_usearch_files_and_cache(db_path: Path | None) -> int:
    """Remove on-disk USearch sidecar/index files and clear in-process caches."""
    removed = 0
    if db_path is not None:
        mem_root = db_path.parent
        candidates: list[Path] = []
        try:
            from infra.vector_store import _sidecar_dir_for_db
            sidecar = _sidecar_dir_for_db(db_path)
            if sidecar is not None and sidecar.is_dir():
                candidates.extend(p for p in sidecar.iterdir() if p.is_file() and not p.is_symlink())
        except Exception:
            pass
        try:
            for entry in mem_root.iterdir():
                if entry.is_file() and not entry.is_symlink() and entry.name.endswith(".usearch"):
                    candidates.append(entry)
        except OSError:
            pass
        for path in candidates:
            try:
                path.unlink(missing_ok=True)
                removed += 1
            except OSError as exc:
                logger.warning("gdpr: failed removing usearch artifact %s: %s", path.name, exc)
    return removed


def _flock_ctx_for_db(resolved_db: Path | None):
    """Acquire Rule 9 per-DB-path flock before touching the database."""
    if resolved_db is None:
        return nullcontext()
    from infra.db_path_flock import db_path_flock
    return db_path_flock(resolved_db)


def gdpr_erase(
    conn: sqlite3.Connection,
    principal_id: str,
    data_subject_sub: str,
    tenant_id: str = "default",
    request_id: str | None = None,
    *,
    db_path: Path | str | None = None,
    journal_path: Path | str | None = None,
    key_path: Path | str | None = None,
    skip_hold_check: bool = False,
) -> dict[str, Any]:
    """Cascading Art. 17 erase of all data for *data_subject_sub* within *tenant_id*.

    Validates inputs fail-closed before touching the database, acquires
    ``db_path_flock`` before starting the transaction, checks Art. 18 legal
    holds inside ``BEGIN IMMEDIATE``, delegates derived-table cascades to
    ``save.cleanup``, rolls back atomically on any failure, unlinks contained
    ``.md`` + ``.conflict-*`` files only after commit, and returns an
    Ed25519-signed certificate dict.
    """
    sub = validate_data_subject_sub(data_subject_sub)
    tenant = validate_tenant_id(tenant_id)
    if not isinstance(principal_id, str) or not principal_id.strip():
        raise ValueError("principal_id must be a non-empty string")
    actor = principal_id.strip()

    if request_id is None:
        req_id = f"gdpr-{uuid.uuid4().hex[:16]}"
    else:
        if not isinstance(request_id, str) or not request_id.strip() or _has_control_chars(request_id):
            raise ValueError("request_id must be a non-empty string without control characters")
        req_id = request_id.strip()

    resolved_db = _infer_db_path(conn, db_path)
    mem_root = resolved_db.parent if resolved_db is not None else None
    signing_key_path = _resolve_signing_key_path(conn, resolved_db, key_path)
    data_subject_hash = _hash_subject(sub, tenant, conn=conn, db_path=resolved_db, key_path=signing_key_path)
    requested_at = _utc_now_iso()

    rows_deleted: dict[str, int] = {}
    planned_md_paths: list[Path] = []
    staged_files: list[tuple[Path, Path]] = []
    memory_ids: list[str] = []
    should_invalidate_usearch = False
    sp_name = f"gdpr_erase_{uuid.uuid4().hex[:12]}"
    use_savepoint = False

    def _restore_staged() -> None:
        for orig_path, staged_path in reversed(staged_files):
            try:
                if staged_path.exists() and not orig_path.exists():
                    os.replace(staged_path, orig_path)
            except OSError as exc:
                logger.warning("gdpr: failed restoring staged file %s: %s", orig_path.name, exc)
        staged_files.clear()

    with _flock_ctx_for_db(resolved_db):
        use_savepoint = bool(conn.in_transaction)
        if use_savepoint:
            conn.execute(f"SAVEPOINT {sp_name}")
        else:
            conn.execute("BEGIN IMMEDIATE")

        def _rollback_txn() -> None:
            if use_savepoint:
                conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
            else:
                conn.rollback()

        def _commit_txn() -> None:
            if use_savepoint:
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
            else:
                conn.commit()

        try:
            # 1. Duplicate request_id gate (append-only ledger).
            if _table_exists(conn, "gdpr_requests"):
                existing = conn.execute(
                    "SELECT 1 FROM gdpr_requests WHERE id = ?",
                    (req_id,),
                ).fetchone()
                if existing is not None:
                    raise DuplicateRequestError(f"GDPR request_id already exists: {req_id}")

            # 2. Art. 18 legal hold check INSIDE the write transaction (zero TOCTOU).
            if not skip_hold_check:
                hold = has_active_legal_hold(
                    conn, tenant, sub, db_path=resolved_db, key_path=signing_key_path
                )
                if hold is not None:
                    _rollback_txn()
                    return {
                        "request_id": req_id,
                        "principal_id": actor,
                        "data_subject_hash": data_subject_hash,
                        "tenant_id": tenant,
                        "requested_at": requested_at,
                        "completed_at": None,
                        "status": "held_legal_hold",
                        "hold_id": hold["id"],
                        "reason": hold["reason"],
                        "rows_deleted": {},
                        "md_files_deleted": 0,
                        "certificate_hash": "",
                    }

            # 3. Collect target memories, rowids, and safe .md paths before deletion.
            mem_rows = conn.execute(
                "SELECT rowid, id, source_file FROM memories "
                "WHERE tenant_id = ? AND data_subject_sub = ?",
                (tenant, sub),
            ).fetchall()
            memory_rowids = [int(r[0]) for r in mem_rows if r[0] is not None]
            memory_ids = [str(r[1]) for r in mem_rows]
            raw_source_files = [str(r[2]) for r in mem_rows if r[2]]
            planned_md_paths = _collect_safe_md_and_conflicts(raw_source_files, mem_root)
            all_md_keys = list(dict.fromkeys(raw_source_files + [str(p) for p in planned_md_paths]))

            # 4. Collect affected KG IDs BEFORE deleting kg_facts or memories.
            from save.cleanup import (
                collect_affected_kg_ids,
                purge_fts5_if_no_trigger,
                purge_subject_derived_rows,
                rebuild_triggerless_fts5_after_delete,
            )

            kg_ids = collect_affected_kg_ids(conn, memory_ids, tenant) if memory_ids else {}

            # Detect whether embeddings exist for USearch invalidation.
            if memory_ids:
                ph = ",".join("?" * len(memory_ids))
                for emb_tbl, col in (
                    ("memory_embeddings", "memory_id"),
                    ("memory_chunk_embeddings", "parent_id"),
                ):
                    if _table_exists(conn, emb_tbl):
                        try:
                            hit = conn.execute(
                                f"SELECT 1 FROM {emb_tbl} WHERE {col} IN ({ph}) LIMIT 1",
                                memory_ids,
                            ).fetchone()
                            if hit is not None:
                                should_invalidate_usearch = True
                                break
                        except sqlite3.OperationalError:
                            pass

            # 5. Purge derived rows (FK-safe order) via save/cleanup.py.
            derived_counts = purge_subject_derived_rows(
                conn,
                memory_ids,
                tenant,
                md_paths=all_md_keys,
                kg_ids=kg_ids,
                data_subject_sub=sub,
            )
            if isinstance(derived_counts, dict):
                rows_deleted.update({k: int(v) for k, v in derived_counts.items()})

            # 6. FTS5 fallback purge BEFORE deleting memories (external-content FTS5
            #    reads tokens from the content table on DELETE when triggers are absent).
            deferred_fts: set[str] = set()
            fts_counts = purge_fts5_if_no_trigger(
                conn,
                memory_ids,
                rowids=memory_rowids,
                rebuild_derived=False,
                deferred_fts=deferred_fts,
            )
            if isinstance(fts_counts, dict):
                rows_deleted.update({k: int(v) for k, v in fts_counts.items()})

            # 7. Delete core memories rows (Content table write #1 of 2 — Rule 1 ratchet <= 2).
            cur = conn.execute(
                "DELETE FROM memories WHERE tenant_id = ? AND data_subject_sub = ?",
                (tenant, sub),
            )
            rows_deleted["memories"] = max(0, int(cur.rowcount or 0))

            # 7b. Rebuild any triggerless derived external-content FTS5 tables AFTER deletes.
            rebuilt_fts = rebuild_triggerless_fts5_after_delete(
                conn, derived_counts, force_tables=deferred_fts or None
            )
            if isinstance(rebuilt_fts, dict):
                rows_deleted.update({k: int(v) for k, v in rebuilt_fts.items()})

            # 8. Purge memory_events AFTER deleting memories so 093 tombstone events are scrubbed too.
            if memory_ids and _table_exists(conn, "memory_events"):
                ph = ",".join("?" * len(memory_ids))
                cur = conn.execute(
                    f"DELETE FROM memory_events WHERE note_id IN ({ph})",
                    memory_ids,
                )
                rows_deleted["memory_events"] = rows_deleted.get("memory_events", 0) + max(
                    0, int(cur.rowcount or 0)
                )

            # 9. Invalidate USearch blobs in SQLite if embeddings were erased.
            if should_invalidate_usearch:
                _invalidate_usearch_db_rows(conn)
                rows_deleted["usearch_invalidated"] = 1

            # 10. Anonymize memory_audit_log (NEVER bulk-delete audit evidence).
            rows_deleted["memory_audit_log_anonymized"] = _anonymize_audit_log(
                conn, tenant, sub, data_subject_hash, memory_ids
            )

            # 11. Record erasure tombstones for CRDT anti-resurrection & restore replay.
            rows_deleted["gdpr_erasure_tombstones"] = _record_erasure_tombstones(
                conn, tenant, data_subject_hash, req_id, memory_ids, actor
            )

            # 11b. Stage-rename contained .md/.conflict-* files inside flock BEFORE signing
            #      so md_files_deleted attests real removals (restored on SQL rollback).
            for idx, path in enumerate(planned_md_paths):
                try:
                    if path.is_symlink() or not path.is_file():
                        continue
                    staged_path = path.parent / f".gdpr-staged-{sp_name}-{idx}-{path.name}"
                    os.replace(path, staged_path)
                    staged_files.append((path, staged_path))
                except OSError as exc:
                    logger.warning("gdpr: stage-rename failed for %s: %s", path.name, exc)

            # 12. Build & Ed25519-sign certificate (completed_at set post-delete).
            prev_hash = _latest_cert_hash(conn, tenant)
            completed_at = _utc_now_iso()
            cert = DeletionCertificate(
                request_id=req_id,
                principal_id=actor,
                data_subject_hash=data_subject_hash,
                tenant_id=tenant,
                requested_at=requested_at,
                completed_at=completed_at,
                status="completed",
                rows_deleted=rows_deleted,
                md_files_deleted=len(staged_files),
                certificate_hash="",
                prev_cert_hash=prev_hash,
            )
            _sign_certificate_ed25519(cert, conn=conn, db_path=resolved_db, key_path=signing_key_path)

            # 13. Append-only record in gdpr_requests, then commit atomically.
            _record_request(conn, cert, request_type="erase", legal_basis="gdpr_art_17")
            _commit_txn()

        except Exception as exc:
            _restore_staged()
            try:
                _rollback_txn()
            except Exception:
                pass
            if isinstance(exc, (DuplicateRequestError, ValueError, LegalHoldActiveError)):
                raise
            logger.error("gdpr: erase rolled back cleanly for tenant=%s req=%s", tenant, req_id)
            raise RuntimeError("GDPR erase failed and was rolled back") from exc

    # Post-commit side effects (ONLY execute after SQL durability is guaranteed).
    for _orig_path, staged_path in staged_files:
        try:
            staged_path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("gdpr: post-commit unlink failed for %s: %s", staged_path.name, exc)

    if should_invalidate_usearch:
        _invalidate_usearch_files_and_cache(resolved_db)

    # Purge pending/failed write_journal entries for subject (cross-lane contract).
    effective_journal: Path | None = None
    if journal_path is not None:
        effective_journal = Path(journal_path)
    elif mem_root is not None:
        candidate_journal = mem_root / "journal.db"
        if candidate_journal.exists():
            effective_journal = candidate_journal
    if effective_journal is not None and effective_journal.exists():
        try:
            from infra.write_journal import purge_journal_for_subject
            j_deleted = purge_journal_for_subject(
                effective_journal, tenant, sub, memory_ids=memory_ids
            )
            if j_deleted:
                logger.info("gdpr: purged %d journal rows for tenant=%s req=%s", int(j_deleted), tenant, req_id)
        except Exception as exc:
            logger.warning("gdpr: journal purge failed: %s", exc)

    return asdict(cert)


def gdpr_export_subject(
    conn: sqlite3.Connection,
    principal_id: str,
    data_subject_sub: str,
    tenant_id: str,
    *,
    request_id: str | None = None,
    db_path: Path | str | None = None,
    key_path: Path | str | None = None,
) -> dict[str, Any]:
    """Art. 15/20 DSAR export scoped strictly to *(tenant_id, data_subject_sub)*."""
    sub = validate_data_subject_sub(data_subject_sub)
    tenant = validate_tenant_id(tenant_id)
    if not isinstance(principal_id, str) or not principal_id.strip():
        raise ValueError("principal_id must be a non-empty string")
    actor = principal_id.strip()
    if request_id is None:
        req_id = f"dsar-{uuid.uuid4().hex[:16]}"
    else:
        if not isinstance(request_id, str) or not request_id.strip() or "\x00" in request_id:
            raise ValueError("request_id must be a non-empty string without NUL bytes")
        req_id = request_id.strip()
    resolved_db = _infer_db_path(conn, db_path)
    signing_key_path = _resolve_signing_key_path(conn, resolved_db, key_path)
    sub_hash = _hash_subject(sub, tenant, conn=conn, db_path=resolved_db, key_path=signing_key_path)
    requested_at = _utc_now_iso()

    # 1. Memories
    mem_rows = conn.execute(
        "SELECT id, content, category, tags, source_file, created_at, updated_at, tenant_id "
        "FROM memories WHERE tenant_id = ? AND data_subject_sub = ? ORDER BY created_at ASC",
        (tenant, sub),
    ).fetchall()
    memories = [
        {
            "id": r[0],
            "content": r[1],
            "category": r[2],
            "tags": r[3],
            "source_file": r[4],
            "created_at": r[5],
            "updated_at": r[6],
            "tenant_id": r[7],
        }
        for r in mem_rows
    ]
    memory_ids = [m["id"] for m in memories]

    # 2. KG facts & entities linked to target subject's memories
    kg_facts: list[dict[str, Any]] = []
    kg_entities: list[dict[str, Any]] = []
    if memory_ids and _table_exists(conn, "kg_facts"):
        ph = ",".join("?" * len(memory_ids))
        has_ft = _has_column(conn, "kg_facts", "tenant_id")
        if has_ft:
            fact_rows = conn.execute(
                f"SELECT id, subject, predicate, object, source_memory, subject_entity_id, object_entity_id "
                f"FROM kg_facts WHERE tenant_id = ? AND source_memory IN ({ph})",
                [tenant] + memory_ids,
            ).fetchall()
        else:
            fact_rows = conn.execute(
                f"SELECT id, subject, predicate, object, source_memory, subject_entity_id, object_entity_id "
                f"FROM kg_facts WHERE source_memory IN ({ph})",
                memory_ids,
            ).fetchall()
        entity_ids: set[int] = set()
        for r in fact_rows:
            kg_facts.append({
                "id": r[0],
                "subject": r[1],
                "predicate": r[2],
                "object": r[3],
                "source_memory": r[4],
            })
            if r[5] is not None:
                entity_ids.add(int(r[5]))
            if r[6] is not None:
                entity_ids.add(int(r[6]))
        if entity_ids and _table_exists(conn, "kg_entities"):
            eph = ",".join("?" * len(entity_ids))
            ent_list = sorted(entity_ids)
            if _has_column(conn, "kg_entities", "tenant_id"):
                ent_rows = conn.execute(
                    f"SELECT id, name, entity_type FROM kg_entities WHERE tenant_id = ? AND id IN ({eph})",
                    [tenant] + ent_list,
                ).fetchall()
            else:
                ent_rows = conn.execute(
                    f"SELECT id, name, entity_type FROM kg_entities WHERE id IN ({eph})",
                    ent_list,
                ).fetchall()
            kg_entities = [{"id": r[0], "name": r[1], "entity_type": r[2]} for r in ent_rows]

    # 3. Beliefs scoped to target memories & tenant
    beliefs: list[dict[str, Any]] = []
    if memory_ids and _table_exists(conn, "belief_assertions"):
        ph = ",".join("?" * len(memory_ids))
        has_bt = _has_column(conn, "belief_assertions", "tenant_id")
        if has_bt:
            b_rows = conn.execute(
                f"SELECT id, fact_id, memory_id, belief_status, content, confidence, created_at "
                f"FROM belief_assertions WHERE tenant_id = ? AND memory_id IN ({ph})",
                [tenant] + memory_ids,
            ).fetchall()
        else:
            b_rows = conn.execute(
                f"SELECT id, fact_id, memory_id, belief_status, content, confidence, created_at "
                f"FROM belief_assertions WHERE memory_id IN ({ph})",
                memory_ids,
            ).fetchall()
        beliefs = [
            {
                "id": r[0],
                "fact_id": r[1],
                "memory_id": r[2],
                "belief_status": r[3],
                "content": r[4],
                "confidence": r[5],
                "created_at": r[6],
            }
            for r in b_rows
        ]

    # 4. Audit summary (strictly subject-scoped, PII/secret-redacted)
    audit_summary: list[dict[str, Any]] = []
    if _table_exists(conn, "memory_audit_log"):
        alias = _default_subject_alias(tenant, sub)
        has_at = _has_column(conn, "memory_audit_log", "tenant_id")
        if has_at:
            a_rows = conn.execute(
                "SELECT ts, tool, args, latency_ms FROM memory_audit_log "
                "WHERE tenant_id = ? AND (principal_id = ? OR principal_id = ?) "
                "ORDER BY ts DESC LIMIT 200",
                (tenant, sub, alias),
            ).fetchall()
        else:
            a_rows = conn.execute(
                "SELECT ts, tool, args, latency_ms FROM memory_audit_log "
                "WHERE principal_id = ? OR principal_id = ? "
                "ORDER BY ts DESC LIMIT 200",
                (sub, alias),
            ).fetchall()
        audit_summary = [
            {
                "ts": r[0],
                "tool": r[1],
                "args": redact_payload(r[2]),
                "latency_ms": r[3],
            }
            for r in a_rows
        ]

    counts = {
        "memories": len(memories),
        "kg_facts": len(kg_facts),
        "kg_entities": len(kg_entities),
        "beliefs": len(beliefs),
        "audit_events": len(audit_summary),
    }

    prev_hash = _latest_cert_hash(conn, tenant)
    completed_at = _utc_now_iso()
    manifest_cert = DeletionCertificate(
        request_id=req_id,
        principal_id=actor,
        data_subject_hash=sub_hash,
        tenant_id=tenant,
        requested_at=requested_at,
        completed_at=completed_at,
        status="completed",
        rows_deleted=counts,
        md_files_deleted=0,
        certificate_hash="",
        prev_cert_hash=prev_hash,
    )
    _sign_certificate_ed25519(manifest_cert, conn=conn, db_path=resolved_db, key_path=signing_key_path)

    with _flock_ctx_for_db(resolved_db):
        _record_request(conn, manifest_cert, request_type="export", legal_basis="gdpr_art_15_20")
        conn.commit()

    return {
        "request_id": req_id,
        "tenant_id": tenant,
        "data_subject_hash": sub_hash,
        "requested_at": requested_at,
        "completed_at": completed_at,
        "counts": counts,
        "memories": memories,
        "kg_facts": kg_facts,
        "kg_entities": kg_entities,
        "beliefs": beliefs,
        "audit_summary": audit_summary,
        "manifest": asdict(manifest_cert),
    }


def list_gdpr_requests(
    conn: sqlite3.Connection,
    tenant_id: str,
    *,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Return append-only GDPR request ledger rows scoped to *tenant_id*."""
    tenant = validate_tenant_id(tenant_id)
    if not _table_exists(conn, "gdpr_requests"):
        return []
    capped = max(1, min(int(limit), 200))
    if _has_column(conn, "gdpr_requests", "request_type"):
        rows = conn.execute(
            "SELECT id, principal_id, data_subject_hash, requested_at, completed_at, "
            "status, deletion_certificate_json, tenant_id, request_type, due_at, "
            "legal_basis, hold_flag, signature_algorithm, key_id, prev_cert_hash "
            "FROM gdpr_requests WHERE tenant_id = ? ORDER BY rowid DESC LIMIT ?",
            (tenant, capped),
        ).fetchall()
        return [
            {
                "id": r[0],
                "principal_id": r[1],
                "data_subject_hash": r[2],
                "requested_at": r[3],
                "completed_at": r[4],
                "status": r[5],
                "certificate": json.loads(r[6]) if r[6] else None,
                "tenant_id": r[7],
                "request_type": r[8],
                "due_at": r[9],
                "legal_basis": r[10],
                "hold_flag": bool(r[11]),
                "signature_algorithm": r[12],
                "key_id": r[13],
                "prev_cert_hash": r[14],
            }
            for r in rows
        ]
    rows = conn.execute(
        "SELECT id, principal_id, data_subject_hash, requested_at, completed_at, "
        "status, deletion_certificate_json, tenant_id "
        "FROM gdpr_requests WHERE tenant_id = ? ORDER BY rowid DESC LIMIT ?",
        (tenant, capped),
    ).fetchall()
    return [
        {
            "id": r[0],
            "principal_id": r[1],
            "data_subject_hash": r[2],
            "requested_at": r[3],
            "completed_at": r[4],
            "status": r[5],
            "certificate": json.loads(r[6]) if r[6] else None,
            "tenant_id": r[7],
        }
        for r in rows
    ]


def replay_erasure_tombstones(
    conn: sqlite3.Connection,
    tombstones: list[dict[str, Any]],
    *,
    tenant_id: str | None = None,
    db_path: Path | str | None = None,
    journal_path: Path | str | None = None,
    key_path: Path | str | None = None,
) -> dict[str, int]:
    """Re-apply erasure tombstones during backup restore or sync replay."""
    from save.cleanup import (
        collect_affected_kg_ids,
        purge_fts5_if_no_trigger,
        purge_subject_derived_rows,
        rebuild_triggerless_fts5_after_delete,
    )

    scoped_tenant = validate_tenant_id(tenant_id) if tenant_id is not None else None
    resolved_db = _infer_db_path(conn, db_path)
    mem_root = resolved_db.parent if resolved_db is not None else None
    signing_key_path = _resolve_signing_key_path(conn, resolved_db, key_path)

    deleted_memories = 0
    replayed = 0
    by_tenant_notes: dict[str, set[str]] = {}
    by_tenant_hashes: dict[str, set[str]] = {}
    for tomb in tombstones:
        if not isinstance(tomb, dict):
            continue
        t_id = tomb.get("tenant_id")
        if not isinstance(t_id, str) or not t_id.strip():
            continue
        t_id = t_id.strip()
        if scoped_tenant is not None and t_id != scoped_tenant:
            continue
        note_id = tomb.get("note_id")
        if isinstance(note_id, str) and note_id.strip():
            by_tenant_notes.setdefault(t_id, set()).add(note_id.strip())
        sub_hash = tomb.get("data_subject_hash")
        if isinstance(sub_hash, str) and sub_hash.strip():
            by_tenant_hashes.setdefault(t_id, set()).add(sub_hash.strip())
        replayed += 1

    all_tenants = sorted(set(by_tenant_notes) | set(by_tenant_hashes))
    post_md_paths: list[Path] = []
    post_journal_targets: list[tuple[str, list[str], list[str]]] = []
    should_invalidate_usearch = False

    sp_name = f"gdpr_replay_{uuid.uuid4().hex[:12]}"
    with _flock_ctx_for_db(resolved_db):
        use_savepoint = bool(conn.in_transaction)
        if use_savepoint:
            conn.execute(f"SAVEPOINT {sp_name}")
        else:
            conn.execute("BEGIN IMMEDIATE")
        try:
            has_src = _has_column(conn, "memories", "source_file")
            has_sub = _has_column(conn, "memories", "data_subject_sub")
            for t_id in all_tenants:
                matched_ids: set[str] = set(by_tenant_notes.get(t_id, set()))
                sub_hashes = by_tenant_hashes.get(t_id, set())
                matched_subs: set[str] = set()
                if sub_hashes and has_sub:
                    rows = conn.execute(
                        "SELECT id, data_subject_sub FROM memories "
                        "WHERE tenant_id = ? AND data_subject_sub IS NOT NULL",
                        (t_id,),
                    ).fetchall()
                    for mid, sub_val in rows:
                        if not sub_val:
                            continue
                        s_clean = str(sub_val).strip()
                        if not s_clean:
                            continue
                        raw_h = hashlib.sha256(s_clean.encode("utf-8")).hexdigest()
                        salted_h = hashlib.sha256(f"{t_id}:{s_clean}".encode("utf-8")).hexdigest()
                        hmac_h = subject_hash_if_key_exists(
                            s_clean, t_id, conn=conn, db_path=resolved_db, key_path=signing_key_path
                        )
                        if (
                            raw_h in sub_hashes
                            or salted_h in sub_hashes
                            or (hmac_h and hmac_h in sub_hashes)
                        ):
                            matched_ids.add(str(mid))
                            matched_subs.add(s_clean)

                tombstone_ids = by_tenant_notes.get(t_id, set())
                unique_ids = sorted(matched_ids)
                if not unique_ids:
                    if tombstone_ids:
                        post_journal_targets.append((t_id, sorted(matched_subs), sorted(tombstone_ids)))
                    continue

                ph = ",".join("?" * len(unique_ids))
                sel_cols = "rowid, id, source_file" if has_src else "rowid, id"
                mem_rows = conn.execute(
                    f"SELECT {sel_cols} FROM memories WHERE tenant_id = ? AND id IN ({ph})",
                    [t_id] + unique_ids,
                ).fetchall()
                rowids = [int(r[0]) for r in mem_rows if r[0] is not None]
                raw_sources = [str(r[2]) for r in mem_rows if has_src and r[2]]
                safe_paths = _collect_safe_md_and_conflicts(raw_sources, mem_root)
                post_md_paths.extend(safe_paths)
                all_md_keys = list(dict.fromkeys(raw_sources + [str(p) for p in safe_paths]))

                for emb_tbl, col in (
                    ("memory_embeddings", "memory_id"),
                    ("memory_chunk_embeddings", "parent_id"),
                ):
                    if _table_exists(conn, emb_tbl):
                        try:
                            hit = conn.execute(
                                f"SELECT 1 FROM {emb_tbl} WHERE {col} IN ({ph}) LIMIT 1",
                                unique_ids,
                            ).fetchone()
                            if hit is not None:
                                should_invalidate_usearch = True
                                break
                        except sqlite3.OperationalError:
                            pass

                kg_ids = collect_affected_kg_ids(conn, unique_ids, t_id)
                derived_counts = purge_subject_derived_rows(
                    conn,
                    unique_ids,
                    t_id,
                    md_paths=all_md_keys or None,
                    kg_ids=kg_ids,
                )
                # FTS5 fallback purge BEFORE deleting memories (external-content FTS5
                # reads tokens from the content table on DELETE when triggers are absent).
                deferred_fts: set[str] = set()
                purge_fts5_if_no_trigger(
                    conn,
                    unique_ids,
                    rowids=rowids,
                    rebuild_derived=False,
                    deferred_fts=deferred_fts,
                )
                # Content table write #2 of 2 — Rule 1 ratchet <= 2.
                cur = conn.execute(
                    f"DELETE FROM memories WHERE tenant_id = ? AND id IN ({ph})",
                    [t_id] + unique_ids,
                )
                deleted_memories += max(0, int(cur.rowcount or 0))
                rebuild_triggerless_fts5_after_delete(
                    conn, derived_counts, force_tables=deferred_fts or None
                )
                if _table_exists(conn, "memory_events"):
                    conn.execute(
                        f"DELETE FROM memory_events WHERE note_id IN ({ph})",
                        unique_ids,
                    )
                post_journal_targets.append((t_id, sorted(matched_subs), sorted(set(unique_ids) | tombstone_ids)))

            if should_invalidate_usearch:
                _invalidate_usearch_db_rows(conn)

            if use_savepoint:
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
            else:
                conn.commit()
        except Exception:
            try:
                if use_savepoint:
                    conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                    conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                else:
                    conn.rollback()
            except Exception:
                pass
            raise

    # Post-commit side effects.
    for path in post_md_paths:
        try:
            if not path.is_symlink():
                path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("gdpr replay: unlink failed for %s: %s", path.name, exc)
    if should_invalidate_usearch:
        _invalidate_usearch_files_and_cache(resolved_db)

    effective_journal: Path | None = None
    if journal_path is not None:
        effective_journal = Path(journal_path)
    elif mem_root is not None:
        cand = mem_root / "journal.db"
        if cand.exists():
            effective_journal = cand
    if effective_journal is not None and effective_journal.exists():
        from infra.write_journal import purge_journal_for_subject

        for t_id, subs, m_ids in post_journal_targets:
            try:
                if subs:
                    for s_val in subs:
                        purge_journal_for_subject(effective_journal, t_id, s_val, memory_ids=m_ids)
                else:
                    purge_journal_for_subject(effective_journal, t_id, "", memory_ids=m_ids)
            except Exception as exc:
                logger.warning("gdpr replay: journal purge failed: %s", exc)

    return {"tombstones_replayed": replayed, "memories_deleted": deleted_memories}


__all__ = [
    "DeletionCertificate",
    "DuplicateRequestError",
    "HoldNotFoundError",
    "LegalHoldActiveError",
    "gdpr_erase",
    "gdpr_export_subject",
    "has_active_legal_hold",
    "list_gdpr_requests",
    "list_legal_holds",
    "place_legal_hold",
    "replay_erasure_tombstones",
    "resolve_safe_source_path",
    "subject_hash_if_key_exists",
    "validate_data_subject_sub",
    "validate_tenant_id",
    "verify_certificate",
]
