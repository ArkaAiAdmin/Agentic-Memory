"""Cross-process SQLite cache guard helpers.

Provides an on-disk change signature and effective-tenant resolver so
in-process read caches stay safe across same-connection writes,
cross-process commits, rollbacks, ``ProxyConnection`` handles,
reopened connections reusing ``id(conn)``, and concurrent pooled threads.
"""

from __future__ import annotations

import errno
import os
from pathlib import Path
from typing import Any

DiskSig = tuple[int, int, int, bytes, int, int, bytes, bytes]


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


def _read_shm_wal_header(resolved_db: str) -> bytes | None:
    """Read a tear-free 48-byte SQLite WAL-index header from ``<db>-shm``.

    Returns:
        - ``b""`` if ``<db>-shm`` does not exist (rollback mode or closed DB),
        - 48-byte ``WalIndexHdr`` if both redundant copies (0..48 and 48..96)
          match (covering ``iChange``, ``mxFrame``, ``aFrameCksum``, ``aSalt``,
          and ``aCksum``), or
        - ``None`` if the file exists but cannot be read cleanly or the two
          copies disagree (torn mid-commit update).
    """
    shm_path = f"{resolved_db}-shm"
    fd = -1
    try:
        fd = os.open(shm_path, os.O_RDONLY)
        raw = os.pread(fd, 96, 0)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return b""
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    if len(raw) == 96 and raw[:48] == raw[48:96]:
        return raw[:48]
    return None


def disk_change_signature(
    db_path: str | Path | None,
) -> tuple[str, DiskSig] | None:
    """Return ``(resolved_db, disk_sig)`` purely from filesystem stat+header.

    Returns ``None`` for empty, ``:memory:``, un-stat-able paths, or a torn
    ``<db>-shm`` WAL-index header. Callers that need ``total_changes`` /
    ``in_transaction`` / ``ProxyConnection`` guards must use
    :func:`db_cache_guard_signature` (or verify the current thread holds no
    active pooled connection for ``resolved_db``).
    """
    target = str(db_path) if db_path else ""
    if not target or target == ":memory:":
        return None
    try:
        resolved = os.path.realpath(target)
        st = os.stat(resolved)
        db_change_counter = _read_file_header(resolved, 24, 4)
        shm_wal_hdr = _read_shm_wal_header(resolved)
        if shm_wal_hdr is None:
            return None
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
        disk_sig: DiskSig = (
            st.st_ino,
            st.st_mtime_ns,
            st.st_size,
            db_change_counter,
            wal_mtime_ns,
            wal_size,
            wal_salt,
            shm_wal_hdr,
        )
        return (resolved, disk_sig)
    except (OSError, TypeError, ValueError):
        return None


def db_cache_guard_signature(
    db: Any,
    db_path: str | Path | None = None,
) -> tuple[str, DiskSig, int] | None:
    """Return ``(resolved_db, disk_sig, total_changes)`` if *db* is safe to cache.

    Returns ``None`` when:
    - *db* does not expose ``total_changes`` (e.g. ``ProxyConnection``),
    - *db* is inside an open transaction (``in_transaction`` is True),
    - *db* is an in-memory or non-file database,
    - the file cannot be stat'd, or
    - ``<db>-shm`` shows a torn/unreadable WAL-index header.

    ``disk_sig`` is ``(st_ino, db_mtime_ns, db_size, db_change_counter,
    wal_mtime_ns, wal_size, wal_salt, shm_wal_hdr)`` so cross-process writes,
    same-connection commits, closed and reopened connections reusing
    ``id(conn)``, rollback-mode updates, WAL appends/resets/reused frames
    after passive checkpoints, and DB file replacements all invalidate
    immediately while concurrent pooled threads share a single valid DB-level
    cache entry without connection-local ``PRAGMA data_version`` thrashing.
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
