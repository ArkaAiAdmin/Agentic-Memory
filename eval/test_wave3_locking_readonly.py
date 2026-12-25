"""Wave 3 Lane A tests: thread-safe FlockLockManager, txn-scoped SQLiteWriteQueue flock,
PRAGMA handling, error propagation, and true read-only open_db(write=False).

All tests use isolated tmp_path databases and never touch live memory/memory.db.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _create_minimal_db(db_path: Path, mode: int | None = None) -> None:
    """Create an initialized SQLite DB with schema using open_db(write=True)."""
    from infra.db import open_db

    with open_db(db_path, write=True, tenant_id="t1") as conn:
        conn.execute(
            "INSERT INTO memories (id, content, source_file, tags, created_at, updated_at, observed_at, tenant_id) "
            "VALUES ('m1', 'tenant one', 't1.md', '[]', '2026-01-01', '2026-01-01', '2026-01-01', 't1')"
        )
        conn.execute(
            "INSERT INTO memories (id, content, source_file, tags, created_at, updated_at, observed_at, tenant_id) "
            "VALUES ('m2', 'tenant two', 't2.md', '[]', '2026-01-01', '2026-01-01', '2026-01-01', 't2')"
        )
    if mode is not None:
        db_path.chmod(mode)


def _probe_flock_in_subprocess(db_path: Path) -> bool:
    """Return True if a separate process can acquire FlockLockManager lock, False if contended."""
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from infra.lock_manager import FlockLockManager; "
        "mgr = FlockLockManager(sys.argv[2]); "
        "ok, tok = mgr.acquire_lock(sys.argv[2], 'probe'); "
        "ok and mgr.release_lock(sys.argv[2], tok); "
        "sys.exit(0 if ok else 2)"
    )
    res = subprocess.run(
        [sys.executable, "-c", code, str(REPO_ROOT), os.path.abspath(str(db_path))],
        capture_output=True,
        text=True,
        timeout=10,
    )
    return res.returncode == 0


class TestFlockLockManagerThreadSafety:
    """Owner-thread-aware re-entrancy and intra/inter-process exclusion."""

    def test_sibling_thread_cannot_acquire_held_lock(self, tmp_path: Path) -> None:
        from infra.lock_manager import FlockLockManager

        db_path = tmp_path / "thread_excl.db"
        key = str(db_path)
        mgr = FlockLockManager(db_path)

        ok1, tok1 = mgr.acquire_lock(key, "owner")
        assert ok1 is True and tok1

        sibling_result: dict[str, object] = {}

        def sibling() -> None:
            sibling_result["acquire"] = mgr.acquire_lock(key, "sibling")
            sibling_result["release_owner_tok"] = mgr.release_lock(key, tok1)

        th = threading.Thread(target=sibling)
        th.start()
        th.join(timeout=5.0)

        assert sibling_result["acquire"] == (False, "")
        assert sibling_result["release_owner_tok"] is False
        assert mgr.is_locked(key) is True

        # Owner still holds the lock and can re-enter with a distinct token.
        ok2, tok2 = mgr.acquire_lock(key, "owner-reenter")
        assert ok2 is True and tok2 and tok2 != tok1
        assert mgr.release_lock(key, tok1) is True
        assert mgr.is_locked(key) is True
        assert mgr.release_lock(key, "invalid-token") is False
        assert mgr.is_locked(key) is True
        assert mgr.release_lock(key, tok2) is True
        assert mgr.is_locked(key) is False

        # Once fully released, sibling thread can now acquire.
        after_result: dict[str, object] = {}

        def sibling_after() -> None:
            ok, tok = mgr.acquire_lock(key, "sibling-after")
            after_result["ok"] = ok
            if ok:
                after_result["released"] = mgr.release_lock(key, tok)

        th2 = threading.Thread(target=sibling_after)
        th2.start()
        th2.join(timeout=5.0)
        assert after_result == {"ok": True, "released": True}
        assert mgr.is_locked(key) is False

    def test_acquire_context_waits_for_owner_and_times_out(self, tmp_path: Path) -> None:
        from infra.lock_manager import FlockLockManager

        db_path = tmp_path / "ctx_wait.db"
        key = str(db_path)
        mgr = FlockLockManager(db_path)

        ok, tok = mgr.acquire_lock(key, "owner")
        assert ok is True

        # Timeout while owner holds lock.
        errors: list[BaseException] = []

        def waiter_timeout() -> None:
            try:
                with mgr.acquire_context(key, "waiter", acquire_timeout=0.15, poll_interval=0.02):
                    pass
            except BaseException as exc:
                errors.append(exc)

        t_timeout = threading.Thread(target=waiter_timeout)
        t_timeout.start()
        t_timeout.join(timeout=5.0)
        assert len(errors) == 1 and isinstance(errors[0], TimeoutError)

        # Waiter succeeds after owner releases.
        acquired_at: list[float] = []
        released_at: list[float] = []

        def waiter_succeed() -> None:
            with mgr.acquire_context(key, "waiter2", acquire_timeout=2.0, poll_interval=0.02):
                acquired_at.append(time.monotonic())

        t_ok = threading.Thread(target=waiter_succeed)
        t_ok.start()
        time.sleep(0.08)
        released_at.append(time.monotonic())
        assert mgr.release_lock(key, tok) is True
        t_ok.join(timeout=5.0)
        assert len(acquired_at) == 1
        assert acquired_at[0] >= released_at[0]

    def test_cross_process_flock_exclusion_preserved(self, tmp_path: Path) -> None:
        from infra.lock_manager import FlockLockManager

        db_path = tmp_path / "cross_proc.db"
        key = os.path.abspath(str(db_path))
        mgr = FlockLockManager(db_path)

        ok1, tok1 = mgr.acquire_lock(key, "parent")
        assert ok1 is True
        ok2, tok2 = mgr.acquire_lock(key, "parent-nested")
        assert ok2 is True
        try:
            assert _probe_flock_in_subprocess(db_path) is False
            assert mgr.release_lock(key, tok1) is True
            # Still held at depth=1.
            assert _probe_flock_in_subprocess(db_path) is False
        finally:
            if mgr.is_locked(key):
                mgr.release_lock(key, tok2)
        assert _probe_flock_in_subprocess(db_path) is True


class TestSQLiteWriteQueueHardening:
    """Txn-scoped db_path_flock, PRAGMA handling, and non-transient error propagation."""

    def test_flock_held_across_transaction_until_commit_rollback_close(self, tmp_path: Path) -> None:
        from infra.db_write_queue import sqlite_write_queue
        from infra.lock_manager import get_lock_manager

        db_path = tmp_path / "txn_flock.db"
        _create_minimal_db(db_path)
        key = os.path.abspath(str(db_path))
        lm = get_lock_manager()

        sess = sqlite_write_queue.start_session(db_path)
        try:
            sess.execute("CREATE TABLE IF NOT EXISTS wq_t (id INTEGER PRIMARY KEY, val TEXT)")
            sess.commit()

            # 1. Commit span
            sess.execute("INSERT INTO wq_t (val) VALUES ('a')")
            assert lm.acquire_lock(key, "sibling-probe") == (False, "")
            assert _probe_flock_in_subprocess(db_path) is False
            sess.execute("INSERT INTO wq_t (val) VALUES ('b')")
            assert lm.acquire_lock(key, "sibling-probe") == (False, "")
            sess.commit()
            ok, tok = lm.acquire_lock(key, "sibling-probe")
            assert ok is True
            assert lm.release_lock(key, tok) is True

            # 2. Rollback span
            sess.execute("INSERT INTO wq_t (val) VALUES ('rolled-back')")
            assert lm.acquire_lock(key, "sibling-probe") == (False, "")
            sess.rollback()
            ok, tok = lm.acquire_lock(key, "sibling-probe")
            assert ok is True
            assert lm.release_lock(key, tok) is True

            # Verify rollback actually discarded 'rolled-back'.
            rows = sess.execute("SELECT val FROM wq_t ORDER BY id").fetchall()
            assert [r[0] for r in rows] == ["a", "b"]
            sess.commit()
        finally:
            sess.close()

        # 3. Close span (uncommitted write committed/rolled back and lock released on close)
        sess2 = sqlite_write_queue.start_session(db_path)
        try:
            sess2.execute("INSERT INTO wq_t (val) VALUES ('c')")
            assert lm.acquire_lock(key, "sibling-probe") == (False, "")
        finally:
            sess2.close()
        ok, tok = lm.acquire_lock(key, "sibling-probe")
        assert ok is True
        assert lm.release_lock(key, tok) is True

    def test_pragma_foreign_keys_off_takes_effect_on_proxy_connection(self, tmp_path: Path) -> None:
        from infra.db_write_queue import sqlite_write_queue

        db_path = tmp_path / "pragma_fk.db"
        _create_minimal_db(db_path)

        sess = sqlite_write_queue.start_session(db_path)
        try:
            assert sess.in_transaction is False
            fk_before = sess.execute("PRAGMA foreign_keys").fetchone()
            assert fk_before == (1,)
            assert sess.in_transaction is False

            sess.execute("PRAGMA foreign_keys = OFF")
            assert sess.in_transaction is False
            fk_off = sess.execute("PRAGMA foreign_keys").fetchone()
            assert fk_off == (0,)

            # Leading SQL comment before PRAGMA must also skip auto-BEGIN IMMEDIATE.
            sess.execute("/* comment */ PRAGMA foreign_keys = ON")
            assert sess.in_transaction is False
            assert sess.execute("PRAGMA foreign_keys").fetchone() == (1,)
        finally:
            sess.close()

    def test_non_transient_schema_errors_propagate_from_session_start(self, tmp_path: Path) -> None:
        from infra.db_write_queue import sqlite_write_queue

        db_path = tmp_path / "schema_err.db"
        before_queues = set(sqlite_write_queue._session_cmd_queues.keys())

        with patch(
            "infra.db_migrations.run_schema_setup",
            side_effect=RuntimeError("checksum mismatch: tampered migration 042"),
        ):
            with pytest.raises(RuntimeError, match="checksum mismatch"):
                sqlite_write_queue.start_session(db_path)

        assert set(sqlite_write_queue._session_cmd_queues.keys()) == before_queues

        with patch(
            "infra.db_migrations.run_schema_setup",
            side_effect=sqlite3.IntegrityError("FOREIGN KEY constraint failed"),
        ):
            with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
                sqlite_write_queue.start_session(db_path)

        assert set(sqlite_write_queue._session_cmd_queues.keys()) == before_queues


class TestOpenDbReadOnlyAndPoolHardening:
    """True read-only open_db(write=False), pool separation, and _ensure_full_schema."""

    @pytest.mark.parametrize("pooled", [True, False])
    def test_open_db_write_false_is_truly_readonly(self, tmp_path: Path, pooled: bool) -> None:
        from infra.db import connection_pool, open_db

        db_path = tmp_path / "readonly.db"
        _create_minimal_db(db_path, mode=0o644)
        before_mode = db_path.stat().st_mode & 0o777
        before_mtime_ns = db_path.stat().st_mtime_ns
        assert before_mode == 0o644

        with (
            patch("infra.db_migrations.run_schema_setup", side_effect=AssertionError("DDL must not run")),
            patch.object(connection_pool, "_ensure_full_schema", side_effect=AssertionError("ensure schema must not run")),
        ):
            with open_db(db_path, write=False, pooled=pooled) as conn:
                assert conn.execute("PRAGMA query_only").fetchone() == (1,)
                with pytest.raises(sqlite3.OperationalError, match="readonly"):
                    conn.execute(
                        "INSERT INTO memories (id, content, source_file, tags, created_at, updated_at, observed_at, tenant_id) "
                        "VALUES ('m_ro', 'nope', 'n.md', '[]', '2026-01-01', '2026-01-01', '2026-01-01', 't1')"
                    )
                with pytest.raises(sqlite3.OperationalError, match="readonly"):
                    conn.execute("CREATE TABLE should_fail (x INTEGER)")
                count = conn.execute("SELECT COUNT(*) FROM memories").fetchone()
                assert count == (2,)

        assert (db_path.stat().st_mode & 0o777) == 0o644
        assert db_path.stat().st_mtime_ns == before_mtime_ns

        # Cleanup pooled RO handle so later tests see a clean state.
        connection_pool.close(str(db_path))

    def test_ro_pool_never_poisons_writable_connections(self, tmp_path: Path) -> None:
        from infra.db import connection_pool, open_db

        db_path = tmp_path / "pool_sep.db"
        _create_minimal_db(db_path)

        with open_db(db_path, write=False, pooled=True, tenant_id="t1") as ro1:
            assert ro1.execute("PRAGMA query_only").fetchone() == (1,)
            assert [r[0] for r in ro1.execute("SELECT id FROM tenant_memories").fetchall()] == ["m1"]

        with open_db(db_path, write=False, pooled=True, tenant_id="t2") as ro2:
            assert ro2.execute("PRAGMA query_only").fetchone() == (1,)
            assert [r[0] for r in ro2.execute("SELECT id FROM tenant_memories").fetchall()] == ["m2"]

        rw_conn = connection_pool.get(str(db_path), tenant_id="t1")
        try:
            assert rw_conn.execute("PRAGMA query_only").fetchone() == (0,)
            rw_conn.execute(
                "INSERT INTO memories (id, content, source_file, tags, created_at, updated_at, observed_at, tenant_id) "
                "VALUES ('m3', 'writable', 'w.md', '[]', '2026-01-01', '2026-01-01', '2026-01-01', 't1')"
            )
            rw_conn.commit()
        finally:
            connection_pool.put(rw_conn)

        with open_db(db_path, write=False, pooled=True, tenant_id="t1") as ro3:
            ids = {r[0] for r in ro3.execute("SELECT id FROM tenant_memories").fetchall()}
            assert ids == {"m1", "m3"}

        assert connection_pool.get_state()["active"] == 0
        connection_pool.close(str(db_path))

    def test_open_db_write_false_missing_file_raises_without_creating(self, tmp_path: Path) -> None:
        from infra.db import open_db

        missing = tmp_path / "does_not_exist.db"
        with pytest.raises(sqlite3.OperationalError):
            with open_db(missing, write=False, pooled=True):
                pass
        assert not missing.exists()

    def test_ensure_full_schema_propagates_integrity_errors_and_checkpoints_file(self, tmp_path: Path) -> None:
        from infra.db import _ConnectionPool

        db_path = tmp_path / "ensure_err.db"
        pool = _ConnectionPool(max_size=4)
        try:
            with patch(
                "infra.db_migrations.run_schema_setup",
                side_effect=RuntimeError("Post-migration integrity check FAILED"),
            ):
                with pytest.raises(RuntimeError, match="integrity check FAILED"):
                    pool.get(str(db_path))
            # Failed connection must be evicted and not cached.
            assert len(pool._pool) == 0

            # Verify _maybe_checkpoint_on_startup receives the DB file path, not .parent dir.
            with patch("infra.db._maybe_checkpoint_on_startup") as mock_ckpt:
                conn = pool.get(str(db_path))
                pool.put(conn)
                mock_ckpt.assert_called_once()
                passed_path = mock_ckpt.call_args.args[0]
                assert Path(passed_path) == db_path.resolve() or Path(passed_path) == db_path
                assert not Path(passed_path).is_dir()
        finally:
            pool.close_all()

    def test_memory_integrity_readonly_preserves_mode_and_mtime(self, tmp_path: Path) -> None:
        from infra.db import connection_pool
        from memory_integrity import check_index_integrity

        db_path = tmp_path / "integrity_ro.db"
        _create_minimal_db(db_path, mode=0o644)
        before_mode = db_path.stat().st_mode & 0o777
        before_mtime_ns = db_path.stat().st_mtime_ns

        res = check_index_integrity(db_path)
        assert isinstance(res, dict) and "findings" in res
        assert (db_path.stat().st_mode & 0o777) == before_mode
        assert db_path.stat().st_mtime_ns == before_mtime_ns
        connection_pool.close(str(db_path))

    def test_open_db_write_false_special_chars_in_path(self, tmp_path: Path) -> None:
        from infra.db import connection_pool, open_db

        special_dir = tmp_path / "dir with spaces"
        special_dir.mkdir()
        db_path = special_dir / "mem?query#hash%20name.db"
        _create_minimal_db(db_path, mode=0o644)

        for pooled in (True, False):
            with open_db(db_path, write=False, pooled=pooled, tenant_id="t1") as conn:
                assert conn.execute("PRAGMA query_only").fetchone() == (1,)
                assert conn.execute("SELECT COUNT(*) FROM memories").fetchone() == (2,)
        connection_pool.close(str(db_path))

    def test_ro_pool_eviction_on_deleted_replaced_db_and_reentrant(self, tmp_path: Path) -> None:
        from infra.db import _ConnectionPool

        db_path = tmp_path / "ro_evict.db"
        _create_minimal_db(db_path)
        pool = _ConnectionPool(max_size=4)
        try:
            # 1. Idle cross-thread reuse for same (path, tenant).
            c1 = pool.get_readonly(str(db_path), tenant_id="t1")
            pool.put_readonly(c1)
            reused: list[sqlite3.Connection] = []

            def _worker() -> None:
                c = pool.get_readonly(str(db_path), tenant_id="t1")
                reused.append(c)
                pool.put_readonly(c)

            th = threading.Thread(target=_worker)
            th.start()
            th.join(timeout=5.0)
            assert reused == [c1]

            # 2. Nested re-entrant checkout survives DB replacement without closing outer handle.
            outer = pool.get_readonly(str(db_path), tenant_id="t1")
            replacement = tmp_path / "ro_evict_new.db"
            _create_minimal_db(replacement)
            os.replace(replacement, db_path)

            inner = pool.get_readonly(str(db_path), tenant_id="t1")
            assert inner is not outer
            # Outer handle must still be open until outer caller calls put_readonly().
            assert outer.execute("SELECT COUNT(*) FROM memories").fetchone() == (2,)
            assert inner.execute("SELECT COUNT(*) FROM memories").fetchone() == (2,)
            pool.put_readonly(inner)
            pool.put_readonly(outer)
            with pytest.raises(sqlite3.ProgrammingError):
                outer.execute("SELECT 1")

            # 3. Deleted DB is evicted by get_readonly().
            c_del = pool.get_readonly(str(db_path), tenant_id="t1")
            pool.put_readonly(c_del)
            db_path.unlink()
            with pytest.raises(sqlite3.OperationalError):
                pool.get_readonly(str(db_path), tenant_id="t1")
            assert len(pool._ro_pool) == 0
        finally:
            pool.close_all()

    def test_ensure_full_schema_propagates_timeout_and_operational_error(self, tmp_path: Path) -> None:
        from infra.db import _ConnectionPool

        db_path = tmp_path / "ensure_prop.db"
        pool = _ConnectionPool(max_size=4)
        try:
            with patch(
                "infra.db_migrations.run_schema_setup",
                side_effect=TimeoutError("flock timed out"),
            ):
                with pytest.raises(TimeoutError, match="flock timed out"):
                    pool.get(str(db_path))
            assert len(pool._pool) == 0

            with patch(
                "infra.db_migrations.run_schema_setup",
                side_effect=sqlite3.OperationalError("no such table: broken_mig"),
            ):
                with pytest.raises(sqlite3.OperationalError, match="broken_mig"):
                    pool.get(str(db_path))
            assert len(pool._pool) == 0

            calls = {"n": 0}

            def _flaky_lock(_conn: object) -> None:
                calls["n"] += 1
                if calls["n"] == 1:
                    raise sqlite3.OperationalError("database is locked")

            with patch("infra.db_migrations.run_schema_setup", side_effect=_flaky_lock):
                conn = pool.get(str(db_path))
                pool.put(conn)
            assert calls["n"] == 2
        finally:
            pool.close_all()


class TestWriteQueueDelegationAndSavepointHardening:
    """P0-1, P1-2, P2-4, and NIT regressions."""

    def test_proxy_connection_nested_flock_and_migrations_no_deadlock(self, tmp_path: Path) -> None:
        from infra.db import open_db
        from infra.db_path_flock import db_path_flock
        from infra.db_write_queue import sqlite_write_queue
        from infra.lock_manager import get_lock_manager
        from infra.migration_runner import SCHEMA_VERSION, migrate_down, run_migrations

        db_path = tmp_path / "delegation.db"
        key = os.path.abspath(str(db_path))
        lm = get_lock_manager()

        # 1. Caller holding db_path_flock -> open_db(write=True) succeeds without deadlock.
        with db_path_flock(db_path):
            with open_db(db_path, write=True, tenant_id="t1") as conn:
                conn.execute(
                    "INSERT INTO memories (id, content, source_file, tags, created_at, updated_at, observed_at, tenant_id) "
                    "VALUES ('m_outer', 'outer', 'o.md', '[]', '2026-01-01', '2026-01-01', '2026-01-01', 't1')"
                )
                sib_res: list[tuple[bool, str]] = []

                def _sib() -> None:
                    sib_res.append(lm.acquire_lock(key, "unrelated-sibling"))

                t = threading.Thread(target=_sib)
                t.start()
                t.join(timeout=5.0)
                assert sib_res == [(False, "")]

        # 2. Caller inside ProxyConnection write txn -> nested db_path_flock succeeds; sibling excluded.
        with open_db(db_path, write=True, tenant_id="t1") as conn:
            conn.execute(
                "INSERT INTO memories (id, content, source_file, tags, created_at, updated_at, observed_at, tenant_id) "
                "VALUES ('m_inner', 'inner', 'i.md', '[]', '2026-01-01', '2026-01-01', '2026-01-01', 't1')"
            )
            with db_path_flock(db_path):
                sib_res2: list[tuple[bool, str]] = []

                def _sib2() -> None:
                    sib_res2.append(lm.acquire_lock(key, "unrelated-sibling-2"))

                t2 = threading.Thread(target=_sib2)
                t2.start()
                t2.join(timeout=5.0)
                assert sib_res2 == [(False, "")]
            conn.commit()

        # 3. migrate_down and run_migrations over a ProxyConnection succeed without deadlock.
        proxy = sqlite_write_queue.start_session(db_path)
        try:
            migrate_down(proxy, target_version=83)
            assert proxy.in_transaction is False
            assert proxy.execute("PRAGMA foreign_keys").fetchone() == (1,)
            assert proxy.execute("SELECT version FROM schema_version WHERE id=1").fetchone() == (83,)
            proxy.commit()
            run_migrations(proxy)
            assert proxy.in_transaction is False
            assert proxy.execute("PRAGMA foreign_keys").fetchone() == (1,)
            assert proxy.execute("SELECT version FROM schema_version WHERE id=1").fetchone() == (SCHEMA_VERSION,)
            proxy.commit()
        finally:
            proxy.close()

    def test_migration_savepoint_error_rolls_back_and_reenables_fk_on_proxy(self, tmp_path: Path) -> None:
        from infra.db_write_queue import sqlite_write_queue
        from infra.lock_manager import get_lock_manager
        from infra.migration_runner import (
            _disable_foreign_keys,
            _enable_foreign_keys,
            _migration_savepoint,
        )

        db_path = tmp_path / "sp_fk.db"
        _create_minimal_db(db_path)
        key = os.path.abspath(str(db_path))
        lm = get_lock_manager()

        proxy = sqlite_write_queue.start_session(db_path)
        try:
            _disable_foreign_keys(proxy, context="test")
            assert proxy.execute("PRAGMA foreign_keys").fetchone() == (0,)
            try:
                with pytest.raises(RuntimeError, match="boom"):
                    with _migration_savepoint(proxy, "sp_err"):
                        proxy.execute(
                            "CREATE TABLE should_rollback (id INTEGER PRIMARY KEY)"
                        )
                        assert proxy.in_transaction is True
                        raise RuntimeError("boom")
            finally:
                _enable_foreign_keys(proxy, context="test")

            assert proxy.in_transaction is False
            assert proxy.execute("PRAGMA foreign_keys").fetchone() == (1,)
            # Flock must be released immediately after savepoint rollback + FK re-enable.
            ok, tok = lm.acquire_lock(key, "after-rollback")
            assert ok is True
            assert lm.release_lock(key, tok) is True
            assert (
                proxy.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='should_rollback'"
                ).fetchone()
                is None
            )
            proxy.commit()
        finally:
            proxy.close()

    def test_flock_renew_lock_owner_check_and_leading_kw_and_executescript(self, tmp_path: Path) -> None:
        from infra.db_write_queue import _leading_sql_keyword, sqlite_write_queue
        from infra.lock_manager import FlockLockManager

        db_path = tmp_path / "renew_nit.db"
        key = str(db_path)
        mgr = FlockLockManager(db_path)
        ok, tok = mgr.acquire_lock(key, "owner")
        assert ok is True
        assert mgr.renew_lock(key, tok) is True

        sib_renew: list[bool] = []

        def _sib() -> None:
            sib_renew.append(mgr.renew_lock(key, tok))

        t = threading.Thread(target=_sib)
        t.start()
        t.join(timeout=5.0)
        assert sib_renew == [False]
        assert mgr.release_lock(key, tok) is True

        assert _leading_sql_keyword("/* c */; PRAGMA foreign_keys") == "PRAGMA"
        assert _leading_sql_keyword(" ; -- comment\nSELECT 1") == "SELECT"

        _create_minimal_db(db_path)
        proxy = sqlite_write_queue.start_session(db_path)
        try:
            proxy.executescript("CREATE TABLE IF NOT EXISTS es_t (x INTEGER); INSERT INTO es_t VALUES (1);")
            assert proxy.in_transaction is False
            proxy.execute("SAVEPOINT sp1")
            assert proxy.in_transaction is True
            proxy.execute("ROLLBACK TO SAVEPOINT sp1")
            assert proxy.in_transaction is True
            proxy.execute("RELEASE SAVEPOINT sp1")
            proxy.rollback()
            assert proxy.in_transaction is False
        finally:
            proxy.close()

    def test_ro_list_skills_absent_empty_and_populated(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from infra.db import connection_pool, open_db
        from mcp_surface.mcp_maintenance_ops import _op_list_skills
        from skill_extractor import ensure_skill_schema, list_skills

        # 1. memory_skills table absent
        db_absent = tmp_path / "skills_absent.db"
        conn = sqlite3.connect(str(db_absent))
        conn.execute("CREATE TABLE memories (id TEXT PRIMARY KEY)")
        conn.close()
        monkeypatch.setenv("MEMORY_DB_PATH", str(db_absent))
        try:
            with patch(
                "skill_extractor.ensure_skill_schema",
                side_effect=AssertionError("ensure_skill_schema must not be called by _op_list_skills"),
            ):
                res_absent = _op_list_skills(limit=10)
            assert "No skills extracted yet" in res_absent
            assert "error" not in res_absent.lower()
        finally:
            connection_pool.close(str(db_absent))

        # 2. memory_skills table exists and is empty
        db_skills = tmp_path / "skills_present.db"
        _create_minimal_db(db_skills)
        with open_db(db_skills, write=True) as wconn:
            ensure_skill_schema(wconn)
            wconn.commit()
        monkeypatch.setenv("MEMORY_DB_PATH", str(db_skills))
        try:
            with patch(
                "skill_extractor.ensure_skill_schema",
                side_effect=AssertionError("ensure_skill_schema must not be called by _op_list_skills"),
            ):
                res_empty = _op_list_skills(limit=10)
            assert "No skills extracted yet" in res_empty
            assert "error" not in res_empty.lower()

            # 3. memory_skills table populated
            with open_db(db_skills, write=True) as wconn:
                wconn.execute(
                    "INSERT INTO memory_skills (name, topic, description, hit_count, created_at, updated_at, fitness_score) "
                    "VALUES ('ro-skill', 'ops', 'Verify RO listing', 7, 1700000000.0, 1700000000.0, 1.0)"
                )
                wconn.commit()
            res_pop = _op_list_skills(limit=10)
            assert "ro-skill" in res_pop
            assert "hits=7" in res_pop
            assert "Verify RO listing" in res_pop
        finally:
            connection_pool.close(str(db_skills))

        # 4. Non-"no such table" OperationalError must be re-raised by list_skills
        from unittest.mock import MagicMock

        broken_conn = MagicMock(spec=sqlite3.Connection)
        broken_conn.execute.side_effect = sqlite3.OperationalError("database is locked")

        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            list_skills(broken_conn)

    def test_flock_inverted_release_promotes_delegated_owner(self, tmp_path: Path) -> None:
        from infra.lock_manager import FlockLockManager

        db_path = tmp_path / "inverted_delegate.db"
        key = str(db_path)
        mgr = FlockLockManager(db_path)

        w_tid = threading.get_ident()
        c1_ready = threading.Event()
        w_released = threading.Event()
        c1_done = threading.Event()
        c1_res: dict[str, object] = {}
        c1_tid_holder: list[int] = []

        # Worker W acquires lock with delegate_tid=C1 after C1 starts and reports tid.
        c1_tid_ready = threading.Event()

        def caller_c1() -> None:
            c1_tid_holder.append(threading.get_ident())
            c1_tid_ready.set()
            c1_ready.wait(timeout=5.0)
            ok2, tok2 = mgr.acquire_lock(key, "c1-reenter", allow_delegate=True)
            c1_res["acquire"] = (ok2, bool(tok2))
            c1_tid_ready.clear()
            c1_ready.clear()
            # Signal W to release t1 before C1 releases t2.
            c1_done.set()
            w_released.wait(timeout=5.0)
            c1_res["renew_after_w_release"] = mgr.renew_lock(key, tok2)
            ok3, tok3 = mgr.acquire_lock(key, "c1-nested-after-promotion")
            c1_res["reenter_after_promotion"] = (ok3, bool(tok3))
            c1_res["release_nested"] = mgr.release_lock(key, tok3) if ok3 else False
            c1_res["release_t2"] = mgr.release_lock(key, tok2) if ok2 else False

        t_c1 = threading.Thread(target=caller_c1)
        t_c1.start()
        assert c1_tid_ready.wait(timeout=5.0)
        c1_tid = c1_tid_holder[0]

        ok1, tok1 = mgr.acquire_lock(key, "worker", delegate_tid=c1_tid)
        assert ok1 is True and tok1
        c1_ready.set()
        assert c1_done.wait(timeout=5.0)

        # W releases t1 BEFORE C1 releases t2 -> owner must promote to C1, delegate cleared.
        assert mgr.release_lock(key, tok1) is True
        assert mgr.is_locked(key) is True
        assert mgr._lock_owners[key] == c1_tid
        assert key not in mgr._lock_delegates

        # W without owner_tid=C1 (even with allow_delegate=True) must be denied.
        assert mgr.acquire_lock(key, "w-unauth") == (False, "")
        assert mgr.acquire_lock(key, "w-stale-delegate", allow_delegate=True) == (False, "")

        # Sibling C2 (and W acting for C2) must be denied.
        c2_res: dict[str, object] = {}

        def sibling_c2() -> None:
            c2_tid = threading.get_ident()
            c2_res["c2_direct"] = mgr.acquire_lock(key, "c2-direct")
            c2_res["c2_allow_delegate"] = mgr.acquire_lock(key, "c2-del", allow_delegate=True)
            c2_res["w_for_c2"] = mgr.acquire_lock(key, "w-for-c2", owner_tid=c2_tid)

        t_c2 = threading.Thread(target=sibling_c2)
        t_c2.start()
        t_c2.join(timeout=5.0)
        assert c2_res == {
            "c2_direct": (False, ""),
            "c2_allow_delegate": (False, ""),
            "w_for_c2": (False, ""),
        }
        assert mgr.acquire_lock(key, "w-for-wrong-owner", owner_tid=w_tid) == (False, "")

        # W acting explicitly on behalf of C1 is still authorized.
        ok_w_c1, tok_w_c1 = mgr.acquire_lock(key, "w-for-c1", owner_tid=c1_tid)
        assert ok_w_c1 is True
        assert mgr.release_lock(key, tok_w_c1, owner_tid=c1_tid) is True

        # Let C1 verify renew/re-enter/release.
        w_released.set()
        t_c1.join(timeout=5.0)
        assert c1_res == {
            "acquire": (True, True),
            "renew_after_w_release": True,
            "reenter_after_promotion": (True, True),
            "release_nested": True,
            "release_t2": True,
        }
        assert mgr.is_locked(key) is False
        assert key not in mgr._lock_token_owners

        # After C1 releases t2, W can freely acquire again.
        ok_after, tok_after = mgr.acquire_lock(key, "w-after")
        assert ok_after is True
        assert mgr.release_lock(key, tok_after) is True

    def test_ro_pool_three_level_nested_replacement(self, tmp_path: Path) -> None:
        from infra.db import _ConnectionPool

        db_path = tmp_path / "ro_nested3.db"
        _create_minimal_db(db_path)
        pool = _ConnectionPool(max_size=4)
        try:
            outer = pool.get_readonly(str(db_path), tenant_id="t1")
            middle = pool.get_readonly(str(db_path), tenant_id="t1")
            assert middle is outer

            replacement = tmp_path / "ro_nested3_new.db"
            _create_minimal_db(replacement)
            os.replace(replacement, db_path)

            inner = pool.get_readonly(str(db_path), tenant_id="t1")
            assert inner is not outer
            assert pool._ro_detached_depth.get(id(outer)) == 2

            pool.put_readonly(inner)
            assert pool._ro_detached_depth.get(id(outer)) == 2

            # Exiting middle must NOT close outer.
            pool.put_readonly(middle)
            assert pool._ro_detached_depth.get(id(outer)) == 1
            assert outer.execute("SELECT COUNT(*) FROM memories").fetchone() == (2,)

            # Exiting outer must close outer and clear detached tracking.
            pool.put_readonly(outer)
            assert id(outer) not in pool._ro_detached_depth
            assert id(outer) not in pool._ro_detached_conns
            with pytest.raises(sqlite3.ProgrammingError):
                outer.execute("SELECT 1")
        finally:
            pool.close_all()

    def test_flock_inverted_release_c1_first_preserves_delegate(self, tmp_path: Path) -> None:
        from infra.lock_manager import FlockLockManager

        db_path = tmp_path / "inverted_c1_first.db"
        key = str(db_path)
        mgr = FlockLockManager(db_path)

        c1_ready = threading.Event()
        w_acquired = threading.Event()
        c1_released = threading.Event()
        c1_checked = threading.Event()
        c1_res: dict[str, object] = {}
        c1_tid_holder: list[int] = []
        c1_state: dict[str, object] = {}

        def caller_c1() -> None:
            c1_tid = threading.get_ident()
            c1_tid_holder.append(c1_tid)
            ok1, tok1 = mgr.acquire_lock(key, "c1-outer")
            c1_res["acquire_t1"] = (ok1, bool(tok1))
            c1_ready.set()
            assert w_acquired.wait(timeout=5.0)
            # C1 releases t1 FIRST while W holds t2 with delegate_tid=C1.
            c1_res["release_t1"] = mgr.release_lock(key, tok1)
            c1_released.set()
            assert c1_checked.wait(timeout=5.0)
            # C1 must still be authorized via allow_delegate=True (no deadlock).
            ok3, tok3 = mgr.acquire_lock(key, "c1-reenter", allow_delegate=True)
            c1_res["reenter_after_c1_release"] = (ok3, bool(tok3))
            c1_res["release_t3"] = mgr.release_lock(key, tok3, allow_delegate=True) if ok3 else False
            c1_state["released_t3"] = True

        t_c1 = threading.Thread(target=caller_c1)
        t_c1.start()
        assert c1_ready.wait(timeout=5.0)
        c1_tid = c1_tid_holder[0]

        # Worker W re-enters using owner_tid=C1, delegate_tid=C1 (db_write_queue path).
        ok2, tok2 = mgr.acquire_lock(key, "worker", owner_tid=c1_tid, delegate_tid=c1_tid)
        assert ok2 is True and tok2
        w_acquired.set()
        assert c1_released.wait(timeout=5.0)

        w_tid = threading.get_ident()
        assert mgr.is_locked(key) is True
        assert mgr._lock_owners[key] == w_tid
        assert mgr._lock_delegates.get(key) == c1_tid

        # Sibling C2 (and W acting for C2) must still be denied.
        c2_res: dict[str, object] = {}

        def sibling_c2() -> None:
            c2_tid = threading.get_ident()
            c2_res["c2_direct"] = mgr.acquire_lock(key, "c2-direct")
            c2_res["c2_allow_delegate"] = mgr.acquire_lock(key, "c2-del", allow_delegate=True)
            c2_res["w_for_c2"] = mgr.acquire_lock(key, "w-for-c2", owner_tid=c2_tid)

        t_c2 = threading.Thread(target=sibling_c2)
        t_c2.start()
        t_c2.join(timeout=5.0)
        assert c2_res == {
            "c2_direct": (False, ""),
            "c2_allow_delegate": (False, ""),
            "w_for_c2": (False, ""),
        }

        c1_checked.set()
        t_c1.join(timeout=5.0)
        assert c1_res == {
            "acquire_t1": (True, True),
            "release_t1": True,
            "reenter_after_c1_release": (True, True),
            "release_t3": True,
        }
        assert c1_state.get("released_t3") is True

        # W acquires an undelegated token t4, then releases t2 -> delegate must clear
        # because no remaining token delegates to C1.
        ok4, tok4 = mgr.acquire_lock(key, "worker-no-delegate")
        assert ok4 is True and tok4
        assert mgr.release_lock(key, tok2) is True
        assert key not in mgr._lock_delegates
        assert key not in mgr._lock_token_delegates

        c1_after_clear: list[tuple[bool, str]] = []

        def caller_c1_denied() -> None:
            c1_after_clear.append(mgr.acquire_lock(key, "c1-stale", allow_delegate=True))

        t_c1_denied = threading.Thread(target=caller_c1_denied)
        t_c1_denied.start()
        t_c1_denied.join(timeout=5.0)
        assert c1_after_clear == [(False, "")]

        assert mgr.release_lock(key, tok4) is True
        assert mgr.is_locked(key) is False
        assert key not in mgr._lock_token_owners
        assert key not in mgr._lock_token_delegates
        assert key not in mgr._lock_delegates

    def test_ro_pool_detached_cleanup_and_state(self, tmp_path: Path) -> None:
        from infra.db import _ConnectionPool

        # 1. close(path) closes only detached handles matching path + get_state() counts them.
        db_a = tmp_path / "detached_a.db"
        db_b = tmp_path / "detached_b.db"
        _create_minimal_db(db_a)
        _create_minimal_db(db_b)
        pool = _ConnectionPool(max_size=4)
        try:
            outer_a = pool.get_readonly(str(db_a), tenant_id="t1")
            outer_b = pool.get_readonly(str(db_b), tenant_id="t1")

            repl_a = tmp_path / "detached_a_new.db"
            repl_b = tmp_path / "detached_b_new.db"
            _create_minimal_db(repl_a)
            _create_minimal_db(repl_b)
            os.replace(repl_a, db_a)
            os.replace(repl_b, db_b)

            inner_a = pool.get_readonly(str(db_a), tenant_id="t1")
            inner_b = pool.get_readonly(str(db_b), tenant_id="t1")
            assert inner_a is not outer_a
            assert inner_b is not outer_b
            assert id(outer_a) in pool._ro_detached_conns
            assert id(outer_b) in pool._ro_detached_conns

            pool.put_readonly(inner_a)
            pool.put_readonly(inner_b)
            state = pool.get_state()
            assert state["active"] == 2
            assert state["idle"] == 2

            pool.close(str(db_a))
            assert id(outer_a) not in pool._ro_detached_depth
            assert id(outer_a) not in pool._ro_detached_conns
            with pytest.raises(sqlite3.ProgrammingError):
                outer_a.execute("SELECT 1")
            # Unrelated detached handle must remain open and tracked.
            assert id(outer_b) in pool._ro_detached_conns
            assert outer_b.execute("SELECT COUNT(*) FROM memories").fetchone() == (2,)
            # Unwinding outer_a after close(path) must be safe.
            pool.put_readonly(outer_a)

            # 2. close_all() closes remaining detached handles and clears tracking.
            pool.close_all()
            assert pool._ro_detached_depth == {}
            assert pool._ro_detached_conns == {}
            with pytest.raises(sqlite3.ProgrammingError):
                outer_b.execute("SELECT 1")
            pool.put_readonly(outer_b)

            # 3. clear() closes detached handles and clears tracking.
            outer_c = pool.get_readonly(str(db_a), tenant_id="t1")
            repl_c = tmp_path / "detached_a_new2.db"
            _create_minimal_db(repl_c)
            os.replace(repl_c, db_a)
            inner_c = pool.get_readonly(str(db_a), tenant_id="t1")
            assert inner_c is not outer_c
            assert id(outer_c) in pool._ro_detached_conns
            pool.clear()
            assert pool._ro_detached_depth == {}
            assert pool._ro_detached_conns == {}
            with pytest.raises(sqlite3.ProgrammingError):
                outer_c.execute("SELECT 1")
            pool.put_readonly(inner_c)
            pool.put_readonly(outer_c)
        finally:
            pool.close_all()

    def test_list_share_candidates_ttl_cutoff_modes(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from types import SimpleNamespace

        import memory_sharing
        from infra.db import connection_pool, open_db

        db_path = tmp_path / "share_ttl.db"
        _create_minimal_db(db_path)
        now = time.time()
        with open_db(db_path, write=True) as conn:
            conn.execute(
                """INSERT INTO memories
                   (id, content, source_file, importance, fitness_score,
                    created_at, updated_at, observed_at, tenant_id)
                   VALUES
                   ('n_unshared', 'u', 'u.md', 5, 0.9, '2026-01-01', '2026-01-01', '2026-01-01', 'default'),
                   ('n_fresh', 'f', 'f.md', 5, 0.9, '2026-01-01', '2026-01-01', '2026-01-01', 'default'),
                   ('n_expired', 'e', 'e.md', 5, 0.9, '2026-01-01', '2026-01-01', '2026-01-01', 'default'),
                   ('n_neg_exp', 'ne', 'ne.md', 5, 0.9, '2026-01-01', '2026-01-01', '2026-01-01', 'default'),
                   ('n_neg_fresh', 'nf', 'nf.md', 5, 0.9, '2026-01-01', '2026-01-01', '2026-01-01', 'default')"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS shared_memories (
                       id TEXT PRIMARY KEY,
                       agent_id TEXT NOT NULL,
                       content TEXT NOT NULL,
                       category TEXT,
                       tags TEXT,
                       shared_at REAL NOT NULL,
                       source_note_id TEXT,
                       metadata TEXT,
                       target_agent_id TEXT DEFAULT NULL,
                       shared_with TEXT DEFAULT NULL,
                       tenant_id TEXT NOT NULL DEFAULT 'default'
                   )"""
            )
            neg_cutoff = 100.0 - (30 * 86400)
            conn.executemany(
                """INSERT INTO shared_memories
                   (id, agent_id, content, shared_at, source_note_id, tenant_id)
                   VALUES (?, 'agent-a', 'shared', ?, ?, 'default')""",
                [
                    ("s_fresh", now - 60.0, "n_fresh"),
                    ("s_expired", now - (40 * 86400), "n_expired"),
                    ("s_neg_exp", neg_cutoff - 10.0, "n_neg_exp"),
                    ("s_neg_fresh", neg_cutoff + 10.0, "n_neg_fresh"),
                ],
            )
            conn.commit()

        monkeypatch.setattr(memory_sharing, "MULTI_AGENT_ENABLED", True, raising=False)
        try:
            # (a) TTL disabled (ttl_days <= 0): ttl_cutoff is None, all previously shared stay excluded.
            monkeypatch.setattr(memory_sharing, "_SHARED_POOL_TTL_DAYS", 0, raising=False)
            res_disabled = memory_sharing.list_share_candidates(db_path=str(db_path))
            ids_disabled = {r["id"] for r in res_disabled}
            assert ids_disabled == {"n_unshared"}

            # (b) Positive TTL with positive cutoff: expired re-enters, fresh stays excluded.
            monkeypatch.setattr(memory_sharing, "_SHARED_POOL_TTL_DAYS", 30, raising=False)
            res_pos = memory_sharing.list_share_candidates(db_path=str(db_path))
            ids_pos = {r["id"] for r in res_pos}
            assert "n_unshared" in ids_pos
            assert "n_expired" in ids_pos
            assert "n_fresh" not in ids_pos

            # (c) Positive TTL with ttl_cutoff <= 0.0: filter stays active (expired negative row
            # re-enters while fresh negative row stays excluded).
            monkeypatch.setattr(memory_sharing, "time", SimpleNamespace(time=lambda: 100.0))
            res_neg = memory_sharing.list_share_candidates(db_path=str(db_path))
            ids_neg = {r["id"] for r in res_neg}
            assert "n_unshared" in ids_neg
            assert "n_neg_exp" in ids_neg
            assert "n_neg_fresh" not in ids_neg
            assert "n_fresh" not in ids_neg
        finally:
            connection_pool.close(str(db_path))
