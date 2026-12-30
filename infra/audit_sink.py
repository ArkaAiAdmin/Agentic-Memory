"""Phase 3 (Pluggable Audit Sink): sink interface + fan-out dispatcher.

Defines ``AuditSink`` (a :class:`typing.Protocol`) plus a bounded,
fire-and-forget dispatch queue that forwards every audit event to all
configured sinks **without ever blocking the audit hot path**.

Wave 2 hardening:
  - Expanded secret/PII key & value redaction (including JSON-string ``args``
    and ``error`` strings).
  - Redaction always runs BEFORE ``record_dead_letter()`` on queue overflow
    and sink failures.
  - Explicit drop counters via ``get_sink_drop_metrics()``.
  - ``atexit`` drain hook for graceful shutdown.
  - Per-sink isolated worker queue + circuit breaker for slow/HTTP sinks so a
    hanging HTTP endpoint never blocks ``FileAuditSink`` or Prometheus metrics.
  - ``replay_audit_dead_letter()`` for controlled SOC 2 dead-letter replay.
"""

from __future__ import annotations

import atexit
import fcntl
import json
import logging
import os
import queue
import re
import threading
import time as _time
from collections import Counter
from pathlib import Path
from typing import Any, Optional, Protocol, runtime_checkable

logger = logging.getLogger(__name__)

AUDIT_SINK_QUEUE_MAXSIZE = 10_000
AUDIT_SINK_FLUSH_INTERVAL_S = 0.1
_SLOW_SINK_QUEUE_MAXSIZE = 1_000
_CIRCUIT_BREAKER_THRESHOLD = 5
_CIRCUIT_BREAKER_COOLDOWN_S = 30.0

# --- OWASP A09-001: secret redaction for audit payloads -------------------
_SECRET_KEY_RE = re.compile(
    r"(token|secret|password|api[_-]?key|apikey|authorization|auth|passwd|credential"
    r"|private[_-]?jwk|private[_-]?key|set[-_]?cookie|cookie|bearer"
    r"|session[_-]?id|sessionid|client[_-]?secret|signing[_-]?key"
    r"|master[_-]?key|encryption[_-]?key|jwt|access[_-]?token|refresh[_-]?token)",
    re.IGNORECASE,
)

# High-entropy string values that look like bearer/secret tokens regardless
# of their key name.
_SECRET_VALUE_RE = re.compile(
    r"(sk-proj-[A-Za-z0-9_-]{12,})"
    r"|(sk-ant-[A-Za-z0-9_-]{12,})"
    r"|(sk-[A-Za-z0-9_-]{20,})"
    r"|(eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,})"
    r"|(AKIA[0-9A-Z]{16})"
    r"|((?i:Bearer)\s+[A-Za-z0-9._~+/=-]{12,})"
    r"|([A-Za-z0-9+/]{40,}={0,2})"
    r"|([A-Fa-f0-9]{40,})"
)

REDACTED_MASK = "***REDACTED***"

# Fields left untouched so any pre-existing DB or file hash-chain digests remain valid.
_CHAIN_IMMUTABLE_KEYS = frozenset({
    "seq_no",
    "prev_hash",
    "entry_hash",
    "key_id",
    "args_sha256",
    "file_seq_no",
    "file_prev_hash",
    "file_entry_hash",
})


def get_jsonl_lock_path(path: str | Path) -> Path:
    """Return the canonical flock sidecar path for any JSONL file."""
    return Path(f"{path}.lock")


def redact_audit_value(args: Any) -> Any:
    """Recursively mask secret values (mirrors infra/audit.py _redact_args).

    Handles dicts, lists/tuples, JSON-encoded strings, and raw strings
    containing secret/token patterns.
    """
    if isinstance(args, dict):
        redacted: dict[Any, Any] = {}
        for key, value in args.items():
            if isinstance(key, str) and _SECRET_KEY_RE.search(key):
                redacted[key] = REDACTED_MASK
            else:
                redacted[key] = redact_audit_value(value)
        return redacted
    if isinstance(args, (list, tuple)):
        return [redact_audit_value(v) for v in args]
    if isinstance(args, str):
        stripped = args.lstrip()
        if stripped.startswith(("{", "[")):
            try:
                parsed = json.loads(args)
            except (TypeError, ValueError):
                parsed = None
            if isinstance(parsed, (dict, list)):
                return json.dumps(redact_audit_value(parsed), default=str)
        if _SECRET_VALUE_RE.search(args):
            return _SECRET_VALUE_RE.sub(REDACTED_MASK, args)
    return args


