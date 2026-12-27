"""Tests for 10WH Wave-3 Lane A (W3-A):
1. Deterministic tenant_memories view UDFs + IN predicate (infra/db.py):
   - Zero stale-tenant leakage across 50 alternating switches, include_global
     toggles, identical SQL strings, and sqlite3 statement cache reuse on both
     pooled and raw connections.
   - Subquery, CTE, COUNT(*), point lookup, UPDATE trigger, SQL-metacharacter
     tenant ID, NULL/empty row isolation, and default+include_global dedup.
   - EXPLAIN QUERY PLAN asserts SEARCH memories USING INDEX (no SCAN memories)
     and UDF call counter asserts <= 2 calls/query.
2. Raw _setup_tenant_view cleanup:
   - Single batched sqlite_master lookup + guard trigger rebuild on drop.
3. compute_betweenness predecessor-list restoration (knowledge_graph/graph_analytics.py):
   - Exact numerical parity against reference Brandes on sparse, cycle, star,
     disconnected, and dense graphs; clean reset across pivots.
"""

from __future__ import annotations

import collections
import random
import sqlite3
from pathlib import Path

import pytest

import infra.db as infra_db
import infra.db_migrations as db_migrations
from knowledge_graph.graph_analytics import compute_betweenness
from search.phases.retrieve import _STD_TENANT_VIEW_RE, _inspect_tenant_view


def _bootstrap_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    db_migrations.run_schema_setup(conn)
    conn.commit()
    conn.close()


