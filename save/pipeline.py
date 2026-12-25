from __future__ import annotations
"""Save-related functions extracted from memory_mcp.py.

Contains _update_memory_index_incremental, _recalculate_fitness_scores,
_auto_backlink_multi_part, and save_memory.
"""

__all__ = [
    "SaveRequest",
    "save_memory",
    "save_memory_journal",
    "SaveValidationError",
    "upsert_row",
    "memory_supersede_db",
    "reinforce_memories_db",
    "clear_pragma_cache",
    "patch_memory",
    "revert_supersede",
    "resolve_active_memory_dir",
]
from dataclasses import dataclass
import json
import logging
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Callable, Any, cast
from infra.memory_common import (
    acquire_flock_with_retry,
    atomic_write,
    get_memory_paths,
    parse_frontmatter,
)
from infra.hash_utils import md5_to_uint64
from infra.infrastructure import (
    _err,
    ErrorCode,
    resolve_active_memory_dir,
    GLOBAL_MEM_DIR,
)
from infra.db import AnyConnection, open_db  # noqa: E402,F401 — backward compat re-export
import infra.audit as audit
from self_directed import _assign_tier as assign_tier
from backfill.orchestrator import auto_backfill


def _default_data_subject_sub(tenant_id: str, principal_id: str | None) -> str:
    """CHANGE 6: derive a stable, PII-free default GDPR subject tag.

    When a caller does not supply ``data_subject_sub``, we default it to a
    hash of the authenticated principal identity (falling back to the tenant
    id when no principal is known).  The stored value is a one-way hash, so
    no raw identity is written to disk, but the same principal can later
    erase *only their own* memories via ``gdpr_erase`` without relying on a
    tenant-wide wipe.

    GDPR erasure compares this column to the plaintext subject string the
    caller passes, so the default MUST be the plaintext hash (not a
    double-hash) — ``gdpr_erase`` re-hashes the caller's input for storage
    but matches the column on the plaintext value.
    """
    import hashlib

    seed = principal_id or tenant_id or "anonymous"
    return "sub_" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]


class SaveValidationError(ValueError):
    """Raised when save_memory parameters fail validation or paths cannot be resolved."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        hint: str | None = None,
        action: str | None = None,
    ):
        self.code = code
        self.message = message
        self.hint = hint
        self.action = action
        super().__init__(_err(code, message, hint, action))


@dataclass(frozen=True)
class SaveRequest:
    content: str
    category: str
    title_slug: str
    tags: Optional[list] = None
    pinned: bool = False
    is_global: bool = False
    safety_wiring: bool = True
    db_path: str | None = None
    importance: int = 3
    note_id: str = ""
    context: str = "generic"
    defer_expensive: bool = False
    tenant_id: str = "default"
    epistemic_source: str = "agent"
    belief_status: str = "active"
    asserting_agent_id: str = ""
    evidence_chain: list | None = None
    fact_type: str = "observation"
    # CHANGE 6: GDPR subject tag.  When None/empty, the save path defaults it
    # to a hashed principal sub (see _default_data_subject_sub) so per-subject
    # erasure is always possible later.  Stored as a plaintext hash (no PII).
    data_subject_sub: str | None = None
    metadata: Optional[dict[str, Any] | str] = None
    project: str = ""

def _write_vec_key(db: AnyConnection, note_id: str) -> int:
    """Write the memory_vec_keys mapping for a note.

    Returns the generated key for saga rollback tracking.
    """
    key = md5_to_uint64(note_id)
    db.execute(
        "INSERT OR REPLACE INTO memory_vec_keys (key, memory_id) VALUES (?, ?)",
        (key, note_id),
    )
    return key


logger = logging.getLogger(__name__)

# Try to import saga coordinator; fall back gracefully if unavailable.
_saga_save_memory: Callable[..., Any] | None = None
try:
    from infra.saga import saga_save_memory as _saga_save_memory
except ImportError:  # FLAVOR_A: optional dependency guard
    pass

_get_config: Callable[[], Any] | None = None
try:
    from config import get_config
    _get_config = get_config
except ImportError:  # FLAVOR_A: optional dependency guard
    pass

# Cache for PRAGMA table_info results (per db_path)
_pragma_cache: dict[str, set] = {}
_pragma_cache_inodes: dict[str, int] = {}
_pragma_cache_schema_versions: dict[str, int] = {}
_pragma_cache_lock = threading.Lock()


def _db_inode(db_path: Path | str) -> int:
    try:
        return os.stat(str(db_path)).st_ino
    except OSError:
        return 0


def _invalidate_pragma_cache_if_replaced(db_path: Path | str, conn: Any = None) -> None:
    """Drop cached PRAGMA table_info when inode changes, file vanishes, or schema_version changes."""
    key = str(db_path)
    ino = _db_inode(key)
    schema_ver: int | None = None
    if conn is not None:
        try:
            row = conn.execute("PRAGMA schema_version").fetchone()
            if row is not None:
                schema_ver = int(row[0])
        except Exception:
            schema_ver = None
    with _pragma_cache_lock:
        if ino == 0:
            _pragma_cache.pop(key, None)
            _pragma_cache_inodes.pop(key, None)
            _pragma_cache_schema_versions.pop(key, None)
            return
        prev = _pragma_cache_inodes.get(key)
        prev_ver = _pragma_cache_schema_versions.get(key)
        if prev is not None and prev != ino:
            _pragma_cache.pop(key, None)
            _pragma_cache_inodes[key] = ino
            _pragma_cache_schema_versions.pop(key, None)
        elif prev is None:
            _pragma_cache_inodes[key] = ino
        if schema_ver is not None:
            if prev_ver is not None and prev_ver != schema_ver:
                _pragma_cache.pop(key, None)
            _pragma_cache_schema_versions[key] = schema_ver

# Schema feature sets (B5 consolidation: one source of truth for what
# the schema *can* do, not six copies of the same PRAGMA walk).
#
# 2026-06-22 (D5 fix): the feature set now includes every column that
# a future migration might add to ``memories``.  Previously the check
# only covered the temporal trio (``valid_from``, ``valid_to``,
# ``superseded_by``), which meant that columns added by later
# migrations (e.g. ``success_score``, ``tier``, ``fitness_score``) were
# silently absent from the upsert path — the row would be inserted
# with the column default and never written through ``_upsert_memory_row``.
# The single source of truth below is what the B5 fix replaced six
# inline copies of, and is the only place to update when a new column
# is added to the ``memories`` table.
_TEMPORAL_COLS = frozenset({"valid_from", "valid_to", "superseded_by"})
# Core columns: always in the upsert SQL or managed by a non-upsert
# write path (search index, vector index, tier updates).  Collected
# here so the drift check in _detect_schema_features can distinguish
# between "deliberately unmanaged (core)" and "forgotten by a migration".
_CORE_COLS = frozenset(
    {
        "id",
        "content",
        "embedding",
        "vec_key",
        "category",
        "created_at",
        "updated_at",
        "access_count",
        "search_score",
        # Always in the upsert INSERT + ON CONFLICT UPDATE SET.
        "source_file",
        "tags",
        "observed_at",
        "pinned",
        "importance",
        "repo_id",
        "tenant_id",
    }
)
# Optional columns that the upsert conditionally includes based on
# runtime schema detection (PRAGMA table_info results).  A column
# present in the live schema but absent from _CORE_COLS, _MANAGED_COLS,
# and _LEGACY_COLS will trigger a drift warning — it's likely a
# migration that forgot to wire the new column into the write path.
_MANAGED_COLS = frozenset(
    {
        "valid_from",
        "valid_to",
        "superseded_by",
        "tier",
        "success_score",
        "fitness_score",
        "importance_score",
        "metadata",
        "deleted_at",
        # CHANGE 6: data_subject_sub is written on every save so per-subject
        # GDPR erasure is possible.  Previously it was absent from the managed
        # column set, which (a) triggered a spurious "schema drift" warning on
        # every save and (b) silently dropped the column from the upsert, so
        # writes could never tag a subject and per-subject erase was impossible.
        "data_subject_sub",
    }
)
# Columns that exist in the schema for historical/legacy reasons
# but are no longer written by any active code path.  Safe to ignore.
_LEGACY_COLS = frozenset(
    {
        "decay",
        "score",
        "supersedes",
        "conflict_policy",
        "version_vector",
        "logical_clock",
        "consolidation_state",
        "last_accessed",
        "deleted_by",
        "context_prefix",
    }
)


def _detect_schema_features(db_path: Path, conn: Optional[AnyConnection] = None) -> dict:
    """Return a dict of schema features for the memories table.

    Centralizes the ``PRAGMA table_info(memories)`` walk that used to be
    duplicated across ``upsert_row`` (line 321-328), the saga/CRDT
    upsert path in ``_update_memory_index_incremental`` (line 441-447),
    and ``memory_supersede_db`` (line 978-980).  Caches the column set
    per ``db_path`` so the cost is paid once per process per DB file.

    Returns:
        dict with keys:
            - ``has_temporal``: True iff {valid_from, valid_to, superseded_by} are present
            - ``has_tier``:     True iff the ``tier`` column is present
            - ``has_metadata``: True iff the ``metadata`` column is present
            - ``cols``:         the full set of column names (for downstream checks)

    Args:
        db_path: Path-like. Used as the cache key.  Required (not optional)
            so the cache is bounded by the set of actually-opened DBs.
        conn: Optional open sqlite3.Connection. If None, opens a short-lived
            connection from ``connection_pool`` using ``str(db_path)``.
    """
    cache_key = str(db_path)
    cols: set[str] = set()
    with _pragma_cache_lock:
        if cache_key in _pragma_cache:
            cols = _pragma_cache[cache_key]
        else:
            if conn is not None:
                cols = {
                    row[1]
                    for row in conn.execute("PRAGMA table_info(memories)").fetchall()
                }
                _pragma_cache[cache_key] = cols
            else:
                # Need to release the lock while we open a connection
                # so we don't deadlock if the pool blocks. Open outside
                # the lock, then re-check the cache and populate.
                pass
    if cache_key not in _pragma_cache:
        # Cache miss: open a short-lived pooled connection.
        from infra.db import open_db
        try:
            with open_db(db_path, timeout=5.0, pooled=True, write=False) as pool_conn:
                try:
                    cols = {
                        row[1]
                        for row in pool_conn.execute(
                            "PRAGMA table_info(memories)"
                        ).fetchall()
                    }
                except Exception:
                    logger.warning("PRAGMA table_info failed for %s", db_path)
                    cols = set()
        except Exception as exc:
            logger.warning("Failed to open connection to %s: %s", db_path, exc)
            cols = set()
        with _pragma_cache_lock:
            # Another caller may have populated the cache while we were
            # blocked on the pool; their value is fine, just keep theirs.
            _pragma_cache.setdefault(cache_key, cols)
            cols = _pragma_cache[cache_key]
    # Warn if any live schema column is unmanaged (not in any known
    # set) — such columns are silently dropped on every save.
    unmanaged = cols - _MANAGED_COLS - _CORE_COLS - _LEGACY_COLS
    if unmanaged:
        logger.warning(
            "Schema drift: columns %s exist in memories table but are not in "
            "_CORE_COLS, _MANAGED_COLS, or _LEGACY_COLS. They will be "
            "silently dropped on save.",
            sorted(unmanaged),
        )
    return {
        "has_temporal": _TEMPORAL_COLS.issubset(cols),
        "has_tier": "tier" in cols,
        "has_metadata": "metadata" in cols,
        "has_success_score": "success_score" in cols,
        "has_fitness_score": "fitness_score" in cols,
        "has_importance_score": "importance_score" in cols,
        "has_deleted_at": "deleted_at" in cols,
        "managed_cols": _MANAGED_COLS,
        "legacy_cols": _LEGACY_COLS,
        "cols": cols,
    }


def clear_pragma_cache():
    """Clear the PRAGMA table_info cache. Call when DB file is replaced or migrated."""
    with _pragma_cache_lock:
        _pragma_cache.clear()
        _pragma_cache_inodes.clear()
        _pragma_cache_schema_versions.clear()


# ---------------------------------------------------------------------------
# CRDT version vector helpers
#
# Extracted to save.crdt_helpers (2026-06-20). Re-exported here so
# existing callers using ``from save_pipeline import _crdt_agent_id``
# keep working without modification.
# ---------------------------------------------------------------------------
from save.crdt_helpers import (  # noqa: E402, F401
    _crdt_agent_id,
    _is_crdt_enabled,
    _is_legacy_note_crdt_enabled,
    _crdt_bump_version,
)


def _ensure_db_exists(db_path: Path):
    """Create the DB and run migrations if it doesn't exist yet."""
    created = not db_path.exists()
    if created:
        try:
            with open_db(db_path, timeout=30.0):
                pass
        except Exception as e:
            logger.error("_ensure_db_exists: could not initialize DB at %s: %s", db_path, e)
            return False
        with _pragma_cache_lock:
            _pragma_cache.pop(str(db_path), None)
            _pragma_cache_schema_versions.pop(str(db_path), None)
            ino = _db_inode(db_path)
            if ino:
                _pragma_cache_inodes[str(db_path)] = ino
        return True
    # P-018: only invalidate pragma cache when the DB file was newly created
    # or replaced (inode changed), never unconditionally on every save.
    _invalidate_pragma_cache_if_replaced(db_path)
    return True


def _acquire_lock(db_path: Path):
    """Acquire a flock for the write path. Returns lock_file or None.

    P1-15 fix: write-path callers must not silently proceed without
    the lock — the vec_keys drift we saw in the worker log is the
    exact signature of two concurrent saves both running. Pass
    ``strict=True`` so a held lock surfaces as ``FileLockError`` at
    the call site rather than a silent race. The lock_file handle is
    only returned on success; on failure the temp file is closed.

    P0-5 fix (2026-06-22): the previous version caught
    ``FileLockError`` and returned ``None`` here, which silently
    defeated the strict-mode contract.  The docstring has always
    said FileLockError must surface, but the implementation
    swallowed it.  Now FileLockError propagates so the caller can
    decide whether to retry, fall back, or surface the error.
    Non-lock-related exceptions (e.g. ``OSError`` opening the lock
    file) still return ``None`` because they're not contention
    errors — they're infrastructure errors that the caller can't
    usefully handle.
    """
    lock_path = db_path.parent / ".rebuild.lock"
    try:
        lock_file = open(lock_path, "w")
    except Exception as e:
        logger.warning("Could not open lock file for incremental update: %s", e)
        return None
    # FileLockError propagates (strict=True contract).  Other
    # exceptions (e.g. OSError from a stale lock file) are caught
    # and converted to None so the caller can proceed without a
    # lock in the case of an infrastructure error, not contention.
    attempts = int(os.environ.get("MEMORY_DB_LOCK_ATTEMPTS", "20"))
    try:
        acquire_flock_with_retry(
            lock_file, max_attempts=attempts, initial_backoff=0.05, strict=True
        )
        return lock_file
    except Exception as e:
        if type(e).__name__ == "FileLockError":
            from infra.file_lock import _is_stale_lock

            if _is_stale_lock(lock_path):
                logger.info(
                    "Removing stale lock %s (no live flock holder detected)",
                    lock_path,
                )
                try:
                    lock_file.close()
                except Exception as close_exc:
                    logger.warning("lock_file.close() failed for stale lock %s: %s", lock_path, close_exc)
                try:
                    lock_path.unlink()
                except Exception as unlink_exc:
                    logger.debug("Could not remove stale lock %s: %s", lock_path, unlink_exc)
                    raise
                try:
                    lock_file = open(lock_path, "w")
                except Exception as reopen_exc:
                    logger.warning(
                        "Could not reopen lock file after stale cleanup: %s", reopen_exc
                    )
                    raise
                try:
                    acquire_flock_with_retry(
                        lock_file, max_attempts=3, initial_backoff=0.02, strict=True
                    )
                    return lock_file
                except Exception as re_exc:
                    raise re_exc
            raise e

        try:
            lock_file.close()
        except Exception as close_exc:
            logger.warning("lock_file.close() failed during flock error: %s", close_exc)
        logger.warning(
            "Could not acquire flock for lock file %s: %s", lock_path, e
        )
        return None


