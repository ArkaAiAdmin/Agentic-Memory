"""REST API client for agentic-memory dashboard.

Thin wrapper around infra/api_server.py and Wave 4 typed control-plane endpoints.
Replaces direct conn.execute() calls with validated HTTP calls.
"""
from __future__ import annotations

import logging
import math
import os
import re
import sqlite3
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

import requests

logger = logging.getLogger(__name__)

_DEFAULT_BASE = "http://127.0.0.1:9879"

# Timeouts (seconds) replacing legacy 0.5s limit.
_TIMEOUT_READ = 10.0
_TIMEOUT_OPS = 30.0
_TIMEOUT_EXPORT = 60.0

_MAX_LIMIT = 250
_MAX_EMBEDDINGS_LIMIT = 500
_MAX_OFFSET = 100_000
_MAX_ID_LEN = 512

_VALID_FEEDBACK_SIGNALS = frozenset({"helpful", "irrelevant", "dismiss"})
_VALID_FORMATS = frozenset({"json", "csv"})
_VALID_ACL_EFFECTS = frozenset({"allow", "deny"})
_VALID_TIERS = frozenset({"hot", "warm", "cold", "archive"})
_SAFE_TABLE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CTRL_CHARS_RE = re.compile(r"[\x00\r\n]")


# ── Local input validation & URL-encoding helpers ─────────────────────────

def _reject_ctrl(value: str, name: str) -> None:
    if _CTRL_CHARS_RE.search(value):
        raise ValueError(f"{name} must not contain null bytes or newlines")


def _require_nonblank_str(value: Any, name: str, *, max_len: int = _MAX_ID_LEN) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string, got {type(value).__name__}")
    _reject_ctrl(value, name)
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{name} must not be blank")
    if len(stripped) > max_len:
        raise ValueError(f"{name} exceeds max length ({max_len})")
    return stripped


def _optional_str(value: Any, name: str, *, max_len: int = _MAX_ID_LEN) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string or None, got {type(value).__name__}")
    _reject_ctrl(value, name)
    if len(value) > max_len:
        raise ValueError(f"{name} exceeds max length ({max_len})")
    return value


