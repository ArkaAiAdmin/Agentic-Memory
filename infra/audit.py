"""Sprint 4 / P0 #4: tool-call audit log infrastructure.

Append-only logging of every MCP tool invocation. Writers are
fire-and-forget from the tool wrapper (``enqueue_audit``) and a
single background thread batches INSERTs into ``memory_audit_log``
on the call's DB.

Design notes:
  * Per-DB ``memory_audit_log`` (created by ``_migrate_memory_audit_log``
    in memory_common.py). Local and global DBs each have their own.
  * Writer thread groups queued rows by ``db_path`` so each batch
    INSERTs to one DB at a time. This avoids opening the same DB from
    two threads in parallel (SQLite serializes writes per connection
    anyway, but explicit is better).
  * Bounded queue (10000 entries) so a runaway call site can't OOM
    the process. Drops are logged at DEBUG; the main thread never
    blocks on enqueue.
  * Graceful shutdown via atexit + a public ``flush_audit(timeout)``
    helper for tests / final gates.
  * No-op fallback: if ``open_db`` raises (e.g. read-only path), the
    row is logged at DEBUG and dropped. Audit must never break a tool
    call.
"""

from __future__ import annotations

import logging
from collections import deque

import atexit
import fcntl
import gzip
import json
import os
import queue
import shutil
import stat
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional

__all__ = [
    "enqueue_audit",
    "flush_audit",
    "audit",
    "compress_rotated_audit_sinks",
    "is_audit_thread_alive",
    "audit_queue_size",
    "reset_audit_state_for_tests",
    "AUDIT_QUEUE_MAXSIZE",
    "AUDIT_FLUSH_INTERVAL_S",
    "AUDIT_BATCH_MAX_ROWS",
]

# Bounded queue; a burst of 10k tool calls is enough headroom for any
# realistic workload without risking OOM if something goes wrong.
AUDIT_QUEUE_MAXSIZE = 10_000

# How often the writer thread wakes up to drain the queue.
AUDIT_FLUSH_INTERVAL_S = 0.1

# Per-flush cap. A larger batch means fewer transactions but bigger
# memory pressure. 1000 rows × ~500 bytes/row = 500KB peak, which is
# fine.
AUDIT_BATCH_MAX_ROWS = 1_000

_AUDIT_QUEUE: "queue.Queue[dict]" = queue.Queue(maxsize=AUDIT_QUEUE_MAXSIZE)
_AUDIT_SHUTDOWN = threading.Event()
_AUDIT_THREAD: Optional[threading.Thread] = None
_AUDIT_LOCK = threading.Lock()
logger = logging.getLogger(__name__)

# --- OWASP A09-001: secret redaction for audit args -----------------------
# Centralized in infra/audit_sink so the local log AND external sinks share
# one redaction implementation. Re-exported here to keep call-site imports
# stable.
from infra.audit_sink import redact_audit_value

# Backwards-compatible alias (kept so any in-repo caller still works).
_redact_args = redact_audit_value

# ---------------------------------------------------------------------------
# Identity resolution for audit rows
# ---------------------------------------------------------------------------
# The AgentContext dataclass (agent_context.py) stores the per-thread agent
# identity but does not carry a ``principal_id`` attribute directly — the
# canonical identity field is ``agent_id``.  Both are equivalent in the
# current codebase (RBAC uses agent_id as the principal id), so we resolve
# whichever is available and use it for both ``principal_id`` and
# ``tenant_id`` when the caller does not supply them explicitly.


_AGENT_PRINCIPAL_CACHE: dict[tuple[str | None, str | None], tuple[str | None, str | None]] = {}


