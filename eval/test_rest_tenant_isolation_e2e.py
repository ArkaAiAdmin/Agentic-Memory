"""End-to-end REST API tenant isolation tests — real HTTP, no in-process shortcuts.

Proves that 'REST caller A cannot read tenant-B's notes' by starting a
real APIServer on an ephemeral port and issuing genuine HTTP requests
authenticated with principal-bound JWTs (Phase 1 hardened tenant contract).

Also verifies that neither the process ``MEMORY_AGENT_ID`` environment
variable nor a spoofed ``X-Tenant-ID`` header can switch a caller's
bound tenant.
"""

from __future__ import annotations

import json
import os
import socket as _socket
import sqlite3
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Tuple

INSTALL_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(INSTALL_DIR))

from eval._fixtures import bootstrap_temp_db_clean
from infra.api_server import APIServer


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _get_free_port() -> int:
    s = _socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _wait_for_server(host: str, port: int, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            s = _socket.create_connection((host, port), timeout=0.5)
            s.close()
            return
        except (OSError, ConnectionRefusedError):
            time.sleep(0.05)
    raise RuntimeError(f"Server {host}:{port} did not start within {timeout}s")


def _insert_note(
    db_path: Path,
    note_id: str,
    content: str,
    category: str = "lessons",
    tenant_id: str = "default",
    source_file: str = "",
) -> None:
    """Insert a note directly via SQL for a specific tenant."""
    if not source_file:
        if tenant_id and tenant_id != "default":
            source_file = f"agents/{tenant_id}/{category}/{note_id.split('/')[-1]}"
        else:
            source_file = f"{category}/{note_id.split('/')[-1]}"
    now = time.time()
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO memories "
            "(id, source_file, content, category, tags, created_at, "
            "updated_at, observed_at, importance, metadata, tenant_id) "
            "VALUES (?, ?, ?, ?, '[]', ?, ?, ?, 3, '{}', ?)",
            (note_id, source_file, content, category, now, now, now, tenant_id),
        )
        conn.commit()


def _seed_rbac(db_path: Path) -> None:
    """Seed RBAC roles, tenant-bound principals, and an unauthorized principal."""
    from infra.rbac import seed_default_roles, grant_role

    with sqlite3.connect(str(db_path)) as conn:
        seed_default_roles(conn, tenant_id="default")
        for agent_id in ("agent-a", "agent-b", "default"):
            conn.execute(
                "INSERT OR IGNORE INTO principals (id, kind, tenant_id, display_name) "
                "VALUES (?, 'agent', ?, ?)",
                (agent_id, agent_id, agent_id),
            )
            conn.execute(
                "INSERT OR IGNORE INTO principal_identities "
                "(principal_id, provider, external_sub, tenant_id, created_at) "
                "VALUES (?, 'oidc', ?, ?, datetime('now'))",
                (agent_id, f"sub-{agent_id}", agent_id),
            )
            for role_name in ("memory:read", "memory:write", "memory:delete"):
                row = conn.execute(
                    "SELECT id FROM roles WHERE name=? AND tenant_id='default'",
                    (role_name,),
                ).fetchone()
                if row is not None:
                    grant_role(conn, agent_id, row[0])
        conn.execute(
            "INSERT OR IGNORE INTO principals (id, kind, tenant_id, display_name) "
            "VALUES ('unauthorized-agent', 'agent', 'agent-a', 'unauthorized-agent')"
        )
        conn.commit()


def _mint_principal_jwt(db_path: Path, principal_id: str) -> str:
    """Sign a compact JWT bound to ``principal_id`` via dashboard_principal auth."""
    from infra.authlib_sso import sign_token

    with sqlite3.connect(str(db_path)) as conn:
        tok, _kid = sign_token(
            conn,
            {
                "sub": principal_id,
                "provider": "dashboard",
                "auth_kind": "dashboard_principal",
            },
            expires_in=3600,
        )
        return tok


# ---------------------------------------------------------------------------
# Test class
# ---------------------------------------------------------------------------

