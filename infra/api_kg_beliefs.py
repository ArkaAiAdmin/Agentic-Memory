"""Belief lifecycle and read-only KG exploration route mixin.

Extracted from ``infra/api_server.py`` (SIMP-007). Contains zero raw
content-table SQL writes (the 19 operational KG mutation SQL statements stay
in ``infra/api_server.py`` to preserve Rule 1 AST ratchet locality).
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import TYPE_CHECKING, Any

from agentic_memory.client import MemoryClient

logger = logging.getLogger(__name__)


def _srv():
    from infra import api_server as _mod
    return _mod


class KGBeliefsMixin:
    """Belief conflict/pin/supersede/retract and read-only KG endpoints."""

    if TYPE_CHECKING:
        server: Any
        _authorize: Any
        _error: Any
        _read_json_body: Any
        _read_optional_json_body: Any
        _resolve_tenant_id: Any
        _write_json: Any

    def _handle_get_beliefs(self, query_params: dict) -> None:
        try:
            epoch = self.server.get_write_epoch()
            tenant_id = self._resolve_tenant_id()
            min_confidence_val = None
            if "min_confidence" in query_params:
                try:
                    val = float(query_params["min_confidence"][0])
                    if val > 0.0:
                        min_confidence_val = val
                except (ValueError, TypeError, IndexError):
                    min_confidence_val = None

            has_older_than = "older_than_days" in query_params
            older_than_days_val = None
            if has_older_than:
                try:
                    val = float(query_params["older_than_days"][0])
                    older_than_days_val = val if val > 0.0 else None
                except (ValueError, TypeError, IndexError):
                    older_than_days_val = None

            try:
                limit = int(query_params.get("limit", ["50"])[0])
                limit = max(1, min(limit, 500))
            except (ValueError, TypeError, IndexError):
                limit = 50

            try:
                offset = int(query_params.get("offset", ["0"])[0])
                if offset < 0 or offset > _srv()._MAX_CURSOR_OFFSET:
                    self._error("offset out of range", 400)
                    return
            except (ValueError, TypeError, IndexError):
                self._error("Invalid offset parameter", 400)
                return

            if "cursor" in query_params:
                try:
                    offset = _srv()._decode_cursor(query_params["cursor"][0])
                except ValueError as exc:
                    self._error(str(exc), 400)
                    return

            fields = _srv()._parse_fields_param(query_params.get("fields"))

            status_explicit = "belief_status" in query_params or "status" in query_params
            raw_status = (
                query_params.get("belief_status")
                or query_params.get("status")
                or ["active"]
            )[0]
            belief_status: str | None = raw_status
            if isinstance(raw_status, str) and raw_status.lower() in ("all", "*", "any"):
                belief_status = None

            raw_inc_sup = query_params.get("include_superseded", ["true"])[0]
            include_superseded = str(raw_inc_sup).strip().lower() not in ("false", "0", "no")

            if "due" in query_params and not has_older_than:
                older_than_days_val = 30.0

            from infra._lazy_imports import connection_pool, safe_close_db
            from belief.belief_lifecycle import list_beliefs_unified

            conn = connection_pool.get(str(self.server.db_path), timeout=5.0, tenant_id=tenant_id)
            try:
                fetch_limit = offset + limit + 1
                all_beliefs = list_beliefs_unified(
                    conn,
                    min_confidence=min_confidence_val,
                    staleness_days=older_than_days_val,
                    belief_status=belief_status,
                    status_explicit=status_explicit,
                    include_superseded=include_superseded,
                    limit=fetch_limit,
                    tenant_id=tenant_id,
                )
                page = all_beliefs[offset : offset + limit]
                has_more = len(all_beliefs) > offset + limit
                projected = _srv()._project_items(page, fields)
                payload: dict[str, Any] = {"beliefs": projected, "count": len(projected)}
                if has_more:
                    payload["next_cursor"] = _srv()._encode_cursor(offset + limit)
                self._write_json(payload, etag_epoch=epoch)
            finally:
                safe_close_db(conn)
        except Exception as e:
            logger.warning("_handle_get_beliefs: %s", e)
            self._error("Failed to get beliefs", 500)

    def _handle_belief_conflicts(self, query_params: dict) -> None:
        """GET /api/v1/beliefs/conflicts — contradiction detection over beliefs/memories."""
        try:
            epoch = self.server.get_write_epoch()
            tenant_id = self._resolve_tenant_id()
            raw_content = query_params.get("content", [""])[0]
            min_confidence = query_params.get("min_confidence", ["low"])[0] or "low"
            try:
                top_n = max(1, min(int(query_params.get("top_n", ["20"])[0]), 200))
            except (ValueError, TypeError, IndexError):
                top_n = 20

            from memory_contradiction_save import (
                _CONFIDENCE_RANK,
                _MAX_CONTENT_CHARS_FOR_DETECTOR,
                _import_detector_helpers,
                _make_snippet,
                _phrase_check_pair,
            )

            conf_float_map = {"high": 0.9, "medium": 0.7, "low": 0.4}
            conflicts: list[dict[str, Any]] = []

            if raw_content and raw_content.strip():
                note_id = query_params.get("note_id", ["preview"])[0] or "preview"
                helpers = _import_detector_helpers()
                if helpers is None:
                    self._write_json({"conflicts": [], "count": 0}, etag_epoch=epoch)
                    return
                min_rank = _CONFIDENCE_RANK.get(min_confidence, 0)
                raw_content_trunc = raw_content[:_MAX_CONTENT_CHARS_FOR_DETECTOR]
                from infra._lazy_imports import connection_pool, safe_close_db
                conn = connection_pool.get(str(self.server.db_path), timeout=5.0, tenant_id=tenant_id)
                try:
                    mem_rows = conn.execute(
                        "SELECT id, content FROM memories "
                        "WHERE deleted_at IS NULL AND (superseded_by IS NULL OR superseded_by = '') "
                        "AND tenant_id = ? AND id != ? ORDER BY created_at DESC LIMIT ?",
                        (tenant_id, note_id, max(20, top_n)),
                    ).fetchall()
                finally:
                    safe_close_db(conn)
                raw_content_findings: list[tuple[int, dict[str, Any]]] = []
                for mid, mcontent in mem_rows:
                    mid_s = str(mid or "")
                    mc_s = str(mcontent or "")
                    if not mid_s or not mc_s.strip():
                        continue
                    mc_trunc = mc_s[:_MAX_CONTENT_CHARS_FOR_DETECTOR]
                    try:
                        pair_findings = _phrase_check_pair(
                            note_id, raw_content_trunc, mid_s, mc_trunc, helpers,
                        )
                    except Exception:
                        continue
                    for f in pair_findings:
                        conf_label = str(f.get("confidence") or "low")
                        rank = _CONFIDENCE_RANK.get(conf_label, 0)
                        if rank < min_rank:
                            continue
                        snippet = _make_snippet(mc_trunc)
                        idx = len(raw_content_findings)
                        raw_content_findings.append((
                            -rank,
                            {
                                "id": f"conflict-{mid_s or idx}-{idx}",
                                "belief_id": mid_s or f"note-{idx}",
                                "belief_statement": snippet,
                                "conflicting_claim": raw_content[:240],
                                "evidence_snippet": snippet,
                                "contradiction_type": f'"{f["pos"]}" vs "{f["neg"]}"',
                                "confidence": conf_float_map.get(conf_label, 0.5),
                                "confidence_label": conf_label,
                                "status": "open",
                                "existing_note_id": mid_s,
                                "existing_content_snippet": snippet,
                                "pair": [note_id, mid_s],
                            },
                        ))
                raw_content_findings.sort(key=lambda item: item[0])
                conflicts = [item[1] for item in raw_content_findings[:top_n]]
                self._write_json({"conflicts": conflicts, "count": len(conflicts)}, etag_epoch=epoch)
                return

            helpers = _import_detector_helpers()
            if helpers is None:
                self._write_json({"conflicts": [], "count": 0}, etag_epoch=epoch)
                return

            min_rank = _CONFIDENCE_RANK.get(min_confidence, 0)
            from infra._lazy_imports import connection_pool, safe_close_db
            conn = connection_pool.get(str(self.server.db_path), timeout=5.0, tenant_id=tenant_id)
            try:
                candidates: list[tuple[str, str]] = []
                seen_ids: set[str] = set()
                try:
                    from belief.belief_lifecycle import list_beliefs_unified
                    beliefs = list_beliefs_unified(
                        conn,
                        include_superseded=False,
                        limit=100,
                        tenant_id=tenant_id,
                    )
                    for b in beliefs:
                        bid = str(b.get("id") or "")
                        bcontent = str(b.get("content") or "")
                        if bid and bcontent.strip() and bid not in seen_ids:
                            seen_ids.add(bid)
                            candidates.append((bid, bcontent))
                except Exception:
                    pass

                try:
                    mem_rows = conn.execute(
                        "SELECT id, content FROM memories "
                        "WHERE deleted_at IS NULL AND (superseded_by IS NULL OR superseded_by = '') "
                        "AND tenant_id = ? ORDER BY created_at DESC LIMIT ?",
                        (tenant_id, min(50, top_n * 2)),
                    ).fetchall()
                    for mid, mcontent in mem_rows:
                        mid_s = str(mid or "")
                        mc_s = str(mcontent or "")
                        if mid_s and mc_s.strip() and mid_s not in seen_ids:
                            seen_ids.add(mid_s)
                            candidates.append((mid_s, mc_s))
                except Exception:
                    pass

                seen_pairs: set[frozenset[str]] = set()
                raw_findings: list[tuple[int, dict[str, Any]]] = []
                for i in range(len(candidates)):
                    id_a, content_a_raw = candidates[i]
                    content_a = content_a_raw[:_MAX_CONTENT_CHARS_FOR_DETECTOR]
                    for j in range(i + 1, len(candidates)):
                        id_b, content_b_raw = candidates[j]
                        pair_key = frozenset((id_a, id_b))
                        if pair_key in seen_pairs:
                            continue
                        seen_pairs.add(pair_key)
                        content_b = content_b_raw[:_MAX_CONTENT_CHARS_FOR_DETECTOR]
                        try:
                            pair_findings = _phrase_check_pair(
                                id_a, content_a, id_b, content_b, helpers,
                            )
                        except Exception:
                            continue
                        for f in pair_findings:
                            conf_label = str(f.get("confidence") or "low")
                            rank = _CONFIDENCE_RANK.get(conf_label, 0)
                            if rank < min_rank:
                                continue
                            snippet_a = _make_snippet(content_a)
                            snippet_b = _make_snippet(content_b)
                            ev = f.get("evidence_a") or f.get("evidence_b") or snippet_a
                            raw_findings.append((
                                -rank,
                                {
                                    "id": f"conflict-{id_a}-{id_b}-{len(raw_findings)}",
                                    "belief_id": id_a,
                                    "belief_statement": snippet_a,
                                    "conflicting_claim": snippet_b,
                                    "evidence_snippet": str(ev),
                                    "contradiction_type": f'"{f["pos"]}" vs "{f["neg"]}"',
                                    "confidence": conf_float_map.get(conf_label, 0.5),
                                    "confidence_label": conf_label,
                                    "status": "open",
                                    "existing_note_id": id_b,
                                    "existing_content_snippet": snippet_b,
                                    "pair": [id_a, id_b],
                                },
                            ))
                raw_findings.sort(key=lambda item: item[0])
                conflicts = [item[1] for item in raw_findings[:top_n]]
                self._write_json({"conflicts": conflicts, "count": len(conflicts)}, etag_epoch=epoch)
            finally:
                safe_close_db(conn)
        except Exception as e:
            logger.warning("_handle_belief_conflicts: %s", e)
            self._error("Failed to check belief conflicts", 500)

    def _handle_confirm_belief(self, belief_id: str) -> None:
        principal_id = getattr(self, "_principal_id", None)
        tenant_id = self._resolve_tenant_id()
        if not self._authorize(principal_id, "write", "memory", str(self.server.db_path), tenant_id=tenant_id):
            self._error("Forbidden: missing authorization to confirm belief", 403)
            return
        try:
            self._read_optional_json_body()
        except ValueError as e:
            self._error(str(e), 400)
            return
        try:
            from infra._lazy_imports import connection_pool, safe_close_db
            from belief.belief_lifecycle import confirm_belief_record

            with getattr(self.server, "_db_lock", threading.Lock()):
                conn = connection_pool.get(str(self.server.db_path), timeout=5.0, tenant_id=tenant_id)
                try:
                    with conn:
                        updated = confirm_belief_record(conn, belief_id, tenant_id=tenant_id)
                finally:
                    safe_close_db(conn)
            if updated is None:
                self._error(f"Belief not found: {belief_id}", 404)
                return
            self.server.bump_write_epoch()
            self._write_json(updated)
        except Exception as e:
            logger.warning("_handle_confirm_belief: %s", e)
            self._error("Failed to confirm belief", 500)

    def _handle_pin_belief(self, belief_id: str) -> None:
        principal_id = getattr(self, "_principal_id", None)
        tenant_id = self._resolve_tenant_id()
        if not self._authorize(principal_id, "write", "memory", str(self.server.db_path), tenant_id=tenant_id):
            self._error("Forbidden: missing authorization to update belief pin state", 403)
            return
        try:
            req = self._read_optional_json_body()
        except ValueError as e:
            self._error(str(e), 400)
            return
        pinned_val = req.get("pinned", True)
        if not isinstance(pinned_val, bool):
            self._error("pinned must be a boolean", 400)
            return
        try:
            from infra._lazy_imports import connection_pool, safe_close_db
            from belief.belief_lifecycle import (
                _format_belief_assertion_record,
                _memory_row_to_belief_dict,
                _parse_json_dict,
                _resolve_belief_target,
                ensure_belief_lifecycle_columns,
                pin_belief_record,
            )

            if pinned_val:
                with getattr(self.server, "_db_lock", threading.Lock()):
                    conn = connection_pool.get(str(self.server.db_path), timeout=5.0, tenant_id=tenant_id)
                    try:
                        with conn:
                            updated = pin_belief_record(conn, belief_id, tenant_id=tenant_id)
                    finally:
                        safe_close_db(conn)
            else:
                updated = None
                ba_target: int | None = None
                mem_to_unpin: tuple[str, dict[str, Any]] | None = None
                with getattr(self.server, "_db_lock", threading.Lock()):
                    conn = connection_pool.get(str(self.server.db_path), timeout=5.0, tenant_id=tenant_id)
                    try:
                        ensure_belief_lifecycle_columns(conn)
                        kind, target = _resolve_belief_target(conn, belief_id, tenant_id)
                        if kind == "missing":
                            self._error(f"Belief not found: {belief_id}", 404)
                            return
                        now_ts = time.time()
                        if kind == "belief_assertion":
                            row = conn.execute(
                                "SELECT memory_id FROM belief_assertions WHERE id = ? AND tenant_id = ?",
                                (target, tenant_id),
                            ).fetchone()
                            if row is None:
                                self._error(f"Belief not found: {belief_id}", 404)
                                return
                            ba_target = int(target)
                            with conn:
                                conn.execute(
                                    "UPDATE belief_assertions SET pinned = 0, updated_at = ? "
                                    "WHERE id = ? AND tenant_id = ?",
                                    (now_ts, target, tenant_id),
                                )
                            if row[0]:
                                mrow = conn.execute(
                                    "SELECT metadata FROM memories WHERE id = ? AND tenant_id = ?",
                                    (row[0], tenant_id),
                                ).fetchone()
                                if mrow is not None:
                                    meta = _parse_json_dict(mrow[0])
                                    meta["pinned"] = False
                                    mem_to_unpin = (str(row[0]), meta)
                        else:
                            mrow = conn.execute(
                                "SELECT metadata FROM memories WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                                (target, tenant_id),
                            ).fetchone()
                            if mrow is None:
                                self._error(f"Belief not found: {belief_id}", 404)
                                return
                            meta = _parse_json_dict(mrow[0])
                            meta["pinned"] = False
                            mem_to_unpin = (str(target), meta)
                    finally:
                        safe_close_db(conn)
                    if mem_to_unpin is not None:
                        from agent_context import temporary_agent_context
                        mem_id, mem_meta = mem_to_unpin
                        caller_id = getattr(self, "_principal_id", None) or "ami"
                        with temporary_agent_context(caller_id, principal_id=getattr(self, "_principal_id", None), tenant_id=tenant_id):
                            MemoryClient(db_path=self.server.db_path).update(
                                mem_id,
                                pinned=False,
                                metadata=mem_meta,
                                tenant_id=tenant_id,
                            )
                    conn2 = connection_pool.get(str(self.server.db_path), timeout=5.0, tenant_id=tenant_id)
                    try:
                        if ba_target is not None:
                            updated = _format_belief_assertion_record(conn2, ba_target, tenant_id)
                        elif mem_to_unpin is not None:
                            mem_id = mem_to_unpin[0]
                            refreshed = conn2.execute(
                                "SELECT id, content, pinned, score, superseded_by, created_at, updated_at, "
                                "source_file, access_count, metadata FROM memories "
                                "WHERE id = ? AND tenant_id = ?",
                                (mem_id, tenant_id),
                            ).fetchone()
                            if refreshed is not None:
                                updated = _memory_row_to_belief_dict(refreshed)
                    finally:
                        safe_close_db(conn2)
            if updated is None:
                self._error(f"Belief not found: {belief_id}", 404)
                return
            self.server.bump_write_epoch()
            self._write_json(updated)
        except Exception as e:
            logger.warning("_handle_pin_belief: %s", e)
            self._error("Failed to update belief pin state", 500)

    def _handle_supersede_belief(self, belief_id: str) -> None:
        principal_id = getattr(self, "_principal_id", None)
        tenant_id = self._resolve_tenant_id()
        if not self._authorize(principal_id, "write", "memory", str(self.server.db_path), tenant_id=tenant_id):
            self._error("Forbidden: missing authorization to supersede belief", 403)
            return
        try:
            req = self._read_json_body()
        except ValueError as e:
            self._error(str(e), 400)
            return
        if not isinstance(req, dict):
            self._error("request body must be a JSON object", 400)
            return
        content = req.get("content")
        if not isinstance(content, str) or not content.strip():
            self._error("content is required for supersede", 400)
            return
        reason = req.get("reason")
        if reason is None:
            reason = req.get("rationale")
        if reason is not None and not isinstance(reason, str):
            self._error("reason must be a string", 400)
            return
        try:
            tenant_id = self._resolve_tenant_id()
            from infra._lazy_imports import connection_pool, safe_close_db
            from belief.belief_lifecycle import supersede_belief_record

            with getattr(self.server, "_db_lock", threading.Lock()):
                conn = connection_pool.get(str(self.server.db_path), timeout=5.0, tenant_id=tenant_id)
                try:
                    with conn:
                        result = supersede_belief_record(
                            conn,
                            belief_id,
                            replacement_content=content.strip(),
                            reason=reason,
                            tenant_id=tenant_id,
                        )
                finally:
                    safe_close_db(conn)
            if result is None:
                self._error(f"Belief not found: {belief_id}", 404)
                return
            self.server.bump_write_epoch()
            self._write_json(result)
        except ValueError as e:
            self._error(str(e), 400)
        except Exception as e:
            logger.warning("_handle_supersede_belief: %s", e)
            self._error("Failed to supersede belief", 500)

    def _handle_retract_belief(self, belief_id: str) -> None:
        principal_id = getattr(self, "_principal_id", None)
        tenant_id = self._resolve_tenant_id()
        if not self._authorize(principal_id, "write", "memory", str(self.server.db_path), tenant_id=tenant_id):
            self._error("Forbidden: missing authorization to retract belief", 403)
            return
        try:
            req = self._read_optional_json_body()
        except ValueError as e:
            self._error(str(e), 400)
            return
        reason = req.get("reason")
        if reason is None:
            reason = req.get("rationale")
        if reason is not None and not isinstance(reason, str):
            self._error("reason must be a string", 400)
            return
        try:
            tenant_id = self._resolve_tenant_id()
            from infra._lazy_imports import connection_pool, safe_close_db
            from belief.belief_lifecycle import retract_belief_record

            with getattr(self.server, "_db_lock", threading.Lock()):
                conn = connection_pool.get(str(self.server.db_path), timeout=5.0, tenant_id=tenant_id)
                try:
                    with conn:
                        updated = retract_belief_record(
                            conn,
                            belief_id,
                            reason=reason,
                            tenant_id=tenant_id,
                        )
                finally:
                    safe_close_db(conn)
            if updated is None:
                self._error(f"Belief not found: {belief_id}", 404)
                return
            self.server.bump_write_epoch()
            self._write_json(updated)
        except Exception as e:
            logger.warning("_handle_retract_belief: %s", e)
            self._error("Failed to retract belief", 500)

    def _handle_kg_nodes(self, query_params: dict) -> None:
        try:
            epoch = self.server.get_write_epoch()
            try:
                raw_limit = int(query_params.get("limit", ["100"])[0])
                limit = max(1, min(raw_limit, 500))
            except (ValueError, TypeError, IndexError):
                limit = 100
            q = query_params.get("query", [""])[0].strip()
            if not q:
                q = query_params.get("q", [""])[0].strip()
            fields = _srv()._parse_fields_param(query_params.get("fields"))

            tenant_id = self._resolve_tenant_id()
            from infra._lazy_imports import connection_pool, safe_close_db
            conn = connection_pool.get(str(self.server.db_path), timeout=5.0, tenant_id=tenant_id)
            try:
                params: tuple[Any, ...]
                if q:
                    escaped_q = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                    sql = (
                        "SELECT id, name, entity_type FROM kg_entities "
                        "WHERE name LIKE ? ESCAPE '\\' COLLATE NOCASE AND tenant_id = ? "
                        "LIMIT ?"
                    )
                    params = (f"%{escaped_q}%", tenant_id, limit)
                else:
                    sql = "SELECT id, name, entity_type FROM kg_entities WHERE tenant_id = ? LIMIT ?"
                    params = (tenant_id, limit)
                rows = conn.execute(sql, params).fetchall()
                nodes = _srv()._project_items(
                    [
                        {
                            "id": str(r[0]),
                            "name": r[1],
                            "type": r[2] or "entity",
                            "facts": [],
                            "properties": {},
                        }
                        for r in rows
                    ],
                    fields,
                )
                self._write_json({"nodes": nodes}, etag_epoch=epoch)
            finally:
                safe_close_db(conn)
        except Exception as e:
            logger.warning("_handle_kg_nodes: %s", e)
            self._error("Failed to list KG nodes", 500)

    def _handle_kg_edges(self, query_params: dict) -> None:
        try:
            try:
                raw_limit = int(query_params.get("limit", ["100"])[0])
                limit = max(1, min(raw_limit, 500))
            except (ValueError, TypeError):
                limit = 100
            tenant_id = self._resolve_tenant_id()
            from infra._lazy_imports import connection_pool, safe_close_db
            conn = connection_pool.get(str(self.server.db_path), timeout=5.0, tenant_id=tenant_id)
            try:
                rows = conn.execute(
                    "SELECT source_id, target_id, relation, weight FROM kg_edges WHERE tenant_id = ? LIMIT ?",
                    (tenant_id, limit),
                ).fetchall()
                edges = [
                    {
                        "source": r[0],
                        "target": r[1],
                        "relation": r[2],
                        "weight": r[3],
                    }
                    for r in rows
                ]
                self._write_json({"edges": edges})
            finally:
                safe_close_db(conn)
        except Exception as e:
            logger.warning("_handle_kg_edges: %s", e)
            self._error("Failed to list KG edges", 500)

    def _handle_kg_explore(self, query_params: dict) -> None:
        """GET /api/v1/kg/explore — explore the knowledge graph."""
        try:
            query = query_params.get("query", [""])[0]
            action = query_params.get("action", ["explore"])[0]
            start = query_params.get("start", [""])[0]
            edge_patterns = query_params.get("edge_patterns", [""])[0]
            try:
                raw_depth = int(query_params.get("max_depth", ["2"])[0])
                max_depth = max(1, min(raw_depth, 10))
            except (ValueError, TypeError):
                max_depth = 2

            tenant_id = self._resolve_tenant_id()
            from agent_context import temporary_agent_context
            effective_agent_id = getattr(self, "_principal_id", None) or os.environ.get("MEMORY_AGENT_ID") or "ami"

            from mcp_surface.mcp_kg import memory_facts_list, memory_graph_stats
            from mcp_surface.mcp_kg_traversal import memory_graph_traverse
            from mcp_surface.mcp_kg import memory_graph_search

            with temporary_agent_context(effective_agent_id, principal_id=getattr(self, "_principal_id", None), tenant_id=tenant_id):
                if action == "explore":
                    facts = memory_facts_list(limit=20, tenant_id=tenant_id)
                    stats = memory_graph_stats(tenant_id=tenant_id)
                    result_text = f"## KG Facts\n{facts}\n\n## Stats\n{stats}"
                elif action == "search" and query:
                    result_text = memory_graph_search(query=query, limit=10, max_hops=max_depth, tenant_id=tenant_id)
                elif action == "traverse" and start:
                    result_text = memory_graph_traverse(start=start, edge_patterns=edge_patterns, tenant_id=tenant_id)
                elif action == "stats":
                    result_text = memory_graph_stats(tenant_id=tenant_id)
                else:
                    self._error("Invalid KG explore parameters", 400)
                    return

            from infra._lazy_imports import connection_pool, safe_close_db
            conn = connection_pool.get(str(self.server.db_path), timeout=5.0, tenant_id=tenant_id)
            try:
                entity_rows = conn.execute("SELECT id, name, entity_type FROM kg_entities WHERE tenant_id = ? LIMIT 100", (tenant_id,)).fetchall()
                nodes = [{"id": str(r[0]), "name": r[1], "type": r[2] or "entity", "facts": []} for r in entity_rows]
                edge_rows = conn.execute("SELECT source_id, target_id, relation, weight FROM kg_edges WHERE tenant_id = ? LIMIT 100", (tenant_id,)).fetchall()
                edges = [{"source": str(r[0]), "target": str(r[1]), "predicate": r[2], "confidence": r[3]} for r in edge_rows]
                entity_count = conn.execute("SELECT COUNT(*) FROM kg_entities WHERE tenant_id = ?", (tenant_id,)).fetchone()[0]
                edge_count = conn.execute("SELECT COUNT(*) FROM kg_edges WHERE tenant_id = ?", (tenant_id,)).fetchone()[0]
                stats_dict = {"node_count": entity_count, "edge_count": edge_count}
            finally:
                safe_close_db(conn)

            self._write_json({
                "result": result_text,
                "nodes": nodes,
                "edges": edges,
                "stats": stats_dict,
            })
        except Exception as e:
            logger.warning("_handle_kg_explore: %s", e)
            self._error("KG explore failed", 500)