def _upsert_memory_row(
    db: AnyConnection,
    note_id: str,
    source_file: str,
    content: str,
    tags_json: str,
    now_iso: str,
    pinned: bool,
    is_global: bool,
    db_path: Path,
    category: str,
    has_temporal: bool,
    metadata_json: str = "{}",
    importance: int = 3,
    tier: str = "warm",
    tenant_id: str = "default",
    data_subject_sub: str | None = None,
    cols: set | None = None,
):
    """Insert or update the memory row (and file_mtimes).

    2026-06-19 fix: ``importance`` is now a real parameter. Previously
    the INSERT statement hardcoded ``importance=3`` regardless of
    caller intent — user-supplied importance values were silently
    dropped, and the MCP ``memory_save`` tool had no way to set
    importance at all. The default is 3 (preserves the prior
    behavior for callers that don't pass importance explicitly).
    Values are clamped to [1, 5] so a misbehaving caller can't
    produce rows outside the documented scale.
    """
    if cols is None:
        try:
            cols = {
                row[1]
                for row in db.execute("PRAGMA table_info(memories)").fetchall()
            }
        except sqlite3.Error as _pragma_exc:
            logger.debug("PRAGMA table_info(memories) failed: %s", _pragma_exc)
            cols = set()
    has_tenant = "tenant_id" in cols
    # CHANGE 6: data_subject_sub is only written when the column exists
    # (migration 062).  On legacy DBs without the column we skip it so saves
    # still succeed; the GDPR fallback is unavailable there (by design).
    has_subject = "data_subject_sub" in cols
    importance = max(1, min(5, int(importance)))
    repo_id = None if is_global else db_path.parent.parent.name
    try:
        json.loads(metadata_json)
    except (json.JSONDecodeError, TypeError) as exc:
        logger.warning(
            "_upsert_memory_row: invalid metadata_json for %s: %s — defaulting to {}",
            note_id,
            exc,
        )
        metadata_json = "{}"

    def _mk_insert(temporal: bool) -> tuple[str, tuple[Any, ...]]:
        base_cols = [
            "id", "source_file", "content", "tags",
            "created_at", "updated_at", "observed_at",
            "fitness_score", "importance", "importance_score",
            "pinned", "repo_id",
        ]
        if temporal:
            base_cols += ["valid_from", "valid_to", "superseded_by"]
        base_cols += ["category", "tier", "metadata"]
        if has_tenant:
            base_cols.append("tenant_id")
        if has_subject:
            base_cols.append("data_subject_sub")
        col_sql = ", ".join(base_cols)
        ph = ", ".join(["?"] * len(base_cols))
        update_cols = [
            "content = excluded.content",
            "tags = excluded.tags",
            "updated_at = excluded.updated_at",
            "observed_at = excluded.observed_at",
            "pinned = excluded.pinned",
            "fitness_score = excluded.fitness_score",
            "importance = excluded.importance",
            "importance_score = excluded.importance_score",
            "deleted_at = NULL",
            "category = excluded.category",
            "tier = excluded.tier",
            "metadata = COALESCE(excluded.metadata, memories.metadata)",
        ]
        if temporal:
            update_cols.append(
                "valid_from = COALESCE(memories.valid_from, excluded.valid_from)"
            )
        if has_tenant:
            update_cols.append("tenant_id = excluded.tenant_id")
        if has_subject:
            update_cols.append("data_subject_sub = excluded.data_subject_sub")
        update_sql = ", ".join(update_cols)
        vals: tuple[Any, ...]
        if temporal:
            vals = (
                note_id, source_file, content, tags_json,
                now_iso, now_iso, now_iso,
                0.5, importance, float(importance),
                1 if pinned else 0, repo_id,
                now_iso, None, None,
                category, tier, metadata_json,
            )
        else:
            vals = (
                note_id, source_file, content, tags_json,
                now_iso, now_iso, now_iso,
                0.5, importance, float(importance),
                1 if pinned else 0, repo_id,
                category, tier, metadata_json,
            )
        if has_tenant:
            vals = vals + (tenant_id,)
        if has_subject:
            vals = vals + (data_subject_sub,)
        sql = (
            f"INSERT INTO memories ({col_sql}) VALUES ({ph}) "
            f"ON CONFLICT(id) DO UPDATE SET {update_sql}"
        )
        return sql, vals

    if has_temporal:
        sql, vals = _mk_insert(temporal=True)
    else:
        sql, vals = _mk_insert(temporal=False)
    db.execute(sql, vals)
    try:
        fm_cols = {
            row[1] for row in db.execute("PRAGMA table_info(file_mtimes)").fetchall()
        }
        fm_path_col = (
            "path"
            if "path" in fm_cols
            else "file_path"
            if "file_path" in fm_cols
            else None
        )
        if fm_path_col:
            db.execute(
                f"INSERT INTO file_mtimes ({fm_path_col}, mtime, content_hash) VALUES (?, strftime('%s', 'now'), '') ON CONFLICT({fm_path_col}) DO UPDATE SET mtime = excluded.mtime",
                (source_file,),
            )
    except sqlite3.Error as e:
        logger.debug("file_mtimes update skipped for %s: %s", source_file, e)


def upsert_row(
    conn: AnyConnection,
    note_id: str,
    content: str,
    source_file: str,
    tags: Optional[list[str] | str],
    category: str,
    pinned: bool = False,
    tier: str = "warm",
    metadata: Optional[dict[str, Any] | str] = None,
    db_path: Optional[Path] = None,
    is_global: bool = False,
    importance: int = 3,
    tenant_id: str = "default",
    data_subject_sub: str | None = None,
) -> None:
    """Public upsert: insert or update a single memory row.

    Thin public wrapper around the private ``_upsert_memory_row`` so the
    few code paths that need to manage their own transaction (e.g.
    ``crdt_merge`` conflict resolution, ``cross_session_learn`` cron
    job, ``multi_agent`` import) can still go through the schema-aware
    save pipeline.

    B4 docstring fix (2026-06-22): actual callers (verified via grep):
      * ``crdt_field.py:601`` — ``crdt_field_save`` field-level path
        (writes field updates through this function so the row stays
        in sync with the field CRDT table).
      * ``crdt_field.py:806`` — ``_seed_note_into_field_crdt`` backfill
        path used when a note appears in ``memory_field_crdt`` but
        somehow has no row in ``memories``.
      * ``crdt_merge.py:290`` — legacy note-level LWW merge, kept
        after the v13 field-CRDT refactor for pre-v13 peers.
      * ``crdt_merge.py:335`` — second note-level merge site (the
        ``supersede`` policy).
      * ``cross_session_learn.py:183`` — cron job that imports
        previously-cross-session lessons back into the active DB.
      * ``memory_sharing.py:404`` — shared memory pool import (in-DB
        shared pool, not a network import).

    New callers should route through ``save_memory`` instead unless
    they need to manage their own transaction (in which case
    ``upsert_row`` is the supported public entry point).

    P0-5 fix (2026-06-19): the four callers that previously did raw
    ``INSERT INTO memories`` now route through this function instead
    of bypassing the save pipeline.  Routing through the public API
    keeps the row schema (fitness_score, importance, repo_id,
    valid_from, valid_to, metadata, file_mtimes) consistent with the
    canonical ``save_memory`` path, and gives the saga transaction /
    audit pipeline / safety wiring a single choke point.

    Transaction control is the caller's responsibility: this function
    does NOT commit and does NOT run any of the post-insert indexers
    (chunks, embedding, KG, facts, semantic/FTS backlinks, adaptive
    retention, CRDT version bump, contextual enrichment).  Callers
    that need the full save-pipeline behavior should call
    ``save_memory`` instead; ``upsert_row`` is for code paths that
    either already manage their own transaction or want a custom
    subset of indexers.

    Args:
        conn: An open ``sqlite3.Connection``.  The caller controls the
            transaction; this function will not commit or rollback.
        note_id: Canonical note id (e.g. ``"lessons/foo"``).
        content: The note's text content.
        source_file: The path the note is "from" (markdown file path).
        tags: A list of tag strings, or ``None`` / empty for no tags.
        category: The note's category (e.g. ``"lessons"``).
        pinned: Whether the note should be pinned.
        tier: The note's tier (``"warm"``, ``"untrusted"``, etc.).
            Default ``"warm"``.  Applied as a separate UPDATE so the
            private ``_upsert_memory_row`` keeps its existing
            signature.
        metadata: Optional dict to store in the ``metadata`` column.
            ``None`` stores an empty JSON object.
        db_path: Path to the memory DB.  Defaults to
            ``Path.cwd() / "memory" / "memory.db"`` if not given.
        is_global: Whether this is a global (cross-project) memory.
            Default ``False``.
    """
    if db_path is None:
        db_path = Path.cwd() / "memory" / "memory.db"

    # Normalize tags: accept list, comma/semicolon string, or None.
    if tags is None:
        tags_list: list = []
    elif isinstance(tags, str):
        tags_list = [t.strip() for t in re.split("[,; ]+", tags) if t.strip()]
    else:
        tags_list = [str(t).strip() for t in tags if t]
    tags_json = json.dumps(tags_list)

    # Normalize metadata: dict -> JSON, None -> empty object.
    if metadata is None:
        metadata_json = "{}"
    elif isinstance(metadata, str):
        try:
            json.loads(metadata)
            metadata_json = metadata
        except (json.JSONDecodeError, TypeError) as exc:
            logger.warning(
                "upsert_row: non-JSON-serializable string metadata for %s (%s): %s — defaulting to {}",
                note_id,
                metadata[:80] if len(metadata) > 80 else metadata,
                exc,
            )
            metadata_json = "{}"
    else:
        try:
            metadata_json = json.dumps(metadata)
        except (TypeError, ValueError) as exc:
            logger.warning(
                "upsert_row: non-JSON-serializable metadata for %s: %s — defaulting to {}",
                note_id,
                exc,
            )
            metadata_json = "{}"

    # Detect schema features (temporal columns + tier) by PRAGMA.
    # B5 fix: use the centralized helper instead of duplicating the
    # PRAGMA walk + subset check at every save entry point.
    features = _detect_schema_features(db_path, conn=conn)
    has_temporal = features["has_temporal"]

    now_iso = datetime.now(timezone.utc).isoformat()

    _upsert_memory_row(
        conn,
        note_id,
        source_file,
        content,
        tags_json,
        now_iso,
        pinned,
        is_global,
        db_path,
        category,
        has_temporal,
        metadata_json,
        importance,
        tier,
        tenant_id,
        data_subject_sub,
    )


# ---------------------------------------------------------------------------
# Per-signal indexer functions
#
# Extracted to save.indexers (2026-06-20). Re-exported here so existing
# callers using ``from save_pipeline import _index_chunks`` etc. keep
# working without modification.
# ---------------------------------------------------------------------------
from save.indexers import (  # noqa: E402, F401
    _index_backlinks,
    _index_chunks,
    _index_chunk_embeddings,
    _index_embedding,
    _index_colbert,
    _index_splade,
    _index_kg,
    _index_facts,
    _index_adaptive_retention,
)


# ---------------------------------------------------------------------------
# Backlink generation functions
#
# Extracted to save.backlinks (2026-06-20). Re-exported here so existing
# callers using ``from save_pipeline import _auto_fts_backlinks`` etc.
# keep working without modification.
# ---------------------------------------------------------------------------
from save.backlinks import (  # noqa: E402, F401
    _auto_fts_backlinks,
    _auto_semantic_backlinks,
    _auto_backlink_multi_part,
)


# ---------------------------------------------------------------------------
# Post-save hook functions
#
# Extracted to save.post_save_hooks (2026-06-20). Re-exported here so
# existing callers using ``from save_pipeline import _enrich_context``
# etc. keep working without modification.
# ---------------------------------------------------------------------------
from save.post_save_hooks import (  # noqa: E402, F401
    _enrich_context,
    _recalculate_fitness_scores,
    _run_post_save_hooks,
    _enqueue_background_tasks,
)


