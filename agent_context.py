#!/usr/bin/env python3
"""Agent context manager — per-agent memory scoping with namespace isolation.

Provides:
- agent_context.create("agent-name") → isolated namespace
- agent_context.get() → current agent ID
- scope_note_id(note_id) → namespaced note ID
- agent_save / agent_search — scoped save/search with isolation guarantees

For CRDT-based collaborative editing across agents, see ``crdt_merge.py``.
For temporal contradiction resolution, see ``temporal_resolver.py``.

Designed to work alongside the existing memory system without breaking
single-agent code. When no agent is configured, all operations work as
before (default = "default" agent namespace).
"""

from __future__ import annotations

import os
import re
import sys
import threading
from dataclasses import dataclass
from typing import Optional, cast
import logging

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Thread-local current agent context
# ---------------------------------------------------------------------------

_AGENT_CONTEXT: threading.local = threading.local()
_AGENT_LOCK = threading.Lock()
_AGENT_REGISTRY: dict[str, dict] = {}  # agent_id -> metadata
_default_fallback_emitted = False


from contextlib import contextmanager


@dataclass(frozen=True)
class AgentContext:
    """Immutable agent identity for memory scoping."""

    agent_id: str
    display_name: str = ""
    parent_agent: Optional[str] = None
    namespace: str = ""
    principal_id: Optional[str] = None
    tenant_id: Optional[str] = None


@contextmanager
def temporary_agent_context(
    agent_id: str,
    principal_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
):
    """Temporarily bind the thread-local agent context to *agent_id*.

    Restores the previous context on exit.  Use this when an
    ``AgentMemory`` instance needs to run operations scoped to its own
    agent identity without permanently overwriting the thread-local
    state (which would break other instances sharing the same thread).
    """
    prev = getattr(_AGENT_CONTEXT, "current", None)
    prev_from_env = getattr(_AGENT_CONTEXT, "from_env", None)
    try:
        if (
            prev
            and not prev_from_env
            and prev.agent_id == agent_id
            and (tenant_id is None or prev.tenant_id == tenant_id)
        ):
            yield prev
            return
        ctx = AgentContext(
            agent_id=agent_id,
            display_name=agent_id,
            namespace=agent_id,
            principal_id=principal_id or agent_id,
            tenant_id=tenant_id,
        )
        _AGENT_CONTEXT.current = ctx
        _AGENT_CONTEXT.from_env = False
        yield ctx
    finally:
        if prev is not None:
            _AGENT_CONTEXT.current = prev
        else:
            try:
                del _AGENT_CONTEXT.current
            except AttributeError:
                pass
        if prev_from_env is not None:
            _AGENT_CONTEXT.from_env = prev_from_env
        else:
            try:
                del _AGENT_CONTEXT.from_env
            except AttributeError:
                pass


def init_agent(
    agent_id: str,
    display_name: str = "",
    parent_agent: Optional[str] = None,
    namespace: str = "",
    principal_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
    db_path: Optional[str | object] = None,
) -> AgentContext:
    """Register and activate an agent context.

    All subsequent save/search operations will be scoped to this agent
    until ``clear_agent()`` is called or the thread exits.

    Also writes a row to the persistent ``agent_registry_crdt`` table
    for cross-agent discovery via sync.  The DB write is best-effort
    (silently skipped if the table does not yet exist, e.g. during
    early bootstrap before migrations run).

    Args:
        agent_id: Globally unique agent identifier.
        display_name: Human-readable name (optional).
        principal_id: RBAC principal ID (optional, defaults to agent_id).
        parent_agent: ID of the agent that spawned this one (optional).
        namespace: Override the default namespace derived from agent_id.
        tenant_id: Tenant identity for multi-tenant isolation (optional).
        db_path: Optional target DB path for persistence (defaults to config DB).
    """
    ctx = AgentContext(
        agent_id=agent_id,
        display_name=display_name or agent_id,
        parent_agent=parent_agent,
        namespace=namespace or agent_id,
        principal_id=principal_id or agent_id,
        tenant_id=tenant_id,
    )
    with _AGENT_LOCK:
        _AGENT_REGISTRY[agent_id] = {
            "display_name": ctx.display_name,
            "parent_agent": parent_agent,
            "namespace": ctx.namespace,
            "created_at": __import__("time").time(),
        }
    _AGENT_CONTEXT.current = ctx
    _AGENT_CONTEXT.from_env = False

    # Best-effort persistent write for cross-agent discovery via sync.
    _persist_agent_registration(
        agent_id,
        ctx.display_name,
        parent_agent,
        ctx.namespace,
        db_path=db_path,
        tenant_id=tenant_id,
    )

    # Auto-register as RBAC principal so the agent can read/write memories.
    _auto_register_rbac_principal(
        agent_id,
        ctx.display_name,
        db_path=db_path,
        tenant_id=tenant_id,
    )

    logger.info("agent_context: activated %s (namespace=%s)", agent_id, ctx.namespace)
    return ctx


