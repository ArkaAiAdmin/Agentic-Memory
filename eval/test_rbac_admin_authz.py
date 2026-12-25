#!/usr/bin/env python3
"""CHANGE 4 — RBAC admin endpoints must enforce authorization.

The mutating RBAC/ACL handlers now call ``APIServer._require_rbac_admin``,
which denies non-admin principals (403) and admits principals holding the
memory/ops super-admin role.

This test verifies the GATE wiring directly (the CHANGE 4 deliverable) by
driving the handlers with a faked request object and a controlled
``mcp_authorize`` result, so it does not depend on the RBAC engine's
DB-resolution plumbing.

Run:
    ~/.config/agentic-memory/venv/bin/python -m unittest eval.test_rbac_admin_authz -v
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

INSTALL_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(INSTALL_DIR))

from infra.api_server import APIRequestHandler


class _FakeHandler:
    """Minimal stand-in for the APIServer request handler surface used by
    ``_require_rbac_admin`` and the RBAC mutating handlers."""

    # Pull in the real gate and authorization implementations under test.
    _require_rbac_admin = APIRequestHandler._require_rbac_admin
    _authorize = APIRequestHandler._authorize
    _effective_auth_mode = APIRequestHandler._effective_auth_mode
    _resolve_tenant_id = APIRequestHandler._resolve_tenant_id

    def __init__(self, principal_id, tenant_id="default", db_path=None, auth_mode=None):
        self._principal_id = principal_id
        self._principal = type("_Principal", (), {"id": principal_id, "tenant_id": tenant_id})()
        self._tenant_id = tenant_id
        self._status = None
        self._body = None
        self.server = type(
            "_Server",
            (),
            {"db_path": db_path or Path("/tmp/none.db"), "auth_mode": auth_mode},
        )()

    def _error(self, msg, code):
        self._status = code
        self._body = msg
        return False

    def _write_json(self, obj, code=200):
        self._status = code
        self._body = obj
        return True


class TestRBACAdminAuthzGate(unittest.TestCase):
    def _make_handler(self, principal_id, authorize_result, tenant_id="default"):
        h = _FakeHandler(principal_id, tenant_id=tenant_id)
        # Ensure _authorize delegates to mcp_authorize under closed mode and
        # assert the real _authorize contract forwards principal/tenant/db.
        env_patcher = mock.patch.dict("os.environ", {"MEMORY_AUTH_MODE": "closed"})
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        patcher = mock.patch(
            "infra.authorizer.mcp_authorize",
            return_value=authorize_result,
        )
        self._mock_authz = patcher.start()
        self.addCleanup(patcher.stop)
        return h

    def test_non_admin_is_forbidden(self):
        h = self._make_handler("nonadmin", authorize_result=False, tenant_id="tenant-a")
        ok = h._require_rbac_admin()
        self.assertFalse(ok)
        self.assertEqual(h._status, 403)
        self.assertEqual(self._mock_authz.call_count, 2)
        for call in self._mock_authz.call_args_list:
            self.assertEqual(call.kwargs["principal_id"], "nonadmin")
            self.assertEqual(call.kwargs["tenant_id"], "tenant-a")

    def test_admin_is_allowed(self):
        h = self._make_handler("admin", authorize_result=True, tenant_id="tenant-a")
        ok = h._require_rbac_admin()
        self.assertTrue(ok)
        self.assertIsNone(h._status)
        self._mock_authz.assert_called_once()
        self.assertEqual(self._mock_authz.call_args.kwargs["principal_id"], "admin")
        self.assertEqual(self._mock_authz.call_args.kwargs["tenant_id"], "tenant-a")

    def test_unavailable_authorizer_fails_closed(self):
        h = _FakeHandler("anyone")
        env_patcher = mock.patch.dict("os.environ", {"MEMORY_AUTH_MODE": "closed"})
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        patcher = mock.patch(
            "infra.authorizer.mcp_authorize",
            side_effect=ImportError("authorizer missing"),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        ok = h._require_rbac_admin()
        self.assertFalse(ok)
        self.assertEqual(h._status, 403)


if __name__ == "__main__":
    unittest.main()