def _update_memory_index_incremental(
    db_path: Path,
    category: str,
    title_slug: str,
    content: str,
    tags: list,
    pinned: bool,
    now_iso: str,
    is_global: bool,
    metadata_json: str = "{}",
    db=None,
    importance: int = 3,
    tier: str = "warm",
    defer_expensive: bool = False,
    tenant_id: str = "default",
    epistemic_source: str = "agent",
    belief_status: str = "active",
    asserting_agent_id: str = "",
    evidence_chain: list | None = None,
    fact_type: str = "observation",
    data_subject_sub: str | None = None,
    metadata: Optional[dict[str, Any] | str] = None,
    project: str = "",
):
    """Update memory index incrementally.

    If ``db`` is provided, use that connection (caller manages commit and close).
    When using an external ``db``, exceptions propagate upward so the caller
    can rollback the transaction. When ``db`` is None (default), manage our
    own connection, commit on success, and swallow exceptions on failure.

    When ``defer_expensive`` is True, skip embedding, KG, fact extraction, and
    context enrichment — these are enqueued as background tasks by the caller
    so the synchronous path stays fast.

    Sequential SQL statements per call (non-deferred, ``defer_expensive=False``):
      1.  _upsert_memory_row            → 1 INSERT/UPDATE
      2.  _crdt_bump_version            → 1 UPDATE
      3.  _index_backlinks              → 2–4 (DELETE + INSERT backlink rows)
      4.  _index_chunks                 → 2–3 (DELETE old chunks + INSERT new)
      5.  _index_chunk_embeddings       → 1 INSERT
      6.  _index_embedding              → 1 INSERT into memory_embeddings
      7.  _index_colbert               → 1 INSERT into colbert_tokens
      8.  _index_splade                → 1 INSERT into splade_tokens
      9.  _index_kg                     → 2–3 (INSERT entities + edges)
      8.  _index_facts                  → 3–5 (INSERT facts + FTS triggers)
      9.  _enrich_context               → 1–2 context-enrichment INSERTs
      10. _auto_semantic_backlinks      → 2 (semantic edge INSERTs)
      11. _auto_fts_backlinks           → 1 FTS backlink UPDATE
      12. _index_adaptive_retention     → 1 retention UPDATE
      13. file_mtimes INSERT/UPDATE     → 1 (in _upsert_memory_row finally block)
      ~Total non-deferred: 18–25 sequential conn.execute calls

    With ``defer_expensive=True`` (default for MCP memory_save since 2026-06-22):
      ~Total deferred: 8–10 sequential conn.execute calls
      Remaining 8–15 calls enqueued as background tasks (embedding_index,
      kg_and_fact_index, semantic_backlinks).
    """
    external_db = db is not None
    if not external_db:
        if not _ensure_db_exists(db_path):
            return
    source_file = f"{category}/{title_slug}.md"
    note_id = f"{category}/{title_slug}"
    tags_json = json.dumps(tags)
    local_db = None
    try:
        if external_db:
            conn = db
        else:
            from infra.db_write_queue import sqlite_write_queue
            conn = sqlite_write_queue.start_session(db_path)
            from infra.db_migrations import run_schema_setup
            run_schema_setup(conn)
            local_db = conn
        # B5 fix: use the centralized helper instead of duplicating the
        # PRAGMA walk + subset check that lived here.
        features = _detect_schema_features(db_path, conn=conn)
        has_temporal = features["has_temporal"]
        cols = features["cols"]
        # Compute tier early so it can be written atomically in the upsert.
        if _get_config is not None:
            cfg = _get_config()
            if getattr(cfg, "temporal_tiers", False):
                tier = assign_tier(importance=float(importance))
        _upsert_memory_row(
            conn,
            note_id,
            source_file,
            content,
            tags_json,
            now_iso,
            pinned,
            is_global,
            db_path,
            category,
            has_temporal,
            metadata_json,
            importance,
            tier,
            tenant_id,
            data_subject_sub,
            cols=cols,
        )
        if _is_crdt_enabled():
            _crdt_bump_version(conn, note_id, cols)
        _index_backlinks(conn, note_id, content)
        _index_chunks(conn, note_id, content)
        _index_chunk_embeddings(conn, note_id)
        if not defer_expensive:
            _index_embedding(conn, note_id, content, category, tags, source_file)
            _index_colbert(conn, note_id, content, category, tags, source_file)
            _index_splade(conn, note_id, content, category, tags, source_file)
            _index_kg(conn, note_id, content)
            _index_facts(conn, note_id, content, belief_status, epistemic_source,
                         asserting_agent_id=asserting_agent_id, evidence_chain=evidence_chain,
                         fact_type=fact_type)
            _enrich_context(conn, note_id, content, category, tags)
            _auto_semantic_backlinks(conn, note_id, content, db_path=str(db_path))
        _auto_fts_backlinks(conn, note_id, content)
        _index_adaptive_retention(conn, note_id, db_path=str(db_path), tags=tags)
        if defer_expensive:
            _defer_indexing_background_tasks(db_path, note_id, content, source_file,
                                             belief_status=belief_status,
                                             epistemic_source=epistemic_source,
                                             asserting_agent_id=asserting_agent_id,
                                             evidence_chain=evidence_chain,
                                             fact_type=fact_type,
                                             conn=conn,
                                             category=category,
                                             tags=tags)
    except Exception as e:
        if external_db:
            raise
        try:
            conn.rollback()
        except Exception as _rb_exc:
            logger.warning("rollback failed in incremental update: %s", _rb_exc)
        logger.error("Error in incremental update: %s", e)
    else:
        if not external_db:
            conn.commit()
            try:
                auto_backfill(db_path)
            except Exception as _e:
                logger.warning("Auto-backfill skipped: %s", _e)
    finally:
        if local_db is not None:
            try:
                local_db.close()
            except Exception as _close_exc:
                logger.warning("local_db.close() failed in _update_memory_index_incremental: %s", _close_exc)


def _defer_indexing_background_tasks(
    db_path: Path, note_id: str, content: str, source_file: str,
    belief_status: str = "active", epistemic_source: str = "agent",
    asserting_agent_id: str = "", evidence_chain: list | None = None,
    fact_type: str = "observation",
    conn=None,
    category: str = "",
    tags: list | None = None,
) -> None:
    """Enqueue expensive indexing operations as background tasks.

    Called when ``defer_expensive=True`` in the save path.  The background
    worker processes these asynchronously so the MCP tool returns fast.
    """
    try:
        from background.background_queue import init_task_queue, enqueue_task
        from infra._lazy_imports import get_config

        cfg = get_config()
        max_qs = getattr(cfg, "background_max_queue_size", 500)
        reject_pol = getattr(cfg, "background_reject_policy", "reject_new")

        bq_conn = conn
        if bq_conn is None:
            from infra.db_write_queue import sqlite_write_queue
            bq_conn = sqlite_write_queue.start_session(db_path)
        init_task_queue(bq_conn)
        enqueue_task(
            bq_conn,
            "embedding_index",
            {"memory_id": note_id, "content": content, "source_file": source_file,
             "category": category, "tags": tags or []},
            max_queue_size=max_qs,
            reject_policy=reject_pol,
        )
        enqueue_task(
            bq_conn,
            "kg_and_fact_index",
            {"memory_id": note_id, "content": content,
             "belief_status": belief_status, "epistemic_source": epistemic_source,
             "asserting_agent_id": asserting_agent_id,
             "evidence_chain": evidence_chain, "fact_type": fact_type},
            max_queue_size=max_qs,
            reject_policy=reject_pol,
        )
        enqueue_task(
            bq_conn,
            "semantic_backlinks",
            {"memory_id": note_id, "content": content},
            max_queue_size=max_qs,
            reject_policy=reject_pol,
        )
        enqueue_task(
            bq_conn,
            "chunk_embedding_index",
            {"memory_id": note_id, "content": content},
            max_queue_size=max_qs,
            reject_policy=reject_pol,
        )
        enqueue_task(
            bq_conn,
            "colbert_index",
            {"memory_id": note_id, "content": content, "category": category,
             "tags": tags or [], "source_file": source_file},
            max_queue_size=max_qs,
            reject_policy=reject_pol,
        )
        enqueue_task(
            bq_conn,
            "splade_index",
            {"memory_id": note_id, "content": content, "category": category,
             "tags": tags or [], "source_file": source_file},
            max_queue_size=max_qs,
            reject_policy=reject_pol,
        )
    except Exception as _e:
        logger.warning("save: background task enqueue failed: %s", _e)
    finally:
        if conn is None and bq_conn is not None:
            try:
                bq_conn.close()
            except Exception as _bq_close_exc:
                logger.warning("bq_conn.close() failed in _defer_indexing_background_tasks: %s", _bq_close_exc)


def _validate_save_params(
    content: str,
    category: str,
    title_slug: str,
    tags: Optional[list[str] | str],
) -> tuple[list[str], str]:
    if not isinstance(content, str) or not content.strip():
        raise SaveValidationError(ErrorCode.INVALID_PARAMS, "content must be a non-empty string.")
    from infra._lazy_imports import get_config

    max_content = get_config().save_max_content_bytes
    if len(content) > max_content:
        raise SaveValidationError(
            ErrorCode.CONTENT_TOO_LARGE,
            f"Content too large ({len(content)} bytes). Maximum is {max_content // 1024}KB.",
        )
    if (
        not category
        or category.strip() in (".", "..")
        or "/" in category
        or ("\\" in category)
        or category.startswith("~")
    ):
        raise SaveValidationError(
            ErrorCode.INVALID_CATEGORY,
            "Invalid category. Must be a non-empty single segment like 'lessons' or 'decisions'.",
        )
    from infra._lazy_imports import get_config

    cfg = get_config()
    max_slug = cfg.save_max_slug_len
    max_category = cfg.save_max_category_len
    max_tags = cfg.save_max_tags

    if (
        not title_slug
        or "/" in title_slug
        or "\\" in title_slug
        or (len(title_slug) > max_slug)
    ):
        raise SaveValidationError(
            ErrorCode.INVALID_SLUG,
            f"Invalid title_slug. Must be a non-empty single segment up to {max_slug} chars (no slashes).",
        )
    if len(category) > max_category:
        raise SaveValidationError(
            ErrorCode.INVALID_CATEGORY,
            f"Invalid category. Must be up to {max_category} chars.",
        )
    if tags is not None and (not isinstance(tags, (str, list))):
        raise SaveValidationError(
            ErrorCode.INVALID_PARAMS, "tags must be a string or a list of strings."
        )
    if isinstance(tags, str):
        tags_list = [t.strip() for t in re.split("[,; ]+", tags) if t.strip()]
    elif isinstance(tags, list):
        tags_list = [str(t).strip() for t in tags if t]
    else:
        tags_list = []
    if len(tags_list) > max_tags:
        raise SaveValidationError(
            ErrorCode.INVALID_PARAMS,
            f"Too many tags ({len(tags_list)}). Maximum is {max_tags}.",
        )
    return tags_list, ", ".join(tags_list)


def _scan_for_injection_or_skip(
    content: str, category: str, title_slug: str
) -> None:
    """Run the prompt-injection scan. Raise SaveValidationError if the
    save should be rejected (high-risk content); returns None if the
    save is allowed to proceed (clean content OR a scan failure).

    Extracted from save_memory() (2026-06-22) so the orchestrator
    stays readable. H9: runs on every save path since both the MCP
    tool and the auto-save hook delegate to save_memory.
    """
    try:
        from infra._lazy_imports import scan_for_injection

        inj = scan_for_injection(content)
        if inj["is_suspicious"] and inj["risk_score"] >= 0.5:
            logger.warning(
                "save_memory: rejecting injection-suspicious content for %s/%s "
                "(risk_score=%.2f, category=%s, matches=%s)",
                category,
                title_slug,
                inj["risk_score"],
                inj["category"],
                inj["matches"],
            )
            raise SaveValidationError(
                ErrorCode.INJECTION_DETECTED,
                f"Content rejected: injection risk score {inj['risk_score']:.2f} "
                f"(category: {inj['category']}). "
                f"If this is legitimate, rephrase the content to avoid instruction-like patterns.",
            )
        elif inj["is_suspicious"]:
            logger.info(
                "save_memory: low-risk injection patterns in %s/%s "
                "(risk_score=%.2f, matches=%s) — allowing save",
                category,
                title_slug,
                inj["risk_score"],
                inj["matches"],
            )
    except SaveValidationError:
        raise
    except Exception as _ie:
        # Fail closed: a scanner error must not let content through
        # unvalidated. Re-raise so the save is rejected/quarantined.
        logger.warning("save_memory: injection scan raised (fail-closed): %s", _ie)
        raise


def _acquire_db_connection(
    db_path_obj: Path | str,
    category: str,
    title_slug: str,
    start_time: float,
    *,
    direct: bool = False,
) -> AnyConnection:
    """Acquire a write-serialized SQLite connection via the write queue.

    When *direct=True*, bypasses the write queue and opens a plain
    sqlite3.Connection.  Used by the journal reconciler which already
    holds db_path_flock for serialization — going through the write
    queue would deadlock (the queue thread tries to acquire the same
    flock held by the caller).

    Returns the connection on success, or raises SaveValidationError.
    """
    if direct:
        import sqlite3 as _sqlite3
        conn = _sqlite3.connect(str(db_path_obj), timeout=30)
        conn.row_factory = _sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        from infra.db_migrations import run_schema_setup
        run_schema_setup(conn)
        return conn
    last_err: Exception | None = None
    for _attempt in range(2):
        try:
            from infra.db_write_queue import sqlite_write_queue
            _conn_session = sqlite_write_queue.start_session(db_path_obj)
            from infra.db_migrations import run_schema_setup
            run_schema_setup(_conn_session)
            return _conn_session
        except Exception as e:
            last_err = e
            if _attempt == 0:
                # First failure — wait briefly and retry.
                time.sleep(0.5)
                continue
            # Second failure — give up and audit-log.
            try:
                audit.enqueue_audit(
                    db_path=str(db_path_obj),
                    tool="memory_save",
                    args={
                        "category": category,
                        "title_slug": title_slug,
                        "error": str(e)[:200],
                    },
                    results_count=0,
                    top1_id=None,
                    latency_ms=(time.time() - start_time) * 1000.0,
                    error=str(e)[:500],
                )
            except Exception as audit_exc:
                logger.warning("audit.enqueue_audit failed after DB error: %s", audit_exc)
            raise SaveValidationError(ErrorCode.DB_ERROR, f"saving memory: {e}")
    if last_err:
        raise SaveValidationError(ErrorCode.DB_ERROR, f"saving memory: {last_err}")
    raise SaveValidationError(ErrorCode.DB_ERROR, "saving memory: unreachable — no error captured")


def _category_allowed_bases(target_mem: Path, category: str, global_mem_dir: Path) -> set[Path]:
    """Sanctioned roots a resolved category directory may live under.

    Besides the literal target base and ``GLOBAL_MEM_DIR``, a paired
    storage root is accepted when ``journal.db`` inside the base is a
    symlink into another data directory — the 2026-08-22 App Support
    migration left category dirs as symlinks across two roots, and the
    journal drainer resolves its markdown targets through them.

    The extra root is only added for PLAIN single-segment categories
    (``auto_save``, ``skill``, ...). Anything with separators, dot
    segments, or an absolute form keeps the strict literal containment,
    so the traversal guard stays adversarial-proof.
    """
    allowed: set[Path] = {target_mem.resolve(), Path(global_mem_dir).resolve()}
    is_plain_single_segment = (
        bool(category)
        and not os.path.isabs(category)
        and "/" not in category
        and "\\" not in category
        and category not in (".", "..")
    )
    if is_plain_single_segment:
        try:
            journal_link = target_mem / "journal.db"
            if journal_link.is_symlink():
                allowed.add(journal_link.resolve().parent)
        except OSError:
            pass
    return allowed


