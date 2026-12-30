"""Focused unit tests for R2-K4 (cron fast-paths) and R2-K5 (kg_extraction_stats TTL)."""

from __future__ import annotations

import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _make_fake_subprocess_run(calls: list[Any]):
    def _fake_run(cmd, *args, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    return _fake_run


def _spy_open_ro(monkeypatch: pytest.MonkeyPatch, scheduler_mod: Any):
    """Spy on sqlite3.connect calls made through scheduler._open_readonly_sqlite."""
    events: list[dict[str, Any]] = []
    real_connect = sqlite3.connect

    class _ConnProxy:
        def __init__(self, conn: sqlite3.Connection, rec: dict[str, Any]) -> None:
            self._conn = conn
            self._rec = rec

        def execute(self, sql: str, *args: Any, **kwargs: Any):
            if "query_only" in sql.lower():
                self._rec["query_only"] = True
            return self._conn.execute(sql, *args, **kwargs)

        def close(self) -> None:
            self._rec["closed"] = True
            self._conn.close()

        def __getattr__(self, name: str) -> Any:
            return getattr(self._conn, name)

    def _connect_spy(database: Any, *args: Any, **kwargs: Any):
        rec = {
            "database": str(database),
            "uri": bool(kwargs.get("uri", False)),
            "query_only": False,
            "closed": False,
        }
        events.append(rec)
        return _ConnProxy(real_connect(database, *args, **kwargs), rec)

    monkeypatch.setattr(sqlite3, "connect", _connect_spy)
    return events


def _init_reap_schema(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE shared_tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_type TEXT,
            status TEXT,
            assigned_to TEXT,
            description TEXT,
            created_at REAL,
            updated_at REAL
        );
        CREATE TABLE agent_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            status TEXT,
            created_at REAL
        );
        CREATE TABLE file_locks (
            path TEXT PRIMARY KEY,
            expires_at REAL
        );
        CREATE TABLE agent_heartbeats (
            agent_id TEXT PRIMARY KEY,
            last_heartbeat REAL
        );
        """
    )
    conn.commit()
    return conn


def _init_cloud_schema(db_path: Path, *, with_subscriptions: bool = True) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE deployments (
            deployment_id TEXT PRIMARY KEY,
            customer_id TEXT,
            tenant_id TEXT,
            status TEXT
        )
        """
    )
    if with_subscriptions:
        conn.execute(
            """
            CREATE TABLE subscriptions (
                subscription_id TEXT PRIMARY KEY,
                deployment_id TEXT,
                status TEXT
            )
            """
        )
    conn.commit()
    return conn


