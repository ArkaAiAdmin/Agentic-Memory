"""MemoryClient — core SDK class wrapping the agentic-memory system."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any
import builtins

from agentic_memory.exceptions import (
    ValidationError,
)
from agentic_memory.models import (
    MemoryResult,
    SearchResults,
    Stats,
    IntegrityReport,
    Fact,
)
from agentic_memory.utils import (
    resolve_db_path,
    get_db_connection,
    safe_close_db,
    parse_search_results,
)


class MemoryClient:
    """Core SDK client for the agentic-memory system.

    Wraps the full 79-tool MCP surface as a typed Python API. Every
    operation goes through the same save/search pipeline used by the
    MCP server.

    Examples::

        mc = MemoryClient()
        note_id = mc.save("User prefers dark mode")
        results = mc.search("What does the user prefer?")
        mc.delete(note_id)
    """

    def __init__(
        self,
        db_path: str | Path | None = None,
    ) -> None:
        self._db_path = resolve_db_path(db_path)
        self._kg: object = None
        self._temporal: object = None
        self._admin: object = None

    # ── CRUD ──────────────────────────────────────────────────────────

    def save(
        self,
        content: str,
        category: str = "sdk",
        tags: list[str] | None = None,
        pinned: bool = False,
        is_global: bool = False,
        importance: int = 3,
        title_slug: str = "",
        tenant_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        project: str = "",
        data_subject_sub: str | None = None,
    ) -> str:
        """Save a memory and return its note ID.

        Args:
            content: Text content to store.
            category: Subdirectory under ``memory/`` (lessons, projects,
                decisions, preferences, sessions, sdk).
            tags: Optional list of tag strings.
            pinned: If True, the note is boosted in recall.
            is_global: If True, stores at the global config level.
            importance: 1-5 ranking weight (default 3).
            title_slug: Optional explicit slug; auto-generated if empty.
            tenant_id: Optional explicit tenant scope. When provided it is
                authoritative and forwarded to the save pipeline so the row is
                scoped to the caller's tenant (CHANGE 5: tenant write-path
                validation). When omitted, the pipeline falls back to the
                agent context / "default".
            data_subject_sub: Optional GDPR data subject identifier.
        """
        if not content or not content.strip():
            raise ValidationError("Content must be non-empty")
        if isinstance(importance, bool) or not isinstance(importance, int):
            raise ValidationError("Importance must be an integer between 1 and 5")
        if not (1 <= importance <= 5):
            raise ValidationError("Importance must be between 1 and 5")

        from infra._lazy_imports import save_memory_auto

        slug = title_slug or _auto_slug(content)
        extra_kwargs: dict[str, Any] = {}
        if metadata is not None:
            extra_kwargs["metadata"] = metadata
        if project:
            extra_kwargs["project"] = project
        if data_subject_sub is not None:
            from infra.gdpr import validate_data_subject_sub

            try:
                extra_kwargs["data_subject_sub"] = validate_data_subject_sub(data_subject_sub)
            except ValueError as exc:
                raise ValidationError(str(exc)) from exc
        note_id = save_memory_auto(
            content=content,
            category=category,
            title_slug=slug,
            tags=tags or [],
            pinned=pinned,
            is_global=is_global,
            importance=importance,
            db_path=str(self._db_path),
            tenant_id=tenant_id,
            **extra_kwargs,
        )

        return str(note_id)

    def search(
        self,
        query: str,
        limit: int = 5,
        rerank: bool = True,
        boost_pinned: bool = True,
        recency_weight: float = 0.1,
        include_global: bool = True,
        include_facts: bool = True,
        fact_limit: int = 5,
        synthesize: bool = False,
        max_synthesis_sentences: int = 5,
        tags: list[str] | None = None,
        # Default fts: sub-100ms. Hybrid costs ~8s semantic query-parse
        # and auto-escalates to cross-encoder rerank on reasoning-shaped
        # queries — opt in explicitly when needed.
        mode: str = "fts",
        light: bool = False,
        category: str = "",
        project: str = "",
        tenant_id: str | None = None,
    ) -> SearchResults:
        """Search memories by semantic and keyword relevance.

        Runs a hybrid search combining FTS5 BM25 with vector similarity,
        optionally reranking results via a cross-encoder model.

        Args:
            query: Natural-language search query (required).
            limit: Maximum number of results to return (default 5).
            rerank: Enable cross-encoder reranking for higher precision
                (default True).
            boost_pinned: Boost pinned memories in ranking (default True).
            recency_weight: Weight factor for recency in the final score;
                0.0 disables recency bias (default 0.1).
            include_global: Include global-scope memories (default True).
            include_facts: Include KG facts in results (default True).
            fact_limit: Maximum number of KG facts to return (default 5).
            synthesize: Generate an LLM-synthesized answer from results
                (default False, adds latency).
            max_synthesis_sentences: Max sentences in synthesis output
                when synthesize=True (default 5).
            tags: Optional list of tag strings to filter results by.
            light: Skip expensive cross-encoder reranking pass for fast retrieval (default False).

        Returns:
            SearchResults containing a list of MemoryResult objects
            sorted by relevance score, plus optional synthesis text.

        Raises:
            ValidationError: If query is empty.

        Examples::

            results = mc.search("dark mode", limit=10, rerank=True)
            for r in results:
                print(f"[{r.score:.2f}] {r.content}")

            results = mc.search("python", synthesize=True)
            print(results.synthesis)
        """
        from infra._lazy_imports import search_memories

        search_extra: dict[str, Any] = {}
        if category:
            search_extra["category"] = category
        if project:
            search_extra["project"] = project
        resolved_tenant = tenant_id if tenant_id else _resolve_tenant()
        raw = search_memories(
            db_path=self._db_path,
            query=query,
            limit=max(limit * 5, 50) if project else limit,
            include_global=include_global,
            rerank=rerank,
            boost_pinned=boost_pinned,
            recency_weight=recency_weight,
            include_facts=include_facts,
            fact_limit=fact_limit,
            synthesize=synthesize,
            max_synthesis_sentences=max_synthesis_sentences,
            tags=tags,
            tenant_id=resolved_tenant,
            mode=mode,
            light=light,
            **search_extra,
        )

        items = parse_search_results(raw)
        results = []
        for r in items:
            merged_meta: dict[str, Any] = {
                k: v
                for k, v in r.items()
                if k
                not in (
                    "id",
                    "content",
                    "final_score",
                    "rank",
                    "tags",
                    "category",
                    "created_at",
                    "pinned",
                    "importance",
                    "metadata",
                )
            }
            raw_item_meta = r.get("metadata")
            if isinstance(raw_item_meta, dict):
                merged_meta.update(raw_item_meta)
            elif isinstance(raw_item_meta, str) and raw_item_meta.strip():
                try:
                    parsed_m = json.loads(raw_item_meta)
                    if isinstance(parsed_m, dict):
                        merged_meta.update(parsed_m)
                except (json.JSONDecodeError, TypeError):
                    pass
            if project and merged_meta.get("project") != project:
                continue
            results.append(
                MemoryResult(
                    id=r.get("id", ""),
                    content=r.get("content", ""),
                    score=float(r.get("final_score", r.get("rank", 0))),
                    tags=r.get("tags", []),
                    category=r.get("category", ""),
                    created_at=r.get("created_at") or r.get("created") or "",
                    pinned=bool(r.get("pinned", False)),
                    importance=int(r.get("importance") or 3),
                    metadata=merged_meta,
                )
            )
            if len(results) >= limit:
                break

        synthesis = ""
        raw_dict: dict = {}
        if isinstance(raw, str):
            try:
                raw_dict = json.loads(raw)
            except (json.JSONDecodeError, ValueError):
                raw_dict = {}
        elif isinstance(raw, dict):
            raw_dict = raw
        if raw_dict:
            s = raw_dict.get("synthesis", "")
            if isinstance(s, dict):
                synthesis = s.get("answer", str(s))
            elif isinstance(s, str):
                synthesis = s

        return SearchResults(
            results=results,
            total=len(results),
            synthesis=synthesis,
            query=query,
        )

    def delete(self, note_id: str, hard: bool = False, *, tenant_id: str | None = None) -> bool:
        """Soft-delete (or hard-purge) a memory by note ID, scoped to a tenant.

        When tenant_id is not provided, resolves from the current agent
        context (falling back to "default").
        """
        from memory_delete import soft_delete_note, hard_delete_note

        if hard:
            return hard_delete_note(str(self._db_path), note_id, tenant_id=tenant_id)
        return soft_delete_note(str(self._db_path), note_id, tenant_id=tenant_id)

    def restore(self, note_id: str, *, tenant_id: str | None = None) -> bool:
        """Restore a soft-deleted memory, scoped to a tenant.

        When tenant_id is not provided, resolves from the current agent
        context (falling back to "default").
        """
        from memory_delete import restore_note

        return restore_note(str(self._db_path), note_id, tenant_id=tenant_id)

    def update(
        self,
        note_id: str,
        *,
        content: str | None = None,
        tags: list[str] | None = None,
        pinned: bool | None = None,
        importance: int | None = None,
        category: str | None = None,
        metadata: dict[str, Any] | None = None,
        project: str | None = None,
        tenant_id: str | None = None,
    ) -> bool:
        """Update fields of an existing memory, scoped to a tenant."""
        if tenant_id is None:
            tenant_id = _resolve_tenant()
        if importance is not None:
            if isinstance(importance, bool) or not isinstance(importance, int):
                raise ValidationError("Importance must be an integer between 1 and 5")
            if not (1 <= importance <= 5):
                raise ValidationError("Importance must be between 1 and 5")
        if category is not None:
            if (
                not isinstance(category, str)
                or not category.strip()
                or category.strip() in (".", "..")
                or "/" in category
                or "\\" in category
                or category.startswith("~")
                or len(category) > 64
            ):
                raise ValidationError(
                    "Invalid category. Must be a non-empty single segment up to 64 chars."
                )
        if metadata is not None and not isinstance(metadata, dict):
            raise ValidationError("Metadata must be a JSON object")

        if content is not None and not content.strip():
            raise ValidationError("Content must be non-empty")

        # Content or category changes MUST route through save_memory(..., safety_wiring=True)
        # so .md files stay synced (Rule 11), injection scans run, and the saga executes (Rule 1).
        if content is not None or category is not None:
            conn = get_db_connection(self._db_path, tenant_id=tenant_id)
            try:
                existing_row = conn.execute(
                    "SELECT content, category, tags, pinned, importance, metadata, source_file "
                    "FROM memories WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                    (note_id, tenant_id),
                ).fetchone()
            finally:
                safe_close_db(conn)
            if existing_row is None:
                return False

            ex_content, ex_cat, ex_tags_raw, ex_pinned, ex_imp, ex_meta_raw, ex_source = existing_row
            existing_meta: dict[str, Any] = {}
            if ex_meta_raw:
                try:
                    parsed_existing = json.loads(ex_meta_raw) if isinstance(ex_meta_raw, str) else ex_meta_raw
                    if isinstance(parsed_existing, dict):
                        existing_meta = parsed_existing
                except (json.JSONDecodeError, TypeError):
                    existing_meta = {}
            merged_meta = {**existing_meta, **(metadata or {})}
            if project is not None:
                merged_meta["project"] = project

            existing_tags: list[str] = []
            if ex_tags_raw:
                try:
                    parsed_tags = json.loads(ex_tags_raw) if isinstance(ex_tags_raw, str) else ex_tags_raw
                    if isinstance(parsed_tags, list):
                        existing_tags = [str(t) for t in parsed_tags]
                except (json.JSONDecodeError, TypeError):
                    existing_tags = []

            target_cat = category.strip() if category is not None else (
                ex_cat or (note_id.split("/", 1)[0] if "/" in note_id else "lessons")
            )
            slug = note_id.split("/", 1)[1] if "/" in note_id else note_id
            raw_content = content if content is not None else (ex_content or "")
            fm_match = re.match(r"^---\r?\n.*?\r?\n---\r?\n", raw_content, flags=re.DOTALL)
            body_to_save = raw_content[fm_match.end():] if fm_match else raw_content
            inferred_global = bool(
                (ex_source and str(ex_source).startswith("global/"))
                or note_id.startswith("global/")
            )

            from save_pipeline import save_memory, SaveValidationError

            try:
                saved = save_memory(
                    content=body_to_save,
                    category=target_cat,
                    title_slug=slug,
                    tags=list(tags) if tags is not None else existing_tags,
                    pinned=bool(pinned) if pinned is not None else bool(ex_pinned),
                    importance=int(importance) if importance is not None else int(ex_imp or 3),
                    is_global=inferred_global,
                    safety_wiring=True,
                    db_path=str(self._db_path),
                    note_id=note_id,
                    defer_expensive=True,
                    tenant_id=tenant_id,
                    metadata=merged_meta,
                )
            except SaveValidationError as exc:
                raise ValidationError(str(exc)) from exc
            if isinstance(saved, str) and '"error"' in saved:
                raise ValidationError(saved)
            return True

        fields: dict[str, Any] = {}
        if tags is not None:
            fields["tags"] = json.dumps(tags) if isinstance(tags, list) else str(tags)
        if pinned is not None:
            fields["pinned"] = 1 if pinned else 0
        if importance is not None:
            fields["importance"] = int(importance)
        if not fields and metadata is None and project is None:
            conn = get_db_connection(self._db_path, tenant_id=tenant_id)
            try:
                row = conn.execute(
                    "SELECT 1 FROM memories WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                    (note_id, tenant_id),
                ).fetchone()
                return row is not None
            finally:
                safe_close_db(conn)

        conn = get_db_connection(self._db_path, tenant_id=tenant_id)
        try:
            if not getattr(conn, "in_transaction", False):
                conn.execute("BEGIN IMMEDIATE")
            if metadata is not None or project is not None:
                existing_row = conn.execute(
                    "SELECT metadata FROM memories WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                    (note_id, tenant_id),
                ).fetchone()
                if existing_row is None:
                    conn.rollback()
                    return False
                curr_meta: dict[str, Any] = {}
                if existing_row[0]:
                    try:
                        parsed_existing = json.loads(existing_row[0]) if isinstance(existing_row[0], str) else existing_row[0]
                        if isinstance(parsed_existing, dict):
                            curr_meta = parsed_existing
                    except (json.JSONDecodeError, TypeError):
                        curr_meta = {}
                if metadata is not None:
                    merged_meta = {**curr_meta, **metadata}
                else:
                    merged_meta = dict(curr_meta)
                if project is not None:
                    merged_meta["project"] = project
                fields["metadata"] = json.dumps(merged_meta)

            from datetime import datetime, timezone
            from save.pipeline import update_memory_columns

            fields["updated_at"] = datetime.now(timezone.utc).isoformat()
            changed = update_memory_columns(
                conn, note_id, fields, tenant_id=tenant_id, require_not_deleted=True
            )
            conn.commit()
            return changed > 0
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            safe_close_db(conn)

    def get(self, note_id: str, *, tenant_id: str = "default") -> MemoryResult | None:
        """Retrieve a single memory by note ID, scoped to a tenant."""
        conn = get_db_connection(self._db_path, tenant_id=tenant_id)
        try:
            row = conn.execute(
                "SELECT id, content, tags, category, created_at, "
                "       pinned, importance, metadata "
                "FROM memories WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                (note_id, tenant_id),
            ).fetchone()
            if not row:
                return None
            meta_dict: dict[str, Any] = {}
            if row[7]:
                try:
                    parsed_meta = json.loads(row[7]) if isinstance(row[7], str) else row[7]
                    if isinstance(parsed_meta, dict):
                        meta_dict = parsed_meta
                except (json.JSONDecodeError, TypeError):
                    meta_dict = {}
            return MemoryResult(
                id=row[0],
                content=row[1],
                tags=row[2] or [],
                category=row[3] or "",
                created_at=row[4] or "",
                pinned=bool(row[5]),
                importance=int(row[6] or 3),
                metadata=meta_dict,
            )
        finally:
            safe_close_db(conn)

    def list(
        self,
        limit: int = 50,
        offset: int = 0,
        category: str = "",
        *,
        project: str = "",
        tenant_id: str | None = None,
    ) -> list[MemoryResult]:
        """List recent memories (newest first), optionally filtered by category or project.

        Uses explicit tenant scoping. When tenant_id is not provided,
        resolves from the current agent context (falling back to "default").
        """
        if tenant_id is None:
            tenant_id = _resolve_tenant()
        conn = get_db_connection(self._db_path, tenant_id=tenant_id)
        try:
            where_clauses = ["deleted_at IS NULL", "tenant_id = ?"]
            sql_params: list[Any] = [tenant_id]
            if category:
                where_clauses.append("category = ?")
                sql_params.append(category)
            if project:
                where_clauses.append(
                    "metadata IS NOT NULL AND json_valid(metadata) AND json_extract(metadata, '$.project') = ?"
                )
                sql_params.append(project)
            sql_params.extend([limit, offset])
            rows = conn.execute(
                "SELECT id, content, tags, category, created_at, "
                "       pinned, importance, metadata "
                f"FROM memories WHERE {' AND '.join(where_clauses)} "
                "ORDER BY created_at DESC LIMIT ? OFFSET ?",
                tuple(sql_params),
            ).fetchall()
            out: list[MemoryResult] = []
            for r in rows:
                meta_dict: dict[str, Any] = {}
                if r[7]:
                    try:
                        parsed_meta = json.loads(r[7]) if isinstance(r[7], str) else r[7]
                        if isinstance(parsed_meta, dict):
                            meta_dict = parsed_meta
                    except (json.JSONDecodeError, TypeError):
                        meta_dict = {}
                out.append(
                    MemoryResult(
                        id=r[0],
                        content=r[1],
                        tags=r[2] or [],
                        category=r[3] or "",
                        created_at=r[4] or "",
                        pinned=bool(r[5]),
                        importance=int(r[6] or 3),
                        metadata=meta_dict,
                    )
                )
            return out
        finally:
            safe_close_db(conn)

    def clear(self, *, tenant_id: str = "default", confirm: bool = False, hard: bool = False) -> int:
        """Clear memories for a specific tenant. Returns count cleared.

        By default performs a soft-delete (sets deleted_at). Pass hard=True
        AND confirm=True to permanently delete rows.
        """
        if hard and not confirm:
            raise ValueError("hard clear requires confirm=True")
        conn = get_db_connection(self._db_path, tenant_id=tenant_id)
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            if hard:
                from save.cleanup import delete_memories_by_source_prefix

                n = delete_memories_by_source_prefix(
                    conn, ("sdk-%", "sdk/%"), tenant_id=tenant_id
                )
            else:
                from datetime import datetime, timezone
                from save.pipeline import update_memory_columns_batch

                now = datetime.now(timezone.utc).isoformat()
                rows = conn.execute(
                    "SELECT id FROM memories WHERE (source_file LIKE 'sdk-%' OR source_file LIKE 'sdk/%') "
                    "AND tenant_id = ? AND deleted_at IS NULL",
                    (tenant_id,),
                ).fetchall()
                n = update_memory_columns_batch(
                    conn,
                    [r[0] for r in rows],
                    {"deleted_at": now, "updated_at": now},
                    tenant_id=tenant_id,
                    require_not_deleted=True,
                )
            conn.commit()
            return int(n) if n is not None else 0
        finally:
            safe_close_db(conn)

    def stats(self, *, tenant_id: str | None = None) -> Stats:
        """Return memory system statistics, scoped to a tenant.

        When tenant_id is not provided, resolves from the current agent
        context (falling back to "default").
        """
        if tenant_id is None:
            tenant_id = _resolve_tenant()
        conn = get_db_connection(self._db_path, tenant_id=tenant_id)
        try:
            memories = conn.execute(
                "SELECT COUNT(*) FROM memories WHERE deleted_at IS NULL AND tenant_id = ?",
                (tenant_id,),
            ).fetchone()[0]
            vec_keys = conn.execute("SELECT COUNT(*) FROM memory_vec_keys").fetchone()[
                0
            ]
            chunks = conn.execute("SELECT COUNT(*) FROM memory_chunks").fetchone()[0]
            facts = conn.execute("SELECT COUNT(*) FROM kg_facts").fetchone()[0]
            entities = conn.execute("SELECT COUNT(*) FROM kg_entities").fetchone()[0]
            relations = conn.execute("SELECT COUNT(*) FROM kg_edges").fetchone()[0]
            return Stats(
                memories=int(memories),
                vector_keys=int(vec_keys),
                chunks=int(chunks),
                facts=int(facts),
                entities=int(entities),
                relations=int(relations),
            )
        finally:
            safe_close_db(conn)

    # ── Safety ────────────────────────────────────────────────────────

    def scan_injection(self, content: str) -> dict[str, Any]:
        """Scan content for prompt-injection patterns."""
        from mcp_surface.mcp_safety import memory_scan_injection

        raw = memory_scan_injection(content=content)
        if isinstance(raw, str):
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
            return {}
        if isinstance(raw, dict):
            return raw
        return {}

    def check_contradictions(
        self, content: str, top_n: int = 20
    ) -> builtins.list[dict[str, Any]]:
        """Check content for phrase-level contradictions."""
        from mcp_surface.mcp_safety import memory_check_contradictions

        raw = memory_check_contradictions(content=content, top_n=top_n)
        items = json.loads(raw) if isinstance(raw, str) else raw
        return items if isinstance(items, list) else []

    # ── User profile ──────────────────────────────────────────────────

    def get_user_profile(self) -> dict[str, Any]:
        """Get the user preference profile."""
        from mcp_surface.mcp_profile import memory_user_profile

        raw = memory_user_profile()
        if isinstance(raw, str):
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
            return {}
        if isinstance(raw, dict):
            return raw
        return {}

    def record_access(
        self,
        note_id: str,
        source: str = "search",
        category: str = "",
        tags: str = "",
    ) -> None:
        """Record that a note was accessed (opt-in via MEMORY_USER_PROFILE=1)."""
        from mcp_surface.mcp_profile import memory_profile_access

        memory_profile_access(
            note_id=note_id,
            source=source,
            category=category,
            tags=tags,
        )

    # ── Integrity ──────────────────────────────────────────────────────

    def check_integrity(self, deep: bool = False) -> IntegrityReport:
        """Run a health check on the memory DB."""
        from mcp_surface.mcp_audit import memory_check_integrity

        raw = memory_check_integrity(deep=deep)
        data = json.loads(raw) if isinstance(raw, str) else raw
        if isinstance(data, dict):
            passed_raw = data.get("passed", data.get("healthy", True))
            errors_raw = data.get("errors", data.get("issues", []))
            return IntegrityReport(
                passed=bool(passed_raw) if passed_raw is not None else True,
                errors=list(errors_raw) if isinstance(errors_raw, list) else [str(errors_raw)],
                warnings=list(data.get("warnings", [])),
                stats=dict(data.get("stats", {})),
            )
        return IntegrityReport(
            passed=bool(data),
            errors=[str(data)] if not data else [],
        )

    def audit(self) -> dict[str, Any]:
        """Audit memory system health (SRMA metrics)."""
        from mcp_surface.mcp_audit import memory_audit

        raw = memory_audit()
        if isinstance(raw, str):
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
            return {}
        if isinstance(raw, dict):
            return raw
        return {}

    # ── Facts ─────────────────────────────────────────────────────────

    def search_facts(self, query: str, limit: int = 10) -> builtins.list[Fact]:
        """Search extracted facts (SPO triples)."""
        from mcp_surface.mcp_kg import memory_facts_search

        raw = memory_facts_search(query=query, limit=limit)
        if isinstance(raw, str):
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                raw = parsed.get("results", parsed.get("data", []))
            else:
                raw = parsed
        items = raw if isinstance(raw, list) else []
        return [
            Fact(
                id=f.get("id", ""),
                subject=f.get("subject", ""),
                predicate=f.get("predicate", ""),
                obj=f.get("object", f.get("obj", "")),
                confidence=float(f.get("confidence", 1.0)),
                source_memory=f.get("source_note_id", f.get("source_memory", "")),
                event_time=f.get("event_time", ""),
                event_time_granularity=f.get("event_time_granularity", ""),
                valid_at=f.get("valid_at", ""),
                invalid_at=f.get("invalid_at", ""),
                superseded_by=f.get("superseded_by", ""),
                supersedes=f.get("supersedes", ""),
                contradiction_score=float(f.get("contradiction_score", 0.0)),
                locked=bool(f.get("locked", False)),
            )
            for f in items
        ]

    def list_facts(self, limit: int = 50, offset: int = 0) -> builtins.list[Fact]:
        """List recent facts."""
        conn = get_db_connection(self._db_path)
        try:
            rows = conn.execute(
                "SELECT id, subject, predicate, object, confidence, category, "
                "       source_note_id, event_time, event_time_granularity, "
                "       valid_at, invalid_at, superseded_by, supersedes, "
                "       contradiction_score, locked "
                "FROM kg_facts ORDER BY id DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
            return [
                Fact(
                    id=r[0],
                    subject=r[1],
                    predicate=r[2],
                    obj=r[3],
                    confidence=float(r[4] or 1.0),
                    source_memory=r[6] or "",
                    event_time=r[7] or "",
                    event_time_granularity=r[8] or "",
                    valid_at=r[9] or "",
                    invalid_at=r[10] or "",
                    superseded_by=r[11] or "",
                    supersedes=r[12] or "",
                    contradiction_score=float(r[13] or 0.0),
                    locked=bool(r[14] or False),
                )
                for r in rows
            ]
        finally:
            safe_close_db(conn)

    # ── Rebuild ────────────────────────────────────────────────────────

    def rebuild(self, scope: str = "active") -> str:
        """Rebuild the FTS5 index."""
        from mcp_surface.mcp_rebuild import memory_rebuild

        return str(memory_rebuild(scope=scope))

    # ── Quality ────────────────────────────────────────────────────────

    def quality_filter(self, query: str, limit: int = 50) -> builtins.list[dict[str, Any]]:
        """Search with quality gates (validation + deduplication)."""
        from mcp_surface.mcp_quality import memory_quality_filter

        raw = memory_quality_filter(query=query, limit=limit)
        if isinstance(raw, str):
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, list) else []
        if isinstance(raw, list):
            return raw
        return []

    def quality_stats(self) -> dict[str, Any]:
        """Return quality gate statistics."""
        from mcp_surface.mcp_quality import memory_quality_stats

        raw = memory_quality_stats()
        if isinstance(raw, str):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return parsed
                return {}
            except (json.JSONDecodeError, ValueError):
                return {"raw": raw}
        if isinstance(raw, dict):
            return raw
        return {}

    # ── Summarization ─────────────────────────────────────────────────

    def summarize(self, note_id: str) -> str:
        """Summarize a specific note using extractive TF-IDF.

        Generates a concise summary by extracting the most relevant
        sentences from the note's content.

        Args:
            note_id: The memory note ID to summarize.

        Returns:
            A summary string of the note's content.

        Raises:
            NotFoundError: If the note does not exist.

        Examples::

            summary = mc.summarize("notes/my-long-note")
            print(summary)
        """
        from mcp_surface.mcp_summarization import memory_summarize

        return str(memory_summarize(note_id=note_id))

    # ── Adaptive retention ────────────────────────────────────────────

    def adaptive_retention(self, dry_run: bool = False) -> str:
        """Compute adaptive half-lives and neural forget curve scores.

        Analyzes memory access patterns to compute personalized
        retention half-lives and Ebbinghaus-based forget curve
        scores for each memory.

        Args:
            dry_run: If True, preview scores without writing to DB
                (default False).

        Returns:
            A summary string with retention metrics.

        Examples::

            mc.adaptive_retention(dry_run=True)  # Preview only
            mc.adaptive_retention()  # Apply retention scores
        """
        from mcp_surface.mcp_retention import memory_adaptive_retention

        return str(memory_adaptive_retention(dry_run=dry_run))

    # ── Domain sub-clients (lazy) ─────────────────────────────────────

    @property
    def kg(self) -> object:
        """Access the Knowledge Graph API.

        Returns a lazily-instantiated :class:`~agentic_memory.kg.KnowledgeGraph`
        bound to the same database as this client.

        Usage::

            mc = MemoryClient()
            ents = mc.kg.search("python")
            facts = mc.kg.search_facts("database")
        """
        if self._kg is None:
            from agentic_memory.kg import KnowledgeGraph

            self._kg = KnowledgeGraph(db_path=self._db_path)
        return self._kg

    @property
    def temporal(self) -> object:
        """Access the Temporal KG API.

        Returns a lazily-instantiated :class:`~agentic_memory.temporal.TemporalKG`
        bound to the same database as this client.

        Usage::

            mc = MemoryClient()
            facts = mc.temporal.search("python")
            contradictions = mc.temporal.contradictions()
        """
        if self._temporal is None:
            from agentic_memory.temporal import TemporalKG

            self._temporal = TemporalKG(db_path=self._db_path)
        return self._temporal

    @property
    def admin(self) -> object:
        """Access the Admin (health, circuit breaker) API.

        Returns a lazily-instantiated :class:`~agentic_memory.admin.Admin`
        bound to the same database as this client.

        Usage::

            mc = MemoryClient()
            h = mc.admin.health()
            cb = mc.admin.circuit_breaker_status()
        """
        if self._admin is None:
            from agentic_memory.admin import Admin

            self._admin = Admin(db_path=self._db_path)
        return self._admin

    # ── Context manager ───────────────────────────────────────────────

    def __enter__(self) -> MemoryClient:
        return self

    def __exit__(self, *args: Any) -> None:
        pass


def _resolve_tenant() -> str:
    """Resolve tenant_id from agent context (never conflating agent_id with tenant_id)."""
    from infra.tenant_query import resolve_tenant_id

    return resolve_tenant_id(None, None)


def _auto_slug(content: str) -> str:
    """Generate a short slug from content for auto-naming."""
    raw = content.strip().split("\n")[0][:55]
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", raw.lower())[:55].strip("-")
    if not slug:
        slug = f"note-{time.strftime('%Y%m%d_%H%M%S')}"
    suffix = hash(content) & 0xFFFF
    return f"{slug}-{suffix:04x}"
