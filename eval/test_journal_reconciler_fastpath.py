"""Tests for CW-R1-K9: fail-closed read-only pre-check fast-path for journal_reconciler."""

from __future__ import annotations

import hashlib
import os
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from background import journal_reconciler
from cron import scheduler


RECONCILER_JOB: dict = {
    "script": "-m",
    "args": ["background.journal_reconciler", "--drain", "--max-entries=50"],
    "timeout": 120,
}


def _create_journal_db(journal_path: Path, statuses: list[str | None]) -> None:
    """Create a minimal write_journal table populated with the given statuses."""
    conn = sqlite3.connect(str(journal_path))
    try:
        conn.execute(
            """CREATE TABLE write_journal (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                note_id TEXT NOT NULL,
                status TEXT
            )"""
        )
        for idx, status in enumerate(statuses):
            conn.execute(
                "INSERT INTO write_journal (note_id, status) VALUES (?, ?)",
                (f"notes/n-{idx}", status),
            )
        conn.commit()
    finally:
        conn.close()


def _create_env_dbs(
    base_dir: Path, statuses: list[str | None] | None
) -> tuple[Path, Path]:
    """Create memory.db and optionally journal.db inside base_dir."""
    base_dir.mkdir(parents=True, exist_ok=True)
    memory_db = base_dir / "memory.db"
    mem_conn = sqlite3.connect(str(memory_db))
    mem_conn.commit()
    mem_conn.close()
    journal_db = base_dir / "journal.db"
    if statuses is not None:
        _create_journal_db(journal_db, statuses)
    return memory_db, journal_db


def _env_for(base_dir: Path, memory_db: Path, **extra: str) -> dict[str, str]:
    env = {
        "MEMORY_DB_PATH": str(memory_db),
        "GLOBAL_MEM_DIR": str(base_dir),
        "MEMORY_CRON_JOURNAL_FASTPATH": "1",
    }
    env.update(extra)
    return env


def test_all_applied_skips_subprocess_and_does_not_mutate(tmp_path: Path) -> None:
    memory_db, journal_db = _create_env_dbs(tmp_path, ["applied", "applied", "applied"])
    assert journal_db.is_file()
    conn = sqlite3.connect(str(journal_db))
    rows = conn.execute("SELECT status FROM write_journal").fetchall()
    conn.close()
    assert rows == [("applied",), ("applied",), ("applied",)]
    before_hash = hashlib.sha256(journal_db.read_bytes()).hexdigest()

    with patch.dict(os.environ, _env_for(tmp_path, memory_db)):
        with patch("subprocess.run", side_effect=AssertionError("should not spawn subprocess")):
            res = scheduler._run_job("journal_reconciler", RECONCILER_JOB, dry_run=False)

    assert res["status"] == "completed"
    assert res["returncode"] == 0
    assert "skipped: no unapplied journal entries" in res["output"]
    assert hashlib.sha256(journal_db.read_bytes()).hexdigest() == before_hash

    cron_conn = sqlite3.connect(str(memory_db))
    run_row = cron_conn.execute(
        "SELECT job_name, status, output FROM cron_runs ORDER BY id DESC LIMIT 1"
    ).fetchone()
    cron_conn.close()
    assert run_row == ("journal_reconciler", "completed", "skipped: no unapplied journal entries")


def test_empty_write_journal_table_skips_subprocess(tmp_path: Path) -> None:
    memory_db, journal_db = _create_env_dbs(tmp_path, [])
    assert journal_db.is_file()

    with patch.dict(os.environ, _env_for(tmp_path, memory_db)):
        with patch("subprocess.run", side_effect=AssertionError("should not spawn subprocess")):
            res = scheduler._run_job("journal_reconciler", RECONCILER_JOB, dry_run=False)

    assert res["status"] == "completed"
    assert res["returncode"] == 0


def test_pending_row_spawns_subprocess(tmp_path: Path) -> None:
    memory_db, journal_db = _create_env_dbs(tmp_path, ["applied", "pending"])
    assert journal_db.is_file()

    with patch.dict(os.environ, _env_for(tmp_path, memory_db)):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value.returncode = 0
            mock_run.return_value.stdout = "drained 1"
            mock_run.return_value.stderr = ""
            res = scheduler._run_job("journal_reconciler", RECONCILER_JOB, dry_run=False)

    assert mock_run.call_count == 1
    assert res["status"] == "completed"
    assert res["output"] == "drained 1"


