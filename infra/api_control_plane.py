"""Typed Control-Plane REST API Mixin (Wave 4).

Init-free mixin composed into :class:`infra.api_compliance.ComplianceMixin` so
``infra/api_server.py`` stays at 1,499 lines with zero net growth and
``_Harness(ComplianceMixin)`` in Wave 2 tests keeps working unchanged.
"""

from __future__ import annotations

import base64
import csv
import io
import json
import logging
import math
import os
import re
import struct
import threading
import time
import uuid
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, unquote

from infra.api_control_plane_ops import ControlPlaneOpsMixin, _is_secret_key

logger = logging.getLogger(__name__)

_MAX_CURSOR_OFFSET = 1_000_000
_MAX_EXPORT_ROWS = 50_000
_EXPORT_BATCH_SIZE = 500
_CTRL_CHARS = ("\x00", "\r", "\n")
_TENANT_ID_RE = re.compile(r"\A[a-zA-Z0-9_\-]+\Z")
_REQ_ID_RE = re.compile(r"\A[a-zA-Z0-9_\-.]{1,64}\Z")

_KG_FACT_SORT_FIELDS = {
    "id": "id",
    "subject": "subject",
    "predicate": "predicate",
    "object": "object",
    "confidence": "confidence",
    "first_seen": "first_seen",
    "last_seen": "last_seen",
    "valid_at": "valid_at",
    "transaction_time": "transaction_time",
}
_MEMORY_QUALITY_SORT_FIELDS = {
    "id": "id",
    "created_at": "created_at",
    "updated_at": "updated_at",
    "importance": "importance",
    "fitness_score": "fitness_score",
    "access_count": "access_count",
}
_GDPR_SUBJECT_SORT_FIELDS = {
    "data_subject_sub": "data_subject_sub",
    "memories": "memories",
    "kg_facts": "kg_facts",
    "entities": "entities",
    "beliefs": "beliefs",
    "audit_rows": "audit_rows",
}
_RBAC_PRINCIPAL_SORT_FIELDS = {
    "id": "id",
    "kind": "kind",
    "display_name": "display_name",
    "tenant_id": "tenant_id",
    "created_at": "created_at",
}
_RBAC_ROLE_SORT_FIELDS = {
    "id": "id",
    "name": "name",
    "tenant_id": "tenant_id",
    "created_at": "created_at",
}
_RBAC_POLICY_SORT_FIELDS = {
    "id": "id",
    "role_id": "role_id",
    "resource": "resource",
    "action": "action",
    "effect": "effect",
    "created_at": "created_at",
}
_RBAC_BINDING_SORT_FIELDS = {
    "id": "id",
    "principal_id": "principal_id",
    "role_id": "role_id",
    "granted_at": "granted_at",
}
_ACL_RULE_SORT_FIELDS = {
    "id": "id",
    "principal_id": "principal_id",
    "resource_id": "resource_id",
    "action": "action",
    "effect": "effect",
    "granted_at": "granted_at",
}


