"""Authorization hardening tests (GAPs 1, 4, 5).

Verifies:
  - mcp_authorize is FAIL-CLOSED by default (MEMORY_AUTH_MODE=closed) and
    only allows the legacy behavior when explicitly set to "open".
  - Tenant scoping: a principal may only act on its own tenant unless it
    holds a cross-tenant admin role.
  - The REST GDPR-erase handler resolves tenant_id from the authenticated
    principal and IGNORES any tenant_id supplied in the request body
    (no cross-tenant escalation via body injection).
"""

import sys
import tempfile
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from infra.db import open_db
from infra.migration_runner import run_migrations
from infra.rbac import Principal, seed_default_roles, grant_role
from infra import authorizer
from infra.api_server import APIRequestHandler


@pytest.fixture
def db():
    p = Path(tempfile.mktemp(suffix=".db"))
    with open_db(p, timeout=10) as conn:
        run_migrations(conn)
        seed_default_roles(conn)
        conn.commit()
    yield str(p)
    p.unlink(missing_ok=True)


def _insert_principal(conn, pid, tenant):
    conn.execute(
        "INSERT INTO principals (id, kind, tenant_id) VALUES (?, 'user', ?)",
        (pid, tenant),
    )


def test_fail_closed_denies_unauthenticated(db, monkeypatch):
    monkeypatch.setenv("MEMORY_AUTH_MODE", "closed")
    assert authorizer.mcp_authorize(None, "read", "memory", db_path=db) is False


def test_open_allows_unauthenticated(db, monkeypatch):
    monkeypatch.setenv("MEMORY_AUTH_MODE", "open")
    assert authorizer.mcp_authorize(None, "read", "memory", db_path=db) is True


def test_role_grant_allows(db, monkeypatch):
    monkeypatch.setenv("MEMORY_AUTH_MODE", "closed")
    with open_db(db, timeout=5) as conn:
        _insert_principal(conn, "acme-reader", "acme")
        grant_role(conn, "acme-reader", "role:memory:read:default")
    assert authorizer.mcp_authorize("acme-reader", "read", "memory", db_path=db) is True


def test_tenant_scope_denies_cross_tenant(db, monkeypatch):
    monkeypatch.setenv("MEMORY_AUTH_MODE", "closed")
    with open_db(db, timeout=5) as conn:
        _insert_principal(conn, "acme-writer", "acme")
        grant_role(conn, "acme-writer", "role:memory:write:default")
    # Same tenant -> allowed.
    assert (
        authorizer.mcp_authorize("acme-writer", "write", "memory", db_path=db, tenant_id="acme")
        is True
    )
    # Mismatched tenant, not a cross-tenant admin -> denied.
    assert (
        authorizer.mcp_authorize("acme-writer", "write", "memory", db_path=db, tenant_id="globex")
        is False
    )