def redact_event(event: dict) -> dict:
    """Return a PII- and secret-safe copy of an audit event for sinks/DLQ.

    Runs ``redact_audit_value`` and ``infra.pii.redact_payload`` on ``args``,
    ``error``, ``principal``, and all non-chain top-level fields. Top-level keys
    matching ``_SECRET_KEY_RE`` are replaced with ``REDACTED_MASK``.

    Note: ``enqueue_audit`` dispatches ``sink_event`` before DB ``seq_no`` /
    ``entry_hash`` exist, and ``FileAuditSink`` attaches ``file_*`` fields after
    redaction. Any chain digest fields already present are left untouched so
    downstream verification remains valid.
    """
    from infra.pii import redact_payload

    redacted: dict[Any, Any] = {}
    for key, val in event.items():
        if key in _CHAIN_IMMUTABLE_KEYS:
            redacted[key] = val
            continue
        if isinstance(key, str) and _SECRET_KEY_RE.search(key):
            redacted[key] = REDACTED_MASK
            continue
        if val is None:
            redacted[key] = None
        elif key in ("args", "error") or (key == "principal" and isinstance(val, dict)):
            redacted[key] = redact_audit_value(redact_payload(val))
        elif isinstance(val, (dict, list, tuple, str)):
            redacted[key] = redact_audit_value(redact_payload(val))
        else:
            redacted[key] = val
    return redacted


@runtime_checkable
class AuditSink(Protocol):
    """Interface every audit sink must satisfy."""

    def emit(self, event: dict) -> None:
        """Forward one audit event. Must never raise into the caller."""
        ...

    def flush(self) -> None:
        """Best-effort flush of any buffered state. Must not block long."""
        ...


# --- drop metrics ----------------------------------------------------------
_SINK_DROP_LOCK = threading.Lock()
_SINK_DROP_COUNTERS: dict[str, int] = {
    "dispatch_queue_full": 0,
    "sink_emit_error": 0,
    "http_queue_full": 0,
    "http_circuit_open": 0,
}


def _inc_sink_drop(name: str, count: int = 1) -> None:
    if count <= 0:
        return
    with _SINK_DROP_LOCK:
        _SINK_DROP_COUNTERS[name] = _SINK_DROP_COUNTERS.get(name, 0) + count


def get_sink_drop_metrics() -> dict[str, int]:
    """Return a copy of explicit sink-layer drop counters."""
    with _SINK_DROP_LOCK:
        return dict(_SINK_DROP_COUNTERS)


