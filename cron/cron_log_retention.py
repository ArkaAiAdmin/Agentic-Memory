#!/usr/bin/env python3
"""Cron: log retention — keep log files and telemetry tables under control.

Archives and truncates any log > 1MB (keeping at most 2 archive generations)
and runs rolling TTL retention + daily rollups across the 11 unbounded SQLite
telemetry/log tables via ``infra.telemetry_retention``, ephemeral table pruning,
and sibling ``journal.db`` applied-row purging.

Usage:
    venv/bin/python cron/cron_log_retention.py [--dry-run] [--batch-size N]
                                               [--ttl TABLE=DAYS ...]
                                               [--allow-audit-floor-override]
                                               [--db-path PATH] [--vacuum]
"""

from __future__ import annotations

import argparse
import fcntl
import fnmatch
import gzip
import hashlib
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from _flock import acquire_lock_or_exit
except ImportError:
    from cron._flock import acquire_lock_or_exit

_parent = Path(__file__).resolve().parent.parent
if str(_parent) not in sys.path:
    sys.path.insert(0, str(_parent))
from infra.config import get_config
from infra.infrastructure import resolve_active_memory_dir
from infra.telemetry_retention import DEFAULT_BATCH_SIZE, DEFAULT_TTLS, run_telemetry_retention

logger = logging.getLogger(__name__)

MEMORY_DIR = resolve_active_memory_dir()
ARCHIVE_DIR = MEMORY_DIR / "log-archive"
MAX_LOG_BYTES = 1_000_000
MAX_GENERATIONS = 2
COMPLIANCE_JSONL_PATTERNS: tuple[str, ...] = (
    "audit*.jsonl",
    "*dead_letter*.jsonl",
    "config_drift*.jsonl",
)


def _is_compliance_jsonl(path: Path) -> bool:
    name = path.name.lower()
    return any(fnmatch.fnmatch(name, pat) for pat in COMPLIANCE_JSONL_PATTERNS)


def _is_dead_letter_jsonl(path: Path) -> bool:
    return fnmatch.fnmatch(path.name.lower(), "*dead_letter*.jsonl")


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


def _parse_jsonl_ts(record: dict[str, Any]) -> float | None:
    for key in ("ts", "timestamp", "dead_lettered_at", "failed_at", "created_at"):
        val = record.get(key)
        if val is None or isinstance(val, bool):
            continue
        if isinstance(val, (int, float)) and math.isfinite(float(val)):
            return float(val)
        if isinstance(val, str):
            s = val.strip()
            if not s:
                continue
            try:
                f = float(s)
                if math.isfinite(f):
                    return f
            except ValueError:
                pass
            try:
                dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.timestamp()
            except ValueError:
                continue
    return None


_CHAIN_FIELDS = frozenset(
    ("prev_hash", "entry_hash", "file_prev_hash", "file_entry_hash", "seq_no", "file_seq_no")
)
_CHAINED_JSONL_NAMES = frozenset(("audit_sink.jsonl", "config_drift_audit.jsonl"))
_ROTATED_SEGMENT_RE = re.compile(r"\.(?:[1-9]|10)(?:\.gz)?$")


def _canonical_jsonl_lock_path(path: Path) -> Path:
    return Path(f"{path}.lock")


