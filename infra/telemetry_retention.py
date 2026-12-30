"""Rolling TTL retention and daily rollup for unbounded telemetry/log tables.

Manages the 11 high-churn kernel telemetry/log tables:
  * ``cron_runs`` (14d default)
  * ``memory_ctr_feedback`` (30d default)
  * ``memory_search_interaction`` (30d default)
  * ``search_phase_stats`` (14d default)
  * ``user_access_log`` (30d default)
  * ``task_queue`` — completed/failed rows only (1d default)
  * ``memory_events`` (14d default)
  * ``answer_rerank_cache`` — aged or orphaned rows (7d default)
  * ``memory_audit_log`` (90d default; compliance floor >= 90d)
  * ``memory_revision_log`` (90d default)
  * ``kg_extraction_stats`` (30d default)

Key properties:
  * Batched DELETEs by ``rowid`` (default 500 rows/commit) so SQLite write
    locks are released between batches.
  * Preserves daily aggregate statistics in ``telemetry_daily_rollup`` before
    deleting aged rows (disable with ``rollup=False``).
  * Supports ``dry_run=True`` (counts eligible rows without modifying the DB).
  * TTL precedence: explicit ``ttls`` arg > ``MEMORY_TTL_<TABLE>_DAYS`` env
    var > ``get_config().retention`` > ``DEFAULT_TTLS``.
  * Hard compliance floor on ``memory_audit_log`` (>= 90d and
    ``cfg.retention.audit_log_min_days``) unless ``allow_audit_floor_override=True``.
  * Optional ``PRAGMA incremental_vacuum(N)`` / ``VACUUM`` and ``PRAGMA optimize``.
"""

from __future__ import annotations

import fcntl
import gzip
import hashlib
import hmac
import json
import logging
import math
import os
import sqlite3
import tempfile
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

logger = logging.getLogger(__name__)

DEFAULT_BATCH_SIZE = 500
AUDIT_LOG_HARD_MIN_DAYS = 90
AUDIT_HOT_DAYS_DEFAULT = 90
AUDIT_RETENTION_DAYS_DEFAULT = 365
AUDIT_ARCHIVE_DAYS_DEFAULT = 365
DEAD_LETTER_DAYS_DEFAULT = 90

DEFAULT_TTLS: dict[str, int] = {
    "cron_runs": 14,
    "memory_ctr_feedback": 30,
    "memory_search_interaction": 30,
    "search_phase_stats": 14,
    "user_access_log": 30,
    "task_queue": 1,
    "memory_events": 14,
    "answer_rerank_cache": 7,
    "memory_audit_log": 90,
    "memory_revision_log": 90,
    "kg_extraction_stats": 30,
}

_CONFIG_RETENTION_ATTR: dict[str, str] = {
    "cron_runs": "cron_runs_days",
    "memory_ctr_feedback": "memory_ctr_feedback_days",
    "memory_search_interaction": "memory_search_interaction_days",
    "search_phase_stats": "search_phase_stats_days",
    "user_access_log": "user_access_log_days",
    "task_queue": "task_queue_days",
    "memory_events": "memory_events_days",
    "answer_rerank_cache": "answer_rerank_cache_days",
    "memory_audit_log": "memory_audit_log_days",
    "memory_revision_log": "memory_revision_log_days",
    "kg_extraction_stats": "kg_extraction_stats_days",
}

_ROLLUP_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS telemetry_daily_rollup (
    day            TEXT NOT NULL,
    source_table   TEXT NOT NULL,
    bucket         TEXT NOT NULL DEFAULT 'all',
    total_count    INTEGER NOT NULL DEFAULT 0,
    error_count    INTEGER NOT NULL DEFAULT 0,
    latency_sum_ms REAL NOT NULL DEFAULT 0.0,
    latency_count  INTEGER NOT NULL DEFAULT 0,
    max_latency_ms REAL,
    updated_at     TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (day, source_table, bucket)
)
"""

_ROLLUP_UPSERT_SQL = """
INSERT INTO telemetry_daily_rollup (
    day, source_table, bucket, total_count, error_count,
    latency_sum_ms, latency_count, max_latency_ms, updated_at
)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
ON CONFLICT(day, source_table, bucket) DO UPDATE SET
    total_count    = telemetry_daily_rollup.total_count + excluded.total_count,
    error_count    = telemetry_daily_rollup.error_count + excluded.error_count,
    latency_sum_ms = telemetry_daily_rollup.latency_sum_ms + excluded.latency_sum_ms,
    latency_count  = telemetry_daily_rollup.latency_count + excluded.latency_count,
    max_latency_ms = CASE
        WHEN telemetry_daily_rollup.max_latency_ms IS NULL THEN excluded.max_latency_ms
        WHEN excluded.max_latency_ms IS NULL THEN telemetry_daily_rollup.max_latency_ms
        ELSE MAX(telemetry_daily_rollup.max_latency_ms, excluded.max_latency_ms)
    END,
    updated_at     = datetime('now')
