#!/usr/bin/env python3
"""Cron wrapper: backup — daily SQLite backup to separate file.

Uses the SQLite backup API (not file copy) for crash-safe snapshots.
Keeps 7 daily backups, rotates older ones.

Usage:
    # Manual backup
    venv/bin/python cron_backup.py [backup_dir]

    # Install daily cron job (runs at 2am)
    venv/bin/python cron_backup.py --install-cron

    # Uninstall cron job
    venv/bin/python cron_backup.py --uninstall-cron

    # Check cron status
    venv/bin/python cron_backup.py --cron-status
"""

try:
    from _flock import acquire_lock_or_exit
except ModuleNotFoundError:
    from cron._flock import acquire_lock_or_exit
import fcntl
import gzip
import hashlib
import hmac
import json
import os
import re
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_parent = os.path.dirname(os.path.abspath(__file__))
if os.path.basename(_parent) == "cron":
    _parent = os.path.dirname(_parent)
sys.path.insert(0, _parent)
from infra.crypto import CryptoError, load_master_key
from infra.memory_common import GLOBAL_MEM_DIR, safe_close_db
from infra.infrastructure import resolve_active_memory_dir
from infra.log import setup_logging

logger = setup_logging(__name__)

BACKUP_DIR_NAME = "backups"
RETENTION_COUNT = 5  # Keep last 5 successful backups
RETENTION_MAX_AGE_DAYS = 14  # Or age <= 14 days, whichever retains more
BACKUP_RETENTION_DAYS_DEFAULT = 30  # DP-6 rolling encrypted backup policy
MAX_BACKUP_DIR_SIZE_BYTES = 15 * 1024 * 1024 * 1024  # 15 GB emergency size cap
CRON_MARKER = "# agentic-memory-backup"
CRON_SCHEDULE = "0 2 * * *"  # Daily at 2am

_ENC_MAGIC = b"AMBK\x01"
_NONCE_BYTES = 12
_PRIMARY_BACKUP_RE = re.compile(r"^memory-(?!latest\.)[^.]+\.db(\.gz(\.enc)?)?$")
_COMPANION_AUDIT_FILES: tuple[str, ...] = (
    "audit_sink.jsonl",
    "config_drift_audit.jsonl",
    "audit_sink_dead_letter.jsonl",
)