def _write_signed_compliance_archive(
    comp_archive_dir: Path,
    stem: str,
    raw_jsonl_bytes: bytes,
    *,
    ts_values: list[float],
    row_count: int,
    signing_key_path: Path | str | None = None,
    fallback_key_dir: Path | None = None,
) -> tuple[Path, Path]:
    """Write a 0600 gzip archive + Ed25519 `.sig.json` manifest with unique suffix."""
    from infra.crypto import load_or_create_ed25519_signing_key, sign_ed25519

    gz_bytes = gzip.compress(raw_jsonl_bytes)
    gz_sha = hashlib.sha256(gz_bytes).hexdigest()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    nonce = uuid.uuid4().hex[:6]
    archive_name = f"{stem}-{stamp}-{gz_sha[:12]}-{nonce}.jsonl.gz"
    gz_path = comp_archive_dir / archive_name
    sig_path = comp_archive_dir / f"{archive_name}.sig.json"

    eff_key_path = signing_key_path
    if eff_key_path is None and fallback_key_dir is not None:
        eff_key_path = fallback_key_dir / ".gdpr_signing_key"
    priv_pem, pub_pem, key_id = load_or_create_ed25519_signing_key(
        key_path=eff_key_path,
        create=True,
    )
    manifest: dict[str, Any] = {
        "archive_file": archive_name,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "key_id": key_id,
        "max_ts": max(ts_values) if ts_values else None,
        "min_ts": min(ts_values) if ts_values else None,
        "row_count": int(row_count),
        "sha256": gz_sha,
        "signature_algorithm": "Ed25519",
    }
    payload = json.dumps(
        {k: v for k, v in manifest.items() if k not in ("signature", "public_pem")},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    manifest["signature"] = sign_ed25519(payload, priv_pem)
    manifest["public_pem"] = pub_pem.decode("ascii")

    _atomic_write_0600(gz_path, gz_bytes)
    _atomic_write_0600(sig_path, json.dumps(manifest, sort_keys=True, indent=2).encode("utf-8"))
    return gz_path, sig_path


def _inspect_jsonl_segment(raw_text: str) -> tuple[bool, list[float], int, int]:
    """Return ``(is_chained, dated_ts_values, undated_count, total_nonempty_lines)``."""
    is_chained = False
    ts_values: list[float] = []
    undated = 0
    total = 0
    for raw_line in raw_text.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        total += 1
        try:
            rec = json.loads(stripped)
        except json.JSONDecodeError:
            undated += 1
            continue
        if not isinstance(rec, dict):
            undated += 1
            continue
        if not is_chained and any(k in rec for k in _CHAIN_FIELDS):
            is_chained = True
        ts_val = _parse_jsonl_ts(rec)
        if ts_val is None:
            undated += 1
        else:
            ts_values.append(ts_val)
    return is_chained, ts_values, undated, total


def _prune_expired_compliance_archives(
    comp_archive_dir: Path,
    *,
    audit_purge_cutoff: float,
    dry_run: bool,
) -> list[str]:
    pruned: list[str] = []
    if not comp_archive_dir.exists() or comp_archive_dir.is_symlink():
        return pruned
    for gz_path in sorted(comp_archive_dir.glob("*.jsonl.gz")):
        if gz_path.is_symlink() or not gz_path.is_file():
            continue
        sig_path = gz_path.with_name(f"{gz_path.name}.sig.json")
        ref_max_ts: float | None = None
        if sig_path.exists() and not sig_path.is_symlink():
            try:
                manifest = json.loads(sig_path.read_text(encoding="utf-8"))
                raw_max = manifest.get("max_ts") if isinstance(manifest, dict) else None
                if (
                    isinstance(raw_max, (int, float))
                    and not isinstance(raw_max, bool)
                    and math.isfinite(float(raw_max))
                ):
                    ref_max_ts = float(raw_max)
            except Exception:
                ref_max_ts = None
        if ref_max_ts is None:
            try:
                ref_max_ts = float(gz_path.stat().st_mtime)
            except OSError:
                continue
        if ref_max_ts < audit_purge_cutoff:
            pruned.append(str(gz_path))
            if not dry_run:
                gz_path.unlink(missing_ok=True)
                if sig_path.exists() and not sig_path.is_symlink():
                    sig_path.unlink(missing_ok=True)
    return pruned


def archive_compliance_jsonl_logs(
    target_dir: Path,
    *,
    hot_days: int = 90,
    audit_retention_days: int = 365,
    dead_letter_days: int = 90,
    now_ts: float | None = None,
    dry_run: bool = False,
    signing_key_path: Path | str | None = None,
    include_dead_letter: bool = True,
) -> dict[str, Any]:
    """Age-based, flock-protected archival for compliance/audit/drift/dead-letter JSONL files.

    Never performs destructive 1MB×2 copy+truncate rotation and never slices aged
    lines off the head of active hash-chained ``audit_sink.jsonl`` or
    ``config_drift_audit.jsonl`` files (preserving genesis-anchored chains).
    - ``*dead_letter*.jsonl``: prune entries older than *dead_letter_days* (90d).
    - hash-chained compliance JSONLs: keep active chains intact while any entry is
      hot or undated; only seal and archive intact all-cold active/rotated segments
      as signed ``.jsonl.gz`` + ``.sig.json`` (0600, atomic).
    - cold archives in ``log-archive/compliance/`` strictly older than
      *audit_retention_days* are pruned.
    """
    _validate_positive_int("hot_days", hot_days)
    _validate_positive_int("audit_retention_days", audit_retention_days)
    _validate_positive_int("dead_letter_days", dead_letter_days)
    if audit_retention_days < hot_days:
        raise ValueError(
            f"audit_retention_days ({audit_retention_days}) must be >= hot_days ({hot_days})"
        )
    ref_ts = time.time() if now_ts is None else float(now_ts)
    if isinstance(now_ts, bool) or not math.isfinite(ref_ts):
        raise ValueError(f"now_ts must be finite, got {now_ts!r}")

    hot_cutoff = ref_ts - (hot_days * 86400.0)
    audit_purge_cutoff = ref_ts - (audit_retention_days * 86400.0)
    dl_cutoff = ref_ts - (dead_letter_days * 86400.0)

    report: dict[str, Any] = {
        "archived_lines": 0,
        "pruned_lines": 0,
        "archives": [],
        "pruned_archives": [],
        "files": [],
    }
    if not target_dir.exists() or target_dir.is_symlink():
        return report

    comp_archive_dir = target_dir / "log-archive" / "compliance"
    for path in sorted(target_dir.glob("*.jsonl")):
        if not _is_compliance_jsonl(path) or path.is_symlink() or not path.is_file():
            continue
        is_dl = _is_dead_letter_jsonl(path)
        if is_dl and not include_dead_letter:
            continue
        lock_path = _canonical_jsonl_lock_path(path)
        lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            raw_text = path.read_text(encoding="utf-8", errors="replace")

            if is_dl:
                keep_lines: list[str] = []
                pruned_count = 0
                for raw_line in raw_text.splitlines():
                    stripped = raw_line.strip()
                    if not stripped:
                        continue
                    try:
                        rec = json.loads(stripped)
                    except json.JSONDecodeError:
                        keep_lines.append(raw_line)
                        continue
                    if not isinstance(rec, dict):
                        keep_lines.append(raw_line)
                        continue
                    ts_val = _parse_jsonl_ts(rec)
                    if ts_val is None or ts_val >= dl_cutoff:
                        keep_lines.append(raw_line)
                    else:
                        pruned_count += 1
                if not dry_run and pruned_count > 0:
                    new_content = ("\n".join(keep_lines) + "\n") if keep_lines else ""
                    _atomic_write_0600(path, new_content.encode("utf-8"))
                report["pruned_lines"] += pruned_count
                report["files"].append(path.name)
                continue

            is_chained_file, ts_values, undated_count, total_lines = _inspect_jsonl_segment(raw_text)
            is_chained = is_chained_file or (path.name.lower() in _CHAINED_JSONL_NAMES)

            if is_chained:
                # NEVER slice lines off the head of a hash-chained active file.
                # Only seal & archive the ENTIRE intact segment when every line is dated
                # and strictly older than hot_cutoff.
                if total_lines > 0 and undated_count == 0 and ts_values and max(ts_values) < hot_cutoff:
                    if max(ts_values) < audit_purge_cutoff:
                        if not dry_run:
                            _atomic_write_0600(path, b"")
                        report["pruned_lines"] += total_lines
                    else:
                        if not dry_run:
                            gz_path, _sig_path = _write_signed_compliance_archive(
                                comp_archive_dir,
                                path.stem,
                                raw_text.encode("utf-8"),
                                ts_values=ts_values,
                                row_count=total_lines,
                                signing_key_path=signing_key_path,
                                fallback_key_dir=target_dir,
                            )
                            _atomic_write_0600(path, b"")
                            report["archives"].append(str(gz_path))
                        report["archived_lines"] += total_lines

                # Also archive/prune rotated sealed segments (<path>.1 .. .10 / .gz) intact.
                for seg in sorted(target_dir.glob(f"{path.name}.*")):
                    if seg.is_symlink() or not seg.is_file() or not _ROTATED_SEGMENT_RE.search(seg.name):
                        continue
                    try:
                        seg_bytes = gzip.decompress(seg.read_bytes()) if seg.name.endswith(".gz") else seg.read_bytes()
                        seg_text = seg_bytes.decode("utf-8", errors="replace")
                    except Exception:
                        continue
                    _seg_chain, seg_ts, seg_undated, seg_total = _inspect_jsonl_segment(seg_text)
                    if seg_total == 0 or seg_undated > 0 or not seg_ts:
                        continue
                    if max(seg_ts) < audit_purge_cutoff:
                        if not dry_run:
                            seg.unlink(missing_ok=True)
                        report["pruned_lines"] += seg_total
                    elif max(seg_ts) < hot_cutoff:
                        if not dry_run:
                            gz_path, _sig_path = _write_signed_compliance_archive(
                                comp_archive_dir,
                                seg.name.removesuffix(".gz"),
                                seg_text.encode("utf-8"),
                                ts_values=seg_ts,
                                row_count=seg_total,
                                signing_key_path=signing_key_path,
                                fallback_key_dir=target_dir,
                            )
                            seg.unlink(missing_ok=True)
                            report["archives"].append(str(gz_path))
                        report["archived_lines"] += seg_total
                report["files"].append(path.name)
                continue

            # Non-chained compliance JSONL: archive cold lines with signed unique archive.
            keep_lines = []
            cold_lines: list[str] = []
            cold_ts: list[float] = []
            pruned_count = 0
            for raw_line in raw_text.splitlines():
                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    rec = json.loads(stripped)
                except json.JSONDecodeError:
                    keep_lines.append(raw_line)
                    continue
                if not isinstance(rec, dict):
                    keep_lines.append(raw_line)
                    continue
                ts_val = _parse_jsonl_ts(rec)
                if ts_val is None:
                    keep_lines.append(raw_line)
                    continue
                if ts_val < audit_purge_cutoff:
                    pruned_count += 1
                elif ts_val < hot_cutoff:
                    cold_lines.append(raw_line)
                    cold_ts.append(ts_val)
                else:
                    keep_lines.append(raw_line)

            if not dry_run and (cold_lines or pruned_count > 0):
                if cold_lines:
                    gz_path, _sig_path = _write_signed_compliance_archive(
                        comp_archive_dir,
                        path.stem,
                        ("\n".join(cold_lines) + "\n").encode("utf-8"),
                        ts_values=cold_ts,
                        row_count=len(cold_lines),
                        signing_key_path=signing_key_path,
                        fallback_key_dir=target_dir,
                    )
                    report["archives"].append(str(gz_path))
                new_content = ("\n".join(keep_lines) + "\n") if keep_lines else ""
                _atomic_write_0600(path, new_content.encode("utf-8"))

            report["archived_lines"] += len(cold_lines)
            report["pruned_lines"] += pruned_count
            report["files"].append(path.name)
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(lock_fd)
            except OSError:
                pass

    report["pruned_archives"] = _prune_expired_compliance_archives(
        comp_archive_dir,
        audit_purge_cutoff=audit_purge_cutoff,
        dry_run=dry_run,
    )
    return report


def rotate_log(log_path: Path) -> bool:
    """Archive and truncate a non-compliance log file if it exceeds MAX_LOG_BYTES."""
    if _is_compliance_jsonl(log_path):
        logger.debug("Skipping 1MB truncate rotation for compliance JSONL: %s", log_path.name)
        return False
    if not log_path.exists() or log_path.stat().st_size < MAX_LOG_BYTES:
        return False

    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    base = log_path.name

    # Shift generations: gen2 -> discard, gen1 -> gen2, current -> gen1
    gen2 = ARCHIVE_DIR / f"{base}.2"
    gen1 = ARCHIVE_DIR / f"{base}.1"
    if gen2.exists():
        gen2.unlink()
    if gen1.exists():
        shutil.move(str(gen1), str(gen2))
        gen2.stat().st_size

    shutil.copy2(str(log_path), str(gen1))
    gen1.stat().st_size

    with open(log_path, "w") as f:
        f.truncate(0)

    return True


def _parse_ttl_args(raw_ttls: list[str] | None) -> dict[str, int]:
    overrides: dict[str, int] = {}
    for spec in raw_ttls or []:
        if "=" not in spec:
            raise ValueError(f"Invalid --ttl {spec!r}: expected TABLE=DAYS")
        table, days_s = spec.split("=", 1)
        table = table.strip()
        if table not in DEFAULT_TTLS:
            raise ValueError(
                f"Unknown table {table!r} in --ttl; valid: {', '.join(sorted(DEFAULT_TTLS))}"
            )
        try:
            days = int(days_s.strip())
        except ValueError as exc:
            raise ValueError(f"Invalid days in --ttl {spec!r}: must be a positive integer") from exc
        if days <= 0:
            raise ValueError(f"Invalid days in --ttl {spec!r}: must be > 0")
        overrides[table] = days
    return overrides


def _batched_delete_where(
    conn: sqlite3.Connection,
    table: str,
    where_sql: str,
    params: tuple[object, ...],
    *,
    batch_size: int,
    dry_run: bool,
    owns_conn: bool,
) -> tuple[int, int]:
    """Delete rows matching *where_sql* in bounded rowid batches."""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    if not exists:
        return 0, 0
    eligible = int(
        conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where_sql}", params).fetchone()[0]
    )
    if dry_run or eligible == 0:
        return eligible, 0
    chunk_limit = min(max(batch_size, 1), 900)
    deleted_total = 0
    while True:
        rowids = [
            int(r[0])
            for r in conn.execute(
                f"SELECT rowid FROM {table} WHERE {where_sql} LIMIT ?",
                (*params, chunk_limit),
            ).fetchall()
        ]
        if not rowids:
            break
        placeholders = ",".join("?" for _ in rowids)
        cur = conn.execute(f"DELETE FROM {table} WHERE rowid IN ({placeholders})", rowids)
        deleted_total += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        if owns_conn:
            conn.commit()
        if len(rowids) < chunk_limit:
            break
    return eligible, deleted_total


