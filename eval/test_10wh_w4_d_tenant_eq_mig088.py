"""Tests for 10WH Agentic Memory Wave-4 Lane D (W4-D):
1. tenant_memories equality fast path (include_global=False) vs IN view
   (include_global=True), never UNION ALL inside the view.
   - Zero DDL on pooled tenant switches when include_global is unchanged.
   - Clean DDL swap + zero stale-tenant leakage across 50 alternating switches.
   - Post-checkout set_include_global() sync (search/orchestrator.py pattern).
   - INSTEAD OF UPDATE trigger works in both modes with strict isolation.
2. Migration 088 covering/partial indexes:
   - All 5 indexes exist at SCHEMA_VERSION == 88.
   - EXPLAIN QUERY PLAN asserts SEARCH ... USING INDEX with zero TEMP B-TREE
     and zero full table SCAN for tenant_memories (include_global=False) and
     all 5 new indexed queries on 10k-row data.
   - Up + down + re-up idempotency with zero row loss.
3. run_schema_setup fast-path cache:
   - Verified file-backed DB hits _CLEAN_MIGRATION_CACHE on steady-state calls.
   - clear_schema_setup_guard() clears _CLEAN_MIGRATION_CACHE and forces full
     _enforce_checksum_integrity() re-verification.
   - Delete & recreate DB at the same path invalidates cache and runs full setup.
   - In-memory DBs are never cached in _CLEAN_MIGRATION_CACHE.
   - Tampering schema_version.checksums fails closed and evicts the cache.
"""

from __future__ import annotations

import json
import random
import sqlite3
from pathlib import Path

import pytest

import infra.db as infra_db
import infra.db_migrations as db_migrations
import infra.migration_runner as mr

_EXPECTED_088_INDEXES = {
    "idx_audit_tenant_ts",
    "idx_memories_tenant_created_active",
    "idx_memories_tenant_access_active",
    "idx_memories_tenant_fitness_active",
    "idx_kg_facts_tenant_conf_active",
}

_MIG_DIR = Path(__file__).resolve().parent.parent / "migrations"
_MIG_088_UP = _MIG_DIR / "088_w4_covering_indexes.sql"
_MIG_088_DOWN = _MIG_DIR / "088_w4_covering_indexes.down.sql"


def _bootstrap_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        db_migrations.run_schema_setup(conn)
        conn.commit()
    finally:
        conn.close()


def _seed_multi_tenant(db_path: Path, per_tenant: int = 6) -> dict[str, set[str]]:
    conn = sqlite3.connect(str(db_path))
    tenants = ["default", "tenant_a", "tenant_b", "tenant_c", "t' OR '1'='1"]
    rows = []
    expected: dict[str, set[str]] = {t: set() for t in tenants}
    idx = 0
    for t in tenants:
        for j in range(per_tenant):
            mid = f"mem/{idx}"
            ts = f"2025-01-{(idx % 28) + 1:02d}T{idx % 24:02d}:00:00Z"
            rows.append((mid, f"note {t} #{j}", f"{mid}.md", t, ts, ts, ts))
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


def _eqp_text(conn: sqlite3.Connection, sql: str) -> str:
    return " | ".join(
        str(r[3]) for r in conn.execute(f"EXPLAIN QUERY PLAN {sql}").fetchall()
    )


