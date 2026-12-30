"""Regression tests for CW-R1-K8 (Kernel scheduler hygiene).

Verifies:
1. scheduler.log rotates via RotatingFileHandler at maxBytes with bounded backupCount.
2. Fast completed ticks emit 0 INFO/WARNING lines; slow ticks emit INFO; failures emit WARNING.
3. cron_runs retention prunes only old cron_runs rows while leaving memories (and
   task_queue for cron_runs.cleanup_old) untouched; rejects invalid retention days.
4. MCP_SEARCH routine log is emitted at DEBUG, not WARNING.
5. Every job in cron/jobs.py has freq >= 5m and offset_min % 5 == 0, and _is_due
   dispatches every job on its exact expected schedule on a */5 cron grid.
6. install_crontab.sh keeps */5 * * * * and separates residual stderr from scheduler.log.
"""

from __future__ import annotations

import logging
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class TestSchedulerLoggingHygiene:
    def test_rotating_file_handler_rotates_at_max_bytes(self, tmp_path: Path) -> None:
        from cron import scheduler

        log_path = tmp_path / "scheduler.log"
        handler = scheduler._configure_logging(
            console_only=False,
            log_path=log_path,
            max_bytes=256,
            backup_count=2,
            debug_enabled=False,
        )
        try:
            assert isinstance(handler, RotatingFileHandler)
            assert handler.maxBytes == 256
            assert handler.backupCount == 2

            for i in range(40):
                scheduler._log_job_result(
                    f"job_{i}",
                    {"status": "completed", "duration_ms": 1500},
                    slow_threshold_ms=1000,
                )
            handler.flush()
        finally:
            scheduler._close_and_clear_logger_handlers(scheduler.logger)

        assert log_path.exists()
        assert (tmp_path / "scheduler.log.1").exists()
        assert (tmp_path / "scheduler.log.2").exists()
        assert not (tmp_path / "scheduler.log.3").exists()
        assert log_path.stat().st_size <= 256

    def test_fast_ticks_emit_no_info_while_slow_and_error_emit(self, tmp_path: Path) -> None:
        from cron import scheduler

        log_path = tmp_path / "scheduler.log"
        handler = scheduler._configure_logging(
            console_only=False,
            log_path=log_path,
            max_bytes=10_000,
            backup_count=2,
            debug_enabled=False,
        )
        try:
            scheduler.logger.debug("[scheduler] running fast_job...")
            scheduler._log_job_result(
                "fast_job",
                {"status": "completed", "duration_ms": 42},
                slow_threshold_ms=1000,
            )
            handler.flush()
            assert log_path.read_text(encoding="utf-8") == ""

            scheduler._log_job_result(
                "slow_job",
                {"status": "completed", "duration_ms": 1250},
                slow_threshold_ms=1000,
            )
            scheduler._log_job_result(
                "failed_job",
                {"status": "failed", "duration_ms": 12, "error": "boom"},
                slow_threshold_ms=1000,
            )
            handler.flush()
            content = log_path.read_text(encoding="utf-8")
        finally:
            scheduler._close_and_clear_logger_handlers(scheduler.logger)

        lines = [ln for ln in content.splitlines() if ln.strip()]
        assert len(lines) == 2
        assert "INFO" in lines[0] and "slow_job" in lines[0] and "1250ms" in lines[0]
        assert "WARNING" in lines[1] and "failed_job" in lines[1] and "boom" in lines[1]

    def test_debug_mode_emits_fast_ticks(self, tmp_path: Path) -> None:
        from cron import scheduler

        log_path = tmp_path / "scheduler.log"
        handler = scheduler._configure_logging(
            console_only=False,
            log_path=log_path,
            max_bytes=10_000,
            backup_count=1,
            debug_enabled=True,
        )
        try:
            scheduler._log_job_result(
                "fast_job",
                {"status": "completed", "duration_ms": 17},
                slow_threshold_ms=1000,
            )
            handler.flush()
            content = log_path.read_text(encoding="utf-8")
        finally:
            scheduler._close_and_clear_logger_handlers(scheduler.logger)

        assert "DEBUG" in content
        assert "fast_job" in content


