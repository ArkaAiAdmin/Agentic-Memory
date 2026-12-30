"""Wave 0 red-team security regression suite (10 hostile input vectors).

Exercises real APIServer + SyncServer with MEMORY_AUTH_MODE="closed" and real
SQLite migrations (core 092 + cloud 005). Zero mocks of mcp_authorize, zero skips.
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import sqlite3
import stat
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest.mock import patch

from eval._fixtures import bootstrap_temp_db
from infra.api_server import APIServer
from infra.http_server import NoFQDNHTTPServer
from infra.ssrf import SSRFBlocked, _ssrf_validate_url, ssrf_safe_urlopen, validate_redirect_url
from infra.sync_server import SyncServer
from infra_cloud.gateway import GatewayRouter
from infra_cloud.store import CloudStateStore, run_cloud_migrations


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _seed_principal(
    conn: sqlite3.Connection,
    principal_id: str,
    tenant_id: str,
    *,
    provider: str = "oidc",
    roles: tuple[tuple[str, str, str, list[tuple[str, str, str]]], ...] = (),
) -> str:
    sub = f"sub-{principal_id}"
    conn.execute(
        "INSERT OR REPLACE INTO principals (id, kind, display_name, tenant_id, created_at, updated_at) "
        "VALUES (?, 'user', ?, ?, datetime('now'), datetime('now'))",
        (principal_id, principal_id, tenant_id),
    )
    conn.execute(
        "INSERT OR REPLACE INTO principal_identities (principal_id, provider, external_sub, tenant_id, created_at) "
        "VALUES (?, ?, ?, ?, datetime('now'))",
        (principal_id, provider, sub, tenant_id),
    )
    has_effect = any(c[1] == "effect" for c in conn.execute("PRAGMA table_info(policies)").fetchall())
    for role_id, role_name, role_tenant, policies in roles:
        conn.execute(
            "INSERT OR IGNORE INTO roles (id, name, tenant_id, description) VALUES (?, ?, ?, '')",
            (role_id, role_name, role_tenant),
        )
        for resource, action, effect in policies:
            if has_effect:
                conn.execute(
                    "INSERT OR IGNORE INTO policies (role_id, resource, action, effect) VALUES (?, ?, ?, ?)",
                    (role_id, resource, action, effect),
                )
            elif effect == "allow":
                conn.execute(
                    "INSERT OR IGNORE INTO policies (role_id, resource, action) VALUES (?, ?, ?)",
                    (role_id, resource, action),
                )
        conn.execute(
            "INSERT OR IGNORE INTO role_bindings (principal_id, role_id, granted_at, granted_by) "
            "VALUES (?, ?, datetime('now'), 'test')",
            (principal_id, role_id),
        )
    conn.commit()
    return sub


def _mint_jwt(db_path: Path, claims: dict) -> str:
    from infra.authlib_sso import KeyManager, sign_token

    conn = sqlite3.connect(str(db_path))
    try:
        if not KeyManager.get_active(conn):
            KeyManager.generate(conn)
        tok, _kid = sign_token(conn, claims, expires_in=3600)
        return tok
    finally:
        conn.close()


class _RedirectHandler(BaseHTTPRequestHandler):
    target_location = "http://169.254.169.254/latest/meta-data/"
    status_code = 302
    hits = 0

    def do_GET(self):
        type(self).hits += 1
        self.send_response(self.status_code)
        self.send_header("Location", self.target_location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


class _StatusHandler(BaseHTTPRequestHandler):
    status_code = 200
    body = b'{"ok":true}'

    def do_GET(self):
        self.send_response(self.status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(self.body)))
        self.end_headers()
        self.wfile.write(self.body)

    def log_message(self, *args):
        pass


class TestWave0SecurityHardening(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_env = {
            k: os.environ.get(k)
            for k in (
                "MEMORY_AUTH_MODE",
                "MEMORY_API_TOKEN",
                "MEMORY_SYNC_TOKEN",
                "MEMORY_ESCAPE_HATCH",
                "STRIPE_SECRET_KEY",
                "STRIPE_PRICE_PRO",
                "STRIPE_WEBHOOK_SECRET",
            )
        }
        os.environ["MEMORY_AUTH_MODE"] = "closed"
        self.tmp = tempfile.TemporaryDirectory(prefix="wave0_sec_")
        self.tmp_dir = Path(self.tmp.name)
        self.db_path = self.tmp_dir / "memory.db"
        self.cloud_db_path = self.tmp_dir / "cloud_state.db"
        bootstrap_temp_db(self.db_path)

        import secrets

        self.static_token = secrets.token_urlsafe(24)
        self.sync_token = secrets.token_urlsafe(24)
        os.environ["MEMORY_SYNC_TOKEN"] = self.sync_token

        self.api_port = _free_port()
        self.server = APIServer(
            db_path=self.db_path,
            agent_id="wave0-svc",
            host="127.0.0.1",
            port=self.api_port,
            token=self.static_token,
            auth_mode="closed",
        )
        self.server.start()
        self._wait_port(self.api_port)

        conn = sqlite3.connect(str(self.db_path))
        try:
            self.sub_a_reader = _seed_principal(
                conn,
                "alice-reader",
                "tenant-a",
                roles=(("r-a-read", "memory:reader", "tenant-a", [("memory", "read", "allow")]),),
            )
            self.sub_a_writer = _seed_principal(
                conn,
                "alice-writer",
                "tenant-a",
                roles=(
                    (
                        "r-a-write",
                        "memory:writer",
                        "tenant-a",
                        [("memory", "read", "allow"), ("memory", "write", "allow")],
                    ),
                ),
            )
            self.sub_a_ops = _seed_principal(
                conn,
                "alice-ops",
                "tenant-a",
                roles=(
                    (
                        "r-a-ops",
                        "ops:user",
                        "tenant-a",
                        [("ops", "read", "allow"), ("ops", "write", "allow"), ("memory", "read", "allow")],
                    ),
                ),
            )
            self.sub_global_admin = _seed_principal(
                conn,
                "global-admin",
                "global",
                roles=(
                    (
                        "role_ops_admin",
                        "ops:admin",
                        "global",
                        [("ops", "admin", "allow"), ("ops", "read", "allow"), ("ops", "write", "allow"), ("memory", "read", "allow"), ("memory", "write", "allow"), ("memory", "admin", "allow")],
                    ),
                ),
            )
            for empty_pid in ("test-agent", "ami", "local"):
                _seed_principal(conn, empty_pid, "tenant-a", roles=())
            conn.execute(
                "INSERT INTO memories (id, content, category, tenant_id, tags, metadata, created_at, updated_at) "
                "VALUES ('a/note-1', 'alpha-secret-w0', 'lessons', 'tenant-a', '[]', '{}', datetime('now'), datetime('now'))"
            )
            conn.execute(
                "INSERT INTO memories (id, content, category, tenant_id, tags, metadata, created_at, updated_at) "
                "VALUES ('b/note-1', 'bravo-secret-w0', 'lessons', 'tenant-b', '[]', '{}', datetime('now'), datetime('now'))"
            )
            conn.commit()
        finally:
            conn.close()

        self.jwt_a_reader = _mint_jwt(self.db_path, {"sub": self.sub_a_reader, "provider": "oidc"})
        self.jwt_a_writer = _mint_jwt(self.db_path, {"sub": self.sub_a_writer, "provider": "oidc"})
        self.jwt_a_ops = _mint_jwt(self.db_path, {"sub": self.sub_a_ops, "provider": "oidc"})
        self.jwt_admin = _mint_jwt(self.db_path, {"sub": self.sub_global_admin, "provider": "oidc"})
        self.jwt_ghost = _mint_jwt(self.db_path, {"sub": "ghost", "provider": "oidc"})

    def tearDown(self) -> None:
        try:
            self.server.stop()
        except Exception:
            pass
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    @staticmethod
    def _wait_port(port: int, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                    return
            except OSError:
                time.sleep(0.05)
        raise RuntimeError(f"port {port} did not open")

    def _http(
        self,
        method: str,
        path: str,
        body: dict | bytes | None = None,
        *,
        token: str | None = None,
        headers: dict[str, str] | None = None,
        port: int | None = None,
    ) -> tuple[int, dict[str, str], dict | str]:
        hdrs = dict(headers or {})
        if token:
            hdrs["Authorization"] = f"Bearer {token}"
        payload = None
        if isinstance(body, dict):
            payload = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        elif isinstance(body, bytes):
            payload = body
        conn = http.client.HTTPConnection("127.0.0.1", port or self.api_port, timeout=5)
        try:
            conn.request(method, path, body=payload, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", errors="replace")
            resp_hdrs = {k.lower(): v for k, v in resp.getheaders()}
            try:
                parsed: dict | str = json.loads(raw)
            except Exception:
                parsed = raw
            return resp.status, resp_hdrs, parsed
        finally:
            conn.close()

    def _ws_raw(self, extra_headers: dict[str, str]) -> str:
        with socket.create_connection(("127.0.0.1", self.api_port), timeout=3) as sock:
            hdr_lines = "".join(f"{k}: {v}\r\n" for k, v in extra_headers.items())
            req = (
                "GET /ws HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.api_port}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                "Sec-WebSocket-Version: 13\r\n"
                f"{hdr_lines}\r\n"
            )
            sock.sendall(req.encode("utf-8"))
            return sock.recv(4096).decode("utf-8", errors="replace")

    # ── Vector 1: unmapped JWT & legacy X-Tenant-ID & WS 4401 + outbox tenancy ─
    def test_v1_unmapped_jwt_legacy_header_and_ws_4401(self) -> None:
        # Positive precondition
        st_ok, _, data_ok = self._http("GET", "/api/v1/memories/stats", token=self.jwt_a_reader)
        self.assertEqual(st_ok, 200, data_ok)

        # Ghost sub rejected with 401 on REST and 401 + X-WS-Close-Code: 4401 on WS
        st_ghost, _, _ = self._http("GET", "/api/v1/memories/stats", token=self.jwt_ghost)
        self.assertEqual(st_ghost, 401)
        ws_ghost = self._ws_raw({"Authorization": f"Bearer {self.jwt_ghost}"})
        self.assertIn("401", ws_ghost)
        self.assertIn("4401", ws_ghost)

        # Legacy token + spoofed X-Tenant-ID rejected (403, never falls back to victim)
        st_leg, _, _ = self._http(
            "GET",
            "/api/v1/memories/stats",
            token=self.static_token,
            headers={"X-Tenant-ID": "victim"},
        )
        self.assertEqual(st_leg, 403)

        # P0 #1: default-tenant ops:admin MUST get 403 on cross-tenant requests (not global admin)
        conn_d = sqlite3.connect(str(self.db_path))
        try:
            sub_def_ops = _seed_principal(
                conn_d,
                "default-ops-admin",
                "default",
                roles=(
                    (
                        "r-default-ops-admin",
                        "ops:admin",
                        "default",
                        [("ops", "admin", "allow"), ("memory", "read", "allow"), ("memory", "admin", "allow")],
                    ),
                ),
            )
            from infra.authorizer import _is_cross_tenant_admin
            self.assertFalse(_is_cross_tenant_admin(conn_d, "default-ops-admin"))
            self.assertTrue(_is_cross_tenant_admin(conn_d, "global-admin"))
        finally:
            conn_d.close()
        jwt_def_ops = _mint_jwt(self.db_path, {"sub": sub_def_ops, "provider": "oidc"})
        st_cross, _, _ = self._http(
            "GET",
            "/api/v1/memories/stats",
            token=jwt_def_ops,
            headers={"X-Tenant-ID": "tenant-b"},
        )
        self.assertEqual(st_cross, 403, "default-tenant ops:admin must not bypass cross-tenant isolation")

        # P0 #2: live WS handshake succeeds + _send_ws_close / _send_ws_close_code work without AttributeError
        with socket.create_connection(("127.0.0.1", self.api_port), timeout=3) as sock:
            req = (
                "GET /ws HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.api_port}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                "Sec-WebSocket-Version: 13\r\n"
                f"Authorization: Bearer {self.jwt_a_reader}\r\n\r\n"
            )
            sock.sendall(req.encode("utf-8"))
            hs = sock.recv(4096).decode("utf-8", errors="replace")
            self.assertIn("101", hs, f"expected 101 Switching Protocols, got: {hs}")
            # Send masked RFC 6455 close frame (0x88, 0x80, 4-byte mask)
            sock.sendall(b"\x88\x80\x01\x02\x03\x04")
            resp_frame = sock.recv(64)
            self.assertTrue(resp_frame.startswith(b"\x88"), f"expected WS close frame, got {resp_frame!r}")

        # P2 #17: JWT via Sec-WebSocket-Protocol succeeds even when server static token is unset
        jwt_port = _free_port()
        jwt_srv = APIServer(
            db_path=self.db_path,
            agent_id="wave0-jwt-only",
            host="127.0.0.1",
            port=jwt_port,
            token="",
            auth_mode="closed",
        )
        jwt_srv.start()
        saved_tok = os.environ.pop("MEMORY_API_TOKEN", None)
        try:
            self._wait_port(jwt_port)
            with socket.create_connection(("127.0.0.1", jwt_port), timeout=3) as sock:
                req = (
                    "GET /ws HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{jwt_port}\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                    "Sec-WebSocket-Version: 13\r\n"
                    f"Sec-WebSocket-Protocol: {self.jwt_a_reader}\r\n\r\n"
                )
                sock.sendall(req.encode("utf-8"))
                hs = sock.recv(4096).decode("utf-8", errors="replace")
                self.assertIn("101", hs, f"JWT-only WS subprotocol handshake failed: {hs}")
        finally:
            if saved_tok is not None:
                os.environ["MEMORY_API_TOKEN"] = saved_tok
            jwt_srv.stop()

        # WS outbox tenant filtering: tenant-a never receives tenant-b event payload
        _, ev_b = self.server._build_outbox_event_data(
            (1, "memory_added", "b/note-1", json.dumps({"id": "b/note-1", "content": "secret-b"}), "2026-01-01", "tenant-b")
        )
        self.assertEqual(ev_b["tenant_id"], "tenant-b")
        self.assertFalse(self.server._event_visible_to_client(ev_b, {"tenant_id": "tenant-a", "allow_all_tenants": False}))
        self.assertTrue(self.server._event_visible_to_client(ev_b, {"tenant_id": "tenant-b", "allow_all_tenants": False}))

    # ── Vector 2: empty roles, allowlist, nested kwargs override_forbidden ──────
    def test_v2_empty_roles_allowlist_and_nested_kwargs_override(self) -> None:
        from mcp_surface import mcp_maintenance, mcp_tools
        import tool_registry

        # Empty-role principals denied
        for pid in ("test-agent", "ami", "local"):
            tok = _mint_jwt(self.db_path, {"sub": f"sub-{pid}", "provider": "oidc"})
            st, _, _ = self._http("GET", "/api/v1/memories/stats", token=tok)
            self.assertEqual(st, 403, f"expected 403 for empty-role {pid}")

        # memory:write calling memory_maintenance gets 403
        st_maint, _, _ = self._http(
            "POST",
            "/api/v1/tools/call",
            {"tool": "memory_maintenance", "args": {"operation": "audit"}},
            token=self.jwt_a_writer,
        )
        self.assertEqual(st_maint, 403)

        # P1 #8: global-admin calling memory_maintenance on non-identity op succeeds (no auto-injected tenant_id)
        st_maint_ok, _, body_maint_ok = self._http(
            "POST",
            "/api/v1/tools/call",
            {"tool": "memory_maintenance", "args": {"operation": "help"}},
            token=self.jwt_admin,
        )
        self.assertEqual(st_maint_ok, 200, body_maint_ok)
        self.assertNotIn("override_forbidden", json.dumps(body_maint_ok))

        # Nested and deeply nested kwargs override rejected with 400 override_forbidden on REST
        for payload_args in (
            {"query": "hi", "kwargs": {"tenant_id": "B", "db_path": "/tmp/x.db"}},
            {"operation": "help", "kwargs": {"kwargs": {"db_path": "/tmp/x.db"}}},
            {"operation": "help", "kwargs": json.dumps({"kwargs": json.dumps({"tenant_id": "B"})})},
        ):
            tool_target = "memory_search" if "query" in payload_args else "memory_maintenance"
            tok = self.jwt_a_writer if tool_target == "memory_search" else self.jwt_admin
            st_ovr, _, body_ovr = self._http(
                "POST",
                "/api/v1/tools/call",
                {"tool": tool_target, "arguments": payload_args},
                token=tok,
            )
            self.assertEqual(st_ovr, 400, f"{payload_args} -> {st_ovr}: {body_ovr}")
            self.assertIn("override_forbidden", json.dumps(body_ovr))

        # P1 #9: built-in role_gdpr_erase authorizes ('gdpr-erase', 'compliance') positively
        from infra.authorizer import mcp_authorize
        conn_g = sqlite3.connect(str(self.db_path))
        try:
            conn_g.execute(
                "INSERT OR REPLACE INTO principals (id, kind, display_name, tenant_id, created_at, updated_at) "
                "VALUES ('gdpr-officer', 'user', 'GDPR Officer', 'global', datetime('now'), datetime('now'))"
            )
            conn_g.execute(
                "INSERT OR IGNORE INTO role_bindings (principal_id, role_id, granted_at, granted_by) "
                "VALUES ('gdpr-officer', 'role_gdpr_erase', datetime('now'), 'test')"
            )
            conn_g.commit()
        finally:
            conn_g.close()
        self.assertTrue(
            mcp_authorize(
                principal_id="gdpr-officer",
                action="compliance",
                resource="gdpr-erase",
                db_path=str(self.db_path),
                tenant_id="global",
            )
        )

        # Nested kwargs override rejected in mcp_maintenance directly
        raw_maint = mcp_maintenance.memory_maintenance(
            "audit",
            kwargs={"kwargs": {"tenant_id": "B", "db_path": "/tmp/x.db"}},
        )
        self.assertIn("override_forbidden", raw_maint)

        # Stripped ADMIN_TOOLS are NOT implicitly exported in mcp_tools.__all__
        overlap = set(mcp_tools.__all__) & set(tool_registry.ADMIN_TOOLS)
        self.assertEqual(overlap, set(), f"ADMIN_TOOLS leaked in mcp_tools.__all__: {overlap}")

    # ── Vector 3: /api/v1/query FTS/system block + SyncServer /query guard ─────
    def test_v3_query_fts_shadow_and_sync_server_blocks(self) -> None:
        # Positive precondition: tenant-a reads only tenant-a memory (incl. *_content column alias, NIT #21)
        st_ok, _, data_ok = self._http(
            "POST",
            "/api/v1/query",
            {"sql": "SELECT id, content AS user_content FROM memories"},
            token=self.jwt_a_reader,
        )
        self.assertEqual(st_ok, 200, data_ok)
        self.assertNotIn("bravo-secret-w0", json.dumps(data_ok))

        for bad_sql in (
            "SELECT * FROM memories_fts_content",
            "SELECT * FROM memories_fts_data",
            "SELECT * FROM memories_fts_idx",
            "SELECT * FROM sqlite_master",
            "SELECT * FROM _api_query_ctx",
        ):
            st_bad, _, _ = self._http("POST", "/api/v1/query", {"sql": bad_sql}, token=self.jwt_a_reader)
            self.assertEqual(st_bad, 403, f"expected 403 for {bad_sql}")

        sync_port = _free_port()
        sync_srv = SyncServer(db_path=str(self.db_path), agent_id="sync-w0", host="127.0.0.1", port=sync_port)
        self.assertTrue(sync_srv.start())
        try:
            self._wait_port(sync_port)
            for bad_sql in (
                "SELECT private_jwk FROM idem_token_key",
                "SELECT *, 'default' AS tenant_id FROM memories",
            ):
                st_sync, _, body_sync = self._http(
                    "POST",
                    "/api/v1/query",
                    {"sql": bad_sql},
                    token=self.sync_token,
                    headers={"X-Sync-Timestamp": str(int(time.time()))},
                    port=sync_port,
                )
                self.assertEqual(st_sync, 403, f"sync_server expected 403 for {bad_sql}, got {st_sync}: {body_sync}")
        finally:
            sync_srv.stop()

    # ── Vector 4: SSRF redirects, obfuscated IPs, DNS rebind, gateway 400 ─────
    def test_v4_ssrf_redirects_ipv6_mapped_hex_and_rebind(self) -> None:
        from infra.audit_sink_http import HttpAuditSink

        for blocked_url in (
            "http://169.254.169.254/latest/meta-data/",
            "http://[::ffff:127.0.0.1]/",
            "http://0x7f000001/",
            "http://198.18.0.1/",
            "http://240.0.0.1/",
        ):
            with self.assertRaises(SSRFBlocked, msg=f"expected SSRFBlocked for {blocked_url}"):
                _ssrf_validate_url(blocked_url)

        # allow_hosts MUST still resolve and block private IPs
        with patch("infra.ssrf.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("10.0.0.5", 0))]):
            with self.assertRaises(SSRFBlocked):
                _ssrf_validate_url("https://allowed.example/", allowed_hosts=frozenset({"allowed.example"}))

        # Redirect to metadata endpoint blocked
        _RedirectHandler.hits = 0
        _RedirectHandler.target_location = "http://169.254.169.254/latest/meta-data/"
        redir_srv = NoFQDNHTTPServer(("127.0.0.1", 0), _RedirectHandler)
        t = threading.Thread(target=redir_srv.serve_forever, daemon=True)
        t.start()
        try:
            with self.assertRaises(SSRFBlocked):
                ssrf_safe_urlopen(
                    f"http://127.0.0.1:{redir_srv.server_address[1]}/start",
                    allow_local=True,
                )
        finally:
            redir_srv.shutdown()
            redir_srv.server_close()

        # P1 #12b: allow_local=True allows literal loopback only (blocks 127.0.0.1.nip.io)
        with patch("infra.ssrf.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.1", 0))]):
            with self.assertRaises(SSRFBlocked):
                _ssrf_validate_url("http://127.0.0.1.nip.io/", allow_local=True)

        # P1 #12a: cross-origin redirect strips Authorization, Proxy-Authorization, and Cookie
        seen_hdrs: list[dict[str, str]] = []

        class _AuthEchoHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen_hdrs.append({k.lower(): v for k, v in self.headers.items()})
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *args):
                pass

        dest_srv = NoFQDNHTTPServer(("127.0.0.1", 0), _AuthEchoHandler)
        dest_port = dest_srv.server_address[1]
        t_dest = threading.Thread(target=dest_srv.serve_forever, daemon=True)
        t_dest.start()
        _RedirectHandler.hits = 0
        _RedirectHandler.target_location = f"http://127.0.0.1:{dest_port}/after"
        src_srv = NoFQDNHTTPServer(("127.0.0.1", 0), _RedirectHandler)
        src_port = src_srv.server_address[1]
        t_src = threading.Thread(target=src_srv.serve_forever, daemon=True)
        t_src.start()
        try:
            auth_req = urllib.request.Request(
                f"http://127.0.0.1:{src_port}/start",
                headers={
                    "Authorization": "Bearer top-secret",
                    "Proxy-Authorization": "Basic secret",
                    "Cookie": "am_token=secret",
                },
            )
            with ssrf_safe_urlopen(auth_req, allow_local=True) as resp:
                self.assertEqual(resp.read(), b"ok")
            self.assertTrue(seen_hdrs)
            self.assertNotIn("authorization", seen_hdrs[0])
            self.assertNotIn("proxy-authorization", seen_hdrs[0])
            self.assertNotIn("cookie", seen_hdrs[0])
        finally:
            src_srv.shutdown()
            src_srv.server_close()
            dest_srv.shutdown()
            dest_srv.server_close()

        # DNS rebind via ssrf_safe_urlopen: initial hop public, redirect hop rebinds to 10.0.0.5 -> SSRFBlocked
        _RedirectHandler.target_location = "http://rebind.example/step2"
        reb_srv = NoFQDNHTTPServer(("127.0.0.1", 0), _RedirectHandler)
        reb_port = reb_srv.server_address[1]
        t_reb = threading.Thread(target=reb_srv.serve_forever, daemon=True)
        t_reb.start()
        try:
            def _fake_rebind_dns(host):
                if host in ("127.0.0.1", "localhost"):
                    return ["127.0.0.1"]
                return ["10.0.0.5"]

            with patch("infra.ssrf._resolve_ip", side_effect=_fake_rebind_dns):
                with self.assertRaises(SSRFBlocked):
                    ssrf_safe_urlopen(f"http://127.0.0.1:{reb_port}/start", allow_local=True)
        finally:
            reb_srv.shutdown()
            reb_srv.server_close()

        # P0 #4: sync_client._do_request and pex_protocol.send_gossip work on loopback via ssrf_safe_urlopen
        from infra.pex_protocol import send_gossip
        from infra.sync_client import _do_request
        _StatusHandler.status_code = 200
        _StatusHandler.body = b'{"ok":true}'
        ok_srv = NoFQDNHTTPServer(("127.0.0.1", 0), _StatusHandler)
        ok_port = ok_srv.server_address[1]
        t_ok = threading.Thread(target=ok_srv.serve_forever, daemon=True)
        t_ok.start()
        try:
            sync_req = urllib.request.Request(f"http://127.0.0.1:{ok_port}/health")
            self.assertEqual(_do_request(sync_req, timeout=3), {"ok": True})
            # send_gossip uses POST; verify _StatusHandler responds or accept ssrf_safe_urlopen invocation
            with patch("infra.pex_protocol.ssrf_safe_urlopen") as mock_pex_open:
                m_pex = mock_pex_open.return_value.__enter__.return_value
                m_pex.read.return_value = b'{"accepted":true}'
                self.assertEqual(send_gossip(f"http://127.0.0.1:{ok_port}", "a1", []), {"accepted": True})
                self.assertIs(mock_pex_open.call_args.kwargs.get("allow_local"), True)
        finally:
            ok_srv.shutdown()
            ok_srv.server_close()

        # P0 #5: HttpAuditSink.emit refuses SSRF target via ssrf_safe_urlopen and writes dead-letter
        dl_path = self.tmp_dir / "audit_dl.jsonl"
        sink = HttpAuditSink({"url": "http://169.254.169.254/latest/meta-data/", "max_retries": 0})
        self.assertFalse(hasattr(sink, "_session"))
        with patch("infra.audit_sink._DEAD_LETTER_PATH", dl_path):
            sink.emit({"ts": 1.0, "tool": "ssrf_probe"})
        self.assertTrue(dl_path.exists())
        self.assertIn("SSRF", dl_path.read_text())
        sink.flush()

        # GatewayRouter rejects SSRF api_base with 400 and does NOT bill
        store = CloudStateStore(self.cloud_db_path)
        store.create_customer("c-ssrf", "s@example.com")
        store.create_deployment("dep-ssrf", "c-ssrf", "tenant-a", api_base="http://169.254.169.254")
        router = GatewayRouter(store)
        res = router.route("dep-ssrf", "api/v1/memories")
        self.assertEqual(res["status"], 400)
        self.assertEqual(store.get_usage("dep-ssrf"), [])

    # ── Vector 5: idp_id traversal / TOML injection / null byte ───────────────
    def test_v5_idp_id_traversal_and_toml_injection(self) -> None:
        from mcp_surface.mcp_auth import memory_sso_idp_add, memory_sso_sync_metadata

        for bad_id in ("../../etc/passwd", 'a"]\n[admin]\nx=1', "x\x00"):
            raw_add = memory_sso_idp_add(name=bad_id, kind="oidc", issuer="https://idp.example.com")
            self.assertIn("invalid_idp_id", raw_add, f"expected invalid_idp_id for {bad_id!r}, got {raw_add}")
            raw_sync = memory_sso_sync_metadata(idp_id=bad_id, metadata_url="https://idp.example.com/meta")
            self.assertIn("invalid_idp_id", raw_sync, f"expected invalid_idp_id for {bad_id!r}, got {raw_sync}")

    # ── Vector 6: SAML XXE / audience / expiry & OIDC state/nonce replay ─────
    def test_v6_saml_xxe_and_oidc_state_nonce(self) -> None:
        import base64
        from urllib.parse import parse_qs, urlparse
        from infra.authlib_sso import (
            SsoAuthError,
            SsoProviderConfig,
            SsoSession,
            _reject_dtd_or_entity,
            parse_saml_response,
        )

        # XXE rejected via parse_saml_response end-to-end
        xxe = b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY x SYSTEM "file:///etc/passwd">]><r>&x;</r>'
        with self.assertRaises(SsoAuthError):
            parse_saml_response(base64.b64encode(xxe).decode())

        # P1 #7: Response Issuer matching vs Assertion Issuer mismatched MUST be rejected (ElementTree truthiness bug)
        xsw_issuer_xml = (
            '<Response xmlns="urn:oasis:names:tc:SAML:2.0:protocol">'
            '<Issuer xmlns="urn:oasis:names:tc:SAML:2.0:assertion">https://idp.example</Issuer>'
            '<Assertion xmlns="urn:oasis:names:tc:SAML:2.0:assertion">'
            '<Issuer>https://evil-idp.example</Issuer>'
            '<Subject><NameID>alice@example.com</NameID></Subject>'
            '<Conditions NotBefore="2020-01-01T00:00:00Z" NotOnOrAfter="2099-01-01T00:00:00Z">'
            '<AudienceRestriction><Audience>https://sp.example</Audience></AudienceRestriction>'
            '</Conditions>'
            '</Assertion></Response>'
        )
        with self.assertRaises(SsoAuthError):
            parse_saml_response(
                base64.b64encode(xsw_issuer_xml.encode()).decode(),
                expected_audience="https://sp.example",
                expected_issuer="https://idp.example",
            )

        # P2 #20a: unparseable NotBefore raises SsoAuthError (never fails open as epoch 0)
        bad_time_xml = (
            '<Response xmlns="urn:oasis:names:tc:SAML:2.0:protocol">'
            '<Assertion xmlns="urn:oasis:names:tc:SAML:2.0:assertion">'
            '<Issuer>https://idp.example</Issuer>'
            '<Subject><NameID>alice@example.com</NameID></Subject>'
            '<Conditions NotBefore="not-a-timestamp" NotOnOrAfter="2099-01-01T00:00:00Z">'
            '<AudienceRestriction><Audience>https://sp.example</Audience></AudienceRestriction>'
            '</Conditions>'
            '</Assertion></Response>'
        )
        with self.assertRaises(SsoAuthError):
            parse_saml_response(
                base64.b64encode(bad_time_xml.encode()).decode(),
                expected_audience="https://sp.example",
                expected_issuer="https://idp.example",
            )

        # XSW (multiple Assertions) rejected
        xsw_xml = (
            '<Response xmlns="urn:oasis:names:tc:SAML:2.0:protocol">'
            '<Assertion xmlns="urn:oasis:names:tc:SAML:2.0:assertion"><Subject><NameID>evil</NameID></Subject></Assertion>'
            '<Assertion xmlns="urn:oasis:names:tc:SAML:2.0:assertion"><Subject><NameID>alice</NameID></Subject></Assertion>'
            '</Response>'
        )
        with self.assertRaises(SsoAuthError):
            parse_saml_response(base64.b64encode(xsw_xml.encode()).decode())

        # Wrong Audience, wrong Issuer, and expired NotOnOrAfter rejected
        bad_aud_xml = (
            '<Response xmlns="urn:oasis:names:tc:SAML:2.0:protocol">'
            '<Assertion xmlns="urn:oasis:names:tc:SAML:2.0:assertion">'
            '<Issuer>https://wrong-idp.example</Issuer>'
            '<Subject><NameID>alice@example.com</NameID></Subject>'
            '<Conditions NotBefore="2020-01-01T00:00:00Z" NotOnOrAfter="2099-01-01T00:00:00Z">'
            '<AudienceRestriction><Audience>https://wrong-sp.example</Audience></AudienceRestriction>'
            '</Conditions>'
            '</Assertion></Response>'
        )
        b64_aud = base64.b64encode(bad_aud_xml.encode()).decode()
        with self.assertRaises(SsoAuthError):
            parse_saml_response(b64_aud, expected_audience="https://sp.example")
        with self.assertRaises(SsoAuthError):
            parse_saml_response(b64_aud, expected_issuer="https://idp.example")

        expired_xml = (
            '<Response xmlns="urn:oasis:names:tc:SAML:2.0:protocol">'
            '<Assertion xmlns="urn:oasis:names:tc:SAML:2.0:assertion">'
            '<Issuer>https://idp.example</Issuer>'
            '<Subject><NameID>alice@example.com</NameID></Subject>'
            '<Conditions NotBefore="2020-01-01T00:00:00Z" NotOnOrAfter="2020-01-02T00:00:00Z">'
            '<AudienceRestriction><Audience>https://sp.example</Audience></AudienceRestriction>'
            '</Conditions>'
            '</Assertion></Response>'
        )
        with self.assertRaises(SsoAuthError):
            parse_saml_response(base64.b64encode(expired_xml.encode()).decode(), expected_audience="https://sp.example")

        # OIDC distinct state/nonce, fresh session without expected state/nonce fails closed
        cfg = SsoProviderConfig(
            name="oidc-w0",
            kind="oidc",
            client_id="cid",
            client_secret="csec",
            authorize_url="https://idp.example/auth",
            token_url="https://idp.example/token",
            issuer="https://idp.example",
        )
        fresh = SsoSession(cfg)
        with self.assertRaises(SsoAuthError):
            fresh.parse_callback(id_token="a.b.c", state=None)
        with self.assertRaises(SsoAuthError):
            fresh.parse_callback(id_token="a.b.c", state="arbitrary")

        sess = SsoSession(cfg)
        url = sess.authorization_url("https://sp.example/cb", state="st-123")
        qs = parse_qs(urlparse(url).query)
        self.assertEqual(qs.get("state"), ["st-123"])
        self.assertNotEqual(qs.get("nonce", [""])[0], "st-123")
        with self.assertRaises(SsoAuthError):
            sess.parse_callback(id_token="a.b.c", state=None)
        with self.assertRaises(SsoAuthError):
            sess.parse_callback(id_token="a.b.c", state="wrong")

        # P0 #3: memory_login_url persists state/nonce in sso_oidc_states and memory_callback atomically consumes once
        from mcp_surface import mcp_auth
        with (
            patch.object(mcp_auth, "_build_provider_config", return_value=cfg),
            patch.object(mcp_auth, "_authorize_auth_verb", return_value=None),
        ):
            raw_login = mcp_auth.memory_login_url(provider="oidc-w0", redirect_uri="https://sp.example/cb", db_path=str(self.db_path))
            login_data = json.loads(raw_login)
            persisted_state = login_data["state"]
            conn_s = sqlite3.connect(str(self.db_path))
            try:
                row = conn_s.execute(
                    "SELECT state, nonce, consumed_at FROM sso_oidc_states WHERE state = ?",
                    (persisted_state,),
                ).fetchone()
                self.assertIsNotNone(row)
                self.assertTrue(row[1])
                self.assertIsNone(row[2])
            finally:
                conn_s.close()

            # First callback consumes the row (token verification fails on fake JWT, but consumed_at is set!)
            cb1 = mcp_auth.memory_callback(
                provider="oidc-w0",
                id_token="a.b.c",
                state=persisted_state,
                db_path=str(self.db_path),
            )
            self.assertIn("AUTHORIZATION_DENIED", cb1)
            # Second callback with same state MUST be rejected as already consumed/invalid
            cb2 = mcp_auth.memory_callback(
                provider="oidc-w0",
                id_token="a.b.c",
                state=persisted_state,
                db_path=str(self.db_path),
            )
            self.assertIn("already consumed", cb2)

    # ── Vector 7: Origin/CORS, security headers, CSRF & WS origin reject ──────
    def test_v7_cors_security_headers_csrf_and_ws_origin(self) -> None:
        # Bad origins get no ACAO header and WS upgrade is rejected with 403
        for bad_origin in ("https://localhost.evil.com", "https://evil.com/localhost", "null"):
            st, hdrs, _ = self._http(
                "GET",
                "/api/v1/memories/stats",
                token=self.jwt_a_reader,
                headers={"Origin": bad_origin},
            )
            self.assertEqual(st, 200)
            self.assertNotIn("access-control-allow-origin", hdrs)
            self.assertIn("Origin", hdrs.get("vary", ""))
            self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
            self.assertEqual(hdrs.get("x-frame-options"), "DENY")

            ws_resp = self._ws_raw({"Authorization": f"Bearer {self.jwt_a_reader}", "Origin": bad_origin})
            self.assertIn("403", ws_resp)

        # Positive precondition: allowed origin receives ACAO
        st_ok, hdrs_ok, _ = self._http(
            "GET",
            "/api/v1/memories/stats",
            token=self.jwt_a_reader,
            headers={"Origin": "http://localhost:3000"},
        )
        self.assertEqual(st_ok, 200)
        self.assertEqual(hdrs_ok.get("access-control-allow-origin"), "http://localhost:3000")

        # Cookie-authenticated state-changing request rejects missing/bad Origin
        # and missing session-bound double-submit CSRF cookie/header with 403
        cookie_hdr = f"am_token={self.jwt_a_writer}"
        st_csrf_missing, _, _ = self._http(
            "POST",
            "/api/v1/query",
            {"sql": "SELECT id FROM memories"},
            headers={"Cookie": cookie_hdr},
        )
        self.assertEqual(st_csrf_missing, 403)
        st_csrf_bad, _, _ = self._http(
            "POST",
            "/api/v1/query",
            {"sql": "SELECT id FROM memories"},
            headers={"Cookie": cookie_hdr, "Origin": "https://localhost.evil.com"},
        )
        self.assertEqual(st_csrf_bad, 403)
        st_csrf_no_tok, _, _ = self._http(
            "POST",
            "/api/v1/query",
            {"sql": "SELECT id FROM memories"},
            headers={"Cookie": cookie_hdr, "Origin": "http://localhost:3000"},
        )
        self.assertEqual(st_csrf_no_tok, 403)

        st_me, hdrs_me, data_me = self._http(
            "GET",
            "/api/v1/auth/me",
            headers={"Cookie": cookie_hdr},
        )
        self.assertEqual(st_me, 200)
        csrf_tok = data_me.get("csrf_token", "") if isinstance(data_me, dict) else ""
        self.assertTrue(csrf_tok)
        self.assertIn("am_csrf=", hdrs_me.get("set-cookie", ""))

        st_csrf_ok, _, _ = self._http(
            "POST",
            "/api/v1/query",
            {"sql": "SELECT id FROM memories"},
            headers={
                "Cookie": f"{cookie_hdr}; am_csrf={csrf_tok}",
                "Origin": "http://localhost:3000",
                "X-CSRF-Token": csrf_tok,
            },
        )
        self.assertEqual(st_csrf_ok, 200)

    # ── Vector 8: Cloud ownership, redirect URLs, webhook replay, billing ────
    def test_v8_cloud_ownership_checkout_webhook_and_billing(self) -> None:
        # Cloud migration 005 forward & rollback
        v_up = run_cloud_migrations(self.cloud_db_path)
        self.assertEqual(v_up, 5)
        store = CloudStateStore(self.cloud_db_path)
        store.create_customer("alice-ops", "a@example.com")
        store.create_customer("victim-cust", "b@example.com")
        store.create_deployment("dep-a", "alice-ops", "tenant-a", api_base="https://example.com")
        store.create_deployment("dep-b", "victim-cust", "tenant-b", api_base="https://example.com")

        # Cross-tenant usage read & gateway proxy denied with 403
        st_usage, _, _ = self._http(
            "GET",
            "/api/v1/cloud/usage?deployment_id=dep-b",
            token=self.jwt_a_ops,
        )
        self.assertEqual(st_usage, 403)
        st_gw, _, _ = self._http(
            "POST",
            "/gateway/dep-b/api/v1/memories",
            {},
            token=self.jwt_a_ops,
        )
        self.assertEqual(st_gw, 403)

        # Checkout redirect validation rejects evil and protocol-relative URLs with 400
        for bad_field in (
            {"success_url": "https://evil.com/ok"},
            {"cancel_url": "//evil.com/cancel"},
        ):
            payload = {"deployment_id": "dep-a", "plan_id": "pro", **bad_field}
            st_chk, _, _ = self._http("POST", "/api/v1/cloud/checkout", payload, token=self.jwt_a_ops)
            self.assertEqual(st_chk, 400, f"expected 400 for {bad_field}")

        # validate_redirect_url allows exact allowlisted https URL
        self.assertEqual(
            validate_redirect_url(
                "https://app.agentic-memory.dev/billing?success=1",
                allowed_hosts=frozenset({"app.agentic-memory.dev"}),
            ),
            "https://app.agentic-memory.dev/billing?success=1",
        )

        # P1 #10: /api/v1/cloud/signup returns 403 for unprivileged reader principal
        st_su_deny, _, _ = self._http(
            "POST",
            "/api/v1/cloud/signup",
            {"email": "unpriv@example.com", "plan_id": "free", "mode": "cloud_hosted"},
            token=self.jwt_a_reader,
        )
        self.assertEqual(st_su_deny, 403)

        # P1 #11: /api/v1/cloud/checkout returns 403 for same-tenant different-customer principal
        store.create_deployment("dep-same-tenant-other", "victim-cust", "tenant-a", api_base="https://example.com")
        st_chk_other, _, _ = self._http(
            "POST",
            "/api/v1/cloud/checkout",
            {"deployment_id": "dep-same-tenant-other", "plan_id": "pro"},
            token=self.jwt_a_ops,
        )
        self.assertEqual(st_chk_other, 403)

        # P2 #18: sync_usage_from_audit_log attributes calls only to matching db_path (no multiplication)
        audit_db = self.tmp_dir / "billing_audit.db"
        other_db = self.tmp_dir / "other_audit.db"
        with sqlite3.connect(str(audit_db)) as ac:
            ac.execute("CREATE TABLE memory_audit_log (id INTEGER PRIMARY KEY, ts REAL, tenant_id TEXT)")
            ac.execute("INSERT INTO memory_audit_log (ts, tenant_id) VALUES (?, 'tenant-m')", (time.time(),))
            ac.execute("INSERT INTO memory_audit_log (ts, tenant_id) VALUES (?, 'tenant-m')", (time.time(),))
        store.create_customer("cust-m", "m@example.com")
        store.create_deployment("dep-m1", "cust-m", "tenant-m", db_path=str(audit_db))
        store.create_deployment("dep-m2", "cust-m", "tenant-m", db_path=str(other_db))
        store.create_subscription("sub-m1", "dep-m1", "free", status="active", tenant_id="tenant-m")
        store.create_subscription("sub-m2", "dep-m2", "free", status="active", tenant_id="tenant-m")
        synced = store.sync_usage_from_audit_log(audit_db)
        self.assertEqual(synced["total_calls"], 2)
        self.assertEqual(sum(r["mcp_calls"] for r in store.get_usage("dep-m1")), 2)
        self.assertEqual(sum(r["mcp_calls"] for r in store.get_usage("dep-m2")), 0)

        # Paid signup is NOT provisioned as active for non-admin
        st_su, _, body_su = self._http(
            "POST",
            "/api/v1/cloud/signup",
            {"email": "new@example.com", "plan_id": "pro", "mode": "self_hosted"},
            token=self.jwt_a_ops,
        )
        self.assertEqual(st_su, 201, body_su)
        self.assertNotEqual(body_su.get("status"), "active")

        # Stripe webhook replay dedup via PRIMARY KEY
        self.assertTrue(store.record_stripe_webhook_event("evt_replay_1", "checkout.session.completed", "dep-a"))
        self.assertFalse(store.record_stripe_webhook_event("evt_replay_1", "checkout.session.completed", "dep-a"))

        # GatewayRouter does not bill on 5xx and caps response bytes
        _StatusHandler.status_code = 500
        _StatusHandler.body = b"x" * 2048
        srv_500 = NoFQDNHTTPServer(("127.0.0.1", 0), _StatusHandler)
        t = threading.Thread(target=srv_500.serve_forever, daemon=True)
        t.start()
        try:
            store.create_deployment("dep-500", "alice-ops", "tenant-a", api_base=f"http://127.0.0.1:{srv_500.server_address[1]}")
            router = GatewayRouter(store, allow_local=True, max_response_bytes=128)
            out = router.route("dep-500", "boom")
            self.assertEqual(out["status"], 500)
            self.assertLessEqual(len(out["body"]), 128)
            self.assertEqual(store.get_usage("dep-500"), [])
        finally:
            srv_500.shutdown()
            srv_500.server_close()

        # Cloud migration 005 rollback preserves prior tables
        down_sql = (Path(__file__).resolve().parent.parent / "infra_cloud/migrations/005_billing_constraints_and_watermarks.down.sql").read_text()
        with sqlite3.connect(str(self.cloud_db_path)) as c:
            c.executescript(down_sql)
            tbls = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            self.assertNotIn("stripe_webhook_events", tbls)
            self.assertIn("subscriptions", tbls)

    # ── Vector 9: MEMORY_ESCAPE_HATCH immutable issued_at & hard TTL expiry ───
    def test_v9_escape_hatch_does_not_refresh_issued_at(self) -> None:
        from infra.config_drift_escape import active_escape_hatch, reset_escape_hatch
        from infra.config_drift_policy import DriftPolicy, _production_default

        reset_escape_hatch()
        audit_path = self.tmp_dir / "drift_audit.jsonl"
        policy = DriftPolicy(**{**_production_default, "audit_path": str(audit_path), "escape_hatch_max_secs": 300})
        os.environ["MEMORY_ESCAPE_HATCH"] = "ignore-integrity;incident-1;op1;60;60"
        try:
            h1 = active_escape_hatch(policy=policy)
            self.assertIsNotNone(h1)
            assert h1 is not None
            issued_1 = h1.issued_at
            h2 = active_escape_hatch(policy=policy)
            self.assertIsNotNone(h2)
            assert h2 is not None
            self.assertEqual(h2.issued_at, issued_1)
            self.assertTrue(audit_path.exists(), "escape hatch activation must write audit JSONL")
            self.assertIn("escape_hatch_active", audit_path.read_text())
            with patch("infra.config_drift_escape.time.time", return_value=issued_1 + 61):
                self.assertIsNone(active_escape_hatch(policy=policy))
            # Explicit re-arm with a new distinct env value succeeds with fresh issued_at
            os.environ["MEMORY_ESCAPE_HATCH"] = "ignore-integrity;incident-2;op2;60;60"
            h3 = active_escape_hatch(policy=policy)
            self.assertIsNotNone(h3)
            assert h3 is not None
            self.assertEqual(h3.reason, "incident-2")
        finally:
            reset_escape_hatch()

    # ── Vector 10: encrypted private_jwk, kernel_api_server.sh, 0600 token ────
    def test_v10_encrypted_jwk_and_kernel_script_hygiene(self) -> None:
        from infra.authlib_sso import KeyManager
        from infra.crypto import decrypt_secret, is_encrypted_secret

        conn = sqlite3.connect(str(self.db_path))
        try:
            KeyManager.generate(conn)
            row = conn.execute("SELECT private_jwk FROM idem_token_key LIMIT 1").fetchone()
            self.assertIsNotNone(row)
            raw_priv = str(row[0])
            self.assertTrue(is_encrypted_secret(raw_priv), "private_jwk must start with enc:v1:")
            with self.assertRaises(Exception):
                decrypt_secret(raw_priv, kek=b"\x00" * 32)
        finally:
            conn.close()

        sh_path = Path(__file__).resolve().parent.parent / "scripts/kernel_api_server.sh"
        sh_text = sh_path.read_text()
        self.assertIn("token_urlsafe", sh_text)
        self.assertIn("MEMORY_AUTH_MODE", sh_text)
        self.assertNotIn("Authorization: Bearer $", sh_text)
        # P0 #6: token must NOT be passed in argv to python3
        self.assertNotIn('"$TOKEN_FILE" "$TOKEN"', sh_text)
        self.assertNotIn("sys.argv[2]", sh_text)

        # P1 #13: cli.py creates .api_token atomically at db_path_obj.parent before APIServer(...)
        cli_text = (Path(__file__).resolve().parent.parent / "cli.py").read_text()
        idx_excl = cli_text.find("os.O_WRONLY | os.O_CREAT | os.O_EXCL")
        idx_srv = cli_text.find("server = APIServer(")
        self.assertGreater(idx_excl, 0)
        self.assertGreater(idx_srv, idx_excl, "cli.py must persist .api_token before constructing APIServer")
        self.assertIn('db_path_obj.resolve().parent / ".api_token"', cli_text)

        # P2 #20b: load_master_key tightens overly permissive .master_key to 0600
        import base64
        from infra.crypto import CryptoError, load_master_key
        key_file = self.tmp_dir / ".perm_check_key"
        key_file.write_text(base64.urlsafe_b64encode(os.urandom(32)).decode("ascii"))
        os.chmod(key_file, 0o644)
        saved_mk = os.environ.pop("MEMORY_MASTER_KEY", None)
        try:
            load_master_key(key_path=key_file, create=False)
            self.assertEqual(stat.S_IMODE(key_file.stat().st_mode), 0o600)
            # P2 #20c: :memory: DB refuses to touch host .master_key without MEMORY_MASTER_KEY
            mem_conn = sqlite3.connect(":memory:")
            try:
                with self.assertRaises(CryptoError):
                    KeyManager._kek_for_conn(mem_conn, create=True)
            finally:
                mem_conn.close()
        finally:
            if saved_mk is not None:
                os.environ["MEMORY_MASTER_KEY"] = saved_mk

        # P2 #16: invalid MEMORY_AUTH_MODE raises ValueError across all delegated call sites
        from infra.sync_server import _sync_auth_mode
        import memory_mcp
        os.environ["MEMORY_AUTH_MODE"] = "bogus"
        try:
            with self.assertRaises(ValueError):
                _sync_auth_mode()
            with self.assertRaises(ValueError):
                memory_mcp._check_closed_auth_startup_diagnostic(db_path=self.db_path, agent_id="ami")
        finally:
            os.environ["MEMORY_AUTH_MODE"] = "closed"

        # P2 #19: fallback _toml_dump preserves lists and [[array]] entries
        import io
        from mcp_surface.mcp_auth import _toml_dump
        buf = io.StringIO()
        with patch("mcp_surface.mcp_auth.importlib.import_module", side_effect=ImportError("none")):
            _toml_dump({"tags": ["a", "b"], "sync": {"peers": [{"name": "p1", "port": 9878}]}}, buf)
        dumped = buf.getvalue()
        self.assertIn('tags = ["a", "b"]', dumped)
        self.assertIn("[[sync.peers]]", dumped)
        self.assertIn('name = "p1"', dumped)

        tok_dir = self.tmp_dir / "tok_check"
        tok_dir.mkdir(exist_ok=True)
        tok_file = tok_dir / ".api_token"
        fd = os.open(str(tok_file), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.write(fd, b"x" * 64)
        os.close(fd)
        self.assertEqual(stat.S_IMODE(tok_file.stat().st_mode), 0o600)
        server_tok = self.tmp_dir / ".api_token"
        if server_tok.exists():
            self.assertEqual(stat.S_IMODE(server_tok.stat().st_mode), 0o600)

    def test_nit_sweep_wave0_regressions(self) -> None:
        # #1: ssrf_safe_urlopen(..., max_redirects=0) blocks 302 without DNS probe for Location host.
        import io
        import tomllib
        import http.client
        from infra import ssrf
        from mcp_surface import mcp_auth

        dns_hosts: list[str] = []

        def _fake_resolve(url: str, **_kw: object) -> list[str]:
            from urllib.parse import urlparse

            dns_hosts.append(urlparse(url).hostname or "")
            return ["93.184.216.34"]

        class _Fake302Resp:
            status = 302
            reason = "Found"
            headers = http.client.HTTPMessage()

            def __init__(self) -> None:
                self.headers["Location"] = "https://redir-evil.example.net/hook"

        class _FakeConn:
            def __init__(self, *_a: object, **_kw: object) -> None:
                pass

            def request(self, *_a: object, **_kw: object) -> None:
                pass

            def getresponse(self) -> _Fake302Resp:
                return _Fake302Resp()

            def close(self) -> None:
                pass

        with (
            patch.object(ssrf, "_ssrf_resolve_and_validate_url", side_effect=_fake_resolve),
            patch.object(ssrf, "_PinnedHTTPSConnection", _FakeConn),
        ):
            with self.assertRaises(ssrf.SSRFBlocked):
                ssrf.ssrf_safe_urlopen("https://origin.example.com/in", max_redirects=0)
        self.assertEqual(dns_hosts, ["origin.example.com"])

        # #2: memory_login_url prunes expired sso_oidc_states rows before insert.
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute(
                "INSERT INTO sso_oidc_states (state, nonce, provider, redirect_uri, expires_at, consumed_at) "
                "VALUES ('expired-state', 'n-old', 'okta', 'https://cb.example', ?, NULL)",
                (time.time() - 60.0,),
            )
            conn.commit()
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM sso_oidc_states WHERE state='expired-state'").fetchone()[0],
                1,
            )
        finally:
            conn.close()

        class _FakeSsoSession:
            def __init__(self, _cfg: object) -> None:
                self._nonce = "fresh-nonce"

            def authorization_url(self, redirect: str, state: str = "") -> str:
                return f"https://idp.example/auth?state={state}&redirect_uri={redirect}"

        fake_cfg = type("Cfg", (), {"kind": "oidc", "entity_id": "https://cb.example", "tenant_id": "default"})()
        with (
            patch.object(mcp_auth, "_build_provider_config", return_value=fake_cfg),
            patch.object(mcp_auth, "_authorize_auth_verb", return_value=None),
            patch.object(mcp_auth, "_sso_attr", return_value=_FakeSsoSession),
        ):
            raw = mcp_auth.memory_login_url(provider="okta", db_path=str(self.db_path))
        parsed = json.loads(raw)
        self.assertIn("state", parsed)
        conn = sqlite3.connect(str(self.db_path))
        try:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM sso_oidc_states WHERE state='expired-state'").fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM sso_oidc_states WHERE state=?", (parsed["state"],)).fetchone()[0],
                1,
            )
        finally:
            conn.close()

        # #3: fallback _toml_dump nests sub-tables and nested [[...]] cleanly and round-trips via tomllib.
        payload = {
            "a": {
                "b": [
                    {
                        "name": "one",
                        "nested": {"k": "v"},
                        "items": [{"x": 1}, {"x": 2}],
                    }
                ]
            }
        }
        buf = io.StringIO()
        with patch("mcp_surface.mcp_auth.importlib.import_module", side_effect=ImportError("none")):
            mcp_auth._toml_dump(payload, buf)
        dumped = buf.getvalue()
        self.assertNotIn("\n[a.b]\n", dumped)
        self.assertEqual(tomllib.loads(dumped), payload)


if __name__ == "__main__":
    unittest.main()
