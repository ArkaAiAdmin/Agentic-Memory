"""GDPR Compliance REST API Mixin (Wave 1).

Routes under ``/api/v1/compliance/gdpr/*``:
  - ``POST /api/v1/compliance/gdpr/erase``      — Art. 17 erasure (RBAC + confirm=True + holds)
  - ``POST /api/v1/compliance/gdpr/export``     — Art. 15/20 DSAR export
  - ``GET  /api/v1/compliance/gdpr/export``     — Art. 15/20 DSAR export (query param)
  - ``GET  /api/v1/compliance/gdpr/requests``   — Append-only tenant-scoped request ledger
  - ``POST /api/v1/compliance/gdpr/verify``     — Verify Ed25519 cert / export manifest
  - ``GET  /api/v1/compliance/gdpr/holds``      — List tenant-scoped Art. 18 legal holds
  - ``POST /api/v1/compliance/gdpr/holds``      — Place Art. 18 legal hold
  - ``DELETE /api/v1/compliance/gdpr/holds[/<id>]`` — Release Art. 18 legal hold

Fail-closed contract:
  - Never falls back to ``"default"`` or ``"api"`` for tenant/principal identity.
  - Rejects caller-supplied ``tenant_id`` / ``principal_id`` mismatch with 403.
  - Sanitizes unexpected exceptions (Rule 18).
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import parse_qs

logger = logging.getLogger(__name__)

_GDPR_PREFIX = "/api/v1/compliance/gdpr/"


class GdprMixin:
    """HTTP route handlers for GDPR lifecycle & legal hold endpoints."""

    if TYPE_CHECKING:
        server: Any
        _authorize: Any
        _error: Any
        _rate_limited: Any
        _read_json_body: Any
        _require_auth: Any
        _write_json: Any

    def _resolve_gdpr_auth_context(self) -> tuple[str, str] | None:
        """Return ``(principal_id, tenant_id)`` from authenticated context, or None."""
        principal = getattr(self, "_principal", None)
        principal_id = getattr(self, "_principal_id", None) or getattr(principal, "id", None)
        tenant_id = getattr(self, "_tenant_id", None) or getattr(principal, "tenant_id", None)
        if not isinstance(principal_id, str) or not principal_id.strip():
            return None
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            return None
        return principal_id.strip(), tenant_id.strip()

    def _reject_caller_forgery(
        self,
        payload: dict[str, Any],
        auth_principal: str,
        auth_tenant: str,
    ) -> bool:
        """Return True (and write 403) if caller attempts to override principal/tenant."""
        for field, expected in (("tenant_id", auth_tenant), ("principal_id", auth_principal)):
            if field in payload and payload[field] is not None:
                val = payload[field]
                if not isinstance(val, str) or val.strip() != expected:
                    self._error(f"Forbidden: caller cannot override {field}", 403)
                    return True
        return False

    def _authorize_gdpr(self, auth_principal: str, auth_tenant: str) -> bool:
        """Enforce ``('gdpr-erase', 'compliance')`` RBAC scoped to *auth_tenant*."""
        from infra.authorizer import log_authorization_decision, mcp_authorize

        auth_db = str(self.server.db_path) if hasattr(self.server, "db_path") else None
        auth_fn = self._authorize if hasattr(self, "_authorize") else mcp_authorize
        allowed = auth_fn(
            principal_id=auth_principal,
            action="compliance",
            resource="gdpr-erase",
            db_path=auth_db,
            tenant_id=auth_tenant,
        )
        try:
            log_authorization_decision(
                principal_id=auth_principal,
                action="compliance",
                resource="gdpr-erase",
                allowed=bool(allowed),
                db_path=auth_db,
                tenant_id=auth_tenant,
            )
        except Exception as exc:
            logger.debug("gdpr auth decision audit failed: %s", exc)
        if not allowed:
            self._error("Forbidden: requires compliance:gdpr-erase role for this tenant", 403)
            return False
        return True

    def _reject_query_forgery(
        self,
        qs: dict[str, list[str]],
        auth_principal: str,
        auth_tenant: str,
    ) -> bool:
        query_override = {
            k: qs[k][0] for k in ("tenant_id", "principal_id") if k in qs and qs[k]
        }
        return self._reject_caller_forgery(query_override, auth_principal, auth_tenant)

    def _gdpr_gate(self) -> tuple[str, str] | None:
        ctx = self._resolve_gdpr_auth_context()
        if ctx is None:
            self._error("Forbidden: authenticated principal and tenant are required", 403)
            return None
        if not self._authorize_gdpr(ctx[0], ctx[1]):
            return None
        return ctx

    def _dispatch_gdpr_request(self, method: str, path: str, query_string: str) -> None:
        """Single dispatch entry point called from ``infra/api_server.py``."""
        if method == "GET":
            if not self._require_auth():
                return
            if self._rate_limited(key=getattr(self, "_principal_id", None)):
                self._error("Rate limit exceeded", 429)
                return

        subpath = path[len(_GDPR_PREFIX):].strip("/")
        qs = parse_qs(query_string) if query_string else {}

        if method == "POST":
            if subpath == "erase":
                self._handle_gdpr_erase()
            elif subpath == "export":
                self._handle_gdpr_export_post()
            elif subpath == "verify":
                self._handle_gdpr_verify()
            elif subpath == "holds":
                self._handle_gdpr_hold_place()
            else:
                self._error("Not found", 404)
        elif method == "GET":
            if subpath == "export":
                self._handle_gdpr_export_get(qs)
            elif subpath == "requests":
                self._handle_gdpr_list_requests(qs)
            elif subpath == "holds":
                self._handle_gdpr_list_holds(qs)
            else:
                self._error("Not found", 404)
        elif method == "DELETE":
            if subpath == "holds":
                self._handle_gdpr_hold_release(None, qs)
            elif subpath.startswith("holds/"):
                self._handle_gdpr_hold_release(subpath[len("holds/"):], qs)
            else:
                self._error("Not found", 404)
        else:
            self._error("Method not allowed", 405)

    def _handle_gdpr_erase(self) -> None:
        """POST /api/v1/compliance/gdpr/erase — GDPR Right-to-Be-Forgotten."""
        try:
            req = self._read_json_body()
        except ValueError as exc:
            self._error(str(exc), 400)
            return
        if not isinstance(req, dict):
            self._error("Request body must be a JSON object", 400)
            return

        ctx = self._resolve_gdpr_auth_context()
        if ctx is None:
            self._error("Forbidden: authenticated principal and tenant are required", 403)
            return
        auth_principal, auth_tenant = ctx
        if self._reject_caller_forgery(req, auth_principal, auth_tenant):
            return
        if not self._authorize_gdpr(auth_principal, auth_tenant):
            return

        if req.get("confirm") is not True:
            self._error("GDPR erase is destructive and requires literal confirm=true", 400)
            return

        try:
            from infra.db import open_db
            from infra.gdpr import DuplicateRequestError, gdpr_erase, validate_data_subject_sub

            sub = validate_data_subject_sub(req.get("data_subject_sub"))
            req_id = req.get("request_id")
            db_path = Path(str(self.server.db_path))
            with open_db(db_path) as conn:
                result = gdpr_erase(
                    conn=cast(sqlite3.Connection, conn),
                    principal_id=auth_principal,
                    data_subject_sub=sub,
                    tenant_id=auth_tenant,
                    request_id=req_id,
                    db_path=db_path,
                )
            if result.get("status") == "held_legal_hold":
                self._write_json(result, status_code=409)
                return
            self.server.bump_write_epoch()
            self._write_json(result)
        except DuplicateRequestError:
            self._error("Duplicate GDPR request_id", 409)
        except ValueError as exc:
            self._error(str(exc), 400)
        except Exception as exc:
            logger.warning("_handle_gdpr_erase failed: %s", type(exc).__name__)
            self._error("GDPR erase failed", 500)

    def _run_gdpr_export(
        self,
        data_subject_sub: Any,
        request_id: Any,
        auth_principal: str,
        auth_tenant: str,
    ) -> None:
        try:
            from infra.db import open_db
            from infra.gdpr import DuplicateRequestError, gdpr_export_subject, validate_data_subject_sub

            sub = validate_data_subject_sub(data_subject_sub)
            db_path = Path(str(self.server.db_path))
            with open_db(db_path) as conn:
                result = gdpr_export_subject(
                    conn=cast(sqlite3.Connection, conn),
                    principal_id=auth_principal,
                    data_subject_sub=sub,
                    tenant_id=auth_tenant,
                    request_id=request_id,
                    db_path=db_path,
                )
            self._write_json(result)
        except DuplicateRequestError:
            self._error("Duplicate GDPR request_id", 409)
        except ValueError as exc:
            self._error(str(exc), 400)
        except Exception as exc:
            logger.warning("_handle_gdpr_export failed: %s", type(exc).__name__)
            self._error("GDPR export failed", 500)

    def _handle_gdpr_export_post(self) -> None:
        """POST /api/v1/compliance/gdpr/export — Art. 15/20 DSAR export."""
        try:
            req = self._read_json_body()
        except ValueError as exc:
            self._error(str(exc), 400)
            return
        if not isinstance(req, dict):
            self._error("Request body must be a JSON object", 400)
            return
        ctx = self._resolve_gdpr_auth_context()
        if ctx is None:
            self._error("Forbidden: authenticated principal and tenant are required", 403)
            return
        if self._reject_caller_forgery(req, ctx[0], ctx[1]):
            return
        if not self._authorize_gdpr(ctx[0], ctx[1]):
            return
        self._run_gdpr_export(req.get("data_subject_sub"), req.get("request_id"), ctx[0], ctx[1])

    def _handle_gdpr_export_get(self, qs: dict[str, list[str]]) -> None:
        """GET /api/v1/compliance/gdpr/export?data_subject_sub=..."""
        ctx = self._resolve_gdpr_auth_context()
        if ctx is None:
            self._error("Forbidden: authenticated principal and tenant are required", 403)
            return
        query_override = {
            k: qs[k][0] for k in ("tenant_id", "principal_id") if k in qs and qs[k]
        }
        if self._reject_caller_forgery(query_override, ctx[0], ctx[1]):
            return
        if not self._authorize_gdpr(ctx[0], ctx[1]):
            return
        sub = qs.get("data_subject_sub", [None])[0]
        req_id = qs.get("request_id", [None])[0]
        self._run_gdpr_export(sub, req_id, ctx[0], ctx[1])

    def _handle_gdpr_list_requests(self, qs: dict[str, list[str]]) -> None:
        """GET /api/v1/compliance/gdpr/requests — Tenant-scoped request ledger."""
        ctx = self._resolve_gdpr_auth_context()
        if ctx is None:
            self._error("Forbidden: authenticated principal and tenant are required", 403)
            return
        if self._reject_query_forgery(qs, ctx[0], ctx[1]):
            return
        if not self._authorize_gdpr(ctx[0], ctx[1]):
            return
        raw_limit = qs.get("limit", ["100"])[0]
        try:
            limit = max(1, min(int(raw_limit), 200))
        except (TypeError, ValueError):
            limit = 100
        try:
            from infra.db import open_db
            from infra.gdpr import list_gdpr_requests

            db_path = Path(str(self.server.db_path))
            with open_db(db_path) as conn:
                items = list_gdpr_requests(cast(sqlite3.Connection, conn), ctx[1], limit=limit)
            self._write_json({"tenant_id": ctx[1], "requests": items})
        except Exception as exc:
            logger.warning("_handle_gdpr_list_requests failed: %s", type(exc).__name__)
            self._error("Failed to list GDPR requests", 500)

    def _handle_gdpr_verify(self) -> None:
        """POST /api/v1/compliance/gdpr/verify — Verify Ed25519 cert or manifest."""
        try:
            req = self._read_json_body()
        except ValueError as exc:
            self._error(str(exc), 400)
            return
        if not isinstance(req, dict):
            self._error("Request body must be a JSON object", 400)
            return
        ctx = self._resolve_gdpr_auth_context()
        if ctx is None:
            self._error("Forbidden: authenticated principal and tenant are required", 403)
            return
        if self._reject_caller_forgery(req, ctx[0], ctx[1]):
            return
        if not self._authorize_gdpr(ctx[0], ctx[1]):
            return
        if req.get("public_pem") is not None:
            self._error(
                "Caller-supplied public_pem is not permitted; certificates are verified against the server key",
                400,
            )
            return
        cert = req.get("certificate", req.get("manifest", req))
        if not isinstance(cert, dict):
            self._error("certificate must be a JSON object", 400)
            return
        cert_tenant = cert.get("tenant_id")
        if not isinstance(cert_tenant, str) or cert_tenant.strip() != ctx[1]:
            self._error("Forbidden: certificate tenant_id does not match authenticated tenant", 403)
            return
        try:
            from infra.gdpr import verify_certificate

            db_path = Path(str(self.server.db_path))
            valid = verify_certificate(
                cert,
                public_pem=None,
                key_path=db_path.parent / ".gdpr_signing_key",
            )
            self._write_json({"valid": bool(valid)})
        except Exception as exc:
            logger.warning("_handle_gdpr_verify failed: %s", type(exc).__name__)
            self._error("Certificate verification failed", 500)

    def _handle_gdpr_list_holds(self, qs: dict[str, list[str]]) -> None:
        """GET /api/v1/compliance/gdpr/holds — List tenant-scoped legal holds."""
        ctx = self._resolve_gdpr_auth_context()
        if ctx is None:
            self._error("Forbidden: authenticated principal and tenant are required", 403)
            return
        if self._reject_query_forgery(qs, ctx[0], ctx[1]):
            return
        if not self._authorize_gdpr(ctx[0], ctx[1]):
            return
        status_filter = qs.get("status", [None])[0]
        raw_limit = qs.get("limit", ["100"])[0]
        try:
            limit = max(1, min(int(raw_limit), 500))
        except (TypeError, ValueError):
            limit = 100
        try:
            from infra.db import open_db
            from infra.gdpr import list_legal_holds

            db_path = Path(str(self.server.db_path))
            with open_db(db_path) as conn:
                holds = list_legal_holds(
                    cast(sqlite3.Connection, conn),
                    ctx[1],
                    status=status_filter,
                    limit=limit,
                )
            self._write_json({"tenant_id": ctx[1], "holds": holds})
        except Exception as exc:
            logger.warning("_handle_gdpr_list_holds failed: %s", type(exc).__name__)
            self._error("Failed to list legal holds", 500)

    def _handle_gdpr_hold_place(self) -> None:
        """POST /api/v1/compliance/gdpr/holds — Place an active legal hold."""
        try:
            req = self._read_json_body()
        except ValueError as exc:
            self._error(str(exc), 400)
            return
        if not isinstance(req, dict):
            self._error("Request body must be a JSON object", 400)
            return
        ctx = self._resolve_gdpr_auth_context()
        if ctx is None:
            self._error("Forbidden: authenticated principal and tenant are required", 403)
            return
        if self._reject_caller_forgery(req, ctx[0], ctx[1]):
            return
        if not self._authorize_gdpr(ctx[0], ctx[1]):
            return
        try:
            from infra.db import open_db
            from infra.gdpr import place_legal_hold

            db_path = Path(str(self.server.db_path))
            with open_db(db_path) as conn:
                hold = place_legal_hold(
                    conn=cast(sqlite3.Connection, conn),
                    tenant_id=ctx[1],
                    data_subject_sub=req.get("data_subject_sub"),
                    reason=req.get("reason", ""),
                    created_by=ctx[0],
                    expires_at=req.get("expires_at"),
                    db_path=db_path,
                )
            self._write_json(hold, status_code=201)
        except ValueError as exc:
            self._error(str(exc), 400)
        except Exception as exc:
            logger.warning("_handle_gdpr_hold_place failed: %s", type(exc).__name__)
            self._error("Failed to place legal hold", 500)

    def _handle_gdpr_hold_release(self, path_hold_id: str | None, qs: dict[str, list[str]]) -> None:
        """DELETE /api/v1/compliance/gdpr/holds[/<hold_id>] — Release a legal hold."""
        ctx = self._resolve_gdpr_auth_context()
        if ctx is None:
            self._error("Forbidden: authenticated principal and tenant are required", 403)
            return
        if self._reject_query_forgery(qs, ctx[0], ctx[1]):
            return
        body: dict[str, Any] | None = None
        hold_id = (path_hold_id or "").strip() or (qs.get("hold_id", [""])[0] or "").strip()
        try:
            parsed_body = self._read_json_body()
            if isinstance(parsed_body, dict):
                body = parsed_body
        except ValueError:
            body = None
        if body is not None and self._reject_caller_forgery(body, ctx[0], ctx[1]):
            return
        if not self._authorize_gdpr(ctx[0], ctx[1]):
            return
        if not hold_id and body is not None and isinstance(body.get("hold_id"), str):
            hold_id = body["hold_id"].strip()
        if not hold_id:
            self._error("hold_id is required", 400)
            return
        try:
            from infra.db import open_db
            from infra.gdpr import HoldNotFoundError, release_legal_hold

            db_path = Path(str(self.server.db_path))
            with open_db(db_path) as conn:
                released = release_legal_hold(
                    conn=cast(sqlite3.Connection, conn),
                    tenant_id=ctx[1],
                    hold_id=hold_id,
                    released_by=ctx[0],
                )
            self._write_json(released)
        except HoldNotFoundError as exc:
            self._error(str(exc), 404)
        except ValueError as exc:
            self._error(str(exc), 400)
        except Exception as exc:
            logger.warning("_handle_gdpr_hold_release failed: %s", type(exc).__name__)
            self._error("Failed to release legal hold", 500)


__all__ = ["GdprMixin"]