def _resolve_audit_principal_and_tenant(db_path: str | None = None) -> tuple[str | None, str | None]:
    """Return ``(principal_id, tenant_id)`` from the current agent context.

    Falls back to ``(None, None)`` when no agent context is active (e.g.
    unauthenticated or direct-Python callers).
    """
    principal_id: str | None = None
    needs_db_tenant = False
    try:
        from agent_context import get_agent

        ctx = get_agent()
        explicit_principal = getattr(ctx, "principal_id", None)
        principal_id = explicit_principal or getattr(ctx, "agent_id", None)
        # Only resolve tenant from the DB for a real principal/agent
        # identity. The fallback ``agent_id="default"`` (no auth context,
        # e.g. a pre-push hook or direct-Python caller) maps to the default
        # tenant unconditionally — a DB round trip here would open the main
        # DB through the write queue (15s session timeout) on every cold
        # process for zero information.
        needs_db_tenant = bool(principal_id) and (
            explicit_principal is not None or principal_id != "default"
        )
    except (ImportError, Exception):
        pass

    cache_key = (principal_id, db_path)
    cached = _AGENT_PRINCIPAL_CACHE.get(cache_key)
    if cached is not None:
        return cached

    tenant_id: str | None = None
    if principal_id and needs_db_tenant:
        try:
            from infra.authorizer import resolve_tenant_for_principal

            tenant_id = resolve_tenant_for_principal(principal_id, db_path=db_path)
        except Exception:
            tenant_id = principal_id
    elif principal_id == "default":
        tenant_id = "default"
    result = (principal_id, tenant_id)
    _AGENT_PRINCIPAL_CACHE[cache_key] = result
    return result


# Pending counter — incremented on enqueue, decremented after the
# writer thread has finished processing (INSERT or drop). Lets
# ``flush_audit`` block until the writer is genuinely idle, not just
# until the queue is empty (a row pulled from the queue is still
# "pending" until its INSERT completes).
_PENDING = 0
_AUDIT_GENERATION = 0
_PENDING_COND = threading.Condition(threading.Lock())
_RETRY_DEQUE: deque[tuple[float, dict[str, Any]]] = deque()
_RETRY_LOCK = threading.Lock()
_AUDIT_RETRY_BACKOFF_S = (0.1, 0.2, 0.4)


def reset_audit_state_for_tests() -> None:
    """Drain queued/retrying rows, clear caches, and bump generation for tests."""
    while True:
        try:
            _AUDIT_QUEUE.get_nowait()
        except queue.Empty:
            break
    with _RETRY_LOCK:
        _RETRY_DEQUE.clear()
    _AGENT_PRINCIPAL_CACHE.clear()
    with _PENDING_COND:
        global _PENDING, _AUDIT_GENERATION
        _AUDIT_GENERATION += 1
        _PENDING = 0
        _PENDING_COND.notify_all()


def _ensure_audit_thread() -> None:
    """Start the background writer thread (idempotent).

    Called lazily from ``enqueue_audit`` so importing this module has
    zero side effects (no threads started, no atexit registered) until
    a tool actually wants to log.
    """
    global _AUDIT_THREAD
    with _AUDIT_LOCK:
        if _AUDIT_THREAD is not None and _AUDIT_THREAD.is_alive():
            return
        _AUDIT_SHUTDOWN.clear()
        _AUDIT_THREAD = threading.Thread(
            target=_audit_writer_loop,
            name="memory-audit-writer",
            daemon=True,
        )
        _AUDIT_THREAD.start()
        atexit.register(_shutdown_audit_thread)