@pytest.mark.parametrize(
    "status",
    [
        "in_progress",
        "processing",
        "retrying",
        "failed",
        "staged",
        "unknown",
        "APPLIED",
        "applied ",
        None,
    ],
)
def test_non_applied_statuses_spawn_subprocess(tmp_path: Path, status: str | None) -> None:
    memory_db, _ = _create_env_dbs(tmp_path, ["applied", status])

    with patch.dict(os.environ, _env_for(tmp_path, memory_db)):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value.returncode = 0
            mock_run.return_value.stdout = "reconciled"
            mock_run.return_value.stderr = ""
            res = scheduler._run_job("journal_reconciler", RECONCILER_JOB, dry_run=False)

    assert mock_run.call_count == 1
    assert res["status"] == "completed"
    assert res["output"] == "reconciled"


def test_missing_journal_db_fails_closed_and_spawns_subprocess(tmp_path: Path) -> None:
    memory_db, journal_db = _create_env_dbs(tmp_path, None)
    assert not journal_db.exists()

    with patch.dict(os.environ, _env_for(tmp_path, memory_db)):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value.returncode = 0
            mock_run.return_value.stdout = "ok"
            mock_run.return_value.stderr = ""
            res = scheduler._run_job("journal_reconciler", RECONCILER_JOB, dry_run=False)

    assert mock_run.call_count == 1
    assert res["status"] == "completed"


def test_corrupt_journal_db_fails_closed_and_spawns_subprocess(tmp_path: Path) -> None:
    memory_db, journal_db = _create_env_dbs(tmp_path, None)
    journal_db.write_bytes(b"this is definitely not a valid sqlite database")

    with patch.dict(os.environ, _env_for(tmp_path, memory_db)):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value.returncode = 0
            mock_run.return_value.stdout = "recovered"
            mock_run.return_value.stderr = ""
            res = scheduler._run_job("journal_reconciler", RECONCILER_JOB, dry_run=False)

    assert mock_run.call_count == 1
    assert res["status"] == "completed"


def test_locked_journal_db_fails_closed_and_spawns_subprocess(tmp_path: Path) -> None:
    memory_db, journal_db = _create_env_dbs(tmp_path, ["applied"])
    lock_conn = sqlite3.connect(str(journal_db), isolation_level=None)
    try:
        lock_conn.execute("BEGIN EXCLUSIVE")
        with patch.dict(os.environ, _env_for(tmp_path, memory_db)):
            with patch("subprocess.run") as mock_run:
                mock_run.return_value.returncode = 0
                mock_run.return_value.stdout = "waited"
                mock_run.return_value.stderr = ""
                res = scheduler._run_job("journal_reconciler", RECONCILER_JOB, dry_run=False)
    finally:
        lock_conn.execute("ROLLBACK")
        lock_conn.close()

    assert mock_run.call_count == 1
    assert res["status"] == "completed"


@pytest.mark.parametrize(
    "setup_sql",
    [
        "",  # empty DB, missing table
        "CREATE TABLE other_table (id INTEGER, note_id TEXT, status TEXT)",
        "CREATE TABLE write_journal (id INTEGER, note_id TEXT)",  # missing status column
        "CREATE TABLE write_journal (id INTEGER, status TEXT)",  # missing note_id column
        (
            "CREATE TABLE backing (id INTEGER, note_id TEXT, status TEXT);"
            "CREATE VIEW write_journal AS SELECT id, note_id, status FROM backing"
        ),
    ],
)
def test_unexpected_schema_fails_closed_and_spawns_subprocess(
    tmp_path: Path, setup_sql: str
) -> None:
    memory_db, journal_db = _create_env_dbs(tmp_path, None)
    conn = sqlite3.connect(str(journal_db))
    if setup_sql:
        conn.executescript(setup_sql)
    conn.commit()
    conn.close()

    with patch.dict(os.environ, _env_for(tmp_path, memory_db)):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value.returncode = 0
            mock_run.return_value.stdout = "migrated"
            mock_run.return_value.stderr = ""
            res = scheduler._run_job("journal_reconciler", RECONCILER_JOB, dry_run=False)

    assert mock_run.call_count == 1
    assert res["status"] == "completed"


def test_read_only_uri_and_query_only_enforced(tmp_path: Path) -> None:
    _, journal_db = _create_env_dbs(tmp_path, ["applied"])
    real_connect = sqlite3.connect
    calls: list[tuple[tuple, dict]] = []
    executed: list[str] = []

    class _SpyConn:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner

        def execute(self, sql: str, *args):
            executed.append(sql)
            return self._inner.execute(sql, *args)

        def close(self) -> None:
            self._inner.close()

    def _spy_connect(*args, **kwargs):
        calls.append((args, kwargs))
        return _SpyConn(real_connect(*args, **kwargs))

    with patch.object(journal_reconciler.sqlite3, "connect", side_effect=_spy_connect):
        assert journal_reconciler.has_unapplied_entries(journal_db) is False

    assert len(calls) == 1
    connect_args, connect_kwargs = calls[0]
    assert connect_kwargs.get("uri") is True
    assert str(connect_args[0]).startswith("file://")
    assert str(connect_args[0]).endswith("?mode=ro")
    assert "PRAGMA query_only=ON" in executed
    assert journal_reconciler.UNAPPLIED_ENTRY_SQL in executed