"""


@dataclass(frozen=True)
class _RetentionSpec:
    table: str
    is_epoch: bool
    where_sql: str
    rollup_sql: str
    orphan_where_sql: str | None = None
    orphan_requires_table: str | None = None


_RETENTION_SPECS: tuple[_RetentionSpec, ...] = (
    _RetentionSpec(
        table="cron_runs",
        is_epoch=False,
        where_sql="started_at < ?",
        rollup_sql=(
            "SELECT substr(started_at, 1, 10), 'cron_runs', "
            "COALESCE(job_name, 'unknown') || ':' || COALESCE(status, 'unknown'), "
            "COUNT(*), "
            "SUM(CASE WHEN status = 'failed' OR error IS NOT NULL THEN 1 ELSE 0 END), "
            "COALESCE(SUM(CASE WHEN duration_ms IS NOT NULL THEN duration_ms ELSE 0 END), 0.0), "
            "SUM(CASE WHEN duration_ms IS NOT NULL THEN 1 ELSE 0 END), "
            "MAX(duration_ms) "
            "FROM cron_runs WHERE rowid IN ({placeholders}) "
            "GROUP BY 1, 3"
        ),
    ),
    _RetentionSpec(
        table="memory_ctr_feedback",
        is_epoch=True,
        where_sql="returned_at < ?",
        rollup_sql=(
            "SELECT date(returned_at, 'unixepoch'), 'memory_ctr_feedback', "
            "COALESCE(source, 'default'), "
            "COUNT(*), "
            "SUM(CASE WHEN dismissed_at IS NOT NULL THEN 1 ELSE 0 END), "
            "0.0, "
            "SUM(CASE WHEN clicked_at IS NOT NULL THEN 1 ELSE 0 END), "
            "NULL "
            "FROM memory_ctr_feedback WHERE rowid IN ({placeholders}) "
            "GROUP BY 1, 3"
        ),
    ),
    _RetentionSpec(
        table="memory_search_interaction",
        is_epoch=True,
        where_sql="ts < ?",
        rollup_sql=(
            "SELECT date(ts, 'unixepoch'), 'memory_search_interaction', "
            "COALESCE(action, 'unknown'), "
            "COUNT(*), 0, 0.0, 0, NULL "
            "FROM memory_search_interaction WHERE rowid IN ({placeholders}) "
            "GROUP BY 1, 3"
        ),
    ),
    _RetentionSpec(
        table="search_phase_stats",
        is_epoch=True,
        where_sql="created_at < ?",
        rollup_sql=(
            "SELECT date(created_at, 'unixepoch'), 'search_phase_stats', "
            "COALESCE(phase_name, 'unknown'), "
            "COUNT(*), 0, "
            "COALESCE(SUM(latency_ms), 0.0), "
            "SUM(CASE WHEN latency_ms IS NOT NULL THEN 1 ELSE 0 END), "
            "MAX(latency_ms) "
            "FROM search_phase_stats WHERE rowid IN ({placeholders}) "
            "GROUP BY 1, 3"
        ),
    ),
    _RetentionSpec(
        table="user_access_log",
        is_epoch=True,
        where_sql="access_ts < ?",
        rollup_sql=(
            "SELECT date(access_ts, 'unixepoch'), 'user_access_log', "
            "COALESCE(source, 'unknown'), "
            "COUNT(*), 0, 0.0, 0, NULL "
            "FROM user_access_log WHERE rowid IN ({placeholders}) "
            "GROUP BY 1, 3"
        ),
    ),
    _RetentionSpec(
        table="task_queue",
        is_epoch=False,
        where_sql=(
            "status IN ('completed', 'failed') "
            "AND COALESCE(completed_at, started_at, created_at) < ?"
        ),
        rollup_sql=(
            "SELECT substr(COALESCE(completed_at, started_at, created_at), 1, 10), 'task_queue', "
            "COALESCE(task_type, 'unknown') || ':' || COALESCE(status, 'unknown'), "
            "COUNT(*), "
            "SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END), "
            "0.0, 0, NULL "
            "FROM task_queue WHERE rowid IN ({placeholders}) "
            "GROUP BY 1, 3"
        ),
    ),
    _RetentionSpec(
        table="memory_events",
        is_epoch=False,
        where_sql="created_at < ?",
        rollup_sql=(
            "SELECT substr(created_at, 1, 10), 'memory_events', "
            "COALESCE(event_type, 'unknown'), "
            "COUNT(*), 0, 0.0, 0, NULL "
            "FROM memory_events WHERE rowid IN ({placeholders}) "
            "GROUP BY 1, 3"
        ),
    ),
    _RetentionSpec(
        table="answer_rerank_cache",
        is_epoch=True,
        where_sql="created_at < ?",
        orphan_where_sql=(
            "created_at < ? OR NOT EXISTS ("
            "SELECT 1 FROM memories m WHERE m.id = answer_rerank_cache.memory_id)"
        ),
        orphan_requires_table="memories",
        rollup_sql=(
            "SELECT date(created_at, 'unixepoch'), 'answer_rerank_cache', "
            "'cache', "
            "COUNT(*), 0, 0.0, 0, NULL "
            "FROM answer_rerank_cache WHERE rowid IN ({placeholders}) "
            "GROUP BY 1, 3"
        ),
    ),
    _RetentionSpec(
        table="memory_audit_log",
        is_epoch=True,
        where_sql="ts < ?",
        rollup_sql=(
            "SELECT date(ts, 'unixepoch'), 'memory_audit_log', "
            "COALESCE(tool, 'unknown'), "
            "COUNT(*), "
            "SUM(CASE WHEN error IS NOT NULL THEN 1 ELSE 0 END), "
            "COALESCE(SUM(latency_ms), 0.0), "
            "SUM(CASE WHEN latency_ms IS NOT NULL THEN 1 ELSE 0 END), "
            "MAX(latency_ms) "
            "FROM memory_audit_log WHERE rowid IN ({placeholders}) "
            "GROUP BY 1, 3"
        ),
    ),
    _RetentionSpec(
        table="memory_revision_log",
        is_epoch=True,
        where_sql="created_at < ?",
        rollup_sql=(
            "SELECT date(created_at, 'unixepoch'), 'memory_revision_log', "
            "COALESCE(revision_type, 'unknown'), "
            "COUNT(*), 0, 0.0, 0, NULL "
            "FROM memory_revision_log WHERE rowid IN ({placeholders}) "
            "GROUP BY 1, 3"
        ),
    ),
    _RetentionSpec(
        table="kg_extraction_stats",
        is_epoch=True,
        where_sql="created_at < ?",
        rollup_sql=(
            "SELECT date(created_at, 'unixepoch'), 'kg_extraction_stats', "
            "CASE WHEN error IS NOT NULL AND error != '' THEN 'error' ELSE 'ok' END, "
            "COUNT(*), "
            "SUM(CASE WHEN error IS NOT NULL AND error != '' THEN 1 ELSE 0 END), "
            "COALESCE(SUM(CASE WHEN duration_ms IS NOT NULL THEN duration_ms ELSE 0 END), 0.0), "
            "SUM(CASE WHEN duration_ms IS NOT NULL THEN 1 ELSE 0 END), "
            "MAX(duration_ms) "
            "FROM kg_extraction_stats WHERE rowid IN ({placeholders}) "
            "GROUP BY 1, 3"
        ),
    ),
)


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    return row is not None


def _get_retention_config() -> Any | None:
    try:
        from infra.config import get_config

        return getattr(get_config(), "retention", None)
    except Exception:
        return None


def _validate_positive_days(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer, got {value!r}")
    return value


def _audit_log_floor_days(retention_cfg: Any | None = None) -> int:
    floor = AUDIT_LOG_HARD_MIN_DAYS
    cfg = retention_cfg if retention_cfg is not None else _get_retention_config()
    raw = getattr(cfg, "audit_log_min_days", None) if cfg is not None else None
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > floor:
        floor = raw
    return floor


def _canonical_jsonl_lock_path(path: Path) -> Path:
    return Path(f"{path}.lock")


def _validate_safe_path(path: str | Path, label: str, *, reject_symlink: bool = True) -> Path:
    raw = str(path)
    if "\x00" in raw:
        raise ValueError(f"{label} must not contain null bytes: {raw!r}")
    p = Path(raw)
    if reject_symlink and p.is_symlink():
        raise ValueError(f"{label} must not be a symlink: {p}")
    return p


def _infer_db_path_from_conn(conn: sqlite3.Connection) -> Path | None:
    try:
        for _seq, name, file_path in conn.execute("PRAGMA database_list").fetchall():
            if name == "main" and file_path and file_path != ":memory:":
                return Path(file_path).resolve()
    except sqlite3.Error:
        pass
    return None


def _safe_archive_member_path(archive_dir: Path, member: str) -> Path | None:
    if not isinstance(member, str) or not member or "\x00" in member:
        return None
    if "\\" in member or "/" in member:
        return None
    p = Path(member)
    if p.is_absolute() or member in (".", "..") or ".." in p.parts:
        return None
    try:
        base = archive_dir.resolve()
        cand_raw = archive_dir / member
        if cand_raw.is_symlink():
            return None
        cand = cand_raw.resolve()
        cand.relative_to(base)
        if cand.parent != base:
            return None
        return cand
    except (OSError, ValueError):
        return None


def _resolve_audit_archive_days(audit_archive_days: int | None = None) -> int:
    if audit_archive_days is not None:
        return _validate_positive_days("audit_archive_days", audit_archive_days)
    cfg = _get_retention_config()
    raw = getattr(cfg, "audit_archive_days", None) if cfg is not None else None
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return raw
    return AUDIT_ARCHIVE_DAYS_DEFAULT


def _resolve_policy_days(
    *,
    audit_hot_days: int | None = None,
    audit_retention_days: int | None = None,
    dead_letter_days: int | None = None,
    allow_audit_floor_override: bool = False,
    resolved_audit_ttl_days: int | None = None,
) -> tuple[int, int, int]:
    cfg = _get_retention_config()
    if audit_hot_days is None:
        raw_hot = getattr(cfg, "audit_hot_days", None) if cfg is not None else None
        hot = raw_hot if isinstance(raw_hot, int) and not isinstance(raw_hot, bool) and raw_hot > 0 else AUDIT_HOT_DAYS_DEFAULT
    else:
        hot = _validate_positive_days("audit_hot_days", audit_hot_days)

    if audit_retention_days is None:
        raw_ret = getattr(cfg, "audit_retention_days", None) if cfg is not None else None
        ret = raw_ret if isinstance(raw_ret, int) and not isinstance(raw_ret, bool) and raw_ret > 0 else AUDIT_RETENTION_DAYS_DEFAULT
    else:
        ret = _validate_positive_days("audit_retention_days", audit_retention_days)

    if ret < hot:
        raise ValueError(f"audit_retention_days ({ret}) must be >= audit_hot_days ({hot})")

    if not allow_audit_floor_override:
        audit_floor = _audit_log_floor_days(cfg)
        if hot < audit_floor:
            logger.warning(
                "telemetry_retention: clamping audit_hot_days from %dd to compliance floor %dd",
                hot,
                audit_floor,
            )
            hot = audit_floor
        min_ret = max(hot, audit_floor)
        if isinstance(resolved_audit_ttl_days, int) and not isinstance(resolved_audit_ttl_days, bool) and resolved_audit_ttl_days > min_ret:
            min_ret = resolved_audit_ttl_days
        if ret < min_ret:
            logger.warning(
                "telemetry_retention: clamping audit_retention_days from %dd to %dd",
                ret,
                min_ret,
            )
            ret = min_ret

    if dead_letter_days is None:
        raw_dl = getattr(cfg, "dead_letter_days", None) if cfg is not None else None
        dl = raw_dl if isinstance(raw_dl, int) and not isinstance(raw_dl, bool) and raw_dl > 0 else DEAD_LETTER_DAYS_DEFAULT
    else:
        dl = _validate_positive_days("dead_letter_days", dead_letter_days)

    return hot, ret, dl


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


def _archive_manifest_payload(manifest: dict[str, Any]) -> bytes:
    body = {k: v for k, v in manifest.items() if k not in ("signature", "public_pem")}
    return json.dumps(body, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")


def verify_audit_archive(
    archive_path: str | Path,
    *,
    manifest_path: str | Path | None = None,
    public_pem: bytes | None = None,
    signing_key_path: str | Path | None = None,
) -> bool:
    """Verify SHA-256 integrity, row count, key_id, archive_file binding, and Ed25519 signature.

    Never trusts an embedded ``manifest["public_pem"]``; when *public_pem* is omitted,
    loads the trusted local signing key via ``load_or_create_ed25519_signing_key(create=False)``
    and fails closed if unavailable.
    """
    from infra.crypto import (
        CryptoError,
        ed25519_key_id,
        load_or_create_ed25519_signing_key,
        verify_ed25519,
    )

    try:
        gz_path = _validate_safe_path(archive_path, "archive_path", reject_symlink=True)
        sig_path = (
            _validate_safe_path(manifest_path, "manifest_path", reject_symlink=True)
            if manifest_path is not None
            else gz_path.with_name(f"{gz_path.name}.sig.json")
        )
    except ValueError:
        return False
    if not gz_path.exists() or gz_path.is_symlink() or not sig_path.exists() or sig_path.is_symlink():
        return False
    try:
        manifest = json.loads(sig_path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            return False
        if manifest.get("archive_file") != gz_path.name:
            return False
        raw_gz = gz_path.read_bytes()
        digest = hashlib.sha256(raw_gz).hexdigest()
        expected_sha = manifest.get("sha256")
        if not isinstance(expected_sha, str) or not hmac.compare_digest(digest, expected_sha):
            return False
        raw_count = manifest.get("row_count")
        if isinstance(raw_count, bool) or not isinstance(raw_count, int) or raw_count < 0:
            return False
        decompressed = gzip.decompress(raw_gz)
        lines = [ln for ln in decompressed.decode("utf-8").splitlines() if ln.strip()]
        if len(lines) != raw_count:
            return False
        sig = manifest.get("signature")
        if not isinstance(sig, str) or not sig:
            return False
        if public_pem is not None:
            pub_raw = bytes(public_pem)
        else:
            eff_key_path: Path | str | None = signing_key_path
            if eff_key_path is None:
                cand_key = gz_path.parent.parent / ".gdpr_signing_key"
                if cand_key.exists() and not cand_key.is_symlink():
                    eff_key_path = cand_key
            try:
                _priv, pub_raw, _kid = load_or_create_ed25519_signing_key(
                    key_path=eff_key_path,
                    create=False,
                )
            except CryptoError:
                return False
        actual_key_id = ed25519_key_id(pub_raw)
        if not hmac.compare_digest(actual_key_id, str(manifest.get("key_id", ""))):
            return False
        return verify_ed25519(_archive_manifest_payload(manifest), sig, pub_raw)
    except Exception:
        return False


def _audit_row_fingerprint(row_dict: dict[str, Any]) -> str:
    if row_dict.get("id") is not None:
        return f"id:{row_dict['id']}"
    key = json.dumps(row_dict, sort_keys=True, separators=(",", ":"), default=str)
    return "sha:" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]


def _load_archived_index(archive_dir: Path) -> dict[str, str]:
    idx_path = archive_dir / ".archived_index.json"
    if not idx_path.exists() or idx_path.is_symlink():
        return {}
    try:
        data = json.loads(idx_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items()}
    except Exception:
        pass
    return {}


def _save_archived_index(archive_dir: Path, index: dict[str, str]) -> None:
    idx_path = archive_dir / ".archived_index.json"
    _atomic_write_0600(
        idx_path,
        json.dumps(index, sort_keys=True, separators=(",", ":")).encode("utf-8"),
    )


def _expire_cold_audit_archives(
    archive_dir: Path,
    *,
    audit_archive_days: int,
    now_ts: float,
    dry_run: bool = False,
    exclude_names: set[str] | None = None,
) -> list[str]:
    """Expire cold `.jsonl.gz` + `.sig.json` audit archives past *audit_archive_days*."""
    if not archive_dir.exists() or archive_dir.is_symlink():
        return []
    cutoff = now_ts - (audit_archive_days * 86400.0)
    expired: list[str] = []
    skip = exclude_names or set()
    lock_path = archive_dir / ".audit_archive.lock"
    lock_fd = None
    try:
        if not dry_run:
            lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
        expired_names: set[str] = set()
        for gz_path in sorted(archive_dir.glob("*.jsonl.gz")):
            if gz_path.name in skip or gz_path.is_symlink() or not gz_path.is_file():
                continue
            sig_path = gz_path.with_name(f"{gz_path.name}.sig.json")
            max_ts: float | None = None
            if sig_path.exists() and not sig_path.is_symlink():
                try:
                    manifest = json.loads(sig_path.read_text(encoding="utf-8"))
                    raw_max = manifest.get("max_ts") if isinstance(manifest, dict) else None
                    if (
                        isinstance(raw_max, (int, float))
                        and not isinstance(raw_max, bool)
                        and math.isfinite(float(raw_max))
                    ):
                        max_ts = float(raw_max)
                except Exception:
                    max_ts = None
            if max_ts is None:
                continue
            if max_ts < cutoff:
                expired.append(str(gz_path))
                expired_names.add(gz_path.name)
                if not dry_run:
                    gz_path.unlink(missing_ok=True)
                    if sig_path.exists() and not sig_path.is_symlink():
                        sig_path.unlink(missing_ok=True)
        if not dry_run and expired_names:
            idx = _load_archived_index(archive_dir)
            new_idx = {k: v for k, v in idx.items() if v not in expired_names}
            if len(new_idx) != len(idx):
                _save_archived_index(archive_dir, new_idx)
        return expired
    finally:
        if lock_fd is not None:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(lock_fd)
            except OSError:
                pass


def _archive_audit_rows(
    conn: sqlite3.Connection,
    *,
    hot_cutoff: float,
    archive_dir: Path,
    signing_key_path: Path | str | None = None,
) -> tuple[set[int], list[str], set[str]]:
    """Archive ``memory_audit_log`` rows older than *hot_cutoff* to signed ``.jsonl.gz``.

    Returns ``(verified_archived_rowids, created_archive_paths, live_archive_names)``.
    """
    from infra.crypto import CryptoError, load_or_create_ed25519_signing_key, sign_ed25519

    _validate_safe_path(archive_dir, "archive_dir", reject_symlink=True)
    archive_dir.mkdir(parents=True, exist_ok=True)
    lock_path = archive_dir / ".audit_archive.lock"
    lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        col_info = conn.execute("PRAGMA table_info(memory_audit_log)").fetchall()
        cols = [str(r[1]) for r in col_info]
        select_cols = ", ".join(f'"{c}"' for c in cols)
        rows = conn.execute(
            f"SELECT rowid, {select_cols} FROM memory_audit_log WHERE ts < ? ORDER BY ts ASC, rowid ASC",
            (hot_cutoff,),
        ).fetchall()
        if not rows:
            return set(), [], set()

        trusted_pub_pem: bytes | None = None
        try:
            _priv, trusted_pub_pem, _kid = load_or_create_ed25519_signing_key(
                key_path=signing_key_path,
                create=False,
            )
        except CryptoError:
            trusted_pub_pem = None

        index = _load_archived_index(archive_dir)
        verified_rowids: set[int] = set()
        new_entries: list[tuple[int, str, dict[str, Any]]] = []
        created_archives: list[str] = []
        live_archive_names: set[str] = set()

        for r in rows:
            rowid = int(r[0])
            row_dict = {cols[i]: r[i + 1] for i in range(len(cols))}
            fp = _audit_row_fingerprint(row_dict)
            existing_archive = index.get(fp)
            if existing_archive and trusted_pub_pem is not None:
                arch_path = _safe_archive_member_path(archive_dir, existing_archive)
                if arch_path is not None and verify_audit_archive(
                    arch_path,
                    public_pem=trusted_pub_pem,
                ):
                    verified_rowids.add(rowid)
                    live_archive_names.add(existing_archive)
                    continue
            new_entries.append((rowid, fp, row_dict))

        if not new_entries:
            return verified_rowids, created_archives, live_archive_names

        jsonl_lines = [
            json.dumps(item[2], sort_keys=True, separators=(",", ":"), default=str)
            for item in new_entries
        ]
        gz_bytes = gzip.compress(("\n".join(jsonl_lines) + "\n").encode("utf-8"))
        gz_sha = hashlib.sha256(gz_bytes).hexdigest()
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        archive_name = f"memory_audit_log-{stamp}-{gz_sha[:12]}.jsonl.gz"
        gz_path = archive_dir / archive_name
        sig_path = archive_dir / f"{archive_name}.sig.json"

        priv_pem, pub_pem, key_id = load_or_create_ed25519_signing_key(
            key_path=signing_key_path,
            create=True,
        )
        ts_values = [
            float(item[2]["ts"])
            for item in new_entries
            if isinstance(item[2].get("ts"), (int, float))
        ]
        manifest: dict[str, Any] = {
            "archive_file": archive_name,
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "key_id": key_id,
            "max_ts": max(ts_values) if ts_values else None,
            "min_ts": min(ts_values) if ts_values else None,
            "row_count": len(new_entries),
            "sha256": gz_sha,
            "signature_algorithm": "Ed25519",
        }
        manifest["signature"] = sign_ed25519(_archive_manifest_payload(manifest), priv_pem)
        manifest["public_pem"] = pub_pem.decode("ascii")

        _atomic_write_0600(gz_path, gz_bytes)
        _atomic_write_0600(
            sig_path,
            json.dumps(manifest, sort_keys=True, indent=2).encode("utf-8"),
        )
        if not verify_audit_archive(gz_path, manifest_path=sig_path, public_pem=pub_pem):
            raise RuntimeError(f"Cold audit archive failed post-write verification: {gz_path}")

        live_archive_names.add(archive_name)
        for rowid, fp, _ in new_entries:
            index[fp] = archive_name
            verified_rowids.add(rowid)
        _save_archived_index(archive_dir, index)
        created_archives.append(str(gz_path))
        return verified_rowids, created_archives, live_archive_names
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(lock_fd)
        except OSError:
            pass


def _delete_archived_audit_rows(
    conn: sqlite3.Connection,
    spec: _RetentionSpec,
    rowids_to_delete: list[int],
    batch_size: int,
    *,
    rollup: bool,
) -> tuple[int, int, int]:
    """Delete verified-archived audit rows in batches (caller manages allow_delete/tx)."""
    chunk_limit = min(max(batch_size, 1), 900)
    total_deleted = 0
    batches = 0
    total_rollup_buckets = 0
    for idx in range(0, len(rowids_to_delete), chunk_limit):
        chunk = rowids_to_delete[idx : idx + chunk_limit]
        placeholders = ",".join("?" for _ in chunk)
        batch_buckets = _rollup_batch_rows(conn, spec, chunk) if rollup else 0
        cur = conn.execute(
            f"DELETE FROM memory_audit_log WHERE rowid IN ({placeholders})",
            chunk,
        )
        deleted = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        total_deleted += deleted
        total_rollup_buckets += batch_buckets
        batches += 1
    return total_deleted, batches, total_rollup_buckets


def _advance_audit_chain_watermarks(
    conn: sqlite3.Connection,
    rowids_to_delete: list[int],
) -> None:
    """Advance ``audit_chain_watermarks`` inside the caller's active delete transaction."""
    if not rowids_to_delete or not _table_exists(conn, "audit_chain_watermarks"):
        return
    cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(memory_audit_log)").fetchall()}
    if not {"tenant_id", "seq_no", "entry_hash"}.issubset(cols):
        return

    max_by_tenant: dict[str, tuple[int, str]] = {}
    chunk_limit = 900
    for idx in range(0, len(rowids_to_delete), chunk_limit):
        chunk = rowids_to_delete[idx : idx + chunk_limit]
        placeholders = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"SELECT tenant_id, seq_no, entry_hash FROM memory_audit_log "
            f"WHERE rowid IN ({placeholders}) AND seq_no IS NOT NULL AND entry_hash IS NOT NULL",
            chunk,
        ).fetchall()
        for raw_tenant, raw_seq, raw_hash in rows:
            if isinstance(raw_seq, bool) or not isinstance(raw_seq, int) or not isinstance(raw_hash, str):
                continue
            tenant = str(raw_tenant).strip() if raw_tenant is not None else ""
            if not tenant:
                tenant = "default"
            prev = max_by_tenant.get(tenant)
            if prev is None or raw_seq > prev[0]:
                max_by_tenant[tenant] = (raw_seq, raw_hash)

    if not max_by_tenant:
        return
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for tenant, (seq_no, tail_hash) in max_by_tenant.items():
        conn.execute(
            "INSERT INTO audit_chain_watermarks "
            "(tenant_id, pruned_up_to_seq_no, pruned_tail_hash, updated_at) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(tenant_id) DO UPDATE SET "
            "pruned_up_to_seq_no = excluded.pruned_up_to_seq_no, "
            "pruned_tail_hash = excluded.pruned_tail_hash, "
            "updated_at = excluded.updated_at "
            "WHERE excluded.pruned_up_to_seq_no > audit_chain_watermarks.pruned_up_to_seq_no",
            (tenant, seq_no, tail_hash, now_iso),
        )


