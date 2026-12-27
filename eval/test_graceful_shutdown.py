"""Tests for graceful worker shutdown (SIGTERM/SIGINT handlers).

Step 3 of the Cron Pipeline Maturity plan:
  background/background_worker.py — _handle_signal, _shutdown_force_exit,
  _cleanup_task_artifacts, and the _SHUTDOWN_GRACE_S constant.
"""

import signal
import threading


import background.background_worker as _bw

from background.background_worker import (
    _SHUTDOWN_GRACE_S,
    _cleanup_task_artifacts,
    _handle_signal,
    _shutdown_force_exit,
)


def test_shutdown_grace_s_default():
    assert _SHUTDOWN_GRACE_S == 10


def test_shutdown_grace_s_from_env(monkeypatch):
    import importlib
    import background.background_worker as bw

    orig_grace = bw._SHUTDOWN_GRACE_S
    try:
        monkeypatch.setenv("MEMORY_WORKER_SHUTDOWN_GRACE_S", "30")
        importlib.reload(bw)
        assert bw._SHUTDOWN_GRACE_S == 30
    finally:
        monkeypatch.undo()
        importlib.reload(bw)
        bw._SHUTDOWN_GRACE_S = orig_grace


def test_handle_signal_sets_shutdown():
    _shutdown_orig = _bw._shutdown
    try:
        _handle_signal(signal.SIGTERM, None)
        assert _bw._shutdown is True
    finally:
        _bw._shutdown = _shutdown_orig
        _bw._RECONCILER_SHUTDOWN.clear()


def test_handle_signal_idempotent():
    _shutdown_orig = _bw._shutdown
    try:
        _handle_signal(signal.SIGTERM, None)
        first = _bw._shutdown
        _handle_signal(signal.SIGTERM, None)
        assert first is True
        assert _bw._shutdown is True
    finally:
        _bw._shutdown = _shutdown_orig
        _bw._RECONCILER_SHUTDOWN.clear()


def test_shutdown_force_exit_does_not_fire_before_grace(monkeypatch):
    _shutdown_orig = _bw._shutdown
    entered_sleep = threading.Event()
    release_sleep = threading.Event()
    sleep_args: list[float] = []
    exit_codes: list[object] = []

    def _controlled_sleep(secs: float) -> None:
        sleep_args.append(secs)
        entered_sleep.set()
        release_sleep.wait(timeout=2.0)

    def _run_force_exit() -> None:
        try:
            _shutdown_force_exit()
        except SystemExit as exc:
            exit_codes.append(exc.code)

    monkeypatch.setattr(_bw.time, "sleep", _controlled_sleep)
    try:
        _bw._shutdown = True
        thread = threading.Thread(target=_run_force_exit, daemon=True)
        thread.start()
        assert entered_sleep.wait(timeout=2.0), "_shutdown_force_exit never slept for grace period"
        assert sleep_args == [_bw._SHUTDOWN_GRACE_S]
        assert exit_codes == [], "_shutdown_force_exit exited before grace sleep completed"
        assert thread.is_alive()
        release_sleep.set()
        thread.join(timeout=2.0)
        assert not thread.is_alive(), "_shutdown_force_exit thread leaked"
        assert exit_codes == [1]
    finally:
        release_sleep.set()
        _bw._shutdown = _shutdown_orig
        _bw._RECONCILER_SHUTDOWN.clear()


def test_cleanup_task_artifacts_removes_temp_dir(tmp_path):
    temp_dir = tmp_path / "subproc_work"
    temp_dir.mkdir(parents=True)
    (temp_dir / "output.json").write_text("{}")
    _cleanup_task_artifacts("run_script", {"temp_dir": str(temp_dir)})
    assert not temp_dir.exists()


def test_cleanup_task_artifacts_handles_missing_dir():
    _cleanup_task_artifacts("run_script", {"temp_dir": "/nonexistent/12345"})


def test_cleanup_task_artifacts_handles_empty_payload():
    _cleanup_task_artifacts("test_type", {})


def test_cleanup_task_artifacts_uses_working_dir_fallback(tmp_path):
    temp_dir = tmp_path / "working"
    temp_dir.mkdir(parents=True)
    (temp_dir / "data.bin").write_text("x")
    _cleanup_task_artifacts("test_type", {"working_dir": str(temp_dir)})
    assert not temp_dir.exists()