def test_path_with_special_chars_works_read_only(tmp_path: Path) -> None:
    special_dir = tmp_path / "dir with space #1?q"
    memory_db, _ = _create_env_dbs(special_dir, ["applied"])

    with patch.dict(os.environ, _env_for(special_dir, memory_db)):
        with patch("subprocess.run", side_effect=AssertionError("should not spawn subprocess")):
            res = scheduler._run_job("journal_reconciler", RECONCILER_JOB, dry_run=False)

    assert res["status"] == "completed"


def test_opt_out_daemon_mode_unknown_args_and_env_fall_through(tmp_path: Path) -> None:
    memory_db, _ = _create_env_dbs(tmp_path, ["applied"])

    # 1. Opt-out via os.environ
    with patch.dict(os.environ, _env_for(tmp_path, memory_db, MEMORY_CRON_JOURNAL_FASTPATH="0")):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value.returncode = 0
            mock_run.return_value.stdout = "ok"
            mock_run.return_value.stderr = ""
            scheduler._run_job("journal_reconciler", RECONCILER_JOB, dry_run=False)
            assert mock_run.call_count == 1

    # 2. Opt-out via job env
    opt_out_job = {**RECONCILER_JOB, "env": {"MEMORY_CRON_JOURNAL_FASTPATH": "0"}}
    with patch.dict(os.environ, _env_for(tmp_path, memory_db)):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value.returncode = 0
            mock_run.return_value.stdout = "ok"
            mock_run.return_value.stderr = ""
            scheduler._run_job("journal_reconciler", opt_out_job, dry_run=False)
            assert mock_run.call_count == 1

    # 3. Daemon mode (no --drain)
    daemon_job = {"script": "-m", "args": ["background.journal_reconciler"], "timeout": 120}
    with patch.dict(os.environ, _env_for(tmp_path, memory_db)):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value.returncode = 0
            mock_run.return_value.stdout = "ok"
            mock_run.return_value.stderr = ""
            scheduler._run_job("journal_reconciler", daemon_job, dry_run=False)
            assert mock_run.call_count == 1

    # 4. Unknown CLI flag
    unknown_arg_job = {
        "script": "-m",
        "args": ["background.journal_reconciler", "--drain", "--unknown-flag"],
        "timeout": 120,
    }
    with patch.dict(os.environ, _env_for(tmp_path, memory_db)):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value.returncode = 0
            mock_run.return_value.stdout = "ok"
            mock_run.return_value.stderr = ""
            scheduler._run_job("journal_reconciler", unknown_arg_job, dry_run=False)
            assert mock_run.call_count == 1

    # 5. Unhandled env key
    unhandled_env_job = {**RECONCILER_JOB, "env": {"MEMORY_HOME": str(tmp_path)}}
    with patch.dict(os.environ, _env_for(tmp_path, memory_db)):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value.returncode = 0
            mock_run.return_value.stdout = "ok"
            mock_run.return_value.stderr = ""
            scheduler._run_job("journal_reconciler", unhandled_env_job, dry_run=False)
            assert mock_run.call_count == 1


def test_resolve_paths_error_fails_closed_and_spawns_subprocess(tmp_path: Path) -> None:
    memory_db, _ = _create_env_dbs(tmp_path, ["applied"])

    with patch.dict(os.environ, _env_for(tmp_path, memory_db)):
        with patch.object(
            journal_reconciler, "_resolve_paths", side_effect=RuntimeError("boom")
        ):
            with patch("subprocess.run") as mock_run:
                mock_run.return_value.returncode = 0
                mock_run.return_value.stdout = "ok"
                mock_run.return_value.stderr = ""
                res = scheduler._run_job("journal_reconciler", RECONCILER_JOB, dry_run=False)

    assert mock_run.call_count == 1
    assert res["status"] == "completed"


def test_env_extra_memory_db_path_is_honored(tmp_path: Path) -> None:
    other_dir = tmp_path / "other"
    other_mem, _ = _create_env_dbs(other_dir, ["applied"])
    job = {**RECONCILER_JOB, "env": {"MEMORY_DB_PATH": str(other_mem)}}

    with patch.dict(
        os.environ,
        {
            "MEMORY_DB_PATH": str(tmp_path / "missing" / "memory.db"),
            "GLOBAL_MEM_DIR": str(tmp_path),
            "MEMORY_CRON_JOURNAL_FASTPATH": "1",
        },
    ):
        with patch("subprocess.run", side_effect=AssertionError("should not spawn subprocess")):
            res = scheduler._run_job("journal_reconciler", job, dry_run=False)

    assert res["status"] == "completed"
    assert "skipped: no unapplied journal entries" in res["output"]