def _audit_writer_loop() -> None:
    """Background loop: drain the queue, group by db_path, write batches.

    Loops until ``_AUDIT_SHUTDOWN`` is set. On shutdown, drains the
    queue one last time and exits. The whole iteration is wrapped in
    a try/except so a single malformed row or transient DB error can
    never kill the thread — losing one batch is acceptable, losing
    the whole audit pipeline is not.
    """
    while not _AUDIT_SHUTDOWN.is_set():
        rows: list[Any] = []
        current_rows: list[Any] = []
        gen: int | None = None
        marked = False
        try:
            rows = _drain_due_retries(max_rows=AUDIT_BATCH_MAX_ROWS)
            remaining_cap = AUDIT_BATCH_MAX_ROWS - len(rows)
            if remaining_cap > 0:
                rows.extend(
                    _drain_queue(
                        max_rows=remaining_cap,
                        timeout=0.0 if rows else AUDIT_FLUSH_INTERVAL_S,
                    )
                )
            if rows:
                with _PENDING_COND:
                    gen = _AUDIT_GENERATION
                current_rows = [
                    r for r in rows if r.get("_gen") is None or r.get("_gen") == gen
                ]
                if current_rows:
                    written = _flush_audit_rows(current_rows, generation=gen)
                    marked = True
                    _mark_rows_processed(written, generation=gen)
        except Exception as e:
            logger.exception("audit writer loop caught exception, will retry: %s", e)
            if current_rows and not marked:
                _mark_rows_processed(len(current_rows), generation=gen)
    # Final drain on shutdown
    final: list[Any] = []
    current_final: list[Any] = []
    gen = None
    marked = False
    try:
        final = _drain_due_retries(max_rows=AUDIT_BATCH_MAX_ROWS, force=True)
        remaining_cap = AUDIT_BATCH_MAX_ROWS - len(final)
        if remaining_cap > 0:
            final.extend(_drain_queue(max_rows=remaining_cap, timeout=0.0))
        if final:
            with _PENDING_COND:
                gen = _AUDIT_GENERATION
            current_final = [
                r for r in final if r.get("_gen") is None or r.get("_gen") == gen
            ]
            if current_final:
                written = _flush_audit_rows(current_final, generation=gen)
                marked = True
                _mark_rows_processed(written, generation=gen)
    except Exception as e:
        logger.exception("audit final-drain on shutdown failed: %s", e)
        if current_final and not marked:
            _mark_rows_processed(len(current_final), generation=gen)


def _mark_rows_processed(n: int, generation: int | None = None) -> None:
    """Decrement the pending counter (clamped >= 0) and notify any waiters."""
    with _PENDING_COND:
        global _PENDING
        if generation is not None and generation != _AUDIT_GENERATION:
            return
        _PENDING = max(0, _PENDING - n)
        _PENDING_COND.notify_all()


# Upper bound on retained (re-queued) audit rows. When the DB is
# persistently unavailable this caps memory growth; beyond it the
# oldest rows are dropped with an ERROR log — never silently.
_AUDIT_BACKLOG_MAX_ROWS = 50_000


def _drain_due_retries(max_rows: int, *, force: bool = False) -> list[dict[str, Any]]:
    """Pop up to ``max_rows`` retry entries whose backoff deadline has passed."""
    if max_rows <= 0:
        return []
    now = time.monotonic()
    ready: list[dict[str, Any]] = []
    deferred: list[tuple[float, dict[str, Any]]] = []
    with _RETRY_LOCK:
        while _RETRY_DEQUE and len(ready) < max_rows:
            ready_at, row = _RETRY_DEQUE.popleft()
            if force or ready_at <= now:
                ready.append(row)
            else:
                deferred.append((ready_at, row))
        for item in reversed(deferred):
            _RETRY_DEQUE.appendleft(item)
    return ready


def _requeue_audit_rows(rows: list, generation: int | None = None) -> None:
    """Stage failed rows in a non-blocking retry deque with capped backoff.

    Never calls blocking ``_AUDIT_QUEUE.put()`` from the sole consumer thread,
    preventing self-deadlock when the bounded queue is full.
    """
    if not rows:
        return
    with _PENDING_COND:
        global _PENDING
        if generation is not None and generation != _AUDIT_GENERATION:
            return
        active_rows = [
            r
            for r in rows
            if r.get("_gen") is None or r.get("_gen") == _AUDIT_GENERATION
        ]
        if not active_rows:
            return
        dropped = 0
        with _RETRY_LOCK:
            space = max(0, _AUDIT_BACKLOG_MAX_ROWS - len(_RETRY_DEQUE))
            overflow = max(0, len(active_rows) - space)
            if overflow:
                dropped = overflow
                logger.error("audit backlog overflow: dropping %d oldest rows", dropped)
                active_rows = active_rows[overflow:]
            now = time.monotonic()
            for row in active_rows:
                attempts = max(1, int(row.get("_retry_count", 1) or 1))
                delay = _AUDIT_RETRY_BACKOFF_S[
                    min(attempts - 1, len(_AUDIT_RETRY_BACKOFF_S) - 1)
                ]
                _RETRY_DEQUE.append((now + delay, row))
        if dropped:
            _PENDING = max(0, _PENDING - dropped)
            _PENDING_COND.notify_all()