def _atomic_write_0600(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        view = memoryview(data)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short write during atomic_write_0600")
            written += n
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(str(tmp_path), str(target))
        try:
            os.chmod(str(target), 0o600)
        except OSError:
            pass
    except Exception:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _backup_aad(
    filename: str,
    schema_version: int,
    created_at: str,
    *,
    fmt: str,
    uncompressed_sha256: str,
) -> bytes:
    """Canonical AAD binding filename, schema version, timestamp, format, and payload digest."""
    payload = {
        "created_at": str(created_at),
        "filename": str(filename),
        "format": str(fmt),
        "schema_version": int(schema_version),
        "uncompressed_sha256": str(uncompressed_sha256),
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _resolve_backup_key(*, kek: bytes | None, create: bool) -> bytes:
    if kek is not None:
        if not isinstance(kek, (bytes, bytearray)) or len(kek) != 32:
            raise CryptoError("Backup KEK must be exactly 32 bytes")
        return bytes(kek)
    return load_master_key(create=create)


def _encrypt_backup_bytes(
    raw_bytes: bytes,
    *,
    filename: str,
    schema_version: int,
    created_at: str,
    fmt: str,
    kek: bytes | None = None,
) -> bytes:
    """Gzip and encrypt backup bytes with AES-256-GCM + canonical AAD."""
    key = _resolve_backup_key(kek=kek, create=True)
    uncompressed_sha = hashlib.sha256(raw_bytes).hexdigest()
    gz_bytes = gzip.compress(raw_bytes)
    meta = {
        "created_at": str(created_at),
        "filename": str(filename),
        "format": str(fmt),
        "schema_version": int(schema_version),
        "uncompressed_sha256": uncompressed_sha,
    }
    meta_bytes = json.dumps(meta, sort_keys=True, separators=(",", ":")).encode("utf-8")
    aad = _backup_aad(
        filename,
        schema_version,
        created_at,
        fmt=str(fmt),
        uncompressed_sha256=uncompressed_sha,
    )
    nonce = os.urandom(_NONCE_BYTES)
    ct = AESGCM(key).encrypt(nonce, gz_bytes, aad)
    return _ENC_MAGIC + struct.pack(">I", len(meta_bytes)) + meta_bytes + nonce + ct


def _write_sha256_sidecar(archive_path: Path, raw_encrypted: bytes) -> Path:
    digest = hashlib.sha256(raw_encrypted).hexdigest()
    sidecar = archive_path.with_name(f"{archive_path.name}.sha256")
    _atomic_write_0600(sidecar, f"{digest}  {archive_path.name}\n".encode("ascii"))
    return sidecar


def _verify_sha256_sidecar(archive_path: Path, raw_encrypted: bytes) -> None:
    sidecar = archive_path.with_name(f"{archive_path.name}.sha256")
    if not sidecar.exists() or sidecar.is_symlink():
        raise CryptoError(f"Missing or invalid .sha256 sidecar for {archive_path.name}")
    content = sidecar.read_text(encoding="ascii", errors="strict").strip()
    if not content:
        raise CryptoError(f"Empty .sha256 sidecar for {archive_path.name}")
    expected = content.split()[0].strip().lower()
    if len(expected) != 64:
        raise CryptoError(f"Malformed .sha256 sidecar for {archive_path.name}")
    actual = hashlib.sha256(raw_encrypted).hexdigest().lower()
    if not hmac.compare_digest(actual, expected):
        raise CryptoError(f"SHA-256 mismatch for {archive_path.name}")


def decrypt_backup_archive(
    backup_path: Path | str,
    *,
    kek: bytes | None = None,
    verify_checksum: bool = True,
) -> tuple[bytes, dict]:
    """Verify .sha256 sidecar, decrypt AES-256-GCM+AAD backup, and gunzip.

    Fails closed (raises ``CryptoError`` / ``ValueError``) on missing/mismatched
    checksum, filename/AAD swap, wrong KEK, tampered ciphertext, or corrupt gzip.
    """
    path = Path(backup_path)
    if not path.exists() or path.is_symlink() or not path.is_file():
        raise CryptoError(f"Backup archive not found or not a regular file: {path}")
    raw = path.read_bytes()
    if verify_checksum:
        _verify_sha256_sidecar(path, raw)

    header_len = len(_ENC_MAGIC) + 4
    if len(raw) < header_len + _NONCE_BYTES + 16 or not raw.startswith(_ENC_MAGIC):
        raise CryptoError(f"Invalid encrypted backup envelope: {path.name}")
    meta_len = struct.unpack(">I", raw[len(_ENC_MAGIC) : header_len])[0]
    meta_end = header_len + meta_len
    if meta_len <= 0 or meta_end + _NONCE_BYTES + 16 > len(raw):
        raise CryptoError(f"Truncated metadata in backup archive: {path.name}")
    try:
        meta = json.loads(raw[header_len:meta_end].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CryptoError(f"Corrupt metadata JSON in backup archive: {path.name}") from exc
    if not isinstance(meta, dict):
        raise CryptoError(f"Invalid metadata object in backup archive: {path.name}")

    meta_filename = meta.get("filename")
    schema_version = meta.get("schema_version")
    created_at = meta.get("created_at")
    meta_format = meta.get("format")
    expected_plain_sha = meta.get("uncompressed_sha256")
    if (
        not isinstance(meta_filename, str)
        or not meta_filename
        or isinstance(schema_version, bool)
        or not isinstance(schema_version, int)
        or not isinstance(created_at, str)
        or not created_at
        or not isinstance(meta_format, str)
        or not meta_format
        or not isinstance(expected_plain_sha, str)
        or len(expected_plain_sha) != 64
    ):
        raise CryptoError(f"Missing required AAD metadata fields in {path.name}")

    # Prevent swapping archive filenames across backups even when metadata is intact.
    if meta_filename != path.name:
        raise CryptoError(
            f"Backup filename/AAD mismatch: file={path.name!r} meta={meta_filename!r}"
        )

    aad = _backup_aad(
        meta_filename,
        schema_version,
        created_at,
        fmt=meta_format,
        uncompressed_sha256=expected_plain_sha,
    )
    nonce = raw[meta_end : meta_end + _NONCE_BYTES]
    ct = raw[meta_end + _NONCE_BYTES :]
    key = _resolve_backup_key(kek=kek, create=False)
    try:
        gz_bytes = AESGCM(key).decrypt(nonce, ct, aad)
    except InvalidTag as exc:
        raise CryptoError(f"AES-GCM authentication failed for {path.name}") from exc

    try:
        plain = gzip.decompress(gz_bytes)
    except OSError as exc:
        raise CryptoError(f"Gzip decompression failed for {path.name}") from exc

    actual_plain_sha = hashlib.sha256(plain).hexdigest()
    if not hmac.compare_digest(actual_plain_sha, expected_plain_sha.lower()):
        raise CryptoError(f"Uncompressed payload SHA-256 mismatch for {path.name}")

    return plain, meta


def _sqlite_snapshot_bytes(db_path: Path) -> tuple[bytes, int]:
    """Snapshot SQLite DB via backup API into a temp file and return ``(bytes, schema_version)``."""
    fd, tmp_name = tempfile.mkstemp(prefix=".snap_", suffix=".db", dir=str(db_path.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        os.chmod(str(tmp_path), 0o600)
    except OSError:
        pass
    src_conn = None
    dst_conn = None
    try:
        src_conn = sqlite3.connect(str(db_path), timeout=15.0)
        src_conn.execute("PRAGMA foreign_keys=ON")
        src_conn.execute("PRAGMA busy_timeout = 15000;")
        dst_conn = sqlite3.connect(str(tmp_path), timeout=15.0)
        dst_conn.execute("PRAGMA foreign_keys=ON")
        dst_conn.execute("PRAGMA busy_timeout = 15000;")
        src_conn.backup(dst_conn)
        schema_version = 0
        try:
            row = dst_conn.execute(
                "SELECT MAX(version) FROM schema_version"
            ).fetchone()
            if row and isinstance(row[0], int):
                schema_version = int(row[0])
        except sqlite3.OperationalError:
            schema_version = 0
        safe_close_db(dst_conn)
        dst_conn = None
        safe_close_db(src_conn)
        src_conn = None
        return tmp_path.read_bytes(), schema_version
    finally:
        for conn in (dst_conn, src_conn):
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        for stale in (tmp_path, Path(f"{tmp_path}-wal"), Path(f"{tmp_path}-shm")):
            try:
                stale.unlink(missing_ok=True)
            except OSError:
                pass


def _backup_prefix(path: Path) -> str | None:
    name = path.name
    for suffix in (".db.gz.enc", ".db.gz", ".db"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return None


def _remove_file_and_stats(path: Path) -> tuple[int, int]:
    try:
        sz = path.stat().st_size
        path.unlink()
        return 1, sz
    except OSError as exc:
        logger.debug("cron_backup: cannot unlink old backup %s: %s", path, exc)
        return 0, 0


def enforce_backup_retention(
    backup_dir: Path,
    *,
    max_age_days: int | None = None,
    min_keep: int = RETENTION_COUNT,
) -> dict:
    """Enforce backup retention policy on backup_dir:
    1. Keep last N=min_keep successful primary backups OR backups aged <= max_age_days,
       whichever retains more. (Pass ``min_keep=0`` for strict DP-6 age expiry.)
    2. Size guard: if total size of backup_dir exceeds 15GB, retain only the most recent 2.
    3. Removes matching ``.sha256`` sidecars and companion encrypted snapshots with expired backups.
    Returns dict with removed files and total remaining.
    """
    if isinstance(min_keep, bool) or not isinstance(min_keep, int) or min_keep < 0:
        raise ValueError(f"min_keep must be a non-negative integer, got {min_keep!r}")
    eff_age_days = RETENTION_MAX_AGE_DAYS if max_age_days is None else max_age_days
    if isinstance(eff_age_days, bool) or not isinstance(eff_age_days, int) or eff_age_days <= 0:
        raise ValueError(f"max_age_days must be a positive integer, got {eff_age_days!r}")

    all_files = [
        f for f in backup_dir.glob("memory-*")
        if f.is_file() and not f.is_symlink() and _PRIMARY_BACKUP_RE.match(f.name)
    ]
    # Sort by mtime descending (most recent first)
    all_files.sort(key=lambda f: f.stat().st_mtime, reverse=True)

    now = time.time()
    max_age_s = eff_age_days * 86400

    # Calculate total size across primary backups
    total_size = sum(f.stat().st_size for f in all_files)

    if total_size > MAX_BACKUP_DIR_SIZE_BYTES:
        logger.warning(
            "Backup dir exceeds 15GB limit (%d bytes); enforcing emergency retention of 2 backups",
            total_size,
        )
        keep_set = set(all_files[:2])
    else:
        keep_by_count = set(all_files[:min_keep]) if min_keep > 0 else set()
        keep_by_age = {f for f in all_files if (now - f.stat().st_mtime) <= max_age_s}
        keep_set = keep_by_count.union(keep_by_age)

    removed = 0
    removed_bytes = 0
    for f in all_files:
        if f not in keep_set:
            cnt, sz = _remove_file_and_stats(f)
            removed += cnt
            removed_bytes += sz
            if cnt:
                logger.info("Pruned expired backup: %s (%d bytes)", f.name, sz)
            # Remove matching .sha256 sidecar
            sidecar = f.with_name(f"{f.name}.sha256")
            if sidecar.exists() and not sidecar.is_symlink():
                _c, _s = _remove_file_and_stats(sidecar)
                removed_bytes += _s
            # Remove companion encrypted snapshots sharing the same backup stem
            prefix = _backup_prefix(f)
            if prefix:
                for comp in backup_dir.glob(f"{prefix}.*"):
                    if comp == f or comp == sidecar or not comp.is_file() or comp.is_symlink():
                        continue
                    if comp.name.endswith((".journal.db.gz.enc", ".journal.db.gz.enc.sha256", ".jsonl.gz.enc", ".jsonl.gz.enc.sha256")):
                        _c, _s = _remove_file_and_stats(comp)
                        removed_bytes += _s

    remaining = [f for f in all_files if f in keep_set and f.exists()]
    return {
        "removed": removed,
        "removed_bytes": removed_bytes,
        "total_backups": len(remaining),
    }


def _collect_tombstones_from_db(db_path: Path) -> list[dict]:
    if "\x00" in str(db_path):
        raise CryptoError(f"Invalid tombstone DB path (null byte): {db_path!r}")
    if db_path.is_symlink():
        raise CryptoError(f"Refusing symlinked tombstone DB path: {db_path}")
    if not db_path.exists():
        return []
    conn = None
    try:
        conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=10.0)
        conn.row_factory = sqlite3.Row
        has_tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='gdpr_erasure_tombstones'"
        ).fetchone()
        if not has_tbl:
            return []
        rows = conn.execute("SELECT * FROM gdpr_erasure_tombstones").fetchall()
        return [dict(r) for r in rows]
    except sqlite3.Error as exc:
        raise CryptoError(
            f"Failed reading GDPR tombstones from {db_path} (failing closed): {exc}"
        ) from exc
    finally:
        if conn is not None:
            conn.close()


def _persist_tombstones(conn: sqlite3.Connection, tombstones: list[dict]) -> None:
    """Persist replayed GDPR erasure tombstones into the restored DB transactionally."""
    if not tombstones:
        return
    has_tbl = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='gdpr_erasure_tombstones'"
    ).fetchone()
    if not has_tbl:
        return
    tbl_cols = [str(r[1]) for r in conn.execute("PRAGMA table_info(gdpr_erasure_tombstones)").fetchall()]
    tbl_col_set = set(tbl_cols)
    for tomb in tombstones:
        if not isinstance(tomb, dict):
            continue
        cols = [c for c in tbl_cols if c in tomb]
        if not cols or "tenant_id" not in cols or "data_subject_hash" not in cols:
            continue
        if "id" in tbl_col_set and not tomb.get("id"):
            continue
        if "request_id" in tbl_col_set and not tomb.get("request_id"):
            continue
        col_sql = ", ".join(f'"{c}"' for c in cols)
        ph = ", ".join("?" for _ in cols)
        conn.execute(
            f"INSERT OR IGNORE INTO gdpr_erasure_tombstones ({col_sql}) VALUES ({ph})",
            [tomb[c] for c in cols],
        )


def _collect_pending_replay_side_effects(
    conn: sqlite3.Connection,
    tombstones: list[dict],
    *,
    mem_root: Path,
    key_path: Path | None,
) -> tuple[list[Path], bool, list[tuple[str, list[str], list[str]]]]:
    """Gather post-swap live .md/usearch/journal side effects WITHOUT mutating live state."""
    from infra.gdpr import _collect_safe_md_and_conflicts, subject_hash_if_key_exists

    by_tenant_notes: dict[str, set[str]] = {}
    by_tenant_hashes: dict[str, set[str]] = {}
    for tomb in tombstones:
        if not isinstance(tomb, dict):
            continue
        t_id = tomb.get("tenant_id")
        if not isinstance(t_id, str) or not t_id.strip():
            continue
        t_id = t_id.strip()
        note_id = tomb.get("note_id")
        if isinstance(note_id, str) and note_id.strip():
            by_tenant_notes.setdefault(t_id, set()).add(note_id.strip())
        sub_hash = tomb.get("data_subject_hash")
        if isinstance(sub_hash, str) and sub_hash.strip():
            by_tenant_hashes.setdefault(t_id, set()).add(sub_hash.strip())

    mem_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(memories)").fetchall()}
    has_src = "source_file" in mem_cols
    has_sub = "data_subject_sub" in mem_cols
    post_md_paths: list[Path] = []
    post_journal_targets: list[tuple[str, list[str], list[str]]] = []
    should_invalidate_usearch = False

    def _tbl_exists(name: str) -> bool:
        return (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (name,),
            ).fetchone()
            is not None
        )

    for t_id in sorted(set(by_tenant_notes) | set(by_tenant_hashes)):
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
                    s_clean, t_id, conn=conn, db_path=None, key_path=key_path
                )
                if raw_h in sub_hashes or salted_h in sub_hashes or (hmac_h and hmac_h in sub_hashes):
                    matched_ids.add(str(mid))
                    matched_subs.add(s_clean)

        unique_ids = sorted(matched_ids)
        if not unique_ids:
            continue
        ph = ",".join("?" * len(unique_ids))
        if has_src:
            raw_sources = [
                str(r[0])
                for r in conn.execute(
                    f"SELECT source_file FROM memories WHERE tenant_id = ? AND id IN ({ph}) AND source_file IS NOT NULL",
                    [t_id] + unique_ids,
                ).fetchall()
                if r[0]
            ]
            post_md_paths.extend(_collect_safe_md_and_conflicts(raw_sources, mem_root))
        if not should_invalidate_usearch:
            for emb_tbl, col in (
                ("memory_embeddings", "memory_id"),
                ("memory_chunk_embeddings", "parent_id"),
            ):
                if _tbl_exists(emb_tbl):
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
        post_journal_targets.append((t_id, sorted(matched_subs), unique_ids))
    return post_md_paths, should_invalidate_usearch, post_journal_targets


def restore_backup(
    backup_path: Path | str,
    target_db_path: Path | str,
    *,
    kek: bytes | None = None,
    verify_checksum: bool = True,
    tombstones: list[dict] | None = None,
    tombstones_db_path: Path | str | None = None,
    journal_path: Path | str | None = None,
    key_path: Path | str | None = None,
) -> dict:
    """Verify, decrypt, integrity-check, replay GDPR tombstones, and restore a backup.

    Fail-closed: leaves ``target_db_path`` and live side effects completely untouched
    on any checksum, AAD, KEK, decryption, decompression, tombstone read, or SQLite
    integrity error.
    """
    from infra.db_path_flock import db_path_flock

    src = Path(backup_path)
    dst = Path(target_db_path)
    if "\x00" in str(dst):
        raise CryptoError(f"Invalid target DB path (null byte): {dst!r}")
    if dst.is_symlink():
        raise CryptoError(f"Refusing symlinked target DB path: {dst}")

    # Step 1: verify .sha256 + AES-256-GCM + AAD + filename binding + gunzip
    plain_db_bytes, meta = decrypt_backup_archive(
        src,
        kek=kek,
        verify_checksum=verify_checksum,
    )

    dst.parent.mkdir(parents=True, exist_ok=True)
    resolved_key_path = Path(key_path) if key_path is not None else (dst.parent / ".gdpr_signing_key")
    post_md_paths: list[Path] = []
    should_invalidate_usearch = False
    post_journal_targets: list[tuple[str, list[str], list[str]]] = []

    # Rule 9: hold DB flock continuously from tombstone collection through os.replace().
    with db_path_flock(dst):
        if dst.is_symlink():
            raise CryptoError(f"Refusing symlinked target DB path: {dst}")

        # Step 2: collect GDPR erasure tombstones BEFORE replacing target DB (fail closed)
        if tombstones is not None:
            collected_tombstones = list(tombstones)
        else:
            tomb_source = Path(tombstones_db_path) if tombstones_db_path is not None else dst
            collected_tombstones = _collect_tombstones_from_db(tomb_source)

        fd, tmp_name = tempfile.mkstemp(prefix=".restore_", suffix=".db", dir=str(dst.parent))
        tmp_path = Path(tmp_name)
        conn = None
        try:
            os.fchmod(fd, 0o600)
            view = memoryview(plain_db_bytes)
            written = 0
            while written < len(view):
                n = os.write(fd, view[written:])
                if n <= 0:
                    raise OSError("short write during restore_backup")
                written += n
            os.fsync(fd)
            os.close(fd)
            fd = -1

            conn = sqlite3.connect(str(tmp_path), timeout=30.0)
            conn.execute("PRAGMA foreign_keys=ON")
            integrity = [row[0] for row in conn.execute("PRAGMA integrity_check")]
            if integrity != ["ok"]:
                raise CryptoError(f"Restored DB failed integrity_check: {integrity[:5]}")

            # Step 3: DP-6 — replay GDPR erasure tombstones AND persist them inside tmp_path
            # in the same transaction; defer ALL live .md/usearch/journal side effects until
            # AFTER os.replace() succeeds.
            replay_stats = {"tombstones_replayed": 0, "memories_deleted": 0}
            if collected_tombstones:
                from infra.gdpr import replay_erasure_tombstones

                post_md_paths, should_invalidate_usearch, post_journal_targets = (
                    _collect_pending_replay_side_effects(
                        conn,
                        collected_tombstones,
                        mem_root=dst.parent,
                        key_path=resolved_key_path,
                    )
                )
                conn.execute("BEGIN IMMEDIATE")
                try:
                    # Pass db_path=":memory:" and journal_path=None so replay_erasure_tombstones
                    # performs DB row deletions only (no pre-swap live file/journal mutations).
                    replay_stats = replay_erasure_tombstones(
                        conn,
                        collected_tombstones,
                        db_path=":memory:",
                        journal_path=None,
                        key_path=resolved_key_path,
                    )
                    _persist_tombstones(conn, collected_tombstones)
                    conn.commit()
                except Exception:
                    try:
                        conn.rollback()
                    except sqlite3.Error:
                        pass
                    raise

            # Checkpoint and strip temp WAL/SHM sidecars before atomic replace.
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
            safe_close_db(conn)
            conn = None
            for tmp_sidecar in (Path(f"{tmp_path}-wal"), Path(f"{tmp_path}-shm")):
                try:
                    tmp_sidecar.unlink(missing_ok=True)
                except OSError:
                    pass

            # Step 4: atomically swap restored DB into place.
            os.replace(str(tmp_path), str(dst))
            try:
                os.chmod(str(dst), 0o600)
            except OSError:
                pass
        except Exception:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            for stale in (tmp_path, Path(f"{tmp_path}-wal"), Path(f"{tmp_path}-shm")):
                try:
                    stale.unlink(missing_ok=True)
                except OSError:
                    pass
            raise

        # Step 5: post-swap cleanup of dst WAL/SHM and live side effects ONLY after replace succeeds.
        for stale in (Path(f"{dst}-wal"), Path(f"{dst}-shm")):
            try:
                stale.unlink(missing_ok=True)
            except OSError:
                pass
        for md_path in post_md_paths:
            try:
                if not md_path.is_symlink():
                    md_path.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("restore_backup: unlink failed for %s: %s", md_path.name, exc)
        if should_invalidate_usearch:
            try:
                from infra.gdpr import _invalidate_usearch_files_and_cache

                _invalidate_usearch_files_and_cache(dst)
            except Exception as exc:
                logger.warning("restore_backup: usearch invalidation failed: %s", exc)
        if post_journal_targets:
            effective_journal: Path | None = None
            if journal_path is not None:
                effective_journal = Path(journal_path)
            else:
                cand = dst.parent / "journal.db"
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
                        logger.warning("restore_backup: journal purge failed: %s", exc)

        return {
            "restored_path": str(dst),
            "backup_path": str(src),
            "metadata": meta,
            "tombstones_replayed": int(replay_stats.get("tombstones_replayed", 0)),
            "memories_deleted": int(replay_stats.get("memories_deleted", 0)),
        }


def do_backup(
    backup_dir: Path | None = None,
    *,
    kek: bytes | None = None,
    db_path: Path | str | None = None,
    retention_days: int | None = None,
) -> dict:
    """Run encrypted rolling backup (AES-256-GCM+AAD, 0600, .sha256, companion snapshots)."""
    if db_path is not None:
        resolved_db = Path(db_path)
    else:
        env = os.environ.get("MEMORY_DB_PATH")
        resolved_db = Path(env) if env else resolve_active_memory_dir() / "memory.db"
    if not resolved_db.exists():
        return {"error": f"memory.db not found at {resolved_db}"}

    if backup_dir is None:
        backup_dir = resolved_db.parent / BACKUP_DIR_NAME
    backup_dir.mkdir(parents=True, exist_ok=True)

    # Rule 9: acquire flock FIRST, before opening any SQLite connection.
    lock_path = backup_dir / ".backup.lock"
    lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)

        now_dt = datetime.now(timezone.utc)
        ts_slug = now_dt.strftime("%Y%m%dT%H%M%SZ")
        created_at = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        suffix = uuid.uuid4().hex[:6]
        stem = f"memory-{ts_slug}-{suffix}"
        enc_name = f"{stem}.db.gz.enc"
        enc_path = backup_dir / enc_name

        last_err: Exception | None = None
        db_bytes = b""
        schema_version = 0
        for attempt in range(3):
            try:
                db_bytes, schema_version = _sqlite_snapshot_bytes(resolved_db)
                last_err = None
                break
            except sqlite3.OperationalError as exc:
                last_err = exc
                if attempt < 2:
                    delay_s = (5, 15)[attempt]
                    logger.warning(
                        "backup attempt %d/3 failed (%s); retrying in %ds",
                        attempt + 1,
                        exc,
                        delay_s,
                    )
                    time.sleep(delay_s)
        if last_err is not None:
            return {"error": f"backup failed after 3 attempts: {last_err}"}

        enc_bytes = _encrypt_backup_bytes(
            db_bytes,
            filename=enc_name,
            schema_version=schema_version,
            created_at=created_at,
            fmt="db.gz.enc",
            kek=kek,
        )
        _atomic_write_0600(enc_path, enc_bytes)
        sidecar_path = _write_sha256_sidecar(enc_path, enc_bytes)
        backup_size = len(enc_bytes)

        companions: list[str] = []
        # Companion journal.db snapshot (if present)
        journal_path = resolved_db.parent / "journal.db"
        if journal_path.exists() and not journal_path.is_symlink():
            try:
                j_bytes, j_sv = _sqlite_snapshot_bytes(journal_path)
                j_name = f"{stem}.journal.db.gz.enc"
                j_enc = _encrypt_backup_bytes(
                    j_bytes,
                    filename=j_name,
                    schema_version=j_sv,
                    created_at=created_at,
                    fmt="journal.db.gz.enc",
                    kek=kek,
                )
                j_path = backup_dir / j_name
                _atomic_write_0600(j_path, j_enc)
                _write_sha256_sidecar(j_path, j_enc)
                companions.append(str(j_path))
            except Exception as exc:
                logger.warning("cron_backup: companion journal.db backup failed: %s", exc)

        # Companion audit JSONL snapshots (if present)
        for audit_fname in _COMPANION_AUDIT_FILES:
            a_src = resolved_db.parent / audit_fname
            if a_src.exists() and a_src.is_file() and not a_src.is_symlink():
                try:
                    a_raw = a_src.read_bytes()
                    a_name = f"{stem}.{a_src.stem}.jsonl.gz.enc"
                    a_enc = _encrypt_backup_bytes(
                        a_raw,
                        filename=a_name,
                        schema_version=schema_version,
                        created_at=created_at,
                        fmt="jsonl.gz.enc",
                        kek=kek,
                    )
                    a_path = backup_dir / a_name
                    _atomic_write_0600(a_path, a_enc)
                    _write_sha256_sidecar(a_path, a_enc)
                    companions.append(str(a_path))
                except Exception as exc:
                    logger.warning("cron_backup: companion %s backup failed: %s", audit_fname, exc)

        # Enforce DP-6 rolling expiry (never retain backups past max_age_days).
        eff_ret_days = retention_days
        if eff_ret_days is None:
            try:
                from infra.config import get_config

                cfg_val = getattr(getattr(get_config(), "retention", None), "backup_retention_days", None)
                if isinstance(cfg_val, int) and not isinstance(cfg_val, bool) and cfg_val > 0:
                    eff_ret_days = cfg_val
                else:
                    eff_ret_days = BACKUP_RETENTION_DAYS_DEFAULT
            except Exception:
                eff_ret_days = BACKUP_RETENTION_DAYS_DEFAULT
        retention_stats = enforce_backup_retention(
            backup_dir,
            max_age_days=eff_ret_days,
            min_keep=0,
        )

        # Update latest symlink pointing to encrypted backup
        latest_path = backup_dir / "memory-latest.db.gz.enc"
        try:
            if latest_path.exists() or latest_path.is_symlink():
                latest_path.unlink()
            latest_path.symlink_to(enc_path.name)
        except OSError as exc:
            logger.debug("cron_backup: cannot update latest symlink: %s", exc)

        return {
            "backup_path": str(enc_path),
            "checksum_path": str(sidecar_path),
            "backup_size": backup_size,
            "schema_version": schema_version,
            "created_at": created_at,
            "companions": companions,
            "removed": retention_stats["removed"],
            "total_backups": retention_stats["total_backups"],
        }
    except CryptoError as exc:
        return {"error": f"backup encryption failed: {exc}"}
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(lock_fd)
        except OSError:
            pass