def _is_protected_prod_db_path(db: object) -> bool:
    """Return True if *db* resolves inside a live prod or repo memory/data dir."""
    try:
        from pathlib import Path as _Path

        resolved = _Path(str(db)).expanduser().resolve()
        repo_root = _Path(__file__).resolve().parent
        app_support = _Path.home() / "Library" / "Application Support" / "AgenticMemory"
        cfg_dir = _Path.home() / ".config" / "agentic-memory"
        for protected in (
            app_support / "data",
            app_support / "memory",
            cfg_dir / "data",
            cfg_dir / "memory",
            repo_root / "data",
            repo_root / "memory",
        ):
            try:
                resolved.relative_to(protected.resolve())
                return True
            except ValueError:
                continue
    except Exception:
        return False
    return False


def _skip_prod_write_in_pytest(db: object) -> bool:
    """Return True when running under pytest against a protected prod DB without opt-in."""
    if "pytest" not in sys.modules and not os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    if os.environ.get("MEMORY_ALLOW_PROD_DB_WRITE", "").strip() == "1":
        return False
    return _is_protected_prod_db_path(db)


def _persist_agent_registration(
    agent_id: str,
    display_name: str,
    parent_agent: Optional[str],
    namespace: str,
    db_path: Optional[str | object] = None,
    tenant_id: Optional[str] = None,
) -> None:
    """Write an agent identity row to ``agent_registry_crdt``.

    Best-effort: silently skips if the table doesn't exist yet
    (pre-migration bootstrap) or the DB path isn't available.
    """
    _now = __import__("time").time()
    effective_tenant = tenant_id or "default"
    try:
        from pathlib import Path as _Path
        import sqlite3

        if db_path is not None:
            db = _Path(str(db_path))
        else:
            from infra._lazy_imports import get_config as _get_config

            cfg = _get_config()
            db = _Path(str(cfg.db_path))
        if _skip_prod_write_in_pytest(db):
            logger.debug(
                "agent_context: skipped _persist_agent_registration for %s on protected prod DB under pytest",
                agent_id,
            )
            return
        if not db.exists():
            return
        conn = sqlite3.connect(str(db), timeout=5)
        try:
            conn.execute(
                """INSERT OR REPLACE INTO agent_registry_crdt
                   (agent_id, display_name, parent_agent, namespace,
                    logical_clock, version_vector, last_seen, is_deleted, tenant_id)
                   VALUES (?, ?, ?, ?, 1, '{}', ?, 0, ?)""",
                (agent_id, display_name, parent_agent or "", namespace, _now, effective_tenant),
            )
            conn.commit()
        except sqlite3.OperationalError:
            pass  # table doesn't exist yet (pre-migration)
        finally:
            try:
                conn.close()
            except Exception:
                pass
    except Exception as exc:
        logger.warning("agent_context: failed to persist agent registration for %s: %s", agent_id, exc)


def _auto_register_rbac_principal(
    agent_id: str,
    display_name: str,
    db_path: Optional[str | object] = None,
    tenant_id: Optional[str] = None,
) -> None:
    """Auto-register agent as an RBAC principal in open mode only.

    Strictly enabled only when ``MEMORY_AUTH_MODE == "open"``; every other
    value (including default ``"closed"``, empty string, or ``"strict"``)
    disables auto-registration even if ``MEMORY_ALLOW_AUTO_REGISTER_PRINCIPAL=1``
    is set.  Role grants route through ``infra.rbac.grant_role`` so
    ``principal_roles_audit`` records every grant.

    Also refuses to open live production DB paths under pytest unless
    ``MEMORY_ALLOW_PROD_DB_WRITE=1`` is explicitly set.
    """
    auth_mode = os.environ.get("MEMORY_AUTH_MODE", "closed").strip().lower() or "closed"
    if auth_mode != "open":
        logger.debug(
            "agent_context: RBAC auto-register disabled (auth_mode=%s) for %s",
            auth_mode,
            agent_id,
        )
        return

    principal_id = agent_id.lower()
    effective_tenant = tenant_id or "default"
    try:
        from pathlib import Path as _Path
        import sqlite3

        if db_path is not None:
            db = _Path(str(db_path))
        else:
            from infra._lazy_imports import get_config as _get_config

            cfg = _get_config()
            db = _Path(str(cfg.db_path))
        if _skip_prod_write_in_pytest(db):
            logger.debug(
                "agent_context: skipped RBAC auto-register for %s on protected prod DB under pytest",
                principal_id,
            )
            return
        if not db.exists():
            return
        conn = sqlite3.connect(str(db), timeout=5)
        try:
            # Skip if principal already exists
            existing = conn.execute(
                "SELECT id FROM principals WHERE id = ?", (principal_id,)
            ).fetchone()
            if existing:
                return

            # Create principal
            conn.execute(
                "INSERT OR IGNORE INTO principals (id, kind, display_name, tenant_id, created_at, updated_at) "
                "VALUES (?, 'agent', ?, ?, datetime('now'), datetime('now'))",
                (principal_id, display_name, effective_tenant),
            )
            conn.commit()

            # Route grants through infra.rbac.grant_role so principal_roles_audit records them
            from infra.rbac import grant_role

            for role_id in ("role_memory_read", "role_memory_write", "role_memory_delete"):
                role_exists = conn.execute(
                    "SELECT 1 FROM roles WHERE id = ?", (role_id,)
                ).fetchone()
                if role_exists:
                    grant_role(conn, principal_id, role_id, granted_by="auto-register")

            logger.info("agent_context: auto-registered RBAC principal '%s' with read+write+delete", principal_id)
        except sqlite3.OperationalError:
            pass  # RBAC tables don't exist yet (pre-migration)
        finally:
            try:
                conn.close()
            except Exception:
                pass
    except Exception as exc:
        logger.debug("agent_context: RBAC auto-register skipped for %s: %s", agent_id, exc)


