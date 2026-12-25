"""Per-DB-path flock wrapper for cross-process write safety.

Belt-and-suspenders layer above SQLite's WAL + busy_timeout.  When
enabled (the default since 2026-06-22 follow-up), every
``db_path_flock()`` context acquire+releases a per-DB-path ``flock``
that serialises writes across processes at the application layer.

When to use this
----------------

This wrapper is enabled by default (``MEMORY_DB_FLOCK=1``).  The
default install should be safe; the only reason to disable it
(``MEMORY_DB_FLOCK=0``) is to debug a suspected flock-related
issue or to opt out of the cross-process safety net for an exotic
deployment that handles serialisation elsewhere.

Why it's enabled by default
---------------------------

The default install has multiple processes that write to the same
DB (the opencode session, ``auto_save.py daemon``,
``background_worker``, and 25+ cron scripts).  Without this
wrapper, safety relies entirely on SQLite's WAL + busy_timeout
(see ``eval/test_cross_process_safety.py`` for the proof that
this works).  The flock wrapper is an explicit, application-level
serialisation that catches any path that bypasses SQLite's
busy_timeout (e.g., a third-party SQLite extension that ignores
the PRAGMA).

How it integrates with the rest of the system
---------------------------------------------

``open_db()`` in ``db.py`` automatically wraps each connection in
a ``db_path_flock()`` block.  Every caller of
``connection_pool.get()`` (35+ call sites) is therefore protected
without per-caller changes.  The ``safe_close_db()`` path goes
through ``open_db``'s context manager, so the lock is released
on close.

Design
------

* **Per-call, not per-process.**  Earlier versions of this module
  held the flock for the process's lifetime, which would have
  blocked every cron job for the duration of the opencode
  session.  The current design acquires on ``__enter__`` and
  releases on ``__exit__``.

* **Re-entrant per owning thread.**  ``FlockLockManager`` tracks the
  owning thread id and recursion depth per lock name so nested
  ``db_path_flock`` calls on the same thread (or a synchronously
  delegated ``SQLiteWriteQueueThread`` pair) succeed without blocking,
  while unrelated sibling threads remain strictly excluded.

* **File descriptor cached.**  Opening the lock file on every
  acquire is wasteful; the fd is cached per-DB-path for the
  process's lifetime.  The cache is keyed by ``str(path)`` so
  each unique DB path has at most one open fd.

* **Default ON.**  ``MEMORY_DB_FLOCK=0`` to disable.  ``=1``,
  ``=true``, ``=yes`` to enable (the default).

Usage
-----

The wrapper is automatic — every ``open_db()`` call is protected.
Manual opt-in::

    from infra.db_path_flock import db_path_flock

    with db_path_flock(db_path):
        # Critical section.
        ...

Opt-out (rare)::

    from infra.db_path_flock import is_db_path_flock_enabled
    if not is_db_path_flock_enabled():
        # Default-install path; flock is on.  Tests or debug only.
        ...
"""

from __future__ import annotations

import logging

__all__ = [
    "acquire_db_path_flock",
    "release_db_path_flock",
    "db_path_flock",
    "delegated_flock_owner",
    "is_db_path_flock_enabled",
    "reset_db_path_flock_state",
]

import contextlib
import os
import threading
from pathlib import Path



logger = logging.getLogger(__name__)


# Per-DB-path lock cache. Keyed by resolved str(path). Re-entrancy is
# enforced per owning thread by FlockLockManager (with explicit delegation
# for synchronous SQLiteWriteQueueThread commands); sibling threads are
# excluded until the owning thread releases its lock.
_PATH_LOCK_FDS: dict[str, "PathLockFd"] = {}
_PATH_LOCKS_LOCK = threading.Lock()
_DELEGATED_OWNER = threading.local()


def _get_delegated_owner_tid() -> int | None:
    """Return the active delegated caller tid on this thread, if any."""
    stack = getattr(_DELEGATED_OWNER, "stack", None)
    return stack[-1] if stack else None


@contextlib.contextmanager
def delegated_flock_owner(owner_tid: int | None):
    """Temporarily delegate flock ownership checks to a blocked caller thread.

    Used strictly by ``SQLiteWriteQueueThread`` while synchronously executing
    a queued command on behalf of a caller thread blocked on ``resp_queue``.
    Unrelated sibling threads remain excluded by ``FlockLockManager``.
    """
    if owner_tid is None:
        yield
        return
    stack = getattr(_DELEGATED_OWNER, "stack", None)
    if stack is None:
        stack = []
        _DELEGATED_OWNER.stack = stack
    stack.append(owner_tid)
    try:
        yield
    finally:
        stack.pop()


