"""Parity tests for cli.py auth wiring, cli.py server_main, memory_mcp, and run-mcp-server.sh.

All database tests use isolated ``tmp_path`` SQLite databases and never touch
the live production ``memory.db``.
"""

from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _create_rbac_db(db_path: Path, grant_read_to: str | None = None) -> Path:
    """Create a minimal isolated SQLite DB with RBAC tables."""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE principals (
                id TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                tenant_id TEXT NOT NULL,
                display_name TEXT
            );
            CREATE TABLE roles (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                tenant_id TEXT NOT NULL,
                description TEXT
            );
            CREATE TABLE role_bindings (
                principal_id TEXT NOT NULL,
                role_id TEXT NOT NULL,
                PRIMARY KEY (principal_id, role_id)
            );
            CREATE TABLE policies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                role_id TEXT NOT NULL,
                resource TEXT NOT NULL,
                action TEXT NOT NULL,
                effect TEXT DEFAULT 'allow'
            );
            CREATE TABLE acl_overrides (
                principal_id TEXT NOT NULL,
                resource_id TEXT NOT NULL,
                action TEXT NOT NULL,
                effect TEXT NOT NULL
            );
            INSERT INTO roles (id, name, tenant_id, description)
            VALUES ('role_memory_read', 'role_memory_read', 'global', 'Read');
            INSERT INTO policies (role_id, resource, action, effect)
            VALUES ('role_memory_read', 'memory', 'read', 'allow');
            """
        )
        if grant_read_to:
            conn.execute(
                "INSERT INTO principals (id, kind, tenant_id, display_name) "
                "VALUES (?, 'agent', 'default', ?)",
                (grant_read_to, grant_read_to),
            )
            conn.execute(
                "INSERT INTO role_bindings (principal_id, role_id) "
                "VALUES (?, 'role_memory_read')",
                (grant_read_to,),
            )
        conn.commit()
    finally:
        conn.close()
    return db_path


class TestCliAuthDispatch:
    """cli.py registers 'auth' and delegates cleanly to infra.rbac_cli.auth_main."""

    def test_auth_command_registered_and_documented(self):
        import cli

        assert "auth" in cli.COMMANDS
        assert callable(cli.COMMANDS["auth"])
        assert "cli.py auth" in (cli.__doc__ or "")

    @pytest.mark.parametrize(
        "argv_tail,expected_rc",
        [
            (["list"], 0),
            (["bootstrap-local", "antigravity", "--tenant", "default", "--ops-read"], 0),
            (["grant", "missing"], 2),
        ],
    )
    def test_auth_delegates_argv_and_exit_code(self, argv_tail, expected_rc):
        import cli

        captured: list[list[str]] = []

        def fake_auth_main(argv=None):
            captured.append(list(argv or []))
            return expected_rc

        fake_mod = types.ModuleType("infra.rbac_cli")
        fake_mod.auth_main = fake_auth_main  # type: ignore[attr-defined]

        with patch.dict(sys.modules, {"infra.rbac_cli": fake_mod}):
            with patch.object(sys, "argv", ["cli.py", "auth", *argv_tail]):
                with pytest.raises(SystemExit) as exc:
                    cli.main()

        assert captured == [argv_tail]
        assert exc.value.code == expected_rc

    def test_auth_propagates_help_system_exit(self):
        import cli

        def fake_auth_main(argv=None):
            assert argv == ["--help"]
            raise SystemExit(0)

        fake_mod = types.ModuleType("infra.rbac_cli")
        fake_mod.auth_main = fake_auth_main  # type: ignore[attr-defined]

        with patch.dict(sys.modules, {"infra.rbac_cli": fake_mod}):
            with patch.object(sys, "argv", ["cli.py", "auth", "--help"]):
                with pytest.raises(SystemExit) as exc:
                    cli.main()

        assert exc.value.code == 0


class TestClosedAuthStartupDiagnostic:
    """memory_mcp._check_closed_auth_startup_diagnostic emits actionable stderr warnings."""

    def test_warns_to_stderr_when_unauthorized_in_closed_mode(
        self, tmp_path, monkeypatch, capsys
    ):
        import memory_mcp

        db_path = _create_rbac_db(tmp_path / "memory.db", grant_read_to=None)
        monkeypatch.setenv("MEMORY_AUTH_MODE", "closed")
        monkeypatch.setenv("MEMORY_AGENT_ID", "antigravity")
        monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))

        msg = memory_mcp._check_closed_auth_startup_diagnostic(
            db_path=db_path, agent_id="antigravity"
        )
        captured = capsys.readouterr()

        assert msg is not None
        assert "antigravity" in msg
        assert "memory:read" in msg
        assert "cli.py auth bootstrap-local antigravity --tenant default --ops-read" in msg
        assert captured.out == ""
        assert "cli.py auth bootstrap-local antigravity" in captured.err

    def test_warns_only_once_when_stderr_handler_attached(
        self, tmp_path, monkeypatch, capsys
    ):
        import memory_mcp

        db_path = _create_rbac_db(tmp_path / "memory.db", grant_read_to=None)
        monkeypatch.setenv("MEMORY_AUTH_MODE", "closed")

        handler = logging.StreamHandler(sys.stderr)
        root = logging.getLogger()
        root.addHandler(handler)
        try:
            msg = memory_mcp._check_closed_auth_startup_diagnostic(
                db_path=db_path, agent_id="antigravity"
            )
        finally:
            root.removeHandler(handler)

        captured = capsys.readouterr()
        assert msg is not None
        assert captured.out == ""
        assert captured.err.count("cli.py auth bootstrap-local antigravity") == 1

    def test_silent_when_authorized_in_closed_mode(
        self, tmp_path, monkeypatch, capsys
    ):
        import memory_mcp

        db_path = _create_rbac_db(tmp_path / "memory.db", grant_read_to="antigravity")
        monkeypatch.setenv("MEMORY_AUTH_MODE", "closed")

        msg = memory_mcp._check_closed_auth_startup_diagnostic(
            db_path=db_path, agent_id="antigravity"
        )
        captured = capsys.readouterr()

        assert msg is None
        assert captured.out == ""
        assert captured.err == ""

    def test_silent_when_auth_mode_is_open(self, tmp_path, monkeypatch, capsys):
        import memory_mcp

        db_path = _create_rbac_db(tmp_path / "memory.db", grant_read_to=None)
        monkeypatch.setenv("MEMORY_AUTH_MODE", "open")

        msg = memory_mcp._check_closed_auth_startup_diagnostic(
            db_path=db_path, agent_id="antigravity"
        )
        captured = capsys.readouterr()

        assert msg is None
        assert captured.out == ""
        assert captured.err == ""

    def test_safe_on_missing_or_empty_db(self, tmp_path, monkeypatch, capsys):
        import memory_mcp

        monkeypatch.setenv("MEMORY_AUTH_MODE", "closed")
        missing_db = tmp_path / "does_not_exist.db"
        assert (
            memory_mcp._check_closed_auth_startup_diagnostic(
                db_path=missing_db, agent_id="antigravity"
            )
            is None
        )

        empty_db = tmp_path / "empty.db"
        sqlite3.connect(str(empty_db)).close()
        assert (
            memory_mcp._check_closed_auth_startup_diagnostic(
                db_path=empty_db, agent_id="antigravity"
            )
            is None
        )
        captured = capsys.readouterr()
        assert captured.out == ""

    def test_sanitizes_control_characters_in_diagnostic(
        self, tmp_path, monkeypatch, capsys
    ):
        import memory_mcp

        db_path = _create_rbac_db(tmp_path / "memory.db", grant_read_to=None)
        monkeypatch.setenv("MEMORY_AUTH_MODE", "closed")

        msg = memory_mcp._check_closed_auth_startup_diagnostic(
            db_path=db_path, agent_id="agent\nforged"
        )
        captured = capsys.readouterr()
        assert msg is not None
        assert "\n" not in msg
        assert "\r" not in msg
        assert captured.out == ""

    def test_mixed_case_principal_normalized_for_check_and_command(
        self, tmp_path, monkeypatch, capsys
    ):
        import memory_mcp

        db_ok = _create_rbac_db(tmp_path / "ok.db", grant_read_to="antigravity")
        monkeypatch.setenv("MEMORY_AUTH_MODE", "closed")
        assert (
            memory_mcp._check_closed_auth_startup_diagnostic(
                db_path=db_ok, agent_id="Antigravity"
            )
            is None
        )
        assert capsys.readouterr().err == ""

        db_deny = _create_rbac_db(tmp_path / "deny.db", grant_read_to=None)
        msg = memory_mcp._check_closed_auth_startup_diagnostic(
            db_path=db_deny, agent_id="Antigravity"
        )
        assert msg is not None
        assert "Principal 'antigravity'" in msg
        assert "bootstrap-local antigravity --tenant default" in msg

    def test_no_handler_uses_last_resort_single_emission(
        self, tmp_path, monkeypatch, capsys
    ):
        import memory_mcp

        db_path = _create_rbac_db(tmp_path / "memory.db", grant_read_to=None)
        monkeypatch.setenv("MEMORY_AUTH_MODE", "closed")

        root = logging.getLogger()
        saved_handlers = list(root.handlers)
        target_logger = logging.getLogger("memory_mcp")
        saved_logger_handlers = list(target_logger.handlers)
        root.handlers.clear()
        target_logger.handlers.clear()
        try:
            msg = memory_mcp._check_closed_auth_startup_diagnostic(
                db_path=db_path, agent_id="antigravity"
            )
        finally:
            root.handlers[:] = saved_handlers
            target_logger.handlers[:] = saved_logger_handlers

        captured = capsys.readouterr()
        assert msg is not None
        assert captured.out == ""
        assert captured.err.count("cli.py auth bootstrap-local antigravity") == 1

    def test_shell_quotes_principal_in_suggested_command(
        self, tmp_path, monkeypatch
    ):
        import memory_mcp

        db_path = _create_rbac_db(tmp_path / "memory.db", grant_read_to=None)
        monkeypatch.setenv("MEMORY_AUTH_MODE", "closed")
        msg = memory_mcp._check_closed_auth_startup_diagnostic(
            db_path=db_path, agent_id="agent; rm -rf /"
        )
        assert msg is not None
        assert "bootstrap-local 'agent; rm -rf /' --tenant default" in msg


class TestMcpSingletonOptIn:
    """Multi-client stdio MCP does not acquire singleton lock unless opted in."""

    def test_disabled_by_default(self, monkeypatch):
        import memory_mcp

        monkeypatch.delenv("MEMORY_MCP_SINGLETON", raising=False)
        with patch("infra.mcp_singleton.acquire_mcp_singleton") as mock_acquire:
            assert memory_mcp._maybe_acquire_mcp_singleton() is True
            mock_acquire.assert_not_called()

    @pytest.mark.parametrize("flag_value", ["1", "true", "YES", "on"])
    def test_enabled_when_env_flag_set(self, monkeypatch, flag_value):
        import memory_mcp

        monkeypatch.setenv("MEMORY_MCP_SINGLETON", flag_value)
        with patch(
            "infra.mcp_singleton.acquire_mcp_singleton", return_value=True
        ) as mock_acquire:
            assert memory_mcp._maybe_acquire_mcp_singleton() is True
            mock_acquire.assert_called_once()

    def test_returns_false_when_opted_in_and_locked(self, monkeypatch):
        import memory_mcp

        monkeypatch.setenv("MEMORY_MCP_SINGLETON", "1")
        with patch(
            "infra.mcp_singleton.acquire_mcp_singleton", return_value=False
        ) as mock_acquire:
            assert memory_mcp._maybe_acquire_mcp_singleton() is False
            mock_acquire.assert_called_once()

    def test_memory_mcp_main_block_uses_shared_helpers(self):
        import re

        src = (REPO_ROOT / "memory_mcp.py").read_text(encoding="utf-8")
        main_section = src.split('if __name__ == "__main__":', 1)[1]
        assert "_check_closed_auth_startup_diagnostic(" in main_section
        assert "_maybe_acquire_mcp_singleton()" in main_section
        assert 'setdefault("MEMORY_AUTH_MODE", "open")' not in main_section
        assert re.search(r"(?<!_maybe_)acquire_mcp_singleton\(", main_section) is None


class TestCliServerMainParity:
    """cli.py:server_main parses --agent-id, calls init_agent, checks auth, honors singleton opt-in."""

    def test_server_main_parses_agent_id_and_emits_diagnostic(
        self, tmp_path, monkeypatch, capsys
    ):
        import cli

        db_path = _create_rbac_db(tmp_path / "memory.db", grant_read_to=None)
        monkeypatch.setenv("MEMORY_AUTH_MODE", "closed")
        monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
        monkeypatch.setenv("MEMORY_AGENT_ID", "")
        os.environ.pop("MEMORY_AGENT_ID", None)
        monkeypatch.delenv("MEMORY_MCP_SINGLETON", raising=False)

        fake_app = MagicMock()
        fake_memory_mcp = types.ModuleType("memory_mcp")
        import memory_mcp as real_memory_mcp

        fake_memory_mcp.mcp = fake_app  # type: ignore[attr-defined]
        fake_memory_mcp._check_closed_auth_startup_diagnostic = (  # type: ignore[attr-defined]
            real_memory_mcp._check_closed_auth_startup_diagnostic
        )
        fake_memory_mcp._maybe_acquire_mcp_singleton = (  # type: ignore[attr-defined]
            real_memory_mcp._maybe_acquire_mcp_singleton
        )
        fake_memory_mcp._install_post_initialize_wal_checkpoint = (  # type: ignore[attr-defined]
            real_memory_mcp._install_post_initialize_wal_checkpoint
        )

        with patch.dict(sys.modules, {"memory_mcp": fake_memory_mcp}):
            with patch.object(
                sys,
                "argv",
                ["cli.py", "server", "--agent-id", "antigravity", "--unknown-flag"],
            ):
                with patch("agent_context.init_agent") as mock_init_agent:
                    with patch(
                        "infra.sync_server.start_server_from_config"
                    ) as mock_sync:
                        with patch(
                            "infra.mcp_singleton.acquire_mcp_singleton"
                        ) as mock_acquire:
                            cli.server_main()

        assert os.environ["MEMORY_AGENT_ID"] == "antigravity"
        mock_init_agent.assert_called_once_with("antigravity", db_path=str(db_path))
        mock_acquire.assert_not_called()
        mock_sync.assert_called_once()
        fake_app.run.assert_called_once()

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "cli.py auth bootstrap-local antigravity --tenant default --ops-read" in captured.err

    def test_server_main_exits_when_singleton_opted_in_and_busy(
        self, tmp_path, monkeypatch
    ):
        import cli

        db_path = _create_rbac_db(tmp_path / "memory.db", grant_read_to="antigravity")
        monkeypatch.setenv("MEMORY_AUTH_MODE", "closed")
        monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
        monkeypatch.setenv("MEMORY_AGENT_ID", "")
        os.environ.pop("MEMORY_AGENT_ID", None)
        monkeypatch.setenv("MEMORY_MCP_SINGLETON", "1")

        fake_app = MagicMock()
        fake_memory_mcp = types.ModuleType("memory_mcp")
        import memory_mcp as real_memory_mcp

        fake_memory_mcp.mcp = fake_app  # type: ignore[attr-defined]
        fake_memory_mcp._check_closed_auth_startup_diagnostic = (  # type: ignore[attr-defined]
            real_memory_mcp._check_closed_auth_startup_diagnostic
        )
        fake_memory_mcp._maybe_acquire_mcp_singleton = (  # type: ignore[attr-defined]
            real_memory_mcp._maybe_acquire_mcp_singleton
        )
        fake_memory_mcp._install_post_initialize_wal_checkpoint = (  # type: ignore[attr-defined]
            real_memory_mcp._install_post_initialize_wal_checkpoint
        )

        with patch.dict(sys.modules, {"memory_mcp": fake_memory_mcp}):
            with patch.object(sys, "argv", ["cli.py", "server", "--agent-id", "antigravity"]):
                with patch("agent_context.init_agent"):
                    with patch(
                        "infra.mcp_singleton.acquire_mcp_singleton",
                        return_value=False,
                    ) as mock_acquire:
                        with pytest.raises(SystemExit) as exc:
                            cli.server_main()

        assert exc.value.code == 1
        mock_acquire.assert_called_once()
        fake_app.run.assert_not_called()


class TestRunMcpServerScript:
    """run-mcp-server.sh passes syntax checks and forwards argv cleanly."""

    def test_bash_syntax_valid(self):
        script = REPO_ROOT / "run-mcp-server.sh"
        result = subprocess.run(
            ["bash", "-n", str(script)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 0, result.stderr

    def test_forwards_zero_and_multiple_args(self, tmp_path):
        src_script = REPO_ROOT / "run-mcp-server.sh"
        runner = tmp_path / "run-mcp-server.sh"
        shutil.copy2(src_script, runner)

        venv_bin = tmp_path / "venv" / "bin"
        venv_bin.mkdir(parents=True)
        fake_py = venv_bin / "python"
        fake_py.write_text(
            "#!/usr/bin/env bash\nprintf '%s\\n' \"$@\"\n",
            encoding="utf-8",
        )
        fake_py.chmod(fake_py.stat().st_mode | stat.S_IXUSR)

        res_zero = subprocess.run(
            ["bash", str(runner)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert res_zero.returncode == 0, res_zero.stderr
        assert res_zero.stdout.splitlines() == [
            str(tmp_path / "cli.py"),
            "server",
        ]

        res_args = subprocess.run(
            ["bash", str(runner), "--agent-id", "antigravity", "--extra", "val"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert res_args.returncode == 0, res_args.stderr
        assert res_args.stdout.splitlines() == [
            str(tmp_path / "cli.py"),
            "server",
            "--agent-id",
            "antigravity",
            "--extra",
            "val",
        ]