class TestTenantMemoriesEqualityFastPath:
    def test_eqp_zero_temp_btree_and_no_union_all(self, tmp_path: Path) -> None:
        db_path = tmp_path / "eqp_w4d.db"
        _bootstrap_db(db_path)
        rng = random.Random(42)
        conn = sqlite3.connect(str(db_path))
        try:
            m_rows = []
            for i in range(10000):
                t = f"tenant_{i % 10}"
                ts = f"2025-{(i % 12) + 1:02d}-{(i % 28) + 1:02d}T{i % 24:02d}:{i % 60:02d}:{i % 60:02d}Z"
                m_rows.append(
                    (f"m/{i}", f"payload {i}", f"m/{i}.md", t, ts, ts, ts, i % 100, rng.random())
                )
            conn.executemany(
                "INSERT INTO memories "
                "(id, content, source_file, tenant_id, created_at, updated_at, observed_at, access_count, fitness_score) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                m_rows,
            )
            a_rows = [
                (float(i), "search", "{}", 5, "m/1", 1.2, f"tenant_{i % 10}")
                for i in range(10000)
            ]
            conn.executemany(
                "INSERT INTO memory_audit_log "
                "(ts, tool, args, results_count, top1_id, latency_ms, tenant_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                a_rows,
            )
            k_rows = [
                (
                    f"s{i % 300}",
                    f"p{i % 15}",
                    f"o{i}",
                    rng.random(),
                    None if i % 4 else float(i),
                    float(i),
                    float(i) if i % 2 else float(i // 3),
                    f"m/{i % 200}" if i % 2 else None,
                    f"tenant_{i % 10}",
                )
                for i in range(10000)
            ]
            conn.executemany(
                "INSERT INTO kg_facts "
                "(subject, predicate, object, confidence, invalid_at, valid_at, transaction_time, source_memory, tenant_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                k_rows,
            )
            conn.commit()
            conn.execute("ANALYZE")
            conn.commit()

            # Raw (non-pooled) connection must keep IN view so live toggles work
            infra_db.set_include_global(False)
            infra_db._setup_tenant_view(conn, "tenant_3")
            raw_view_sql = conn.execute(
                "SELECT sql FROM sqlite_temp_master WHERE type='view' AND name='tenant_memories'"
            ).fetchone()[0]
            assert "UNION ALL" not in raw_view_sql.upper()
            assert "IN (tenant_id(), tenant_id_global())" in raw_view_sql

            # Writable pooled connection with include_global=False must use
            # equality predicate and stream off index with zero TEMP B-TREE.
            pool = infra_db._ConnectionPool(max_size=1)
            try:
                infra_db.set_include_global(False)
                pconn = pool.get(str(db_path), tenant_id="tenant_3")
                try:
                    view_sql = pconn.execute(
                        "SELECT sql FROM sqlite_temp_master WHERE type='view' AND name='tenant_memories'"
                    ).fetchone()[0]
                    assert "UNION ALL" not in view_sql.upper()
                    assert "tenant_id = tenant_id()" in view_sql

                    for sql in (
                        "SELECT id FROM tenant_memories WHERE deleted_at IS NULL ORDER BY updated_at DESC LIMIT 20",
                        "SELECT id FROM tenant_memories WHERE deleted_at IS NULL ORDER BY created_at DESC LIMIT 20",
                        "SELECT id FROM tenant_memories WHERE deleted_at IS NULL ORDER BY access_count DESC LIMIT 20",
                        "SELECT id FROM tenant_memories WHERE deleted_at IS NULL ORDER BY fitness_score DESC LIMIT 20",
                    ):
                        eqp = _eqp_text(pconn, sql)
                        assert "TEMP B-TREE" not in eqp, f"Unexpected TEMP B-TREE on {sql}: {eqp}"
                        assert "SCAN memories" not in eqp, f"Unexpected SCAN on {sql}: {eqp}"
                        assert (
                            "SEARCH memories USING INDEX" in eqp
                            or "SEARCH memories USING COVERING INDEX" in eqp
                        ), f"Missing index seek on {sql}: {eqp}"
                finally:
                    pool.put(pconn)

                # Pooled include_global=True must use IN (never UNION ALL)
                infra_db.set_include_global(True)
                pconn_ig = pool.get(str(db_path), tenant_id="tenant_3")
                try:
                    view_sql_ig = pconn_ig.execute(
                        "SELECT sql FROM sqlite_temp_master WHERE type='view' AND name='tenant_memories'"
                    ).fetchone()[0]
                    assert "UNION ALL" not in view_sql_ig.upper()
                    assert "IN (tenant_id(), tenant_id_global())" in view_sql_ig
                finally:
                    infra_db.set_include_global(False)
                    pool.put(pconn_ig)
            finally:
                pool.close_all()

            # Migration 088 direct queries must all use covering/partial indexes
            direct_checks = {
                "idx_audit_tenant_ts": (
                    "memory_audit_log",
                    "SELECT id FROM memory_audit_log WHERE tenant_id = 'tenant_3' ORDER BY ts DESC LIMIT 20",
                ),
                "idx_memories_tenant_created_active": (
                    "memories",
                    "SELECT id FROM memories WHERE tenant_id = 'tenant_3' AND deleted_at IS NULL ORDER BY created_at DESC LIMIT 20",
                ),
                "idx_memories_tenant_access_active": (
                    "memories",
                    "SELECT id FROM memories WHERE tenant_id = 'tenant_3' AND deleted_at IS NULL ORDER BY access_count DESC LIMIT 20",
                ),
                "idx_memories_tenant_fitness_active": (
                    "memories",
                    "SELECT id FROM memories WHERE tenant_id = 'tenant_3' AND deleted_at IS NULL ORDER BY fitness_score DESC LIMIT 20",
                ),
                "idx_kg_facts_tenant_conf_active": (
                    "kg_facts",
                    "SELECT id FROM kg_facts WHERE tenant_id = 'tenant_3' AND invalid_at IS NULL ORDER BY confidence DESC LIMIT 20",
                ),
            }
            for idx_name, (tbl, sql) in direct_checks.items():
                eqp = _eqp_text(conn, sql)
                assert "TEMP B-TREE" not in eqp, f"Unexpected TEMP B-TREE on {sql}: {eqp}"
                assert f"SCAN {tbl}" not in eqp, f"Unexpected SCAN on {sql}: {eqp}"
                assert (
                    f"SEARCH {tbl} USING INDEX {idx_name}" in eqp
                    or f"SEARCH {tbl} USING COVERING INDEX {idx_name}" in eqp
                ), f"Expected {idx_name} on {sql}, got: {eqp}"
        finally:
            infra_db.set_include_global(False)
            conn.close()

    def test_pooled_50_switches_zero_ddl_unchanged_and_clean_ig_toggle(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMORY_POOL_FAST_TENANT_SWITCH", "1")
        db_path = tmp_path / "pool_w4d.db"
        _bootstrap_db(db_path)
        expected = _seed_multi_tenant(db_path, per_tenant=6)
        tenants = list(expected.keys())

        pool = infra_db._ConnectionPool(max_size=1)
        try:
            # 1) Unchanged include_global=False: 50 tenant switches must emit ZERO DDL
            infra_db.set_include_global(False)
            c0 = pool.get(str(db_path), tenant_id="default")
            pool.put(c0)

            ddl_seen: list[str] = []
            c0.set_trace_callback(
                lambda sql: ddl_seen.append(sql)
                if sql.lstrip().upper().startswith(("DROP ", "CREATE ", "ALTER "))
                else None
            )
            for i in range(50):
                t = tenants[i % len(tenants)]
                conn = pool.get(str(db_path), tenant_id=t)
                try:
                    assert conn is c0
                    got = [r[0] for r in conn.execute("SELECT id FROM tenant_memories ORDER BY id").fetchall()]
                    assert len(got) == len(set(got))
                    assert set(got) == expected[t]
                    assert conn.execute("SELECT is_global()").fetchone()[0] == 0
                finally:
                    pool.put(conn)
            c0.set_trace_callback(None)
            assert ddl_seen == [], f"Expected zero DDL when include_global unchanged, got {ddl_seen}"

            # 2) Alternating include_global=False/True across 50 switches + INSTEAD OF UPDATE
            for i in range(50):
                t = tenants[i % len(tenants)]
                ig = (i % 2) == 1
                infra_db.set_include_global(ig)
                conn = pool.get(str(db_path), tenant_id=t)
                try:
                    assert conn is c0
                    want = set(expected[t]) | (expected["default"] if ig else set())
                    got = [r[0] for r in conn.execute("SELECT id FROM tenant_memories ORDER BY id").fetchall()]
                    assert len(got) == len(set(got)), "duplicate row across toggle!"
                    assert set(got) == want

                    view_sql = conn.execute(
                        "SELECT sql FROM sqlite_temp_master WHERE type='view' AND name='tenant_memories'"
                    ).fetchone()[0]
                    if ig:
                        assert "IN (tenant_id(), tenant_id_global())" in view_sql
                    else:
                        assert "tenant_id = tenant_id()" in view_sql

                    # Post-checkout flip (matches search/orchestrator.py:984-987 pattern)
                    infra_db.set_include_global(not ig)
                    want_flip = set(expected[t]) | (expected["default"] if not ig else set())
                    got_flip = [r[0] for r in conn.execute("SELECT id FROM tenant_memories ORDER BY id").fetchall()]
                    assert len(got_flip) == len(set(got_flip))
                    assert set(got_flip) == want_flip
                finally:
                    infra_db.set_include_global(False)
                    pool.put(conn)

            # 3) INSTEAD OF UPDATE trigger works in BOTH modes and blocks cross-tenant updates
            own_a = next(iter(expected["tenant_a"]))
            other_b = next(iter(expected["tenant_b"]))
            for ig in (False, True):
                infra_db.set_include_global(ig)
                conn = pool.get(str(db_path), tenant_id="tenant_a")
                try:
                    marker = f"updated-ig-{int(ig)}"
                    conn.execute(
                        "UPDATE tenant_memories SET content = ? WHERE id = ?",
                        (marker, own_a),
                    )
                    cur_cross = conn.execute(
                        "UPDATE tenant_memories SET content = 'pwned' WHERE id = ?",
                        (other_b,),
                    )
                    assert cur_cross.rowcount == 0
                    conn.commit()
                    assert (
                        conn.execute("SELECT content FROM memories WHERE id = ?", (own_a,)).fetchone()[0]
                        == marker
                    )
                    assert (
                        conn.execute("SELECT content FROM memories WHERE id = ?", (other_b,)).fetchone()[0]
                        != "pwned"
                    )
                finally:
                    infra_db.set_include_global(False)
                    pool.put(conn)
        finally:
            infra_db.set_include_global(False)
            pool.close_all()

    def test_raw_toggle_and_guard_triggers(self, tmp_path: Path) -> None:
        db_path = tmp_path / "raw_w4d.db"
        _bootstrap_db(db_path)
        expected = _seed_multi_tenant(db_path, per_tenant=4)
        conn = sqlite3.connect(str(db_path))
        try:
            for i in range(20):
                t = "tenant_a" if i % 2 == 0 else "tenant_b"
                ig = (i % 3) == 0
                infra_db.set_include_global(ig)
                infra_db._setup_tenant_view(conn, t)
                want = set(expected[t]) | (expected["default"] if ig else set())
                got = {r[0] for r in conn.execute("SELECT id FROM tenant_memories").fetchall()}
                assert got == want
                # Live toggle without re-calling _setup_tenant_view must work on raw conn
                infra_db.set_include_global(not ig)
                want_flip = set(expected[t]) | (expected["default"] if not ig else set())
                assert {r[0] for r in conn.execute("SELECT id FROM tenant_memories").fetchall()} == want_flip
            with pytest.raises(sqlite3.IntegrityError, match="tenant_id isolation violation"):
                conn.execute(
                    "INSERT INTO memories (id, content, source_file, tenant_id) "
                    "VALUES ('bad/1', 'x', 'bad/1.md', '')"
                )
        finally:
            infra_db.set_include_global(False)
            conn.close()

    def test_r2_include_global_fast_switch_off_and_readonly_and_lifecycle(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression tests for R1 P1-1 & P1-2:
        - MEMORY_POOL_FAST_TENANT_SWITCH=0 still swaps checked-out pooled conn.
        - get_readonly() keeps IN view so live toggles work under query_only=ON.
        - pool.clear()/close_all() evicts stale entries from active_pool_conns.
        - in_transaction toggle swaps view + clears cached metadata so rollback
          cannot leave stale view state, and same-value retry heals cleanly.
        """
        db_path = tmp_path / "r2_lifecycle.db"
        _bootstrap_db(db_path)
        expected = _seed_multi_tenant(db_path, per_tenant=3)

        # 1) MEMORY_POOL_FAST_TENANT_SWITCH=0 still live-swaps checked-out conn
        monkeypatch.setenv("MEMORY_POOL_FAST_TENANT_SWITCH", "0")
        pool = infra_db._ConnectionPool(max_size=2)
        try:
            infra_db.set_include_global(False)
            conn = pool.get(str(db_path), tenant_id="tenant_a")
            try:
                assert {r[0] for r in conn.execute("SELECT id FROM tenant_memories")} == expected["tenant_a"]
                infra_db.set_include_global(True)
                assert {r[0] for r in conn.execute("SELECT id FROM tenant_memories")} == (
                    expected["tenant_a"] | expected["default"]
                )
                assert conn.execute("SELECT is_global()").fetchone()[0] == 1
                infra_db.set_include_global(False)
                assert {r[0] for r in conn.execute("SELECT id FROM tenant_memories")} == expected["tenant_a"]
                assert conn.execute("SELECT is_global()").fetchone()[0] == 0
            finally:
                pool.put(conn)

            # 2) get_readonly() keeps IN view and respects live set_include_global()
            ro_conn = pool.get_readonly(str(db_path), tenant_id="tenant_a")
            try:
                ro_view = ro_conn.execute(
                    "SELECT sql FROM sqlite_temp_master WHERE type='view' AND name='tenant_memories'"
                ).fetchone()[0]
                assert "IN (tenant_id(), tenant_id_global())" in ro_view
                infra_db.set_include_global(False)
                assert {r[0] for r in ro_conn.execute("SELECT id FROM tenant_memories")} == expected["tenant_a"]
                infra_db.set_include_global(True)
                assert {r[0] for r in ro_conn.execute("SELECT id FROM tenant_memories")} == (
                    expected["tenant_a"] | expected["default"]
                )
            finally:
                infra_db.set_include_global(False)
                pool.put_readonly(ro_conn)
        finally:
            pool.close_all()

        # 3) pool.clear() evicts stale active_pool_conns entry on next set_include_global()
        monkeypatch.setenv("MEMORY_POOL_FAST_TENANT_SWITCH", "1")
        pool2 = infra_db._ConnectionPool(max_size=1)
        try:
            infra_db.set_include_global(False)
            c_leaked = pool2.get(str(db_path), tenant_id="tenant_a")
            cid = id(c_leaked)
            active_map = getattr(infra_db._tenant_local, "active_pool_conns", {})
            assert cid in active_map
            pool2.clear(optimize=False)
            infra_db.set_include_global(True)
            assert cid not in getattr(infra_db._tenant_local, "active_pool_conns", {})
            infra_db.set_include_global(False)
        finally:
            pool2.close_all()

        # 4) in_transaction toggle never diverges is_global() from view and
        #    clears cached view metadata so rollback + same-value call heals.
        pool3 = infra_db._ConnectionPool(max_size=1)
        try:
            infra_db.set_include_global(False)
            c_txn = pool3.get(str(db_path), tenant_id="tenant_a")
            try:
                c_txn.execute(
                    "INSERT INTO memories (id, content, source_file, tenant_id, created_at, updated_at, observed_at) "
                    "VALUES ('txn/tmp', 'tmp', 'txn/tmp.md', 'tenant_a', '2025-02-01', '2025-02-01', '2025-02-01')"
                )
                assert c_txn.in_transaction
                infra_db.set_include_global(True)
                assert c_txn.execute("SELECT is_global()").fetchone()[0] == 1
                got_txn = {r[0] for r in c_txn.execute("SELECT id FROM tenant_memories")}
                assert got_txn == (expected["tenant_a"] | expected["default"] | {"txn/tmp"})
                assert pool3._get_view_state(id(c_txn)) is None
                # Rollback reverts both DML insert and temp view DDL
                c_txn.rollback()
                assert not c_txn.in_transaction
                # Calling set_include_global(True) again (same value) must rebuild view
                infra_db.set_include_global(True)
                assert {r[0] for r in c_txn.execute("SELECT id FROM tenant_memories")} == (
                    expected["tenant_a"] | expected["default"]
                )
                assert pool3._get_view_state(id(c_txn)) is not None
            finally:
                infra_db.set_include_global(False)
                pool3.put(c_txn)
        finally:
            pool3.close_all()

        # 5) Stale cross-thread entry in active_pool_conns is pruned without DDL
        pool4 = infra_db._ConnectionPool(max_size=1)
        try:
            infra_db.set_include_global(False)
            c_owner = pool4.get(str(db_path), tenant_id="tenant_a")
            try:
                import threading

                errors: list[BaseException] = []

                def _other_thread() -> None:
                    try:
                        # Inject stale reference as if Thread B held an outdated entry
                        infra_db._tenant_local.active_pool_conns = {
                            id(c_owner): (pool4, c_owner, ["tenant_b"])
                        }
                        infra_db.set_include_global(True)
                        assert id(c_owner) not in infra_db._tenant_local.active_pool_conns
                    except BaseException as exc:  # pragma: no cover
                        errors.append(exc)
                    finally:
                        infra_db.set_include_global(False)

                t = threading.Thread(target=_other_thread)
                t.start()
                t.join()
                assert errors == []
                # Owner connection must remain untouched in include_global=False mode
                assert {r[0] for r in c_owner.execute("SELECT id FROM tenant_memories")} == expected["tenant_a"]
            finally:
                infra_db.set_include_global(False)
                pool4.put(c_owner)
        finally:
            pool4.close_all()


class TestMigration088AndSetupGuard:
    def test_migration_088_up_down_idempotency(self, tmp_path: Path) -> None:
        db_path = tmp_path / "mig088.db"
        _bootstrap_db(db_path)
        conn = sqlite3.connect(str(db_path))
        try:
            assert mr.SCHEMA_VERSION >= 88
            assert conn.execute("SELECT version FROM schema_version WHERE id=1").fetchone()[0] == mr.SCHEMA_VERSION

            conn.execute(
                "INSERT INTO memories (id, content, source_file, tenant_id, created_at, updated_at, observed_at) "
                "VALUES ('keep/1', 'data', 'keep/1.md', 'default', '2025-01-01', '2025-01-01', '2025-01-01')"
            )
            conn.commit()

            def _indexes() -> set[str]:
                return {
                    r[0]
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
                }

            assert _EXPECTED_088_INDEXES.issubset(_indexes())

            up_sql = _MIG_088_UP.read_text(encoding="utf-8")
            down_sql = _MIG_088_DOWN.read_text(encoding="utf-8")

            # Full migration_runner rollback 88 -> 87 and forward 87 -> 88
            mr.migrate_down(conn, target_version=87)
            assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 87
            assert _EXPECTED_088_INDEXES.isdisjoint(_indexes())
            assert conn.execute("SELECT COUNT(*) FROM memories WHERE id='keep/1'").fetchone()[0] == 1

            mr.run_migrations(conn)
            assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == mr.SCHEMA_VERSION
            assert _EXPECTED_088_INDEXES.issubset(_indexes())

            # Raw SQL idempotency checks (IF NOT EXISTS / IF EXISTS)
            for stmt in mr._parse_sql_file(_MIG_088_UP):
                conn.execute(stmt)
            assert _EXPECTED_088_INDEXES.issubset(_indexes())
            assert up_sql.count("CREATE INDEX IF NOT EXISTS") == 5

            for stmt in mr._parse_sql_file(_MIG_088_DOWN):
                conn.execute(stmt)
            assert _EXPECTED_088_INDEXES.isdisjoint(_indexes())
            for stmt in mr._parse_sql_file(_MIG_088_DOWN):
                conn.execute(stmt)
            assert _EXPECTED_088_INDEXES.isdisjoint(_indexes())
            assert conn.execute("SELECT COUNT(*) FROM memories WHERE id='keep/1'").fetchone()[0] == 1
            assert down_sql.count("DROP INDEX IF EXISTS") == 5

            for stmt in mr._parse_sql_file(_MIG_088_UP):
                conn.execute(stmt)
            assert _EXPECTED_088_INDEXES.issubset(_indexes())
        finally:
            conn.close()

    def test_run_schema_setup_guard_invalidation_and_memory_bypass(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_migrations.clear_migration_check_cache()
        db_path = tmp_path / "guard.db"

        # In-memory DB must never enter _CLEAN_MIGRATION_CACHE
        mem_conn = sqlite3.connect(":memory:")
        try:
            db_migrations.run_schema_setup(mem_conn)
            db_migrations.run_schema_setup(mem_conn)
            assert db_migrations._CLEAN_MIGRATION_CACHE == {}
        finally:
            mem_conn.close()

        # Spy on _enforce_checksum_integrity to prove cache hit skips it and
        # clear_schema_setup_guard() forces full re-verification.
        orig_enforce = mr._enforce_checksum_integrity
        enforce_calls: list[int] = []

        def _spy_enforce(c: sqlite3.Connection) -> None:
            enforce_calls.append(1)
            orig_enforce(c)

        monkeypatch.setattr(mr, "_enforce_checksum_integrity", _spy_enforce)

        # Fresh file DB -> second call populates cache -> third hits cache
        conn = sqlite3.connect(str(db_path))
        resolved = str(db_path.resolve())
        try:
            db_migrations.run_schema_setup(conn)
            conn.commit()
            enforce_calls.clear()

            db_migrations.run_schema_setup(conn)
            assert resolved in db_migrations._CLEAN_MIGRATION_CACHE
            assert len(enforce_calls) == 1
            cache_before = db_migrations._CLEAN_MIGRATION_CACHE[resolved]

            # Cache hit skips _enforce_checksum_integrity and leaves entry intact
            db_migrations.run_schema_setup(conn)
            assert db_migrations._CLEAN_MIGRATION_CACHE[resolved] == cache_before
            assert len(enforce_calls) == 1

            # Explicit clear hook clears cache and forces full re-verification
            db_migrations.clear_schema_setup_guard()
            assert resolved not in db_migrations._CLEAN_MIGRATION_CACHE
            db_migrations.run_schema_setup(conn)
            assert resolved in db_migrations._CLEAN_MIGRATION_CACHE
            assert len(enforce_calls) == 2
        finally:
            conn.close()

        # Delete & recreate DB file at the exact same path -> cache invalidates & runs full setup
        db_path.unlink()
        for suffix in ("-wal", "-shm"):
            Path(f"{db_path}{suffix}").unlink(missing_ok=True)
        conn2 = sqlite3.connect(str(db_path))
        try:
            db_migrations.run_schema_setup(conn2)
            conn2.commit()
            tables = {
                r[0]
                for r in conn2.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            assert "memories" in tables
            assert "memory_audit_log" in tables
            assert "kg_facts" in tables
            indexes = {
                r[0]
                for r in conn2.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
            }
            assert _EXPECTED_088_INDEXES.issubset(indexes)

            # Warm cache, then tamper checksums -> must fail closed and evict cache
            db_migrations.run_schema_setup(conn2)
            assert resolved in db_migrations._CLEAN_MIGRATION_CACHE
            cs = json.loads(
                conn2.execute("SELECT checksums FROM schema_version WHERE id=1").fetchone()[0]
            )
            cs["0"] = "0" * 64
            conn2.execute(
                "UPDATE schema_version SET checksums = ? WHERE id = 1",
                (json.dumps(cs),),
            )
            conn2.commit()
            with pytest.raises(RuntimeError, match="checksum verification FAILED"):
                db_migrations.run_schema_setup(conn2)
            assert resolved not in db_migrations._CLEAN_MIGRATION_CACHE
        finally:
            conn2.close()