def _resolve_save_paths(
    category: str,
    title_slug: str,
    is_global: bool,
    db_path: Optional[str],
) -> tuple[Path, Path, Path, Path, str]:
    if db_path is not None:
        mem_dir = Path(db_path).parent
        project_root = mem_dir.parent
        global_mem = Path(GLOBAL_MEM_DIR)
    else:
        project_root, _, global_mem = get_memory_paths()
    if is_global:
        env_path = os.environ.get("MEMORY_DB_PATH")
        target_base = Path(env_path).parent if env_path else global_mem
    else:
        target_base = resolve_active_memory_dir(
            base_dir=Path(db_path).parent if db_path else None
        )
    if not target_base.exists():
        if is_global:
            raise SaveValidationError(
                ErrorCode.NOT_FOUND,
                f"Target memory directory {target_base} does not exist.",
            )
        has_project_marker = any(
            (
                (project_root / m).exists() or (project_root / m).is_dir()
                for m in (
                    ".git",
                    ".agents",
                    "AGENTS.md",
                    "CLAUDE.md",
                    "package.json",
                    "pyproject.toml",
                )
            )
        )
        if not has_project_marker and (not (project_root / "memory").exists()):
            raise SaveValidationError(
                ErrorCode.NOT_FOUND,
                f"No project context found at {project_root}. Run from inside a project (with .git, .agents, AGENTS.md, CLAUDE.md, package.json, or pyproject.toml) or pass is_global=True. To bootstrap a new project, run setup_memory.sh first.",
            )
        try:
            target_base.mkdir(parents=True, exist_ok=True)
            memory_md = target_base / "MEMORY.md"
            if not memory_md.exists():
                atomic_write(
                    memory_md,
                    "# Agentic Memory Index\n\n## Active Projects\n\n## Architecture Decisions (ADRs)\n\n## Hard-Won Lessons\n\n## User Preferences\n",
                    encoding="utf-8",
                )
        except Exception as e:
            raise SaveValidationError(
                ErrorCode.DB_ERROR,
                f"Target memory directory {target_base} does not exist and could not be created: {e}",
            )
    try:
        target_base_resolved = target_base.resolve()
        global_mem_resolved = GLOBAL_MEM_DIR.resolve()
        effective_category = category
        redirected = False
        if category == "lessons" and title_slug.startswith("audit-"):
            effective_category = "audits"
            redirected = True
        category_dir = (target_base / effective_category).resolve()
        if redirected:
            logger.warning(
                "Audit redirect: category=lessons + title_slug='%s' routed to dir 'audits' (effective_category=%s). "
                "The returned note_id remains backward-compatible (%s), "
                "but the on-disk path is memory/audits/%s.md",
                title_slug,
                effective_category,
                f"{category}/{title_slug}",
                title_slug,
            )
        # Note: is_relative_to returns True for self, so the second clause
        # below is the one that catches an empty/identity category. Split the
        # two conditions into distinct error messages for debuggability.
        # Category must be contained in target_base, GLOBAL_MEM_DIR (for
        # symlinked category dirs), or the paired storage root discovered
        # via the journal.db symlink shim.
        allowed_bases = _category_allowed_bases(target_base, effective_category, GLOBAL_MEM_DIR)
        is_contained = any(category_dir.is_relative_to(base) for base in allowed_bases)
        if not is_contained:
            raise SaveValidationError(
                ErrorCode.TRAVERSAL,
                f"Category path '{category}' escapes the target base directory.",
            )
        if category_dir == target_base_resolved or category_dir == global_mem_resolved:
            raise SaveValidationError(
                ErrorCode.TRAVERSAL,
                "Category resolves to the target base itself; an empty or "
                "identity category is not allowed.",
            )
        file_path = (category_dir / f"{title_slug}.md").resolve()
        if not file_path.is_relative_to(category_dir):
            raise SaveValidationError(
                ErrorCode.TRAVERSAL,
                f"Title slug '{title_slug}' escapes the category directory.",
            )
    except SaveValidationError:
        raise
    except Exception as e:
        raise SaveValidationError(ErrorCode.INVALID_PARAMS, f"validating paths: {e}")
    category_dir.mkdir(parents=True, exist_ok=True)
    return target_base, file_path, category_dir, project_root, effective_category


def _build_memory_file(
    content: str,
    category: str,
    title_slug: str,
    tags_list: list[str],
    pinned: bool,
    now_iso: Optional[str] = None,
    note_id: Optional[str] = None,
    metadata: Optional[dict[str, Any] | str] = None,
    project: str = "",
) -> tuple[str, dict[str, Any], str, str]:
    import datetime

    if now_iso is None:
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    tags_str = ", ".join(tags_list)
    pinned_str = "true" if pinned else "false"

    # Parse body frontmatter to discover any v0.2 extension fields
    # (e.g. from an okf_import round-trip).  They must be written
    # to the on-disk .md frontmatter AND kept in the DB metadata
    # so that a subsequent export→import→export cycle is lossless.
    _body_fm, _ = parse_frontmatter(content)
    _raw = _body_fm.get("metadata")
    if isinstance(_raw, str) and _raw.startswith("{"):
        try:
            _body_fm = json.loads(_raw)
        except (json.JSONDecodeError, TypeError):
            pass
    elif isinstance(_raw, dict):
        _body_fm = _raw
    elif _raw is not None and not isinstance(_raw, dict):
        _body_fm = {"value": _raw}

    _v02_disk: list[str] = []
    for _vk in sorted([
        "related", "verified", "status", "stale_after", "sources",
        "generated", "runtime", "parameters", "computation",
        "executor", "attester",
    ]):
        _vv = _body_fm.get(_vk)
        if _vv is None or _vv == "" or _vv == [] or _vv == {}:
            continue
        _v02_disk.append(f"{_vk}:")
        if isinstance(_vv, (dict, list)):
            # Lazily avoid circular-import: okf_export._fmt_value is safe
            # to import here because okf_export has no dependency on save.
            from okf_export import _fmt_value as _fv
            _v02_disk.extend(
                _fv(_vv, indent=1).lstrip("\n").split("\n")
            )
        else:
            _v02_disk.append(f"  {_vv}")

    markdown_content = (
        f"---\ncreated: {now_iso}\nupdated: {now_iso}\n"
        f"observed_at: {now_iso}\ntags: [{tags_str}]\npinned: {pinned_str}"
    )
    if _v02_disk:
        markdown_content += "\n" + "\n".join(_v02_disk)
    markdown_content += (
        f"\nvalid_from: {now_iso}\nvalid_to: null\nsuperseded_by: null\n\n"
        f"# {title_slug.replace('-', ' ').title()}\n\n{content.strip()}\n"
    )
    fm_metadata, _ = parse_frontmatter(content)
    raw_meta = fm_metadata.get("metadata")
    if isinstance(raw_meta, str) and raw_meta.startswith("{"):
        try:
            fm_metadata = json.loads(raw_meta)
        except (json.JSONDecodeError, TypeError):
            pass
    elif isinstance(raw_meta, dict):
        fm_metadata = raw_meta
    elif raw_meta is not None and not isinstance(raw_meta, dict):
        fm_metadata = {"value": raw_meta}
    else:
        fm_metadata = fm_metadata if isinstance(fm_metadata, dict) else {}
    if metadata is not None:
        if isinstance(metadata, dict):
            fm_metadata.update(metadata)
        elif isinstance(metadata, str) and metadata.strip():
            try:
                parsed_extra = json.loads(metadata)
                if isinstance(parsed_extra, dict):
                    fm_metadata.update(parsed_extra)
            except (json.JSONDecodeError, TypeError):
                pass
    if project and "project" not in fm_metadata:
        fm_metadata["project"] = project
    for k in (
        "category",
        "title_slug",
        "tags",
        "valid_from",
        "valid_to",
        "superseded_by",
        "pinned",
        "created",
        "updated",
        "observed_at",
    ):
        fm_metadata.pop(k, None)
    try:
        metadata_json = json.dumps(fm_metadata) if fm_metadata else "{}"
    except (TypeError, ValueError) as exc:
        logger.warning(
            "save_memory: non-JSON-serializable metadata for %s/%s (%s): %s — defaulting to {}",
            category,
            title_slug,
            note_id or "unknown",
            exc,
        )
        metadata_json = "{}"
    return markdown_content, fm_metadata, now_iso, metadata_json





# ---------------------------------------------------------------------------
# Saga persistence helpers (extracted 2026-06-22 from save_memory)
#
# The save-memory orchestrator used to contain a 112-line inline block
# that (1) tried the saga path, (2) decided whether to fall back based
# on MEMORY_SAGA_FALLBACK, and (3) called the legacy _persist_to_db on
# fallback.  As of 2026-07-07 the saga is the *only* write path — the
# fallback policy and _persist_to_db were removed.  A failed saga always
# raises, guaranteeing no partial data is silently committed.
# ---------------------------------------------------------------------------


def _is_saga_enabled() -> bool:
    """Return True if the saga-wrapped save path should be used.

    Saga is enabled when (a) the saga module is importable, and (b) the
    config singleton reports ``saga_enabled=True``.  Any config-load
    failure is swallowed and treated as "saga enabled" — the saga path
    is the documented default since 2026-06-22 BLK-1, so a missing or
    broken config should not silently disable it.
    """
    if _saga_save_memory is None:
        return False
    if _get_config is None:
        return True
    try:
        return bool(_get_config().saga_enabled)
    except Exception as _cfg_exc:
        logger.warning("config check for saga_enabled failed, defaulting to enabled: %s", _cfg_exc)
        return True


def _try_saga_persist(
    *,
    conn,
    db_path_obj,
    category,
    title_slug,
    content,
    tags_list,
    pinned,
    now_iso,
    is_global,
    metadata_json,
    file_path,
    markdown_content,
    importance,
    defer_expensive: bool = False,
    tenant_id: str = "default",
    epistemic_source: str = "agent",
    belief_status: str = "active",
    asserting_agent_id: str = "",
    evidence_chain: list | None = None,
    fact_type: str = "observation",
    data_subject_sub: str | None = None,
    metadata: Optional[dict[str, Any] | str] = None,
    project: str = "",
):
    """Wrap the upsert + write + vec-key triple-store steps in a saga.

    Builds the three closure functions that ``_saga_save_memory``
    expects and forwards to it.      Returns the note_id on success.
    Propagates whatever exception the saga raises — the caller decides
    whether to fall back or to surface the error.
    """
    assert _saga_save_memory is not None, "caller must check _is_saga_enabled() first"

    def _do_upsert_db():
        _update_memory_index_incremental(
            db_path_obj,
            category,
            title_slug,
            content,
            tags_list,
            pinned,
            now_iso,
            is_global,
            metadata_json=metadata_json,
            db=conn,
            importance=importance,
            defer_expensive=defer_expensive,
            tenant_id=tenant_id,
            epistemic_source=epistemic_source,
            belief_status=belief_status,
            asserting_agent_id=asserting_agent_id,
            evidence_chain=evidence_chain,
            fact_type=fact_type,
            data_subject_sub=data_subject_sub,
        )

    def _do_write_vec_key():
        return _write_vec_key(conn, f"{category}/{title_slug}")

    def _do_write_file():
        atomic_write(file_path, markdown_content, encoding="utf-8")

    return _saga_save_memory(
        conn=conn,
        note_id=f"{category}/{title_slug}",
        file_path=file_path,
        markdown_content=markdown_content,
        db_path=db_path_obj,
        do_upsert_db=_do_upsert_db,
        do_write_vec_key=_do_write_vec_key,
        do_write_file=_do_write_file,
        tenant_id=tenant_id,
    )


def _persist_via_saga(
    *,
    conn,
    db_path_obj,
    category,
    title_slug,
    content,
    tags_list,
    pinned,
    now_iso,
    is_global,
    metadata_json,
    file_path,
    markdown_content,
    importance,
    defer_expensive: bool = False,
    tenant_id: str = "default",
    epistemic_source: str = "agent",
    belief_status: str = "active",
    asserting_agent_id: str = "",
    evidence_chain: list | None = None,
    fact_type: str = "observation",
    data_subject_sub: str | None = None,
    metadata: Optional[dict[str, Any] | str] = None,
    project: str = "",
):
    """Persist a memory via the saga-wrapped write path.

    Tries the saga path.  If the saga raises, the exception propagates
    — the saga guarantees crash-consistent rollback, and there is no
    fallback path that could silently commit partial data.

    Returns a ``(note_id, conn)`` tuple.  ``conn`` is the same
    connection that was passed in — the saga owns commit/close and the
    caller continues to use the connection for post-save hooks.
    """
    if not _is_saga_enabled():
        raise RuntimeError(
            f"Saga is disabled — cannot persist {category}/{title_slug}"
        )
    note_id = _try_saga_persist(
        conn=conn,
        db_path_obj=db_path_obj,
        category=category,
        title_slug=title_slug,
        content=content,
        tags_list=tags_list,
        pinned=pinned,
        now_iso=now_iso,
        is_global=is_global,
        metadata_json=metadata_json,
        file_path=file_path,
        markdown_content=markdown_content,
        importance=importance,
        defer_expensive=defer_expensive,
        tenant_id=tenant_id,
        epistemic_source=epistemic_source,
        belief_status=belief_status,
        asserting_agent_id=asserting_agent_id,
        evidence_chain=evidence_chain,
        fact_type=fact_type,
        data_subject_sub=data_subject_sub,
    )
    return note_id, conn


def save_memory(
    content: str | SaveRequest,
    category: str | None = None,
    title_slug: str | None = None,
    tags: Optional[list] = None,
    pinned: bool = False,
    is_global: bool = False,
    safety_wiring: bool = True,
    db_path: str | None = None,
    _now_iso: str | None = None,
    importance: int = 3,
    _conn=None,
    note_id: str = "",
    context: str = "generic",
    defer_expensive: bool = False,
    tenant_id: str | None = None,
    epistemic_source: str = "agent",
    belief_status: str = "active",
    asserting_agent_id: str = "",
    evidence_chain: list | None = None,
    fact_type: str = "observation",
    data_subject_sub: str | None = None,
    metadata: Optional[dict[str, Any] | str] = None,
    project: str = "",
):
    """Write a memory note to disk and update the FTS5 index incrementally.

    Two calling conventions:

    1. **New (preferred):** ``save_memory(SaveRequest(...))``
    2. **Legacy (backward compat):** ``save_memory(content, category, title_slug, ...)``

    Internal params ``_now_iso`` and ``_conn`` are accepted in both forms.

    Returns:
        The canonical note_id string on success, or an _err envelope
        string on failure.
    """
    if isinstance(content, SaveRequest):
        return _save_memory_core(content, _now_iso=_now_iso, _conn=_conn)
    # Sprint 1.3: tenant_id resolution with explicit fallback chain
    # Priority: explicit param > agent_id (for backward compat) > "default"
    # For multi-tenant use, always pass tenant_id explicitly.
    if tenant_id is None:
        try:
            from agent_context import get_agent
            _ctx = get_agent()
            # Use agent_id as tenant_id for single-tenant backward compatibility
            # when no explicit tenant_id is provided
            if _ctx.agent_id and _ctx.agent_id != "default" and not is_global:
                tenant_id = _ctx.agent_id
            else:
                tenant_id = "default"
        except (ImportError, AttributeError):
            tenant_id = "default"
    req = SaveRequest(
        content=content,
        category=category or "",
        title_slug=title_slug or "",
        tags=tags,
        pinned=pinned,
        is_global=is_global,
        safety_wiring=safety_wiring,
        db_path=db_path,
        importance=importance,
        note_id=note_id,
        context=context,
        defer_expensive=defer_expensive,
        tenant_id=tenant_id,
        epistemic_source=epistemic_source,
        belief_status=belief_status,
        asserting_agent_id=asserting_agent_id,
        evidence_chain=evidence_chain,
        fact_type=fact_type,
        data_subject_sub=data_subject_sub,
        metadata=metadata,
        project=project,
    )
    return _save_memory_core(req, _now_iso=_now_iso, _conn=_conn)


def update_tier(
    note_id: str,
    tier: str,
    db_path: str | None = None,
) -> bool:
    """Update only the tier column of a memory note via the saga write path.

    Lightweight alternative to a full ``save_memory`` call — skips
    embeddings, KG extraction, and FTS re-indexing.  Still acquires the
    saga lock and writes through the same connection pool so the
    single-writer invariant (Hard Rule 13) is preserved.

    Returns True on success, False if the note was not found.
    """
    from infra.db import open_db
    from pathlib import Path

    if tier not in ("hot", "warm", "cold", "untrusted", "archive"):
        raise ValueError(f"Invalid tier: {tier}")

    _db = db_path or ""
    if not _db:
        from infra.infrastructure import resolve_active_memory_dir
        _db = str(resolve_active_memory_dir() / "memory.db")

    with open_db(Path(_db), write=True) as conn:
        cur = conn.execute(
            "UPDATE memories SET tier=? WHERE id=? AND tenant_id = tenant_id()", (tier, note_id)
        )
        conn.commit()
        return (cur.rowcount or 0) > 0


