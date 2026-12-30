"""Authentication, RBAC, ACL, SSO/login, and cloud gateway/billing route mixin.

Extracted from ``infra/api_server.py`` (SIMP-007). Contains zero raw
content-table SQL writes.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional
from urllib.parse import parse_qs, unquote, urlparse

logger = logging.getLogger(__name__)


def _srv():
    from infra import api_server as _mod
    return _mod


class AuthCloudMixin:
    """Auth/RBAC/ACL enforcement and cloud gateway/billing handlers."""

    if TYPE_CHECKING:
        server: Any
        headers: Any
        path: str
        client_address: Any
        wfile: Any
        _AUTH_COOKIE: str
        _principal: Any
        _principal_id: Optional[str]
        _tenant_id: Optional[str]
        _error: Any
        _finalize_connection_policy: Any
        _read_json_body: Any
        _read_raw_body: Any
        _write_json: Any
        end_headers: Any
        send_header: Any
        send_response: Any

    def _cookie_security_attr(self) -> str:
        """Append Secure flag when served over HTTPS or a non-loopback listener."""
        trust_proxy = bool(getattr(self.server, "trust_proxy", False))
        proto = ""
        if trust_proxy:
            hdrs = getattr(self, "headers", None)
            proto = (hdrs.get("X-Forwarded-Proto", "") if hdrs else "").split(",")[0].strip().lower()
        host = getattr(self.server, "host", "127.0.0.1")
        is_secure = (
            proto == "https"
            or bool(getattr(self.server, "tls_enabled", False))
            or not _srv()._is_loopback(str(host))
        )
        return "; Secure" if is_secure else ""

    _CSRF_COOKIE = "am_csrf"

    def _csrf_hmac_key(self) -> bytes:
        """Return a stable per-server CSPRNG secret for binding am_csrf to am_token."""
        key = getattr(self.server, "_csrf_hmac_key", None)
        if isinstance(key, bytes) and len(key) >= 32:
            return key
        lock = getattr(self.server, "_rate_lock", None)
        if lock is None:
            lock = threading.Lock()
            setattr(self.server, "_rate_lock", lock)
        with lock:
            key = getattr(self.server, "_csrf_hmac_key", None)
            if not (isinstance(key, bytes) and len(key) >= 32):
                key = secrets.token_bytes(32)
                setattr(self.server, "_csrf_hmac_key", key)
            return key

    def _compute_bound_csrf(self, session_token: str) -> str:
        """Derive a session-bound CSRF token via HMAC-SHA256 over the active session token."""
        digest = hmac.new(
            self._csrf_hmac_key(),
            f"am-csrf-v1:{session_token}".encode("utf-8"),
            hashlib.sha256,
        ).digest()
        return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")

    def _verify_cookie_csrf(self, cookie_token: str, *, check_origin: bool = True) -> bool:
        """Verify Origin and session-bound double-submit CSRF cookie/header pair."""
        def _deny(msg: str) -> bool:
            try:
                from infra.observability import get_registry

                get_registry().record_auth_decision("deny")
            except Exception:
                pass
            self._error(msg, 403)
            return False

        if check_origin:
            origin = (self.headers.get("Origin") or "").strip()
            if not origin or not _srv()._is_allowed_cors_origin(origin):
                return _deny("Forbidden: CSRF origin check failed")

        cookie_csrf = self._cookie_csrf().strip()
        header_csrf = (self.headers.get("X-CSRF-Token") or "").strip()
        expected_csrf = self._compute_bound_csrf(cookie_token)
        if (
            not cookie_csrf
            or not header_csrf
            or not hmac.compare_digest(cookie_csrf, header_csrf)
            or not hmac.compare_digest(cookie_csrf, expected_csrf)
        ):
            return _deny("Forbidden: CSRF token validation failed")
        return True

    def _set_auth_cookie(self, token: str, csrf_token: str | None = None) -> None:
        """Queue the HttpOnly JWT session cookie (and optional CSRF cookie).

        Stored on the handler and emitted by ``_write_json`` (which calls
        ``send_response`` first). Calling ``send_header`` directly here would
        prepend the cookie before the status line and corrupt the response.
        """
        sec = self._cookie_security_attr()
        cookies = [
            f"{self._AUTH_COOKIE}={token}; HttpOnly; SameSite=Strict{sec}; "
            f"Path=/; Max-Age=3600",
        ]
        if csrf_token:
            cookies.append(
                f"{self._CSRF_COOKIE}={csrf_token}; SameSite=Strict{sec}; "
                f"Path=/; Max-Age=3600",
            )
        self._pending_cookies = cookies

    def _set_csrf_cookie(self, csrf_token: str) -> None:
        """Queue a non-HttpOnly SameSite=Strict double-submit CSRF cookie."""
        sec = self._cookie_security_attr()
        pending = list(getattr(self, "_pending_cookies", None) or [])
        pending.append(
            f"{self._CSRF_COOKIE}={csrf_token}; SameSite=Strict{sec}; Path=/; Max-Age=3600"
        )
        self._pending_cookies = pending

    def _clear_auth_cookie(self) -> None:
        sec = self._cookie_security_attr()
        self._pending_cookies = [
            f"{self._AUTH_COOKIE}=; HttpOnly; SameSite=Strict{sec}; Path=/; Max-Age=0",
            f"{self._CSRF_COOKIE}=; SameSite=Strict{sec}; Path=/; Max-Age=0",
        ]

    def _cookie_value(self, name: str) -> str:
        """Return the named cookie value from the Cookie header, if present."""
        raw = self.headers.get("Cookie", "")
        if not raw:
            return ""
        prefix = f"{name}="
        for part in raw.split(";"):
            part = part.strip()
            if part.startswith(prefix):
                return part[len(prefix) :]
        return ""

    def _cookie_token(self) -> str:
        """Return the JWT from the session cookie, if present."""
        return self._cookie_value(self._AUTH_COOKIE)

    def _cookie_csrf(self) -> str:
        """Return the CSRF double-submit token from the cookie, if present."""
        return self._cookie_value(self._CSRF_COOKIE)

    def _principal_roles_and_admin(self, principal_id: str | None) -> tuple[list[str], bool]:
        """Return ``(sorted_role_names, is_global_admin)`` for *principal_id*."""
        if not principal_id:
            return ([], False)
        from infra._lazy_imports import connection_pool, safe_close_db

        conn = None
        try:
            conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
            rows = conn.execute(
                "SELECT DISTINCT r.name FROM role_bindings rb "
                "JOIN roles r ON r.id = rb.role_id "
                "WHERE rb.principal_id = ? "
                "ORDER BY r.name",
                (principal_id,),
            ).fetchall()
            roles = [str(r[0]) for r in rows if r and r[0]]
            is_global_admin = self._is_global_rbac_admin(conn, principal_id)
            return (roles, is_global_admin)
        except Exception as exc:
            logger.debug("_principal_roles_and_admin failed: %s", exc)
            return ([], False)
        finally:
            if conn is not None:
                safe_close_db(conn)

    def _rate_limited(self, key: str | None = None) -> bool:
        """Sliding-window per-key rate limit. Returns True if caller is limited.

        ``key`` defaults to the client IP when ``None``.  After authentication
        the caller should pass the principal ID so limits are per-user, not
        per-IP.  Limits are best-effort and never raise.  Disabled when the
        limit is <= 0.
        """
        limit = getattr(self.server, "rate_limit", 0)
        if limit <= 0:
            return False
        if key is None:
            if hasattr(self, "_client_ip"):
                key = self._client_ip()
            elif isinstance(self.client_address, tuple) and self.client_address:
                key = str(self.client_address[0])
            else:
                key = "unix"
        window = getattr(self.server, "rate_window", 60)
        now = time.time()
        store = self.server._rate_buckets  # type: ignore[attr-defined]
        lock = self.server._rate_lock  # type: ignore[attr-defined]
        with lock:
            times = store.get(key, [])
            times = [t for t in times if now - t < window]
            if len(times) >= limit:
                store[key] = times
                try:
                    from infra.observability import get_registry
                    hdrs = getattr(self, "headers", None)
                    surface = "ws" if (hdrs and str(hdrs.get("Upgrade", "")).lower() == "websocket") else "http"
                    get_registry().record_rate_limit_reject(surface)
                except Exception:
                    pass
                return True
            times.append(now)
            store[key] = times
        return False

    def _is_global_rbac_admin(self, conn: sqlite3.Connection, principal_id: str | None) -> bool:
        """True only if *principal_id* holds an explicit global/platform ops:admin role."""
        if not principal_id:
            return False
        try:
            row = conn.execute(
                "SELECT 1 FROM role_bindings rb "
                "JOIN roles r ON r.id = rb.role_id "
                "WHERE rb.principal_id = ? "
                "  AND r.name = 'ops:admin' "
                "  AND r.tenant_id = 'global' "
                "LIMIT 1",
                (principal_id,),
            ).fetchone()
            return row is not None
        except Exception as exc:
            logger.debug("_is_global_rbac_admin failed: %s", exc)
            return False

    def _effective_auth_mode(self) -> str:
        """Return this server instance's auth mode (defaults to fail-closed)."""
        server_mode = getattr(self.server, "auth_mode", None)
        if server_mode is not None and str(server_mode).strip():
            mode = str(server_mode).strip().lower()
            if mode not in ("closed", "open"):
                raise ValueError(f"Invalid MEMORY_AUTH_MODE={server_mode!r}; expected 'closed' or 'open'")
            return mode
        from infra.authorizer import _auth_mode
        return _auth_mode()

    def _authorize(
        self,
        principal_id: str | None,
        action: str,
        resource: str = "memory",
        db_path: str | None = None,
        *,
        tenant_id: str | None = None,
    ) -> bool:
        """Authorize a request honoring APIServer.auth_mode per server instance."""
        from infra.authorizer import (
            _is_cross_tenant_admin,
            _normalize_action,
            _normalize_resource,
            _principal_tenant,
            mcp_authorize,
        )

        target_db = db_path if db_path is not None else str(self.server.db_path)
        effective_mode = self._effective_auth_mode()
        env_mode = os.environ.get("MEMORY_AUTH_MODE", "closed").strip().lower() or "closed"
        if effective_mode == env_mode:
            allowed_res = mcp_authorize(
                principal_id=principal_id,
                action=action,
                resource=resource,
                db_path=target_db,
                tenant_id=tenant_id,
            )
            try:
                from infra.observability import get_registry
                get_registry().record_auth_decision("allow" if allowed_res else "deny")
            except Exception:
                pass
            return allowed_res

        open_mode = effective_mode == "open"
        norm_action = _normalize_action(action)
        norm_resource = _normalize_resource(resource)

        def _rec(ok: bool) -> bool:
            try:
                from infra.observability import get_registry

                get_registry().record_auth_decision("allow" if ok else "deny")
            except Exception:
                pass
            return ok

        if principal_id is None:
            return _rec(open_mode)
        if not principal_id:
            return _rec(False)
        pid = str(principal_id).lower()
        if not target_db:
            return _rec(open_mode)
        try:
            from infra.db import ProxyConnection, open_db
            from infra.rbac import check_permission

            from typing import cast

            with open_db(Path(target_db), timeout=5.0, write=False) as conn:
                if isinstance(conn, ProxyConnection):
                    allowed = check_permission(cast(sqlite3.Connection, conn), pid, norm_resource, norm_action)
                else:
                    allowed = check_permission(conn, pid, norm_resource, norm_action)
                if not allowed:
                    return _rec(open_mode)
                if tenant_id is not None:
                    p_tenant = _principal_tenant(conn, pid)
                    if p_tenant != tenant_id and not _is_cross_tenant_admin(conn, pid):
                        return _rec(False)
                return _rec(True)
        except Exception as exc:
            logger.warning("_authorize failed (fail-%s): %s", "open" if open_mode else "closed", exc)
            return _rec(open_mode)

    def _bind_and_validate_tenant_header(
        self,
        bound_tenant: str,
        *,
        allow_cross_tenant_admin: bool,
        principal_id: str | None,
        conn: sqlite3.Connection | None = None,
    ) -> bool:
        """Bind authoritative tenant and reject spoofed X-Tenant-ID headers."""
        canonical_bound = bound_tenant or "default"
        hdrs = getattr(self, "headers", None)
        raw_header = hdrs.get("X-Tenant-ID") if hdrs is not None else None
        if raw_header is None:
            self._tenant_id = canonical_bound
            return True
        if "\n" in raw_header or "\r" in raw_header:
            self._error("Invalid tenant ID format", 400)
            return False
        requested = raw_header.strip()
        if not requested or requested == canonical_bound:
            self._tenant_id = canonical_bound
            return True
        if not _srv()._TENANT_ID_RE.fullmatch(requested):
            self._error("Invalid tenant ID format", 400)
            return False
        if allow_cross_tenant_admin and principal_id:
            if conn is not None:
                is_global = self._is_global_rbac_admin(conn, principal_id)
            else:
                from infra._lazy_imports import connection_pool, safe_close_db
                pool_conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
                try:
                    is_global = self._is_global_rbac_admin(pool_conn, principal_id)
                finally:
                    safe_close_db(pool_conn)
            if is_global:
                self._tenant_id = requested
                return True
        self._error("Forbidden: X-Tenant-ID does not match authenticated principal tenant", 403)
        return False

    def _verify_jwt_principal(self, bearer: str) -> tuple[str, bool, str | None, Any, str]:
        """Verify a compact JWT via connection_pool and resolve its DB principal.

        Returns ``(status, allow_cross_tenant_admin, principal_id, principal, tenant_id)``
        where ``status`` is ``"ok"``, ``"invalid"``, or ``"unresolved"``.
        """
        from infra._lazy_imports import connection_pool, safe_close_db
        from infra.authlib_sso import resolve_principal_by_external_sub, verify_token
        from infra.rbac import Principal

        conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
        try:
            try:
                claims = verify_token(conn, bearer)
            except Exception as exc:
                logger.debug("JWT verification failed: %s", exc)
                return ("invalid", False, None, None, "default")
            sub = str(claims.get("sub") or "").strip()
            provider = str(claims.get("provider") or "").strip()
            raw_auth_kind = str(claims.get("auth_kind") or "").strip()
            if (
                raw_auth_kind == "legacy"
                and provider == "dashboard"
                and sub == "legacy"
            ):
                self._auth_kind = "legacy"
                legacy_id = getattr(self.server, "agent_id", "") or "legacy"
                return ("ok", False, legacy_id, None, "default")
            if not sub or not provider:
                return ("unresolved", False, None, None, "default")
            pid: str | None
            if raw_auth_kind == "dashboard_principal" and provider == "dashboard":
                self._auth_kind = "dashboard_principal"
                pid = sub
            else:
                self._auth_kind = raw_auth_kind or "jwt"
                pid = resolve_principal_by_external_sub(conn, provider, sub)
                if not pid:
                    return ("unresolved", False, None, None, "default")
            p_row = conn.execute(
                "SELECT kind, tenant_id, display_name FROM principals WHERE id = ? LIMIT 1",
                (pid,),
            ).fetchone()
            if not p_row:
                return ("unresolved", False, None, None, "default")
            bound_tenant = str(p_row[1] or "default")
            principal = Principal(
                id=pid,
                kind=str(p_row[0] or "user"),
                tenant_id=bound_tenant,
                display_name=str(p_row[2] or ""),
            )
            return ("ok", True, pid, principal, bound_tenant)
        finally:
            safe_close_db(conn)

    def _require_auth(self) -> bool:
        """Enforce fail-closed authentication with strict tenant binding."""
        self._principal = None
        self._principal_id = None
        self._tenant_id = None
        self._auth_kind = ""
        from infra.api_unix_daemon import is_unix_connection

        is_unix = is_unix_connection(self)
        if is_unix:
            peer = "unix"
        elif hasattr(self, "_client_ip"):
            peer = self._client_ip()
        elif isinstance(self.client_address, tuple) and self.client_address:
            peer = str(self.client_address[0])
        else:
            peer = "unix"
        def _record_auth(decision: str) -> None:
            try:
                from infra.observability import get_registry

                get_registry().record_auth_decision(decision)
            except Exception:
                pass

        if (
            not is_unix
            and peer != "unix"
            and getattr(self.server, "insecure_loopback", False)
            and _srv()._is_loopback(peer)
        ):
            self._principal_id = getattr(self.server, "agent_id", "") or os.environ.get("MEMORY_AGENT_ID", "ami")
            self._auth_kind = "insecure_loopback"
            ok = self._bind_and_validate_tenant_header(
                "default",
                allow_cross_tenant_admin=False,
                principal_id=self._principal_id,
            )
            _record_auth("allow" if ok else "deny")
            return ok
        auth = self.headers.get("Authorization", "")
        bearer = ""
        auth_via_cookie = False
        if auth.startswith("Bearer "):
            bearer = auth[7:].strip()
        else:
            cookie_tok = self._cookie_token()
            if cookie_tok:
                bearer = cookie_tok.strip()
                auth_via_cookie = True
        if not bearer:
            _record_auth("unauthenticated")
            self._error("Authorization required: Bearer <token> or session cookie", 401)
            return False

        # CSRF protection: cookie-authenticated state-changing requests must present
        # BOTH an exact allowed Origin header AND a session-bound X-CSRF-Token
        # double-submit header (missing, blank, null, spoofed, or unbound -> 403).
        if auth_via_cookie:
            req_method = str(getattr(self, "command", "") or "").upper()
            if req_method in ("POST", "PUT", "PATCH", "DELETE"):
                if not self._verify_cookie_csrf(bearer, check_origin=True):
                    return False

        # Fast path: static bearer token check skips JWT DB lookups (F-026).
        from infra.api_token import resolve_api_token_from_env
        from infra.authorizer import resolve_principal, timing_safe_compare

        static_token = str(getattr(self.server, "token", "") or "").strip()
        if not static_token:
            try:
                static_token = resolve_api_token_from_env()
            except ValueError:
                static_token = ""
        if static_token and timing_safe_compare(bearer, static_token):
            principal = None
            try:
                principal = resolve_principal(
                    db_path=str(self.server.db_path), token=bearer,
                )
            except Exception as exc:
                logger.debug("Static token principal lookup failed: %s", exc)
            if principal is not None:
                self._principal_id = principal.id
                self._principal = principal
                self._auth_kind = "api_token"
                bound_tenant = getattr(principal, "tenant_id", None) or "default"
                ok = self._bind_and_validate_tenant_header(
                    bound_tenant,
                    allow_cross_tenant_admin=True,
                    principal_id=self._principal_id,
                )
                _record_auth("allow" if ok else "deny")
                return ok
            self._principal_id = getattr(self.server, "agent_id", "") or os.environ.get("MEMORY_AGENT_ID", "ami")
            self._auth_kind = "legacy"
            ok = self._bind_and_validate_tenant_header(
                "default",
                allow_cross_tenant_admin=False,
                principal_id=self._principal_id,
            )
            _record_auth("allow" if ok else "deny")
            return ok

        # JWT path (only attempted for compact 3-part tokens).
        if bearer.count(".") == 2:
            status, allow_cross, pid, principal, bound_tenant = self._verify_jwt_principal(bearer)
            if status == "ok" and pid is not None:
                self._principal_id = pid
                self._principal = principal
                ok = self._bind_and_validate_tenant_header(
                    bound_tenant,
                    allow_cross_tenant_admin=allow_cross,
                    principal_id=pid,
                )
                _record_auth("allow" if ok else "deny")
                return ok
            if status == "unresolved":
                _record_auth("deny")
                self._error("Unauthorized: principal not resolved", 401)
                return False
            _record_auth("deny")
            self._error("Invalid token", 401)
            return False

        if not static_token:
            _record_auth("unauthenticated")
            self._error("Auth required: set MEMORY_API_TOKEN or request locally", 401)
            return False
        _record_auth("deny")
        self._error("Invalid token", 401)
        return False

    def _resolve_tenant_id(self) -> str:
        """Resolve the authoritative tenant ID bound to the authenticated principal.

        Client-supplied ``X-Tenant-ID`` headers are never trusted as a fallback
        here; they are validated and bound exclusively during authentication.
        """
        return (
            getattr(self, "_tenant_id", None)
            or getattr(getattr(self, "_principal", None), "tenant_id", None)
            or "default"
        )

    def _handle_login(self) -> None:
        """Exchange a valid API token for a JWT session cookie.

        Accepts either the static ``MEMORY_API_TOKEN``/``server.token`` or a
        ``[api.principals]``-mapped token. On success issues a short-lived JWT
        (signed by ``idem_token_key``) as an HttpOnly cookie. The dashboard's
        identity layer: it reuses the existing token trust anchor and the JWT
        signing/verification primitives — no new credential store.
        """
        origin = (self.headers.get("Origin") or "").strip()
        if origin and not _srv()._is_allowed_cors_origin(origin):
            self._error("Forbidden: Origin not allowed", 403)
            return

        try:
            req = self._read_json_body()
        except ValueError as e:
            self._error(str(e), 400)
            return
        token = (req.get("token") or "").strip()
        if not token:
            self._error("Missing token field", 400)
            return

        # Validate the presented token against the same anchors _require_auth
        # trusts. Resolves a principal so the JWT can carry the identity.
        principal_id = None
        principal_tenant = "default"
        from infra.audit import enqueue_audit
        from infra.authorizer import timing_safe_compare
        legacy = getattr(self.server, "token", "") or os.environ.get("MEMORY_API_TOKEN", "")
        if legacy and timing_safe_compare(token, legacy):
            # Legacy token grants full access; mint a cookie without a bound
            # principal (downstream RBAC is not enforced for it, matching the
            # pre-RBAC behaviour).
            principal_id = None
            principal_tenant = "default"
        else:
            from infra.authorizer import resolve_principal

            principal = resolve_principal(
                db_path=str(self.server.db_path), token=token,
            )
            if principal is not None:
                principal_id = principal.id
                principal_tenant = getattr(principal, "tenant_id", None) or "default"
            else:
                # Unknown token: fall back to static [api.principals] mapping so
                # a configured token still logs in even if no DB principal row
                # exists yet.
                from infra.authorizer import _load_principal_config

                entry = _load_principal_config().get(token)
                if entry:
                    principal_id = entry.partition(":")[-1]
                    principal_tenant = "default"

        if principal_id is None and not (legacy and timing_safe_compare(token, legacy)):
            enqueue_audit(
                str(self.server.db_path),
                "auth.login",
                {"auth_kind": "unknown"},
                error="invalid_token",
            )
            self._error("Invalid token", 403)
            return

        # Mint the JWT cookie (pooled connection; explicit auth_kind & tenant_id).
        try:
            from infra._lazy_imports import connection_pool, safe_close_db
            from infra.authlib_sso import sign_token

            is_legacy_tok = principal_id is None and bool(legacy and timing_safe_compare(token, legacy))
            _conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
            try:
                if not is_legacy_tok and principal_id is not None:
                    p_row = _conn.execute(
                        "SELECT tenant_id FROM principals WHERE id = ? LIMIT 1",
                        (principal_id,),
                    ).fetchone()
                    if p_row and p_row[0]:
                        principal_tenant = str(p_row[0])
                csrf_nonce = secrets.token_urlsafe(16)
                jwt_claims: dict[str, Any] = (
                    {
                        "sub": "legacy",
                        "provider": "dashboard",
                        "auth_kind": "legacy",
                        "tenant_id": "default",
                        "csrf_nonce": csrf_nonce,
                    }
                    if is_legacy_tok
                    else {
                        "sub": principal_id,
                        "provider": "dashboard",
                        "auth_kind": "dashboard_principal",
                        "tenant_id": principal_tenant,
                        "csrf_nonce": csrf_nonce,
                    }
                )
                jwt_token, _kid = sign_token(
                    _conn,
                    jwt_claims,
                    expires_in=3600,
                )
            finally:
                safe_close_db(_conn)
        except Exception as exc:
            logger.warning("_handle_login: token issuance failed: %s", exc)
            self._error("Login unavailable: token signing not configured", 503)
            return

        auth_kind = "legacy" if is_legacy_tok else "dashboard_principal"
        csrf_token = self._compute_bound_csrf(jwt_token)
        roles, is_global_admin = self._principal_roles_and_admin(principal_id)
        response_principal_id = (
            (getattr(self.server, "agent_id", "") or "legacy")
            if is_legacy_tok
            else principal_id
        )
        enqueue_audit(
            str(self.server.db_path),
            "auth.login",
            {"auth_kind": auth_kind, "tenant_id": principal_tenant},
            principal_id=response_principal_id or "legacy",
        )
        self._set_auth_cookie(jwt_token, csrf_token=csrf_token)
        self._write_json(
            {
                "status": "ok",
                "principal_id": response_principal_id,
                "tenant_id": principal_tenant,
                "roles": roles,
                "is_global_admin": is_global_admin,
                "auth_kind": auth_kind,
                "csrf_token": csrf_token,
            }
        )

    def _handle_auth_me(self) -> None:
        """Return the authenticated caller's scoped identity and CSRF token.

        Never returns raw bearer tokens or JWT values. Emits ``am_csrf`` only
        when authenticated via session cookie (never for Bearer callers).
        """
        principal_id = getattr(self, "_principal_id", None)
        tenant_id = self._resolve_tenant_id() if hasattr(self, "_resolve_tenant_id") else "default"
        auth_kind = str(getattr(self, "_auth_kind", "") or "unknown")
        roles, is_global_admin = self._principal_roles_and_admin(principal_id)
        auth_header = (self.headers.get("Authorization") or "").strip()
        cookie_tok = self._cookie_token().strip()
        via_cookie = (not auth_header.startswith("Bearer ")) and bool(cookie_tok)
        csrf_token = ""
        if via_cookie:
            expected_csrf = self._compute_bound_csrf(cookie_tok)
            existing_csrf = self._cookie_csrf().strip()
            csrf_token = expected_csrf
            if not existing_csrf or not hmac.compare_digest(existing_csrf, expected_csrf):
                self._set_csrf_cookie(expected_csrf)
        self._write_json(
            {
                "principal_id": principal_id,
                "tenant_id": tenant_id,
                "roles": roles,
                "is_global_admin": is_global_admin,
                "auth_kind": auth_kind,
                "csrf_token": csrf_token,
            }
        )

    def _handle_logout(self) -> None:
        """Clear the session cookie (CSRF/Origin enforced when cookie is present)."""
        from infra.audit import enqueue_audit

        cookie_tok = self._cookie_token().strip()
        if cookie_tok and not self._verify_cookie_csrf(cookie_tok, check_origin=True):
            return

        enqueue_audit(
            str(self.server.db_path),
            "auth.logout",
            {"status": "ok"},
            principal_id=getattr(self, "_principal_id", None),
        )
        self._clear_auth_cookie()
        self._write_json({"status": "ok"})

    def _require_rbac_admin(self) -> bool:
        """CHANGE 4: gate mutating RBAC/ACL endpoints behind an admin authz
        check. Returns True when the caller is authorized to mutate RBAC/ACL
        state, False otherwise (and writes a 403 response)."""
        principal_id = getattr(self, "_principal_id", None)
        tenant_id = self._resolve_tenant_id() if hasattr(self, "_resolve_tenant_id") else "default"
        try:
            # Authorize against the server's own DB (where RBAC tables live),
            # not the local memory dir — in tests and multi-DB deployments the
            # two can differ.
            auth_db = str(self.server.db_path)
            # RBAC/ACL administration is the control plane. A principal with
            # either the memory or operational super-admin role is permitted
            # (the default seed provides ``memory:admin`` and ``ops:admin``,
            # both of which carry the ``admin`` action on their resource).
            _allowed = self._authorize(
                principal_id, "admin", "memory", auth_db, tenant_id=tenant_id
            ) or self._authorize(
                principal_id, "admin", "ops", auth_db, tenant_id=tenant_id
            )
            if not _allowed:
                self._error(
                    "Forbidden: RBAC/ACL administration requires an admin role",
                    403,
                )
                return False
        except ImportError:
            # Authorizer unavailable: fail closed on admin endpoints.
            self._error("Forbidden: authorization subsystem unavailable", 403)
            return False
        return True

    def _handle_rbac_init(self) -> None:
        """POST /api/v1/rbac/init — seed default RBAC roles.

        CHANGE 4: bootstrap is allowed without an admin role ONLY when no
        principals exist yet (first-run setup). Once any principal exists,
        init requires admin authz like every other RBAC mutation.
        """
        try:
            from infra._lazy_imports import connection_pool, safe_close_db

            conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
            try:
                existing = conn.execute(
                    "SELECT COUNT(*) FROM principals"
                ).fetchone()
                has_principals = existing and existing[0] > 0
            finally:
                safe_close_db(conn)
            if has_principals and not self._require_rbac_admin():
                return
            from infra.rbac import seed_default_roles
            conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
            try:
                n = seed_default_roles(conn)
                conn.commit()
                self.server.bump_write_epoch()
                self._write_json({"created": n})
            finally:
                safe_close_db(conn)
        except Exception as e:
            logger.warning("_handle_rbac_init: %s", e)
            self._error("RBAC init failed", 500)

    def _can_mutate_rbac_tenant(self, conn: sqlite3.Connection, target_tenant: str) -> bool:
        """Return True iff caller matches target_tenant or holds a global admin role."""
        caller_tenant = self._resolve_tenant_id()
        if target_tenant == caller_tenant:
            return True
        return self._is_global_rbac_admin(conn, getattr(self, "_principal_id", None))

    def _handle_rbac_create_principal(self) -> None:
        """POST /api/v1/rbac/principals — create a principal (tenant-scoped)."""
        try:
            if not self._require_rbac_admin():
                return
            req = self._read_json_body()
        except ValueError as e:
            self._error(str(e), 400)
            return
        try:
            pid = req.get("id", "")
            if not pid:
                self._error("Missing id field", 400)
                return
            kind = req.get("kind", "agent")
            display_name = req.get("display_name", pid)
            tenant_id = str(req.get("tenant_id") or self._resolve_tenant_id())
            if not _srv()._TENANT_ID_RE.fullmatch(tenant_id):
                self._error("Invalid tenant_id format", 400)
                return
            from infra._lazy_imports import connection_pool, safe_close_db
            conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
            try:
                if not self._can_mutate_rbac_tenant(conn, tenant_id):
                    self._error("Forbidden: cross-tenant principal mutation denied", 403)
                    return
                existing = conn.execute(
                    "SELECT tenant_id FROM principals WHERE id = ? LIMIT 1",
                    (pid,),
                ).fetchone()
                if existing is not None:
                    if str(existing[0] or "default") != tenant_id and not self._can_mutate_rbac_tenant(conn, str(existing[0] or "default")):
                        self._error("Forbidden: cross-tenant principal overwrite denied", 403)
                        return
                    self._error("Principal already exists", 409)
                    return
                conn.execute(
                    "INSERT INTO principals (id, kind, display_name, tenant_id, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, datetime('now'), datetime('now'))",
                    (pid, kind, display_name, tenant_id),
                )
                conn.commit()
                self.server.bump_write_epoch()
                self._write_json({"id": pid, "status": "created"})
            finally:
                safe_close_db(conn)
        except Exception as e:
            logger.warning("_handle_rbac_create_principal: %s", e)
            self._error("RBAC principal creation failed", 500)

    def _handle_rbac_create_role(self) -> None:
        """POST /api/v1/rbac/roles — create a role (tenant-scoped)."""
        try:
            if not self._require_rbac_admin():
                return
            req = self._read_json_body()
        except ValueError as e:
            self._error(str(e), 400)
            return
        try:
            if not isinstance(req, dict):
                self._error("Request body must be a JSON object", 400)
                return
            raw_rid = req.get("id")
            if isinstance(raw_rid, bool) or not isinstance(raw_rid, str) or not raw_rid.strip():
                self._error("Missing or invalid id field", 400)
                return
            rid = raw_rid.strip()
            if any(ch in rid for ch in ("\x00", "\r", "\n")):
                self._error("Invalid id field", 400)
                return
            raw_name = req.get("name", rid)
            if isinstance(raw_name, bool) or not isinstance(raw_name, str) or not raw_name.strip():
                self._error("name must be a non-empty string", 400)
                return
            role_name = raw_name.strip()
            if any(ch in role_name for ch in ("\x00", "\r", "\n")):
                self._error("Invalid name field", 400)
                return
            raw_desc = req.get("description", "")
            if raw_desc is not None and (isinstance(raw_desc, bool) or not isinstance(raw_desc, str)):
                self._error("description must be a string", 400)
                return
            description = (raw_desc or "").strip()
            if any(ch in description for ch in ("\x00", "\r", "\n")):
                self._error("Invalid description field", 400)
                return
            raw_tenant = req.get("tenant_id")
            if raw_tenant is not None and (isinstance(raw_tenant, bool) or not isinstance(raw_tenant, str)):
                self._error("tenant_id must be a string", 400)
                return
            tenant_id = str(raw_tenant.strip() if isinstance(raw_tenant, str) and raw_tenant.strip() else self._resolve_tenant_id())
            if not _srv()._TENANT_ID_RE.fullmatch(tenant_id):
                self._error("Invalid tenant_id format", 400)
                return
            from infra._lazy_imports import connection_pool, safe_close_db
            conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
            try:
                if not self._can_mutate_rbac_tenant(conn, tenant_id):
                    self._error("Forbidden: cross-tenant role mutation denied", 403)
                    return
                existing = conn.execute(
                    "SELECT tenant_id FROM roles WHERE id = ? LIMIT 1",
                    (rid,),
                ).fetchone()
                if existing is not None:
                    if str(existing[0] or "default") != tenant_id and not self._can_mutate_rbac_tenant(conn, str(existing[0] or "default")):
                        self._error("Forbidden: cross-tenant role overwrite denied", 403)
                        return
                    self._error("Role already exists", 409)
                    return
                conn.execute(
                    "INSERT INTO roles (id, name, description, tenant_id) VALUES (?, ?, ?, ?)",
                    (rid, role_name, description or None, tenant_id),
                )
                conn.commit()
                self.server.bump_write_epoch()
                try:
                    from infra.audit import enqueue_audit
                    enqueue_audit(
                        db_path=str(self.server.db_path),
                        tool="rbac_create_role",
                        args={"role_id": rid, "name": role_name, "tenant_id": tenant_id},
                        results_count=1,
                        principal_id=getattr(self, "_principal_id", None),
                        tenant_id=tenant_id,
                    )
                except Exception:
                    pass
                self._write_json({"id": rid, "name": role_name, "tenant_id": tenant_id, "status": "created"})
            finally:
                safe_close_db(conn)
        except Exception as e:
            logger.warning("_handle_rbac_create_role: %s", e)
            self._error("RBAC role creation failed", 500)

    @staticmethod
    def _role_has_ops_admin_policy(conn: sqlite3.Connection, role_id: str) -> bool:
        """True if *role_id* carries any non-deny policy granting ops/wildcard admin."""
        try:
            has_effect = any(
                col[1] == "effect"
                for col in conn.execute("PRAGMA table_info(policies)").fetchall()
            )
            if has_effect:
                row = conn.execute(
                    "SELECT 1 FROM policies "
                    "WHERE role_id = ? "
                    "  AND LOWER(TRIM(resource)) IN ('ops', '*') "
                    "  AND LOWER(TRIM(action)) IN ('admin', '*') "
                    "  AND (effect IS NULL OR LOWER(TRIM(effect)) != 'deny') "
                    "LIMIT 1",
                    (role_id,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT 1 FROM policies "
                    "WHERE role_id = ? "
                    "  AND LOWER(TRIM(resource)) IN ('ops', '*') "
                    "  AND LOWER(TRIM(action)) IN ('admin', '*') "
                    "LIMIT 1",
                    (role_id,),
                ).fetchone()
            return row is not None
        except Exception as exc:
            logger.warning("_role_has_ops_admin_policy failed (fail-closed): %s", exc)
            return True

    def _handle_rbac_grant(self) -> None:
        """POST /api/v1/rbac/bindings — grant a role to a principal (tenant-scoped)."""
        try:
            if not self._require_rbac_admin():
                return
            req = self._read_json_body()
        except ValueError as e:
            self._error(str(e), 400)
            return
        try:
            principal_id = req.get("principal_id", "")
            role_id = req.get("role_id", "")
            if not principal_id or not role_id:
                self._error("principal_id and role_id required", 400)
                return
            from infra._lazy_imports import connection_pool, safe_close_db
            conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
            try:
                p_row = conn.execute("SELECT tenant_id FROM principals WHERE id = ? LIMIT 1", (principal_id,)).fetchone()
                r_row = conn.execute("SELECT tenant_id, name FROM roles WHERE id = ? LIMIT 1", (role_id,)).fetchone()
                if p_row is None or r_row is None:
                    self._error("Principal or role not found", 404)
                    return
                p_tenant = str(p_row[0] or "default")
                r_tenant = str(r_row[0] or "default")
                r_name = str(r_row[1] or "")
                is_global_admin = self._is_global_rbac_admin(conn, getattr(self, "_principal_id", None))
                if is_global_admin:
                    can_bind_role = True
                elif r_tenant in ("default", "global"):
                    can_bind_role = (
                        r_name.strip().lower() != "ops:admin"
                        and not self._role_has_ops_admin_policy(conn, role_id)
                    )
                else:
                    can_bind_role = r_tenant == self._resolve_tenant_id()
                if not self._can_mutate_rbac_tenant(conn, p_tenant) or not can_bind_role:
                    self._error("Forbidden: cross-tenant role binding denied", 403)
                    return
                from infra.audit import enqueue_audit
                from infra.rbac import grant_role

                actor = getattr(self, "_principal_id", None) or "api"
                ok = grant_role(
                    conn,
                    principal_id,
                    role_id,
                    granted_by=actor,
                    tenant_id=p_tenant,
                )
                if not ok:
                    self._error("RBAC grant failed", 500)
                    return
                enqueue_audit(
                    str(self.server.db_path),
                    "rbac.grant",
                    {"principal_id": principal_id, "role_id": role_id, "tenant_id": p_tenant},
                    principal_id=actor,
                )
                self.server.bump_write_epoch()
                self._write_json({"status": "granted"})
            finally:
                safe_close_db(conn)
        except Exception as e:
            logger.warning("_handle_rbac_grant: %s", e)
            self._error("RBAC grant failed", 500)

    def _handle_rbac_revoke(self) -> None:
        """DELETE /api/v1/rbac/bindings — revoke a role from a principal (tenant-scoped)."""
        try:
            if not self._require_rbac_admin():
                return
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)
            principal_id = params.get("principal_id", [None])[0]
            role_id = params.get("role_id", [None])[0]
            if not principal_id or not role_id:
                self._error("Query params principal_id and role_id required", 400)
                return
            from infra._lazy_imports import connection_pool, safe_close_db
            conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
            try:
                p_row = conn.execute("SELECT tenant_id FROM principals WHERE id = ? LIMIT 1", (principal_id,)).fetchone()
                r_row = conn.execute("SELECT tenant_id FROM roles WHERE id = ? LIMIT 1", (role_id,)).fetchone()
                if p_row is None or r_row is None:
                    self._error("Principal or role not found", 404)
                    return
                p_tenant = str(p_row[0] or "default")
                if not self._can_mutate_rbac_tenant(conn, p_tenant) or not self._can_mutate_rbac_tenant(conn, str(r_row[0] or "default")):
                    self._error("Forbidden: cross-tenant role revocation denied", 403)
                    return
                from infra.audit import enqueue_audit
                from infra.rbac import revoke_role

                actor = getattr(self, "_principal_id", None) or "api"
                ok = revoke_role(
                    conn,
                    principal_id,
                    role_id,
                    performed_by=actor,
                    tenant_id=p_tenant,
                )
                if not ok:
                    self._error("RBAC revoke failed", 500)
                    return
                enqueue_audit(
                    str(self.server.db_path),
                    "rbac.revoke",
                    {"principal_id": principal_id, "role_id": role_id, "tenant_id": p_tenant},
                    principal_id=actor,
                )
                self.server.bump_write_epoch()
                self._write_json({"status": "revoked"})
            finally:
                safe_close_db(conn)
        except Exception as e:
            logger.warning("_handle_rbac_revoke: %s", e)
            self._error("RBAC revoke failed", 500)

    # ── ACL ─────────────────────────────────────────────────────────────────

    def _handle_acl_add_rule(self) -> None:
        """POST /api/v1/acl/rules — add an ACL override rule (tenant-scoped)."""
        try:
            if not self._require_rbac_admin():
                return
            req = self._read_json_body()
        except ValueError as e:
            self._error(str(e), 400)
            return
        try:
            principal_id = req.get("principal_id", "")
            resource_id = req.get("resource_id", "")
            action = req.get("action", "")
            effect = str(req.get("effect", "allow")).strip().lower()
            if not principal_id or not resource_id or not action:
                self._error("principal_id, resource_id, action required", 400)
                return
            if effect not in ("allow", "deny"):
                self._error("effect must be 'allow' or 'deny'", 400)
                return
            from infra._lazy_imports import connection_pool, safe_close_db
            conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
            try:
                p_row = conn.execute("SELECT tenant_id FROM principals WHERE id = ? LIMIT 1", (principal_id,)).fetchone()
                if p_row is None:
                    self._error("Principal not found", 404)
                    return
                p_tenant = str(p_row[0] or "default")
                if not self._can_mutate_rbac_tenant(conn, p_tenant):
                    self._error("Forbidden: cross-tenant ACL mutation denied", 403)
                    return
                from infra.audit import enqueue_audit
                from infra.rbac import upsert_acl_override

                actor = getattr(self, "_principal_id", None) or "api"
                ok = upsert_acl_override(
                    conn,
                    principal_id,
                    resource_id,
                    action,
                    effect,
                    granted_by=actor,
                    tenant_id=p_tenant,
                )
                if not ok:
                    self._error("ACL rule creation failed", 500)
                    return
                enqueue_audit(
                    str(self.server.db_path),
                    "acl.add_rule",
                    {
                        "principal_id": principal_id,
                        "resource_id": resource_id,
                        "action": action,
                        "effect": effect,
                        "tenant_id": p_tenant,
                    },
                    principal_id=actor,
                )
                self.server.bump_write_epoch()
                self._write_json({"status": "added"})
            finally:
                safe_close_db(conn)
        except Exception as e:
            logger.warning("_handle_acl_add_rule: %s", e)
            self._error("ACL rule creation failed", 500)

    def _handle_acl_delete_rule(self) -> None:
        """DELETE /api/v1/acl/rules — delete an ACL override rule (tenant-scoped)."""
        try:
            if not self._require_rbac_admin():
                return
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)
            principal_id = params.get("principal_id", [None])[0]
            resource_id = params.get("resource_id", [None])[0]
            action = params.get("action", [None])[0]
            if not principal_id or not resource_id or not action:
                self._error("Query params principal_id, resource_id, action required", 400)
                return
            from infra._lazy_imports import connection_pool, safe_close_db
            conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
            try:
                p_row = conn.execute("SELECT tenant_id FROM principals WHERE id = ? LIMIT 1", (principal_id,)).fetchone()
                if p_row is None:
                    self._error("Principal not found", 404)
                    return
                p_tenant = str(p_row[0] or "default")
                if not self._can_mutate_rbac_tenant(conn, p_tenant):
                    self._error("Forbidden: cross-tenant ACL deletion denied", 403)
                    return
                from infra.audit import enqueue_audit
                from infra.rbac import delete_acl_override

                actor = getattr(self, "_principal_id", None) or "api"
                ok = delete_acl_override(
                    conn,
                    principal_id,
                    resource_id,
                    action,
                    performed_by=actor,
                    tenant_id=p_tenant,
                )
                if not ok:
                    self._error("ACL rule deletion failed", 500)
                    return
                enqueue_audit(
                    str(self.server.db_path),
                    "acl.delete_rule",
                    {
                        "principal_id": principal_id,
                        "resource_id": resource_id,
                        "action": action,
                        "tenant_id": p_tenant,
                    },
                    principal_id=actor,
                )
                self.server.bump_write_epoch()
                self._write_json({"status": "deleted"})
            finally:
                safe_close_db(conn)
        except Exception as e:
            logger.warning("_handle_acl_delete_rule: %s", e)
            self._error("ACL rule deletion failed", 500)

    @property
    def cloud_store(self):
        from pathlib import Path
        if self.server._cloud_store is None:
            from infra_cloud.store import CloudStateStore
            db_path = Path(self.server.db_path).parent / "cloud_state.db"
            self.server._cloud_store = CloudStateStore(db_path)
        return self.server._cloud_store

    def _handle_gateway_proxy(
        self, deployment_subpath: str, method: str, query_string: str = "",
        body: bytes | None = None,
    ) -> None:
        """Proxy /gateway/<deployment_id>/<path> to the deployment's own REST API.

        Uses GatewayRouter for lookup, usage metering, and limit enforcement.
        """
        from infra_cloud.gateway import GatewayRouter
        from infra.ssrf import SSRFBlocked, _ssrf_validate_url

        principal_id = getattr(self, "_principal_id", None)
        tenant_id = self._resolve_tenant_id()
        gw_action = "write" if method.upper() in ("POST", "PUT", "PATCH", "DELETE") else "read"
        if not self._authorize(principal_id, gw_action, "ops", str(self.server.db_path), tenant_id=tenant_id):
            self._error("Forbidden: missing authorization for gateway proxy", 403)
            return

        parts = deployment_subpath.split("/", 1)
        deployment_id = parts[0]
        raw_sub_path = parts[1] if len(parts) > 1 else ""
        sub_path = unquote(raw_sub_path)
        decoded_twice = unquote(sub_path)
        for candidate in (raw_sub_path, sub_path, decoded_twice):
            if (
                "\x00" in candidate
                or "\\" in candidate
                or candidate.startswith("//")
                or candidate.startswith("/")
                or ".." in candidate.split("/")
            ):
                self._error("Invalid gateway path", 400)
                return

        dep = self.cloud_store.get_deployment(deployment_id)
        if dep is not None:
            if dep.get("customer_id") not in (principal_id, tenant_id):
                from infra._lazy_imports import connection_pool, safe_close_db
                conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
                try:
                    is_global = self._is_global_rbac_admin(conn, principal_id)
                finally:
                    safe_close_db(conn)
                if not is_global:
                    self._error("Forbidden: deployment belongs to another customer", 403)
                    return
            api_base = dep.get("api_base")
            if api_base:
                try:
                    _ssrf_validate_url(str(api_base))
                except SSRFBlocked as exc:
                    logger.warning("_handle_gateway_proxy blocked SSRF api_base for %s: %s", deployment_id, exc)
                    self._write_json(
                        {"error": "outbound URL blocked by SSRF policy", "code": "ssrf_blocked"},
                        400,
                    )
                    return
                except Exception as exc:
                    logger.warning("_handle_gateway_proxy blocked SSRF api_base for %s: %s", deployment_id, exc)
                    self._error("Forbidden: deployment endpoint blocked by SSRF policy", 403)
                    return

        router = GatewayRouter(self.cloud_store)

        # Forward the original request headers (minus hop-by-hop).
        fwd_headers = {}
        for key in ("Authorization", "Content-Type", "Accept"):
            val = self.headers.get(key)
            if val:
                fwd_headers[key] = val

        result = router.route(
            deployment_id=deployment_id,
            sub_path=sub_path,
            method=method,
            headers=fwd_headers,
            body=body,
        )

        status = result.get("status", 502)
        resp_headers = result.get("headers", {})
        resp_body = result.get("body", b"")

        if isinstance(resp_body, dict):
            resp_bytes = json.dumps(resp_body, separators=(",", ":")).encode("utf-8")
        elif isinstance(resp_body, str):
            resp_bytes = resp_body.encode("utf-8")
        elif isinstance(resp_body, (bytes, bytearray)):
            resp_bytes = bytes(resp_body)
        else:
            resp_bytes = b""

        self._finalize_connection_policy(status)
        self.send_response(status)
        for k, v in resp_headers.items():
            if k.lower() not in ("transfer-encoding", "connection", "content-length"):
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(resp_bytes)))
        if getattr(self, "close_connection", False):
            self.send_header("Connection", "close")
        self.end_headers()
        if resp_bytes:
            self.wfile.write(resp_bytes)

    def _handle_cloud_list_deployments(self, query_params: dict) -> None:
        try:
            principal_id = getattr(self, "_principal_id", None)
            tenant_id = self._resolve_tenant_id()
            if not self._authorize(principal_id, "read", "ops", str(self.server.db_path), tenant_id=tenant_id):
                self._error("Forbidden: missing authorization to list deployments", 403)
                return
            cust_ids = query_params.get("customer_id")
            requested_cust = cust_ids[0] if cust_ids else (principal_id or tenant_id)
            if requested_cust not in (principal_id, tenant_id):
                from infra._lazy_imports import connection_pool, safe_close_db
                conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
                try:
                    is_global = self._is_global_rbac_admin(conn, principal_id)
                finally:
                    safe_close_db(conn)
                if not is_global:
                    self._error("Forbidden: customer_id does not match authenticated identity", 403)
                    return
            deps = self.cloud_store.list_deployments(requested_cust)
            self._write_json({"deployments": deps})
        except Exception as e:
            logger.warning("_handle_cloud_list_deployments: %s", e)
            self._error("Failed to list deployments", 500)

    def _handle_cloud_get_usage(self, query_params: dict) -> None:
        try:
            principal_id = getattr(self, "_principal_id", None)
            tenant_id = self._resolve_tenant_id()
            if not self._authorize(principal_id, "read", "ops", str(self.server.db_path), tenant_id=tenant_id):
                self._error("Forbidden: missing authorization to read usage", 403)
                return
            dep_ids = query_params.get("deployment_id")
            if not dep_ids:
                self._error("deployment_id required", 400)
                return
            dep_id = dep_ids[0]
            dep = self.cloud_store.get_deployment(dep_id)
            if not dep:
                self._error("deployment not found", 404)
                return
            if dep.get("customer_id") not in (principal_id, tenant_id):
                from infra._lazy_imports import connection_pool, safe_close_db
                conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
                try:
                    is_global = self._is_global_rbac_admin(conn, principal_id)
                finally:
                    safe_close_db(conn)
                if not is_global:
                    self._error("Forbidden: deployment belongs to another customer", 403)
                    return
            
            # Fetch sub & plan
            subs = self.cloud_store.list_subscriptions(dep_id)
            active_sub = None
            plan = None
            if subs:
                for s in subs:
                    if s["status"] == "active":
                        active_sub = s
                        break
                if not active_sub:
                    active_sub = subs[0]
            
            if active_sub:
                plan = self.cloud_store.get_plan(active_sub["plan_id"])
            if not plan:
                plan = self.cloud_store.get_plan("free")
            
            usage = self.cloud_store.get_usage(dep_id)
            invoices = self.cloud_store.list_invoices(dep["customer_id"])
            
            self._write_json({
                "deployment": dep,
                "subscription": active_sub,
                "plan": plan,
                "usage": usage,
                "invoices": invoices
            })
        except Exception as e:
            logger.warning("_handle_cloud_get_usage: %s", e)
            self._error("Failed to get usage stats", 500)

    def _allowed_checkout_redirect_hosts(self) -> frozenset[str]:
        extra = os.environ.get("MEMORY_CHECKOUT_REDIRECT_HOSTS", "")
        hosts = {"app.agentic-memory.dev", "billing.agentic-memory.dev", "checkout.stripe.com"}
        for h in extra.split(","):
            cleaned = h.strip().lower()
            if cleaned:
                hosts.add(cleaned)
        return frozenset(hosts)

    def _handle_cloud_checkout(self) -> None:
        """Create a real Stripe Checkout Session for plan upgrade/downgrade.

        Requires authz, deployment ownership, and https allowlisted redirect URLs.
        """
        from infra.ssrf import SSRFBlocked, validate_redirect_url

        try:
            principal_id = getattr(self, "_principal_id", None)
            tenant_id = self._resolve_tenant_id()
            if not self._authorize(principal_id, "write", "ops", str(self.server.db_path), tenant_id=tenant_id):
                self._error("Forbidden: missing authorization for checkout", 403)
                return

            body = self._read_json_body() or {}
            dep_id = body.get("deployment_id")
            plan_id = body.get("plan_id")
            if not dep_id or not plan_id:
                self._error("deployment_id and plan_id required", 400)
                return

            dep = self.cloud_store.get_deployment(dep_id)
            if not dep:
                self._error("deployment not found", 404)
                return
            if dep.get("customer_id") not in (principal_id, tenant_id):
                from infra._lazy_imports import connection_pool, safe_close_db
                conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
                try:
                    is_global = self._is_global_rbac_admin(conn, principal_id)
                finally:
                    safe_close_db(conn)
                if not is_global:
                    self._error("Forbidden: deployment belongs to another customer", 403)
                    return

            allowed_hosts = self._allowed_checkout_redirect_hosts()
            raw_success_url = body.get("success_url", "https://app.agentic-memory.dev/billing?success=1")
            raw_cancel_url = body.get("cancel_url", "https://app.agentic-memory.dev/billing?canceled=1")
            try:
                success_url = validate_redirect_url(str(raw_success_url), allowed_hosts=allowed_hosts)
                cancel_url = validate_redirect_url(str(raw_cancel_url), allowed_hosts=allowed_hosts)
            except SSRFBlocked as exc:
                self._write_json(
                    {"error": f"Invalid redirect URL: {exc}", "code": "invalid_redirect_url"},
                    400,
                )
                return

            plan = self.cloud_store.get_plan(plan_id)
            if not plan:
                self._error(f"unknown plan: {plan_id}", 400)
                return

            # Resolve Stripe Price ID: env var override > DB column
            price_id = os.environ.get(f"STRIPE_PRICE_{plan_id.upper()}")
            if not price_id:
                price_id = self.cloud_store.get_stripe_price_id(plan_id)
            if not price_id or "placeholder" in (price_id or ""):
                self._error(
                    f"Stripe Price ID not configured for plan '{plan_id}'. "
                    f"Set STRIPE_PRICE_{plan_id.upper()} env var or update the plans table.",
                    503,
                )
                return

            stripe_key = os.environ.get("STRIPE_SECRET_KEY", "")
            if not stripe_key:
                self._error("Stripe not configured: set STRIPE_SECRET_KEY", 503)
                return

            import stripe
            stripe.api_key = stripe_key

            customer_email = ""
            cust = self.cloud_store.get_customer(dep.get("customer_id", ""))
            if cust:
                customer_email = cust.get("email", "")

            checkout_kwargs: dict[str, Any] = {
                "mode": "subscription",
                "line_items": [{"price": price_id, "quantity": 1}],
                "client_reference_id": dep_id,
                "metadata": {"plan_id": plan_id, "deployment_id": dep_id},
                "success_url": success_url,
                "cancel_url": cancel_url,
            }
            if customer_email:
                checkout_kwargs["customer_email"] = customer_email

            session = stripe.checkout.Session.create(**checkout_kwargs)

            self._write_json({
                "checkout_url": session.url,
                "session_id": session.id,
                "status": "ok",
            })
        except Exception as e:
            logger.warning("_handle_cloud_checkout: %s", e)
            self._error("Checkout failed", 500)

    def _handle_cloud_signup(self) -> None:
        """Create a new customer + deployment + optionally provision memory.db.

        POST /api/v1/cloud/signup
        Body: {"email": "...", "name": "...", "plan_id": "free", "mode": "cloud_hosted"}

        Modes:
          - "cloud_hosted": provisions memory.db with schema (default)
          - "self_hosted":  skips DB provisioning (user manages their own DB)
        """
        import uuid
        try:
            principal_id = getattr(self, "_principal_id", None)
            tenant_id = self._resolve_tenant_id()
            if not self._authorize(principal_id, "write", "ops", str(self.server.db_path), tenant_id=tenant_id):
                self._error("Forbidden: missing authorization for signup", 403)
                return

            body = self._read_json_body() or {}
            email = body.get("email", "").strip()
            name = body.get("name", "").strip() or email
            plan_id = body.get("plan_id", "free")
            mode = body.get("mode", "cloud_hosted")
            if not email:
                self._error("email is required", 400)
                return
            if mode not in ("cloud_hosted", "self_hosted"):
                self._error("mode must be 'cloud_hosted' or 'self_hosted'", 400)
                return

            plan = self.cloud_store.get_plan(plan_id)
            if not plan:
                self._error(f"unknown plan: {plan_id}", 400)
                return

            customer_id = f"cust_{uuid.uuid4().hex[:12]}"
            self.cloud_store.create_customer(
                customer_id=customer_id, email=email, name=name,
            )

            deployment_id = f"dep_{uuid.uuid4().hex[:12]}"
            tenant_id = f"tenant_{uuid.uuid4().hex[:8]}"
            mem_db_path = None

            if mode == "cloud_hosted":
                # Provision the memory DB directory
                base_dir = Path(self.server.db_path).parent / "deployments" / deployment_id
                base_dir.mkdir(parents=True, exist_ok=True)
                mem_db_path = str(base_dir / "memory.db")

                # Initialize the memory DB with the schema via the migration runner
                try:
                    from infra.db import open_db
                    from infra.migration_runner import run_migrations
                    with open_db(Path(mem_db_path), write=True) as conn:
                        run_migrations(conn)
                except Exception as mig_exc:
                    logger.error("signup memory DB init FAILED: %s", mig_exc)
                    self._error(f"Deployment created but DB init failed: {mig_exc}", 500)
                    return

            # Create the deployment row
            self.cloud_store.create_deployment(
                deployment_id=deployment_id,
                customer_id=customer_id,
                tenant_id=tenant_id,
                label=name,
                db_path=mem_db_path,
                api_base=f"http://127.0.0.1:{self.server.port}",
            )

            # Disallow free self-provisioning of paid/enterprise plans as active.
            sub_status = "active"
            if str(plan_id).strip().lower() != "free":
                from infra._lazy_imports import connection_pool, safe_close_db
                principal_id = getattr(self, "_principal_id", None)
                is_global = False
                conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
                try:
                    is_global = self._is_global_rbac_admin(conn, principal_id)
                finally:
                    safe_close_db(conn)
                if not is_global:
                    sub_status = "pending_payment"

            # Create default subscription
            sub_id = f"sub_{uuid.uuid4().hex[:8]}"
            self.cloud_store.create_subscription(
                subscription_id=sub_id,
                deployment_id=deployment_id,
                plan_id=plan_id,
                status=sub_status,
                current_period_end=time.time() + 30 * 86400,
                tenant_id=tenant_id,
            )

            self._write_json({
                "customer_id": customer_id,
                "deployment_id": deployment_id,
                "tenant_id": tenant_id,
                "plan_id": plan_id,
                "mode": mode,
                "db_path": mem_db_path,
                "status": sub_status,
            }, 201)
        except Exception as e:
            logger.warning("_handle_cloud_signup: %s", e)
            self._error("Signup failed", 500)

    def _handle_cloud_stripe_webhook(self) -> None:
        """Handle real Stripe webhooks with signature verification.

        Verifies the webhook signature using ``STRIPE_WEBHOOK_SECRET`` before
        processing.  Handles ``checkout.session.completed`` to activate
        subscriptions and ``customer.subscription.updated`` / ``deleted`` for
        plan changes and cancellations.
        """
        import os
        import stripe

        webhook_secret = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
        try:
            raw_body = self._read_raw_body()
        except ValueError as e:
            self._error(str(e), 413 if "exceeds" in str(e) else 400)
            return
        sig_header = self.headers.get("Stripe-Signature", "")

        if not webhook_secret:
            logger.error("Stripe webhook secret not configured")
            self._error("Webhook secret not configured", 500)
            return
        if not sig_header:
            self._error("Missing Stripe-Signature header", 400)
            return
        else:
            try:
                event = stripe.Webhook.construct_event(
                    raw_body, sig_header, webhook_secret,
                )
            except (stripe.error.SignatureVerificationError, ValueError) as e:
                logger.warning("Stripe webhook signature verification failed: %s", e)
                self._error("Invalid webhook signature", 400)
                return

        event_id = str(event.get("id") or "").strip()
        event_type = event.get("type", "")
        obj_for_dedup = event.get("data", {}).get("object", {}) if isinstance(event.get("data"), dict) else {}
        dedup_dep_id = obj_for_dedup.get("client_reference_id") if isinstance(obj_for_dedup, dict) else None
        if event_id:
            is_new = self.cloud_store.record_stripe_webhook_event(
                event_id=event_id,
                event_type=event_type,
                deployment_id=dedup_dep_id,
            )
            if not is_new:
                self._write_json({"status": "duplicate", "event_id": event_id})
                return

        if event_type == "checkout.session.completed":
            obj = event.get("data", {}).get("object", {})
            deployment_id = obj.get("client_reference_id")
            plan_id = obj.get("metadata", {}).get("plan_id")
            stripe_sub_id = obj.get("subscription")
            if deployment_id and plan_id and stripe_sub_id:
                import uuid
                sub_id = f"sub_{uuid.uuid4().hex[:8]}"
                self.cloud_store.create_subscription(
                    subscription_id=sub_id,
                    deployment_id=deployment_id,
                    plan_id=plan_id,
                    stripe_sub_id=stripe_sub_id,
                    status="active",
                    current_period_end=obj.get("current_period_end", time.time() + 30 * 86400),
                )

                inv_id = f"inv_{uuid.uuid4().hex[:8]}"
                dep = self.cloud_store.get_deployment(deployment_id)
                customer_id = dep["customer_id"] if dep else "cust_1"
                amount = obj.get("amount_total", 0)
                self.cloud_store.create_invoice(
                    invoice_id=inv_id,
                    customer_id=customer_id,
                    amount_cents=amount,
                    subscription_id=sub_id,
                    status="paid",
                )
                self._write_json({"status": "ok", "message": "subscription activated"})
                return

        elif event_type == "customer.subscription.updated":
            obj = event.get("data", {}).get("object", {})
            stripe_sub_id = obj.get("id")
            status = obj.get("status")
            if stripe_sub_id and status:
                # Update subscription status in cloud_state.db
                with self.cloud_store._connect() as conn:
                    conn.execute(
                        "UPDATE subscriptions SET status=? WHERE stripe_sub_id=?",
                        (status, stripe_sub_id),
                    )
                self._write_json({"status": "ok", "message": f"subscription {status}"})
                return

        elif event_type == "customer.subscription.deleted":
            obj = event.get("data", {}).get("object", {})
            stripe_sub_id = obj.get("id")
            if stripe_sub_id:
                with self.cloud_store._connect() as conn:
                    conn.execute(
                        "UPDATE subscriptions SET status='canceled' WHERE stripe_sub_id=?",
                        (stripe_sub_id,),
                    )
                self._write_json({"status": "ok", "message": "subscription canceled"})
                return

        self._write_json({"status": "ignored"})