def _seed_multi_tenant(db_path: Path, per_tenant: int = 5) -> dict[str, set[str]]:
    conn = sqlite3.connect(str(db_path))
    tenants = ["default", "tenant_a", "tenant_b", "tenant_c", "t' OR '1'='1"]
    rows = []
    expected: dict[str, set[str]] = {t: set() for t in tenants}
    idx = 0
    for t in tenants:
        for j in range(per_tenant):
            mid = f"mem/{idx}"
            ts = f"2025-01-{(idx % 28) + 1:02d}T{idx % 24:02d}:00:00Z"
            rows.append((mid, f"note {t} #{j}", f"{mid}.md", t, ts, ts))
            expected[t].add(mid)
            idx += 1
    conn.executemany(
        "INSERT INTO memories (id, content, source_file, tenant_id, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    conn.close()
    return expected


def _reference_brandes(
    n: int,
    edges: list[tuple[int, int]],
    *,
    normalized: bool = True,
    pivots: list[int] | None = None,
) -> dict[int, float]:
    adj: list[list[int]] = [[] for _ in range(n)]
    seen: set[tuple[int, int]] = set()
    for u, v in edges:
        if u == v:
            continue
        key = (min(u, v), max(u, v))
        if key not in seen:
            seen.add(key)
            adj[u].append(v)
            adj[v].append(u)

    sources = list(range(n)) if pivots is None else pivots
    scale = n / len(sources) if sources and len(sources) < n else 1.0
    cb = [0.0] * n
    for s in sources:
        stack: list[int] = []
        pred: list[list[int]] = [[] for _ in range(n)]
        sigma = [0.0] * n
        sigma[s] = 1.0
        dist = [-1] * n
        dist[s] = 0
        q = collections.deque([s])
        while q:
            v = q.popleft()
            stack.append(v)
            for w in adj[v]:
                if dist[w] < 0:
                    q.append(w)
                    dist[w] = dist[v] + 1
                if dist[w] == dist[v] + 1:
                    sigma[w] += sigma[v]
                    pred[w].append(v)
        delta = [0.0] * n
        while stack:
            w = stack.pop()
            coeff = (1.0 + delta[w]) / sigma[w]
            for v in pred[w]:
                delta[v] += sigma[v] * coeff
            if w != s:
                cb[w] += delta[w]
    if scale != 1.0:
        cb = [v * scale for v in cb]
    if normalized and n > 2:
        divisor = float((n - 1) * (n - 2))
        cb = [min(v / divisor, 1.0) if scale != 1.0 else v / divisor for v in cb]
    return {i + 1: cb[i] for i in range(n)}


class TestDeterministicTenantViewIsolation:
    def test_pooled_50_switches_identical_sql_no_stale_leak(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMORY_POOL_FAST_TENANT_SWITCH", "1")
        db_path = tmp_path / "pool_stress.db"
        _bootstrap_db(db_path)
        expected = _seed_multi_tenant(db_path, per_tenant=6)
        tenants = list(expected.keys())

        sql_all = "SELECT id FROM tenant_memories ORDER BY id"
        sql_active_ord = (
            "SELECT id FROM tenant_memories "
            "WHERE deleted_at IS NULL ORDER BY updated_at DESC LIMIT 20"
        )
        sql_count = "SELECT COUNT(*) FROM tenant_memories WHERE deleted_at IS NULL"
        sql_subq = (
            "SELECT id FROM memories WHERE id IN (SELECT id FROM tenant_memories)"
        )
        sql_cte = "WITH m AS (SELECT id FROM tenant_memories) SELECT id FROM m"
        sql_point = "SELECT id FROM tenant_memories WHERE id = ?"

        pool = infra_db._ConnectionPool(max_size=1)
        try:
            # Prime single pooled connection so all subsequent switches mutate cell[0]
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
                ig = (i % 2) == 1
                infra_db.set_include_global(ig)
                conn = pool.get(str(db_path), tenant_id=t)
                try:
                    assert conn is c0
                    want = set(expected[t])
                    if ig:
                        want |= expected["default"]

                    got_all_list = [r[0] for r in conn.execute(sql_all).fetchall()]
                    assert len(got_all_list) == len(set(got_all_list)), "duplicate row!"
                    assert set(got_all_list) == want

                    got_active = [r[0] for r in conn.execute(sql_active_ord).fetchall()]
                    assert len(got_active) == min(len(want), 20)
                    assert set(got_active).issubset(want)

                    assert conn.execute(sql_count).fetchone()[0] == len(want)
                    assert {r[0] for r in conn.execute(sql_subq).fetchall()} == want
                    assert {r[0] for r in conn.execute(sql_cte).fetchall()} == want
                    assert conn.execute("SELECT is_global()").fetchone()[0] == int(ig)

                    own_id = next(iter(expected[t]))
                    other_t = tenants[(i + 1) % len(tenants)]
                    other_id = next(iter(expected[other_t]))
                    assert conn.execute(sql_point, (own_id,)).fetchone() == (own_id,)
                    if other_id not in want:
                        assert conn.execute(sql_point, (other_id,)).fetchone() is None

                    # Live toggle on the SAME open pooled connection without re-checkout
                    infra_db.set_include_global(not ig)
                    want_flip = set(expected[t]) | (expected["default"] if not ig else set())
                    got_flip = [r[0] for r in conn.execute(sql_all).fetchall()]
                    assert len(got_flip) == len(set(got_flip))
                    assert set(got_flip) == want_flip
                    assert conn.execute(sql_count).fetchone()[0] == len(want_flip)
                finally:
                    pool.put(conn)

            c0.set_trace_callback(None)
            # Alternating include_global toggles on writable pooled connections
            # intentionally swap between equality (=) and IN temp views; verify
            # only temp view/trigger DDL ran (no ALTER or base-table DDL).
            assert ddl_seen, "Expected temp view/trigger DDL on alternating include_global toggles"
            allowed_ddl_prefixes = (
                "DROP VIEW IF EXISTS TENANT_MEMORIES",
                "CREATE TEMP VIEW TENANT_MEMORIES",
                "DROP TRIGGER IF EXISTS _TENANT_MEMORIES_UPDATE",
                "CREATE TEMP TRIGGER _TENANT_MEMORIES_UPDATE",
                "CREATE TEMP TRIGGER IF NOT EXISTS _GUARD_TENANT_",
            )
            for stmt in ddl_seen:
                upper = stmt.lstrip().upper()
                assert upper.startswith(allowed_ddl_prefixes), (
                    f"Unexpected DDL during include_global toggle: {stmt}"
                )

            # Same-mode pooled tenant switches must emit ZERO DDL.
            same_mode_ddl: list[str] = []
            infra_db.set_include_global(False)
            primed = pool.get(str(db_path), tenant_id="default")
            pool.put(primed)
            c0.set_trace_callback(
                lambda sql: same_mode_ddl.append(sql)
                if sql.lstrip().upper().startswith(("DROP ", "CREATE ", "ALTER "))
                else None
            )
            for i in range(50):
                t = tenants[i % len(tenants)]
                conn = pool.get(str(db_path), tenant_id=t)
                try:
                    assert conn is c0
                    assert {r[0] for r in conn.execute(sql_all).fetchall()} == expected[t]
                finally:
                    pool.put(conn)
            c0.set_trace_callback(None)
            assert same_mode_ddl == [], (
                f"Expected zero DDL on same-mode pooled fast switch, saw {same_mode_ddl}"
            )
        finally:
            infra_db.set_include_global(False)
            pool.close_all()

    def test_raw_50_switches_cached_statements_and_open_cursor(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "raw_stress.db"
        _bootstrap_db(db_path)
        expected = _seed_multi_tenant(db_path, per_tenant=5)
        tenants = list(expected.keys())

        conn = sqlite3.connect(str(db_path), cached_statements=128)
        sql_all = "SELECT id FROM tenant_memories ORDER BY id"
        sql_count = "SELECT COUNT(*) FROM tenant_memories"
        try:
            for i in range(50):
                t = tenants[i % len(tenants)]
                ig = (i % 3) == 1
                infra_db.set_include_global(ig)
                infra_db._setup_tenant_view(conn, t)
                want = set(expected[t]) | (expected["default"] if ig else set())

                got = [r[0] for r in conn.execute(sql_all).fetchall()]
                assert len(got) == len(set(got))
                assert set(got) == want
                assert conn.execute(sql_count).fetchone()[0] == len(want)

                # Live include_global toggle without calling _setup_tenant_view
                infra_db.set_include_global(not ig)
                want_flip = set(expected[t]) | (expected["default"] if not ig else set())
                assert {r[0] for r in conn.execute(sql_all).fetchall()} == want_flip
                assert conn.execute(sql_count).fetchone()[0] == len(want_flip)

            # UPDATE through INSTEAD OF UPDATE trigger respects isolation
            infra_db.set_include_global(False)
            infra_db._setup_tenant_view(conn, "tenant_a")
            own_a = next(iter(expected["tenant_a"]))
            other_b = next(iter(expected["tenant_b"]))
            conn.execute(
                "UPDATE tenant_memories SET content = 'updated-a' WHERE id = ?",
                (own_a,),
            )
            cur_cross = conn.execute(
                "UPDATE tenant_memories SET content = 'pwned' WHERE id = ?",
                (other_b,),
            )
            assert cur_cross.rowcount == 0
            conn.commit()
            assert (
                conn.execute(
                    "SELECT content FROM memories WHERE id = ?", (own_a,)
                ).fetchone()[0]
                == "updated-a"
            )
            assert (
                conn.execute(
                    "SELECT content FROM memories WHERE id = ?", (other_b,)
                ).fetchone()[0]
                != "pwned"
            )

            # Guard triggers reject NULL / empty tenant_id
            with pytest.raises(sqlite3.IntegrityError, match="tenant_id isolation violation"):
                conn.execute(
                    "INSERT INTO memories (id, content, source_file, tenant_id) "
                    "VALUES ('bad/1', 'x', 'bad/1.md', '')"
                )
        finally:
            infra_db.set_include_global(False)
            conn.close()

    def test_eqp_index_seek_and_at_most_two_udf_calls_per_query(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "eqp_udf.db"
        _bootstrap_db(db_path)
        conn = sqlite3.connect(str(db_path), cached_statements=128)
        try:
            rows = [
                (
                    f"m/{i}",
                    f"payload {i}",
                    f"m/{i}.md",
                    f"tenant_{i % 10}",
                    f"2025-01-{(i % 28) + 1:02d}T{i % 24:02d}:00:00Z",
                    f"2025-01-{(i % 28) + 1:02d}T{i % 24:02d}:00:00Z",
                )
                for i in range(10000)
            ]
            rows.extend(
                [
                    (
                        "m/default_0",
                        "default payload 0",
                        "m/default_0.md",
                        "default",
                        "2025-01-28T23:59:00Z",
                        "2025-01-28T23:59:00Z",
                    ),
                    (
                        "m/default_1",
                        "default payload 1",
                        "m/default_1.md",
                        "default",
                        "2025-01-28T23:58:00Z",
                        "2025-01-28T23:58:00Z",
                    ),
                ]
            )
            conn.executemany(
                "INSERT INTO memories "
                "(id, content, source_file, tenant_id, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                rows,
            )
            conn.commit()
            conn.execute("ANALYZE")
            conn.commit()

            infra_db._setup_tenant_view(conn, "tenant_3")
            # Confirm real _setup_tenant_view emits SEARCH USING INDEX (no SCAN memories)
            for sql in (
                "SELECT id FROM tenant_memories ORDER BY updated_at DESC LIMIT 20",
                "SELECT id FROM tenant_memories WHERE deleted_at IS NULL ORDER BY updated_at DESC LIMIT 20",
                "SELECT COUNT(*) FROM tenant_memories WHERE deleted_at IS NULL",
                "SELECT id FROM tenant_memories WHERE id = 'm/3'",
            ):
                eqp_text = " | ".join(
                    str(r[3]) for r in conn.execute(f"EXPLAIN QUERY PLAN {sql}").fetchall()
                )
                assert "SCAN memories" not in eqp_text, f"Full table scan on {sql}: {eqp_text}"
                assert "SEARCH memories USING" in eqp_text, f"Missing index seek on {sql}: {eqp_text}"

            # Verify EXPLAIN uses Once opcode (per-run evaluation, never compile-time folded)
            explain_ops = [
                r[1]
                for r in conn.execute(
                    "EXPLAIN SELECT id FROM tenant_memories ORDER BY updated_at DESC LIMIT 20"
                ).fetchall()
            ]
            assert "Once" in explain_ops

            # Instrument exact UDFs matching _setup_tenant_view's deterministic=True contract
            calls = [0, 0]
            cell = ["tenant_3"]
            conn.create_function(
                "tenant_id",
                0,
                lambda: (calls.__setitem__(0, calls[0] + 1) or cell[0]),
                deterministic=True,
            )
            conn.create_function(
                "tenant_id_global",
                0,
                lambda: (
                    calls.__setitem__(1, calls[1] + 1)
                    or ("default" if infra_db.get_include_global() else cell[0])
                ),
                deterministic=True,
            )
            for q in (
                "SELECT id FROM tenant_memories ORDER BY updated_at DESC LIMIT 20",
                "SELECT id FROM tenant_memories WHERE deleted_at IS NULL ORDER BY updated_at DESC LIMIT 20",
                "SELECT COUNT(*) FROM tenant_memories WHERE deleted_at IS NULL",
                "SELECT id FROM tenant_memories WHERE id = 'm/3'",
            ):
                # Cold run may invoke 0-arg deterministic UDFs once per candidate
                # index during sqlite3_prepare_v2 planning under ANALYZE (v88 adds
                # 3 partial active indexes on memories); steady-state cached
                # execution calls each at most once.
                calls[0] = calls[1] = 0
                conn.execute(q).fetchall()
                assert sum(calls) <= 12, f"Expected <=12 cold UDF calls for {q}, got {calls}"
                calls[0] = calls[1] = 0
                conn.execute(q).fetchall()
                assert 1 <= sum(calls) <= 2, f"Expected 1..2 warm UDF calls for {q}, got {calls}"

            # Post-ANALYZE dynamic switch check: ensure deterministic=True 0-arg
            # UDFs are NOT compile-time folded across tenant or include_global
            # switches on cached statements.
            q_ids = "SELECT id FROM tenant_memories ORDER BY updated_at DESC LIMIT 20"
            cell[0] = "tenant_3"
            infra_db.set_include_global(False)
            rows_t3 = {r[0] for r in conn.execute(q_ids).fetchall()}
            assert rows_t3 and all(int(rid.split("/")[1]) % 10 == 3 for rid in rows_t3)

            cell[0] = "tenant_7"
            rows_t7 = {r[0] for r in conn.execute(q_ids).fetchall()}
            assert rows_t7 and all(int(rid.split("/")[1]) % 10 == 7 for rid in rows_t7)
            assert rows_t7.isdisjoint(rows_t3)

            infra_db.set_include_global(True)
            rows_t7_ig = {r[0] for r in conn.execute(q_ids).fetchall()}
            assert {"m/default_0", "m/default_1"}.issubset(rows_t7_ig)

            infra_db.set_include_global(False)
            rows_t7_again = {r[0] for r in conn.execute(q_ids).fetchall()}
            assert rows_t7_again == rows_t7
            assert {"m/default_0", "m/default_1"}.isdisjoint(rows_t7_again)
        finally:
            infra_db.set_include_global(False)
            conn.close()

    def test_raw_setup_tenant_view_batches_sqlite_master_and_rebuilds_dropped_triggers(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "raw_batch.db"
        _bootstrap_db(db_path)
        conn = sqlite3.connect(str(db_path))
        try:
            master_queries: list[str] = []
            conn.set_trace_callback(
                lambda sql: master_queries.append(sql)
                if "sqlite_master" in sql
                else None
            )
            infra_db._setup_tenant_view(conn, "tenant_a")
            conn.set_trace_callback(None)
            assert len(master_queries) == 1, f"Expected 1 batched sqlite_master query, got {len(master_queries)}"

            conn.execute("DROP TRIGGER _guard_tenant_insert_memories")
            infra_db._setup_tenant_view(conn, "tenant_b")
            trigs = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_temp_master WHERE type='trigger'"
                ).fetchall()
            }
            assert "_guard_tenant_insert_memories" in trigs
            assert "_tenant_memories_update" in trigs
        finally:
            conn.close()


class TestStdTenantViewRegexAndInspect:
    @pytest.mark.parametrize(
        "sql",
        [
            "CREATE TEMP VIEW tenant_memories AS SELECT * FROM memories WHERE tenant_id IN (tenant_id(), tenant_id_global())",
            "CREATE TEMPORARY VIEW IF NOT EXISTS tenant_memories AS SELECT * FROM memories WHERE tenant_id IN ( tenant_id( ) , tenant_id_global( ) )",
            "CREATE VIEW tenant_memories AS SELECT * FROM memories WHERE tenant_id IN (tenant_id(), tenant_id_global())",
            "CREATE TEMP VIEW tenant_memories AS SELECT * FROM memories WHERE tenant_id = tenant_id() OR (is_global() = 1 AND tenant_id = 'default')",
        ],
    )
    def test_accepts_valid_standard_views(self, sql: str) -> None:
        norm = " ".join(sql.lower().split()).rstrip(";").strip()
        assert _STD_TENANT_VIEW_RE.match(norm) is not None

        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE TABLE memories (id TEXT, tenant_id TEXT)")
            conn.create_function("tenant_id", 0, lambda: "tenant_a", deterministic=True)
            conn.create_function("is_global", 0, lambda: 0, deterministic=True)
            conn.create_function(
                "tenant_id_global", 0, lambda: "tenant_a", deterministic=True
            )
            conn.execute(sql)
            assert _inspect_tenant_view(conn) == (True, True)
        finally:
            conn.close()

    @pytest.mark.parametrize(
        "sql",
        [
            "CREATE TEMP VIEW tenant_memories AS SELECT * FROM memories WHERE tenant_id IN (tenant_id(), 'default')",
            "CREATE TEMP VIEW tenant_memories AS SELECT * FROM memories WHERE tenant_id IN (tenant_id(), tenant_id_global()) OR 1=1",
            "CREATE TEMP VIEW tenant_memories AS SELECT * FROM memories WHERE tenant_id IN (tenant_id(), tenant_id_global()) AND 1=1",
            "CREATE TEMP VIEW tenant_memories AS SELECT * FROM memories WHERE other_id IN (tenant_id(), tenant_id_global())",
            "CREATE TEMP VIEW tenant_memories AS SELECT * FROM memories WHERE tenant_id IN (tenant_id(), tenant_id_global(), 'default')",
            "CREATE TEMP VIEW tenant_memories AS SELECT id FROM memories WHERE tenant_id IN (tenant_id(), tenant_id_global())",
            "CREATE TEMP VIEW tenant_memories AS SELECT * FROM other_memories WHERE tenant_id IN (tenant_id(), tenant_id_global())",
            "CREATE TEMP VIEW tenant_memories AS SELECT * FROM memories WHERE tenant_id = tenant_id()",
        ],
    )
    def test_rejects_spoofed_or_non_standard_views(self, sql: str) -> None:
        norm = " ".join(sql.lower().split()).rstrip(";").strip()
        assert _STD_TENANT_VIEW_RE.match(norm) is None

        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE TABLE memories (id TEXT, other_id TEXT, tenant_id TEXT)")
            conn.execute("CREATE TABLE other_memories (id TEXT, tenant_id TEXT)")
            conn.create_function("tenant_id", 0, lambda: "tenant_a", deterministic=True)
            conn.create_function("is_global", 0, lambda: 0, deterministic=True)
            conn.create_function(
                "tenant_id_global", 0, lambda: "tenant_a", deterministic=True
            )
            conn.execute(sql)
            assert _inspect_tenant_view(conn) == (True, False)
        finally:
            conn.close()

    def test_inspect_accepts_live_setup_tenant_view_in_mode(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "inspect_live.db"
        _bootstrap_db(db_path)
        conn = sqlite3.connect(str(db_path))
        try:
            infra_db.set_include_global(True)
            infra_db._setup_tenant_view(conn, "tenant_a")
            assert _inspect_tenant_view(conn) == (True, True)
        finally:
            infra_db.set_include_global(False)
            conn.close()


class TestComputeBetweennessRestoredPredecessors:
    def _build_conn(self, n: int, edges: list[tuple[int, int]]) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE kg_entities (id INTEGER PRIMARY KEY)")
        conn.execute(
            "CREATE TABLE kg_edges (source_id INTEGER, target_id INTEGER, invalid_at TEXT)"
        )
        conn.executemany("INSERT INTO kg_entities VALUES (?)", [(i + 1,) for i in range(n)])
        conn.executemany(
            "INSERT INTO kg_edges VALUES (?, ?, NULL)",
            [(u + 1, v + 1) for u, v in edges],
        )
        return conn

    def test_empty_and_singleton(self) -> None:
        c0 = self._build_conn(0, [])
        c1 = self._build_conn(1, [])
        try:
            assert compute_betweenness(c0) == {}
            assert compute_betweenness(c1) == {1: 0.0}
        finally:
            c0.close()
            c1.close()

    @pytest.mark.parametrize("normalized", [True, False])
    def test_exact_parity_against_reference_brandes(self, normalized: bool) -> None:
        # Star + cycle + disconnected component + self-loop + duplicate edges
        edges = [
            (0, 1), (0, 2), (0, 3), (0, 4),
            (1, 2), (2, 3), (3, 4), (4, 5), (5, 1),
            (6, 7), (7, 8), (8, 6), (8, 9),
            (0, 0), (1, 0),
        ]
        n = 11  # node 10 is isolated
        conn = self._build_conn(n, edges)
        try:
            want = _reference_brandes(n, edges, normalized=normalized)
            got1 = compute_betweenness(conn, normalized=normalized, max_pivots=None)
            got2 = compute_betweenness(conn, normalized=normalized, max_pivots=None)
            assert set(got1.keys()) == set(want.keys())
            for k in want:
                assert got1[k] == pytest.approx(want[k], abs=1e-9)
                assert got2[k] == pytest.approx(want[k], abs=1e-9)
        finally:
            conn.close()

    def test_dense_graph_sampled_parity_against_reference(self) -> None:
        rng = random.Random(123)
        n = 120
        edge_set: set[tuple[int, int]] = set()
        while len(edge_set) < n * 6:
            u = rng.randrange(n)
            v = rng.randrange(n)
            if u != v:
                edge_set.add((min(u, v), max(u, v)))
        edges = list(edge_set)
        conn = self._build_conn(n, edges)
        try:
            pivots = random.Random(7).sample(range(n), 25)
            want = _reference_brandes(n, edges, normalized=True, pivots=pivots)
            got = compute_betweenness(
                conn, normalized=True, max_pivots=25, pivot_threshold=50, seed=7
            )
            for k in want:
                assert got[k] == pytest.approx(want[k], abs=1e-9)
        finally:
            conn.close()