def _prune_audit_rows_with_control(
    conn: sqlite3.Connection,
    spec: _RetentionSpec,
    rowids_to_delete: list[int],
    batch_size: int,
    *,
    rollup: bool,
    owns_conn: bool,
) -> tuple[int, int, int]:
    """Delete verified-archived audit rows under an atomic ``BEGIN IMMEDIATE`` / ``SAVEPOINT``.

    Advances ``audit_chain_watermarks`` BEFORE deleting rows, and guarantees
    ``audit_retention_control.allow_delete`` is never left at ``1`` (even for
    caller-owned autocommit ``isolation_level=None`` connections or injected errors).
    """
    if not rowids_to_delete:
        return 0, 0, 0
    has_ctrl = _table_exists(conn, "audit_retention_control")
    use_savepoint = bool(conn.in_transaction)
    sp_name = f"audit_prune_{uuid.uuid4().hex[:12]}"
    if use_savepoint:
        conn.execute(f"SAVEPOINT {sp_name}")
    else:
        conn.execute("BEGIN IMMEDIATE")
    try:
        _advance_audit_chain_watermarks(conn, rowids_to_delete)
        if has_ctrl:
            conn.execute(
                "UPDATE audit_retention_control SET allow_delete = 1, updated_at = datetime('now') WHERE id = 1"
            )
        result = _delete_archived_audit_rows(
            conn,
            spec,
            rowids_to_delete,
            batch_size,
            rollup=rollup,
        )
        if has_ctrl:
            conn.execute(
                "UPDATE audit_retention_control SET allow_delete = 0, updated_at = datetime('now') WHERE id = 1"
            )
        if use_savepoint:
            conn.execute(f"RELEASE SAVEPOINT {sp_name}")
        else:
            conn.commit()
        return result
    except Exception:
        try:
            if has_ctrl:
                conn.execute(
                    "UPDATE audit_retention_control SET allow_delete = 0, updated_at = datetime('now') WHERE id = 1"
                )
            if use_savepoint:
                conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
            else:
                conn.rollback()
        except sqlite3.Error as rb_exc:
            logger.error(
                "telemetry_retention: rollback/reset failed in _prune_audit_rows_with_control: %s",
                rb_exc,
            )
        raise