class TestRESTTenantIsolationE2E(unittest.TestCase):
    """Real HTTP tenant isolation tests against a live APIServer."""

    @classmethod
    def setUpClass(cls):
        cls.tmp_dir = tempfile.mkdtemp(prefix="rest_tenant_e2e_")
        cls.db_path = Path(cls.tmp_dir) / "memory.db"
        bootstrap_temp_db_clean(cls.db_path)
        _seed_rbac(cls.db_path)

        # Insert notes for two tenants + default
        _insert_note(cls.db_path, "lessons/a-secret",
                     "Agent A top-secret recipe", tenant_id="agent-a")
        _insert_note(cls.db_path, "lessons/a-plan",
                     "Agent A quarterly plan", tenant_id="agent-a")
        _insert_note(cls.db_path, "lessons/b-secret",
                     "Agent B confidential memo", tenant_id="agent-b")
        _insert_note(cls.db_path, "lessons/b-plan",
                     "Agent B project roadmap", tenant_id="agent-b")
        _insert_note(cls.db_path, "lessons/shared",
                     "Shared team knowledge", tenant_id="default")

        cls.port = _get_free_port()
        cls.host = "127.0.0.1"
        cls.token = "test-tenant-isolation-token-0123456789abcdef"
        cls.token_a = _mint_principal_jwt(cls.db_path, "agent-a")
        cls.token_b = _mint_principal_jwt(cls.db_path, "agent-b")
        cls.token_unauth = _mint_principal_jwt(cls.db_path, "unauthorized-agent")
        cls.server = APIServer(
            db_path=cls.db_path,
            agent_id="test-tenant-server",
            host=cls.host,
            port=cls.port,
            token=cls.token,
            auth_mode="closed",
        )
        cls.server.start()
        _wait_for_server(cls.host, cls.port)
        cls.server_url = f"http://{cls.host}:{cls.port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()
        import shutil
        shutil.rmtree(cls.tmp_dir, ignore_errors=True)

    # -- helpers -----------------------------------------------------------

    def _http(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        token: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> Tuple[int, dict]:
        """Issue a real HTTP request and return (status_code, parsed_json)."""
        url = f"{self.server_url}{path}"
        data = json.dumps(body).encode("utf-8") if body else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        req.add_header(
            "Authorization",
            f"Bearer {token if token is not None else self.token}",
        )
        if headers:
            for k, v in headers.items():
                req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=60.0) as res:
                return res.status, json.loads(res.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                err_data = json.loads(e.read().decode("utf-8"))
            except Exception:
                err_data = {"error": e.reason}
            return e.code, err_data

    # -- tests -------------------------------------------------------------

    def test_list_returns_only_own_tenant(self):
        """GET /api/v1/memories must return only the authenticated principal's tenant notes."""
        status, data = self._http("GET", "/api/v1/memories?limit=50", token=self.token_a)
        self.assertEqual(status, 200)
        notes = data.get("memories", [])
        ids = [n["id"] for n in notes]
        self.assertIn("lessons/a-secret", ids)
        self.assertIn("lessons/a-plan", ids)
        self.assertNotIn("lessons/b-secret", ids)
        self.assertNotIn("lessons/b-plan", ids)
        self.assertNotIn("lessons/shared", ids)

    def test_list_as_b_excludes_a(self):
        """GET /api/v1/memories for agent-b must exclude agent-a and default notes."""
        status, data = self._http("GET", "/api/v1/memories?limit=50", token=self.token_b)
        self.assertEqual(status, 200)
        notes = data.get("memories", [])
        ids = [n["id"] for n in notes]
        self.assertIn("lessons/b-secret", ids)
        self.assertIn("lessons/b-plan", ids)
        self.assertNotIn("lessons/a-secret", ids)
        self.assertNotIn("lessons/a-plan", ids)
        self.assertNotIn("lessons/shared", ids)

    def test_memory_agent_id_does_not_spoof_tenant(self):
        """MEMORY_AGENT_ID and spoofed X-Tenant-ID must NEVER switch bound tenant."""
        prev = os.environ.get("MEMORY_AGENT_ID")
        os.environ["MEMORY_AGENT_ID"] = "agent-b"
        try:
            # 1. Static legacy token remains bound to 'default', not MEMORY_AGENT_ID.
            status, data = self._http("GET", "/api/v1/memories?limit=50", token=self.token)
            self.assertEqual(status, 200)
            static_ids = [n["id"] for n in data.get("memories", [])]
            self.assertIn("lessons/shared", static_ids)
            self.assertNotIn("lessons/b-secret", static_ids)
            self.assertNotIn("lessons/a-secret", static_ids)

            # 2. Principal JWT for agent-a ignores MEMORY_AGENT_ID='agent-b'.
            status_a, data_a = self._http("GET", "/api/v1/memories?limit=50", token=self.token_a)
            self.assertEqual(status_a, 200)
            ids_a = [n["id"] for n in data_a.get("memories", [])]
            self.assertIn("lessons/a-secret", ids_a)
            self.assertNotIn("lessons/b-secret", ids_a)

            # 3. Spoofed X-Tenant-ID header is rejected with 403.
            spoof_status, _ = self._http(
                "GET",
                "/api/v1/memories?limit=50",
                token=self.token_a,
                headers={"X-Tenant-ID": "agent-b"},
            )
            self.assertEqual(spoof_status, 403)
        finally:
            if prev is None:
                os.environ.pop("MEMORY_AGENT_ID", None)
            else:
                os.environ["MEMORY_AGENT_ID"] = prev

    def test_search_does_not_leak(self):
        """POST /api/v1/memories/search must not return cross-tenant results."""
        status, data = self._http(
            "POST",
            "/api/v1/memories/search",
            body={"query": "secret", "limit": 20},
            token=self.token_a,
        )
        self.assertEqual(status, 200)
        results = data.get("results", [])
        contents = [r.get("content", "") for r in results]
        ids = [r.get("id", "") for r in results]
        self.assertFalse(
            any("Agent B" in c for c in contents),
            f"Found agent-b content leaked into results: {contents}",
        )
        self.assertNotIn("lessons/b-secret", ids)

    def test_search_as_b_excludes_a(self):
        """POST /api/v1/memories/search for agent-b must exclude agent-a."""
        status, data = self._http(
            "POST",
            "/api/v1/memories/search",
            body={"query": "plan", "limit": 20},
            token=self.token_b,
        )
        self.assertEqual(status, 200)
        results = data.get("results", [])
        contents = [r.get("content", "") for r in results]
        self.assertFalse(
            any("Agent A" in c for c in contents),
            f"Found agent-a content leaked into agent-b search: {contents}",
        )

    def test_get_cross_tenant_note(self):
        """GET /api/v1/memories/<id> returns own-tenant notes and 404s cross-tenant notes."""
        own_status, own_data = self._http(
            "GET", "/api/v1/memories/lessons/a-secret", token=self.token_a
        )
        self.assertEqual(own_status, 200, f"Expected 200 for own-tenant GET, got {own_status}: {own_data}")
        self.assertEqual(own_data.get("id"), "lessons/a-secret")

        cross_status, _ = self._http(
            "GET", "/api/v1/memories/lessons/b-secret", token=self.token_a
        )
        self.assertIn(
            cross_status,
            (403, 404, 410),
            f"Expected 403/404/410 for cross-tenant GET, got {cross_status}",
        )

    def test_delete_cross_tenant_fails(self):
        """DELETE /api/v1/memories/<id> for a cross-tenant note must fail."""
        status, data = self._http(
            "DELETE", "/api/v1/memories/lessons/b-secret", token=self.token_a
        )
        self.assertIn(
            status,
            (404, 403),
            f"Cross-tenant delete should fail with 403/404, got status={status}, data={data}",
        )
        with sqlite3.connect(str(self.db_path)) as conn:
            row = conn.execute(
                "SELECT deleted_at FROM memories WHERE id = ?",
                ("lessons/b-secret",),
            ).fetchone()
        self.assertIsNotNone(row, "Agent-b note should still exist after failed cross-tenant delete")
        self.assertIsNone(row[0], "Agent-b note should not be soft-deleted")

    def test_delete_blocked_by_rbac(self):
        """DELETE /api/v1/memories/<id> is denied for a principal without delete role."""
        status, _data = self._http(
            "DELETE", "/api/v1/memories/lessons/a-secret", token=self.token_unauth
        )
        self.assertEqual(
            status,
            403,
            f"Delete should be blocked by RBAC with 403, got status={status}",
        )
        with sqlite3.connect(str(self.db_path)) as conn:
            row = conn.execute(
                "SELECT deleted_at FROM memories WHERE id = ?",
                ("lessons/a-secret",),
            ).fetchone()
        self.assertIsNotNone(row, "Note should still exist after blocked delete")
        self.assertIsNone(row[0], "Note should not be soft-deleted")

    def test_stats_includes_only_own_tenant(self):
        """GET /api/v1/memories/stats must count only the authenticated tenant's rows."""
        status, data = self._http("GET", "/api/v1/memories/stats", token=self.token_a)
        self.assertEqual(status, 200)
        self.assertIn("memories", data)
        self.assertIsInstance(data["memories"], int)
        self.assertEqual(data["memories"], 2)

    def test_unauthenticated_request_rejected(self):
        """Requests without a valid token must be rejected."""
        status, _ = self._http("GET", "/api/v1/memories", token="bad-token")
        self.assertIn(status, (401, 403))

    def test_health_endpoint_returns_server_info(self):
        """GET /health must return 200 with liveness status."""
        status, data = self._http("GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(data["status"], "healthy")
        # SEC (LOW-2): unauth /health must not leak agent identity
        self.assertNotIn("agent_id", data)


if __name__ == "__main__":
    unittest.main()