def get_agent() -> AgentContext:
    """Return the current agent context, or a default singleton.

    In MCP server mode (FastMCP), tool calls run in a thread pool where
    each thread has its own thread-local storage.  On first access per
    thread, we read ``MEMORY_AGENT_ID`` from the process environment and
    cache the result for that thread.  This ensures every tool call
    resolves the correct agent identity without requiring an explicit
    ``init_agent()`` call in every thread.

    If the env var changes after initial cache, the stale entry is
    re-resolved so that a process-level update (e.g. re-spawning with
    a different identity) takes effect without restarting the thread.
    """
    try:
        val = getattr(_AGENT_CONTEXT, "current", None)
        from_env = getattr(_AGENT_CONTEXT, "from_env", False)
        if isinstance(val, AgentContext):
            # Staleness check: re-read env to detect identity changes ONLY if context was set from env
            if from_env:
                env_agent = os.environ.get("MEMORY_AGENT_ID", "").strip()
                if env_agent and val.agent_id != env_agent:
                    ctx = AgentContext(agent_id=env_agent, namespace=env_agent, principal_id=env_agent)
                    _AGENT_CONTEXT.current = ctx
                    _AGENT_CONTEXT.from_env = True
                    _AGENT_REGISTRY[ctx.agent_id] = {
                        "display_name": ctx.agent_id,
                        "parent_agent": None,
                        "namespace": ctx.namespace,
                        "created_at": __import__("time").time(),
                    }
                    return ctx
            return val
        raise AttributeError
    except AttributeError:
        env_agent = os.environ.get("MEMORY_AGENT_ID", "").strip()
        if env_agent:
            ctx = AgentContext(agent_id=env_agent, namespace=env_agent, principal_id=env_agent)
            _AGENT_CONTEXT.from_env = True
        else:
            global _default_fallback_emitted
            if not _default_fallback_emitted:
                logger.warning(
                    "agent_context: no agent set in this thread and "
                    "MEMORY_AGENT_ID not set. Falling back to 'default'."
                )
                _default_fallback_emitted = True
            ctx = AgentContext(agent_id="default", namespace="default")
            _AGENT_CONTEXT.from_env = False
        _AGENT_CONTEXT.current = ctx
        _AGENT_REGISTRY[ctx.agent_id] = {
            "display_name": ctx.agent_id,
            "parent_agent": None,
            "namespace": ctx.namespace,
            "created_at": __import__("time").time(),
        }
        return ctx


def clear_agent() -> None:
    """Clear the current thread's agent context (reverts to default)."""
    try:
        del _AGENT_CONTEXT.current
    except AttributeError:
        pass
    try:
        del _AGENT_CONTEXT.from_env
    except AttributeError:
        pass


def list_agents() -> dict[str, dict]:
    """Return all registered agent contexts.

    Merges in-memory (current process) agents with persisted agent
    registry entries from the DB for cross-agent discovery.
    """
    result = {}
    with _AGENT_LOCK:
        result.update(dict(_AGENT_REGISTRY))

    # Supplement with persisted entries from agent_registry_crdt
    try:
        from pathlib import Path as _Path
        import sqlite3

        from infra._lazy_imports import get_config as _get_config

        cfg = _get_config()
        db = _Path(str(cfg.db_path))
        if db.exists():
            conn = sqlite3.connect(str(db), timeout=5)
            try:
                rows = conn.execute(
                    """SELECT agent_id, display_name, parent_agent, namespace, last_seen
                       FROM agent_registry_crdt
                       WHERE is_deleted = 0 AND tenant_id = 'default'""",
                ).fetchall()
                for row in rows:
                    aid = row[0]
                    if aid not in result:
                        result[aid] = {
                            "display_name": row[1],
                            "parent_agent": row[2] or None,
                            "namespace": row[3],
                            "last_seen": row[4],
                        }
            except sqlite3.OperationalError:
                pass  # table doesn't exist yet
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
    except Exception:
        pass

    return result


