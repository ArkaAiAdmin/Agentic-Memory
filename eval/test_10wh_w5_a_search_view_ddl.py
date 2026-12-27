"""Tests for 10WH AM Wave-5 Lane A (W5-A):
Zero-DDL/view-only ``include_global`` view swap and read-only search restore.

Verifies:
1. Warm pooled ``include_global`` toggles take the ``view_only`` fast path:
   - Zero ``CREATE TEMP TRIGGER _guard_tenant_*`` re-executions.
   - Zero ``_GUARDED_TABLES_QUERY`` (``sqlite_master``) re-executions.
   - Only ``DROP VIEW``, ``CREATE TEMP VIEW``, and ``CREATE TEMP TRIGGER
     _tenant_memories_update`` execute (3 statements instead of 17+).
2. Strict parity:
   - W4-D equality predicate (``tenant_id = tenant_id()``) for pooled
     ``include_global=False`` and ``IN (tenant_id(), tenant_id_global())`` for
     pooled ``include_global=True``.
   - ``INSTEAD OF UPDATE`` trigger remains functional and tenant-isolated
     after view-only swaps.
   - Guard triggers remain active on every new/unverified connection and
     reject empty/NULL ``tenant_id`` writes.
3. Fail-closed invalidation:
   - Bumping ``main.schema_version`` re-runs full guard verification/triggers.
   - Dropping a guard trigger (bumping ``temp.schema_version``) recreates it.
   - Toggling during an open transaction clears cached view/cell state so
     rollback + same-value retry performs a full rebuild.
   - ``MEMORY_POOL_FAST_TENANT_SWITCH=0`` disables ``view_only``.
4. Idle pool reuse prefers matching ``(tenant, include_global)`` handle to
   eliminate avoidable ping-pong swaps.
5. ``search_memories`` and ``recall_context``:
   - Save ``prev_ig``, skip ``set_include_global`` when unchanged, and restore
     ``prev_ig`` AFTER ``safe_close_db(db)`` (including early-exit cache hits).
   - Outer caller's ``include_global=True`` is preserved across
     ``search_memories(..., include_global=False)`` and ``recall_context()``.
   - Zero guard-trigger re-executions on warm pooled connection across
     ``recall_context`` calls.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

import infra.db as infra_db
import infra.db_migrations as db_migrations
import recall.recall as recall_mod
import search.orchestrator as search_orch


def _bootstrap_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        db_migrations.run_schema_setup(conn)
        conn.commit()
    finally:
        conn.close()


def _seed_multi_tenant(db_path: Path, per_tenant: int = 5) -> dict[str, set[str]]:
    conn = sqlite3.connect(str(db_path))
    tenants = ["default", "tenant_a", "tenant_b", "t' OR '1'='1"]
    rows = []
    expected: dict[str, set[str]] = {t: set() for t in tenants}
    idx = 0
    for t in tenants:
        for j in range(per_tenant):
            mid = f"w5a/{idx}"
            ts = f"2026-01-{(idx % 28) + 1:02d}T{idx % 24:02d}:00:00Z"
            rows.append(
                (
                    mid,
                    f"w5a sqlite wal cache note {t} #{j}",
                    f"{mid}.md",
                    t,
                    ts,
                    ts,
                    ts,
                )
            )
            expected[t].add(mid)
            idx += 1
    try:
        conn.executemany(
            "INSERT INTO memories "
            "(id, content, source_file, tenant_id, created_at, updated_at, observed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        conn.commit()
    finally:
        conn.close()
    return expected


def _capture_sql(conn: sqlite3.Connection) -> list[str]:
    seen: list[str] = []
    conn.set_trace_callback(lambda sql: seen.append(" ".join(str(sql).split())))
    return seen


def _count_guard_ddls(stmts: list[str]) -> int:
    return sum(
        1
        for s in stmts
        if s.upper().startswith("CREATE TEMP TRIGGER") and "_GUARD_TENANT_" in s.upper()
    )


def _count_guarded_table_queries(stmts: list[str]) -> int:
    return sum(
        1
        for s in stmts
        if "SQLITE_MASTER" in s.upper() and "NAME IN (" in s.upper()
    )


def _count_view_ddls(stmts: list[str]) -> int:
    prefixes = (
        "DROP VIEW IF EXISTS TENANT_MEMORIES",
        "CREATE TEMP VIEW TENANT_MEMORIES",
        "DROP TRIGGER IF EXISTS _TENANT_MEMORIES_UPDATE",
        "CREATE TEMP TRIGGER _TENANT_MEMORIES_UPDATE",
    )
    return sum(1 for s in stmts if s.upper().startswith(prefixes))


class TestViewOnlyIncludeGlobalSwap:
    def test_warm_toggle_zero_guard_triggers_and_parity(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMORY_POOL_FAST_TENANT_SWITCH", "1")
        db_path = tmp_path / "w5a_warm.db"
        _bootstrap_db(db_path)
        expected = _seed_multi_tenant(db_path, per_tenant=4)

        pool = infra_db._ConnectionPool(max_size=1)
        try:
            infra_db.set_include_global(False)
            c0 = pool.get(str(db_path), tenant_id="tenant_a")
            pool.put(c0)

            seen = _capture_sql(c0)
            for i in range(10):
                ig = (i % 2) == 1
                infra_db.set_include_global(ig)
                conn = pool.get(str(db_path), tenant_id="tenant_a")
                try:
                    assert conn is c0
                    want = expected["tenant_a"] | (expected["default"] if ig else set())
                    got = [
                        r[0]
                        for r in conn.execute("SELECT id FROM tenant_memories ORDER BY id").fetchall()
                    ]
                    assert len(got) == len(set(got))
                    assert set(got) == want
                    view_sql = conn.execute(
                        "SELECT sql FROM sqlite_temp_master WHERE type='view' AND name='tenant_memories'"
                    ).fetchone()[0]
                    if ig:
                        assert "IN (tenant_id(), tenant_id_global())" in view_sql
                    else:
                        assert "tenant_id = tenant_id()" in view_sql
                    assert conn.execute("SELECT is_global()").fetchone()[0] == int(ig)
                finally:
                    pool.put(conn)

            # Live post-checkout toggle with view_only=True must also emit zero guard DDLs
            conn = pool.get(str(db_path), tenant_id="tenant_a")
            try:
                infra_db.set_include_global(True)
                assert {r[0] for r in conn.execute("SELECT id FROM tenant_memories")} == (
                    expected["tenant_a"] | expected["default"]
                )
                # INSTEAD OF UPDATE trigger works after view-only swap and blocks cross-tenant
                own_a = next(iter(expected["tenant_a"]))
                other_b = next(iter(expected["tenant_b"]))
                conn.execute(
                    "UPDATE tenant_memories SET content = 'w5a-updated' WHERE id = ?",
                    (own_a,),
                )
                cur = conn.execute(
                    "UPDATE tenant_memories SET content = 'pwned' WHERE id = ?",
                    (other_b,),
                )
                assert cur.rowcount == 0
                conn.commit()
                assert (
                    conn.execute("SELECT content FROM memories WHERE id = ?", (own_a,)).fetchone()[0]
                    == "w5a-updated"
                )
                assert (
                    conn.execute("SELECT content FROM memories WHERE id = ?", (other_b,)).fetchone()[0]
                    != "pwned"
                )
                # Guard triggers remain strictly active after view-only swaps
                with pytest.raises(sqlite3.IntegrityError, match="tenant_id isolation violation"):
                    conn.execute(
                        "INSERT INTO memories (id, content, source_file, tenant_id) "
                        "VALUES ('bad/w5a', 'x', 'bad/w5a.md', '')"
                    )
                conn.rollback()
            finally:
                infra_db.set_include_global(False)
                pool.put(conn)

            c0.set_trace_callback(None)
            assert _count_guard_ddls(seen) == 0, f"Unexpected guard trigger DDL: {seen}"
            assert _count_guarded_table_queries(seen) == 0, (
                f"Unexpected _GUARDED_TABLES_QUERY on warm toggle: {seen}"
            )
            assert _count_view_ddls(seen) > 0
            # Verify each explicit view_only swap used only 3 DDL statements
            # (DROP VIEW, CREATE TEMP VIEW, CREATE TEMP TRIGGER _tenant_memories_update)
            conn = pool.get(str(db_path), tenant_id="tenant_a")
            try:
                single_seen = _capture_sql(conn)
                sv = infra_db._get_schema_versions(conn)
                single_seen.clear()
                infra_db.set_include_global(True)
                conn.set_trace_callback(None)
                assert _count_guard_ddls(single_seen) == 0
                assert _count_guarded_table_queries(single_seen) == 0
                assert _count_view_ddls(single_seen) == 3
                assert sv is not None
            finally:
                infra_db.set_include_global(False)
                pool.put(conn)
        finally:
            infra_db.set_include_global(False)
            pool.close_all()

    def test_explicit_view_only_signature_and_schema_version_invalidation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMORY_POOL_FAST_TENANT_SWITCH", "1")
        db_path = tmp_path / "w5a_sv.db"
        _bootstrap_db(db_path)
        _seed_multi_tenant(db_path, per_tenant=2)

        pool = infra_db._ConnectionPool(max_size=1)
        try:
            # 1) main.schema_version bump forces full rebuild even with view_only=True
            infra_db.set_include_global(False)
            c0 = pool.get(str(db_path), tenant_id="tenant_a")
            try:
                c0.execute("CREATE TABLE _w5a_dummy (id INTEGER PRIMARY KEY)")
                c0.commit()
                seen_main = _capture_sql(c0)
                infra_db.set_include_global(True)
                c0.set_trace_callback(None)
                assert _count_guard_ddls(seen_main) == len(infra_db._GUARDED_TENANT_TABLES) * 2
                assert _count_guarded_table_queries(seen_main) == 1
            finally:
                infra_db.set_include_global(False)
                pool.put(c0)

            # 2) Dropping a guard trigger (temp.schema_version bump) forces full rebuild
            c0 = pool.get(str(db_path), tenant_id="tenant_a")
            try:
                c0.execute("DROP TRIGGER _guard_tenant_insert_memories")
                seen_temp = _capture_sql(c0)
                cur_sv = infra_db._get_schema_versions(c0)
                infra_db._tenant_local.include_global = True
                pool._bind_tenant_view_from_pool(
                    c0, "tenant_a", cur_sv, view_only=True
                )
                c0.set_trace_callback(None)
                assert _count_guard_ddls(seen_temp) == len(infra_db._GUARDED_TENANT_TABLES) * 2
                with pytest.raises(sqlite3.IntegrityError, match="tenant_id isolation violation"):
                    c0.execute(
                        "INSERT INTO memories (id, content, source_file, tenant_id) "
                        "VALUES ('bad/recreated', 'x', 'bad/recreated.md', '')"
                    )
            finally:
                infra_db.set_include_global(False)
                pool.put(c0)

            # 3) Explicit view_only=True accepted by _setup_tenant_view directly
            raw = sqlite3.connect(str(db_path))
            try:
                infra_db.set_include_global(False)
                infra_db._setup_tenant_view(raw, "tenant_a", view_only=True)
                with pytest.raises(sqlite3.IntegrityError, match="tenant_id isolation violation"):
                    raw.execute(
                        "INSERT INTO memories (id, content, source_file, tenant_id) "
                        "VALUES ('bad/raw', 'x', 'bad/raw.md', '')"
                    )
            finally:
                raw.close()
        finally:
            infra_db.set_include_global(False)
            pool.close_all()

    def test_explicit_view_only_false_forces_full_rebuild_on_warm_conn(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMORY_POOL_FAST_TENANT_SWITCH", "1")
        db_path = tmp_path / "w5a_force_full.db"
        _bootstrap_db(db_path)
        _seed_multi_tenant(db_path, per_tenant=2)

        pool = infra_db._ConnectionPool(max_size=1)
        try:
            infra_db.set_include_global(False)
            c0 = pool.get(str(db_path), tenant_id="tenant_a")
            try:
                cur_sv = infra_db._get_schema_versions(c0)
                assert cur_sv is not None
                seen = _capture_sql(c0)
                infra_db._tenant_local.include_global = True
                pool._bind_tenant_view_from_pool(
                    c0, "tenant_a", cur_sv, view_only=False
                )
                c0.set_trace_callback(None)
                assert _count_guard_ddls(seen) == len(infra_db._GUARDED_TENANT_TABLES) * 2
                assert _count_guarded_table_queries(seen) == 1
            finally:
                infra_db._tenant_local.include_global = False
                pool.put(c0)
        finally:
            infra_db.set_include_global(False)
            pool.close_all()

    def test_concurrent_main_schema_drift_falls_through_to_full_rebuild(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMORY_POOL_FAST_TENANT_SWITCH", "1")
        db_path = tmp_path / "w5a_concurrent_ddl.db"
        _bootstrap_db(db_path)
        _seed_multi_tenant(db_path, per_tenant=2)

        # Remove one guarded table before warming the pooled connection so we
        # can verify the concurrent CREATE TABLE receives _guard_tenant_* triggers.
        setup_conn = sqlite3.connect(str(db_path))
        try:
            setup_conn.execute("DROP TABLE IF EXISTS belief_assertions")
            setup_conn.commit()
        finally:
            setup_conn.close()

        pool = infra_db._ConnectionPool(max_size=1)
        try:
            infra_db.set_include_global(False)
            c0 = pool.get(str(db_path), tenant_id="tenant_a")
            try:
                stale_sv = infra_db._get_schema_versions(c0)
                assert stale_sv is not None

                # Simulate concurrent main DDL committed on a second connection
                # after cur_sv capture and before view_only swap finishes.
                ddl_conn = sqlite3.connect(str(db_path))
                try:
                    ddl_conn.execute(
                        "CREATE TABLE belief_assertions "
                        "(id TEXT PRIMARY KEY, tenant_id TEXT)"
                    )
                    ddl_conn.commit()
                finally:
                    ddl_conn.close()

                seen = _capture_sql(c0)
                infra_db._tenant_local.include_global = True
                post_sv = pool._bind_tenant_view_from_pool(
                    c0, "tenant_a", stale_sv, view_only=True
                )
                c0.set_trace_callback(None)

                assert post_sv is not None
                assert post_sv[0] > stale_sv[0]
                assert _count_guard_ddls(seen) == len(infra_db._GUARDED_TENANT_TABLES) * 2
                assert _count_guarded_table_queries(seen) == 1

                trigs = {
                    r[0]
                    for r in c0.execute(
                        "SELECT name FROM sqlite_temp_master WHERE type='trigger'"
                    ).fetchall()
                }
                assert "_guard_tenant_insert_belief_assertions" in trigs
                assert "_guard_tenant_update_belief_assertions" in trigs

                entry = pool._get_tenant_cell(id(c0))
                assert entry is not None
                assert entry[2] == post_sv[0]
                assert "belief_assertions" in entry[5]

                with pytest.raises(sqlite3.IntegrityError, match="tenant_id isolation violation"):
                    c0.execute(
                        "INSERT INTO belief_assertions (id, tenant_id) VALUES ('bad/ba', '')"
                    )
            finally:
                infra_db._tenant_local.include_global = False
                pool.put(c0)
        finally:
            infra_db.set_include_global(False)
            pool.close_all()

    def test_transaction_rollback_clears_state_and_rebuilds_full(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMORY_POOL_FAST_TENANT_SWITCH", "1")
        db_path = tmp_path / "w5a_txn.db"
        _bootstrap_db(db_path)
        expected = _seed_multi_tenant(db_path, per_tenant=3)

        pool = infra_db._ConnectionPool(max_size=1)
        try:
            infra_db.set_include_global(False)
            conn = pool.get(str(db_path), tenant_id="tenant_a")
            try:
                conn.execute(
                    "INSERT INTO memories (id, content, source_file, tenant_id, created_at, updated_at, observed_at) "
                    "VALUES ('txn/w5a', 'tmp', 'txn/w5a.md', 'tenant_a', '2026-02-01', '2026-02-01', '2026-02-01')"
                )
                assert conn.in_transaction
                seen_txn = _capture_sql(conn)
                infra_db.set_include_global(True)
                conn.set_trace_callback(None)
                # Warm toggle inside txn still uses view_only, THEN clears state fail-closed
                assert _count_guard_ddls(seen_txn) == 0
                assert pool._get_view_state(id(conn)) is None
                assert pool._get_tenant_cell(id(conn)) is None

                conn.rollback()
                assert not conn.in_transaction

                # Same-value retry after rollback MUST perform a full rebuild (fail-closed)
                seen_heal = _capture_sql(conn)
                infra_db.set_include_global(True)
                conn.set_trace_callback(None)
                assert _count_guard_ddls(seen_heal) == len(infra_db._GUARDED_TENANT_TABLES) * 2
                assert {r[0] for r in conn.execute("SELECT id FROM tenant_memories")} == (
                    expected["tenant_a"] | expected["default"]
                )
                assert pool._get_view_state(id(conn)) is not None
            finally:
                infra_db.set_include_global(False)
                pool.put(conn)
        finally:
            infra_db.set_include_global(False)
            pool.close_all()

    def test_kill_switch_disables_view_only(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMORY_POOL_FAST_TENANT_SWITCH", "0")
        db_path = tmp_path / "w5a_ks.db"
        _bootstrap_db(db_path)
        _seed_multi_tenant(db_path, per_tenant=2)

        pool = infra_db._ConnectionPool(max_size=1)
        try:
            infra_db.set_include_global(False)
            c0 = pool.get(str(db_path), tenant_id="tenant_a")
            try:
                seen = _capture_sql(c0)
                infra_db.set_include_global(True)
                c0.set_trace_callback(None)
                assert _count_guard_ddls(seen) == len(infra_db._GUARDED_TENANT_TABLES) * 2
            finally:
                infra_db.set_include_global(False)
                pool.put(c0)
        finally:
            infra_db.set_include_global(False)
            pool.close_all()

    def test_idle_pool_prefers_matching_include_global_handle(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMORY_POOL_FAST_TENANT_SWITCH", "1")
        db_path = tmp_path / "w5a_idle.db"
        _bootstrap_db(db_path)
        _seed_multi_tenant(db_path, per_tenant=2)

        pool = infra_db._ConnectionPool(max_size=2)
        try:
            # Create two idle handles: one with ig=True (default), one with ig=False (tenant_a)
            infra_db.set_include_global(True)
            c_true = pool.get(str(db_path), tenant_id="default")
            infra_db.set_include_global(False)
            c_false = pool.get(str(db_path), tenant_id="tenant_a")
            pool.put(c_false)
            infra_db.set_include_global(True)
            pool.put(c_true)

            # Requesting tenant_b with ig=False should reuse c_false (matching ig) with ZERO DDL
            seen_false = _capture_sql(c_false)
            seen_true = _capture_sql(c_true)
            infra_db.set_include_global(False)
            got = pool.get(str(db_path), tenant_id="tenant_b")
            try:
                assert got is c_false
                assert _count_view_ddls(seen_false) == 0
                assert _count_guard_ddls(seen_false) == 0
                assert _count_view_ddls(seen_true) == 0
            finally:
                c_false.set_trace_callback(None)
                c_true.set_trace_callback(None)
                pool.put(got)
        finally:
            infra_db.set_include_global(False)
            pool.close_all()


class TestSearchOrchestratorIncludeGlobalRestore:
    def test_search_memories_preserves_outer_include_global_and_skips_redundant_set(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMORY_DISABLE_EMBEDDINGS", "1")
        monkeypatch.setenv("MEMORY_LLM_EXTRACTION", "0")
        monkeypatch.setenv("MEMORY_DRIFT_ENFORCEMENT", "off")
        monkeypatch.setenv("MEMORY_POOL_FAST_TENANT_SWITCH", "1")
        import infra.config_drift_policy as cdp

        monkeypatch.setattr(cdp, "enforce", lambda *a, **k: None)

        db_path = tmp_path / "w5a_orch.db"
        _bootstrap_db(db_path)
        _seed_multi_tenant(db_path, per_tenant=5)

        calls: list[bool] = []
        orig_set = infra_db.set_include_global

        def spy_set(enabled: bool) -> None:
            calls.append(bool(enabled))
            orig_set(enabled)

        monkeypatch.setattr(infra_db, "set_include_global", spy_set)

        try:
            # 1) Outer True, call with False -> restores True, swaps after safe_close_db
            orig_set(True)
            calls.clear()
            res = search_orch.search_memories(
                db_path, "sqlite wal", mode="fts", limit=5, include_global=False
            )
            assert res["count"] >= 0
            assert infra_db.get_include_global() is True
            assert calls == [False, True]

            # 2) Outer True, call with True -> skips set_include_global entirely!
            calls.clear()
            search_orch.search_memories(
                db_path, "sqlite cache", mode="fts", limit=5, include_global=True
            )
            assert infra_db.get_include_global() is True
            assert calls == []

            # 3) Outer False, call with True -> restores False
            orig_set(False)
            calls.clear()
            search_orch.search_memories(
                db_path, "w5a note", mode="fts", limit=5, include_global=True
            )
            assert infra_db.get_include_global() is False
            assert calls == [True, False]

            # 4) Outer True held with an open pooled conn (recall_context pattern):
            #    (a) Pre-DB cache hit skips set_include_global and leaves outer True intact.
            #    (b) Cache miss restores AFTER safe_close_db and leaves outer conn in True mode.
            orig_set(True)
            outer_conn = infra_db.connection_pool.get(str(db_path), tenant_id="default")
            try:
                calls.clear()
                search_orch.search_memories(
                    db_path, "sqlite wal", mode="fts", limit=5, include_global=False
                )
                assert infra_db.get_include_global() is True
                assert outer_conn.execute("SELECT is_global()").fetchone()[0] == 1
                assert calls == []

                calls.clear()
                search_orch.search_memories(
                    db_path, "sqlite wal cache", mode="fts", limit=5, include_global=False
                )
                assert infra_db.get_include_global() is True
                assert outer_conn.execute("SELECT is_global()").fetchone()[0] == 1
                assert calls == [False, True]
            finally:
                infra_db.connection_pool.put(outer_conn)
                orig_set(False)
        finally:
            orig_set(False)
            infra_db.connection_pool.close_all()

    def test_search_memories_early_exit_paths_restore_prev_ig(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMORY_DISABLE_EMBEDDINGS", "1")
        monkeypatch.setenv("MEMORY_LLM_EXTRACTION", "0")
        monkeypatch.setenv("MEMORY_DRIFT_ENFORCEMENT", "off")
        monkeypatch.setenv("MEMORY_POOL_FAST_TENANT_SWITCH", "1")
        import infra.config_drift_policy as cdp

        monkeypatch.setattr(cdp, "enforce", lambda *a, **k: None)

        db_path = tmp_path / "w5a_early_exit.db"
        _bootstrap_db(db_path)
        _seed_multi_tenant(db_path, per_tenant=3)

        calls: list[bool] = []
        orig_set = infra_db.set_include_global

        def spy_set(enabled: bool) -> None:
            calls.append(bool(enabled))
            orig_set(enabled)

        monkeypatch.setattr(infra_db, "set_include_global", spy_set)

        try:
            # 1) Phase-3 cache hit: populate cache with "sqlite wal", then query
            #    "the sqlite wal" so it misses the pre-DB raw alias cache, opens
            #    DB with include_global=False, hits Phase-3 cache on the identical
            #    normalized fts_query, closes DB, and restores outer True.
            orig_set(False)
            search_orch.search_memories(
                db_path, "sqlite wal", mode="fts", limit=5, include_global=False
            )
            orig_set(True)
            calls.clear()
            hit = search_orch.search_memories(
                db_path, "the sqlite wal", mode="fts", limit=5, include_global=False
            )
            assert "query_id" in hit
            assert infra_db.get_include_global() is True
            assert calls == [False, True]

            # 2) Empty terms after stop-word stripping returns early and restores outer True.
            orig_set(True)
            calls.clear()
            empty = search_orch.search_memories(
                db_path, "the and is", mode="fts", limit=5, include_global=False
            )
            assert empty["count"] == 0
            assert infra_db.get_include_global() is True
            assert calls == [False, True]

            # 3) DB-open failure after set_include_global restores outer True.
            orig_pool_get = infra_db.connection_pool.get

            def fail_get(*a, **k):
                raise RuntimeError("simulated pool.get failure")

            orig_set(True)
            calls.clear()
            monkeypatch.setattr(infra_db.connection_pool, "get", fail_get)
            try:
                err_res = search_orch.search_memories(
                    db_path, "sqlite wal cache failure", mode="fts", limit=5, include_global=False
                )
            finally:
                monkeypatch.setattr(infra_db.connection_pool, "get", orig_pool_get)
            assert err_res["count"] == 0
            assert "simulated pool.get failure" in err_res["output"]
            assert infra_db.get_include_global() is True
            assert calls == [False, True]
        finally:
            orig_set(False)
            infra_db.connection_pool.close_all()

    def test_recall_context_preserves_outer_include_global_and_zero_pooled_guard_ddls(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMORY_DISABLE_EMBEDDINGS", "1")
        monkeypatch.setenv("MEMORY_LLM_EXTRACTION", "0")
        monkeypatch.setenv("MEMORY_DRIFT_ENFORCEMENT", "off")
        monkeypatch.setenv("MEMORY_POOL_FAST_TENANT_SWITCH", "1")
        mem_dir = tmp_path / "memories"
        db_dir = tmp_path / "db"
        mem_dir.mkdir()
        db_dir.mkdir()
        db_path = db_dir / "memory.db"
        monkeypatch.setenv("MEMORY_DIR", str(mem_dir))
        monkeypatch.setenv("MEMORY_DB_DIR", str(db_dir))
        monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
        import infra.config_drift_policy as cdp

        monkeypatch.setattr(cdp, "enforce", lambda *a, **k: None)

        _bootstrap_db(db_path)
        _seed_multi_tenant(db_path, per_tenant=5)
        infra_db.connection_pool.clear(optimize=False)

        # Warm once so pooled connection has verified guard triggers
        infra_db.set_include_global(False)
        c_warm = infra_db.connection_pool.get(str(db_path), tenant_id="default")
        infra_db.connection_pool.put(c_warm)
        recall_mod.recall_context("sqlite wal", limit=5)

        seen_warm = _capture_sql(c_warm)
        try:
            infra_db.set_include_global(False)
            recall_mod.recall_context("cache note", limit=5)
            assert infra_db.get_include_global() is False
            assert _count_guard_ddls(seen_warm) == 0, (
                f"Expected zero guard trigger DDLs on warm pooled conn in recall_context: {seen_warm}"
            )
            assert _count_guarded_table_queries(seen_warm) == 0
        finally:
            c_warm.set_trace_callback(None)
            infra_db.set_include_global(False)
            infra_db.connection_pool.close_all()
