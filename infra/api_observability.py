"""APIServer observability route mixin (Wave 3).

Provides ``/healthz``, ``/readyz``, ``/health`` (legacy kernel v1 compat),
``/metrics`` (strict Prometheus 0.0.4, auth-gated), and ``do_HEAD`` without
growing ``infra/api_server.py`` past its 1,500-line ceiling.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import time
from http.server import BaseHTTPRequestHandler
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from infra.api_token import resolve_api_token_from_env
from infra.authorizer import timing_safe_compare
from infra.observability import (
    classify_route_group,
    get_registry,
    probe_readiness,
    render_prometheus_metrics,
)

logger = logging.getLogger(__name__)

_PROM_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
_JSON_CONTENT_TYPE = "application/json"

_ObsMixinBase: type = BaseHTTPRequestHandler if TYPE_CHECKING else object


def _is_ip_loopback(raw: str) -> bool:
    s = str(raw or "").strip()
    if not s or s == "unix":
        return False
    try:
        return ipaddress.ip_address(s).is_loopback
    except ValueError:
        return False


def _is_loopback_host(host: str) -> bool:
    s = str(host or "").strip().lower()
    if not s or s == "unix":
        return False
    if s == "localhost":
        return True
    return _is_ip_loopback(s)


def _extract_bearer_token(headers: Any) -> str | None:
    if headers is None:
        return None
    raw = headers.get("Authorization", "")
    if not isinstance(raw, str) or not raw:
        return None
    parts = raw.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    tok = parts[1].strip()
    return tok if tok else None


class ObservabilityMixin(_ObsMixinBase):
    """HTTP handlers for liveness, readiness, and Prometheus metrics."""

    if TYPE_CHECKING:
        server: Any
        headers: Any
        path: str
        client_address: Any
        wfile: Any
        _handle_health: Any
        _write_json: Any
        _finalize_connection_policy: Any
        end_headers: Any
        send_header: Any

    def parse_request(self) -> bool:
        self._obs_req_start = time.monotonic()
        self._obs_req_recorded = False
        parent_parse = getattr(super(), "parse_request")
        return bool(parent_parse())

    def send_response(self, code: int, message: str | None = None) -> None:
        parent_send = getattr(super(), "send_response")
        parent_send(code, message)
        if getattr(self, "_obs_req_recorded", False):
            return
        try:
            icode = int(code)
        except (TypeError, ValueError):
            return
        if 200 <= icode <= 599:
            self._obs_req_recorded = True
            t0 = getattr(self, "_obs_req_start", None)
            elapsed = max(0.0, time.monotonic() - t0) if isinstance(t0, (int, float)) else None
            raw_path = getattr(self, "path", "") or ""
            get_registry().record_http_request(classify_route_group(raw_path), icode, elapsed)

    def _obs_send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        head_only: bool = False,
    ) -> None:
        if hasattr(self, "_finalize_connection_policy"):
            self._finalize_connection_policy(status)
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        if getattr(self, "close_connection", False):
            self.send_header("Connection", "close")
        self.end_headers()
        if not head_only and body:
            self.wfile.write(body)

    def _obs_authorize_metrics(self) -> bool:
        """Fail-closed Bearer auth check for GET|HEAD /metrics.

        Never trusts ``X-Forwarded-For`` for loopback bypass unless
        ``self.server.trust_proxy`` is explicitly True. Rejects missing, bad,
        and non-ASCII tokens with ``401`` (never ``500``).
        """
        registry = get_registry()
        server_mode = getattr(self.server, "auth_mode", None)
        if server_mode is not None and str(server_mode).strip():
            auth_mode = str(server_mode).strip().lower()
        else:
            auth_mode = (os.environ.get("MEMORY_AUTH_MODE") or "closed").strip().lower()

        host = str(getattr(self.server, "host", "127.0.0.1"))
        non_loopback_bind = not _is_loopback_host(host)
        static_token = str(getattr(self.server, "token", "") or "").strip()
        if not static_token:
            try:
                static_token = resolve_api_token_from_env()
            except ValueError:
                static_token = ""
        trust_proxy = bool(getattr(self.server, "trust_proxy", False))

        # Check direct peer IP with ipaddress (zero DNS).
        # NEVER let X-Forwarded-For grant a loopback auth bypass; only parse
        # the rightmost proxy-appended entry when the direct peer is loopback.
        from infra.api_unix_daemon import is_unix_connection

        if is_unix_connection(self):
            peer_is_loopback = False
        else:
            if hasattr(self, "_client_ip"):
                direct_peer = self._client_ip()
            elif isinstance(self.client_address, tuple) and self.client_address:
                direct_peer = str(self.client_address[0])
            else:
                direct_peer = ""
            peer_is_loopback = _is_ip_loopback(direct_peer)
            if peer_is_loopback and trust_proxy and self.headers is not None:
                xff = self.headers.get("X-Forwarded-For", "")
                if isinstance(xff, str) and xff.strip():
                    rightmost = xff.rsplit(",", 1)[-1].strip()
                    peer_is_loopback = _is_ip_loopback(rightmost)

        require_auth = (auth_mode != "open") or non_loopback_bind or (not peer_is_loopback)
        if not require_auth and getattr(self.server, "insecure_loopback", False):
            registry.record_auth_decision("allow")
            return True
        if not require_auth and auth_mode == "open" and not static_token:
            registry.record_auth_decision("allow")
            return True

        bearer = _extract_bearer_token(getattr(self, "headers", None))
        if bearer is None:
            registry.record_auth_decision("unauthenticated")
            return False
        if not static_token:
            registry.record_auth_decision("deny")
            return False
        if not timing_safe_compare(bearer, static_token):
            registry.record_auth_decision("deny")
            return False
        registry.record_auth_decision("allow")
        return True

    def _handle_healthz(self, *, head_only: bool = False) -> int:
        payload = json.dumps({"status": "alive"}).encode("utf-8")
        self._obs_send_bytes(200, payload, _JSON_CONTENT_TYPE, head_only=head_only)
        return 200

    def _handle_readyz(self, *, head_only: bool = False) -> int:
        status, payload_obj = probe_readiness(db_path=getattr(self.server, "db_path", None))
        payload = json.dumps(payload_obj).encode("utf-8")
        self._obs_send_bytes(status, payload, _JSON_CONTENT_TYPE, head_only=head_only)
        return status

    def _handle_metrics(self, *, head_only: bool = False) -> int:
        if not self._obs_authorize_metrics():
            err = json.dumps({"error": "Unauthorized"}).encode("utf-8")
            self._obs_send_bytes(401, err, _JSON_CONTENT_TYPE, head_only=head_only)
            return 401
        try:
            text = render_prometheus_metrics(db_path=getattr(self.server, "db_path", None))
            body = text.encode("utf-8")
            self._obs_send_bytes(200, body, _PROM_CONTENT_TYPE, head_only=head_only)
            return 200
        except Exception:
            logger.exception("metrics endpoint rendering failed")
            err = json.dumps({"error": "Metrics unavailable"}).encode("utf-8")
            self._obs_send_bytes(503, err, _JSON_CONTENT_TYPE, head_only=head_only)
            return 503

    def _handle_health_head(self) -> int:
        captured: dict[str, Any] = {"status": 200, "data": {}}
        orig_write_json = getattr(self, "_write_json")

        def _capture_json(data: Any, status: int = 200, **_kwargs: Any) -> None:
            captured["status"] = int(status)
            captured["data"] = data

        setattr(self, "_write_json", _capture_json)
        try:
            self._handle_health()
        finally:
            setattr(self, "_write_json", orig_write_json)
        body = json.dumps(captured["data"]).encode("utf-8")
        self._obs_send_bytes(captured["status"], body, _JSON_CONTENT_TYPE, head_only=True)
        return captured["status"]

    def _try_dispatch_observability(self, method: str, path: str, query_string: str = "") -> bool:
        """Handle ``/healthz``, ``/readyz``, ``/health``, and ``/metrics``.

        Returns ``True`` if the request was handled.
        """
        norm_path = (path or "").rstrip("/")
        if norm_path not in ("", "/health", "/healthz", "/readyz", "/metrics"):
            ui_dispatch = getattr(self, "_try_dispatch_ui", None)
            if callable(ui_dispatch):
                return bool(ui_dispatch(method, path, query_string))
            return False
        head_only = method.upper() == "HEAD"
        if norm_path == "/healthz":
            self._handle_healthz(head_only=head_only)
        elif norm_path == "/readyz":
            self._handle_readyz(head_only=head_only)
        elif norm_path == "/metrics":
            self._handle_metrics(head_only=head_only)
        else:
            if head_only:
                self._handle_health_head()
            else:
                self._handle_health()
        return True

    def do_HEAD(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")
        if self._try_dispatch_observability("HEAD", path, parsed.query):
            return
        self._obs_send_bytes(404, b"", _JSON_CONTENT_TYPE, head_only=True)


__all__ = ["ObservabilityMixin"]
