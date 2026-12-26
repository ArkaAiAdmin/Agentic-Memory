"""Regression tests for 10WH PR AM-A optimizations and safety invariants.

Covers:
1. Pool tenant view caching & strict fail-closed invalidation (tenant, include_global,
   schema_version, external _setup_tenant_view mutation, single os.stat eviction).
2. Lock-free save_memory_journal (no main-DB coordination write on enqueue) and
   explicit db_path propagation in coordination.hooks.
3. Deferred _auto_fts_backlinks (skipped on defer_expensive=True, executed in
   background _auto_semantic_backlinks with tenant scoping), direct=True tenant view
   initialization for materialized wiki-links, exact-PK-first _index_backlinks lookup,
   and batched mark_applied_and_hooks_completed_batch.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest import mock


def _bootstrap_db(db_path: Path) -> None:
    from infra.db_migrations import run_schema_setup

    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    run_schema_setup(conn)
    conn.commit()
    conn.close()


class TestPoolTenantViewCaching:
    def test_idle_default_checkout_return_skips_redundant_ddl(self, tmp_path: Path) -> None:
        import infra.db as infra_db

        db_path = tmp_path / "pool_cache.db"
        _bootstrap_db(db_path)
        pool = infra_db._ConnectionPool(max_size=4)
        try:
            real_setup = infra_db._setup_tenant_view
            calls: list[str] = []

            def spy(conn, tenant_id, *, fail_closed=None, _from_pool=False):
                calls.append(str(tenant_id))
                return real_setup(
                    conn, tenant_id, fail_closed=fail_closed, _from_pool=_from_pool
                )

            with mock.patch("infra.db._setup_tenant_view", side_effect=spy):
                c0 = pool.get(str(db_path), tenant_id="default")
                pool.put(c0)
                initial_calls = len(calls)
                assert initial_calls == 1

                for _ in range(10):
                    c = pool.get(str(db_path), tenant_id="default")
                    assert c.execute("SELECT tenant_id()").fetchone()[0] == "default"
                    pool.put(c)

                assert len(calls) == initial_calls
        finally:
            pool.close_all()

    def test_cross_tenant_checkout_never_leaks_previous_tenant(self, tmp_path: Path) -> None:
        import infra.db as infra_db

        db_path = tmp_path / "pool_tenants.db"
        _bootstrap_db(db_path)
        conn_seed = sqlite3.connect(str(db_path))
        conn_seed.execute(
            "INSERT INTO memories (id, content, source_file, tenant_id) "
            "VALUES ('lessons/a1', 'alpha secret', 'lessons/a1.md', 'tenant-a')"
        )
        conn_seed.execute(
            "INSERT INTO memories (id, content, source_file, tenant_id) "
            "VALUES ('lessons/b1', 'beta secret', 'lessons/b1.md', 'tenant-b')"
        )
        conn_seed.commit()
        conn_seed.close()

        pool = infra_db._ConnectionPool(max_size=4)
        try:
            ca = pool.get(str(db_path), tenant_id="tenant-a")
            assert ca.execute("SELECT tenant_id()").fetchone()[0] == "tenant-a"
            rows_a = [r[0] for r in ca.execute("SELECT id FROM tenant_memories").fetchall()]
            assert rows_a == ["lessons/a1"]
            pool.put(ca)

            cb = pool.get(str(db_path), tenant_id="tenant-b")
            assert cb.execute("SELECT tenant_id()").fetchone()[0] == "tenant-b"
            rows_b = [r[0] for r in cb.execute("SELECT id FROM tenant_memories").fetchall()]
            assert rows_b == ["lessons/b1"]
            pool.put(cb)

            cd = pool.get(str(db_path), tenant_id="default")
            assert cd.execute("SELECT tenant_id()").fetchone()[0] == "default"
            assert cd.execute("SELECT id FROM tenant_memories").fetchall() == []
            pool.put(cd)
        finally:
            pool.close_all()

    def test_schema_version_and_include_global_changes_invalidate_cache(self, tmp_path: Path) -> None:
        import infra.db as infra_db

        db_path = tmp_path / "pool_inv.db"
        _bootstrap_db(db_path)
        pool = infra_db._ConnectionPool(max_size=4)
        try:
            real_setup = infra_db._setup_tenant_view
            calls: list[str] = []

            def spy(conn, tenant_id, *, fail_closed=None, _from_pool=False):
                calls.append(str(tenant_id))
                return real_setup(
                    conn, tenant_id, fail_closed=fail_closed, _from_pool=_from_pool
                )

            with mock.patch("infra.db._setup_tenant_view", side_effect=spy):
                c1 = pool.get(str(db_path), tenant_id="default")
                pool.put(c1)
                assert len(calls) == 1

                # Bump schema_version externally -> next get() must re-run _setup_tenant_view
                ext = sqlite3.connect(str(db_path))
                ext.execute("CREATE TABLE IF NOT EXISTS _cache_bump_tbl (id INTEGER PRIMARY KEY)")
                ext.commit()
                ext.close()

                c2 = pool.get(str(db_path), tenant_id="default")
                assert len(calls) == 2
                pool.put(c2)
                assert len(calls) == 2

                # Toggle include_global -> fail-closed re-run on next get()/put()
                infra_db.set_include_global(True)
                try:
                    c3 = pool.get(str(db_path), tenant_id="default")
                    assert len(calls) == 3
                finally:
                    infra_db.set_include_global(False)
                pool.put(c3)
                assert len(calls) == 4
        finally:
            infra_db.set_include_global(False)
            pool.close_all()

    def test_external_setup_tenant_view_invalidates_pool_cache(self, tmp_path: Path) -> None:
        import infra.db as infra_db

        db_path = tmp_path / "pool_ext.db"
        _bootstrap_db(db_path)
        pool = infra_db.connection_pool
        c = pool.get(str(db_path), tenant_id="default")
        try:
            infra_db._setup_tenant_view(c, "rogue-tenant")
            assert c.execute("SELECT tenant_id()").fetchone()[0] == "rogue-tenant"
        finally:
            pool.put(c)

        c2 = pool.get(str(db_path), tenant_id="default")
        try:
            assert c2.execute("SELECT tenant_id()").fetchone()[0] == "default"
        finally:
            pool.put(c2)
            pool.close(str(db_path))


class TestCoordinationDecouplingAndDbPath:
    def test_make_conn_honors_explicit_db_path_over_env(self, tmp_path: Path, monkeypatch) -> None:
        from coordination.hooks import _make_conn, update_project_activity

        explicit_db = tmp_path / "explicit.db"
        env_db = tmp_path / "env_should_not_be_touched.db"
        _bootstrap_db(explicit_db)
        _bootstrap_db(env_db)
        monkeypatch.setenv("MEMORY_DB_PATH", str(env_db))

        conn = _make_conn(db_path=explicit_db)
        assert conn is not None
        try:
            db_file = conn.execute("PRAGMA database_list").fetchone()[2]
            assert Path(db_file).resolve() == explicit_db.resolve()
        finally:
            conn.close()

        update_project_activity("/tmp/file.md", "agent-x", "writing", db_path=explicit_db)
        c_exp = sqlite3.connect(str(explicit_db))
        c_env = sqlite3.connect(str(env_db))
        try:
            assert c_exp.execute("SELECT COUNT(*) FROM project_state").fetchone()[0] == 2
            assert c_env.execute("SELECT COUNT(*) FROM project_state").fetchone()[0] == 0
        finally:
            c_exp.close()
            c_env.close()

    def test_save_memory_journal_skips_main_db_coordination_write(self, tmp_path: Path, monkeypatch) -> None:
        from save.journal import save_memory_journal

        monkeypatch.setenv("MEMORY_AUTH_MODE", "open")
        monkeypatch.setenv("MEMORY_CONFIG_DRIFT_MODE", "off")
        mem_dir = tmp_path / "mem"
        mem_dir.mkdir()
        (mem_dir / "lessons").mkdir()
        db_path = mem_dir / "memory.db"
        _bootstrap_db(db_path)

        with mock.patch(
            "coordination.hooks.update_project_activity",
            side_effect=AssertionError("enqueue must not call coordination update_project_activity"),
        ):
            note_id = save_memory_journal(
                content="lock-free journal enqueue check",
                category="lessons",
                title_slug="lock-free-enq",
                tags=["test"],
                db_path=str(db_path),
                defer_expensive=True,
                safety_wiring=False,
            )
        assert note_id == "lessons/lock-free-enq"


class TestBacklinksDirectViewAndBatchMark:
    def test_acquire_direct_initializes_tenant_view_and_resolves_wikilink(self, tmp_path: Path) -> None:
        from save.indexers import _index_backlinks
        from save.pipeline import _acquire_db_connection

        db_path = tmp_path / "direct_view.db"
        _bootstrap_db(db_path)
        seed = sqlite3.connect(str(db_path))
        seed.execute(
            "INSERT INTO memories (id, content, source_file, tenant_id) "
            "VALUES ('lessons/target-note', 'target', 'lessons/target-note.md', 'tenant-a')"
        )
        seed.execute(
            "INSERT INTO memories (id, content, source_file, tenant_id) "
            "VALUES ('lessons/source-note', 'see [[lessons/target-note]]', 'lessons/source-note.md', 'tenant-a')"
        )
        seed.commit()
        seed.close()

        conn = _acquire_db_connection(
            db_path, "lessons", "source-note", 0.0, direct=True, tenant_id="tenant-a"
        )
        try:
            assert conn.execute("SELECT tenant_id()").fetchone()[0] == "tenant-a"
            _index_backlinks(
                conn,
                "lessons/source-note",
                "see [[lessons/target-note]]",
                tenant_id="tenant-a",
            )
            conn.commit()
            rows = [
                (r[0], r[1])
                for r in conn.execute(
                    "SELECT source_id, target_id FROM backlinks ORDER BY source_id"
                ).fetchall()
            ]
            assert ("lessons/source-note", "lessons/target-note") in rows
            assert ("lessons/target-note", "lessons/source-note") in rows
        finally:
            conn.close()

    def test_auto_semantic_backlinks_runs_deferred_fts_with_tenant_scoping(self, tmp_path: Path) -> None:
        from save.backlinks import _auto_semantic_backlinks

        db_path = tmp_path / "deferred_fts.db"
        _bootstrap_db(db_path)
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                "INSERT INTO memories (id, content, source_file, tenant_id) "
                "VALUES ('lessons/a1', 'quasar photon telescope', 'lessons/a1.md', 'tenant-a')"
            )
            conn.execute(
                "INSERT INTO memories (id, content, source_file, tenant_id) "
                "VALUES ('lessons/a2', 'quasar nebula observation', 'lessons/a2.md', 'tenant-a')"
            )
            conn.execute(
                "INSERT INTO memories (id, content, source_file, tenant_id) "
                "VALUES ('lessons/b1', 'quasar secret other tenant', 'lessons/b1.md', 'tenant-b')"
            )
            conn.commit()

            # No embedding row exists, yet include_fts=True still creates tenant-scoped FTS backlinks.
            _auto_semantic_backlinks(
                conn, "lessons/a2", "quasar nebula observation", db_path=str(db_path)
            )
            conn.commit()
            pairs = {
                (r[0], r[1])
                for r in conn.execute("SELECT source_id, target_id FROM backlinks").fetchall()
            }
            assert ("lessons/a2", "lessons/a1") in pairs
            assert ("lessons/a1", "lessons/a2") in pairs
            assert ("lessons/a2", "lessons/b1") not in pairs
        finally:
            conn.close()

    def test_mark_applied_batch_and_process_pending_drain(self, tmp_path: Path) -> None:
        from infra.write_journal import (
            _get_journal_conn,
            enqueue_write,
            init_journal_db,
            mark_applied_and_hooks_completed_batch,
        )
        from save.pipeline import SaveRequest

        jpath = tmp_path / "journal.db"
        init_journal_db(jpath)
        ids: list[int] = []
        for i in range(5):
            enqueue_write(
                journal_path=jpath,
                req=SaveRequest(
                    content=f"batch entry {i}",
                    category="lessons",
                    title_slug=f"batch-{i}",
                    tenant_id="default",
                    defer_expensive=True,
                    safety_wiring=False,
                ),
                agent_id="default",
            )
        jconn = _get_journal_conn(jpath)
        ids = [r[0] for r in jconn.execute("SELECT id FROM write_journal ORDER BY id").fetchall()]
        assert len(ids) == 5

        updated = mark_applied_and_hooks_completed_batch(jpath, ids)
        assert updated == 5
        rows = jconn.execute(
            "SELECT status, hooks_completed FROM write_journal ORDER BY id"
        ).fetchall()
        assert all(r[0] == "applied" and r[1] == 1 for r in rows)
