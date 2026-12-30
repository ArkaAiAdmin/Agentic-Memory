"""Adversarial Wave 3 tests for crons, alerting, CLI, launchers, launchd & docker supervision.

Covers Red-Team Vectors 9 & 10 plus fail-closed contracts across Lane W3-B.
"""

from __future__ import annotations

import json
import os
import plistlib
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


# ---------------------------------------------------------------------------
# 1. infra/alert.py hardening
# ---------------------------------------------------------------------------


class TestAlertHardening:
    def test_alert_email_escapes_html_and_sanitizes_crlf_headers(self) -> None:
        from infra import alert as alert_mod

        sent_msgs = []

        class _FakeSMTP:
            def __init__(self, host, port, timeout=15):
                self.tls_called = False
                self.login_called = False

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def starttls(self, context=None):
                import ssl

                assert isinstance(context, ssl.SSLContext)
                self.tls_called = True

            def login(self, u, p):
                self.login_called = True

            def send_message(self, msg):
                sent_msgs.append((msg, self.tls_called, self.login_called))

        cfg = alert_mod.AlertConfig(
            smtp_host="smtp.example.com",
            smtp_port=587,
            smtp_use_tls=True,
            smtp_user="",  # No auth user — STARTTLS must STILL run!
            alert_from="a@example.com\r\nBcc: evil@example.com",
            alert_to="ops@example.com\nCc: bad@example.com",
        )
        with patch.object(alert_mod.smtplib, "SMTP", _FakeSMTP):
            alert_mod._alert_email(
                cfg,
                "crit\r\nInjected: 1",
                "<script>alert(1)</script>\r\nBcc: x@y.z",
                "Body <img src=x onerror=alert(1)>",
            )

        assert len(sent_msgs) == 1
        msg, tls_called, login_called = sent_msgs[0]
        assert tls_called is True
        assert login_called is False
        body = msg.get_payload(decode=True).decode("utf-8")
        assert "<script>" not in body
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body
        assert "<img " not in body
        assert "&lt;img " in body
        for hdr in ("Subject", "From", "To"):
            assert "\r" not in msg[hdr]
            assert "\n" not in msg[hdr]

    def test_alert_email_respects_explicit_tls_false(self) -> None:
        from infra import alert as alert_mod

        tls_calls = []

        class _FakeSMTP:
            def __init__(self, *a, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def starttls(self):
                tls_calls.append(True)

            def send_message(self, msg):
                pass

        cfg = alert_mod.AlertConfig(
            smtp_host="127.0.0.1",
            smtp_port=2525,
            smtp_use_tls=False,
            alert_from="a@example.com",
            alert_to="b@example.com",
        )
        with patch.object(alert_mod.smtplib, "SMTP", _FakeSMTP):
            alert_mod._alert_email(cfg, "info", "t", "m")
        assert tls_calls == []

    def test_reset_alert_config_and_env_change_detection(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from infra import alert as alert_mod

        monkeypatch.setenv("SMTP_HOST", "host-a.example.com")
        monkeypatch.delenv("SMTP_TLS", raising=False)
        monkeypatch.delenv("SMTP_STARTTLS", raising=False)
        alert_mod.reset_alert_config()
        assert alert_mod.get_alert_config().smtp_host == "host-a.example.com"
        assert alert_mod.get_alert_config().smtp_use_tls is True

        # Env change picked up automatically even without explicit reset
        monkeypatch.setenv("SMTP_HOST", "host-b.example.com")
        monkeypatch.setenv("SMTP_TLS", "  FALSE ")
        cfg2 = alert_mod.get_alert_config()
        assert cfg2.smtp_host == "host-b.example.com"
        assert cfg2.smtp_use_tls is False

        # Unknown bool enum fails closed
        monkeypatch.setenv("SMTP_TLS", "maybe")
        with pytest.raises(ValueError):
            alert_mod.get_alert_config()
        alert_mod.reset_alert_config()

    def test_alert_redacts_raw_exception_details(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from infra import alert as alert_mod

        monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://hooks.slack.com/services/T/B/X")
        alert_mod.reset_alert_config()

        def _boom(*a, **kw):
            raise OSError("/secret/path/memory.db password=supersecret sk-1234567890")

        with patch.object(alert_mod, "_alert_slack", side_effect=_boom):
            res = alert_mod.alert("error", "test", "msg", channel="slack")
        assert res["sent"] == []
        assert res["errors"] == ["slack:network_error"]
        joined = " ".join(res["errors"])
        assert "/secret/path" not in joined
        assert "supersecret" not in joined
        assert "sk-1234567890" not in joined


# ---------------------------------------------------------------------------
# 2. cron_health_check.py timeouts, read-only task_queue, active mem dir
# ---------------------------------------------------------------------------


class TestCronHealthCheck:
    @pytest.mark.parametrize(
        "failing_check",
        [
            "index_integrity",
            "kg_orphans",
            "circuit_breaker",
            "auto_save",
            "task_queue",
            "semantic_search",
        ],
    )
    def test_timeout_critical_forces_unhealthy_and_rc_1(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        failing_check: str,
    ) -> None:
        from cron import cron_health_check as chc

        db = tmp_path / "memory.db"
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE memories (id TEXT PRIMARY KEY)")
        conn.commit()
        conn.close()

        monkeypatch.setenv("MEMORY_DB_PATH", str(db))
        monkeypatch.setattr(chc, "_try_lock_or_skip", lambda _n: True)
        monkeypatch.setattr(
            chc, "_check_disk_space", lambda _p: {"status": "pass", "free_gb": 100.0, "used_pct": 10.0}
        )

        # Match timeout call order using a deterministic mapping on target fn name.
        def _fake_with_timeout(_secs, fn, *args, **kwargs):
            name = getattr(fn, "__name__", "")
            mapping = {
                "_do_index_check": "index_integrity",
                "_do_kg_check": "kg_orphans",
                "_check_circuit_breaker": "circuit_breaker",
                "_check_auto_save_health": "auto_save",
                "_do_task_queue_check": "task_queue",
                "_check_semantic_search": "semantic_search",
            }
            if mapping.get(name) == failing_check:
                return {"status": "critical", "error": "Timed out after 10s"}
            if name == "_do_index_check":
                return {"status": "ok", "summary": "ok", "critical_count": 0, "warning_count": 0}
            if name == "_do_kg_check":
                return {"status": "ok", "counts": {}, "total": 0}
            if name == "_check_circuit_breaker":
                return {"status": "ok", "circuit_breaker_open": False}
            if name == "_check_auto_save_health":
                return {"status": "ok", "healthy": True, "auto_save_recent": 1}
            if name == "_do_task_queue_check":
                return {"status": "ok", "stuck_count": 0, "read_only": True}
            if name == "_check_semantic_search":
                return {"status": "ok", "results_count": 1}
            return {"status": "ok"}

        monkeypatch.setattr(chc, "_with_timeout", _fake_with_timeout)
        with (
            patch("background.cron_model_lock.cleanup_stale_locks", return_value=0),
            patch("infra.alert.alert") as mock_alert,
        ):
            rc = chc.main()

        assert rc == 1
        assert mock_alert.called
        status_file = tmp_path / ".health_status.json"
        assert status_file.exists()
        data = json.loads(status_file.read_text(encoding="utf-8"))
        assert data["overall_healthy"] is False
        assert data["checks"][failing_check]["status"] == "critical"

    def test_task_queue_probe_is_strictly_read_only(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from background.background_queue import init_task_queue
        from cron import cron_health_check as chc

        db = tmp_path / "memory.db"
        conn = sqlite3.connect(str(db))
        init_task_queue(conn)
        conn.execute(
            "INSERT INTO task_queue (task_type, payload, status, started_at) "
            "VALUES ('demo', '{}', 'processing', datetime('now', '-30 minutes'))"
        )
        conn.commit()
        conn.close()

        monkeypatch.setenv("MEMORY_DB_PATH", str(db))
        monkeypatch.setattr(chc, "_try_lock_or_skip", lambda _n: True)
        monkeypatch.setattr(
            chc, "_check_disk_space", lambda _p: {"status": "pass", "free_gb": 100.0, "used_pct": 10.0}
        )

        orig_with_timeout = chc._with_timeout

        def _selective_timeout(secs, fn, *args, **kwargs):
            name = getattr(fn, "__name__", "")
            if name == "_do_task_queue_check":
                return orig_with_timeout(secs, fn, *args, **kwargs)
            if name == "_do_index_check":
                return {"status": "ok", "summary": "ok", "critical_count": 0, "warning_count": 0}
            if name == "_do_kg_check":
                return {"status": "ok", "counts": {}, "total": 0}
            if name == "_check_circuit_breaker":
                return {"status": "ok", "circuit_breaker_open": False}
            if name == "_check_auto_save_health":
                return {"status": "ok", "healthy": True, "auto_save_recent": 1}
            if name == "_check_semantic_search":
                return {"status": "ok", "results_count": 1}
            return {"status": "ok"}

        monkeypatch.setattr(chc, "_with_timeout", _selective_timeout)
        with patch("background.cron_model_lock.cleanup_stale_locks", return_value=0):
            rc = chc.main()

        assert rc == 0
        # Verify the stuck row was NOT modified to pending/failed
        conn = sqlite3.connect(str(db))
        rows = conn.execute("SELECT status FROM task_queue").fetchall()
        conn.close()
        assert rows == [("processing",)]
        report = json.loads((tmp_path / ".health_status.json").read_text(encoding="utf-8"))
        assert report["checks"]["task_queue"]["stuck_count"] == 1
        assert report["checks"]["task_queue"]["read_only"] is True


# ---------------------------------------------------------------------------
# 3. cron_pipeline_health.py SQL window, journal alert, active mem dir
# ---------------------------------------------------------------------------


class TestCronPipelineHealth:
    def test_count_failures_respects_hours_window(self, tmp_path: Path) -> None:
        from background.background_queue import init_task_queue
        from cron import cron_pipeline_health as cph

        db = tmp_path / "memory.db"
        conn = sqlite3.connect(str(db))
        init_task_queue(conn)
        # 48h old with completed_at set -> MUST NOT count
        conn.execute(
            "INSERT INTO task_queue (task_type, payload, status, created_at, completed_at) "
            "VALUES ('old_completed', '{}', 'failed', datetime('now', '-49 hours'), datetime('now', '-48 hours'))"
        )
        # 48h old with completed_at NULL -> MUST NOT count
        conn.execute(
            "INSERT INTO task_queue (task_type, payload, status, created_at, completed_at) "
            "VALUES ('old_null', '{}', 'failed', datetime('now', '-48 hours'), NULL)"
        )
        assert cph._count_failures(conn, hours=24) == 0

        # Positive pre-condition: 1h old failed task MUST count
        conn.execute(
            "INSERT INTO task_queue (task_type, payload, status, created_at, completed_at) "
            "VALUES ('recent', '{}', 'failed', datetime('now', '-2 hours'), datetime('now', '-1 hours'))"
        )
        conn.commit()
        assert cph._count_failures(conn, hours=24) == 1
        conn.close()

    def test_resolve_db_uses_active_memory_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cron import cron_pipeline_health as cph

        monkeypatch.delenv("MEMORY_DB_PATH", raising=False)
        monkeypatch.setattr(cph, "resolve_active_memory_dir", lambda: tmp_path)
        assert cph._resolve_db() == tmp_path / "memory.db"

    def test_journal_backlog_triggers_alert(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from background.background_queue import init_task_queue
        from cron import cron_pipeline_health as cph

        db = tmp_path / "memory.db"
        conn = sqlite3.connect(str(db))
        init_task_queue(conn)
        conn.close()

        jdb = tmp_path / "journal.db"
        jconn = sqlite3.connect(str(jdb))
        jconn.execute("CREATE TABLE write_journal (id INTEGER PRIMARY KEY, status TEXT)")
        jconn.executemany(
            "INSERT INTO write_journal (status) VALUES (?)",
            [("pending",)] * (cph.JOURNAL_PENDING_WARN + 5) + [("failed",)],
        )
        jconn.commit()
        jconn.close()

        monkeypatch.setenv("MEMORY_DB_PATH", str(db))
        monkeypatch.setattr(cph, "acquire_lock_or_exit", lambda *_a, **_kw: None)
        with patch("infra.alert.alert") as mock_alert:
            rc = cph.main()

        assert rc == 1
        severities = [call.args[0] for call in mock_alert.call_args_list]
        assert "warning" in severities
        assert "critical" in severities


# ---------------------------------------------------------------------------
# 4. cron_integrity_check.py, cron_heartbeat.py, cron_watchdog.py, cron_daemon_watchdog.py
# ---------------------------------------------------------------------------


class TestCronScriptsAndWatchdogs:
    def test_integrity_check_dry_run_and_nonzero_on_critical(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cron import cron_integrity_check as cic

        db = tmp_path / "memory.db"
        db.touch()
        monkeypatch.setenv("MEMORY_DB_PATH", str(db))
        monkeypatch.setattr(cic, "acquire_lock_or_exit", lambda _n: None)
        monkeypatch.setattr(
            cic,
            "check_index_integrity",
            lambda _p, deep=False: {
                "summary": "1 critical",
                "findings": [{"severity": "critical", "code": "fts", "message": "drift"}],
            },
        )
        dry_flags = []

        def _fake_repair(_p, dry_run=False):
            dry_flags.append(dry_run)
            return {
                "was_orphaned": False,
                "deleted_kg_edges": 0,
                "deleted_kg_entities": 0,
                "deleted_backlinks": 0,
            }

        monkeypatch.setattr(cic, "repair_kg_orphans", _fake_repair)
        monkeypatch.setattr(sys, "argv", ["cron_integrity_check.py", "--dry-run"])
        with patch("coordination.hooks.create_integrity_tasks") as mock_tasks:
            rc = cic.main()

        assert rc == 1
        assert dry_flags == [True]
        assert not mock_tasks.called

    def test_heartbeat_and_watchdog_help_ignore_held_flock(self, tmp_path: Path) -> None:
        env = os.environ.copy()
        env["PYTHONPATH"] = ""
        env["MEMORY_DB_PATH"] = str(tmp_path / "memory.db")
        env["AGENTIC_MEMORY_DIR"] = str(tmp_path)

        # Direct execution of cron_watchdog.py with clean PYTHONPATH
        wd = subprocess.run(
            [sys.executable, str(REPO_ROOT / "cron" / "cron_watchdog.py"), "--help"],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
        )
        assert wd.returncode == 0, wd.stderr
        assert "max-age-seconds" in wd.stdout

        hb = subprocess.run(
            [sys.executable, str(REPO_ROOT / "cron" / "cron_heartbeat.py"), "--help"],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
        )
        assert hb.returncode == 0, hb.stderr

        # Also prove --help does not acquire flock in-process
        from cron import cron_heartbeat as chb

        called = []
        with (
            patch.object(chb, "acquire_lock_or_exit", side_effect=lambda _n: called.append(True)),
            patch.object(sys, "argv", ["cron_heartbeat.py", "--help"]),
        ):
            assert chb.main() == 0
        assert called == []

    def test_daemon_watchdog_fails_closed_without_flock(self) -> None:
        code = (
            "import builtins, runpy, sys\n"
            f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
            "orig_import = builtins.__import__\n"
            "def block(name, *a, **kw):\n"
            "    if name in ('_flock', 'cron._flock'):\n"
            "        raise ImportError('blocked')\n"
            "    return orig_import(name, *a, **kw)\n"
            "builtins.__import__ = block\n"
            f"runpy.run_path({str(REPO_ROOT / 'cron' / 'cron_daemon_watchdog.py')!r}, run_name='__main__')\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert proc.returncode == 1
        assert "refusing to run unlocked" in (proc.stdout + proc.stderr)

    def test_daemon_watchdog_backoff_and_alert_on_repeated_crashes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cron import cron_daemon_watchdog as cdw

        monkeypatch.setattr(cdw, "STATE_FILE", tmp_path / ".state.json")
        monkeypatch.setattr(cdw, "LOG_FILE", tmp_path / "wd.log")
        monkeypatch.setattr(cdw, "is_daemon_running", lambda: False)
        starts = []
        monkeypatch.setattr(cdw, "start_daemon", lambda: (starts.append(1) or True))

        t = [1000.0]
        monkeypatch.setattr(cdw.time, "time", lambda: t[0])

        with patch("infra.alert.alert") as mock_alert:
            assert cdw.main() == 0
            assert len(starts) == 1
            # Immediate retry suppressed by backoff (30s)
            t[0] = 1005.0
            assert cdw.main() == 0
            assert len(starts) == 1
            # After 30s -> restart #2
            t[0] = 1035.0
            assert cdw.main() == 0
            assert len(starts) == 2
            # After 60s -> restart #3 -> alert threshold hit!
            t[0] = 1100.0
            assert cdw.main() == 0
            assert len(starts) == 3
            assert mock_alert.called


# ---------------------------------------------------------------------------
# 5. cli.py dashboard_main & api_server_main
# ---------------------------------------------------------------------------


class TestCLISupervision:
    @pytest.mark.parametrize("bad_addr", ["0.0.0.0", "::", "[::]", "192.168.1.50"])
    def test_dashboard_rejects_wildcard_and_non_loopback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_addr: str
    ) -> None:
        import cli

        monkeypatch.setattr(sys, "argv", ["cli.py", "dashboard", "status", "--address", bad_addr])
        monkeypatch.setattr(cli.shutil, "which", lambda _name: "/usr/bin/true")
        with pytest.raises(SystemExit) as exc:
            cli.dashboard_main()
        assert exc.value.code == 1

    def test_dashboard_rejects_symlink_pid_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import cli

        target = tmp_path / "victim.txt"
        target.write_text("99999", encoding="utf-8")
        pid_link = tmp_path / ".dashboard.pid"
        pid_link.symlink_to(target)

        monkeypatch.setattr("infra.infrastructure.resolve_active_memory_dir", lambda: tmp_path)
        monkeypatch.setattr(sys, "argv", ["cli.py", "dashboard", "stop"])
        monkeypatch.setattr(cli.shutil, "which", lambda _name: "/usr/bin/true")
        with pytest.raises(SystemExit) as exc:
            cli.dashboard_main()
        assert exc.value.code == 1
        assert target.exists()

    def test_api_server_main_registers_sigterm_and_stops_cleanly(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import types
        import cli

        db = tmp_path / "memory.db"
        db.touch()
        registered = {}

        def _fake_signal(sig, handler):
            registered[sig] = handler
            if sig == signal.SIGTERM:
                t = threading.Timer(0.05, lambda: handler(sig, None))
                t.daemon = True
                t.start()

        fake_server = MagicMock()
        fake_server._thread = MagicMock()
        fake_server._thread.is_alive.return_value = True

        fake_api_mod = types.ModuleType("infra.api_server")
        fake_api_mod.APIServer = lambda **kw: fake_server

        monkeypatch.setattr(
            sys, "argv", ["cli.py", "api", "--db", str(db), "--port", "9876", "--host", "127.0.0.1"]
        )
        monkeypatch.setitem(sys.modules, "infra.api_server", fake_api_mod)
        monkeypatch.setattr(cli.signal, "signal", _fake_signal)
        monkeypatch.setattr("infra.sync_server.start_server_from_config", lambda _p: None)
        orig_thread_start = threading.Thread.start

        def _skip_heartbeat_only(self: threading.Thread) -> None:
            if self.name == "api-heartbeat":
                return
            orig_thread_start(self)

        monkeypatch.setattr(threading.Thread, "start", _skip_heartbeat_only)

        cli.api_server_main()
        assert signal.SIGTERM in registered
        fake_server.start.assert_called_once()
        fake_server.stop.assert_called_once()


# ---------------------------------------------------------------------------
# 6. Launchers, launchd plists & Docker supervision
# ---------------------------------------------------------------------------


class TestLaunchersPlistsAndDocker:
    def test_start_services_and_kernel_api_contracts(self) -> None:
        start_sh = (REPO_ROOT / "scripts" / "start_services.sh").read_text(encoding="utf-8")
        assert "9879" not in start_sh
        assert "9876" in start_sh
        assert "--server.address 127.0.0.1" in start_sh
        assert "umask 077" in start_sh
        assert "trap cleanup SIGTERM SIGINT" in start_sh
        assert '-L "$f"' in start_sh

        kernel_sh = (REPO_ROOT / "scripts" / "kernel_api_server.sh").read_text(encoding="utf-8")
        assert "/healthz" in kernel_sh
        assert 'http://$HOST:$PORT/health"' not in kernel_sh
        assert '-L "$TOKEN_FILE"' in kernel_sh
        assert "O_NOFOLLOW" in kernel_sh
        assert '${tok//\\\\/\\\\\\\\}' in kernel_sh or 'escaped_tok="${tok//\\\\/\\\\\\\\}"' in kernel_sh

    def test_kernel_token_escaping_in_bash(self) -> None:
        # Prove bash escapes both backslash and double-quote cleanly for curl -K -
        tok = 'abc\\def"ghi'
        cmd = (
            'tok="$1"; '
            'escaped_tok="${tok//\\\\/\\\\\\\\}"; '
            'escaped_tok="${escaped_tok//\\"/\\\\\\"}"; '
            'printf \'header = "Authorization: Bearer %s"\\n\' "$escaped_tok"'
        )
        out = subprocess.run(
            ["bash", "-c", cmd, "_", tok],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        assert out == 'header = "Authorization: Bearer abc\\\\def\\"ghi"'

    def test_install_launchagents_dry_run_and_template(self) -> None:
        proc = subprocess.run(
            ["bash", str(REPO_ROOT / "scripts" / "install_launchagents.sh"), "--dry-run"],
            capture_output=True,
            text=True,
            check=True,
        )
        xml_body = "\n".join(ln for ln in proc.stdout.splitlines() if not ln.startswith("#"))
        data = plistlib.loads(xml_body.encode("utf-8"))
        assert "ThrottleInterval" in data
        assert "ThrottleInterval" not in data.get("KeepAlive", {})
        tmpl = (
            REPO_ROOT / "scripts" / "launchd" / "com.agentic-memory.kernel-api.plist.in"
        ).read_text(encoding="utf-8")
        assert "/Users/arka" not in tmpl

    def test_cron_install_launchagent_dry_run_has_no_secret(self) -> None:
        proc = subprocess.run(
            ["bash", str(REPO_ROOT / "cron" / "install_launchagent.sh"), "--dry-run"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert "MEMORY_API_TOKEN</key>" not in proc.stdout
        assert "__SYNC_TOKEN__" not in proc.stdout
        assert "MEMORY_API_TOKEN_FILE" in proc.stdout
        # Parse first rendered plist
        chunks = [c for c in proc.stdout.split("# Would install to:") if "<?xml" in c]
        assert len(chunks) == 2
        for chunk in chunks:
            xml_start = chunk.index("<?xml")
            plist = plistlib.loads(chunk[xml_start:].encode("utf-8"))
            assert "ThrottleInterval" in plist
            assert "ThrottleInterval" not in plist.get("KeepAlive", {})
            assert "MEMORY_API_TOKEN" not in plist.get("EnvironmentVariables", {})

    def test_docker_compose_and_readyz_healthcheck(self, tmp_path: Path) -> None:
        compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        assert '"127.0.0.1:9877:9877"' in compose
        assert '\n      - "9877:9877"' not in compose
        assert "/app/docker/healthcheck.py" in compose
        assert '"api"' in compose

        from docker import healthcheck

        state = {"code": 200}

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(state["code"] if self.path == "/readyz" else 404)
                self.end_headers()

            def log_message(self, *a):
                pass

        srv = HTTPServer(("127.0.0.1", 0), _Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://127.0.0.1:{port}/readyz"
            assert healthcheck.check_http_readyz(url) is True
            state["code"] = 503
            assert healthcheck.check_http_readyz(url) is False
            assert healthcheck.check_http_readyz("file:///etc/passwd") is False
        finally:
            srv.shutdown()
            srv.server_close()


class TestR2CronsAndSupervisionLive:
    """Live regression tests for R1 P1-5, P2-3, P2-6, P2-7, P2-8, P2-9, NIT-1, NIT-3."""

    def test_p1_5_and_nit_3_cron_imports_and_pipeline_help_before_flock(self, tmp_path: Path):
        # NIT-3: importing cron modules in a clean interpreter without cron/ on sys.path succeeds
        res = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; sys.path.insert(0, '.'); "
                "import cron.cron_pipeline_health, cron.cron_integrity_check, cron.cron_heartbeat",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert res.returncode == 0, res.stderr

        # P1-5: cron_pipeline_health.py --help exits 0 even while flock is held
        import fcntl

        lock_dir = tmp_path / "locks"
        lock_dir.mkdir(exist_ok=True)
        lock_path = lock_dir / "cron_pipeline_health.lock"
        env = dict(os.environ)
        env["MEMORY_DB_PATH"] = str(tmp_path / "memory.db")
        env["MEMORY_HOME"] = str(tmp_path)
        env["MEMORY_LOCAL_DIR"] = str(tmp_path)
        with lock_path.open("w") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                proc = subprocess.run(
                    [sys.executable, str(REPO_ROOT / "cron" / "cron_pipeline_health.py"), "--help"],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                assert proc.returncode == 0
            finally:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

    def test_p1_5_p2_8_invalid_alert_env_does_not_abort_and_dlq_returns_1(self, tmp_path: Path, monkeypatch):
        from cron import cron_health_check, cron_pipeline_health
        from infra import alert as alert_mod

        db = tmp_path / "memory.db"
        _init_minimal_db(db)
        jdb = tmp_path / "journal.db"
        jconn = sqlite3.connect(str(jdb))
        jconn.execute("CREATE TABLE write_journal (id INTEGER PRIMARY KEY, status TEXT)")
        jconn.execute("INSERT INTO write_journal (status) VALUES ('failed')")
        jconn.commit()
        jconn.close()

        monkeypatch.setenv("MEMORY_DB_PATH", str(db))
        monkeypatch.setenv("MEMORY_HOME", str(tmp_path))
        monkeypatch.setenv("SMTP_PORT", "not-a-port")
        alert_mod.reset_alert_config()
        try:
            with patch.object(cron_pipeline_health, "acquire_lock_or_exit"), patch.object(
                cron_pipeline_health, "_worker_alive", return_value=True
            ):
                rc = cron_pipeline_health.main()
            assert rc == 1

            with patch.object(
                cron_health_check,
                "_with_timeout",
                return_value={"status": "critical", "error": "boom", "findings": []},
            ):
                rc_hc = cron_health_check.main()
            assert rc_hc == 1
            assert (tmp_path / ".health_status.json").exists()
        finally:
            alert_mod.reset_alert_config()

    def test_p2_3_alert_email_passes_ssl_context(self):
        import ssl
        from infra import alert as alert_mod

        cfg = alert_mod.AlertConfig(
            smtp_host="smtp.example.com",
            smtp_port=587,
            smtp_use_tls=True,
            alert_from="a@example.com",
            alert_to="b@example.com",
        )
        fake_smtp = MagicMock()
        fake_smtp.__enter__.return_value = fake_smtp
        fake_smtp.__exit__.return_value = False
        with patch("smtplib.SMTP", return_value=fake_smtp):
            alert_mod._alert_email(cfg, "warning", "subj", "body")
        fake_smtp.starttls.assert_called_once()
        ctx = fake_smtp.starttls.call_args.kwargs.get("context")
        assert isinstance(ctx, ssl.SSLContext)

    def test_p2_7_dashboard_rejects_non_positive_pid(self, tmp_path: Path, monkeypatch):
        import cli

        mem_dir = tmp_path / "memory"
        mem_dir.mkdir()
        pid_file = mem_dir / ".dashboard.pid"
        pid_file.write_text("0\n", encoding="utf-8")
        monkeypatch.setattr("infra.infrastructure.resolve_active_memory_dir", lambda: mem_dir)
        with patch("os.kill") as mock_kill, patch.object(sys, "argv", ["cli.py", "dashboard", "stop"]):
            cli.dashboard_main()
        mock_kill.assert_not_called()

    def test_p2_9_vector9_symlink_rejection_and_checked_in_plist(self, tmp_path: Path):
        plist = (REPO_ROOT / "scripts" / "launchd" / "com.agentic-memory.kernel-api.plist").read_text(encoding="utf-8")
        assert "/Users/arka" not in plist

        # Live symlink rejection in start_services.sh
        mem_dir = tmp_path / "memory"
        mem_dir.mkdir()
        target = tmp_path / "real_tok"
        target.write_text("secret", encoding="utf-8")
        (mem_dir / ".api_token").symlink_to(target)
        env = dict(os.environ)
        env["MEMORY_DB_PATH"] = str(mem_dir / "memory.db")
        p_start = subprocess.run(
            ["bash", str(REPO_ROOT / "scripts" / "start_services.sh")],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert p_start.returncode != 0
        assert "symlink" in p_start.stderr.lower()

        # Live symlink rejection in kernel_api_server.sh (copy into tmp_path so it checks tmp_path/memory/.api_token)
        fake_repo = tmp_path / "repo"
        (fake_repo / "scripts").mkdir(parents=True)
        (fake_repo / "memory").mkdir(parents=True)
        (fake_repo / "memory" / ".api_token").symlink_to(target)
        sh_copy = fake_repo / "scripts" / "kernel_api_server.sh"
        sh_copy.write_text(
            (REPO_ROOT / "scripts" / "kernel_api_server.sh").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        p_kern = subprocess.run(
            ["bash", str(sh_copy)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert p_kern.returncode != 0
        assert "symlink" in p_kern.stderr.lower()

        # Live SIGTERM child teardown in kernel_api_server.sh (fast exit, no 15s stall)
        sig_repo = tmp_path / "sig_repo"
        (sig_repo / "scripts").mkdir(parents=True)
        (sig_repo / "memory").mkdir(parents=True)
        (sig_repo / "venv" / "bin").mkdir(parents=True)
        (sig_repo / "memory" / ".api_token").write_text("tok_sig_test_12345678901234567890", encoding="utf-8")
        child_pid_file = tmp_path / "child.pid"
        fake_py = sig_repo / "venv" / "bin" / "python"
        fake_py.write_text(f"#!/usr/bin/env bash\necho $$ > '{child_pid_file}'\nexec sleep 30\n", encoding="utf-8")
        fake_py.chmod(0o755)
        sig_sh = sig_repo / "scripts" / "kernel_api_server.sh"
        sig_sh.write_text(
            (REPO_ROOT / "scripts" / "kernel_api_server.sh").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        sig_proc = subprocess.Popen(
            ["bash", str(sig_sh)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not child_pid_file.exists():
                time.sleep(0.05)
            assert child_pid_file.exists(), "fake child never started"
            child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
            t0 = time.monotonic()
            sig_proc.terminate()
            rc = sig_proc.wait(timeout=5)
            elapsed = time.monotonic() - t0
            assert rc == 0
            assert elapsed < 4.0
            with pytest.raises(ProcessLookupError):
                os.kill(child_pid, 0)
        finally:
            if sig_proc.poll() is None:
                sig_proc.kill()
                sig_proc.wait(timeout=5)

        # Safe XML escaping with & and | in placeholder path
        install_copy = fake_repo / "scripts" / "install_launchagents.sh"
        install_copy.write_text(
            (REPO_ROOT / "scripts" / "install_launchagents.sh").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        amp_root = tmp_path / "a&b|c"
        (amp_root / "scripts" / "launchd").mkdir(parents=True)
        (amp_root / "scripts" / "install_launchagents.sh").write_text(
            (REPO_ROOT / "scripts" / "install_launchagents.sh").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        (amp_root / "scripts" / "launchd" / "com.agentic-memory.kernel-api.plist.in").write_text(
            (REPO_ROOT / "scripts" / "launchd" / "com.agentic-memory.kernel-api.plist.in").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        p_xml = subprocess.run(
            ["bash", str(amp_root / "scripts" / "install_launchagents.sh"), "--dry-run"],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        xml_body = "\n".join(ln for ln in p_xml.stdout.splitlines() if not ln.startswith("#"))
        parsed = plistlib.loads(xml_body.encode("utf-8"))
        assert parsed["WorkingDirectory"] == str(amp_root)


def _init_minimal_db(db_path: Path) -> None:
    from infra.db import open_db

    with open_db(db_path, write=True) as conn:
        conn.execute(
            "INSERT INTO memories (id, content, category, tier, source_file) "
            "VALUES ('m1', 'hello', 'lessons', 'hot', 'lessons/m1.md')"
        )
        conn.commit()
