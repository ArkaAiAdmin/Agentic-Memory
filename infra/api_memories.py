"""Memory CRUD, search, query, session, audit, and coordination route mixin.

Extracted from ``infra/api_server.py`` (SIMP-007). Contains zero raw
content-table SQL writes.
"""

from __future__ import annotations

import base64
from collections import OrderedDict
import gzip
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
import zlib
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional
from urllib.parse import parse_qs, unquote, urlparse

from agentic_memory.exceptions import ValidationError

logger = logging.getLogger(__name__)


def _srv():
    from infra import api_server as _mod
    return _mod


_TENANT_TABLES: frozenset[str] = frozenset({
    "memories", "memory_chunks", "memory_embeddings", "chunks",
    "kg_entities", "kg_edges", "kg_facts", "facts",
    "sessions", "decision_threads", "thread_events",
    "belief_assertions", "entailment_chains", "memory_skills",
    "shared_memories", "agent_messages",
})
_QUERY_MAX_ROWS = 1000
_QUERY_TIMEOUT_S = 2.0
_FTS_SHADOW_SUFFIXES = (
    "_content", "_data", "_idx", "_docsize", "_config", "_stat", "_segments", "_segdir",
)


def _is_blocked_query_table(table_name: str, blocked_tables: frozenset[str]) -> bool:
    """Return True if *table_name* is a system, sensitive, or FTS shadow table."""
    tbl = (table_name or "").lower()
    if not tbl:
        return False
    if tbl in blocked_tables or tbl.startswith("sqlite_"):
        return True
    if "_fts" in tbl:
        return True
    return any(tbl.endswith(suf) for suf in _FTS_SHADOW_SUFFIXES)
_TENANT_SCHEMA_CACHE_MAXSIZE = 128
_TENANT_SCHEMA_CACHE_LOCK = threading.Lock()
_TENANT_SCHEMA_CACHE: OrderedDict[tuple[int, int, str, int], frozenset[str]] = OrderedDict()


