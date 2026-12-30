"""Compliance & SOC 2 Evidence REST API Mixin (Wave 2).

Mounts under ``/api/v1/compliance/*`` and delegates ``/api/v1/compliance/gdpr/*``
to :class:`infra.api_gdpr.GdprMixin` so ``infra/api_server.py`` stays under
1,500 lines with zero net line growth.

Endpoints:
  - ``GET  /api/v1/compliance/posture``                 (ops:read)
  - ``GET  /api/v1/compliance/audit-chain/verify``      (ops:read)
  - ``POST /api/v1/compliance/audit-chain/checkpoint``  (ops:admin)
  - ``GET  /api/v1/compliance/evidence-pack``           (ops:read)
  - ``POST /api/v1/compliance/evidence-pack``           (ops:read; ops:admin if create_checkpoint=True)
  - ``POST /api/v1/compliance/audit-dead-letter/replay``(ops:admin)
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs

from infra.api_control_plane import ControlPlaneMixin
from infra.api_gdpr import GdprMixin
from infra.api_observability import ObservabilityMixin
from infra.api_ui import UIMixin

logger = logging.getLogger(__name__)

_COMPLIANCE_PREFIX = "/api/v1/compliance/"


class ComplianceMixin(ControlPlaneMixin, GdprMixin, ObservabilityMixin, UIMixin):
    """HTTP route handlers for SOC 2 compliance, audit chain, and evidence packs."""

    if TYPE_CHECKING:
        server: Any
        _authorize: Any
        _error: Any
        _rate_limited: Any
        _read_optional_json_body: Any
        _require_auth: Any
        _resolve_tenant_id: Any
        _write_json: Any

    def _dispatch_compliance_request(self, method: str, path: str, query_string: str) -> None:
        if method == "GET" and path == "/api/v1/compliance/gdpr/subjects":
            if not self._require_auth():
                return
            if self._rate_limited(key=getattr(self, "_principal_id", None)):
                self._error("Rate limit exceeded", 429)
                return
            self._handle_gdpr_subjects(parse_qs(query_string) if query_string else {})
            return
        if path.startswith("/api/v1/compliance/gdpr/"):
            self._dispatch_gdpr_request(method, path, query_string)
            return

        if method == "GET":
            if not self._require_auth():
                return
            if self._rate_limited(key=getattr(self, "_principal_id", None)):
                self._error("Rate limit exceeded", 429)
                return

        subpath = path[len(_COMPLIANCE_PREFIX):].strip("/")
        qs = parse_qs(query_string) if query_string else {}

        if method == "GET":
            if subpath == "posture":
                self._handle_compliance_posture(qs)
            elif subpath == "audit-chain/verify":
                self._handle_audit_chain_verify(qs)
            elif subpath == "evidence-pack":
                self._handle_evidence_pack_get(qs)
            elif subpath == "drift":
                self._handle_compliance_drift(qs)
            elif subpath == "policy-hash":
                self._handle_compliance_policy_hash(qs)
            else:
                self._error("Not found", 404)
        elif method == "POST":
            if subpath == "audit-chain/checkpoint":
                self._handle_audit_chain_checkpoint()
            elif subpath == "evidence-pack":
                self._handle_evidence_pack_post()
            elif subpath == "audit-dead-letter/replay":
                self._handle_audit_dead_letter_replay()
            else:
                self._error("Not found", 404)
        else:
            self._error("Method not allowed", 405)

    def _compliance_authorize(
        self,
        action: str,
        resource: str,
        *,
        alt_perms: list[tuple[str, str]] | None = None,
    ) -> tuple[str, str] | None:
        ctx = self._resolve_gdpr_auth_context()
        if ctx is None:
            self._error("Forbidden: authenticated principal and tenant required", 403)
            return None
        principal_id, tenant_id = ctx
        db_path = str(self.server.db_path)
        checks = [(action, resource)] + list(alt_perms or [])
        for act, res in checks:
            if self._authorize(principal_id, act, res, db_path, tenant_id=tenant_id):
                return principal_id, tenant_id
        self._error(f"Forbidden: requires {resource}:{action}", 403)
        return None

    def _check_tenant_override(self, provided: Any, auth_tenant: str) -> bool:
        if provided is None:
            return True
        if not isinstance(provided, str) or provided.strip() != auth_tenant:
            self._error("Forbidden: caller cannot override tenant_id", 403)
            return False
        return True

    def _handle_compliance_posture(self, qs: dict[str, list[str]]) -> None:
        gate = self._compliance_authorize("read", "ops")
        if gate is None:
            return
        _principal, tenant_id = gate
        if not self._check_tenant_override(qs.get("tenant_id", [None])[0], tenant_id):
            return
        try:
            from mcp_surface.mcp_audit import _run_compliance_check

            raw = _run_compliance_check(db_path=self.server.db_path, tenant_id=tenant_id)
            data = json.loads(raw) if isinstance(raw, str) else raw
            self._write_json(data)
        except Exception:
            logger.exception("compliance posture endpoint failed")
            self._error("Compliance posture check failed", 500)

    def _handle_audit_chain_verify(self, qs: dict[str, list[str]]) -> None:
        gate = self._compliance_authorize("read", "ops", alt_perms=[("read", "audit")])
        if gate is None:
            return
        _principal, tenant_id = gate
        if not self._check_tenant_override(qs.get("tenant_id", [None])[0], tenant_id):
            return
        try:
            from infra._lazy_imports import connection_pool, safe_close_db
            from infra.audit import verify_audit_chain

            conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
            try:
                res = verify_audit_chain(conn, tenant_id=tenant_id)
                self._write_json(res)
            finally:
                safe_close_db(conn)
        except Exception:
            logger.exception("audit chain verify endpoint failed")
            self._error("Audit chain verification failed", 500)

    def _handle_audit_chain_checkpoint(self) -> None:
        gate = self._compliance_authorize("admin", "ops")
        if gate is None:
            return
        _principal, tenant_id = gate
        try:
            body = self._read_optional_json_body()
        except ValueError:
            self._error("Invalid JSON body", 400)
            return
        if not isinstance(body, dict):
            self._error("Request body must be a JSON object", 400)
            return
        if not self._check_tenant_override(body.get("tenant_id"), tenant_id):
            return
        try:
            from infra._lazy_imports import connection_pool, safe_close_db
            from infra.audit import create_audit_checkpoint

            key_path = Path(str(self.server.db_path)).parent / ".gdpr_signing_key"
            conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
            try:
                chk = create_audit_checkpoint(conn, tenant_id=tenant_id, key_path=key_path)
                self._write_json(chk, 201)
            finally:
                safe_close_db(conn)
        except ValueError:
            self._error("Audit chain checkpoint precondition failed", 400)
        except Exception:
            logger.exception("audit chain checkpoint endpoint failed")
            self._error("Audit chain checkpoint failed", 500)

    def _handle_evidence_pack_get(self, qs: dict[str, list[str]]) -> None:
        gate = self._compliance_authorize("read", "ops")
        if gate is None:
            return
        _principal, tenant_id = gate
        if not self._check_tenant_override(qs.get("tenant_id", [None])[0], tenant_id):
            return
        try:
            from infra._lazy_imports import connection_pool, safe_close_db
            from infra.crypto import CryptoError
            from infra.evidence_pack import build_evidence_pack

            key_path = Path(str(self.server.db_path)).parent / ".gdpr_signing_key"
            conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
            try:
                pack = build_evidence_pack(
                    conn,
                    tenant_id=tenant_id,
                    key_path=key_path,
                    create_checkpoint=False,
                    create_key=False,
                )
                self._write_json(pack)
            finally:
                safe_close_db(conn)
        except CryptoError:
            self._error("Signing key unavailable; initialize via POST /api/v1/compliance/evidence-pack", 409)
        except ValueError:
            self._error("Evidence pack request rejected", 400)
        except Exception:
            logger.exception("evidence pack GET endpoint failed")
            self._error("Evidence pack generation failed", 500)

    def _handle_evidence_pack_post(self) -> None:
        base_gate = self._compliance_authorize("read", "ops")
        if base_gate is None:
            return
        try:
            body = self._read_optional_json_body()
        except ValueError:
            self._error("Invalid JSON body", 400)
            return
        if not isinstance(body, dict):
            self._error("Request body must be a JSON object", 400)
            return
        create_checkpoint = body.get("create_checkpoint", False)
        if not isinstance(create_checkpoint, bool):
            self._error("create_checkpoint must be a boolean", 400)
            return
        if create_checkpoint:
            gate = self._compliance_authorize("admin", "ops")
            if gate is None:
                return
        else:
            gate = base_gate
        _principal, tenant_id = gate
        if not self._check_tenant_override(body.get("tenant_id"), tenant_id):
            return
        try:
            from infra._lazy_imports import connection_pool, safe_close_db
            from infra.evidence_pack import build_evidence_pack

            key_path = Path(str(self.server.db_path)).parent / ".gdpr_signing_key"
            conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
            try:
                pack = build_evidence_pack(
                    conn,
                    tenant_id=tenant_id,
                    key_path=key_path,
                    create_checkpoint=create_checkpoint,
                )
                self._write_json(pack)
            finally:
                safe_close_db(conn)
        except ValueError:
            self._error("Evidence pack request rejected", 400)
        except Exception:
            logger.exception("evidence pack POST endpoint failed")
            self._error("Evidence pack generation failed", 500)

    def _handle_audit_dead_letter_replay(self) -> None:
        gate = self._compliance_authorize("admin", "ops")
        if gate is None:
            return
        principal_id, tenant_id = gate
        try:
            body = self._read_optional_json_body()
        except ValueError:
            self._error("Invalid JSON body", 400)
            return
        if not isinstance(body, dict):
            self._error("Request body must be a JSON object", 400)
            return
        if not self._check_tenant_override(body.get("tenant_id"), tenant_id):
            return
        max_events = body.get("max_events", 100)
        if isinstance(max_events, bool) or not isinstance(max_events, int):
            self._error("max_events must be an integer", 400)
            return
        if max_events < 1:
            self._error("max_events must be >= 1", 400)
            return
        sink_filter = body.get("sink_filter")
        if sink_filter is not None and not isinstance(sink_filter, str):
            self._error("sink_filter must be a string", 400)
            return
        dry_run = body.get("dry_run", False)
        if not isinstance(dry_run, bool):
            self._error("dry_run must be a boolean", 400)
            return
        try:
            from infra._lazy_imports import connection_pool, safe_close_db
            from infra.audit_sink import replay_audit_dead_letter
            from infra.authorizer import _is_cross_tenant_admin

            is_global_admin = False
            conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
            try:
                is_global_admin = _is_cross_tenant_admin(conn, principal_id)
            finally:
                safe_close_db(conn)

            res = replay_audit_dead_letter(
                max_events=min(max_events, 10_000),
                sink_filter=sink_filter,
                tenant_id=None if is_global_admin else tenant_id,
                dry_run=dry_run,
            )
            self._write_json(res)
        except ValueError:
            self._error("Dead-letter replay request rejected", 400)
        except Exception:
            logger.exception("audit dead-letter replay endpoint failed")
            self._error("Dead-letter replay failed", 500)


__all__ = ["ComplianceMixin"]
