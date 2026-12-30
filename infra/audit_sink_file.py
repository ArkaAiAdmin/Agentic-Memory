"""Rolling JSONL file audit sink — always available.

Writes one JSON object per line to a local file with cross-process ``flock``
around both ``emit()`` append and ``_rotate()``, plus a verifiable per-file
SHA-256 hash chain (``seq_no``, ``prev_hash``, ``entry_hash``).
"""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import logging
import os
import threading
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_MAX_BYTES = 50 * 1024 * 1024  # 50 MB rotation threshold
DEFAULT_BACKUPS = 5


def _canonical_line_hash(seq_no: int, prev_hash: str, payload: dict[str, Any]) -> str:
    body = {
        k: v
        for k, v in payload.items()
        if k not in ("file_seq_no", "file_prev_hash", "file_entry_hash", "seq_no", "prev_hash", "entry_hash")
    }
    raw = json.dumps(
        [seq_no, prev_hash, body],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def verify_audit_sink_file(path: str | Path) -> dict[str, Any]:
    """Verify per-file JSONL chain continuity on disk. Fails closed."""
    target = Path(path)
    if not target.exists():
        return {"valid": False, "checked": 0, "first_broken_seq_no": None, "reason": "file not found"}
    expected_seq = 1
    expected_prev = ""
    checked = 0
    try:
        with open(target, "r", encoding="utf-8") as fh:
            for line_num, raw_line in enumerate(fh, start=1):
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except (TypeError, ValueError):
                    return {
                        "valid": False,
                        "checked": checked,
                        "first_broken_seq_no": expected_seq,
                        "reason": f"corrupt JSON at line {line_num}",
                    }
                if not isinstance(ev, dict):
                    return {
                        "valid": False,
                        "checked": checked,
                        "first_broken_seq_no": expected_seq,
                        "reason": f"non-object JSON at line {line_num}",
                    }
                seq_no = ev.get("file_seq_no", ev.get("seq_no"))
                prev_hash = ev.get("file_prev_hash", ev.get("prev_hash"))
                entry_hash = ev.get("file_entry_hash", ev.get("entry_hash"))
                if seq_no is None or prev_hash is None or entry_hash is None:
                    return {
                        "valid": False,
                        "checked": checked,
                        "first_broken_seq_no": expected_seq,
                        "reason": f"missing chain fields at line {line_num}",
                    }
                if isinstance(seq_no, bool) or not isinstance(seq_no, int):
                    return {
                        "valid": False,
                        "checked": checked,
                        "first_broken_seq_no": expected_seq,
                        "reason": f"invalid seq_no type at line {line_num}: expected int, got {type(seq_no).__name__}",
                    }
                if seq_no != expected_seq:
                    return {
                        "valid": False,
                        "checked": checked,
                        "first_broken_seq_no": expected_seq,
                        "reason": f"sequence mismatch at line {line_num}: expected {expected_seq}, got {seq_no}",
                    }
                if not hmac.compare_digest(str(prev_hash), expected_prev):
                    return {
                        "valid": False,
                        "checked": checked,
                        "first_broken_seq_no": expected_seq,
                        "reason": f"prev_hash mismatch at seq_no={expected_seq}",
                    }
                recomputed = _canonical_line_hash(expected_seq, expected_prev, ev)
                if not hmac.compare_digest(str(entry_hash), recomputed):
                    return {
                        "valid": False,
                        "checked": checked,
                        "first_broken_seq_no": expected_seq,
                        "reason": f"entry_hash mismatch at seq_no={expected_seq}",
                    }
                expected_seq += 1
                expected_prev = str(entry_hash)
                checked += 1
    except OSError as exc:
        return {"valid": False, "checked": checked, "first_broken_seq_no": expected_seq, "reason": str(exc)}
    return {"valid": True, "checked": checked, "first_broken_seq_no": None, "reason": None}


class FileAuditSink:
    """Append-only rolling JSONL sink with flock + per-file SHA-256 chain."""

    def __init__(
        self,
        path: str | None = None,
        max_bytes: int = DEFAULT_MAX_BYTES,
        backups: int = DEFAULT_BACKUPS,
    ) -> None:
        if path is None:
            from infra.infrastructure import resolve_active_memory_dir

            path = str(resolve_active_memory_dir() / "audit_sink.jsonl")
        self.path = path
        self.max_bytes = max_bytes
        self.backups = backups
        self._lock = threading.Lock()
        self._seq_no = 0
        self._prev_hash = ""
        self._tail_loaded_for_inode: tuple[int, int, int, int] | None = None
        self._last_emit_failed: bool = False

    def _open_lock_fd(self) -> int:
        from infra.audit_sink import get_jsonl_lock_path

        lock_path = get_jsonl_lock_path(self.path)
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            os.fchmod(lock_fd, 0o600)
        except OSError:
            pass
        return lock_fd

    def _sync_tail_locked(self) -> None:
        if not os.path.exists(self.path):
            self._seq_no = 0
            self._prev_hash = ""
            self._tail_loaded_for_inode = None
            return
        st = os.stat(self.path)
        tail_key = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
        if self._tail_loaded_for_inode == tail_key:
            return
        if st.st_size == 0:
            self._seq_no = 0
            self._prev_hash = ""
            self._tail_loaded_for_inode = tail_key
            return

        last_line = ""
        chunk_size = 65536
        with open(self.path, "rb") as fh:
            while True:
                pos = max(0, st.st_size - chunk_size)
                fh.seek(pos)
                raw = fh.read()
                stripped = raw.rstrip(b"\r\n")
                if not stripped:
                    if pos == 0:
                        self._seq_no = 0
                        self._prev_hash = ""
                        self._tail_loaded_for_inode = tail_key
                        return
                    chunk_size *= 2
                    continue
                nl_idx = stripped.rfind(b"\n")
                if nl_idx == -1 and pos > 0:
                    # Trailing line spans beyond current chunk; grow backward.
                    chunk_size *= 2
                    continue
                tail_bytes = stripped[nl_idx + 1:] if nl_idx != -1 else stripped
                last_line = tail_bytes.decode("utf-8")
                break

        ev = json.loads(last_line)
        if not isinstance(ev, dict):
            raise RuntimeError("audit sink tail line is not a JSON object")
        seq = ev.get("file_seq_no", ev.get("seq_no"))
        eh = ev.get("file_entry_hash", ev.get("entry_hash"))
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
            raise RuntimeError("audit sink tail line missing valid integer seq_no")
        if not isinstance(eh, str) or not eh:
            raise RuntimeError("audit sink tail line missing valid entry_hash")
        self._seq_no = seq
        self._prev_hash = eh
        self._tail_loaded_for_inode = tail_key

    def emit(self, event: dict) -> None:
        base_event = dict(event) if isinstance(event, dict) else {"value": str(event)}
        with self._lock:
            self._last_emit_failed = False
            lock_fd: int | None = None
            try:
                Path(self.path).parent.mkdir(parents=True, exist_ok=True)
                lock_fd = self._open_lock_fd()
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
                if (
                    self.backups
                    and os.path.exists(self.path)
                    and os.path.getsize(self.path) >= self.max_bytes
                ):
                    self._rotate_unlocked()
                    self._seq_no = 0
                    self._prev_hash = ""
                    self._tail_loaded_for_inode = None
                self._sync_tail_locked()
                next_seq = self._seq_no + 1
                prev_hash = self._prev_hash
                entry_hash = _canonical_line_hash(next_seq, prev_hash, base_event)
                base_event["file_seq_no"] = next_seq
                base_event["file_prev_hash"] = prev_hash
                base_event["file_entry_hash"] = entry_hash
                base_event.setdefault("seq_no", next_seq)
                base_event.setdefault("prev_hash", prev_hash)
                base_event.setdefault("entry_hash", entry_hash)
                try:
                    line = json.dumps(base_event, default=str)
                except (TypeError, ValueError):
                    fallback = {
                        "_unserializable": True,
                        "tool": base_event.get("tool"),
                        "file_seq_no": next_seq,
                        "file_prev_hash": prev_hash,
                    }
                    entry_hash = _canonical_line_hash(next_seq, prev_hash, fallback)
                    fallback["file_entry_hash"] = entry_hash
                    fallback["seq_no"] = next_seq
                    fallback["prev_hash"] = prev_hash
                    fallback["entry_hash"] = entry_hash
                    line = json.dumps(fallback, default=str)

                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                try:
                    os.fchmod(fd, 0o600)
                except OSError:
                    pass
                with os.fdopen(fd, "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
                st = os.stat(self.path)
                self._seq_no = next_seq
                self._prev_hash = entry_hash
                self._tail_loaded_for_inode = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
            except Exception as exc:
                self._last_emit_failed = True
                logger.warning("file audit sink write failed: %s", exc)
                try:
                    from infra.audit_sink import _inc_sink_drop

                    _inc_sink_drop("sink_emit_error", 1)
                except Exception:
                    pass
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

    def _rotate_unlocked(self) -> None:
        for i in range(self.backups - 1, 0, -1):
            src = f"{self.path}.{i}"
            dst = f"{self.path}.{i + 1}"
            if os.path.exists(src) and not os.path.islink(src):
                os.replace(src, dst)
            src_gz = f"{self.path}.{i}.gz"
            dst_gz = f"{self.path}.{i + 1}.gz"
            if os.path.exists(src_gz) and not os.path.islink(src_gz):
                os.replace(src_gz, dst_gz)
        if os.path.exists(self.path) and not os.path.islink(self.path):
            os.replace(self.path, f"{self.path}.1")

    def _rotate(self) -> None:
        lock_fd = self._open_lock_fd()
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            self._rotate_unlocked()
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(lock_fd)
            except OSError:
                pass

    def verify_chain(self) -> dict[str, Any]:
        """Verify per-file JSONL hash chain continuity."""
        with self._lock:
            return verify_audit_sink_file(self.path)

    def flush(self) -> None:
        return

    def read_events(self) -> list[dict]:
        """Test/dev helper: read all emitted JSONL events back as dicts."""
        out: list[dict] = []
        if not os.path.exists(self.path):
            return out
        with self._lock:
            with open(self.path, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        out.append(json.loads(line))
                    except (TypeError, ValueError):
                        continue
        return out
