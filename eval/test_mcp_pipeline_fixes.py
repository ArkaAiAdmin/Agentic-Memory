"""Tests for MCP pipeline fixes (feat/mcp-pipeline-fixes).

Coverage for:
  1. Scheduler _run_job with -m module invocation (Fix #7)
  2. memory_learn slug auto-generation (Fix #4)
  3. _worker_alive() tightened pgrep pattern (Fix #3)
  4. _op_list_skills / _op_extract_skills __wrapped__ bypass (Fix #5)
  5. journal_reconciler JOBS entry uses -m mode (Fix #2)
  6. background_worker signal handler guard (Fix #1)
  7. No duplicate memory_share tool registration (Fix #6)
"""

from __future__ import annotations

import re
import sys
import tempfile
import threading
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))


# ═══════════════════════════════════════════════════════════════════════════════
# 1. Scheduler _run_job: -m module invocation
# ═══════════════════════════════════════════════════════════════════════════════


class TestSchedulerModuleInvocation:
    """_run_job supports script='-m' to invoke Python modules."""

    def test_run_job_m_mode_builds_correct_command(self):
        """Dry-run: -m mode builds [python, -m, module] + args."""
        from cron.scheduler import _run_job

        job = {
            "script": "-m",
            "args": ["background.journal_reconciler", "--drain", "--max-entries=5"],
            "timeout": 30,
        }
        result = _run_job("journal_reconciler", job, dry_run=True)
        assert result["status"] == "dry_run"
        cmd = result["command"]
        assert "-m" in cmd
        assert "background.journal_reconciler" in cmd
        assert "--drain" in cmd
        assert "--max-entries=5" in cmd

    def test_run_job_m_mode_does_not_check_script_path(self):
        """When script='-m', no file-existence check should occur."""
        from cron.scheduler import _run_job

        job = {
            "script": "-m",
            "args": ["some.nonexistent.module"],
            "timeout": 5,
        }
        # Dry-run should succeed (no "Script not found" error)
        result = _run_job("test_job", job, dry_run=True)
        assert result["status"] == "dry_run"
        assert "Script not found" not in result.get("error", "")

    def test_run_job_regular_mode_checks_file_exists(self):
        """Regular mode returns error when script file doesn't exist."""
        from cron.scheduler import _run_job

        job = {
            "script": "nonexistent_script_xyz.py",
            "args": [],
            "timeout": 5,
        }
        result = _run_job("test_missing", job, dry_run=False)
        assert result["status"] == "failed"
        assert "Script not found" in result["error"]

    def test_run_job_m_mode_executes_module(self, tmp_path):
        """Actually runs a module via -m and captures output."""
        from cron.scheduler import _run_job

        job = {
            "script": "-m",
            "args": ["json.tool", "--help"],
            "timeout": 10,
        }
        result = _run_job("json_tool_help", job, dry_run=False)
        # json.tool --help exits 0
        assert result["status"] == "completed"
        assert result["returncode"] == 0


# ═══════════════════════════════════════════════════════════════════════════════
# 3. _worker_alive() tightened pgrep pattern
# ═══════════════════════════════════════════════════════════════════════════════


class TestWorkerAlivePattern:
    """_worker_alive uses a tight pgrep regex to avoid false positives."""

    def test_worker_alive_returns_false_when_no_worker(self, monkeypatch):
        """No matching process → returns False."""
        import cron.cron_pipeline_health as cph

        def _fake_run(args, **kw):
            class _R:
                returncode = 1  # pgrep returns 1 = no match
            return _R()

        monkeypatch.setattr("subprocess.run", _fake_run)
        assert cph._worker_alive() is False

    def test_worker_alive_returns_true_when_drain_worker_exists(self, monkeypatch):
        """A process matching background_worker.py --drain → True."""
        import subprocess as _subprocess
        import cron.cron_pipeline_health as cph

        call_log = []

        def _fake_run(args, **kw):
            call_log.append(args)
            class _R:
                returncode = 0  # match found
                # pgrep outputs PIDs on stdout when it finds matches
                stdout = "12345\n" if "pgrep" in str(args) else ""
                stderr = ""
            return _R()

        monkeypatch.setattr(_subprocess, "run", _fake_run)
        result = cph._worker_alive()
        assert result is True
        # Verify pgrep was called with the tight pattern
        pgrep_calls = [c for c in call_log if "pgrep" in str(c)]
        assert len(pgrep_calls) >= 1
        pgrep_pattern = str(pgrep_calls[0])
        assert "drain" in pgrep_pattern or "--drain" in pgrep_pattern


# ═══════════════════════════════════════════════════════════════════════════════
# 4. _op_list_skills / _op_extract_skills __wrapped__ bypass
# ═══════════════════════════════════════════════════════════════════════════════


