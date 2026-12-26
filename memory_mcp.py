#!/usr/bin/env python3
"""Agentic Memory MCP server entry point with lazy PEP 562 exports.

Heavy subsystems (FastMCP, search_pipeline, save_pipeline, and the dynamically
discovered ``mcp_surface.mcp_*`` tool-registration modules) are deferred until
either ``memory_mcp.mcp`` / a re-exported attribute is accessed or the module
runs as ``__main__``. This keeps ``import memory_mcp`` lightweight while
preserving FP-001 dynamic ``@mcp.tool()`` registration via ``mcp_surface.mcp_tools``
and exact backward-compatible attribute identity.
"""

from __future__ import annotations

import importlib
import logging
import os
import shlex
import signal
import sys
import threading
from pathlib import Path
from typing import Any

# Pure stdlib thread-pool clamps (zero heavy imports — preserves cold-start
# budget). Must run before any model2vec/numpy/tokenizers import.
os.environ.setdefault("RAYON_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")
os.environ.setdefault("VECLIB_MAXIMUM_THREADS", "1")
os.environ.setdefault("NUMEXPR_NUM_THREADS", "1")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

# The agentic-memory project is special: scripts live at the top level of
# ~/.config/agentic-memory/, while global memories live one level deeper at
# ~/.config/agentic-memory/memory/.
GLOBAL_SCRIPTS_DIR = Path.home() / ".config" / "agentic-memory"
if str(GLOBAL_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(GLOBAL_SCRIPTS_DIR))

logger = logging.getLogger(__name__)

# Default auth mode across all MCP entrypoints and network listeners is
# fail-closed ("closed"). Operators must explicitly set MEMORY_AUTH_MODE="open"
# to disable RBAC enforcement.

_SEARCH_CACHE_QUERY_MAX = 256
_init_lock = threading.RLock()
_configured = False
_tools_registered = False


def _discover_mcp_tool_modules() -> tuple[str, ...]:
    """Dynamically discover all ``mcp_surface/mcp_*.py`` tool modules (FP-001)."""
    tools_dir = Path(__file__).resolve().parent / "mcp_surface"
    skip = {"mcp_tools", "mcp_instance"}
    return tuple(
        f"mcp_surface.{p.stem}"
        for p in sorted(tools_dir.glob("mcp_*.py"))
        if p.stem not in skip
    )

