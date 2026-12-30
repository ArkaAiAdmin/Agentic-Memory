"""Tests for REST API surface — routing, authentication, and key endpoint behaviors."""

from __future__ import annotations

import os
import sys


sys.path.insert(0, os.path.expanduser("~/.config/agentic-memory"))


class TestAPIRouting:
    """Test that the API router dispatches to correct handlers."""

    def test_is_loopback_localhost(self):
        from infra.api_server import _is_loopback
        assert _is_loopback("localhost") is True

    def test_is_loopback_127(self):
        from infra.api_server import _is_loopback
        assert _is_loopback("127.0.0.1") is True

    def test_is_loopback_ipv6(self):
        from infra.api_server import _is_loopback
        assert _is_loopback("::1") is True

    def test_is_loopback_remote(self):
        from infra.api_server import _is_loopback
        assert _is_loopback("192.168.1.100") is False

    def test_memory_update_fields_defined(self):
        from infra.api_server import _MEMORY_UPDATE_FIELDS
        assert "content" in _MEMORY_UPDATE_FIELDS
        assert "category" in _MEMORY_UPDATE_FIELDS
        assert "tags" in _MEMORY_UPDATE_FIELDS
        assert "importance" in _MEMORY_UPDATE_FIELDS


class TestControlPlaneRouteContract:
    """Wave 4/5 REST v1 route-table contract and /api/v1/tools/call admin gating."""

    @classmethod
    def setup_class(cls):
        import secrets
        import tempfile
        from pathlib import Path
        from infra.api_server import APIServer
        from infra.db import open_db
        from infra.migration_runner import run_migrations
        from infra.rbac import seed_default_roles

        cls._tmp = tempfile.TemporaryDirectory(prefix="api_surface_w6_")
        cls._db_path = Path(cls._tmp.name) / "memory.db"
        with open_db(cls._db_path, timeout=10.0) as conn:
            run_migrations(conn)
            seed_default_roles(conn)
            conn.commit()
        cls._token = secrets.token_hex(24)
        cls._server = APIServer(
            db_path=cls._db_path,
            agent_id="surface-test-agent",
            host="127.0.0.1",
            port=0,
            token=cls._token,
            insecure_loopback=False,
            auth_mode="closed",
        )

    @classmethod
    def teardown_class(cls):
        from infra._lazy_imports import connection_pool

        try:
            connection_pool.close(str(cls._db_path))
        except Exception:
            pass
        cls._tmp.cleanup()

    def test_wave4_wave5_control_plane_get_routes_exist_and_require_auth(self):
        routes = (
            "/api/v1/auth/me",
            "/api/v1/observability/summary",
            "/api/v1/schema/tables",
            "/api/v1/memories/quality",
            "/api/v1/kg/facts",
            "/api/v1/kg/embeddings-2d",
            "/api/v1/compliance/gdpr/subjects",
            "/api/v1/compliance/drift",
            "/api/v1/compliance/policy-hash",
            "/api/v1/rbac/principals",
            "/api/v1/rbac/roles",
            "/api/v1/rbac/policies",
            "/api/v1/rbac/bindings",
            "/api/v1/rbac/matrix",
            "/api/v1/acl/rules",
            "/api/v1/audit/sinks",
            "/api/v1/audit/dead-letter",
            "/api/v1/audit/verify-chain",
            "/api/v1/operations/jobs",
            "/api/v1/operations/backups",
            "/api/v1/config",
        )
        for route in routes:
            # Unauthenticated MUST fail closed with 401.
            status_unauth, _ = self._server.handle_request_direct(
                "GET", route, headers={"Authorization": ""}
            )
            assert status_unauth == 401, f"GET {route} unauth expected 401, got {status_unauth}"

            # Authenticated request MUST be routed (never 404).
            status_auth, _ = self._server.handle_request_direct("GET", route)
            assert status_auth != 404, f"GET {route} returned 404 (route missing)"

    def test_wave4_wave5_mutating_routes_exist(self):
        for method, route, body in (
            ("POST", "/api/v1/memories/merge", {}),
            ("POST", "/api/v1/audit/dead-letter/replay", {}),
            ("POST", "/api/v1/operations/backups", {}),
            ("PATCH", "/api/v1/config/flags", {}),
        ):
            status_unauth, _ = self._server.handle_request_direct(
                method, route, body=body, headers={"Authorization": ""}
            )
            assert status_unauth == 401, f"{method} {route} unauth expected 401, got {status_unauth}"
            status_auth, _ = self._server.handle_request_direct(method, route, body=body)
            assert status_auth != 404, f"{method} {route} returned 404 (route missing)"

    def test_tools_call_blocks_shadow_admin_execution(self):
        import tool_registry
        from infra.api_server import _IDE_ADMIN_TOOL_ALLOWLIST

        blocked_admin_tools = sorted(
            (set(tool_registry.ADMIN_TOOLS) | set(tool_registry.DEPRECATED))
            - set(tool_registry.CORE_TOOLS)
            - set(_IDE_ADMIN_TOOL_ALLOWLIST)
        )
        assert blocked_admin_tools, "Expected non-allowlisted admin tools to test"

        # Probe representative sample (up to 10) plus explicit unknown tool.
        for tool_name in blocked_admin_tools[:10]:
            status, payload = self._server.handle_request_direct(
                "POST",
                "/api/v1/tools/call",
                body={"tool": tool_name, "arguments": {}},
            )
            assert status == 403, f"Expected 403 for shadow admin tool {tool_name}, got {status}: {payload}"
            assert "not permitted" in str(payload).lower(), f"Unexpected error body for {tool_name}: {payload}"

        status_unknown, _ = self._server.handle_request_direct(
            "POST",
            "/api/v1/tools/call",
            body={"tool": "memory_does_not_exist_w6", "arguments": {}},
        )
        assert status_unknown == 404, f"Expected 404 for unknown tool, got {status_unknown}"