def _drain_queue(max_rows: int, timeout: float) -> list:
    """Pull up to ``max_rows`` from the queue, blocking up to ``timeout``.

    Returns an empty list on timeout. Never raises ``queue.Empty``.
    """
    rows: list[Any] = []
    deadline = time.time() + timeout
    while len(rows) < max_rows:
        remaining = max(0.0, deadline - time.time())
        try:
            rows.append(_AUDIT_QUEUE.get(timeout=min(remaining, 0.05)))
        except queue.Empty:
            break
    return rows


# Maximum retries for transient SQLite errors before discarding a row so
# a permanently broken/deleted DB never strands ``_PENDING`` forever.
_AUDIT_MAX_RETRIES = 3
_PERMANENT_AUDIT_ERRORS = (
    "no such table",
    "readonly database",
    "not a database",
    "permission denied",
    "unable to open database",
    "unresolved forward-reference",
    "database disk image is malformed",
)


def _flush_audit_rows(rows: list, generation: int | None = None) -> int:
    """Group rows by db_path, open one connection per path, write a batch.

    Returns the number of rows processed (written or permanently discarded).
    Rows hitting transient DB/flock errors are staged in the retry deque
    (bounded backlog, capped backoff, retry cap) — audit data survives
    transient failures without deadlocking or stranding ``_PENDING`` forever.
    """
    # Local import to avoid circular dependency with memory_common.
    from infra._lazy_imports import open_db

    by_path: dict = {}
    for row in rows:
        by_path.setdefault(row["db_path"], []).append(row)
    written = 0
    failed: list = []
    succeeded_rows: list[dict[str, Any]] = []
    for db_path, batch in by_path.items():
        if not Path(db_path).exists():
            logger.debug("audit flush discarded for missing db %s (%d rows)", db_path, len(batch))
            written += len(batch)
            continue
        try:
            with open_db(Path(db_path), timeout=5.0) as conn:
                with conn:
                    conn.executemany(
                        "INSERT INTO memory_audit_log "
                        "(ts, tool, args, results_count, top1_id, "
                        "latency_ms, error, request_id, principal_id, tenant_id) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        [
                            (
                                r["ts"],
                                r["tool"],
                                r["args"],
                                r["results_count"],
                                r["top1_id"],
                                r["latency_ms"],
                                r["error"],
                                r["request_id"],
                                r["principal_id"],
                                r.get("tenant_id"),
                            )
                            for r in batch
                        ],
                    )
            written += len(batch)
            succeeded_rows.extend(batch)
        except Exception as e:
            err_lower = str(e).lower()
            is_permanent = (
                not Path(db_path).exists()
                or any(tok in err_lower for tok in _PERMANENT_AUDIT_ERRORS)
            )
            if is_permanent:
                logger.debug("audit flush discarded for %s (%d rows): %s", db_path, len(batch), e)
                written += len(batch)
            else:
                retryable = []
                for r in batch:
                    attempts = r.get("_retry_count", 0) + 1
                    if attempts > _AUDIT_MAX_RETRIES:
                        written += 1
                    else:
                        r["_retry_count"] = attempts
                        retryable.append(r)
                if retryable:
                    logger.warning(
                        "audit flush failed for %s (%d rows retained for retry, not dropped): %s",
                        db_path,
                        len(retryable),
                        e,
                    )
                    failed.extend(retryable)
                if len(retryable) < len(batch):
                    logger.warning(
                        "audit flush dropped %d rows for %s after %d retries: %s",
                        len(batch) - len(retryable),
                        db_path,
                        _AUDIT_MAX_RETRIES,
                        e,
                    )
    if failed:
        _requeue_audit_rows(failed, generation=generation)

    # Phase 5: real-time MCP call metering — meter ONLY rows that committed
    # successfully so failed/retried/discarded rows are never double-counted.
    if succeeded_rows:
        mcp_by_db: dict[str, int] = {}
        for r in succeeded_rows:
            if r.get("tool", "").startswith("memory_"):
                src = r.get("db_path")
                if src:
                    mcp_by_db[src] = mcp_by_db.get(src, 0) + 1
        for src_db, count in mcp_by_db.items():
            _try_increment_cloud_usage(count, src_db)
    return written


