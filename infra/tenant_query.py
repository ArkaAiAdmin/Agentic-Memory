"""Tenant isolation helpers for cross-tenant query filtering.

The ``tenant_memories`` TEMP VIEW and ``tenant_id()`` SQLite function
are created on every connection by ``infra/db.py:386-389``.  This module
provides convenience helpers so callers don't repeat the same
tenant-filtering boilerplate in every SQL query.

Usage::

    from infra.tenant_query import tenant_filtered_query, tenant_memories_for

    # Replace 'FROM memories' with the tenant-filtered view
    safe_sql = tenant_filtered_query(conn, "SELECT id FROM memories WHERE deleted_at IS NULL")
    # → "SELECT id FROM tenant_memories WHERE deleted_at IS NULL"

    # Get the correct table/view name for tenant-scoped reads
    table = tenant_memories_for(conn)  # → "tenant_memories"
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def tenant_filtered_query(conn, base_sql: str, params: tuple = ()) -> tuple[str, tuple]:
    """Rewrite a SQL query to use ``tenant_memories`` instead of ``memories``.

    Replaces bare ``FROM memories`` with ``FROM tenant_memories`` in the
    query string.  Does NOT rewrite ``INTO memories`` or ``UPDATE memories``
    — those are write-path statements that must carry explicit
    ``WHERE tenant_id = tenant_id()`` clauses for each write operation.

    Args:
        conn: The SQLite connection (used only for type-checking context;
              the view must already exist on the connection).
        base_sql: The SQL query string to rewrite.
        params: The parameter tuple for the query.

    Returns:
        A ``(rewritten_sql, params)`` tuple.  ``params`` is passed through
        unchanged since ``tenant_memories`` uses ``tenant_id()`` function
        calls, not bound parameters.

    Examples::

        sql, p = tenant_filtered_query(conn,
            "SELECT id, content FROM memories WHERE deleted_at IS NULL AND pinned = 1"
        )
        # sql == "SELECT id, content FROM tenant_memories WHERE deleted_at IS NULL AND pinned = 1"

        sql, p = tenant_filtered_query(conn,
            "SELECT COUNT(*) FROM memories"
        )
        # sql == "SELECT COUNT(*) FROM tenant_memories"
    """
    # Only rewrite SELECT queries — writes must use explicit tenant checks.
    rewritten = _replace_from_memories_select(base_sql)
    if rewritten != base_sql:
        logger.debug("tenant_filtered_query: rewrote query for tenant isolation")
    return rewritten, params


def resolve_tenant_id(conn=None, explicit_tenant: str | None = None) -> str:
    """Centralized tenant resolver shared across search, embedding, and KG modules.

    Resolution order:
      1. ``explicit_tenant`` (when provided and non-empty)
      2. Bound ``tenant_id()`` SQLite UDF on ``conn`` (when ``conn`` is not None)
      3. ``agent_context.get_agent().tenant_id`` ONLY (never ``ctx.agent_id``)
      4. In ``MEMORY_AUTH_MODE=closed``, raise ``PermissionError``; otherwise ``"default"``.
    """
    import os

    if explicit_tenant is not None and str(explicit_tenant).strip():
        return str(explicit_tenant).strip()

    if conn is not None:
        try:
            row = conn.execute("SELECT tenant_id()").fetchone()
            if row and row[0] and str(row[0]).strip():
                return str(row[0]).strip()
        except Exception as exc:
            logger.debug("resolve_tenant_id: SELECT tenant_id() failed on %s: %s", type(conn).__name__, exc)

    try:
        from agent_context import get_agent

        ctx = get_agent()
        ctx_tenant = getattr(ctx, "tenant_id", None)
        if ctx_tenant and str(ctx_tenant).strip():
            return str(ctx_tenant).strip()
    except Exception as exc:
        logger.warning("resolve_tenant_id: failed reading agent_context: %s", exc)

    if os.environ.get("MEMORY_AUTH_MODE", "").strip().lower() == "closed":
        raise PermissionError("Unable to verify tenant_id in closed auth mode")

    return "default"


_resolve_tenant_id = resolve_tenant_id


def _replace_from_memories_select(sql: str) -> str:
    """Replace ``FROM memories``, ``JOIN memories``, and comma-joined ``memories``.

    Handles optional schema prefix (``main.memories``) and quoted identifiers
    (``"memories"``, ``[memories]``, `` `memories` ``), while skipping single-quoted
    SQL string literals and avoiding false positives on ``memories_fts``,
    ``memory_chunks``, ``UPDATE memories``, or ``INSERT INTO memories``.
    """
    import re

    literal_or_ident = re.compile(
        r"('(?:''|[^'])*')"
        r"|(\b(?:FROM|JOIN)\s+)(?:(?:main|temp)\.)?(?:memories|\"memories\"|\[memories\]|`memories`)(?=\s|$|[(;,)])"
        r"|(\bFROM\s+[^;()]+?,\s*)(?:(?:main|temp)\.)?(?:memories|\"memories\"|\[memories\]|`memories`)(?=\s|$|[(;,)])",
        flags=re.IGNORECASE,
    )

    def _sub(match: re.Match[str]) -> str:
        if match.group(1) is not None:
            return match.group(1)
        if match.group(2) is not None:
            return f"{match.group(2)}tenant_memories"
        return f"{match.group(3)}tenant_memories"

    return literal_or_ident.sub(_sub, sql)


def tenant_memories_for(conn) -> str:
    """Return the correct table/view name for tenant-scoped memory reads.

    Always returns ``"tenant_memories"`` — the TEMP VIEW that already
    filters by ``tenant_id()``.  The view is created by ``infra/db.py``
    on every connection checkout.

    Callers should use this in f-string queries::

        table = tenant_memories_for(conn)
        rows = conn.execute(
            f"SELECT id, content FROM {table} WHERE deleted_at IS NULL"
        ).fetchall()

    Args:
        conn: The SQLite connection (unused currently; reserved for future
              connection introspection if the view isn't available).

    Returns:
        ``"tenant_memories"``
    """
    return "tenant_memories"


def install_tenant_context(conn, tenant_id: str | None = None) -> str:
    """Install the tenant isolation primitives on a raw sqlite3 connection.

    Cron scripts and other subprocesses open their own ``sqlite3.connect`` and
    therefore do NOT share the worker's pooled connection (which already has the
    ``tenant_id()`` UDF + ``tenant_memories`` TEMP VIEW installed).  Without this
    call, a bare ``FROM memories`` in such a subprocess reads EVERY tenant's rows,
    breaking multi-tenant isolation.

    Call this immediately after opening the connection::

        conn = sqlite3.connect(str(db_path))
        from infra.tenant_query import install_tenant_context
        install_tenant_context(conn, os.environ.get("MEMORY_CRON_TENANT_ID"))

    The tenant is resolved as follows:
      * ``tenant_id`` arg (highest priority) — e.g. from ``MEMORY_CRON_TENANT_ID``
      * ``MEMORY_TENANT_ID`` env var (legacy/operator override)
      * default ``"default"`` — single-tenant behaviour unchanged.

    When the tenant is ``"default"`` the view returns all rows with
    ``tenant_id = 'default'`` (the correct single-tenant scope).

    Returns the resolved tenant id.

    Side effects: installs the ``tenant_id()`` UDF and creates the
    ``tenant_memories`` TEMP VIEW on ``conn``.  Idempotent: safe to call
    repeatedly.  Raises nothing — failures are logged and swallowed so a
    missing UDF never crashes a cron script that doesn't need it.
    """
    import os

    resolved = tenant_id or os.environ.get("MEMORY_CRON_TENANT_ID")
    if not resolved:
        resolved = os.environ.get("MEMORY_TENANT_ID") or "default"

    closed_mode = os.environ.get("MEMORY_AUTH_MODE", "").lower() == "closed"
    try:
        from infra.db import _setup_tenant_view

        _setup_tenant_view(conn, resolved, fail_closed=closed_mode)
    except Exception as e:
        if closed_mode:
            logger.error(
                "install_tenant_context failed closed for tenant=%s on %s: %s",
                resolved,
                type(conn).__name__,
                e,
            )
            raise
        logger.warning(
            "install_tenant_context: failed to install tenant view "
            "for tenant=%s on %s: %s",
            resolved,
            type(conn).__name__,
            e,
        )
    return resolved