def _cp_encode_cursor(offset: int) -> str:
    raw = json.dumps({"v": 1, "o": max(0, int(offset))}, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _cp_decode_cursor(cursor: str) -> int:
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
        raise ValueError("Invalid cursor parameter") from exc


def _csv_safe_cell(val: Any) -> Any:
    if val is None or isinstance(val, (int, float, bool)):
        return val
    s = str(val)
    if s and s[0] in ("=", "+", "@", "\t", "\r"):
        return "'" + s
    return s


def _mask_secrets_in_str(text: str) -> str:
    text = re.sub(r"(?:sk-[A-Za-z0-9_\-]{8,}|AKIA[0-9A-Z]{16}|Bearer\s+[A-Za-z0-9._\-]+)", "<REDACTED>", text)
    return text


def _project_embeddings_2d(vectors: list[list[float]]) -> list[tuple[float, float]]:
    """Compute deterministic 2D PCA projection (power iteration) with zero BLOB leakage."""
    n = len(vectors)
    if n == 0:
        return []
    dim = len(vectors[0])
    if dim == 0:
        return [(0.0, 0.0)] * n
    if n == 1:
        return [(0.0, 0.0)]

    mean = [sum(v[j] for v in vectors) / n for j in range(dim)]
    centered = [[v[j] - mean[j] for j in range(dim)] for v in vectors]

    def _power_iter(data: list[list[float]], seed_idx: int) -> tuple[list[float], list[float]]:
        w = [0.0] * dim
        w[seed_idx % dim] = 1.0
        for j in range(dim):
            w[j] += 1.0 / (j + 1.0 + seed_idx)
        norm = math.sqrt(sum(x * x for x in w)) or 1.0
        w = [x / norm for x in w]
        for _ in range(12):
            proj = [sum(row[j] * w[j] for j in range(dim)) for row in data]
            new_w = [sum(data[i][j] * proj[i] for i in range(n)) for j in range(dim)]
            norm = math.sqrt(sum(x * x for x in new_w))
            if norm < 1e-12:
                return w, [0.0] * n
            w = [x / norm for x in new_w]
        coords = [sum(row[j] * w[j] for j in range(dim)) for row in data]
        return w, coords

    w1, xs = _power_iter(centered, 0)
    deflated = [[centered[i][j] - xs[i] * w1[j] for j in range(dim)] for i in range(n)]
    _w2, ys = _power_iter(deflated, 1)
    return [(round(xs[i], 6), round(ys[i], 6)) for i in range(n)]


class ControlPlaneMixin(ControlPlaneOpsMixin):
    """Typed REST control-plane routes, envelopes, validation, and export helpers."""

    if TYPE_CHECKING:
        headers: Any
        server: Any
        _authorize: Any
        _error: Any
        _handle_auth_me: Any
        _rate_limited: Any
        _read_json_body: Any
        _read_optional_json_body: Any
        _require_auth: Any
        _resolve_gdpr_auth_context: Any
        _write_json: Any
        send_response: Any
        send_header: Any
        end_headers: Any
        wfile: Any

    # ── Dispatch entry point (called from infra/api_server.py) ────────────

    def _dispatch_control_plane(self, method: str, path: str, query_string: str) -> None:
        if method == "GET":
            if not self._require_auth():
                return
            if self._rate_limited(key=getattr(self, "_principal_id", None)):
                self._cp_error("RATE_LIMITED", "Rate limit exceeded", 429)
                return

        qs = parse_qs(query_string) if query_string else {}

        if method == "GET":
            if path == "/api/v1/auth/me":
                self._handle_auth_me()
            elif path == "/api/v1/observability/summary":
                self._handle_observability_summary(qs)
            elif path == "/api/v1/schema/tables":
                self._handle_schema_tables(qs)
            elif path == "/api/v1/memories/quality":
                self._handle_memories_quality(qs)
            elif path == "/api/v1/kg/facts":
                self._handle_kg_facts_list(qs)
            elif path == "/api/v1/kg/embeddings-2d":
                self._handle_kg_embeddings_2d(qs)
            elif path == "/api/v1/compliance/gdpr/subjects":
                self._handle_gdpr_subjects(qs)
            elif path == "/api/v1/compliance/drift":
                self._handle_compliance_drift(qs)
            elif path == "/api/v1/compliance/policy-hash":
                self._handle_compliance_policy_hash(qs)
            elif path == "/api/v1/rbac/principals":
                self._handle_rbac_principals_list(qs)
            elif path == "/api/v1/rbac/roles":
                self._handle_rbac_roles_list(qs)
            elif path == "/api/v1/rbac/policies":
                self._handle_rbac_policies_list(qs)
            elif path == "/api/v1/rbac/bindings":
                self._handle_rbac_bindings_list(qs)
            elif path == "/api/v1/rbac/matrix":
                self._handle_rbac_matrix(qs)
            elif path == "/api/v1/acl/rules":
                self._handle_acl_rules_list(qs)
            elif path == "/api/v1/audit/sinks":
                self._handle_audit_sinks(qs)
            elif path == "/api/v1/audit/dead-letter":
                self._handle_audit_dead_letter_list(qs)
            elif path == "/api/v1/audit/verify-chain":
                self._handle_audit_verify_chain_alias(qs)
            elif path == "/api/v1/operations/jobs":
                self._handle_operations_jobs(qs)
            elif path == "/api/v1/operations/backups":
                self._handle_operations_backups_list(qs)
            elif path == "/api/v1/coordination/agents":
                self._handle_coordination_list("agents", qs)
            elif path == "/api/v1/coordination/locks":
                self._handle_coordination_list("locks", qs)
            elif path == "/api/v1/coordination/tasks":
                self._handle_coordination_list("tasks", qs)
            elif path == "/api/v1/coordination/messages":
                self._handle_coordination_list("messages", qs)
            elif path == "/api/v1/coordination/audit":
                self._handle_coordination_list("audit", qs)
            elif path == "/api/v1/config":
                self._handle_config_get(qs)
            else:
                self._error("Not found", 404)
            return

        if method == "POST":
            if path == "/api/v1/memories/merge":
                self._handle_memories_merge()
            elif path.startswith("/api/v1/memories/") and path.endswith("/feedback"):
                raw_id = path[len("/api/v1/memories/") : -len("/feedback")]
                note_id = unquote(raw_id)
                if not note_id or any(c in note_id for c in _CTRL_CHARS) or "\\" in note_id or ".." in note_id.split("/"):
                    self._cp_error("INVALID_PARAMS", "Invalid memory id", 400, field="id")
                    return
                self._handle_memory_feedback(note_id)
            elif path == "/api/v1/audit/dead-letter/replay":
                self._handle_audit_dead_letter_replay_alias()
            elif path.startswith("/api/v1/operations/jobs/") and path.endswith("/enqueue"):
                raw_job = unquote(path[len("/api/v1/operations/jobs/") : -len("/enqueue")])
                self._handle_operations_job_enqueue(raw_job)
            elif path == "/api/v1/operations/backups":
                self._handle_operations_backup_create()
            elif path.startswith("/api/v1/operations/backups/") and path.endswith("/validate"):
                raw_bid = unquote(path[len("/api/v1/operations/backups/") : -len("/validate")])
                self._handle_operations_backup_validate(raw_bid)
            elif path.startswith("/api/v1/operations/backups/") and path.endswith("/restore"):
                raw_bid = unquote(path[len("/api/v1/operations/backups/") : -len("/restore")])
                self._handle_operations_backup_restore(raw_bid)
            elif path == "/api/v1/coordination/tasks/reclaim":
                self._handle_coordination_tasks_reclaim()
            else:
                self._error("Not found", 404)
            return

        if method == "PATCH":
            if path == "/api/v1/config/flags":
                self._handle_config_flags_patch()
            else:
                self._error("Not found", 404)
            return

        self._error("Not found", 404)

    # ── Shared helpers ────────────────────────────────────────────────────

    def _cp_request_id(self) -> str:
        hdrs = getattr(self, "headers", None)
        if hdrs is not None:
            raw = hdrs.get("X-Request-ID") or ""
            if isinstance(raw, str) and _REQ_ID_RE.fullmatch(raw.strip()):
                return raw.strip()
        return uuid.uuid4().hex[:16]

    def _cp_write_json(self, data: dict[str, Any] | list[Any], status_code: int = 200) -> None:
        self._write_json(data, status_code)

    def _cp_error(
        self,
        code: str,
        message: str,
        status_code: int,
        *,
        required_permission: str | None = None,
        field: str | None = None,
    ) -> None:
        safe_msg = _mask_secrets_in_str(str(message))
        err_obj: dict[str, Any] = {
            "code": code,
            "message": safe_msg,
            "request_id": self._cp_request_id(),
        }
        if required_permission:
            err_obj["required_permission"] = required_permission
        if field:
            err_obj["field"] = field
        self._cp_write_json({"error": err_obj}, status_code)

    def _cp_reject_ctrl_chars(self, value: Any, field_name: str) -> bool:
        if isinstance(value, str) and any(ch in value for ch in _CTRL_CHARS):
            self._cp_error("INVALID_PARAMS", f"{field_name} contains disallowed control characters", 400, field=field_name)
            return False
        return True

    def _cp_parse_int(
        self,
        raw: Any,
        field_name: str,
        *,
        default: int | None = None,
        min_val: int | None = None,
        max_val: int | None = None,
    ) -> int | None:
        if raw is None:
            return default
        if isinstance(raw, bool):
            self._cp_error("INVALID_PARAMS", f"{field_name} must be an integer, not boolean", 400, field=field_name)
            return None
        if isinstance(raw, int):
            val = raw
        elif isinstance(raw, str):
            if not self._cp_reject_ctrl_chars(raw, field_name):
                return None
            stripped = raw.strip()
            if stripped.lower() in ("true", "false", ""):
                self._cp_error("INVALID_PARAMS", f"{field_name} must be an integer", 400, field=field_name)
                return None
            if not re.fullmatch(r"-?\d+", stripped):
                self._cp_error("INVALID_PARAMS", f"{field_name} must be an integer", 400, field=field_name)
                return None
            val = int(stripped)
        else:
            self._cp_error("INVALID_PARAMS", f"{field_name} must be an integer", 400, field=field_name)
            return None
        if min_val is not None and val < min_val:
            self._cp_error("INVALID_PARAMS", f"{field_name} must be >= {min_val}", 400, field=field_name)
            return None
        if max_val is not None and val > max_val:
            self._cp_error("INVALID_PARAMS", f"{field_name} must be <= {max_val}", 400, field=field_name)
            return None
        return val

    def _cp_parse_float(
        self,
        raw: Any,
        field_name: str,
        *,
        default: float | None = None,
        min_val: float | None = None,
        max_val: float | None = None,
    ) -> float | None:
        if raw is None:
            return default
        if isinstance(raw, bool):
            self._cp_error("INVALID_PARAMS", f"{field_name} must be a number, not boolean", 400, field=field_name)
            return None
        if isinstance(raw, str):
            if not self._cp_reject_ctrl_chars(raw, field_name):
                return None
            if raw.strip().lower() in ("true", "false", ""):
                self._cp_error("INVALID_PARAMS", f"{field_name} must be a number", 400, field=field_name)
                return None
        try:
            val = float(raw)
        except (ValueError, TypeError):
            self._cp_error("INVALID_PARAMS", f"{field_name} must be a valid number", 400, field=field_name)
            return None
        if not math.isfinite(val):
            self._cp_error("INVALID_PARAMS", f"{field_name} must be finite", 400, field=field_name)
            return None
        if min_val is not None and val < min_val:
            self._cp_error("INVALID_PARAMS", f"{field_name} must be >= {min_val}", 400, field=field_name)
            return None
        if max_val is not None and val > max_val:
            self._cp_error("INVALID_PARAMS", f"{field_name} must be <= {max_val}", 400, field=field_name)
            return None
        return val

    def _cp_parse_pagination(
        self,
        qs: dict[str, list[str]],
        *,
        default_limit: int = 50,
        max_limit: int = 250,
    ) -> tuple[int, int] | None:
        limit = default_limit
        if "limit" in qs and qs["limit"]:
            parsed_limit = self._cp_parse_int(qs["limit"][0], "limit", min_val=1, max_val=max_limit)
            if parsed_limit is None:
                return None
            limit = parsed_limit
        offset = 0
        if "offset" in qs and qs["offset"]:
            parsed_offset = self._cp_parse_int(qs["offset"][0], "offset", min_val=0, max_val=_MAX_CURSOR_OFFSET)
            if parsed_offset is None:
                return None
            offset = parsed_offset
        if "cursor" in qs and qs["cursor"]:
            raw_cur = qs["cursor"][0]
            if not self._cp_reject_ctrl_chars(raw_cur, "cursor"):
                return None
            try:
                offset = _cp_decode_cursor(raw_cur)
            except ValueError:
                self._cp_error("INVALID_CURSOR", "Malformed cursor parameter", 400, field="cursor")
                return None
        return limit, offset

    def _cp_parse_sort(
        self,
        qs: dict[str, list[str]],
        allowed_fields: dict[str, str],
        *,
        default_sort: list[tuple[str, str]] | None = None,
    ) -> tuple[str, list[dict[str, str]]] | None:
        raw_vals = qs.get("sort")
        if not raw_vals or not raw_vals[0].strip():
            pairs = list(default_sort or [])
        else:
            raw = raw_vals[0]
            if not self._cp_reject_ctrl_chars(raw, "sort"):
                return None
            pairs = []
            for part in raw.split(","):
                tok = part.strip()
                if not tok:
                    continue
                direction = "asc"
                if tok.startswith("-"):
                    direction = "desc"
                    field = tok[1:].strip()
                elif ":" in tok:
                    field, dir_raw = tok.split(":", 1)
                    field = field.strip()
                    dir_low = dir_raw.strip().lower()
                    if dir_low not in ("asc", "desc"):
                        self._cp_error("INVALID_SORT_FIELD", f"Invalid sort direction: {dir_raw}", 400, field="sort")
                        return None
                    direction = dir_low
                else:
                    field = tok
                if field not in allowed_fields:
                    self._cp_error("INVALID_SORT_FIELD", f"Sort field not allowed: {field}", 400, field="sort")
                    return None
                pairs.append((field, direction))
            if not pairs:
                pairs = list(default_sort or [])
        sql_parts = [f"{allowed_fields[f]} {d.upper()}" for f, d in pairs]
        sort_list = [{"field": f, "dir": d} for f, d in pairs]
        return ", ".join(sql_parts), sort_list

    @staticmethod
    def _cp_escape_like(value: str) -> str:
        return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    @staticmethod
    def _cp_table_exists(conn: Any, name: str) -> bool:
        try:
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
                (name,),
            ).fetchone()
            return row is not None
        except Exception:
            return False

    @staticmethod
    def _cp_table_columns(conn: Any, name: str) -> set[str]:
        try:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                return set()
            return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({name})").fetchall()}
        except Exception:
            return set()

    @staticmethod
    def _cp_is_global_admin(conn: Any, principal_id: str | None) -> bool:
        if not principal_id:
            return False
        try:
            from infra.authorizer import _is_cross_tenant_admin
            return bool(_is_cross_tenant_admin(conn, principal_id))
        except Exception:
            return False

    def _cp_auth_gate(
        self,
        action: str,
        resource: str,
        *,
        alt_perms: list[tuple[str, str]] | None = None,
    ) -> tuple[str, str] | None:
        ctx = self._resolve_gdpr_auth_context()
        if ctx is None:
            self._cp_error("UNAUTHORIZED", "Authentication required", 401)
            return None
        principal_id, tenant_id = ctx
        db_path = str(self.server.db_path)
        checks = [(action, resource)] + list(alt_perms or [])
        for act, res in checks:
            if self._authorize(principal_id, act, res, db_path, tenant_id=tenant_id):
                return principal_id, tenant_id
        self._cp_error(
            "FORBIDDEN",
            f"Forbidden: requires {resource}:{action}",
            403,
            required_permission=f"{resource}:{action}",
        )
        return None

    def _cp_tenant_check(
        self,
        provided: Any,
        auth_tenant: str,
        conn: Any,
        principal_id: str,
    ) -> str | None:
        if provided is None:
            return auth_tenant
        if not isinstance(provided, str) or not self._cp_reject_ctrl_chars(provided, "tenant_id"):
            if not isinstance(provided, str):
                self._cp_error("INVALID_PARAMS", "tenant_id must be a string", 400, field="tenant_id")
            return None
        clean = provided.strip()
        if not _TENANT_ID_RE.fullmatch(clean):
            self._cp_error("INVALID_PARAMS", "Invalid tenant_id format", 400, field="tenant_id")
            return None
        if clean == auth_tenant:
            return auth_tenant
        if self._cp_is_global_admin(conn, principal_id):
            return clean
        self._cp_error("TENANT_OVERRIDE_DENIED", "Forbidden: caller cannot override tenant_id", 403, field="tenant_id")
        return None

    def _cp_read_json_obj(self, *, optional: bool = False) -> dict[str, Any] | None:
        try:
            body = self._read_optional_json_body() if optional else self._read_json_body()
        except ValueError:
            self._cp_error("INVALID_JSON", "Invalid JSON body", 400)
            return None
        if not isinstance(body, dict):
            self._cp_error("INVALID_JSON", "Request body must be a JSON object", 400)
            return None
        return body

    def _cp_envelope(
        self,
        items: list[dict[str, Any]],
        total: int,
        limit: int,
        offset: int,
        sort_list: list[dict[str, str]],
        tenant_id: str,
        start_ts: float,
    ) -> dict[str, Any]:
        next_cursor = _cp_encode_cursor(offset + limit) if (offset + len(items)) < total else None
        return {
            "items": items,
            "total": int(total),
            "limit": int(limit),
            "offset": int(offset),
            "next_cursor": next_cursor,
            "sort": sort_list,
            "meta": {
                "tenant_id": tenant_id,
                "took_ms": round((time.monotonic() - start_ts) * 1000, 2),
            },
        }

    def _cp_redact(self, obj: Any, *, _parent_key: str = "") -> Any:
        srv_db = ""
        srv_db_real = ""
        srv = getattr(self, "server", None)
        if srv is not None and getattr(srv, "db_path", None) is not None:
            srv_db = str(srv.db_path)
            try:
                srv_db_real = os.path.realpath(srv_db)
            except OSError:
                srv_db_real = srv_db
        _strip_keys = frozenset({
            "db_path", "embedding", "blob", "host", "listen_host",
            "memory_db_path", "general.db_path",
        })
        if isinstance(obj, dict):
            out: dict[str, Any] = {}
            for k, v in obj.items():
                ks = str(k)
                kl = ks.lower()
                if _is_secret_key(ks):
                    out[ks] = "<REDACTED>"
                elif kl in _strip_keys:
                    continue
                else:
                    out[ks] = self._cp_redact(v, _parent_key=kl)
            return out
        if isinstance(obj, list):
            return [self._cp_redact(v, _parent_key=_parent_key) for v in obj]
        if isinstance(obj, (bytes, bytearray, memoryview)):
            return "<BINARY_OMITTED>"
        if isinstance(obj, str):
            masked = _mask_secrets_in_str(obj)
            if srv_db and srv_db in masked:
                masked = masked.replace(srv_db, "<REDACTED_PATH>")
            if srv_db_real and srv_db_real != srv_db and srv_db_real in masked:
                masked = masked.replace(srv_db_real, "<REDACTED_PATH>")
            # Redact absolute/home host filesystem paths (excluding API URL paths like /api/v1/...)
            s_strip = masked.strip()
            if s_strip.startswith("~/") or (
                s_strip.startswith("/")
                and len(s_strip) > 1
                and not s_strip.startswith("/api/")
                and (
                    _parent_key in ("effective", "env_raw", "toml_value", "default", "path", "dir", "file", "config_path", "backup_dir", "journal_path")
                    or _parent_key.endswith(("_path", "_dir", "_file", ".path", ".dir"))
                    or any(s_strip.startswith(p) for p in ("/Users/", "/home/", "/tmp/", "/var/", "/private/", "/etc/", "/opt/", "/root/"))
                )
            ):
                return "<REDACTED_PATH>"
            return masked
        return obj

    def _cp_parse_format(self, qs: dict[str, list[str]]) -> str | None:
        raw = qs.get("format", ["json"])[0]
        if not isinstance(raw, str) or not self._cp_reject_ctrl_chars(raw, "format"):
            return None
        fmt = raw.strip().lower()
        if fmt not in ("json", "csv"):
            self._cp_error("INVALID_PARAMS", "format must be 'json' or 'csv'", 400, field="format")
            return None
        return fmt

    def _cp_stream_csv(self, rows: list[dict[str, Any]], fieldnames: list[str], filename: str) -> None:
        if len(rows) > _MAX_EXPORT_ROWS:
            self._cp_error("EXPORT_LIMIT_EXCEEDED", f"CSV export exceeds max {_MAX_EXPORT_ROWS} rows", 400)
            return
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for i in range(0, len(rows), _EXPORT_BATCH_SIZE):
            batch = rows[i : i + _EXPORT_BATCH_SIZE]
            for r in batch:
                writer.writerow({k: _csv_safe_cell(r.get(k)) for k in fieldnames})
        payload = buf.getvalue().encode("utf-8")
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _cp_stream_csv_cursor(
        self,
        cursor: Any,
        fieldnames: list[str],
        filename: str,
        *,
        row_mapper: Any | None = None,
    ) -> None:
        """Stream CSV export in 500-row cursor.fetchmany batches without buffering 50k rows."""
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.send_header("Connection", "close")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            buf = io.StringIO()
            writer = csv.DictWriter(buf, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            self.wfile.write(buf.getvalue().encode("utf-8"))
            emitted = 0
            while emitted < _MAX_EXPORT_ROWS:
                batch_limit = min(_EXPORT_BATCH_SIZE, _MAX_EXPORT_ROWS - emitted)
                batch = cursor.fetchmany(batch_limit)
                if not batch:
                    break
                buf.seek(0)
                buf.truncate(0)
                for row in batch:
                    rec = row_mapper(row) if row_mapper is not None else dict(zip(fieldnames, row))
                    writer.writerow({k: _csv_safe_cell(rec.get(k)) for k in fieldnames})
                    emitted += 1
                self.wfile.write(buf.getvalue().encode("utf-8"))
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    # ── Memory Feedback / Quality / Merge ─────────────────────────────────

    def _handle_memory_feedback(self, note_id: str) -> None:
        gate = self._cp_auth_gate("write", "memory")
        if gate is None:
            return
        principal_id, tenant_id = gate
        body = self._cp_read_json_obj(optional=False)
        if body is None:
            return
        signal = body.get("signal")
        if not isinstance(signal, str) or signal.strip().lower() not in ("helpful", "irrelevant", "dismiss"):
            self._cp_error("INVALID_PARAMS", "signal must be helpful, irrelevant, or dismiss", 400, field="signal")
            return
        signal_norm = signal.strip().lower()
        query_val = body.get("query", "")
        if query_val is not None:
            if not isinstance(query_val, str) or not self._cp_reject_ctrl_chars(query_val, "query"):
                if not isinstance(query_val, str):
                    self._cp_error("INVALID_PARAMS", "query must be a string", 400, field="query")
                return
        from infra._lazy_imports import connection_pool, safe_close_db

        conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
        try:
            row = conn.execute(
                "SELECT id FROM memories WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL LIMIT 1",
                (note_id, tenant_id),
            ).fetchone()
            if row is None:
                self._cp_error("NOT_FOUND", f"Memory not found: {note_id}", 404)
                return
        finally:
            safe_close_db(conn)

        action_map = {"helpful": "clicked", "irrelevant": "dismissed", "dismiss": "dismissed"}
        query_id = f"api:{uuid.uuid4().hex[:12]}"
        try:
            from search.feedback import record_ctr_feedback_db
            record_ctr_feedback_db(
                str(self.server.db_path),
                memory_id=note_id,
                query_id=query_id,
                action=action_map[signal_norm],
                tenant_id=tenant_id,
            )
        except Exception:
            logger.exception("record_ctr_feedback_db failed for %s", note_id)
            self._cp_error("INTERNAL_ERROR", "Failed to record feedback", 500)
            return
        safe_query = _mask_secrets_in_str(query_val.strip())[:200] if isinstance(query_val, str) and query_val.strip() else ""
        audit_args: dict[str, Any] = {"note_id": note_id, "signal": signal_norm, "query_id": query_id}
        if safe_query:
            audit_args["query"] = safe_query
        try:
            from infra.audit import enqueue_audit
            enqueue_audit(
                db_path=str(self.server.db_path),
                tool="memory_feedback",
                args=audit_args,
                results_count=1,
                principal_id=principal_id,
                tenant_id=tenant_id,
            )
        except Exception:
            pass
        self._cp_write_json({"ok": True, "id": note_id, "signal": signal_norm, "query_id": query_id}, 200)

    def _handle_memories_quality(self, qs: dict[str, list[str]]) -> None:
        t0 = time.monotonic()
        gate = self._cp_auth_gate("read", "memory")
        if gate is None:
            return
        principal_id, auth_tenant = gate
        page = self._cp_parse_pagination(qs, default_limit=50, max_limit=250)
        if page is None:
            return
        limit, offset = page
        sort_res = self._cp_parse_sort(qs, _MEMORY_QUALITY_SORT_FIELDS, default_sort=[("created_at", "asc")])
        if sort_res is None:
            return
        sql_order, sort_list = sort_res
        min_age_days = self._cp_parse_int(qs.get("min_age_days", [None])[0], "min_age_days", default=0, min_val=0, max_val=36500)
        if min_age_days is None:
            return

        from infra._lazy_imports import connection_pool, safe_close_db

        conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
        try:
            tenant_id = self._cp_tenant_check(qs.get("tenant_id", [None])[0], auth_tenant, conn, principal_id)
            if tenant_id is None:
                return
            cols = self._cp_table_columns(conn, "memories")
            where = ["tenant_id = ?", "deleted_at IS NULL"]
            params: list[Any] = [tenant_id]
            if min_age_days > 0:
                where.append("julianday('now') - julianday(created_at) >= ?")
                params.append(min_age_days)
            where_sql = " AND ".join(where)
            total = int(conn.execute(f"SELECT COUNT(*) FROM memories WHERE {where_sql}", params).fetchone()[0] or 0)
            fit_expr = "fitness_score" if "fitness_score" in cols else "1.0"
            acc_expr = "access_count" if "access_count" in cols else "0"
            sort_expr_map = {
                "id": "id",
                "created_at": "created_at",
                "updated_at": "updated_at",
                "importance": "importance",
                "fitness_score": "fitness_score",
                "access_count": "access_count",
            }
            if qs.get("sort") and qs["sort"][0].strip():
                for s_item in sort_list:
                    sf = s_item["field"]
                    if sf not in ("fitness_score", "access_count") and sf not in cols:
                        self._cp_error("INVALID_SORT_FIELD", f"Sort field not present: {sf}", 400, field="sort")
                        return
            resolved_order = ", ".join(f"{sort_expr_map[s['field']]} {s['dir'].upper()}" for s in sort_list)
            rows = conn.execute(
                f"SELECT id, content, created_at, updated_at, importance, {fit_expr} AS fitness_score, {acc_expr} AS access_count "
                f"FROM memories WHERE {where_sql} ORDER BY {resolved_order} LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
            items = []
            seen_prefix: dict[str, str] = {}
            near_dups: list[dict[str, str]] = []
            for r in rows:
                mid, content, created_at, updated_at, importance, fit, acc = r
                preview = str(content or "")[:120]
                norm = re.sub(r"\s+", " ", preview.strip().lower())
                if len(norm) >= 24:
                    if norm in seen_prefix and len(near_dups) < 25:
                        near_dups.append({"id_a": seen_prefix[norm], "id_b": str(mid)})
                    else:
                        seen_prefix[norm] = str(mid)
                items.append(
                    {
                        "id": str(mid),
                        "preview": preview,
                        "created_at": created_at,
                        "updated_at": updated_at,
                        "importance": int(importance or 3),
                        "fitness_score": float(fit or 0.0),
                        "access_count": int(acc or 0),
                    }
                )
            buckets_row = conn.execute(
                "SELECT "
                "SUM(CASE WHEN julianday('now') - julianday(created_at) < 30 THEN 1 ELSE 0 END), "
                "SUM(CASE WHEN julianday('now') - julianday(created_at) BETWEEN 30 AND 90 THEN 1 ELSE 0 END), "
                "SUM(CASE WHEN julianday('now') - julianday(created_at) > 90 THEN 1 ELSE 0 END) "
                "FROM memories WHERE tenant_id = ? AND deleted_at IS NULL",
                (tenant_id,),
            ).fetchone()
            env = self._cp_envelope(items, total, limit, offset, sort_list, tenant_id, t0)
            env["staleness_buckets"] = {
                "lt_30d": int((buckets_row[0] if buckets_row else 0) or 0),
                "d30_90": int((buckets_row[1] if buckets_row else 0) or 0),
                "gt_90d": int((buckets_row[2] if buckets_row else 0) or 0),
            }
            env["near_duplicates"] = near_dups
            self._cp_write_json(env, 200)
        except Exception:
            logger.exception("_handle_memories_quality failed")
            self._cp_error("INTERNAL_ERROR", "Failed to compute memory quality report", 500)
        finally:
            safe_close_db(conn)

    def _handle_memories_merge(self) -> None:
        gate = self._cp_auth_gate("write", "memory")
        if gate is None:
            return
        principal_id, tenant_id = gate
        body = self._cp_read_json_obj(optional=False)
        if body is None:
            return
        keep_id = body.get("keep_id")
        merge_ids = body.get("merge_ids")
        confirm = body.get("confirm")
        if not isinstance(confirm, bool) or confirm is not True:
            self._cp_error("INVALID_PARAMS", "confirm must be boolean true", 400, field="confirm")
            return
        if not isinstance(keep_id, str) or not keep_id.strip() or not self._cp_reject_ctrl_chars(keep_id, "keep_id"):
            if not isinstance(keep_id, str) or not keep_id.strip():
                self._cp_error("INVALID_PARAMS", "keep_id is required", 400, field="keep_id")
            return
        if not isinstance(merge_ids, list) or not merge_ids or len(merge_ids) > 50:
            self._cp_error("INVALID_PARAMS", "merge_ids must be a list of 1..50 memory IDs", 400, field="merge_ids")
            return
        clean_keep = keep_id.strip()
        clean_merge: list[str] = []
        for mid in merge_ids:
            if not isinstance(mid, str) or not mid.strip() or not self._cp_reject_ctrl_chars(mid, "merge_ids"):
                if not isinstance(mid, str) or not mid.strip():
                    self._cp_error("INVALID_PARAMS", "merge_ids entries must be non-empty strings", 400, field="merge_ids")
                return
            m_str = mid.strip()
            if m_str == clean_keep:
                self._cp_error("INVALID_PARAMS", "keep_id cannot appear in merge_ids", 400, field="merge_ids")
                return
            if m_str not in clean_merge:
                clean_merge.append(m_str)

        from infra._lazy_imports import connection_pool, safe_close_db

        all_ids = [clean_keep] + clean_merge
        with getattr(self.server, "_db_lock", threading.Lock()):
            conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
            try:
                m_cols = self._cp_table_columns(conn, "memories")
                sub_expr = "data_subject_sub" if "data_subject_sub" in m_cols else "NULL"
                ph = ",".join("?" * len(all_ids))
                rows = conn.execute(
                    f"SELECT id, content, category, tags, pinned, importance, metadata, source_file, {sub_expr} "
                    f"FROM memories WHERE id IN ({ph}) AND tenant_id = ? AND deleted_at IS NULL",
                    (*all_ids, tenant_id),
                ).fetchall()
                found = {str(r[0]): r for r in rows}
                for req_id in all_ids:
                    if req_id not in found:
                        self._cp_error("NOT_FOUND", f"Memory not found: {req_id}", 404)
                        return
                # Check legal holds conflict (409) on BOTH keep_id and merge_ids (P1 #8)
                if self._cp_table_exists(conn, "gdpr_legal_holds"):
                    h_cols = self._cp_table_columns(conn, "gdpr_legal_holds")
                    if "data_subject_hash" in h_cols and "status" in h_cols:
                        from infra.gdpr import subject_hash_if_key_exists

                        hold_hashes: list[str] = []
                        for check_id in all_ids:
                            sub_val = found[check_id][8]
                            if isinstance(sub_val, str) and sub_val.strip():
                                sh = subject_hash_if_key_exists(
                                    sub_val.strip(),
                                    tenant_id,
                                    conn=conn,
                                    db_path=self.server.db_path,
                                )
                                if sh:
                                    hold_hashes.append(sh)
                        if hold_hashes:
                            h_ph = ",".join("?" * len(hold_hashes))
                            held = conn.execute(
                                f"SELECT id FROM gdpr_legal_holds WHERE tenant_id = ? AND status = 'active' "
                                f"AND released_at IS NULL AND data_subject_hash IN ({h_ph}) LIMIT 1",
                                (tenant_id, *hold_hashes),
                            ).fetchone()
                            if held is not None:
                                self._cp_error("CONFLICT", "Cannot merge memory under active legal hold", 409)
                                return
            finally:
                safe_close_db(conn)

            # Combine content/tags/metadata via saga (Hard Rule 1 & 14)
            keep_row = found[clean_keep]
            parts = [str(keep_row[1] or "").strip()]
            seen_parts = {parts[0]} if parts[0] else set()
            tags_set: list[str] = []
            try:
                kt = json.loads(keep_row[3]) if isinstance(keep_row[3], str) else list(keep_row[3] or [])
                tags_set.extend(str(t) for t in kt)
            except Exception:
                pass
            merged_meta: dict[str, Any] = {}
            try:
                km = json.loads(keep_row[6]) if isinstance(keep_row[6], str) else (keep_row[6] or {})
                if isinstance(km, dict):
                    merged_meta = dict(km)
            except Exception:
                pass
            for mid in clean_merge:
                mr = found[mid]
                mc = str(mr[1] or "").strip()
                if mc and mc not in seen_parts:
                    parts.append(mc)
                    seen_parts.add(mc)
                try:
                    mt = json.loads(mr[3]) if isinstance(mr[3], str) else list(mr[3] or [])
                    for t in mt:
                        if str(t) not in tags_set:
                            tags_set.append(str(t))
                except Exception:
                    pass
            prev_merged = list(merged_meta.get("merged_from", [])) if isinstance(merged_meta.get("merged_from"), list) else []
            for mid in clean_merge:
                if mid not in prev_merged:
                    prev_merged.append(mid)
            merged_meta["merged_from"] = prev_merged
            combined_content = "\n\n".join(p for p in parts if p)
            target_cat = str(keep_row[2] or (clean_keep.split("/", 1)[0] if "/" in clean_keep else "lessons"))
            slug = clean_keep.split("/", 1)[1] if "/" in clean_keep else clean_keep
            is_global = bool(str(keep_row[7] or "").startswith("global/") or clean_keep.startswith("global/"))
            keep_sub = keep_row[8] if isinstance(keep_row[8], str) and keep_row[8].strip() else None

            try:
                from save.pipeline import save_memory
                from save.cleanup import cleanup_memory_relations
                from memory_delete import soft_delete_note

                save_res = save_memory(
                    content=combined_content,
                    category=target_cat,
                    title_slug=slug,
                    tags=tags_set,
                    pinned=bool(keep_row[4]),
                    importance=int(keep_row[5] or 3),
                    is_global=is_global,
                    safety_wiring=True,
                    db_path=str(self.server.db_path),
                    note_id=clean_keep,
                    defer_expensive=True,
                    tenant_id=tenant_id,
                    metadata=merged_meta,
                    data_subject_sub=keep_sub,
                )
                # Abort BEFORE deleting any merge_ids if save_memory returned an error string (P1 #8)
                if not isinstance(save_res, str) or not save_res.strip() or save_res.startswith("Error [") or save_res.startswith("Error:"):
                    logger.warning("_handle_memories_merge save_memory failed for %s: %s", clean_keep, save_res)
                    if isinstance(save_res, str) and save_res.startswith("Error [AUTHORIZATION_DENIED]"):
                        self._cp_error("FORBIDDEN", "Memory merge denied", 403)
                    else:
                        self._cp_error("MERGE_FAILED", "Failed to save merged memory; source memories preserved", 500)
                    return

                deleted: list[str] = []
                for mid in clean_merge:
                    if soft_delete_note(str(self.server.db_path), mid, tenant_id=tenant_id):
                        deleted.append(mid)
                        conn2 = connection_pool.get(str(self.server.db_path), timeout=5.0)
                        try:
                            cleanup_memory_relations(conn2, mid, tenant_id=tenant_id)
                            conn2.commit()
                        finally:
                            safe_close_db(conn2)
                self.server.bump_write_epoch()
                try:
                    from infra.audit import enqueue_audit
                    enqueue_audit(
                        db_path=str(self.server.db_path),
                        tool="api_memories_merge",
                        args={"keep_id": clean_keep, "merge_ids": clean_merge, "deleted_count": len(deleted)},
                        results_count=len(deleted),
                        principal_id=principal_id,
                        tenant_id=tenant_id,
                    )
                except Exception:
                    pass
                self._cp_write_json({"ok": True, "keep_id": clean_keep, "merged_ids": deleted}, 200)
            except Exception:
                logger.exception("_handle_memories_merge failed")
                self._cp_error("INTERNAL_ERROR", "Memory merge failed", 500)

    # ── KG Facts & Embeddings 2D ──────────────────────────────────────────

    def _handle_kg_facts_list(self, qs: dict[str, list[str]]) -> None:
        t0 = time.monotonic()
        gate = self._cp_auth_gate("read", "memory")
        if gate is None:
            return
        principal_id, auth_tenant = gate
        fmt = self._cp_parse_format(qs)
        if fmt is None:
            return
        page = self._cp_parse_pagination(qs, default_limit=50, max_limit=250)
        if page is None:
            return
        limit, offset = page
        sort_res = self._cp_parse_sort(qs, _KG_FACT_SORT_FIELDS, default_sort=[("id", "desc")])
        if sort_res is None:
            return
        sql_order, sort_list = sort_res
        min_conf = self._cp_parse_float(qs.get("min_confidence", [None])[0], "min_confidence", min_val=0.0, max_val=1.0)
        if qs.get("min_confidence") and min_conf is None:
            return
        q_val = qs.get("q", [None])[0]
        pred_val = qs.get("predicate", [None])[0]
        since_val = qs.get("since", [None])[0]
        until_val = qs.get("until", [None])[0]
        for fn, val in (("q", q_val), ("predicate", pred_val), ("since", since_val), ("until", until_val)):
            if val is not None and not self._cp_reject_ctrl_chars(val, fn):
                return

        from infra._lazy_imports import connection_pool, safe_close_db

        conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
        try:
            tenant_id = self._cp_tenant_check(qs.get("tenant_id", [None])[0], auth_tenant, conn, principal_id)
            if tenant_id is None:
                return
            if not self._cp_table_exists(conn, "kg_facts"):
                if fmt == "csv":
                    self._cp_stream_csv([], ["id", "subject", "predicate", "object", "confidence"], "kg_facts.csv")
                else:
                    self._cp_write_json(self._cp_envelope([], 0, limit, offset, sort_list, tenant_id, t0), 200)
                return
            cols = self._cp_table_columns(conn, "kg_facts")
            where: list[str] = []
            params: list[Any] = []
            if "tenant_id" in cols:
                where.append("tenant_id = ?")
                params.append(tenant_id)
            if q_val:
                pat = f"%{self._cp_escape_like(q_val)}%"
                where.append("(subject LIKE ? ESCAPE '\\' OR predicate LIKE ? ESCAPE '\\' OR object LIKE ? ESCAPE '\\')")
                params.extend([pat, pat, pat])
            if pred_val:
                where.append("predicate = ?")
                params.append(pred_val)
            if min_conf is not None and "confidence" in cols:
                where.append("confidence >= ?")
                params.append(min_conf)
            if since_val and "first_seen" in cols:
                s_num = self._cp_parse_float(since_val, "since")
                if s_num is None:
                    return
                where.append("first_seen >= ?")
                params.append(s_num)
            if until_val and "last_seen" in cols:
                u_num = self._cp_parse_float(until_val, "until")
                if u_num is None:
                    return
                where.append("last_seen <= ?")
                params.append(u_num)
            where_sql = (" WHERE " + " AND ".join(where)) if where else ""
            total = int(conn.execute(f"SELECT COUNT(*) FROM kg_facts{where_sql}", params).fetchone()[0] or 0)
            fetch_limit = min(total, _MAX_EXPORT_ROWS + 1) if fmt == "csv" else limit
            fetch_offset = 0 if fmt == "csv" else offset
            if fmt == "csv" and total > _MAX_EXPORT_ROWS:
                self._cp_error("EXPORT_LIMIT_EXCEEDED", f"CSV export exceeds max {_MAX_EXPORT_ROWS} rows", 400)
                return
            cur = conn.execute(
                f"SELECT id, subject, predicate, object, confidence, first_seen, last_seen, valid_at, invalid_at, source_memory "
                f"FROM kg_facts{where_sql} ORDER BY {sql_order} LIMIT ? OFFSET ?",
                (*params, fetch_limit, fetch_offset),
            )
            fields = ["id", "subject", "predicate", "object", "confidence", "first_seen", "last_seen", "valid_at", "invalid_at", "source_memory"]
            if fmt == "csv":
                self._cp_stream_csv_cursor(cur, fields, "kg_facts.csv")
            else:
                items = [dict(zip(fields, row)) for row in cur.fetchall()]
                self._cp_write_json(self._cp_envelope(items, total, limit, offset, sort_list, tenant_id, t0), 200)
        except Exception:
            logger.exception("_handle_kg_facts_list failed")
            self._cp_error("INTERNAL_ERROR", "Failed to list KG facts", 500)
        finally:
            safe_close_db(conn)

    def _handle_kg_embeddings_2d(self, qs: dict[str, list[str]]) -> None:
        t0 = time.monotonic()
        gate = self._cp_auth_gate("read", "memory")
        if gate is None:
            return
        principal_id, auth_tenant = gate
        limit = 200
        if "limit" in qs and qs["limit"]:
            parsed = self._cp_parse_int(qs["limit"][0], "limit", min_val=1, max_val=500)
            if parsed is None:
                return
            limit = parsed
        category = qs.get("category", [None])[0]
        if category is not None and not self._cp_reject_ctrl_chars(category, "category"):
            return

        from infra._lazy_imports import connection_pool, safe_close_db

        conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
        try:
            tenant_id = self._cp_tenant_check(qs.get("tenant_id", [None])[0], auth_tenant, conn, principal_id)
            if tenant_id is None:
                return
            if not (self._cp_table_exists(conn, "memory_embeddings") and self._cp_table_exists(conn, "memories")):
                self._cp_write_json(self._cp_envelope([], 0, limit, 0, [], tenant_id, t0), 200)
                return
            where = ["m.tenant_id = ?", "m.deleted_at IS NULL"]
            params: list[Any] = [tenant_id]
            if category:
                where.append("m.category = ?")
                params.append(category)
            rows = conn.execute(
                f"SELECT m.id, m.category, m.importance, e.embedding, e.dim "
                f"FROM memory_embeddings e JOIN memories m ON m.id = e.memory_id "
                f"WHERE {' AND '.join(where)} ORDER BY e.updated_at DESC LIMIT ?",
                (*params, limit),
            ).fetchall()
            vecs: list[list[float]] = []
            meta_rows: list[tuple[str, str, int]] = []
            target_dim: int | None = None
            for mid, cat, imp, blob, dim in rows:
                if not isinstance(blob, (bytes, bytearray, memoryview)):
                    continue
                b = bytes(blob)
                if len(b) < 4 or len(b) % 4 != 0:
                    continue
                n_floats = len(b) // 4
                if target_dim is None:
                    target_dim = n_floats
                if n_floats != target_dim or n_floats > 4096:
                    continue
                vals = list(struct.unpack(f"<{n_floats}f", b))
                if not all(math.isfinite(x) for x in vals):
                    continue
                vecs.append(vals)
                meta_rows.append((str(mid), str(cat or ""), int(imp or 3)))
            coords = _project_embeddings_2d(vecs)
            items = [
                {"id": meta_rows[i][0], "category": meta_rows[i][1], "importance": meta_rows[i][2], "x": coords[i][0], "y": coords[i][1]}
                for i in range(len(meta_rows))
            ]
            self._cp_write_json(self._cp_envelope(items, len(items), limit, 0, [], tenant_id, t0), 200)
        except Exception:
            logger.exception("_handle_kg_embeddings_2d failed")
            self._cp_error("INTERNAL_ERROR", "Failed to compute 2D embeddings projection", 500)
        finally:
            safe_close_db(conn)

    # ── GDPR Subjects ─────────────────────────────────────────────────────

    def _handle_gdpr_subjects(self, qs: dict[str, list[str]]) -> None:
        t0 = time.monotonic()
        gate = self._cp_auth_gate("read", "gdpr", alt_perms=[("compliance", "gdpr-erase"), ("read", "ops")])
        if gate is None:
            return
        principal_id, auth_tenant = gate
        page = self._cp_parse_pagination(qs, default_limit=50, max_limit=250)
        if page is None:
            return
        limit, offset = page
        sort_res = self._cp_parse_sort(qs, _GDPR_SUBJECT_SORT_FIELDS, default_sort=[("memories", "desc")])
        if sort_res is None:
            return
        _sql_order, sort_list = sort_res
        q_val = qs.get("q", [None])[0]
        if q_val is not None and not self._cp_reject_ctrl_chars(q_val, "q"):
            return

        from infra._lazy_imports import connection_pool, safe_close_db

        conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
        try:
            tenant_id = self._cp_tenant_check(qs.get("tenant_id", [None])[0], auth_tenant, conn, principal_id)
            if tenant_id is None:
                return
            m_cols = self._cp_table_columns(conn, "memories")
            if "data_subject_sub" not in m_cols:
                self._cp_write_json(self._cp_envelope([], 0, limit, offset, sort_list, tenant_id, t0), 200)
                return
            where = ["tenant_id = ?", "deleted_at IS NULL", "data_subject_sub IS NOT NULL", "data_subject_sub != ''"]
            params: list[Any] = [tenant_id]
            if q_val:
                where.append("data_subject_sub LIKE ? ESCAPE '\\'")
                params.append(f"%{self._cp_escape_like(q_val)}%")
            rows = conn.execute(
                f"SELECT data_subject_sub, COUNT(*) FROM memories WHERE {' AND '.join(where)} GROUP BY data_subject_sub",
                params,
            ).fetchall()
            active_hold_hashes: set[str] = set()
            if self._cp_table_exists(conn, "gdpr_legal_holds"):
                h_cols = self._cp_table_columns(conn, "gdpr_legal_holds")
                if "data_subject_hash" in h_cols and "status" in h_cols:
                    for hr in conn.execute(
                        "SELECT DISTINCT data_subject_hash FROM gdpr_legal_holds "
                        "WHERE tenant_id = ? AND status = 'active' AND released_at IS NULL",
                        (tenant_id,),
                    ).fetchall():
                        active_hold_hashes.add(str(hr[0]))
            from infra.gdpr import subject_hash_if_key_exists

            items = []
            for sub, mem_cnt in rows:
                s = str(sub)
                s_hash = (
                    subject_hash_if_key_exists(s, tenant_id, conn=conn, db_path=self.server.db_path)
                    if active_hold_hashes
                    else None
                )
                kg_cnt = 0
                ent_cnt = 0
                bel_cnt = 0
                aud_cnt = 0
                if self._cp_table_exists(conn, "kg_facts") and "source_memory" in self._cp_table_columns(conn, "kg_facts"):
                    kg_cnt = int(conn.execute(
                        "SELECT COUNT(*) FROM kg_facts f JOIN memories m ON f.source_memory = m.id WHERE m.tenant_id = ? AND m.data_subject_sub = ?",
                        (tenant_id, s),
                    ).fetchone()[0] or 0)
                if self._cp_table_exists(conn, "kg_entities") and "tenant_id" in self._cp_table_columns(conn, "kg_entities"):
                    ent_cnt = int(conn.execute(
                        "SELECT COUNT(*) FROM kg_entities WHERE tenant_id = ? AND name LIKE ? ESCAPE '\\'",
                        (tenant_id, f"%{self._cp_escape_like(s)}%"),
                    ).fetchone()[0] or 0)
                if self._cp_table_exists(conn, "belief_assertions") and "memory_id" in self._cp_table_columns(conn, "belief_assertions"):
                    bel_cnt = int(conn.execute(
                        "SELECT COUNT(*) FROM belief_assertions b JOIN memories m ON b.memory_id = m.id "
                        "WHERE m.tenant_id = ? AND m.data_subject_sub = ?",
                        (tenant_id, s),
                    ).fetchone()[0] or 0)
                if self._cp_table_exists(conn, "memory_audit_log"):
                    aud_cnt = int(conn.execute(
                        "SELECT COUNT(*) FROM memory_audit_log WHERE tenant_id = ? AND args LIKE ? ESCAPE '\\'",
                        (tenant_id, f"%{self._cp_escape_like(s)}%"),
                    ).fetchone()[0] or 0)
                items.append(
                    {
                        "data_subject_sub": s,
                        "memories": int(mem_cnt or 0),
                        "kg_facts": kg_cnt,
                        "entities": ent_cnt,
                        "beliefs": bel_cnt,
                        "audit_rows": aud_cnt,
                        "legal_hold_active": bool(s_hash and s_hash in active_hold_hashes),
                    }
                )
            field = sort_list[0]["field"]
            rev = sort_list[0]["dir"] == "desc"
            items.sort(key=lambda d: d.get(field), reverse=rev)
            total = len(items)
            self._cp_write_json(self._cp_envelope(items[offset : offset + limit], total, limit, offset, sort_list, tenant_id, t0), 200)
        except Exception:
            logger.exception("_handle_gdpr_subjects failed")
            self._cp_error("INTERNAL_ERROR", "Failed to list GDPR subjects", 500)
        finally:
            safe_close_db(conn)

    # ── RBAC & ACL Read Endpoints ─────────────────────────────────────────

    def _handle_rbac_principals_list(self, qs: dict[str, list[str]]) -> None:
        t0 = time.monotonic()
        gate = self._cp_auth_gate("read", "ops")
        if gate is None:
            return
        principal_id, auth_tenant = gate
        fmt = self._cp_parse_format(qs)
        if fmt is None:
            return
        page = self._cp_parse_pagination(qs, default_limit=50, max_limit=250)
        if page is None:
            return
        limit, offset = page
        sort_res = self._cp_parse_sort(qs, _RBAC_PRINCIPAL_SORT_FIELDS, default_sort=[("id", "asc")])
        if sort_res is None:
            return
        sql_order, sort_list = sort_res
        q_val = qs.get("q", [None])[0]
        kind_val = qs.get("kind", [None])[0]
        for fn, val in (("q", q_val), ("kind", kind_val)):
            if val is not None and not self._cp_reject_ctrl_chars(val, fn):
                return

        from infra._lazy_imports import connection_pool, safe_close_db

        conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
        try:
            tenant_id = self._cp_tenant_check(qs.get("tenant_id", [None])[0], auth_tenant, conn, principal_id)
            if tenant_id is None:
                return
            where = ["tenant_id = ?"]
            params: list[Any] = [tenant_id]
            if q_val:
                pat = f"%{self._cp_escape_like(q_val)}%"
                where.append("(id LIKE ? ESCAPE '\\' OR COALESCE(display_name,'') LIKE ? ESCAPE '\\')")
                params.extend([pat, pat])
            if kind_val:
                where.append("kind = ?")
                params.append(kind_val)
            where_sql = " AND ".join(where)
            total = int(conn.execute(f"SELECT COUNT(*) FROM principals WHERE {where_sql}", params).fetchone()[0] or 0)
            if fmt == "csv" and total > _MAX_EXPORT_ROWS:
                self._cp_error("EXPORT_LIMIT_EXCEEDED", f"CSV export exceeds max {_MAX_EXPORT_ROWS} rows", 400)
                return
            fl, fo = (total, 0) if fmt == "csv" else (limit, offset)
            cur = conn.execute(
                f"SELECT id, kind, display_name, tenant_id, created_at FROM principals WHERE {where_sql} ORDER BY {sql_order} LIMIT ? OFFSET ?",
                (*params, fl, fo),
            )
            fields = ["id", "kind", "display_name", "tenant_id", "created_at"]
            if fmt == "csv":
                self._cp_stream_csv_cursor(cur, fields, "rbac_principals.csv")
            else:
                items = [dict(zip(fields, r)) for r in cur.fetchall()]
                self._cp_write_json(self._cp_envelope(items, total, limit, offset, sort_list, tenant_id, t0), 200)
        except Exception:
            logger.exception("_handle_rbac_principals_list failed")
            self._cp_error("INTERNAL_ERROR", "Failed to list RBAC principals", 500)
        finally:
            safe_close_db(conn)

    def _handle_rbac_roles_list(self, qs: dict[str, list[str]]) -> None:
        t0 = time.monotonic()
        gate = self._cp_auth_gate("read", "ops")
        if gate is None:
            return
        principal_id, auth_tenant = gate
        page = self._cp_parse_pagination(qs, default_limit=50, max_limit=250)
        if page is None:
            return
        limit, offset = page
        sort_res = self._cp_parse_sort(qs, _RBAC_ROLE_SORT_FIELDS, default_sort=[("id", "asc")])
        if sort_res is None:
            return
        sql_order, sort_list = sort_res
        q_val = qs.get("q", [None])[0]
        if q_val is not None and not self._cp_reject_ctrl_chars(q_val, "q"):
            return

        from infra._lazy_imports import connection_pool, safe_close_db

        conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
        try:
            tenant_id = self._cp_tenant_check(qs.get("tenant_id", [None])[0], auth_tenant, conn, principal_id)
            if tenant_id is None:
                return
            where = ["tenant_id = ?"]
            params: list[Any] = [tenant_id]
            if q_val:
                pat = f"%{self._cp_escape_like(q_val)}%"
                where.append("(id LIKE ? ESCAPE '\\' OR name LIKE ? ESCAPE '\\')")
                params.extend([pat, pat])
            where_sql = " AND ".join(where)
            total = int(conn.execute(f"SELECT COUNT(*) FROM roles WHERE {where_sql}", params).fetchone()[0] or 0)
            rows = conn.execute(
                f"SELECT id, name, description, tenant_id, created_at FROM roles WHERE {where_sql} ORDER BY {sql_order} LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
            fields = ["id", "name", "description", "tenant_id", "created_at"]
            items = [dict(zip(fields, r)) for r in rows]
            self._cp_write_json(self._cp_envelope(items, total, limit, offset, sort_list, tenant_id, t0), 200)
        except Exception:
            logger.exception("_handle_rbac_roles_list failed")
            self._cp_error("INTERNAL_ERROR", "Failed to list RBAC roles", 500)
        finally:
            safe_close_db(conn)

    def _handle_rbac_policies_list(self, qs: dict[str, list[str]]) -> None:
        t0 = time.monotonic()
        gate = self._cp_auth_gate("read", "ops")
        if gate is None:
            return
        principal_id, auth_tenant = gate
        page = self._cp_parse_pagination(qs, default_limit=50, max_limit=250)
        if page is None:
            return
        limit, offset = page
        sort_res = self._cp_parse_sort(qs, _RBAC_POLICY_SORT_FIELDS, default_sort=[("id", "asc")])
        if sort_res is None:
            return
        sql_order, sort_list = sort_res
        filters = {k: qs.get(k, [None])[0] for k in ("role_id", "action", "resource", "effect")}
        for k, v in filters.items():
            if v is not None and not self._cp_reject_ctrl_chars(v, k):
                return
        if filters["effect"] is not None and filters["effect"].lower() not in ("allow", "deny"):
            self._cp_error("INVALID_PARAMS", "effect must be allow or deny", 400, field="effect")
            return

        from infra._lazy_imports import connection_pool, safe_close_db

        conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
        try:
            tenant_id = self._cp_tenant_check(qs.get("tenant_id", [None])[0], auth_tenant, conn, principal_id)
            if tenant_id is None:
                return
            p_cols = self._cp_table_columns(conn, "policies")
            eff_expr = "p.effect" if "effect" in p_cols else "'allow'"
            where = ["r.tenant_id = ?"]
            params: list[Any] = [tenant_id]
            for col in ("role_id", "action", "resource"):
                if filters[col] is not None:
                    where.append(f"p.{col} = ?")
                    params.append(filters[col])
            if filters["effect"] is not None and "effect" in p_cols:
                where.append("p.effect = ?")
                params.append(filters["effect"].lower())
            where_sql = " AND ".join(where)
            total = int(conn.execute(
                f"SELECT COUNT(*) FROM policies p JOIN roles r ON r.id = p.role_id WHERE {where_sql}",
                params,
            ).fetchone()[0] or 0)
            order_sql = ", ".join(f"p.{_RBAC_POLICY_SORT_FIELDS[s['field']]} {s['dir'].upper()}" for s in sort_list)
            rows = conn.execute(
                f"SELECT p.id, p.role_id, p.resource, p.action, {eff_expr}, p.created_at "
                f"FROM policies p JOIN roles r ON r.id = p.role_id WHERE {where_sql} ORDER BY {order_sql} LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
            fields = ["id", "role_id", "resource", "action", "effect", "created_at"]
            items = [dict(zip(fields, r)) for r in rows]
            self._cp_write_json(self._cp_envelope(items, total, limit, offset, sort_list, tenant_id, t0), 200)
        except Exception:
            logger.exception("_handle_rbac_policies_list failed")
            self._cp_error("INTERNAL_ERROR", "Failed to list RBAC policies", 500)
        finally:
            safe_close_db(conn)

    def _handle_rbac_bindings_list(self, qs: dict[str, list[str]]) -> None:
        t0 = time.monotonic()
        gate = self._cp_auth_gate("read", "ops")
        if gate is None:
            return
        principal_id, auth_tenant = gate
        page = self._cp_parse_pagination(qs, default_limit=50, max_limit=250)
        if page is None:
            return
        limit, offset = page
        sort_res = self._cp_parse_sort(qs, _RBAC_BINDING_SORT_FIELDS, default_sort=[("id", "asc")])
        if sort_res is None:
            return
        _sql_order, sort_list = sort_res
        p_filter = qs.get("principal_id", [None])[0]
        r_filter = qs.get("role_id", [None])[0]
        for fn, val in (("principal_id", p_filter), ("role_id", r_filter)):
            if val is not None and not self._cp_reject_ctrl_chars(val, fn):
                return

        from infra._lazy_imports import connection_pool, safe_close_db

        conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
        try:
            tenant_id = self._cp_tenant_check(qs.get("tenant_id", [None])[0], auth_tenant, conn, principal_id)
            if tenant_id is None:
                return
            where = ["p.tenant_id = ?"]
            params: list[Any] = [tenant_id]
            if p_filter is not None:
                where.append("rb.principal_id = ?")
                params.append(p_filter)
            if r_filter is not None:
                where.append("rb.role_id = ?")
                params.append(r_filter)
            where_sql = " AND ".join(where)
            total = int(conn.execute(
                f"SELECT COUNT(*) FROM role_bindings rb JOIN principals p ON p.id = rb.principal_id WHERE {where_sql}",
                params,
            ).fetchone()[0] or 0)
            order_sql = ", ".join(f"rb.{_RBAC_BINDING_SORT_FIELDS[s['field']]} {s['dir'].upper()}" for s in sort_list)
            rows = conn.execute(
                f"SELECT rb.id, rb.principal_id, rb.role_id, rb.granted_at, rb.granted_by "
                f"FROM role_bindings rb JOIN principals p ON p.id = rb.principal_id WHERE {where_sql} ORDER BY {order_sql} LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
            fields = ["id", "principal_id", "role_id", "granted_at", "granted_by"]
            items = [dict(zip(fields, r)) for r in rows]
            self._cp_write_json(self._cp_envelope(items, total, limit, offset, sort_list, tenant_id, t0), 200)
        except Exception:
            logger.exception("_handle_rbac_bindings_list failed")
            self._cp_error("INTERNAL_ERROR", "Failed to list RBAC bindings", 500)
        finally:
            safe_close_db(conn)

    def _handle_rbac_matrix(self, qs: dict[str, list[str]]) -> None:
        t0 = time.monotonic()
        gate = self._cp_auth_gate("read", "ops")
        if gate is None:
            return
        principal_id, auth_tenant = gate
        target_principal = qs.get("principal_id", [None])[0]
        if target_principal is not None and not self._cp_reject_ctrl_chars(target_principal, "principal_id"):
            return

        from infra._lazy_imports import connection_pool, safe_close_db

        conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
        try:
            tenant_id = self._cp_tenant_check(qs.get("tenant_id", [None])[0], auth_tenant, conn, principal_id)
            if tenant_id is None:
                return
            where = ["tenant_id = ?"]
            params: list[Any] = [tenant_id]
            if target_principal:
                where.append("id = ?")
                params.append(target_principal)
            principals = conn.execute(
                f"SELECT id, kind, display_name FROM principals WHERE {' AND '.join(where)} ORDER BY id ASC LIMIT 250",
                params,
            ).fetchall()
            p_cols = self._cp_table_columns(conn, "policies")
            eff_expr = "pol.effect" if "effect" in p_cols else "'allow'"
            matrix: list[dict[str, Any]] = []
            for pid, kind, dname in principals:
                roles = [
                    r[0] for r in conn.execute(
                        "SELECT role_id FROM role_bindings WHERE principal_id = ? ORDER BY role_id ASC",
                        (pid,),
                    ).fetchall()
                ]
                policies = [
                    {"role_id": r[0], "resource": r[1], "action": r[2], "effect": r[3]}
                    for r in conn.execute(
                        f"SELECT pol.role_id, pol.resource, pol.action, {eff_expr} "
                        "FROM policies pol JOIN role_bindings rb ON rb.role_id = pol.role_id "
                        "WHERE rb.principal_id = ? ORDER BY pol.resource, pol.action",
                        (pid,),
                    ).fetchall()
                ]
                overrides = [
                    {"resource_id": r[0], "action": r[1], "effect": r[2]}
                    for r in conn.execute(
                        "SELECT resource_id, action, effect FROM acl_overrides WHERE principal_id = ? ORDER BY resource_id, action",
                        (pid,),
                    ).fetchall()
                ]
                matrix.append(
                    {
                        "principal_id": pid,
                        "kind": kind,
                        "display_name": dname,
                        "roles": roles,
                        "policies": policies,
                        "acl_overrides": overrides,
                    }
                )
            self._cp_write_json(
                {
                    "items": matrix,
                    "total": len(matrix),
                    "meta": {"tenant_id": tenant_id, "took_ms": round((time.monotonic() - t0) * 1000, 2)},
                },
                200,
            )
        except Exception:
            logger.exception("_handle_rbac_matrix failed")
            self._cp_error("INTERNAL_ERROR", "Failed to build RBAC permission matrix", 500)
        finally:
            safe_close_db(conn)

    def _handle_acl_rules_list(self, qs: dict[str, list[str]]) -> None:
        t0 = time.monotonic()
        gate = self._cp_auth_gate("read", "ops")
        if gate is None:
            return
        principal_id, auth_tenant = gate
        page = self._cp_parse_pagination(qs, default_limit=50, max_limit=250)
        if page is None:
            return
        limit, offset = page
        sort_res = self._cp_parse_sort(qs, _ACL_RULE_SORT_FIELDS, default_sort=[("id", "asc")])
        if sort_res is None:
            return
        _sql_order, sort_list = sort_res
        filters = {k: qs.get(k, [None])[0] for k in ("principal_id", "resource_id", "action", "effect")}
        for k, v in filters.items():
            if v is not None and not self._cp_reject_ctrl_chars(v, k):
                return
        if filters["effect"] is not None and filters["effect"].lower() not in ("allow", "deny"):
            self._cp_error("INVALID_PARAMS", "effect must be allow or deny", 400, field="effect")
            return

        from infra._lazy_imports import connection_pool, safe_close_db

        conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
        try:
            tenant_id = self._cp_tenant_check(qs.get("tenant_id", [None])[0], auth_tenant, conn, principal_id)
            if tenant_id is None:
                return
            where = ["p.tenant_id = ?"]
            params: list[Any] = [tenant_id]
            for col in ("principal_id", "resource_id", "action"):
                if filters[col] is not None:
                    where.append(f"a.{col} = ?")
                    params.append(filters[col])
            if filters["effect"] is not None:
                where.append("a.effect = ?")
                params.append(filters["effect"].lower())
            where_sql = " AND ".join(where)
            total = int(conn.execute(
                f"SELECT COUNT(*) FROM acl_overrides a JOIN principals p ON p.id = a.principal_id WHERE {where_sql}",
                params,
            ).fetchone()[0] or 0)
            order_sql = ", ".join(f"a.{_ACL_RULE_SORT_FIELDS[s['field']]} {s['dir'].upper()}" for s in sort_list)
            rows = conn.execute(
                f"SELECT a.id, a.principal_id, a.resource_id, a.action, a.effect, a.granted_at, a.granted_by "
                f"FROM acl_overrides a JOIN principals p ON p.id = a.principal_id WHERE {where_sql} ORDER BY {order_sql} LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
            fields = ["id", "principal_id", "resource_id", "action", "effect", "granted_at", "granted_by"]
            items = [dict(zip(fields, r)) for r in rows]
            self._cp_write_json(self._cp_envelope(items, total, limit, offset, sort_list, tenant_id, t0), 200)
        except Exception:
            logger.exception("_handle_acl_rules_list failed")
            self._cp_error("INTERNAL_ERROR", "Failed to list ACL rules", 500)
        finally:
            safe_close_db(conn)

    # ── Audit Sinks, DLQ & Chain Verify Aliases ───────────────────────────

    def _handle_audit_sinks(self, qs: dict[str, list[str]]) -> None:
        t0 = time.monotonic()
        gate = self._cp_auth_gate("read", "audit", alt_perms=[("read", "ops")])
        if gate is None:
            return
        principal_id, auth_tenant = gate
        from infra._lazy_imports import connection_pool, safe_close_db

        explicit_tenant = qs.get("tenant_id", [None])[0]
        conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
        try:
            tenant_id = self._cp_tenant_check(explicit_tenant, auth_tenant, conn, principal_id)
            if tenant_id is None:
                return
            is_global = self._cp_is_global_admin(conn, principal_id)
        finally:
            safe_close_db(conn)
        filter_by_tenant = (not is_global) or (explicit_tenant is not None)
        try:
            from infra.audit_sink import _get_sinks, get_sink_drop_metrics, resolve_dead_letter_path

            sinks_out = []
            for sink in _get_sinks():
                sinks_out.append(
                    {
                        "name": type(sink).__name__,
                        "healthy": not bool(getattr(sink, "_last_emit_failed", False)),
                    }
                )
            dlq_path = resolve_dead_letter_path()
            dlq_size = 0
            if dlq_path.exists() and dlq_path.is_file():
                try:
                    with open(dlq_path, "r", encoding="utf-8") as fh:
                        for raw in fh:
                            line = raw.strip()
                            if not line:
                                continue
                            if not filter_by_tenant:
                                dlq_size += 1
                                continue
                            try:
                                entry = json.loads(line)
                            except (ValueError, TypeError):
                                continue
                            if not isinstance(entry, dict):
                                continue
                            ev = entry.get("event") if isinstance(entry.get("event"), dict) else {}
                            ev_tenant = str(ev.get("tenant_id") or "default").strip() or "default"
                            if ev_tenant == tenant_id:
                                dlq_size += 1
                except Exception:
                    dlq_size = 0
            self._cp_write_json(
                {
                    "sinks": sinks_out,
                    "drop_counters": get_sink_drop_metrics() if not filter_by_tenant else {},
                    "dead_letter_count": dlq_size,
                    "meta": {"tenant_id": tenant_id, "took_ms": round((time.monotonic() - t0) * 1000, 2)},
                },
                200,
            )
        except Exception:
            logger.exception("_handle_audit_sinks failed")
            self._cp_error("INTERNAL_ERROR", "Failed to inspect audit sinks", 500)

    def _handle_audit_dead_letter_list(self, qs: dict[str, list[str]]) -> None:
        t0 = time.monotonic()
        gate = self._cp_auth_gate("read", "audit", alt_perms=[("read", "ops")])
        if gate is None:
            return
        principal_id, auth_tenant = gate
        page = self._cp_parse_pagination(qs, default_limit=50, max_limit=250)
        if page is None:
            return
        limit, offset = page
        sink_filter = qs.get("sink", [None])[0]
        if sink_filter is not None and not self._cp_reject_ctrl_chars(sink_filter, "sink"):
            return

        from infra._lazy_imports import connection_pool, safe_close_db
        from infra.audit_sink import resolve_dead_letter_path

        explicit_tenant = qs.get("tenant_id", [None])[0]
        conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
        try:
            tenant_id = self._cp_tenant_check(explicit_tenant, auth_tenant, conn, principal_id)
            if tenant_id is None:
                return
            is_global = self._cp_is_global_admin(conn, principal_id)
        finally:
            safe_close_db(conn)

        filter_by_tenant = (not is_global) or (explicit_tenant is not None)
        items: list[dict[str, Any]] = []
        dlq_path = resolve_dead_letter_path()
        if dlq_path.exists() and dlq_path.is_file():
            try:
                with open(dlq_path, "r", encoding="utf-8") as fh:
                    for raw in fh:
                        line = raw.strip()
                        if not line:
                            continue
                        try:
                            entry = json.loads(line)
                        except (ValueError, TypeError):
                            continue
                        if not isinstance(entry, dict):
                            continue
                        if sink_filter and entry.get("sink") != sink_filter:
                            continue
                        ev = entry.get("event") if isinstance(entry.get("event"), dict) else {}
                        ev_tenant = str(ev.get("tenant_id") or "default").strip() or "default"
                        if filter_by_tenant and ev_tenant != tenant_id:
                            continue
                        items.append(self._cp_redact(entry))
            except Exception:
                logger.exception("_handle_audit_dead_letter_list read failed")
                self._cp_error("INTERNAL_ERROR", "Failed to read dead-letter queue", 500)
                return
        total = len(items)
        self._cp_write_json(self._cp_envelope(items[offset : offset + limit], total, limit, offset, [], tenant_id, t0), 200)

    def _handle_audit_verify_chain_alias(self, qs: dict[str, list[str]]) -> None:
        gate = self._cp_auth_gate("read", "audit", alt_perms=[("read", "ops")])
        if gate is None:
            return
        self._handle_audit_chain_verify(qs)

    def _handle_audit_dead_letter_replay_alias(self) -> None:
        gate = self._cp_auth_gate("admin", "ops")
        if gate is None:
            return
        self._handle_audit_dead_letter_replay()


__all__ = ["ControlPlaneMixin", "_cp_decode_cursor", "_cp_encode_cursor"]