def _is_temp_or_test_db(source_db: str | None) -> bool:
    """Return True when source_db belongs to a test run or temporary directory."""
    if not source_db:
        return True
    if "PYTEST_CURRENT_TEST" in os.environ:
        return True
    try:
        resolved = str(Path(source_db).resolve())
    except OSError:
        return True
    temp_roots = [tempfile.gettempdir(), "/tmp", "/private/tmp", "/var/folders"]
    for root in temp_roots:
        try:
            resolved_root = str(Path(root).resolve())
        except OSError:
            resolved_root = root
        if resolved.startswith(resolved_root + os.sep) or resolved.startswith(root + os.sep):
            return True
    return False


def _try_increment_cloud_usage(mcp_calls: int, source_db: str | None = None) -> None:
    """Best-effort increment of cloud usage for the matching deployment only.

    Fire-and-forget, never raises. Never touches live ``memory/cloud_state.db``
    from temp/test DB paths (Hard Rule 8) and never falls back to broadcasting
    usage increments across unrelated deployments.
    """
    if mcp_calls <= 0 or source_db is None or _is_temp_or_test_db(source_db):
        return
    try:
        from pathlib import Path as _P
        mem_dir = _P(__file__).resolve().parent.parent / "memory"
        cloud_db = mem_dir / "cloud_state.db"
        if not cloud_db.exists():
            return
        from infra_cloud.store import CloudStateStore
        store = CloudStateStore(cloud_db)
        src_resolved = _P(source_db).resolve()
        for dep in store.list_deployments():
            dep_db = dep.get("db_path", "")
            if dep_db and _P(dep_db).resolve() == src_resolved:
                store.increment_usage(dep["deployment_id"], mcp_calls=mcp_calls)
                break
    except Exception:
        pass  # metering must never break the audit pipeline


def _shutdown_audit_thread() -> None:
    """Set the shutdown flag and wait for the thread to drain + exit.

    Bounded timeout (2s) so a hung thread can't block interpreter
    shutdown forever. Any rows still in the queue at that point are
    lost — the alternative is hanging the process, which is worse.
    """
    _AUDIT_SHUTDOWN.set()
    if _AUDIT_THREAD is not None:
        _AUDIT_THREAD.join(timeout=2.0)