def _probe_tenant_scoped_tables(conn: Any) -> frozenset[str]:
    """Return the subset of ``_TENANT_TABLES`` present in ``main`` with a ``tenant_id`` column."""
    existing_tables = {
        r[0].lower()
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    found: set[str] = set()
    for tbl in _TENANT_TABLES:
        if tbl in existing_tables:
            cols = {
                r[1].lower()
                for r in conn.execute(f"PRAGMA main.table_info({tbl})").fetchall()
            }
            if "tenant_id" in cols:
                found.add(tbl)
    return frozenset(found)


def _is_memory_db_hint(db_path: str | None) -> bool:
    """Return True when *db_path* is empty or refers to an in-memory SQLite DB."""
    if not db_path:
        return True
    raw = str(db_path).strip()
    if not raw:
        return True
    low = raw.lower()
    if low == ":memory:" or low.startswith("file::memory:") or "mode=memory" in low:
        return True
    return False


def _get_tenant_scoped_tables(conn: Any, db_path: str | None) -> frozenset[str]:
    """Return tenant-scoped tables using a bounded cache invalidated by file identity and schema version.

    Bypasses the cache (probes fresh, never populates) when ``db_path`` is empty,
    in-memory, un-stat-able, or when ``conn.in_transaction`` is True (preventing
    rolled-back DDL from poisoning the cache).
    """
    if bool(getattr(conn, "in_transaction", False)) or _is_memory_db_hint(db_path):
        return _probe_tenant_scoped_tables(conn)

    main_file = ""
    try:
        for _seq, db_name, db_file in conn.execute("PRAGMA database_list").fetchall():
            if db_name == "main":
                main_file = db_file or ""
                break
    except Exception:
        return _probe_tenant_scoped_tables(conn)

    if _is_memory_db_hint(main_file):
        return _probe_tenant_scoped_tables(conn)

    try:
        st = os.stat(main_file)
    except OSError:
        return _probe_tenant_scoped_tables(conn)

    sv_row = conn.execute("PRAGMA main.schema_version").fetchone()
    if not sv_row or sv_row[0] is None:
        return _probe_tenant_scoped_tables(conn)
    schema_version = int(sv_row[0])
    cache_key = (int(st.st_dev), int(st.st_ino), main_file, schema_version)

    with _TENANT_SCHEMA_CACHE_LOCK:
        cached = _TENANT_SCHEMA_CACHE.get(cache_key)
        if cached is not None:
            _TENANT_SCHEMA_CACHE.move_to_end(cache_key)
            return cached

    result = _probe_tenant_scoped_tables(conn)

    if not bool(getattr(conn, "in_transaction", False)):
        try:
            sv_after = conn.execute("PRAGMA main.schema_version").fetchone()
            st_after = os.stat(main_file)
            if (
                sv_after
                and sv_after[0] is not None
                and int(sv_after[0]) == schema_version
                and int(st_after.st_dev) == cache_key[0]
                and int(st_after.st_ino) == cache_key[1]
            ):
                with _TENANT_SCHEMA_CACHE_LOCK:
                    _TENANT_SCHEMA_CACHE[cache_key] = result
                    _TENANT_SCHEMA_CACHE.move_to_end(cache_key)
                    while len(_TENANT_SCHEMA_CACHE) > _TENANT_SCHEMA_CACHE_MAXSIZE:
                        _TENANT_SCHEMA_CACHE.popitem(last=False)
        except (OSError, sqlite3.Error):
            pass

    return result




# ── Pure HTTP, projection, cursor, and discovery helpers ──────────────────

def _decode_and_validate_note_id(raw_id: str) -> str | None:
    """Decode percent-encoded note IDs and reject path traversal or null bytes."""
    decoded = unquote(raw_id)
    if not decoded or "\x00" in decoded or "\\" in decoded or decoded.startswith("/"):
        return None
    segments = decoded.split("/")
    if any(seg in ("", ".", "..") for seg in segments):
        return None
    return decoded


def _atomic_write_private(path: Path, text: str) -> None:
    """Write a sensitive file atomically with strict 0o600 permissions (no TOCTOU)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp"
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)
    os.replace(tmp_path, path)

def _mask_secret_patterns(msg: str) -> str:
    """Strip token-like secrets from client-facing error strings."""
    return re.sub(r"(?:sk-[A-Za-z0-9_\-]{8,}|Bearer\s+[A-Za-z0-9._\-]+)", "[REDACTED]", msg)

def _accepts_gzip(header_val: str) -> bool:
    """Parse Accept-Encoding header per RFC 9110, respecting q-values."""
    if not header_val:
        return False
    gzip_q: float | None = None
    wildcard_q: float | None = None
    for part in header_val.split(","):
        item = part.strip()
        if not item:
            continue
        segs = [s.strip() for s in item.split(";")]
        coding = segs[0].lower()
        q = 1.0
        for param in segs[1:]:
            if param.lower().startswith("q="):
                try:
                    q = float(param[2:].strip())
                except ValueError:
                    q = 0.0
                break
        if coding in ("gzip", "x-gzip"):
            gzip_q = q if gzip_q is None else max(gzip_q, q)
        elif coding == "*":
            wildcard_q = q if wildcard_q is None else max(wildcard_q, q)
    if gzip_q is not None:
        return gzip_q > 0.0
    if wildcard_q is not None:
        return wildcard_q > 0.0
    return False


def _if_none_match_matches(header_val: str, current_etag: str) -> bool:
    """Check If-None-Match header (comma-separated ETags, optional W/, or '*')."""
    if not header_val:
        return False
    # Split respecting quoted ETags (none of our ETags contain commas, but split safely).
    for raw_tag in header_val.split(","):
        tag = raw_tag.strip()
        if not tag:
            continue
        if tag == "*":
            return True
        if tag.startswith(("W/", "w/")):
            tag = tag[2:].strip()
        if tag == current_etag:
            return True
    return False


def _parse_fields_param(raw: Any) -> list[str] | None:
    """Parse optional sparse ?fields=a,b,c or JSON array into a list of keys."""
    if raw is None:
        return None
    if isinstance(raw, (list, tuple)):
        if len(raw) == 1 and isinstance(raw[0], str) and "," in raw[0]:
            items = [f.strip() for f in raw[0].split(",") if f.strip()]
        else:
            items = []
            for entry in raw:
                if isinstance(entry, str):
                    for part in entry.split(","):
                        p = part.strip()
                        if p:
                            items.append(p)
        return items or None
    if isinstance(raw, str):
        items = [f.strip() for f in raw.split(",") if f.strip()]
        return items or None
    return None


def _project_items(items: list[dict[str, Any]], fields: list[str] | None) -> list[dict[str, Any]]:
    """Filter each dict in items to only requested keys, ignoring unknown keys."""
    if not fields:
        return items
    return [{k: item[k] for k in fields if k in item} for item in items]


def _encode_cursor(offset: int) -> str:
    """Encode a pagination offset into an opaque URL-safe cursor string."""
    raw = json.dumps({"v": 1, "o": max(0, int(offset))}, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


_MAX_CURSOR_OFFSET = 1_000_000


def _decode_cursor(cursor: str) -> int:
    """Decode an opaque cursor string into a non-negative integer offset."""
    if cursor == "" or cursor == "0":
        return 0
    try:
        padded = cursor + "=" * ((4 - len(cursor) % 4) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        if not isinstance(payload, dict) or payload.get("v") != 1:
            raise ValueError("unsupported cursor version")
        raw_o = payload["o"]
        if isinstance(raw_o, bool) or not isinstance(raw_o, int):
            raise ValueError("cursor offset must be an integer")
        if raw_o < 0 or raw_o > _MAX_CURSOR_OFFSET:
            raise ValueError("cursor offset out of range")
        return raw_o
    except Exception as exc:
        raise ValueError(f"Invalid cursor parameter: {exc}") from exc

def _write_kernel_discovery(port: int, token: str, pid: int) -> Optional[Path]:
    try:
        from infra.memory_config import get_memory_home
        home = get_memory_home()
        runtime_dir = home / "runtime"
        runtime_dir.mkdir(parents=True, exist_ok=True)
        discovery_file = runtime_dir / "kernel.json"

        payload = {
            "port": port,
            "token": token,
            "pid": pid,
            "package_version": _srv().PACKAGE_VERSION,
            "schema_version": _srv().SCHEMA_VERSION,
            "started_at": int(time.time()),
        }

        _atomic_write_private(discovery_file, json.dumps(payload, indent=2))
        return discovery_file
    except Exception as e:
        logger.warning("Failed to write kernel discovery file: %s", e)
        return None


def _remove_kernel_discovery(pid: Optional[int] = None) -> None:
    try:
        from infra.memory_config import get_memory_home
        home = get_memory_home()
        discovery_file = home / "runtime" / "kernel.json"
        if discovery_file.exists():
            if pid is not None:
                try:
                    data = json.loads(discovery_file.read_text(encoding="utf-8"))
                    if data.get("pid") != pid:
                        return
                except Exception:
                    pass
            discovery_file.unlink(missing_ok=True)
    except Exception:
        pass


class MemoriesMixin:
    """Memory CRUD, search, health, GDPR, query, audit, and session handlers."""

    if TYPE_CHECKING:
        server: Any
        headers: Any
        path: str
        rfile: Any
        wfile: Any
        _authorize: Any
        _finalize_connection_policy: Any
        _is_global_rbac_admin: Any
        _resolve_tenant_id: Any
        _pending_cookies: list[str]
        end_headers: Any
        send_header: Any
        send_response: Any

    def _handle_health(self) -> None:
        epoch = self.server.get_write_epoch()
        note_count = 0
        skill_count = 0
        belief_count = 0
        db_ok = True
        err_msg = None
        db_path_str = Path(self.server.db_path).name
        journal_pending = 0
        dead_letter = 0
        try:
            client = _srv().MemoryClient(db_path=self.server.db_path)
            note_count = client.stats(tenant_id="default").memories
        except Exception as _wp_exc:
            logger.warning("_handle_health probe failed: %s", _wp_exc)
            db_ok = False
            err_msg = "Database health probe failed"

        if db_ok:
            try:
                from infra._lazy_imports import connection_pool, safe_close_db
                # Unauthenticated /health must never trust client-supplied X-Tenant-ID.
                tenant_id = "default"
                conn = connection_pool.get(str(self.server.db_path), timeout=2.0, tenant_id=tenant_id)
                try:
                    try:
                        s_row = conn.execute(
                            "SELECT COUNT(*) FROM memory_skills "
                            "WHERE fitness_score >= 0.2 OR fitness_score IS NULL"
                        ).fetchone()
                        if s_row:
                            skill_count = int(s_row[0] or 0)
                    except Exception:
                        skill_count = 0

                    ba_count = 0
                    mem_count = 0
                    try:
                        db_key_str = str(self.server.db_path)
                        try:
                            db_ino = os.stat(db_key_str).st_ino
                        except OSError:
                            db_ino = 0
                        cache_key = (db_key_str, db_ino)
                        schema_cache = getattr(self.server, "_ba_schema_cache", None)
                        if not isinstance(schema_cache, dict):
                            schema_cache = {}
                            self.server._ba_schema_cache = schema_cache
                        if cache_key in schema_cache:
                            has_ba, has_ba_superseded = schema_cache[cache_key]
                        else:
                            ba_cols = {
                                str(r[1])
                                for r in conn.execute("PRAGMA table_info(belief_assertions)").fetchall()
                            }
                            has_ba = bool(ba_cols)
                            has_ba_superseded = "superseded_by" in ba_cols
                            schema_cache[cache_key] = (has_ba, has_ba_superseded)
                        if has_ba:
                            ba_sup_cond = "AND ba.superseded_by IS NULL " if has_ba_superseded else ""
                            r1 = conn.execute(
                                "SELECT COUNT(*) FROM belief_assertions ba "
                                "LEFT JOIN kg_facts kf ON kf.id = ba.fact_id AND kf.tenant_id = ba.tenant_id "
                                f"WHERE ba.tenant_id = ? AND ba.belief_status = 'active' "
                                f"{ba_sup_cond}AND kf.superseded_by IS NULL",
                                (tenant_id,),
                            ).fetchone()
                            if r1:
                                ba_count = int(r1[0] or 0)
                    except Exception:
                        ba_count = 0
                    try:
                        r2 = conn.execute(
                            "SELECT COUNT(*) FROM memories m "
                            "WHERE m.category = 'belief' AND m.deleted_at IS NULL "
                            "AND (m.superseded_by IS NULL OR m.superseded_by = '') "
                            "AND m.tenant_id = ? "
                            "AND NOT EXISTS ("
                            "SELECT 1 FROM belief_assertions ba "
                            "WHERE ba.memory_id = m.id AND ba.tenant_id = m.tenant_id)",
                            (tenant_id,),
                        ).fetchone()
                        if r2:
                            mem_count = int(r2[0] or 0)
                    except Exception:
                        mem_count = 0
                    belief_count = ba_count + mem_count
                finally:
                    safe_close_db(conn)
            except Exception as _cnt_exc:
                logger.debug("_handle_health count probe skipped: %s", _cnt_exc)

        # Inspect write_journal in journal.db if present (routed through connection_pool)
        try:
            journal_db = Path(self.server.db_path).parent / "journal.db"
            if journal_db.exists():
                from infra._lazy_imports import connection_pool, safe_close_db
                jconn = connection_pool.get(str(journal_db), timeout=1.0)
                try:
                    p_row = jconn.execute("SELECT count(*) FROM write_journal WHERE status = 'pending'").fetchone()
                    if p_row:
                        journal_pending = p_row[0]
                    f_row = jconn.execute("SELECT count(*) FROM write_journal WHERE status = 'failed'").fetchone()
                    if f_row:
                        dead_letter = f_row[0]
                finally:
                    safe_close_db(jconn)
        except Exception as _j_exc:
            logger.debug("_handle_health journal inspect skipped: %s", _j_exc)

        if not db_ok:
            self._write_json({
                "status": "unhealthy",
                "package_version": _srv().PACKAGE_VERSION,
                "schema_version": _srv().SCHEMA_VERSION,
                "db_ok": False,
                "db_path": db_path_str,
                "journal_pending": journal_pending,
                "dead_letter": dead_letter,
                "skill_count": 0,
                "belief_count": 0,
                "error": err_msg,
            }, 503)
            return

        status = "degraded" if dead_letter > 0 else "healthy"
        self._write_json(
            {
                "status": status,
                "package_version": _srv().PACKAGE_VERSION,
                "schema_version": _srv().SCHEMA_VERSION,
                "db_ok": True,
                "db_path": db_path_str,
                "journal_pending": journal_pending,
                "dead_letter": dead_letter,
                "note_count": note_count,
                "skill_count": skill_count,
                "belief_count": belief_count,
            },
            etag_epoch=epoch,
        )

    def _handle_list_memories(self, query_params: dict) -> None:
        try:
            epoch = self.server.get_write_epoch()
            raw_limit = query_params.get("limit", ["50"])[0]
            raw_offset = query_params.get("offset", ["0"])[0]
            for raw_num, fname in ((raw_limit, "limit"), (raw_offset, "offset")):
                if isinstance(raw_num, bool):
                    self._cp_error("INVALID_PARAMS", f"{fname} must be an integer, not boolean", 400, field=fname)
                    return
                if isinstance(raw_num, str) and (
                    any(ch in raw_num for ch in ("\x00", "\r", "\n"))
                    or raw_num.strip().lower() in ("true", "false")
                ):
                    self._cp_error("INVALID_PARAMS", f"Invalid {fname} parameter", 400, field=fname)
                    return
            try:
                limit = int(raw_limit)
                offset = int(raw_offset)
            except (ValueError, TypeError, IndexError):
                self._cp_error("INVALID_PARAMS", "Invalid limit or offset parameter", 400)
                return
            if limit < 1 or limit > 250:
                if limit > 250:
                    self._cp_error("INVALID_PARAMS", "limit must be between 1 and 250", 400, field="limit")
                    return
                self._cp_error("INVALID_PARAMS", "limit must be >= 1", 400, field="limit")
                return
            if offset < 0 or offset > _MAX_CURSOR_OFFSET:
                self._cp_error("INVALID_PARAMS", "offset out of range", 400, field="offset")
                return

            has_cursor = "cursor" in query_params
            if has_cursor:
                try:
                    raw_cur = query_params["cursor"][0]
                    if any(ch in str(raw_cur) for ch in ("\x00", "\r", "\n")):
                        raise ValueError("control chars")
                    offset = _decode_cursor(raw_cur)
                except ValueError as exc:
                    self._cp_error("INVALID_CURSOR", str(exc), 400, field="cursor")
                    return

            allowed_mem_sort = {
                "id": "id",
                "created_at": "created_at",
                "updated_at": "updated_at",
                "importance": "importance",
                "category": "category",
                "pinned": "pinned",
            }
            sort_res = self._cp_parse_sort(query_params, allowed_mem_sort, default_sort=[("created_at", "desc")])
            if sort_res is None:
                return
            sql_order, sort_list = sort_res

            fmt = self._cp_parse_format(query_params)
            if fmt is None:
                return

            fields = _parse_fields_param(query_params.get("fields"))
            category = query_params.get("category", [""])[0] or ""
            project = query_params.get("project", [""])[0] or ""
            q_filter = query_params.get("q", [""])[0] or ""
            tier_filter = query_params.get("tier", [""])[0] or ""
            for fname, val in (("category", category), ("project", project), ("q", q_filter), ("tier", tier_filter)):
                if val and any(ch in val for ch in ("\x00", "\r", "\n")):
                    self._cp_error("INVALID_PARAMS", f"{fname} contains disallowed control characters", 400, field=fname)
                    return
            if tier_filter and tier_filter.strip().lower() not in ("hot", "warm", "cold", "archive"):
                self._cp_error("INVALID_PARAMS", "Unknown tier filter", 400, field="tier")
                return

            auth_tenant = self._resolve_tenant_id()
            principal_id = getattr(self, "_principal_id", None)
            from infra._lazy_imports import connection_pool, safe_close_db
            conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
            try:
                tenant_id = self._cp_tenant_check(
                    query_params.get("tenant_id", [None])[0],
                    auth_tenant,
                    conn,
                    principal_id or "",
                )
                if tenant_id is None:
                    return
                mem_cols = self._cp_table_columns(conn, "memories")
                where = ["tenant_id = ?", "deleted_at IS NULL"]
                params: list[Any] = [tenant_id]
                if category:
                    where.append("category = ?")
                    params.append(category)
                if q_filter:
                    pat = f"%{self._cp_escape_like(q_filter)}%"
                    where.append("(content LIKE ? ESCAPE '\\' OR id LIKE ? ESCAPE '\\' OR tags LIKE ? ESCAPE '\\')")
                    params.extend([pat, pat, pat])
                if tier_filter and "tier" in mem_cols:
                    where.append("tier = ?")
                    params.append(tier_filter.strip().lower())
                if project:
                    where.append("json_extract(metadata, '$.project') = ?")
                    params.append(project)
                where_sql = " AND ".join(where)
                total = int(conn.execute(f"SELECT COUNT(*) FROM memories WHERE {where_sql}", params).fetchone()[0] or 0)
                if fmt == "csv" and total > 50_000:
                    self._cp_error("EXPORT_LIMIT_EXCEEDED", "CSV export exceeds max 50000 rows", 400)
                    return
                fl, fo = (total, 0) if fmt == "csv" else (limit, offset)
                tier_expr = "tier" if "tier" in mem_cols else "'warm'"
                cat_expr = "category" if "category" in mem_cols else "''"
                cur = conn.execute(
                    f"SELECT id, content, tags, {cat_expr}, created_at, pinned, importance, metadata, {tier_expr} "
                    f"FROM memories WHERE {where_sql} ORDER BY {sql_order} LIMIT ? OFFSET ?",
                    (*params, fl, fo),
                )
                if fmt == "csv":
                    csv_fields = fields or ["id", "category", "tier", "importance", "pinned", "created_at", "content"]
                    def _map_mem_row(r: Any) -> dict[str, Any]:
                        mid, content, tags_raw, cat, created_at, pinned, importance, meta_raw, tier_val = r
                        meta_dict: dict[str, Any] = {}
                        if meta_raw:
                            try:
                                pm = json.loads(meta_raw) if isinstance(meta_raw, str) else meta_raw
                                if isinstance(pm, dict):
                                    meta_dict = pm
                            except (ValueError, TypeError):
                                meta_dict = {}
                        rec: dict[str, Any] = {
                            "id": mid, "note_id": mid, "content": content, "tags": tags_raw,
                            "category": cat, "tier": tier_val, "created_at": created_at,
                            "pinned": bool(pinned), "importance": importance, "metadata": meta_dict,
                        }
                        if "project" in meta_dict:
                            rec["project"] = meta_dict["project"]
                        return rec
                    self._cp_stream_csv_cursor(cur, csv_fields, "memories.csv", row_mapper=_map_mem_row)
                    return
                rows = cur.fetchall()
            finally:
                safe_close_db(conn)

            memories_list: list[dict[str, Any]] = []
            for r in rows:
                mid, content, tags_raw, cat, created_at, pinned, importance, meta_raw, tier_val = r
                try:
                    tags_val = json.loads(tags_raw) if isinstance(tags_raw, str) else list(tags_raw or [])
                except (ValueError, TypeError):
                    tags_val = []
                meta_dict: dict[str, Any] = {}
                if meta_raw:
                    try:
                        pm = json.loads(meta_raw) if isinstance(meta_raw, str) else meta_raw
                        if isinstance(pm, dict):
                            meta_dict = pm
                    except (ValueError, TypeError):
                        meta_dict = {}
                item: dict[str, Any] = {
                    "id": mid,
                    "note_id": mid,
                    "content": content,
                    "tags": tags_val,
                    "category": cat,
                    "tier": tier_val,
                    "created_at": created_at,
                    "pinned": bool(pinned),
                    "importance": importance,
                    "metadata": meta_dict,
                }
                if "project" in meta_dict:
                    item["project"] = meta_dict["project"]
                memories_list.append(item)
            memories_list = _project_items(memories_list, fields)
            next_cursor = _encode_cursor(offset + limit) if (offset + len(memories_list)) < total else None
            payload: dict[str, Any] = {
                "memories": memories_list,
                "items": memories_list,
                "total": total,
                "limit": limit,
                "offset": offset,
                "sort": sort_list,
                "meta": {
                    "tenant_id": tenant_id,
                },
            }
            if next_cursor is not None:
                payload["next_cursor"] = next_cursor
            self._write_json(payload, etag_epoch=epoch)
        except Exception as e:
            logger.warning("_handle_list_memories: broad except swallowed: %s", e)
            self._error("Failed to list memories", 500)

    def _handle_search_memories(self, query_params: dict) -> None:
        try:
            query = query_params.get("query", [""])[0] or query_params.get("q", [""])[0]
            if not query:
                self._error("Missing required query parameter", 400)
                return
            try:
                limit = int(query_params.get("limit", ["10"])[0])
            except (ValueError, TypeError, IndexError):
                self._error("Invalid limit parameter", 400)
                return
            principal_id = getattr(self, "_principal_id", None)
            tenant_id = self._resolve_tenant_id()
            if not self._authorize(principal_id, "read", "memory", str(self.server.db_path), tenant_id=tenant_id):
                self._error("Forbidden: missing authorization to search memories", 403)
                return
            rerank = query_params.get("rerank", ["false"])[0].lower() == "true"
            light_param = query_params.get("light", [None])[0]
            light = light_param.lower() == "true" if light_param else (not rerank)
            tags_str = query_params.get("tags", [None])[0]
            tags = tags_str.split(",") if tags_str else None
            category = query_params.get("category", [""])[0] or ""
            project = query_params.get("project", [""])[0] or ""
            # Default fts: sub-100ms BM25. Hybrid costs ~8s query-parse
            # (semantic expansion) + fusion, and auto-escalates to the
            # deep cross-encoder on reasoning-shaped queries (measured
            # 14-23s). Callers opt in explicitly with ?mode=hybrid.
            mode = query_params.get("mode", ["fts"])[0]
            from agent_context import temporary_agent_context
            effective_agent_id = principal_id or os.environ.get("MEMORY_AGENT_ID") or "ami"
            with temporary_agent_context(effective_agent_id, principal_id=principal_id, tenant_id=tenant_id):
                client = _srv().MemoryClient(db_path=self.server.db_path)
                results = client.search(
                    query,
                    limit=limit,
                    rerank=rerank,
                    tags=tags,
                    mode=mode,
                    light=light,
                    category=category,
                    project=project,
                    tenant_id=tenant_id,
                )

            # Serialize SearchResults object
            results_list = _project_items(
                [
                    {
                        "id": r.id,
                        "note_id": r.id,
                        "content": r.content,
                        "score": r.score,
                        "tags": r.tags,
                        "category": r.category,
                        "created_at": r.created_at,
                        "importance": r.importance,
                        "pinned": r.pinned,
                        "metadata": r.metadata if isinstance(r.metadata, dict) else {},
                        **({"project": r.metadata["project"]} if isinstance(r.metadata, dict) and "project" in r.metadata else {}),
                    }
                    for r in results.results
                ],
                _parse_fields_param(query_params.get("fields")),
            )
            self._write_json({
                "results": results_list,
                "count": len(results_list),
                "query": query,
            })
        except Exception as e:
            logger.warning("_handle_search_memories: broad except swallowed: %s", e)
            self._error("Search failed", 500)

    def _handle_search_memories_post(self) -> None:
        try:
            req = self._read_json_body()
        except ValueError as e:
            self._error(str(e), 400)
            return
        try:
            parsed_qs = parse_qs(urlparse(self.path).query)
            query = req.get("query", "")
            if not query:
                self._error("Missing query field in request body", 400)
                return
            try:
                limit = int(req.get("limit", 10))
            except (ValueError, TypeError):
                self._error("Invalid limit field in request body", 400)
                return
            principal_id = getattr(self, "_principal_id", None)
            tenant_id = self._resolve_tenant_id()
            if not self._authorize(principal_id, "read", "memory", str(self.server.db_path), tenant_id=tenant_id):
                self._error("Forbidden: missing authorization to search memories", 403)
                return
            rerank = req.get("rerank", False)
            light = req.get("light", not rerank)
            tags = req.get("tags", None)
            category = req.get("category") or parsed_qs.get("category", [""])[0] or ""
            project = req.get("project") or parsed_qs.get("project", [""])[0] or ""
            # Default fts — see GET handler note above.
            mode = req.get("mode", "fts")
            include_global = req.get("include_global", True)
            if not isinstance(include_global, bool):
                self._error("include_global must be a boolean", 400)
                return
            from agent_context import temporary_agent_context
            effective_agent_id = principal_id or os.environ.get("MEMORY_AGENT_ID") or "ami"
            with temporary_agent_context(effective_agent_id, principal_id=principal_id, tenant_id=tenant_id):
                client = _srv().MemoryClient(db_path=self.server.db_path)
                results = client.search(
                    query,
                    limit=limit,
                    rerank=rerank,
                    tags=tags,
                    mode=mode,
                    light=light,
                    include_global=include_global,
                    category=category,
                    project=project,
                    tenant_id=tenant_id,
                )

            fields = _parse_fields_param(req.get("fields") if "fields" in req else parsed_qs.get("fields"))
            # Serialize SearchResults object
            results_list = _project_items(
                [
                    {
                        "id": r.id,
                        "note_id": r.id,
                        "content": r.content,
                        "score": r.score,
                        "tags": r.tags,
                        "category": r.category,
                        "created_at": r.created_at,
                        "importance": r.importance,
                        "pinned": r.pinned,
                        "metadata": r.metadata if isinstance(r.metadata, dict) else {},
                        **({"project": r.metadata["project"]} if isinstance(r.metadata, dict) and "project" in r.metadata else {}),
                    }
                    for r in results.results
                ],
                fields,
            )
            self._write_json({
                "results": results_list,
                "count": len(results_list),
                "query": query,
            })
        except Exception as e:
            logger.warning("_handle_search_memories_post: broad except swallowed: %s", e)
            self._error("Search failed", 500)

    def _handle_stats(self) -> None:
        try:
            principal_id = getattr(self, "_principal_id", None)
            tenant_id = self._resolve_tenant_id()
            if not self._authorize(principal_id, "read", "memory", str(self.server.db_path), tenant_id=tenant_id):
                self._error("Forbidden: missing authorization to read stats", 403)
                return
            client = _srv().MemoryClient(db_path=self.server.db_path)
            stats = client.stats(tenant_id=tenant_id)
            self._write_json({
                "memories": stats.memories,
                "vector_keys": stats.vector_keys,
                "chunks": stats.chunks,
                "facts": stats.facts,
                "entities": stats.entities,
                "relations": stats.relations,
            })
        except Exception as e:
            logger.warning("_handle_stats: broad except swallowed: %s", e)
            self._error("Failed to retrieve stats", 500)

    def _handle_get_memory(self, note_id: str) -> None:
        if note_id == "quality":
            self._handle_memories_quality(parse_qs(urlparse(getattr(self, "path", "") or "").query))
            return
        try:
            principal_id = getattr(self, "_principal_id", None)
            _principal_tenant = self._resolve_tenant_id()
            if not self._authorize(principal_id, "read", "memory", str(self.server.db_path), tenant_id=_principal_tenant):
                self._error("Forbidden: missing authorization to read memory", 403)
                return
            from infra._lazy_imports import connection_pool, safe_close_db
            conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
            try:
                row = conn.execute(
                    "SELECT id, content, tags, category, created_at, updated_at, deleted_at, importance, metadata "
                    "FROM memories WHERE id = ? AND tenant_id = ?",
                    (note_id, _principal_tenant),
                ).fetchone()
                if not row:
                    self._error(f"Memory not found: {note_id}", 404)
                    return
                # Check soft-deleted
                if row[6] is not None:
                    self._error(f"Memory soft-deleted: {note_id}", 410)
                    return
                
                tags_val = row[2]
                tags = json.loads(tags_val) if isinstance(tags_val, str) else list(tags_val or [])
                meta_val = row[8]
                meta_dict: dict[str, Any] = {}
                if meta_val:
                    try:
                        parsed_meta = json.loads(meta_val) if isinstance(meta_val, str) else meta_val
                        if isinstance(parsed_meta, dict):
                            meta_dict = parsed_meta
                    except (json.JSONDecodeError, TypeError):
                        meta_dict = {}
                self._write_json({
                    "id": row[0],
                    "note_id": row[0],
                    "content": row[1],
                    "tags": tags,
                    "category": row[3],
                    "created_at": row[4],
                    "updated_at": row[5],
                    "deleted_at": row[6],
                    "importance": row[7],
                    "metadata": meta_dict,
                    **({"project": meta_dict["project"]} if "project" in meta_dict else {}),
                })
            finally:
                safe_close_db(conn)
        except Exception as e:
            logger.warning("_handle_get_memory: broad except swallowed: %s", e)
            self._error("Failed to retrieve memory", 500)

    def _exec_ami_sync(
        self,
        *,
        entity_kind: str,
        payload: dict[str, Any],
        op: str = "upsert",
        entity_id: str = "",
        idempotency_key: str | None = None,
        bump_epoch: bool = True,
    ) -> tuple[int, dict[str, Any]]:
        """Route a non-note ``amiSync`` or typed entity payload to its native table."""
        import sqlite3 as _sqlite3
        from infra.ami_sync_router import (
            AmiSyncConflictError,
            SUPPORTED_AMI_SYNC_KINDS,
            SUPPORTED_AMI_SYNC_OPS,
            route_ami_sync,
        )
        from infra.idempotency import get_idempotent_result, set_idempotent_result
        from infra._lazy_imports import connection_pool, safe_close_db

        kind = str(entity_kind or "").strip().lower()
        if kind not in SUPPORTED_AMI_SYNC_KINDS:
            return 400, {
                "error": f"Unsupported amiSync entityKind: {entity_kind!r}",
                "code": "INVALID_PARAMS",
            }
        norm_op = str(op or "upsert").strip().lower()
        if norm_op not in SUPPORTED_AMI_SYNC_OPS:
            return 400, {
                "error": f"Unsupported amiSync op: {op!r}",
                "code": "INVALID_PARAMS",
            }
        if not isinstance(payload, dict):
            return 400, {"error": "amiSync payload must be a JSON object", "code": "INVALID_PARAMS"}

        tenant_id = self._resolve_tenant_id()
        principal = getattr(self, "_principal", None)
        principal_id = getattr(self, "_principal_id", None) or (
            getattr(principal, "id", None) if principal is not None else None
        )
        action = "delete" if norm_op == "delete" else "write"
        resource = f"memory/{kind}"
        try:
            if not self._authorize(
                principal_id=principal_id,
                action=action,
                resource=resource,
                db_path=str(self.server.db_path),
                tenant_id=tenant_id,
            ):
                return 403, {
                    "error": f"Access denied: missing authorization for '{action}' on '{resource}'",
                    "code": "AUTHORIZATION_DENIED",
                }
        except ImportError:
            return 403, {
                "error": "Access denied: authorization subsystem unavailable",
                "code": "AUTHORIZATION_DENIED",
            }

        status_ok = 200 if norm_op == "delete" else 201
        scoped_key = (
            f"ami_sync:{kind}:{norm_op}:{idempotency_key}"
            if idempotency_key
            else None
        )

        with getattr(self.server, "_db_lock", threading.Lock()):
            if scoped_key:
                cached = get_idempotent_result(scoped_key, tenant_id=tenant_id)
                if cached is not None:
                    return status_ok, cached

            conn = connection_pool.get(str(self.server.db_path), timeout=5.0, tenant_id=tenant_id)
            try:
                with conn:
                    resp_payload = route_ami_sync(
                        conn,
                        kind,
                        payload,
                        op=norm_op,
                        entity_id=entity_id,
                        tenant_id=tenant_id,
                    )
            except AmiSyncConflictError as exc:
                return 409, {"error": str(exc), "code": "CONFLICT"}
            except _sqlite3.IntegrityError:
                return 409, {
                    "error": f"Conflict while persisting {kind}",
                    "code": "CONFLICT",
                }
            except (ValueError, TypeError) as exc:
                return 400, {"error": str(exc), "code": "INVALID_PARAMS"}
            except Exception as exc:
                logger.warning("_exec_ami_sync(%s, %s): %s", kind, norm_op, exc)
                return 500, {
                    "error": f"Failed to persist {kind}",
                    "code": "INTERNAL_ERROR",
                }
            finally:
                safe_close_db(conn)

            if scoped_key:
                set_idempotent_result(scoped_key, resp_payload, tenant_id=tenant_id)

        try:
            from infra.audit import enqueue_audit

            enqueue_audit(
                db_path=str(self.server.db_path),
                tool=f"ami_sync_{kind}_{norm_op}",
                args={
                    "entity_kind": kind,
                    "op": norm_op,
                    "entity_id": entity_id,
                    "id": resp_payload.get("id"),
                    "tenant_id": tenant_id,
                },
                results_count=int(resp_payload.get("deleted", 1)) if norm_op == "delete" else 1,
                principal_id=principal_id,
            )
        except Exception as _audit_exc:
            logger.warning("ami_sync audit enqueue failed for %s/%s: %s", kind, norm_op, _audit_exc)

        if bump_epoch:
            self.server.bump_write_epoch()
        return status_ok, resp_payload

    def _handle_typed_entity_create(self, entity_kind: str) -> None:
        """Handle typed REST POSTs for belief/skill/kg_entity/kg_fact."""
        import sqlite3 as _sqlite3
        from infra.ami_sync_router import AmiSyncConflictError

        try:
            req = self._read_json_body()
        except ValueError as e:
            msg = str(e)
            status = 413 if "exceeds 10 MiB limit" in msg else 400
            self._error(msg, status)
            return
        if not isinstance(req, dict):
            self._error("request body must be a JSON object", 400)
            return
        try:
            idempotency_key = (
                self.headers.get("X-Idempotency-Key", "").strip()
                or str(req.get("idempotency_key", "")).strip()
                or None
            )
            if "payload" in req:
                if not isinstance(req["payload"], dict):
                    self._error("payload must be a JSON object", 400)
                    return
                payload = req["payload"]
            else:
                payload = req
            op = str(req.get("op") or "upsert")
            entity_id = str(req.get("entityId") or req.get("entity_id") or "")
            status_code, resp = self._exec_ami_sync(
                entity_kind=entity_kind,
                payload=payload,
                op=op,
                entity_id=entity_id,
                idempotency_key=idempotency_key,
            )
            if status_code >= 400 and "code" not in resp:
                self._error(str(resp.get("error", f"Failed to persist {entity_kind}")), status_code)
                return
            self._write_json(resp, status_code)
        except (AmiSyncConflictError, _sqlite3.IntegrityError):
            self._error(f"Conflict while persisting {entity_kind}", 409)
        except (ValueError, TypeError) as e:
            self._error(f"Validation error: {_mask_secret_patterns(str(e))}", 400)
        except Exception as e:
            logger.warning("_handle_typed_entity_create(%s): %s", entity_kind, e)
            self._error(f"Failed to persist {entity_kind}", 500)

    def _exec_add_memory(
        self,
        req: dict[str, Any],
        *,
        idempotency_key: str | None = None,
        bump_epoch: bool = True,
    ) -> tuple[int, dict[str, Any]]:
        metadata = req.get("metadata")
        if metadata is not None and not isinstance(metadata, dict):
            return 400, {"error": "metadata must be a JSON object"}
        # Native W-09 routing: intercept IDE amiSync non-note payloads before
        # touching `memories` or `memories_fts`.
        if isinstance(metadata, dict) and metadata.get("amiSync") is True:
            entity_kind = str(metadata.get("entityKind") or metadata.get("entity_kind") or "")
            sync_payload = metadata.get("payload")
            if not isinstance(sync_payload, dict):
                return 400, {"error": "metadata.payload must be a JSON object for amiSync requests"}
            return self._exec_ami_sync(
                entity_kind=entity_kind,
                payload=sync_payload,
                op=str(metadata.get("op") or "upsert"),
                entity_id=str(metadata.get("entityId") or metadata.get("entity_id") or ""),
                idempotency_key=idempotency_key,
                bump_epoch=bump_epoch,
            )
        content = req.get("content", "")
        if not content:
            return 400, {"error": "Missing content field"}
        tags = req.get("tags", [])
        category = req.get("category", "sdk")
        is_global = req.get("is_global", False)
        pinned = req.get("pinned", False)
        importance = 3
        if "importance" in req:
            imp_raw = req["importance"]
            if isinstance(imp_raw, bool) or not isinstance(imp_raw, int) or not (1 <= imp_raw <= 5):
                return 400, {
                    "error": "Error [INVALID_PARAMS]: importance must be an integer between 1 and 5",
                    "code": "INVALID_PARAMS",
                    "field": "importance",
                }
            importance = imp_raw
        title_slug = req.get("title_slug", "")
        project = req.get("project", "")
        if project is not None and not isinstance(project, str):
            return 400, {"error": "project must be a string"}
        tier_val: str | None = None
        if "tier" in req and req["tier"] is not None:
            raw_tier = req["tier"]
            if not isinstance(raw_tier, str) or raw_tier.strip().lower() not in ("hot", "warm", "cold", "archive"):
                return 400, {
                    "error": "Error [INVALID_PARAMS]: tier must be one of hot, warm, cold, archive",
                    "code": "INVALID_PARAMS",
                    "field": "tier",
                }
            tier_val = raw_tier.strip().lower()
        norm_data_subject_sub: str | None = None
        if "data_subject_sub" in req and req["data_subject_sub"] is not None:
            from infra.gdpr import validate_data_subject_sub

            try:
                norm_data_subject_sub = validate_data_subject_sub(req["data_subject_sub"])
            except ValueError as exc:
                return 400, {
                    "error": f"Error [INVALID_PARAMS]: {exc}",
                    "code": "INVALID_PARAMS",
                    "field": "data_subject_sub",
                }

        _principal_tenant = self._resolve_tenant_id()
        from infra.idempotency import get_idempotent_result, set_idempotent_result

        if idempotency_key:
            cached = get_idempotent_result(idempotency_key, tenant_id=_principal_tenant)
            if cached:
                return 201, cached

        with getattr(self.server, "_db_lock", threading.Lock()):
            save_extra: dict[str, Any] = {}
            if metadata is not None:
                save_extra["metadata"] = dict(metadata)
            if tier_val is not None:
                m_obj = dict(save_extra.get("metadata") or {})
                m_obj["tier"] = tier_val
                save_extra["metadata"] = m_obj
            if project:
                save_extra["project"] = project
            if norm_data_subject_sub is not None:
                save_extra["data_subject_sub"] = norm_data_subject_sub
            client = _srv().MemoryClient(db_path=self.server.db_path)
            note_id = client.save(
                content=content,
                tags=tags,
                category=category,
                is_global=is_global,
                pinned=pinned,
                importance=importance,
                title_slug=title_slug,
                tenant_id=_principal_tenant,
                **save_extra,
            )
        if isinstance(note_id, str):
            if note_id.startswith("Error [AUTHORIZATION_DENIED]"):
                return 403, {"error": note_id}
            if note_id.startswith("Error ["):
                return 400, {"error": note_id}
        try:
            from infra.audit import enqueue_audit
            enqueue_audit(
                db_path=str(self.server.db_path),
                tool="dashboard_save",
                args={"note_id": note_id, "category": category, "tags": tags},
                results_count=1,
                principal_id=getattr(self, "_principal_id", None),
            )
        except Exception as _audit_exc:
            logger.warning("dashboard_save audit enqueue failed for %s: %s", note_id, _audit_exc)
        resp_payload = {"id": note_id, "status": "success"}
        if idempotency_key:
            set_idempotent_result(idempotency_key, resp_payload, tenant_id=_principal_tenant)
        if bump_epoch:
            self.server.bump_write_epoch()
        return 201, resp_payload

    def _handle_add_memory(self) -> None:
        try:
            req = self._read_json_body()
        except ValueError as e:
            self._error(str(e), 400)
            return
        if not isinstance(req, dict):
            self._error("request body must be a JSON object", 400)
            return
        try:
            idempotency_key = (
                self.headers.get("X-Idempotency-Key", "").strip()
                or str(req.get("idempotency_key", "")).strip()
                or None
            )
            status_code, payload = self._exec_add_memory(req, idempotency_key=idempotency_key)
            if status_code >= 400 and "code" not in payload:
                self._error(str(payload.get("error", "Failed to add memory")), status_code)
                return
            self._write_json(payload, status_code)
        except (ValueError, TypeError) as e:
            self._error(f"Validation error: {_mask_secret_patterns(str(e))}", 400)
        except PermissionError as e:
            logger.warning("_handle_add_memory denied: %s", e)
            self._error("Access denied", 403)
        except Exception as e:
            logger.warning("_handle_add_memory error: %s", e)
            self._error("Failed to add memory", 500)

    def _exec_update_memory(
        self,
        note_id: str,
        req: dict[str, Any],
        *,
        idempotency_key: str | None = None,
        bump_epoch: bool = True,
    ) -> tuple[int, dict[str, Any]]:
        content = req.get("content")
        tags = req.get("tags")
        pinned = req.get("pinned")
        category = req.get("category")
        metadata = req.get("metadata")
        project = req.get("project")
        if metadata is not None and not isinstance(metadata, dict):
            return 400, {"error": "metadata must be a JSON object"}
        if project is not None and not isinstance(project, str):
            return 400, {"error": "project must be a string"}
        importance = None
        if "importance" in req and req["importance"] is not None:
            imp_raw = req["importance"]
            if isinstance(imp_raw, bool) or not isinstance(imp_raw, int) or not (1 <= imp_raw <= 5):
                return 400, {
                    "error": "Error [INVALID_PARAMS]: importance must be an integer between 1 and 5",
                    "code": "INVALID_PARAMS",
                    "field": "importance",
                }
            importance = imp_raw
        tier_val: str | None = None
        if "tier" in req and req["tier"] is not None:
            raw_tier = req["tier"]
            if not isinstance(raw_tier, str) or raw_tier.strip().lower() not in ("hot", "warm", "cold", "archive"):
                return 400, {"error": "tier must be one of hot, warm, cold, archive", "code": "INVALID_PARAMS", "field": "tier"}
            tier_val = raw_tier.strip().lower()
        is_global_val: bool | None = None
        if "is_global" in req and req["is_global"] is not None:
            if not isinstance(req["is_global"], bool):
                return 400, {"error": "is_global must be a boolean", "code": "INVALID_PARAMS", "field": "is_global"}
            is_global_val = req["is_global"]
        title_slug_val: str | None = None
        if "title_slug" in req and req["title_slug"] is not None:
            raw_slug = req["title_slug"]
            if not isinstance(raw_slug, str) or not raw_slug.strip() or any(ch in raw_slug for ch in ("\x00", "\r", "\n", "/", "\\")) or ".." in raw_slug:
                return 400, {"error": "Invalid title_slug", "code": "INVALID_PARAMS", "field": "title_slug"}
            title_slug_val = raw_slug.strip()
        norm_sub_val: str | None = None
        if "data_subject_sub" in req and req["data_subject_sub"] is not None:
            from infra.gdpr import validate_data_subject_sub
            try:
                norm_sub_val = validate_data_subject_sub(req["data_subject_sub"])
            except ValueError as exc:
                return 400, {"error": f"Error [INVALID_PARAMS]: {exc}", "code": "INVALID_PARAMS", "field": "data_subject_sub"}

        if (
            content is None
            and tags is None
            and pinned is None
            and importance is None
            and category is None
            and metadata is None
            and project is None
            and tier_val is None
            and is_global_val is None
            and title_slug_val is None
            and norm_sub_val is None
        ):
            return 400, {"error": "No fields provided to update"}

        _principal_tenant = self._resolve_tenant_id()
        from infra.idempotency import get_idempotent_result, set_idempotent_result

        if idempotency_key:
            cached = get_idempotent_result(idempotency_key, tenant_id=_principal_tenant)
            if cached:
                return 200, cached

        with getattr(self.server, "_db_lock", threading.Lock()):
            if any(x is not None for x in (tier_val, is_global_val, title_slug_val, norm_sub_val)):
                from infra._lazy_imports import connection_pool, safe_close_db
                from save.pipeline import save_memory

                conn = connection_pool.get(str(self.server.db_path), timeout=5.0, tenant_id=_principal_tenant)
                try:
                    existing_row = conn.execute(
                        "SELECT content, category, tags, pinned, importance, metadata, source_file "
                        "FROM memories WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                        (note_id, _principal_tenant),
                    ).fetchone()
                finally:
                    safe_close_db(conn)
                if existing_row is None:
                    return 404, {"error": f"Memory not found: {note_id}"}
                ex_content, ex_cat, ex_tags_raw, ex_pinned, ex_imp, ex_meta_raw, ex_source = existing_row
                ex_meta: dict[str, Any] = {}
                if ex_meta_raw:
                    try:
                        pm = json.loads(ex_meta_raw) if isinstance(ex_meta_raw, str) else ex_meta_raw
                        if isinstance(pm, dict):
                            ex_meta = pm
                    except (ValueError, TypeError):
                        pass
                merged_meta = {**ex_meta, **(metadata or {})}
                if project is not None:
                    merged_meta["project"] = project
                try:
                    ex_tags = json.loads(ex_tags_raw) if isinstance(ex_tags_raw, str) else list(ex_tags_raw or [])
                except (ValueError, TypeError):
                    ex_tags = []
                eff_cat = category if category is not None else (ex_cat or "sdk")
                eff_slug = title_slug_val or (note_id.split("/", 1)[1] if "/" in note_id else note_id)
                eff_global = is_global_val if is_global_val is not None else bool(str(ex_source or "").startswith("global/") or note_id.startswith("global/"))
                raw_body = content if content is not None else str(ex_content or "")
                fm_match = re.match(r"^---\r?\n.*?\r?\n---\r?\n", raw_body, flags=re.DOTALL)
                body_to_save = raw_body[fm_match.end():] if fm_match else raw_body
                extra_kw: dict[str, Any] = {}
                if tier_val is not None:
                    merged_meta["tier"] = tier_val
                if norm_sub_val is not None:
                    extra_kw["data_subject_sub"] = norm_sub_val
                save_memory(
                    content=body_to_save,
                    category=eff_cat,
                    title_slug=eff_slug,
                    tags=list(tags) if tags is not None else ex_tags,
                    pinned=bool(pinned) if pinned is not None else bool(ex_pinned),
                    importance=int(importance) if importance is not None else int(ex_imp or 3),
                    is_global=eff_global,
                    safety_wiring=True,
                    db_path=str(self.server.db_path),
                    note_id=note_id,
                    defer_expensive=True,
                    tenant_id=_principal_tenant,
                    metadata=merged_meta,
                    **extra_kw,
                )
                updated = True
            else:
                client = _srv().MemoryClient(db_path=self.server.db_path)
                updated = client.update(
                    note_id,
                    content=content,
                    tags=tags,
                    pinned=pinned,
                    importance=importance,
                    category=category,
                    metadata=metadata,
                    project=project,
                    tenant_id=_principal_tenant,
                )
        if not updated:
            return 404, {"error": f"Memory not found: {note_id}"}
        try:
            from infra.audit import enqueue_audit
            enqueue_audit(
                db_path=str(self.server.db_path),
                tool="dashboard_update",
                args={"note_id": note_id, "tags": tags, "pinned": pinned},
                results_count=1,
                principal_id=getattr(self, "_principal_id", None),
            )
        except Exception as _audit_exc:
            logger.warning("dashboard_update audit enqueue failed for %s: %s", note_id, _audit_exc)
        resp_payload = {"id": note_id, "status": "updated"}
        if idempotency_key:
            set_idempotent_result(idempotency_key, resp_payload, tenant_id=_principal_tenant)
        if bump_epoch:
            self.server.bump_write_epoch()
        return 200, resp_payload

    def _handle_update_memory(self, note_id: str) -> None:
        try:
            req = self._read_json_body()
        except ValueError as e:
            self._error(str(e), 400)
            return
        if not isinstance(req, dict):
            self._error("request body must be a JSON object", 400)
            return
        try:
            idempotency_key = (
                self.headers.get("X-Idempotency-Key", "").strip()
                or str(req.get("idempotency_key", "")).strip()
                or None
            )
            status_code, payload = self._exec_update_memory(
                note_id, req, idempotency_key=idempotency_key,
            )
            if status_code >= 400 and "code" not in payload:
                self._error(str(payload.get("error", "Failed to update memory")), status_code)
                return
            self._write_json(payload, status_code)
        except (ValidationError, ValueError, TypeError) as e:
            self._error(f"Validation error: {_mask_secret_patterns(str(e))}", 400)
        except Exception as e:
            logger.warning("_handle_update_memory: %s", e)
            self._error("Failed to update memory", 500)

    def _exec_delete_memory(
        self,
        note_id: str,
        *,
        idempotency_key: str | None = None,
        bump_epoch: bool = True,
    ) -> tuple[int, dict[str, Any]]:
        from infra.idempotency import get_idempotent_result, set_idempotent_result
        from agent_context import temporary_agent_context

        principal = getattr(self, "_principal", None)
        principal_id = (
            principal.id
            if principal is not None
            else (
                getattr(self, "_principal_id", None)
                or getattr(self.server, "agent_id", "")
                or os.environ.get("MEMORY_AGENT_ID", "")
                or "ami"
            )
        )
        tenant_id = self._resolve_tenant_id()
        if not self._authorize(principal_id, "delete", "memory", str(self.server.db_path), tenant_id=tenant_id):
            return 403, {"error": "Access denied: missing authorization to delete memory"}

        if idempotency_key:
            cached = get_idempotent_result(idempotency_key, tenant_id=tenant_id)
            if cached:
                return int(cached.get("_status", 200)), {"success": True}

        with temporary_agent_context(principal_id):
            client = _srv().MemoryClient(db_path=self.server.db_path)
            with getattr(self.server, "_db_lock", threading.Lock()):
                success = client.delete(note_id, tenant_id=tenant_id)
        if success:
            try:
                from infra.audit import enqueue_audit
                enqueue_audit(
                    db_path=str(self.server.db_path),
                    tool="dashboard_delete",
                    args={"note_id": note_id},
                    results_count=1,
                    principal_id=principal_id,
                )
            except Exception as _audit_exc:
                logger.warning("dashboard_delete audit enqueue failed for %s: %s", note_id, _audit_exc)
            if idempotency_key:
                set_idempotent_result(idempotency_key, {"success": True, "_status": 200}, tenant_id=tenant_id)
            if bump_epoch:
                self.server.bump_write_epoch()
            return 200, {"success": True}
        return 404, {"error": f"Memory not found or delete failed: {note_id}"}

    def _handle_delete_memory(self, note_id: str) -> None:
        try:
            idem_key = self.headers.get("X-Idempotency-Key", "").strip()
            status_code, payload = self._exec_delete_memory(note_id, idempotency_key=idem_key)
            if status_code >= 400:
                self._error(str(payload.get("error", "Delete failed")), status_code)
                return
            self._write_json(payload)
        except Exception as e:
            logger.warning("_handle_delete_memory: broad except swallowed: %s", e)
            self._error("Failed to delete memory", 500)

    def _handle_batch_memories(self) -> None:
        """POST /api/v1/memories/batch — sequential fail-stop batch mutation."""
        try:
            req = self._read_json_body()
        except ValueError as e:
            self._error(str(e), 400)
            return
        if not isinstance(req, dict):
            self._error("request body must be a JSON object", 400)
            return
        ops = req.get("operations")
        if not isinstance(ops, list) or len(ops) > 64 or not all(isinstance(op, dict) for op in ops):
            self._error("operations must be a list of at most 64 objects", 400)
            return

        results: list[dict[str, Any]] = []
        applied = 0
        failed_index: int | None = None

        for i, item in enumerate(ops):
            op_type = item.get("op")
            idem_raw = item.get("idempotency_key")
            idem_key = str(idem_raw).strip() if isinstance(idem_raw, str) and idem_raw.strip() else None
            mem_id = item.get("id")
            body = item.get("body")

            try:
                if op_type == "create":
                    if not isinstance(body, dict):
                        results.append({
                            "index": i, "ok": False, "status": 400, "id": None,
                            "error": "create operation requires a body object",
                        })
                        failed_index = i
                        break
                    code, payload = self._exec_add_memory(body, idempotency_key=idem_key, bump_epoch=False)
                    if code in (200, 201):
                        results.append({
                            "index": i, "ok": True, "status": 200,
                            "id": payload.get("id"), "error": None,
                        })
                        applied += 1
                    else:
                        results.append({
                            "index": i, "ok": False, "status": code, "id": None,
                            "error": str(payload.get("error", "Create failed")),
                        })
                        failed_index = i
                        break

                elif op_type == "update":
                    if not isinstance(mem_id, str) or not mem_id.strip():
                        results.append({
                            "index": i, "ok": False, "status": 400, "id": None,
                            "error": "update operation requires id",
                        })
                        failed_index = i
                        break
                    if not isinstance(body, dict):
                        results.append({
                            "index": i, "ok": False, "status": 400, "id": mem_id,
                            "error": "update operation requires a body object",
                        })
                        failed_index = i
                        break
                    code, payload = self._exec_update_memory(mem_id, body, idempotency_key=idem_key, bump_epoch=False)
                    if code == 200:
                        results.append({
                            "index": i, "ok": True, "status": 200,
                            "id": mem_id, "error": None,
                        })
                        applied += 1
                    else:
                        results.append({
                            "index": i, "ok": False, "status": code, "id": mem_id,
                            "error": str(payload.get("error", "Update failed")),
                        })
                        failed_index = i
                        break

                elif op_type == "delete":
                    if not isinstance(mem_id, str) or not mem_id.strip():
                        results.append({
                            "index": i, "ok": False, "status": 400, "id": None,
                            "error": "delete operation requires id",
                        })
                        failed_index = i
                        break
                    code, payload = self._exec_delete_memory(mem_id, idempotency_key=idem_key, bump_epoch=False)
                    if code in (200, 404):
                        results.append({
                            "index": i, "ok": True, "status": code,
                            "id": mem_id, "error": None,
                        })
                        applied += 1
                    else:
                        results.append({
                            "index": i, "ok": False, "status": code, "id": mem_id,
                            "error": str(payload.get("error", "Delete failed")),
                        })
                        failed_index = i
                        break

                else:
                    results.append({
                        "index": i, "ok": False, "status": 400,
                        "id": mem_id if isinstance(mem_id, str) else None,
                        "error": f"Unsupported operation: {op_type}",
                    })
                    failed_index = i
                    break
            except (ValidationError, ValueError, TypeError) as exc:
                results.append({
                    "index": i, "ok": False, "status": 400,
                    "id": mem_id if isinstance(mem_id, str) else None,
                    "error": str(exc),
                })
                failed_index = i
                break
            except PermissionError as exc:
                results.append({
                    "index": i, "ok": False, "status": 403,
                    "id": mem_id if isinstance(mem_id, str) else None,
                    "error": str(exc),
                })
                failed_index = i
                break
            except Exception as exc:
                results.append({
                    "index": i, "ok": False, "status": 500,
                    "id": mem_id if isinstance(mem_id, str) else None,
                    "error": str(exc),
                })
                failed_index = i
                break

        if applied >= 1:
            self.server.bump_write_epoch()

        self._write_json({
            "results": results,
            "applied": applied,
            "failed_index": failed_index,
        })

    def _handle_clear_memories(self) -> None:
        try:
            principal_id = getattr(self, "_principal_id", None)
            tenant_id = self._resolve_tenant_id()
            if not self._authorize(principal_id, "admin", "memory", str(self.server.db_path), tenant_id=tenant_id):
                self._error("Forbidden: clearing memories requires memory:admin", 403)
                return
            client = _srv().MemoryClient(db_path=self.server.db_path)
            cleared_count = client.clear(tenant_id=tenant_id)
            self.server.bump_write_epoch()
            self._write_json({"cleared": cleared_count})
        except Exception as e:
            logger.warning("_handle_clear_memories: broad except swallowed: %s", e)
            self._error("Failed to clear memories", 500)

    def _handle_rebuild(self) -> None:
        try:
            principal_id = getattr(self, "_principal_id", None)
            tenant_id = self._resolve_tenant_id()
            if not self._authorize(principal_id, "admin", "ops", str(self.server.db_path), tenant_id=tenant_id):
                self._error("Forbidden: rebuild requires ops:admin", 403)
                return
            client = _srv().MemoryClient(db_path=self.server.db_path)
            client.rebuild(scope="active")
            self.server.bump_write_epoch()
            self._write_json({"success": True})
        except Exception as e:
            logger.warning("_handle_rebuild: broad except swallowed: %s", e)
            self._error("Rebuild index failed", 500)

    def _handle_compact(self) -> None:
        try:
            principal_id = getattr(self, "_principal_id", None)
            tenant_id = self._resolve_tenant_id()
            if not self._authorize(principal_id, "admin", "ops", str(self.server.db_path), tenant_id=tenant_id):
                self._error("Forbidden: compaction requires ops:admin", 403)
                return
            from agentic_memory.maintenance import Maintenance
            maint = Maintenance(db_path=self.server.db_path)
            result = maint.compact()
            context_str = getattr(result, "message", None) or str(result)
            self.server.bump_write_epoch()
            self._write_json({"success": True, "context": context_str, "result": str(result)})
        except Exception as e:
            logger.warning("_handle_compact: broad except swallowed: %s", e)
            self._error("Compaction failed", 500)

    def _handle_integrity(self) -> None:
        try:
            principal_id = getattr(self, "_principal_id", None)
            tenant_id = self._resolve_tenant_id()
            if not self._authorize(principal_id, "read", "ops", str(self.server.db_path), tenant_id=tenant_id):
                self._error("Forbidden: integrity check requires ops:read", 403)
                return
            client = _srv().MemoryClient(db_path=self.server.db_path)
            report = client.check_integrity(deep=False)
            self._write_json({
                "success": not report.errors,
                "errors": report.errors,
            })
        except Exception as e:
            logger.warning("_handle_integrity: broad except swallowed: %s", e)
            self._error("Integrity check failed", 500)

    # ── Generic read-only query ────────────────────────────────────────────

    def _handle_query(self) -> None:
        """POST /api/v1/query — run a read-only SQL query.

        Security: only SELECT statements are allowed, authorized via RBAC and
        scoped by a strict allowlist authorizer over tenant TEMP VIEWs.
        """
        self._extra_response_headers = [
            ("Deprecation", "true"),
            ("Warning", '299 - "Use typed /api/v1/* endpoints"'),
        ]
        principal_id = getattr(self, "_principal_id", None)
        tenant_id_auth = self._resolve_tenant_id()
        if not self._authorize(
            principal_id,
            "read",
            "memory",
            str(self.server.db_path),
            tenant_id=tenant_id_auth,
        ):
            self._error("Forbidden: missing authorization to query memories", 403)
            return
        try:
            req = self._read_json_body()
        except ValueError as e:
            self._error(str(e), 400)
            return
        try:
            sql = req.get("sql", "").strip()
            if not sql:
                self._error("Missing sql field", 400)
                return

            # Defeat stacked queries: mask string literals FIRST, then comments, then check for unquoted semicolons
            def _mask_literals_and_comments(s: str) -> str:
                # Mask string literals first so in-string comments like 'foo -- bar; baz' are not treated as comments
                out = re.sub(r"'(''|[^'])*'", lambda m: " " * len(m.group(0)), s)
                out = re.sub(r'"(""|[^"])*"', lambda m: " " * len(m.group(0)), out)
                out = re.sub(r"/\*.*?\*/", lambda m: " " * len(m.group(0)), out, flags=re.DOTALL)
                out = re.sub(r"--[^\r\n]*", lambda m: " " * len(m.group(0)), out)
                return out

            masked_sql = _mask_literals_and_comments(sql)
            if re.search(r";\s*\S", masked_sql):
                self._error("Only a single SQL statement is allowed", 400)
                return

            single_sql = sql.strip().rstrip(";").strip()

            # M52: Strict SELECT-only guard
            if not re.match(r"^\s*SELECT\b", single_sql, re.IGNORECASE):
                self._error("Only simple SELECT queries allowed", 403)
                return

            # Strip string literals so code-level keywords aren't matched inside literal values
            sql_code_only = re.sub(r"'(''|[^'])*'", "''", single_sql)
            sql_code_only = re.sub(r'"(""|[^"])*"', '""', sql_code_only)

            # Strip comments for keyword inspection
            sql_clean = re.sub(r"/\*.*?\*/", " ", sql_code_only, flags=re.DOTALL)
            sql_clean = re.sub(r"--[^\r\n]*", " ", sql_clean).strip()
            sql_no_comments = re.sub(r"/\*.*?\*/", "", sql_code_only, flags=re.DOTALL)
            sql_no_comments = re.sub(r"--[^\r\n]*", "", sql_no_comments).strip()

            # Token-aware keyword check using word boundaries
            _forbidden_keywords = (
                "INSERT", "UPDATE", "DELETE", "DROP", "CREATE", "ALTER",
                "REPLACE", "TRUNCATE", "ATTACH", "DETACH", "PRAGMA", "VACUUM",
                "REINDEX", "ANALYZE", "UNION", "INTERSECT", "EXCEPT", "INTO",
            )
            for kw in _forbidden_keywords:
                if (re.search(rf"\b{kw}\b", sql_clean, re.IGNORECASE) or
                        re.search(rf"\b{kw}\b", sql_no_comments, re.IGNORECASE)):
                    self._error(f"SQL statement contains disallowed keyword: {kw}", 403)
                    return

            # Block PRAGMA functions (e.g. pragma_table_info) to prevent schema inspection bypasses
            if (re.search(r"\bpragma_[a-zA-Z0-9_]+\b", sql_clean, re.IGNORECASE) or
                    re.search(r"\bpragma_[a-zA-Z0-9_]+\b", sql_no_comments, re.IGNORECASE)):
                self._error("Access to PRAGMA functions is forbidden", 403)
                return

            # System, security, and internal state tables blocked from read-queries
            _blocked_tables = frozenset({
                "sqlite_master", "sqlite_schema", "sqlite_temp_master",
                "_api_query_ctx",
                "principals", "principal_identities", "principal_roles_audit",
                "roles", "role_bindings", "policies", "acl_overrides",
                "api_tokens", "users", "tenants", "secrets",
                "idem_token_key", "sso_idp_cache",
                "saga_log", "saga_audit_log",
                "file_locks", "system_locks", "distributed_locks",
                "coordination_audit", "memory_audit_log",
            })
            for tbl in _blocked_tables:
                if (re.search(rf"\b{tbl}\b", sql_clean, re.IGNORECASE) or
                        re.search(rf"\b{tbl}\b", sql_no_comments, re.IGNORECASE)):
                    self._error("Access to system or sensitive tables is forbidden", 403)
                    return

            # Block FTS virtual/shadow tables and sqlite_* internal tables
            # (restrict shadow suffixes to table position to avoid false positives on column names;
            # _query_authorizer also enforces SQLITE_READ table blocking accurately).
            for candidate_sql in (sql_clean, sql_no_comments):
                if re.search(
                    r"\b(sqlite_[a-zA-Z0-9_]*|[a-zA-Z0-9_]*_fts[a-zA-Z0-9_]*|_api_query_ctx)\b"
                    r"|\b(?:from|join)\s+[`\"'\[]?[a-zA-Z0-9_]+(?:_content|_data|_idx|_docsize|_config|_stat|_segments|_segdir)\b",
                    candidate_sql,
                    re.IGNORECASE,
                ):
                    self._error("Access to internal or FTS shadow tables is forbidden", 403)
                    return

            params = req.get("params", [])
            if isinstance(params, list) and any(isinstance(p, bool) for p in params):
                self._error("Boolean values are not permitted in query params", 400)
                return
            if isinstance(params, dict) and any(isinstance(v, bool) for v in params.values()):
                self._error("Boolean values are not permitted in query params", 400)
                return
            try:
                from infra.audit import enqueue_audit
                enqueue_audit(
                    db_path=str(self.server.db_path),
                    tool="api_query",
                    args={"sql_len": len(single_sql)},
                    results_count=0,
                    principal_id=principal_id,
                    tenant_id=tenant_id_auth,
                )
            except Exception:
                pass

            from infra._lazy_imports import connection_pool, safe_close_db
            conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
            created_views: list[str] = []
            created_ctx_table = False
            deadline = time.monotonic() + _QUERY_TIMEOUT_S
            try:
                import sqlite3
                principal_id = getattr(self, "_principal_id", None)
                is_admin = bool(principal_id and self._is_global_rbac_admin(conn, principal_id))

                _BLOCKED_FUNCTIONS = frozenset({
                    "load_extension", "fts3_tokenizer", "fts5_source_id",
                    "sqlite_version", "sqlite_source_id",
                    "sqlite_compileoption_used", "sqlite_compileoption_get",
                    "readfile", "writefile", "edit",
                    "sqlar_compress", "sqlar_uncompress",
                    "randomblob", "zeroblob",
                })

                # High-severity defense: pre-drop any stale temporary views on pooled connection
                # to prevent cross-tenant view leaks across pooled connection reuse
                for tbl in _TENANT_TABLES:
                    try:
                        conn.execute(f"DROP VIEW IF EXISTS temp.{tbl}")
                    except Exception as drop_err:
                        logger.warning("Failed to drop pre-existing temp view %s: %s", tbl, drop_err)

                scoped_tables: set[str] = set()
                if not is_admin:
                    tenant_id = self._resolve_tenant_id()
                    if not _srv()._TENANT_ID_RE.fullmatch(tenant_id):
                        self._error("Invalid tenant ID format", 400)
                        return
                    tenant_scoped_tables = _get_tenant_scoped_tables(conn, str(self.server.db_path))
                    conn.execute("DROP TABLE IF EXISTS temp._api_query_ctx")
                    conn.execute("CREATE TEMP TABLE _api_query_ctx (tenant_id TEXT NOT NULL)")
                    conn.execute("INSERT INTO temp._api_query_ctx (tenant_id) VALUES (?)", (tenant_id,))
                    created_ctx_table = True
                    for tbl in tenant_scoped_tables:
                        conn.execute(
                            f"CREATE TEMP VIEW {tbl} AS "
                            f"SELECT * FROM main.{tbl} "
                            "WHERE tenant_id = (SELECT tenant_id FROM temp._api_query_ctx LIMIT 1)"
                        )
                        created_views.append(tbl)
                        scoped_tables.add(tbl)

                def _query_authorizer(action, arg1, arg2, dbname, source):
                    if action not in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION):
                        return sqlite3.SQLITE_DENY
                    if action == sqlite3.SQLITE_FUNCTION:
                        fn_name = (arg2 or "").lower()
                        if not fn_name or fn_name.startswith("pragma_") or fn_name in _BLOCKED_FUNCTIONS:
                            return sqlite3.SQLITE_DENY
                        return sqlite3.SQLITE_OK
                    # Block PRAGMA table-valued and scalar functions
                    if (arg1 and isinstance(arg1, str) and arg1.lower().startswith("pragma_")) or \
                       (arg2 and isinstance(arg2, str) and arg2.lower().startswith("pragma_")):
                        return sqlite3.SQLITE_DENY
                    if action == sqlite3.SQLITE_READ:
                        tbl = arg1.lower() if isinstance(arg1, str) else ""
                        db_n = dbname.lower() if isinstance(dbname, str) else ""
                        src = source.lower() if isinstance(source, str) else ""
                        if not is_admin and db_n == "temp" and tbl == "_api_query_ctx" and src in scoped_tables:
                            return sqlite3.SQLITE_OK
                        if _is_blocked_query_table(tbl, _blocked_tables):
                            return sqlite3.SQLITE_DENY
                        if not is_admin:
                            if db_n == "main" and tbl in scoped_tables and src == tbl:
                                return sqlite3.SQLITE_OK
                            if db_n == "temp" and tbl in scoped_tables:
                                return sqlite3.SQLITE_OK
                            return sqlite3.SQLITE_DENY
                        return sqlite3.SQLITE_OK
                    return sqlite3.SQLITE_OK

                def _progress_handler() -> int:
                    return 1 if time.monotonic() >= deadline else 0

                conn.set_progress_handler(_progress_handler, 1000)
                conn.set_authorizer(_query_authorizer)

                cursor = conn.execute(single_sql, params)
                columns = [desc[0] for desc in cursor.description] if cursor.description else []
                rows = cursor.fetchmany(_QUERY_MAX_ROWS + 1)
                truncated = len(rows) > _QUERY_MAX_ROWS
                if truncated:
                    rows = rows[:_QUERY_MAX_ROWS]
                results = [dict(zip(columns, row)) for row in rows]
                resp_payload: dict[str, Any] = {"results": results, "count": len(results)}
                if truncated:
                    resp_payload["truncated"] = True
                self._write_json(resp_payload)
            finally:
                try:
                    conn.set_progress_handler(None, 0)
                except Exception as prog_err:
                    logger.warning("Failed to reset query progress handler: %s", prog_err)
                try:
                    conn.set_authorizer(None)
                except Exception as auth_err:
                    logger.warning("Failed to reset query authorizer: %s", auth_err)
                for tbl in created_views:
                    try:
                        conn.execute(f"DROP VIEW IF EXISTS temp.{tbl}")
                    except Exception as drop_err:
                        logger.warning("Failed to drop temp view %s in cleanup: %s", tbl, drop_err)
                if created_ctx_table:
                    try:
                        conn.execute("DROP TABLE IF EXISTS temp._api_query_ctx")
                    except Exception as drop_err:
                        logger.warning("Failed to drop temp._api_query_ctx in cleanup: %s", drop_err)
                safe_close_db(conn)
        except sqlite3.DatabaseError as e:
            logger.warning("_handle_query rejected/failed: %s", e)
            msg = str(e).lower()
            if (
                "not authorized" in msg
                or "authorization denied" in msg
                or "vtable constructor failed" in msg
                or "is prohibited" in msg
            ):
                self._error("Query forbidden", 403)
            elif "interrupted" in msg:
                self._error("Query timed out", 408)
            else:
                self._error("Query execution failed", 400)
        except Exception as e:
            logger.warning("_handle_query failed: %s", e)
            self._error("Query execution failed", 500)

    # ── Categories ──────────────────────────────────────────────────────────

    def _handle_categories(self) -> None:
        """GET /api/v1/memories/categories — list distinct memory categories."""
        try:
            from infra._lazy_imports import connection_pool, safe_close_db
            conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
            try:
                tenant_id = self._resolve_tenant_id()
                rows = conn.execute(
                    "SELECT DISTINCT category FROM memories WHERE category IS NOT NULL AND tenant_id = ? AND deleted_at IS NULL ORDER BY category",
                    (tenant_id,),
                ).fetchall()
                cats = [r[0] for r in rows if r[0]]
                self._write_json({"categories": cats})
            finally:
                safe_close_db(conn)
        except Exception as e:
            logger.warning("_handle_categories: %s", e)
            self._error("Failed to retrieve categories", 500)

    def _handle_archive_stale(self) -> None:
        principal_id = getattr(self, "_principal_id", None)
        tenant_id = self._resolve_tenant_id()
        if not self._authorize(principal_id, "admin", "memory", str(self.server.db_path), tenant_id=tenant_id):
            self._error("Forbidden: missing authorization to archive stale memories", 403)
            return
        try:
            body = self._read_json_body() or {}
            min_fitness = float(body.get("min_fitness", 0.3))
            min_age_days = int(body.get("min_age_days", 90))
            from infra.db import open_db
            from memory_integrity import repair_kg_orphans
            db_path = Path(str(self.server.db_path))
            with open_db(db_path, write=True) as conn:
                has_archive = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_archive'"
                ).fetchone()
                if not has_archive:
                    self._error("memory_archive table missing; run migrations", 500)
                    return
                mem_cols = [c[1] for c in conn.execute("PRAGMA table_info(memories)").fetchall()]
                arch_cols = {c[1] for c in conn.execute("PRAGMA table_info(memory_archive)").fetchall()}
                col_names = [c for c in mem_cols if c in arch_cols]
                col_list = ",".join(col_names)
                stale_rows = conn.execute(
                    f"SELECT {col_list} FROM memories "
                    "WHERE tenant_id = ? "
                    "AND COALESCE(fitness_score, 0.5) < ? "
                    "AND created_at < datetime('now', ?)",
                    (tenant_id, min_fitness, f"-{min_age_days} days"),
                ).fetchall()
                archived = 0
                if stale_rows:
                    from save.cleanup import delete_memory_row

                    id_idx = next(i for i, name in enumerate(col_names) if name.lower() == "id")
                    placeholders = ",".join("?" for _ in col_names)
                    insert_sql = (
                        f"INSERT OR IGNORE INTO memory_archive ({col_list}) "
                        f"VALUES ({placeholders})"
                    )
                    conn.executemany(insert_sql, stale_rows)
                    for row in stale_rows:
                        mid = row[id_idx]
                        # Clean dependent rows (kg_facts/backlinks) and delete
                        # scoped strictly to tenant_id inside one Rule-14 helper.
                        delete_memory_row(conn, mid, tenant_id=tenant_id)
                        archived += 1
                conn.commit()
            # Drop any KG rows orphaned by the archived memories.
            repair_kg_orphans(db_path)
            self.server.bump_write_epoch()
            self._write_json({"archived": archived, "status": "ok"})
        except Exception as e:
            logger.warning("_handle_archive_stale: broad except swallowed: %s", e)
            self._error("Failed to archive stale memories", 500)

    # ── Coordination handlers ──────────────────────────────────────────────
    def _handle_create_task(self) -> None:
        try:
            body = self._read_json_body() or {}
            from infra._lazy_imports import connection_pool, safe_close_db
            conn = connection_pool.get(str(self.server.db_path), timeout=10.0)
            try:
                now = time.time()
                status = "active" if body.get("assigned_to") else "pending"
                conn.execute(
                    "INSERT INTO shared_tasks (project_id, task_type, description, assigned_to, status, created_by, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, 'dashboard', ?, ?)",
                    (body.get("project_id", "default"), body.get("task_type"), body.get("description"),
                     body.get("assigned_to"), status, now, now),
                )
                conn.commit()
                self.server.bump_write_epoch()
                self._write_json({"status": "ok"})
            finally:
                safe_close_db(conn)
        except Exception as e:
            logger.warning("_handle_create_task: broad except swallowed: %s", e)
            self._error("Failed to create task", 500)

    def _handle_update_task(self, task_id: int) -> None:
        try:
            body = self._read_json_body() or {}
            from infra._lazy_imports import connection_pool, safe_close_db
            conn = connection_pool.get(str(self.server.db_path), timeout=10.0)
            try:
                conn.execute(
                    "UPDATE shared_tasks SET status=?, assigned_to=?, updated_at=? WHERE id=?",
                    (body.get("status"), body.get("assigned_to"), time.time(), task_id),
                )
                conn.commit()
                self.server.bump_write_epoch()
                self._write_json({"status": "ok"})
            finally:
                safe_close_db(conn)
        except Exception as e:
            logger.warning("_handle_update_task: broad except swallowed: %s", e)
            self._error("Failed to update task", 500)

    def _handle_acquire_lock(self) -> None:
        try:
            body = self._read_json_body() or {}
            from infra._lazy_imports import connection_pool, safe_close_db
            conn = connection_pool.get(str(self.server.db_path), timeout=10.0)
            try:
                now = time.time()
                conn.execute(
                    "INSERT OR REPLACE INTO file_locks (file_path, locked_by, locked_at, expires_at) VALUES (?, ?, ?, ?)",
                    (body.get("file_path"), body.get("locked_by", "dashboard"), now, now + int(body.get("ttl", 300))),
                )
                conn.commit()
                self.server.bump_write_epoch()
                self._write_json({"status": "ok"})
            finally:
                safe_close_db(conn)
        except Exception as e:
            logger.warning("_handle_acquire_lock: broad except swallowed: %s", e)
            self._error("Failed to acquire lock", 500)

    def _handle_release_lock(self, query_params: dict) -> None:
        try:
            file_path = query_params.get("file_path", [""])[0]
            from infra._lazy_imports import connection_pool, safe_close_db
            conn = connection_pool.get(str(self.server.db_path), timeout=10.0)
            try:
                conn.execute("DELETE FROM file_locks WHERE file_path=?", (file_path,))
                conn.commit()
                self.server.bump_write_epoch()
                self._write_json({"status": "ok"})
            finally:
                safe_close_db(conn)
        except Exception as e:
            logger.warning("_handle_release_lock: broad except swallowed: %s", e)
            self._error("Failed to release lock", 500)

    def _handle_send_message(self) -> None:
        try:
            body = self._read_json_body() or {}
            from infra._lazy_imports import connection_pool, safe_close_db
            conn = connection_pool.get(str(self.server.db_path), timeout=10.0)
            try:
                now = time.time()
                conn.execute(
                    "INSERT INTO agent_messages (from_agent, to_agent, message_type, payload, status, created_at) "
                    "VALUES (?, ?, ?, ?, 'pending', ?)",
                    (body.get("from_agent", "dashboard"), body.get("to_agent"), body.get("message_type"),
                     body.get("payload"), now),
                )
                conn.commit()
                self.server.bump_write_epoch()
                self._write_json({"status": "ok"})
            finally:
                safe_close_db(conn)
        except Exception as e:
            logger.warning("_handle_send_message: broad except swallowed: %s", e)
            self._error("Failed to send message", 500)

    def _handle_update_project_state(self) -> None:
        try:
            body = self._read_json_body() or {}
            from infra._lazy_imports import connection_pool, safe_close_db
            conn = connection_pool.get(str(self.server.db_path), timeout=10.0)
            try:
                now = time.time()
                conn.execute(
                    "INSERT OR REPLACE INTO project_state (project_id, key, value, updated_by, updated_at) VALUES (?, ?, ?, ?, ?)",
                    (body.get("project_id"), body.get("key"), body.get("value"), body.get("updated_by", "dashboard"), now),
                )
                conn.commit()
                self.server.bump_write_epoch()
                self._write_json({"status": "ok"})
            finally:
                safe_close_db(conn)
        except Exception as e:
            logger.warning("_handle_update_project_state: broad except swallowed: %s", e)
            self._error("Failed to update project state", 500)

    def _handle_audit_logs(self, query_params: dict) -> None:
        """GET /api/v1/audit/logs — query memory_audit_log via REST (RBAC + tenant-scoped)."""
        t0 = time.monotonic()
        try:
            from infra._lazy_imports import connection_pool, safe_close_db

            principal_id = getattr(self, "_principal_id", None)
            auth_tenant = self._resolve_tenant_id()
            has_perm = (
                self._authorize(principal_id, "read", "ops", str(self.server.db_path), tenant_id=auth_tenant)
                or self._authorize(principal_id, "read", "audit", str(self.server.db_path), tenant_id=auth_tenant)
            )
            if not has_perm:
                self._cp_error(
                    "FORBIDDEN",
                    "Forbidden: audit logs require audit:read or ops:read",
                    403,
                    required_permission="audit:read",
                )
                return

            raw_hours = query_params.get("hours", ["24"])[0]
            raw_limit = query_params.get("limit", ["200"])[0]
            raw_offset = query_params.get("offset", ["0"])[0]
            raw_min_lat = query_params.get("min_latency_ms", [None])[0]
            for raw_num, fname in ((raw_hours, "hours"), (raw_limit, "limit"), (raw_offset, "offset"), (raw_min_lat, "min_latency_ms")):
                if raw_num is None:
                    continue
                if isinstance(raw_num, bool):
                    self._cp_error("INVALID_PARAMS", f"{fname} must be an integer, not boolean", 400, field=fname)
                    return
                if not isinstance(raw_num, int) and (
                    any(ch in str(raw_num) for ch in ("\x00", "\r", "\n"))
                    or str(raw_num).strip().lower() in ("true", "false")
                ):
                    self._cp_error("INVALID_PARAMS", f"Invalid {fname} parameter", 400, field=fname)
                    return
            try:
                hours = int(raw_hours)
                limit = int(raw_limit)
                offset = int(raw_offset)
                min_latency_ms = int(raw_min_lat) if raw_min_lat is not None else None
            except (ValueError, TypeError, IndexError):
                self._cp_error("INVALID_PARAMS", "Invalid hours, limit, offset, or min_latency_ms parameter", 400)
                return
            if hours < 1 or hours > 720:
                self._cp_error("INVALID_PARAMS", "hours must be between 1 and 720", 400, field="hours")
                return
            if limit < 1 or limit > 1000:
                self._cp_error("INVALID_PARAMS", "limit must be between 1 and 1000", 400, field="limit")
                return
            if offset < 0 or offset > _MAX_CURSOR_OFFSET:
                self._cp_error("INVALID_PARAMS", "offset out of range", 400, field="offset")
                return
            if min_latency_ms is not None and min_latency_ms < 0:
                self._cp_error("INVALID_PARAMS", "min_latency_ms must be >= 0", 400, field="min_latency_ms")
                return
            if "cursor" in query_params and query_params["cursor"]:
                try:
                    raw_cur = query_params["cursor"][0]
                    if any(ch in str(raw_cur) for ch in ("\x00", "\r", "\n")):
                        raise ValueError("control chars")
                    offset = _decode_cursor(raw_cur)
                except ValueError as exc:
                    self._cp_error("INVALID_CURSOR", str(exc), 400, field="cursor")
                    return

            allowed_audit_sort = {
                "ts": "ts",
                "tool": "tool",
                "latency_ms": "latency_ms",
                "results_count": "results_count",
                "seq_no": "seq_no",
            }
            sort_res = self._cp_parse_sort(query_params, allowed_audit_sort, default_sort=[("ts", "desc")])
            if sort_res is None:
                return
            sql_order, sort_list = sort_res
            fmt = self._cp_parse_format(query_params)
            if fmt is None:
                return

            tool_filter = query_params.get("tool", [None])[0]
            if tool_filter is not None and any(ch in tool_filter for ch in ("\x00", "\r", "\n")):
                self._cp_error("INVALID_PARAMS", "tool contains disallowed control characters", 400, field="tool")
                return
            errors_only = query_params.get("errors_only", ["false"])[0].lower() == "true"

            conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
            try:
                tenant_id = self._cp_tenant_check(
                    query_params.get("tenant_id", [None])[0],
                    auth_tenant,
                    conn,
                    principal_id or "",
                )
                if tenant_id is None:
                    return
                is_global = self._is_global_rbac_admin(conn, principal_id)
                where = ["ts >= strftime('%s','now') - ?"]
                params: list[Any] = [hours * 3600]
                if not (is_global and query_params.get("tenant_id", [None])[0] is None):
                    where.append("tenant_id = ?")
                    params.append(tenant_id)
                if tool_filter:
                    where.append("tool LIKE ? ESCAPE '\\'")
                    params.append(f"%{self._cp_escape_like(tool_filter)}%")
                if errors_only:
                    where.append("error IS NOT NULL")
                if min_latency_ms is not None:
                    where.append("latency_ms >= ?")
                    params.append(min_latency_ms)
                where_sql = " AND ".join(where)

                existing_cols = {
                    r[1] for r in conn.execute("PRAGMA table_info(memory_audit_log)").fetchall()
                }
                has_chain = all(
                    c in existing_cols
                    for c in ("seq_no", "prev_hash", "entry_hash", "key_id", "args_sha256")
                )
                for s_item in sort_list:
                    sf = s_item["field"]
                    if sf not in existing_cols or (sf == "seq_no" and not has_chain):
                        self._cp_error("INVALID_SORT_FIELD", f"Sort field not available: {sf}", 400, field="sort")
                        return
                total = int(conn.execute(f"SELECT COUNT(*) FROM memory_audit_log WHERE {where_sql}", params).fetchone()[0] or 0)
                if fmt == "csv" and total > 50_000:
                    self._cp_error("EXPORT_LIMIT_EXCEEDED", "CSV export exceeds max 50000 rows", 400)
                    return
                fl, fo = (total, 0) if fmt == "csv" else (limit, offset)

                def _redact_args(raw_args: Any) -> Any:
                    if isinstance(raw_args, str):
                        try:
                            parsed = json.loads(raw_args)
                            return json.dumps(self._cp_redact(parsed), separators=(",", ":"))
                        except (ValueError, TypeError):
                            return self._cp_redact(raw_args)
                    return self._cp_redact(raw_args)

                if has_chain:
                    cur = conn.execute(
                        f"SELECT ts, tool, latency_ms, results_count, error, args, "
                        f"seq_no, prev_hash, entry_hash, key_id, args_sha256 "
                        f"FROM memory_audit_log WHERE {where_sql} "
                        f"ORDER BY {sql_order} LIMIT ? OFFSET ?",
                        (*params, fl, fo),
                    )
                    csv_fields = ["ts", "tool", "latency_ms", "results_count", "error", "seq_no", "prev_hash", "entry_hash", "key_id", "args_sha256"]
                    def _map_chain(r: Any) -> dict[str, Any]:
                        return {
                            "ts": r[0], "tool": r[1], "latency_ms": r[2],
                            "results_count": r[3], "error": r[4], "args": _redact_args(r[5]),
                            "seq_no": r[6], "prev_hash": r[7], "entry_hash": r[8],
                            "key_id": r[9], "args_sha256": r[10],
                        }
                    if fmt == "csv":
                        self._cp_stream_csv_cursor(cur, csv_fields, "audit_logs.csv", row_mapper=_map_chain)
                        return
                    logs = [_map_chain(r) for r in cur.fetchall()]
                else:
                    cur = conn.execute(
                        f"SELECT ts, tool, latency_ms, results_count, error, args "
                        f"FROM memory_audit_log WHERE {where_sql} "
                        f"ORDER BY {sql_order} LIMIT ? OFFSET ?",
                        (*params, fl, fo),
                    )
                    csv_fields = ["ts", "tool", "latency_ms", "results_count", "error", "args"]
                    def _map_plain(r: Any) -> dict[str, Any]:
                        return {
                            "ts": r[0], "tool": r[1], "latency_ms": r[2],
                            "results_count": r[3], "error": r[4], "args": _redact_args(r[5]),
                        }
                    if fmt == "csv":
                        self._cp_stream_csv_cursor(cur, csv_fields, "audit_logs.csv", row_mapper=_map_plain)
                        return
                    logs = [_map_plain(r) for r in cur.fetchall()]
                next_cursor = _encode_cursor(offset + limit) if (offset + len(logs)) < total else None
                self._write_json(
                    {
                        "logs": logs,
                        "count": len(logs),
                        "items": logs,
                        "total": total,
                        "limit": limit,
                        "offset": offset,
                        "next_cursor": next_cursor,
                        "sort": sort_list,
                        "meta": {"tenant_id": tenant_id, "took_ms": round((time.monotonic() - t0) * 1000, 2)},
                    }
                )
            finally:
                safe_close_db(conn)
        except Exception as e:
            logger.warning("_handle_audit_logs: %s", e)
            self._error("Audit query failed", 500)

    def _handle_session_start(self) -> None:
        """POST /api/v1/memories/session/start — start a session."""
        try:
            req = self._read_optional_json_body()
        except ValueError as e:
            self._error(str(e), 413 if "exceeds" in str(e) else 400)
            return
        try:
            from agent_context import temporary_agent_context
            from mcp_surface.mcp_search import memory_session_start

            principal_id = getattr(self, "_principal_id", None)
            tenant_id = self._resolve_tenant_id()
            effective_agent_id = principal_id or os.environ.get("MEMORY_AGENT_ID") or "ami"
            query = req.get("query", "")
            with temporary_agent_context(effective_agent_id, principal_id=principal_id, tenant_id=tenant_id):
                result = memory_session_start(query=query)

            sid = ""
            try:
                from infra.memory_common import get_sessions_dir
                state_file = get_sessions_dir() / ".current_session.json"
                if state_file.exists():
                    state_data = json.loads(state_file.read_text(encoding="utf-8"))
                    sid = str(state_data.get("session_id") or "")
            except Exception:
                pass
            if not sid:
                sid = f"session_{int(time.time() * 1000)}"

            try:
                parsed = json.loads(result) if isinstance(result, str) else result
            except (json.JSONDecodeError, TypeError):
                parsed = {"briefing": str(result)}

            if isinstance(parsed, dict):
                context_text = str(parsed.get("context") or parsed.get("briefing") or "")
                sid = str(parsed.get("session_id") or sid)
            else:
                context_text = str(parsed)

            self.server.bump_write_epoch()
            self._write_json({
                "session_id": sid,
                "context": context_text,
                "active_threads": parsed.get("active_threads", []) if isinstance(parsed, dict) else [],
                "recent_memories": parsed.get("recent_memories", []) if isinstance(parsed, dict) else [],
                "project_facts": parsed.get("project_facts", []) if isinstance(parsed, dict) else [],
            })
        except Exception as e:
            logger.warning("_handle_session_start: %s", e)
            self._error("Session start failed", 500)

    def _handle_session_end(self) -> None:
        """POST /api/v1/memories/session/end — end a session."""
        try:
            req = self._read_optional_json_body()
        except ValueError as e:
            self._error(str(e), 413 if "exceeds" in str(e) else 400)
            return
        try:
            from agent_context import temporary_agent_context
            from mcp_surface.mcp_tools import memory_session_end

            principal_id = getattr(self, "_principal_id", None)
            tenant_id = self._resolve_tenant_id()
            if not self._authorize(principal_id, "write", "memory", str(self.server.db_path), tenant_id=tenant_id):
                self._error("Forbidden: session end requires write authorization", 403)
                return
            effective_agent_id = principal_id or os.environ.get("MEMORY_AGENT_ID") or "ami"
            session_id = req.get("session_id", "")
            summary = req.get("summary", "")
            with temporary_agent_context(effective_agent_id, principal_id=principal_id, tenant_id=tenant_id):
                result = memory_session_end(session_id=session_id, summary=summary)
            try:
                parsed = json.loads(result) if isinstance(result, str) else result
            except (json.JSONDecodeError, TypeError):
                parsed = {"result": str(result)}
            self.server.bump_write_epoch()
            self._write_json({"result": parsed})
        except Exception as e:
            logger.warning("_handle_session_end: %s", e)
            self._error("Session end failed", 500)

    def _handle_supersede_memory(self, note_id: str) -> None:
        """POST /api/v1/memories/{id}/supersede — supersede a memory."""
        try:
            req = self._read_json_body()
        except ValueError as e:
            self._error(str(e), 400)
            return
        try:
            from agent_context import temporary_agent_context
            from mcp_surface.mcp_tools import memory_note

            principal_id = getattr(self, "_principal_id", None)
            tenant_id = self._resolve_tenant_id()
            if not self._authorize(principal_id, "write", "memory", str(self.server.db_path), tenant_id=tenant_id):
                self._error("Forbidden: supersede requires write authorization", 403)
                return

            rationale = req.get("rationale", "")
            title_slug = req.get("title_slug", "")
            content = req.get("content", "")

            if not rationale:
                self._error("rationale is required for supersede", 400)
                return

            effective_agent_id = principal_id or os.environ.get("MEMORY_AGENT_ID") or "ami"
            with temporary_agent_context(effective_agent_id, principal_id=principal_id, tenant_id=tenant_id):
                result = memory_note(
                    note_id=note_id,
                    action="supersede",
                    rationale=rationale,
                    title_slug=title_slug or "",
                    content=content,
                    category=req.get("category", ""),
                    tags=req.get("tags", None),
                )
            try:
                parsed = json.loads(result) if isinstance(result, str) else result
            except (json.JSONDecodeError, TypeError):
                parsed = {"result": str(result)}
            self.server.bump_write_epoch()
            self._write_json({"note_id": note_id, "result": parsed})
        except Exception as e:
            logger.warning("_handle_supersede_memory: %s", e)
            self._error("Supersede failed", 500)

    def _handle_restore_memory(self, note_id: str) -> None:
        """POST /api/v1/memories/{id}/restore — restore a soft-deleted memory."""
        try:
            req = self._read_optional_json_body()
        except ValueError as e:
            self._error(str(e), 413 if "exceeds" in str(e) else 400)
            return
        try:
            from agent_context import temporary_agent_context
            from mcp_surface.mcp_tools import memory_note

            principal_id = getattr(self, "_principal_id", None)
            tenant_id = self._resolve_tenant_id()
            if not self._authorize(principal_id, "write", "memory", str(self.server.db_path), tenant_id=tenant_id):
                self._error("Forbidden: restore requires write authorization", 403)
                return

            rationale = req.get("rationale", "Restored via API")
            effective_agent_id = principal_id or os.environ.get("MEMORY_AGENT_ID") or "ami"
            with temporary_agent_context(effective_agent_id, principal_id=principal_id, tenant_id=tenant_id):
                result = memory_note(
                    note_id=note_id,
                    action="restore",
                    rationale=rationale,
                )
            try:
                parsed = json.loads(result) if isinstance(result, str) else result
            except (json.JSONDecodeError, TypeError):
                parsed = {"result": str(result)}
            self.server.bump_write_epoch()
            self._write_json({"note_id": note_id, "result": parsed})
        except Exception as e:
            logger.warning("_handle_restore_memory: %s", e)
            self._error("Restore failed", 500)

    def _handle_mark_outdated(self, note_id: str) -> None:
        """POST /api/v1/memories/{id}/outdated — mark a memory outdated in metadata."""
        try:
            req = self._read_optional_json_body()
        except ValueError as e:
            self._error(str(e), 413 if "exceeds" in str(e) else 400)
            return
        reason_raw = req.get("reason")
        if reason_raw is not None and not isinstance(reason_raw, str):
            self._error("reason must be a string", 400)
            return
        reason = reason_raw.strip() if isinstance(reason_raw, str) else ""
        try:
            from agent_context import temporary_agent_context
            from infra._lazy_imports import connection_pool, safe_close_db

            principal_id = getattr(self, "_principal_id", None)
            tenant_id = self._resolve_tenant_id()
            if not self._authorize(principal_id, "write", "memory", str(self.server.db_path), tenant_id=tenant_id):
                self._error("Forbidden: marking outdated requires write authorization", 403)
                return

            conn = connection_pool.get(str(self.server.db_path), timeout=5.0, tenant_id=tenant_id)
            try:
                row = conn.execute(
                    "SELECT metadata FROM memories WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                    (note_id, tenant_id),
                ).fetchone()
            finally:
                safe_close_db(conn)
            if row is None:
                self._error(f"Memory not found: {note_id}", 404)
                return
            meta: dict[str, Any] = {}
            if row[0]:
                try:
                    parsed_meta = json.loads(row[0]) if isinstance(row[0], str) else row[0]
                    if isinstance(parsed_meta, dict):
                        meta = parsed_meta
                except (json.JSONDecodeError, TypeError):
                    meta = {}
            updated_at = int(time.time() * 1000)
            meta["outdated"] = True
            meta["outdated_at"] = updated_at
            if reason:
                meta["outdated_reason"] = reason

            effective_agent_id = principal_id or os.environ.get("MEMORY_AGENT_ID") or "ami"
            with temporary_agent_context(effective_agent_id, principal_id=principal_id, tenant_id=tenant_id):
                updated = _srv().MemoryClient(db_path=self.server.db_path).update(
                    note_id,
                    metadata=meta,
                    tenant_id=tenant_id,
                )
            if not updated:
                self._error(f"Memory not found: {note_id}", 404)
                return
            self.server.bump_write_epoch()
            self._write_json({
                "ok": True,
                "id": note_id,
                "note_id": note_id,
                "action": "outdated",
                "outdated": True,
                "updated_at": updated_at,
            })
        except Exception as e:
            logger.warning("_handle_mark_outdated: %s", e)
            self._error("Failed to mark memory outdated", 500)

    def _error(self, message: str, status_code: int) -> None:
        if status_code >= 400:
            logger.warning(
                "api_server error [%d] %s: %s",
                status_code,
                getattr(self, "path", ""),
                message,
            )
        self._write_json({"error": message}, status_code)

    def _cors_headers(self, origin: str) -> list[tuple[str, str]]:
        """Return CORS header tuples for the given origin."""
        if not origin or not _srv()._is_allowed_cors_origin(origin):
            return []
        return [
            (
                "Access-Control-Allow-Headers",
                "Content-Type, Authorization, X-CSRF-Token, X-Tenant-ID, X-Idempotency-Key, If-None-Match, "
                "Content-Encoding, Sec-WebSocket-Protocol, Sec-WebSocket-Key, Sec-WebSocket-Version",
            ),
            ("Access-Control-Expose-Headers", "ETag, Content-Encoding"),
            ("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS"),
            ("Access-Control-Allow-Credentials", "true"),
            ("Access-Control-Allow-Origin", origin),
        ]

    def _is_sensitive_breach_route(self) -> bool:
        """Return True if current request must never be gzip-compressed (BREACH safety)."""
        if getattr(self, "_pending_cookies", None):
            return True
        path = urlparse(getattr(self, "path", "") or "").path.rstrip("/").lower()
        return any(part in path for part in _srv()._BREACH_SENSITIVE_PATH_PARTS)

    def _write_json(
        self,
        data: dict | list,
        status_code: int = 200,
        *,
        allow_gzip: bool = True,
        etag_epoch: int | None = None,
    ) -> None:
        raw_body = json.dumps(data, separators=(",", ":")).encode("utf-8")
        etag: str | None = None
        if etag_epoch is not None and status_code == 200:
            digest = hashlib.sha256(raw_body).hexdigest()[:16]
            etag = f'"{etag_epoch}-{digest}"'
            inm = self.headers.get("If-None-Match", "")
            if inm and _if_none_match_matches(inm, etag):
                self._finalize_connection_policy(304)
                try:
                    self.send_response(304)
                    self.send_header("ETag", etag)
                    self.send_header("Vary", "Origin, Accept-Encoding")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.send_header("X-Frame-Options", "DENY")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Content-Length", "0")
                    origin = self.headers.get("Origin", "")
                    for hdr, val in self._cors_headers(origin):
                        self.send_header(hdr, val)
                    if getattr(self, "close_connection", False):
                        self.send_header("Connection", "close")
                    self.end_headers()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return

        pending_cookies = getattr(self, "_pending_cookies", []) or []
        self._finalize_connection_policy(status_code)
        is_sensitive = self._is_sensitive_breach_route()
        consider_gzip = allow_gzip and not is_sensitive and status_code not in (204, 304)
        payload = raw_body
        use_gzip = False
        if (
            consider_gzip
            and len(raw_body) >= _srv()._GZIP_MIN_BYTES
            and _accepts_gzip(self.headers.get("Accept-Encoding", ""))
        ):
            payload = gzip.compress(raw_body, compresslevel=5)
            use_gzip = True

        try:
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            if use_gzip:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            if consider_gzip:
                self.send_header("Vary", "Origin, Accept-Encoding")
            else:
                self.send_header("Vary", "Origin")
            if etag is not None:
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "no-cache")
            # Flush any queued auth cookies (set after send_response so the status
            # line is emitted first and the response stays well-formed).
            for _ck in pending_cookies:
                self.send_header("Set-Cookie", _ck)
            self._pending_cookies = []
            for _eh, _ev in (getattr(self, "_extra_response_headers", None) or []):
                self.send_header(_eh, _ev)
            self._extra_response_headers = []
            # CORS
            origin = self.headers.get("Origin", "")
            for hdr, val in self._cors_headers(origin):
                self.send_header(hdr, val)
            if getattr(self, "close_connection", False):
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _drain_unread_request_body(self) -> None:
        """Drain bounded unread request body to avoid AF_UNIX RST on 4xx/5xx responses."""
        hdrs = getattr(self, "headers", None)
        if hdrs is None:
            return
        if hdrs.get("Transfer-Encoding") or hdrs.get("Expect"):
            self.close_connection = True
            return
        raw_cl = hdrs.get("Content-Length")
        if raw_cl is None:
            return
        try:
            cl = int(raw_cl)
        except (ValueError, TypeError):
            self.close_connection = True
            return
        if cl < 0 or cl > 65536:
            self.close_connection = True
            return
        if cl <= 0:
            return
        # RFC 9112 §9.6: drain bounded unread request body even when
        # close_connection is True so AF_UNIX clients do not hit
        # BrokenPipeError/RST before reading a 4xx/5xx response.
        conn = getattr(self, "connection", None)
        orig_timeout = None
        has_timeout = False
        try:
            if conn is not None and hasattr(conn, "gettimeout") and hasattr(conn, "settimeout"):
                orig_timeout = conn.gettimeout()
                has_timeout = True
                conn.settimeout(0.5 if orig_timeout is None else min(orig_timeout, 0.5))
            remaining = cl
            while remaining > 0:
                chunk = self.rfile.read(remaining)
                if not chunk:
                    break
                remaining -= len(chunk)
            self._body_consumed = remaining == 0
            if remaining != 0:
                self.close_connection = True
        except Exception:
            self.close_connection = True
        finally:
            if has_timeout and conn is not None:
                try:
                    conn.settimeout(orig_timeout)
                except Exception:
                    pass

    def _read_raw_body(self, max_bytes: int | None = None) -> bytes:
        if max_bytes is None:
            max_bytes = _srv()._MAX_REQUEST_BODY_BYTES
        if self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            raise ValueError("Transfer-Encoding is not supported")
        raw_cl = self.headers.get("Content-Length")
        if raw_cl is None:
            self._body_consumed = True
            return b""
        try:
            length = int(raw_cl)
        except (ValueError, TypeError) as exc:
            self.close_connection = True
            raise ValueError("invalid Content-Length") from exc
        if length < 0:
            self.close_connection = True
            raise ValueError("invalid Content-Length")
        if length > max_bytes:
            self.close_connection = True
            if max_bytes % (1024 * 1024) == 0:
                limit_label = f"{max_bytes // (1024 * 1024)} MiB"
            elif max_bytes % 1024 == 0:
                limit_label = f"{max_bytes // 1024} KiB"
            else:
                limit_label = f"{max_bytes} bytes"
            raise ValueError(f"request body exceeds {limit_label} limit")
        if length == 0:
            self._body_consumed = True
            return b""
        body = self.rfile.read(length)
        self._body_consumed = True
        if len(body) < length:
            self.close_connection = True
            raise ValueError("incomplete request body")
        return body

    def _read_json_body(self) -> Any:
        body = self._read_raw_body()
        if not body:
            raise ValueError("empty request body")
        content_encoding = self.headers.get("Content-Encoding", "").strip().lower()
        if content_encoding in ("gzip", "x-gzip"):
            try:
                _max_body = _srv()._MAX_REQUEST_BODY_BYTES
                decomp = zlib.decompressobj(wbits=16 + zlib.MAX_WBITS)
                decompressed = decomp.decompress(body, _max_body + 1)
                if len(decompressed) > _max_body or decomp.unconsumed_tail:
                    raise ValueError("decompressed request body exceeds 10 MiB limit")
                tail = decomp.flush()
                if len(decompressed) + len(tail) > _max_body:
                    raise ValueError("decompressed request body exceeds 10 MiB limit")
                if not decomp.eof:
                    raise ValueError("truncated gzip body")
                body = decompressed + tail
            except zlib.error as exc:
                raise ValueError(f"invalid gzip body: {exc}") from exc
        try:
            return json.loads(body.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ValueError(f"invalid JSON: {exc}") from exc

    def _read_optional_json_body(self) -> dict[str, Any]:
        if self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            raise ValueError("Transfer-Encoding is not supported")
        raw_cl = self.headers.get("Content-Length")
        if raw_cl is None:
            return {}
        try:
            length = int(raw_cl)
        except (ValueError, TypeError) as exc:
            self.close_connection = True
            raise ValueError("invalid Content-Length") from exc
        if length < 0:
            self.close_connection = True
            raise ValueError("invalid Content-Length")
        if length == 0:
            self._body_consumed = True
            return {}
        parsed = self._read_json_body()
        if not isinstance(parsed, dict):
            raise ValueError("request body must be a JSON object")
        return parsed
