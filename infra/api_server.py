"""Threaded REST and WebSocket server for Agentic Memory System.

Provides zero-dependency REST endpoints for MemoryClient operations and a
real-time WebSocket event streaming interface using the database Outbox pattern.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import logging
import os
import re
import socket
import sqlite3
import threading
import time
import zlib
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlparse, parse_qs, unquote

from agentic_memory.client import MemoryClient
from agentic_memory.exceptions import ValidationError

from infra.api_token import validate_api_token
from infra.db_migrations import SCHEMA_VERSION

logger = logging.getLogger(__name__)

try:
    from importlib.metadata import version as _get_version
    PACKAGE_VERSION = _get_version("agentic-memory")
except Exception:
    PACKAGE_VERSION = "1.2.0"

# Config variables (from env with fallback to empty/defaults)
DEFAULT_NETWORK_AUTH_MODE = "closed"
API_AUTH_TOKEN = os.environ.get("MEMORY_API_TOKEN", "")
API_CORS_ORIGINS = frozenset(
    o.strip()
    for o in os.environ.get("MEMORY_API_CORS_ORIGINS", "").split(",")
    if o.strip() and o.strip() not in ("*", "null")
)
_ALLOWED_LOCAL_CORS_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "tauri.localhost"})
_TENANT_ID_RE = re.compile(r"\A[a-zA-Z0-9_\-]+\Z")
_IDE_ADMIN_TOOL_ALLOWLIST = frozenset({
    "memory_graph_traverse",
    "memory_compact",
    "memory_check_contradictions",
    "memory_maintenance",
})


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


def _is_allowed_cors_origin(origin: str) -> bool:
    """Validate CORS origin with exact scheme/hostname boundaries (no prefix bypass)."""
    if not origin or origin in ("*", "null"):
        return False
    if any(ch in origin for ch in ("\r", "\n", " ", "\t", "@")):
        return False
    if API_CORS_ORIGINS and origin in API_CORS_ORIGINS:
        return True
    try:
        parsed = urlparse(origin)
        port = parsed.port
    except ValueError:
        return False
    if port is not None and not (1 <= port <= 65535):
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if parsed.path or parsed.params or parsed.query or parsed.fragment:
        return False
    host = (parsed.hostname or "").lower()
    if parsed.scheme in ("http", "https") and host in _ALLOWED_LOCAL_CORS_HOSTS:
        return True
    if parsed.scheme in ("tauri", "asset") and host == "localhost":
        return True
    return False


def _mask_secret_patterns(msg: str) -> str:
    """Strip token-like secrets from client-facing error strings."""
    return re.sub(r"(?:sk-[A-Za-z0-9_\-]{8,}|Bearer\s+[A-Za-z0-9._\-]+)", "[REDACTED]", msg)

# ── Known MCP memory fields (used for update validation) ─────────────────
_MEMORY_UPDATE_FIELDS = frozenset({
    "content", "category", "tags", "pinned", "is_global",
    "importance", "title_slug", "tier",
})

_MAX_REQUEST_BODY_BYTES = 10 * 1024 * 1024  # 10 MiB cap for HTTP request bodies
_WS_MAX_PAYLOAD_BYTES = 4 * 1024 * 1024     # 4 MiB cap for WS frames / inflated msgs
_WS_OUTBOX_REPLAY_CAP = 200
_GZIP_MIN_BYTES = 512
_WS_DEFLATE_MIN_BYTES = 128

_OUTBOX_EVENT_TYPE_MAP = {
    "memory_added": "memory.saved",
    "memory_updated": "memory.saved",
    "memory_deleted": "memory.deleted",
}

_BREACH_SENSITIVE_PATH_PARTS = (
    "/api/v1/auth",
    "/auth",
    "/token",
    "/secret",
    "/credential",
    "/sso",
    "/rbac",
    "/acl",
    "/cookie",
    "/session",
    "/cloud/checkout",
    "/cloud/signup",
    "/cloud/webhooks",
)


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


def _negotiate_permessage_deflate(header_val: str) -> tuple[bool, int, str]:
    """Negotiate RFC 7692 permessage-deflate offer, returning (enabled, server_bits, ext_header)."""
    if not header_val:
        return False, 15, ""
    allowed_params = frozenset({
        "server_no_context_takeover",
        "client_no_context_takeover",
        "server_max_window_bits",
        "client_max_window_bits",
    })
    for ext in header_val.split(","):
        parts = [p.strip() for p in ext.split(";") if p.strip()]
        if not parts or parts[0].lower() != "permessage-deflate":
            continue
        server_bits = 15
        has_server_max = False
        valid = True
        for param in parts[1:]:
            if "=" in param:
                k, v = param.split("=", 1)
                k = k.strip().lower()
                v = v.strip().strip('"')
            else:
                k = param.lower()
                v = None
            if k not in allowed_params:
                valid = False
                break
            if k == "server_max_window_bits":
                if v is None:
                    valid = False
                    break
                try:
                    bits = int(v)
                except ValueError:
                    valid = False
                    break
                if bits < 9 or bits > 15:
                    valid = False
                    break
                server_bits = bits
                has_server_max = True
            elif k == "client_max_window_bits" and v is not None:
                try:
                    cbits = int(v)
                except ValueError:
                    valid = False
                    break
                if cbits < 8 or cbits > 15:
                    valid = False
                    break
            elif k in ("server_no_context_takeover", "client_no_context_takeover") and v is not None:
                valid = False
                break
        if valid:
            resp = "permessage-deflate; server_no_context_takeover; client_no_context_takeover"
            if has_server_max:
                resp += f"; server_max_window_bits={server_bits}"
            return True, server_bits, resp
    return False, 15, ""


def _client_requests_permessage_deflate(header_val: str) -> bool:
    """Return True if Sec-WebSocket-Extensions advertises a valid permessage-deflate offer."""
    return _negotiate_permessage_deflate(header_val)[0]


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    """Read exactly n bytes from a socket, returning short bytes only on EOF."""
    chunks: list[bytes] = []
    remaining = n
    while remaining > 0:
        chunk = sock.recv(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)

def _is_loopback(host: str) -> bool:
    """Check if host resolves to loopback."""
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        infos = socket.getaddrinfo(host, None)
        for info in infos:
            sockaddr = info[4]
            if sockaddr:
                addr = sockaddr[0]
                if isinstance(addr, str) and (addr.startswith("127.") or addr == "::1"):
                    return True
    except socket.gaierror:
        pass
    return False


class APIRequestHandler(BaseHTTPRequestHandler):
    """Handles REST HTTP routes and upgrades to WebSockets."""

    protocol_version = "HTTP/1.1"
    timeout = 30
    server: APIServer

    def handle_one_request(self) -> None:
        self._body_consumed = False
        self._principal: Any = None
        self._principal_id: Optional[str] = None
        self._tenant_id: Optional[str] = None
        self._ws_subprotocol: Optional[str] = None
        self._pending_cookies: list[str] = []
        super().handle_one_request()
        if not getattr(self, "close_connection", True) and not getattr(self, "_body_consumed", False):
            hdrs = getattr(self, "headers", None)
            if hdrs is not None:
                if hdrs.get("Transfer-Encoding") or hdrs.get("Expect"):
                    self.close_connection = True
                    return
                raw_cl = hdrs.get("Content-Length")
                if raw_cl is not None:
                    try:
                        cl = int(raw_cl)
                    except (ValueError, TypeError):
                        self.close_connection = True
                        return
                    if cl < 0 or cl > 65536:
                        self.close_connection = True
                        return
                    if cl > 0:
                        try:
                            self.rfile.read(cl)
                            self._body_consumed = True
                        except Exception:
                            self.close_connection = True

    def _finalize_connection_policy(self, status_code: int = 200) -> None:
        """Set close_connection before sending headers on framing anomalies or unread error bodies."""
        hdrs = getattr(self, "headers", None)
        if hdrs is None:
            return
        if hdrs.get("Transfer-Encoding"):
            self.close_connection = True
            return
        if not getattr(self, "_body_consumed", False):
            if hdrs.get("Expect"):
                self.close_connection = True
                return
            raw_cl = hdrs.get("Content-Length")
            if raw_cl is not None:
                try:
                    cl = int(raw_cl)
                except (ValueError, TypeError):
                    self.close_connection = True
                    return
                if cl < 0 or cl > 65536 or (status_code >= 400 and cl > 0):
                    self.close_connection = True

    def log_message(self, format: str, *args) -> None:
        logger.debug("api_server: " + format, *args)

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
        if not origin or not _is_allowed_cors_origin(origin):
            return []
        return [
            (
                "Access-Control-Allow-Headers",
                "Content-Type, Authorization, X-Idempotency-Key, If-None-Match, "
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
        return any(part in path for part in _BREACH_SENSITIVE_PATH_PARTS)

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
                    self.send_header("Vary", "Accept-Encoding")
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
            and len(raw_body) >= _GZIP_MIN_BYTES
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
            if consider_gzip:
                self.send_header("Vary", "Accept-Encoding")
            if etag is not None:
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "no-cache")
            # Flush any queued auth cookies (set after send_response so the status
            # line is emitted first and the response stays well-formed).
            for _ck in pending_cookies:
                self.send_header("Set-Cookie", _ck)
            self._pending_cookies = []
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

    # ── Auth cookie + rate-limit helpers (Phase 2) ──────────────────────────

    _AUTH_COOKIE = "am_token"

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
            or not _is_loopback(str(host))
        )
        return "; Secure" if is_secure else ""

    def _set_auth_cookie(self, token: str) -> None:
        """Queue the HttpOnly JWT session cookie used by the dashboard.

        Stored on the handler and emitted by ``_write_json`` (which calls
        ``send_response`` first). Calling ``send_header`` directly here would
        prepend the cookie before the status line and corrupt the response.
        """
        self._pending_cookies = [
            f"{self._AUTH_COOKIE}={token}; HttpOnly; SameSite=Lax{self._cookie_security_attr()}; "
            f"Path=/; Max-Age=3600",
        ]

    def _clear_auth_cookie(self) -> None:
        self._pending_cookies = [
            f"{self._AUTH_COOKIE}=; HttpOnly; SameSite=Lax{self._cookie_security_attr()}; Path=/; Max-Age=0",
        ]

    def _cookie_token(self) -> str:
        """Return the JWT from the session cookie, if present."""
        raw = self.headers.get("Cookie", "")
        if not raw:
            return ""
        for part in raw.split(";"):
            part = part.strip()
            if part.startswith(f"{self._AUTH_COOKIE}="):
                return part[len(self._AUTH_COOKIE) + 1 :]
        return ""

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
            key = self.client_address[0]
        window = getattr(self.server, "rate_window", 60)
        now = time.time()
        store = self.server._rate_buckets  # type: ignore[attr-defined]
        lock = self.server._rate_lock  # type: ignore[attr-defined]
        with lock:
            times = store.get(key, [])
            times = [t for t in times if now - t < window]
            if len(times) >= limit:
                store[key] = times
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
                "  AND r.tenant_id IN ('default', 'global') "
                "LIMIT 1",
                (principal_id,),
            ).fetchone()
            return row is not None
        except Exception as exc:
            logger.debug("_is_global_rbac_admin failed: %s", exc)
            return False

    def _effective_auth_mode(self) -> str:
        """Return this server instance's auth mode (defaults to fail-closed)."""
        raw = getattr(self.server, "auth_mode", None) or os.environ.get("MEMORY_AUTH_MODE") or DEFAULT_NETWORK_AUTH_MODE
        return str(raw).strip().lower() or DEFAULT_NETWORK_AUTH_MODE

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
            return mcp_authorize(
                principal_id=principal_id,
                action=action,
                resource=resource,
                db_path=target_db,
                tenant_id=tenant_id,
            )

        open_mode = effective_mode == "open"
        norm_action = _normalize_action(action)
        norm_resource = _normalize_resource(resource)
        if principal_id is None:
            return open_mode
        if not principal_id:
            return False
        pid = str(principal_id).lower()
        if not target_db:
            return open_mode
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
                    return open_mode
                if tenant_id is not None:
                    p_tenant = _principal_tenant(conn, pid)
                    if p_tenant != tenant_id and not _is_cross_tenant_admin(conn, pid):
                        return False
                return True
        except Exception as exc:
            logger.warning("_authorize failed (fail-%s): %s", "open" if open_mode else "closed", exc)
            return open_mode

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
        if not _TENANT_ID_RE.fullmatch(requested):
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
            if (
                claims.get("auth_kind") == "legacy"
                and provider == "dashboard"
                and sub == "legacy"
            ):
                legacy_id = getattr(self.server, "agent_id", "") or "legacy"
                return ("ok", False, legacy_id, None, "default")
            if not sub or not provider:
                return ("unresolved", False, None, None, "default")
            pid: str | None
            if claims.get("auth_kind") == "dashboard_principal" and provider == "dashboard":
                pid = sub
            else:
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
        peer = self.client_address[0]
        if getattr(self.server, "insecure_loopback", False) and _is_loopback(peer):
            self._principal_id = getattr(self.server, "agent_id", "") or os.environ.get("MEMORY_AGENT_ID", "ami")
            return self._bind_and_validate_tenant_header(
                "default",
                allow_cross_tenant_admin=False,
                principal_id=self._principal_id,
            )
        auth = self.headers.get("Authorization", "")
        bearer = ""
        if auth.startswith("Bearer "):
            bearer = auth[7:].strip()
        else:
            cookie_tok = self._cookie_token()
            if cookie_tok:
                bearer = cookie_tok.strip()
        if not bearer:
            self._error("Authorization required: Bearer <token> or session cookie", 401)
            return False

        # Fast path: static bearer token check skips JWT DB lookups (F-026).
        from infra.authorizer import resolve_principal, timing_safe_compare

        static_token = getattr(self.server, "token", "") or os.environ.get("MEMORY_API_TOKEN", "")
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
                bound_tenant = getattr(principal, "tenant_id", None) or "default"
                return self._bind_and_validate_tenant_header(
                    bound_tenant,
                    allow_cross_tenant_admin=True,
                    principal_id=self._principal_id,
                )
            self._principal_id = getattr(self.server, "agent_id", "") or os.environ.get("MEMORY_AGENT_ID", "ami")
            return self._bind_and_validate_tenant_header(
                "default",
                allow_cross_tenant_admin=False,
                principal_id=self._principal_id,
            )

        # JWT path (only attempted for compact 3-part tokens).
        if bearer.count(".") == 2:
            status, allow_cross, pid, principal, bound_tenant = self._verify_jwt_principal(bearer)
            if status == "ok" and pid is not None:
                self._principal_id = pid
                self._principal = principal
                return self._bind_and_validate_tenant_header(
                    bound_tenant,
                    allow_cross_tenant_admin=allow_cross,
                    principal_id=pid,
                )
            if status == "unresolved":
                self._error("Unauthorized: principal not resolved", 401)
                return False
            self._error("Invalid token", 401)
            return False

        if not static_token:
            self._error("Auth required: set MEMORY_API_TOKEN or request locally", 401)
            return False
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

    def _require_auth_ws(self) -> bool:
        """Auth check for WebSocket upgrades (fail-closed, pooled, tenant-bound)."""
        self._principal = None
        self._principal_id = None
        self._tenant_id = None
        peer = self.client_address[0]
        if getattr(self.server, "insecure_loopback", False) and _is_loopback(peer):
            self._principal_id = getattr(self.server, "agent_id", "") or os.environ.get("MEMORY_AGENT_ID", "ami")
            return self._bind_and_validate_tenant_header(
                "default",
                allow_cross_tenant_admin=False,
                principal_id=self._principal_id,
            )

        from infra.authorizer import timing_safe_compare

        static_token = getattr(self.server, "token", "") or os.environ.get("MEMORY_API_TOKEN", "")
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            bearer = auth[7:].strip()
            if static_token and timing_safe_compare(bearer, static_token):
                self._resolve_ws_principal(bearer)
                return self._bind_and_validate_tenant_header(
                    getattr(self, "_tenant_id", None) or "default",
                    allow_cross_tenant_admin=self._principal is not None,
                    principal_id=self._principal_id,
                )
            if bearer.count(".") == 2:
                status, allow_cross, pid, principal, bound_tenant = self._verify_jwt_principal(bearer)
                if status == "ok" and pid is not None:
                    self._principal_id = pid
                    self._principal = principal
                    return self._bind_and_validate_tenant_header(
                        bound_tenant,
                        allow_cross_tenant_admin=allow_cross,
                        principal_id=pid,
                    )
                if status == "unresolved":
                    self._error("Unauthorized: principal not resolved", 401)
                    return False
                self._error("Invalid token", 401)
                return False

        if not static_token:
            self._error(
                "Auth required: set MEMORY_API_TOKEN or start the server with "
                "insecure_loopback=True for local dev only",
                401,
            )
            return False

        ws_protocols = self.headers.get("Sec-WebSocket-Protocol", "")
        if ws_protocols:
            for candidate in (p.strip() for p in ws_protocols.split(",")):
                if timing_safe_compare(candidate, static_token):
                    self._resolve_ws_principal(candidate)
                    self._ws_subprotocol = candidate
                    return self._bind_and_validate_tenant_header(
                        getattr(self, "_tenant_id", None) or "default",
                        allow_cross_tenant_admin=self._principal is not None,
                        principal_id=self._principal_id,
                    )
                if candidate.count(".") == 2:
                    status, allow_cross, pid, principal, bound_tenant = self._verify_jwt_principal(candidate)
                    if status == "ok" and pid is not None:
                        self._principal_id = pid
                        self._principal = principal
                        self._ws_subprotocol = candidate
                        return self._bind_and_validate_tenant_header(
                            bound_tenant,
                            allow_cross_tenant_admin=allow_cross,
                            principal_id=pid,
                        )
                    if status == "unresolved":
                        self._error("Unauthorized: principal not resolved", 401)
                        return False
            self._error("Unauthorized: Sec-WebSocket-Protocol token mismatch", 401)
            return False
        self._error(
            "Unauthorized: provide token via Sec-WebSocket-Protocol or Authorization header",
            401,
        )
        return False

    def _resolve_ws_principal(self, raw_token: str) -> None:
        """Resolve principal from a WS bearer token and store on self."""
        from infra.authorizer import resolve_principal, timing_safe_compare
        try:
            principal = resolve_principal(
                db_path=str(self.server.db_path), token=raw_token,
            )
            if principal is not None:
                self._principal_id = principal.id
                self._principal = principal
                self._tenant_id = getattr(principal, "tenant_id", None) or "default"
                return
        except Exception as exc:
            logger.debug("_resolve_ws_principal failed: %s", exc)
        server_token = getattr(self.server, "token", "") or os.environ.get("MEMORY_API_TOKEN", "")
        if server_token and timing_safe_compare(raw_token, server_token):
            self._principal_id = getattr(self.server, "agent_id", "") or os.environ.get("MEMORY_AGENT_ID", "ami")
            self._principal = None
            self._tenant_id = "default"

    def do_OPTIONS(self) -> None:
        """CORS preflight handling."""
        self._finalize_connection_policy(204)
        self.send_response(204)
        self.send_header("Content-Length", "0")
        origin = self.headers.get("Origin", "")
        for hdr, val in self._cors_headers(origin):
            self.send_header(hdr, val)
        if getattr(self, "close_connection", False):
            self.send_header("Connection", "close")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")

        # WebSocket Upgrade Check
        is_ws = (self.headers.get("Upgrade", "").lower() == "websocket" and 
                 "upgrade" in self.headers.get("Connection", "").lower())
        
        if is_ws and (path == "/ws" or path == "/api/v1/streaming"):
            if self._rate_limited():
                self._error("Rate limit exceeded", 429)
                return
            self._handle_ws_handshake()
            return

        # Regular REST API Routes
        if path == "/health" or path == "":
            self._handle_health()
        elif path.startswith("/gateway/"):
            if not self._require_auth():
                return
            if self._rate_limited(key=getattr(self, "_principal_id", None)):
                self._error("Rate limit exceeded", 429)
                return
            self._handle_gateway_proxy(path[len("/gateway/"):], "GET", parsed.query)
        elif path == "/api/v1/memories":
            if not self._require_auth():
                return
            if self._rate_limited(key=getattr(self, "_principal_id", None)):
                self._error("Rate limit exceeded", 429)
                return
            self._handle_list_memories(parse_qs(parsed.query))
        elif path == "/api/v1/memories/stats":
            if not self._require_auth():
                return
            if self._rate_limited(key=getattr(self, "_principal_id", None)):
                self._error("Rate limit exceeded", 429)
                return
            self._handle_stats()
        elif path == "/api/v1/memories/search":
            if not self._require_auth():
                return
            if self._rate_limited(key=getattr(self, "_principal_id", None)):
                self._error("Rate limit exceeded", 429)
                return
            self._handle_search_memories(parse_qs(parsed.query))
        elif path == "/api/v1/memories/categories":
            if not self._require_auth():
                return
            if self._rate_limited(key=getattr(self, "_principal_id", None)):
                self._error("Rate limit exceeded", 429)
                return
            self._handle_categories()
        elif path.startswith("/api/v1/memories/"):
            if not self._require_auth():
                return
            if self._rate_limited(key=getattr(self, "_principal_id", None)):
                self._error("Rate limit exceeded", 429)
                return
            note_id = _decode_and_validate_note_id(path[len("/api/v1/memories/"):])
            if note_id is None:
                self._error("Invalid memory id", 400)
                return
            self._handle_get_memory(note_id)
        elif path == "/api/v1/beliefs":
            if not self._require_auth():
                return
            if self._rate_limited(key=getattr(self, "_principal_id", None)):
                self._error("Rate limit exceeded", 429)
                return
            self._handle_get_beliefs(parse_qs(parsed.query))
        elif path == "/api/v1/beliefs/conflicts":
            if not self._require_auth():
                return
            if self._rate_limited(key=getattr(self, "_principal_id", None)):
                self._error("Rate limit exceeded", 429)
                return
            self._handle_belief_conflicts(parse_qs(parsed.query))
        elif path == "/api/v1/kg/nodes":
            if not self._require_auth():
                return
            if self._rate_limited(key=getattr(self, "_principal_id", None)):
                self._error("Rate limit exceeded", 429)
                return
            self._handle_kg_nodes(parse_qs(parsed.query))
        elif path == "/api/v1/kg/edges":
            if not self._require_auth():
                return
            if self._rate_limited(key=getattr(self, "_principal_id", None)):
                self._error("Rate limit exceeded", 429)
                return
            self._handle_kg_edges(parse_qs(parsed.query))
        elif path == "/api/v1/kg/explore":
            if not self._require_auth():
                return
            if self._rate_limited(key=getattr(self, "_principal_id", None)):
                self._error("Rate limit exceeded", 429)
                return
            self._handle_kg_explore(parse_qs(parsed.query))
        elif path == "/api/v1/cloud/deployments":
            if not self._require_auth():
                return
            if self._rate_limited(key=getattr(self, "_principal_id", None)):
                self._error("Rate limit exceeded", 429)
                return
            self._handle_cloud_list_deployments(parse_qs(parsed.query))
        elif path == "/api/v1/cloud/usage":
            if not self._require_auth():
                return
            if self._rate_limited(key=getattr(self, "_principal_id", None)):
                self._error("Rate limit exceeded", 429)
                return
            self._handle_cloud_get_usage(parse_qs(parsed.query))
        elif path == "/api/v1/audit/logs":
            if not self._require_auth():
                return
            if self._rate_limited(key=getattr(self, "_principal_id", None)):
                self._error("Rate limit exceeded", 429)
                return
            self._handle_audit_logs(parse_qs(parsed.query))
        else:
            self._error("Not found", 404)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")

        # Auth endpoints are public — rate limit by IP before auth.
        if path == "/api/v1/auth/login":
            if self._rate_limited():
                self._error("Rate limit exceeded", 429)
                return
            self._handle_login()
            return
        if path == "/api/v1/auth/logout":
            if self._rate_limited():
                self._error("Rate limit exceeded", 429)
                return
            self._handle_logout()
            return
        if path.startswith("/gateway/"):
            if not self._require_auth():
                return
            if self._rate_limited(key=getattr(self, "_principal_id", None)):
                self._error("Rate limit exceeded", 429)
                return
            try:
                body = self._read_raw_body()
            except ValueError as e:
                self._error(str(e), 413 if "exceeds" in str(e) else 400)
                return
            self._handle_gateway_proxy(path[len("/gateway/"):], "POST", parsed.query, body)
            return
        if path == "/api/v1/cloud/webhooks/stripe":
            self._handle_cloud_stripe_webhook()
            return

        if not self._require_auth():
            return

        # Authenticated routes — rate limit by principal ID (per-user).
        if self._rate_limited(key=getattr(self, "_principal_id", None)):
            self._error("Rate limit exceeded", 429)
            return

        if path == "/api/v1/memories":
            self._handle_add_memory()
        elif path == "/api/v1/memories/batch":
            self._handle_batch_memories()
        elif path == "/api/v1/memories/search":
            self._handle_search_memories_post()
        elif path == "/api/v1/memories/clear":
            self._handle_clear_memories()
        elif path == "/api/v1/query":
            self._handle_query()
        elif path == "/api/v1/maintenance/rebuild":
            self._handle_rebuild()
        elif path == "/api/v1/maintenance/compact":
            self._handle_compact()
        elif path == "/api/v1/maintenance/integrity":
            self._handle_integrity()
        elif path == "/api/v1/compliance/gdpr/erase":
            self._handle_gdpr_erase()
        elif path == "/api/v1/rbac/init":
            self._handle_rbac_init()
        elif path == "/api/v1/rbac/principals":
            self._handle_rbac_create_principal()
        elif path == "/api/v1/rbac/roles":
            self._handle_rbac_create_role()
        elif path == "/api/v1/rbac/bindings":
            self._handle_rbac_grant()
        elif path == "/api/v1/acl/rules":
            self._handle_acl_add_rule()
        elif path == "/api/v1/kg/dedup":
            self._handle_kg_dedup()
        elif path == "/api/v1/kg/edges":
            self._handle_kg_create_edge()
        elif path == "/api/v1/kg/entities":
            self._handle_typed_entity_create("kg_entity")
        elif path == "/api/v1/kg/facts":
            self._handle_typed_entity_create("kg_fact")
        elif path == "/api/v1/beliefs":
            self._handle_typed_entity_create("belief")
        elif path == "/api/v1/skills":
            self._handle_typed_entity_create("skill")
        elif path == "/api/v1/kg/prune":
            self._handle_kg_prune()
        elif path == "/api/v1/kg/merge":
            self._handle_kg_merge()
        elif path == "/api/v1/memories/archive-stale":
            self._handle_archive_stale()
        elif path == "/api/v1/coordination/tasks":
            self._handle_create_task()
        elif path == "/api/v1/coordination/locks":
            self._handle_acquire_lock()
        elif path == "/api/v1/coordination/messages":
            self._handle_send_message()
        elif path == "/api/v1/coordination/state":
            self._handle_update_project_state()
        elif path == "/api/v1/cloud/checkout":
            self._handle_cloud_checkout()
        elif path == "/api/v1/cloud/signup":
            self._handle_cloud_signup()
        elif path == "/api/v1/tools/call":
            self._handle_tool_call()
        elif path == "/api/v1/memories/session/start":
            self._handle_session_start()
        elif path == "/api/v1/memories/session/end":
            self._handle_session_end()
        elif path.startswith("/api/v1/memories/") and path.endswith("/supersede"):
            note_id = _decode_and_validate_note_id(path[len("/api/v1/memories/"):-len("/supersede")])
            if note_id is None:
                self._error("Invalid memory id", 400)
                return
            self._handle_supersede_memory(note_id)
        elif path.startswith("/api/v1/memories/") and path.endswith("/restore"):
            note_id = _decode_and_validate_note_id(path[len("/api/v1/memories/"):-len("/restore")])
            if note_id is None:
                self._error("Invalid memory id", 400)
                return
            self._handle_restore_memory(note_id)
        elif path.startswith("/api/v1/memories/") and path.endswith("/outdated"):
            note_id = _decode_and_validate_note_id(path[len("/api/v1/memories/"):-len("/outdated")])
            if note_id is None:
                self._error("Invalid memory id", 400)
                return
            self._handle_mark_outdated(note_id)
        elif path.startswith("/api/v1/beliefs/"):
            rest = path[len("/api/v1/beliefs/"):]
            if "/" in rest:
                raw_id, action = rest.rsplit("/", 1)
                belief_id = _decode_and_validate_note_id(raw_id)
                if belief_id is None:
                    self._error("Invalid belief id", 400)
                elif action == "confirm":
                    self._handle_confirm_belief(belief_id)
                elif action == "pin":
                    self._handle_pin_belief(belief_id)
                elif action == "supersede":
                    self._handle_supersede_belief(belief_id)
                elif action == "retract":
                    self._handle_retract_belief(belief_id)
                else:
                    self._error("Not found", 404)
            else:
                self._error("Not found", 404)
        else:
            self._error("Not found", 404)

    def do_PUT(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")

        if not self._require_auth():
            return

        if self._rate_limited(key=getattr(self, "_principal_id", None)):
            self._error("Rate limit exceeded", 429)
            return

        if path.startswith("/gateway/"):
            try:
                body = self._read_raw_body()
            except ValueError as e:
                self._error(str(e), 413 if "exceeds" in str(e) else 400)
                return
            self._handle_gateway_proxy(path[len("/gateway/"):], "PUT", parsed.query, body)
            return

        if path.startswith("/api/v1/memories/"):
            note_id = _decode_and_validate_note_id(path[len("/api/v1/memories/"):])
            if note_id is None:
                self._error("Invalid memory id", 400)
                return
            self._handle_update_memory(note_id)
        elif path.startswith("/api/v1/kg/entities/"):
            entity_id = path[len("/api/v1/kg/entities/"):]
            self._handle_update_kg_entity(entity_id)
        elif path.startswith("/api/v1/coordination/tasks/"):
            try:
                task_id = int(path[len("/api/v1/coordination/tasks/"):])
            except (ValueError, TypeError):
                self._error("Invalid task_id", 400)
                return
            self._handle_update_task(task_id)
        else:
            self._error("Not found", 404)

    def do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")

        if not self._require_auth():
            return

        if self._rate_limited(key=getattr(self, "_principal_id", None)):
            self._error("Rate limit exceeded", 429)
            return

        if path.startswith("/gateway/"):
            self._handle_gateway_proxy(path[len("/gateway/"):], "DELETE", parsed.query)
            return

        if path.startswith("/api/v1/memories/"):
            note_id = _decode_and_validate_note_id(path[len("/api/v1/memories/"):])
            if note_id is None:
                self._error("Invalid memory id", 400)
                return
            self._handle_delete_memory(note_id)
        elif path.startswith("/api/v1/kg/entities/"):
            entity_id = path[len("/api/v1/kg/entities/"):]
            self._handle_delete_kg_entity(entity_id)
        elif path.startswith("/api/v1/kg/edges/"):
            edge_id = path[len("/api/v1/kg/edges/"):]
            self._handle_delete_kg_edge(edge_id)
        elif path == "/api/v1/rbac/bindings":
            self._handle_rbac_revoke()
        elif path == "/api/v1/acl/rules":
            self._handle_acl_delete_rule()
        elif path.startswith("/api/v1/coordination/locks"):
            self._handle_release_lock(parse_qs(parsed.query))
        else:
            self._error("Not found", 404)

    def do_PATCH(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")

        if not self._require_auth():
            return

        if self._rate_limited(key=getattr(self, "_principal_id", None)):
            self._error("Rate limit exceeded", 429)
            return

        if path.startswith("/api/v1/memories/"):
            note_id = _decode_and_validate_note_id(path[len("/api/v1/memories/"):])
            if note_id is None:
                self._error("Invalid memory id", 400)
                return
            self._handle_update_memory(note_id)
        else:
            self._error("Not found", 404)

    # Handlers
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
            client = MemoryClient(db_path=self.server.db_path)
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
                "package_version": PACKAGE_VERSION,
                "schema_version": SCHEMA_VERSION,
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
                "package_version": PACKAGE_VERSION,
                "schema_version": SCHEMA_VERSION,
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
            try:
                limit = int(query_params.get("limit", ["50"])[0])
                offset = int(query_params.get("offset", ["0"])[0])
            except (ValueError, TypeError, IndexError):
                self._error("Invalid limit or offset parameter", 400)
                return
            if limit < 1:
                self._error("limit must be >= 1", 400)
                return
            limit = min(limit, 1000)
            if offset < 0 or offset > _MAX_CURSOR_OFFSET:
                self._error("offset out of range", 400)
                return

            has_cursor = "cursor" in query_params
            if has_cursor:
                try:
                    offset = _decode_cursor(query_params["cursor"][0])
                except ValueError as exc:
                    self._error(str(exc), 400)
                    return

            fields = _parse_fields_param(query_params.get("fields"))
            category = query_params.get("category", [""])[0] or ""
            project = query_params.get("project", [""])[0] or ""
            tenant_id = self._resolve_tenant_id()
            client = MemoryClient(db_path=self.server.db_path)
            fetched = client.list(
                limit=limit + 1,
                offset=offset,
                category=category,
                project=project,
                tenant_id=tenant_id,
            )
            has_more = len(fetched) > limit
            memories = fetched[:limit]
            # Serialize MemoryResult dataclasses
            memories_list = [
                {
                    "id": m.id,
                    "note_id": m.id,
                    "content": m.content,
                    "tags": m.tags,
                    "category": m.category,
                    "created_at": m.created_at,
                    "pinned": m.pinned,
                    "importance": m.importance,
                    "metadata": m.metadata if isinstance(m.metadata, dict) else {},
                    **({"project": m.metadata["project"]} if isinstance(m.metadata, dict) and "project" in m.metadata else {}),
                }
                for m in memories
            ]
            memories_list = _project_items(memories_list, fields)
            payload: dict[str, Any] = {"memories": memories_list}
            if has_more:
                payload["next_cursor"] = _encode_cursor(offset + limit)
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
                client = MemoryClient(db_path=self.server.db_path)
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
                client = MemoryClient(db_path=self.server.db_path)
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
            client = MemoryClient(db_path=self.server.db_path)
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

    def _read_raw_body(self, max_bytes: int = _MAX_REQUEST_BODY_BYTES) -> bytes:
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
            raise ValueError("request body exceeds 10 MiB limit")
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
                decomp = zlib.decompressobj(wbits=16 + zlib.MAX_WBITS)
                decompressed = decomp.decompress(body, _MAX_REQUEST_BODY_BYTES + 1)
                if len(decompressed) > _MAX_REQUEST_BODY_BYTES or decomp.unconsumed_tail:
                    raise ValueError("decompressed request body exceeds 10 MiB limit")
                tail = decomp.flush()
                if len(decompressed) + len(tail) > _MAX_REQUEST_BODY_BYTES:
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

    # ── Phase 2: auth endpoints ─────────────────────────────────────────────

    def _handle_login(self) -> None:
        """Exchange a valid API token for a JWT session cookie.

        Accepts either the static ``MEMORY_API_TOKEN``/``server.token`` or a
        ``[api.principals]``-mapped token. On success issues a short-lived JWT
        (signed by ``idem_token_key``) as an HttpOnly cookie. The dashboard's
        identity layer: it reuses the existing token trust anchor and the JWT
        signing/verification primitives — no new credential store.
        """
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
        from infra.authorizer import timing_safe_compare
        legacy = getattr(self.server, "token", "") or os.environ.get("MEMORY_API_TOKEN", "")
        if legacy and timing_safe_compare(token, legacy):
            # Legacy token grants full access; mint a cookie without a bound
            # principal (downstream RBAC is not enforced for it, matching the
            # pre-RBAC behaviour).
            principal_id = None
        else:
            from infra.authorizer import resolve_principal

            principal = resolve_principal(
                db_path=str(self.server.db_path), token=token,
            )
            if principal is not None:
                principal_id = principal.id
            else:
                # Unknown token: fall back to static [api.principals] mapping so
                # a configured token still logs in even if no DB principal row
                # exists yet.
                from infra.authorizer import _load_principal_config

                entry = _load_principal_config().get(token)
                if entry:
                    principal_id = entry.partition(":")[-1]

        if principal_id is None and not (legacy and timing_safe_compare(token, legacy)):
            self._error("Invalid token", 403)
            return

        # Mint the JWT cookie (pooled connection; explicit auth_kind & tenant_id).
        try:
            from infra._lazy_imports import connection_pool, safe_close_db
            from infra.authlib_sso import sign_token

            is_legacy_tok = principal_id is None and bool(legacy and timing_safe_compare(token, legacy))
            jwt_claims: dict[str, Any] = (
                {"sub": "legacy", "provider": "dashboard", "auth_kind": "legacy", "tenant_id": "default"}
                if is_legacy_tok
                else {"sub": principal_id, "provider": "dashboard", "auth_kind": "dashboard_principal"}
            )
            _conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
            try:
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

        self._set_auth_cookie(jwt_token)
        self._write_json({"status": "ok", "principal_id": principal_id})

    def _handle_logout(self) -> None:
        """Clear the session cookie."""
        self._clear_auth_cookie()
        self._write_json({"status": "ok"})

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

        _principal_tenant = self._resolve_tenant_id()
        from infra.idempotency import get_idempotent_result, set_idempotent_result

        if idempotency_key:
            cached = get_idempotent_result(idempotency_key, tenant_id=_principal_tenant)
            if cached:
                return 201, cached

        with getattr(self.server, "_db_lock", threading.Lock()):
            client = MemoryClient(db_path=self.server.db_path)
            save_extra: dict[str, Any] = {}
            if metadata is not None:
                save_extra["metadata"] = metadata
            if project:
                save_extra["project"] = project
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

        if (
            content is None
            and tags is None
            and pinned is None
            and importance is None
            and category is None
            and metadata is None
            and project is None
        ):
            return 400, {"error": "No fields provided to update"}

        _principal_tenant = self._resolve_tenant_id()
        from infra.idempotency import get_idempotent_result, set_idempotent_result

        if idempotency_key:
            cached = get_idempotent_result(idempotency_key, tenant_id=_principal_tenant)
            if cached:
                return 200, cached

        with getattr(self.server, "_db_lock", threading.Lock()):
            client = MemoryClient(db_path=self.server.db_path)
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
            client = MemoryClient(db_path=self.server.db_path)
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
            client = MemoryClient(db_path=self.server.db_path)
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
            client = MemoryClient(db_path=self.server.db_path)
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
            client = MemoryClient(db_path=self.server.db_path)
            report = client.check_integrity(deep=False)
            self._write_json({
                "success": not report.errors,
                "errors": report.errors,
            })
        except Exception as e:
            logger.warning("_handle_integrity: broad except swallowed: %s", e)
            self._error("Integrity check failed", 500)

    def _handle_gdpr_erase(self) -> None:
        """POST /api/v1/compliance/gdpr/erase — GDPR Right-to-Be-Forgotten.

        The target tenant is resolved from the authenticated principal, never
        from the request body (GAP 1 / GAP 5). A caller cannot erase a tenant
        other than their own unless they hold a cross-tenant admin role.
        """
        try:
            req = self._read_json_body()
        except ValueError as e:
            self._error(str(e), 400)
            return
        data_subject_sub = req.get("data_subject_sub", "")
        if not data_subject_sub:
            self._error("data_subject_sub is required", 400)
            return
        try:
            from infra.gdpr import gdpr_erase
            from infra.authorizer import mcp_authorize
            from infra.db import open_db
            from pathlib import Path

            principal = getattr(self, "_principal", None)
            # Resolve tenant from the authenticated principal, NOT the body.
            tenant_id = principal.tenant_id if principal else "default"

            # RBAC gate: compliance:gdpr-erase (tenant-scoped).
            auth_db = str(self.server.db_path) if hasattr(self.server, "db_path") else None
            auth_fn = self._authorize if hasattr(self, "_authorize") else mcp_authorize
            allowed = auth_fn(
                principal_id=getattr(self, "_principal_id", None),
                action="compliance",
                resource="gdpr-erase",
                db_path=auth_db,
                tenant_id=tenant_id,
            )
            if not allowed:
                self._error(
                    "Forbidden: requires compliance:gdpr-erase role for this tenant",
                    403,
                )
                return

            with open_db(Path(str(self.server.db_path))) as conn:
                result = gdpr_erase(
                    conn=conn,  # type: ignore[arg-type]
                    principal_id=getattr(self, "_principal_id", "api"),
                    data_subject_sub=data_subject_sub,
                    tenant_id=tenant_id,
                )
            self.server.bump_write_epoch()
            self._write_json(result)
        except Exception as e:
            logger.warning("_handle_gdpr_erase: %s", e)
            self._error("GDPR erase failed", 500)

    # ── Generic read-only query ────────────────────────────────────────────

    def _handle_query(self) -> None:
        """POST /api/v1/query — run a read-only SQL query.

        Security: only SELECT statements are allowed, authorized via RBAC and
        scoped by a strict allowlist authorizer over tenant TEMP VIEWs.
        """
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
            _blocked_tables = {
                "sqlite_master", "sqlite_schema", "sqlite_temp_master",
                "_api_query_ctx",
                "principals", "principal_identities", "principal_roles_audit",
                "roles", "role_bindings", "policies", "acl_overrides",
                "api_tokens", "users", "tenants", "secrets",
                "idem_token_key", "sso_idp_cache",
                "saga_log", "saga_audit_log",
                "file_locks", "system_locks", "distributed_locks",
                "coordination_audit", "memory_audit_log",
            }
            for tbl in _blocked_tables:
                if (re.search(rf"\b{tbl}\b", sql_clean, re.IGNORECASE) or
                        re.search(rf"\b{tbl}\b", sql_no_comments, re.IGNORECASE)):
                    self._error("Access to system or sensitive tables is forbidden", 403)
                    return

            params = req.get("params", [])

            from infra._lazy_imports import connection_pool, safe_close_db
            conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
            created_views: list[str] = []
            created_ctx_table = False
            try:
                import sqlite3
                principal_id = getattr(self, "_principal_id", None)
                is_admin = bool(principal_id and self._is_global_rbac_admin(conn, principal_id))

                _TENANT_TABLES = {
                    "memories", "memory_chunks", "memory_embeddings", "chunks",
                    "kg_entities", "kg_edges", "kg_facts", "facts",
                    "sessions", "decision_threads", "thread_events",
                    "belief_assertions", "entailment_chains", "memory_skills",
                    "shared_memories", "agent_messages",
                }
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
                    if not _TENANT_ID_RE.fullmatch(tenant_id):
                        self._error("Invalid tenant ID format", 400)
                        return
                    conn.execute("DROP TABLE IF EXISTS temp._api_query_ctx")
                    conn.execute("CREATE TEMP TABLE _api_query_ctx (tenant_id TEXT NOT NULL)")
                    conn.execute("INSERT INTO temp._api_query_ctx (tenant_id) VALUES (?)", (tenant_id,))
                    created_ctx_table = True
                    existing_tables = {
                        r[0].lower() for r in conn.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                        ).fetchall()
                    }
                    for tbl in _TENANT_TABLES:
                        if tbl in existing_tables:
                            cols = {
                                r[1].lower()
                                for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()
                            }
                            if "tenant_id" in cols:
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
                        if not is_admin:
                            if db_n == "main" and tbl in scoped_tables and src == tbl:
                                return sqlite3.SQLITE_OK
                            if db_n == "temp" and tbl == "_api_query_ctx" and src in scoped_tables:
                                return sqlite3.SQLITE_OK
                            if db_n == "temp" and tbl in scoped_tables:
                                return sqlite3.SQLITE_OK
                            return sqlite3.SQLITE_DENY
                        if tbl in _blocked_tables or tbl.startswith("sqlite_"):
                            return sqlite3.SQLITE_DENY
                        return sqlite3.SQLITE_OK
                    return sqlite3.SQLITE_OK

                conn.set_authorizer(_query_authorizer)

                cursor = conn.execute(single_sql, params)
                columns = [desc[0] for desc in cursor.description] if cursor.description else []
                rows = cursor.fetchall()
                results = [dict(zip(columns, row)) for row in rows]
                self._write_json({"results": results, "count": len(results)})
            finally:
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

    # ── RBAC ────────────────────────────────────────────────────────────────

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
            if not _TENANT_ID_RE.fullmatch(tenant_id):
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
            rid = req.get("id", "")
            if not rid:
                self._error("Missing id field", 400)
                return
            description = req.get("description", "")
            tenant_id = str(req.get("tenant_id") or self._resolve_tenant_id())
            if not _TENANT_ID_RE.fullmatch(tenant_id):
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
                role_name = str(req.get("name") or rid)
                conn.execute(
                    "INSERT INTO roles (id, name, description, tenant_id) VALUES (?, ?, ?, ?)",
                    (rid, role_name, description or None, tenant_id),
                )
                conn.commit()
                self.server.bump_write_epoch()
                self._write_json({"id": rid, "status": "created"})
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
                conn.execute(
                    "INSERT OR IGNORE INTO role_bindings (principal_id, role_id, granted_at, granted_by) "
                    "VALUES (?, ?, datetime('now'), ?)",
                    (principal_id, role_id, getattr(self, "_principal_id", None) or "api"),
                )
                conn.commit()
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
                if not self._can_mutate_rbac_tenant(conn, str(p_row[0] or "default")) or not self._can_mutate_rbac_tenant(conn, str(r_row[0] or "default")):
                    self._error("Forbidden: cross-tenant role revocation denied", 403)
                    return
                conn.execute(
                    "DELETE FROM role_bindings WHERE principal_id=? AND role_id=?",
                    (principal_id, role_id),
                )
                conn.commit()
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
                if not self._can_mutate_rbac_tenant(conn, str(p_row[0] or "default")):
                    self._error("Forbidden: cross-tenant ACL mutation denied", 403)
                    return
                conn.execute(
                    "INSERT OR REPLACE INTO acl_overrides "
                    "(principal_id, resource_id, action, effect, granted_at, granted_by) "
                    "VALUES (?, ?, ?, ?, datetime('now'), ?)",
                    (principal_id, resource_id, action, effect, getattr(self, "_principal_id", None) or "api"),
                )
                conn.commit()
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
                if not self._can_mutate_rbac_tenant(conn, str(p_row[0] or "default")):
                    self._error("Forbidden: cross-tenant ACL deletion denied", 403)
                    return
                conn.execute(
                    "DELETE FROM acl_overrides WHERE principal_id=? AND resource_id=? AND action=?",
                    (principal_id, resource_id, action),
                )
                conn.commit()
                self.server.bump_write_epoch()
                self._write_json({"status": "deleted"})
            finally:
                safe_close_db(conn)
        except Exception as e:
            logger.warning("_handle_acl_delete_rule: %s", e)
            self._error("ACL rule deletion failed", 500)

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
                if offset < 0 or offset > _MAX_CURSOR_OFFSET:
                    self._error("offset out of range", 400)
                    return
            except (ValueError, TypeError, IndexError):
                self._error("Invalid offset parameter", 400)
                return

            if "cursor" in query_params:
                try:
                    offset = _decode_cursor(query_params["cursor"][0])
                except ValueError as exc:
                    self._error(str(exc), 400)
                    return

            fields = _parse_fields_param(query_params.get("fields"))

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
                projected = _project_items(page, fields)
                payload: dict[str, Any] = {"beliefs": projected, "count": len(projected)}
                if has_more:
                    payload["next_cursor"] = _encode_cursor(offset + limit)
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
            fields = _parse_fields_param(query_params.get("fields"))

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
                nodes = _project_items(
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

    def _handle_kg_create_edge(self) -> None:
        """Create a KG edge via the authenticated API (dashboard gap-detector)."""
        try:
            body = self._read_json_body() or {}
            source_id = body.get("source_id")
            target_id = body.get("target_id")
            relation = body.get("relation") or "related"
            weight = float(body.get("weight", 1.0))
            if not isinstance(source_id, int) or not isinstance(target_id, int):
                self._error("source_id and target_id (int) required", 400)
                return
            from infra.db import open_db
            with open_db(Path(str(self.server.db_path)), write=True) as conn:
                cur = conn.execute(
                    "INSERT INTO kg_edges (source_id, target_id, relation, weight) "
                    "VALUES (?, ?, ?, ?)",
                    (source_id, target_id, relation, weight),
                )
                conn.commit()
                edge_id = cur.lastrowid
                self.server.bump_write_epoch()
                self._write_json({"id": edge_id, "status": "ok"})
        except Exception as e:
            logger.warning("_handle_kg_create_edge: %s", e)
            self._error("Failed to create KG edge", 500)

    def _handle_update_kg_entity(self, entity_id: str) -> None:
        """Update a KG entity's entity_type via the authenticated API."""
        try:
            eid = int(entity_id)
            body = self._read_json_body() or {}
            entity_type = body.get("entity_type")
            if entity_type is None:
                self._error("entity_type required", 400)
                return
            from infra.db import open_db
            with open_db(Path(str(self.server.db_path)), write=True) as conn:
                existing = conn.execute(
                    "SELECT id FROM kg_entities WHERE id=?", (eid,)
                ).fetchone()
                if not existing:
                    self._error(f"KG entity not found: {eid}", 404)
                    return
                conn.execute(
                    "UPDATE kg_entities SET entity_type=? WHERE id=?",
                    (entity_type, eid),
                )
                conn.commit()
                self.server.bump_write_epoch()
                self._write_json({"id": eid, "status": "ok"})
        except ValueError:
            self._error("entity_id must be an int", 400)
        except Exception as e:
            logger.warning("_handle_update_kg_entity: %s", e)
            self._error("Failed to update KG entity", 500)

    def _handle_delete_kg_entity(self, entity_id: str) -> None:
        """Delete a KG entity by id.

        Coordinated write through ``open_db`` (file lock first, then conn —
        Hard Rule 9). After the raw delete we run ``repair_kg_orphans`` so the
        dependent ``kg_edges`` / ``kg_entities`` / ``backlinks`` rows left
        behind are removed — the same cleanup the saga rollback path performs
        (memory_integrity.repair_kg_orphans). repair runs after the write
        connection is released to avoid a nested open.
        """
        if not entity_id:
            self._error("entity id required", 400)
            return
        try:
            from infra.db import open_db
            from memory_integrity import repair_kg_orphans
            db_path = Path(str(self.server.db_path))
            with open_db(db_path, write=True) as conn:
                conn.execute(
                    "DELETE FROM kg_edges WHERE source_id=? OR target_id=?",
                    (entity_id, entity_id),
                )
                cur = conn.execute(
                    "DELETE FROM kg_entities WHERE id=?", (entity_id,)
                )
                conn.commit()
                if cur.rowcount == 0:
                    self._error(f"KG entity not found: {entity_id}", 404)
                    return
            # Drop orphaned dependent rows so the KG stays consistent.
            repair_kg_orphans(db_path)
            self.server.bump_write_epoch()
            self._write_json({"status": "deleted", "id": entity_id})
        except Exception as e:
            logger.warning("_handle_delete_kg_entity: %s", e)
            self._error("Failed to delete KG entity", 500)

    def _handle_delete_kg_edge(self, edge_id: str) -> None:
        if not edge_id:
            self._error("edge id required", 400)
            return
        try:
            from infra.db import open_db
            from memory_integrity import repair_kg_orphans
            db_path = Path(str(self.server.db_path))
            with open_db(db_path, write=True) as conn:
                cur = conn.execute("DELETE FROM kg_edges WHERE id=?", (edge_id,))
                conn.commit()
                if cur.rowcount == 0:
                    self._error(f"KG edge not found: {edge_id}", 404)
                    return
            repair_kg_orphans(db_path)
            self.server.bump_write_epoch()
            self._write_json({"status": "deleted", "id": edge_id})
        except Exception as e:
            logger.warning("_handle_delete_kg_edge: %s", e)
            self._error("Failed to delete KG edge", 500)

    def _handle_kg_dedup(self) -> None:
        try:
            from infra.db import open_db
            from memory_integrity import repair_kg_orphans
            db_path = Path(str(self.server.db_path))
            with open_db(db_path, write=True) as conn:
                merged = 0
                dupes = conn.execute(
                    "SELECT name, COUNT(*) cnt, GROUP_CONCAT(id) ids "
                    "FROM kg_entities GROUP BY LOWER(name) HAVING cnt > 1"
                ).fetchall()
                for name, cnt, ids_str in dupes:
                    ids = [int(x) for x in ids_str.split(",")]
                    keep = ids[0]
                    for remove_id in ids[1:]:
                        conn.execute("UPDATE kg_edges SET source_id=? WHERE source_id=?", (keep, remove_id))
                        conn.execute("UPDATE kg_edges SET target_id=? WHERE target_id=?", (keep, remove_id))
                        conn.execute("DELETE FROM kg_entities WHERE id=?", (remove_id,))
                        merged += 1
                conn.execute(
                    "DELETE FROM kg_edges WHERE id NOT IN ("
                    "SELECT MAX(id) FROM kg_edges GROUP BY source_id, target_id, relation)"
                )
                conn.commit()
            # Drop any rows orphaned by the dedup (Rule 1: saga-equivalent cleanup).
            repair_kg_orphans(db_path)
            self.server.bump_write_epoch()
            self._write_json({"merged": merged, "status": "ok"})
        except Exception as e:
            logger.warning("_handle_kg_dedup: broad except swallowed: %s", e)
            self._error("Failed to dedup KG", 500)

    def _handle_kg_prune(self) -> None:
        """Prune (delete) a set of KG entities and their incident edges in one txn."""
        try:
            body = self._read_json_body() or {}
            entity_ids = body.get("entity_ids")
            if not isinstance(entity_ids, list):
                self._error("entity_ids (list[int]) required", 400)
                return
            entity_ids = [int(x) for x in entity_ids]
            if not entity_ids:
                self._write_json({"pruned": 0})
                return
            from infra.db import open_db
            from memory_integrity import repair_kg_orphans
            db_path = Path(str(self.server.db_path))
            with open_db(db_path, write=True) as conn:
                ph = ",".join("?" for _ in entity_ids)
                conn.execute(f"DELETE FROM kg_entities WHERE id IN ({ph})", entity_ids)
                conn.execute(
                    f"DELETE FROM kg_edges WHERE source_id IN ({ph}) OR target_id IN ({ph})",
                    entity_ids + entity_ids,
                )
                conn.commit()
            # Drop any dependent rows left orphaned by the prune.
            repair_kg_orphans(db_path)
            self.server.bump_write_epoch()
            self._write_json({"pruned": len(entity_ids)})
        except Exception as e:
            logger.warning("_handle_kg_prune: %s", e)
            self._error("Failed to prune KG entities", 500)

    def _handle_kg_merge(self) -> None:
        """Merge remove_id into keep_id: reassign edges, sum mentions, delete remove_id.

        Ports the exact SQL semantics from dashboard/tab_knowledge.py _merge_entities.
        KG mutations use ``open_db`` (file lock first, then conn — Hard Rule 9) and
        run ``repair_kg_orphans`` afterward so the single-writer invariant and
        orphan cleanup hold (the same cleanup the saga rollback path performs).
        """
        try:
            body = self._read_json_body() or {}
            keep_id = body.get("keep_id")
            remove_id = body.get("remove_id")
            if keep_id is None or remove_id is None:
                self._error("keep_id and remove_id (int) required", 400)
                return
            keep_id = int(keep_id)
            remove_id = int(remove_id)
            from infra.db import open_db
            from memory_integrity import repair_kg_orphans
            db_path = Path(str(self.server.db_path))
            with open_db(db_path, write=True) as conn:
                keep = conn.execute(
                    "SELECT id FROM kg_entities WHERE id=?", (keep_id,)
                ).fetchone()
                rem = conn.execute(
                    "SELECT id FROM kg_entities WHERE id=?", (remove_id,)
                ).fetchone()
                if keep is None or rem is None:
                    self._error(
                        f"KG entity not found: keep_id={keep_id} remove_id={remove_id}", 404
                    )
                    return

                # Step 1: conflicts — reassigning remove edges duplicates a keep edge
                conflicts = conn.execute(
                    """
                    SELECT r.id, r.source_id, r.target_id, r.relation, r.weight,
                           k.weight as keep_weight
                    FROM kg_edges r
                    JOIN kg_edges k ON (
                        (CASE WHEN r.source_id = ? THEN ? ELSE r.source_id END) = k.source_id
                        AND (CASE WHEN r.target_id = ? THEN ? ELSE r.target_id END) = k.target_id
                        AND r.relation = k.relation
                        AND k.id != r.id
                    )
                    WHERE r.source_id = ? OR r.target_id = ?
                    """,
                    (remove_id, keep_id, remove_id, keep_id, remove_id, remove_id),
                ).fetchall()

                # Delete conflicting remove-edges, summing weights onto the keep edge
                for row in conflicts:
                    remove_edge_id, _, _, _, remove_w, keep_w = row
                    new_weight = (keep_w or 0) + (remove_w or 0)
                    keep_row = conn.execute(
                        "SELECT id FROM kg_edges WHERE source_id=? AND target_id=? AND relation=? AND id!=?",
                        (
                            keep_id if row[1] == remove_id else row[1],
                            keep_id if row[2] == remove_id else row[2],
                            row[3],
                            remove_edge_id,
                        ),
                    ).fetchone()
                    if keep_row is None:
                        # Keep edge vanished concurrently; skip the weight merge.
                        conn.execute("DELETE FROM kg_edges WHERE id=?", (remove_edge_id,))
                        continue
                    keep_edge_id = keep_row[0]
                    conn.execute(
                        "UPDATE kg_edges SET weight=? WHERE id=?", (new_weight, keep_edge_id)
                    )
                    conn.execute("DELETE FROM kg_edges WHERE id=?", (remove_edge_id,))

                # Step 2: reassign remaining edges
                conn.execute(
                    "UPDATE kg_edges SET source_id=? WHERE source_id=?", (keep_id, remove_id)
                )
                conn.execute(
                    "UPDATE kg_edges SET target_id=? WHERE target_id=?", (keep_id, remove_id)
                )

                # Step 3: sum mentions
                conn.execute(
                    "UPDATE kg_entities SET mentions = mentions + "
                    "(SELECT COALESCE(mentions, 0) FROM kg_entities WHERE id=?) WHERE id=?",
                    (remove_id, keep_id),
                )

                # Step 4: delete removed entity
                conn.execute("DELETE FROM kg_entities WHERE id=?", (remove_id,))

                # Step 5: final dedup (keep heavier edge)
                conn.execute(
                    "DELETE FROM kg_edges WHERE id NOT IN ("
                    "  SELECT MAX(id) FROM kg_edges "
                    "  GROUP BY source_id, target_id, relation"
                    ")"
                )

                conn.commit()
                self.server.bump_write_epoch()
                self._write_json(
                    {"merged": True, "keep_id": keep_id, "remove_id": remove_id}
                )
            # Drop orphaned rows left by the merge (Rule 1: saga-equivalent cleanup).
            repair_kg_orphans(db_path)
        except Exception as e:
            logger.warning("_handle_kg_merge: %s", e)
            self._error("Failed to merge KG entities", 500)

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
            from save.cleanup import cleanup_memory_relations
            db_path = Path(str(self.server.db_path))
            with open_db(db_path, write=True) as conn:
                cols = conn.execute("PRAGMA table_info(memories)").fetchall()
                col_defs = ", ".join(f"{c[1]} {c[2]}" for c in cols)
                conn.execute(f"CREATE TABLE IF NOT EXISTS memory_archive ({col_defs})")
                stale = conn.execute(
                    "SELECT id FROM memories "
                    "WHERE tenant_id = ? "
                    "AND COALESCE(fitness_score, 0.5) < ? "
                    "AND created_at < datetime('now', ?)",
                    (tenant_id, min_fitness, f"-{min_age_days} days"),
                ).fetchall()
                archived = 0
                for (mid,) in stale:
                    row = conn.execute(
                        "SELECT * FROM memories WHERE id=? AND tenant_id=?",
                        (mid, tenant_id),
                    ).fetchone()
                    if row:
                        # Clean dependent rows (kg_facts/backlinks) the saga way
                        # before removing the memory, so the KG stays consistent.
                        cleanup_memory_relations(conn, mid)
                        col_names = [c[1] for c in cols]
                        placeholders = ",".join("?" for _ in col_names)
                        conn.execute(
                            f"INSERT OR IGNORE INTO memory_archive ({','.join(col_names)}) VALUES ({placeholders})",
                            row,
                        )
                        from save.cleanup import delete_memory_row

                        delete_memory_row(conn, mid)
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

    def _send_ws_close(self, sock: socket.socket, payload: bytes = b"") -> None:
        """Send a WebSocket Close frame while holding _ws_send_lock."""
        frame = bytearray([0x88, len(payload)]) + payload
        try:
            with self.server._ws_send_lock:
                sock.sendall(bytes(frame))
        except Exception:
            pass

    def _handle_ws_handshake(self) -> None:
        """RFC 6455 WebSocket Handshake and protocol upgrade."""
        origin = self.headers.get("Origin", "")
        if origin and not _is_allowed_cors_origin(origin):
            self._error("Cross-origin WebSocket connections rejected", 403)
            return
        if not self._require_auth_ws():
            return
        key = self.headers.get("Sec-WebSocket-Key")
        if not key:
            self._error("Sec-WebSocket-Key required", 400)
            return

        parsed_ws = urlparse(self.path)
        ws_qs = parse_qs(parsed_ws.query)
        ws_batch = ws_qs.get("batch", ["0"])[0].strip().lower() in ("1", "true", "yes")
        since_event_id: int | None = None
        raw_since = ws_qs.get("since_event_id", [None])[0]
        if raw_since is not None:
            try:
                parsed_since = int(raw_since)
                if parsed_since > 0:
                    since_event_id = parsed_since
            except (ValueError, TypeError):
                since_event_id = None

        ws_deflate, ws_server_bits, ws_ext_header = _negotiate_permessage_deflate(
            self.headers.get("Sec-WebSocket-Extensions", "")
        )

        guid = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
        accept = base64.b64encode(hashlib.sha1((key + guid).encode("utf-8")).digest()).decode("utf-8")

        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        # RFC 6455 §4.2.2: when the client offered subprotocols, the server
        # MUST select one and echo it, or the browser fails the handshake.
        # The subprotocol carries the auth token, so this is also the point
        # at which the authenticated channel is established.
        ws_subprotocol = getattr(self, "_ws_subprotocol", None)
        if ws_subprotocol:
            self.send_header("Sec-WebSocket-Protocol", ws_subprotocol)
        if ws_deflate:
            self.send_header("Sec-WebSocket-Extensions", ws_ext_header)
        self.end_headers()
        try:
            self.wfile.flush()
        except Exception:
            pass

        sock = self.connection
        sock.settimeout(None)
        self.close_connection = True

        client_id = f"{self.client_address[0]}:{self.client_address[1]}"
        logger.info(f"WebSocket connected: {client_id}")
        with self.server._outbox_sync_lock:
            self.server.register_ws_client(
                client_id, sock, deflate=ws_deflate, batch=ws_batch, server_bits=ws_server_bits,
            )
            if since_event_id is not None:
                replayed_max = self.server.replay_ws_outbox(
                    sock, since_event_id=since_event_id, batch=ws_batch,
                )
                if replayed_max is not None:
                    self.server.set_ws_client_min_live_event_id(client_id, replayed_max)

        frag_chunks: list[bytes] = []
        frag_opcode: int | None = None
        frag_rsv1 = False
        frag_total_len = 0

        try:
            # WebSocket framing loop
            while True:
                header = _recv_exact(sock, 2)
                if len(header) < 2:
                    break

                byte1, byte2 = header[0], header[1]
                fin = (byte1 & 0x80) != 0
                rsv1 = (byte1 & 0x40) != 0
                rsv23 = (byte1 & 0x30) != 0
                opcode = byte1 & 0x0F
                masked = (byte2 & 0x80) != 0
                payload_len = byte2 & 0x7F

                if rsv23:
                    self._send_ws_close(sock, b"\x03\xea")  # Close 1002 protocol error
                    break

                # RFC 6455 §5.5: control frames MUST have FIN=1, RSV1=0, len<=125.
                if opcode in (0x8, 0x9, 0xA):
                    if not fin or rsv1 or payload_len > 125:
                        self._send_ws_close(sock, b"\x03\xea")  # Close 1002
                        break
                elif opcode == 0x0:
                    if frag_opcode is None or rsv1:
                        self._send_ws_close(sock, b"\x03\xea")  # Close 1002
                        break
                elif opcode in (0x1, 0x2):
                    if frag_opcode is not None or (rsv1 and not ws_deflate):
                        self._send_ws_close(sock, b"\x03\xea")  # Close 1002
                        break
                else:
                    self._send_ws_close(sock, b"\x03\xea")  # Close 1002
                    break

                if opcode == 8:  # Close
                    logger.info(f"WebSocket closed by client: {client_id}")
                    self._send_ws_close(sock, b"")
                    break

                if payload_len == 126:
                    ext_len = _recv_exact(sock, 2)
                    if len(ext_len) < 2:
                        break
                    payload_len = int.from_bytes(ext_len, byteorder="big")
                elif payload_len == 127:
                    ext_len = _recv_exact(sock, 8)
                    if len(ext_len) < 8:
                        break
                    payload_len = int.from_bytes(ext_len, byteorder="big")

                if payload_len > _WS_MAX_PAYLOAD_BYTES or (
                    opcode in (0x0, 0x1, 0x2) and frag_total_len + payload_len > _WS_MAX_PAYLOAD_BYTES
                ):
                    self._send_ws_close(sock, b"\x03\xf1")  # Close 1009 message too big
                    break

                if masked:
                    masking_key = _recv_exact(sock, 4)
                    if len(masking_key) < 4:
                        break
                else:
                    masking_key = b""

                payload_data = _recv_exact(sock, payload_len)
                if len(payload_data) < payload_len:
                    break

                if masked:
                    payload = bytearray(payload_data[i] ^ masking_key[i % 4] for i in range(len(payload_data)))
                else:
                    payload = bytearray(payload_data)

                if opcode == 9:  # Ping, reply with Pong
                    pong_frame = bytearray([0x8A, len(payload)])
                    with self.server._ws_send_lock:
                        sock.sendall(bytes(pong_frame) + bytes(payload))
                    continue

                if opcode == 10:  # Pong
                    continue

                if not fin:
                    if frag_opcode is None:
                        frag_opcode = opcode
                        frag_rsv1 = rsv1
                    frag_chunks.append(bytes(payload))
                    frag_total_len += len(payload)
                    continue

                if frag_opcode is not None:
                    frag_chunks.append(bytes(payload))
                    full_payload = b"".join(frag_chunks)
                    msg_opcode = frag_opcode
                    msg_rsv1 = frag_rsv1
                    frag_chunks.clear()
                    frag_opcode = None
                    frag_rsv1 = False
                    frag_total_len = 0
                else:
                    full_payload = bytes(payload)
                    msg_opcode = opcode
                    msg_rsv1 = rsv1

                if msg_opcode == 1:  # Text frame
                    if msg_rsv1:
                        try:
                            decomp = zlib.decompressobj(wbits=-15)
                            decompressed = decomp.decompress(
                                full_payload + b"\x00\x00\xff\xff",
                                _WS_MAX_PAYLOAD_BYTES + 1,
                            )
                            if len(decompressed) > _WS_MAX_PAYLOAD_BYTES or decomp.unconsumed_tail:
                                self._send_ws_close(sock, b"\x03\xf1")  # Close 1009
                                break
                            tail = decomp.flush()
                            if len(decompressed) + len(tail) > _WS_MAX_PAYLOAD_BYTES:
                                self._send_ws_close(sock, b"\x03\xf1")  # Close 1009
                                break
                            raw_text_bytes = decompressed + tail
                        except zlib.error as z_exc:
                            logger.warning(f"WebSocket deflate error on {client_id}: {z_exc}")
                            self._send_ws_close(sock, b"\x03\xef")  # Close 1007
                            break
                    else:
                        raw_text_bytes = full_payload

                    try:
                        text = raw_text_bytes.decode("utf-8")
                        req = json.loads(text)
                        action = req.get("action")
                        req_id = req.get("id")
                        if action == "ping":
                            resp: dict[str, Any] = {"event": "pong"}
                            if req_id is not None:
                                resp["id"] = req_id
                            self.server.send_ws_message(sock, json.dumps(resp, separators=(",", ":")))
                        elif action == "search":
                            query = req.get("query", "")
                            limit = req.get("limit", 10)
                            ws_tenant = self._resolve_tenant_id()
                            client = MemoryClient(db_path=self.server.db_path)
                            res = client.search(query, limit=limit, tenant_id=ws_tenant)

                            # Serialize results
                            results_list = [
                                {
                                    "id": r.id,
                                    "note_id": r.id,
                                    "content": r.content,
                                    "score": r.score,
                                    "tags": r.tags,
                                    "category": r.category,
                                    "created_at": r.created_at,
                                }
                                for r in res.results
                            ]
                            resp = {
                                "event": "search_result",
                                "query": query,
                                "results": results_list,
                            }
                            if req_id is not None:
                                resp["id"] = req_id
                            self.server.send_ws_message(sock, json.dumps(resp, separators=(",", ":")))
                        else:
                            resp = {
                                "event": "error",
                                "error": f"Unknown action: {action}",
                            }
                            if req_id is not None:
                                resp["id"] = req_id
                            self.server.send_ws_message(sock, json.dumps(resp, separators=(",", ":")))
                    except Exception as e:
                        logger.warning(f"Error processing WS text message: {e}")

        except ConnectionResetError:
            pass
        except Exception as e:
            logger.warning(f"WebSocket read error on {client_id}: {e}")
        finally:
            self.server.unregister_ws_client(client_id)
            logger.info(f"WebSocket disconnected: {client_id}")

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
        from infra.ssrf import _ssrf_validate_url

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

    def _handle_cloud_checkout(self) -> None:
        """Create a real Stripe Checkout Session for plan upgrade/downgrade.

        Requires env vars:
          STRIPE_SECRET_KEY   — Stripe API secret key
          STRIPE_WEBHOOK_SECRET — Stripe webhook signing secret (for verification)

        The checkout session uses ``client_reference_id`` = deployment_id and
        ``metadata.plan_id`` so the webhook handler can activate the subscription.
        """
        try:
            body = self._read_json_body() or {}
            dep_id = body.get("deployment_id")
            plan_id = body.get("plan_id")
            if not dep_id or not plan_id:
                self._error("deployment_id and plan_id required", 400)
                return

            plan = self.cloud_store.get_plan(plan_id)
            if not plan:
                self._error(f"unknown plan: {plan_id}", 400)
                return

            # Resolve Stripe Price ID: env var override > DB column
            import os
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

            dep = self.cloud_store.get_deployment(dep_id)
            customer_email = ""
            if dep:
                cust = self.cloud_store.get_customer(dep.get("customer_id", ""))
                if cust:
                    customer_email = cust.get("email", "")

            checkout_kwargs: dict[str, Any] = {
                "mode": "subscription",
                "line_items": [{"price": price_id, "quantity": 1}],
                "client_reference_id": dep_id,
                "metadata": {"plan_id": plan_id, "deployment_id": dep_id},
                "success_url": body.get("success_url", "https://app.agentic-memory.dev/billing?success=1"),
                "cancel_url": body.get("cancel_url", "https://app.agentic-memory.dev/billing?canceled=1"),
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

            # Create default subscription
            sub_id = f"sub_{uuid.uuid4().hex[:8]}"
            self.cloud_store.create_subscription(
                subscription_id=sub_id,
                deployment_id=deployment_id,
                plan_id=plan_id,
                status="active",
                current_period_end=time.time() + 30 * 86400,
            )

            self._write_json({
                "customer_id": customer_id,
                "deployment_id": deployment_id,
                "tenant_id": tenant_id,
                "plan_id": plan_id,
                "mode": mode,
                "db_path": mem_db_path,
                "status": "active",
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

        event_type = event.get("type", "")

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

    def _handle_audit_logs(self, query_params: dict) -> None:
        """GET /api/v1/audit/logs — query memory_audit_log via REST (RBAC + tenant-scoped).

        Params: hours (default 24, 1..720), tool (filter), errors_only, limit (default 200, 1..1000)
        """
        try:
            from infra._lazy_imports import connection_pool, safe_close_db

            principal_id = getattr(self, "_principal_id", None)
            tenant_id = self._resolve_tenant_id()
            if not self._authorize(principal_id, "read", "ops", str(self.server.db_path), tenant_id=tenant_id):
                self._error("Forbidden: audit logs require ops:read", 403)
                return

            try:
                hours = max(1, min(int(query_params.get("hours", ["24"])[0]), 720))
                limit = max(1, min(int(query_params.get("limit", ["200"])[0]), 1000))
            except (ValueError, TypeError, IndexError):
                self._error("Invalid hours or limit parameter", 400)
                return
            tool_filter = query_params.get("tool", [None])[0]
            errors_only = query_params.get("errors_only", ["false"])[0].lower() == "true"

            conn = connection_pool.get(str(self.server.db_path), timeout=5.0)
            try:
                is_global = self._is_global_rbac_admin(conn, principal_id)
                where = ["ts >= strftime('%s','now') - ?"]
                params: list[Any] = [hours * 3600]
                if not is_global:
                    where.append("tenant_id = ?")
                    params.append(tenant_id)
                if tool_filter:
                    where.append("tool LIKE ?")
                    params.append(f"%{tool_filter}%")
                if errors_only:
                    where.append("error IS NOT NULL")
                where_sql = " AND ".join(where)

                rows = conn.execute(
                    f"SELECT ts, tool, latency_ms, results_count, error, args "
                    f"FROM memory_audit_log WHERE {where_sql} "
                    f"ORDER BY ts DESC LIMIT ?",
                    (*params, limit),
                ).fetchall()

                logs = [
                    {
                        "ts": r[0], "tool": r[1], "latency_ms": r[2],
                        "results_count": r[3], "error": r[4], "args": r[5],
                    }
                    for r in rows
                ]
                self._write_json({"logs": logs, "count": len(logs)})
            finally:
                safe_close_db(conn)
        except Exception as e:
            logger.warning("_handle_audit_logs: %s", e)
            self._error("Audit query failed", 500)

    # ── New REST endpoints for IDE transport ─────────────────────────────────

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

    _EXPLICIT_READ_TOOLS = frozenset({
        "memory_search", "memory_semantic_search", "search_memories",
        "memory_recall_context", "memory_recall_stats",
        "memory_facts_list", "memory_facts_search", "memory_facts_stats",
        "memory_graph_search", "memory_graph_shortest_path", "memory_graph_stats",
        "memory_graph_traverse", "memory_graph_insights", "memory_graph_evolution",
        "memory_audit", "memory_audit_query",
        "memory_list_skills", "memory_list_federated_skills", "memory_list_revisions",
        "memory_list_threads", "memory_list_drift_alarms",
        "memory_profile_stats", "memory_profile_access", "memory_user_profile",
        "memory_shared_list", "memory_shared_stats",
        "memory_arc_stats", "memory_crdt_status",
        "memory_auto_save_status", "memory_auto_save_daemon_metrics",
        "memory_background_task_status", "memory_circuit_breaker_status",
        "memory_health_check", "memory_system_health", "memory_heartbeat",
        "memory_check_concept_drift", "memory_check_contradictions",
        "memory_check_embedding_model", "memory_check_integrity",
        "memory_compliance_check", "memory_pinned_decay_check",
        "memory_detect_contradictions", "memory_temporal_contradictions",
        "memory_daily_digest", "memory_dashboard",
        "memory_okf_export", "memory_quality_stats", "memory_quality_filter",
        "memory_retention_stats", "memory_review_schedule", "memory_review_beliefs",
        "memory_scan_injection", "memory_sdk_demo",
        "memory_session_admin_stats", "memory_summarization_stats", "memory_summarize",
        "memory_temporal_query", "memory_thread_context", "memory_tier_stats",
        "memory_whoami", "memory_admin_policy_hash", "memory_login_url",
        "memory_sso_idp_list", "memory_agent_list", "memory_pipeline_coverage",
    })

    @classmethod
    def _classify_tool_action(cls, tool_name: str, args: dict | None = None) -> str:
        """Classify tool execution as 'read' or 'write' for RBAC authorization."""
        args = args or {}
        if tool_name in cls._EXPLICIT_READ_TOOLS:
            return "read"
        if tool_name in ("memory_graph", "memory_share", "memory_profile", "memory_skills",
                         "memory_note", "memory_coordinate", "memory_curate_autosave",
                         "memory_metrics_server"):
            raw_act = args.get("action")
            act = str(raw_act).strip().lower() if raw_act is not None else ""
            if not act:
                # Canonical parameter defaults from MCP tool signatures
                _defaults = {
                    "memory_graph": "explore",
                    "memory_share": "list",
                    "memory_profile": "stats",
                    "memory_skills": "list",
                    "memory_note": "read",
                    "memory_coordinate": "get_project_state",
                    "memory_curate_autosave": "list",
                    "memory_metrics_server": "status",
                }
                act = _defaults.get(tool_name, "")

            if tool_name == "memory_graph" and act in ("explore", "search", "traverse", "shortest_path", "insights", "stats", "evolution"):
                return "read"
            if tool_name == "memory_share" and act in ("list", "status", "stats"):
                return "read"
            if tool_name == "memory_profile" and act in ("stats", "user", "agents", "skills", "arc", "get", "read", "view"):
                return "read"
            if tool_name == "memory_skills" and act in ("list", "get", "view", "search"):
                return "read"
            if tool_name == "memory_note" and act in ("read", "get", "view"):
                return "read"
            if tool_name == "memory_coordinate" and act in ("get_project_state", "list_tasks", "check_lock", "read_messages"):
                return "read"
            if tool_name == "memory_curate_autosave" and act in ("list", "read", "view"):
                return "read"
            if tool_name == "memory_metrics_server" and act in ("status", "check", "get"):
                return "read"
            return "write"
        if tool_name in ("memory_adaptive_retention", "memory_auto_summarize"):
            # Strict boolean check — "true"/1/[1] must not escalate to reader
            if args.get("dry_run") is True:
                return "read"
            return "write"
        _write_patterns = (
            "save", "update", "delete", "organize", "drop", "rollback",
            "edit", "record", "create", "note", "supersede", "restore",
            "share", "coordinate", "curate", "profile", "skills",
            "crdt", "rotate", "purge", "trash", "compact", "rebuild",
            "backfill", "consolidate", "dedup", "maintenance", "advanced",
            "init", "clear", "reset", "hook", "compile", "ingest",
            "reinforce", "resolve", "rewrite", "sync", "import", "add",
            "strip", "migration", "adaptive",
        )
        if any(w in tool_name for w in _write_patterns):
            return "write"
        return "write"

    def _handle_tool_call(self) -> None:
        """POST /api/v1/tools/call — gated dispatch (CORE_TOOLS + 4 IDE admin tools)."""
        try:
            req = self._read_json_body()
        except ValueError as e:
            self._error(str(e), 400)
            return
        try:
            tool_name = req.get("tool") or req.get("name") or ""
            args = req.get("arguments") or req.get("args") or {}
            if not tool_name or not tool_name.startswith("memory_"):
                self._error("Invalid or missing tool name", 400)
                return
            if not isinstance(args, dict):
                self._error("args must be a dict", 400)
                return

            import inspect
            import tool_registry
            import mcp_surface.mcp_tools as tools

            core_set = frozenset(tool_registry.CORE_TOOLS)
            is_core = tool_name in core_set
            is_ide_admin = tool_name in _IDE_ADMIN_TOOL_ALLOWLIST
            if not is_core and not is_ide_admin:
                if (
                    tool_name in tool_registry.ADMIN_TOOLS
                    or tool_name in tool_registry.DEPRECATED
                    or getattr(tools, tool_name, None) is not None
                ):
                    self._error("Tool is not permitted via /api/v1/tools/call", 403)
                    return
                self._error(f"Unknown tool: {tool_name}", 404)
                return

            tool_fn = getattr(tools, tool_name, None)
            if tool_fn is None:
                self._error(f"Unknown tool: {tool_name}", 404)
                return
            sig = inspect.signature(tool_fn)
            has_var_keyword = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            _disallowed_override_keys = {"db_path", "safety_wiring", "tenant_id"}
            if has_var_keyword:
                valid_args = {
                    k: v for k, v in args.items() if k not in _disallowed_override_keys
                }
            else:
                valid_args = {
                    k: v
                    for k, v in args.items()
                    if k in sig.parameters and k not in _disallowed_override_keys
                }

            principal_id = getattr(self, "_principal_id", None)
            tenant_id = self._resolve_tenant_id()
            if "tenant_id" in sig.parameters or has_var_keyword:
                valid_args["tenant_id"] = tenant_id

            from infra.authorizer import log_authorization_decision
            if tool_name in ("memory_maintenance", "memory_compact", "memory_advanced"):
                action = "admin"
                resource = "ops"
                allowed = self._authorize(
                    principal_id=principal_id,
                    action="admin",
                    resource="ops",
                    db_path=str(self.server.db_path),
                    tenant_id=tenant_id,
                )
            elif is_ide_admin:
                action = "admin"
                resource = "ops"
                allowed = self._authorize(
                    principal_id=principal_id,
                    action="admin",
                    resource="ops",
                    db_path=str(self.server.db_path),
                    tenant_id=tenant_id,
                ) or self._authorize(
                    principal_id=principal_id,
                    action="admin",
                    resource="memory",
                    db_path=str(self.server.db_path),
                    tenant_id=tenant_id,
                )
            else:
                action = self._classify_tool_action(tool_name, valid_args)
                resource = "memory"
                allowed = self._authorize(
                    principal_id=principal_id,
                    action=action,
                    resource="memory",
                    db_path=str(self.server.db_path),
                    tenant_id=tenant_id,
                )
            if not allowed:
                log_authorization_decision(
                    principal_id=principal_id,
                    action=action,
                    resource=resource,
                    allowed=False,
                    db_path=str(self.server.db_path),
                )
                self._error(f"Principal '{principal_id or 'anonymous'}' not authorized for '{action}' on '{resource}'", 403)
                return

            from agent_context import temporary_agent_context
            effective_agent_id = principal_id or os.environ.get("MEMORY_AGENT_ID") or "ami"
            with temporary_agent_context(effective_agent_id, principal_id=principal_id, tenant_id=tenant_id):
                result = tool_fn(**valid_args)
            if isinstance(result, str):
                if result.startswith("Error [AUTHORIZATION_DENIED]"):
                    self._error(_mask_secret_patterns(result), 403)
                    return
                elif result.startswith("Error ["):
                    self._error(_mask_secret_patterns(result), 400)
                    return
            try:
                parsed = json.loads(result) if isinstance(result, str) else result
            except (json.JSONDecodeError, TypeError):
                parsed = {"result": str(result)}

            if action != "read":
                self.server.bump_write_epoch()
            breach_sensitive_tool = any(
                kw in tool_name.lower()
                for kw in ("login", "sso", "whoami", "session_start", "token", "secret", "auth", "credential")
            )
            self._write_json({"tool": tool_name, "result": parsed}, allow_gzip=not breach_sensitive_tool)
        except (TypeError, ValueError) as e:
            logger.warning("_handle_tool_call arg error: %s", e)
            self._error("Tool argument error", 400)
        except PermissionError as e:
            logger.warning("_handle_tool_call denied: %s", e)
            self._error("Access denied", 403)
        except Exception as e:
            logger.warning("_handle_tool_call: %s", e)
            self._error("Tool call failed", 500)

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
                updated = MemoryClient(db_path=self.server.db_path).update(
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
            "package_version": PACKAGE_VERSION,
            "schema_version": SCHEMA_VERSION,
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


class APIServer(ThreadingHTTPServer):
    """REST and WebSocket server wrapper."""

    def __init__(
        self,
        db_path: str | Path,
        agent_id: str,
        host: str = "127.0.0.1",
        port: int = 9876,
        token: str = "",
        insecure_loopback: bool = False,
        auth_mode: str | None = None,
        trust_proxy: bool | None = None,
    ):
        self.db_path = Path(db_path)
        self.agent_id = agent_id
        self.host = host
        self.port = port
        self.token = token
        self.insecure_loopback = insecure_loopback
        self.auth_mode = (
            auth_mode or os.environ.get("MEMORY_AUTH_MODE") or DEFAULT_NETWORK_AUTH_MODE
        ).strip().lower()
        if trust_proxy is None:
            self.trust_proxy = os.environ.get("MEMORY_API_TRUST_PROXY", "").strip().lower() in (
                "1", "true", "yes", "on"
            )
        else:
            self.trust_proxy = bool(trust_proxy)
        self._discovery_file: Optional[Path] = None
        self._ba_schema_cache: dict[tuple[str, int], tuple[bool, bool]] = {}

        cfg_api = None
        try:
            from infra.config import get_config
            cfg_api = get_config().api
        except Exception:
            pass

        if self.token and not validate_api_token(self.token):
            strict_token_default = cfg_api.strict_token if cfg_api is not None else False
            strict_token_env = os.environ.get("MEMORY_API_STRICT_TOKEN")
            if strict_token_env is not None and strict_token_env.strip():
                strict_token = strict_token_env.lower() in ("1", "true", "yes", "on")
            else:
                strict_token = strict_token_default
            if strict_token:
                raise ValueError(
                    "api_server: API token does not meet minimum security requirements "
                    "(length >= 32, URL-safe chars) and MEMORY_API_STRICT_TOKEN=1 is set. "
                    "Refusing to start."
                )
            logger.warning(
                "api_server: API token does not meet minimum security requirements "
                "(length >= 32, URL-safe chars). Replace MEMORY_API_TOKEN with a "
                "strong random value for production."
            )

        # Phase 2: per-IP sliding-window rate limit. Disabled when <= 0.
        # Configured via MEMORY_API_RATE_LIMIT (requests) and
        # MEMORY_API_RATE_WINDOW (seconds, default 60). Defaults to 600 req/min (10 req/s).
        default_rate_limit = cfg_api.rate_limit if cfg_api is not None else 600
        env_rate_limit = os.environ.get("MEMORY_API_RATE_LIMIT")
        if env_rate_limit is not None and env_rate_limit.strip():
            try:
                self.rate_limit = int(env_rate_limit.strip())
            except ValueError:
                logger.warning("Invalid MEMORY_API_RATE_LIMIT=%r; falling back to %s", env_rate_limit, default_rate_limit)
                self.rate_limit = default_rate_limit
        else:
            self.rate_limit = default_rate_limit

        env_rate_window = os.environ.get("MEMORY_API_RATE_WINDOW")
        if env_rate_window is not None and env_rate_window.strip():
            try:
                self.rate_window = int(env_rate_window.strip())
            except ValueError:
                logger.warning("Invalid MEMORY_API_RATE_WINDOW=%r; falling back to 60", env_rate_window)
                self.rate_window = 60
        else:
            self.rate_window = 60
        self._rate_buckets: Dict[str, list[float]] = {}
        self._rate_lock = threading.Lock()

        self._ws_clients: Dict[str, socket.socket] = {}
        self._ws_client_meta: Dict[str, dict[str, Any]] = {}
        self._ws_sock_deflate: Dict[int, bool] = {}
        self._ws_sock_bits: Dict[int, int] = {}

        # Monotonic write-epoch counter for linearizable strong ETags
        self._write_epoch_lock = threading.Lock()
        self._write_epoch: int = 0

        # Lazily-initialized cloud state store (see the cloud_store property
        # on the request handler). Declared here for type-checking.
        self._cloud_store: Any = None

        # Phase 3: eagerly create cloud_state.db so the dashboard sidebar
        # and billing tab are available from first boot (not lazily on first
        # cloud API hit).
        try:
            from infra_cloud.store import CloudStateStore
            _cloud_db = Path(db_path).parent / "cloud_state.db"
            CloudStateStore(_cloud_db)
        except Exception as _cloud_exc:
            logger.debug("cloud_state.db init skipped: %s", _cloud_exc)

        # Persist the API token atomically with 0o600 mode so sync_client can
        # resolve it without a world-readable TOCTOU window.
        if self.token:
            try:
                _token_file = Path(db_path).parent / ".api_token"
                _atomic_write_private(_token_file, self.token)
            except Exception as _tok_exc:
                logger.warning("Failed to persist .api_token securely: %s", _tok_exc)

        self._ws_lock = threading.Lock()
        self._ws_send_lock = threading.Lock()
        self._outbox_sync_lock = threading.Lock()
        self._db_lock = threading.Lock()
        
        self._thread: Optional[threading.Thread] = None
        self._outbox_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()

        self.allow_reuse_address = True
        super().__init__((host, port), APIRequestHandler)
        # Update self.port with actual assigned port (in case port was 0 / ephemeral)
        self.port = self.server_address[1]

    def get_write_epoch(self) -> int:
        with self._write_epoch_lock:
            return self._write_epoch

    def bump_write_epoch(self) -> int:
        with self._write_epoch_lock:
            self._write_epoch += 1
            return self._write_epoch

    def register_ws_client(
        self,
        client_id: str,
        sock: socket.socket,
        *,
        deflate: bool = False,
        batch: bool = False,
        server_bits: int = 15,
    ) -> None:
        with self._ws_lock:
            self._ws_clients[client_id] = sock
            self._ws_client_meta[client_id] = {
                "deflate": deflate,
                "batch": batch,
                "min_live_event_id": None,
            }
            self._ws_sock_deflate[id(sock)] = deflate
            self._ws_sock_bits[id(sock)] = server_bits

    def set_ws_client_min_live_event_id(self, client_id: str, event_id: int) -> None:
        with self._ws_lock:
            meta = self._ws_client_meta.get(client_id)
            if meta is not None:
                meta["min_live_event_id"] = int(event_id)

    def unregister_ws_client(self, client_id: str) -> None:
        with self._ws_lock:
            sock = self._ws_clients.pop(client_id, None)
            self._ws_client_meta.pop(client_id, None)
            if sock is not None:
                self._ws_sock_deflate.pop(id(sock), None)
                self._ws_sock_bits.pop(id(sock), None)

    @staticmethod
    def _build_outbox_event_data(row: tuple[Any, ...]) -> tuple[int, dict[str, Any]]:
        event_id, event_type, note_id, payload_str, created_at = row
        try:
            payload = json.loads(payload_str)
        except Exception as _wp_exc:
            logger.warning("_build_outbox_event_data: broad except swallowed: %s", _wp_exc)
            payload = payload_str
        return int(event_id), {
            "id": event_id,
            "event_id": event_id,
            "event_type": event_type,
            "type": _OUTBOX_EVENT_TYPE_MAP.get(event_type, event_type),
            "note_id": note_id,
            "payload": payload,
            "created_at": created_at,
        }

    def send_ws_message(self, sock: socket.socket, message: str) -> bool:
        """Thread-safe WebSocket text frame transmission (RFC 7692 deflate-aware)."""
        try:
            raw = message.encode("utf-8")
            with self._ws_lock:
                use_deflate = self._ws_sock_deflate.get(id(sock), False)
                server_bits = self._ws_sock_bits.get(id(sock), 15)

            first_byte = 0x81  # FIN=1, Opcode=1 (Text)
            payload = raw
            if use_deflate and len(raw) >= _WS_DEFLATE_MIN_BYTES:
                comp = zlib.compressobj(level=5, method=zlib.DEFLATED, wbits=-server_bits)
                compressed = comp.compress(raw) + comp.flush(zlib.Z_SYNC_FLUSH)
                if compressed.endswith(b"\x00\x00\xff\xff"):
                    compressed = compressed[:-4]
                if len(compressed) < len(raw):
                    first_byte = 0xC1  # FIN=1, RSV1=1, Opcode=1
                    payload = compressed

            length = len(payload)
            header = bytearray([first_byte])
            if length <= 125:
                header.append(length)
            elif length <= 65535:
                header.append(126)
                header.extend(length.to_bytes(2, byteorder="big"))
            else:
                header.append(127)
                header.extend(length.to_bytes(8, byteorder="big"))

            with self._ws_send_lock:
                sock.sendall(bytes(header) + payload)
            return True
        except Exception as _wp_exc:
            logger.warning("send_ws_message: broad except swallowed: %s", _wp_exc)
            return False

    def broadcast(self, message: str, *, include_batch_clients: bool = True) -> None:
        """Sends frame message to active WebSocket clients."""
        with self._ws_lock:
            targets = [
                (client_id, sock)
                for client_id, sock in self._ws_clients.items()
                if include_batch_clients or not self._ws_client_meta.get(client_id, {}).get("batch", False)
            ]
        dead_clients = []
        for client_id, sock in targets:
            ok = self.send_ws_message(sock, message)
            if not ok:
                dead_clients.append(client_id)
        if dead_clients:
            with self._ws_lock:
                for c in dead_clients:
                    removed_sock = self._ws_clients.pop(c, None)
                    self._ws_client_meta.pop(c, None)
                    if removed_sock is not None:
                        self._ws_sock_deflate.pop(id(removed_sock), None)

    def _broadcast_batch_clients(self, message: str) -> None:
        """Send a batched outbox message only to clients registered with batch=1."""
        with self._ws_lock:
            targets = [
                (client_id, sock)
                for client_id, sock in self._ws_clients.items()
                if self._ws_client_meta.get(client_id, {}).get("batch", False)
            ]
        dead_clients = []
        for client_id, sock in targets:
            ok = self.send_ws_message(sock, message)
            if not ok:
                dead_clients.append(client_id)
        if dead_clients:
            with self._ws_lock:
                for c in dead_clients:
                    removed_sock = self._ws_clients.pop(c, None)
                    self._ws_client_meta.pop(c, None)
                    if removed_sock is not None:
                        self._ws_sock_deflate.pop(id(removed_sock), None)

    def replay_ws_outbox(self, sock: socket.socket, *, since_event_id: int, batch: bool) -> int | None:
        """Replay missed memory_events rows after since_event_id on WS connect."""
        if not self.db_path.exists():
            return None
        try:
            conn = sqlite3.connect(str(self.db_path), timeout=2.0)
            try:
                conn.execute("PRAGMA query_only = ON")
                bounds = conn.execute("SELECT MIN(id), MAX(id) FROM memory_events").fetchone()
                if not bounds or bounds[1] is None:
                    if since_event_id > 0:
                        self.send_ws_message(
                            sock,
                            json.dumps({"type": "resync_overflow", "latest_event_id": 0}, separators=(",", ":")),
                        )
                    return 0
                table_min, table_max = int(bounds[0]), int(bounds[1])
                if table_max == since_event_id:
                    return table_max
                if table_max < since_event_id:
                    self.send_ws_message(
                        sock,
                        json.dumps({"type": "resync_overflow", "latest_event_id": table_max}, separators=(",", ":")),
                    )
                    return table_max
                if table_min > since_event_id + 1:
                    self.send_ws_message(
                        sock,
                        json.dumps({"type": "resync_overflow", "latest_event_id": table_max}, separators=(",", ":")),
                    )
                    return table_max
                rows = conn.execute(
                    "SELECT id, event_type, note_id, payload, created_at "
                    "FROM memory_events WHERE id > ? ORDER BY id ASC LIMIT ?",
                    (since_event_id, _WS_OUTBOX_REPLAY_CAP + 1),
                ).fetchall()
            finally:
                conn.close()
        except Exception as exc:
            logger.debug("replay_ws_outbox failed: %s", exc)
            return None

        if not rows:
            return table_max
        if len(rows) > _WS_OUTBOX_REPLAY_CAP:
            latest_id = max(table_max, int(rows[-1][0]))
            self.send_ws_message(
                sock,
                json.dumps({"type": "resync_overflow", "latest_event_id": latest_id}, separators=(",", ":")),
            )
            return latest_id

        built = [self._build_outbox_event_data(r) for r in rows]
        replayed_max = built[-1][0]
        if batch:
            self.send_ws_message(
                sock,
                json.dumps(
                    {
                        "type": "events_batch",
                        "events": [d for _, d in built],
                        "last_event_id": replayed_max,
                    },
                    separators=(",", ":"),
                ),
            )
        else:
            for eid, d in built:
                self.send_ws_message(
                    sock,
                    json.dumps({"event": "memory_event", "event_id": eid, "data": d}, separators=(",", ":")),
                )
        return replayed_max

    def start(self) -> None:
        """Launch server in background thread."""
        self._stop_event.clear()
        
        # Write runtime discovery file for dynamic port allocation
        self._discovery_file = _write_kernel_discovery(self.port, self.token, os.getpid())

        import atexit
        import signal
        import sys

        atexit.register(_remove_kernel_discovery, os.getpid())

        def _sig_cleanup(signum: int, frame: Any) -> None:
            _remove_kernel_discovery(os.getpid())
            sys.exit(0)

        try:
            signal.signal(signal.SIGTERM, _sig_cleanup)
            signal.signal(signal.SIGINT, _sig_cleanup)
        except (ValueError, RuntimeError):
            # Signal handling may only work in the main thread
            pass

        # Start SQLite Outbox Broadcaster
        self._outbox_thread = threading.Thread(target=self._outbox_loop, daemon=True)
        self._outbox_thread.start()
        
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)
        self._thread.start()
        logger.info(f"API Server running on http://{self.host}:{self.port}")

    def stop(self) -> None:
        """Gracefully shut down the server."""
        self._stop_event.set()
        self.shutdown()
        self.server_close()
        
        # Clean up discovery file
        _remove_kernel_discovery(pid=os.getpid())

        # Close all WebSocket client sockets
        with self._ws_lock:
            for sock in self._ws_clients.values():
                try:
                    sock.close()
                except Exception as _wp_exc:
                    logger.warning("stop: broad except swallowed: %s", _wp_exc)
                    pass
            self._ws_clients.clear()
            self._ws_client_meta.clear()
            self._ws_sock_deflate.clear()

        if self._thread:
            self._thread.join(timeout=5.0)
            self._thread = None
        if self._outbox_thread:
            self._outbox_thread.join(timeout=5.0)
            self._outbox_thread = None
        logger.info("API Server stopped")

    def _outbox_loop(self) -> None:
        """Polls SQLite memory_events outbox via a persistent read-only connection."""
        last_seen_id = 0
        outbox_conn: Optional[sqlite3.Connection] = None

        def _open_conn() -> Optional[sqlite3.Connection]:
            if not self.db_path.exists():
                return None
            conn = sqlite3.connect(str(self.db_path), timeout=2.0)
            conn.execute("PRAGMA query_only = ON")
            return conn

        try:
            outbox_conn = _open_conn()
            if outbox_conn is not None:
                row = outbox_conn.execute("SELECT MAX(id) FROM memory_events").fetchone()
                if row and row[0] is not None:
                    last_seen_id = int(row[0])
        except Exception as e:
            logger.warning(f"Failed to query max event id: {e}")
            if outbox_conn is not None:
                try:
                    outbox_conn.close()
                except Exception:
                    pass
                outbox_conn = None

        try:
            drain_immediately = False
            while not self._stop_event.is_set():
                if not drain_immediately:
                    if self._stop_event.wait(0.2):
                        break
                drain_immediately = False
                try:
                    if not self.db_path.exists():
                        continue
                    if outbox_conn is None:
                        outbox_conn = _open_conn()
                    if outbox_conn is None:
                        continue

                    with self._outbox_sync_lock:
                        rows = outbox_conn.execute(
                            "SELECT id, event_type, note_id, payload, created_at "
                            "FROM memory_events WHERE id > ? ORDER BY id ASC LIMIT ?",
                            (last_seen_id, _WS_OUTBOX_REPLAY_CAP),
                        ).fetchall()
                        if not rows:
                            continue

                        drain_immediately = len(rows) == _WS_OUTBOX_REPLAY_CAP
                        with self._ws_lock:
                            client_snapshot = [
                                (cid, sock, dict(self._ws_client_meta.get(cid, {})))
                                for cid, sock in self._ws_clients.items()
                            ]

                        if not client_snapshot and getattr(self.broadcast, "__func__", None) is APIServer.broadcast:
                            last_seen_id = int(rows[-1][0])
                            continue

                        built = [self._build_outbox_event_data(r) for r in rows]
                        last_seen_id = built[-1][0]

                        if not client_snapshot:
                            for eid, d in built:
                                msg = json.dumps(
                                    {"event": "memory_event", "event_id": eid, "data": d},
                                    separators=(",", ":"),
                                )
                                self.broadcast(msg)
                            continue

                        batch_clients = [
                            (cid, sock, meta)
                            for cid, sock, meta in client_snapshot
                            if meta.get("batch", False)
                        ]
                        legacy_clients = [
                            (cid, sock, meta)
                            for cid, sock, meta in client_snapshot
                            if not meta.get("batch", False)
                        ]

                        dead_clients: list[str] = []
                        if len(built) > 1 and batch_clients:
                            full_batch_msg = json.dumps(
                                {
                                    "type": "events_batch",
                                    "events": [d for _, d in built],
                                    "last_event_id": last_seen_id,
                                },
                                separators=(",", ":"),
                            )
                            for cid, sock, meta in batch_clients:
                                min_eid = meta.get("min_live_event_id")
                                if min_eid is not None:
                                    filtered = [(eid, d) for eid, d in built if eid > min_eid]
                                    if not filtered:
                                        continue
                                    msg = (
                                        full_batch_msg
                                        if len(filtered) == len(built)
                                        else json.dumps(
                                            {
                                                "type": "events_batch",
                                                "events": [d for _, d in filtered],
                                                "last_event_id": filtered[-1][0],
                                            },
                                            separators=(",", ":"),
                                        )
                                    )
                                else:
                                    msg = full_batch_msg
                                if not self.send_ws_message(sock, msg):
                                    dead_clients.append(cid)
                        else:
                            for cid, sock, meta in batch_clients:
                                min_eid = meta.get("min_live_event_id")
                                for eid, d in built:
                                    if min_eid is not None and eid <= min_eid:
                                        continue
                                    msg = json.dumps(
                                        {"event": "memory_event", "event_id": eid, "data": d},
                                        separators=(",", ":"),
                                    )
                                    if not self.send_ws_message(sock, msg):
                                        dead_clients.append(cid)
                                        break

                        for cid, sock, meta in legacy_clients:
                            min_eid = meta.get("min_live_event_id")
                            for eid, d in built:
                                if min_eid is not None and eid <= min_eid:
                                    continue
                                msg = json.dumps(
                                    {"event": "memory_event", "event_id": eid, "data": d},
                                    separators=(",", ":"),
                                )
                                if not self.send_ws_message(sock, msg):
                                    dead_clients.append(cid)
                                    break

                        if dead_clients:
                            with self._ws_lock:
                                for c in dead_clients:
                                    removed_sock = self._ws_clients.pop(c, None)
                                    self._ws_client_meta.pop(c, None)
                                    if removed_sock is not None:
                                        self._ws_sock_deflate.pop(id(removed_sock), None)
                                        self._ws_sock_bits.pop(id(removed_sock), None)
                except sqlite3.Error as e:
                    logger.debug(f"Outbox SQLite error (reconnecting): {e}")
                    if outbox_conn is not None:
                        try:
                            outbox_conn.close()
                        except Exception:
                            pass
                        outbox_conn = None
                except Exception as e:
                    logger.debug(f"Outbox polling error: {e}")
        finally:
            if outbox_conn is not None:
                try:
                    outbox_conn.close()
                except Exception:
                    pass

    def handle_request_direct(
        self,
        method: str,
        path: str,
        body: dict | list | None = None,
        headers: dict | None = None,
    ) -> tuple[int, Any]:
        """In-memory direct HTTP execution without TCP sockets or network delays."""
        import io

        body_bytes = json.dumps(body).encode("utf-8") if body is not None else b""
        rfile = io.BytesIO()
        wfile = io.BytesIO()

        class _MockSocket:
            def makefile(self, mode, *a, **kw):
                if "r" in mode:
                    return rfile
                return wfile

            def getsockname(self):
                return ("127.0.0.1", 0)

            def getpeername(self):
                return ("127.0.0.1", 50000)

            def sendall(self, data):
                wfile.write(data)

            def close(self):
                pass

            def settimeout(self, t):
                pass

            def shutdown(self, how):
                pass

        req_headers = dict(headers or {})
        if self.token and "Authorization" not in req_headers:
            req_headers["Authorization"] = f"Bearer {self.token}"
        if body is not None:
            req_headers["Content-Type"] = "application/json"
            req_headers["Content-Length"] = str(len(body_bytes))

        header_lines = "".join(f"{k}: {v}\r\n" for k, v in req_headers.items())
        raw_request = f"{method.upper()} {path} HTTP/1.1\r\n{header_lines}\r\n".encode("utf-8") + body_bytes
        rfile.write(raw_request)
        rfile.seek(0)

        try:
            APIRequestHandler(_MockSocket(), ("127.0.0.1", 50000), self)  # type: ignore[arg-type]
        except Exception as e:
            logger.warning("handle_request_direct exception: %s", e)

        output_bytes = wfile.getvalue()
        if not output_bytes:
            return 500, {"error": "empty response"}

        lines = output_bytes.split(b"\r\n\r\n", 1)
        header_part = lines[0].decode("utf-8", errors="replace")
        body_part = lines[1] if len(lines) > 1 else b""

        status_line = header_part.split("\r\n")[0]
        status_code = int(status_line.split(" ")[1]) if " " in status_line else 200
        if "content-encoding: gzip" in header_part.lower() and body_part:
            try:
                body_part = gzip.decompress(body_part)
            except Exception:
                pass
        try:
            res_data = json.loads(body_part.decode("utf-8"))
        except Exception:
            res_data = body_part.decode("utf-8", errors="replace")
        return status_code, res_data


def start_server_from_config(db_path: str | Path) -> Optional[APIServer]:
    """Create and start APIServer based on configuration settings."""
    os.environ.setdefault("MEMORY_AUTH_MODE", DEFAULT_NETWORK_AUTH_MODE)
    from infra._lazy_imports import get_config
    cfg = get_config()
    if not getattr(cfg, "api_enable_server", False):
        return None

    from save_pipeline import _crdt_agent_id
    agent_id = _crdt_agent_id()
    server = APIServer(
        db_path=db_path,
        agent_id=agent_id,
        host=getattr(cfg, "api_listen_host", "127.0.0.1"),
        port=getattr(cfg, "api_listen_port", 9876),
        token=getattr(cfg, "api_token", ""),
        insecure_loopback=getattr(cfg, "api_insecure_loopback", False),
    )
    server.start()
    return server