# --- isolated async worker for slow sinks (e.g. HttpAuditSink) -------------
class _IsolatedSinkWorker:
    """Runs one slow sink off the shared dispatch thread with a circuit breaker."""

    def __init__(self, sink: AuditSink) -> None:
        self.sink = sink
        self.sink_name = type(sink).__name__
        self._queue: "queue.Queue[dict]" = queue.Queue(maxsize=_SLOW_SINK_QUEUE_MAXSIZE)
        self._shutdown = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._consecutive_failures = 0
        self._circuit_open_until = 0.0

    def _ensure_started(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._shutdown.clear()
            self._thread = threading.Thread(
                target=self._run,
                name=f"audit-sink-{self.sink_name}",
                daemon=True,
            )
            self._thread.start()

    def submit(self, redacted_event: dict) -> None:
        now = _time.monotonic()
        if now < self._circuit_open_until:
            _inc_sink_drop("http_circuit_open", 1)
            record_dead_letter(redacted_event, "circuit breaker open", self.sink_name)
            return
        self._ensure_started()
        try:
            self._queue.put_nowait(redacted_event)
        except queue.Full:
            _inc_sink_drop("http_queue_full", 1)
            record_dead_letter(redacted_event, "sink worker queue full", self.sink_name)

    def _run(self) -> None:
        while not self._shutdown.is_set() or not self._queue.empty():
            try:
                event = self._queue.get(timeout=0.05)
            except queue.Empty:
                continue
            now = _time.monotonic()
            if now < self._circuit_open_until:
                _inc_sink_drop("http_circuit_open", 1)
                record_dead_letter(event, "circuit breaker open", self.sink_name)
                continue
            try:
                self.sink.emit(event)
                # Check if the sink recorded a failure via attribute hook.
                if getattr(self.sink, "_last_emit_failed", False):
                    self._consecutive_failures += 1
                    _inc_sink_drop("sink_emit_error", 1)
                    if self._consecutive_failures >= _CIRCUIT_BREAKER_THRESHOLD:
                        self._circuit_open_until = _time.monotonic() + _CIRCUIT_BREAKER_COOLDOWN_S
                else:
                    self._consecutive_failures = 0
            except Exception as exc:
                self._consecutive_failures += 1
                if self._consecutive_failures >= _CIRCUIT_BREAKER_THRESHOLD:
                    self._circuit_open_until = _time.monotonic() + _CIRCUIT_BREAKER_COOLDOWN_S
                _inc_sink_drop("sink_emit_error", 1)
                logger.warning("audit sink %s.emit failed: %s", self.sink_name, exc)
                record_dead_letter(event, str(exc), self.sink_name)

    def flush(self, timeout: float = 1.0) -> None:
        deadline = _time.monotonic() + timeout
        while not self._queue.empty() and _time.monotonic() < deadline:
            _time.sleep(0.01)
        try:
            self.sink.flush()
        except Exception:
            pass

    def shutdown(self, timeout: float = 1.0) -> None:
        self._shutdown.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)


def _is_slow_sink(sink: AuditSink) -> bool:
    return bool(
        getattr(sink, "IS_SLOW_SINK", False)
        or type(sink).__name__ == "HttpAuditSink"
    )


# --- dispatch plumbing -----------------------------------------------------
_SINKS: Optional[list[AuditSink]] = None
_SINKS_LOCK = threading.Lock()
_SLOW_WORKERS: dict[int, _IsolatedSinkWorker] = {}
_SINK_QUEUE: "queue.Queue[dict]" = queue.Queue(maxsize=AUDIT_SINK_QUEUE_MAXSIZE)
_SINK_SHUTDOWN = threading.Event()
_SINK_THREAD: Optional[threading.Thread] = None
_SINK_LOCK = threading.Lock()
_ATEXIT_REGISTERED = False

# --- SOC2 CC7.2 dead-letter log --------------------------------------------
_DEFAULT_DEAD_LETTER_PATH = (
    Path(__file__).resolve().parent.parent / "memory" / "audit_sink_dead_letter.jsonl"
)
_DEAD_LETTER_PATH: Path | None = _DEFAULT_DEAD_LETTER_PATH
_DEAD_LETTER_LOCK = threading.Lock()


def resolve_dead_letter_path() -> Path:
    """Resolve the dead-letter JSONL path dynamically."""
    if _DEAD_LETTER_PATH is not None and _DEAD_LETTER_PATH != _DEFAULT_DEAD_LETTER_PATH:
        return Path(_DEAD_LETTER_PATH)
    env_override = os.environ.get("MEMORY_AUDIT_DEAD_LETTER_PATH", "").strip()
    if env_override:
        return Path(env_override).expanduser()
    data_dir = os.environ.get("MEMORY_DATA_DIR", "").strip()
    if data_dir:
        return Path(data_dir).expanduser() / "audit_sink_dead_letter.jsonl"
    global_dir = os.environ.get("GLOBAL_MEM_DIR", "").strip()
    if global_dir:
        return Path(global_dir).expanduser() / "audit_sink_dead_letter.jsonl"
    mem_home = os.environ.get("MEMORY_HOME", "").strip()
    if mem_home:
        return Path(mem_home).expanduser() / "data" / "audit_sink_dead_letter.jsonl"
    return _DEFAULT_DEAD_LETTER_PATH


_IN_DLQ_REPLAY = threading.local()


