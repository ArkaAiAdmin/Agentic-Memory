"""Targeted verification tests for Kernel Wave 2B:

1. SQLite write-open fast path (no duplicate run_schema_setup, pooled writer reuse,
   PRAGMA synchronous=NORMAL / temp_store=MEMORY, DDL rollback, close semantics).
2. Migration check memoization with 100% OWASP A08-002 fail-closed integrity.
3. Role-sized SQLite pools (stdio MCP/auto_save = 6/-4096 vs HTTP = 24/-16384,
   explicit env vars always take precedence, config_drift default=24 intact).
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


@pytest.fixture(scope="module")
def template_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Build a single pre-migrated rollback-journal SQLite template per module."""
    from infra import db_migrations as mig_mod

    tpl_dir = tmp_path_factory.mktemp("w2b_tpl")
    tpl_path = tpl_dir / "template.db"
    conn = sqlite3.connect(str(tpl_path))
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        mig_mod.run_schema_setup(conn)
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.commit()
    finally:
        conn.close()
    for suffix in ("-wal", "-shm"):
        Path(f"{tpl_path}{suffix}").unlink(missing_ok=True)
    return tpl_path


def _clone_template_db(template_db: Path, target: Path) -> Path:
    """Clone the cleanly closed module template DB into *target* via copyfile."""
    target.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("-wal", "-shm"):
        Path(f"{target}{suffix}").unlink(missing_ok=True)
    shutil.copyfile(template_db, target)
    return target