class TestR2K4DaemonWatchdogFastpath:
    def test_healthy_daemon_skips_subprocess_and_records_cron_runs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cron import cron_daemon_watchdog, cron_runs, scheduler

        db_path = tmp_path / "memory.db"
        cron_runs._ensure_table(db_path)
        calls: list[Any] = []
        monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
        monkeypatch.delenv("MEMORY_CRON_DAEMON_WATCHDOG_FASTPATH", raising=False)
        monkeypatch.setattr(cron_daemon_watchdog, "is_daemon_running", lambda: True)
        monkeypatch.setattr(subprocess, "run", _make_fake_subprocess_run(calls))

        res = scheduler._run_job(
            "daemon_watchdog",
            {"script": "cron/cron_daemon_watchdog.py", "timeout": 30},
        )
        assert res["status"] == "completed"
        assert calls == []

        conn = sqlite3.connect(str(db_path))
        try:
            row = conn.execute(
                "SELECT job_name, status, output FROM cron_runs ORDER BY id DESC LIMIT 1"
            ).fetchone()
        finally:
            conn.close()
        assert row is not None
        assert row[0] == "daemon_watchdog"
        assert row[1] == "completed"
        assert "daemon already running" in row[2]

    @pytest.mark.parametrize("mode", ["down", "raises"])
    def test_daemon_down_or_error_falls_through(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
    ) -> None:
        from cron import cron_daemon_watchdog, cron_runs, scheduler

        db_path = tmp_path / "memory.db"
        cron_runs._ensure_table(db_path)
        calls: list[Any] = []
        monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
        monkeypatch.delenv("MEMORY_CRON_DAEMON_WATCHDOG_FASTPATH", raising=False)
        if mode == "down":
            monkeypatch.setattr(cron_daemon_watchdog, "is_daemon_running", lambda: False)
        else:
            def _boom() -> bool:
                raise RuntimeError("lock probe failed")

            monkeypatch.setattr(cron_daemon_watchdog, "is_daemon_running", _boom)
        monkeypatch.setattr(subprocess, "run", _make_fake_subprocess_run(calls))

        res = scheduler._run_job(
            "daemon_watchdog",
            {"script": "cron/cron_daemon_watchdog.py", "timeout": 30},
        )
        assert res["status"] == "completed"
        assert len(calls) == 1

    @pytest.mark.parametrize("raw", ["0", "false", " FALSE ", "no", "off", "unknown"])
    def test_kill_switch_disables_fastpath(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: str
    ) -> None:
        from cron import cron_daemon_watchdog, cron_runs, scheduler

        db_path = tmp_path / "memory.db"
        cron_runs._ensure_table(db_path)
        calls: list[Any] = []
        monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
        monkeypatch.setenv("MEMORY_CRON_DAEMON_WATCHDOG_FASTPATH", raw)
        monkeypatch.setattr(cron_daemon_watchdog, "is_daemon_running", lambda: True)
        monkeypatch.setattr(subprocess, "run", _make_fake_subprocess_run(calls))

        scheduler._run_job(
            "daemon_watchdog",
            {"script": "cron/cron_daemon_watchdog.py", "timeout": 30},
        )
        assert len(calls) == 1

    @pytest.mark.parametrize("raw", ["", "  ", "1", " TRUE ", "Yes", "on"])
    def test_normalized_truthy_flags_enable_fastpath(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: str
    ) -> None:
        from cron import cron_daemon_watchdog, cron_runs, scheduler

        db_path = tmp_path / "memory.db"
        cron_runs._ensure_table(db_path)
        calls: list[Any] = []
        monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
        monkeypatch.setenv("MEMORY_CRON_DAEMON_WATCHDOG_FASTPATH", raw)
        monkeypatch.setattr(cron_daemon_watchdog, "is_daemon_running", lambda: True)
        monkeypatch.setattr(subprocess, "run", _make_fake_subprocess_run(calls))

        res = scheduler._run_job(
            "daemon_watchdog",
            {"script": "cron/cron_daemon_watchdog.py", "timeout": 30},
        )
        assert res["status"] == "completed"
        assert calls == []


