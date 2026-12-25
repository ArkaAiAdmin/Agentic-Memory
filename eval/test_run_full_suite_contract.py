"""Contract tests for eval/run_full_suite.py (BS-011, F-012, F-031).

Verifies that run_full_suite.py:
1. Exits non-zero when a child test file fails, errors, or segfaults.
2. Exits zero when all discovered test files pass.
3. Discovers test_*.py files from BOTH eval/ and tests/ (excluding eval/test_all_*.py).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
RUNNER = REPO_ROOT / "eval" / "run_full_suite.py"


def _run_suite_in_sandbox(sandbox_root: Path) -> subprocess.CompletedProcess[str]:
    """Copy eval/run_full_suite.py into sandbox_root/eval/ and execute it."""
    eval_dir = sandbox_root / "eval"
    eval_dir.mkdir(parents=True, exist_ok=True)
    runner_copy = eval_dir / "run_full_suite.py"
    runner_copy.write_text(RUNNER.read_text(encoding="utf-8"), encoding="utf-8")

    # Minimal _fixtures.py so run_full_suite.py doesn't touch real migrations
    (eval_dir / "__init__.py").write_text("", encoding="utf-8")
    (eval_dir / "_fixtures.py").write_text(
        "import sqlite3\n"
        "def bootstrap_temp_db_clean(p):\n"
        "    c = sqlite3.connect(str(p))\n"
        "    c.execute('CREATE TABLE IF NOT EXISTS memories (id TEXT PRIMARY KEY)')\n"
        "    c.commit()\n"
        "    c.close()\n",
        encoding="utf-8",
    )

    env = {
        **os.environ,
        "KMP_DUPLICATE_LIB_OK": "TRUE",
        "OMP_NUM_THREADS": "1",
        "OBJC_DISABLE_INITIALIZE_FORK_SAFETY": "YES",
        "HF_HUB_OFFLINE": "1",
        "SUITE_WORKERS": "2",
        "MEMORY_CONFIG_DIR": str(sandbox_root / "cfg"),
        "AGENTIC_MEMORY_DIR": str(sandbox_root / "cfg"),
    }
    return subprocess.run(
        [sys.executable, str(runner_copy)],
        cwd=str(sandbox_root),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_exits_nonzero_on_failed_test(tmp_path: Path):
    eval_dir = tmp_path / "eval"
    eval_dir.mkdir()
    (eval_dir / "test_boom.py").write_text(
        "def test_fail():\n    assert False, 'boom'\n",
        encoding="utf-8",
    )
    proc = _run_suite_in_sandbox(tmp_path)
    assert proc.returncode != 0, (
        f"run_full_suite.py exited 0 despite failing test!\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )


def test_exits_nonzero_on_collection_error(tmp_path: Path):
    eval_dir = tmp_path / "eval"
    eval_dir.mkdir()
    (eval_dir / "test_err.py").write_text(
        "raise RuntimeError('import error')\n",
        encoding="utf-8",
    )
    proc = _run_suite_in_sandbox(tmp_path)
    assert proc.returncode != 0, (
        f"run_full_suite.py exited 0 despite collection error!\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )


def test_exits_nonzero_on_segfault_marker(tmp_path: Path):
    eval_dir = tmp_path / "eval"
    eval_dir.mkdir()
    (eval_dir / "test_crash.py").write_text(
        "import os, signal\n"
        "def test_crash():\n"
        "    os.kill(os.getpid(), signal.SIGSEGV)\n",
        encoding="utf-8",
    )
    proc = _run_suite_in_sandbox(tmp_path)
    assert proc.returncode != 0, (
        f"run_full_suite.py exited 0 despite child SIGSEGV!\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )


def test_collects_tests_dir_and_exits_zero_when_green(tmp_path: Path):
    eval_dir = tmp_path / "eval"
    tests_dir = tmp_path / "tests"
    eval_dir.mkdir()
    tests_dir.mkdir()
    (eval_dir / "test_eval_ok.py").write_text(
        "def test_ok():\n    assert 1 == 1\n",
        encoding="utf-8",
    )
    (eval_dir / "test_all_ignored.py").write_text(
        "def test_should_be_ignored():\n    assert False\n",
        encoding="utf-8",
    )
    (tests_dir / "test_root_ok.py").write_text(
        "def test_root_passes():\n    assert 2 == 2\n",
        encoding="utf-8",
    )
    proc = _run_suite_in_sandbox(tmp_path)
    assert proc.returncode == 0, (
        f"expected rc=0, got {proc.returncode}\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    assert "test_root_ok.py" in proc.stdout, (
        f"run_full_suite.py did not collect tests/test_root_ok.py!\n"
        f"stdout:\n{proc.stdout}"
    )
    assert "test_all_ignored.py" not in proc.stdout