def test_gdpr_erase_ignores_body_tenant(db, monkeypatch):
    """REST handler must derive tenant from the principal using real mcp_authorize & gdpr_erase."""
    monkeypatch.setenv("MEMORY_AUTH_MODE", "closed")
    with open_db(db, timeout=5) as conn:
        _insert_principal(conn, "acme-admin", "acme")
        _insert_principal(conn, "acme-reader", "acme")
        gdpr_role = conn.execute(
            "SELECT id FROM roles WHERE name = 'compliance:gdpr-erase-admin' LIMIT 1"
        ).fetchone()
        assert gdpr_role is not None, "compliance:gdpr-erase-admin role must exist"
        grant_role(conn, "acme-admin", gdpr_role[0])
        grant_role(conn, "acme-reader", "role:memory:read:default")
        conn.execute(
            "INSERT INTO memories (id, content, tenant_id, data_subject_sub) VALUES (?, ?, ?, ?)",
            ("acme-m1", "alice acme data", "acme", "x@y.com"),
        )
        conn.execute(
            "INSERT INTO memories (id, content, tenant_id, data_subject_sub) VALUES (?, ?, ?, ?)",
            ("globex-m1", "alice globex data", "globex", "x@y.com"),
        )
        conn.commit()

    from infra.api_gdpr import GdprMixin

    class FakeHandler(GdprMixin):
        def __init__(self, principal_id, tenant_id, req):
            self._principal = Principal(id=principal_id, kind="user", tenant_id=tenant_id)
            self._principal_id = principal_id
            self._tenant_id = tenant_id
            self.server = types.SimpleNamespace(
                db_path=db,
                bump_write_epoch=lambda *a, **kw: None,
            )
            self._req = req
            self.result = None

        def _read_json_body(self):
            return self._req

        def _write_json(self, data, status_code=200):
            self.result = (status_code, data)

        def _error(self, msg, code):
            self.result = (code, {"error": msg})

    # Unprivileged reader MUST be denied by real mcp_authorize (no mocks).
    h_reader = FakeHandler("acme-reader", "acme", {"data_subject_sub": "x@y.com", "confirm": True})
    APIRequestHandler._handle_gdpr_erase(h_reader)
    assert h_reader.result[0] == 403, f"expected 403 for unprivileged reader, got {h_reader.result}"

    # Wave 1 fail-closed contract: caller overriding tenant_id is rejected with 403.
    h_forge = FakeHandler(
        "acme-admin", "acme", {"data_subject_sub": "x@y.com", "tenant_id": "globex", "confirm": True}
    )
    APIRequestHandler._handle_gdpr_erase(h_forge)
    assert h_forge.result[0] == 403, f"expected 403 on tenant override, got {h_forge.result}"

    # Verify neither tenant was touched by denied requests.
    with open_db(db, timeout=5, write=False) as conn:
        assert conn.execute("SELECT COUNT(*) FROM memories WHERE tenant_id='acme'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM memories WHERE tenant_id='globex'").fetchone()[0] == 1

    # Omitting tenant_id erases strictly the authenticated principal's tenant.
    h_ok = FakeHandler("acme-admin", "acme", {"data_subject_sub": "x@y.com", "confirm": True})
    APIRequestHandler._handle_gdpr_erase(h_ok)
    assert h_ok.result[0] == 200, f"expected 200 for acme-admin erase, got {h_ok.result}"
    assert h_ok.result[1]["tenant_id"] == "acme"
    assert h_ok.result[1]["rows_deleted"]["memories"] == 1

    with open_db(db, timeout=5, write=False) as conn:
        assert conn.execute("SELECT COUNT(*) FROM memories WHERE tenant_id='acme'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM memories WHERE tenant_id='globex'").fetchone()[0] == 1


def test_live_api_server_closed_auth_401_and_403(db, monkeypatch):
    """Live ephemeral APIServer(auth_mode='closed', insecure_loopback=False) enforces 401/403."""
    import json
    import secrets
    import socket
    import urllib.error
    import urllib.request
    from infra.api_server import APIServer

    monkeypatch.setenv("MEMORY_AUTH_MODE", "closed")
    monkeypatch.setenv("MEMORY_API_RATE_LIMIT", "0")
    monkeypatch.setenv("MEMORY_DB_PATH", db)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    token = secrets.token_hex(24)
    server = APIServer(
        db_path=db,
        agent_id="unprivileged-probe",
        host="127.0.0.1",
        port=port,
        token=token,
        insecure_loopback=False,
        auth_mode="closed",
    )
    server.start()
    base = f"http://127.0.0.1:{port}"

    def _req(method: str, path: str, headers: dict | None = None, body: dict | None = None) -> int:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        hdrs = dict(headers or {})
        if body is not None:
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(base + path, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                resp.read()
                return resp.status
        except urllib.error.HTTPError as exc:
            exc.read()
            return exc.code

    try:
        # Positive pre-condition: server is live and serving health.
        assert _req("GET", "/healthz") == 200

        # No auth header -> 401.
        assert _req("GET", "/api/v1/memories") == 401

        # Wrong bearer token -> 401.
        assert _req("GET", "/api/v1/memories", {"Authorization": "Bearer wrong-token-000"}) == 401

        # Valid bearer token for unprivileged principal -> 403 on GDPR erase & cross-tenant header.
        auth_hdr = {"Authorization": f"Bearer {token}"}
        assert (
            _req(
                "POST",
                "/api/v1/compliance/gdpr/erase",
                auth_hdr,
                {"data_subject_sub": "x@y.com", "confirm": True},
            )
            == 403
        )
        assert _req("GET", "/api/v1/memories", {**auth_hdr, "X-Tenant-ID": "globex"}) == 403
    finally:
        server.stop()
