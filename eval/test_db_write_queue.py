"""Concurrency stress tests for db_write_queue.py.
"""

import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed

import pytest

sys.path.insert(0, os.path.expandvars("$HOME/.config/agentic-memory") or os.path.expanduser("~/.config/agentic-memory"))

from infra.db import open_db
from infra.db_write_queue import sqlite_write_queue  # noqa: E402
from eval._wait_until import wait_until


# 2026-07-08: bound the idle timeout so a forgotten/abandoned session
# cannot hold the RESERVED write lock on the DB for the legacy 3600s window.
# Set in module-scoped fixture to avoid leaking into other test modules.
_original_idle_s = os.environ.get("MEMORY_WRITE_QUEUE_IDLE_S")
_original_resp_timeout_s = os.environ.get("MEMORY_WRITE_QUEUE_RESP_TIMEOUT_S")


def _restore_env():
    if _original_idle_s is None:
        os.environ.pop("MEMORY_WRITE_QUEUE_IDLE_S", None)
    else:
        os.environ["MEMORY_WRITE_QUEUE_IDLE_S"] = _original_idle_s
    if _original_resp_timeout_s is None:
        os.environ.pop("MEMORY_WRITE_QUEUE_RESP_TIMEOUT_S", None)
    else:
        os.environ["MEMORY_WRITE_QUEUE_RESP_TIMEOUT_S"] = _original_resp_timeout_s


class TestDBWriteQueueConcurrency:
    def setup_method(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test_concurrency.db"

        # Initialize schema
        with open_db(self.db_path, write=True) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS test_writes (id TEXT PRIMARY KEY, val INTEGER)"
            )

    def teardown_method(self):
        self.temp_dir.cleanup()

    def test_concurrent_writes_threads(self):
        num_threads = 50
        errors = []

        def worker(thread_idx):
            try:
                with open_db(self.db_path, write=True) as conn:
                    conn.execute(
                        "INSERT INTO test_writes (id, val) VALUES (?, ?)",
                        (f"thread_{thread_idx}", thread_idx)
                    )
            except Exception as e:
                errors.append(e)

        with ThreadPoolExecutor(max_workers=num_threads) as executor:
            futures = [executor.submit(worker, i) for i in range(num_threads)]
            for future in as_completed(futures):
                future.result()

        # Assert no lock contention errors occurred
        assert len(errors) == 0, f"Encountered write errors: {errors}"

        # Verify that all 50 rows were written
        with open_db(self.db_path, write=False) as conn:
            rows = conn.execute("SELECT COUNT(*) FROM test_writes").fetchone()
            assert rows is not None, "COUNT(*) returned None"
            rows = rows[0]
            assert rows == num_threads, f"Expected {num_threads} rows, but got {rows}"


class TestWriteQueueSessionTimeout:
    """Regression tests for the 2026-07-08 fix: a session that opens
    BEGIN IMMEDIATE (RESERVED lock) but never receives a ``close`` command
    must release the lock within a bounded idle window, not hold it for
    the legacy 3600s.
    """

    def setup_method(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test_session.db"
        conn = __import__("sqlite3").connect(str(self.db_path))
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS t (id INTEGER PRIMARY KEY, v TEXT)"
        )
        conn.commit()
        conn.close()

    def teardown_method(self):
        self.temp_dir.cleanup()

    def test_idle_session_releases_lock(self):
        """A session left open (no close sent) must release the lock within
        MEMORY_WRITE_QUEUE_IDLE_S seconds so competing writers can proceed."""
        sess = sqlite_write_queue.start_session(self.db_path)
        try:
            sess.execute("INSERT INTO t (v) VALUES (?)", ("held",))

            # A separate connection should be blocked only until the idle
            # timeout fires and the session force-rollbacks.
            done = threading.Event()
            result: dict[str, object] = {}

            def competing():
                import sqlite3

                c = sqlite3.connect(str(self.db_path), timeout=5.0)
                c.execute("PRAGMA busy_timeout=5000")
                t0 = time.monotonic()
                try:
                    c.execute("INSERT INTO t (v) VALUES (?)", ("competing",))
                    c.commit()
                    result["status"] = "ok"
                    result["elapsed"] = time.monotonic() - t0
                except sqlite3.OperationalError as e:
                    result["status"] = f"fail: {e}"
                finally:
                    c.close()
                    done.set()

            th = threading.Thread(target=competing)
            th.start()
            assert done.wait(timeout=5.0), "competing write did not finish within 5s"
            th.join(timeout=1.0)

            # The competing write must succeed, and within ~idle_timeout + slack.
            assert result.get("status") == "ok", f"competing write failed: {result}"
            raw_elapsed = result.get("elapsed")
            elapsed = float(raw_elapsed) if isinstance(raw_elapsed, (int, float)) else 999.0
            assert elapsed < 3.0, (
                f"lock held too long ({elapsed:.2f}s) — idle timeout not releasing"
            )
        finally:
            # Session was already evicted by idle timeout on the worker thread;
            # prevent ProxyConnection.__del__ from blocking RESP_TIMEOUT_S on a
            # dead cmd_queue (tracked separately in infra/db_write_queue.py:244).
            sess._closed = True

    def test_abandoned_session_does_not_block_forever(self):
        """Even if the caller vanishes mid-session, a fresh caller's writes
        must eventually succeed (bounded by idle timeout)."""
        import sqlite3

        sess = sqlite_write_queue.start_session(self.db_path)
        try:
            sess.execute("INSERT INTO t (v) VALUES (?)", ("abandoned",))
            # Deliberately do NOT call sess.close() — simulate a dead caller.

            def _write_succeeds() -> bool:
                c = sqlite3.connect(str(self.db_path), timeout=0.05)
                c.execute("PRAGMA busy_timeout=50")
                try:
                    c.execute("INSERT INTO t (v) VALUES (?)", ("after_abandon",))
                    c.commit()
                    return True
                except sqlite3.OperationalError:
                    return False
                finally:
                    c.close()

            wait_until(
                _write_succeeds,
                timeout=5.0,
                interval=0.05,
                message="write after abandoned session failed — lock not released",
            )
        finally:
            sess._closed = True


