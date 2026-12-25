"""Rolling JSONL file audit sink — always available.

Writes one JSON object per line to a local file. When the file reaches
``max_bytes`` it is rotated (``path.1``, ``path.2``, ... up to ``backups``
generations), matching the rotation behavior of the existing config-drift
audit log (infra/config_drift_audit.py).
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import threading


logger = logging.getLogger(__name__)

DEFAULT_MAX_BYTES = 50 * 1024 * 1024  # 50 MB rotation threshold
DEFAULT_BACKUPS = 5


class FileAuditSink:
    """Append-only rolling JSONL sink."""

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

    def emit(self, event: dict) -> None:
        try:
            line = json.dumps(event, default=str)
        except (TypeError, ValueError):
            line = json.dumps({"_unserializable": True, "tool": event.get("tool")}, default=str)
        with self._lock:
            try:
                if (
                    self.backups
                    and os.path.exists(self.path)
                    and os.path.getsize(self.path) >= self.max_bytes
                ):
                    self._rotate()
                with open(self.path, "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            except Exception as exc:
                logger.warning("file audit sink write failed: %s", exc)

    def _rotate(self) -> None:
        lock_path = f"{self.path}.lock"
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                os.fchmod(lock_fd, 0o600)
            except OSError:
                pass
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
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
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(lock_fd)
            except OSError:
                pass

    def flush(self) -> None:
        # Line-buffered append; nothing buffered to flush.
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