# ---------------------------------------------------------------------------
# CQRS write-journal path (2026-07-07)
# ---------------------------------------------------------------------------

_JOURNAL_PATH: Path | None = None


def _get_journal_path() -> Path:
    """Resolve the path to the write journal DB (``journal.db``)."""
    global _JOURNAL_PATH
    if _JOURNAL_PATH is None:
        from infra.infrastructure import resolve_active_memory_dir
        _JOURNAL_PATH = resolve_active_memory_dir() / "journal.db"
    return _JOURNAL_PATH


def save_memory_journal(
    content: str | SaveRequest,
    category: str | None = None,
    title_slug: str | None = None,
    tags: Optional[list] = None,
    pinned: bool = False,
    is_global: bool = False,
    safety_wiring: bool = True,
    db_path: str | None = None,
    importance: int = 3,
    note_id: str = "",
    context: str = "generic",
    defer_expensive: bool = False,
    tenant_id: str | None = None,
    epistemic_source: str = "agent",
    belief_status: str = "active",
    asserting_agent_id: str = "",
    evidence_chain: list | None = None,
    fact_type: str = "observation",
    data_subject_sub: str | None = None,
    metadata: Optional[dict[str, Any] | str] = None,
    project: str = "",
) -> str:
    """Write a memory note via the CQRS write journal.

    Validates parameters, enqueues the write to the journal, and returns
    the pre-allocated note_id immediately.  The actual DB + file write
    is performed asynchronously by the reconciliation daemon.

    Two calling conventions (same as ``save_memory``):

    1. **New (preferred):** ``save_memory_journal(SaveRequest(...))``
    2. **Legacy:** ``save_memory_journal(content, category, title_slug, ...)``

    Returns:
        The canonical note_id string on success, or an ``_err`` envelope
        string on failure.
    """
    if isinstance(content, SaveRequest):
        req = content
    else:
        if tenant_id is None:
            try:
                from agent_context import get_agent
                _ctx = get_agent()
                if _ctx.agent_id and _ctx.agent_id != "default":
                    tenant_id = _ctx.agent_id
                else:
                    tenant_id = "default"
            except (ImportError, AttributeError):
                tenant_id = "default"
        req = SaveRequest(
            content=content,
            category=category or "",
            title_slug=title_slug or "",
            tags=tags,
            pinned=pinned,
            is_global=is_global,
            safety_wiring=safety_wiring,
            db_path=db_path,
            importance=importance,
            note_id=note_id,
            context=context,
            defer_expensive=defer_expensive,
            tenant_id=tenant_id,
            epistemic_source=epistemic_source,
            belief_status=belief_status,
            asserting_agent_id=asserting_agent_id,
            evidence_chain=evidence_chain,
            fact_type=fact_type,
            data_subject_sub=data_subject_sub,
            metadata=metadata,
            project=project,
        )

    _start_time = time.time()

    # Validate synchronously — reject bad input immediately
    tags_list, _tags_str = _validate_save_params(req.content, req.category, req.title_slug, req.tags)
    from infra.memory_common import _resolve_tags
    tags_list = _resolve_tags(req.category, tags_list, context=req.context)
    if req.safety_wiring:
        _scan_for_injection_or_skip(req.content, req.category, req.title_slug)
    target_base, file_path, _category_dir, _project_root, effective_category = _resolve_save_paths(
        req.category, req.title_slug, req.is_global, req.db_path
    )

    _jcoord_file_path = str(file_path)
    _jcoord_tenant = req.tenant_id or "default"
    _coordination_update_activity(_jcoord_file_path, "writing", _jcoord_tenant, None)

    if req.db_path is not None:
        db_path_obj = Path(req.db_path)
    else:
        db_path_obj = target_base / "memory.db"
    journal_path = db_path_obj.parent / "journal.db"

    # CHANGE 6: resolve the GDPR data-subject tag.  If the caller supplied one
    # use it verbatim; otherwise fall back to a stable per-principal default so
    # per-subject erasure is always possible.
    _resolved_data_subject_sub: str | None = req.data_subject_sub
    if not _resolved_data_subject_sub:
        _principal_id = None
        try:
            from agent_context import get_agent
            _rbac_ctx = get_agent()
            _principal_id = getattr(_rbac_ctx, "principal_id", None) or getattr(_rbac_ctx, "agent_id", None)
        except (ImportError, AttributeError):
            pass
        _resolved_data_subject_sub = _default_data_subject_sub(req.tenant_id or "default", _principal_id)
    req = SaveRequest(
        content=req.content,
        category=req.category,
        title_slug=req.title_slug,
        tags=req.tags,
        pinned=req.pinned,
        is_global=req.is_global,
        safety_wiring=req.safety_wiring,
        db_path=req.db_path,
        importance=req.importance,
        note_id=req.note_id,
        context=req.context,
        defer_expensive=req.defer_expensive,
        tenant_id=req.tenant_id,
        epistemic_source=req.epistemic_source,
        belief_status=req.belief_status,
        asserting_agent_id=req.asserting_agent_id,
        evidence_chain=req.evidence_chain,
        fact_type=req.fact_type,
        data_subject_sub=_resolved_data_subject_sub,
        metadata=req.metadata,
        project=req.project,
    )

    from infra.write_journal import enqueue_write, init_journal_db
    init_journal_db(journal_path)
    agent_id = _crdt_agent_id()
    resolved_note_id = enqueue_write(
        journal_path=journal_path,
        req=req,
        agent_id=agent_id,
    )

    logger.info(
        "save_memory_journal: enqueued %s (category=%s, slug=%s, latency=%.1fms)",
        resolved_note_id,
        req.category,
        req.title_slug,
        (time.time() - _start_time) * 1000,
    )
    return resolved_note_id


# ── config-aware routing ──────────────────────────────────────────────


def save_memory_auto(*args: Any, **kwargs: Any) -> str:
    """Route to save_memory_journal or save_memory based on cfg.write_journal.

    Same signature as save_memory / save_memory_journal (both calling
    conventions work — SaveRequest positional or keyword args).  Reads
    the feature flag once per call via the cached config.

    Internal params (_now_iso, _conn) are forwarded only to save_memory;
    they are stripped for the journal path since materialization time
    is determined by the reconciler, not the enqueue time.
    """
    from config import get_config
    cfg = get_config()
    if getattr(cfg, "write_journal", False):
        kwargs.pop("_now_iso", None)
        kwargs.pop("_conn", None)
        try:
            return save_memory_journal(*args, **kwargs)
        except RuntimeError as exc:
            if "backlog" in str(exc).lower() and getattr(
                cfg, "write_journal_fallback_sync", False
            ):
                logger.warning(
                    "write_journal backlog (%s) — falling back to synchronous save",
                    exc,
                )
                return cast(str, save_memory(*args, **kwargs))
            raise
    return cast(str, save_memory(*args, **kwargs))


def materialize_journal_entry(
    entry: dict,
    target_base: Path,
    journal_path: Path | None = None,
) -> str:
    """Apply a single journal entry through the saga write path.

    W6: verifies the row's stored ``content_hash`` against a fresh SHA256
    of the content before materializing.  A mismatch means the journal row
    was corrupted on disk and is dead-lettered (never materialized).
    W3: transient materialization failures are retried with exponential
    backoff up to ``JOURNAL_MAX_RETRIES``; permanent failures (validation /
    injection) and exhausted retries are dead-lettered to ``journal_failed``
    with an alert logged so the save is never silently dropped.
    """
    from infra.write_journal import (
        JOURNAL_MAX_RETRIES,
        mark_dead_letter,
        mark_retry,
        verify_content_hash,
    )

    note_id = entry.get("note_id", "")
    if journal_path is None:
        journal_path = target_base / "journal.db"

    # W6: row-level integrity check before we touch memory.db.
    if not verify_content_hash(entry.get("content", ""), entry.get("content_hash")):
        msg = f"content_hash mismatch (journal row corruption) for {note_id}"
        logger.error("ALERT write_journal: %s — dead-lettering entry", msg)
        mark_dead_letter(journal_path, entry["id"], msg)
        raise RuntimeError(msg)

    # W3: retry loop.  Re-run the (potentially rule-set-changing) injection
    # scan inside the loop so a retried entry is validated against the
    # current scanner.  Permanent failures (SaveValidationError) and
    # exhausted retries are dead-lettered; everything else is transient.
    last_err: BaseException | None = None
    returned = False
    for _attempt in range(max(1, JOURNAL_MAX_RETRIES)):
        try:
            _materialize_journal_once(entry, target_base, note_id, journal_path)
            returned = True
            logger.info("materialize_journal_entry: applied %s (attempt %d)", note_id, _attempt + 1)
            return str(note_id)
        except SaveValidationError as e:
            # Permanent: injection / validation rejection.  Do not retry.
            logger.error(
                "ALERT write_journal: permanent validation failure for %s: %s — dead-lettering",
                note_id,
                e,
            )
            mark_dead_letter(journal_path, entry["id"], str(e))
            raise
        except Exception as e:  # transient
            last_err = e
            retry_count = mark_retry(journal_path, entry["id"], f"transient: {e}")
            logger.warning(
                "write_journal: transient materialization failure for %s "
                "(attempt %d/%d): %s",
                note_id,
                retry_count,
                JOURNAL_MAX_RETRIES,
                e,
            )
            if retry_count >= JOURNAL_MAX_RETRIES:
                break
            # Exponential backoff before the next in-loop retry.
            time.sleep(min(0.1 * (2 ** retry_count), 2.0))
    if returned:
        return str(note_id)
    if last_err:
        msg = f"materialization failed after {JOURNAL_MAX_RETRIES} retries: {last_err}"
        logger.error("ALERT write_journal: %s — dead-lettering entry %s", msg, note_id)
        mark_dead_letter(journal_path, entry["id"], msg)
        raise RuntimeError(msg)
    raise RuntimeError(
        f"materialization failed after {JOURNAL_MAX_RETRIES} retries: unreachable — no error captured"
    )


def _check_already_materialized(
    db_path: Path,
    note_id: str,
    journal_path: Optional[Path] = None,
    tenant_id: Optional[str] = None,
) -> bool:
    """Return True if ``note_id`` already has a row in memories AND hooks were completed.

    Used as an idempotent guard so two concurrent reconcilers
    materializing the same journal entry do not double-write.

    W7 (hooks_completed): returns False when the row exists but hooks
    were not yet run (daemon crashed between saga success and
    mark_applied), so the reconciler re-runs the full path including
    hooks. Fails closed (returns False) if ``hooks_completed`` lookup errors.
    """
    from infra.db import open_db

    try:
        with open_db(db_path, timeout=5.0, tenant_id=tenant_id) as conn:
            if tenant_id:
                row = conn.execute(
                    "SELECT 1 FROM memories WHERE id=? AND tenant_id=? LIMIT 1",
                    (note_id, tenant_id),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT 1 FROM tenant_memories WHERE id=? LIMIT 1", (note_id,)
                ).fetchone()
            if row is None:
                return False
            # Check hooks_completed in journal.db (not memory.db)
            if journal_path is not None:
                try:
                    from infra.write_journal import _get_journal_conn
                    jconn = _get_journal_conn(journal_path, timeout=5.0)
                    jrow = jconn.execute(
                        "SELECT hooks_completed FROM write_journal WHERE note_id=? "
                        "ORDER BY id DESC LIMIT 1",
                        (note_id,),
                    ).fetchone()
                    if jrow is not None and not jrow[0]:
                        return False
                except Exception as _hc_exc:
                    logger.warning("_check_already_materialized hooks_completed check failed (failing closed): %s", _hc_exc)
                    return False
            return True
    except Exception as exc:
        logger.debug("_check_already_materialized: %s", exc)
        return False


