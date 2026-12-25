"""Unit tests for docker/healthcheck.py cron liveness and DB probes."""

from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from docker import healthcheck


def _write_proc_cmdline(proc_dir: Path, pid: int | str, argv: list[bytes]) -> Path:
    pid_dir = proc_dir / str(pid)
    pid_dir.mkdir(parents=True, exist_ok=True)
    cmdline = pid_dir / "cmdline"
    cmdline.write_bytes(b"\x00".join(argv) + b"\x00")
    return cmdline


def test_cron_alive_matches_argv_token(tmp_path: Path) -> None:
    _write_proc_cmdline(tmp_path, 4242, [b"python", b"/app/docker/cron_runner.py"])
    assert healthcheck.is_cron_runner_alive(proc_dir=tmp_path, exclude_pids=set()) is True


def test_cron_alive_matches_bare_script_name(tmp_path: Path) -> None:
    _write_proc_cmdline(tmp_path, 4243, [b"python3", b"cron_runner.py"])
    assert healthcheck.is_cron_runner_alive(proc_dir=tmp_path, exclude_pids=set()) is True


def test_cron_alive_excludes_self_and_parent_pids(tmp_path: Path) -> None:
    self_pid = os.getpid()
    parent_pid = os.getppid()
    _write_proc_cmdline(tmp_path, self_pid, [b"python", b"/app/docker/cron_runner.py"])
    _write_proc_cmdline(tmp_path, parent_pid, [b"/bin/sh", b"-c", b"cron_runner.py"])
    assert healthcheck.is_cron_runner_alive(proc_dir=tmp_path) is False


def test_cron_alive_ignores_substring_in_inline_script_and_lookalikes(tmp_path: Path) -> None:
    _write_proc_cmdline(
        tmp_path,
        5001,
        [b"python", b"-c", b"import sys; print('cron_runner.py')"],
    )
    _write_proc_cmdline(
        tmp_path,
        5002,
        [b"python", b"/app/docker/not_cron_runner.py"],
    )
    _write_proc_cmdline(tmp_path, "self", [b"cron_runner.py"])
    assert healthcheck.is_cron_runner_alive(proc_dir=tmp_path, exclude_pids=set()) is False


def test_cron_alive_survives_oserror_on_vanished_proc_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vanished = _write_proc_cmdline(tmp_path, 6001, [b"python", b"/app/docker/cron_runner.py"])
    alive = _write_proc_cmdline(tmp_path, 6002, [b"python", b"/app/docker/cron_runner.py"])
    orig_read_bytes = Path.read_bytes

    def _flaky_read_bytes(self: Path) -> bytes:
        if self == vanished:
            raise OSError("No such process")
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", _flaky_read_bytes)
    assert healthcheck.is_cron_runner_alive(proc_dir=tmp_path, exclude_pids=set()) is True

    alive.unlink()
    assert healthcheck.is_cron_runner_alive(proc_dir=tmp_path, exclude_pids=set()) is False


def test_check_db_readable_readonly(tmp_path: Path) -> None:
    db_path = tmp_path / "memory with spaces.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE memories (id TEXT PRIMARY KEY)")
    conn.commit()
    conn.close()

    assert healthcheck.check_db_readable(str(db_path)) is True
    assert healthcheck.check_db_readable(str(tmp_path / "missing.db")) is False