# ---------------------------------------------------------------------------
# Note ID scoping helpers
# ---------------------------------------------------------------------------


def scope_note_id(note_id: str) -> str:
    """Prefix a note ID with the current agent namespace.

    ``"lessons/foo"`` (default agent) stays ``"lessons/foo"``.
    ``"lessons/foo"`` (agent ``"coder-1"``) becomes ``"agents/coder-1/lessons/foo"``.

    Keeps note IDs unique across agents without collisions.
    """
    ctx = get_agent()
    if ctx.namespace == "default" or ctx.namespace is None:
        return note_id
    if note_id.startswith("agents/"):
        return note_id  # already scoped
    return f"agents/{ctx.namespace}/{note_id}"


def unscope_note_id(note_id: str) -> str:
    """Strip the agent namespace prefix from a note ID.

    ``"agents/coder-1/lessons/foo"`` → ``"lessons/foo"``.
    Returns the original if not scoped.
    """
    if note_id.startswith("agents/") and note_id.count("/") >= 2:
        return note_id.split("/", 2)[2]
    return note_id


def agent_filter_clause(column: str = "m.source_file") -> str:
    """Return a SQL WHERE fragment to filter by the current agent namespace.

    When the default agent is active, returns ``"1=1"`` (no filter).
    For scoped agents, returns a LIKE condition against the note ID prefix.

    Namespace is validated against ``[A-Za-z0-9._-]+`` to prevent SQL injection
    via f-string interpolation into the LIKE clause.
    """
    ctx = get_agent()
    if ctx.namespace == "default":
        return "1=1"
    ns = ctx.namespace
    if not re.fullmatch(r"[A-Za-z0-9._-]+", ns):
        raise ValueError(f"Invalid namespace: {ns!r} (expected [A-Za-z0-9._-]+)")
    prefix = f"agents/{ns}/"
    return f"{column} LIKE '{prefix}%'"


# ---------------------------------------------------------------------------
# Minimal MCP-compatible save / search wrappers
# ---------------------------------------------------------------------------


def agent_save(content: str, category: str, title_slug: str, **kwargs):
    """Save a memory scoped to the current agent.

    Wraps ``save_pipeline.save_memory`` with automatic note ID scoping.
    """
    from infra._lazy_imports import save_memory_auto, SaveRequest

    scoped_slug = scope_note_id(title_slug)
    _now_iso = kwargs.pop("_now_iso", None)
    _conn = kwargs.pop("_conn", None)
    kwargs.pop("metadata_json", None)
    return save_memory_auto(
        SaveRequest(
            content=content,
            category=category,
            title_slug=scoped_slug,
            **kwargs,
        ),
        _now_iso=_now_iso,
        _conn=_conn,
    )


def agent_search(query: str, limit: int = 5, rerank: bool = True, include_global: bool = False) -> dict:
    """Search memories scoped to the current agent.

    Wraps ``search_pipeline.search_memories`` with automatic agent
    namespace filtering. Returns the same dict shape as search_memories.

    Args:
        query: Search query string.
        limit: Max results to return.
        rerank: Whether to apply cross-encoder reranking.
        include_global: If True, include global (cross-agent) memories in
            results alongside agent-scoped ones. Defaults to False to
            prevent cross-agent globals from leaking into agent-scoped
            searches. Callers that explicitly need cross-agent context
            should pass include_global=True.
    """
    from infra._lazy_imports import search_memories, get_config
    from pathlib import Path

    ctx = get_agent()
    # Over-fetch when post-filtering by namespace to avoid starving results.
    # The post-filter may remove non-matching entries, leaving fewer than
    # the requested limit.
    fetch_limit = limit * 4 if ctx.namespace != "default" else limit

    db_path = Path(get_config().db_path)
    result = search_memories(
        db_path=db_path,
        query=query,
        limit=fetch_limit,
        include_global=include_global,
        rerank=rerank,
    )
    # Post-filter by agent namespace if not in default
    if ctx.namespace != "default":
        prefix = f"agents/{ctx.namespace}/"
        if isinstance(result, dict) and "results" in result:
            filtered = [
                r for r in result["results"] if r.get("id", "").startswith(prefix)
            ]
            result["results"] = filtered[:limit]
            result["total"] = len(filtered)
            result["count"] = len(result["results"])
    return cast(dict, result)
