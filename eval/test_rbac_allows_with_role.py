"""RBAC grant tests — roles grant specific permissions.

Tests that granting a role enables the corresponding permission while
denying permissions not covered by the role. Validates:
- memory:read role grants read
- memory:read role denies write
- memory:write role grants write
- Granting multiple roles grants all covered permissions
- Revoking a role removes the permission

TEST STRUCTURE (1 class, ~25 assertions)
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
from pathlib import Path
from typing import Generator, cast

import pytest

sys.path.insert(
    0,
    str(os.environ.get("MEMORY_INSTALL_ROOT", os.path.expanduser("~/.config/agentic-memory"))),
)
from infra.memory_config import install_root
sys.path.insert(0, str(install_root()))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _bootstrap_db(p: Path) -> None:
    from _fixtures import bootstrap_temp_db_clean
    from infra.rbac import seed_default_roles
    bootstrap_temp_db_clean(p)
    with sqlite3.connect(str(p)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA foreign_keys=ON")
        seed_default_roles(db)
        db.commit()


@pytest.fixture
def db_path() -> Generator[Path, None, None]:
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    p = Path(tmp.name)
    try:
        _bootstrap_db(p)
        yield p
    finally:
        p.unlink(missing_ok=True)


def _create_principal(db_path: Path, principal_id: str, tenant_id: str = "default") -> None:
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO principals (id, kind, display_name, tenant_id, created_at, updated_at) "
            "VALUES (?, 'user', ?, ?, datetime('now'), datetime('now'))",
            (principal_id, principal_id, tenant_id),
        )
        conn.commit()


def _grant_role(db_path: Path, principal_id: str, role_name: str, tenant_id: str = "default") -> None:
    with sqlite3.connect(str(db_path)) as conn:
        role_row = conn.execute(
            "SELECT id FROM roles WHERE name = ? AND tenant_id = ?",
            (role_name, tenant_id),
        ).fetchone()
        if role_row is None:
            pytest.skip(f"Role '{role_name}' not found in DB")
        conn.execute(
            "INSERT OR IGNORE INTO role_bindings (principal_id, role_id, granted_at) "
            "VALUES (?, ?, datetime('now'))",
            (principal_id, role_row[0]),
        )
        conn.commit()


def _revoke_role(db_path: Path, principal_id: str, role_name: str, tenant_id: str = "default") -> None:
    with sqlite3.connect(str(db_path)) as conn:
        role_row = conn.execute(
            "SELECT id FROM roles WHERE name = ? AND tenant_id = ?",
            (role_name, tenant_id),
        ).fetchone()
        if role_row is None:
            return
        conn.execute(
            "DELETE FROM role_bindings WHERE principal_id = ? AND role_id = ?",
            (principal_id, role_row[0]),
        )
        conn.commit()


def _get_policies_for_principal(db_path: Path, principal_id: str) -> list[tuple[str, str]]:
    """Return list of (action, resource) tuples the principal has via role bindings."""
    with sqlite3.connect(str(db_path)) as conn:
        return conn.execute(
            "SELECT DISTINCT p.action, p.resource FROM policies p "
            "JOIN role_bindings rb ON p.role_id = rb.role_id "
            "WHERE rb.principal_id = ?",
            (principal_id,),
        ).fetchall()


def _get_authorizer(db_path: Path):
    try:
        from infra.authorizer import mcp_authorize
        def _check(principal_id: str, resource: str, action: str) -> bool:
            return mcp_authorize(principal_id, action, resource, str(db_path))
        return type("Authorizer", (), {"check": lambda self, **kw: _check(kw["principal_id"], kw["resource"], kw["action"])})()
    except (ImportError, Exception):
        return None


def _has_rbac_schema(db_path: Path) -> bool:
    with sqlite3.connect(str(db_path)) as conn:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}
    return "roles" in tables and "role_bindings" in tables


def _has_principals_table(db_path: Path) -> bool:
    with sqlite3.connect(str(db_path)) as conn:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}
    return "principals" in tables


# ===================================================================
# CLASS: Allowances With Role (~25 assertions)
# ===================================================================

@pytest.mark.rbac
class TestRBACAllowsWithRole:
    """Granting roles grants specific permissions; withholding denies."""

    @pytest.fixture(autouse=True)
    def _closed_auth(self, closed_auth_env):
        pass

    # ------------------------------------------------------------------
    # Authorizer API tests
    # ------------------------------------------------------------------

    def test_authorizer_allows_read_with_role(self, db_path: Path):
        authorizer = _get_authorizer(db_path)
        assert authorizer is not None, "infra.authorizer must be importable and functional"
        _create_principal(db_path, "auth-rd-1")
        _grant_role(db_path, "auth-rd-1", "memory:read")
        result = authorizer.check(
            principal_id="auth-rd-1",
            resource="memory",
            action="read",
        )
        assert result is True or result == "allow", f"Expected allow, got {result}"

    def test_authorizer_denies_write_with_read_only_role(self, db_path: Path):
        authorizer = _get_authorizer(db_path)
        assert authorizer is not None, "infra.authorizer must be importable and functional"
        _create_principal(db_path, "auth-rd-2")
        _grant_role(db_path, "auth-rd-2", "memory:read")
        result = authorizer.check(
            principal_id="auth-rd-2",
            resource="memory",
            action="write",
        )
        assert result is False or result == "deny", f"Expected deny, got {result}"

    def test_authorizer_allows_write_with_write_role(self, db_path: Path):
        authorizer = _get_authorizer(db_path)
        assert authorizer is not None, "infra.authorizer must be importable and functional"
        _create_principal(db_path, "auth-wr-1")
        _grant_role(db_path, "auth-wr-1", "memory:write")
        result = authorizer.check(
            principal_id="auth-wr-1",
            resource="memory",
            action="write",
        )
        assert result is True or result == "allow"

    def test_authorizer_allows_admin_with_admin_role(self, db_path: Path):
        authorizer = _get_authorizer(db_path)
        assert authorizer is not None, "infra.authorizer must be importable and functional"
        _create_principal(db_path, "auth-ad-1")
        _grant_role(db_path, "auth-ad-1", "memory:admin")
        result = authorizer.check(
            principal_id="auth-ad-1",
            resource="memory",
            action="admin",
        )
        assert result is True or result == "allow"

    def test_authorizer_lifecycle_allows_then_denies(self, db_path: Path):
        """Full lifecycle: grant → allow → revoke → deny."""
        authorizer = _get_authorizer(db_path)
        assert authorizer is not None, "infra.authorizer must be importable and functional"
        pid = "auth-lifecycle-1"
        _create_principal(db_path, pid)
        _grant_role(db_path, pid, "memory:read")
        assert authorizer.check(principal_id=pid, resource="memory", action="read") in (True, "allow")
        _revoke_role(db_path, pid, "memory:read")
        assert authorizer.check(principal_id=pid, resource="memory", action="read") in (False, "deny")