# Map backward-compatible attribute name -> (module_name, attr_name).
# When attr_name is None, the module itself is returned.
_LAZY_EXPORTS: dict[str, tuple[str, str | None]] = {
    # Modules
    "search_pipeline": ("search_pipeline", None),
    "tool_registry": ("tool_registry", None),
    # Core public API aliases (preserve object identity via canonical owners)
    "search_memories": ("search_pipeline", "search_memories"),
    "_search_pipeline_search_memories": ("search_pipeline", "search_memories"),
    "save_memory": ("save_pipeline", "save_memory"),
    # Shared infrastructure re-exports
    "_bootstrap_path": ("mcp_surface.mcp_common", "_bootstrap_path"),
    "configure_logging": ("infra.memory_common", "configure_logging"),
    "configure_rate_limits": ("infra.rate_limiter", "configure_rate_limits"),
    "resolve_active_memory_dir": ("infra.infrastructure", "resolve_active_memory_dir"),
    "with_audit": ("infra.infrastructure", "with_audit"),
    "safe_close_db": ("infra.memory_common", "safe_close_db"),
    "GLOBAL_MEM_DIR": ("infra.memory_config", "GLOBAL_MEM_DIR"),
    "get_memory_paths": ("infra.memory_config", "get_memory_paths"),
    # Cache re-exports
    "_search_cache": ("infra.cache", "_search_cache"),
    "_SEARCH_CACHE_MAX": ("infra.cache", "SEARCH_CACHE_MAX"),
    "_SEARCH_CACHE_TTL": ("infra.cache", "SEARCH_CACHE_TTL"),
    "_SEARCH_CACHE_TTL_ENABLED": ("infra.cache", "SEARCH_CACHE_TTL_ENABLED"),
    "safety_wiring": ("infra.cache", "safety_wiring"),
    "_make_cache_key": ("infra.cache", "make_cache_key"),
    "cache_stats": ("infra.cache", "cache_stats"),
    # Backward-compatible search_pipeline constants
    "_BB2_TURNS": ("search_pipeline", "_BB2_TURNS"),
    "_TEMPORAL_DECAY_MODE": ("search_pipeline", "_TEMPORAL_DECAY_MODE"),
    "_QUERY_TYPE_WEIGHTS": ("search_pipeline", "_QUERY_TYPE_WEIGHTS"),
    "_QW5_CHUNK_THRESHOLD": ("search_pipeline", "_QW5_CHUNK_THRESHOLD"),
    "_QW5_CHUNK_TARGET_SIZE": ("search_pipeline", "_QW5_CHUNK_TARGET_SIZE"),
    "_RRF_K": ("search_pipeline", "_RRF_K"),
    "_CROSS_ENCODER_BLEND": ("search_pipeline", "_CROSS_ENCODER_BLEND"),
    "_CE_STOPWORDS": ("search_pipeline", "_CE_STOPWORDS"),
    "_LATE_INTERACTION_ENABLED": ("search_pipeline", "_LATE_INTERACTION_ENABLED"),
    "_LATE_INTERACTION_BLEND": ("search_pipeline", "_LATE_INTERACTION_BLEND"),
    "_QUERY_EXPANSIONS": ("search_pipeline", "_QUERY_EXPANSIONS"),
    "_QUERY_EXPANSION_REVERSE": ("search_pipeline", "_QUERY_EXPANSION_REVERSE"),
    # MCP tool callables
    "memory_audit": ("mcp_surface.mcp_audit", "memory_audit"),
    "memory_audit_query": ("mcp_surface.mcp_audit", "memory_audit_query"),
    "memory_auto_save_hook": ("mcp_surface.mcp_memory", "memory_auto_save_hook"),
    "memory_auto_save_status": ("mcp_surface.mcp_memory", "memory_auto_save_status"),
    "memory_daily_digest": ("mcp_surface.mcp_memory", "memory_daily_digest"),
    "memory_delete": ("mcp_surface.mcp_memory", "memory_delete"),
    "memory_reinforce": ("mcp_surface.mcp_memory", "memory_reinforce"),
    "memory_restore": ("mcp_surface.mcp_memory", "memory_restore"),
    "memory_save": ("mcp_surface.mcp_memory", "memory_save"),
    "_mcp_memory_save_alias": ("mcp_surface.mcp_memory", "memory_save"),
    "memory_supersede": ("mcp_surface.mcp_memory", "memory_supersede"),
    "memory_trash": ("mcp_surface.mcp_memory", "memory_trash"),
    "memory_detect_contradictions": (
        "mcp_surface.mcp_maintenance",
        "memory_detect_contradictions",
    ),
    "memory_pinned_decay_check": (
        "mcp_surface.mcp_maintenance",
        "memory_pinned_decay_check",
    ),
    "memory_review_schedule": (
        "mcp_surface.mcp_maintenance",
        "memory_review_schedule",
    ),
    "memory_search": ("mcp_surface.mcp_search", "memory_search"),
    "memory_compact": ("mcp_surface.mcp_rebuild", "memory_compact"),
    "memory_summarize": ("mcp_surface.mcp_summarization", "memory_summarize"),
    "memory_adaptive_retention": (
        "mcp_surface.mcp_retention",
        "memory_adaptive_retention",
    ),
    # Async MCP pipeline helpers
    "async_memory_save": ("mcp_surface.mcp_async", "async_memory_save"),
    "async_memory_search": ("mcp_surface.mcp_async", "async_memory_search"),
    "async_memory_save_batch": ("mcp_surface.mcp_async", "async_memory_save_batch"),
    "async_memory_search_batch": ("mcp_surface.mcp_async", "async_memory_search_batch"),
    # Internal search helpers: query_parser
    "_did_you_mean": ("search.query_parser", "_did_you_mean"),
    "_expand_query": ("search.query_parser", "_expand_query"),
    "_top_recent_tags": ("search.query_parser", "_top_recent_tags"),
    "_top_recent_notes": ("search.query_parser", "_top_recent_notes"),
    "_top_recent_source_files": ("search.query_parser", "_top_recent_source_files"),
    "_build_zero_result_suggestions": (
        "search.query_parser",
        "_build_zero_result_suggestions",
    ),
    "_detect_query_type": ("search.query_parser", "_detect_query_type"),
    "_weights_for_query_type": ("search.query_parser", "_weights_for_query_type"),
    "_graph_rag_expand": ("search.query_parser", "_graph_rag_expand"),
    # Internal search helpers: synthesis
    "_bb1_split_sentences": ("search.synthesis", "_bb1_split_sentences"),
    "_bb1_synthesize": ("search.synthesis", "_bb1_synthesize"),
    "_BB1_SENT_SPLIT": ("search.synthesis", "_BB1_SENT_SPLIT"),
    "_BB1_DEFAULT_MAX_SENTENCES": ("search.synthesis", "_BB1_DEFAULT_MAX_SENTENCES"),
    "_BB1_CONTEXT_SENTENCES": ("search.synthesis", "_BB1_CONTEXT_SENTENCES"),
    "_bb2_extract_terms": ("search.synthesis", "_bb2_extract_terms"),
    "_bb2_is_reference_query": ("search.synthesis", "_bb2_is_reference_query"),
    "_bb2_resolve": ("search.synthesis", "_bb2_resolve"),
    "_bb2_record_turn": ("search.synthesis", "_bb2_record_turn"),
    "_bb2_clear_history": ("search.synthesis", "_bb2_clear_history"),
    "_BB2_LOCK": ("search.synthesis", "_BB2_LOCK"),
    "_BB2_HISTORY_MAX": ("search.synthesis", "_BB2_HISTORY_MAX"),
    "_BB2_PRONOUNS": ("search.synthesis", "_BB2_PRONOUNS"),
    "_BB2_REF_PHRASES": ("search.synthesis", "_BB2_REF_PHRASES"),
    "_BB2_STOPWORDS": ("search.synthesis", "_BB2_STOPWORDS"),
    # Internal search helpers: scoring
    "_reciprocal_rank_fusion": ("search.scoring", "_reciprocal_rank_fusion"),
    "_RERANK_WEIGHTS": ("search.scoring", "_RERANK_WEIGHTS"),
    "_temporal_decay_factor": ("search.scoring", "_temporal_decay_factor"),
    "_apply_temporal_decay": ("search.scoring", "_apply_temporal_decay"),
    "_apply_jaccard_surprise_penalty": (
        "search.scoring",
        "_apply_jaccard_surprise_penalty",
    ),
    "_strong_match_float": ("search.scoring", "_strong_match_float"),
    "_compute_final_score": ("search.scoring", "_compute_final_score"),
    # Internal search helpers: rerankers
    "_tokenize_for_ce": ("search.rerankers", "_tokenize_for_ce"),
    "_cross_encoder_score": ("search.rerankers", "_cross_encoder_score"),
    "_apply_cross_encoder_rerank": ("search.rerankers", "_apply_cross_encoder_rerank"),
    "_late_interaction_score": ("search.rerankers", "_late_interaction_score"),
    "_precompute_query_ngrams": ("search.rerankers", "_precompute_query_ngrams"),
    "_late_interaction_score_batch": (
        "search.rerankers",
        "_late_interaction_score_batch",
    ),
    "_apply_late_interaction_rerank": (
        "search.rerankers",
        "_apply_late_interaction_rerank",
    ),
    # Internal search helpers: chunk_index
    "_qw5_extract_keywords": ("search.chunk_index", "_qw5_extract_keywords"),
    "_qw5_keyword_similarity": ("search.chunk_index", "_qw5_keyword_similarity"),
    "_qw5_is_topic_boundary": ("search.chunk_index", "_qw5_is_topic_boundary"),
    "_qw5_chunk_content": ("search.chunk_index", "_qw5_chunk_content"),
    "_qw5_ensure_schema": ("search.chunk_index", "_qw5_ensure_schema"),
    "_qw5_index_chunks_for": ("search.chunk_index", "_qw5_index_chunks_for"),
    "_QW5_CHUNK_OVERLAP": ("search.chunk_index", "_QW5_CHUNK_OVERLAP"),
    "_QW5_CHUNK_MAX_SIZE": ("search.chunk_index", "_QW5_CHUNK_MAX_SIZE"),
    "_QW5_TOPIC_SIMILARITY_THRESHOLD": (
        "search.chunk_index",
        "_QW5_TOPIC_SIMILARITY_THRESHOLD",
    ),
    "_QW5_SENT_BOUNDARY": ("search.chunk_index", "_QW5_SENT_BOUNDARY"),
    "_QW5_STOPWORDS": ("search.chunk_index", "_QW5_STOPWORDS"),
    "_QW5_CHUNKS_SCHEMA_SQL": ("search.chunk_index", "_QW5_CHUNKS_SCHEMA_SQL"),
    "_QW5_CHUNKS_TRIGGERS_SQL": ("search.chunk_index", "_QW5_CHUNKS_TRIGGERS_SQL"),
    # Internal search helpers: orchestrator
    "_merge_chunk_hits": ("search.orchestrator", "_merge_chunk_hits"),
    "_fallback_embedding_search": ("search.orchestrator", "_fallback_embedding_search"),
}