def _get_retention_config() -> Any:
    return get_config().retention


def _validate_positive_int(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer, got {value!r}")
    return value


def _wal_checkpoint_truncate(db_path: Path) -> dict[str, Any]:
    """Run non-fatal ``PRAGMA wal_checkpoint(TRUNCATE)`` on a SQLite DB."""
    result: dict[str, Any] = {
        "checkpointed": False,
        "busy": None,
        "auto_vacuum_mode": None,
        "auto_vacuum_warning": None,
    }
    if not db_path.exists():
        return result
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(db_path), timeout=10.0)
        conn.execute("PRAGMA busy_timeout=10000")
        av = conn.execute("PRAGMA auto_vacuum").fetchone()
        av_mode = int(av[0]) if av and av[0] is not None else None
        result["auto_vacuum_mode"] = av_mode
        if av_mode == 0:
            result["auto_vacuum_warning"] = (
                "PRAGMA auto_vacuum=0 (NONE) — incremental vacuum reclaims 0 pages "
                "until a one-time maintenance `PRAGMA auto_vacuum = INCREMENTAL; VACUUM;` is run."
            )
        row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        busy = int(row[0]) if row and row[0] is not None else 0
        result["busy"] = busy
        result["checkpointed"] = busy == 0
        if busy != 0:
            logger.warning("wal_checkpoint(TRUNCATE) busy on %s (busy=%s)", db_path.name, busy)
    except sqlite3.Error as exc:
        result["error"] = str(exc)
        logger.warning("wal_checkpoint(TRUNCATE) failed on %s: %s", db_path.name, exc)
    finally:
        if conn is not None:
            conn.close()
    return result


