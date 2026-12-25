"""Tests for Lane 1A: closed-mode auto-register guard, RBAC CLI, and journal auth parity.

All tests operate strictly against isolated ``tmp_path`` SQLite DBs initialized
with the real migrations (never touching live ``memory.db``).
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import agent_context
from infra.db import open_db
from infra.migration_runner import run_migrations
from infra.rbac_cli import (
    RBACCLIError,
    auth_main,
    bootstrap_local_principal,
    create_principal,
    grant_roles,
    list_principals_detailed,
    prune_principal,
    revoke_roles,
)
from infra.write_journal import _clear_local_conns, get_entry_by_note_id
from save.journal import save_memory_journal
from save.pipeline import SaveRequest


def _make_migrated_db(mem_dir: Path) -> Path:
    """Create an isolated memory.db initialized via real numbered migrations."""
    mem_dir.mkdir(parents=True, exist_ok=True)
    db_path = mem_dir / "memory.db"
    with open_db(db_path, timeout=10.0, write=True) as conn:
        run_migrations(conn)
        conn.commit()
    return db_path


def _audit_rows(db_path: Path, principal_id: str) -> list[tuple[str, str, str]]:
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT role_id, action, performed_by FROM principal_roles_audit "
            "WHERE principal_id = ? ORDER BY id",
            (principal_id,),
        ).fetchall()
        return [(str(r[0]), str(r[1]), str(r[2] or "")) for r in rows]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 1. agent_context._auto_register_rbac_principal guards
# ---------------------------------------------------------------------------


class TestAutoRegisterGuard:
    def test_blocked_in_closed_mode_default(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        db = _make_migrated_db(tmp_path / "closed_default")
        monkeypatch.delenv("MEMORY_AUTH_MODE", raising=False)
        monkeypatch.delenv("MEMORY_ALLOW_AUTO_REGISTER_PRINCIPAL", raising=False)

        agent_context._auto_register_rbac_principal("Ghost-Agent", "Ghost", db_path=db)

        conn = sqlite3.connect(str(db))
        try:
            row = conn.execute("SELECT id FROM principals WHERE id = 'ghost-agent'").fetchone()
            assert row is None
        finally:
            conn.close()
        assert _audit_rows(db, "ghost-agent") == []

    def test_blocked_in_explicit_closed_mode_even_with_allow_flag(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        db = _make_migrated_db(tmp_path / "closed_explicit")
        monkeypatch.setenv("MEMORY_AUTH_MODE", "closed")
        monkeypatch.setenv("MEMORY_ALLOW_AUTO_REGISTER_PRINCIPAL", "1")

        agent_context._auto_register_rbac_principal("Sneaky", "Sneaky", db_path=db)

        conn = sqlite3.connect(str(db))
        try:
            assert conn.execute("SELECT id FROM principals WHERE id = 'sneaky'").fetchone() is None
            assert (
                conn.execute("SELECT 1 FROM role_bindings WHERE principal_id = 'sneaky'").fetchone()
                is None
            )
        finally:
            conn.close()

    def test_open_mode_auto_registers_with_audit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        db = _make_migrated_db(tmp_path / "open_mode")
        monkeypatch.setenv("MEMORY_AUTH_MODE", "open")

        agent_context._auto_register_rbac_principal("Open-Agent", "Open Agent", db_path=db)

        conn = sqlite3.connect(str(db))
        try:
            p = conn.execute(
                "SELECT id, kind, tenant_id FROM principals WHERE id = 'open-agent'"
            ).fetchone()
            assert p == ("open-agent", "agent", "default")
            bound = {
                r[0]
                for r in conn.execute(
                    "SELECT role_id FROM role_bindings WHERE principal_id = 'open-agent'"
                ).fetchall()
            }
            assert bound == {"role_memory_read", "role_memory_write", "role_memory_delete"}
        finally:
            conn.close()

        audit = _audit_rows(db, "open-agent")
        assert {(r, a, by) for r, a, by in audit} == {
            ("role_memory_read", "grant", "auto-register"),
            ("role_memory_write", "grant", "auto-register"),
            ("role_memory_delete", "grant", "auto-register"),
        }

    def test_non_open_modes_always_blocked_even_with_allow_flag(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        db = _make_migrated_db(tmp_path / "non_open_modes")
        monkeypatch.setenv("MEMORY_ALLOW_AUTO_REGISTER_PRINCIPAL", "1")
        for mode in ("", "strict", "custom", "closed"):
            monkeypatch.setenv("MEMORY_AUTH_MODE", mode)
            pid = f"blocked-{mode or 'empty'}"
            agent_context._auto_register_rbac_principal(pid, pid, db_path=db)

        conn = sqlite3.connect(str(db))
        try:
            for mode in ("", "strict", "custom", "closed"):
                pid = f"blocked-{mode or 'empty'}"
                assert (
                    conn.execute("SELECT id FROM principals WHERE id = ?", (pid,)).fetchone()
                    is None
                )
        finally:
            conn.close()

    def test_prod_db_path_guard_blocks_under_pytest(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("PYTEST_CURRENT_TEST", "eval/test_rbac_cli_and_closed_auth.py::probe")
        monkeypatch.delenv("MEMORY_ALLOW_PROD_DB_WRITE", raising=False)
        app_support_db = (
            Path.home() / "Library" / "Application Support" / "AgenticMemory" / "data" / "memory.db"
        )
        app_support_mem_db = (
            Path.home() / "Library" / "Application Support" / "AgenticMemory" / "memory" / "memory.db"
        )
        repo_link_db = _REPO_ROOT / "memory" / "memory.db"
        assert agent_context._is_protected_prod_db_path(app_support_db) is True
        assert agent_context._is_protected_prod_db_path(app_support_mem_db) is True
        assert agent_context._is_protected_prod_db_path(repo_link_db) is True
        assert agent_context._skip_prod_write_in_pytest(app_support_db) is True
        assert agent_context._skip_prod_write_in_pytest(repo_link_db) is True

        # Still blocks under pytest even if PYTEST_CURRENT_TEST is unset (import/collection time)
        monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
        assert "pytest" in sys.modules
        assert agent_context._skip_prod_write_in_pytest(app_support_db) is True

        # Auto-register must short-circuit without calling sqlite3.connect
        monkeypatch.setenv("MEMORY_AUTH_MODE", "open")
        monkeypatch.setattr(
            sqlite3,
            "connect",
            lambda *a, **kw: (_ for _ in ()).throw(AssertionError("must not open prod DB")),
        )
        agent_context._auto_register_rbac_principal("Leaked-Test", "Leaked", db_path=repo_link_db)

        # Unified opt-in env var allows it explicitly
        monkeypatch.setenv("MEMORY_ALLOW_PROD_DB_WRITE", "1")
        assert agent_context._skip_prod_write_in_pytest(app_support_db) is False


# ---------------------------------------------------------------------------
# 2. infra/rbac_cli.py
# ---------------------------------------------------------------------------


class TestRBACCLI:
    def test_bootstrap_local_and_idempotency(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        db = _make_migrated_db(tmp_path / "cli_boot")

        rc = auth_main(
            [
                "bootstrap-local",
                "Antigravity",
                "--tenant",
                "default",
                "--ops-read",
                "--db",
                str(db),
                "--json",
            ]
        )
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["principal_id"] == "antigravity"
        assert payload["created"] is True
        assert payload["tenant_id"] == "default"
        assert set(payload["roles"]) == {
            "role_memory_read",
            "role_memory_write",
            "role_memory_delete",
            "role_ops_read",
        }
        audit_first = _audit_rows(db, "antigravity")
        assert len(audit_first) == 4
        assert all(a == "grant" and by == "cli:bootstrap-local" for _, a, by in audit_first)

        # Second run is idempotent — no duplicate grants or audit entries
        rc2 = auth_main(
            [
                "--db",
                str(db),
                "--json",
                "bootstrap-local",
                "antigravity",
                "--tenant",
                "default",
                "--ops-read",
            ]
        )
        assert rc2 == 0
        payload2 = json.loads(capsys.readouterr().out)
        assert payload2["created"] is False
        assert payload2["granted_roles"] == []
        assert len(_audit_rows(db, "antigravity")) == 4

    def test_list_and_alias(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        db = _make_migrated_db(tmp_path / "cli_list")
        bootstrap_local_principal("antigravity", tenant_id="default", ops_read=False, db_path=db)

        rc = auth_main(["list", "--db", str(db), "--json"])
        assert rc == 0
        data = json.loads(capsys.readouterr().out)
        by_id = {p["principal_id"]: p for p in data["principals"]}
        assert "default" in by_id
        assert "antigravity" in by_id
        ag = by_id["antigravity"]
        assert ag["kind"] == "agent"
        assert ag["tenant_id"] == "default"
        assert ag["granted_by"] == "cli:bootstrap-local"
        assert set(ag["roles"]) == {"role_memory_read", "role_memory_write", "role_memory_delete"}

        rc_alias = auth_main(["list-principals", "--db", str(db)])
        assert rc_alias == 0
        table_out = capsys.readouterr().out
        assert "antigravity" in table_out
        assert "cli:bootstrap-local" in table_out

    def test_create_idempotent_and_conflict(self, tmp_path: Path):
        db = _make_migrated_db(tmp_path / "cli_create")
        r1 = create_principal("svc-alpha", kind="service", tenant_id="acme", db_path=db)
        assert r1["created"] is True
        r2 = create_principal("svc-alpha", kind="service", tenant_id="acme", db_path=db)
        assert r2["created"] is False
        assert r2["status"] == "exists"

        with pytest.raises(RBACCLIError, match="already exists"):
            create_principal("svc-alpha", kind="agent", tenant_id="acme", db_path=db)
        with pytest.raises(RBACCLIError, match="already exists"):
            create_principal("svc-alpha", kind="service", tenant_id="other", db_path=db)

    def test_grant_revoke_and_prune_with_audit(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        db = _make_migrated_db(tmp_path / "cli_lifecycle")
        create_principal("worker-1", kind="agent", tenant_id="default", db_path=db)

        g = grant_roles(
            "worker-1",
            ["role_memory_read", "ops:read"],
            granted_by="operator-cli",
            db_path=db,
        )
        assert set(g["granted_roles"]) == {"role_memory_read", "role_ops_read"}

        rev = revoke_roles("worker-1", ["role_ops_read"], granted_by="operator-cli", db_path=db)
        assert rev["revoked_roles"] == ["role_ops_read"]
        assert rev["roles"] == ["role_memory_read"]

        # Prune revokes remaining role binding (audited) and deletes principal
        pr = prune_principal("worker-1", granted_by="operator-cleanup", db_path=db)
        assert pr["deleted"] is True
        assert pr["revoked_roles"] == ["role_memory_read"]

        ids = {p["principal_id"] for p in list_principals_detailed(db_path=db)}
        assert "worker-1" not in ids

        audit = _audit_rows(db, "worker-1")
        assert audit == [
            ("role_memory_read", "grant", "operator-cli"),
            ("role_ops_read", "grant", "operator-cli"),
            ("role_ops_read", "revoke", "operator-cli"),
            ("role_memory_read", "revoke", "operator-cleanup"),
        ]

        # Reject revoke without --role or --all
        assert auth_main(["revoke", "default", "--db", str(db)]) == 1
        assert "Specify at least one" in capsys.readouterr().err

    def test_prune_default_refused_without_force(self, tmp_path: Path):
        db = _make_migrated_db(tmp_path / "cli_default_guard")

        assert auth_main(["prune-principal", "default", "--db", str(db)]) == 1
        ids = {p["principal_id"] for p in list_principals_detailed(db_path=db)}
        assert "default" in ids

        res = prune_principal("default", force=True, db_path=db)
        assert res["deleted"] is True
        ids_after = {p["principal_id"] for p in list_principals_detailed(db_path=db)}
        assert "default" not in ids_after

    def test_validation_and_module_entrypoint(self, tmp_path: Path):
        db = _make_migrated_db(tmp_path / "cli_module")
        assert auth_main(["create", "bad id!", "--db", str(db)]) == 1
        assert auth_main(["list", "--db", str(tmp_path / "missing.db")]) == 1

        proc = subprocess.run(
            [sys.executable, "-m", "infra.rbac_cli", "list", "--db", str(db), "--json"],
            cwd=str(_REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert proc.returncode == 0, proc.stderr
        parsed = json.loads(proc.stdout)
        assert any(p["principal_id"] == "default" for p in parsed["principals"])

    def test_prune_removes_acl_overrides_and_identities_atomically(self, tmp_path: Path):
        db = _make_migrated_db(tmp_path / "cli_prune_full")
        create_principal("ghost", kind="user", tenant_id="default", db_path=db)
        grant_roles("ghost", ["role_memory_read"], granted_by="op", db_path=db)

        conn = sqlite3.connect(str(db))
        try:
            conn.execute(
                "INSERT INTO acl_overrides (principal_id, resource_id, action, effect, granted_by) "
                "VALUES ('ghost', 'memory', 'write', 'allow', 'op')"
            )
            conn.execute(
                "INSERT INTO principal_identities (principal_id, provider, external_sub, tenant_id) "
                "VALUES ('ghost', 'okta', 'ghost@example.com', 'default')"
            )
            conn.commit()
        finally:
            conn.close()

        pr = prune_principal("ghost", granted_by="cleanup", db_path=db)
        assert pr["deleted"] is True
        assert pr["revoked_roles"] == ["role_memory_read"]

        from infra.rbac import check_permission

        conn = sqlite3.connect(str(db))
        try:
            assert check_permission(conn, "ghost", "memory", "write") is False
            assert (
                conn.execute("SELECT COUNT(*) FROM acl_overrides WHERE principal_id = 'ghost'").fetchone()[0]
                == 0
            )
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM principal_identities WHERE principal_id = 'ghost'"
                ).fetchone()[0]
                == 0
            )
            assert (
                conn.execute("SELECT COUNT(*) FROM principals WHERE id = 'ghost'").fetchone()[0] == 0
            )
        finally:
            conn.close()

    def test_prune_rolls_back_on_delete_failure(self, tmp_path: Path):
        db = _make_migrated_db(tmp_path / "cli_prune_rollback")
        create_principal("guarded", kind="agent", tenant_id="default", db_path=db)
        grant_roles("guarded", ["role_memory_read"], granted_by="op", db_path=db)

        conn = sqlite3.connect(str(db))
        try:
            conn.execute(
                "CREATE TRIGGER block_guarded_delete BEFORE DELETE ON principals "
                "WHEN OLD.id = 'guarded' BEGIN SELECT RAISE(ABORT, 'blocked'); END;"
            )
            conn.commit()
        finally:
            conn.close()

        with pytest.raises(sqlite3.IntegrityError):
            prune_principal("guarded", granted_by="cleanup", db_path=db)

        # No partial commit: role binding and audit must be unchanged
        conn = sqlite3.connect(str(db))
        try:
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM role_bindings WHERE principal_id = 'guarded'"
                ).fetchone()[0]
                == 1
            )
            assert _audit_rows(db, "guarded") == [("role_memory_read", "grant", "op")]
        finally:
            conn.close()

    def test_grant_revoke_skip_noop_audit_and_scope_to_principal_tenant(self, tmp_path: Path):
        db = _make_migrated_db(tmp_path / "cli_tenant_roles")
        conn = sqlite3.connect(str(db))
        try:
            conn.execute(
                "INSERT INTO roles (id, name, tenant_id, description) "
                "VALUES ('role_acme_custom', 'custom:role', 'acme', 'Acme custom')"
            )
            conn.execute(
                "INSERT INTO roles (id, name, tenant_id, description) "
                "VALUES ('role_other_custom', 'other:role', 'other', 'Other custom')"
            )
            conn.commit()
        finally:
            conn.close()

        create_principal("acme-bot", kind="agent", tenant_id="acme", db_path=db)

        # Mismatched --tenant rejected
        with pytest.raises(RBACCLIError, match="belongs to tenant 'acme'"):
            grant_roles("acme-bot", ["custom:role"], tenant_id="default", db_path=db)

        # Cross-tenant role ID rejected
        with pytest.raises(RBACCLIError, match="belongs to tenant 'other'"):
            grant_roles("acme-bot", ["role_other_custom"], db_path=db)

        # Grant resolves principal's tenant automatically
        g1 = grant_roles("acme-bot", ["custom:role"], granted_by="op", db_path=db)
        assert g1["tenant_id"] == "acme"
        assert g1["granted_roles"] == ["role_acme_custom"]

        # Duplicate grant is skipped (no bogus audit entry)
        g2 = grant_roles("acme-bot", ["custom:role"], granted_by="op", db_path=db)
        assert g2["granted_roles"] == []
        assert g2["already_bound_roles"] == ["role_acme_custom"]
        assert _audit_rows(db, "acme-bot") == [("role_acme_custom", "grant", "op")]

        # Revoke of unbound role is skipped (no bogus audit entry)
        r0 = revoke_roles("acme-bot", ["role_memory_read"], granted_by="op", db_path=db)
        assert r0["revoked_roles"] == []
        assert r0["not_bound_roles"] == ["role_memory_read"]
        assert _audit_rows(db, "acme-bot") == [("role_acme_custom", "grant", "op")]

        # Revoke resolves non-default tenant role name
        r1 = revoke_roles("acme-bot", ["custom:role"], granted_by="op", db_path=db)
        assert r1["revoked_roles"] == ["role_acme_custom"]
        assert _audit_rows(db, "acme-bot") == [
            ("role_acme_custom", "grant", "op"),
            ("role_acme_custom", "revoke", "op"),
        ]

    def test_bootstrap_validates_roles_before_committing_principal(self, tmp_path: Path):
        db = _make_migrated_db(tmp_path / "cli_boot_atomic")
        conn = sqlite3.connect(str(db))
        try:
            conn.execute("DELETE FROM roles WHERE id = 'role_memory_delete'")
            conn.commit()
        finally:
            conn.close()

        with pytest.raises(RBACCLIError, match="role_memory_delete"):
            bootstrap_local_principal("orphan-check", tenant_id="default", db_path=db)

        conn = sqlite3.connect(str(db))
        try:
            assert (
                conn.execute("SELECT id FROM principals WHERE id = 'orphan-check'").fetchone()
                is None
            )
        finally:
            conn.close()

    def test_human_output_create_and_prune(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        db = _make_migrated_db(tmp_path / "cli_human_out")
        assert auth_main(["create", "human-bot", "--db", str(db)]) == 0
        out_create = capsys.readouterr().out
        assert "created: principal=human-bot" in out_create
        assert "roles=" not in out_create

        assert auth_main(["grant", "human-bot", "--role", "role_memory_read", "--db", str(db)]) == 0
        capsys.readouterr()

        assert auth_main(["prune-principal", "human-bot", "--db", str(db)]) == 0
        out_prune = capsys.readouterr().out
        assert "pruned: principal=human-bot" in out_prune
        assert "revoked_roles=role_memory_read" in out_prune


# ---------------------------------------------------------------------------
# 3. save_memory_journal RBAC parity & tenant resolution
# ---------------------------------------------------------------------------


class TestSaveMemoryJournalAuthParity:
    def test_denies_unregistered_principal_in_closed_mode(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        mem_dir = tmp_path / "j_deny"
        db = _make_migrated_db(mem_dir)
        monkeypatch.setenv("MEMORY_AUTH_MODE", "closed")
        monkeypatch.setenv("MEMORY_AGENT_ID", "antigravity")
        agent_context.clear_agent()

        try:
            result = save_memory_journal(
                content="should be denied",
                category="lessons",
                title_slug="denied-write",
                db_path=str(db),
            )
            assert result.startswith("Error [AUTHORIZATION_DENIED]")
            assert not (mem_dir / "journal.db").exists()

            # SaveRequest form must also deny before creating journal.db
            req = SaveRequest(
                content="should be denied via req",
                category="lessons",
                title_slug="denied-write-req",
                db_path=str(db),
            )
            result_req = save_memory_journal(req)
            assert result_req.startswith("Error [AUTHORIZATION_DENIED]")
            assert not (mem_dir / "journal.db").exists()
        finally:
            agent_context.clear_agent()
            _clear_local_conns()

    def test_allows_bootstrapped_principal_and_blocks_cross_tenant_write(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        mem_dir = tmp_path / "j_allow"
        db = _make_migrated_db(mem_dir)
        bootstrap_local_principal("antigravity", tenant_id="default", db_path=db)

        monkeypatch.setenv("MEMORY_AUTH_MODE", "closed")
        monkeypatch.setenv("MEMORY_AGENT_ID", "antigravity")
        agent_context.clear_agent()

        try:
            nid = save_memory_journal(
                content="authorized journal entry",
                category="lessons",
                title_slug="allowed-write",
                db_path=str(db),
            )
            assert nid == "lessons/allowed-write"
            entry = get_entry_by_note_id(mem_dir / "journal.db", nid)
            assert entry is not None
            assert entry["tenant_id"] == "default"

            # SaveRequest with tenant_id=None also resolves registered principal's tenant
            req = SaveRequest(
                content="authorized via SaveRequest",
                category="decisions",
                title_slug="allowed-req",
                db_path=str(db),
            )
            assert req.tenant_id is None
            nid2 = save_memory_journal(req)
            assert nid2 == "decisions/allowed-req"
            entry2 = get_entry_by_note_id(mem_dir / "journal.db", nid2)
            assert entry2 is not None
            assert entry2["tenant_id"] == "default"

            # Non-admin principal MUST fail closed when targeting a different tenant
            denied_cross = save_memory_journal(
                content="cross tenant escalation",
                category="lessons",
                title_slug="denied-cross",
                tenant_id="custom-tenant",
                db_path=str(db),
            )
            assert denied_cross.startswith("Error [AUTHORIZATION_DENIED]")

            # Global ops:admin ('default') IS allowed to write cross-tenant
            monkeypatch.setenv("MEMORY_AGENT_ID", "default")
            agent_context.clear_agent()
            nid3 = save_memory_journal(
                content="admin cross-tenant entry",
                category="lessons",
                title_slug="admin-cross-tenant",
                tenant_id="custom-tenant",
                db_path=str(db),
            )
            assert nid3 == "lessons/admin-cross-tenant"
            entry3 = get_entry_by_note_id(mem_dir / "journal.db", nid3)
            assert entry3 is not None
            assert entry3["tenant_id"] == "custom-tenant"
        finally:
            agent_context.clear_agent()
            _clear_local_conns()

    def test_non_default_tenant_principal_resolves_for_saverequest_and_kwargs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        mem_dir = tmp_path / "j_acme"
        db = _make_migrated_db(mem_dir)
        bootstrap_local_principal("acme-worker", tenant_id="acme", db_path=db)

        monkeypatch.setenv("MEMORY_AUTH_MODE", "closed")
        monkeypatch.setenv("MEMORY_AGENT_ID", "acme-worker")
        agent_context.clear_agent()

        try:
            nid_kw = save_memory_journal(
                content="acme kwargs write",
                category="lessons",
                title_slug="acme-kw",
                db_path=str(db),
            )
            assert nid_kw == "lessons/acme-kw"
            entry_kw = get_entry_by_note_id(mem_dir / "journal.db", nid_kw)
            assert entry_kw is not None
            assert entry_kw["tenant_id"] == "acme"

            req = SaveRequest(
                content="acme SaveRequest write",
                category="decisions",
                title_slug="acme-req",
                db_path=str(db),
            )
            assert req.tenant_id is None
            nid_req = save_memory_journal(req)
            assert nid_req == "decisions/acme-req"
            entry_req = get_entry_by_note_id(mem_dir / "journal.db", nid_req)
            assert entry_req is not None
            assert entry_req["tenant_id"] == "acme"

            # Must fail closed when targeting default tenant
            denied_default = save_memory_journal(
                SaveRequest(
                    content="acme trying default",
                    category="lessons",
                    title_slug="acme-to-default",
                    tenant_id="default",
                    db_path=str(db),
                )
            )
            assert denied_default.startswith("Error [AUTHORIZATION_DENIED]")
        finally:
            agent_context.clear_agent()
            _clear_local_conns()

    def test_resolve_auth_db_path_prefers_global_and_auth_error_masked(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from save import journal as sj

        local_dir = tmp_path / "local"
        global_dir = tmp_path / "global"
        monkeypatch.setenv("MEMORY_DB_PATH", str(local_dir / "memory.db"))
        monkeypatch.setattr(
            "infra.memory_config.get_memory_paths",
            lambda: (tmp_path, local_dir, global_dir),
        )
        assert sj._resolve_auth_db_path(None, is_global=True) == global_dir / "memory.db"
        assert sj._resolve_auth_db_path(None, is_global=False) == local_dir / "memory.db"

        monkeypatch.delenv("MEMORY_AUTH_FAIL_OPEN", raising=False)
        monkeypatch.setattr(
            "infra.authorizer.mcp_authorize",
            lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("/secret/internal.db schema boom")),
        )
        err_msg = sj._authorize_journal_write("antigravity", local_dir / "memory.db", tenant_id="default")
        assert err_msg is not None
        assert err_msg.startswith("Error [AUTHORIZATION_DENIED]")
        assert "Authorization system error." in err_msg
        assert "/secret/internal.db" not in err_msg
        assert "schema boom" not in err_msg

    def test_open_mode_unregistered_preserves_agent_tenant_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        mem_dir = tmp_path / "j_open"
        db = _make_migrated_db(mem_dir)
        monkeypatch.setenv("MEMORY_AUTH_MODE", "open")
        monkeypatch.setenv("MEMORY_AGENT_ID", "legacy-agent")
        agent_context.clear_agent()

        try:
            nid = save_memory_journal(
                content="open mode legacy write",
                category="lessons",
                title_slug="open-legacy",
                db_path=str(db),
            )
            assert nid == "lessons/open-legacy"
            entry = get_entry_by_note_id(mem_dir / "journal.db", nid)
            assert entry is not None
            assert entry["tenant_id"] == "legacy-agent"
        finally:
            agent_context.clear_agent()
            _clear_local_conns()