def _ensure_server_configured() -> None:
    """Configure root logging and per-tool rate limits once on demand."""
    global _configured
    with _init_lock:
        if _configured:
            return
        from infra.memory_common import configure_logging

        configure_logging()
        try:
            from infra.rate_limiter import configure_rate_limits

            configure_rate_limits()
        except Exception as exc:
            logger.info(
                "rate_limits not configured (no [rate_limits] section or import error): %s",
                exc,
            )
        _configured = True


def _ensure_tools_registered() -> Any:
    """Lazily initialize FastMCP, register all MCP modules (FP-001), and strip ADMIN tools."""
    global _tools_registered
    with _init_lock:
        _ensure_server_configured()
        from mcp_surface.mcp_instance import mcp as _mcp

        if _tools_registered:
            globals()["mcp"] = _mcp
            return _mcp

        import tool_registry as _tool_registry

        # Single-SSOT dynamic discovery via mcp_surface.mcp_tools ensures every
        # mcp_surface/mcp_*.py module (including mcp_audit, mcp_memory, mcp_search,
        # mcp_rebuild, mcp_summarization, mcp_retention, mcp_auth, etc.) registers
        # before privileged ADMIN/DEPRECATED tools are stripped below.
        importlib.import_module("mcp_surface.mcp_tools")
        for mod_name in _discover_mcp_tool_modules():
            if mod_name not in sys.modules:
                importlib.import_module(mod_name)

        # Remove deprecated and admin tools from direct MCP surface.
        # Admin tools remain accessible via the memory_maintenance router.
        for _admin_name in list(_tool_registry.DEPRECATED) + list(
            _tool_registry.ADMIN_TOOLS
        ):
            try:
                _mcp.remove_tool(_admin_name)
            except Exception as exc:
                logger.debug("skip tool removal: %s (%s)", _admin_name, exc)

        _tools_registered = True
        globals()["mcp"] = _mcp
        return _mcp