@pytest.fixture(autouse=True, scope="module")
def _set_and_restore_write_queue_env():
    os.environ["MEMORY_WRITE_QUEUE_IDLE_S"] = "0.35"
    os.environ["MEMORY_WRITE_QUEUE_RESP_TIMEOUT_S"] = "5"
    yield
    _restore_env()


def test_r2_n1_proxy_connection_propagates_include_global_without_leak(tmp_path: Path):
    """Caller's include_global must apply on write=True ProxyConnection with zero cross-thread bleed."""
    from infra.db import get_include_global, set_include_global

    db_path = tmp_path / "proxy_global.db"
    with open_db(db_path, write=True, tenant_id="default") as conn:
        conn.execute(
            "INSERT INTO memories (id, content, category, tenant_id, tags, metadata, created_at, updated_at) "
            "VALUES ('m-def', 'global row', 'lessons', 'default', '[]', '{}', datetime('now'), datetime('now'))"
        )
        conn.execute(
            "INSERT INTO memories (id, content, category, tenant_id, tags, metadata, created_at, updated_at) "
            "VALUES ('m-a', 'tenant a row', 'lessons', 'tenant-a', '[]', '{}', datetime('now'), datetime('now'))"
        )
        conn.execute(
            "INSERT INTO memories (id, content, category, tenant_id, tags, metadata, created_at, updated_at) "
            "VALUES ('m-b', 'tenant b row', 'lessons', 'tenant-b', '[]', '{}', datetime('now'), datetime('now'))"
        )

    prev = get_include_global()
    try:
        with open_db(db_path, write=True, tenant_id="tenant-a") as conn:
            set_include_global(False)
            ids_false = {r[0] for r in conn.execute("SELECT id FROM tenant_memories").fetchall()}
            assert ids_false == {"m-a"}

            set_include_global(True)
            ids_true = {r[0] for r in conn.execute("SELECT id FROM tenant_memories").fetchall()}
            assert ids_true == {"m-a", "m-def"}

            other_ids: dict[str, set[str]] = {}
            other_err: list[BaseException] = []

            def other_thread() -> None:
                try:
                    set_include_global(False)
                    other_ids["rows"] = {
                        r[0] for r in conn.execute("SELECT id FROM tenant_memories").fetchall()
                    }
                except BaseException as exc:
                    other_err.append(exc)
                finally:
                    set_include_global(False)

            th = threading.Thread(target=other_thread)
            th.start()
            th.join(timeout=5.0)
            assert not other_err, f"other_thread raised: {other_err}"
            assert other_ids.get("rows") == {"m-a"}

            # Original thread still sees include_global=True; switching back to False immediately hides default.
            assert {r[0] for r in conn.execute("SELECT id FROM tenant_memories").fetchall()} == {"m-a", "m-def"}
            set_include_global(False)
            assert {r[0] for r in conn.execute("SELECT id FROM tenant_memories").fetchall()} == {"m-a"}
    finally:
        set_include_global(prev)