def maintain_sibling_journal(
    db_path: Path,
    *,
    max_age_days: int | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Purge aged applied rows from sibling ``journal.db`` and checkpoint its WAL.

    Strictly scoped to ``db_path.parent / "journal.db"`` inside the memory dir.
    """
    journal_path = Path(db_path).parent / "journal.db"
    eff_days = (
        max(1, int(_get_retention_config().journal_applied_days))
        if max_age_days is None
        else _validate_positive_int("max_age_days", max_age_days)
    )
    report: dict[str, Any] = {
        "present": journal_path.exists(),
        "path": str(journal_path),
        "max_age_days": eff_days,
        "eligible": 0,
        "purged": 0,
        "checkpointed": False,
    }
    if not journal_path.exists():
        return report

    if dry_run:
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(
                f"{journal_path.resolve().as_uri()}?mode=ro",
                uri=True,
                timeout=10.0,
            )
            conn.execute("PRAGMA query_only=ON")
            conn.execute("PRAGMA busy_timeout=10000")
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='write_journal'"
            ).fetchone()
            if has_table:
                row = conn.execute(
                    "SELECT COUNT(*) FROM write_journal WHERE status='applied' "
                    "AND processed_at IS NOT NULL "
                    "AND datetime(processed_at, ?) <= datetime('now')",
                    (f"+{eff_days} days",),
                ).fetchone()
                report["eligible"] = int(row[0]) if row else 0
        except sqlite3.Error as exc:
            report["error"] = str(exc)
            logger.warning("journal.db dry-run count failed: %s", exc)
        finally:
            if conn is not None:
                conn.close()
        return report

    try:
        from infra.write_journal import purge_applied

        purged = int(purge_applied(journal_path, max_age_days=eff_days))
        report["eligible"] = purged
        report["purged"] = purged
    except sqlite3.Error as exc:
        report["error"] = str(exc)
        logger.warning("journal.db purge_applied failed: %s", exc)
        return report

    if report["purged"] > 0:
        ckpt = _wal_checkpoint_truncate(journal_path)
        report["checkpointed"] = ckpt["checkpointed"]
        if ckpt.get("error"):
            report["checkpoint_error"] = ckpt["error"]
    return report


def prune_ephemeral_tables(
    db_path_or_conn: str | Path | sqlite3.Connection,
    *,
    dry_run: bool = False,
    batch_size: int = DEFAULT_BATCH_SIZE,
    task_queue_hours: int | None = None,
    saga_log_hours: int | None = None,
    user_profile_days: int | None = None,
    include_task_queue: bool = True,
    now_ts: float | None = None,
) -> dict[str, dict[str, int]]:
    """Prune tables not covered by ``infra.telemetry_retention`` (F-009 / P-003).

    Enforces (defaulting from ``get_config().retention``):
      * ``user_profile_access_log``: rolling ``user_profile_days`` (default 30d).
      * ``task_queue`` (``completed``/``failed``): rolling ``task_queue_hours`` (default 24h)
        when ``include_task_queue=True``.
      * ``saga_log`` (completed sagas whose rows are all ``done``/``intent`` with at least one
        ``done`` row): rolling ``saga_log_hours`` (default 24h).
    """
    retention_cfg = _get_retention_config()
    eff_task_hours = (
        max(1, int(retention_cfg.task_queue_days) * 24)
        if task_queue_hours is None
        else _validate_positive_int("task_queue_hours", task_queue_hours)
    )
    eff_saga_hours = (
        max(1, int(retention_cfg.saga_log_days) * 24)
        if saga_log_hours is None
        else _validate_positive_int("saga_log_hours", saga_log_hours)
    )
    eff_profile_days = (
        max(1, int(retention_cfg.user_profile_access_log_days))
        if user_profile_days is None
        else _validate_positive_int("user_profile_days", user_profile_days)
    )

    prev_query_only: int | None = None
    if not isinstance(db_path_or_conn, sqlite3.Connection):
        owns_conn = True
        db_path = Path(db_path_or_conn)
        if not db_path.exists():
            return {}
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
        if dry_run:
            qo_row = conn.execute("PRAGMA query_only").fetchone()
            prev_query_only = int(qo_row[0]) if qo_row and qo_row[0] is not None else 0
            conn.execute("PRAGMA query_only=ON")

    ref_ts = time.time() if now_ts is None else float(now_ts)
    profile_cutoff = ref_ts - (eff_profile_days * 86400.0)
    task_cutoff_iso = datetime.fromtimestamp(
        ref_ts - (eff_task_hours * 3600.0), tz=timezone.utc
    ).strftime("%Y-%m-%d %H:%M:%S")
    saga_cutoff_ts = ref_ts - (eff_saga_hours * 3600.0)

    results: dict[str, dict[str, int]] = {}
    try:
        elig, deleted = _batched_delete_where(
            conn,
            "user_profile_access_log",
            "accessed_at < ?",
            (profile_cutoff,),
            batch_size=batch_size,
            dry_run=dry_run,
            owns_conn=owns_conn,
        )
        results["user_profile_access_log"] = {"eligible": elig, "deleted": deleted}

        if include_task_queue:
            elig, deleted = _batched_delete_where(
                conn,
                "task_queue",
                "status IN ('completed', 'failed') AND COALESCE(completed_at, started_at, created_at) < ?",
                (task_cutoff_iso,),
                batch_size=batch_size,
                dry_run=dry_run,
                owns_conn=owns_conn,
            )
            results["task_queue_24h"] = {"eligible": elig, "deleted": deleted}

        # saga_log.ts is stored as REAL Unix epoch seconds (infra/saga.py).
        # Compare numerically (converting legacy TEXT timestamps via strftime)
        # and require MAX(ts) < cutoff across the whole saga plus no open
        # 'intent' step lacking a matching done/undone row (Rules 14 & 19).
        saga_where = (
            "saga_id IN ("
            "  SELECT s.saga_id FROM saga_log s "
            "  GROUP BY s.saga_id "
            "  HAVING SUM(CASE WHEN s.status = 'done' THEN 1 ELSE 0 END) > 0 "
            "     AND SUM(CASE WHEN s.status NOT IN ('done', 'intent', 'undone') THEN 1 ELSE 0 END) = 0 "
            "     AND MAX("
            "       CASE "
            "         WHEN typeof(s.ts) IN ('integer', 'real') THEN CAST(s.ts AS REAL) "
            "         WHEN typeof(s.ts) = 'text' AND strftime('%s', s.ts) IS NOT NULL "
            "           THEN CAST(strftime('%s', s.ts) AS REAL) "
            "         ELSE ? "
            "       END"
            "     ) < ?"
            ") "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM saga_log i "
            "  WHERE i.saga_id = saga_log.saga_id "
            "    AND i.status = 'intent' "
            "    AND NOT EXISTS ("
            "      SELECT 1 FROM saga_log t "
            "      WHERE t.saga_id = i.saga_id "
            "        AND t.step_idx = i.step_idx "
            "        AND t.status IN ('done', 'undone')"
            "    )"
            ")"
        )
        elig, deleted = _batched_delete_where(
            conn,
            "saga_log",
            saga_where,
            (ref_ts, saga_cutoff_ts),
            batch_size=batch_size,
            dry_run=dry_run,
            owns_conn=owns_conn,
        )
        results["saga_log_done_24h"] = {"eligible": elig, "deleted": deleted}
        return results
    finally:
        if owns_conn:
            conn.close()
        elif prev_query_only is not None:
            try:
                conn.execute(f"PRAGMA query_only={prev_query_only}")
            except sqlite3.Error:
                pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Rotate oversized log files and run SQLite telemetry TTL retention."
    )
    parser.add_argument("--dry-run", action="store_true", help="Report eligible actions without mutating files or DB.")
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE, help="Rows per DELETE batch.")
    parser.add_argument("--ttl", action="append", default=[], metavar="TABLE=DAYS", help="Override TTL for a telemetry table.")
    parser.add_argument(
        "--allow-audit-floor-override",
        action="store_true",
        help="Allow memory_audit_log TTL below the 90-day compliance floor.",
    )
    parser.add_argument("--db-path", default=None, help="Explicit path to memory.db.")
    parser.add_argument("--no-rollup", action="store_true", help="Skip daily rollup aggregation.")
    parser.add_argument("--vacuum", action="store_true", help="Run full VACUUM after pruning.")
    parser.add_argument("--incremental-vacuum", type=int, default=0, metavar="PAGES", help="Run PRAGMA incremental_vacuum(PAGES) if enabled.")
    args = parser.parse_args(argv)

    try:
        ttl_overrides = _parse_ttl_args(args.ttl)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if not args.dry_run:
        acquire_lock_or_exit("cron_log_retention")

    default_db_path = (
        Path(os.environ["MEMORY_DB_PATH"])
        if os.environ.get("MEMORY_DB_PATH")
        else MEMORY_DIR / "memory.db"
    )
    db_path = Path(args.db_path) if args.db_path else default_db_path
    explicit_other_db = (
        bool(args.db_path) and db_path.resolve() != default_db_path.resolve()
    )

    root_dir = Path(__file__).resolve().parent.parent
    rotated = 0
    pruned_drift = 0

    if not explicit_other_db:
        # Match both *.log and *.jsonl log sinks
        log_patterns = list(MEMORY_DIR.glob("*.log")) + list(MEMORY_DIR.glob("*.jsonl"))

        # Also check system root logs
        for p in list(root_dir.glob("*.log")) + list(root_dir.glob("*.jsonl")):
            if p not in log_patterns:
                log_patterns.append(p)

        for log_path in sorted(log_patterns):
            if _is_compliance_jsonl(log_path):
                continue
            if args.dry_run:
                if log_path.exists() and log_path.stat().st_size >= MAX_LOG_BYTES:
                    rotated += 1
                    print(f"  [dry-run] Would rotate: {log_path.name}")
                continue
            if rotate_log(log_path):
                rotated += 1
                size_mb = log_path.stat().st_size / 1_000_000
                print(f"  Rotated: {log_path.name} (now {size_mb:.1f} MB)")

        ret_cfg = _get_retention_config()
        archive_compliance_jsonl_logs(
            MEMORY_DIR,
            hot_days=int(getattr(ret_cfg, "audit_hot_days", 90) or 90),
            audit_retention_days=int(getattr(ret_cfg, "audit_retention_days", 365) or 365),
            dead_letter_days=int(getattr(ret_cfg, "dead_letter_days", 90) or 90),
            dry_run=args.dry_run,
            include_dead_letter=(db_path.parent.resolve() != MEMORY_DIR.resolve()),
        )

        # Prune old .drift_cron_*.json files older than 14 days in cron/
        cron_dir = root_dir / "cron"
        now = time.time()
        if cron_dir.exists():
            for df in cron_dir.glob(".drift_cron_*.json"):
                try:
                    if now - df.stat().st_mtime > 14 * 86400:
                        if not args.dry_run:
                            df.unlink(missing_ok=True)
                        pruned_drift += 1
                except Exception:
                    pass

    # Run telemetry retention FIRST so task_queue rows are rolled up into
    # telemetry_daily_rollup and honor --ttl task_queue=N; exclude task_queue
    # from the ephemeral pass in main() to prevent bypass and double-counting.
    retention_report = run_telemetry_retention(
        db_path,
        dry_run=args.dry_run,
        batch_size=args.batch_size,
        ttls=ttl_overrides,
        allow_audit_floor_override=args.allow_audit_floor_override,
        rollup=not args.no_rollup,
        optimize=True,
        incremental_vacuum_pages=args.incremental_vacuum,
        vacuum=args.vacuum,
    )
    ephemeral_report = prune_ephemeral_tables(
        db_path,
        dry_run=args.dry_run,
        batch_size=args.batch_size,
        include_task_queue=False,
    )
    journal_report = maintain_sibling_journal(
        db_path,
        dry_run=args.dry_run,
    )
    memory_ckpt: dict[str, Any] = {}
    if not args.dry_run and db_path.exists() and not retention_report.get("error"):
        memory_ckpt = _wal_checkpoint_truncate(db_path)
        if retention_report.get("auto_vacuum_mode") is None:
            retention_report["auto_vacuum_mode"] = memory_ckpt.get("auto_vacuum_mode")
        if not retention_report.get("auto_vacuum_warning") and memory_ckpt.get("auto_vacuum_warning"):
            retention_report["auto_vacuum_warning"] = memory_ckpt["auto_vacuum_warning"]

    av_warning = retention_report.get("auto_vacuum_warning")
    if av_warning:
        print(f"WARNING: {av_warning}", file=sys.stderr)

    audit_clamp = retention_report.get("audit_floor_clamped")
    if isinstance(audit_clamp, dict):
        print(
            f"WARNING: memory_audit_log TTL {audit_clamp.get('requested_days')}d clamped to "
            f"compliance floor {audit_clamp.get('effective_days')}d "
            f"(pass --allow-audit-floor-override to override)",
            file=sys.stderr,
        )

    audit_gz_report: dict[str, Any] = {
        "compressed": [],
        "bytes_before": 0,
        "bytes_after": 0,
        "errors": [],
    }
    if not explicit_other_db:
        from infra.audit import compress_rotated_audit_sinks

        audit_gz_report = compress_rotated_audit_sinks(MEMORY_DIR, dry_run=args.dry_run)

    ephemeral_deleted = sum(v.get("deleted", 0) for v in ephemeral_report.values())
    print(
        f"Log retention: {rotated} files rotated, "
        f"{len(audit_gz_report['compressed'])} audit archives gzipped, "
        f"{pruned_drift} old drift snapshots pruned, "
        f"telemetry deleted={retention_report.get('total_deleted', 0)}, "
        f"ephemeral deleted={ephemeral_deleted}, "
        f"journal purged={journal_report.get('purged', 0)} "
        f"(eligible={retention_report.get('total_eligible', 0)}, "
        f"journal_eligible={journal_report.get('eligible', 0)}, dry_run={args.dry_run})"
    )
    if args.dry_run:
        combined_report = dict(retention_report)
        combined_report["journal"] = journal_report
        combined_report["ephemeral"] = ephemeral_report
        print(json.dumps(combined_report, indent=2))

    table_errors = {
        t: info["error"]
        for t, info in (retention_report.get("tables") or {}).items()
        if isinstance(info, dict) and info.get("error")
    }
    journal_error = journal_report.get("error")
    if retention_report.get("error") or table_errors or journal_error:
        if retention_report.get("error"):
            print(f"Retention error: {retention_report['error']}", file=sys.stderr)
        for t, err in table_errors.items():
            print(f"Retention error ({t}): {err}", file=sys.stderr)
        if journal_error:
            print(f"Journal retention error: {journal_error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    main()