def __getattr__(name: str) -> Any:
    if name == "mcp":
        return _ensure_tools_registered()
    spec = _LAZY_EXPORTS.get(name)
    if spec is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = spec
    mod = importlib.import_module(mod_name)
    value = mod if attr_name is None else getattr(mod, attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY_EXPORTS) | {"mcp"})


def _check_closed_auth_startup_diagnostic(
    db_path: str | Path | None = None,
    agent_id: str | None = None,
) -> str | None:
    """Warn on stderr if closed auth mode denies ``memory:read``.

    Returns the warning message when emitted, or ``None`` when auth mode is
    not ``"closed"``, no agent principal is set, the DB is missing/unreadable,
    or the principal already holds ``memory:read``. Never raises and never
    writes to stdout (safe for JSON-RPC stdio MCP servers).
    """
    auth_mode = os.environ.get("MEMORY_AUTH_MODE", "closed").strip().lower()
    if auth_mode != "closed":
        return None

    raw_principal = (
        agent_id
        if agent_id is not None
        else os.environ.get("MEMORY_AGENT_ID", "")
    )
    principal_id = str(raw_principal).strip().lower()
    if not principal_id:
        return None

    target_str = str(db_path).strip() if db_path is not None else ""
    if not target_str:
        target_str = os.environ.get("MEMORY_DB_PATH", "").strip()
    if not target_str:
        try:
            from infra.infrastructure import resolve_active_memory_dir

            target_str = str(resolve_active_memory_dir() / "memory.db")
        except Exception as exc:
            logger.debug("auth startup diagnostic skipped (no db path): %s", exc)
            return None

    target_db = Path(target_str)
    if not target_db.exists():
        return None

    try:
        from infra.db import open_db
        from infra.rbac import check_permission

        with open_db(target_db, timeout=5.0, write=False) as conn:
            has_rbac = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master "
                    "WHERE type = 'table' AND name = 'role_bindings' LIMIT 1"
                ).fetchone()
                is not None
            )
            if not has_rbac:
                return None
            allowed = check_permission(conn, principal_id, "memory", "read")
    except Exception as exc:
        logger.debug(
            "auth startup diagnostic skipped for principal %r: %s",
            principal_id,
            exc,
        )
        return None

    if allowed:
        return None

    safe_id = "".join(ch for ch in principal_id if ch.isprintable()).strip()
    quoted_id = shlex.quote(safe_id)
    msg = (
        f"Principal '{safe_id}' lacks memory:read in closed auth mode. "
        f"Run: venv/bin/python cli.py auth bootstrap-local {quoted_id} "
        "--tenant default --ops-read"
    )
    logger.warning(msg)
    root = logging.getLogger()
    has_stderr_handler = any(
        isinstance(h, logging.StreamHandler)
        and getattr(h, "stream", None) is sys.stderr
        for h in root.handlers
    )
    uses_last_resort = not logger.hasHandlers() and logging.lastResort is not None
    if not has_stderr_handler and not uses_last_resort:
        print(f"WARNING: {msg}", file=sys.stderr)
    return msg


