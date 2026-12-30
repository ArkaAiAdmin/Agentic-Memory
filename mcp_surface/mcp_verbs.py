"""17-tool agent surface for agentic memory.

Each tool is a thin @mcp.tool() wrapper around existing functionality
with sensible defaults so the agent can call it with 1-2 params.

The underlying ADMIN tools are still accessible via
memory_advanced(operation="...") for power users.

Tools (17 + 1 escape hatch (memory_advanced)):
  memory_search, memory_save, memory_delete, memory_recall, memory_note,
  memory_learn, memory_audit, memory_organize, memory_share,
  memory_graph, memory_profile, memory_session_start, memory_review_beliefs,
  memory_curate_autosave, memory_health_check, memory_system_health,
  memory_advanced

Phase A (2026-07-01): These 17 tools are the entire agent-facing MCP
surface. The 80+ legacy tools are callable through memory_advanced.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any, cast

from mcp_surface.mcp_common import (
    GLOBAL_MEM_DIR,
    _err,
    classify_exception,
    ErrorCode,
    get_memory_paths,
    logger,
    with_audit,
)
from mcp_surface.mcp_instance import mcp

# ---------------------------------------------------------------------------
# RBAC authorization helpers
# ---------------------------------------------------------------------------

def _resolve_auth_db_path() -> str | None:
    """Resolve the DB path for RBAC authorization checks."""
    try:
        db_path = _resolve_db_path()
        return str(db_path) if db_path and db_path.exists() else None
    except Exception:
        return None


def _get_principal_from_context() -> str | None:
    """Resolve the current principal for RBAC + audit logging.

    The :class:`~agent_context.AgentContext` dataclass carries the
    per-thread agent identity (``agent_id``, ``display_name``, etc.).
    ``principal_id`` is not a native field on that dataclass; the agent
    identity and the principal are one and the same in the current
    implementation, so ``agent_id`` is returned as the principal id.

    Returns ``None`` when no agent context has been activated (e.g.
    unauthenticated mode).
    """
    try:
        from agent_context import get_agent

        ctx = get_agent()
        agent_id = getattr(ctx, "agent_id", None)
        if agent_id:
            return str(agent_id).lower()
    except Exception as _agent_exc:
        logger.debug("mcp_verbs: agent_context unavailable: %s", _agent_exc)
    return None


def _check_authorization(action: str, resource: str = "memory") -> str | None:
    """Check RBAC authorization. Returns error string if denied, None if allowed.

    Fail-closed: returns an error (deny) on any exception, including when
    the authorizer module is not installed. Only allows access when the
    authorizer explicitly grants it.
    """
    try:
        from infra.authorizer import mcp_authorize, log_authorization_decision

        principal_id = _get_principal_from_context()
        db_path = _resolve_auth_db_path()

        allowed = mcp_authorize(
            principal_id=principal_id,
            action=action,
            resource=resource,
            db_path=db_path,
        )
        if not allowed:
            log_authorization_decision(
                principal_id=principal_id,
                action=action,
                resource=resource,
                allowed=False,
                db_path=db_path,
            )
            return _err(
                ErrorCode.AUTHORIZATION_DENIED,
                f"Not authorized for '{action}' on '{resource}'. "
                f"Principal '{principal_id or 'anonymous'}' lacks the required role.",
            )
        # Log successful authorization too
        log_authorization_decision(
            principal_id=principal_id,
            action=action,
            resource=resource,
            allowed=True,
            db_path=db_path,
        )
        return None
    except Exception as exc:
        # Fail-closed: RBAC errors must not grant access
        logger.warning("_check_authorization failed (fail-closed): %s", exc)
        return _err(
            ErrorCode.AUTHORIZATION_DENIED,
            f"RBAC check failed for '{action}' on '{resource}'. Authorization denied (fail-closed).",
        )

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _validate_db_anchor(p: Path, source_label: str = "database path") -> Path:
    """Validate that resolved db path is within allowed storage anchors.

    Note: Check-then-open (TOCTOU) is accepted here as an in-process pre-flight boundary,
    since the database connection is subsequently opened via SQLite OS filesystem APIs
    within the same process lifecycle.
    """
    if p.suffix.lower() not in (".db", ".sqlite", ".sqlite3"):
        raise ValueError(f"Invalid database file extension in {source_label}: {p.suffix}")
    _allowed_roots = [
        GLOBAL_MEM_DIR.resolve(),
        Path.home().resolve(),
        Path.cwd().resolve(),
        Path(tempfile.gettempdir()).resolve(),
    ]
    try:
        _, local_mem, _ = get_memory_paths()
        _allowed_roots.append(local_mem.resolve())
    except Exception as _roots_exc:
        logger.debug("mcp_verbs: local memory path unavailable for allowed roots: %s", _roots_exc)
    if not any(r == p or r in p.parents for r in _allowed_roots):
        raise ValueError(f"Path escape: {source_label} '{p}' is outside allowed anchors")
    return p


def _resolve_db_path(db_path: str | None = None, is_global: bool = False) -> Path:
    """Resolve the SQLite database path with deterministic priority:

    1. Explicit db_path argument
    2. MEMORY_DB_PATH env var (for multi-agent isolation)
    3. Global path (if is_global)
    4. Default memory/memory.db
    """
    if db_path:
        p = Path(db_path).resolve()
        return _validate_db_anchor(p, "database path")
    env_path = os.environ.get("MEMORY_DB_PATH")
    if env_path:
        p = Path(env_path).resolve()
        return _validate_db_anchor(p, "MEMORY_DB_PATH")
    if is_global:
        return (GLOBAL_MEM_DIR / "memory.db").resolve()
    _, local_mem, _ = get_memory_paths()
    return (local_mem / "memory.db").resolve()


def _auto_slug(content: str) -> str:
    """Generate a short slug from content for auto-naming."""
    ts = time.strftime("%Y%m%d_%H%M%S")
    h = hashlib.md5(content.encode()).hexdigest()[:4]
    return f"auto-{ts}-{h}"


def _wrap_db_error(verb_name: str, e: Exception) -> str:
    """Classify a DB exception and return a structured error envelope."""
    code = classify_exception(e)
    msg = str(e).strip() or type(e).__name__
    return _err(code, f"{verb_name}: {msg}")


# ---------------------------------------------------------------------------
# Verbs
# ---------------------------------------------------------------------------


@mcp.tool()
@with_audit("memory_search")
def memory_search(
    query: str,
    category: str = "",
    limit: int = 5,
    include_global: bool | None = None,
    mode: str = "fts",
    tenant_id: str = "default",
    belief_status: str | None = None,
    epistemic_source: str | None = None,
    fact_type: str | None = None,
    memory_source: str | None = None,
    shared_with_me: bool = False,
    tags: list[str] | None = None,
    project: str = "",
    light: bool = True,
    rerank: bool = False,
) -> str:
    """Search memories (primary recall; checks pending CQRS journal entries if main returns empty).

    query: natural-language (req). category: e.g. lessons/decisions. limit: max (5). include_global: global scope (True for default agent). mode: fts|hybrid|semantic|facts|graph. belief_status: active|retracted|deprecated|unconfirmed. epistemic_source: agent|auto_save|hook|import|cron. fact_type: observation|agent_inference|external_stated|hypothesis|derived. memory_source: agent|auto_save|import. shared_with_me: include shared pool. tags: filter list. project: metadata.project slug. light: skip rerank (True). rerank: cross-encoder when light=False.
    """
    auth_err = _check_authorization("search", "memory")
    if auth_err:
        return auth_err
    if include_global is None:
        try:
            from agent_context import get_agent
            _ctx = get_agent()
            include_global = True
        except (ImportError, Exception):
            include_global = True
    try:
        from search.orchestrator import search_memories

        db_path = _resolve_db_path()
        result = search_memories(
            db_path=db_path,
            query=query,
            limit=limit,
            include_global=include_global,
            tenant_id=tenant_id,
            belief_status=belief_status,
            epistemic_source=epistemic_source,
            fact_type=fact_type,
            memory_source=memory_source,
            category=category,
            tags=tags,
            project=project,
            light=light,
            rerank=rerank,
            shared_with_me=shared_with_me,
            mode=mode,
        )
        output = cast(str, result.get("output", str(result)))

        # Append pending CQRS journal entries if available
        from config import get_config
        if getattr(get_config(), "write_journal", False):
            try:
                pending = _supplement_with_pending(db_path, query, limit)
            except Exception as e:
                logger.warning("Unhandled exception in memory_search: %s", e)
                pending = []
            if pending:
                rows = "\n".join(
                    f"- [{r.get('category','')}/{r.get('title_slug','')}] {r.get('content','')[:120]}"
                    for r in pending
                )
                output = (output or "") + (
                    f"\n\nPending writes (not yet materialized — CQRS journal):\n{rows}"
                )

        # Format results to match TypeScript client parser expectations:
        # "N. [note_id] category/title — content..."
        items = result.get("results", [])
        if items:
            lines = []
            for i, r in enumerate(items[:limit], 1):
                note_id = r.get("id", "unknown")
                cat = r.get("category", "")
                src = r.get("source_file", "")
                content_preview = (r.get("content", "") or "")[:120].replace("\n", " ")
                lines.append(f"{i}. [{note_id}] {cat}/{src} — {content_preview}")
            output = "\n".join(lines)
        elif not output.strip():
            output = "No memories found."

        if len(output) > 4096:
            output = output[:4096] + f"\n\n[... {len(items)} total results]"

        return output
    except Exception as e:
        logger.exception("in memory_search verb")
        return _wrap_db_error("memory_search", e)


def _supplement_with_pending(db_path: Path, query: str, limit: int) -> list[dict]:
    """Return recent pending journal entries matching query for read-your-writes visibility."""
    journal_path = db_path.parent / "journal.db"
    if not journal_path.exists():
        return []
    from config import get_config
    if not getattr(get_config(), "write_journal", False):
        return []
    try:
        from infra.db import open_db
        import sqlite3
        def _escape_like(s: str) -> str:
            return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

        with open_db(journal_path, timeout=30.0, pooled=True, write=False) as _conn:
            _conn.row_factory = sqlite3.Row
            _rows = _conn.execute(
                "SELECT note_id, content, category, title_slug, tags, importance, created_at "
                "FROM write_journal WHERE status='pending' AND content LIKE ? ESCAPE '\\' "
                "ORDER BY created_at DESC LIMIT ?",
                (f"%{_escape_like(query)}%", limit),
            ).fetchall()
            return [
                {
                    "note_id": r["note_id"],
                    "content": r["content"],
                    "category": r["category"],
                    "title_slug": r["title_slug"],
                    "tags": json.loads(r["tags"]) if r["tags"] else [],
                    "importance": r["importance"],
                    "created_at": r["created_at"],
                    "_pending": True,
                }
                for r in _rows
            ]
    except Exception as e:
        logger.warning("Unhandled exception in _supplement_with_pending: %s", e)
        return []


def _is_caller_cross_tenant_admin() -> bool:
    """Return True only when the authenticated principal holds a cross-tenant admin role."""
    try:
        principal_id = _get_principal_from_context()
        if not principal_id:
            return False
        auth_db = _resolve_auth_db_path()
        if not auth_db:
            return False
        from infra.authorizer import _is_cross_tenant_admin
        from infra.db import open_db

        with open_db(Path(auth_db), timeout=5.0, write=False) as conn:
            return bool(_is_cross_tenant_admin(conn, principal_id))
    except Exception as exc:
        logger.debug("_is_caller_cross_tenant_admin check failed: %s", exc)
        return False


def _resolve_tenant_for_verb(explicit_tenant: str | None = None) -> tuple[str | None, str | None]:
    """Resolve authenticated tenant_id FIRST; reject mismatched explicit_tenant unless admin.

    Returns ``(tenant_id, error_str)``. When ``error_str`` is non-None the
    caller must return it immediately without running any DB query.
    """
    auth_tenant: str | None = None
    try:
        from agent_context import get_agent

        _ctx = get_agent()
        ctx_tenant = getattr(_ctx, "tenant_id", None)
        if ctx_tenant and str(ctx_tenant).strip():
            auth_tenant = str(ctx_tenant).strip()
    except Exception as ctx_exc:
        logger.warning("mcp_verbs: failed to read agent tenant context: %s", ctx_exc)
    if not auth_tenant:
        env_tenant = os.environ.get("MEMORY_TENANT_ID") or os.environ.get("MEMORY_CRON_TENANT_ID")
        if env_tenant and env_tenant.strip():
            auth_tenant = env_tenant.strip()

    clean_explicit = explicit_tenant.strip() if isinstance(explicit_tenant, str) and explicit_tenant.strip() else None

    if auth_tenant:
        if clean_explicit and clean_explicit != auth_tenant:
            if not _is_caller_cross_tenant_admin():
                return None, _err(
                    ErrorCode.AUTHORIZATION_DENIED,
                    f"Cross-tenant access denied: authenticated tenant '{auth_tenant}' cannot access '{clean_explicit}'",
                )
            return clean_explicit, None
        return auth_tenant, None

    auth_mode = os.environ.get("MEMORY_AUTH_MODE", "").strip().lower()
    if auth_mode == "closed":
        return None, _err(
            ErrorCode.AUTHORIZATION_DENIED,
            "Unable to verify tenant_id in closed auth mode",
        )
    return clean_explicit or "default", None


def _strip_leading_frontmatter(text: str) -> str:
    """Remove a leading newline-delimited YAML frontmatter block only."""
    match = re.match(r"^---\r?\n.*?\r?\n---\r?\n", text, flags=re.DOTALL)
    if match:
        return text[match.end():]
    return text


@mcp.tool()
@with_audit("memory_save")
def memory_save(
    content: str,
    category: str = "lessons",
    title_slug: str = "",
    tags: list[str] | None = None,
    pinned: bool = False,
    importance: int = 3,
    is_global: bool = False,
    safety_wiring: bool = True,
    idempotency_key: str | None = None,
    **kwargs: Any,
) -> str:
    """Save a memory note. category: lessons|decisions|projects|preferences|sessions. title_slug: auto if empty. pinned: hot tier. importance: 1-5. is_global: global store. safety_wiring: must stay True (SEC-015). idempotency_key: optional UUIDv4 dedup key."""
    auth_err = _check_authorization("write", "memory")
    if auth_err:
        return auth_err
    if not safety_wiring:
        return _err(
            ErrorCode.AUTHORIZATION_DENIED,
            "safety_wiring cannot be disabled via memory_save",
        )
    if not content or not content.strip():
        return _err(ErrorCode.INVALID_PARAMS, "content cannot be empty")
    try:
        imp_val = int(importance)
        if not (1 <= imp_val <= 5):
            return _err(ErrorCode.INVALID_PARAMS, "importance must be an integer between 1 and 5")
        importance = imp_val
    except (ValueError, TypeError):
        return _err(ErrorCode.INVALID_PARAMS, "importance must be an integer between 1 and 5")
    resolved_tenant, tenant_err = _resolve_tenant_for_verb(None)
    if tenant_err or resolved_tenant is None:
        return tenant_err or _err(ErrorCode.AUTHORIZATION_DENIED, "Unable to verify tenant_id")
    try:
        from infra.idempotency import get_idempotent_result, set_idempotent_result
        if idempotency_key:
            cached = get_idempotent_result(idempotency_key, tenant_id=resolved_tenant)
            if cached:
                return json.dumps(cached)

        from save_pipeline import save_memory_auto, SaveValidationError
        slug = title_slug or _auto_slug(content)
        save_extra: dict[str, Any] = {}
        if kwargs.get("metadata") is not None:
            save_extra["metadata"] = kwargs["metadata"]
        if kwargs.get("project"):
            save_extra["project"] = str(kwargs["project"])
        try:
            result = save_memory_auto(
                content=content,
                category=category,
                title_slug=slug,
                tags=tags or [],
                pinned=pinned,
                importance=importance,
                is_global=is_global,
                safety_wiring=True,
                tenant_id=resolved_tenant,
                defer_expensive=True,
                **save_extra,
            )
            resp = {"note_id": result, "status": "success"}
            if idempotency_key:
                set_idempotent_result(idempotency_key, resp, tenant_id=resolved_tenant)
            return json.dumps(resp)
        except SaveValidationError as e:
            return json.dumps({"note_id": "", "status": "error", "message": str(e)})
    except Exception as e:
        logger.exception("in memory_save verb")
        return _wrap_db_error("memory_save", e)


@mcp.tool()
@with_audit("memory_review_beliefs")
def memory_review_beliefs(
    min_confidence: float = 0.5,
    belief_status: str = "active",
    older_than_days: float | None = None,
    limit: int = 20,
    tenant_id: str = "default",
    **kwargs: Any,
) -> str:
    """List low-confidence or stale beliefs (subject/predicate/object) for review. min_confidence: upper threshold (<). belief_status: default active. older_than_days: stale cutoff. limit: 1..500. tenant_id: scope."""
    auth_err = _check_authorization("search", "memory")
    if auth_err:
        return auth_err
    try:
        from infra.db import open_db
        from belief.belief_lifecycle import get_beliefs_due_for_review

        # 1..500 clamp
        limit = max(1, min(500, limit))

        # Sentinel: None defaults to 30.0; <= 0 disables staleness filter
        effective_older_than_days: float | None = 30.0 if older_than_days is None else (older_than_days if older_than_days > 0 else None)

        # Resolve tenant fail-closed in closed auth mode (W-005).
        resolved_tenant, tenant_err = _resolve_tenant_for_verb(tenant_id)
        if tenant_err or resolved_tenant is None:
            return tenant_err or _err(ErrorCode.AUTHORIZATION_DENIED, "Unable to verify tenant_id")

        db_path = _resolve_db_path()
        with open_db(db_path, timeout=10.0, write=False, tenant_id=resolved_tenant) as db:
            # PRAGMA table_info guards — never fall back to an unfiltered cross-tenant query.
            has_queue = False
            has_queue_tenant = False
            try:
                cols = [r[1] for r in db.execute("PRAGMA table_info(belief_review_queue)").fetchall()]
                if cols:
                    has_queue = True
                    has_queue_tenant = "tenant_id" in cols
            except Exception as pragma_exc:
                logger.warning("memory_review_beliefs: PRAGMA table_info(belief_review_queue) failed: %s", pragma_exc)

            candidates = []
            if has_queue and has_queue_tenant:
                try:
                    rows = db.execute(
                        "SELECT q.belief_id, q.fact_id, ba.confidence, ba.epistemic_source, "
                        "kf.subject, kf.predicate, kf.object, ba.last_reviewed_at "
                        "FROM belief_review_queue q "
                        "JOIN belief_assertions ba ON ba.id = q.belief_id AND ba.tenant_id = q.tenant_id "
                        "LEFT JOIN kg_facts kf ON kf.id = ba.fact_id AND kf.tenant_id = q.tenant_id "
                        "WHERE q.status = 'pending' AND q.tenant_id = ? "
                        "ORDER BY (ba.last_reviewed_at IS NOT NULL) ASC, ba.last_reviewed_at ASC, ba.confidence ASC LIMIT ?",
                        (resolved_tenant, limit),
                    ).fetchall()
                    for r in rows:
                        candidates.append({
                            "id": r[0],
                            "fact_id": r[1],
                            "confidence": r[2],
                            "epistemic_source": r[3],
                            "subject": r[4],
                            "predicate": r[5],
                            "object": r[6],
                            "last_reviewed_at": r[7],
                        })
                except Exception as q_err:
                    logger.debug("belief_review_queue query failed, falling back: %s", q_err)
            elif has_queue and not has_queue_tenant:
                logger.warning(
                    "memory_review_beliefs: belief_review_queue lacks tenant_id; skipping queue to prevent cross-tenant leak"
                )

            if not candidates:
                # Fallback: query beliefs due for review directly with tenant scoping
                due = get_beliefs_due_for_review(
                    db,
                    staleness_days=effective_older_than_days,
                    min_confidence=min_confidence,
                    limit=limit,
                    tenant_id=resolved_tenant,
                    belief_status=belief_status,
                )
                candidates = due

            if not candidates:
                return "No beliefs need review at this time."
            lines = [f"Found {len(candidates)} beliefs for review:"]
            for b in candidates:
                subject = b.get("subject", "?")
                predicate = b.get("predicate", "?")
                obj = b.get("object", "?")
                conf = b.get("confidence", 0)
                source = b.get("epistemic_source", "?")
                reviewed = b.get("last_reviewed_at")
                reviewed_str = time.strftime(
                    "%Y-%m-%d", time.localtime(reviewed)
                ) if reviewed else "never"
                lines.append(
                    f"  [{b['id']}] {subject} --[{predicate}]--> {obj}  "
                    f"(confidence={conf:.2f}, source={source}, reviewed={reviewed_str})"
                )
            lines.append(
                "\nUse memory_note(action='supersede', ...) to correct, "
                "or the corresponding belief management tools to confirm/retract."
            )
            return "\n".join(lines)
    except Exception as e:
        logger.exception("in memory_review_beliefs")
        return _wrap_db_error("memory_review_beliefs", e)


@mcp.tool()
@with_audit("memory_curate_autosave")
def memory_curate_autosave(
    start_date: str = "",
    end_date: str = "",
    action: str = "list",
    note_ids: list[str] | None = None,
    category: str = "lessons",
) -> str:
    """Review auto-saved notes and promote (epistemic_source='agent') or discard them. action: list|promote|discard. start_date/end_date: ISO bounds (empty=open). note_ids: req for promote/discard. category: promotion target."""
    auth_err = _check_authorization("write", "memory")
    if auth_err:
        return auth_err
    try:
        from pathlib import Path
        from infra.db import open_db

        db_path = _resolve_db_path()

        if action == "list":

            with open_db(db_path, timeout=30.0, write=False) as db:
                clauses = ["m.source_file LIKE 'auto_saves/%' AND m.deleted_at IS NULL"]
                params: list = []
                if start_date:
                    clauses.append("m.created_at >= ?")
                    params.append(start_date)
                if end_date:
                    clauses.append("m.created_at <= ?")
                    params.append(end_date + "T23:59:59")

                rows = db.execute(
                    "SELECT m.id, m.content, m.created_at, m.tags "
                    f"FROM tenant_memories m WHERE {' AND '.join(clauses)} "
                    "ORDER BY m.created_at DESC LIMIT 50",
                    params,
                ).fetchall()
                if not rows:
                    return "No auto-saved notes found in the given date range."
                lines = [f"Auto-saved notes ({len(rows)} found):"]
                for r in rows:
                    preview = r[1][:100].replace("\n", " ")
                    lines.append(f"  [{r[0]}] {preview}...")
                return "\n".join(lines)

        if action == "promote":
            if not note_ids:
                return _err(ErrorCode.INVALID_PARAMS, "note_ids required for promote")

            # Read existing notes from DB before mutating, so the
            # data is available after the connection block closes.
            with open_db(db_path, timeout=30.0, write=False) as db:
                to_promote: list[tuple[str, tuple]] = []
                for nid in note_ids:
                    row = db.execute(
                        "SELECT content, tags, source_file, title_slug "
                        "FROM tenant_memories WHERE id = ? AND deleted_at IS NULL",
                        (nid,),
                    ).fetchone()
                    if row:
                        to_promote.append((nid, row))

            if not to_promote:
                return "No valid notes to promote."

            from save_pipeline import save_memory_auto, SaveValidationError
            from mcp_surface.mcp_memory import memory_delete

            promoted = 0
            for nid, (content, tags_json, source_file, title_slug) in to_promote:
                slug = title_slug or (
                    Path(source_file).stem if source_file else nid.split("/")[-1]
                )
                tags = json.loads(tags_json) if tags_json else []
                try:
                    # Soft-delete the old auto-save note so the
                    # original record does not co-exist with the
                    # new promoted one (prevents DB/filesystem
                    # divergence and KG orphan rows).
                    memory_delete(note_id=nid, hard=False)
                    # Re-save via write pipeline so .md file write,
                    # FTS5 update, KG extraction, and lock ordering
                    # all happen inside the saga transaction.
                    save_memory_auto(
                        content=content,
                        category=category,
                        title_slug=slug,
                        tags=tags,
                        pinned=False,
                        importance=3,
                        is_global=False,
                        defer_expensive=True,
                    )
                    promoted += 1
                except SaveValidationError as e:
                    logger.warning("promote validation error for %s: %s", nid, e)
                except Exception as e:
                    logger.warning("Unhandled exception promoting %s: %s", nid, e)
            return f"Promoted {promoted} auto-saved note(s) to '{category}'."

        if action == "discard":
            if not note_ids:
                return _err(ErrorCode.INVALID_PARAMS, "note_ids required for discard")
            from mcp_surface.mcp_memory import memory_delete

            discarded = 0
            for nid in note_ids:
                try:
                    memory_delete(note_id=nid, hard=False)
                    discarded += 1
                except Exception as e:
                    logger.warning("discard error for %s: %s", nid, e)
            return f"Discarded {discarded} auto-saved note(s)."
        else:
            return _err(
                ErrorCode.INVALID_PARAMS,
                "action must be 'list', 'promote', or 'discard'",
            )
    except Exception as e:
        logger.exception("in memory_curate_autosave")
        return _wrap_db_error("memory_curate_autosave", e)





@mcp.tool()
@with_audit("memory_note")
def memory_note(
    note_id: str,
    action: str = "read",
    content: str = "",
    category: str = "",
    title_slug: str = "",
    tags: list[str] | None = None,
    importance: int = 3,
    rationale: str = "",
    additions: list[str] | None = None,
    deletions: list[str] | None = None,
    tenant_id: str = "default",
    **kwargs: Any,
) -> str:
    """CRUD on a note by note_id (e.g. "lessons/my-note"). action: read|update|delete|restore|supersede|patch|revert_supersede. content/category/title_slug/tags/importance(1..5): update (title_slug also supersede). rationale: req for supersede/patch/revert_supersede; rec for delete. additions/deletions: patch segments. tenant_id: scope."""
    # Map note actions to RBAC actions
    _note_action_map = {
        "read": "search",
        "update": "write",
        "delete": "delete",
        "restore": "write",
        "supersede": "write",
        "patch": "write",
        "revert_supersede": "write",
    }
    rbac_action = _note_action_map.get(action, "write")
    auth_err = _check_authorization(rbac_action, "memory")
    if auth_err:
        return auth_err
    try:
        # Resolve tenant fail-closed in closed auth mode (W-005).
        resolved_tenant, tenant_err = _resolve_tenant_for_verb(tenant_id)
        if tenant_err or resolved_tenant is None:
            return tenant_err or _err(ErrorCode.AUTHORIZATION_DENIED, "Unable to verify tenant_id")

        if action in ("patch", "supersede", "revert_supersede"):
            from config import get_config

            if not getattr(get_config(), 'self_editing', True):
                return _err(
                    ErrorCode.INVALID_PARAMS,
                    f"Self-editing disabled (MEMORY_SELF_EDITING=0). "
                    f"Action '{action}' requires self_editing=True.",
                )
        if action == "read":
            if (
                not isinstance(note_id, str)
                or not note_id.strip()
                or "\x00" in note_id
            ):
                return _err(
                    ErrorCode.INVALID_PARAMS,
                    "note_id must be a non-empty string without NUL bytes",
                )
            clean_note_id = note_id.strip()

            # Unwrap MCP wire kwargs envelope (dict or JSON-object str) before validation.
            effective_kwargs = dict(kwargs)
            if "kwargs" in effective_kwargs:
                nested = effective_kwargs.pop("kwargs")
                if isinstance(nested, dict):
                    for k, v in nested.items():
                        effective_kwargs.setdefault(k, v)
                elif isinstance(nested, str) and nested.strip():
                    try:
                        parsed_nested = json.loads(nested)
                    except ValueError:
                        return _err(
                            ErrorCode.INVALID_PARAMS,
                            "kwargs must be a dict or JSON object",
                        )
                    if not isinstance(parsed_nested, dict):
                        return _err(
                            ErrorCode.INVALID_PARAMS,
                            "kwargs must be a dict or JSON object",
                        )
                    for k, v in parsed_nested.items():
                        effective_kwargs.setdefault(k, v)
                elif nested is not None and nested != "":
                    return _err(
                        ErrorCode.INVALID_PARAMS,
                        "kwargs must be a dict or JSON object",
                    )

            has_full_content = "full_content" in effective_kwargs
            raw_full_content = effective_kwargs.get("full_content", True)
            if has_full_content and not isinstance(raw_full_content, bool):
                return _err(
                    ErrorCode.INVALID_PARAMS,
                    f"full_content must be a bool, got {type(raw_full_content).__name__}",
                )
            full_content = raw_full_content if has_full_content else True

            max_content_chars: int | None = None
            if (
                "max_content_chars" in effective_kwargs
                and effective_kwargs["max_content_chars"] is not None
            ):
                raw_max = effective_kwargs["max_content_chars"]
                if (
                    isinstance(raw_max, bool)
                    or not isinstance(raw_max, int)
                    or raw_max <= 0
                ):
                    return _err(
                        ErrorCode.INVALID_PARAMS,
                        "max_content_chars must be a positive int (not bool)",
                    )
                max_content_chars = raw_max
                if not has_full_content:
                    full_content = False

            from infra.db import open_db

            with open_db(
                _resolve_db_path(),
                timeout=10.0,
                write=False,
                tenant_id=resolved_tenant,
            ) as db:
                row = db.execute(
                    "SELECT id, content, tags, created_at, updated_at, "
                    "importance, pinned, source_file "
                    "FROM tenant_memories "
                    "WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                    (clean_note_id, resolved_tenant),
                ).fetchone()
            if not row:
                return _err(
                    ErrorCode.NOT_FOUND,
                    f"note '{clean_note_id}' not found or deleted",
                )
            (
                row_id,
                raw_content,
                raw_tags,
                raw_created_at,
                raw_updated_at,
                raw_importance,
                raw_pinned,
                raw_source_file,
            ) = row
            if raw_content is None:
                body = ""
            elif isinstance(raw_content, (bytes, bytearray)):
                body = raw_content.decode("utf-8", errors="replace")
            else:
                body = str(raw_content)
            body = body.replace("\x00", "")
            content_length = len(body)
            truncated = False
            if not full_content:
                cap = max_content_chars if max_content_chars is not None else 1200
                if content_length > cap:
                    body = body[:cap]
                    truncated = True
            tags_val: list[str] = []
            if raw_tags:
                try:
                    parsed_tags = json.loads(raw_tags)
                    if isinstance(parsed_tags, list):
                        tags_val = [str(t) for t in parsed_tags]
                except (TypeError, ValueError):
                    tags_val = []
            return json.dumps(
                {
                    "ok": True,
                    "note_id": row_id,
                    "content": body,
                    "content_length": content_length,
                    "truncated": truncated,
                    "tags": tags_val,
                    "created_at": raw_created_at,
                    "updated_at": raw_updated_at,
                    "importance": raw_importance,
                    "pinned": bool(raw_pinned),
                    "source_file": raw_source_file,
                }
            )
        elif action == "delete":
            from mcp_surface.mcp_memory import memory_delete

            result = memory_delete(note_id)
            if rationale:
                try:
                    from save_pipeline import _record_revision_log
                    from infra.db import open_db

                    with open_db(_resolve_db_path(), timeout=10.0, tenant_id=resolved_tenant) as db:
                        _record_revision_log(db, note_id, "delete", rationale=rationale)
                except Exception as e:
                    logger.warning("Unhandled exception in memory_note: %s", e)
            return str(result)
        elif action == "restore":
            from mcp_surface.mcp_memory import memory_restore

            result = memory_restore(note_id, tenant_id=resolved_tenant)
            return str(result)
        elif action == "update":
            if not content or not content.strip():
                return _err(ErrorCode.INVALID_PARAMS, "content is required for update action")
            from save_pipeline import save_memory_auto, SaveValidationError

            try:
                imp_val = int(importance)
                if not (1 <= imp_val <= 5):
                    return _err(ErrorCode.INVALID_PARAMS, "importance must be an integer between 1 and 5")
                clamped_importance = imp_val
                result = save_memory_auto(
                    content=content,
                    category=category or "lessons",
                    title_slug=title_slug or note_id.split("/")[-1],
                    tags=tags or [],
                    importance=clamped_importance,
                    is_global=False,
                    tenant_id=resolved_tenant,
                )
                return str(result)
            except SaveValidationError as e:
                return str(e)
        elif action == "supersede":
            if not rationale:
                return _err(ErrorCode.INVALID_PARAMS, "rationale is required for supersede")
            from save_pipeline import memory_supersede_db

            db_path = _resolve_db_path()
            from infra.db_path_flock import db_path_flock
            with db_path_flock(db_path):
                new_note_id = title_slug or note_id
                ok, err = memory_supersede_db(
                    db_path=db_path,
                    old_id=note_id,
                    new_id=new_note_id,
                    rationale=rationale,
                    tenant_id=resolved_tenant,
                )
            return str(ok) if ok else str(err)
        elif action == "patch":
            metadata_to_patch = kwargs.get("metadata")
            has_meta_patch = isinstance(metadata_to_patch, dict) and bool(metadata_to_patch)
            has_content_patch = isinstance(content, str) and bool(content.strip())
            has_diff_patch = bool(additions or deletions)
            if (has_meta_patch or has_content_patch) and has_diff_patch:
                return _err(
                    ErrorCode.INVALID_PARAMS,
                    "Cannot combine content/metadata patch with additions/deletions in a single call",
                )
            if has_meta_patch or has_content_patch:
                from infra.db import open_db
                from save_pipeline import save_memory, _record_revision_log, SaveValidationError

                db_path = _resolve_db_path()
                with open_db(db_path, timeout=10.0, write=False, tenant_id=resolved_tenant) as db:
                    row = db.execute(
                        "SELECT content, category, tags, pinned, importance, metadata, source_file "
                        "FROM memories WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                        (note_id, resolved_tenant),
                    ).fetchone()
                if not row:
                    return _err(ErrorCode.NOT_FOUND, f"note '{note_id}' not found or deleted")
                (
                    existing_content,
                    existing_cat,
                    existing_tags_raw,
                    existing_pinned,
                    existing_imp,
                    existing_meta_raw,
                    existing_source_file,
                ) = row
                curr_meta: dict[str, Any] = {}
                if existing_meta_raw:
                    try:
                        parsed_meta = json.loads(existing_meta_raw)
                        if isinstance(parsed_meta, dict):
                            curr_meta = parsed_meta
                    except (json.JSONDecodeError, TypeError):
                        curr_meta = {}
                if has_meta_patch and isinstance(metadata_to_patch, dict):
                    curr_meta.update(metadata_to_patch)
                existing_tags: list[str] = []
                if existing_tags_raw:
                    try:
                        parsed_tags = json.loads(existing_tags_raw)
                        if isinstance(parsed_tags, list):
                            existing_tags = [str(t) for t in parsed_tags]
                    except (json.JSONDecodeError, TypeError):
                        existing_tags = []
                if has_content_patch:
                    body_to_save = _strip_leading_frontmatter(content)
                else:
                    body_to_save = _strip_leading_frontmatter(existing_content or "")
                save_cat = category or existing_cat or (note_id.split("/", 1)[0] if "/" in note_id else "lessons")
                save_slug = title_slug or (note_id.split("/", 1)[1] if "/" in note_id else note_id)
                inferred_is_global = bool(
                    (existing_source_file and str(existing_source_file).startswith("global/"))
                    or note_id.startswith("global/")
                )
                try:
                    saved_id = save_memory(
                        content=body_to_save,
                        category=save_cat,
                        title_slug=save_slug,
                        tags=tags if tags is not None else existing_tags,
                        pinned=bool(existing_pinned),
                        importance=int(existing_imp or importance or 3),
                        is_global=inferred_is_global,
                        safety_wiring=True,
                        db_path=str(db_path),
                        note_id=note_id,
                        defer_expensive=True,
                        tenant_id=resolved_tenant,
                        metadata=curr_meta,
                    )
                except SaveValidationError as sve:
                    return _err(ErrorCode.INVALID_PARAMS, str(sve))
                if isinstance(saved_id, str) and '"error"' in saved_id:
                    return saved_id
                if rationale:
                    try:
                        with open_db(db_path, timeout=10.0, write=True, tenant_id=resolved_tenant) as rdb:
                            _record_revision_log(
                                rdb,
                                note_id,
                                "patch",
                                rationale=rationale,
                                old_content=existing_content,
                                new_content=body_to_save,
                                metadata_json=json.dumps({"metadata_patch": metadata_to_patch}) if has_meta_patch else None,
                            )
                            rdb.commit()
                    except Exception as rev_exc:
                        logger.warning("memory_note patch revision log failed for %s: %s", note_id, rev_exc)
                return json.dumps({"ok": True, "note_id": note_id, "metadata": curr_meta})

            if not rationale:
                return _err(ErrorCode.INVALID_PARAMS, "rationale is required for patch")
            from save_pipeline import patch_memory
            from infra.db_path_flock import db_path_flock
            db_path = _resolve_db_path()
            with db_path_flock(db_path):
                patch_result = patch_memory(
                    db_path=db_path,
                    note_id=note_id,
                    additions=additions,
                    deletions=deletions,
                    rationale=rationale,
                    tenant_id=resolved_tenant,
                )
            return str(patch_result)
        elif action == "revert_supersede":
            from save_pipeline import revert_supersede
            from infra.db_path_flock import db_path_flock
            db_path = _resolve_db_path()
            with db_path_flock(db_path):
                revert_result = revert_supersede(
                    db_path=db_path,
                    note_id=note_id,
                    target_note_id=title_slug or None,
                    rationale=rationale,
                    tenant_id=resolved_tenant,
                )
            return str(revert_result)
        else:
            return _err(
                ErrorCode.INVALID_PARAMS,
                f"Unknown action '{action}'. Use: read, update, delete, restore, supersede, patch, revert_supersede",
            )
    except Exception as e:
        logger.exception("in memory_note verb")
        return _wrap_db_error("memory_note", e)





@mcp.tool()
@with_audit("memory_audit")
def memory_audit(
    hours: int = 24,
    limit: int = 20,
    include_errors: bool = True,
) -> str:
    """Return recent audit log + circuit-breaker status. hours: lookback. limit: max. include_errors: include errors."""
    auth_err = _check_authorization("search", "memory")
    if auth_err:
        return auth_err
    try:
        from mcp_surface.mcp_audit import memory_audit_query, memory_circuit_breaker_status

        since_ts = None
        if hours > 0:
            import time

            since_ts = time.time() - (hours * 3600)

        audit = memory_audit_query(
            since_ts=since_ts,
            only_errors=False,
            limit=limit,
        )
        if not include_errors:
            try:
                _parsed = json.loads(audit)
                if isinstance(_parsed, dict) and isinstance(_parsed.get("rows"), list):
                    _rows = [r for r in _parsed["rows"] if r.get("error") is None]
                    _parsed["rows"] = _rows
                    if isinstance(_parsed.get("summary"), dict):
                        _parsed["summary"]["returned"] = len(_rows)
                        _parsed["summary"]["errors"] = 0
                    audit = json.dumps(_parsed)
            except Exception:
                pass
        cb = memory_circuit_breaker_status(limit=5)
        return f"## Recent Activity\n{audit}\n\n## Circuit Breaker\n{cb}"
    except Exception as e:
        logger.exception("in memory_audit verb")
        return _wrap_db_error("memory_audit", e)


@mcp.tool()
@with_audit("memory_organize")
def memory_organize(
    target: str = "safe_default",
    dry_run: bool = False,
    confirm: bool = False,
) -> str:
    """Run maintenance batch. target: safe_default (compact+consolidate+rewrite_links)|full (+backfill+dedup+purge_expired)|compact|dedup. dry_run: preview. confirm: req for target='full' when dry_run=False."""
    auth_err = _check_authorization("admin", "maintenance")
    if auth_err:
        return auth_err
    try:
        from mcp_surface.mcp_rebuild import memory_compact, memory_backfill_all
        from mcp_surface.mcp_memory import memory_purge_expired
        from mcp_surface.mcp_maintenance import (
            memory_consolidate,
            memory_rewrite_links,
            memory_dedup,
        )

        if target == "safe_default":
            results = [
                ("compact", memory_compact(dry_run=dry_run)),
                ("consolidate", memory_consolidate()),
                ("rewrite_links", memory_rewrite_links()),
            ]
        elif target == "full":
            if not dry_run and not confirm:
                return _err(
                    ErrorCode.INVALID_PARAMS,
                    "target='full' with dry_run=False triggers purge_expired "
                    "(destructive). Pass confirm=True to proceed.",
                )
            results = [
                ("compact", memory_compact(dry_run=dry_run)),
                ("consolidate", memory_consolidate()),
                ("rewrite_links", memory_rewrite_links()),
                ("backfill", memory_backfill_all(mode="health")),
                ("purge_expired", memory_purge_expired(dry_run=dry_run)),
                ("dedup", memory_dedup(action="duplicates", threshold=0.85)),
            ]
        elif target == "compact":
            return str(memory_compact(dry_run=dry_run))
        elif target == "dedup":
            return str(memory_dedup(action="duplicates", threshold=0.85))
        else:
            return _err(
                ErrorCode.INVALID_PARAMS,
                f"Unknown target '{target}'. Use: safe_default, full, compact, dedup",
            )

        lines = [f"# memory_organize({target}){' [DRY RUN]' if dry_run else ''}", ""]
        for name, result in results:
            lines.append(f"## {name}")
            lines.append(str(result))
            lines.append("")
        return "\n".join(lines)
    except Exception as e:
        logger.exception("in memory_organize verb")
        return _wrap_db_error("memory_organize", e)


@mcp.tool()
@with_audit("memory_share")
def memory_share(
    note_id: str = "",
    share_with: str = "",
    action: str = "list",
) -> str:
    """Share memories or inspect shared pool. action: list|share|import|stats. note_id/share_with: for share/import."""
    auth_err = _check_authorization("admin", "memory")
    if auth_err:
        return auth_err
    try:
        from mcp_surface.mcp_sharing import (
            memory_shared_list,
            memory_share as _share_to_pool,
            memory_shared_import,
            memory_shared_stats,
        )

        if action == "list":
            return str(memory_shared_list(agent_id="", category="", limit=50))
        elif action == "share":
            if not note_id:
                return _err(ErrorCode.INVALID_PARAMS, "note_id required for action=share")
            if not share_with:
                return _err(ErrorCode.INVALID_PARAMS, "share_with required for action=share")
            try:
                from agent_context import get_agent as _share_action_agent
                _sharer = _share_action_agent().agent_id
            except (ImportError, Exception):
                _sharer = "default"
            return str(_share_to_pool(
                note_id=note_id,
                agent_id=_sharer,
                target_agent_id=share_with,
                shared_with=share_with,
            ))
        elif action == "import":
            if not note_id:
                return _err(ErrorCode.INVALID_PARAMS, "note_id required for action=import")
            return str(memory_shared_import(shared_id=note_id, target_agent_id=share_with))
        elif action == "stats":
            return str(memory_shared_stats())
        else:
            return _err(ErrorCode.INVALID_PARAMS, f"Unknown action '{action}'")
    except Exception as e:
        logger.exception("in memory_share verb")
        return _wrap_db_error("memory_share", e)


@mcp.tool()
@with_audit("memory_graph")
def memory_graph(
    query: str = "",
    start: str = "",
    edge_patterns: str = "",
    max_depth: int = 2,
    action: str = "explore",
    tenant_id: str = "default",
    **kwargs,
) -> str:
    """Explore knowledge graph. action: explore|traverse|shortest_path|stats. query: explore. start/edge_patterns: traverse (source/target for shortest_path). max_depth: hop cap. tenant_id: scope."""
    auth_err = _check_authorization("search", "memory")
    if auth_err:
        return auth_err
    try:
        max_depth = max(1, min(int(max_depth), 10))
    except (ValueError, TypeError):
        max_depth = 2
    try:
        from mcp_surface.mcp_kg import memory_facts_list, memory_graph_stats, memory_graph_search
        from mcp_surface.mcp_kg_traversal import memory_graph_shortest_path, memory_graph_traverse

        if action == "explore":
            if query:
                return str(memory_graph_search(query=query, max_hops=max_depth, tenant_id=tenant_id))
            facts = memory_facts_list(limit=20, tenant_id=tenant_id)
            stats = memory_graph_stats(tenant_id=tenant_id)
            return f"## KG Facts\n{facts}\n\n## Stats\n{stats}"
        elif action == "traverse":
            return str(memory_graph_traverse(start=start, edge_patterns=edge_patterns, tenant_id=tenant_id))
        elif action == "shortest_path":
            return str(memory_graph_shortest_path(source=start, target=edge_patterns, max_depth=max_depth, tenant_id=tenant_id))
        elif action == "stats":
            return str(memory_graph_stats(tenant_id=tenant_id))
        else:
            return _err(ErrorCode.INVALID_PARAMS, f"Unknown action '{action}'")
    except Exception as e:
        logger.exception("in memory_graph verb")
        return _wrap_db_error("memory_graph", e)


@mcp.tool()
@with_audit("memory_profile")
def memory_profile(
    action: str = "stats",
    agent_id: str = "",
) -> str:
    """View profile/scopes/stats. action: stats|user|agents|skills|arc. agent_id: for agents."""
    auth_err = _check_authorization("search", "memory")
    if auth_err:
        return auth_err
    try:
        from mcp_surface.mcp_profile import memory_profile_stats, memory_user_profile
        from mcp_surface.mcp_agent import memory_agent_list, memory_agent_init
        from mcp_surface.mcp_maintenance import (
            memory_arc_stats,
            memory_list_skills,
        )

        if action == "stats":
            return str(memory_profile_stats())
        elif action == "user":
            return str(memory_user_profile())
        elif action == "agents":
            if agent_id:
                return str(memory_agent_init(agent_id=agent_id))
            return str(memory_agent_list())
        elif action == "skills":
            return str(memory_list_skills(limit=50))
        elif action == "arc":
            return str(memory_arc_stats())
        else:
             return _err(ErrorCode.INVALID_PARAMS, f"Unknown action '{action}'")
    except Exception as e:
        logger.exception("in memory_profile verb")
        return _wrap_db_error("memory_profile", e)


@mcp.tool()
@with_audit("memory_list_revisions")
def memory_list_revisions(
    memory_id: str = "",
    limit: int = 20,
    revision_type: str = "",
) -> str:
    """List memory_revision_log entries. memory_id: filter (empty=all). limit: max. revision_type: supersede|amend|revert|delete (empty=all)."""
    auth_err = _check_authorization("read", "memory")
    if auth_err:
        return auth_err
    try:
        db_path = _resolve_db_path()
        from infra.db import open_db
        import time as _time

        where = ["1=1"]
        params: list = []
        if memory_id:
            where.append("memory_id = ?")
            params.append(memory_id)
        if revision_type:
            where.append("revision_type = ?")
            params.append(revision_type)
        since_ts = _time.time() - (7 * 86400)
        where.append("created_at >= ?")
        params.append(since_ts)
        with open_db(db_path, timeout=5.0, write=False) as conn:
            rows = conn.execute(
                f"SELECT id, memory_id, revision_type, old_content, new_content, "
                f"rationale, agent_id, created_at FROM memory_revision_log "
                f"WHERE {' AND '.join(where)} ORDER BY created_at DESC LIMIT ?",
                (*params, limit),
            ).fetchall()
        if not rows:
            return "No revision log entries found."
        lines = ["# Memory Revision Log", ""]
        for r in rows:
            rid, mid, rtype, old_c, new_c, rationale, agent, ts = r
            lines.append(f"- **{mid}** [{rtype}] at {_time.strftime('%Y-%m-%d %H:%M', _time.localtime(ts))}")
            if rationale:
                lines.append(f"  - rationale: {rationale[:200]}")
            if agent:
                lines.append(f"  - agent: {agent}")
            if old_c or new_c:
                lines.append(f"  - old: {(old_c or '')[:80]}")
                lines.append(f"  - new: {(new_c or '')[:80]}")
        return "\n".join(lines)
    except Exception as e:
        logger.exception("in memory_list_revisions verb")
        return _wrap_db_error("memory_list_revisions", e)


@mcp.tool()
@with_audit("memory_session_start")
def memory_session_start(query: str = "") -> str:
    """Get session startup briefing. query: optional topic scope."""
    auth_err = _check_authorization("search", "memory")
    if auth_err:
        return auth_err
    try:
        from mcp_surface.mcp_search import memory_session_start as _session_start

        return str(_session_start(query=query))
    except Exception as e:
        logger.exception("in memory_session_start verb")
        return _wrap_db_error("memory_session_start", e)


@mcp.tool()
@with_audit("memory_advanced")
def memory_advanced(operation: str, tenant_id: str | None = None, **kwargs: str) -> str:
    """Escape hatch delegating to any memory_maintenance operation (with optional tenant_id and **kwargs). Destructive ops (purge_expired, okf_export, crdt_sync) still enforce confirm=True."""
    auth_err = _check_authorization("admin", "maintenance")
    if auth_err:
        return auth_err
    try:
        from mcp_surface.mcp_maintenance import memory_maintenance

        target_kwargs = dict(kwargs)
        if "kwargs" in target_kwargs:
            raw_kwargs = target_kwargs.pop("kwargs")
            if isinstance(raw_kwargs, str) and raw_kwargs.strip():
                try:
                    parsed = json.loads(raw_kwargs)
                    if isinstance(parsed, dict):
                        target_kwargs.update(parsed)
                except Exception as _kw_exc:
                    logger.warning("memory_advanced: invalid JSON kwargs ignored: %s", _kw_exc)
            elif isinstance(raw_kwargs, dict):
                target_kwargs.update(raw_kwargs)

        if tenant_id is not None:
            target_kwargs["tenant_id"] = tenant_id
        return str(memory_maintenance(operation=operation, **target_kwargs))
    except Exception as e:
        logger.exception("in memory_advanced verb")
        return _wrap_db_error("memory_advanced", e)





@mcp.tool()
@with_audit("memory_skills")
def memory_skills(
    action: str = "list",
    limit: int = 50,
    dry_run: bool = False,
    since: str = "",
    memory_id: str = "",
    lesson_slug: str = "",
    skill_name: str = "",
    primary_triggers: list[str] | None = None,
    secondary_triggers: list[str] | None = None,
    **kwargs: Any,
) -> str:
    """Manage agent skills. action: list|extract|compile. list: limit(50). extract: dry_run, since (timestamp), memory_id. compile: lesson_slug, skill_name, primary_triggers, secondary_triggers."""
    act = (action or "list").lower().strip()
    if act == "list":
        from mcp_surface.mcp_maintenance_ops import _op_list_skills
        return str(_op_list_skills(limit=limit))
    elif act in ("extract", "extract_skills"):
        from mcp_surface.mcp_maintenance_ops import _op_extract_skills
        return str(_op_extract_skills(dry_run=dry_run, since=since, memory_id=memory_id))
    elif act in ("compile", "compile_skill"):
        from mcp_surface.mcp_maintenance import memory_compile_skill
        return str(memory_compile_skill(
            lesson_slug=lesson_slug,
            skill_name=skill_name,
            primary_triggers=primary_triggers or [],
            secondary_triggers=secondary_triggers,
        ))
    return _err(
        ErrorCode.INVALID_PARAMS,
        f"Unknown action '{action}'. Valid actions: 'list', 'extract', 'compile'",
    )


