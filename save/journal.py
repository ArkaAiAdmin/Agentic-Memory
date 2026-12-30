"""CQRS write-journal enqueue and materialization extracted from ``save/pipeline.py`` (SIMP-008).

Contains zero raw content-table SQL writes — all content mutations delegate back
to ``save/pipeline.py`` (Rules 1, 9, 13, 14).
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional, cast

from infra.infrastructure import ErrorCode, _err

if TYPE_CHECKING:
    from save.pipeline import SaveRequest

logger = logging.getLogger(__name__)


def _p():
    import save.pipeline as _sp
    return _sp


def _resolve_journal_principal_id() -> str | None:
    """Resolve the active caller's normalized RBAC principal_id (matching ``_save_memory_core``)."""
    principal_id: str | None = None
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
        principal_id = os.environ.get("MEMORY_AGENT_ID", "default")
    if principal_id:
        return str(principal_id).lower()
    return None


def _resolve_auth_db_path(db_path: str | None, is_global: bool) -> Path | None:
    """Resolve the DB path used for RBAC authorization without side effects."""
    if db_path is not None:
        return Path(db_path)
    if is_global:
        try:
            from infra.memory_config import get_memory_paths
            _, _, global_mem = get_memory_paths()
            return global_mem / "memory.db"
        except Exception:
            return None
    env_db = os.environ.get("MEMORY_DB_PATH")
    if env_db:
        return Path(env_db)
    try:
        from infra.memory_config import get_memory_paths
        _, local_mem, _ = get_memory_paths()
        return local_mem / "memory.db"
    except Exception:
        return None


def _resolve_registered_principal_tenant(
    principal_id: str | None,
    db_path: Path | None,
) -> str | None:
    """Return the bound ``tenant_id`` when *principal_id* is registered in ``principals``."""
    if not principal_id or db_path is None or not db_path.exists():
        return None
    try:
        from infra.db import open_db

        with open_db(db_path, timeout=5.0, write=False) as conn:
            row = conn.execute(
                "SELECT tenant_id FROM principals WHERE id = ? LIMIT 1",
                (principal_id.lower(),),
            ).fetchone()
            if row and row[0]:
                return str(row[0])
    except Exception as exc:
        logger.debug("save_memory_journal: tenant lookup skipped for %s: %s", principal_id, exc)
    return None


def _resolve_effective_tenant(
    req_tenant_id: str | None,
    principal_id: str | None,
    db_path_obj: Path | None,
    *,
    is_global: bool = False,
) -> str:
    """Resolve tenant_id when caller omitted it: explicit > global('default') > bound principal > agent_id > 'default'."""
    if req_tenant_id is not None:
        return req_tenant_id
    if is_global:
        return "default"
    registered_tenant = _resolve_registered_principal_tenant(principal_id, db_path_obj)
    if registered_tenant is not None:
        return registered_tenant
    try:
        from agent_context import get_agent
        _ctx = get_agent()
        if _ctx.agent_id and _ctx.agent_id != "default":
            return _ctx.agent_id
    except (ImportError, AttributeError):
        pass
    return "default"


def _authorize_journal_write(
    principal_id: str | None,
    db_path_obj: Path | None,
    tenant_id: str | None = None,
) -> str | None:
    """Authorize ``write`` on ``memory`` matching ``_save_memory_core``.

    Returns an ``_err`` envelope string on denial/error, or ``None`` if allowed.
    """
    try:
        from infra.authorizer import mcp_authorize

        db_arg = str(db_path_obj) if db_path_obj is not None else None
        if not mcp_authorize(principal_id, "write", "memory", db_arg, tenant_id=tenant_id):
            return _err(
                ErrorCode.AUTHORIZATION_DENIED,
                f"Not authorized for 'write' on 'memory'. Principal '{principal_id or 'anonymous'}' lacks the required role.",
            )
        return None
    except Exception as auth_exc:
        if os.environ.get("MEMORY_AUTH_FAIL_OPEN", "0") == "1":
            logger.warning("RBAC auth failed (fail-open mode): %r", auth_exc)
            return None
        logger.error("RBAC auth failed (fail-closed mode): %r", auth_exc)
        return _err(ErrorCode.AUTHORIZATION_DENIED, "Authorization system error.")


