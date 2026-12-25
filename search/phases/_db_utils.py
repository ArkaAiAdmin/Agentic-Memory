"""Shared database utilities for the search pipeline phases."""

from __future__ import annotations

import logging
import re
import sqlite3
import threading
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from infra.db import AnyConnection

logger = logging.getLogger(__name__)

_db_columns_cache: dict = {}
_db_columns_cache_lock = threading.Lock()


def clear_db_utils_caches() -> None:
    """Clear db columns cache."""
    with _db_columns_cache_lock:
        _db_columns_cache.clear()


# Only allow safe SQL fragments in extra_filter to prevent injection.
# M52: Ban double quotes, semicolons, and SQL comment syntax (--, #)
# to prevent multi-statement injection and string delimiter abuse.
# Single quotes are kept for hardcoded LIKE patterns in templates
# (e.g. LIKE 'agents/{ns}/%'); user values MUST use parameterized ?
# placeholders.  Backslashes are kept for ESCAPE clauses.
_SQL_SAFE_FILTER_RE = re.compile(
    r"^[ A-Za-z0-9_.,=<>!'()/\\%\-?]+$"
)
_SQL_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _get_memories_columns(db: AnyConnection) -> set[str]:
    """Cache memories table columns by DB path to save repeated PRAGMA queries.

    Thread-safe: protected by ``_db_columns_cache_lock``.  Returns a
    ``set`` of column name strings for the ``memories`` table,
    populating the module-level cache on first call per DB path.

    Args:
        db: Active ``sqlite3.Connection`` (or AnyConnection wrapper)
            used to execute ``PRAGMA database_list`` and
            ``PRAGMA table_info(memories)``.

    Returns:
        A ``set[str]`` of column names in the ``memories`` table.
        Returns an empty ``set`` on any ``sqlite3.Error``.
    """
    try:
        db_path_row = db.execute("PRAGMA database_list").fetchone()
        db_path = db_path_row[2] if db_path_row is not None and len(db_path_row) > 2 else ""
    except sqlite3.Error:
        db_path = ""

    if not db_path:
        try:
            return {
                row[1] for row in db.execute("PRAGMA table_info(memories)").fetchall() if len(row) > 1
            }
        except sqlite3.Error:
            return set()

    with _db_columns_cache_lock:
        cols = _db_columns_cache.get(db_path)

    if cols is None:
        try:
            cols = {
                row[1] for row in db.execute("PRAGMA table_info(memories)").fetchall() if len(row) > 1
            }
            with _db_columns_cache_lock:
                _db_columns_cache[db_path] = cols
        except sqlite3.Error:
            cols = set()

    return cols


def _validate_sql_columns(columns: str) -> bool:
    """Validate that a comma-separated column list contains only safe identifiers."""
    for col in columns.split(","):
        col = col.strip().split(" AS ")[0].strip()  # strip alias
        if not _SQL_IDENT_RE.match(col):
            return False
    return True


def _tenant_where_clause(
    alias: str,
    tenant_id: str | None,
    include_global: bool = True,
) -> tuple[str, tuple]:
    """Return a parameterized leading tenant predicate and params tuple.

    Always emits an explicit ``tenant_id`` predicate so SQLite can seek
    covering/partial indexes whose leading column is ``tenant_id`` (such as
    ``idx_memories_project`` and ``idx_st_vocab_covering``).

    - When ``include_global=True`` and ``tenant_id`` is a non-default tenant:
      ``"{col} IN (?, 'default')"`` with ``(tenant_id,)``.
    - Otherwise (``tenant_id`` is ``'default'``/empty or ``include_global=False``):
      ``"{col} = ?"`` with ``(effective_tenant,)``.
    """
    effective = tenant_id if tenant_id else "default"
    col = f"{alias}.tenant_id" if alias else "tenant_id"
    if include_global and effective != "default":
        return f"{col} IN (?, 'default')", (effective,)
    return f"{col} = ?", (effective,)


def _fetch_rows_by_ids(
    db: AnyConnection,
    ids: list,
    table: str = "tenant_memories",
    columns: str = "id, content, source_file, tags, created_at, fitness_score, importance, pinned, last_accessed, metadata, access_count, score",
    extra_filter: str = "",
    extra_params: tuple = (),
    project: str | None = None,
    tenant_id: str | None = None,
    include_global: bool = True,
) -> dict:
    """Batch-fetch rows by IDs to avoid N+1 queries. Returns {id: row_tuple}.

    Defaults to the ``tenant_memories`` TEMP VIEW so results are scoped to the
    current tenant (the connection's ``tenant_id()`` function). Pass
    ``table="memories"`` explicitly for administrative cross-tenant reads.

    Chunks at 500 IDs per query to stay under SQLite's ~999 variable limit.
    """
    if not ids:
        return {}
    if not _validate_sql_columns(columns):
        logger.warning("_fetch_rows_by_ids: rejecting unsafe columns=%r", columns)
        return {}
    if not _SQL_IDENT_RE.match(table.split()[0]):
        logger.warning("_fetch_rows_by_ids: rejecting unsafe table=%r", table)
        return {}
    if extra_filter and not _SQL_SAFE_FILTER_RE.match(extra_filter):
        logger.warning(
            "_fetch_rows_by_ids: rejecting unsafe extra_filter=%r", extra_filter
        )
        return {}
    if extra_filter and not extra_filter.lstrip().startswith("AND"):
        logger.warning(
            "_fetch_rows_by_ids: extra_filter must start with AND, got=%r", extra_filter
        )
        return {}
    result = {}
    _CHUNK_SIZE = 500
    _target_table = table
    if _target_table == "tenant_memories":
        try:
            db.execute("SELECT 1 FROM tenant_memories LIMIT 0")
        except Exception:
            _target_table = "memories"

    _project_filter = (
        " AND m.metadata IS NOT NULL AND json_valid(m.metadata)"
        " AND json_extract(m.metadata, '$.project') = ?"
        if project else ""
    )
    _project_params = (project,) if project else ()

    _tenant_prefix = ""
    _tenant_params: tuple = ()
    if tenant_id is not None:
        _t_sql, _tenant_params = _tenant_where_clause("m", tenant_id, include_global)
        _tenant_prefix = f"{_t_sql} AND "

    for i in range(0, len(ids), _CHUNK_SIZE):
        chunk = ids[i : i + _CHUNK_SIZE]
        placeholders = ",".join("?" * len(chunk))
        query = f"SELECT {columns} FROM {_target_table} m WHERE {_tenant_prefix}m.id IN ({placeholders}) AND m.deleted_at IS NULL{extra_filter}{_project_filter}"
        exec_params = [*_tenant_params, *chunk, *extra_params, *_project_params]
        try:
            rows = db.execute(query, exec_params).fetchall()
            result.update({row[0]: row for row in rows})
        except sqlite3.Error as _sql_err:
            logger.warning("_fetch_rows_by_ids: chunk of %d ids failed: %s (query=%s, params=%s)", len(chunk), _sql_err, query, exec_params[:5])
            continue
    return result