def test_precheck_writes_cron_runs_to_resolved_data_dir_when_memory_db_path_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    iso_dir = tmp_path / "iso_data"
    memory_db, _ = _create_env_dbs(iso_dir, ["applied"])

    monkeypatch.delenv("MEMORY_DB_PATH", raising=False)
    monkeypatch.delenv("MEMORY_HOME", raising=False)
    monkeypatch.delenv("GLOBAL_MEM_DIR", raising=False)
    monkeypatch.delenv("AGENTIC_MEMORY_BASE", raising=False)
    monkeypatch.setenv("MEMORY_DATA_DIR", str(iso_dir))
    monkeypatch.setenv("MEMORY_CRON_JOURNAL_FASTPATH", "1")

    with patch("subprocess.run", side_effect=AssertionError("should not spawn subprocess")):
        res = scheduler._run_job("journal_reconciler", RECONCILER_JOB, dry_run=False)

    assert res["status"] == "completed"
    assert "skipped: no unapplied journal entries" in res["output"]

    cron_conn = sqlite3.connect(str(memory_db))
    try:
        run_row = cron_conn.execute(
            "SELECT job_name, status, output FROM cron_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
    finally:
        cron_conn.close()
    assert run_row == ("journal_reconciler", "completed", "skipped: no unapplied journal entries")


@pytest.mark.parametrize("bad_flag", ["0", "false", "FALSE", "no", "off", "unknown"])
def test_journal_fastpath_env_normalized_and_fails_closed(
    tmp_path: Path, bad_flag: str
) -> None:
    memory_db, _ = _create_env_dbs(tmp_path, ["applied"])
    job = {**RECONCILER_JOB, "env": {"MEMORY_CRON_JOURNAL_FASTPATH": bad_flag}}

    with patch.dict(os.environ, _env_for(tmp_path, memory_db)):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value.returncode = 0
            mock_run.return_value.stdout = "ran"
            mock_run.return_value.stderr = ""
            res = scheduler._run_job("journal_reconciler", job, dry_run=False)

    assert mock_run.call_count == 1
    assert res["output"] == "ran"


def test_journal_env_extra_relative_db_resolves_against_repo_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rel_dir = tmp_path / "repo_fake" / "sub"
    mem_db, _ = _create_env_dbs(rel_dir, ["applied"])
    custom_db = rel_dir / "custom.db"
    custom_db.touch()
    foreign_cwd = tmp_path / "other_cwd"
    foreign_cwd.mkdir()
    monkeypatch.chdir(foreign_cwd)
    monkeypatch.setattr(scheduler, "REPO_ROOT", tmp_path / "repo_fake")

    job = {**RECONCILER_JOB, "env": {"MEMORY_DB_PATH": "sub/custom.db"}}
    with patch.dict(os.environ, {"MEMORY_CRON_JOURNAL_FASTPATH": "1"}):
        with patch("subprocess.run", side_effect=AssertionError("should not spawn")):
            res = scheduler._run_job("journal_reconciler", job, dry_run=False)

    assert res["status"] == "completed"
    conn = sqlite3.connect(str(mem_db))
    try:
        row = conn.execute("SELECT job_name, status FROM cron_runs LIMIT 1").fetchone()
    finally:
        conn.close()
    assert row == ("journal_reconciler", "completed")


@pytest.mark.parametrize(
    "bad_timeout",
    [float("inf"), float("-inf"), float("nan"), -0.1, True, False, 1e308],
)
def test_has_unapplied_entries_fails_closed_on_invalid_timeout(
    tmp_path: Path, bad_timeout: object
) -> None:
    _, journal_db = _create_env_dbs(tmp_path, ["applied"])
    call_fn = getattr(journal_reconciler, "has_unapplied_entries")
    assert call_fn(journal_db, timeout=bad_timeout) is True


def test_has_unapplied_entries_rejects_view_named_write_journal(tmp_path: Path) -> None:
    journal_db = tmp_path / "journal.db"
    conn = sqlite3.connect(str(journal_db))
    try:
        conn.execute("CREATE TABLE backing (id INTEGER, note_id TEXT, status TEXT)")
        conn.execute("CREATE VIEW write_journal AS SELECT id, note_id, status FROM backing")
        conn.commit()
    finally:
        conn.close()
    assert journal_reconciler.has_unapplied_entries(journal_db) is True