def _validate_int(
    value: Any,
    name: str,
    *,
    min_value: int | None = None,
    max_value: int | None = None,
    clamp: bool = False,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an int (not bool), got {type(value).__name__}")
    if clamp:
        if min_value is not None and value < min_value:
            return min_value
        if max_value is not None and value > max_value:
            return max_value
        return value
    if min_value is not None and value < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {value}")
    if max_value is not None and value > max_value:
        raise ValueError(f"{name} must be <= {max_value}, got {value}")
    return value


def _validate_float(
    value: Any,
    name: str,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number (not bool), got {type(value).__name__}")
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"{name} must be finite")
    if min_value is not None and fval < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {fval}")
    if max_value is not None and fval > max_value:
        raise ValueError(f"{name} must be <= {max_value}, got {fval}")
    return fval


def _validate_enum(value: Any, name: str, allowed: frozenset[str]) -> str:
    s = _require_nonblank_str(value, name, max_len=64).lower()
    if s not in allowed:
        raise ValueError(f"{name} must be one of {sorted(allowed)}, got {s!r}")
    return s


def _validate_pagination(
    limit: int,
    offset: int,
    *,
    max_limit: int = _MAX_LIMIT,
) -> tuple[int, int]:
    clamped_limit = _validate_int(limit, "limit", min_value=1, max_value=max_limit, clamp=True)
    checked_offset = _validate_int(offset, "offset", min_value=0, max_value=_MAX_OFFSET)
    return clamped_limit, checked_offset


def _encode_segment(value: Any, name: str) -> str:
    if isinstance(value, bool):
        raise ValueError(f"{name} must not be a bool")
    if isinstance(value, int):
        raw = str(value)
    else:
        raw = _require_nonblank_str(value, name)
    return quote(raw, safe="")


def _encode_note_id(note_id: Any) -> str:
    raw = _require_nonblank_str(note_id, "note_id", max_len=1024)
    segments = raw.split("/")
    encoded: list[str] = []
    for seg in segments:
        if not seg or seg in (".", ".."):
            raise ValueError(f"invalid note_id path segment: {note_id!r}")
        encoded.append(quote(seg, safe=""))
    return "/".join(encoded)


def _build_query_string(params: dict[str, Any] | None) -> str:
    if not params:
        return ""
    clean: dict[str, Any] = {}
    for k, v in params.items():
        if v is None:
            continue
        if isinstance(v, str):
            _reject_ctrl(v, str(k))
        elif isinstance(v, bool):
            v = "true" if v else "false"
        clean[k] = v
    return urlencode(clean)


def resolve_api_token(memory_dir: str | None = None) -> str:
    """Resolve the configured REST API token for dashboard auto-login.

    Resolution order:
      1. ``MEMORY_API_TOKEN`` env var (explicit, wins).
      2. ``<memory_dir>/.api_token`` file (persisted at server start, mode 0600).
      3. Empty string (no token configured).

    The file path defaults to the resolved dashboard DB's parent directory,
    falling back to ``~/.config/agentic-memory/memory``.
    """
    env_token = os.environ.get("MEMORY_API_TOKEN", "").strip()
    if env_token:
        return env_token
    if memory_dir is None:
        from infra.infrastructure import resolve_active_memory_dir
        memory_dir = os.environ.get(
            "MEMORY_DIR", str(resolve_active_memory_dir())
        )
    token_file = Path(memory_dir) / ".api_token"
    try:
        return token_file.read_text().strip()
    except OSError:
        return ""


class ApiClient:
    """Thin wrapper around infra/api_server.py REST API."""

    def __init__(self, base_url: str = _DEFAULT_BASE, token: str = ""):
        self.base_url = base_url.rstrip("/")
        self._token = token
        self._session = requests.Session()
        self._session.headers.update({"Content-Type": "application/json"})
        if token:
            self._session.headers.update({"Authorization": f"Bearer {token}"})

    # ── Low-level ─────────────────────────────────────────────────────────

    def _url(self, path: str, params: dict[str, Any] | None = None) -> str:
        base = f"{self.base_url}/{path.lstrip('/')}"
        qs = _build_query_string(params)
        return f"{base}?{qs}" if qs else base

    def _clear_credentials(self) -> None:
        self._session.headers.pop("Authorization", None)
        self._token = ""
        try:
            for cookie in list(self._session.cookies):
                if cookie.name == "am_token":
                    self._session.cookies.clear(cookie.domain, cookie.path, cookie.name)
        except Exception:
            self._session.cookies.clear()

    def _get(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = _TIMEOUT_READ,
        raw_text: bool = False,
    ) -> Any:
        r = self._session.get(self._url(path, params), timeout=timeout)
        r.raise_for_status()
        if raw_text:
            return r.text
        return r.json()

    def _post(
        self,
        path: str,
        data: dict[str, Any] | None = None,
        *,
        timeout: float = _TIMEOUT_OPS,
    ) -> Any:
        r = self._session.post(self._url(path), json=data, timeout=timeout)
        r.raise_for_status()
        return r.json()

    def _put(
        self,
        path: str,
        data: dict[str, Any] | None = None,
        *,
        timeout: float = _TIMEOUT_OPS,
    ) -> Any:
        r = self._session.put(self._url(path), json=data, timeout=timeout)
        r.raise_for_status()
        return r.json()

    def _patch(
        self,
        path: str,
        data: dict[str, Any] | None = None,
        *,
        timeout: float = _TIMEOUT_OPS,
    ) -> Any:
        r = self._session.patch(self._url(path), json=data, timeout=timeout)
        r.raise_for_status()
        return r.json()

    def _delete(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = _TIMEOUT_OPS,
    ) -> Any:
        r = self._session.delete(self._url(path, params), timeout=timeout)
        r.raise_for_status()
        return r.json()

    # ── Auth (Phase 2: dashboard identity layer) ───────────────────────────

    def login(self, token: str) -> dict:
        """Exchange an API token for a JWT session cookie.

        Clears any prior Authorization header so subsequent calls use the
        session cookie exclusively without stale credential leakage.
        """
        clean_token = _require_nonblank_str(token, "token", max_len=4096)
        self._session.headers.pop("Authorization", None)
        self._token = ""
        r = self._session.post(
            self._url("/api/v1/auth/login"),
            json={"token": clean_token},
            timeout=_TIMEOUT_OPS,
        )
        r.raise_for_status()
        return r.json()

    def logout(self) -> dict:
        """Clear the session cookie and any Authorization header."""
        try:
            r = self._session.post(
                self._url("/api/v1/auth/logout"),
                json={},
                timeout=_TIMEOUT_OPS,
            )
            r.raise_for_status()
            return r.json()
        finally:
            self._clear_credentials()

    @property
    def authenticated(self) -> bool:
        """True if a session cookie is currently held."""
        return bool(self._session.cookies.get("am_token"))

    # ── Health & Observability ────────────────────────────────────────────

    def health(self) -> dict:
        return self._get("/health")

    def observability_summary(self) -> dict:
        """GET /api/v1/observability/summary — corpus & subsystem SLIs."""
        return self._get("/api/v1/observability/summary", timeout=_TIMEOUT_READ)

    def schema_tables(self, names: list[str] | tuple[str, ...] | None = None) -> dict:
        """GET /api/v1/schema/tables — check allowlisted table existence."""
        params: dict[str, Any] = {}
        if names is not None:
            validated: list[str] = []
            for raw in names:
                tname = _require_nonblank_str(raw, "table_name", max_len=128)
                if not _SAFE_TABLE_RE.match(tname):
                    raise ValueError(f"invalid table name: {tname!r}")
                validated.append(tname)
            if validated:
                params["names"] = ",".join(validated)
        return self._get("/api/v1/schema/tables", params=params or None, timeout=_TIMEOUT_READ)

    # ── Memories ──────────────────────────────────────────────────────────

    def list_memories(
        self, limit: int = 50, offset: int = 0
    ) -> list[dict]:
        limit, offset = _validate_pagination(limit, offset)
        try:
            result = self._get("/api/v1/memories", params={"limit": limit, "offset": offset})
            return result.get("memories", result.get("items", []))
        except Exception as exc:
            _classified = _classify(exc)
            if isinstance(_classified, _AuthError):
                raise _classified
            if _local_fallback_allowed():
                q_res = self.query(
                    "SELECT * FROM memories WHERE deleted_at IS NULL ORDER BY created_at DESC LIMIT ? OFFSET ?",
                    [limit, offset],
                )
                return q_res.get("results", [])
            raise

    def get_memory(self, note_id: str) -> dict:
        encoded = _encode_note_id(note_id)
        try:
            return self._get(f"/api/v1/memories/{encoded}")
        except Exception as exc:
            _classified = _classify(exc)
            if isinstance(_classified, _AuthError):
                raise _classified
            if _local_fallback_allowed():
                q_res = self.query("SELECT * FROM memories WHERE id = ?", [note_id])
                rows = q_res.get("results", [])
                return rows[0] if rows else {}
            raise

    def create_memory(
        self,
        content: str,
        category: str = "sdk",
        tags: list[str] | None = None,
        pinned: bool = False,
        is_global: bool = False,
        importance: int | None = None,
        tier: str | None = None,
        data_subject_sub: str | None = None,
    ) -> dict:
        if not isinstance(content, str) or not content.strip():
            raise ValueError("content must be a non-blank string")
        clean_category = _require_nonblank_str(category, "category", max_len=128)
        if not isinstance(pinned, bool):
            raise ValueError("pinned must be a bool")
        if not isinstance(is_global, bool):
            raise ValueError("is_global must be a bool")
        data: dict[str, Any] = {
            "content": content,
            "category": clean_category,
            "pinned": pinned,
            "is_global": is_global,
        }
        if tags:
            data["tags"] = tags
        if importance is not None:
            data["importance"] = _validate_int(importance, "importance", min_value=1, max_value=5)
        if tier is not None:
            data["tier"] = _validate_enum(tier, "tier", _VALID_TIERS)
        if data_subject_sub is not None:
            data["data_subject_sub"] = _require_nonblank_str(
                data_subject_sub, "data_subject_sub", max_len=256
            )
        return self._post("/api/v1/memories", data=data)

    def delete_memory(self, note_id: str) -> dict:
        encoded = _encode_note_id(note_id)
        return self._delete(f"/api/v1/memories/{encoded}")

    def update_memory(
        self,
        note_id: str,
        content: str | None = None,
        category: str | None = None,
        tags: list[str] | None = None,
        pinned: bool | None = None,
        is_global: bool | None = None,
        importance: int | None = None,
        tier: str | None = None,
        title_slug: str | None = None,
        data_subject_sub: str | None = None,
    ) -> dict:
        """Update an existing memory via PUT /api/v1/memories/{id}."""
        encoded = _encode_note_id(note_id)
        data: dict[str, Any] = {}
        if content is not None:
            data["content"] = content
        if category is not None:
            data["category"] = _require_nonblank_str(category, "category", max_len=128)
        if tags is not None:
            data["tags"] = tags
        if pinned is not None:
            if not isinstance(pinned, bool):
                raise ValueError("pinned must be a bool")
            data["pinned"] = pinned
        if is_global is not None:
            if not isinstance(is_global, bool):
                raise ValueError("is_global must be a bool")
            data["is_global"] = is_global
        if importance is not None:
            data["importance"] = _validate_int(importance, "importance", min_value=1, max_value=5)
        if tier is not None:
            data["tier"] = _validate_enum(tier, "tier", _VALID_TIERS)
        if title_slug is not None:
            data["title_slug"] = _require_nonblank_str(title_slug, "title_slug", max_len=256)
        if data_subject_sub is not None:
            data["data_subject_sub"] = _require_nonblank_str(
                data_subject_sub, "data_subject_sub", max_len=256
            )
        if not data:
            raise ValueError("At least one field must be provided to update")
        return self._put(f"/api/v1/memories/{encoded}", data=data)

    def memory_feedback(
        self,
        note_id: str,
        signal: str,
        query: str | None = None,
    ) -> dict:
        """POST /api/v1/memories/{id}/feedback — record tenant-scoped CTR feedback."""
        encoded = _encode_note_id(note_id)
        clean_signal = _validate_enum(signal, "signal", _VALID_FEEDBACK_SIGNALS)
        body: dict[str, Any] = {"signal": clean_signal}
        if query is not None:
            body["query"] = _optional_str(query, "query", max_len=1024)
        return self._post(f"/api/v1/memories/{encoded}/feedback", data=body)

    def memories_quality(
        self,
        limit: int = 50,
        offset: int = 0,
        sort: str | None = None,
        min_age_days: int | None = None,
    ) -> dict:
        """GET /api/v1/memories/quality — staleness buckets & near-dup candidates."""
        limit, offset = _validate_pagination(limit, offset)
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if sort is not None:
            params["sort"] = _require_nonblank_str(sort, "sort", max_len=64)
        if min_age_days is not None:
            params["min_age_days"] = _validate_int(min_age_days, "min_age_days", min_value=0, max_value=36500)
        return self._get("/api/v1/memories/quality", params=params, timeout=_TIMEOUT_READ)

    def merge_memories(
        self,
        keep_id: str,
        merge_ids: list[str],
        confirm: bool = True,
    ) -> dict:
        """POST /api/v1/memories/merge — atomic saga merge of duplicate memories."""
        clean_keep = _require_nonblank_str(keep_id, "keep_id", max_len=1024)
        if not isinstance(merge_ids, list) or not merge_ids:
            raise ValueError("merge_ids must be a non-empty list")
        clean_merges = [_require_nonblank_str(mid, "merge_id", max_len=1024) for mid in merge_ids]
        if not isinstance(confirm, bool):
            raise ValueError("confirm must be a bool")
        return self._post(
            "/api/v1/memories/merge",
            data={"keep_id": clean_keep, "merge_ids": clean_merges, "confirm": confirm},
        )

    def search_memories(
        self,
        query: str,
        limit: int = 10,
        rerank: bool = True,
        tags: list[str] | None = None,
    ) -> list[dict]:
        clean_query = _require_nonblank_str(query, "query", max_len=4096)
        limit = _validate_int(limit, "limit", min_value=1, max_value=_MAX_LIMIT, clamp=True)
        if not isinstance(rerank, bool):
            raise ValueError("rerank must be a bool")
        data: dict[str, Any] = {"query": clean_query, "limit": limit, "rerank": rerank}
        if tags:
            data["tags"] = tags
        try:
            result = self._post("/api/v1/memories/search", data=data)
            return result.get("results", [])
        except Exception as exc:
            _classified = _classify(exc)
            if isinstance(_classified, _AuthError):
                raise _classified
            if _local_fallback_allowed():
                q_res = self.query(
                    "SELECT * FROM memories WHERE content LIKE ? AND deleted_at IS NULL LIMIT ?",
                    [f"%{clean_query}%", limit],
                )
                return q_res.get("results", [])
            raise

    def clear_memories(self) -> dict:
        return self._post("/api/v1/memories/clear")

    # ── Stats ─────────────────────────────────────────────────────────────

    def stats(self) -> dict:
        try:
            return self._get("/api/v1/memories/stats")
        except Exception as exc:
            _classified = _classify(exc)
            if isinstance(_classified, _AuthError):
                raise _classified
            if _local_fallback_allowed():
                return {
                    "total_memories": _try_count_api("memories"),
                    "entities": _try_count_api("kg_entities"),
                    "facts": _try_count_api("kg_facts"),
                    "edges": _try_count_api("kg_edges"),
                }
            raise

    # ── Knowledge Graph ───────────────────────────────────────────────────

    def kg_nodes(self, limit: int = 100) -> list[dict]:
        limit = _validate_int(limit, "limit", min_value=1, max_value=_MAX_LIMIT, clamp=True)
        try:
            result = self._get("/api/v1/kg/nodes", params={"limit": limit})
            return result.get("nodes", [])
        except Exception as exc:
            _classified = _classify(exc)
            if isinstance(_classified, _AuthError):
                raise _classified
            if _local_fallback_allowed():
                res = self.query("SELECT * FROM kg_entities LIMIT ?", [limit])
                return res.get("results", [])
            raise

    def kg_edges(self, limit: int = 100) -> list[dict]:
        limit = _validate_int(limit, "limit", min_value=1, max_value=_MAX_LIMIT, clamp=True)
        try:
            result = self._get("/api/v1/kg/edges", params={"limit": limit})
            return result.get("edges", [])
        except Exception as exc:
            _classified = _classify(exc)
            if isinstance(_classified, _AuthError):
                raise _classified
            if _local_fallback_allowed():
                res = self.query("SELECT * FROM kg_edges LIMIT ?", [limit])
                return res.get("results", [])
            raise

    def kg_facts(
        self,
        q: str = "",
        predicate: str = "",
        min_confidence: float | None = None,
        since: str | None = None,
        until: str | None = None,
        sort: str | None = None,
        limit: int = 50,
        offset: int = 0,
        fmt: str = "json",
    ) -> dict:
        """GET /api/v1/kg/facts — paginated temporal facts."""
        limit, offset = _validate_pagination(limit, offset)
        clean_fmt = _validate_enum(fmt, "format", _VALID_FORMATS)
        params: dict[str, Any] = {"limit": limit, "offset": offset, "format": clean_fmt}
        if q:
            params["q"] = _optional_str(q, "q")
        if predicate:
            params["predicate"] = _optional_str(predicate, "predicate")
        if min_confidence is not None:
            params["min_confidence"] = _validate_float(
                min_confidence, "min_confidence", min_value=0.0, max_value=1.0
            )
        if since is not None:
            params["since"] = _require_nonblank_str(since, "since", max_len=64)
        if until is not None:
            params["until"] = _require_nonblank_str(until, "until", max_len=64)
        if sort is not None:
            params["sort"] = _require_nonblank_str(sort, "sort", max_len=64)
        timeout = _TIMEOUT_EXPORT if clean_fmt == "csv" else _TIMEOUT_READ
        return self._get("/api/v1/kg/facts", params=params, timeout=timeout, raw_text=(clean_fmt == "csv"))

    def kg_embeddings_2d(self, category: str = "", limit: int = 200) -> dict:
        """GET /api/v1/kg/embeddings-2d — server-computed 2D coordinates."""
        limit = _validate_int(limit, "limit", min_value=1, max_value=_MAX_EMBEDDINGS_LIMIT, clamp=True)
        params: dict[str, Any] = {"limit": limit}
        if category:
            params["category"] = _require_nonblank_str(category, "category", max_len=128)
        return self._get("/api/v1/kg/embeddings-2d", params=params, timeout=_TIMEOUT_READ)

    # ── Maintenance ───────────────────────────────────────────────────────

    def rebuild_index(self) -> dict:
        return self._post("/api/v1/maintenance/rebuild")

    def compact(self) -> dict:
        return self._post("/api/v1/maintenance/compact")

    def integrity_check(self) -> dict:
        return self._post("/api/v1/maintenance/integrity")

    # ── Query (legacy deprecated read-only shim) ──────────────────────────

    def query(self, sql: str, params: list | None = None) -> dict:
        if not isinstance(sql, str) or not sql.strip():
            raise ValueError("sql must be a non-blank string")
        clean_params = params or []
        for p in clean_params:
            if isinstance(p, bool):
                raise ValueError("query params must not contain raw Python bool")
        try:
            return self._post(
                "/api/v1/query",
                data={"sql": sql, "params": clean_params},
                timeout=_TIMEOUT_READ,
            )
        except Exception as exc:
            _classified = _classify(exc)
            if isinstance(_classified, _AuthError):
                raise _classified
            if _local_fallback_allowed():
                conn = _get_db()
                try:
                    conn.row_factory = sqlite3.Row
                    cur = conn.execute(sql, clean_params)
                    rows = cur.fetchall()
                    return {"results": [dict(r) for r in rows]}
                except Exception as db_exc:
                    logger.warning("Local SQLite query fallback failed: %s", db_exc)
                    return {"results": []}
                finally:
                    conn.close()
            raise

    # ── Categories ─────────────────────────────────────────────────────────

    def categories(self) -> list[str]:
        try:
            result = self._get("/api/v1/memories/categories")
            return result.get("categories", [])
        except Exception as exc:
            _classified = _classify(exc)
            if isinstance(_classified, _AuthError):
                raise _classified
            if _local_fallback_allowed():
                return _list_column("memories", "category")
            raise

    # ── RBAC ───────────────────────────────────────────────────────────────

    def rbac_init(self) -> dict:
        return self._post("/api/v1/rbac/init")

    def rbac_principals(
        self,
        q: str = "",
        kind: str = "",
        tenant_id: str | None = None,
        sort: str | None = None,
        limit: int = 50,
        offset: int = 0,
        fmt: str = "json",
    ) -> dict:
        """GET /api/v1/rbac/principals."""
        limit, offset = _validate_pagination(limit, offset)
        clean_fmt = _validate_enum(fmt, "format", _VALID_FORMATS)
        params: dict[str, Any] = {"limit": limit, "offset": offset, "format": clean_fmt}
        if q:
            params["q"] = _optional_str(q, "q")
        if kind:
            params["kind"] = _require_nonblank_str(kind, "kind", max_len=64)
        if tenant_id is not None:
            params["tenant_id"] = _require_nonblank_str(tenant_id, "tenant_id", max_len=128)
        if sort is not None:
            params["sort"] = _require_nonblank_str(sort, "sort", max_len=64)
        timeout = _TIMEOUT_EXPORT if clean_fmt == "csv" else _TIMEOUT_READ
        return self._get("/api/v1/rbac/principals", params=params, timeout=timeout, raw_text=(clean_fmt == "csv"))

    def rbac_roles(
        self,
        q: str = "",
        sort: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict:
        """GET /api/v1/rbac/roles."""
        limit, offset = _validate_pagination(limit, offset)
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if q:
            params["q"] = _optional_str(q, "q")
        if sort is not None:
            params["sort"] = _require_nonblank_str(sort, "sort", max_len=64)
        return self._get("/api/v1/rbac/roles", params=params, timeout=_TIMEOUT_READ)

    def rbac_policies(
        self,
        role_id: str = "",
        action: str = "",
        resource: str = "",
        effect: str = "",
        sort: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict:
        """GET /api/v1/rbac/policies."""
        limit, offset = _validate_pagination(limit, offset)
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if role_id:
            params["role_id"] = _require_nonblank_str(role_id, "role_id", max_len=128)
        if action:
            params["action"] = _require_nonblank_str(action, "action", max_len=64)
        if resource:
            params["resource"] = _require_nonblank_str(resource, "resource", max_len=128)
        if effect:
            params["effect"] = _validate_enum(effect, "effect", _VALID_ACL_EFFECTS)
        if sort is not None:
            params["sort"] = _require_nonblank_str(sort, "sort", max_len=64)
        return self._get("/api/v1/rbac/policies", params=params, timeout=_TIMEOUT_READ)

    def rbac_bindings(
        self,
        principal_id: str = "",
        role_id: str = "",
        sort: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict:
        """GET /api/v1/rbac/bindings."""
        limit, offset = _validate_pagination(limit, offset)
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if principal_id:
            params["principal_id"] = _require_nonblank_str(principal_id, "principal_id", max_len=128)
        if role_id:
            params["role_id"] = _require_nonblank_str(role_id, "role_id", max_len=128)
        if sort is not None:
            params["sort"] = _require_nonblank_str(sort, "sort", max_len=64)
        return self._get("/api/v1/rbac/bindings", params=params, timeout=_TIMEOUT_READ)

    def rbac_matrix(self, principal_id: str | None = None) -> dict:
        """GET /api/v1/rbac/matrix — effective permissions matrix."""
        params: dict[str, Any] = {}
        if principal_id is not None:
            params["principal_id"] = _require_nonblank_str(principal_id, "principal_id", max_len=128)
        return self._get("/api/v1/rbac/matrix", params=params or None, timeout=_TIMEOUT_READ)

    def rbac_create_principal(
        self,
        pid: str,
        kind: str = "agent",
        display_name: str = "",
        tenant_id: str = "default",
    ) -> dict:
        clean_pid = _require_nonblank_str(pid, "pid", max_len=128)
        clean_kind = _require_nonblank_str(kind, "kind", max_len=64)
        clean_tenant = _require_nonblank_str(tenant_id, "tenant_id", max_len=128)
        clean_display = _optional_str(display_name or clean_pid, "display_name", max_len=256)
        return self._post(
            "/api/v1/rbac/principals",
            data={
                "id": clean_pid,
                "kind": clean_kind,
                "display_name": clean_display,
                "tenant_id": clean_tenant,
            },
        )

    def rbac_create_role(
        self,
        rid: str,
        description: str = "",
        tenant_id: str = "default",
        name: str | None = None,
    ) -> dict:
        clean_rid = _require_nonblank_str(rid, "rid", max_len=128)
        clean_tenant = _require_nonblank_str(tenant_id, "tenant_id", max_len=128)
        clean_name = _require_nonblank_str(name if name is not None else clean_rid, "name", max_len=128)
        clean_desc = _optional_str(description, "description", max_len=512) or ""
        return self._post(
            "/api/v1/rbac/roles",
            data={
                "id": clean_rid,
                "name": clean_name,
                "description": clean_desc,
                "tenant_id": clean_tenant,
            },
        )

    def rbac_grant(self, principal_id: str, role_id: str) -> dict:
        return self._post(
            "/api/v1/rbac/bindings",
            data={
                "principal_id": _require_nonblank_str(principal_id, "principal_id", max_len=128),
                "role_id": _require_nonblank_str(role_id, "role_id", max_len=128),
            },
        )

    def rbac_revoke(self, principal_id: str, role_id: str) -> dict:
        return self._delete(
            "/api/v1/rbac/bindings",
            params={
                "principal_id": _require_nonblank_str(principal_id, "principal_id", max_len=128),
                "role_id": _require_nonblank_str(role_id, "role_id", max_len=128),
            },
        )

    # ── ACL ────────────────────────────────────────────────────────────────

    def acl_rules(
        self,
        principal_id: str = "",
        resource_id: str = "",
        action: str = "",
        effect: str = "",
        sort: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict:
        """GET /api/v1/acl/rules — paginated ACL overrides."""
        limit, offset = _validate_pagination(limit, offset)
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if principal_id:
            params["principal_id"] = _require_nonblank_str(principal_id, "principal_id", max_len=128)
        if resource_id:
            params["resource_id"] = _require_nonblank_str(resource_id, "resource_id", max_len=256)
        if action:
            params["action"] = _require_nonblank_str(action, "action", max_len=64)
        if effect:
            params["effect"] = _validate_enum(effect, "effect", _VALID_ACL_EFFECTS)
        if sort is not None:
            params["sort"] = _require_nonblank_str(sort, "sort", max_len=64)
        return self._get("/api/v1/acl/rules", params=params, timeout=_TIMEOUT_READ)

    def acl_add_rule(
        self,
        principal_id: str,
        resource_id: str,
        action: str,
        effect: str = "allow",
    ) -> dict:
        return self._post(
            "/api/v1/acl/rules",
            data={
                "principal_id": _require_nonblank_str(principal_id, "principal_id", max_len=128),
                "resource_id": _require_nonblank_str(resource_id, "resource_id", max_len=256),
                "action": _require_nonblank_str(action, "action", max_len=64),
                "effect": _validate_enum(effect, "effect", _VALID_ACL_EFFECTS),
            },
        )

    def acl_delete_rule(self, principal_id: str, resource_id: str, action: str) -> dict:
        return self._delete(
            "/api/v1/acl/rules",
            params={
                "principal_id": _require_nonblank_str(principal_id, "principal_id", max_len=128),
                "resource_id": _require_nonblank_str(resource_id, "resource_id", max_len=256),
                "action": _require_nonblank_str(action, "action", max_len=64),
            },
        )

    # ── GDPR & Compliance ──────────────────────────────────────────────────

    def gdpr_subjects(
        self,
        q: str = "",
        limit: int = 50,
        offset: int = 0,
        sort: str | None = None,
    ) -> dict:
        """GET /api/v1/compliance/gdpr/subjects."""
        limit, offset = _validate_pagination(limit, offset)
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if q:
            params["q"] = _optional_str(q, "q")
        if sort is not None:
            params["sort"] = _require_nonblank_str(sort, "sort", max_len=64)
        return self._get("/api/v1/compliance/gdpr/subjects", params=params, timeout=_TIMEOUT_EXPORT)

    def gdpr_requests(self, limit: int = 20, offset: int = 0) -> dict:
        """GET /api/v1/compliance/gdpr/requests."""
        limit, offset = _validate_pagination(limit, offset)
        return self._get(
            "/api/v1/compliance/gdpr/requests",
            params={"limit": limit, "offset": offset},
            timeout=_TIMEOUT_READ,
        )

    def gdpr_export(self, data_subject_sub: str) -> dict:
        """POST /api/v1/compliance/gdpr/export."""
        clean_sub = _require_nonblank_str(data_subject_sub, "data_subject_sub", max_len=256)
        return self._post(
            "/api/v1/compliance/gdpr/export",
            data={"data_subject_sub": clean_sub},
            timeout=_TIMEOUT_EXPORT,
        )

    def gdpr_erase(self, data_subject_sub: str) -> dict:
        clean_sub = _require_nonblank_str(data_subject_sub, "data_subject_sub", max_len=256)
        return self._post(
            "/api/v1/compliance/gdpr/erase",
            data={"data_subject_sub": clean_sub},
            timeout=_TIMEOUT_EXPORT,
        )

    def compliance_drift(self) -> dict:
        """GET /api/v1/compliance/drift — live config drift report."""
        return self._get("/api/v1/compliance/drift", timeout=_TIMEOUT_READ)

    def compliance_policy_hash(self) -> dict:
        """GET /api/v1/compliance/policy-hash — fleet policy-hash status."""
        return self._get("/api/v1/compliance/policy-hash", timeout=_TIMEOUT_READ)

    # ── Audit Sinks, DLQ & Hash Chain ──────────────────────────────────────

    def audit_sinks(self) -> dict:
        """GET /api/v1/audit/sinks — sink health & drop counters."""
        return self._get("/api/v1/audit/sinks", timeout=_TIMEOUT_READ)

    def audit_dead_letter(
        self,
        limit: int = 50,
        offset: int = 0,
        sink: str = "",
    ) -> dict:
        """GET /api/v1/audit/dead-letter — redacted tenant-scoped DLQ entries."""
        limit, offset = _validate_pagination(limit, offset)
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if sink:
            params["sink"] = _require_nonblank_str(sink, "sink", max_len=128)
        return self._get("/api/v1/audit/dead-letter", params=params, timeout=_TIMEOUT_READ)

    def audit_replay_dead_letter(
        self,
        max_events: int = 100,
        sink_filter: str | None = None,
        dry_run: bool = False,
    ) -> dict:
        """POST /api/v1/audit/dead-letter/replay."""
        clean_max = _validate_int(max_events, "max_events", min_value=1, max_value=10_000)
        if not isinstance(dry_run, bool):
            raise ValueError("dry_run must be a bool")
        body: dict[str, Any] = {"max_events": clean_max, "dry_run": dry_run}
        if sink_filter is not None:
            body["sink_filter"] = _require_nonblank_str(sink_filter, "sink_filter", max_len=128)
        return self._post("/api/v1/audit/dead-letter/replay", data=body, timeout=_TIMEOUT_OPS)

    def audit_verify_chain(self) -> dict:
        """GET /api/v1/audit/verify-chain."""
        return self._get("/api/v1/audit/verify-chain", timeout=_TIMEOUT_READ)

    # ── Operations (Jobs & Backups) ────────────────────────────────────────

    def operations_jobs(
        self,
        status: str = "",
        category: str = "",
        q: str = "",
        sort: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> dict:
        """GET /api/v1/operations/jobs."""
        limit, offset = _validate_pagination(limit, offset)
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if status:
            params["status"] = _require_nonblank_str(status, "status", max_len=64)
        if category:
            params["category"] = _require_nonblank_str(category, "category", max_len=64)
        if q:
            params["q"] = _optional_str(q, "q")
        if sort is not None:
            params["sort"] = _require_nonblank_str(sort, "sort", max_len=64)
        return self._get("/api/v1/operations/jobs", params=params, timeout=_TIMEOUT_READ)

    def enqueue_operation_job(self, job: str, params: dict[str, Any] | None = None) -> dict:
        """POST /api/v1/operations/jobs/{job}/enqueue."""
        encoded_job = _encode_segment(job, "job")
        body: dict[str, Any] = {}
        if params is not None:
            if not isinstance(params, dict):
                raise ValueError("params must be a dict")
            body["params"] = params
        return self._post(f"/api/v1/operations/jobs/{encoded_job}/enqueue", data=body, timeout=_TIMEOUT_OPS)

    def operations_backups(
        self,
        limit: int = 50,
        offset: int = 0,
        sort: str | None = None,
    ) -> dict:
        """GET /api/v1/operations/backups."""
        limit, offset = _validate_pagination(limit, offset)
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if sort is not None:
            params["sort"] = _require_nonblank_str(sort, "sort", max_len=64)
        return self._get("/api/v1/operations/backups", params=params, timeout=_TIMEOUT_READ)

    def create_backup(self, label: str | None = None) -> dict:
        """POST /api/v1/operations/backups."""
        body: dict[str, Any] = {}
        if label is not None:
            body["label"] = _require_nonblank_str(label, "label", max_len=128)
        return self._post("/api/v1/operations/backups", data=body, timeout=_TIMEOUT_EXPORT)

    def validate_backup(self, backup_id: str) -> dict:
        """POST /api/v1/operations/backups/{id}/validate."""
        encoded_id = _encode_segment(backup_id, "backup_id")
        return self._post(f"/api/v1/operations/backups/{encoded_id}/validate", data={}, timeout=_TIMEOUT_EXPORT)

    def restore_backup(
        self,
        backup_id: str,
        confirm_id: str,
        confirm: bool = True,
    ) -> dict:
        """POST /api/v1/operations/backups/{id}/restore."""
        encoded_id = _encode_segment(backup_id, "backup_id")
        clean_confirm_id = _require_nonblank_str(confirm_id, "confirm_id", max_len=256)
        if not isinstance(confirm, bool):
            raise ValueError("confirm must be a bool")
        return self._post(
            f"/api/v1/operations/backups/{encoded_id}/restore",
            data={"confirm": confirm, "confirm_id": clean_confirm_id},
            timeout=_TIMEOUT_EXPORT,
        )

    # ── KG mutations ───────────────────────────────────────────────────────

    def kg_dedup(self) -> dict:
        return self._post("/api/v1/kg/dedup")

    def kg_prune(self, entity_ids: list) -> dict:
        return self._post("/api/v1/kg/prune", data={"entity_ids": entity_ids})

    def kg_merge(self, keep_id: int, remove_id: int) -> dict:
        return self._post(
            "/api/v1/kg/merge",
            data={
                "keep_id": _validate_int(keep_id, "keep_id", min_value=1),
                "remove_id": _validate_int(remove_id, "remove_id", min_value=1),
            },
        )

    def delete_kg_entity(self, entity_id: str | int) -> dict:
        encoded = _encode_segment(entity_id, "entity_id")
        return self._delete(f"/api/v1/kg/entities/{encoded}")

    def delete_kg_edge(self, edge_id: str | int) -> dict:
        encoded = _encode_segment(edge_id, "edge_id")
        return self._delete(f"/api/v1/kg/edges/{encoded}")

    def add_kg_edge(
        self,
        source_id: int,
        target_id: int,
        relation: str,
        weight: float = 1.0,
        properties: dict | None = None,
    ) -> dict:
        return self._post(
            "/api/v1/kg/edges",
            data={
                "source_id": _validate_int(source_id, "source_id", min_value=1),
                "target_id": _validate_int(target_id, "target_id", min_value=1),
                "relation": _require_nonblank_str(relation, "relation", max_len=128),
                "weight": _validate_float(weight, "weight"),
                "properties": properties or {},
            },
        )

    def update_kg_entity(self, entity_id: int, entity_type: str) -> dict:
        encoded = _encode_segment(entity_id, "entity_id")
        return self._put(
            f"/api/v1/kg/entities/{encoded}",
            data={"entity_type": _require_nonblank_str(entity_type, "entity_type", max_len=128)},
        )

    def archive_stale(self, min_fitness: float = 0.3, min_age_days: int = 90) -> dict:
        return self._post(
            "/api/v1/memories/archive-stale",
            data={
                "min_fitness": _validate_float(min_fitness, "min_fitness", min_value=0.0, max_value=1.0),
                "min_age_days": _validate_int(min_age_days, "min_age_days", min_value=0, max_value=36500),
            },
        )

    # ── Coordination ──────────────────────────────────────────────────────

    def _coordination_list(
        self,
        resource: str,
        *,
        q: str = "",
        status: str = "",
        sort: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> dict:
        limit, offset = _validate_pagination(limit, offset)
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if q:
            params["q"] = _optional_str(q, "q")
        if status:
            params["status"] = _require_nonblank_str(status, "status", max_len=64)
        if sort is not None:
            params["sort"] = _require_nonblank_str(sort, "sort", max_len=64)
        return self._get(f"/api/v1/coordination/{resource}", params=params, timeout=_TIMEOUT_READ)

    def coordination_agents(
        self, q: str = "", status: str = "", sort: str | None = None, limit: int = 100, offset: int = 0
    ) -> dict:
        """GET /api/v1/coordination/agents."""
        return self._coordination_list("agents", q=q, status=status, sort=sort, limit=limit, offset=offset)

    def coordination_locks(
        self, q: str = "", status: str = "", sort: str | None = None, limit: int = 100, offset: int = 0
    ) -> dict:
        """GET /api/v1/coordination/locks."""
        return self._coordination_list("locks", q=q, status=status, sort=sort, limit=limit, offset=offset)

    def coordination_tasks(
        self, q: str = "", status: str = "", sort: str | None = None, limit: int = 100, offset: int = 0
    ) -> dict:
        """GET /api/v1/coordination/tasks."""
        return self._coordination_list("tasks", q=q, status=status, sort=sort, limit=limit, offset=offset)

    def coordination_messages(
        self, q: str = "", status: str = "", sort: str | None = None, limit: int = 100, offset: int = 0
    ) -> dict:
        """GET /api/v1/coordination/messages."""
        return self._coordination_list("messages", q=q, status=status, sort=sort, limit=limit, offset=offset)

    def coordination_audit(
        self, q: str = "", status: str = "", sort: str | None = None, limit: int = 100, offset: int = 0
    ) -> dict:
        """GET /api/v1/coordination/audit."""
        return self._coordination_list("audit", q=q, status=status, sort=sort, limit=limit, offset=offset)

    def reclaim_stale_tasks(self, stale_seconds: int = 600) -> dict:
        """POST /api/v1/coordination/tasks/reclaim."""
        clean_secs = _validate_int(stale_seconds, "stale_seconds", min_value=1, max_value=604800)
        return self._post(
            "/api/v1/coordination/tasks/reclaim",
            data={"stale_seconds": clean_secs},
            timeout=_TIMEOUT_OPS,
        )

    def create_task(
        self,
        project_id: str,
        task_type: str,
        description: str,
        assigned_to: str | None = None,
    ) -> dict:
        return self._post(
            "/api/v1/coordination/tasks",
            data={
                "project_id": _require_nonblank_str(project_id, "project_id", max_len=128),
                "task_type": _require_nonblank_str(task_type, "task_type", max_len=128),
                "description": _optional_str(description, "description", max_len=4096) or "",
                "assigned_to": _optional_str(assigned_to, "assigned_to", max_len=128),
            },
        )

    def update_task(self, task_id: int, status: str, assigned_to: str | None = None) -> dict:
        encoded = _encode_segment(task_id, "task_id")
        return self._put(
            f"/api/v1/coordination/tasks/{encoded}",
            data={
                "status": _require_nonblank_str(status, "status", max_len=64),
                "assigned_to": _optional_str(assigned_to, "assigned_to", max_len=128),
            },
        )

    def release_lock(self, file_path: str) -> dict:
        return self._delete(
            "/api/v1/coordination/locks",
            params={"file_path": _require_nonblank_str(file_path, "file_path", max_len=1024)},
        )

    def acquire_lock(self, file_path: str, locked_by: str, ttl: int) -> dict:
        return self._post(
            "/api/v1/coordination/locks",
            data={
                "file_path": _require_nonblank_str(file_path, "file_path", max_len=1024),
                "locked_by": _require_nonblank_str(locked_by, "locked_by", max_len=128),
                "ttl": _validate_int(ttl, "ttl", min_value=1, max_value=86400),
            },
        )

    def send_message(
        self,
        from_agent: str,
        to_agent: str,
        message_type: str,
        payload: str | None = None,
    ) -> dict:
        return self._post(
            "/api/v1/coordination/messages",
            data={
                "from_agent": _require_nonblank_str(from_agent, "from_agent", max_len=128),
                "to_agent": _require_nonblank_str(to_agent, "to_agent", max_len=128),
                "message_type": _require_nonblank_str(message_type, "message_type", max_len=64),
                "payload": payload,
            },
        )

    def update_project_state(self, project_id: str, key: str, value: str, updated_by: str) -> dict:
        return self._post(
            "/api/v1/coordination/state",
            data={
                "project_id": _require_nonblank_str(project_id, "project_id", max_len=128),
                "key": _require_nonblank_str(key, "key", max_len=256),
                "value": value,
                "updated_by": _require_nonblank_str(updated_by, "updated_by", max_len=128),
            },
        )

    # ── Config ─────────────────────────────────────────────────────────────

    def get_config(self) -> dict:
        """GET /api/v1/config — redacted memory.toml and active feature flags."""
        return self._get("/api/v1/config", timeout=_TIMEOUT_READ)

    def patch_config_flags(self, flags: dict[str, Any]) -> dict:
        """PATCH /api/v1/config/flags — schema-validated atomic flag update."""
        if not isinstance(flags, dict) or not flags:
            raise ValueError("flags must be a non-empty dict")
        clean: dict[str, Any] = {}
        for k, v in flags.items():
            clean_key = _require_nonblank_str(k, "flag_name", max_len=128)
            clean[clean_key] = v
        return self._patch("/api/v1/config/flags", data={"flags": clean}, timeout=_TIMEOUT_OPS)

    # ── Cloud & Billing (Phase 5) ──────────────────────────────────────────

    def get_cloud_usage(self, deployment_id: str) -> dict:
        return self._get(
            "/api/v1/cloud/usage",
            {"deployment_id": _require_nonblank_str(deployment_id, "deployment_id", max_len=128)},
        )

    def create_cloud_checkout(self, deployment_id: str, plan_id: str) -> dict:
        return self._post(
            "/api/v1/cloud/checkout",
            {
                "deployment_id": _require_nonblank_str(deployment_id, "deployment_id", max_len=128),
                "plan_id": _require_nonblank_str(plan_id, "plan_id", max_len=64),
            },
        )

    def cloud_signup(self, email: str, name: str = "", plan_id: str = "free") -> dict:
        return self._post(
            "/api/v1/cloud/signup",
            {
                "email": _require_nonblank_str(email, "email", max_len=256),
                "name": _optional_str(name, "name", max_len=128) or "",
                "plan_id": _require_nonblank_str(plan_id, "plan_id", max_len=64),
            },
        )

    # ── Audit (Phase 1 verification) ──────────────────────────────────────

    def get_audit_logs(
        self, hours: int = 24, tool: str = "", errors_only: bool = False, limit: int = 200,
    ) -> list[dict]:
        clean_hours = _validate_int(hours, "hours", min_value=1, max_value=8760)
        clean_limit = _validate_int(limit, "limit", min_value=1, max_value=_MAX_LIMIT, clamp=True)
        if not isinstance(errors_only, bool):
            raise ValueError("errors_only must be a bool")
        params: dict[str, Any] = {"hours": clean_hours, "limit": clean_limit}
        if tool:
            params["tool"] = _require_nonblank_str(tool, "tool", max_len=128)
        if errors_only:
            params["errors_only"] = "true"
        result = self._get("/api/v1/audit/logs", params=params)
        return result.get("logs", result.get("items", []))


# ── Module-level helpers ──────────────────────────────────────────────────
# These provide a uniform interface for dashboard tabs to access the API
# client with graceful fallback to direct DB access when the API is
# unavailable (e.g. in tests or standalone runs).

def _get_db():
    """Open a SQLite connection to the dashboard DB (fallback path).

    SECURITY: the fallback connection is strictly READ-ONLY (``mode=ro``).
    The dashboard must never write to the memory DB directly — all writes go
    through the REST API (which enforces auth, RBAC, audit, and the saga). A
    writable fallback would bypass Hard Rule 1 (all writes via save_memory)
    and risk the shared-journal single-writer invariant (Hard Rule 13).
    """
    from dashboard import DB
    if not _local_fallback_allowed():
        raise RuntimeError(
            "Local DB fallback is disabled. The dashboard requires the REST API "
            "(auth + RBAC + audit). Set DASHBOARD_ALLOW_LOCAL_FALLBACK=1 to opt in "
            "for standalone/test runs."
        )
    db_path = os.environ.get("MEMORY_DB_PATH") or DB
    if not db_path:
        from infra.memory_common import get_db_path
        db_path = str(get_db_path())
    return sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)


def _local_fallback_allowed() -> bool:
    """Local direct-DB fallback is opt-in only.

    Default OFF. Enabled by DASHBOARD_ALLOW_LOCAL_FALLBACK=1 (tests / offline
    runs). When off, every dashboard read must go through the authenticated
    REST API — there is no unauthenticated direct-file path.
    """
    return os.environ.get("DASHBOARD_ALLOW_LOCAL_FALLBACK", "0") == "1"


class _AuthError(Exception):
    """Raised when the API rejects the request (401/403). Never downgrade."""


def _classify(exc: Exception) -> Exception:
    """Convert a requests HTTP 401/403 into _AuthError; pass others through."""
    from requests import HTTPError
    if isinstance(exc, HTTPError):
        code = getattr(getattr(exc, "response", None), "status_code", None)
        if code in (401, 403):
            return _AuthError(f"API auth failed ({code})")
    return exc


def _api() -> "ApiClient | None":
    """Get the active agent's API client from session state, or None."""
    try:
        import streamlit as st
        return getattr(st.session_state, "api_client", None)
    except Exception:
        return None


def _query_api(sql: str, params: list | None = None) -> "Any":
    """Run a read-only query via the active agent's API.

    Falls back to a READ-ONLY local DB connection ONLY on transport failure
    (API down) and only when DASHBOARD_ALLOW_LOCAL_FALLBACK=1. Auth failures
    (401/403) are surfaced, never silently downgraded to direct file access.
    """
    client = _api()
    if client is not None:
        try:
            resp = client.query(sql, params or [])
            if isinstance(resp, dict) and "results" in resp:
                import pandas as pd
                return pd.DataFrame(resp["results"])
            return resp
        except _AuthError:
            raise
        except Exception as _e:
            _classified = _classify(_e)
            if isinstance(_classified, _AuthError):
                raise _classified
            if _local_fallback_allowed():
                from dashboard import query
                return query(sql, params or [])
            raise RuntimeError(
                "Memory API unavailable and local fallback is disabled."
            ) from _e
    if _local_fallback_allowed():
        from dashboard import query
        return query(sql, params or [])
    raise RuntimeError("No API client available and local fallback is disabled.")


def _try_count_api(table_name: str, where: str = "") -> int:
    """Count rows via API; read-only local fallback on transport failure."""
    client = _api()
    if client is not None:
        try:
            sql = f"SELECT COUNT(*) as c FROM {table_name}"
            if where:
                sql += f" WHERE {where}"
            resp = client.query(sql)
            if isinstance(resp, dict) and "results" in resp and resp["results"]:
                return int(resp["results"][0].get("c", 0))
        except _AuthError:
            raise
        except Exception as _e:
            _classified = _classify(_e)
            if isinstance(_classified, _AuthError):
                raise _classified
            if _local_fallback_allowed():
                from dashboard import try_count
                return try_count(table_name, where)
            raise RuntimeError(
                "Memory API unavailable and local fallback is disabled."
            ) from _e
    if _local_fallback_allowed():
        from dashboard import try_count
        return try_count(table_name, where)
    raise RuntimeError("No API client available and local fallback is disabled.")


def _table_exists_api(table_name: str) -> bool:
    """Check table existence via GET /api/v1/schema/tables (avoids sqlite_master)."""
    clean_name = _require_nonblank_str(table_name, "table_name", max_len=128)
    if not _SAFE_TABLE_RE.match(clean_name):
        raise ValueError(f"invalid table name: {table_name!r}")
    client = _api()
    if client is not None:
        try:
            resp = client.schema_tables([clean_name])
            if isinstance(resp, dict):
                tables_map = resp.get("tables")
                if isinstance(tables_map, dict):
                    return bool(tables_map.get(clean_name, False))
                if clean_name in resp:
                    return bool(resp[clean_name])
            return False
        except _AuthError:
            raise
        except Exception as _e:
            _classified = _classify(_e)
            if isinstance(_classified, _AuthError):
                raise _classified
            if _local_fallback_allowed():
                conn = _get_db()
                try:
                    r = conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                        (clean_name,),
                    ).fetchone()
                    return r is not None
                finally:
                    conn.close()
            raise RuntimeError(
                "Memory API unavailable and local fallback is disabled."
            ) from _e
    if _local_fallback_allowed():
        conn = _get_db()
        try:
            r = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                (clean_name,),
            ).fetchone()
            return r is not None
        finally:
            conn.close()
    raise RuntimeError("No API client available and local fallback is disabled.")


def _list_column_api(table_name: str, column: str) -> list:
    """List distinct column values via API; read-only local fallback on transport failure."""
    client = _api()
    if client is not None:
        try:
            resp = client.query(
                f"SELECT DISTINCT {column} FROM {table_name} WHERE {column} IS NOT NULL"
            )
            if isinstance(resp, dict) and "results" in resp:
                return [r.get(column) for r in resp["results"] if r.get(column)]
        except _AuthError:
            raise
        except Exception as _e:
            _classified = _classify(_e)
            if isinstance(_classified, _AuthError):
                raise _classified
            if _local_fallback_allowed():
                return _list_column(table_name, column)
            raise RuntimeError(
                "Memory API unavailable and local fallback is disabled."
            ) from _e
    if _local_fallback_allowed():
        return _list_column(table_name, column)
    raise RuntimeError("No API client available and local fallback is disabled.")


def _get_conn_api():
    """Return the active agent's API client (preferred).

    The dashboard never hands out a raw writable connection. When the API is
    unavailable and local fallback is explicitly enabled, a READ-ONLY
    connection is returned; otherwise an error is raised.
    """
    client = _api()
    if client is not None:
        return client
    if _local_fallback_allowed():
        return _get_db()
    raise RuntimeError("No API client available and local fallback is disabled.")


def _list_column(table_name: str, column: str) -> list:
    """List distinct non-null values in a column (read-only fallback path)."""
    conn = _get_db()
    try:
        rows = conn.execute(
            f"SELECT DISTINCT {column} FROM {table_name} WHERE {column} IS NOT NULL ORDER BY {column}"
        ).fetchall()
        return [r[0] for r in rows if r[0]]
    except Exception:
        return []
    finally:
        conn.close()
