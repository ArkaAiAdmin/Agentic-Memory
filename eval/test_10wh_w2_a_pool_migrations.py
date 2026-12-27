"""Tests & benchmarks for Wave-2 Lane AM W2-A:
1. Zero-DDL UDF tenant switching (``infra/db.py``) with schema_version guard,
   external DDL mutation recovery, fail-closed ``MEMORY_AUTH_MODE=closed``,
   kill-switch ``MEMORY_POOL_FAST_TENANT_SWITCH=0``, and ``_TENANT_CELLS`` cleanup.
2. Fast ``os.path.basename`` check in ``_is_journal_db_path``.
3. Short-TTL memoization of ``_compute_migration_dir_state()``
   (``infra/db_migrations.py``) keyed on ``(resolved_dir, st_ino, st_mtime_ns, st_ctime_ns)``
   with immediate add/delete/inode invalidation and TTL expiry.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

import pytest

import infra.db as infra_db
import infra.db_migrations as db_migrations
import infra.migration_runner as migration_runner


def _bootstrap_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    db_migrations.run_schema_setup(conn)
    conn.commit()
    conn.close()


def _seed_tenant_memories(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    rows = [
        ("lessons/d1", "global default note", "lessons/d1.md", "default"),
        ("lessons/a1", "alpha secret note", "lessons/a1.md", "tenant_a"),
        ("lessons/b1", "beta secret note", "lessons/b1.md", "tenant_b"),
    ]
    conn.executemany(
        "INSERT INTO memories (id, content, source_file, tenant_id) VALUES (?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    conn.close()


def _is_ddl(sql: str) -> bool:
    head = sql.lstrip().upper()
    return head.startswith(("DROP ", "CREATE ", "ALTER "))


class TestZeroDdlTenantSwitching:
    def test_rapid_cross_tenant_switching_zero_ddl_and_no_leak(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMORY_POOL_FAST_TENANT_SWITCH", "1")
        db_path = tmp_path / "rapid_switch.db"
        _bootstrap_db(db_path)
        _seed_tenant_memories(db_path)

        pool = infra_db._ConnectionPool(max_size=1)
        try:
            cw = pool.get(str(db_path), tenant_id="default")
            assert id(cw) in pool._tenant_cells
            assert pool._tenant_cells[id(cw)][0] is cw
            pool.put(cw)

            ddl_stmts: list[str] = []
            sv_pragmas = 0

            def tracer(sql: str) -> None:
                nonlocal sv_pragmas
                if _is_ddl(sql):
                    ddl_stmts.append(sql)
                if "schema_version" in sql:
                    sv_pragmas += 1

            cw.set_trace_callback(tracer)
            try:
                for _ in range(33):
                    ca = pool.get(str(db_path), tenant_id="tenant_a")
                    assert ca is cw
                    assert ca.execute("SELECT tenant_id()").fetchone()[0] == "tenant_a"
                    assert [
                        r[0] for r in ca.execute("SELECT id FROM tenant_memories").fetchall()
                    ] == ["lessons/a1"]
                    pool.put(ca)

                    cb = pool.get(str(db_path), tenant_id="tenant_b")
                    assert cb is cw
                    assert cb.execute("SELECT tenant_id()").fetchone()[0] == "tenant_b"
                    assert [
                        r[0] for r in cb.execute("SELECT id FROM tenant_memories").fetchall()
                    ] == ["lessons/b1"]
                    pool.put(cb)

                    cd = pool.get(str(db_path), tenant_id="default")
                    assert cd is cw
                    assert cd.execute("SELECT tenant_id()").fetchone()[0] == "default"
                    assert [
                        r[0] for r in cd.execute("SELECT id FROM tenant_memories").fetchall()
                    ] == ["lessons/d1"]
                    pool.put(cd)
            finally:
                cw.set_trace_callback(None)

            assert ddl_stmts == [], f"Unexpected DDL on zero-DDL switch path: {ddl_stmts}"
            # 33 rounds * 3 checkouts (99 get+put); tenant_a & tenant_b each run 4 PRAGMAs
            # (2 on get + 2 on put), default hits _view_state with 2+2=4 PRAGMAs -> <= 396 total.
            assert sv_pragmas <= 99 * 4, f"Expected <=4 schema_version PRAGMAs/checkout, got {sv_pragmas}"
        finally:
            pool.close_all()

        assert id(cw) not in pool._tenant_cells

    def test_nested_same_thread_checkouts_remain_isolated(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMORY_POOL_FAST_TENANT_SWITCH", "1")
        db_path = tmp_path / "nested.db"
        _bootstrap_db(db_path)
        _seed_tenant_memories(db_path)

        pool = infra_db._ConnectionPool(max_size=4)
        try:
            ca = pool.get(str(db_path), tenant_id="tenant_a")
            cb = pool.get(str(db_path), tenant_id="tenant_b")
            try:
                assert ca is not cb
                assert [
                    r[0] for r in ca.execute("SELECT id FROM tenant_memories").fetchall()
                ] == ["lessons/a1"]
                assert [
                    r[0] for r in cb.execute("SELECT id FROM tenant_memories").fetchall()
                ] == ["lessons/b1"]
            finally:
                pool.put(cb)
                pool.put(ca)
        finally:
            pool.close_all()

    def test_update_through_view_and_guard_triggers_persist_after_switch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMORY_POOL_FAST_TENANT_SWITCH", "1")
        db_path = tmp_path / "triggers.db"
        _bootstrap_db(db_path)
        _seed_tenant_memories(db_path)

        pool = infra_db._ConnectionPool(max_size=1)
        try:
            c0 = pool.get(str(db_path), tenant_id="default")
            pool.put(c0)

            ca = pool.get(str(db_path), tenant_id="tenant_a")
            ca.execute(
                "UPDATE tenant_memories SET content = 'alpha updated' WHERE id = 'lessons/a1'"
            )
            ca.commit()
            assert (
                ca.execute(
                    "SELECT content FROM tenant_memories WHERE id = 'lessons/a1'"
                ).fetchone()[0]
                == "alpha updated"
            )
            with pytest.raises(sqlite3.IntegrityError, match="tenant_id isolation violation"):
                ca.execute(
                    "INSERT INTO memories (id, content, source_file, tenant_id) "
                    "VALUES ('lessons/bad', 'bad', 'lessons/bad.md', '')"
                )
            with pytest.raises(sqlite3.IntegrityError, match="tenant_id isolation violation"):
                ca.execute(
                    "UPDATE memories SET tenant_id = NULL WHERE id = 'lessons/a1'"
                )
            pool.put(ca)

            cb = pool.get(str(db_path), tenant_id="tenant_b")
            # Cross-tenant update through view must affect 0 rows for tenant_b
            cur = cb.execute(
                "UPDATE tenant_memories SET content = 'pwned' WHERE id = 'lessons/a1'"
            )
            assert cur.rowcount == 0
            cb.commit()
            pool.put(cb)

            ca2 = pool.get(str(db_path), tenant_id="tenant_a")
            assert (
                ca2.execute(
                    "SELECT content FROM tenant_memories WHERE id = 'lessons/a1'"
                ).fetchone()[0]
                == "alpha updated"
            )
            pool.put(ca2)
        finally:
            pool.close_all()

    def test_include_global_toggle_and_thread_locality(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMORY_POOL_FAST_TENANT_SWITCH", "1")
        db_path = tmp_path / "include_global.db"
        _bootstrap_db(db_path)
        _seed_tenant_memories(db_path)

        pool = infra_db._ConnectionPool(max_size=2)
        try:
            infra_db.set_include_global(False)
            ca = pool.get(str(db_path), tenant_id="tenant_a")
            assert ca.execute("SELECT is_global()").fetchone()[0] == 0
            assert {
                r[0] for r in ca.execute("SELECT id FROM tenant_memories").fetchall()
            } == {"lessons/a1"}

            # Live toggle while connection is open
            infra_db.set_include_global(True)
            assert ca.execute("SELECT is_global()").fetchone()[0] == 1
            assert {
                r[0] for r in ca.execute("SELECT id FROM tenant_memories").fetchall()
            } == {"lessons/a1", "lessons/d1"}
            pool.put(ca)

            # Next tenant sees default+own under include_global=True, never tenant_a
            cb = pool.get(str(db_path), tenant_id="tenant_b")
            assert {
                r[0] for r in cb.execute("SELECT id FROM tenant_memories").fetchall()
            } == {"lessons/b1", "lessons/d1"}
            pool.put(cb)

            # Switching back to False immediately hides default rows again
            infra_db.set_include_global(False)
            cb2 = pool.get(str(db_path), tenant_id="tenant_b")
            assert cb2.execute("SELECT is_global()").fetchone()[0] == 0
            assert {
                r[0] for r in cb2.execute("SELECT id FROM tenant_memories").fetchall()
            } == {"lessons/b1"}
            pool.put(cb2)

            # Verify thread-local isolation across concurrent threads
            barrier = threading.Barrier(2)
            results: dict[str, set[str]] = {}

            def worker(name: str, ig: bool, tenant: str) -> None:
                infra_db.set_include_global(ig)
                try:
                    barrier.wait(timeout=5)
                    conn = pool.get(str(db_path), tenant_id=tenant)
                    try:
                        results[name] = {
                            r[0]
                            for r in conn.execute(
                                "SELECT id FROM tenant_memories"
                            ).fetchall()
                        }
                    finally:
                        pool.put(conn)
                finally:
                    infra_db.set_include_global(False)

            with ThreadPoolExecutor(max_workers=2) as ex:
                f1 = ex.submit(worker, "t_true", True, "tenant_a")
                f2 = ex.submit(worker, "t_false", False, "tenant_b")
                f1.result()
                f2.result()

            assert results["t_true"] == {"lessons/a1", "lessons/d1"}
            assert results["t_false"] == {"lessons/b1"}
        finally:
            infra_db.set_include_global(False)
            pool.close_all()

    def test_fail_closed_auth_mode_closed_evicts_on_setup_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMORY_POOL_FAST_TENANT_SWITCH", "1")
        monkeypatch.setenv("MEMORY_AUTH_MODE", "closed")
        db_path = tmp_path / "fail_closed.db"
        _bootstrap_db(db_path)

        pool = infra_db._ConnectionPool(max_size=2)
        try:
            c0 = pool.get(str(db_path), tenant_id="default")
            pool.put(c0)
            old_id = id(c0)
            assert old_id in pool._tenant_cells

            # Direct _setup_tenant_view failure under MEMORY_AUTH_MODE=closed must raise
            bad_conn = mock.MagicMock()
            bad_conn.execute.side_effect = sqlite3.OperationalError("boom")
            bad_conn.create_function.side_effect = sqlite3.OperationalError("boom")
            with pytest.raises(sqlite3.OperationalError, match="boom"):
                infra_db._setup_tenant_view(bad_conn, "tenant_a")

            # Pool get failure must raise and evict conn + cell
            with mock.patch(
                "infra.db._setup_tenant_view",
                side_effect=RuntimeError("view setup denied"),
            ):
                with pytest.raises(RuntimeError, match="view setup denied"):
                    pool.get(str(db_path), tenant_id="tenant_a")

            assert old_id not in pool._tenant_cells
            assert pool.get_state()["idle"] == 0
            assert pool.get_state()["active"] == 0
        finally:
            pool.close_all()

    def test_schema_version_none_bypasses_fast_path_fail_closed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMORY_POOL_FAST_TENANT_SWITCH", "1")
        db_path = tmp_path / "sv_none.db"
        _bootstrap_db(db_path)

        pool = infra_db._ConnectionPool(max_size=1)
        try:
            c0 = pool.get(str(db_path), tenant_id="default")
            pool.put(c0)

            ddl_stmts: list[str] = []
            c0.set_trace_callback(lambda sql: ddl_stmts.append(sql) if _is_ddl(sql) else None)
            try:
                with mock.patch("infra.db._get_schema_versions", return_value=None):
                    pool._bind_tenant_view_from_pool(c0, "tenant_a", None)
            finally:
                c0.set_trace_callback(None)

            assert len(ddl_stmts) > 0
            assert c0.execute("SELECT tenant_id()").fetchone()[0] == "tenant_a"
        finally:
            pool.close_all()

    def test_external_drop_view_spoof_and_drop_trigger_rebuild_cleanly(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMORY_POOL_FAST_TENANT_SWITCH", "1")
        db_path = tmp_path / "ext_ddl.db"
        _bootstrap_db(db_path)
        _seed_tenant_memories(db_path)

        pool = infra_db._ConnectionPool(max_size=1)
        try:
            c1 = pool.get(str(db_path), tenant_id="tenant_a")
            c1.execute("DROP VIEW tenant_memories")
            pool.put(c1)

            c2 = pool.get(str(db_path), tenant_id="tenant_b")
            assert [
                r[0] for r in c2.execute("SELECT id FROM tenant_memories").fetchall()
            ] == ["lessons/b1"]

            # Spoof tenant_memories with an unfiltered view -> temp.schema_version bumps
            c2.execute("DROP VIEW tenant_memories")
            c2.execute("CREATE TEMP VIEW tenant_memories AS SELECT * FROM memories")
            pool.put(c2)

            c3 = pool.get(str(db_path), tenant_id="tenant_a")
            assert [
                r[0] for r in c3.execute("SELECT id FROM tenant_memories").fetchall()
            ] == ["lessons/a1"]

            # Drop guard trigger & update trigger -> both must rebuild
            c3.execute("DROP TRIGGER _guard_tenant_insert_memories")
            c3.execute("DROP TRIGGER _tenant_memories_update")
            pool.put(c3)

            c4 = pool.get(str(db_path), tenant_id="tenant_a")
            triggers = {
                r[0]
                for r in c4.execute(
                    "SELECT name FROM sqlite_temp_master WHERE type='trigger'"
                ).fetchall()
            }
            assert "_guard_tenant_insert_memories" in triggers
            assert "_tenant_memories_update" in triggers
            pool.put(c4)
        finally:
            pool.close_all()

    def test_main_schema_version_bump_verifies_objects_and_detects_new_guarded_table(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMORY_POOL_FAST_TENANT_SWITCH", "1")
        db_path = tmp_path / "main_sv_bump.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            "CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT, source_file TEXT, tenant_id TEXT DEFAULT 'default')"
        )
        conn.commit()
        conn.close()

        pool = infra_db._ConnectionPool(max_size=1)
        try:
            # Skip full schema setup so we can control main schema additions directly.
            with mock.patch.object(pool, "_ensure_full_schema"):
                c1 = pool.get(str(db_path), tenant_id="tenant_a")
                pool.put(c1)

                # Unrelated table bump -> objects still intact -> zero DDL on switch
                ext = sqlite3.connect(str(db_path))
                ext.execute("CREATE TABLE unrelated_tbl (id INTEGER PRIMARY KEY)")
                ext.commit()
                ext.close()

                ddl_stmts: list[str] = []
                c1.set_trace_callback(
                    lambda sql: ddl_stmts.append(sql) if _is_ddl(sql) else None
                )
                try:
                    c2 = pool.get(str(db_path), tenant_id="tenant_b")
                    assert c2.execute("SELECT tenant_id()").fetchone()[0] == "tenant_b"
                    pool.put(c2)
                finally:
                    c1.set_trace_callback(None)
                assert ddl_stmts == []

                # Adding a guarded table must trigger rebuild to install its guard triggers
                ext2 = sqlite3.connect(str(db_path))
                ext2.execute(
                    "CREATE TABLE belief_assertions (id TEXT PRIMARY KEY, tenant_id TEXT)"
                )
                ext2.commit()
                ext2.close()

                c3 = pool.get(str(db_path), tenant_id="tenant_a")
                triggers = {
                    r[0]
                    for r in c3.execute(
                        "SELECT name FROM sqlite_temp_master WHERE type='trigger'"
                    ).fetchall()
                }
                assert "_guard_tenant_insert_belief_assertions" in triggers
                assert "_guard_tenant_update_belief_assertions" in triggers
                pool.put(c3)
        finally:
            pool.close_all()

    def test_kill_switch_restores_full_ddl_and_preserves_isolation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMORY_POOL_FAST_TENANT_SWITCH", "0")
        db_path = tmp_path / "kill_switch.db"
        _bootstrap_db(db_path)
        _seed_tenant_memories(db_path)

        pool = infra_db._ConnectionPool(max_size=1)
        try:
            c0 = pool.get(str(db_path), tenant_id="default")
            assert id(c0) not in pool._tenant_cells
            pool.put(c0)

            ddl_stmts: list[str] = []
            c0.set_trace_callback(
                lambda sql: ddl_stmts.append(sql) if _is_ddl(sql) else None
            )
            try:
                ca = pool.get(str(db_path), tenant_id="tenant_a")
                assert [
                    r[0] for r in ca.execute("SELECT id FROM tenant_memories").fetchall()
                ] == ["lessons/a1"]
                pool.put(ca)

                cb = pool.get(str(db_path), tenant_id="tenant_b")
                assert [
                    r[0] for r in cb.execute("SELECT id FROM tenant_memories").fetchall()
                ] == ["lessons/b1"]
                pool.put(cb)
            finally:
                c0.set_trace_callback(None)

            assert len(ddl_stmts) > 0
            assert id(c0) not in pool._tenant_cells
        finally:
            pool.close_all()

    def test_pool_clear_and_close_purge_tenant_cells(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMORY_POOL_FAST_TENANT_SWITCH", "1")
        db1 = tmp_path / "c1.db"
        db2 = tmp_path / "c2.db"
        _bootstrap_db(db1)
        _bootstrap_db(db2)

        pool = infra_db._ConnectionPool(max_size=4)
        try:
            c1 = pool.get(str(db1), tenant_id="tenant_a")
            c2 = pool.get(str(db2), tenant_id="tenant_b")
            pool.put(c1)
            pool.put(c2)
            id1, id2 = id(c1), id(c2)
            assert id1 in pool._tenant_cells
            assert id2 in pool._tenant_cells

            pool.close(str(db1))
            assert id1 not in pool._tenant_cells
            assert id2 in pool._tenant_cells

            pool.clear(optimize=False)
            assert id2 not in pool._tenant_cells
        finally:
            pool.close_all()

    def test_recycled_conn_identity_mismatch_forces_full_rebuild(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMORY_POOL_FAST_TENANT_SWITCH", "1")
        db_path = tmp_path / "identity_guard.db"
        _bootstrap_db(db_path)

        pool = infra_db._ConnectionPool(max_size=1)
        try:
            c0 = pool.get(str(db_path), tenant_id="default")
            sv = infra_db._get_schema_versions(c0)
            assert sv is not None
            # Simulate a stale cell left behind by a recycled Python id(conn).
            fake_owner = object()
            pool._tenant_cells[id(c0)] = (
                fake_owner,
                ["stale-tenant"],
                sv[0],
                sv[1],
                frozenset({"_tenant_memories_update"}),
                frozenset({"memories"}),
                False,
            )
            ddl_stmts: list[str] = []
            c0.set_trace_callback(
                lambda sql: ddl_stmts.append(sql) if _is_ddl(sql) else None
            )
            try:
                pool._bind_tenant_view_from_pool(c0, "tenant_a", sv)
            finally:
                c0.set_trace_callback(None)

            assert len(ddl_stmts) > 0
            assert pool._tenant_cells[id(c0)][0] is c0
            assert c0.execute("SELECT tenant_id()").fetchone()[0] == "tenant_a"
            pool.put(c0)
        finally:
            pool.close_all()

    def test_concurrent_put_and_clear_leaves_no_zombie_conn_or_cell(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMORY_POOL_FAST_TENANT_SWITCH", "1")
        db_path = tmp_path / "race_put_clear.db"
        _bootstrap_db(db_path)

        pool = infra_db._ConnectionPool(max_size=2)
        try:
            c = pool.get(str(db_path), tenant_id="tenant_a")
            entered = threading.Event()
            proceed = threading.Event()
            real_setup = infra_db._setup_tenant_view

            def blocking_setup(
                conn,
                tenant_id,
                *,
                fail_closed=None,
                _from_pool=False,
                view_only=False,
            ):
                entered.set()
                assert proceed.wait(timeout=5)
                return real_setup(
                    conn,
                    tenant_id,
                    fail_closed=fail_closed,
                    _from_pool=_from_pool,
                    view_only=view_only,
                )

            with mock.patch("infra.db._setup_tenant_view", side_effect=blocking_setup):
                t_put = threading.Thread(target=pool.put, args=(c,))
                t_put.start()
                assert entered.wait(timeout=5)
                pool.clear(optimize=False)
                proceed.set()
                t_put.join(timeout=5)
                assert not t_put.is_alive()

            assert pool._pool == {}
            assert pool._pooled_ids == set()
            assert pool._view_state == {}
            assert pool._tenant_cells == {}
        finally:
            pool.close_all()


class TestIsJournalDbPath:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("journal.db", True),
            ("/tmp/agentic/journal.db", True),
            (Path("/tmp/agentic/journal.db"), True),
            ("/tmp/agentic/memory.db", False),
            ("/tmp/agentic/journal.db-wal", False),
            ("/tmp/agentic/my_journal.db", False),
            ("", False),
        ],
    )
    def test_basename_check(self, value: str | Path, expected: bool) -> None:
        assert infra_db._is_journal_db_path(value) is expected


class TestMigrationDirStateMemoization:
    def test_memoizes_within_ttl_and_invalidates_on_add_delete_and_replace(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mig_dir = tmp_path / "migrations"
        mig_dir.mkdir()
        (mig_dir / "001_init.sql").write_text("SELECT 1;", encoding="utf-8")
        (mig_dir / "001_init.down.sql").write_text("SELECT 0;", encoding="utf-8")

        monkeypatch.setattr(migration_runner, "MIGRATIONS_DIR", mig_dir)
        db_migrations.clear_migration_check_cache()

        real_scandir = os.scandir
        scan_count = 0

        def counting_scandir(path="."):
            nonlocal scan_count
            scan_count += 1
            return real_scandir(path)

        # Advance wall clock past the 50ms racy-tick window so manifest caching activates.
        aged_time_ns = time.time_ns() + 200_000_000
        with (
            mock.patch("infra.db_migrations.os.scandir", side_effect=counting_scandir),
            mock.patch("infra.db_migrations.time.time_ns", return_value=aged_time_ns),
        ):
            s1 = db_migrations._compute_migration_dir_state()
            assert s1 is not None
            assert [e[0] for e in s1[2]] == ["001_init.sql"]
            assert scan_count == 1

            # Subsequent burst hits cache without scanning directory
            for _ in range(20):
                s_hit = db_migrations._compute_migration_dir_state()
                assert s_hit == s1
            assert scan_count == 1

            # Adding a migration file immediately invalidates cache
            (mig_dir / "002_second.sql").write_text("SELECT 2;", encoding="utf-8")
            s2 = db_migrations._compute_migration_dir_state()
            assert s2 is not None
            assert [e[0] for e in s2[2]] == ["001_init.sql", "002_second.sql"]
            assert scan_count == 2

            # Deleting a migration file immediately invalidates cache
            (mig_dir / "002_second.sql").unlink()
            s3 = db_migrations._compute_migration_dir_state()
            assert s3 is not None
            assert [e[0] for e in s3[2]] == ["001_init.sql"]
            assert scan_count == 3

            # Replacing directory with a new inode invalidates cache
            alt_dir = tmp_path / "migrations_alt"
            alt_dir.mkdir()
            (alt_dir / "001_alt.sql").write_text("SELECT 9;", encoding="utf-8")
            old_dir = tmp_path / "migrations_old"
            mig_dir.rename(old_dir)
            alt_dir.rename(mig_dir)
            s4 = db_migrations._compute_migration_dir_state()
            assert s4 is not None
            assert [e[0] for e in s4[2]] == ["001_alt.sql"]
            assert scan_count == 4

            # Clearing cache forces immediate rescan
            db_migrations.clear_migration_check_cache()
            s5 = db_migrations._compute_migration_dir_state()
            assert s5 == s4
            assert scan_count == 5

            # In-place same-length tamper MUST be detected immediately (OWASP A08-002)
            # without needing another os.scandir()!
            sql_file = mig_dir / "001_alt.sql"
            sql_file.write_text("SELECT 8;", encoding="utf-8")
            s6 = db_migrations._compute_migration_dir_state()
            assert s6 is not None
            assert s6 != s5
            assert scan_count == 5

            # TTL expiry triggers a fresh os.scandir()
            future = time.monotonic() + db_migrations._MIGRATION_DIR_STATE_TTL_S + 0.5
            with mock.patch("infra.db_migrations.time.monotonic", return_value=future):
                s7 = db_migrations._compute_migration_dir_state()
            assert s7 == s6
            assert scan_count == 6

    def test_racy_tick_bypasses_manifest_cache(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mig_dir = tmp_path / "racy_migrations"
        mig_dir.mkdir()
        (mig_dir / "001_init.sql").write_text("SELECT 1;", encoding="utf-8")
        monkeypatch.setattr(migration_runner, "MIGRATIONS_DIR", mig_dir)
        db_migrations.clear_migration_check_cache()

        real_scandir = os.scandir
        scan_count = 0

        def counting_scandir(path="."):
            nonlocal scan_count
            scan_count += 1
            return real_scandir(path)

        # Freshly modified directory is inside the 50ms racy-tick window -> no cache read/write
        with mock.patch("infra.db_migrations.os.scandir", side_effect=counting_scandir):
            s1 = db_migrations._compute_migration_dir_state()
            s2 = db_migrations._compute_migration_dir_state()
        assert s1 is not None and s2 == s1
        assert scan_count == 2
        assert str(mig_dir.resolve()) not in db_migrations._MIGRATION_DIR_STATE_CACHE

    def test_deleted_cached_sql_evicts_and_falls_back_to_scandir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mig_dir = tmp_path / "del_migrations"
        mig_dir.mkdir()
        f1 = mig_dir / "001_init.sql"
        f2 = mig_dir / "002_gone.sql"
        f1.write_text("SELECT 1;", encoding="utf-8")
        f2.write_text("SELECT 2;", encoding="utf-8")
        monkeypatch.setattr(migration_runner, "MIGRATIONS_DIR", mig_dir)
        db_migrations.clear_migration_check_cache()

        aged_time_ns = time.time_ns() + 200_000_000
        real_stat = os.stat
        triggered = False

        def stat_with_race_delete(path, *args, **kwargs):
            nonlocal triggered
            if not triggered and str(path).endswith("002_gone.sql"):
                triggered = True
                f2.unlink()
                raise FileNotFoundError(str(path))
            return real_stat(path, *args, **kwargs)

        with mock.patch("infra.db_migrations.time.time_ns", return_value=aged_time_ns):
            s1 = db_migrations._compute_migration_dir_state()
            assert s1 is not None
            assert [e[0] for e in s1[2]] == ["001_init.sql", "002_gone.sql"]

            # Even if dir_st appears unchanged during the race, FileNotFoundError
            # must evict the stale entry and fall back to os.scandir() (never sticky None).
            with mock.patch("infra.db_migrations.os.stat", side_effect=stat_with_race_delete):
                s2 = db_migrations._compute_migration_dir_state()

        assert triggered
        assert s2 is not None
        assert [e[0] for e in s2[2]] == ["001_init.sql"]

    def test_missing_or_file_dir_returns_none_without_caching(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        missing = tmp_path / "does_not_exist"
        monkeypatch.setattr(migration_runner, "MIGRATIONS_DIR", missing)
        db_migrations.clear_migration_check_cache()
        assert db_migrations._compute_migration_dir_state() is None

        not_a_dir = tmp_path / "a_file.txt"
        not_a_dir.write_text("nope", encoding="utf-8")
        monkeypatch.setattr(migration_runner, "MIGRATIONS_DIR", not_a_dir)
        assert db_migrations._compute_migration_dir_state() is None
        assert str(not_a_dir.resolve()) not in db_migrations._MIGRATION_DIR_STATE_CACHE


class TestW2ABenchmarks:
    def test_benchmark_pool_alt_tenant_and_mig_dir_burst(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_path = tmp_path / "bench_w2a.db"
        _bootstrap_db(db_path)

        def measure_alt_99(fast_env: str) -> tuple[float, int]:
            monkeypatch.setenv("MEMORY_POOL_FAST_TENANT_SWITCH", fast_env)
            pool = infra_db._ConnectionPool(max_size=2)
            try:
                cw = pool.get(str(db_path), tenant_id="default")
                pool.put(cw)
                ddl_count = 0

                def tracer(sql: str) -> None:
                    nonlocal ddl_count
                    if _is_ddl(sql):
                        ddl_count += 1

                cw.set_trace_callback(tracer)
                t0 = time.perf_counter()
                for i in range(99):
                    t = "tenant_a" if i % 2 == 0 else "tenant_b"
                    c = pool.get(str(db_path), tenant_id=t)
                    pool.put(c)
                dt_ms = (time.perf_counter() - t0) * 1000.0
                cw.set_trace_callback(None)
                return dt_ms, ddl_count
            finally:
                pool.close_all()

        off_samples = [measure_alt_99("0") for _ in range(3)]
        on_samples = [measure_alt_99("1") for _ in range(3)]
        off_ms = sorted(s[0] for s in off_samples)[1]
        on_ms = sorted(s[0] for s in on_samples)[1]
        off_ddl = off_samples[0][1]
        on_ddl = on_samples[0][1]
        assert off_ddl > 0
        assert on_ddl == 0
        assert on_ms < off_ms

        db_migrations.clear_migration_check_cache()
        t0 = time.perf_counter()
        st0 = db_migrations._compute_migration_dir_state()
        cold_ms = (time.perf_counter() - t0) * 1000.0
        t0 = time.perf_counter()
        for _ in range(50):
            assert db_migrations._compute_migration_dir_state() == st0
        warm_ms = (time.perf_counter() - t0) * 1000.0
        assert st0 is not None and len(st0[2]) > 0
        print(
            f"\n[W2-A BENCH] pool_99_alt_tenant (median of 3): off={off_ms:.2f}ms (ddl={off_ddl}) "
            f"-> on={on_ms:.2f}ms (ddl={on_ddl}) | speedup={off_ms / max(on_ms, 1e-6):.1f}x"
        )
        print(
            f"[W2-A BENCH] mig_dir_state: cold_1={cold_ms:.2f}ms | warm_50={warm_ms:.2f}ms "
            f"(active_files={len(st0[2])})"
        )