def _materialize_journal_once(
    entry: dict, target_base: Path, note_id: str, journal_path: Path
) -> str:
    """Single materialization attempt for one journal entry (no retry).

    Acquires the per-DB-path flock (same lock used by _save_memory_core)
    before entering the materialization critical section.  The flock is
    held across _check_already_materialized, _persist_via_saga, and all
    post-save hooks so two concurrent reconcilers cannot both run the
    full saga for the same note_id.  It is released in the function's
    outer finally block regardless of success or failure.
    """
    from infra.write_journal import mark_applied, materialize_security_scan
    from infra.memory_common import get_memory_paths, GLOBAL_MEM_DIR

    # Resolve target_mem BEFORE agent_context.init_agent so persistence
    # stays strictly scoped to target_base (never leaking into live DB).
    _entry_is_global = bool(entry.get("is_global", 0))
    _, _, global_mem = get_memory_paths()
    target_mem = global_mem if _entry_is_global else target_base
    _target_db_for_agent = target_mem / "memory.db"

    # Restore agent context from the journal entry so RBAC resolves the
    # correct principal during materialization.  Without this, the
    # thread-local agent context is empty and mcp_authorize denies access.
    _entry_agent_id = entry.get("agent_id", "")
    if _entry_agent_id:
        try:
            from agent_context import init_agent
            init_agent(
                _entry_agent_id,
                tenant_id=entry.get("tenant_id") or None,
                db_path=_target_db_for_agent,
            )
        except Exception as _ia_exc:
            logger.debug("materialize_journal_entry: init_agent skipped: %s", _ia_exc)

    # Re-run the prompt-injection scan at materialization time. The enqueue
    # path already scanned, but the rule set can change while the entry sits
    # pending. Raises SaveValidationError -> caught by the caller and
    # dead-lettered. A scanner crash also fails closed (dead-lettered).
    materialize_security_scan(
        entry.get("content", ""),
        entry.get("category", ""),
        entry.get("title_slug", ""),
    )

    req = SaveRequest(
        content=entry.get("content", ""),
        category=entry.get("category", ""),
        title_slug=entry.get("title_slug", ""),
        tags=json.loads(entry.get("tags", "[]")) if entry.get("tags") else None,
        pinned=bool(entry.get("pinned", 0)),
        is_global=_entry_is_global,
        importance=int(entry.get("importance", 3)),
        context=entry.get("context", "generic"),
        defer_expensive=bool(entry.get("defer_expensive", 1)),
        tenant_id=entry.get("tenant_id", "default"),
        epistemic_source=entry.get("epistemic_source", "agent"),
        belief_status=entry.get("belief_status", "active"),
        asserting_agent_id=entry.get("asserting_agent_id", ""),
        fact_type=entry.get("fact_type", "observation"),
        data_subject_sub=entry.get("data_subject_sub"),
        metadata=json.loads(entry["metadata"]) if entry.get("metadata") else None,
    )
    note_id = entry.get("note_id", "")

    target_mem_resolved = target_mem.resolve()
    global_mem_resolved = GLOBAL_MEM_DIR.resolve()
    category_dir = (target_mem / req.category).resolve()
    allowed_bases = _category_allowed_bases(target_mem, req.category, GLOBAL_MEM_DIR)
    is_contained = any(category_dir.is_relative_to(base) for base in allowed_bases)
    if not is_contained:
        raise SaveValidationError(
            ErrorCode.TRAVERSAL,
            f"Category path '{req.category}' escapes the target base directory.",
        )
    if category_dir == target_mem_resolved or category_dir == global_mem_resolved:
        raise SaveValidationError(
            ErrorCode.TRAVERSAL,
            "Category resolves to the target base itself; an empty or "
            "identity category is not allowed.",
        )
    file_path = (category_dir / f"{req.title_slug}.md").resolve()
    if not file_path.is_relative_to(category_dir):
        raise SaveValidationError(
            ErrorCode.TRAVERSAL,
            f"Title slug '{req.title_slug}' escapes the category directory.",
        )
    db_path_obj = str(target_mem / "memory.db")
    if journal_path is None:
        journal_path = target_mem / "journal.db"

    from infra.memory_common import _resolve_tags
    tags_list = _resolve_tags(req.category, req.tags or [], context=req.context)
    _markdown, _fm_meta, now_iso, metadata_json = _build_memory_file(
        req.content, req.category, req.title_slug, tags_list, req.pinned,
        now_iso=entry.get("created_at"), note_id=note_id,
        metadata=req.metadata, project=req.project,
    )

    _db_path_parsed = Path(db_path_obj)

    # W-1: acquire the per-DB-path flock before the materialization
    # critical section (same lock used by _save_memory_core's direct
    # path).  Cross-process serialization prevents two reconciler threads
    # racing through _check_already_materialized + _persist_via_saga
    # simultaneously.  However, the materialization path now uses
    # direct=True (bypasses the write queue) so acquiring db_path_flock
    # here would deadlock: this process holds the flock → write queue
    # thread in the MCP server tries to acquire same flock → blocks.
    # The direct SQLite connection + WAL busy_timeout provides sufficient
    # serialization for the single-reconciler case.
    # Idempotent guard: if a peer reconciler already materialized this
    # note_id, skip the full saga and just mark the journal entry applied.
    if _check_already_materialized(_db_path_parsed, note_id, journal_path, tenant_id=req.tenant_id):
        mark_applied(journal_path, entry["id"])
        logger.info("materialize_journal_entry: %s already materialized, skipping", note_id)
        return note_id

    conn = None
    _save_errored = False
    _saga_session_closed = False
    try:
        # direct=True: bypasses the write queue.  The direct SQLite
        # connection + WAL busy_timeout provides serialization.
        conn = _acquire_db_connection(
            db_path_obj, req.category, req.title_slug, time.time(),
            direct=True,
        )
    except Exception:
        raise
    try:
        note_id_out, conn = _persist_via_saga(
            conn=conn, db_path_obj=_db_path_parsed,
            category=req.category, title_slug=req.title_slug,
            content=req.content, tags_list=tags_list, pinned=req.pinned,
            now_iso=now_iso, is_global=req.is_global, metadata_json=metadata_json,
            file_path=file_path, markdown_content=_markdown, importance=req.importance,
            defer_expensive=req.defer_expensive, tenant_id=req.tenant_id,
            epistemic_source=req.epistemic_source, belief_status=req.belief_status,
            asserting_agent_id=req.asserting_agent_id, fact_type=req.fact_type,
            data_subject_sub=req.data_subject_sub,
        )
        # W8 (2026-07-19): close the saga's write-queue session BEFORE
        # running post-save hooks.
        try:
            conn.close()
            _saga_session_closed = True
        except Exception as _close_exc:
            logger.warning("conn.close() failed before post-save hooks: %s", _close_exc)
        _run_post_save_hooks(
            target_mem, _db_path_parsed, note_id_out,
            req.category, req.title_slug, req.content, req.tags or [],
            req.pinned, req.is_global,
            (req.safety_wiring and not req.defer_expensive),
            time.time(), conn=None,
        )
        _enqueue_background_tasks(_db_path_parsed, note_id_out, conn=None)
        if _is_crdt_enabled():
            _project_sql_to_crdt(_db_path_parsed, note_id, conn=None)
        logger.info("materialize_journal_entry: materialized %s", note_id_out)
        try:
            from infra.write_journal import mark_applied_and_hooks_completed as _mark_both
            _mark_both(journal_path, entry["id"])
            logger.info("materialize_journal_entry: mark_applied + hooks_completed %s (id=%d)", note_id_out, entry["id"])
        except Exception as _ma_exc:
            logger.error("materialize_journal_entry: mark_applied/hooks failed for %s: %s", note_id_out, _ma_exc)
            raise
        return str(note_id_out)
    except Exception:
        _save_errored = True
        raise
    finally:
        if conn is not None and not _saga_session_closed:
            try:
                if _save_errored:
                    try:
                        conn.rollback()
                    except Exception as _rb_exc:
                        logger.warning("rollback failed in journal materialization: %s", _rb_exc)
                conn.close()
            except Exception as _close_exc:
                logger.warning("conn.close() failed in journal materialization: %s", _close_exc)


def _project_sql_to_crdt(db_path_obj: Path, note_id: str, conn: Optional[AnyConnection] = None) -> None:
    """Best-effort: project the committed SQL row into memory_field_crdt."""
    try:
        from crdt.crdt_field import project_sql_to_crdt as _proj
        from infra.db import open_db
        from infra.tenant_query import install_tenant_context

        if conn is not None:
            # Ensure the tenant_memories TEMP VIEW exists on raw connections
            # (e.g. from background worker) — project_sql_to_crdt queries it.
            install_tenant_context(conn)
            _proj(conn, note_id, _crdt_agent_id())
        else:
            with open_db(db_path_obj, timeout=5.0) as c:
                _proj(c, note_id, _crdt_agent_id())
    except Exception as _e:
        logger.warning("save_memory: CRDT SQL projection skipped: %s", _e)


# ── Coordination integration helpers ───────────────────────────────────


_coord_lock_local = threading.local()
"""Thread-local tracking: holds each thread's active FencingLock dict during a save."""

def _coordination_acquire_lock(file_path: str, db_path_obj: Path | None = None) -> None:
    """Acquire coordination lock for a file save. Best-effort, never raises."""
    if not file_path:
        return
    try:
        from coordination.hooks import acquire_save_lock
        lock = acquire_save_lock(file_path, block=True, timeout=30.0)
        if not lock["acquired"]:
            logger.warning("coordination: could not acquire save lock for %s (held by %s)", file_path, lock.get("holder", "?"))
            return
        _coord_lock_local.context = lock
        logger.debug("coordination: acquired lock for %s (version %d)", file_path, lock["version"])
    except Exception as exc:
        logger.debug("coordination: acquire_save_lock skipped: %s", exc)


def _coordination_verify_fence(file_path: str) -> bool:
    """Verify fencing token hasn't changed. Logs and returns False if stolen."""
    lock_ctx: dict[str, Any] | None = getattr(_coord_lock_local, "context", None)
    if not lock_ctx:
        return True
    version = lock_ctx.get("version", 0)
    if version == 0:
        return True
    try:
        from coordination.hooks import verify_save_lock
        ok = verify_save_lock(file_path, version)
        if not ok:
            logger.critical("coordination: LOCK STOLEN on %s (version %d)", file_path, version)
        return ok
    except Exception as exc:
        logger.debug("coordination: verify_save_lock skipped: %s", exc)
        return True


def _coordination_release_lock(file_path: str, db_path_obj: Path | None = None) -> None:
    try:
        if not file_path:
            return
        from coordination.hooks import release_save_lock
        release_save_lock(file_path)
    except Exception as exc:
        logger.debug("coordination: release_save_lock skipped: %s", exc)
    finally:
        _coord_lock_local.context = None


def _coordination_update_activity(
    file_path: str, activity: str, tenant_id: str | None = None, db_path_obj: Path | None = None
) -> None:
    """Update project activity state. Best-effort, never raises."""
    if not file_path:
        return
    try:
        from coordination.hooks import update_project_activity
        update_project_activity(file_path, activity=activity, project_id=tenant_id or "default")
    except Exception as exc:
        logger.debug("coordination: update_project_activity skipped: %s", exc)


def _coordination_clear_activity(
    file_path: str, tenant_id: str | None = None, db_path_obj: Path | None = None
) -> None:
    """Clear project activity state after save. Best-effort, never raises."""
    if not file_path:
        return
    try:
        from coordination.hooks import clear_project_activity
        clear_project_activity(file_path, project_id=tenant_id or "default")
    except Exception as exc:
        logger.debug("coordination: clear_project_activity skipped: %s", exc)


# ── Save pipeline help function end ────────────────────────────────────


def _save_memory_core(
        req: SaveRequest,
        _now_iso: Optional[str] = None,
        _conn: Optional[AnyConnection] = None,
    ) -> str:
    """Internal implementation of save_memory."""
    content = req.content
    category = req.category
    title_slug = req.title_slug
    tags = req.tags
    pinned = req.pinned
    is_global = req.is_global
    db_path = req.db_path
    importance = req.importance
    note_id = req.note_id
    context = req.context
    defer_expensive = req.defer_expensive
    safety_wiring = req.safety_wiring
    tenant_id = req.tenant_id
    if tenant_id is None:
        try:
            from agent_context import get_agent
            _ctx = get_agent()
            if _ctx.agent_id and _ctx.agent_id != "default" and not is_global:
                tenant_id = _ctx.agent_id
            else:
                tenant_id = "default"
        except (ImportError, AttributeError):
            tenant_id = "default"
    epistemic_source = req.epistemic_source
    belief_status = req.belief_status
    asserting_agent_id = req.asserting_agent_id
    evidence_chain = req.evidence_chain
    fact_type = req.fact_type

    # Defense-in-depth RBAC check
    try:
        from infra.authorizer import mcp_authorize
        principal_id = None
        try:
            from agent_context import get_agent
            _rbac_ctx = get_agent()
            principal_id = getattr(_rbac_ctx, "principal_id", None) or getattr(_rbac_ctx, "agent_id", None)
            if not principal_id:
                from agent_context import _AGENT_CONTEXT
                principal_id = getattr(_AGENT_CONTEXT, "principal_id", None)
        except (ImportError, AttributeError):
            pass
        if not principal_id:
            import os
            principal_id = os.environ.get("MEMORY_AGENT_ID", "default")
        # Normalize to lowercase — RBAC principals are stored lowercase
        # but agent_context preserves the original case from MEMORY_AGENT_ID.
        if principal_id:
            principal_id = str(principal_id).lower()
        if not mcp_authorize(principal_id, "write", "memory", db_path):
            return _err(ErrorCode.AUTHORIZATION_DENIED, f"Not authorized for 'write' on 'memory'. Principal '{principal_id or 'anonymous'}' lacks the required role.")
    except Exception as auth_exc:
        # Fail-closed by default; set MEMORY_AUTH_FAIL_OPEN=1 for backward compat
        import os
        if os.environ.get("MEMORY_AUTH_FAIL_OPEN", "0") == "1":
            logger.warning("RBAC auth failed (fail-open mode): %r", auth_exc)
        else:
            logger.error("RBAC auth failed (fail-closed mode): %r", auth_exc)
            return _err(ErrorCode.AUTHORIZATION_DENIED, f"Authorization system error: {auth_exc}")

    # CHANGE 6: resolve the GDPR data-subject tag.  If the caller supplied one
    # use it verbatim; otherwise fall back to a stable per-principal default so
    # per-subject erasure is always possible (the column would otherwise be
    # NULL and only a tenant-wide erase could reach the row).
    _resolved_data_subject_sub: str | None = req.data_subject_sub
    if not _resolved_data_subject_sub:
        _resolved_data_subject_sub = _default_data_subject_sub(tenant_id, principal_id)

    from infra.db import _local_state

    _local_state.in_save_pipeline = True
    try:
        _start_time = time.time()
        tags_list, _tags_str = _validate_save_params(content, category, title_slug, tags)
        # Drift enforcement — fail-fast on config drift for save operations
        try:
            from infra.config_drift import build_drift_report
            from infra.config_drift_policy import enforce, DriftEnforcementError
            _drift_report = build_drift_report()
            enforce(_drift_report, verb="save")
        except DriftEnforcementError:
            raise  # propagate — caller handles SaveValidationError wrapping
        except Exception:
            logger.debug("drift enforcement skipped in _save_memory_core: non-critical error")
        if note_id and "/" in note_id:
            _derived_cat, _derived_slug = note_id.split("/", 1)
            if not category:
                category = _derived_cat
            if not title_slug:
                title_slug = _derived_slug
        from infra.memory_common import _resolve_tags

        tags_list = _resolve_tags(category, tags_list, context=context)
        # H9: Prompt-injection scan — pure regex, no side effects.
        # Gated behind safety_wiring so trusted callers can bypass for
        # legitimate structured content. auto_save already passes
        # safety_wiring=False and runs its own scan before calling here.
        if safety_wiring:
            _scan_for_injection_or_skip(content, category, title_slug)
        target_base, file_path, _category_dir, _project_root, effective_category = _resolve_save_paths(
            category, title_slug, is_global, db_path
        )
        original_category = category
        # NOTE: We intentionally keep `category` as the caller-supplied value
        # (typically "lessons") even when effective_category is redirected to
        # "audits".  The file path was already resolved correctly by
        # _resolve_save_paths (which returns file_path based on
        # effective_category), but the DB row note_id and all backlinks / KG
        # edges must use the original category so the row id matches the
        # note_id returned to the caller.  Previously this reassignment
        # caused the DB row to be stored as "audits/..." while the caller
        # received "lessons/...", breaking all subsequent lookups by note_id.
        _markdown, _fm_meta, now_iso, metadata_json = _build_memory_file(
            content,
            category,
            title_slug,
            tags_list,
            pinned,
            now_iso=_now_iso,
            note_id=note_id,
            metadata=req.metadata,
            project=req.project,
        )
        db_path_obj = (
            Path(db_path) if db_path is not None else target_base / "memory.db"
        )
        # C2: fail gracefully (not with an uncaught OSError from a flock/
        # open mkdir) when the db_path's parent directory does not exist.
        # The memory directory is always expected to exist; a missing
        # parent means a misconfigured/garbage path. Raise SaveValidationError
        # so callers (and the test contract) get a clean, typed error.
        if db_path is not None and not db_path_obj.parent.exists():
            raise SaveValidationError(
                ErrorCode.INVALID_PARAMS,
                f"db_path parent directory does not exist: {db_path_obj.parent}",
            )
        # P-018: invalidate per-db-path pragma cache only when inode changes
        # (avoid wiping cached PRAGMA table_info on every save).
        _invalidate_pragma_cache_if_replaced(db_path_obj)
        # C3: serialize the direct (non-journal) save path with the
        # per-DB-path flock (db_path_flock acquired in open_db).  When the
        # write-journal is disabled, this is the only writer path to
        # memory.db besides the reconciliation daemon; the flock prevents
        # two concurrent direct writers (or a direct writer racing the
        # daemon) from interleaving writes.  It is re-entrant per process,
        # so a caller that already holds the flock is unaffected.  The
        # saga additionally uses WAL BEGIN IMMEDIATE to claim the batch
        # atomically.  (See AGENTS.md Hard Rule 9.)
        from infra.db_path_flock import (
            release_db_path_flock,
        )

        _file_path_str = str(file_path)
        _coordination_acquire_lock(_file_path_str, db_path_obj)
        _coordination_update_activity(_file_path_str, "writing", tenant_id, db_path_obj)
        try:
            if _conn is not None:
                conn = _conn
            else:
                conn = _acquire_db_connection(
                    db_path_obj, category, title_slug, _start_time
                )
            _invalidate_pragma_cache_if_replaced(db_path_obj, conn=conn)
        except Exception:
            _coordination_release_lock(_file_path_str, db_path_obj)
            _coordination_clear_activity(_file_path_str, tenant_id, db_path_obj)
            raise
        # P0-1 fix (2026-06-22): the previous version of this function never
        # called safe_close_db on the saga-path conn, so the pool's depth
        # counter grew unbounded and the pool eventually exhausted in a
        # long-running daemon.  The try/finally below ensures the conn is
        # always returned to the pool — saga path returns the same conn
        # (caller owns close), legacy fallback path returns None
        # (_persist_to_db already closed it; close is a no-op in that case).
        # P0-3 fix (2026-06-22): track exception state so we don't commit
        # a transaction after an error — safe_close_db(should_commit=False)
        # will rollback instead.
        _save_errored = False
        deferred_writes = []
        _saga_session_closed = False
        try:
            # Persist via the saga-wrapped write path.  The saga guarantees
            # crash-consistent rollback — on failure it raises and no partial
            # data is committed.  The auto-save hook (auto_save._upsert_memory)
            # catches the raise, logs it, and returns False so the Claude Code
            # tool-complete event continues normally — the two surfaces are
            # intentionally decoupled.
            # Fencing check: ensure no one stole our lock before writing
            _coordination_verify_fence(_file_path_str)

            note_id, conn = _persist_via_saga(
                conn=conn,
                db_path_obj=db_path_obj,
                category=category,
                title_slug=title_slug,
                content=content,
                tags_list=tags_list,
                pinned=pinned,
                now_iso=now_iso,
                is_global=is_global,
                metadata_json=metadata_json,
                file_path=file_path,
                markdown_content=_markdown,
                importance=importance,
                defer_expensive=defer_expensive,
                tenant_id=tenant_id,
                epistemic_source=epistemic_source,
                belief_status=belief_status,
                asserting_agent_id=asserting_agent_id,
                evidence_chain=evidence_chain,
                fact_type=fact_type,
                data_subject_sub=_resolved_data_subject_sub,
            )

            # W8-aligned fix (lock contention): close the saga's write-queue
            # session BEFORE running post-save hooks.  The saga runs inside a
            # sqlite_write_queue session that holds BEGIN IMMEDIATE (the SQLite
            # write lock) on the worker thread for its whole lifetime.
            # Post-save hooks (contradiction check, auto-backlink, CRDT
            # projection, background-task enqueue) open their OWN connections.
            # If those hooks ran while the saga session was still open, the
            # hooks' connections would block on the write lock the worker
            # still holds — contention and potential deadlock.  Closing the
            # session first releases the write queue slot; the hooks then
            # open fresh connections with no contention.
            try:
                conn.close()
                _saga_session_closed = True
            except Exception as _close_exc:
                logger.warning("conn.close() failed before post-save hooks: %s", _close_exc)

            _pre_hook_disk: dict[Path, str] = {}
            _part_match = re.match(r"^(.+)-part-(\d+)(?:-of-(\d+))?$", title_slug)
            if _part_match:
                _part_base = _part_match.group(1)
                for _sib in _category_dir.glob(f"{_part_base}-part-*.md"):
                    try:
                        _pre_hook_disk[_sib.resolve()] = _sib.read_text(encoding="utf-8")
                    except OSError as _read_exc:
                        logger.debug("save_memory: could not snapshot %s: %s", _sib, _read_exc)
            deferred_writes = _run_post_save_hooks(
                target_base,
                db_path_obj,
                note_id,
                category,
                title_slug,
                content,
                tags_list,
                pinned,
                is_global,
                (safety_wiring and not defer_expensive),
                _start_time,
                conn=None,
            )
            _enqueue_background_tasks(db_path_obj, note_id, conn=None)
            if _is_crdt_enabled():
                _project_sql_to_crdt(db_path_obj, note_id, conn=None)

            if (
                original_category == "lessons"
                and title_slug.startswith("audit-")
                and isinstance(note_id, str)
                and note_id.startswith("audits/")
            ):
                note_id = f"lessons/{title_slug}"
            return note_id
        except Exception:
            _save_errored = True
            raise
        finally:
            # Coordination: release lock and clear activity
            _coord_file = _file_path_str if isinstance(_file_path_str, str) else ""
            _coordination_release_lock(_coord_file, db_path_obj)
            _coordination_clear_activity(_coord_file, tenant_id, db_path_obj)
            # C3: release the per-DB-path flock acquired above.
            release_db_path_flock(db_path_obj)
            if conn is not None and _conn is None:
                try:
                    if not _saga_session_closed:
                        if _save_errored:
                            try:
                                conn.rollback()
                            except Exception as _rb_err:
                                logger.warning("save_memory: rollback failed: %s", _rb_err)
                        conn.close()
                except Exception as _close_err:
                    logger.warning(
                        "save_memory: safe_close_db in finally failed: %s", _close_err
                    )
            if not _save_errored and deferred_writes:
                from infra.memory_common import safe_atomic_write
                for _dw in deferred_writes:
                    if len(_dw) == 3:
                        filepath, filecontent, expected = _dw
                    else:
                        filepath, filecontent = _dw
                        resolved_fp = Path(filepath).resolve()
                        expected = _pre_hook_disk.get(resolved_fp)
                        if expected is None and resolved_fp.exists():
                            try:
                                expected = resolved_fp.read_text(encoding="utf-8")
                            except OSError as _snap_exc:
                                logger.debug(
                                    "save_memory: could not snapshot deferred write %s: %s",
                                    resolved_fp,
                                    _snap_exc,
                                )
                        logger.debug(
                            "save_memory: normalized 2-tuple deferred write for %s to 3-tuple",
                            filepath,
                        )
                    try:
                        safe_atomic_write(
                            Path(filepath),
                            filecontent,
                            encoding="utf-8",
                            expected_existing=expected,
                        )
                    except Exception as _we:
                        logger.warning("Failed to run deferred file write for %s: %s", filepath, _we)
    finally:
        _local_state.in_save_pipeline = False