def enqueue_audit(
    db_path: str,
    tool: str,
    args: Any,
    *,
    results_count: Optional[int] = None,
    top1_id: Optional[str] = None,
    latency_ms: float = 0.0,
    error: Optional[str] = None,
    request_id: Optional[str] = None,
    principal_id: Optional[str] = None,
) -> None:
    """Fire-and-forget audit row. Never blocks, never raises.

    Args:
        db_path: Absolute path to the SQLite DB the call was made
            against. Used to route the row to the correct
            ``memory_audit_log`` table.
        tool: MCP tool name (e.g. ``"memory_search"``).
        args: Argument payload — anything JSON-serializable. Fall
            back to ``repr()`` on serialization failure.
        results_count: Number of results returned, or -1 for tools
            that don't produce a count. None = unknown.
        top1_id: ID of the top-ranked result (search tools only).
        latency_ms: Wall-clock latency of the tool call.
        error: Error message string if the call failed. None on
            success.
        request_id: Optional correlation id for distributed tracing.
        principal_id: Identity of the caller.  When ``None``, the
            current agent context is consulted automatically, so
            callers that drive tools via the agent loop do not
            need to pass this explicitly.

    Note:
        Safe to call from any thread. If the queue is full the row is
        silently dropped (DEBUG log) — losing one audit row is
        acceptable, blocking the tool call is not.
    """
    _ensure_audit_thread()
    # OWASP A09-001: redact secrets from args before serializing them into
    # the audit log so plaintext credentials never hit memory_audit_log.
    from infra.pii import redact_payload

    redacted_args = redact_payload(_redact_args(args))
    try:
        args_json = json.dumps(redacted_args, default=str) if redacted_args is not None else None
    except (TypeError, ValueError):
        args_json = repr(redacted_args)
    safe_error = redact_payload(error) if error is not None else None
    # Resolve caller identity: explicit kwarg wins, otherwise fall back to
    # the current agent context (same logic as _resolve_principal_for_audit
    # in infra.infrastructure so the with_audit decorator and direct calls
    # stay consistent).
    tenant_id = None
    if principal_id is None:
        principal_id, tenant_id = _resolve_audit_principal_and_tenant(db_path=db_path)
    row = {
        "ts": time.time(),
        "tool": tool,
        "args": args_json,
        "results_count": results_count,
        "top1_id": top1_id,
        "latency_ms": float(latency_ms),
        "error": safe_error,
        "request_id": request_id,
        "principal_id": principal_id,
        "tenant_id": tenant_id,
        "db_path": db_path,
    }
    global _PENDING
    with _PENDING_COND:
        gen = _AUDIT_GENERATION
        _PENDING += 1
    row["_gen"] = gen
    try:
        _AUDIT_QUEUE.put_nowait(row)
    except queue.Full:
        with _PENDING_COND:
            if gen == _AUDIT_GENERATION:
                _PENDING = max(0, _PENDING - 1)
            _PENDING_COND.notify_all()
        logger.debug(
            "audit queue full (%d entries), dropping row for %s",
            _AUDIT_QUEUE.qsize(),
            tool,
        )
    # Phase 3: fan the event out to configured sinks (file / prom / http).
    # Fire-and-forget + bounded queue — never blocks the tool call and never
    # raises into the caller. The local memory_audit_log write above remains
    # the source of truth.
    try:
        from infra.audit_sink import dispatch_to_sinks

        dispatch_to_sinks(row)
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("audit sink dispatch skipped: %s", exc)


def flush_audit(timeout: float = 5.0) -> bool:
    """Block until all enqueued rows have been processed, or timeout.

    Waits on the pending counter (incremented on enqueue, decremented
    after the writer finishes the INSERT or drops the row). Returns
    True if the counter reached 0 within ``timeout``, False otherwise.

    Intended for tests and the final-gate perf check. The writer
    thread is the only consumer of the queue, so when ``_PENDING==0``
    every row that was ever enqueued is either persisted to the DB
    or has been dropped (queue full).
    """
    deadline = time.time() + timeout
    with _PENDING_COND:
        while _PENDING > 0:
            remaining = deadline - time.time()
            if remaining <= 0:
                return False
            _PENDING_COND.wait(timeout=remaining)
    return True


def is_audit_thread_alive() -> bool:
    """Whether the writer thread is currently running. Test-only."""
    return _AUDIT_THREAD is not None and _AUDIT_THREAD.is_alive()


def audit_queue_size() -> int:
    """Current depth of the audit queue. Test-only."""
    return _AUDIT_QUEUE.qsize()


def _audit_lock_path(base_dir: Path) -> Path:
    return base_dir / "audit_sink.jsonl.lock"


def _open_audit_lock(lock_path: Path) -> int:
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.fchmod(fd, 0o600)
    except OSError:
        pass
    return fd


def _non_clobbering_gz_path(candidate: Path, src_stat: os.stat_result) -> Path:
    base_gz = candidate.with_name(candidate.name + ".gz")
    if not base_gz.exists():
        return base_gz
    ts_ms = int(time.time() * 1000)
    target = candidate.with_name(f"{candidate.name}.{ts_ms}-{src_stat.st_ino}.gz")
    seq = 1
    while target.exists():
        target = candidate.with_name(f"{candidate.name}.{ts_ms}-{src_stat.st_ino}-{seq}.gz")
        seq += 1
    return target