def _parse_entry_epoch(record: dict[str, Any]) -> float | None:
    for key in ("ts", "timestamp", "dead_lettered_at", "failed_at", "created_at"):
        val = record.get(key)
        if val is None or isinstance(val, bool):
            continue
        if isinstance(val, (int, float)) and math.isfinite(float(val)):
            return float(val)
        if isinstance(val, str):
            text = val.strip()
            if not text:
                continue
            try:
                num = float(text)
                if math.isfinite(num):
                    return num
            except ValueError:
                pass
            try:
                dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.timestamp()
            except ValueError:
                continue
    return None


def prune_dead_letter_jsonl(
    jsonl_path: str | Path,
    *,
    dead_letter_days: int = DEAD_LETTER_DAYS_DEFAULT,
    now_ts: float | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Prune audit dead-letter JSONL entries older than *dead_letter_days* under flock."""
    eff_days = _validate_positive_days("dead_letter_days", dead_letter_days)
    ref_ts = time.time() if now_ts is None else float(now_ts)
    if isinstance(now_ts, bool) or not math.isfinite(ref_ts):
        raise ValueError(f"now_ts must be a finite number, got {now_ts!r}")
    cutoff = ref_ts - (eff_days * 86400.0)
    path = _validate_safe_path(jsonl_path, "dead_letter_jsonl_path", reject_symlink=False)
    if not path.exists() or path.is_symlink():
        return {"present": False, "path": str(path), "eligible": 0, "deleted": 0, "kept": 0}

    lock_path = _canonical_jsonl_lock_path(path)
    lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        kept_lines: list[str] = []
        eligible = 0
        raw_text = path.read_text(encoding="utf-8", errors="replace")
        for raw_line in raw_text.splitlines():
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                rec = json.loads(stripped)
            except json.JSONDecodeError:
                kept_lines.append(raw_line)
                continue
            if not isinstance(rec, dict):
                kept_lines.append(raw_line)
                continue
            ts_val = _parse_entry_epoch(rec)
            if ts_val is not None and ts_val < cutoff:
                eligible += 1
            else:
                kept_lines.append(raw_line)

        deleted = 0
        if not dry_run and eligible > 0:
            content = ("\n".join(kept_lines) + "\n") if kept_lines else ""
            _atomic_write_0600(path, content.encode("utf-8"))
            deleted = eligible
        return {
            "present": True,
            "path": str(path),
            "ttl_days": eff_days,
            "eligible": eligible,
            "deleted": deleted,
            "kept": len(kept_lines),
        }
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(lock_fd)
        except OSError:
            pass


def _resolve_ttls_with_meta(
    overrides: Mapping[str, int] | None = None,
    *,
    allow_audit_floor_override: bool = False,
) -> tuple[dict[str, int], dict[str, int] | None]:
    resolved = dict(DEFAULT_TTLS)

    # Layer 2: config.retention values (over default).
    retention_cfg = _get_retention_config()
    if retention_cfg is not None:
        for table, attr in _CONFIG_RETENTION_ATTR.items():
            cfg_val = getattr(retention_cfg, attr, None)
            if isinstance(cfg_val, int) and not isinstance(cfg_val, bool) and cfg_val > 0:
                resolved[table] = cfg_val

    # Layer 3: MEMORY_TTL_<TABLE>_DAYS env vars (over config).
    for table in DEFAULT_TTLS:
        env_key = f"MEMORY_TTL_{table.upper()}_DAYS"
        raw = os.environ.get(env_key)
        if raw is not None:
            try:
                val = int(raw)
                if val > 0:
                    resolved[table] = val
                else:
                    logger.warning("Ignoring non-positive %s=%r (must be > 0)", env_key, raw)
            except ValueError:
                logger.warning("Ignoring invalid %s=%r", env_key, raw)

    # Layer 4: explicit caller overrides (highest precedence).
    if overrides:
        for table, days in overrides.items():
            if table not in resolved:
                raise ValueError(f"unknown telemetry table for TTL override: {table!r}")
            if isinstance(days, bool) or not isinstance(days, int) or days <= 0:
                raise ValueError(f"TTL days for {table!r} must be a positive integer, got {days!r}")
            resolved[table] = days

    # Hard compliance floor on memory_audit_log unless explicitly overridden.
    audit_floor = _audit_log_floor_days(retention_cfg)
    audit_floor_clamped: dict[str, int] | None = None
    if not allow_audit_floor_override and resolved["memory_audit_log"] < audit_floor:
        requested = resolved["memory_audit_log"]
        logger.warning(
            "telemetry_retention: clamping memory_audit_log TTL from %dd to compliance "
            "floor %dd (pass allow_audit_floor_override=True to override)",
            requested,
            audit_floor,
        )
        audit_floor_clamped = {
            "requested_days": requested,
            "effective_days": audit_floor,
        }
        resolved["memory_audit_log"] = audit_floor

    return resolved, audit_floor_clamped


def _resolve_ttls(
    overrides: Mapping[str, int] | None = None,
    *,
    allow_audit_floor_override: bool = False,
) -> dict[str, int]:
    resolved, _ = _resolve_ttls_with_meta(
        overrides, allow_audit_floor_override=allow_audit_floor_override
    )
    return resolved


def _cutoff_param(spec: _RetentionSpec, ttl_days: int, now_ts: float) -> Any:
    cutoff_ts = now_ts - (ttl_days * 86400.0)
    if spec.is_epoch:
        return cutoff_ts
    return datetime.fromtimestamp(cutoff_ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _rollup_batch_rows(
    conn: sqlite3.Connection,
    spec: _RetentionSpec,
    rowids: list[int],
) -> int:
    placeholders = ",".join("?" for _ in rowids)
    sql = spec.rollup_sql.format(placeholders=placeholders)
    rows = conn.execute(sql, rowids).fetchall()
    upserted = 0
    for r in rows:
        day = r[0] or "unknown"
        conn.execute(
            _ROLLUP_UPSERT_SQL,
            (
                str(day),
                r[1],
                str(r[2]),
                int(r[3] or 0),
                int(r[4] or 0),
                float(r[5] or 0.0),
                int(r[6] or 0),
                float(r[7]) if r[7] is not None else None,
            ),
        )
        upserted += 1
    return upserted


def _batched_rollup_and_delete(
    conn: sqlite3.Connection,
    spec: _RetentionSpec,
    cutoff: Any,
    batch_size: int,
    *,
    where_sql: str | None = None,
    rollup: bool = True,
    commit_batches: bool = True,
) -> tuple[int, int, int]:
    """Atomically roll up and delete matching rows in ``batch_size`` chunks.

    Each batch selects candidate ``rowid``s, rolls up and deletes that exact
    set inside a ``SAVEPOINT``, and commits only when ``commit_batches`` is
    True (i.e., when the caller owns the connection).

    Returns ``(total_deleted, batches, total_rollup_buckets)``.
    """
    chunk_limit = min(batch_size, DEFAULT_BATCH_SIZE) if spec.table == "kg_extraction_stats" else min(batch_size, 900)
    eff_where = where_sql if where_sql is not None else spec.where_sql
    select_sql = f"SELECT rowid FROM {spec.table} WHERE {eff_where} LIMIT ?"
    total_deleted = 0
    batches = 0
    total_rollup_buckets = 0
    while True:
        rowids = [int(r[0]) for r in conn.execute(select_sql, (cutoff, chunk_limit)).fetchall()]
        if not rowids:
            break
        placeholders = ",".join("?" for _ in rowids)
        delete_sql = f"DELETE FROM {spec.table} WHERE rowid IN ({placeholders})"
        conn.execute("SAVEPOINT telemetry_batch_sp")
        try:
            batch_buckets = _rollup_batch_rows(conn, spec, rowids) if rollup else 0
            cur = conn.execute(delete_sql, rowids)
            deleted = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
            conn.execute("RELEASE SAVEPOINT telemetry_batch_sp")
        except sqlite3.Error:
            try:
                conn.execute("ROLLBACK TO SAVEPOINT telemetry_batch_sp")
                conn.execute("RELEASE SAVEPOINT telemetry_batch_sp")
            except sqlite3.Error:
                pass
            if commit_batches:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
            raise
        if commit_batches:
            conn.commit()
        total_deleted += deleted
        total_rollup_buckets += batch_buckets
        batches += 1
        if len(rowids) < chunk_limit or deleted == 0:
            break
    return total_deleted, batches, total_rollup_buckets


def run_telemetry_retention(
    db_path_or_conn: str | Path | sqlite3.Connection,
    *,
    dry_run: bool = False,
    batch_size: int = DEFAULT_BATCH_SIZE,
    ttls: Mapping[str, int] | None = None,
    allow_audit_floor_override: bool = False,
    rollup: bool = True,
    optimize: bool = True,
    incremental_vacuum_pages: int = 0,
    vacuum: bool = False,
    now_ts: float | None = None,
    archive_dir: str | Path | None = None,
    audit_hot_days: int | None = None,
    audit_retention_days: int | None = None,
    audit_archive_days: int | None = None,
    dead_letter_days: int | None = None,
    dead_letter_jsonl_path: str | Path | None = None,
    signing_key_path: str | Path | None = None,
) -> dict[str, Any]:
    """Run rolling TTL retention, 365d signed audit cold archival, and dead-letter pruning.

    Args:
        db_path_or_conn: Path to ``memory.db`` or an open ``sqlite3.Connection``.
        dry_run: If True, report eligible row counts without mutating the DB.
        batch_size: Max rows deleted per statement/commit (prevents long locks).
        ttls: Optional mapping overriding default per-table TTL days.
        allow_audit_floor_override: If True, permit ``memory_audit_log`` TTL
            below the compliance floor.
        rollup: If True, persist daily aggregates into ``telemetry_daily_rollup``
            before deleting expired rows.
        optimize: If True, run ``PRAGMA optimize`` after pruning (skipped on dry_run).
        incremental_vacuum_pages: If > 0 and ``auto_vacuum == 2`` (INCREMENTAL),
            run ``PRAGMA incremental_vacuum(N)``. Warns if ``auto_vacuum == 0``.
        vacuum: If True, run full ``VACUUM`` after pruning (skipped on dry_run).
        now_ts: Optional epoch timestamp override for deterministic tests.
        archive_dir: Optional directory for Ed25519-signed ``.jsonl.gz`` cold audit archives.
        audit_hot_days: Hot DB retention window before cold archive (default 90d).
        audit_retention_days: Total audit retention window before DB purge (default 365d).
        dead_letter_days: Retention window for dead-letter tables/JSONL (default 90d).
        dead_letter_jsonl_path: Optional explicit path to audit dead-letter JSONL.
        signing_key_path: Optional explicit path to Ed25519 signing key file.
    """
    if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size < 1:
        raise ValueError(f"batch_size must be a positive integer, got {batch_size!r}")
    if (
        isinstance(incremental_vacuum_pages, bool)
        or not isinstance(incremental_vacuum_pages, int)
        or incremental_vacuum_pages < 0
    ):
        raise ValueError(
            "incremental_vacuum_pages must be a non-negative integer, "
            f"got {incremental_vacuum_pages!r}"
        )
    if now_ts is None:
        ref_ts = time.time()
    elif isinstance(now_ts, bool) or not isinstance(now_ts, (int, float)):
        raise ValueError(f"now_ts must be a finite number, got {now_ts!r}")
    else:
        try:
            ref_ts = float(now_ts)
        except OverflowError as exc:
            raise ValueError(f"now_ts must be a finite number, got {now_ts!r}") from exc
        if not math.isfinite(ref_ts):
            raise ValueError(f"now_ts must be a finite number, got {now_ts!r}")

    resolved_ttls, audit_floor_clamped = _resolve_ttls_with_meta(
        ttls, allow_audit_floor_override=allow_audit_floor_override
    )
    eff_audit_hot_days, eff_audit_retention_days, eff_dead_letter_days = _resolve_policy_days(
        audit_hot_days=audit_hot_days,
        audit_retention_days=audit_retention_days,
        dead_letter_days=dead_letter_days,
        allow_audit_floor_override=allow_audit_floor_override,
        resolved_audit_ttl_days=resolved_ttls.get("memory_audit_log"),
    )
    eff_audit_archive_days = _resolve_audit_archive_days(audit_archive_days)

    if archive_dir is not None:
        _validate_safe_path(archive_dir, "archive_dir", reject_symlink=True)
    if dead_letter_jsonl_path is not None:
        _validate_safe_path(dead_letter_jsonl_path, "dead_letter_jsonl_path", reject_symlink=True)

    prev_query_only: int | None = None
    resolved_db_path: Path | None = None
    if not isinstance(db_path_or_conn, sqlite3.Connection):
        owns_conn = True
        db_path = Path(db_path_or_conn)
        resolved_db_path = db_path
        if not db_path.exists():
            return {"error": f"database not found: {db_path}", "tables": {}, "total_deleted": 0}
        if dry_run:
            conn = sqlite3.connect(
                f"{db_path.resolve().as_uri()}?mode=ro",
                uri=True,
                timeout=30.0,
            )
            conn.execute("PRAGMA query_only=ON")
        else:
            conn = sqlite3.connect(str(db_path), timeout=30.0)
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
    else:
        owns_conn = False
        conn = db_path_or_conn
        resolved_db_path = _infer_db_path_from_conn(conn)
        if dry_run:
            qo_row = conn.execute("PRAGMA query_only").fetchone()
            prev_query_only = int(qo_row[0]) if qo_row and qo_row[0] is not None else 0
            conn.execute("PRAGMA query_only=ON")

    eff_archive_dir: Path | None = None
    if archive_dir is not None:
        eff_archive_dir = Path(archive_dir)
    elif resolved_db_path is not None:
        eff_archive_dir = resolved_db_path.parent / "audit-archive"
    if eff_archive_dir is not None:
        _validate_safe_path(eff_archive_dir, "archive_dir", reject_symlink=True)

    protected_archive_names: set[str] = set()
    report: dict[str, Any] = {
        "dry_run": dry_run,
        "batch_size": batch_size,
        "tables": {},
        "total_eligible": 0,
        "total_deleted": 0,
        "rollup_rows_upserted": 0,
        "audit_archives_created": [],
        "audit_archives_expired": [],
        "dead_letter_jsonl": None,
        "optimized": False,
        "incremental_vacuum": False,
        "auto_vacuum_mode": None,
        "auto_vacuum_warning": None,
        "audit_floor_clamped": audit_floor_clamped,
        "vacuumed": False,
    }

    try:
        if not dry_run and rollup:
            conn.execute(_ROLLUP_TABLE_SQL)
            if owns_conn:
                conn.commit()

        for spec in _RETENTION_SPECS:
            if not _table_exists(conn, spec.table):
                report["tables"][spec.table] = {"skipped": "table_missing", "ttl_days": resolved_ttls[spec.table]}
                continue

            if spec.table == "memory_audit_log" and not allow_audit_floor_override:
                hot_cutoff = ref_ts - (eff_audit_hot_days * 86400.0)
                purge_cutoff = ref_ts - (eff_audit_retention_days * 86400.0)
                archive_eligible = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM memory_audit_log WHERE ts < ?",
                        (hot_cutoff,),
                    ).fetchone()[0]
                )
                purge_eligible = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM memory_audit_log WHERE ts < ?",
                        (purge_cutoff,),
                    ).fetchone()[0]
                )
                report["total_eligible"] += purge_eligible
                entry = {
                    "ttl_days": eff_audit_retention_days,
                    "hot_days": eff_audit_hot_days,
                    "archive_eligible": archive_eligible,
                    "archived": 0,
                    "eligible": purge_eligible,
                    "deleted": 0,
                    "batches": 0,
                    "rollup_buckets": 0,
                    "archive_files": [],
                }
                if dry_run:
                    report["tables"][spec.table] = entry
                    continue
                if archive_eligible > 0 and eff_archive_dir is not None:
                    eff_signing_key_path = (
                        signing_key_path
                        if signing_key_path is not None
                        else (resolved_db_path.parent / ".gdpr_signing_key" if resolved_db_path is not None else None)
                    )
                    verified_rowids, created_archives, live_archive_names = _archive_audit_rows(
                        conn,
                        hot_cutoff=hot_cutoff,
                        archive_dir=eff_archive_dir,
                        signing_key_path=eff_signing_key_path,
                    )
                    entry["archived"] = len(verified_rowids)
                    entry["archive_files"] = created_archives
                    report["audit_archives_created"].extend(created_archives)
                    protected_archive_names.update(Path(p).name for p in created_archives)
                    protected_archive_names.update(live_archive_names)
                else:
                    verified_rowids = set()

                if purge_eligible > 0 and verified_rowids:
                    purge_candidates = [
                        int(r[0])
                        for r in conn.execute(
                            "SELECT rowid FROM memory_audit_log WHERE ts < ? ORDER BY rowid ASC",
                            (purge_cutoff,),
                        ).fetchall()
                    ]
                    rowids_to_delete = [rid for rid in purge_candidates if rid in verified_rowids]
                    if rowids_to_delete:
                        deleted, batches, rollup_buckets = _prune_audit_rows_with_control(
                            conn,
                            spec,
                            rowids_to_delete,
                            batch_size,
                            rollup=rollup,
                            owns_conn=owns_conn,
                        )
                        entry["deleted"] = deleted
                        entry["batches"] = batches
                        entry["rollup_buckets"] = rollup_buckets
                        report["rollup_rows_upserted"] += rollup_buckets
                        report["total_deleted"] += deleted
                report["tables"][spec.table] = entry
                continue

            ttl_days = resolved_ttls[spec.table]
            cutoff = _cutoff_param(spec, ttl_days, ref_ts)
            eff_where = spec.where_sql
            if (
                spec.orphan_where_sql
                and spec.orphan_requires_table
                and _table_exists(conn, spec.orphan_requires_table)
            ):
                eff_where = spec.orphan_where_sql

            eligible = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM {spec.table} WHERE {eff_where}",
                    (cutoff,),
                ).fetchone()[0]
            )
            report["total_eligible"] += eligible

            entry = {
                "ttl_days": ttl_days,
                "eligible": eligible,
                "deleted": 0,
                "batches": 0,
                "rollup_buckets": 0,
            }
            if dry_run or eligible == 0:
                report["tables"][spec.table] = entry
                continue

            try:
                if spec.table == "memory_audit_log":
                    rowids_to_delete = [
                        int(r[0])
                        for r in conn.execute(
                            f"SELECT rowid FROM memory_audit_log WHERE {eff_where} ORDER BY rowid ASC",
                            (cutoff,),
                        ).fetchall()
                    ]
                    deleted, batches, rollup_buckets = _prune_audit_rows_with_control(
                        conn,
                        spec,
                        rowids_to_delete,
                        batch_size,
                        rollup=rollup,
                        owns_conn=owns_conn,
                    )
                else:
                    deleted, batches, rollup_buckets = _batched_rollup_and_delete(
                        conn,
                        spec,
                        cutoff,
                        batch_size,
                        where_sql=eff_where,
                        rollup=rollup,
                        commit_batches=owns_conn,
                    )
                entry["deleted"] = deleted
                entry["batches"] = batches
                entry["rollup_buckets"] = rollup_buckets
                report["rollup_rows_upserted"] += rollup_buckets
                report["total_deleted"] += deleted
            except sqlite3.Error as exc:
                logger.warning("telemetry_retention failed for %s: %s", spec.table, exc)
                entry["error"] = str(exc)

            report["tables"][spec.table] = entry

        # Prune dead_letter_messages table if present (90d default).
        if _table_exists(conn, "dead_letter_messages"):
            dl_cutoff = ref_ts - (eff_dead_letter_days * 86400.0)
            dl_eligible = int(
                conn.execute(
                    "SELECT COUNT(*) FROM dead_letter_messages WHERE dead_lettered_at < ?",
                    (dl_cutoff,),
                ).fetchone()[0]
            )
            dl_deleted = 0
            if not dry_run and dl_eligible > 0:
                cur = conn.execute(
                    "DELETE FROM dead_letter_messages WHERE dead_lettered_at < ?",
                    (dl_cutoff,),
                )
                dl_deleted = max(0, int(cur.rowcount or 0))
                if owns_conn:
                    conn.commit()
            report["total_eligible"] += dl_eligible
            report["total_deleted"] += dl_deleted
            report["tables"]["dead_letter_messages"] = {
                "ttl_days": eff_dead_letter_days,
                "eligible": dl_eligible,
                "deleted": dl_deleted,
            }

        # Prune audit dead-letter JSONL (only when explicitly supplied or colocated with DB).
        eff_dl_jsonl: Path | None = None
        if dead_letter_jsonl_path is not None:
            eff_dl_jsonl = Path(dead_letter_jsonl_path)
        elif resolved_db_path is not None:
            colocated = resolved_db_path.parent / "audit_sink_dead_letter.jsonl"
            if colocated.exists():
                eff_dl_jsonl = colocated
        if eff_dl_jsonl is not None:
            report["dead_letter_jsonl"] = prune_dead_letter_jsonl(
                eff_dl_jsonl,
                dead_letter_days=eff_dead_letter_days,
                now_ts=ref_ts,
                dry_run=dry_run,
            )

        # Expire cold audit archives past audit_archive_days (never expire archives
        # created or used to verify active DB rows in this same run).
        if eff_archive_dir is not None and not allow_audit_floor_override:
            report["audit_archives_expired"] = _expire_cold_audit_archives(
                eff_archive_dir,
                audit_archive_days=eff_audit_archive_days,
                now_ts=ref_ts,
                dry_run=dry_run,
                exclude_names=protected_archive_names,
            )

        if not dry_run:
            # Only commit when this function owns the connection; caller-owned
            # connections retain control of their transaction boundary.
            if owns_conn and conn.in_transaction:
                conn.commit()
            try:
                av = conn.execute("PRAGMA auto_vacuum").fetchone()
                av_mode = int(av[0]) if av and av[0] is not None else None
                report["auto_vacuum_mode"] = av_mode
            except sqlite3.Error as exc:
                av_mode = None
                logger.warning("telemetry_retention PRAGMA auto_vacuum check failed: %s", exc)

            if incremental_vacuum_pages > 0:
                try:
                    if av_mode == 2:
                        conn.execute(f"PRAGMA incremental_vacuum({int(incremental_vacuum_pages)})")
                        report["incremental_vacuum"] = True
                    elif av_mode == 0:
                        msg = (
                            "PRAGMA auto_vacuum=0 (NONE) — incremental vacuum reclaims 0 pages "
                            "until a one-time maintenance `PRAGMA auto_vacuum = INCREMENTAL; VACUUM;` "
                            "is run."
                        )
                        logger.warning("telemetry_retention: %s", msg)
                        report["auto_vacuum_warning"] = msg
                except sqlite3.Error as exc:
                    logger.warning("telemetry_retention incremental_vacuum failed: %s", exc)

            if vacuum:
                try:
                    if owns_conn and conn.in_transaction:
                        conn.commit()
                    conn.execute("VACUUM")
                    report["vacuumed"] = True
                except sqlite3.Error as exc:
                    logger.warning("telemetry_retention VACUUM failed: %s", exc)

            if optimize:
                try:
                    conn.execute("PRAGMA optimize")
                    report["optimized"] = True
                except sqlite3.Error as exc:
                    logger.warning("telemetry_retention PRAGMA optimize failed: %s", exc)

        return report
    finally:
        if owns_conn:
            conn.close()
        elif prev_query_only is not None:
            try:
                conn.execute(f"PRAGMA query_only={prev_query_only}")
            except sqlite3.Error:
                pass


__all__ = [
    "AUDIT_HOT_DAYS_DEFAULT",
    "AUDIT_LOG_HARD_MIN_DAYS",
    "AUDIT_RETENTION_DAYS_DEFAULT",
    "DEAD_LETTER_DAYS_DEFAULT",
    "DEFAULT_BATCH_SIZE",
    "DEFAULT_TTLS",
    "prune_dead_letter_jsonl",
    "run_telemetry_retention",
    "verify_audit_archive",
]
