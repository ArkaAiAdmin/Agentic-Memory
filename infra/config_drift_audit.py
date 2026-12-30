"""Drift enforcement audit trail.

Append-only JSONL log of every enforcement decision.  The file is
rotated when ``audit_max_bytes`` is reached.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

GENESIS_HASH = "0" * 64
_MAX_BACKUPS = 10


@dataclass(frozen=True)
class AuditEvent:
    timestamp: float
    scope: str
    decision: str
    tier: str
    flag: str
    mode: str
    operator_id: str = ""
    reason: str = ""
    progression_hits: int = 0
    policy_hash: str = ""
    extra: dict = field(default_factory=dict)
    prev_hash: str = ""
    entry_hash: str = ""

    def to_jsonl(self) -> str:
        d = asdict(self)
        return json.dumps(d, sort_keys=True, separators=(",", ":"), default=str)


_audit_lock = threading.Lock()
_DEFAULT_MAX_BYTES: int = 50_331_648  # 48 MiB
_max_bytes: int = _DEFAULT_MAX_BYTES


def _effective_max_bytes() -> int:
    # Preserve explicit monkeypatches / runtime overrides to module _max_bytes.
    if _max_bytes != _DEFAULT_MAX_BYTES:
        return _max_bytes
    try:
        # Read without calling get_config(): get_config() triggers
        # config_drift_policy.run_startup_enforcement(), which re-sets
        # _active_has_inited = True inside _on_toml_change() and causes
        # double enforcement during TOML hot reload.
        env_raw = os.environ.get("MEMORY_RETENTION_AUDIT_MAX_BYTES", "").strip()
        if env_raw:
            env_val = int(env_raw)
            if env_val > 0:
                return env_val
        from infra import config as cfg_mod

        inst = getattr(cfg_mod, "_instance", None)
        if inst is not None:
            cfg_val = getattr(getattr(inst, "retention", None), "audit_max_bytes", None)
            if isinstance(cfg_val, int) and not isinstance(cfg_val, bool) and cfg_val > 0:
                return cfg_val
        toml_path = getattr(cfg_mod, "_TOML_PATH", None)
        if toml_path is not None and toml_path.exists():
            data = cfg_mod._read_toml(toml_path)
            if isinstance(data, dict):
                for section_name in ("retention", "drift"):
                    section = data.get(section_name)
                    if isinstance(section, dict) and "audit_max_bytes" in section:
                        val = section["audit_max_bytes"]
                        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
                            return val
    except Exception:
        pass
    return _max_bytes


def _compute_entry_hash(payload: dict) -> str:
    body = {k: v for k, v in payload.items() if k != "entry_hash"}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _audit_lock_file(path: Path) -> Path:
    return Path(f"{path}.lock")


def _read_last_entry_hash(path: Path) -> str:
    if not path.exists() or path.is_symlink():
        return GENESIS_HASH
    try:
        size = path.stat().st_size
        if size == 0:
            return GENESIS_HASH
        window = 65536
        with open(path, "rb") as fh:
            while True:
                seek_pos = max(0, size - window)
                fh.seek(seek_pos)
                chunk = fh.read(size - seek_pos)
                text = chunk.decode("utf-8", errors="replace")
                lines = text.splitlines()
                # If we started mid-file, the first fragment may be truncated.
                if seek_pos > 0 and lines:
                    lines = lines[1:]
                for line in reversed(lines):
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        parsed = json.loads(stripped)
                    except json.JSONDecodeError:
                        # If we haven't read the full file yet, expand window in case
                        # the tail JSON line is larger than the current slice.
                        if seek_pos > 0:
                            break
                        logger.warning("audit: corrupt tail line in %s; resetting hash chain", path)
                        return GENESIS_HASH
                    h = parsed.get("entry_hash") if isinstance(parsed, dict) else None
                    if isinstance(h, str) and len(h) == 64:
                        return h
                    return GENESIS_HASH
                if seek_pos == 0:
                    return GENESIS_HASH
                window *= 4
    except OSError as exc:
        logger.warning("audit: failed reading last entry hash from %s: %s", path, exc)
    return GENESIS_HASH


def _strip_leading_memory_dir(p: Path) -> Path:
    if p.parts and p.parts[0] == "memory" and len(p.parts) > 1:
        return Path(*p.parts[1:])
    return p


def _resolve_audit_path(configured: str) -> Path:
    configured = (configured or "").strip()
    if not configured:
        configured = "memory/config_drift_audit.jsonl"
    if "\x00" in configured:
        raise ValueError(f"Invalid audit path (null byte): {configured!r}")
    p = Path(configured).expanduser()
    if not p.is_absolute():
        data_dir = os.environ.get("MEMORY_DATA_DIR", "").strip()
        install_root = os.environ.get("MEMORY_INSTALL_ROOT", "").strip()
        global_dir = os.environ.get("GLOBAL_MEM_DIR", "").strip()
        mem_home = os.environ.get("MEMORY_HOME", "").strip()
        strict_symlink_env: str | None = None
        if data_dir:
            base = Path(data_dir).expanduser().resolve()
            rel = _strip_leading_memory_dir(p)
            strict_symlink_env = "MEMORY_DATA_DIR"
        elif install_root:
            base = Path(install_root).expanduser().resolve()
            rel = p
            strict_symlink_env = "MEMORY_INSTALL_ROOT"
        elif global_dir:
            base = Path(global_dir).expanduser().resolve()
            rel = _strip_leading_memory_dir(p)
            strict_symlink_env = "GLOBAL_MEM_DIR"
        elif mem_home:
            base = (Path(mem_home).expanduser() / "data").resolve()
            rel = _strip_leading_memory_dir(p)
            strict_symlink_env = "MEMORY_HOME"
        else:
            base = Path(os.path.expanduser("~/.config/agentic-memory")).resolve()
            rel = p
            strict_symlink_env = "default install root"
        base_norm = Path(os.path.normpath(str(base)))
        cand_norm = Path(os.path.normpath(str(base_norm / rel)))
        try:
            cand_norm.relative_to(base_norm)
        except ValueError as exc:
            raise ValueError(
                f"Audit path {configured!r} escapes base directory {base_norm}"
            ) from exc
        p = cand_norm.resolve()
        try:
            p.relative_to(base)
        except ValueError as exc:
            raise ValueError(
                f"Audit path {configured!r} escapes {strict_symlink_env} via symlink"
            ) from exc
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _rotate_if_needed(path: Path) -> None:
    try:
        if path.exists() and not path.is_symlink() and path.stat().st_size > _effective_max_bytes():
            # Multi-backup retention: shift .9 -> .10, ..., .1 -> .2, current -> .1
            oldest = path.with_name(f"{path.name}.{_MAX_BACKUPS}")
            if oldest.exists():
                oldest.unlink()
            for idx in range(_MAX_BACKUPS - 1, 0, -1):
                src = path.with_name(f"{path.name}.{idx}")
                if src.exists():
                    dst = path.with_name(f"{path.name}.{idx + 1}")
                    src.rename(dst)
            first_backup = path.with_name(f"{path.name}.1")
            path.rename(first_backup)
            try:
                os.chmod(first_backup, 0o600)
            except OSError:
                pass
            logger.info("audit: rotated %s -> %s", path, first_backup)
    except OSError as e:
        logger.warning("audit: rotation failed: %s", e)


def append_audit_event(event: AuditEvent, audit_path: Optional[str] = None) -> None:
    cfg_path = audit_path or os.environ.get(
        "MEMORY_DRIFT_AUDIT_PATH", "memory/config_drift_audit.jsonl",
    )
    path = _resolve_audit_path(cfg_path)
    lock_path = _audit_lock_file(path)
    with _audit_lock:
        lock_fd = None
        try:
            lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            _rotate_if_needed(path)
            prev_hash = _read_last_entry_hash(path)
            payload = asdict(event)
            payload["prev_hash"] = prev_hash
            payload["entry_hash"] = _compute_entry_hash(payload)
            line = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str) + "\n"
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, line.encode("utf-8"))
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError as e:
            logger.warning("audit: failed to write %s: %s", path, e)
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


def verify_drift_audit_chain(audit_path: Optional[str] = None) -> dict:
    """Verify the SHA-256 hash chain in a config-drift audit JSONL file."""
    path = _resolve_audit_path(
        audit_path or os.environ.get(
            "MEMORY_DRIFT_AUDIT_PATH", "memory/config_drift_audit.jsonl",
        ),
    )
    if path.is_symlink():
        return {
            "valid": False,
            "checked": 0,
            "broken_index": None,
            "reason": f"symlink audit path rejected: {path}",
        }
    if not path.exists():
        return {"valid": True, "checked": 0, "broken_index": None, "reason": None}
    lock_path = _audit_lock_file(path)
    lock_fd = None
    expected_prev = GENESIS_HASH
    checked = 0
    try:
        lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(lock_fd, fcntl.LOCK_SH)
        if path.is_symlink():
            return {
                "valid": False,
                "checked": 0,
                "broken_index": None,
                "reason": f"symlink audit path rejected: {path}",
            }
        with open(path, "r", encoding="utf-8") as fh:
            for idx, raw in enumerate(fh, start=1):
                line = raw.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError as exc:
                    return {
                        "valid": False,
                        "checked": checked,
                        "broken_index": idx,
                        "reason": f"invalid json: {exc}",
                    }
                if not isinstance(record, dict):
                    return {
                        "valid": False,
                        "checked": checked,
                        "broken_index": idx,
                        "reason": "record is not a JSON object",
                    }
                prev_hash = record.get("prev_hash")
                entry_hash = record.get("entry_hash")
                if prev_hash != expected_prev:
                    return {
                        "valid": False,
                        "checked": checked,
                        "broken_index": idx,
                        "reason": f"prev_hash mismatch at line {idx}",
                    }
                computed = _compute_entry_hash(record)
                if entry_hash != computed:
                    return {
                        "valid": False,
                        "checked": checked,
                        "broken_index": idx,
                        "reason": f"entry_hash mismatch at line {idx}",
                    }
                expected_prev = entry_hash
                checked += 1
    except OSError as exc:
        return {
            "valid": False,
            "checked": checked,
            "broken_index": None,
            "reason": f"read error: {exc}",
        }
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
    return {"valid": True, "checked": checked, "broken_index": None, "reason": None}


def read_audit_events(
    audit_path: Optional[str] = None,
    *,
    since_ts: float = 0.0,
    decision_filter: Optional[str] = None,
    limit: int = 100,
) -> list[AuditEvent]:
    path = _resolve_audit_path(
        audit_path or os.environ.get(
            "MEMORY_DRIFT_AUDIT_PATH", "memory/config_drift_audit.jsonl",
        ),
    )
    if not path.exists():
        return []
    events: list[AuditEvent] = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for ln in f:
                try:
                    d: dict = json.loads(ln)
                except json.JSONDecodeError:
                    continue
                if d.get("timestamp", 0) < since_ts:
                    continue
                if decision_filter and d.get("decision") != decision_filter:
                    continue
                events.append(AuditEvent(
                    timestamp=d.get("timestamp", 0.0),
                    scope=d.get("scope", ""),
                    decision=d.get("decision", ""),
                    tier=d.get("tier", ""),
                    flag=d.get("flag", ""),
                    mode=d.get("mode", ""),
                    operator_id=d.get("operator_id", ""),
                    reason=d.get("reason", ""),
                    progression_hits=d.get("progression_hits", 0),
                    policy_hash=d.get("policy_hash", ""),
                    extra=d.get("extra", {}),
                    prev_hash=d.get("prev_hash", ""),
                    entry_hash=d.get("entry_hash", ""),
                ))
    except OSError as e:
        logger.warning("audit: read failed: %s", e)
    return events[-limit:]