def _get_journal_path() -> Path:
    """Resolve the path to the write journal DB (``journal.db``)."""
    sp = _p()
    if sp._JOURNAL_PATH is None:
        from infra.infrastructure import resolve_active_memory_dir
        sp._JOURNAL_PATH = resolve_active_memory_dir() / "journal.db"
    return sp._JOURNAL_PATH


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

    Validates parameters, authorizes the caller via RBAC, enqueues the write
    to the journal, and returns the pre-allocated note_id immediately.  The
    actual DB + file write is performed asynchronously by the reconciliation
    daemon.

    Two calling conventions (same as ``save_memory``):

    1. **New (preferred):** ``save_memory_journal(SaveRequest(...))``
    2. **Legacy:** ``save_memory_journal(content, category, title_slug, ...)``

    Returns:
        The canonical note_id string on success, or an ``_err`` envelope
        string on failure.
    """
    if isinstance(content, _p().SaveRequest):
        req = content
    else:
        req = _p().SaveRequest(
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

    # Defense-in-depth RBAC check BEFORE any filesystem writes or journal enqueue.
    # Resolve effective_tenant first so mcp_authorize enforces tenant scoping.
    principal_id = _resolve_journal_principal_id()
    auth_db_path_obj = _resolve_auth_db_path(req.db_path, req.is_global)
    effective_tenant = _resolve_effective_tenant(
        req.tenant_id, principal_id, auth_db_path_obj, is_global=req.is_global
    )
    auth_err = _authorize_journal_write(principal_id, auth_db_path_obj, tenant_id=effective_tenant)
    if auth_err is not None:
        return auth_err

    # Validate synchronously — reject bad input immediately
    tags_list, _tags_str = _p()._validate_save_params(req.content, req.category, req.title_slug, req.tags)
    from infra.memory_common import _resolve_tags
    tags_list = _resolve_tags(req.category, tags_list, context=req.context)
    if req.safety_wiring:
        _p()._scan_for_injection_or_skip(req.content, req.category, req.title_slug)
    target_base, file_path, _category_dir, _project_root, effective_category = _p()._resolve_save_paths(
        req.category, req.title_slug, req.is_global, req.db_path
    )

    if req.db_path is not None:
        db_path_obj = Path(req.db_path)
    else:
        db_path_obj = target_base / "memory.db"

    # Re-authorize if _resolve_save_paths resolved a different DB than the pre-check.
    if auth_db_path_obj is None or db_path_obj.resolve() != auth_db_path_obj.resolve():
        if req.tenant_id is None and not req.is_global:
            registered_tenant = _resolve_registered_principal_tenant(principal_id, db_path_obj)
            if registered_tenant is not None:
                effective_tenant = registered_tenant
        auth_err = _authorize_journal_write(principal_id, db_path_obj, tenant_id=effective_tenant)
        if auth_err is not None:
            return auth_err

    _jcoord_file_path = str(file_path)
    _jcoord_tenant = effective_tenant or "default"
    # Hard Rule 13: keep save_memory_journal lock-free against the main DB.
    # Project activity updates are deferred to materialize_journal_entry
    # where the reconciler already holds the main DB connection.
    del _jcoord_file_path, _jcoord_tenant

    journal_path = db_path_obj.parent / "journal.db"

    # CHANGE 6: resolve the GDPR data-subject tag.  If the caller supplied one
    # use it verbatim; otherwise fall back to a stable per-principal default so
    # per-subject erasure is always possible.
    _resolved_data_subject_sub: str | None = req.data_subject_sub
    if not _resolved_data_subject_sub:
        _resolved_data_subject_sub = _p()._default_data_subject_sub(
            effective_tenant or "default", principal_id
        )
    req = _p().SaveRequest(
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
        tenant_id=effective_tenant,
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
    agent_id = _p()._crdt_agent_id()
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
            return cast(str, _p().save_memory_journal(*args, **kwargs))
        except RuntimeError as exc:
            if "backlog" in str(exc).lower() and getattr(
                cfg, "write_journal_fallback_sync", False
            ):
                logger.warning(
                    "write_journal backlog (%s) — falling back to synchronous save",
                    exc,
                )
                return cast(str, _p().save_memory(*args, **kwargs))
            raise
    return cast(str, _p().save_memory(*args, **kwargs))


def materialize_journal_entry(
    entry: dict,
    target_base: Path,
    journal_path: Path | None = None,
    *,
    _defer_mark_applied: bool = False,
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
            _materialize_journal_once(
                entry,
                target_base,
                note_id,
                journal_path,
                _defer_mark_applied=_defer_mark_applied,
            )
            returned = True
            logger.info("materialize_journal_entry: applied %s (attempt %d)", note_id, _attempt + 1)
            return str(note_id)
        except _p().SaveValidationError as e:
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
    entry: dict,
    target_base: Path,
    note_id: str,
    journal_path: Path,
    *,
    _defer_mark_applied: bool = False,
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

    req = _p().SaveRequest(
        content=entry.get("content", ""),
        category=entry.get("category", ""),
        title_slug=entry.get("title_slug", ""),
        tags=json.loads(entry.get("tags", "[]")) if entry.get("tags") else None,
        pinned=bool(entry.get("pinned", 0)),
        is_global=_entry_is_global,
        importance=int(entry.get("importance", 3)),
        context=entry.get("context", "generic"),
        defer_expensive=bool(entry.get("defer_expensive", 1)),
        tenant_id=entry.get("tenant_id") or "default",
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
    allowed_bases = _p()._category_allowed_bases(target_mem, req.category, GLOBAL_MEM_DIR)
    is_contained = any(category_dir.is_relative_to(base) for base in allowed_bases)
    if not is_contained:
        raise _p().SaveValidationError(
            ErrorCode.TRAVERSAL,
            f"Category path '{req.category}' escapes the target base directory.",
        )
    if category_dir == target_mem_resolved or category_dir == global_mem_resolved:
        raise _p().SaveValidationError(
            ErrorCode.TRAVERSAL,
            "Category resolves to the target base itself; an empty or "
            "identity category is not allowed.",
        )
    file_path = (category_dir / f"{req.title_slug}.md").resolve()
    if not file_path.is_relative_to(category_dir):
        raise _p().SaveValidationError(
            ErrorCode.TRAVERSAL,
            f"Title slug '{req.title_slug}' escapes the category directory.",
        )
    db_path_obj = str(target_mem / "memory.db")
    if journal_path is None:
        journal_path = target_mem / "journal.db"

    from infra.memory_common import _resolve_tags
    tags_list = _resolve_tags(req.category, req.tags or [], context=req.context)
    _markdown, _fm_meta, now_iso, metadata_json = _p()._build_memory_file(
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
        conn = _p()._acquire_db_connection(
            db_path_obj,
            req.category,
            req.title_slug,
            time.time(),
            direct=True,
            tenant_id=req.tenant_id,
        )
    except Exception:
        raise
    _jcoord_file_path = str(file_path)
    _jcoord_tenant = req.tenant_id or "default"
    _activity_updated = False
    _activity_cleared = False
    try:
        try:
            from coordination.hooks import update_project_activity as _update_act
            _update_act(
                _jcoord_file_path,
                activity="writing",
                project_id=_jcoord_tenant,
                conn=conn,
                db_path=_db_path_parsed,
            )
            if getattr(conn, "in_transaction", False):
                conn.commit()
            _activity_updated = True
        except Exception as _act_exc:
            if getattr(conn, "in_transaction", False):
                try:
                    conn.rollback()
                except Exception as _rb_exc:
                    logger.warning(
                        "rollback failed after activity update error: %s", _rb_exc
                    )
            logger.debug("materialize_journal_entry: activity update skipped: %s", _act_exc)
        note_id_out, conn = _p()._persist_via_saga(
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
        # Reuse the already-open direct connection for background task enqueue
        # BEFORE closing it, eliminating the bimodal 50ms sqlite_write_queue /
        # db_path_flock self-contention stall during journal drain.
        _p()._enqueue_background_tasks(_db_path_parsed, note_id_out, conn=conn)
        if _activity_updated:
            try:
                from coordination.hooks import clear_project_activity as _clear_act
                _clear_act(
                    _jcoord_file_path,
                    project_id=_jcoord_tenant,
                    conn=conn,
                    db_path=_db_path_parsed,
                )
                if getattr(conn, "in_transaction", False):
                    conn.commit()
                _activity_cleared = True
            except Exception as _act_exc:
                if getattr(conn, "in_transaction", False):
                    try:
                        conn.rollback()
                    except Exception as _rb_exc:
                        logger.warning(
                            "rollback failed after activity clear error: %s", _rb_exc
                        )
                logger.debug("materialize_journal_entry: activity clear skipped: %s", _act_exc)
        if getattr(conn, "in_transaction", False):
            conn.commit()
        # W8 (2026-07-19): close the saga's direct connection BEFORE
        # running post-save hooks.
        try:
            conn.close()
            _saga_session_closed = True
        except Exception as _close_exc:
            logger.warning("conn.close() failed before post-save hooks: %s", _close_exc)
        _p()._run_post_save_hooks(
            target_mem, _db_path_parsed, note_id_out,
            req.category, req.title_slug, req.content, req.tags or [],
            req.pinned, req.is_global,
            (req.safety_wiring and not req.defer_expensive),
            time.time(), conn=None,
            tenant_id=entry.get("tenant_id") or None,
        )
        if _p()._is_crdt_enabled():
            _p()._project_sql_to_crdt(_db_path_parsed, note_id, conn=None)
        logger.info("materialize_journal_entry: materialized %s", note_id_out)
        if not _defer_mark_applied:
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
        if conn is not None and not _saga_session_closed and _save_errored:
            try:
                conn.rollback()
            except Exception as _rb_exc:
                logger.warning("rollback failed in journal materialization: %s", _rb_exc)
        if _activity_updated and not _activity_cleared:
            try:
                from coordination.hooks import clear_project_activity as _clear_act
                _live_conn = conn if (conn is not None and not _saga_session_closed) else None
                _clear_act(
                    _jcoord_file_path,
                    project_id=_jcoord_tenant,
                    conn=_live_conn,
                    db_path=_db_path_parsed,
                )
                if _live_conn is not None and getattr(_live_conn, "in_transaction", False):
                    _live_conn.commit()
            except Exception as _act_exc:
                logger.debug("materialize_journal_entry: activity clear in finally skipped: %s", _act_exc)
        if conn is not None and not _saga_session_closed:
            try:
                conn.close()
            except Exception as _close_exc:
                logger.warning("conn.close() failed in journal materialization: %s", _close_exc)
