"""Wave 2D / Lane 1A-2 security, IDE REST contract, and pooling tests."""

from __future__ import annotations

import http.client
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

INSTALL_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(INSTALL_DIR))

from agentic_memory.client import MemoryClient
from eval._fixtures import bootstrap_temp_db_clean
from infra.api_server import APIServer, _write_kernel_discovery
from infra.memory_common import connection_pool


class TestWave2DSecurityAndIdeContract(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.mkdtemp(prefix="wave2d_sec_")
        self.db_path = Path(self.tmp_dir) / "memory.db"
        self._env_patch = patch.dict(
            os.environ,
            {
                "MEMORY_DB_PATH": str(self.db_path),
                "MEMORY_AUTH_MODE": "closed",
                "MEMORY_RERANKER_DISABLED": "true",
                "MEMORY_WRITE_JOURNAL_ENABLED": "0",
            },
            clear=False,
        )
        self._env_patch.start()
        connection_pool.clear()
        bootstrap_temp_db_clean(self.db_path)
        for cat in ("lessons", "decisions", "sessions", "projects", "architecture", "belief"):
            (Path(self.tmp_dir) / "memory" / cat).mkdir(parents=True, exist_ok=True)
        self.token = "-".join(("wave2d", "fixture", "0123456789abcdef012"))
        self.server = APIServer(
            db_path=self.db_path,
            agent_id="wave2d-agent",
            host="127.0.0.1",
            port=0,
            token=self.token,
        )

    def tearDown(self) -> None:
        try:
            self.server.server_close()
        except Exception:
            pass
        connection_pool.clear()
        self._env_patch.stop()
        import shutil

        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _req(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        headers: dict | None = None,
    ) -> tuple[int, dict]:
        hdrs = dict(headers or {})
        hdrs.setdefault("Authorization", f"Bearer {self.token}")
        return self.server.handle_request_direct(method=method, path=path, body=body, headers=hdrs)

    def _seed_note(self, note_id: str, content: str, category: str = "lessons", tenant_id: str = "default") -> None:
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute(
                "INSERT INTO memories (id, content, category, tenant_id, tags, metadata, created_at, updated_at, pinned) "
                "VALUES (?, ?, ?, ?, '[]', '{}', datetime('now'), datetime('now'), 0)",
                (note_id, content, category, tenant_id),
            )
            # memories_ai trigger automatically indexes the inserted row into memories_fts.
            conn.commit()
        finally:
            conn.close()

    def _grant_agent_admin(self) -> None:
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute(
                "INSERT OR REPLACE INTO principals (id, kind, display_name, tenant_id, created_at, updated_at) "
                "VALUES ('wave2d-agent', 'agent', 'wave2d-agent', 'default', datetime('now'), datetime('now'))"
            )
            conn.execute(
                "INSERT OR IGNORE INTO role_bindings (principal_id, role_id, granted_at, granted_by) "
                "VALUES ('wave2d-agent', 'role_memory_admin', datetime('now'), 'test')"
            )
            conn.commit()
        finally:
            conn.close()

    def test_ide004_encoded_note_id_unquote_and_traversal_blocked(self) -> None:
        self._grant_agent_admin()
        self._seed_note("lessons/foo", "initial encoded note")

        st_get, data_get = self._req("GET", "/api/v1/memories/lessons%2Ffoo")
        self.assertEqual(st_get, 200, data_get)
        self.assertEqual(data_get["id"], "lessons/foo")

        st_patch, _ = self._req("PATCH", "/api/v1/memories/lessons%2Ffoo", {"content": "patched via encoded id"})
        self.assertEqual(st_patch, 200)

        st_put, _ = self._req("PUT", "/api/v1/memories/lessons%2Ffoo", {"content": "put via encoded id"})
        self.assertEqual(st_put, 200)

        for bad_id in ("..%2Fetc%2Fpasswd", "lessons%2F..%2Fsecret", "%2Fabs%2Fpath", "bad%00id"):
            st_bad, _ = self._req("GET", f"/api/v1/memories/{bad_id}")
            self.assertEqual(st_bad, 400, f"expected 400 for {bad_id}, got {st_bad}")

        st_del, _ = self._req("DELETE", "/api/v1/memories/lessons%2Ffoo")
        self.assertEqual(st_del, 200)

    def test_ide002_outdated_endpoint_succeeds(self) -> None:
        self._seed_note("lessons/stale-note", "old guidance")

        st_403, _ = self._req("POST", "/api/v1/memories/lessons%2Fstale-note/outdated", {"reason": "no auth"})
        self.assertEqual(st_403, 403)

        self._grant_agent_admin()
        st, data = self._req("POST", "/api/v1/memories/lessons%2Fstale-note/outdated", {"reason": "superseded by v2"})
        self.assertEqual(st, 200, data)
        self.assertTrue(data.get("ok"))

        conn = sqlite3.connect(str(self.db_path))
        try:
            row = conn.execute("SELECT metadata FROM memories WHERE id = 'lessons/stale-note'").fetchone()
        finally:
            conn.close()
        meta = json.loads(row[0])
        self.assertTrue(meta.get("outdated"))
        self.assertEqual(meta.get("outdated_reason"), "superseded by v2")

        st_404, _ = self._req("POST", "/api/v1/memories/lessons%2Fmissing/outdated", {})
        self.assertEqual(st_404, 404)

    def test_ide009_belief_pin_honors_false(self) -> None:
        self._seed_note("belief/pinned-test", "testing unpin", category="belief")

        st_403, _ = self._req("POST", "/api/v1/beliefs/belief%2Fpinned-test/pin", {"pinned": True})
        self.assertEqual(st_403, 403)

        self._grant_agent_admin()
        st_on, data_on = self._req("POST", "/api/v1/beliefs/belief%2Fpinned-test/pin", {"pinned": True})
        self.assertEqual(st_on, 200, data_on)
        self.assertTrue(data_on.get("pinned"))

        st_off, data_off = self._req("POST", "/api/v1/beliefs/belief%2Fpinned-test/pin", {"pinned": False})
        self.assertEqual(st_off, 200, data_off)
        self.assertFalse(data_off.get("pinned"))

        st_bad, _ = self._req("POST", "/api/v1/beliefs/belief%2Fpinned-test/pin", {"pinned": "no"})
        self.assertEqual(st_bad, 400)

    def test_f026_read_search_does_not_block_on_db_lock_and_skips_jwt_on_static(self) -> None:
        self._grant_agent_admin()
        self._seed_note("lessons/lock-free", "lockfree search probe qzw771")
        # Hold _db_lock from another thread; GET/POST search must still complete!
        self.server._db_lock.acquire()
        try:
            result_box: dict[str, tuple[int, dict]] = {}

            def _run() -> None:
                result_box["get"] = self._req("GET", "/api/v1/memories/search?query=qzw771")
                result_box["post"] = self._req("POST", "/api/v1/memories/search", {"query": "qzw771"})

            t = threading.Thread(target=_run)
            t.start()
            t.join(timeout=5.0)
            self.assertFalse(t.is_alive(), "search handlers must not block on _db_lock")
        finally:
            self.server._db_lock.release()

        self.assertIn("get", result_box)
        self.assertIn("post", result_box)
        self.assertEqual(result_box["get"][0], 200, result_box["get"][1])
        self.assertEqual(result_box["post"][0], 200, result_box["post"][1])
        get_ids = [r.get("id") for r in result_box["get"][1].get("results", [])]
        post_ids = [r.get("id") for r in result_box["post"][1].get("results", [])]
        self.assertIn("lessons/lock-free", get_ids)
        self.assertIn("lessons/lock-free", post_ids)

        # Static token auth must not invoke JWT verification DB lookup.
        with patch("infra.authlib_sso.verify_token") as mock_verify:
            st, _ = self._req("GET", "/api/v1/memories/stats")
        self.assertEqual(st, 200)
        mock_verify.assert_not_called()

    def test_sec017_fp013_query_rejects_trailing_newline_and_uses_no_raw_interpolation(self) -> None:
        self._grant_agent_admin()
        api_src = (INSTALL_DIR / "infra" / "api_server.py").read_text(encoding="utf-8")
        self.assertNotIn("WHERE tenant_id = '{tenant_id}'", api_src)

        self._seed_note("lessons/q-def", "default tenant secret")
        self._seed_note("lessons/q-other", "other tenant secret", tenant_id="tenant-b")

        st, data = self._req("POST", "/api/v1/query", {"sql": "SELECT id, content FROM memories"})
        self.assertEqual(st, 200, data)
        ids = {r["id"] for r in data.get("results", [])}
        self.assertIn("lessons/q-def", ids)
        self.assertNotIn("lessons/q-other", ids)

        # Trailing newline in X-Tenant-ID rejected cleanly (not accepted by $ regex).
        from infra.api_server import APIRequestHandler, _TENANT_ID_RE
        self.assertIsNone(_TENANT_ID_RE.fullmatch("default\n"))
        captured: list[tuple[str, int]] = []
        stub = APIRequestHandler.__new__(APIRequestHandler)
        setattr(stub, "headers", {"X-Tenant-ID": "default\n"})
        setattr(stub, "_error", lambda msg, code=400: captured.append((msg, code)))
        ok = stub._bind_and_validate_tenant_header(
            "default",
            allow_cross_tenant_admin=False,
            principal_id="default",
        )
        self.assertFalse(ok)
        self.assertEqual(captured[0][1], 400)

    def test_f036_masked_errors_negative_cl_secure_cookie_private_discovery_and_b011(self) -> None:
        self._grant_agent_admin()
        # SEC-012: 500 error responses must not expose raw exception text or secret paths.
        secret_leak = "".join(("sk", "-ant-api03-", "SUPERSECRET")) + " /Users/private/secret.db"
        with patch.object(MemoryClient, "stats", side_effect=RuntimeError(secret_leak)):
            st, data = self._req("GET", "/api/v1/memories/stats")
        self.assertEqual(st, 500)
        self.assertNotIn("SUPERSECRET", json.dumps(data))
        self.assertNotIn("/Users/private", json.dumps(data))

        # B-011: non-int coordination task id returns 400.
        st_task, _ = self._req("PUT", "/api/v1/coordination/tasks/not-a-number", {"status": "done"})
        self.assertEqual(st_task, 400)

        # SEC-016: negative Content-Length rejected with 400 and Secure cookie emitted under HTTPS proxy header.
        self.server.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=5)
            try:
                conn.request(
                    "POST",
                    "/api/v1/memories",
                    body=b"",
                    headers={
                        "Authorization": f"Bearer {self.token}",
                        "Content-Length": "-1",
                    },
                )
                r_neg = conn.getresponse()
                r_neg.read()
                self.assertEqual(r_neg.status, 400)
            finally:
                conn.close()

            conn2 = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=5)
            try:
                payload = json.dumps({"token": self.token}).encode("utf-8")
                conn2.request(
                    "POST",
                    "/api/v1/auth/login",
                    body=payload,
                    headers={
                        "Content-Type": "application/json",
                        "Content-Length": str(len(payload)),
                        "X-Forwarded-Proto": "https",
                    },
                )
                r_https = conn2.getresponse()
                r_https.read()
                self.assertEqual(r_https.status, 200)
                set_cookie = r_https.getheader("Set-Cookie", "")
                # F18: X-Forwarded-Proto is ignored unless trust_proxy=True.
                self.assertNotIn("Secure", set_cookie)
                self.assertIn("HttpOnly", set_cookie)
            finally:
                conn2.close()

            self.server.trust_proxy = True
            conn3 = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=5)
            try:
                payload = json.dumps({"token": self.token}).encode("utf-8")
                conn3.request(
                    "POST",
                    "/api/v1/auth/login",
                    body=payload,
                    headers={
                        "Content-Type": "application/json",
                        "Content-Length": str(len(payload)),
                        "X-Forwarded-Proto": "https",
                    },
                )
                r_proxy = conn3.getresponse()
                r_proxy.read()
                self.assertEqual(r_proxy.status, 200)
                self.assertIn("Secure", r_proxy.getheader("Set-Cookie", ""))
            finally:
                conn3.close()
                self.server.trust_proxy = False
        finally:
            self.server.stop()

        # SEC-011: kernel discovery file created with 0o600 permissions.
        with patch("infra.memory_config.get_memory_home", return_value=Path(self.tmp_dir)):
            disc = _write_kernel_discovery(9876, "tok", os.getpid())
        self.assertIsNotNone(disc)
        mode = disc.stat().st_mode & 0o777
        self.assertEqual(mode, 0o600)

    def test_sec016_gateway_ssrf_blocked_and_health_schema_cached(self) -> None:
        from infra_cloud.store import CloudStateStore

        cloud_db = Path(self.tmp_dir) / "cloud_state.db"
        store = CloudStateStore(cloud_db)
        store.create_customer("wave2d-agent", "w2d@example.com")
        store.create_deployment(
            deployment_id="dep-ssrf",
            customer_id="wave2d-agent",
            tenant_id="default",
            api_base="http://169.254.169.254/latest/meta-data",
        )
        self._grant_agent_admin()
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute(
                "INSERT OR IGNORE INTO roles (id, name, tenant_id, description) "
                "VALUES ('r-w2d-ops', 'ops:reader', 'default', '')"
            )
            conn.execute(
                "INSERT OR IGNORE INTO policies (role_id, resource, action) VALUES ('r-w2d-ops', 'ops', 'read')"
            )
            conn.execute(
                "INSERT OR IGNORE INTO role_bindings (principal_id, role_id, granted_at, granted_by) "
                "VALUES ('wave2d-agent', 'r-w2d-ops', datetime('now'), 'test')"
            )
            conn.commit()
        finally:
            conn.close()
        st_ssrf, data_ssrf = self._req("GET", "/gateway/dep-ssrf/api/v1/memories")
        self.assertEqual(st_ssrf, 400)
        self.assertIn("ssrf", json.dumps(data_ssrf).lower())

        # Health endpoint caches belief_assertions schema flags after first call.
        st1, _ = self._req("GET", "/health")
        self.assertEqual(st1, 200)
        self.assertTrue(bool(self.server._ba_schema_cache))
        st2, _ = self._req("GET", "/health")
        self.assertEqual(st2, 200)
        self.assertEqual(len(self.server._ba_schema_cache), 1)


if __name__ == "__main__":
    unittest.main()