def record_dead_letter(event: dict, error: str, sink_name: str) -> None:
    """Append one REDACTED failed dispatch entry to the dead-letter JSONL."""
    if getattr(_IN_DLQ_REPLAY, "active", False):
        return
    safe_event = redact_event(event) if isinstance(event, dict) else {"raw": redact_audit_value(event)}
    safe_error = str(redact_audit_value(str(error))) if error is not None else ""
    entry = {
        "ts": _time.time(),
        "sink": str(sink_name),
        "error": safe_error,
        "event": safe_event,
    }
    try:
        dead_letter_path = resolve_dead_letter_path()
        dead_letter_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = get_jsonl_lock_path(dead_letter_path)
        with _DEAD_LETTER_LOCK:
            lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
                fd = os.open(
                    str(dead_letter_path),
                    os.O_WRONLY | os.O_CREAT | os.O_APPEND,
                    0o600,
                )
                try:
                    os.fchmod(fd, 0o600)
                except OSError:
                    pass
                with os.fdopen(fd, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, default=str) + "\n")
            finally:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    os.close(lock_fd)
                except OSError:
                    pass
    except Exception as exc:
        logger.warning("dead-letter write failed: %s", exc)


def _dispatch_replay_entry(event: dict[str, Any], sink_name: str | None) -> bool:
    """Replay a single redacted DLQ entry to its failed sink (or queue)."""
    safe_event = redact_event(event)
    if not sink_name or sink_name in ("dispatch-queue", "audit-db-queue"):
        dispatch_to_sinks(safe_event)
        return True
    matching = [s for s in _get_sinks() if type(s).__name__ == sink_name]
    if not matching:
        logger.warning("dead-letter replay: target sink %s not configured", sink_name)
        return False
    all_ok = True
    prev_active = getattr(_IN_DLQ_REPLAY, "active", False)
    _IN_DLQ_REPLAY.active = True
    try:
        for sink in matching:
            try:
                sink.emit(safe_event)
                if getattr(sink, "_last_emit_failed", False):
                    all_ok = False
                    continue
                sink.flush()
            except Exception as exc:
                logger.warning("dead-letter replay to %s failed: %s", sink_name, redact_audit_value(str(exc)))
                all_ok = False
    finally:
        _IN_DLQ_REPLAY.active = prev_active
    return all_ok


