"""Cross-process SQLite cache guard helpers.

Provides an on-disk change signature and effective-tenant resolver so
in-process read caches stay safe across same-connection writes,
cross-process commits, rollbacks, ``ProxyConnection`` handles,
reopened connections reusing ``id(conn)``, and concurrent pooled threads.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any


def _read_file_header(path: str, offset: int, length: int) -> bytes:
    """Best-effort small pread of a SQLite DB or WAL header."""
    fd = -1
    try:
        fd = os.open(path, os.O_RDONLY)
        return os.pread(fd, length, offset)
    except OSError:
        return b""
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def disk_change_signature(
    db_path: str | Path | None,
) -> tuple[str, tuple[int, int, int, bytes, int, int, bytes]] | None:
    """Return ``(resolved_db, disk_sig)`` purely from filesystem stat+header.

    Returns ``None`` for empty, ``:memory:``, or un-stat-able paths.
    Callers that need ``total_changes`` / ``in_transaction`` / ``ProxyConnection``
    guards must use :func:`db_cache_guard_signature` (or verify the current
    thread holds no active pooled connection for ``resolved_db``).
    """
    target = str(db_path) if db_path else ""
    if not target or target == ":memory:":
        return None
    try:
        resolved = os.path.realpath(target)
        st = os.stat(resolved)
        db_change_counter = _read_file_header(resolved, 24, 4)
        wal_path = f"{resolved}-wal"
        try:
            wst = os.stat(wal_path)
            wal_mtime_ns = wst.st_mtime_ns
            wal_size = wst.st_size
            wal_salt = _read_file_header(wal_path, 16, 8) if wal_size >= 24 else b""
        except OSError:
            wal_mtime_ns = 0
            wal_size = 0
            wal_salt = b""
        disk_sig = (
            st.st_ino,
            st.st_mtime_ns,
            st.st_size,
            db_change_counter,
            wal_mtime_ns,
            wal_size,
            wal_salt,
        )
        return (resolved, disk_sig)
    except (OSError, TypeError, ValueError):
        return None


def db_cache_guard_signature(
    db: Any,
    db_path: str | Path | None = None,
) -> tuple[str, tuple[int, int, int, bytes, int, int, bytes], int] | None:
    """Return ``(resolved_db, disk_sig, total_changes)`` if *db* is safe to cache.

    Returns ``None`` when:
    - *db* does not expose ``total_changes`` (e.g. ``ProxyConnection``),
    - *db* is inside an open transaction (``in_transaction`` is True),
    - *db* is an in-memory or non-file database, or
    - the file cannot be stat'd.

    ``disk_sig`` is ``(st_ino, db_mtime_ns, db_size, db_change_counter,
    wal_mtime_ns, wal_size, wal_salt)`` so cross-process writes, closed and
    reopened connections reusing ``id(conn)``, rollback-mode updates, WAL
    appends/resets, and DB file replacements all invalidate immediately while
    concurrent pooled threads share a single valid DB-level cache entry.
    """
    tc = getattr(db, "total_changes", None)
    if tc is None:
        return None
    if bool(getattr(db, "in_transaction", False)):
        return None
    target = str(db_path) if db_path else ""
    if not target:
        try:
            row = db.execute("PRAGMA database_list").fetchone()
            target = row[2] if row is not None and len(row) > 2 else ""
        except Exception:
            return None
    sig_pair = disk_change_signature(target)
    if sig_pair is None:
        return None
    resolved, disk_sig = sig_pair
    return (resolved, disk_sig, int(tc))


def resolve_effective_tenant(db: Any, tenant_id: str | None = None) -> str:
    """Resolve the active tenant bound to *db* (or *tenant_id* fallback)."""
    try:
        row = db.execute("SELECT tenant_id()").fetchone()
        if row is not None and row[0] is not None and str(row[0]).strip():
            return str(row[0]).strip()
    except Exception:
        pass
    if tenant_id is not None and str(tenant_id).strip():
        return str(tenant_id).strip()
    return "default"
