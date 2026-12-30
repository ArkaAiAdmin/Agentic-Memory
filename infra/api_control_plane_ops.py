"""Control-Plane Operations, Backups, Coordination, Config & Compliance Mixin (Wave 4).

Init-free mixin composed into :class:`infra.api_control_plane.ControlPlaneMixin`.
Zero raw writes to ``memories`` (Rule 1), zero ``ALTER TABLE`` (Rule 4), and
strict redaction of secrets, host paths, and stack traces (Rule 18).
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import tempfile
import time
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, Any

logger = logging.getLogger(__name__)

_BACKUP_ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._\-]{0,127}\Z")
_JOB_NAME_RE = re.compile(r"\A[a-zA-Z0-9][a-zA-Z0-9_\-]{0,63}\Z")
_FLAG_KEY_RE = re.compile(r"\A[a-zA-Z][a-zA-Z0-9_.\-]{0,95}\Z")

_SECRET_KEY_SUBSTRINGS = (
    "token",
    "secret",
    "private_jwk",
    "api_key",
    "apikey",
    "password",
    "passwd",
    "bearer",
    "credential",
    "kek",
    "signing_key",
    "hmac_key",
    "authorization",
    "client_secret",
    "private_key",
)

_SCHEMA_TABLE_ALLOWLIST = frozenset({
    "memories",
    "memory_chunks",
    "memory_embeddings",
    "memory_chunk_embeddings",
    "memory_audit_log",
    "memory_ctr_feedback",
    "memory_search_interaction",
    "memory_revision_log",
    "memory_skills",
    "memory_events",
    "memory_archive",
    "kg_entities",
    "kg_edges",
    "kg_facts",
    "kg_entity_crdt",
    "kg_edge_crdt",
    "belief_assertions",
    "belief_review_queue",
    "backlinks",
    "sessions",
    "decision_threads",
    "shared_tasks",
    "project_state",
    "agent_messages",
    "system_locks",
    "file_locks",
    "agent_registry_crdt",
    "agent_heartbeats",
    "coordination_audit",
    "cron_runs",
    "cron_task_timeouts",
    "task_queue",
    "principals",
    "principal_identities",
    "roles",
    "role_bindings",
    "policies",
    "acl_overrides",
    "principal_roles_audit",
    "gdpr_requests",
    "gdpr_legal_holds",
    "gdpr_erasure_tombstones",
    "audit_chain_checkpoints",
    "audit_chain_watermarks",
    "audit_retention_control",
    "sync_log",
    "ui_state_inventory",
    "memory_vec_keys",
    "shared_memories",
    "schema_version",
})

_JOB_SORT_FIELDS = {
    "name": "name",
    "freq": "freq",
    "status": "last_status",
    "last_run_at": "last_run_at",
    "run_count": "run_count",
}
_BACKUP_SORT_FIELDS = {
    "id": "id",
    "created_at": "created_at",
    "size_bytes": "size_bytes",
    "encrypted": "encrypted",
}
_COORD_AGENT_SORT_FIELDS = {
    "agent_id": "agent_id",
    "display_name": "display_name",
    "last_seen": "last_seen",
    "logical_clock": "logical_clock",
    "tenant_id": "tenant_id",
}
_COORD_LOCK_SORT_FIELDS = {
    "lock_key": "lock_key",
    "holder_id": "holder_id",
    "acquired_at": "acquired_at",
    "expires_at": "expires_at",
}
_COORD_TASK_SORT_FIELDS = {
    "id": "id",
    "project_id": "project_id",
    "task_type": "task_type",
    "status": "status",
    "created_at": "created_at",
    "updated_at": "updated_at",
}
_COORD_MSG_SORT_FIELDS = {
    "id": "id",
    "from_agent": "from_agent",
    "to_agent": "to_agent",
    "message_type": "message_type",
    "status": "status",
    "created_at": "created_at",
}
_COORD_AUDIT_SORT_FIELDS = {
    "id": "id",
    "timestamp": "timestamp",
    "action": "action",
    "agent_id": "agent_id",
}

_NON_PATCHABLE_FLAGS = frozenset({
    "memory_db_path",
    "general.db_path",
    "db_path",
    "memory_dir",
    "host",
    "listen_host",
    "sync.listen_host",
    "server.host",
})


def _is_secret_key(key: str) -> bool:
    lk = key.lower()
    return any(tok in lk for tok in _SECRET_KEY_SUBSTRINGS)


def _is_non_patchable_flag(key: str) -> bool:
    lk = key.strip().lower()
    if lk in _NON_PATCHABLE_FLAGS:
        return True
    if lk.endswith("_path") or lk.endswith(".db_path") or lk.endswith(".path"):
        return True
    if lk.endswith("_dir") or lk.endswith(".dir"):
        return True
    return False


def _job_task_type(name: str, spec: dict[str, Any]) -> str:
    """Extract canonical worker task_type from JOBS[name]['args'] --task-type."""
    args = spec.get("args") or []
    if isinstance(args, (list, tuple)):
        for idx, tok in enumerate(args):
            if tok == "--task-type" and idx + 1 < len(args):
                val = str(args[idx + 1]).strip()
                if val:
                    return val
    return name


def _toml_key_tok(key: str) -> str:
    return key if re.fullmatch(r"[A-Za-z0-9_\-]+", key) else f'"{_toml_escape_str(key)}"'


def _toml_escape_str(val: str) -> str:
    out: list[str] = []
    for ch in val:
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\b":
            out.append("\\b")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\f":
            out.append("\\f")
        elif ch == "\r":
            out.append("\\r")
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    return "".join(out)


def _is_array_of_tables(val: Any) -> bool:
    return isinstance(val, list) and len(val) > 0 and all(isinstance(item, dict) for item in val)


def _toml_format_value(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError("Non-finite float cannot be serialized to TOML")
        return repr(val)
    if isinstance(val, str):
        return f'"{_toml_escape_str(val)}"'
    if isinstance(val, list):
        return "[" + ", ".join(_toml_format_value(v) for v in val) + "]"
    raise ValueError(f"Unsupported TOML value type: {type(val).__name__}")


def _serialize_toml(data: dict[str, Any]) -> str:
    """Safe TOML serializer supporting flat keys, nested tables, and [[array.of.tables]]."""
    lines: list[str] = []
    tables: list[tuple[str, dict[str, Any]]] = []
    array_tables: list[tuple[str, list[dict[str, Any]]]] = []
    for k, v in data.items():
        if isinstance(v, dict):
            tables.append((k, v))
        elif _is_array_of_tables(v):
            array_tables.append((k, v))
        elif v is not None:
            lines.append(f"{_toml_key_tok(k)} = {_toml_format_value(v)}")
    for prefix, sub in tables:
        _emit_toml_table(lines, prefix, sub)
    for arr_prefix, items in array_tables:
        _emit_toml_array_table(lines, arr_prefix, items)
    return "\n".join(lines).strip() + "\n"


def _emit_toml_array_table(lines: list[str], prefix: str, items: list[dict[str, Any]]) -> None:
    for item in items:
        if lines:
            lines.append("")
        lines.append(f"[[{prefix}]]")
        nested: list[tuple[str, dict[str, Any]]] = []
        sub_arrays: list[tuple[str, list[dict[str, Any]]]] = []
        for k, v in item.items():
            if isinstance(v, dict):
                nested.append((f"{prefix}.{k}", v))
            elif _is_array_of_tables(v):
                sub_arrays.append((f"{prefix}.{k}", v))
            elif v is not None:
                lines.append(f"{_toml_key_tok(k)} = {_toml_format_value(v)}")
        for sub_prefix, sub_table in nested:
            _emit_toml_table(lines, sub_prefix, sub_table)
        for sub_arr_prefix, sub_items in sub_arrays:
            _emit_toml_array_table(lines, sub_arr_prefix, sub_items)


def _emit_toml_table(lines: list[str], prefix: str, table: dict[str, Any]) -> None:
    scalars: list[tuple[str, Any]] = []
    nested: list[tuple[str, dict[str, Any]]] = []
    array_tables: list[tuple[str, list[dict[str, Any]]]] = []
    for k, v in table.items():
        if isinstance(v, dict):
            nested.append((f"{prefix}.{k}", v))
        elif _is_array_of_tables(v):
            array_tables.append((f"{prefix}.{k}", v))
        elif v is not None:
            scalars.append((k, v))
    if scalars or (not nested and not array_tables):
        if lines:
            lines.append("")
        lines.append(f"[{prefix}]")
        for k, v in scalars:
            lines.append(f"{_toml_key_tok(k)} = {_toml_format_value(v)}")
    for arr_prefix, items in array_tables:
        _emit_toml_array_table(lines, arr_prefix, items)
    for sub_prefix, sub_table in nested:
        _emit_toml_table(lines, sub_prefix, sub_table)


def _atomic_write_toml(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, text.encode("utf-8"))
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(str(tmp_path), str(path))
    except Exception:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _resolve_backup_dir(db_path: Path) -> Path:
    return db_path.parent / "backups"


def _resolve_contained_backup(backup_dir: Path, backup_id: str) -> tuple[Path | None, str | None]:
    """Validate strict backup ID and realpath containment inside backup_dir."""
    if not backup_id or any(ch in backup_id for ch in ("\x00", "\r", "\n", "/", "\\")) or ".." in backup_id:
        return None, "Invalid backup id"
    if not _BACKUP_ID_RE.fullmatch(backup_id):
        return None, "Invalid backup id format"
    root_real = os.path.realpath(str(backup_dir))
    candidate = backup_dir / backup_id
    if candidate.is_symlink():
        return None, "Symlinked backup paths are forbidden"
    target_real = os.path.realpath(str(candidate))
    try:
        common = os.path.commonpath([root_real, target_real])
    except ValueError:
        return None, "Invalid backup path domain"
    if common != root_real or target_real == root_real:
        return None, "Backup path escapes backup directory"
    return Path(target_real), None


def _read_sha256_sidecar(path: Path) -> str | None:
    """Read verified hex SHA-256 from sidecar file without hashing large backups inline."""
    sidecar = Path(str(path) + ".sha256")
    if sidecar.exists() and sidecar.is_file() and not sidecar.is_symlink():
        try:
            token = sidecar.read_text(encoding="utf-8").strip().split()[0]
            if re.fullmatch(r"[0-9a-fA-F]{64}", token):
                return token.lower()
        except Exception:
            pass
    return None


class ControlPlaneOpsMixin:
    """Ops, backups, coordination, config, observability summary, and compliance routes."""

    if TYPE_CHECKING:
        server: Any
        _cp_auth_gate: Any
        _cp_envelope: Any
        _cp_error: Any
        _cp_escape_like: Any
        _cp_parse_int: Any
        _cp_parse_pagination: Any
        _cp_parse_sort: Any
        _cp_read_json_obj: Any
        _cp_redact: Any
        _cp_reject_ctrl_chars: Any
        _cp_table_columns: Any
        _cp_table_exists: Any
        _cp_tenant_check: Any
        _cp_write_json: Any
        _handle_audit_chain_verify: Any
        _handle_audit_dead_letter_replay: Any

    def _cp_config_path(self) -> Path:
        try:
            from infra.config import _config_toml_path
            return Path(_config_toml_path())
        except Exception:
            pass
        db_parent = Path(str(self.server.db_path)).parent
        for candidate in (db_parent / "memory.toml", db_parent.parent / "memory.toml"):
            if candidate.exists():
                return candidate
        return db_parent.parent / "memory.toml"

    def _cp_require_global_admin(self, conn: Any, principal_id: str) -> bool:
        if self._cp_is_global_admin(conn, principal_id):
            return True
        self._cp_error(
            "FORBIDDEN",
            "Forbidden: host-global operation requires global admin privileges",
            403,
            required_permission="global:admin",
        )
        return False

    # ── Observability summary & Schema tables ─────────────────────────────

    def _handle_observability_summary(self, qs: dict[str, list[str]]) -> None:
        t0 = time.monotonic()
        gate = self._cp_auth_gate("read", "ops")
        if gate is None:
            return
        principal_id, auth_tenant = gate
        from infra._lazy_imports import connection_pool, safe_close_db

        conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
        try:
            explicit_tenant = qs.get("tenant_id", [None])[0]
            tenant_id = self._cp_tenant_check(explicit_tenant, auth_tenant, conn, principal_id)
            if tenant_id is None:
                return
            is_global = self._cp_is_global_admin(conn, principal_id)
            unscoped_global = is_global and explicit_tenant is None

            corpus: dict[str, Any] = {"memories_active": 0, "memories_deleted": 0, "kg_facts": 0, "kg_entities": 0, "beliefs": 0}
            if self._cp_table_exists(conn, "memories"):
                if unscoped_global:
                    r = conn.execute(
                        "SELECT SUM(CASE WHEN deleted_at IS NULL THEN 1 ELSE 0 END), "
                        "SUM(CASE WHEN deleted_at IS NOT NULL THEN 1 ELSE 0 END) FROM memories"
                    ).fetchone()
                else:
                    r = conn.execute(
                        "SELECT SUM(CASE WHEN deleted_at IS NULL THEN 1 ELSE 0 END), "
                        "SUM(CASE WHEN deleted_at IS NOT NULL THEN 1 ELSE 0 END) FROM memories WHERE tenant_id = ?",
                        (tenant_id,),
                    ).fetchone()
                corpus["memories_active"] = int((r[0] if r else 0) or 0)
                corpus["memories_deleted"] = int((r[1] if r else 0) or 0)

            for key, tbl in (("kg_facts", "kg_facts"), ("kg_entities", "kg_entities"), ("beliefs", "belief_assertions")):
                if self._cp_table_exists(conn, tbl):
                    cols = self._cp_table_columns(conn, tbl)
                    if "tenant_id" in cols and not unscoped_global:
                        cnt = conn.execute(f"SELECT COUNT(*) FROM {tbl} WHERE tenant_id = ?", (tenant_id,)).fetchone()
                        corpus[key] = int((cnt[0] if cnt else 0) or 0)
                    elif is_global and unscoped_global:
                        cnt = conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()
                        corpus[key] = int((cnt[0] if cnt else 0) or 0)
                    elif is_global:
                        corpus[key] = 0
                    else:
                        corpus[key] = 0

            errors_24h = 0
            if self._cp_table_exists(conn, "memory_audit_log"):
                if unscoped_global:
                    r = conn.execute(
                        "SELECT COUNT(*) FROM memory_audit_log WHERE error IS NOT NULL AND ts >= strftime('%s','now') - 86400"
                    ).fetchone()
                else:
                    r = conn.execute(
                        "SELECT COUNT(*) FROM memory_audit_log WHERE error IS NOT NULL AND tenant_id = ? AND ts >= strftime('%s','now') - 86400",
                        (tenant_id,),
                    ).fetchone()
                errors_24h = int((r[0] if r else 0) or 0)

            task_stats: dict[str, int] | None = None
            backup_info: dict[str, Any] | None = None
            db_size_bytes: int | None = None
            if is_global:
                task_stats = {}
                if self._cp_table_exists(conn, "task_queue"):
                    for st, c in conn.execute("SELECT status, COUNT(*) FROM task_queue GROUP BY status").fetchall():
                        task_stats[str(st or "unknown")] = int(c or 0)
                db_p = Path(str(self.server.db_path))
                try:
                    if db_p.exists() and db_p.is_file():
                        db_size_bytes = int(db_p.stat().st_size)
                except OSError:
                    db_size_bytes = None
                backup_dir = _resolve_backup_dir(db_p)
                backup_count = 0
                last_backup_ts: float | None = None
                if backup_dir.exists() and backup_dir.is_dir():
                    for p in backup_dir.iterdir():
                        if p.is_file() and not p.is_symlink() and (p.name.endswith(".db.gz.enc") or p.name.endswith(".db.gz")):
                            backup_count += 1
                            mt = p.stat().st_mtime
                            if last_backup_ts is None or mt > last_backup_ts:
                                last_backup_ts = mt
                backup_info = {"count": backup_count, "last_backup_ts": last_backup_ts}

            siem_drops: dict[str, int] = {}
            if is_global:
                try:
                    from infra.audit_sink import get_sink_drop_metrics
                    siem_drops = get_sink_drop_metrics()
                except Exception:
                    pass

            drift_summary: dict[str, Any] = {"available": False, "critical_count": 0, "total_flags": 0}
            try:
                from infra.config_drift import build_drift_report
                rep = build_drift_report()
                drift_summary = {
                    "available": True,
                    "has_drift": bool(rep.has_any_drift()),
                    "has_any_drift": bool(rep.has_any_drift()),
                    "critical_count": len(rep.critical_drift()),
                    "total_flags": int(rep.total_flags),
                }
            except Exception:
                pass

            payload: dict[str, Any] = {
                "corpus": corpus,
                "journal": {"enabled": bool(os.environ.get("MEMORY_WRITE_JOURNAL_ENABLED", "1") != "0")},
                "worker": {"task_queue": task_stats},
                "siem": {"drop_counters": siem_drops},
                "backups": backup_info,
                "db_size_bytes": db_size_bytes,
                "drift": drift_summary,
                "errors_24h": errors_24h,
                "meta": {"tenant_id": tenant_id, "took_ms": round((time.monotonic() - t0) * 1000, 2)},
            }
            self._cp_write_json(self._cp_redact(payload), 200)
        except Exception:
            logger.exception("_handle_observability_summary failed")
            self._cp_error("INTERNAL_ERROR", "Failed to build observability summary", 500)
        finally:
            safe_close_db(conn)

    def _handle_schema_tables(self, qs: dict[str, list[str]]) -> None:
        t0 = time.monotonic()
        gate = self._cp_auth_gate("read", "ops")
        if gate is None:
            return
        principal_id, auth_tenant = gate
        raw_names = qs.get("names", [None])[0]
        if raw_names is not None:
            if not self._cp_reject_ctrl_chars(raw_names, "names"):
                return
            requested = [n.strip() for n in raw_names.split(",") if n.strip()]
            for name in requested:
                if name not in _SCHEMA_TABLE_ALLOWLIST:
                    self._cp_error("INVALID_PARAMS", f"Table name not in allowlist: {name}", 400, field="names")
                    return
        else:
            requested = sorted(_SCHEMA_TABLE_ALLOWLIST)

        from infra._lazy_imports import connection_pool, safe_close_db

        conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
        try:
            tenant_id = self._cp_tenant_check(qs.get("tenant_id", [None])[0], auth_tenant, conn, principal_id)
            if tenant_id is None:
                return
            tables = {name: self._cp_table_exists(conn, name) for name in requested}
            self._cp_write_json(
                {
                    "tables": tables,
                    "meta": {"tenant_id": tenant_id, "took_ms": round((time.monotonic() - t0) * 1000, 2)},
                },
                200,
            )
        except Exception:
            logger.exception("_handle_schema_tables failed")
            self._cp_error("INTERNAL_ERROR", "Failed to inspect schema tables", 500)
        finally:
            safe_close_db(conn)

    # ── Compliance: drift & policy-hash ───────────────────────────────────

    def _handle_compliance_drift(self, qs: dict[str, list[str]]) -> None:
        t0 = time.monotonic()
        gate = self._cp_auth_gate("read", "compliance", alt_perms=[("read", "ops")])
        if gate is None:
            return
        principal_id, auth_tenant = gate
        from infra._lazy_imports import connection_pool, safe_close_db

        conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
        try:
            tenant_id = self._cp_tenant_check(qs.get("tenant_id", [None])[0], auth_tenant, conn, principal_id)
            if tenant_id is None:
                return
        finally:
            safe_close_db(conn)
        try:
            from infra.config_drift import build_drift_report

            rep = build_drift_report()
            data = self._cp_redact(rep.to_dict())
            data["has_drift"] = bool(rep.has_any_drift())
            data["has_any_drift"] = bool(rep.has_any_drift())
            data["meta"] = {"tenant_id": tenant_id, "took_ms": round((time.monotonic() - t0) * 1000, 2)}
            self._cp_write_json(data, 200)
        except Exception:
            logger.exception("_handle_compliance_drift failed")
            self._cp_error("INTERNAL_ERROR", "Failed to compute config drift report", 500)

    def _handle_compliance_policy_hash(self, qs: dict[str, list[str]]) -> None:
        t0 = time.monotonic()
        gate = self._cp_auth_gate("read", "compliance", alt_perms=[("read", "ops")])
        if gate is None:
            return
        principal_id, auth_tenant = gate
        from infra._lazy_imports import connection_pool, safe_close_db

        conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
        try:
            tenant_id = self._cp_tenant_check(qs.get("tenant_id", [None])[0], auth_tenant, conn, principal_id)
            if tenant_id is None:
                return
        finally:
            safe_close_db(conn)
        try:
            from mcp_surface.mcp_maintenance_policy_hash import policy_hash_status

            raw = policy_hash_status(include_full_policy=False)
            data = json.loads(raw) if isinstance(raw, str) else dict(raw)
            data = self._cp_redact(data)
            data["meta"] = {"tenant_id": tenant_id, "took_ms": round((time.monotonic() - t0) * 1000, 2)}
            self._cp_write_json(data, 200)
        except Exception:
            logger.exception("_handle_compliance_policy_hash failed")
            self._cp_error("INTERNAL_ERROR", "Failed to retrieve policy hash status", 500)

    # ── Operations: Jobs ──────────────────────────────────────────────────

    def _handle_operations_jobs(self, qs: dict[str, list[str]]) -> None:
        t0 = time.monotonic()
        gate = self._cp_auth_gate("read", "ops")
        if gate is None:
            return
        principal_id, auth_tenant = gate
        page = self._cp_parse_pagination(qs, default_limit=50, max_limit=250)
        if page is None:
            return
        limit, offset = page
        sort_res = self._cp_parse_sort(qs, _JOB_SORT_FIELDS, default_sort=[("name", "asc")])
        if sort_res is None:
            return
        _sql_order, sort_list = sort_res

        status_filter = qs.get("status", [None])[0]
        category_filter = qs.get("category", [None])[0]
        q_filter = qs.get("q", [None])[0]
        for fname, val in (("status", status_filter), ("category", category_filter), ("q", q_filter)):
            if val is not None and not self._cp_reject_ctrl_chars(val, fname):
                return
        if status_filter is not None and status_filter.strip().lower() not in (
            "ok", "success", "completed", "failed", "error", "running", "processing", "never", "pending"
        ):
            self._cp_error("INVALID_PARAMS", "Unknown status filter", 400, field="status")
            return

        from infra._lazy_imports import connection_pool, safe_close_db
        from cron.jobs import JOBS

        conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
        try:
            explicit_tenant = qs.get("tenant_id", [None])[0]
            tenant_id = self._cp_tenant_check(explicit_tenant, auth_tenant, conn, principal_id)
            if tenant_id is None:
                return
            is_global = self._cp_is_global_admin(conn, principal_id)
            unscoped_global = is_global and explicit_tenant is None

            run_stats: dict[str, dict[str, Any]] = {}
            if self._cp_table_exists(conn, "cron_runs"):
                cols = self._cp_table_columns(conn, "cron_runs")
                job_col = "job_name" if "job_name" in cols else ("job" if "job" in cols else None)
                ts_col = "started_at" if "started_at" in cols else ("created_at" if "created_at" in cols else None)
                if job_col and ts_col:
                    cr_where = ""
                    cr_params: tuple[Any, ...] = ()
                    if "tenant_id" in cols and not unscoped_global:
                        cr_where = " WHERE tenant_id = ?"
                        cr_params = (tenant_id,)
                    elif "tenant_id" not in cols and not is_global:
                        # Host-global cron_runs table without tenant_id: do not leak cross-tenant rows
                        cr_where = " WHERE 1 = 0"
                        cr_params = ()
                    rows = conn.execute(
                        f"SELECT {job_col}, COUNT(*), MAX({ts_col}), "
                        "SUM(CASE WHEN status IN ('failed','error') THEN 1 ELSE 0 END) "
                        f"FROM cron_runs{cr_where} GROUP BY {job_col}",
                        cr_params,
                    ).fetchall()
                    for r in rows:
                        run_stats[str(r[0])] = {
                            "run_count": int(r[1] or 0),
                            "last_run_at": r[2],
                            "error_count": int(r[3] or 0),
                        }
                    if cr_where:
                        join_cond = f"cr.{job_col} = m.jn AND cr.{ts_col} = m.mx AND cr.tenant_id = ?" if "tenant_id" in cols and not unscoped_global else f"cr.{job_col} = m.jn AND cr.{ts_col} = m.mx"
                        last_params = cr_params + cr_params if "tenant_id" in cols and not unscoped_global else cr_params
                        if cr_where == " WHERE 1 = 0":
                            last_rows = []
                        else:
                            last_rows = conn.execute(
                                f"SELECT cr.{job_col}, cr.status FROM cron_runs cr "
                                f"INNER JOIN (SELECT {job_col} AS jn, MAX({ts_col}) AS mx FROM cron_runs{cr_where} GROUP BY {job_col}) m "
                                f"ON {join_cond}",
                                last_params,
                            ).fetchall()
                    else:
                        last_rows = conn.execute(
                            f"SELECT cr.{job_col}, cr.status FROM cron_runs cr "
                            f"INNER JOIN (SELECT {job_col} AS jn, MAX({ts_col}) AS mx FROM cron_runs GROUP BY {job_col}) m "
                            f"ON cr.{job_col} = m.jn AND cr.{ts_col} = m.mx"
                        ).fetchall()
                    for jn, st in last_rows:
                        if str(jn) in run_stats:
                            run_stats[str(jn)]["last_status"] = str(st or "unknown")

            # Join task_queue metrics only for global admins (task_queue is host-global unless tenant-scoped)
            tq_stats: dict[str, dict[str, Any]] = {}
            if is_global and self._cp_table_exists(conn, "task_queue"):
                tq_cols = self._cp_table_columns(conn, "task_queue")
                err_col = "error" if "error" in tq_cols else ("last_error" if "last_error" in tq_cols else None)
                att_col = "attempts" if "attempts" in tq_cols else None
                comp_col = "completed_at" if "completed_at" in tq_cols else ("updated_at" if "updated_at" in tq_cols else "id")
                for tt, pend in conn.execute(
                    "SELECT task_type, SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) "
                    "FROM task_queue GROUP BY task_type"
                ).fetchall():
                    tq_stats[str(tt)] = {"pending_count": int(pend or 0), "last_error": None, "attempts": 0, "last_status": None, "last_run": None}
                sel_err = f"t.{err_col}" if err_col else "NULL"
                sel_att = f"t.{att_col}" if att_col else "0"
                sel_comp = f"t.{comp_col}" if comp_col != "id" else "NULL"
                for tt, st, lerr, att, comp in conn.execute(
                    f"SELECT t.task_type, t.status, {sel_err}, {sel_att}, {sel_comp} "
                    "FROM task_queue t "
                    "INNER JOIN (SELECT task_type, MAX(id) AS mx_id FROM task_queue GROUP BY task_type) m "
                    "ON t.task_type = m.task_type AND t.id = m.mx_id"
                ).fetchall():
                    info = tq_stats.setdefault(str(tt), {"pending_count": 0, "last_error": None, "attempts": 0, "last_status": None, "last_run": None})
                    info["last_status"] = str(st) if st else None
                    info["last_error"] = str(lerr) if lerr else None
                    info["attempts"] = int(att or 0)
                    info["last_run"] = comp

            items: list[dict[str, Any]] = []
            ql = q_filter.strip().lower() if q_filter else ""
            cl = category_filter.strip().lower() if category_filter else ""
            sl = status_filter.strip().lower() if status_filter else ""
            for name, spec in JOBS.items():
                freq = str(spec.get("freq", ""))
                desc = str(spec.get("description", ""))
                task_type = _job_task_type(name, spec)
                st_info = run_stats.get(name, {})
                tq_info = tq_stats.get(task_type, {})
                last_run_at = st_info.get("last_run_at") or tq_info.get("last_run")
                last_status = str(st_info.get("last_status") or tq_info.get("last_status") or "never")
                if ql and ql not in name.lower() and ql not in desc.lower() and ql not in task_type.lower():
                    continue
                if cl and cl != freq.lower():
                    continue
                if sl and sl != last_status.lower():
                    continue
                items.append(
                    {
                        "name": name,
                        "task_type": task_type,
                        "freq": freq,
                        "timeout": spec.get("timeout", 300),
                        "description": desc,
                        "run_count": int(st_info.get("run_count", 0)),
                        "error_count": int(st_info.get("error_count", 0)),
                        "last_run_at": last_run_at,
                        "last_run": last_run_at,
                        "last_status": last_status,
                        "pending_count": int(tq_info.get("pending_count", 0)),
                        "last_error": tq_info.get("last_error"),
                        "attempts": int(tq_info.get("attempts", 0)),
                    }
                )

            field = sort_list[0]["field"]
            reverse = sort_list[0]["dir"] == "desc"
            items.sort(key=lambda d: (d.get(field) is None, str(d.get(field) or "") if field != "run_count" else int(d.get(field) or 0)), reverse=reverse)
            total = len(items)
            page_items = items[offset : offset + limit]
            self._cp_write_json(self._cp_redact(self._cp_envelope(page_items, total, limit, offset, sort_list, tenant_id, t0)), 200)
        except Exception:
            logger.exception("_handle_operations_jobs failed")
            self._cp_error("INTERNAL_ERROR", "Failed to list operations jobs", 500)
        finally:
            safe_close_db(conn)

    def _handle_operations_job_enqueue(self, job_name: str) -> None:
        gate = self._cp_auth_gate("admin", "ops")
        if gate is None:
            return
        principal_id, tenant_id = gate
        if not job_name or not self._cp_reject_ctrl_chars(job_name, "job"):
            if not job_name:
                self._cp_error("INVALID_PARAMS", "Missing job name", 400, field="job")
            return
        if ".." in job_name or "/" in job_name or "\\" in job_name or not _JOB_NAME_RE.fullmatch(job_name):
            self._cp_error("INVALID_PARAMS", "Invalid job name", 400, field="job")
            return
        from cron.jobs import JOBS

        # Accept either a JOBS key OR its allowlisted canonical --task-type.
        task_type_to_job = {_job_task_type(n, s): n for n, s in JOBS.items()}
        if job_name in JOBS:
            resolved_job = job_name
        elif job_name in task_type_to_job:
            resolved_job = task_type_to_job[job_name]
        else:
            self._cp_error("NOT_FOUND", f"Unknown job: {job_name}", 404)
            return
        canonical_task_type = _job_task_type(resolved_job, JOBS[resolved_job])

        body = self._cp_read_json_obj(optional=True)
        if body is None:
            return
        params = body.get("params", {})
        if not isinstance(params, dict):
            self._cp_error("INVALID_PARAMS", "params must be a JSON object", 400, field="params")
            return

        from infra._lazy_imports import connection_pool, safe_close_db
        from background.background_queue import enqueue_task, init_task_queue

        conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
        try:
            if not self._cp_require_global_admin(conn, principal_id):
                return
            init_task_queue(conn)
            result = enqueue_task(conn, canonical_task_type, payload=params)
        except Exception:
            logger.exception("_handle_operations_job_enqueue failed")
            self._cp_error("INTERNAL_ERROR", "Failed to enqueue job", 500)
            return
        finally:
            safe_close_db(conn)

        if isinstance(result, dict) and result.get("rejected"):
            self._cp_write_json(
                {
                    "status": "rejected",
                    "rejected": True,
                    "reason": str(result.get("reason", "queue_full")),
                    "job": resolved_job,
                    "task_type": canonical_task_type,
                },
                429,
            )
            return
        task_id = result.get("task_id") if isinstance(result, dict) else result
        try:
            from infra.audit import enqueue_audit
            enqueue_audit(
                db_path=str(self.server.db_path),
                tool="ops_job_enqueue",
                args={"job": resolved_job, "task_type": canonical_task_type, "task_id": task_id},
                results_count=1,
                principal_id=principal_id,
                tenant_id=tenant_id,
            )
        except Exception:
            pass
        self._cp_write_json(
            {"status": "enqueued", "job": resolved_job, "task_type": canonical_task_type, "task_id": task_id},
            202,
        )

    # ── Operations: Backups ───────────────────────────────────────────────

    def _handle_operations_backups_list(self, qs: dict[str, list[str]]) -> None:
        t0 = time.monotonic()
        gate = self._cp_auth_gate("read", "ops")
        if gate is None:
            return
        principal_id, auth_tenant = gate
        page = self._cp_parse_pagination(qs, default_limit=50, max_limit=250)
        if page is None:
            return
        limit, offset = page
        sort_res = self._cp_parse_sort(qs, _BACKUP_SORT_FIELDS, default_sort=[("created_at", "desc")])
        if sort_res is None:
            return
        _sql_order, sort_list = sort_res

        from infra._lazy_imports import connection_pool, safe_close_db

        conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
        try:
            tenant_id = self._cp_tenant_check(qs.get("tenant_id", [None])[0], auth_tenant, conn, principal_id)
            if tenant_id is None:
                return
            if not self._cp_require_global_admin(conn, principal_id):
                return
        finally:
            safe_close_db(conn)

        backup_dir = _resolve_backup_dir(Path(str(self.server.db_path)))
        items: list[dict[str, Any]] = []
        if backup_dir.exists() and backup_dir.is_dir():
            for p in backup_dir.iterdir():
                if not p.is_file() or p.is_symlink():
                    continue
                if not (p.name.endswith(".db.gz.enc") or p.name.endswith(".db.gz") or p.name.endswith(".db")):
                    continue
                st = p.stat()
                sidecar_sha = _read_sha256_sidecar(p)
                sidecar_exists = sidecar_sha is not None
                items.append(
                    {
                        "id": p.name,
                        "size_bytes": int(st.st_size),
                        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(st.st_mtime)),
                        "encrypted": p.name.endswith(".enc"),
                        "sha256": sidecar_sha,
                        "checksum_file_present": sidecar_exists,
                        "valid": sidecar_exists,
                        "validation_status": "verified_checksum" if sidecar_exists else "unvalidated",
                    }
                )
        field = sort_list[0]["field"]
        reverse = sort_list[0]["dir"] == "desc"
        items.sort(key=lambda d: d.get(field), reverse=reverse)
        total = len(items)
        self._cp_write_json(self._cp_envelope(items[offset : offset + limit], total, limit, offset, sort_list, tenant_id, t0), 200)

    def _handle_operations_backup_create(self) -> None:
        gate = self._cp_auth_gate("admin", "ops")
        if gate is None:
            return
        principal_id, tenant_id = gate
        from infra._lazy_imports import connection_pool, safe_close_db

        conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
        try:
            if not self._cp_require_global_admin(conn, principal_id):
                return
        finally:
            safe_close_db(conn)
        body = self._cp_read_json_obj(optional=True)
        if body is None:
            return
        label = body.get("label")
        if label is not None:
            if not isinstance(label, str) or not self._cp_reject_ctrl_chars(label, "label"):
                if not isinstance(label, str):
                    self._cp_error("INVALID_PARAMS", "label must be a string", 400, field="label")
                return
        try:
            from cron.cron_backup import do_backup

            db_path = Path(str(self.server.db_path))
            backup_dir = _resolve_backup_dir(db_path)
            res = do_backup(backup_dir=backup_dir, db_path=db_path)
            if not isinstance(res, dict) or res.get("error"):
                self._cp_error("INTERNAL_ERROR", "Backup creation failed", 500)
                return
            bpath = res.get("backup_path") or res.get("path") or ""
            backup_id = Path(str(bpath)).name if bpath else ""
            out = {
                "id": backup_id,
                "status": "created",
                "encrypted": backup_id.endswith(".enc"),
                "label": label or "",
                "sha256": res.get("sha256"),
                "schema_version": res.get("schema_version"),
            }
            try:
                from infra.audit import enqueue_audit
                enqueue_audit(
                    db_path=str(self.server.db_path),
                    tool="ops_backup_create",
                    args={"backup_id": backup_id, "label": label or ""},
                    results_count=1,
                    principal_id=principal_id,
                    tenant_id=tenant_id,
                )
            except Exception:
                pass
            self._cp_write_json(self._cp_redact(out), 201)
        except Exception:
            logger.exception("_handle_operations_backup_create failed")
            self._cp_error("INTERNAL_ERROR", "Backup creation failed", 500)

    def _handle_operations_backup_validate(self, backup_id: str) -> None:
        gate = self._cp_auth_gate("admin", "ops")
        if gate is None:
            return
        principal_id, _tenant_id = gate
        from infra._lazy_imports import connection_pool, safe_close_db

        conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
        try:
            if not self._cp_require_global_admin(conn, principal_id):
                return
        finally:
            safe_close_db(conn)
        backup_dir = _resolve_backup_dir(Path(str(self.server.db_path)))
        target, err = _resolve_contained_backup(backup_dir, backup_id)
        if err is not None or target is None:
            self._cp_error("INVALID_PARAMS", err or "Invalid backup id", 400, field="id")
            return
        if not target.exists() or not target.is_file():
            self._cp_error("NOT_FOUND", "Backup not found", 404)
            return
        try:
            from cron.cron_backup_validate import validate_backup

            res = validate_backup(target, dry_run=True)
            out = {
                "id": backup_id,
                "valid": bool(res.get("valid", False)),
                "checks": res.get("checks", []),
            }
            if res.get("error"):
                out["error"] = "Backup validation failed"
            self._cp_write_json(self._cp_redact(out), 200)
        except Exception:
            logger.exception("_handle_operations_backup_validate failed")
            self._cp_error("INTERNAL_ERROR", "Backup validation failed", 500)

    def _handle_operations_backup_restore(self, backup_id: str) -> None:
        gate = self._cp_auth_gate("admin", "ops")
        if gate is None:
            return
        principal_id, tenant_id = gate
        from infra._lazy_imports import connection_pool, safe_close_db

        conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
        try:
            if not self._cp_require_global_admin(conn, principal_id):
                return
        finally:
            safe_close_db(conn)
        backup_dir = _resolve_backup_dir(Path(str(self.server.db_path)))
        target, err = _resolve_contained_backup(backup_dir, backup_id)
        if err is not None or target is None:
            self._cp_error("INVALID_PARAMS", err or "Invalid backup id", 400, field="id")
            return
        body = self._cp_read_json_obj(optional=False)
        if body is None:
            return
        if "tenant_id" in body and body["tenant_id"] is not None:
            conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
            try:
                checked_t = self._cp_tenant_check(body.get("tenant_id"), tenant_id, conn, principal_id)
            finally:
                safe_close_db(conn)
            if checked_t is None:
                return
        confirm = body.get("confirm")
        confirm_id = body.get("confirm_id")
        if not isinstance(confirm, bool) or confirm is not True:
            self._cp_error("INVALID_PARAMS", "confirm must be boolean true", 400, field="confirm")
            return
        if not isinstance(confirm_id, str) or confirm_id != backup_id:
            self._cp_error("INVALID_PARAMS", "confirm_id must match backup id", 400, field="confirm_id")
            return
        if not target.exists() or not target.is_file():
            self._cp_error("NOT_FOUND", "Backup not found", 404)
            return

        db_path = Path(str(self.server.db_path))
        try:
            from cron.cron_backup import do_backup, restore_backup

            # DP-6 safety: always capture a pre-restore snapshot before mutating target DB
            snap = do_backup(backup_dir=backup_dir, db_path=db_path)
            if not isinstance(snap, dict) or snap.get("error"):
                self._cp_error("INTERNAL_ERROR", "Pre-restore snapshot failed", 500)
                return
            snap_name = Path(str(snap.get("backup_path") or snap.get("path") or "")).name
            res = restore_backup(
                target,
                db_path,
                verify_checksum=True,
                tombstones_db_path=db_path,
            )
            self.server.bump_write_epoch()
            try:
                from infra.audit import enqueue_audit
                enqueue_audit(
                    db_path=str(self.server.db_path),
                    tool="ops_backup_restore",
                    args={"backup_id": backup_id, "pre_restore_snapshot": snap_name},
                    results_count=1,
                    principal_id=principal_id,
                    tenant_id=tenant_id,
                )
            except Exception:
                pass
            self._cp_write_json(
                {
                    "status": "restored",
                    "id": backup_id,
                    "pre_restore_snapshot": snap_name,
                    "tombstones_replayed": int(res.get("tombstones_replayed", 0)),
                    "memories_deleted": int(res.get("memories_deleted", 0)),
                },
                200,
            )
        except Exception:
            logger.exception("_handle_operations_backup_restore failed")
            self._cp_error("CONFLICT", "Backup restore failed verification or integrity check", 409)

    # ── Coordination endpoints ────────────────────────────────────────────

    def _handle_coordination_list(self, resource: str, qs: dict[str, list[str]]) -> None:
        t0 = time.monotonic()
        gate = self._cp_auth_gate("read", "coordination", alt_perms=[("read", "ops")])
        if gate is None:
            return
        principal_id, auth_tenant = gate
        page = self._cp_parse_pagination(qs, default_limit=50, max_limit=250)
        if page is None:
            return
        limit, offset = page

        table_map: dict[str, tuple[str, dict[str, str], list[tuple[str, str]], list[str]]] = {
            "agents": ("agent_registry_crdt", _COORD_AGENT_SORT_FIELDS, [("last_seen", "desc")], ["agent_id", "display_name", "namespace"]),
            "locks": ("system_locks", _COORD_LOCK_SORT_FIELDS, [("acquired_at", "desc")], ["lock_key", "holder_id"]),
            "tasks": ("shared_tasks", _COORD_TASK_SORT_FIELDS, [("id", "desc")], ["project_id", "task_type", "description", "assigned_to"]),
            "messages": ("agent_messages", _COORD_MSG_SORT_FIELDS, [("id", "desc")], ["from_agent", "to_agent", "message_type", "payload"]),
            "audit": ("coordination_audit", _COORD_AUDIT_SORT_FIELDS, [("id", "desc")], ["action", "agent_id"]),
        }
        table_name, sort_map, default_sort, search_cols = table_map[resource]
        sort_res = self._cp_parse_sort(qs, sort_map, default_sort=default_sort)
        if sort_res is None:
            return
        sql_order, sort_list = sort_res
        q_val = qs.get("q", [None])[0]
        status_val = qs.get("status", [None])[0]
        for fn, val in (("q", q_val), ("status", status_val)):
            if val is not None and not self._cp_reject_ctrl_chars(val, fn):
                return

        from infra._lazy_imports import connection_pool, safe_close_db

        conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
        try:
            tenant_id = self._cp_tenant_check(qs.get("tenant_id", [None])[0], auth_tenant, conn, principal_id)
            if tenant_id is None:
                return
            is_global = self._cp_is_global_admin(conn, principal_id)
            # system_locks has no tenant_id column: restrict host-global locks to global admins
            if resource == "locks" and not self._cp_require_global_admin(conn, principal_id):
                return
            if not self._cp_table_exists(conn, table_name):
                self._cp_write_json(self._cp_envelope([], 0, limit, offset, sort_list, tenant_id, t0), 200)
                return
            cols = self._cp_table_columns(conn, table_name)
            # Validate EVERY caller-requested sort field against actual table columns (P1 #10)
            if qs.get("sort") and qs["sort"][0].strip():
                for s_item in sort_list:
                    col_name = sort_map[s_item["field"]]
                    if col_name not in cols:
                        self._cp_error(
                            "INVALID_SORT_FIELD",
                            f"Sort field not present in table {table_name}: {s_item['field']}",
                            400,
                            field="sort",
                        )
                        return
            where: list[str] = []
            params: list[Any] = []
            if "tenant_id" in cols and not (is_global and qs.get("tenant_id", [None])[0] is None):
                where.append("tenant_id = ?")
                params.append(tenant_id)
            if resource == "agents" and "is_deleted" in cols:
                where.append("COALESCE(is_deleted, 0) = 0")
            if status_val is not None and "status" in cols:
                where.append("status = ?")
                params.append(status_val)
            if q_val:
                pat = f"%{self._cp_escape_like(q_val)}%"
                active_search = [c for c in search_cols if c in cols]
                if active_search:
                    where.append("(" + " OR ".join(f"{c} LIKE ? ESCAPE '\\'" for c in active_search) + ")")
                    params.extend([pat] * len(active_search))
            where_sql = (" WHERE " + " AND ".join(where)) if where else ""
            # Fallback only for default sort when an older schema lacks that column
            valid_sort_parts = [f"{sort_map[s['field']]} {s['dir'].upper()}" for s in sort_list if sort_map[s["field"]] in cols]
            sql_order = ", ".join(valid_sort_parts) if valid_sort_parts else f"rowid {sort_list[0]['dir'].upper()}"
            total = int(conn.execute(f"SELECT COUNT(*) FROM {table_name}{where_sql}", params).fetchone()[0] or 0)
            cur = conn.execute(
                f"SELECT * FROM {table_name}{where_sql} ORDER BY {sql_order} LIMIT ? OFFSET ?",
                (*params, limit, offset),
            )
            col_names = [d[0] for d in cur.description] if cur.description else []
            items = [self._cp_redact(dict(zip(col_names, row))) for row in cur.fetchall()]
            if resource == "agents":
                hb_map: dict[str, dict[str, Any]] = {}
                if self._cp_table_exists(conn, "agent_heartbeats"):
                    hb_cols = self._cp_table_columns(conn, "agent_heartbeats")
                    sel = [c for c in ("agent_id", "last_heartbeat", "session_id", "project_id") if c in hb_cols]
                    if "agent_id" in sel:
                        hb_sql = f"SELECT {', '.join(sel)} FROM agent_heartbeats"
                        hb_params: list[Any] = []
                        if "tenant_id" in hb_cols and not (is_global and qs.get("tenant_id", [None])[0] is None):
                            hb_sql += " WHERE tenant_id = ?"
                            hb_params.append(tenant_id)
                        for hrow in conn.execute(hb_sql, hb_params).fetchall():
                            hd = dict(zip(sel, hrow))
                            hb_map[str(hd["agent_id"])] = hd
                for it in items:
                    aid = str(it.get("agent_id") or "")
                    hd = hb_map.get(aid)
                    if hd:
                        if hd.get("last_heartbeat") is not None:
                            it["last_heartbeat"] = hd["last_heartbeat"]
                        if "session_id" in hd:
                            it["session_id"] = hd["session_id"]
                        if "project_id" in hd:
                            it["project_id"] = hd["project_id"]
                    if it.get("last_heartbeat") is None:
                        it["last_heartbeat"] = it.get("last_seen")
            self._cp_write_json(self._cp_envelope(items, total, limit, offset, sort_list, tenant_id, t0), 200)
        except Exception:
            logger.exception("_handle_coordination_list(%s) failed", resource)
            self._cp_error("INTERNAL_ERROR", f"Failed to list coordination {resource}", 500)
        finally:
            safe_close_db(conn)

    def _handle_coordination_tasks_reclaim(self) -> None:
        gate = self._cp_auth_gate("write", "coordination", alt_perms=[("admin", "ops")])
        if gate is None:
            return
        principal_id, tenant_id = gate
        body = self._cp_read_json_obj(optional=True)
        if body is None:
            return
        stale_seconds = self._cp_parse_int(
            body.get("stale_seconds", 300),
            "stale_seconds",
            default=300,
            min_val=1,
            max_val=604800,
        )
        if stale_seconds is None:
            return

        from infra._lazy_imports import connection_pool, safe_close_db

        conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
        try:
            if not self._cp_table_exists(conn, "shared_tasks"):
                self._cp_write_json({"reclaimed": 0, "stale_seconds": stale_seconds}, 200)
                return
            cutoff = time.time() - stale_seconds
            cols = self._cp_table_columns(conn, "shared_tasks")
            ts_col = "updated_at" if "updated_at" in cols else "created_at"
            if "tenant_id" in cols and not self._cp_is_global_admin(conn, principal_id):
                cur = conn.execute(
                    f"UPDATE shared_tasks SET status = 'pending', assigned_to = NULL, updated_at = ? "
                    f"WHERE tenant_id = ? AND status IN ('active', 'in_progress', 'processing') AND COALESCE({ts_col}, 0) < ?",
                    (time.time(), tenant_id, cutoff),
                )
            else:
                cur = conn.execute(
                    f"UPDATE shared_tasks SET status = 'pending', assigned_to = NULL, updated_at = ? "
                    f"WHERE status IN ('active', 'in_progress', 'processing') AND COALESCE({ts_col}, 0) < ?",
                    (time.time(), cutoff),
                )
            reclaimed = int(cur.rowcount or 0)
            conn.commit()
        except Exception:
            logger.exception("_handle_coordination_tasks_reclaim failed")
            self._cp_error("INTERNAL_ERROR", "Failed to reclaim stale tasks", 500)
            return
        finally:
            safe_close_db(conn)
        try:
            from infra.audit import enqueue_audit
            enqueue_audit(
                db_path=str(self.server.db_path),
                tool="coordination_tasks_reclaim",
                args={"stale_seconds": stale_seconds, "reclaimed": reclaimed},
                results_count=reclaimed,
                principal_id=principal_id,
                tenant_id=tenant_id,
            )
        except Exception:
            pass
        self._cp_write_json({"reclaimed": reclaimed, "stale_seconds": stale_seconds}, 200)

    # ── Config & Feature Flags ────────────────────────────────────────────

    def _handle_config_get(self, qs: dict[str, list[str]]) -> None:
        t0 = time.monotonic()
        gate = self._cp_auth_gate("admin", "ops")
        if gate is None:
            return
        principal_id, auth_tenant = gate
        from infra._lazy_imports import connection_pool, safe_close_db

        conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
        try:
            tenant_id = self._cp_tenant_check(qs.get("tenant_id", [None])[0], auth_tenant, conn, principal_id)
            if tenant_id is None:
                return
            if not self._cp_require_global_admin(conn, principal_id):
                return
        finally:
            safe_close_db(conn)
        try:
            cfg_path = self._cp_config_path()
            toml_data: dict[str, Any] = {}
            if cfg_path.exists() and cfg_path.is_file():
                with open(cfg_path, "rb") as fh:
                    toml_data = tomllib.load(fh)
            flags: dict[str, Any] = {}
            try:
                from infra.config_drift import _all_flag_specs
                for spec in _all_flag_specs():
                    if _is_non_patchable_flag(spec.env_var) or (spec.toml_path and _is_non_patchable_flag(spec.toml_path)):
                        continue
                    val = os.environ.get(spec.env_var, spec.default)
                    flags[spec.env_var] = "<REDACTED>" if _is_secret_key(spec.env_var) else val
            except Exception:
                pass
            self._cp_write_json(
                {
                    "config": self._cp_redact(toml_data),
                    "flags": self._cp_redact(flags),
                    "meta": {"tenant_id": tenant_id, "took_ms": round((time.monotonic() - t0) * 1000, 2)},
                },
                200,
            )
        except Exception:
            logger.exception("_handle_config_get failed")
            self._cp_error("INTERNAL_ERROR", "Failed to read config", 500)

    def _handle_config_flags_patch(self) -> None:
        gate = self._cp_auth_gate("admin", "ops")
        if gate is None:
            return
        principal_id, tenant_id = gate
        from infra._lazy_imports import connection_pool, safe_close_db

        conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
        try:
            if not self._cp_require_global_admin(conn, principal_id):
                return
        finally:
            safe_close_db(conn)
        body = self._cp_read_json_obj(optional=False)
        if body is None:
            return
        flags = body.get("flags")
        if not isinstance(flags, dict) or not flags:
            self._cp_error("INVALID_PARAMS", "flags must be a non-empty JSON object", 400, field="flags")
            return

        # Fail closed (500) if _all_flag_specs() raises or returns empty (P0 #2)
        known_specs: dict[str, Any] = {}
        try:
            from infra.config_drift import _all_flag_specs
            all_specs = _all_flag_specs()
            for spec in all_specs:
                known_specs[spec.env_var] = spec
                if spec.toml_path:
                    known_specs[spec.toml_path] = spec
        except Exception:
            logger.exception("_all_flag_specs failed in _handle_config_flags_patch")
            self._cp_error("INTERNAL_ERROR", "Flag registry unavailable", 500)
            return
        if not known_specs:
            self._cp_error("INTERNAL_ERROR", "Flag registry returned empty", 500)
            return

        validated: list[tuple[str, Any, str | None]] = []
        for k, v in flags.items():
            if not isinstance(k, str) or not _FLAG_KEY_RE.fullmatch(k) or not self._cp_reject_ctrl_chars(k, "flags"):
                if not isinstance(k, str) or not _FLAG_KEY_RE.fullmatch(k):
                    self._cp_error("INVALID_PARAMS", f"Invalid flag key: {k!r}", 400, field="flags")
                return
            if _is_secret_key(k):
                self._cp_error("FORBIDDEN", f"Secret key cannot be updated via flags API: {k}", 400, field=k)
                return
            if _is_non_patchable_flag(k):
                self._cp_error("FORBIDDEN", f"Non-patchable path/host flag cannot be updated via flags API: {k}", 403, field=k)
                return
            spec = known_specs.get(k)
            if spec is None:
                self._cp_error("UNKNOWN_FLAG", f"Unknown flag: {k}", 400, field=k)
                return
            if spec.toml_path and _is_non_patchable_flag(spec.toml_path):
                self._cp_error("FORBIDDEN", f"Non-patchable path/host flag cannot be updated via flags API: {k}", 403, field=k)
                return
            expected_type = spec.py_type
            if expected_type is bool:
                if not isinstance(v, bool):
                    self._cp_error("INVALID_PARAMS", f"{k} must be a boolean", 400, field=k)
                    return
            elif expected_type is int:
                if isinstance(v, bool) or not isinstance(v, int):
                    self._cp_error("INVALID_PARAMS", f"{k} must be an integer", 400, field=k)
                    return
            elif expected_type is float:
                if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
                    self._cp_error("INVALID_PARAMS", f"{k} must be a finite number", 400, field=k)
                    return
            elif expected_type is str:
                if not isinstance(v, str) or not self._cp_reject_ctrl_chars(v, k):
                    if not isinstance(v, str):
                        self._cp_error("INVALID_PARAMS", f"{k} must be a string", 400, field=k)
                    return
            else:
                if isinstance(v, float) and not math.isfinite(v):
                    self._cp_error("INVALID_PARAMS", f"{k} must be finite", 400, field=k)
                    return
                if isinstance(v, str) and not self._cp_reject_ctrl_chars(v, k):
                    return
                if not isinstance(v, (bool, int, float, str)):
                    self._cp_error("INVALID_PARAMS", f"{k} has unsupported value type", 400, field=k)
                    return
            validated.append((k, v, getattr(spec, "toml_path", None)))

        cfg_path = self._cp_config_path()
        try:
            existing: dict[str, Any] = {}
            if cfg_path.exists() and cfg_path.is_file():
                with open(cfg_path, "rb") as fh:
                    existing = tomllib.load(fh)
            for k, v, toml_path in validated:
                target_path = toml_path or (k if "." in k else f"features.{k.lower()}")
                parts = target_path.split(".")
                node = existing
                for seg in parts[:-1]:
                    if seg not in node or not isinstance(node[seg], dict):
                        node[seg] = {}
                    node = node[seg]
                node[parts[-1]] = v
            serialized = _serialize_toml(existing)
            # Round-trip parse verification before atomic replace (P0 #4)
            tomllib.loads(serialized)
            _atomic_write_toml(cfg_path, serialized)
        except Exception:
            logger.exception("_handle_config_flags_patch failed")
            self._cp_error("INTERNAL_ERROR", "Failed to update config flags", 500)
            return

        drift_info: dict[str, Any] = {}
        try:
            from infra.config_drift import build_drift_report
            rep = build_drift_report()
            drift_info = {"has_drift": bool(rep.has_any_drift()), "critical_count": len(rep.critical_drift())}
        except Exception:
            pass
        try:
            from infra.audit import enqueue_audit
            enqueue_audit(
                db_path=str(self.server.db_path),
                tool="config_flags_patch",
                args={"updated_keys": sorted(k for k, _, _ in validated)},
                results_count=len(validated),
                principal_id=principal_id,
                tenant_id=tenant_id,
            )
        except Exception:
            pass
        self._cp_write_json(
            {
                "status": "updated",
                "updated": {k: v for k, v, _ in validated},
                "drift": drift_info,
            },
            200,
        )


__all__ = ["ControlPlaneOpsMixin"]