class TestWriteOpenFastPath:
    def test_no_duplicate_run_schema_setup_and_reuses_pooled_writer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from infra import db as db_mod
        from infra import db_migrations as mig_mod

        monkeypatch.delenv("MEMORY_SQLITE_CACHE_SIZE", raising=False)
        monkeypatch.delenv("MEMORY_DB_POOL_SIZE", raising=False)
        mig_mod.clear_migration_check_cache()
        db_mod.connection_pool.clear(optimize=False)

        db_path = tmp_path / "fastpath.db"
        setup_calls: list[str] = []
        enforce_calls: list[str] = []
        orig_setup = mig_mod.run_schema_setup
        from infra import migration_runner as mr_mod2

        orig_enforce = mr_mod2._enforce_checksum_integrity

        def _spy_setup(conn):
            setup_calls.append(type(conn).__name__)
            return orig_setup(conn)

        def _spy_enforce(conn):
            enforce_calls.append(type(conn).__name__)
            return orig_enforce(conn)

        with (
            patch.object(mig_mod, "run_schema_setup", side_effect=_spy_setup),
            patch.object(mr_mod2, "_enforce_checksum_integrity", side_effect=_spy_enforce),
        ):
            with db_mod.open_db(db_path, write=True) as conn1:
                raw1 = conn1._conn
                assert conn1.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
                assert conn1.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL
                assert conn1.execute("PRAGMA temp_store").fetchone()[0] == 2  # MEMORY
                assert conn1.execute("PRAGMA foreign_keys").fetchone()[0] == 1
                assert conn1.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
                conn1.execute(
                    "INSERT INTO memories (id, content, source_file, tags, created_at, updated_at, observed_at, tenant_id) "
                    "VALUES ('w2b-1', 'hello', 'w2b.md', '[]', '2026-01-01', '2026-01-01', '2026-01-01', 'default')"
                )
            # First open populates schema & memo cache.
            enforce_after_first = len(enforce_calls)
            assert len(setup_calls) >= 1

            # Repeated write opens reuse the pooled writer connection AND call
            # run_schema_setup() so OWASP A08-002 stays enforced, hitting the
            # clean memo cache without re-running full checksum enforcement.
            for idx in range(5):
                with db_mod.open_db(db_path, write=True) as conn2:
                    assert conn2._conn is raw1
                    conn2.execute(
                        "INSERT INTO memories (id, content, source_file, tags, created_at, updated_at, observed_at, tenant_id) "
                        "VALUES (?, 'repeat', 'w2b.md', '[]', '2026-01-01', '2026-01-01', '2026-01-01', 'default')",
                        (f"w2b-r-{idx}",),
                    )
            assert len(enforce_calls) == enforce_after_first, (
                f"expected reused opens to hit clean migration cache, got {len(enforce_calls)} vs {enforce_after_first}"
            )

        with db_mod.open_db(db_path, write=False) as ro:
            assert ro.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 6

    def test_manual_close_and_row_factory_restore_and_redundant_begin(
        self, tmp_path: Path, template_db: Path
    ) -> None:
        from infra import db as db_mod

        db_path = _clone_template_db(template_db, tmp_path / "semantics.db")
        with db_mod.open_db(db_path, write=True, row_factory=sqlite3.Row) as conn1:
            raw1 = conn1._conn
            conn1.execute("BEGIN IMMEDIATE")
            conn1.execute("BEGIN IMMEDIATE")  # redundant BEGIN must be safe no-op
            conn1.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)")
            conn1.execute("INSERT INTO kv (k, v) VALUES ('a', '1')")
            row = conn1.execute("SELECT k, v FROM kv WHERE k='a'").fetchone()
            assert row["v"] == "1"
            conn1.close()  # must not destroy pooled underlying sqlite3.Connection

        # Next open reuses raw1 with default row_factory restored (tuple, not sqlite3.Row).
        with db_mod.open_db(db_path, write=True) as conn2:
            assert conn2._conn is raw1
            row2 = conn2.execute("SELECT k, v FROM kv WHERE k='a'").fetchone()
            assert type(row2) is tuple
            assert row2 == ("a", "1")

    def test_ddl_and_dml_rollback_on_exception(
        self, tmp_path: Path, template_db: Path
    ) -> None:
        from infra import db as db_mod

        db_path = _clone_template_db(template_db, tmp_path / "rollback.db")
        with pytest.raises(RuntimeError, match="boom"):
            with db_mod.open_db(db_path, write=True) as conn:
                conn.execute("CREATE TABLE rolled_back_t (id INTEGER PRIMARY KEY, val TEXT)")
                conn.execute("INSERT INTO rolled_back_t (val) VALUES ('secret')")
                raise RuntimeError("boom")

        with sqlite3.connect(str(db_path)) as check:
            with pytest.raises(sqlite3.OperationalError):
                check.execute("SELECT * FROM rolled_back_t")

    def test_concurrent_writers_under_small_role_pool(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, template_db: Path
    ) -> None:
        from infra import db as db_mod

        monkeypatch.delenv("MEMORY_DB_POOL_SIZE", raising=False)
        monkeypatch.delenv("MEMORY_SQLITE_CACHE_SIZE", raising=False)
        orig_role = os.environ.get("MEMORY_PROCESS_ROLE")
        db_mod.connection_pool.clear(optimize=False)
        try:
            db_mod.configure_pool_for_role("mcp")
            assert db_mod.connection_pool._max_size == 6

            db_path = _clone_template_db(template_db, tmp_path / "small_pool_writers.db")
            with db_mod.open_db(db_path, write=True) as conn:
                conn.execute("CREATE TABLE cw (id INTEGER PRIMARY KEY, tid TEXT)")

            errors: list[BaseException] = []

            def _writer(i: int) -> None:
                try:
                    with db_mod.open_db(db_path, write=True) as conn:
                        conn.execute(
                            "INSERT INTO cw (id, tid) VALUES (?, ?)",
                            (i, threading.current_thread().name),
                        )
                except BaseException as exc:
                    errors.append(exc)

            with ThreadPoolExecutor(max_workers=20) as ex:
                futs = [ex.submit(_writer, i) for i in range(30)]
                for f in as_completed(futs):
                    f.result()

            assert errors == []
            with db_mod.open_db(db_path, write=False) as ro:
                assert ro.execute("SELECT COUNT(*) FROM cw").fetchone()[0] == 30
        finally:
            if orig_role is None:
                os.environ.pop("MEMORY_PROCESS_ROLE", None)
                db_mod.connection_pool.configure_for_role("default")
            else:
                db_mod.configure_pool_for_role(orig_role)
            db_mod.connection_pool.clear(optimize=False)

    def test_unpooled_memory_and_journal_write_paths(
        self, tmp_path: Path, template_db: Path
    ) -> None:
        from infra import db as db_mod

        # Unpooled file DB
        up_path = _clone_template_db(template_db, tmp_path / "unpooled.db")
        with db_mod.open_db(up_path, write=True, pooled=False) as conn:
            assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1
            assert conn.execute("PRAGMA temp_store").fetchone()[0] == 2
            conn.execute("CREATE TABLE t (x INT)")
            conn.execute("INSERT INTO t VALUES (42)")
        with sqlite3.connect(str(up_path)) as c:
            assert c.execute("SELECT x FROM t").fetchone() == (42,)

        # In-memory write DB
        with db_mod.open_db(Path(":memory:"), write=True) as conn:
            assert conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 0

        # Journal DB write path (fresh cold file so open_db initializes journal schema)
        j_path = tmp_path / "journal.db"
        with db_mod.open_db(j_path, write=True) as jconn:
            tables = {
                r[0]
                for r in jconn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            assert "write_journal" in tables


class TestMigrationMemoizationA08002:
    def test_memo_hit_and_clear_helper(self, tmp_path: Path) -> None:
        from infra import db_migrations as mig_mod
        from infra import migration_runner as mr

        mig_mod.clear_migration_check_cache()
        db_path = tmp_path / "memo.db"

        enforce_calls = 0
        orig_enforce = mr._enforce_checksum_integrity

        def _spy_enforce(conn):
            nonlocal enforce_calls
            enforce_calls += 1
            return orig_enforce(conn)

        with patch.object(mr, "_enforce_checksum_integrity", side_effect=_spy_enforce):
            conn = sqlite3.connect(str(db_path))
            try:
                # Fresh migration populates schema_version + checksums.
                mig_mod.run_schema_setup(conn)
                calls_after_fresh = enforce_calls

                # First clean check is a cache miss -> verifies checksums and memoizes.
                mig_mod.run_schema_setup(conn)
                assert enforce_calls == calls_after_fresh + 1

                # Second clean check on unchanged DB & migrations dir -> memo HIT!
                mig_mod.run_schema_setup(conn)
                assert enforce_calls == calls_after_fresh + 1

                # Query-only connection also hits the clean memoized entry.
                conn.execute("PRAGMA query_only = ON")
                mig_mod.run_schema_setup(conn)
                assert enforce_calls == calls_after_fresh + 1
                conn.execute("PRAGMA query_only = OFF")

                # Clearing cache forces full re-verification.
                mig_mod.clear_migration_check_cache()
                mig_mod.run_schema_setup(conn)
                assert enforce_calls == calls_after_fresh + 2
            finally:
                conn.close()

    def test_invalidates_on_inode_swap_and_version_change(
        self, tmp_path: Path, template_db: Path
    ) -> None:
        from infra import db_migrations as mig_mod
        from infra import migration_runner as mr

        mig_mod.clear_migration_check_cache()
        db_path = _clone_template_db(template_db, tmp_path / "swap.db")
        swap_src = tmp_path / "swap_src.db"

        shutil.copy2(db_path, swap_src)
        enforce_calls = 0
        orig_enforce = mr._enforce_checksum_integrity

        def _spy_enforce(c):
            nonlocal enforce_calls
            enforce_calls += 1
            return orig_enforce(c)

        with patch.object(mr, "_enforce_checksum_integrity", side_effect=_spy_enforce):
            conn = sqlite3.connect(str(db_path))
            try:
                mig_mod.run_schema_setup(conn)
                assert enforce_calls == 1
                mig_mod.run_schema_setup(conn)
                assert enforce_calls == 1
            finally:
                conn.close()

            # Replace DB file -> new inode -> must invalidate memo and re-verify!
            os.replace(swap_src, db_path)
            conn = sqlite3.connect(str(db_path))
            try:
                mig_mod.run_schema_setup(conn)
                assert enforce_calls == 2

                # Mutating schema_version.version -> must invalidate memo!
                conn.execute("UPDATE schema_version SET version = ? WHERE id = 1", (mr.SCHEMA_VERSION + 1,))
                conn.commit()
                mig_mod.run_schema_setup(conn)
                assert enforce_calls == 3
            finally:
                conn.close()

    def test_owasp_a08_002_checksum_row_tamper_fails_closed(
        self, tmp_path: Path, template_db: Path
    ) -> None:
        from infra import db_migrations as mig_mod
        from infra import migration_runner as mr

        mig_mod.clear_migration_check_cache()
        db_path = _clone_template_db(template_db, tmp_path / "tamper_row.db")
        conn = sqlite3.connect(str(db_path))
        try:
            mig_mod.run_schema_setup(conn)
            # Warm the memo cache on the clean DB.
            mig_mod.run_schema_setup(conn)
            assert str(db_path.resolve()) in mig_mod._CLEAN_MIGRATION_CACHE

            # Tamper stored checksum inside SQLite.
            cs = json.loads(
                conn.execute("SELECT checksums FROM schema_version WHERE id=1").fetchone()[0]
            )
            cs["0"] = "f" * 64
            conn.execute(
                "UPDATE schema_version SET checksums = ? WHERE id = 1",
                (json.dumps(cs),),
            )
            conn.commit()

            with pytest.raises(RuntimeError, match="checksum verification FAILED"):
                mig_mod.run_schema_setup(conn)
            # Failed check must evict the cached entry.
            assert str(db_path.resolve()) not in mig_mod._CLEAN_MIGRATION_CACHE
            # Subsequent retry must still fail closed.
            with pytest.raises(RuntimeError, match="checksum verification FAILED"):
                mig_mod.run_schema_setup(conn)
            assert mr.SCHEMA_VERSION > 0
        finally:
            conn.close()

    def test_owasp_a08_002_migration_file_tamper_invalidates_and_fails_closed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from infra import db_migrations as mig_mod
        from infra import migration_runner as mr

        mig_mod.clear_migration_check_cache()
        mig_copy = tmp_path / "migrations"
        shutil.copytree(mr.MIGRATIONS_DIR, mig_copy)
        monkeypatch.setattr(mr, "MIGRATIONS_DIR", mig_copy)

        db_path = tmp_path / "tamper_file.db"
        conn = sqlite3.connect(str(db_path))
        try:
            mig_mod.run_schema_setup(conn)
            mig_mod.run_schema_setup(conn)  # warm cache
            assert str(db_path.resolve()) in mig_mod._CLEAN_MIGRATION_CACHE

            # Tamper an OLD forward migration file (not the newest file!) with same length.
            target = next(
                p for p in mig_copy.glob("000_*.sql") if not p.name.endswith(".down.sql")
            )
            orig_bytes = target.read_bytes()
            tampered_bytes = (
                orig_bytes[:-1] + (b" " if orig_bytes[-1:] != b" " else b"\n")
            )
            assert len(tampered_bytes) == len(orig_bytes)
            target.write_bytes(tampered_bytes)

            with pytest.raises(RuntimeError, match="checksum verification FAILED"):
                mig_mod.run_schema_setup(conn)
            assert str(db_path.resolve()) not in mig_mod._CLEAN_MIGRATION_CACHE
        finally:
            conn.close()


class TestRoleSizedPools:
    def test_role_defaults_and_env_precedence(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from infra import db as db_mod
        from infra.config import MemoryConfig

        monkeypatch.delenv("MEMORY_DB_POOL_SIZE", raising=False)
        monkeypatch.delenv("MEMORY_SQLITE_CACHE_SIZE", raising=False)
        monkeypatch.delenv("MEMORY_PROCESS_ROLE", raising=False)

        orig_argv = list(sys.argv)
        try:
            # Explicit role values
            for role in ("mcp", "stdio", "auto_save"):
                assert db_mod.resolve_pool_size(role) == 6
                assert db_mod._resolve_cache_size(role) == -4096
            for role in ("http", "api", "kernel_api_server", "default"):
                assert db_mod.resolve_pool_size(role) == 24
                assert db_mod._resolve_cache_size(role) == -16384

            # argv auto-detection
            monkeypatch.setattr(sys, "argv", ["/tmp/auto_save.py", "status"])
            assert db_mod.resolve_process_role() == "auto_save"
            assert db_mod.resolve_pool_size() == 6
            assert db_mod._resolve_cache_size() == -4096

            monkeypatch.setattr(sys, "argv", ["/tmp/cli.py", "server"])
            assert db_mod.resolve_process_role() == "mcp"
            assert db_mod.resolve_pool_size() == 6
            assert db_mod._resolve_cache_size() == -4096

            monkeypatch.setattr(sys, "argv", ["/tmp/memory_mcp.py"])
            assert db_mod.resolve_process_role() == "mcp"
            assert db_mod.resolve_pool_size() == 6
            assert db_mod._resolve_cache_size() == -4096

            monkeypatch.setattr(sys, "argv", ["/tmp/cli.py", "api", "--port", "9876"])
            assert db_mod.resolve_process_role() == "http"
            assert db_mod.resolve_pool_size() == 24
            assert db_mod._resolve_cache_size() == -16384

            # Explicit env vars ALWAYS override role defaults
            monkeypatch.setenv("MEMORY_PROCESS_ROLE", "mcp")
            monkeypatch.setenv("MEMORY_DB_POOL_SIZE", "12")
            monkeypatch.setenv("MEMORY_SQLITE_CACHE_SIZE", "-8192")
            assert db_mod.resolve_pool_size() == 12
            assert db_mod._resolve_cache_size() == -8192
            assert db_mod.configure_pool_for_role("mcp") == (12, -8192)
            assert db_mod.connection_pool._max_size == 12

            # Config default remains 24 for config_drift compatibility
            assert MemoryConfig().general.db_pool_size == 24
        finally:
            monkeypatch.setattr(sys, "argv", orig_argv)
            monkeypatch.delenv("MEMORY_PROCESS_ROLE", raising=False)
            monkeypatch.delenv("MEMORY_DB_POOL_SIZE", raising=False)
            monkeypatch.delenv("MEMORY_SQLITE_CACHE_SIZE", raising=False)
            db_mod.connection_pool.configure_for_role("default")

    def test_auto_save_shim_does_not_pollute_role_on_import(self) -> None:
        env = dict(os.environ)
        env.pop("MEMORY_PROCESS_ROLE", None)
        env.pop("MEMORY_DB_POOL_SIZE", None)
        env.pop("MEMORY_SQLITE_CACHE_SIZE", None)
        out = subprocess.check_output(
            [
                sys.executable,
                "-c",
                "import os, auto_save; from infra import db; "
                "print(os.environ.get('MEMORY_PROCESS_ROLE'), "
                "os.environ.get('MEMORY_DB_POOL_SIZE'), "
                "db.connection_pool._max_size, db._resolve_cache_size())",
            ],
            cwd=str(REPO_ROOT),
            env=env,
            text=True,
        ).strip()
        assert out == "None None 24 -16384"


class TestWave2R1RemediationDb:
    def test_p1_1_reused_pooled_writer_detects_tampered_checksums(
        self, tmp_path: Path, template_db: Path
    ) -> None:
        from infra import db as db_mod
        from infra import db_migrations as mig_mod

        mig_mod.clear_migration_check_cache()
        db_mod.connection_pool.clear(optimize=False)
        db_path = _clone_template_db(template_db, tmp_path / "tamper_pooled.db")

        with db_mod.open_db(db_path, write=True) as conn1:
            raw1 = conn1._conn
            conn1.execute(
                "INSERT INTO memories (id, content, source_file, tags, created_at, updated_at, observed_at, tenant_id) "
                "VALUES ('ok-1', 'hello', 't.md', '[]', '2026-01-01', '2026-01-01', '2026-01-01', 'default')"
            )

        # Tamper stored checksum in-place via a separate connection (same inode)
        ext = sqlite3.connect(str(db_path))
        cs = json.loads(ext.execute("SELECT checksums FROM schema_version WHERE id=1").fetchone()[0])
        cs["0"] = "e" * 64
        ext.execute("UPDATE schema_version SET checksums = ? WHERE id = 1", (json.dumps(cs),))
        ext.commit()
        ext.close()

        # Reused pooled writer MUST fail closed before yielding
        with pytest.raises(RuntimeError, match="checksum verification FAILED"):
            with db_mod.open_db(db_path, write=True) as conn2:
                assert conn2._conn is raw1  # pragma: no cover
        db_mod.connection_pool.clear(optimize=False)

    def test_p1_2_no_lock_order_inversion_between_open_db_and_pool_get(
        self, tmp_path: Path, template_db: Path
    ) -> None:
        from infra import db as db_mod

        db_mod.connection_pool.clear(optimize=False)
        db_path = _clone_template_db(template_db, tmp_path / "lock_order.db")
        errors: list[BaseException] = []

        def _via_open_db() -> None:
            try:
                for _ in range(5):
                    with db_mod.open_db(db_path, write=True) as c:
                        c.execute("SELECT COUNT(*) FROM memories").fetchone()
            except BaseException as exc:
                errors.append(exc)

        def _via_pool_get() -> None:
            try:
                for _ in range(5):
                    c = db_mod.connection_pool.get(str(db_path), timeout=5.0)
                    try:
                        c.execute("SELECT COUNT(*) FROM memories").fetchone()
                    finally:
                        db_mod.connection_pool.put(c)
            except BaseException as exc:
                errors.append(exc)

        with ThreadPoolExecutor(max_workers=8) as ex:
            futs = [
                ex.submit(_via_open_db if i % 2 == 0 else _via_pool_get)
                for i in range(8)
            ]
            for f in as_completed(futs, timeout=15):
                f.result()
        assert errors == []
        db_mod.connection_pool.clear(optimize=False)

    def test_p1_5_reentrant_open_db_and_saga_recovery_txn_semantics(
        self, tmp_path: Path, template_db: Path
    ) -> None:
        from infra import db as db_mod

        db_mod.connection_pool.clear(optimize=False)
        db_path = _clone_template_db(template_db, tmp_path / "reentrant.db")

        # 1. Outer idle pool.get() (depth=1, in_transaction=False) + inner open_db(write=True)
        # MUST commit inner write cleanly and leave in_transaction=False.
        outer_conn = db_mod.connection_pool.get(str(db_path))
        try:
            assert not outer_conn.in_transaction
            with db_mod.open_db(db_path, write=True) as inner:
                inner.execute("CREATE TABLE IF NOT EXISTS re_t (id TEXT PRIMARY KEY)")
                inner.execute("INSERT INTO re_t (id) VALUES ('committed')")
            assert not outer_conn.in_transaction
        finally:
            db_mod.connection_pool.put(outer_conn)
        with sqlite3.connect(str(db_path)) as chk:
            assert chk.execute("SELECT id FROM re_t").fetchall() == [("committed",)]

        # 2. Outer open_db(write=True) with active txn + failing inner open_db(write=True)
        # MUST isolate inner failure via SAVEPOINT.
        with db_mod.open_db(db_path, write=True) as outer:
            outer.execute("INSERT INTO re_t (id) VALUES ('outer-ok')")
            with pytest.raises(ValueError, match="inner fail"):
                with db_mod.open_db(db_path, write=True) as inner:
                    inner.execute("INSERT INTO re_t (id) VALUES ('inner-bad')")
                    raise ValueError("inner fail")
        with sqlite3.connect(str(db_path)) as chk:
            ids = {r[0] for r in chk.execute("SELECT id FROM re_t").fetchall()}
            assert ids == {"committed", "outer-ok"}

        # 3. _maybe_run_saga_recovery rolls back on exception when not was_in_txn
        raw = sqlite3.connect(str(db_path))
        raw.execute("CREATE TABLE IF NOT EXISTS saga_side (v TEXT)")
        raw.commit()
        key = str(db_path.resolve())
        with db_mod._saga_recovery_lock:
            db_mod._saga_recovery_paths.discard(key)

        def _failing_saga(conn):
            conn.execute("INSERT INTO saga_side (v) VALUES ('partial')")
            raise RuntimeError("saga crash")

        with patch("infra.saga.recover_incomplete_sagas", side_effect=_failing_saga):
            db_mod._maybe_run_saga_recovery(raw, db_path)
        assert not raw.in_transaction
        assert raw.execute("SELECT COUNT(*) FROM saga_side").fetchone()[0] == 0
        raw.close()
        db_mod.connection_pool.clear(optimize=False)

    def test_p2_3_isolation_level_restored_and_weak_writer_rlocks(
        self, tmp_path: Path, template_db: Path
    ) -> None:
        import gc
        import weakref

        from infra import db as db_mod

        assert isinstance(db_mod._writer_rlocks, weakref.WeakValueDictionary)
        db_path = _clone_template_db(template_db, tmp_path / "iso.db")
        with db_mod.open_db(db_path, write=True) as conn1:
            orig_iso = conn1.isolation_level
            conn1.isolation_level = None
            assert conn1.isolation_level is None
        with db_mod.open_db(db_path, write=True) as conn2:
            assert conn2.isolation_level == orig_iso

        # Ephemeral lock entry is reclaimed when no strong ref remains
        ephemeral = tmp_path / "ephemeral_rlock.db"
        ekey = str(ephemeral.resolve())
        ref = db_mod._get_writer_rlock(ephemeral)
        assert ekey in db_mod._writer_rlocks
        del ref
        gc.collect()
        assert ekey not in db_mod._writer_rlocks
        db_mod.connection_pool.clear(optimize=False)

    def test_p2_4_migration_fingerprint_and_hash_cache_include_inode(
        self, tmp_path: Path
    ) -> None:
        from infra import db_migrations as mig_mod
        from infra import migration_runner as mr

        state = mig_mod._compute_migration_dir_state()
        assert state is not None
        _dir, _max_mtime, entries = state
        assert len(entries) > 0
        assert len(entries[0]) == 5  # (name, st_ino, st_mtime_ns, st_ctime_ns, st_size)

        f = tmp_path / "001_test.sql"
        f.write_text("SELECT 1;", encoding="utf-8")
        mr._FILE_HASH_CACHE.clear()
        mr._hash_migration_file(f)
        st = f.stat()
        expected_key = (str(f.resolve()), st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)
        assert expected_key in mr._FILE_HASH_CACHE

    def test_nit_1_configure_for_role_evicts_excess_idle_and_refreshes_cache(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from infra import db as db_mod

        monkeypatch.delenv("MEMORY_DB_POOL_SIZE", raising=False)
        monkeypatch.delenv("MEMORY_SQLITE_CACHE_SIZE", raising=False)
        db_mod.connection_pool.clear(optimize=False)
        try:
            db_mod.configure_pool_for_role("http")
            conns = []
            for i in range(8):
                p = tmp_path / f"pool_{i}.db"
                c = db_mod.connection_pool.get(str(p))
                conns.append(c)
            for c in conns:
                db_mod.connection_pool.put(c)
            assert len(db_mod.connection_pool._pool) == 8

            db_mod.configure_pool_for_role("mcp")
            assert db_mod.connection_pool._max_size == 6
            assert len(db_mod.connection_pool._pool) == 6
            for remaining in db_mod.connection_pool._pool.values():
                assert remaining.execute("PRAGMA cache_size").fetchone()[0] == -4096
        finally:
            db_mod.connection_pool.configure_for_role("default")
            db_mod.connection_pool.clear(optimize=False)

    def test_cold_start_concurrent_pool_get_no_flock_deadlock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression for cold-start get_lock_manager() race causing self-deadlock on db_path_flock."""
        from infra import db as db_mod
        from infra import lock_manager as lm_mod

        db_path = tmp_path / "qualification_regression.db"
        monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
        monkeypatch.setenv("MEMORY_HOME", str(tmp_path))

        setup = sqlite3.connect(db_path)
        try:
            with setup:
                setup.execute("PRAGMA journal_mode=WAL")
                setup.execute(
                    "CREATE TABLE qualification_writes "
                    "(worker INTEGER, item INTEGER, PRIMARY KEY(worker, item))"
                )
        finally:
            setup.close()

        # Verify concurrent cold-start singleton initialization returns one instance.
        lm_mod.clear_lock_manager_cache()
        start_lm = threading.Barrier(8, timeout=10)

        def _fetch_lm(_idx: int) -> int:
            start_lm.wait()
            return id(lm_mod.get_lock_manager())

        with ThreadPoolExecutor(max_workers=8) as ex:
            lm_ids = list(ex.map(_fetch_lm, range(8)))
        assert len(set(lm_ids)) == 1, f"Expected single LockManager instance, got {lm_ids}"

        # Mirror kernel-pool-qualification.py against a fresh cold lock manager.
        lm_mod.clear_lock_manager_cache()
        pool = db_mod._ConnectionPool(max_size=16)
        barrier = threading.Barrier(8, timeout=15)

        def _worker(num: int) -> int:
            first = pool.get(str(db_path), timeout=15)
            first_id = id(first)
            try:
                assert first.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
                assert first.execute("PRAGMA foreign_keys").fetchone()[0] == 1
                barrier.wait()
            finally:
                pool.put(first)
            second = pool.get(str(db_path), timeout=15)
            try:
                assert id(second) == first_id
                for item in range(10):
                    second.execute(
                        "INSERT INTO qualification_writes VALUES (?, ?)", (num, item)
                    )
                second.commit()
                return first_id
            finally:
                pool.put(second)

        try:
            with ThreadPoolExecutor(max_workers=8) as ex:
                conn_ids = list(ex.map(_worker, range(8)))
            assert len(set(conn_ids)) == 8
            assert pool.get_state()["active"] == 0
            check = sqlite3.connect(db_path)
            try:
                assert (
                    check.execute("SELECT COUNT(*) FROM qualification_writes").fetchone()[0]
                    == 80
                )
            finally:
                check.close()
        finally:
            pool.close_all()
            lm_mod.clear_lock_manager_cache()