def _get_python_path() -> str:
    """Get the venv Python path for cron job."""
    venv_python = Path(__file__).resolve().parent.parent / "venv" / "bin" / "python"
    if not venv_python.exists():
        venv_python = (
            Path(__file__).resolve().parent.parent / ".venv" / "bin" / "python"
        )
    if venv_python.exists():
        return str(venv_python)
    return sys.executable


def _get_cron_line() -> str:
    """Generate the cron line for daily backup."""
    python = _get_python_path()
    script = str(Path(__file__).resolve())
    log = str(GLOBAL_MEM_DIR / "backups" / "cron.log")
    return f"{CRON_SCHEDULE} {python} {script} >> {log} 2>&1 {CRON_MARKER}"


def install_cron() -> dict:
    """Install daily cron job for backups."""
    cron_line = _get_cron_line()
    # Get existing crontab
    try:
        result = subprocess.run(
            ["crontab", "-l"], capture_output=True, text=True, timeout=5
        )
        existing = result.stdout if result.returncode == 0 else ""
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return {"error": "Could not read crontab. Is crontab available?"}

    # Check if already installed
    if CRON_MARKER in existing:
        return {"status": "already_installed", "cron_line": cron_line}

    # Append new cron line
    new_crontab = existing.rstrip() + "\n" + cron_line + "\n"
    try:
        proc = subprocess.run(
            ["crontab", "-"],
            input=new_crontab,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode != 0:
            return {"error": f"Failed to install cron: {proc.stderr}"}
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return {"error": "Could not write crontab. Is crontab available?"}

    return {"status": "installed", "schedule": CRON_SCHEDULE, "cron_line": cron_line}


def uninstall_cron() -> dict:
    """Remove the agentic-memory backup cron job."""
    try:
        result = subprocess.run(
            ["crontab", "-l"], capture_output=True, text=True, timeout=5
        )
        if result.returncode != 0:
            return {"status": "no_crontab"}
        existing = result.stdout
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return {"error": "Could not read crontab."}

    if CRON_MARKER not in existing:
        return {"status": "not_found"}

    # Remove lines with our marker
    lines = [line for line in existing.splitlines() if CRON_MARKER not in line]
    new_crontab = "\n".join(lines) + "\n" if lines else ""
    try:
        proc = subprocess.run(
            ["crontab", "-"],
            input=new_crontab,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode != 0:
            return {"error": f"Failed to uninstall cron: {proc.stderr}"}
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return {"error": "Could not write crontab."}

    return {"status": "uninstalled"}


def cron_status() -> dict:
    """Check if cron job is installed."""
    try:
        result = subprocess.run(
            ["crontab", "-l"], capture_output=True, text=True, timeout=5
        )
        if result.returncode != 0:
            return {"installed": False, "reason": "no crontab"}
        if CRON_MARKER in result.stdout:
            for line in result.stdout.splitlines():
                if CRON_MARKER in line:
                    return {
                        "installed": True,
                        "schedule": line.split(CRON_MARKER)[0].strip(),
                    }
        return {"installed": False}
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return {"installed": False, "reason": "crontab not available"}


def main() -> int:
    # argparse handles --help and exits cleanly. The pipeline itself
    # takes no flags.
    if "--help" in sys.argv[1:] or "-h" in sys.argv[1:]:
        print("usage: %s [-h|--help]" % sys.argv[0], file=sys.stderr)
        print(
            "Cron job — runs the scheduled operation; no flags required.",
            file=sys.stderr,
        )
        sys.exit(0)

    args = sys.argv[1:]
    acquire_lock_or_exit("cron_backup")

    if "--install-cron" in args:
        result = install_cron()
        if "error" in result:
            logger.error("ERROR: %s", result['error'])
            sys.exit(1)
        logger.info("Cron: %s", result['status'])
        if "cron_line" in result:
            logger.info("  %s", result['cron_line'])
        return 0

    if "--uninstall-cron" in args:
        result = uninstall_cron()
        if "error" in result:
            logger.error("ERROR: %s", result['error'])
            sys.exit(1)
        logger.info("Cron: %s", result['status'])
        return 0

    if "--cron-status" in args:
        result = cron_status()
        logger.info("Cron installed: %s", result['installed'])
        if "schedule" in result:
            logger.info("  Schedule: %s", result['schedule'])
        if "reason" in result:
            logger.info("  Reason: %s", result['reason'])
        return 0

    if "--prune-existing" in args:
        env = os.environ.get("MEMORY_DB_PATH")
        db_path = Path(env) if env else resolve_active_memory_dir() / "memory.db"
        b_dir = db_path.parent / BACKUP_DIR_NAME if len(args) == 1 else Path(args[0])
        stats = enforce_backup_retention(b_dir)
        logger.info("Pruned %d expired backups (%s bytes freed), %d remaining",
                    stats["removed"], f"{stats['removed_bytes']:,}", stats["total_backups"])
        return 0

    backup_dir = None
    if args:
        backup_dir = Path(args[0])

    stats = do_backup(backup_dir)
    if "error" in stats:
        logger.error("ERROR: %s", stats['error'])
        sys.exit(1)

    logger.info("Backup complete: %s", stats['backup_path'])
    logger.info("  Size: %s bytes", f"{stats['backup_size']:,}")
    logger.info("  Removed: %d old backups", stats['removed'])
    logger.info("  Total backups: %d", stats['total_backups'])
    return 0


if __name__ == "__main__":
    main()
