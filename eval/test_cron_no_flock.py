"""Tests for Step 8 — lock-free mode (feat/cron-pipeline-no-flock).

The pipeline-coverage health check (cron_pipeline_health.py) makes
overlapping scheduler/worker runs observable + recoverable, so the
process-singleton flocks can be skipped via MEMORY_CRON_NO_FLOCK=1
(or --no-flock for the scheduler). Flock stays the default.

Strategy: a flock lock is released when the holder process exits, so we
cannot inspect the lock file after the run. Instead we spawn a *holder*
that acquires the lock and keeps it alive, then assert a concurrent
scheduler/worker invocation is "skipped" under the default (flock on) and
runs freely under MEMORY_CRON_NO_FLOCK=1 / --no-flock.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

SCHED_LOCK = "cron_pipeline_scheduler"
WORKER_LOCK = "background_worker_drain"


def _holder_script(lock_name: str, hold_s: float) -> str:
    """Python source that acquires the named flock, signals readiness, and holds it."""
    return (
        "import sys, time\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from cron._flock import acquire_lock_or_exit\n"
        "acquire_lock_or_exit(sys.argv[2])\n"
        "print('LOCKED', flush=True)\n"
        "time.sleep(float(sys.argv[3]))\n"
    )


def _iso_env(tmp_path: Path, env_extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env["GLOBAL_MEM_DIR"] = str(tmp_path)
    env["MEMORY_DB_PATH"] = str(tmp_path / "memory.db")
    if env_extra:
        env.update(env_extra)
    return env


def _spawn_holder(lock_name: str, tmp_path: Path, hold_s: float = 15.0):
    holder = _holder_script(lock_name, hold_s)
    p = subprocess.Popen(
        [sys.executable, "-c", holder, str(REPO_ROOT), lock_name, str(hold_s)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        cwd=str(REPO_ROOT),
        env=_iso_env(tmp_path),
    )
    assert p.stdout is not None
    ready = p.stdout.readline().strip()
    if ready != "LOCKED":
        p.kill()
        p.wait()
        raise RuntimeError(f"flock holder for {lock_name} failed to signal ready (got {ready!r})")
    return p


def _run_scheduler(args, tmp_path: Path, env_extra=None, timeout=20.0):
    return subprocess.run(
        [sys.executable, "cron/scheduler.py", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=str(REPO_ROOT),
        env=_iso_env(tmp_path, env_extra),
    )


def _run_worker(args, tmp_path: Path, env_extra=None, timeout=30.0):
    return subprocess.run(
        [sys.executable, "background/background_worker.py", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=str(REPO_ROOT),
        env=_iso_env(tmp_path, env_extra),
    )


def _skipped(out: str) -> bool:
    return "skipped" in out.lower()


# --------------------------------------------------------------------------
# Scheduler
# --------------------------------------------------------------------------

def test_scheduler_default_respects_external_lock(tmp_path: Path) -> None:
    """With a held scheduler lock, a default scheduler run is skipped."""
    holder = _spawn_holder(SCHED_LOCK, tmp_path)
    try:
        res = _run_scheduler(["--dry-run"], tmp_path)
        assert res.returncode == 0
        assert _skipped(res.stdout + res.stderr), (
            f"expected scheduler to skip while lock held: {res.stdout}{res.stderr}"
        )
    finally:
        holder.kill()
        holder.wait()


def test_scheduler_no_flock_flag_ignores_external_lock(tmp_path: Path) -> None:
    """With --no-flock, the scheduler runs even while the lock is held."""
    holder = _spawn_holder(SCHED_LOCK, tmp_path)
    try:
        res = _run_scheduler(["--no-flock", "--list"], tmp_path)
        assert res.returncode == 0
        assert not _skipped(res.stdout + res.stderr), (
            f"--no-flock must ignore the held lock: {res.stdout}{res.stderr}"
        )
    finally:
        holder.kill()
        holder.wait()


def test_scheduler_env_no_flock_ignores_external_lock(tmp_path: Path) -> None:
    """With MEMORY_CRON_NO_FLOCK=1, the scheduler runs despite a held lock."""
    holder = _spawn_holder(SCHED_LOCK, tmp_path)
    try:
        res = _run_scheduler(["--list"], tmp_path, {"MEMORY_CRON_NO_FLOCK": "1"})
        assert res.returncode == 0
        assert not _skipped(res.stdout + res.stderr), (
            f"MEMORY_CRON_NO_FLOCK=1 must ignore the held lock: "
            f"{res.stdout}{res.stderr}"
        )
    finally:
        holder.kill()
        holder.wait()


def test_scheduler_env_no_flock_disabled_keeps_lock(tmp_path: Path) -> None:
    """MEMORY_CRON_NO_FLOCK=0 keeps the default lock behaviour."""
    holder = _spawn_holder(SCHED_LOCK, tmp_path)
    try:
        res = _run_scheduler(["--dry-run"], tmp_path, {"MEMORY_CRON_NO_FLOCK": "0"})
        assert res.returncode == 0
        assert _skipped(res.stdout + res.stderr), (
            f"MEMORY_CRON_NO_FLOCK=0 must keep the lock: {res.stdout}{res.stderr}"
        )
    finally:
        holder.kill()
        holder.wait()


# --------------------------------------------------------------------------
# Worker
# --------------------------------------------------------------------------

def test_worker_default_respects_external_lock(tmp_path: Path) -> None:
    """With a held worker lock, a default worker run is skipped."""
    holder = _spawn_holder(WORKER_LOCK, tmp_path)
    try:
        res = _run_worker(["--once", "--type", "cron_pipeline_sentinel"], tmp_path)
        assert _skipped(res.stdout + res.stderr), (
            f"expected worker to skip while lock held: rc={res.returncode} "
            f"{res.stdout}{res.stderr}"
        )
    finally:
        holder.kill()
        holder.wait()


def test_worker_env_no_flock_ignores_external_lock(tmp_path: Path) -> None:
    """With MEMORY_CRON_NO_FLOCK=1, the worker runs despite a held lock."""
    holder = _spawn_holder(WORKER_LOCK, tmp_path)
    try:
        res = _run_worker(
            ["--once", "--type", "cron_pipeline_sentinel"],
            tmp_path,
            {"MEMORY_CRON_NO_FLOCK": "1"},
        )
        assert not _skipped(res.stdout + res.stderr), (
            f"MEMORY_CRON_NO_FLOCK=1 must ignore the held lock: "
            f"rc={res.returncode} {res.stdout}{res.stderr}"
        )
    finally:
        holder.kill()
        holder.wait()


def test_jobs_background_worker_coexists_with_launchd_daemon(tmp_path: Path) -> None:
    """The cron/jobs.py entry point (--drain --max-tasks=50) must exit 0 as a
    clean no-op when the launchd daemon already holds the background_worker
    flock. This is the two-mode singleton-cron + launchd coexistence path:
    an install that skips launchd relies on this cron job, while an install
    that runs launchd must see this tick skip without double-draining.
    """
    holder = _spawn_holder(WORKER_LOCK, tmp_path)
    try:
        res = _run_worker(
            ["--drain", "--max-tasks=50"],
            tmp_path,
            {"MEMORY_LLM_EXTRACTION": "0"},
            timeout=40.0,
        )
        assert res.returncode == 0, (
            f"cron --drain tick must exit 0 under flock contention: "
            f"rc={res.returncode} {res.stdout}{res.stderr}"
        )
        assert _skipped(res.stdout + res.stderr), (
            f"cron --drain tick must skip (not do work) while launchd daemon "
            f"holds the lock: {res.stdout}{res.stderr}"
        )
    finally:
        holder.kill()
        holder.wait()