def replay_audit_dead_letter(
    max_events: int = 100,
    *,
    sink_filter: str | None = None,
    tenant_id: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Replay redacted events from the dead-letter JSONL back to their failed sink.

    Crash-safe: only removes entries from the DLQ after dispatch/flush succeeds,
    re-reading the DLQ under flock so concurrent appends are never lost.
    """
    if isinstance(max_events, bool) or not isinstance(max_events, int):
        raise ValueError("max_events must be an integer")
    clamped_max = max(1, min(max_events, 10_000))
    if sink_filter is not None and not isinstance(sink_filter, str):
        raise ValueError("sink_filter must be a string")
    if tenant_id is not None and (not isinstance(tenant_id, str) or not tenant_id.strip()):
        raise ValueError("tenant_id must be a non-empty string")
    if not isinstance(dry_run, bool):
        raise ValueError("dry_run must be a boolean")
    norm_filter = sink_filter.strip() if isinstance(sink_filter, str) and sink_filter.strip() else None
    norm_tenant = tenant_id.strip() if tenant_id is not None else None

    dead_letter_path = resolve_dead_letter_path()
    if not dead_letter_path.exists():
        return {"replayed": 0, "remaining": 0, "skipped": 0, "dry_run": bool(dry_run)}

    lock_path = get_jsonl_lock_path(dead_letter_path)
    skipped = 0
    remaining_estimate = 0
    selected: list[tuple[str, str | None, dict[str, Any]]] = []

    with _DEAD_LETTER_LOCK:
        lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            with open(dead_letter_path, "r", encoding="utf-8") as fh:
                lines = fh.readlines()
            for raw_line in lines:
                line = raw_line.strip()
                if not line:
                    continue
                if len(selected) >= clamped_max:
                    remaining_estimate += 1
                    continue
                try:
                    entry = json.loads(line)
                except (TypeError, ValueError):
                    skipped += 1
                    remaining_estimate += 1
                    continue
                if not isinstance(entry, dict) or not isinstance(entry.get("event"), dict):
                    skipped += 1
                    remaining_estimate += 1
                    continue
                if norm_filter and entry.get("sink") != norm_filter:
                    remaining_estimate += 1
                    continue
                if norm_tenant is not None:
                    ev_tenant = str(entry["event"].get("tenant_id") or "default").strip() or "default"
                    if ev_tenant != norm_tenant:
                        remaining_estimate += 1
                        continue
                sink_name = str(entry["sink"]) if entry.get("sink") is not None else None
                selected.append((line, sink_name, redact_event(entry["event"])))
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(lock_fd)
            except OSError:
                pass

    if dry_run:
        return {
            "replayed": len(selected),
            "remaining": remaining_estimate + len(selected),
            "skipped": skipped,
            "dry_run": True,
        }

    succeeded_lines: Counter[str] = Counter()
    replayed = 0
    for raw_line, sink_name, safe_ev in selected:
        if _dispatch_replay_entry(safe_ev, sink_name):
            succeeded_lines[raw_line] += 1
            replayed += 1

    remaining_count = remaining_estimate + (len(selected) - replayed)
    if succeeded_lines:
        with _DEAD_LETTER_LOCK:
            lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
                with open(dead_letter_path, "r", encoding="utf-8") as fh:
                    current_lines = fh.readlines()
                to_drop = Counter(succeeded_lines)
                kept_lines: list[str] = []
                for raw_line in current_lines:
                    line = raw_line.strip()
                    if not line:
                        continue
                    if to_drop.get(line, 0) > 0:
                        to_drop[line] -= 1
                        continue
                    kept_lines.append(line)
                tmp_path = dead_letter_path.with_name(f".{dead_letter_path.name}.replay.tmp")
                fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as out_fh:
                    if kept_lines:
                        out_fh.write("\n".join(kept_lines) + "\n")
                    out_fh.flush()
                    os.fsync(out_fh.fileno())
                os.replace(str(tmp_path), str(dead_letter_path))
                remaining_count = len(kept_lines)
            finally:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    os.close(lock_fd)
                except OSError:
                    pass

    return {
        "replayed": replayed,
        "remaining": remaining_count,
        "skipped": skipped,
        "dry_run": False,
    }


def _load_http_sink_config() -> Optional[dict]:
    """Read ``[audit.sinks.http]`` from memory.toml. Returns None if unset."""
    try:
        from infra.config import _deep_get, _read_toml, _resolve_toml_path

        toml = _read_toml(_resolve_toml_path())
        cfg = _deep_get(toml, "audit.sinks.http")
        if isinstance(cfg, dict) and cfg.get("url"):
            return cfg
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("audit sink http config load failed: %s", exc)
    return None


def _build_sinks() -> list[AuditSink]:
    """Construct the configured sink list. File + Prom are always on; HTTP
    is added only when ``[audit.sinks.http].url`` is present."""
    from infra.audit_sink_file import FileAuditSink
    from infra.audit_sink_prom import PrometheusAuditSink

    sinks: list[AuditSink] = [FileAuditSink(), PrometheusAuditSink()]
    http_cfg = _load_http_sink_config()
    if http_cfg:
        from infra.audit_sink_http import HttpAuditSink

        sinks.append(HttpAuditSink(http_cfg))
    return sinks


def _get_sinks() -> list[AuditSink]:
    global _SINKS
    if _SINKS is None:
        with _SINKS_LOCK:
            if _SINKS is None:
                try:
                    _SINKS = _build_sinks()
                except Exception as exc:  # pragma: no cover - defensive
                    logger.exception("failed to build audit sinks: %s", exc)
                    _SINKS = []
    return _SINKS


def _get_slow_worker(sink: AuditSink) -> _IsolatedSinkWorker:
    key = id(sink)
    with _SINKS_LOCK:
        worker = _SLOW_WORKERS.get(key)
        if worker is None or worker.sink is not sink:
            worker = _IsolatedSinkWorker(sink)
            _SLOW_WORKERS[key] = worker
        return worker


def _shutdown_dispatch_thread() -> None:
    _SINK_SHUTDOWN.set()
    if _SINK_THREAD is not None:
        _SINK_THREAD.join(timeout=2.0)
    with _SINKS_LOCK:
        workers = list(_SLOW_WORKERS.values())
    for w in workers:
        w.shutdown(timeout=1.0)


def _ensure_dispatch_thread() -> None:
    global _SINK_THREAD, _ATEXIT_REGISTERED
    with _SINK_LOCK:
        if not _ATEXIT_REGISTERED:
            atexit.register(_shutdown_dispatch_thread)
            _ATEXIT_REGISTERED = True
        if _SINK_THREAD is not None and _SINK_THREAD.is_alive():
            return
        _SINK_SHUTDOWN.clear()
        _SINK_THREAD = threading.Thread(
            target=_dispatch_loop,
            name="audit-sink-dispatch",
            daemon=True,
        )
        _SINK_THREAD.start()


def _deliver_one_event(event: dict) -> None:
    redacted = redact_event(event)
    for sink in _get_sinks():
        if _is_slow_sink(sink):
            _get_slow_worker(sink).submit(redacted)
            continue
        try:
            sink.emit(redacted)
        except Exception as exc:
            _inc_sink_drop("sink_emit_error", 1)
            logger.warning(
                "audit sink %s.emit failed: %s",
                type(sink).__name__,
                exc,
            )
            record_dead_letter(
                redacted,
                str(exc),
                type(sink).__name__,
            )


def _dispatch_loop() -> None:
    while not _SINK_SHUTDOWN.is_set():
        try:
            event = _SINK_QUEUE.get(timeout=AUDIT_SINK_FLUSH_INTERVAL_S)
        except queue.Empty:
            continue
        _deliver_one_event(event)
    # Drain remaining events on shutdown (bounded).
    deadline = _time.monotonic() + 1.5
    while _time.monotonic() < deadline:
        try:
            event = _SINK_QUEUE.get_nowait()
        except queue.Empty:
            break
        _deliver_one_event(event)


def dispatch_to_sinks(event: dict) -> None:
    """Fire-and-forget fan-out to all configured sinks.

    Never blocks and never raises: if the bounded queue is full the event is
    incremented in drop counters and written REDACTED to the dead-letter log.
    """
    _ensure_dispatch_thread()
    try:
        _SINK_QUEUE.put_nowait(event)
    except queue.Full:
        _inc_sink_drop("dispatch_queue_full", 1)
        logger.warning(
            "audit sink queue full (%d entries), dead-lettering event for %s",
            _SINK_QUEUE.qsize(),
            event.get("tool"),
        )
        record_dead_letter(redact_event(event), "dispatch queue full", "dispatch-queue")


def flush_sinks(timeout: float = 5.0) -> None:
    """Best-effort flush of every configured sink."""
    deadline = _time.time() + timeout
    while not _SINK_QUEUE.empty() and _time.time() < deadline:
        _time.sleep(0.01)
    with _SINKS_LOCK:
        workers = list(_SLOW_WORKERS.values())
    for w in workers:
        w.flush(timeout=max(0.1, min(1.0, deadline - _time.time())))
    for sink in _get_sinks():
        if _is_slow_sink(sink):
            continue
        try:
            sink.flush()
        except Exception as exc:
            logger.warning("audit sink %s.flush failed: %s", type(sink).__name__, exc)
        remaining = deadline - _time.time()
        if remaining > 0:
            _time.sleep(min(0.02, remaining))


def reload_sinks() -> None:
    """Forget the cached sink list so config changes take effect on next use."""
    global _SINKS
    with _SINKS_LOCK:
        workers = list(_SLOW_WORKERS.values())
        _SLOW_WORKERS.clear()
        _SINKS = None
    for w in workers:
        w.shutdown(timeout=0.5)


__all__ = [
    "AuditSink",
    "REDACTED_MASK",
    "redact_audit_value",
    "redact_event",
    "record_dead_letter",
    "get_jsonl_lock_path",
    "replay_audit_dead_letter",
    "resolve_dead_letter_path",
    "get_sink_drop_metrics",
    "dispatch_to_sinks",
    "flush_sinks",
    "reload_sinks",
    "AUDIT_SINK_QUEUE_MAXSIZE",
]