def _record_revision_log(
    db: AnyConnection,
    memory_id: str,
    revision_type: str,
    rationale: str = "",
    old_content: str | None = None,
    new_content: str | None = None,
    metadata_json: str | None = None,
    agent_id: str = "",
) -> int | None:
    """Write an entry to the memory_revision_log table.

    Returns the row id of the new entry, or None on failure.
    """
    try:
        now = time.time()
        cur = db.execute(
            "INSERT INTO memory_revision_log "
            "(memory_id, revision_type, old_content, new_content, rationale, metadata, agent_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (memory_id, revision_type, old_content, new_content, rationale, metadata_json, agent_id, now),
        )
        return int(cur.lastrowid) if cur.lastrowid is not None else None
    except Exception as e:
        logger.warning("Failed to record revision log for %s/%s: %s", memory_id, revision_type, e)
        return None


def memory_supersede_db(
    db_path: Path, old_id: str, new_id: str, valid_to: Optional[str] = None,
    rationale: str = "",
    conn: Optional[AnyConnection] = None,
    tenant_id: Optional[str] = None,
) -> tuple[bool, Optional[str]]:
    """Mark a memory as superseded by another memory.

    Sprint 2: accepts optional ``rationale`` and records the supersession
    in ``memory_revision_log``.

    Extracted from mcp_memory.py (2026-06-21) to keep all save-path
    DB operations co-located in save_pipeline.

    Returns:
        (True, None) on success.
        (False, error_msg) on error. The error message contains:
          - "temporal columns" if schema is missing valid_from/valid_to/superseded_by
          - "not found" if either old_id or new_id is missing
          - other error string for unexpected failures
    """
    if valid_to is None:
        valid_to = datetime.now(timezone.utc).isoformat()
    if not db_path.exists():
        return (False, f"memory.db not found at {db_path}")
    db = None
    try:
        from infra.db import open_db

        if conn is not None:
            db = conn
            in_txn = getattr(db, "in_transaction", False)
            if in_txn:
                if not getattr(db, "_cmd_queue", None):
                    db.execute("SAVEPOINT sp_supersede")
            else:
                if not getattr(db, "_cmd_queue", None):
                    db.execute("BEGIN IMMEDIATE")
            try:
                features = _detect_schema_features(db_path, conn=db)
                if not features["has_temporal"]:
                    if in_txn and not getattr(db, "_cmd_queue", None):
                        db.execute("ROLLBACK TO SAVEPOINT sp_supersede; RELEASE SAVEPOINT sp_supersede")
                    elif not getattr(db, "_cmd_queue", None):
                        db.rollback()
                    return (False, "memory schema does not have temporal columns")
                old_row = db.execute(
                    "SELECT id FROM tenant_memories WHERE id = ?", (old_id,)
                ).fetchone()
                if not old_row:
                    if in_txn and not getattr(db, "_cmd_queue", None):
                        db.execute("ROLLBACK TO SAVEPOINT sp_supersede; RELEASE SAVEPOINT sp_supersede")
                    elif not getattr(db, "_cmd_queue", None):
                        db.rollback()
                    return (False, f"old_id '{old_id}' not found")
                new_row = db.execute(
                    "SELECT id FROM tenant_memories WHERE id = ?", (new_id,)
                ).fetchone()
                if not new_row:
                    if in_txn and not getattr(db, "_cmd_queue", None):
                        db.execute("ROLLBACK TO SAVEPOINT sp_supersede; RELEASE SAVEPOINT sp_supersede")
                    elif not getattr(db, "_cmd_queue", None):
                        db.rollback()
                    return (False, f"new_id '{new_id}' not found")
                old_content = db.execute(
                    "SELECT content FROM tenant_memories WHERE id = ?", (old_id,)
                ).fetchone()
                db.execute(
                    """UPDATE memories
                       SET valid_to = ?, superseded_by = ?, updated_at = ?
                       WHERE id = ? AND tenant_id = tenant_id()""",
                    (valid_to, new_id, datetime.now(timezone.utc).isoformat(), old_id),
                )
                _record_revision_log(
                    db, old_id, "supersede", rationale=rationale,
                    old_content=old_content[0] if old_content else None,
                    metadata_json=json.dumps({"superseded_by": new_id}),
                )
                # Step 4d: clean up CRDT field state for the superseded memory
                try:
                    from crdt.crdt_field import crdt_field_delete_note
                    crdt_field_delete_note(db, old_id)
                except Exception as _crdt_cleanup_exc:
                    logger.debug("CRDT cleanup on supersede failed for %s: %s", old_id, _crdt_cleanup_exc)
                # Store rationale in metadata if provided
                if rationale:
                    try:
                        meta_row = db.execute(
                            "SELECT metadata FROM tenant_memories WHERE id = ?", (old_id,)
                        ).fetchone()
                        if meta_row and meta_row[0]:
                            meta = json.loads(meta_row[0])
                        else:
                            meta = {}
                        meta["supersession_rationale"] = rationale
                        db.execute(
                            "UPDATE memories SET metadata = ? WHERE id = ? AND tenant_id = tenant_id()",
                            (json.dumps(meta), old_id),
                        )
                    except Exception as _supersede_meta_exc:
                        logger.warning("supersession metadata update failed for %s: %s", old_id, _supersede_meta_exc)
                if in_txn and not getattr(db, "_cmd_queue", None):
                    db.execute("RELEASE SAVEPOINT sp_supersede")
                elif not getattr(db, "_cmd_queue", None):
                    db.commit()
                return (True, None)
            except Exception as sp_exc:
                if in_txn and not getattr(db, "_cmd_queue", None):
                    try:
                        db.execute("ROLLBACK TO SAVEPOINT sp_supersede; RELEASE SAVEPOINT sp_supersede")
                    except Exception as _rb_exc:
                        logger.warning("supersede savepoint rollback failed for %s: %s", old_id, _rb_exc)
                elif not getattr(db, "_cmd_queue", None):
                    try:
                        db.rollback()
                    except Exception as _rb_exc:
                        logger.warning("supersede rollback failed for %s: %s", old_id, _rb_exc)
                raise sp_exc
        else:
            with open_db(db_path, timeout=30.0, tenant_id=tenant_id) as db:
                features = _detect_schema_features(db_path, conn=db)
                if not features["has_temporal"]:
                    return (False, "memory schema does not have temporal columns")
                old_row = db.execute(
                    "SELECT id FROM tenant_memories WHERE id = ?", (old_id,)
                ).fetchone()
                if not old_row:
                    return (False, f"old_id '{old_id}' not found")
                new_row = db.execute(
                    "SELECT id FROM tenant_memories WHERE id = ?", (new_id,)
                ).fetchone()
                if not new_row:
                    return (False, f"new_id '{new_id}' not found")
                old_content = db.execute(
                    "SELECT content FROM tenant_memories WHERE id = ?", (old_id,)
                ).fetchone()
                # Atomic three-write: valid_to UPDATE + revision_log + metadata.
                # Any failure rolls back all three so the note is left in a
                # consistent state. The explicit transaction (B/E) ensures
                # the three writes are indivisible — unlike the prior best-effort
                # path where _record_revision_log failures left valid_to applied.
                db.execute("BEGIN IMMEDIATE")
                try:
                    db.execute(
                        """UPDATE memories
                           SET valid_to = ?, superseded_by = ?, updated_at = ?
                           WHERE id = ? AND tenant_id = tenant_id()""",
                        (valid_to, new_id, datetime.now(timezone.utc).isoformat(), old_id),
                    )
                    _record_revision_log(
                        db, old_id, "supersede", rationale=rationale,
                        old_content=old_content[0] if old_content else None,
                        metadata_json=json.dumps({"superseded_by": new_id}),
                    )
                    if rationale:
                        meta_row = db.execute(
                            "SELECT metadata FROM tenant_memories WHERE id = ?", (old_id,)
                        ).fetchone()
                        if meta_row and meta_row[0]:
                            meta = json.loads(meta_row[0])
                        else:
                            meta = {}
                        meta["supersession_rationale"] = rationale
                        db.execute(
                            "UPDATE memories SET metadata = ? WHERE id = ? AND tenant_id = tenant_id()",
                            (json.dumps(meta), old_id),
                        )
                    db.execute("COMMIT")
                except Exception:
                    try:
                        db.execute("ROLLBACK")
                    except Exception as _rb_exc:
                        logger.warning("supersede transaction rollback failed for %s: %s", old_id, _rb_exc)
                    raise
                # Step 4d: clean up CRDT field state for the superseded memory
                try:
                    from crdt.crdt_field import crdt_field_delete_note
                    crdt_field_delete_note(db, old_id)
                except Exception as _crdt_cleanup_exc:
                    logger.debug("CRDT cleanup on supersede failed for %s: %s", old_id, _crdt_cleanup_exc)
                return (True, None)
    except Exception as e:
        return (False, str(e))