class _PostInitCheckpointSendStream:
    """Proxy send stream that triggers background WAL checkpoint after MCP initialize responds."""

    def __init__(
        self,
        inner: Any,
        on_initialized: Any,
        _state: dict[str, bool] | None = None,
    ) -> None:
        self._inner = inner
        self._on_initialized = on_initialized
        self._state = _state if _state is not None else {"fired": False}

    async def send(self, item: Any) -> Any:
        result = await self._inner.send(item)
        if not self._state["fired"]:
            self._state["fired"] = True
            try:
                self._on_initialized()
            except Exception as exc:
                logger.debug("post-initialize WAL checkpoint dispatch skipped: %s", exc)
        return result

    async def aclose(self) -> Any:
        return await self._inner.aclose()

    def clone(self) -> _PostInitCheckpointSendStream:
        return _PostInitCheckpointSendStream(
            self._inner.clone(), self._on_initialized, self._state
        )

    async def __aenter__(self) -> _PostInitCheckpointSendStream:
        await self._inner.__aenter__()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> Any:
        return await self._inner.__aexit__(exc_type, exc, tb)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _install_post_initialize_wal_checkpoint(
    mcp_app: Any,
    db_path: str | Path | None = None,
) -> bool:
    """Install a one-shot hook running startup WAL checkpoint after MCP initialize replies."""
    lowlevel = getattr(mcp_app, "_mcp_server", None)
    if lowlevel is None or not hasattr(lowlevel, "run"):
        return False
    if getattr(lowlevel, "_tcw_wal_hook_installed", False):
        return True

    orig_run = lowlevel.run

    def _trigger_checkpoint() -> None:
        try:
            from infra.db import schedule_startup_wal_checkpoint

            target_str = str(db_path).strip() if db_path is not None else ""
            if not target_str:
                target_str = os.environ.get("MEMORY_DB_PATH", "").strip()
            if not target_str:
                from infra.infrastructure import resolve_active_memory_dir

                target_str = str(resolve_active_memory_dir() / "memory.db")
            schedule_startup_wal_checkpoint(Path(target_str))
        except Exception as exc:
            logger.debug("startup WAL checkpoint trigger failed: %s", exc)

    async def _wrapped_run(read_stream: Any, write_stream: Any, *args: Any, **kwargs: Any) -> Any:
        wrapped_write = _PostInitCheckpointSendStream(write_stream, _trigger_checkpoint)
        try:
            return await orig_run(read_stream, wrapped_write, *args, **kwargs)
        finally:
            try:
                from infra.db import stop_startup_wal_checkpoint

                stop_startup_wal_checkpoint(timeout_s=0.5)
            except Exception:
                pass

    lowlevel.run = _wrapped_run
    lowlevel._tcw_wal_hook_installed = True
    return True


