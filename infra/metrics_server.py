#!/usr/bin/env python3
"""Standalone Prometheus metrics & health server for Agentic Memory (port 9464).

Serves the unified ``MetricsRegistry`` Prometheus 0.0.4 output alongside
``/healthz``, ``/readyz``, and legacy ``/health`` over a threaded server with
fail-closed Bearer authentication and strict input validation.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from infra.api_token import read_token_file, resolve_api_token_from_env
from infra.authorizer import timing_safe_compare
from infra.http_server import NoFQDNThreadingHTTPServer
from infra.infrastructure import resolve_active_memory_dir
from infra.observability import (
    classify_route_group,
    get_registry,
    probe_readiness,
    render_prometheus_metrics,
)

_PROM_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
_JSON_CONTENT_TYPE = "application/json"
_MAX_PATH_LEN = 4096

DB: Path | None = None
AUTH_TOKEN: str = ""
AUTH_MODE: str = ""
BIND_HOST: str = "127.0.0.1"
TRUST_PROXY: bool = False
ALLOW_UNAUTH_NON_LOOPBACK: bool = False

_ALLOWED_AUTH_MODES = frozenset({"open", "closed"})


def _normalize_auth_mode(raw: str | None) -> str:
    """Normalize auth mode (unset/blank -> 'closed'; unknown -> ValueError)."""
    source = os.environ.get("MEMORY_AUTH_MODE", "") if raw is None else raw
    mode = str(source or "").strip().lower()
    if not mode:
        return "closed"
    if mode not in _ALLOWED_AUTH_MODES:
        raise ValueError(f"Invalid auth_mode: {mode!r} (expected 'open' or 'closed')")
    return mode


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


def validate_port(port: Any) -> int:
    """Validate TCP port, rejecting bools, non-ints, and out-of-range values."""
    if isinstance(port, bool) or not isinstance(port, int):
        raise ValueError("port must be an integer between 1 and 65535")
    if port < 1 or port > 65535:
        raise ValueError("port must be between 1 and 65535")
    return port


def _resolve_db(db_path: Path | None = None) -> Path:
    if db_path is not None:
        return Path(db_path)
    if DB is not None:
        return Path(DB)
    return resolve_active_memory_dir() / "memory.db"


def _read_token_file(token_file: str | None) -> str:
    if not token_file:
        return ""
    return read_token_file(token_file)


def _extract_bearer(raw_header: str | None) -> str | None:
    if not isinstance(raw_header, str) or not raw_header:
        return None
    parts = raw_header.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    tok = parts[1].strip()
    return tok if tok else None


def collect_gauges(db_path: Path | None = None) -> str:
    """Return unified Prometheus 0.0.4 exposition text."""
    return render_prometheus_metrics(db_path=_resolve_db(db_path))


def db_up(db_path: Path | None = None) -> bool:
    target = _resolve_db(db_path)
    status, payload = probe_readiness(db_path=target)
    return payload.get("checks", {}).get("db") == "ok" and status in (200, 503)


class MetricsHandler(BaseHTTPRequestHandler):
    """Thread-safe HTTP handler for /metrics, /healthz, /readyz, and /health."""

    protocol_version = "HTTP/1.1"
    timeout = 10

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        head_only: bool = False,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()
        if not head_only and body:
            self.wfile.write(body)

    def _effective_token(self) -> str:
        srv_tok = getattr(self.server, "auth_token", None)
        if srv_tok is not None and str(srv_tok).strip():
            return str(srv_tok).strip()
        if AUTH_TOKEN.strip():
            return AUTH_TOKEN.strip()
        try:
            return resolve_api_token_from_env()
        except ValueError:
            return ""

    def _effective_auth_mode(self) -> str:
        srv_mode = getattr(self.server, "auth_mode", None)
        raw = srv_mode if (srv_mode is not None and str(srv_mode).strip()) else (AUTH_MODE or None)
        try:
            return _normalize_auth_mode(raw)
        except ValueError:
            return "closed"

    def _authorized_for_metrics(self) -> bool:
        bind_host = str(getattr(self.server, "bind_host", BIND_HOST))
        trust_proxy = bool(getattr(self.server, "trust_proxy", TRUST_PROXY))
        allow_unauth_non_loopback = bool(
            getattr(self.server, "allow_unauth_non_loopback", ALLOW_UNAUTH_NON_LOOPBACK)
        )
        auth_mode = self._effective_auth_mode()
        token = self._effective_token()

        direct_peer = ""
        addr = getattr(self, "client_address", None)
        if isinstance(addr, tuple) and addr:
            direct_peer = str(addr[0])

        # NEVER let X-Forwarded-For grant a loopback auth bypass.
        # Only inspect the rightmost proxy-appended IP when direct peer is loopback.
        peer_loopback = _is_ip_loopback(direct_peer)
        if peer_loopback and trust_proxy and self.headers is not None:
            xff = self.headers.get("X-Forwarded-For", "")
            if isinstance(xff, str) and xff.strip():
                rightmost = xff.rsplit(",", 1)[-1].strip()
                peer_loopback = _is_ip_loopback(rightmost)

        bind_loopback = _is_loopback_host(bind_host)

        # Fail closed: require Bearer auth whenever auth_mode != "open", or a
        # token is configured, or bound non-loopback (without explicit opt-out),
        # or peer is non-loopback.
        require_auth = (
            (auth_mode != "open")
            or bool(token)
            or (not bind_loopback and not allow_unauth_non_loopback)
            or (not peer_loopback)
        )
        if not require_auth:
            return True

        bearer = _extract_bearer(self.headers.get("Authorization", "") if self.headers else "")
        if bearer is None:
            get_registry().record_auth_decision("unauthenticated")
            return False
        if not token:
            get_registry().record_auth_decision("deny")
            return False
        ok = timing_safe_compare(bearer, token)
        get_registry().record_auth_decision("allow" if ok else "deny")
        return ok

    def _dispatch(self, *, head_only: bool) -> None:
        raw_path = self.path or ""
        if len(raw_path) > _MAX_PATH_LEN or any(c in raw_path for c in ("\r", "\n", "\x00")):
            err = json.dumps({"error": "Bad request"}).encode("utf-8")
            self._send_bytes(400, err, _JSON_CONTENT_TYPE, head_only=head_only)
            return
        try:
            parsed = urlparse(raw_path)
            path = parsed.path.rstrip("/") or "/"
        except ValueError:
            err = json.dumps({"error": "Bad request"}).encode("utf-8")
            self._send_bytes(400, err, _JSON_CONTENT_TYPE, head_only=head_only)
            return

        t0 = time.monotonic()
        target_db = _resolve_db(getattr(self.server, "db_path", None))
        status = 404

        if path == "/healthz":
            status = 200
            body = json.dumps({"status": "alive"}).encode("utf-8")
            self._send_bytes(200, body, _JSON_CONTENT_TYPE, head_only=head_only)
        elif path == "/readyz":
            status, payload = probe_readiness(db_path=target_db)
            body = json.dumps(payload).encode("utf-8")
            self._send_bytes(status, body, _JSON_CONTENT_TYPE, head_only=head_only)
        elif path == "/health":
            status, payload = probe_readiness(db_path=target_db)
            # Legacy /health returns enum status without exposing filesystem paths.
            alive = payload.get("checks", {}).get("db") == "ok"
            legacy_status = 200 if alive else 503
            body = json.dumps(
                {
                    "status": "ok" if status == 200 else ("degraded" if alive else "unhealthy"),
                    "db_ok": alive,
                    "checks": payload.get("checks", {}),
                }
            ).encode("utf-8")
            status = legacy_status
            self._send_bytes(legacy_status, body, _JSON_CONTENT_TYPE, head_only=head_only)
        elif path == "/metrics":
            if not self._authorized_for_metrics():
                status = 401
                err = json.dumps({"error": "Unauthorized"}).encode("utf-8")
                self._send_bytes(401, err, _JSON_CONTENT_TYPE, head_only=head_only)
            else:
                try:
                    text = render_prometheus_metrics(db_path=target_db)
                    status = 200
                    self._send_bytes(200, text.encode("utf-8"), _PROM_CONTENT_TYPE, head_only=head_only)
                except Exception:
                    status = 503
                    err = json.dumps({"error": "Metrics unavailable"}).encode("utf-8")
                    self._send_bytes(503, err, _JSON_CONTENT_TYPE, head_only=head_only)
        else:
            self._send_bytes(404, b'{"error":"Not found"}', _JSON_CONTENT_TYPE, head_only=head_only)

        elapsed = max(0.0, time.monotonic() - t0)
        get_registry().record_http_request(classify_route_group(path), status, elapsed)

    def do_GET(self) -> None:
        self._dispatch(head_only=False)

    def do_HEAD(self) -> None:
        self._dispatch(head_only=True)

    def log_message(self, fmt: str, *args: Any) -> None:
        try:
            sys.stderr.write(f"[metrics_server] {fmt % args}\n")
        except Exception:
            pass


def create_metrics_server(
    *,
    host: str = "127.0.0.1",
    port: int = 9464,
    db_path: Path | str | None = None,
    token: str = "",
    auth_mode: str | None = None,
    trust_proxy: bool = False,
    allow_unauth_non_loopback: bool = False,
) -> NoFQDNThreadingHTTPServer:
    """Create a configured threaded metrics server, failing closed on unsafe bind."""
    valid_port = validate_port(port)
    bind_host = str(host or "127.0.0.1").strip()
    effective_mode = _normalize_auth_mode(auth_mode)
    clean_token = str(token or "").strip()
    if clean_token and any(ch in clean_token for ch in ("\r", "\n", "\x00")):
        raise ValueError("Token contains invalid control characters")
    if not _is_loopback_host(bind_host) and not clean_token and not allow_unauth_non_loopback:
        raise ValueError(
            "Refusing to bind metrics server on non-loopback address without a bearer token"
        )
    server = NoFQDNThreadingHTTPServer((bind_host, valid_port), MetricsHandler)
    setattr(server, "db_path", Path(db_path) if db_path is not None else _resolve_db())
    setattr(server, "auth_token", clean_token)
    setattr(server, "auth_mode", effective_mode)
    setattr(server, "bind_host", bind_host)
    setattr(server, "trust_proxy", bool(trust_proxy))
    setattr(server, "allow_unauth_non_loopback", bool(allow_unauth_non_loopback))
    return server


def main(argv: list[str] | None = None) -> int:
    global DB, AUTH_TOKEN, AUTH_MODE, BIND_HOST, TRUST_PROXY, ALLOW_UNAUTH_NON_LOOPBACK

    p = argparse.ArgumentParser(description="Agentic Memory Prometheus exporter")
    p.add_argument("--port", type=int, default=9464, help="HTTP port (default: 9464)")
    p.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    p.add_argument("--db", default="", help="Path to SQLite memory.db")
    p.add_argument("--token-file", default="", help="File containing Bearer auth token")
    p.add_argument(
        "--auth-mode",
        default=None,
        help="Auth mode: 'closed' (default) or 'open' (overrides MEMORY_AUTH_MODE)",
    )
    p.add_argument(
        "--trust-proxy",
        action="store_true",
        help="Honor rightmost X-Forwarded-For IP only when direct peer is loopback",
    )
    p.add_argument(
        "--allow-unauth-non-loopback",
        action="store_true",
        help="Explicit opt-in to bind non-loopback without a Bearer token",
    )
    args = p.parse_args(argv)

    try:
        valid_port = validate_port(args.port)
        effective_mode = _normalize_auth_mode(args.auth_mode)
        token = _read_token_file(args.token_file) if args.token_file else resolve_api_token_from_env()
        db_target = Path(args.db) if args.db else resolve_active_memory_dir() / "memory.db"
        server = create_metrics_server(
            host=args.host,
            port=valid_port,
            db_path=db_target,
            token=token,
            auth_mode=effective_mode,
            trust_proxy=args.trust_proxy,
            allow_unauth_non_loopback=args.allow_unauth_non_loopback,
        )
    except ValueError as exc:
        print(f"[metrics_server] ERROR: {exc}", file=sys.stderr)
        return 2

    DB = db_target
    AUTH_TOKEN = token
    AUTH_MODE = effective_mode
    BIND_HOST = args.host
    TRUST_PROXY = args.trust_proxy
    ALLOW_UNAUTH_NON_LOOPBACK = args.allow_unauth_non_loopback

    prev_sigterm = None
    if threading.current_thread() is threading.main_thread():
        def _handle_sigterm(_signum: int, _frame: Any) -> None:
            threading.Thread(target=server.shutdown, daemon=True).start()

        prev_sigterm = signal.signal(signal.SIGTERM, _handle_sigterm)

    actual_port = server.server_address[1]
    print(f"[metrics_server] Listening on {args.host}:{actual_port}/metrics", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[metrics_server] Shutting down.", file=sys.stderr)
    finally:
        server.server_close()
        if prev_sigterm is not None and threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGTERM, prev_sigterm)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