class PathLockFd:
    """Holds a lock lease for the per-DB-path database lock.

    The lock is acquired dynamically using get_lock_manager().
    Single-thread-exclusive with per-thread re-entrancy (and explicit
    synchronous delegation for ``SQLiteWriteQueueThread``).
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._local = threading.local()

    def acquire(
        self,
        timeout: float = 30.0,
        *,
        owner_tid: int | None = None,
        delegate_tid: int | None = None,
    ) -> str:
        """Acquire the lock and return its lease token."""
        import time
        from infra.lock_manager import FlockLockManager, get_lock_manager

        if not hasattr(self._local, "tokens"):
            self._local.tokens = []

        lm = get_lock_manager()
        key = os.path.abspath(str(self.path))
        eff_owner = owner_tid if owner_tid is not None else _get_delegated_owner_tid()
        eff_delegate = delegate_tid if delegate_tid is not None else eff_owner
        deadline = time.monotonic() + timeout
        backoff = 0.05

        while True:
            if isinstance(lm, FlockLockManager):
                success, token = lm.acquire_lock(
                    key,
                    "db-path-flock",
                    ttl_seconds=300,
                    owner_tid=eff_owner,
                    delegate_tid=eff_delegate,
                    allow_delegate=True,
                )
            else:
                success, token = lm.acquire_lock(key, "db-path-flock", ttl_seconds=300)
            if success:
                self._local.tokens.append(token)
                return token
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Could not acquire db_path_flock for {self.path} within {timeout}s"
                )
            time.sleep(min(backoff, max(0.001, deadline - time.monotonic())))
            backoff = min(backoff * 2, 1.0)

    def release(
        self,
        *,
        token: str | None = None,
        owner_tid: int | None = None,
    ) -> None:
        """Release the lock lease."""
        if token is not None:
            rel_token = token
            local_tokens = getattr(self._local, "tokens", None)
            if local_tokens and rel_token in local_tokens:
                local_tokens.remove(rel_token)
        else:
            if not hasattr(self._local, "tokens") or not self._local.tokens:
                return
            rel_token = self._local.tokens.pop()
        from infra.lock_manager import FlockLockManager, get_lock_manager

        lm = get_lock_manager()
        key = os.path.abspath(str(self.path))
        eff_owner = owner_tid if owner_tid is not None else _get_delegated_owner_tid()
        try:
            if isinstance(lm, FlockLockManager):
                lm.release_lock(
                    key,
                    rel_token,
                    owner_tid=eff_owner,
                    allow_delegate=True,
                )
            else:
                lm.release_lock(key, rel_token)
        except Exception as e:
            logger.warning("db_path_flock release failed: %s", e)


def is_db_path_flock_enabled() -> bool:
    """True if the cross-process flock wrapper is enabled.

    Default: **enabled** (returns True unless ``MEMORY_DB_FLOCK``
    is set to one of the explicit-disable values).  Operators
    can opt out by setting ``MEMORY_DB_FLOCK=0`` (or ``=false``,
    ``=no``, ``=off``).
    """
    val = os.environ.get("MEMORY_DB_FLOCK", "").strip().lower()
    if val in ("0", "false", "no", "off", "disable", "disabled"):
        return False
    # Default is enabled.
    return True


def _get_or_create_path_lock(db_path: Path) -> PathLockFd:
    """Get-or-create the per-DB-path PathLockFd."""
    resolved_path = Path(db_path).resolve()
    key = str(resolved_path)
    with _PATH_LOCKS_LOCK:
        lock = _PATH_LOCK_FDS.get(key)
        if lock is None:
            lock = PathLockFd(resolved_path)
            _PATH_LOCK_FDS[key] = lock
        return lock


def acquire_db_path_flock(
    db_path: Path,
    *,
    owner_tid: int | None = None,
    delegate_tid: int | None = None,
) -> str | None:
    """Acquire the per-DB-path flock (per-call, not per-process).

    Re-entrant on the owning thread (and explicitly delegated
    ``SQLiteWriteQueueThread`` calls); unrelated sibling threads wait
    until the lock is released. The caller is responsible for pairing
    with ``release_db_path_flock``.

    When the env var ``MEMORY_DB_FLOCK=0``, this is a no-op and returns None.
    """
    if not is_db_path_flock_enabled():
        return None
    return _get_or_create_path_lock(db_path).acquire(
        owner_tid=owner_tid,
        delegate_tid=delegate_tid,
    )


def release_db_path_flock(
    db_path: Path,
    *,
    token: str | None = None,
    owner_tid: int | None = None,
) -> None:
    """Release a per-DB-path flock acquired via ``acquire_db_path_flock``.

    When the env var ``MEMORY_DB_FLOCK=0``, this is a no-op.
    """
    if not is_db_path_flock_enabled():
        return
    key = str(Path(db_path).resolve())
    with _PATH_LOCKS_LOCK:
        lock = _PATH_LOCK_FDS.get(key)
    if lock is None:
        # No prior acquire — this is a no-op (the caller probably
        # took a fast path that bypassed the wrapper).  Log a
        # warning so the mismatch surfaces in debugging.
        logger.debug(
            "release_db_path_flock(%s) called without prior acquire",
            db_path,
        )
        return
    lock.release(token=token, owner_tid=owner_tid)


@contextlib.contextmanager
def db_path_flock(db_path: Path):
    """Context manager: acquire + release a per-DB-path flock.

    When the env var ``MEMORY_DB_FLOCK=0``, the body runs without
    any locking.  Otherwise the body runs while holding a
    per-thread-exclusive flock on ``<dbpath>.flock`` — concurrent
    processes and unrelated sibling threads block until release.

    Re-entrant on the owning thread (and on a synchronously delegated
    ``SQLiteWriteQueueThread`` call via ``delegated_flock_owner``).
    """
    enabled = is_db_path_flock_enabled()
    token = acquire_db_path_flock(db_path) if enabled else None
    try:
        yield
    finally:
        if enabled:
            release_db_path_flock(db_path, token=token)


def reset_db_path_flock_state() -> None:
    """Test helper: clear the per-DB-path lock cache.

    This does NOT release the OS-level flock (the fds stay open
    until process exit).  It just drops the in-process cache
    so a subsequent ``_get_or_create_path_lock`` creates a
    fresh ``PathLockFd`` pointing at the same fd.  Useful for
    tests that need to reset state between subtests.
    """
    global _PATH_LOCK_FDS
    with _PATH_LOCKS_LOCK:
        _PATH_LOCK_FDS = {}