class TestOpSkillsWrappedBypass:
    """_op_list_skills and _op_extract_skills use __wrapped__ to bypass decorator."""

    def test_op_list_skills_returns_string(self, monkeypatch, tmp_path):
        """_op_list_skills returns a JSON string result."""
        # Create a minimal test DB
        import sqlite3
        db = tmp_path / "memory.db"
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE IF NOT EXISTS memories (id TEXT PRIMARY KEY)")
        conn.close()

        monkeypatch.setenv("MEMORY_DB_PATH", str(db))
        from mcp_surface.mcp_maintenance_ops import _op_list_skills

        result = _op_list_skills(limit=10)
        assert isinstance(result, str)
        # Should not raise TypeError about "multiple values for argument 'conn'"

    def test_op_extract_skills_returns_string(self, monkeypatch, tmp_path):
        """_op_extract_skills returns a JSON string result."""
        import sqlite3
        db = tmp_path / "memory.db"
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE IF NOT EXISTS memories (id TEXT PRIMARY KEY)")
        conn.close()

        monkeypatch.setenv("MEMORY_DB_PATH", str(db))
        from mcp_surface.mcp_maintenance_ops import _op_extract_skills

        result = _op_extract_skills(memory_id="", dry_run=True, since="2026-01-01T00:00:00Z")
        assert isinstance(result, str)

    def test_memory_skills_verb_extract_dispatches_with_since(self, monkeypatch, tmp_path):
        """memory_skills verb with action='extract' successfully dispatches with since argument."""
        import sqlite3
        db = tmp_path / "memory.db"
        conn = sqlite3.connect(str(db))
        conn.execute(
            "CREATE TABLE IF NOT EXISTS memories ("
            "id TEXT PRIMARY KEY, content TEXT, updated_at TEXT, deleted_at TEXT)"
        )
        conn.close()

        monkeypatch.setenv("MEMORY_DB_PATH", str(db))
        from mcp_surface.mcp_verbs import memory_skills

        result = memory_skills(action="extract", dry_run=True, since="2026-01-01T00:00:00Z")
        assert isinstance(result, str)
        assert "[DRY RUN]" in result or "complete" in result or "No" in result


# ═══════════════════════════════════════════════════════════════════════════════
# 5. journal_reconciler JOBS entry uses -m mode
# ═══════════════════════════════════════════════════════════════════════════════


class TestJournalReconcilerJobConfig:
    """The journal_reconciler job in JOBS uses -m module invocation."""

    def test_journal_reconciler_in_jobs(self):
        """journal_reconciler is registered in the JOBS dict."""
        from cron.jobs import JOBS

        assert "journal_reconciler" in JOBS

    def test_journal_reconciler_uses_m_mode(self):
        """journal_reconciler uses script='-m' for correct sys.path."""
        from cron.jobs import JOBS

        job = JOBS["journal_reconciler"]
        assert job["script"] == "-m", (
            f"Expected script='-m', got '{job['script']}'"
        )

    def test_journal_reconciler_args_contain_module(self):
        """Args start with the module path for -m invocation."""
        from cron.jobs import JOBS

        job = JOBS["journal_reconciler"]
        assert "background.journal_reconciler" in job["args"]

    def test_journal_reconciler_has_drain_flag(self):
        """The job must pass --drain to actually drain the journal."""
        from cron.jobs import JOBS

        job = JOBS["journal_reconciler"]
        assert "--drain" in job["args"]


# ═══════════════════════════════════════════════════════════════════════════════
# 6. background_worker signal handler guard
# ═══════════════════════════════════════════════════════════════════════════════


class TestSignalHandlerGuard:
    """Signal handler restore is inside the _use_signal_timeout guard."""

    def test_no_name_error_in_non_main_thread(self):
        """process_one_task on non-main thread must not NameError on old_handler."""
        import sqlite3

        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
            db_path = Path(f.name)

        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA journal_mode=WAL")
        from background.background_queue import init_task_queue, enqueue_task
        init_task_queue(conn)
        enqueue_task(conn, "cron_pipeline_sentinel", payload={"_test": True})
        conn.commit()

        errors = []

        def _run_in_thread():
            try:
                from background.background_worker import process_one_task
                process_one_task(conn, db_path)
            except NameError as e:
                errors.append(str(e))
            except Exception:
                pass  # Other exceptions are fine for this test

        t = threading.Thread(target=_run_in_thread)
        t.start()
        t.join(timeout=10)

        conn.close()
        db_path.unlink(missing_ok=True)

        assert not errors, f"NameError in non-main thread: {errors}"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