class TestCronRunsRetention:
    def _seed_db(self, db_path: Path) -> None:
        from cron.cron_runs import _ensure_table

        _ensure_table(db_path)
        conn = sqlite3.connect(str(db_path))
        conn.executescript(
            """
            CREATE TABLE memories (
                id TEXT PRIMARY KEY,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE task_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_type TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                started_at TEXT,
                completed_at TEXT
            );
            """
        )
        conn.executemany(
            "INSERT INTO cron_runs (job_name, started_at, status, duration_ms) VALUES (?, ?, ?, ?)",
            [
                ("old_job", "2020-01-01 00:00:00", "completed", 10),
                ("old_failed", "2020-01-02 00:00:00", "failed", 25),
                ("mid_job", datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), "completed", 5),
                (
                    "edge_old",
                    (datetime.now(timezone.utc) - timedelta(days=20)).strftime("%Y-%m-%d %H:%M:%S"),
                    "completed",
                    8,
                ),
            ],
        )
        conn.execute(
            "INSERT INTO memories (id, content, created_at) VALUES (?, ?, ?)",
            ("mem/ancient", "keep me forever", "2019-01-01 00:00:00"),
        )
        conn.execute(
            "INSERT INTO task_queue (task_type, status, created_at) VALUES (?, ?, ?)",
            ("cron_health_check", "completed", "2019-01-01 00:00:00"),
        )
        conn.commit()
        conn.close()

    def test_cleanup_old_prunes_cron_runs_only_and_validates_days(self, tmp_path: Path) -> None:
        from cron.cron_runs import cleanup_old

        db_path = tmp_path / "memory.db"
        self._seed_db(db_path)

        bad_inputs: list[Any] = [True, False, 0, -5, "14"]
        for bad in bad_inputs:
            with pytest.raises(ValueError):
                cleanup_old(days=bad, db_path=db_path)

        deleted = cleanup_old(days=14, db_path=db_path)
        assert deleted == 3

        conn = sqlite3.connect(str(db_path))
        remaining_runs = [r[0] for r in conn.execute("SELECT job_name FROM cron_runs").fetchall()]
        memories = conn.execute("SELECT id FROM memories").fetchall()
        tasks = conn.execute("SELECT task_type FROM task_queue").fetchall()
        conn.close()

        assert remaining_runs == ["mid_job"]
        assert memories == [("mem/ancient",)]
        assert tasks == [("cron_health_check",)]

    def test_daily_telemetry_retention_prunes_cron_runs_keeps_memories(self, tmp_path: Path) -> None:
        from infra.telemetry_retention import run_telemetry_retention

        db_path = tmp_path / "memory.db"
        self._seed_db(db_path)

        report = run_telemetry_retention(
            db_path,
            ttls={"cron_runs": 14},
            rollup=True,
            optimize=False,
        )
        assert report["tables"]["cron_runs"]["deleted"] == 3

        conn = sqlite3.connect(str(db_path))
        remaining_runs = [r[0] for r in conn.execute("SELECT job_name FROM cron_runs").fetchall()]
        memories = conn.execute("SELECT id FROM memories").fetchall()
        rollup_cnt = conn.execute(
            "SELECT SUM(total_count) FROM telemetry_daily_rollup WHERE source_table = 'cron_runs'"
        ).fetchone()[0]
        conn.close()

        assert remaining_runs == ["mid_job"]
        assert memories == [("mem/ancient",)]
        assert rollup_cnt == 3