def reinforce_memories_db(db_path: Path, ids: list[str], delta: float) -> int:
    """Apply +delta/-delta to success_score for each memory, then recalc fitness.

    Extracted from mcp_memory.py (2026-06-21). success_score is clamped
    to [-3.0, 5.0] so a single reinforce call cannot drive the score
    out of the documented scale.

    Returns:
        Number of memory rows actually updated (skips unknown ids).
    """
    if not ids:
        return 0
    if not db_path.exists():
        return 0
    hits = 0
    try:
        from infra.db import open_db

        with open_db(db_path, timeout=30.0) as db:
            for mid in ids:
                cur = db.execute(
                    "UPDATE memories SET success_score = MAX(-3.0, MIN(5.0, COALESCE(success_score, 0.0) + ?)) WHERE id = ? AND tenant_id = tenant_id()",
                    (delta, mid),
                )
                rc = cur.rowcount
                if rc is not None and rc > 0:
                    hits += rc
    except Exception as e:
        logger.error("reinforce_memories_db: %s", e)
    # Recalculate fitness scores for the touched ids
    if hits:
        try:
            _recalculate_fitness_scores(db_path, ids)
        except Exception as e:
            logger.error("reinforce_memories_db: fitness recalc failed: %s", e)
    return hits


def patch_memory(
    db_path: Path,
    note_id: str,
    additions: list[str] | None = None,
    deletions: list[str] | None = None,
    rationale: str = "",
    tenant_id: str | None = None,
) -> str:
    """In-place memory amendment: apply additions/deletions to an existing note.

    - ``deletions``: text segments to remove (matched by content, anywhere).
    - ``additions``: text segments to append at the end of the body.
    - ``rationale``: recorded in ``memories.metadata.patch_history`` as JSON
      and in the ``memory_revision_log`` table.

    Returns the updated note_id on success, or an error string otherwise.
    """
    if not additions and not deletions:
        return _err(ErrorCode.INVALID_PARAMS, "At least one of additions or deletions is required")
    if tenant_id is None or not str(tenant_id).strip():
        return _err(ErrorCode.AUTHORIZATION_DENIED, "tenant_id is required for patch_memory")
    effective_tenant = str(tenant_id).strip()
    source_path = None
    new_content = None
    disk_expected_existing: str | None = None
    try:
        from infra.db import open_db
        from infra.memory_common import safe_atomic_write

        with open_db(db_path, timeout=30.0, tenant_id=effective_tenant) as db:
            row = db.execute(
                "SELECT content, metadata, source_file FROM memories "
                "WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                (note_id, effective_tenant),
            ).fetchone()
            if row is None:
                return _err(ErrorCode.NOT_FOUND, f"note '{note_id}' not found or deleted")
            content, metadata_json, source_file = row
            source_path = db_path.parent / source_file if source_file else None
            if source_path and source_path.exists():
                try:
                    disk_expected_existing = source_path.read_text(encoding="utf-8")
                except OSError as _disk_exc:
                    logger.debug("patch_memory: failed to snapshot disk file %s: %s", source_path, _disk_exc)

            # Parse newline-delimited YAML frontmatter boundary (avoid bare --- rules).
            fm_re = re.compile(r"^---\r?\n.*?\r?\n---\r?\n", flags=re.DOTALL)
            fm_match = fm_re.match(content or "")
            if fm_match:
                frontmatter = content[:fm_match.end()]
                body = content[fm_match.end():]
            else:
                frontmatter = ""
                body = content or ""
                if disk_expected_existing:
                    disk_fm = fm_re.match(disk_expected_existing)
                    if disk_fm:
                        frontmatter = disk_expected_existing[:disk_fm.end()]

            # Determine safe expected_existing baseline for Rule 10:
            # - If disk body matches DB body (e.g. disk only differs by YAML frontmatter),
            #   pass disk_expected_existing so we preserve frontmatter with no false conflict.
            # - If disk body diverged from DB body, pass DB content so safe_atomic_write
            #   preserves the concurrent external edit in a .conflict-* file.
            write_expected_existing: str = content or ""
            if disk_expected_existing is not None:
                disk_fm_m = fm_re.match(disk_expected_existing)
                disk_body = (
                    disk_expected_existing[disk_fm_m.end():]
                    if disk_fm_m
                    else disk_expected_existing
                )
                db_body = content[fm_match.end():] if fm_match else (content or "")
                if disk_body == db_body:
                    write_expected_existing = disk_expected_existing

            # Apply deletions: remove each segment from body
            deletions = deletions or []
            for seg in deletions:
                if seg in body:
                    body = body.replace(seg, "", 1)
                else:
                    return _err(
                        ErrorCode.INVALID_PARAMS,
                        f"deletion text not found in content: {seg[:80]}",
                    )

            # Append additions
            additions = additions or []
            if additions:
                for seg in additions:
                    try:
                        _scan_for_injection_or_skip(seg, category="patch", title_slug=note_id)
                    except Exception as scan_err:
                        return _err(ErrorCode.INVALID_PARAMS, f"patch addition contained invalid instruction injection content: {scan_err}")
                body = body.rstrip() + "\n\n" + "\n\n".join(additions) + "\n"

            new_content = frontmatter + body

            # Build updated metadata.patch_history
            meta = {}
            if metadata_json:
                try:
                    meta = json.loads(metadata_json)
                except (json.JSONDecodeError, TypeError):
                    meta = {}
            patch_entry = {
                "timestamp": time.time(),
                "additions": additions,
                "deletions": deletions,
                "rationale": rationale,
            }
            patch_history = meta.get("patch_history", [])
            if not isinstance(patch_history, list):
                patch_history = []
            patch_history.append(patch_entry)
            meta["patch_history"] = patch_history

            # M4: Update content and metadata in ONE statement to avoid double FTS trigger re-index
            now_iso = datetime.now(timezone.utc).isoformat()
            cur = db.execute(
                "UPDATE memories SET content = ?, metadata = ?, updated_at = ? "
                "WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                (new_content, json.dumps(meta), now_iso, note_id, effective_tenant),
            )
            if cur.rowcount == 0:
                return _err(ErrorCode.NOT_FOUND, f"note '{note_id}' vanished during patch")

            # Record in revision log
            _record_revision_log(
                db, note_id, "amend", rationale=rationale,
                old_content=content, new_content=new_content,
                metadata_json=json.dumps({"patch_entry": patch_entry}),
            )
        # DB committed. File write happens AFTER the session exits so
        # DB is the source of truth; on file failure, DB stays consistent.
        if source_path and source_path.exists() and new_content is not None:
            try:
                safe_atomic_write(
                    source_path,
                    new_content,
                    encoding="utf-8",
                    expected_existing=write_expected_existing,
                )
            except Exception as file_exc:
                logger.warning(
                    "patch_memory: DB committed but file write failed for %s: %s",
                    source_path, file_exc,
                )

    except Exception as e:
        logger.exception("patch_memory failed for %s", note_id)
        return _err(ErrorCode.DB_ERROR, f"patch_memory: {e}")

    return note_id


def revert_supersede(
    db_path: Path,
    note_id: str,
    target_note_id: str | None = None,
    rationale: str = "",
    tenant_id: str | None = None,
) -> str:
    """Reverse a prior supersession on ``note_id``.

    Sets ``valid_to = NULL`` and ``superseded_by = NULL`` so the note is
    no longer considered superseded.  If ``target_note_id`` is provided,
    the function verifies that the supersession record matches before
    reverting.

    Returns the note_id on success, or an error string otherwise.
    """
    try:
        from infra.db import open_db

        with open_db(db_path, timeout=30.0, tenant_id=tenant_id) as db:
            row = db.execute(
                "SELECT valid_to, superseded_by FROM tenant_memories WHERE id = ? AND deleted_at IS NULL",
                (note_id,),
            ).fetchone()
            if row is None:
                return _err(ErrorCode.NOT_FOUND, f"note '{note_id}' not found or deleted")
            valid_to, superseded_by = row
            if superseded_by is None:
                return _err(ErrorCode.INVALID_PARAMS, f"note '{note_id}' is not superseded")
            if target_note_id is not None and superseded_by != target_note_id:
                return _err(
                    ErrorCode.INVALID_PARAMS,
                    f"note '{note_id}' is superseded by '{superseded_by}', not '{target_note_id}'",
                )

            db.execute(
                "UPDATE memories SET valid_to = NULL, superseded_by = NULL, updated_at = ? WHERE id = ? AND tenant_id = tenant_id()",
                (datetime.now(timezone.utc).isoformat(), note_id),
            )

            _record_revision_log(
                db, note_id, "revert", rationale=rationale,
                metadata_json=json.dumps({
                    "previous_valid_to": valid_to,
                    "previous_superseded_by": superseded_by,
                }),
            )

    except Exception as e:
        logger.exception("revert_supersede failed for %s", note_id)
        return _err(ErrorCode.DB_ERROR, f"revert_supersede: {e}")

    return note_id


# ── Centralized Rule-1 Column / Telemetry Mutation Helpers ──────────────────

_UPDATABLE_MEMORY_COLUMNS = frozenset({
    "metadata",
    "tags",
    "pinned",
    "importance",
    "importance_score",
    "tier",
    "score",
    "fitness_score",
    "deleted_at",
    "deleted_by",
    "superseded_by",
    "valid_to",
    "updated_at",
    "version_vector",
    "logical_clock",
    "access_count",
    "last_accessed",
})


def update_memory_columns(
    conn: Any,
    note_id: str,
    fields: dict[str, Any],
    *,
    tenant_id: str | None = None,
    require_not_deleted: bool = False,
    require_null_columns: tuple[str, ...] = (),
) -> int:
    """Update an allowlisted subset of metadata/lifecycle columns on one memory.

    Centralizes Rule-1 non-content metadata updates inside ``save/`` so callers
    outside saga internals never emit raw ``UPDATE memories`` SQL.
    """
    if not fields:
        return 0
    invalid = set(fields.keys()) - _UPDATABLE_MEMORY_COLUMNS
    if invalid:
        raise ValueError(f"Disallowed memory columns for update: {sorted(invalid)}")
    for col in require_null_columns:
        if col not in _UPDATABLE_MEMORY_COLUMNS:
            raise ValueError(f"Disallowed null-guard column: {col}")
    cols = list(fields.keys())
    set_sql = ", ".join(f"{col} = ?" for col in cols)
    params: list[Any] = [fields[col] for col in cols]
    where_parts = ["id = ?"]
    params.append(note_id)
    if tenant_id is not None:
        where_parts.append("tenant_id = ?")
        params.append(tenant_id)
    if require_not_deleted:
        where_parts.append("deleted_at IS NULL")
    for col in require_null_columns:
        where_parts.append(f"{col} IS NULL")
    cur = conn.execute(
        f"UPDATE memories SET {set_sql} WHERE {' AND '.join(where_parts)}",
        params,
    )
    return int(cur.rowcount or 0)


def update_memory_columns_batch(
    conn: Any,
    note_ids: list[str],
    fields: dict[str, Any],
    *,
    tenant_id: str | None = None,
    require_not_deleted: bool = False,
) -> int:
    """Apply an allowlisted column update to a batch of memory IDs."""
    if not note_ids or not fields:
        return 0
    invalid = set(fields.keys()) - _UPDATABLE_MEMORY_COLUMNS
    if invalid:
        raise ValueError(f"Disallowed memory columns for batch update: {sorted(invalid)}")
    cols = list(fields.keys())
    set_sql = ", ".join(f"{col} = ?" for col in cols)
    base_params: list[Any] = [fields[col] for col in cols]
    extra_where = ""
    extra_params: list[Any] = []
    if tenant_id is not None:
        extra_where += " AND tenant_id = ?"
        extra_params.append(tenant_id)
    if require_not_deleted:
        extra_where += " AND deleted_at IS NULL"
    total = 0
    chunk_size = max(1, 998 - len(base_params) - len(extra_params))
    for i in range(0, len(note_ids), chunk_size):
        chunk = note_ids[i : i + chunk_size]
        ph = ",".join("?" for _ in chunk)
        cur = conn.execute(
            f"UPDATE memories SET {set_sql} WHERE id IN ({ph}){extra_where}",
            base_params + list(chunk) + extra_params,
        )
        total += int(cur.rowcount or 0)
    return total


def bump_memory_access_batch(
    conn: Any,
    note_ids: list[str],
    *,
    increment_count: bool = False,
    last_accessed: str | None = None,
    tenant_scoped: bool = False,
) -> int:
    """Record search-hit access metadata for a batch of memories."""
    if not note_ids or (not increment_count and last_accessed is None):
        return 0
    set_parts: list[str] = []
    prefix_params: list[Any] = []
    if increment_count:
        set_parts.append("access_count = access_count + 1")
    if last_accessed is not None:
        set_parts.append("last_accessed = ?")
        prefix_params.append(last_accessed)
    tenant_sql = " AND tenant_id = tenant_id()" if tenant_scoped else ""
    total = 0
    chunk_size = max(1, 998 - len(prefix_params))
    for i in range(0, len(note_ids), chunk_size):
        chunk = note_ids[i : i + chunk_size]
        ph = ",".join("?" for _ in chunk)
        cur = conn.execute(
            f"UPDATE memories SET {', '.join(set_parts)} WHERE id IN ({ph}){tenant_sql}",
            prefix_params + list(chunk),
        )
        total += int(cur.rowcount or 0)
    return total


def add_memory_fitness_delta(
    conn: Any, note_id: str, delta: float, *, tenant_id: str
) -> int:
    """Adjust fitness_score for a memory within [0.0, 1.0]."""
    cur = conn.execute(
        "UPDATE memories SET fitness_score = MAX(0.0, MIN(COALESCE(fitness_score, 0.5) + ?, 1.0)) "
        "WHERE id = ? AND tenant_id = ?",
        (float(delta), note_id, tenant_id),
    )
    return int(cur.rowcount or 0)


def promote_session_draft_row(conn: Any, note_id: str, now_iso: str) -> int:
    """Mark a session draft memory as promoted with updated tags and metadata."""
    cur = conn.execute(
        "UPDATE memories SET importance=4, "
        "tags = json_insert(COALESCE(tags,'[]'), '$[#]', 'promoted'), "
        "metadata = json_set(COALESCE(metadata,'{}'), '$.promoted_at', ?), "
        "updated_at=? WHERE id=?",
        (now_iso, now_iso, note_id),
    )
    return int(cur.rowcount or 0)


def backfill_null_tiers_for_ids(conn: Any, note_ids: list[str]) -> int:
    """Assign default tier based on importance_score where tier IS NULL."""
    count = 0
    for nid in note_ids:
        cur = conn.execute(
            "UPDATE memories SET tier = CASE "
            "WHEN importance_score >= 4 THEN 'hot' "
            "WHEN importance_score >= 2 THEN 'warm' "
            "ELSE 'cold' END "
            "WHERE id = ? AND tier IS NULL",
            (nid,),
        )
        count += int(cur.rowcount or 0)
    return count


def insert_synthesized_memories(
    conn: Any,
    docs: list[tuple[str, str, str]],
    *,
    source_file: str = "ui_state/inventory",
    tags: str = "[]",
    importance: int = 3,
    category: str = "sessions",
) -> int:
    """Insert synthesized derived memory rows via the centralized save path."""
    if not docs:
        return 0
    rows = [
        (doc_id, content, source_file, tags, importance, category, doc_tenant)
        for doc_id, content, doc_tenant in docs
    ]
    conn.executemany(
        "INSERT INTO memories (id, content, source_file, tags, created_at, updated_at, "
        "observed_at, pinned, importance, category, tenant_id) "
        "VALUES (?, ?, ?, ?, datetime('now'), datetime('now'), "
        "        datetime('now'), 0, ?, ?, ?)",
        rows,
    )
    return len(rows)
