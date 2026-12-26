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

    def test_external_drop_view_and_trigger_detected_and_rebuilt(self, tmp_path: Path) -> None:
        import infra.db as infra_db

        db_path = tmp_path / "pool_drop_temp.db"
        _bootstrap_db(db_path)
        pool = infra_db._ConnectionPool(max_size=4)
        try:
            c1 = pool.get(str(db_path), tenant_id="default")
            # Drop temp view externally on the pooled connection -> temp.schema_version bumps
            c1.execute("DROP VIEW IF EXISTS tenant_memories")
            pool.put(c1)

            c2 = pool.get(str(db_path), tenant_id="default")
            # Must have rebuilt tenant_memories view cleanly
            c2.execute("SELECT COUNT(*) FROM tenant_memories").fetchone()
            guard_triggers = [
                r[0]
                for r in c2.execute(
                    "SELECT name FROM sqlite_temp_master WHERE type='trigger' AND name LIKE '_guard_tenant_%'"
                ).fetchall()
            ]
            # Drop a guard trigger if present, otherwise drop tenant_memories_update trigger
            target_trigger = (
                guard_triggers[0]
                if guard_triggers
                else (
                    c2.execute(
                        "SELECT name FROM sqlite_temp_master WHERE type='trigger' LIMIT 1"
                    ).fetchone()
                    or [None]
                )[0]
            )
            assert target_trigger is not None
            c2.execute(f'DROP TRIGGER "{target_trigger}"')
            pool.put(c2)

            c3 = pool.get(str(db_path), tenant_id="default")
            rebuilt_triggers = {
                r[0]
                for r in c3.execute(
                    "SELECT name FROM sqlite_temp_master WHERE type='trigger'"
                ).fetchall()
            }
            assert target_trigger in rebuilt_triggers
            pool.put(c3)
        finally:
            pool.close_all()

    def test_put_rolls_back_active_transaction_before_view_reset(self, tmp_path: Path) -> None:
        import infra.db as infra_db

        db_path = tmp_path / "pool_rb.db"
        _bootstrap_db(db_path)
        pool = infra_db._ConnectionPool(max_size=4)
        try:
            ca = pool.get(str(db_path), tenant_id="tenant-a")
            ca.execute(
                "INSERT INTO memories (id, content, source_file, tenant_id) "
                "VALUES ('lessons/uncommitted', 'ghost', 'lessons/uncommitted.md', 'tenant-a')"
            )
            assert ca.in_transaction
            pool.put(ca)

            c_check = pool.get(str(db_path), tenant_id="default")
            assert not c_check.in_transaction
            assert c_check.execute("SELECT tenant_id()").fetchone()[0] == "default"
            assert (
                c_check.execute(
                    "SELECT COUNT(*) FROM memories WHERE id='lessons/uncommitted'"
                ).fetchone()[0]
                == 0
            )
            pool.put(c_check)
        finally:
            pool.close_all()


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

    def test_custom_db_path_save_lock_isolation(self, tmp_path: Path, monkeypatch) -> None:
        from save import pipeline

        custom_db = tmp_path / "custom.db"
        prod_db = tmp_path / "prod_must_stay_clean.db"
        _bootstrap_db(custom_db)
        _bootstrap_db(prod_db)
        monkeypatch.setenv("MEMORY_DB_PATH", str(prod_db))

        target_file = str(tmp_path / "lessons" / "isolated.md")
        pipeline._coordination_acquire_lock(target_file, custom_db)
        try:
            assert pipeline._coordination_verify_fence(target_file, custom_db) is True
            c_custom = sqlite3.connect(str(custom_db))
            c_prod = sqlite3.connect(str(prod_db))
            try:
                assert c_custom.execute("SELECT COUNT(*) FROM file_locks").fetchone()[0] == 1
                assert c_prod.execute("SELECT COUNT(*) FROM file_locks").fetchone()[0] == 0
            finally:
                c_custom.close()
                c_prod.close()
        finally:
            pipeline._coordination_release_lock(target_file, custom_db)

        c_custom = sqlite3.connect(str(custom_db))
        c_prod = sqlite3.connect(str(prod_db))
        try:
            assert c_custom.execute("SELECT COUNT(*) FROM file_locks").fetchone()[0] == 0
            assert c_prod.execute("SELECT COUNT(*) FROM file_locks").fetchone()[0] == 0
        finally:
            c_custom.close()
            c_prod.close()

    def test_materialize_journal_once_clears_activity_on_saga_failure(self, tmp_path: Path) -> None:
        import json
        from infra.write_journal import init_journal_db
        from save.journal import _materialize_journal_once

        mem_dir = tmp_path / "mem"
        mem_dir.mkdir()
        (mem_dir / "lessons").mkdir()
        db_path = mem_dir / "memory.db"
        _bootstrap_db(db_path)
        jpath = tmp_path / "journal.db"
        init_journal_db(jpath)

        entry = {
            "id": 1,
            "note_id": "lessons/saga-boom",
            "category": "lessons",
            "title_slug": "saga-boom",
            "content": "trigger saga failure",
            "tags": "[]",
            "pinned": 0,
            "is_global": 0,
            "importance": 3,
            "tenant_id": "tenant-a",
            "epistemic_source": "agent",
            "belief_status": "active",
            "asserting_agent_id": "",
            "fact_type": "observation",
            "defer_expensive": 1,
            "data_subject_sub": None,
            "metadata": "{}",
            "safety_wiring": 0,
        }
        with mock.patch(
            "save.pipeline._persist_via_saga",
            side_effect=RuntimeError("boom"),
        ):
            try:
                _materialize_journal_once(
                    entry, mem_dir, "lessons/saga-boom", jpath, _defer_mark_applied=True
                )
                raise AssertionError("expected RuntimeError")
            except RuntimeError as exc:
                assert "boom" in str(exc)

        check = sqlite3.connect(str(db_path))
        try:
            row = check.execute(
                "SELECT value FROM project_state WHERE project_id='tenant-a' AND key LIKE 'agent:%:status'"
            ).fetchone()
            assert row is not None
            assert json.loads(row[0])["activity"] == "idle"
        finally:
            check.close()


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

            # Default include_fts=False must NOT invoke _auto_fts_backlinks (no double-run in sync callers).
            with mock.patch("save.backlinks._auto_fts_backlinks") as fts_mock:
                _auto_semantic_backlinks(
                    conn, "lessons/a2", "quasar nebula observation", db_path=str(db_path)
                )
                fts_mock.assert_not_called()

            # No embedding row exists, yet include_fts=True still creates tenant-scoped FTS backlinks.
            _auto_semantic_backlinks(
                conn,
                "lessons/a2",
                "quasar nebula observation",
                db_path=str(db_path),
                include_fts=True,
                tenant_id="tenant-a",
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

    def test_deferred_fts_backlinks_fail_closed_and_handler_forwards_tenant(self, tmp_path: Path) -> None:
        from background.background_worker import handle_semantic_backlinks
        from save.backlinks import _auto_semantic_backlinks

        db_path = tmp_path / "fail_closed_fts.db"
        _bootstrap_db(db_path)
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                "INSERT INTO memories (id, content, source_file, tenant_id) "
                "VALUES ('lessons/def1', 'cobalt magnet spectrum', 'lessons/def1.md', 'default')"
            )
            conn.execute(
                "INSERT INTO memories (id, content, source_file, tenant_id, deleted_at) "
                "VALUES ('lessons/ta_del', 'cobalt magnet deleted', 'lessons/ta_del.md', 'tenant-a', '2026-01-01T00:00:00Z')"
            )
            conn.commit()

            # Deleted row without explicit tenant_id must fail closed (must NOT link into 'default').
            _auto_semantic_backlinks(
                conn,
                "lessons/ta_del",
                "cobalt magnet deleted",
                db_path=str(db_path),
                include_fts=True,
            )
            conn.commit()
            assert conn.execute("SELECT COUNT(*) FROM backlinks").fetchone()[0] == 0

            # Worker handler forwards tenant_id and include_fts=True explicitly.
            with mock.patch("save.backlinks._auto_semantic_backlinks") as sem_mock:
                handle_semantic_backlinks(
                    {
                        "memory_id": "lessons/ta1",
                        "content": "cobalt magnet note",
                        "tenant_id": "tenant-a",
                    },
                    conn,
                    db_path,
                )
                sem_mock.assert_called_once_with(
                    conn,
                    "lessons/ta1",
                    "cobalt magnet note",
                    db_path=str(db_path),
                    include_fts=True,
                    tenant_id="tenant-a",
                )
        finally:
            conn.close()

    def test_acquire_direct_closes_conn_on_view_setup_failure(self, tmp_path: Path) -> None:
        from save.pipeline import _acquire_db_connection

        db_path = tmp_path / "direct_fail.db"
        _bootstrap_db(db_path)
        closed_flags: list[bool] = []
        real_connect = sqlite3.connect

        class TrackingConn:
            def __init__(self, inner):
                self._inner = inner

            def __getattr__(self, name):
                return getattr(self._inner, name)

            def close(self):
                closed_flags.append(True)
                return self._inner.close()

        with (
            mock.patch(
                "sqlite3.connect",
                side_effect=lambda *a, **kw: TrackingConn(real_connect(*a, **kw)),
            ),
            mock.patch(
                "infra.db._setup_tenant_view",
                side_effect=RuntimeError("view fail"),
            ) as setup_mock,
        ):
            try:
                _acquire_db_connection(
                    db_path, "lessons", "s", 0.0, direct=True, tenant_id="tenant-a"
                )
                raise AssertionError("expected RuntimeError")
            except RuntimeError as exc:
                assert "view fail" in str(exc)
            assert setup_mock.call_args.kwargs.get("fail_closed") is True
            assert closed_flags == [True]

    def test_mark_applied_batch_uses_begin_immediate_and_rolls_back(self, tmp_path: Path) -> None:
        from infra.write_journal import (
            _get_journal_conn,
            enqueue_write,
            init_journal_db,
            mark_applied_and_hooks_completed_batch,
        )
        from save.pipeline import SaveRequest

        jpath = tmp_path / "journal_rb.db"
        init_journal_db(jpath)
        enqueue_write(
            journal_path=jpath,
            req=SaveRequest(
                content="rb test",
                category="lessons",
                title_slug="rb-0",
                tenant_id="default",
                defer_expensive=True,
                safety_wiring=False,
            ),
            agent_id="default",
        )
        jconn = _get_journal_conn(jpath)
        eid = jconn.execute("SELECT id FROM write_journal").fetchone()[0]

        class FailingCommitConn:
            def __init__(self, inner):
                self._inner = inner
                self.statements: list[str] = []
                self.rolled_back = False

            def execute(self, sql, *args):
                self.statements.append(sql)
                return self._inner.execute(sql, *args)

            def commit(self):
                raise sqlite3.OperationalError("simulated commit failure")

            def rollback(self):
                self.rolled_back = True
                return self._inner.rollback()

        wrapped = FailingCommitConn(jconn)
        with mock.patch("infra.write_journal._get_journal_conn", return_value=wrapped):
            try:
                mark_applied_and_hooks_completed_batch(jpath, [eid])
                raise AssertionError("expected OperationalError")
            except sqlite3.OperationalError:
                pass
        assert wrapped.statements[0] == "BEGIN IMMEDIATE"
        assert wrapped.rolled_back is True
        assert not jconn.in_transaction

    def test_process_pending_journal_entries_subbatch_flush_and_fallback(self, tmp_path: Path, caplog) -> None:
        import logging
        from infra.write_journal import (
            _get_journal_conn,
            enqueue_write,
            init_journal_db,
            process_pending_journal_entries,
        )
        from save.pipeline import SaveRequest

        jpath = tmp_path / "journal_drain.db"
        init_journal_db(jpath)
        target_base = tmp_path / "mem"
        target_base.mkdir()
        for i in range(12):
            enqueue_write(
                journal_path=jpath,
                req=SaveRequest(
                    content=f"drain entry {i}",
                    category="lessons",
                    title_slug=f"drain-{i}",
                    tenant_id="default",
                    defer_expensive=True,
                    safety_wiring=False,
                ),
                agent_id="default",
            )

        batch_sizes: list[int] = []
        import infra.write_journal as wj

        real_batch = wj.mark_applied_and_hooks_completed_batch

        def spy_batch(jp, ids):
            batch_sizes.append(len(ids))
            return real_batch(jp, ids)

        with (
            mock.patch("save.pipeline.materialize_journal_entry", return_value="ok"),
            mock.patch(
                "infra.write_journal.mark_applied_and_hooks_completed_batch",
                side_effect=spy_batch,
            ),
        ):
            processed = process_pending_journal_entries(jpath, target_base)
        assert processed == 12
        # 12 entries -> sub-batch flush of 10 mid-loop, then remaining 2 in finally
        assert batch_sizes == [10, 2]

        # Now verify batch failure triggers fallback loop and logs errors explicitly
        for i in range(12, 15):
            enqueue_write(
                journal_path=jpath,
                req=SaveRequest(
                    content=f"fb entry {i}",
                    category="lessons",
                    title_slug=f"fb-{i}",
                    tenant_id="default",
                    defer_expensive=True,
                    safety_wiring=False,
                ),
                agent_id="default",
            )
        with (
            caplog.at_level(logging.ERROR),
            mock.patch("save.pipeline.materialize_journal_entry", return_value="ok"),
            mock.patch(
                "infra.write_journal.mark_applied_and_hooks_completed_batch",
                side_effect=RuntimeError("batch boom"),
            ),
            mock.patch(
                "infra.write_journal.mark_applied_and_hooks_completed",
                side_effect=RuntimeError("row boom"),
            ) as row_fb,
        ):
            processed_fb = process_pending_journal_entries(jpath, target_base)
        assert processed_fb == 3
        assert row_fb.call_count == 3
        assert any("fallback mark_applied failed" in rec.message for rec in caplog.records)
        assert _get_journal_conn(jpath).execute("SELECT COUNT(*) FROM write_journal").fetchone()[0] == 15

    def test_task_queue_init_cache_is_bounded(self, tmp_path: Path) -> None:
        from save import post_save_hooks as psh

        db_path = tmp_path / "tq_cap.db"
        _bootstrap_db(db_path)
        conn = sqlite3.connect(str(db_path))
        try:
            with psh._task_queue_init_lock:
                orig = set(psh._task_queue_init_cache)
                psh._task_queue_init_cache.clear()
                for i in range(psh._TASK_QUEUE_INIT_CACHE_MAX):
                    psh._task_queue_init_cache.add((f"/fake/{i}", i))
            try:
                psh._ensure_task_queue_initialized(conn, db_path)
                with psh._task_queue_init_lock:
                    assert len(psh._task_queue_init_cache) == 1
            finally:
                with psh._task_queue_init_lock:
                    psh._task_queue_init_cache.clear()
                    psh._task_queue_init_cache.update(orig)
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