class TestMcpSearchLogLevel:
    def test_mcp_search_logs_at_debug_not_warning(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        from mcp_surface import mcp_search

        monkeypatch.setattr(mcp_search, "_resolve_memory_dir", lambda: tmp_path)
        monkeypatch.delenv("GLOBAL_MEM_DIR", raising=False)
        monkeypatch.setenv("MEMORY_DB_PATH", str(tmp_path / "memory.db"))
        monkeypatch.setattr(mcp_search, "_record_spaced_repetition", lambda *_a, **_kw: None)

        with caplog.at_level(logging.DEBUG, logger=mcp_search.__name__):
            out = mcp_search.memory_search("hygiene check")

        assert "No memories matched" in out
        mcp_records = [r for r in caplog.records if "MCP_SEARCH:" in r.getMessage()]
        assert len(mcp_records) == 1
        assert mcp_records[0].levelno == logging.DEBUG
        assert not any(r.levelno >= logging.WARNING and "MCP_SEARCH:" in r.getMessage() for r in caplog.records)


class TestCronGridAlignmentAndDispatch:
    def test_all_jobs_are_5m_aligned_with_no_sub_5m_jobs(self) -> None:
        from cron.jobs import JOBS

        allowed_freqs = {"5m", "15m", "30m", "1h", "6h", "1d", "1w", "1m"}
        assert len(JOBS) > 0
        for name, job in JOBS.items():
            freq = job.get("freq")
            offset = job.get("offset_min", 0)
            assert freq in allowed_freqs, f"{name} has unexpected freq={freq!r}"
            assert isinstance(offset, int) and not isinstance(offset, bool)
            assert offset % 5 == 0, f"{name} offset_min={offset} is not aligned to 5-min grid"

    def test_is_due_dispatches_every_job_on_expected_5m_grid(self) -> None:
        from cron.jobs import JOBS
        from cron.scheduler import _is_due

        # Anchor on 2026-06-01 (Monday, weekday()==0, dom==1).
        for name, job in JOBS.items():
            freq = job["freq"]
            offset = job.get("offset_min", 0)
            if freq == "5m":
                due_dt = datetime(2026, 6, 1, 0, offset % 5, tzinfo=timezone.utc)
                miss_dt = due_dt + timedelta(minutes=1)
            elif freq == "15m":
                due_dt = datetime(2026, 6, 1, 0, offset % 15, tzinfo=timezone.utc)
                miss_dt = due_dt + timedelta(minutes=5)
            elif freq == "30m":
                due_dt = datetime(2026, 6, 1, 0, offset % 30, tzinfo=timezone.utc)
                miss_dt = due_dt + timedelta(minutes=5)
            elif freq == "1h":
                due_dt = datetime(2026, 6, 1, 0, offset % 60, tzinfo=timezone.utc)
                miss_dt = due_dt + timedelta(minutes=5)
            elif freq == "6h":
                due_dt = datetime(2026, 6, 1, 6, offset % 60, tzinfo=timezone.utc)
                miss_dt = datetime(2026, 6, 1, 7, offset % 60, tzinfo=timezone.utc)
            elif freq == "1d":
                target = offset % 1440
                due_dt = datetime(2026, 6, 1, target // 60, target % 60, tzinfo=timezone.utc)
                miss_dt = due_dt + timedelta(minutes=5)
            elif freq == "1w":
                dow = job.get("dow", 0)
                target = offset % 1440
                due_dt = datetime(2026, 6, 1 + dow, target // 60, target % 60, tzinfo=timezone.utc)
                miss_dt = due_dt + timedelta(minutes=5)
            elif freq == "1m":
                dom = job.get("dom", 1)
                target = offset % 1440
                due_dt = datetime(2026, 6, dom, target // 60, target % 60, tzinfo=timezone.utc)
                miss_dt = due_dt + timedelta(minutes=5)
            else:
                pytest.fail(f"Unhandled freq {freq!r} for {name}")

            assert due_dt.minute % 5 == 0, f"{name} expected due minute not on */5 grid: {due_dt}"
            assert _is_due(job, due_dt) is True, f"{name} failed to fire at {due_dt}"
            assert _is_due(job, miss_dt) is False, f"{name} unexpectedly fired at {miss_dt}"

    def test_install_crontab_uses_5m_grid_and_separate_stderr_log(self, tmp_path: Path) -> None:
        script = REPO_ROOT / "cron" / "install_crontab.sh"
        res = subprocess.run(
            ["bash", str(script), "--dry-run"],
            capture_output=True,
            text=True,
            env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "TMPDIR": str(tmp_path)},
            timeout=15,
        )
        assert res.returncode == 0, res.stderr
        assert "*/5 *  *   *   *" in res.stdout
        assert "scheduler.stderr.log" in res.stdout
        assert ">> $LOG_DIR/scheduler.log" not in res.stdout
        assert "scheduler.log 2>&1" not in res.stdout


class TestDeferredKernelK8Hardening:
    @pytest.mark.parametrize("bad_val", [0, -1, True, False, "2"])
    def test_configure_logging_rejects_invalid_backup_count_and_max_bytes(
        self, tmp_path: Path, bad_val: Any
    ) -> None:
        from cron import scheduler

        with pytest.raises(ValueError, match="backup_count"):
            scheduler._configure_logging(
                console_only=False,
                log_path=tmp_path / "scheduler.log",
                backup_count=bad_val,
            )
        with pytest.raises(ValueError, match="max_bytes"):
            scheduler._configure_logging(
                console_only=False,
                log_path=tmp_path / "scheduler.log",
                max_bytes=bad_val,
            )

    def test_configure_logging_env_backup_count_min_is_one(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cron import scheduler

        monkeypatch.setenv("MEMORY_SCHEDULER_LOG_BACKUP_COUNT", "0")
        handler = scheduler._configure_logging(
            console_only=False,
            log_path=tmp_path / "scheduler.log",
            debug_enabled=False,
        )
        try:
            assert isinstance(handler, RotatingFileHandler)
            assert handler.backupCount == scheduler.SCHEDULER_LOG_BACKUP_COUNT
            assert handler.backupCount >= 1
        finally:
            scheduler._close_and_clear_logger_handlers(scheduler.logger)

    def test_configure_logging_catches_value_error_from_path_resolver(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cron import scheduler

        def _boom() -> Path:
            raise ValueError("bad log path")

        monkeypatch.setattr(scheduler, "_resolve_scheduler_log_path", _boom)
        handler = scheduler._configure_logging(console_only=False, debug_enabled=False)
        try:
            assert isinstance(handler, logging.StreamHandler)
            assert not isinstance(handler, RotatingFileHandler)
        finally:
            scheduler._close_and_clear_logger_handlers(scheduler.logger)

    def test_main_configures_file_logging_after_sched_lock(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cron import scheduler

        order: list[str] = []
        monkeypatch.setattr(sys, "argv", ["scheduler.py"])
        monkeypatch.delenv("MEMORY_CRON_NO_FLOCK", raising=False)
        monkeypatch.setattr(scheduler, "_sched_lock", lambda *_a, **_kw: order.append("lock"))
        monkeypatch.setattr(
            scheduler,
            "_configure_logging",
            lambda *, console_only, **_kw: order.append(f"log:{console_only}"),
        )
        monkeypatch.setattr(scheduler, "get_due_jobs", lambda _now: [])

        assert scheduler.main() == 0
        assert order == ["lock", "log:False"]

    def test_run_job_includes_error_and_duration_ms_on_failures(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cron import scheduler

        script = tmp_path / "fail_job.py"
        script.write_text("import sys; sys.stderr.write('kaboom'); sys.exit(2)\n")
        monkeypatch.setattr(scheduler, "REPO_ROOT", tmp_path)

        res_fail = scheduler._run_job("fail", {"script": "fail_job.py", "timeout": 10})
        assert res_fail["status"] == "failed"
        assert "duration_ms" in res_fail
        assert "error" in res_fail and "exit code 2" in res_fail["error"]

        def _raise_timeout(*_a: Any, **_kw: Any) -> Any:
            raise subprocess.TimeoutExpired(cmd=["x"], timeout=1)

        monkeypatch.setattr(subprocess, "run", _raise_timeout)
        res_timeout = scheduler._run_job("to", {"script": "fail_job.py", "timeout": 1})
        assert res_timeout["status"] == "failed"
        assert "duration_ms" in res_timeout
        assert "timeout" in res_timeout["error"]

        def _raise_runtime(*_a: Any, **_kw: Any) -> Any:
            raise RuntimeError("boom-exc")

        monkeypatch.setattr(subprocess, "run", _raise_runtime)
        res_exc = scheduler._run_job("exc", {"script": "fail_job.py", "timeout": 1})
        assert res_exc["status"] == "failed"
        assert "duration_ms" in res_exc
        assert res_exc["error"] == "boom-exc"