def compress_rotated_audit_sinks(
    target_dir: Optional[Path] = None,
    *,
    dry_run: bool = False,
    max_archives: int = 20,
) -> dict[str, Any]:
    """Gzip-compress rotated ``audit_sink.jsonl.{1,2,...}`` archives (F-046).

    Coordinates with ``FileAuditSink._rotate()`` via a shared ``flock``,
    rejects symlinks, writes temp files with owner-only permissions via
    ``NamedTemporaryFile`` + ``fsync``, verifies the decompressed byte length
    and source ``(st_dev, st_ino)`` before replacing/unlinking, and chooses
    non-clobbering archive names so prior ``.gz`` history is never overwritten.
    """
    if target_dir is None:
        from infra.infrastructure import resolve_active_memory_dir

        target_dir = resolve_active_memory_dir()
    base_dir = Path(target_dir)
    compressed: list[str] = []
    bytes_before = 0
    bytes_after = 0
    errors: list[str] = []
    if not base_dir.exists():
        return {
            "compressed": compressed,
            "bytes_before": 0,
            "bytes_after": 0,
            "errors": errors,
        }

    lock_fd: Optional[int] = None
    try:
        if not dry_run:
            lock_fd = _open_audit_lock(_audit_lock_path(base_dir))
            fcntl.flock(lock_fd, fcntl.LOCK_EX)

        for candidate in sorted(base_dir.glob("audit_sink.jsonl.*")):
            if candidate.name.endswith((".gz", ".tmp", ".lock")):
                continue
            suffix = candidate.name[len("audit_sink.jsonl."):]
            if not suffix.isdigit():
                continue
            try:
                src_stat = os.lstat(candidate)
            except OSError as exc:
                errors.append(f"{candidate.name}: {exc}")
                continue
            if stat.S_ISLNK(src_stat.st_mode) or not stat.S_ISREG(src_stat.st_mode):
                errors.append(f"{candidate.name}: refusing non-regular or symlink file")
                continue

            src_size = src_stat.st_size
            gz_path = _non_clobbering_gz_path(candidate, src_stat)
            if dry_run:
                compressed.append(gz_path.name)
                bytes_before += src_size
                continue

            tmp_path: Optional[Path] = None
            try:
                src_mode = (src_stat.st_mode & 0o600) or 0o600
                open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                src_fd = os.open(str(candidate), open_flags)
                fd_stat = os.fstat(src_fd)
                if (fd_stat.st_dev, fd_stat.st_ino) != (src_stat.st_dev, src_stat.st_ino):
                    os.close(src_fd)
                    continue

                tmp_fh = tempfile.NamedTemporaryFile(
                    dir=str(base_dir),
                    prefix=f".{candidate.name}.",
                    suffix=".gz.tmp",
                    delete=False,
                )
                tmp_path = Path(tmp_fh.name)
                os.fchmod(tmp_fh.fileno(), src_mode)
                with os.fdopen(src_fd, "rb") as src_fh, tmp_fh as raw_fh:
                    with gzip.GzipFile(filename="", mode="wb", compresslevel=6, fileobj=raw_fh) as dst_fh:
                        shutil.copyfileobj(src_fh, dst_fh, length=1024 * 1024)
                    raw_fh.flush()
                    os.fsync(raw_fh.fileno())

                # Verify decompressed byte count matches before deleting source.
                verified_bytes = 0
                with gzip.open(tmp_path, "rb") as check_fh:
                    while True:
                        chunk = check_fh.read(1024 * 1024)
                        if not chunk:
                            break
                        verified_bytes += len(chunk)
                if verified_bytes != src_size:
                    raise IOError(
                        f"gzip size mismatch for {candidate.name}: expected {src_size}, got {verified_bytes}"
                    )

                # Confirm candidate still refers to the exact file we compressed.
                cur_stat = os.lstat(candidate)
                if stat.S_ISLNK(cur_stat.st_mode) or (cur_stat.st_dev, cur_stat.st_ino) != (
                    src_stat.st_dev,
                    src_stat.st_ino,
                ):
                    raise IOError(f"source changed concurrently during compression: {candidate.name}")

                # Re-check target right before replace so no existing archive is clobbered.
                if gz_path.exists():
                    gz_path = _non_clobbering_gz_path(candidate, src_stat)
                os.replace(str(tmp_path), str(gz_path))
                tmp_path = None
                gz_size = gz_path.stat().st_size

                # Best-effort directory fsync for rename durability.
                try:
                    dir_fd = os.open(str(base_dir), os.O_RDONLY)
                    try:
                        os.fsync(dir_fd)
                    finally:
                        os.close(dir_fd)
                except OSError:
                    pass

                # Final inode verification immediately before unlink.
                unlink_stat = os.lstat(candidate)
                if not stat.S_ISLNK(unlink_stat.st_mode) and (
                    unlink_stat.st_dev,
                    unlink_stat.st_ino,
                ) == (src_stat.st_dev, src_stat.st_ino):
                    candidate.unlink()
                compressed.append(gz_path.name)
                bytes_before += src_size
                bytes_after += gz_size
            except Exception as exc:
                errors.append(f"{candidate.name}: {exc}")
                if tmp_path is not None:
                    try:
                        tmp_path.unlink(missing_ok=True)
                    except OSError:
                        pass

        # Bounded retention for overflow timestamped .gz archives.
        if not dry_run and max_archives > 0:
            gz_archives = sorted(
                (p for p in base_dir.glob("audit_sink.jsonl.*.gz") if p.is_file() and not p.is_symlink()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for old_gz in gz_archives[max_archives:]:
                try:
                    old_gz.unlink(missing_ok=True)
                except OSError:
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

    return {
        "compressed": compressed,
        "bytes_before": bytes_before,
        "bytes_after": bytes_after,
        "errors": errors,
    }


@contextmanager
def audit(
    tool: str,
    *,
    args: Any = None,
    db_path: str,
    request_id: Optional[str] = None,
    principal_id: Optional[str] = None,
) -> Iterator[dict]:
    """Context manager that records an audit row on exit.

    Wall-clock latency is measured from entry to exit. Exceptions
    inside the ``with`` block are captured into the ``error`` column
    of the audit row AND re-raised — audit never swallows real errors.

    The yielded ``ctx`` dict is for the caller to fill in optional
    fields (results_count, top1_id, request_id, etc.). Any keys
    present at exit are forwarded to ``enqueue_audit``.

    Usage::

        with audit("memory_search", args={"q": q, "limit": 5},
                   db_path=str(db_path)) as ctx:
            rows = search(...)
            ctx["results_count"] = len(rows)
            ctx["top1_id"] = rows[0]["id"] if rows else None

    Args:
        tool: MCP tool name.
        args: Argument payload (will be JSON-serialized).
        db_path: Absolute path to the SQLite DB the call hit. The
            writer routes the row to ``memory_audit_log`` in that DB.
        request_id: Optional correlation id for distributed tracing.

    Yields:
        A dict the caller can mutate; values are forwarded to the
        audit row on exit.
    """
    start = time.time()
    ctx: dict = {"request_id": request_id}
    error: Optional[str] = None
    try:
        yield ctx
    except BaseException as e:
        # Use repr to keep one-line, never lossy. Truncate very long
        # error strings so the row doesn't blow up the DB.
        logger.warning("audit failed: %s", e)
        error = repr(e)
        if len(error) > 2000:
            error = error[:2000] + "...<truncated>"
        raise
    finally:
        latency_ms = (time.time() - start) * 1000.0
        # Pull any caller-set fields off ctx; fall back to None.
        enqueue_audit(
            db_path=db_path,
            tool=tool,
            args=args,
            results_count=ctx.get("results_count"),
            top1_id=ctx.get("top1_id"),
            latency_ms=latency_ms,
            error=error,
            request_id=ctx.get("request_id"),
            principal_id=principal_id,
        )