def _maybe_acquire_mcp_singleton() -> bool:
    """Enforce the MCP singleton lock only when explicitly opted in.

    Multiple IDE/agent clients legitimately spawn concurrent stdio MCP servers
    against the same DB; SQLite WAL + CQRS ``write_journal`` are multi-client
    safe. Set ``MEMORY_MCP_SINGLETON=1`` to opt into single-instance locking.
    """
    raw = os.environ.get("MEMORY_MCP_SINGLETON", "").strip().lower()
    if raw not in {"1", "true", "yes", "on"}:
        logger.debug(
            "stdio MCP running in multi-client mode (WAL + write_journal safe); "
            "set MEMORY_MCP_SINGLETON=1 to enforce single-instance lock"
        )
        return True

    try:
        from infra.mcp_singleton import acquire_mcp_singleton

        if not acquire_mcp_singleton():
            logger.error(
                "Another memory_mcp process is already running "
                "(MEMORY_MCP_SINGLETON=1). Exiting to prevent flock contention. "
                "Kill the existing process or check for stale lock files in memory/"
            )
            return False
    except ImportError:
        logger.debug("mcp_singleton module not available, skipping singleton guard")
    return True


if __name__ == "__main__":
    # Parse --agent-id before initialization so agent context and optional
    # singleton locking scope correctly even without env vars.
    import argparse

    _parser = argparse.ArgumentParser()
    _parser.add_argument("--agent-id", default="", help="Set MEMORY_AGENT_ID")
    _args, _ = _parser.parse_known_args()
    if _args.agent_id:
        os.environ["MEMORY_AGENT_ID"] = _args.agent_id

    mcp = _ensure_tools_registered()

    # Initialize agent context now that MEMORY_AGENT_ID is set.
    _agent_id = os.environ.get("MEMORY_AGENT_ID", "")
    _effective_db = os.environ.get("MEMORY_DB_PATH") or None
    try:
        from agent_context import init_agent

        if _agent_id:
            init_agent(_agent_id, db_path=_effective_db)
            logger.info("memory_mcp: initialized agent context for %s", _agent_id)
    except Exception as exc:
        logger.warning("memory_mcp: failed to initialize agent context: %s", exc)

    # Surface actionable guidance on stderr if closed auth denies memory:read.
    _check_closed_auth_startup_diagnostic(
        db_path=_effective_db,
        agent_id=_agent_id,
    )

    # Multi-client stdio MCP is safe by default (WAL + write_journal CQRS).
    # Singleton lock is opt-in via MEMORY_MCP_SINGLETON=1 so sibling IDE
    # MCP servers are never blocked or killed.
    if not _maybe_acquire_mcp_singleton():
        sys.exit(1)

    # Start the optional CRDT sync server as a daemon thread.
    try:
        from infra.infrastructure import resolve_active_memory_dir
        from infra.sync_server import start_server_from_config

        active_dir = resolve_active_memory_dir()
        start_server_from_config(active_dir / "memory.db")
    except Exception as e:
        logger.info("sync server not started: %s", e)

    # Phase 2: CQRS write-journal reconciler runs as a separate process
    # (background/journal_reconciler.py) driven by cron every 5 minutes.
    try:
        from config import get_config

        _cfg = get_config()
        if getattr(_cfg, "write_journal", False):
            logger.info(
                "write_journal: reconciler runs as separate process "
                "(background/journal_reconciler.py)"
            )
    except Exception as e:
        logger.debug("write_journal config check skipped: %s", e)

    _install_post_initialize_wal_checkpoint(mcp, _effective_db)
    logger.info("memory_mcp: step1 - signal setup")
    signal.signal(signal.SIGPIPE, signal.SIG_IGN)
    logger.info("memory_mcp: step2 - about to call mcp.run()")
    try:
        mcp.run()
        logger.info("memory_mcp: step3 - mcp.run() returned normally")
    except (BrokenPipeError, OSError, EOFError):
        logger.info(
            "memory_mcp: mcp.run() exited with pipe/EOF error (expected during restart)"
        )
    except Exception as e:
        logger.error("memory_mcp: mcp.run() failed: %s", e)
    logger.info("memory_mcp: step4 - exiting")