class TestR2K4SyncUsageFastpath:
    def test_missing_cloud_db_skips_subprocess(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cron import cron_runs, scheduler

        db_path = tmp_path / "memory.db"
        cron_runs._ensure_table(db_path)
        calls: list[Any] = []
        monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
        monkeypatch.delenv("MEMORY_CRON_SYNC_USAGE_FASTPATH", raising=False)
        monkeypatch.setattr(subprocess, "run", _make_fake_subprocess_run(calls))

        res = scheduler._run_job(
            "sync_usage",
            {"script": "cron/cron_sync_usage.py", "timeout": 60},
        )
        assert res["status"] == "completed"
        assert calls == []
        assert "not found" in res["output"]

    @pytest.mark.parametrize("with_subscriptions", [True, False])
    def test_zero_deployments_skips_and_closes_ro_connection(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_subscriptions: bool
    ) -> None:
        from cron import cron_runs, scheduler

        db_path = tmp_path / "memory.db"
        cron_runs._ensure_table(db_path)
        cloud_db = tmp_path / "cloud_state.db"
        _init_cloud_schema(cloud_db, with_subscriptions=with_subscriptions).close()

        calls: list[Any] = []
        monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
        monkeypatch.delenv("MEMORY_CRON_SYNC_USAGE_FASTPATH", raising=False)
        monkeypatch.setattr(subprocess, "run", _make_fake_subprocess_run(calls))
        events = _spy_open_ro(monkeypatch, scheduler)

        res = scheduler._run_job(
            "sync_usage",
            {"script": "cron/cron_sync_usage.py", "timeout": 60},
        )
        assert res["status"] == "completed"
        assert calls == []
        ro_events = [e for e in events if "cloud_state.db" in e["database"]]
        assert len(ro_events) == 1
        assert ro_events[0]["uri"] is True
        assert "mode=ro" in ro_events[0]["database"]
        assert ro_events[0]["query_only"] is True
        assert ro_events[0]["closed"] is True

    def test_one_deployment_falls_through_and_closes_ro_connection(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cron import cron_runs, scheduler

        db_path = tmp_path / "memory.db"
        cron_runs._ensure_table(db_path)
        cloud_db = tmp_path / "cloud_state.db"
        conn = _init_cloud_schema(cloud_db)
        conn.execute("INSERT INTO deployments VALUES ('d1', 'c1', 't1', 'active')")
        conn.commit()
        conn.close()

        calls: list[Any] = []
        monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
        monkeypatch.delenv("MEMORY_CRON_SYNC_USAGE_FASTPATH", raising=False)
        monkeypatch.setattr(subprocess, "run", _make_fake_subprocess_run(calls))
        events = _spy_open_ro(monkeypatch, scheduler)

        scheduler._run_job(
            "sync_usage",
            {"script": "cron/cron_sync_usage.py", "timeout": 60},
        )
        assert len(calls) == 1
        ro_events = [e for e in events if "cloud_state.db" in e["database"]]
        assert len(ro_events) == 1 and ro_events[0]["closed"] is True

    def test_orphan_active_subscription_falls_through(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cron import cron_runs, scheduler

        db_path = tmp_path / "memory.db"
        cron_runs._ensure_table(db_path)
        cloud_db = tmp_path / "cloud_state.db"
        conn = _init_cloud_schema(cloud_db)
        conn.execute("INSERT INTO subscriptions VALUES ('s1', 'd_missing', 'active')")
        conn.commit()
        conn.close()

        calls: list[Any] = []
        monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
        monkeypatch.delenv("MEMORY_CRON_SYNC_USAGE_FASTPATH", raising=False)
        monkeypatch.setattr(subprocess, "run", _make_fake_subprocess_run(calls))

        scheduler._run_job(
            "sync_usage",
            {"script": "cron/cron_sync_usage.py", "timeout": 60},
        )
        assert len(calls) == 1

    def test_corrupt_cloud_db_and_kill_switch_fall_through(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cron import cron_runs, scheduler

        db_path = tmp_path / "memory.db"
        cron_runs._ensure_table(db_path)
        cloud_db = tmp_path / "cloud_state.db"
        cloud_db.write_bytes(b"not a valid sqlite database")

        calls: list[Any] = []
        monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
        monkeypatch.delenv("MEMORY_CRON_SYNC_USAGE_FASTPATH", raising=False)
        monkeypatch.setattr(subprocess, "run", _make_fake_subprocess_run(calls))
        events = _spy_open_ro(monkeypatch, scheduler)

        scheduler._run_job(
            "sync_usage",
            {"script": "cron/cron_sync_usage.py", "timeout": 60},
        )
        assert len(calls) == 1
        ro_events = [e for e in events if "cloud_state.db" in e["database"]]
        assert all(e["closed"] for e in ro_events)

        # Also check env kill-switch on a valid empty DB
        cloud_db.unlink()
        _init_cloud_schema(cloud_db).close()
        calls.clear()
        monkeypatch.setenv("MEMORY_CRON_SYNC_USAGE_FASTPATH", "nope")
        scheduler._run_job(
            "sync_usage",
            {"script": "cron/cron_sync_usage.py", "timeout": 60},
        )
        assert len(calls) == 1

    def test_relative_memory_db_path_resolves_against_repo_root(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cron import scheduler

        resolved = scheduler._resolve_memory_dir_for_precheck(
            {"MEMORY_DB_PATH": "rel_dir/memory.db"}
        )
        assert resolved == scheduler.REPO_ROOT / "rel_dir"


class TestR2K4ReapStaleTasksFastpath:
    def test_clean_db_skips_subprocess_and_closes_ro_connection(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cron import cron_runs, scheduler

        db_path = tmp_path / "memory.db"
        now = time.time()
        conn = _init_reap_schema(db_path)
        conn.execute("INSERT INTO shared_tasks (status, created_at, updated_at) VALUES ('active', ?, ?)", (now, now))
        conn.execute("INSERT INTO shared_tasks (status, created_at, updated_at) VALUES ('pending', ?, ?)", (now, now))
        conn.execute("INSERT INTO agent_messages (status, created_at) VALUES ('pending', ?)", (now,))
        conn.execute("INSERT INTO file_locks (path, expires_at) VALUES ('f.py', ?)", (now + 600,))
        conn.execute("INSERT INTO agent_heartbeats (agent_id, last_heartbeat) VALUES ('a1', ?)", (now,))
        conn.commit()
        conn.close()
        cron_runs._ensure_table(db_path)

        calls: list[Any] = []
        monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
        monkeypatch.delenv("MEMORY_CRON_REAP_STALE_FASTPATH", raising=False)
        monkeypatch.setattr(subprocess, "run", _make_fake_subprocess_run(calls))
        events = _spy_open_ro(monkeypatch, scheduler)

        res = scheduler._run_job(
            "reap_stale_tasks",
            {"script": "cron/cron_reap_stale_tasks.py", "timeout": 30},
        )
        assert res["status"] == "completed"
        assert calls == []
        ro_events = [e for e in events if e["uri"] and "mode=ro" in e["database"]]
        assert len(ro_events) == 1
        assert ro_events[0]["query_only"] is True
        assert ro_events[0]["closed"] is True

    @pytest.mark.parametrize(
        "stale_sql",
        [
            "INSERT INTO shared_tasks (status, created_at, updated_at) VALUES ('active', {now}, {now} - 601)",
            "INSERT INTO shared_tasks (status, created_at, updated_at) VALUES ('pending', {now} - 604801, {now})",
            "INSERT INTO agent_messages (status, created_at) VALUES ('pending', {now} - 604801)",
            "INSERT INTO file_locks (path, expires_at) VALUES ('locked.py', {now} - 1)",
            "INSERT INTO agent_heartbeats (agent_id, last_heartbeat) VALUES ('dead', {now} - 601)",
        ],
    )
    def test_each_stale_condition_falls_through(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stale_sql: str
    ) -> None:
        from cron import cron_runs, scheduler

        db_path = tmp_path / "memory.db"
        now = time.time()
        conn = _init_reap_schema(db_path)
        conn.execute(stale_sql.format(now=now))
        conn.commit()
        conn.close()
        cron_runs._ensure_table(db_path)

        calls: list[Any] = []
        monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
        monkeypatch.delenv("MEMORY_CRON_REAP_STALE_FASTPATH", raising=False)
        monkeypatch.setattr(subprocess, "run", _make_fake_subprocess_run(calls))
        events = _spy_open_ro(monkeypatch, scheduler)

        scheduler._run_job(
            "reap_stale_tasks",
            {"script": "cron/cron_reap_stale_tasks.py", "timeout": 30},
        )
        assert len(calls) == 1
        ro_events = [e for e in events if e["uri"] and "mode=ro" in e["database"]]
        assert len(ro_events) == 1 and ro_events[0]["closed"] is True

    @pytest.mark.parametrize("case", ["missing_db", "missing_table", "corrupt_db", "locked_db"])
    def test_error_conditions_fail_closed_and_close_ro_connection(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
    ) -> None:
        from cron import scheduler

        db_path = tmp_path / "memory.db"
        if case == "missing_table":
            sqlite3.connect(str(db_path)).close()
        elif case == "corrupt_db":
            db_path.write_bytes(b"corrupt")
        elif case == "locked_db":
            _init_reap_schema(db_path).close()
            # Trigger OperationalError via monkeypatched _open_readonly_sqlite raising locked
            def _raise_locked(*args: Any, **kwargs: Any):
                raise sqlite3.OperationalError("database is locked")

            monkeypatch.setattr(scheduler, "_open_readonly_sqlite", _raise_locked)

        calls: list[Any] = []
        monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
        monkeypatch.delenv("MEMORY_CRON_REAP_STALE_FASTPATH", raising=False)
        monkeypatch.setattr(subprocess, "run", _make_fake_subprocess_run(calls))
        events = _spy_open_ro(monkeypatch, scheduler) if case != "locked_db" else []

        scheduler._run_job(
            "reap_stale_tasks",
            {"script": "cron/cron_reap_stale_tasks.py", "timeout": 30},
        )
        assert len(calls) == 1
        assert all(e["closed"] for e in events if e["uri"] and "mode=ro" in e["database"])

    def test_kill_switch_disables_reap_fastpath(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cron import cron_runs, scheduler

        db_path = tmp_path / "memory.db"
        _init_reap_schema(db_path).close()
        cron_runs._ensure_table(db_path)

        calls: list[Any] = []
        monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
        monkeypatch.setenv("MEMORY_CRON_REAP_STALE_FASTPATH", "Off")
        monkeypatch.setattr(subprocess, "run", _make_fake_subprocess_run(calls))

        scheduler._run_job(
            "reap_stale_tasks",
            {"script": "cron/cron_reap_stale_tasks.py", "timeout": 30},
        )
        assert len(calls) == 1


class TestR2K5KgExtractionStatsRetention:
    def _seed_db(self, db_path: Path, now_ts: float) -> None:
        conn = sqlite3.connect(str(db_path))
        conn.executescript(
            """
            CREATE TABLE kg_extraction_stats (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                memory_id TEXT NOT NULL,
                entities_extracted INTEGER DEFAULT 0,
                regex_count INTEGER DEFAULT 0,
                llm_count INTEGER DEFAULT 0,
                duration_ms REAL DEFAULT 0,
                error TEXT,
                created_at REAL NOT NULL DEFAULT (strftime('%s', 'now'))
            );
            CREATE INDEX idx_kg_extraction_stats_created ON kg_extraction_stats(created_at);
            CREATE TABLE kg_facts (id INTEGER PRIMARY KEY, fact TEXT);
            CREATE TABLE kg_entities (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE kg_edges (id INTEGER PRIMARY KEY, rel TEXT);
            """
        )
        conn.executemany(
            "INSERT INTO kg_extraction_stats "
            "(memory_id, entities_extracted, regex_count, llm_count, duration_ms, error, created_at) "
            "VALUES (?, 2, 1, 1, ?, ?, ?)",
            [
                ("m/old-ok", 12.5, None, now_ts - 45 * 86400),
                ("m/old-err", 30.0, "timeout", now_ts - 45 * 86400),
                ("m/recent", 5.0, None, now_ts - 5 * 86400),
            ],
        )
        conn.execute("INSERT INTO kg_facts VALUES (1, 'keep-fact')")
        conn.execute("INSERT INTO kg_entities VALUES (1, 'keep-entity')")
        conn.execute("INSERT INTO kg_edges VALUES (1, 'keep-edge')")
        conn.commit()
        conn.close()

    def test_dry_run_and_prune_with_rollup_and_kg_tables_untouched(self, tmp_path: Path) -> None:
        from infra.telemetry_retention import run_telemetry_retention

        db_path = tmp_path / "memory.db"
        now_ts = 1_760_000_000.0
        self._seed_db(db_path, now_ts)

        # Verify query planner uses idx_kg_extraction_stats_created
        check = sqlite3.connect(str(db_path))
        eqp = " ".join(
            str(r[3])
            for r in check.execute(
                "EXPLAIN QUERY PLAN SELECT rowid FROM kg_extraction_stats WHERE created_at < ? LIMIT ?",
                (now_ts - 30 * 86400, 500),
            ).fetchall()
        )
        check.close()
        assert "idx_kg_extraction_stats_created" in eqp

        dry = run_telemetry_retention(db_path, dry_run=True, now_ts=now_ts, optimize=False)
        entry_dry = dry["tables"]["kg_extraction_stats"]
        assert entry_dry["ttl_days"] == 30
        assert entry_dry["eligible"] == 2
        assert entry_dry["deleted"] == 0

        res = run_telemetry_retention(
            db_path, dry_run=False, batch_size=1, now_ts=now_ts, optimize=False
        )
        entry = res["tables"]["kg_extraction_stats"]
        assert entry["eligible"] == 2
        assert entry["deleted"] == 2
        assert entry["batches"] == 2
        assert entry["rollup_buckets"] == 2

        check = sqlite3.connect(str(db_path))
        try:
            remaining = check.execute("SELECT memory_id FROM kg_extraction_stats").fetchall()
            assert remaining == [("m/recent",)]

            rollups = {
                r[0]: (r[1], r[2], r[3], r[4], r[5])
                for r in check.execute(
                    "SELECT bucket, total_count, error_count, latency_sum_ms, latency_count, max_latency_ms "
                    "FROM telemetry_daily_rollup WHERE source_table = 'kg_extraction_stats'"
                ).fetchall()
            }
            assert rollups["ok"] == (1, 0, 12.5, 1, 12.5)
            assert rollups["error"] == (1, 1, 30.0, 1, 30.0)

            assert check.execute("SELECT fact FROM kg_facts").fetchall() == [("keep-fact",)]
            assert check.execute("SELECT name FROM kg_entities").fetchall() == [("keep-entity",)]
            assert check.execute("SELECT rel FROM kg_edges").fetchall() == [("keep-edge",)]
        finally:
            check.close()

    def test_batch_size_capped_at_500_for_kg_extraction_stats(self, tmp_path: Path) -> None:
        from infra.telemetry_retention import run_telemetry_retention

        db_path = tmp_path / "memory.db"
        now_ts = 1_760_000_000.0
        self._seed_db(db_path, now_ts)
        conn = sqlite3.connect(str(db_path))
        conn.executemany(
            "INSERT INTO kg_extraction_stats (memory_id, created_at) VALUES (?, ?)",
            [(f"m/bulk-{i}", now_ts - 45 * 86400) for i in range(505)],
        )
        conn.commit()
        conn.close()

        res = run_telemetry_retention(
            db_path, dry_run=False, batch_size=900, now_ts=now_ts, optimize=False
        )
        entry = res["tables"]["kg_extraction_stats"]
        assert entry["deleted"] == 507
        assert entry["batches"] == 2

    def test_config_and_env_var_wiring(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from infra import config as cfg_mod
        from infra import telemetry_retention as tr

        monkeypatch.delenv("MEMORY_TTL_KG_EXTRACTION_STATS_DAYS", raising=False)
        assert cfg_mod.RetentionConfig().kg_extraction_stats_days == 30

        built_default = cfg_mod._build_config_from_toml({})
        assert built_default.retention.kg_extraction_stats_days == 30

        monkeypatch.setenv("MEMORY_TTL_KG_EXTRACTION_STATS_DAYS", "45")
        built_env = cfg_mod._build_config_from_toml({})
        assert built_env.retention.kg_extraction_stats_days == 45
        assert tr._resolve_ttls()["kg_extraction_stats"] == 45

    @pytest.mark.parametrize("bad", [True, False, 0, -1, -30, "30", 1.5])
    def test_rejects_invalid_ttl_overrides_locally(self, tmp_path: Path, bad: Any) -> None:
        from infra import config as cfg_mod
        from infra.telemetry_retention import run_telemetry_retention

        with pytest.raises(ValueError, match="positive integer"):
            run_telemetry_retention(
                tmp_path / "missing.db",
                ttls={"kg_extraction_stats": bad},
                dry_run=True,
            )

        with pytest.raises(ValueError, match="kg_extraction_stats_days"):
            cfg_mod.RetentionConfig(kg_extraction_stats_days=bad)

    @pytest.mark.parametrize("raw", ["0", "-5", "abc", "true", "false", "1.5"])
    def test_cli_parse_ttl_args_rejects_invalid_kg_extraction_stats(self, raw: str) -> None:
        from cron.cron_log_retention import _parse_ttl_args

        with pytest.raises(ValueError):
            _parse_ttl_args([f"kg_extraction_stats={raw}"])
