"""Tests for 10WH Wave-2 Lane AM W2-D.

Covers:
  1. Migration 087 forward/rollback roundtrip (086 -> 087 -> 086 -> 087),
     index existence/column definitions, and scoped kg_facts_fts_au trigger.
  2. EXPLAIN QUERY PLAN assertions proving zero SCAN / TEMP B-TREE on the
     three tenant-scoped recall and belief lookup queries.
  3. Non-FTS kg_facts UPDATE trigger overhead (v86 unscoped vs v87 scoped).
  4. compute_pagerank numerical parity (atol=1e-9) against pure-Python
     reference across edge cases + numpy-unavailable fallback + 8k/16k perf.
  5. compute_betweenness numerical parity (atol=1e-9) against reference Brandes
     in both exact and pivot modes + 8k/16k 60-pivot smoke/timing.
  6. recall._fetch_user_profile zero-deepcopy warm cache fast path.
  7. belief_lifecycle.retract_dependent_beliefs SQL pre-filter skipping NULL,
     '', and '[]' before json.loads.
"""

from __future__ import annotations

import builtins
import collections
import copy
import json
import random
import sqlite3
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

PROJ = Path(__file__).parent.parent
sys.path.insert(0, str(PROJ))

from belief.belief_lifecycle import retract_dependent_beliefs
from infra.migration_runner import SCHEMA_VERSION, migrate_down, run_migrations
from knowledge_graph.graph_analytics import compute_betweenness, compute_pagerank
import recall.recall as rc
import user_profile


# ---------------------------------------------------------------------------
# Reference implementations for exact parity verification
# ---------------------------------------------------------------------------


def _ref_pagerank(
    conn: sqlite3.Connection,
    damping: float = 0.85,
    max_iters: int = 100,
    tol: float = 1e-6,
) -> dict[int, float]:
    nodes = [r[0] for r in conn.execute("SELECT id FROM kg_entities ORDER BY id").fetchall()]
    n = len(nodes)
    if n == 0:
        return {}
    pr = {nid: 1.0 / n for nid in nodes}
    edges = conn.execute(
        "SELECT source_id, target_id, weight FROM kg_edges WHERE invalid_at IS NULL OR invalid_at = ''"
    ).fetchall()
    adj: dict[int, list[int]] = {nid: [] for nid in nodes}
    out_degree: dict[int, float] = {nid: 0.0 for nid in nodes}
    for src, tgt, w in edges:
        if src in adj and tgt in adj:
            adj[src].append(tgt)
            try:
                w_f = float(w)
            except (TypeError, ValueError):
                w_f = 1.0
            out_degree[src] += w_f
    dangling_nodes = [nid for nid in nodes if out_degree[nid] == 0.0]
    for _ in range(max_iters):
        next_pr = {nid: 0.0 for nid in nodes}
        dangling_share = sum(pr[dn] for dn in dangling_nodes) / n
        for nid in nodes:
            next_pr[nid] += dangling_share
        for src, targets in adj.items():
            if out_degree[src] > 0:
                share = pr[src] / out_degree[src]
                for tgt in targets:
                    next_pr[tgt] += share
        diff = 0.0
        base_share = (1.0 - damping) / n
        for nid in nodes:
            next_pr[nid] = base_share + damping * next_pr[nid]
            diff += abs(next_pr[nid] - pr[nid])
        pr = next_pr
        if diff < tol:
            break
    return pr


def _ref_betweenness(
    conn: sqlite3.Connection,
    normalized: bool = True,
    max_pivots: int | None = 200,
    pivot_threshold: int = 500,
    seed: int = 42,
) -> dict[int, float]:
    nodes = [r[0] for r in conn.execute("SELECT id FROM kg_entities ORDER BY id").fetchall()]
    n = len(nodes)
    if n == 0:
        return {}
    idx_of = {nid: i for i, nid in enumerate(nodes)}
    adj_sets: list[set[int]] = [set() for _ in range(n)]
    edges = conn.execute(
        "SELECT source_id, target_id FROM kg_edges WHERE invalid_at IS NULL OR invalid_at = ''"
    ).fetchall()
    for src, tgt in edges:
        si = idx_of.get(src)
        ti = idx_of.get(tgt)
        if si is not None and ti is not None:
            adj_sets[si].add(ti)
            adj_sets[ti].add(si)
    adj = [list(s) for s in adj_sets]

    use_sampling = max_pivots is not None and n > pivot_threshold and max_pivots < n
    if use_sampling:
        k = max(1, int(max_pivots))
        pivots = random.Random(seed).sample(range(n), k)
        scale = n / k
    else:
        pivots = list(range(n))
        scale = 1.0

    bw = [0.0] * n
    pred: list[list[int]] = [[] for _ in range(n)]
    sigma = [0.0] * n
    delta = [0.0] * n
    dist = [-1] * n
    q: collections.deque[int] = collections.deque()

    for s in pivots:
        stack: list[int] = []
        sigma[s] = 1.0
        dist[s] = 0
        q.append(s)
        while q:
            v = q.popleft()
            stack.append(v)
            dv_next = dist[v] + 1
            sv = sigma[v]
            for w_v in adj[v]:
                if dist[w_v] < 0:
                    q.append(w_v)
                    dist[w_v] = dv_next
                if dist[w_v] == dv_next:
                    sigma[w_v] += sv
                    pred[w_v].append(v)
        for idx in range(len(stack) - 1, -1, -1):
            w = stack[idx]
            coeff = (1.0 + delta[w]) / sigma[w]
            for v in pred[w]:
                delta[v] += sigma[v] * coeff
            if w != s:
                bw[w] += delta[w]
            pred[w].clear()
            sigma[w] = 0.0
            delta[w] = 0.0
            dist[w] = -1

    if scale != 1.0:
        bw = [v * scale for v in bw]
    if normalized and n > 2:
        divisor = float(max((n - 1) * (n - 2), 1))
        bw = [min(v / divisor, 1.0) if use_sampling else (v / divisor) for v in bw]
    return {nodes[i]: bw[i] for i in range(n)}


def _new_migrated_conn(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    run_migrations(conn)
    return conn


# ---------------------------------------------------------------------------
# 1. Migration 087 roundtrip, indexes, EXPLAIN QUERY PLAN, trigger scoping
# ---------------------------------------------------------------------------


_EXPECTED_087_INDEXES = {
    "idx_memories_high_imp_active",
    "idx_memories_pinned_active",
    "idx_belief_assertions_memory_tenant",
}


def test_migration_087_roundtrip_and_trigger_scope(tmp_path: Path) -> None:
    conn = _new_migrated_conn(tmp_path / "m087.db")
    try:
        assert SCHEMA_VERSION >= 87
        ver = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
        assert ver == SCHEMA_VERSION

        indexes = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert _EXPECTED_087_INDEXES.issubset(indexes)

        trig_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='kg_facts_fts_au'"
        ).fetchone()[0]
        assert "UPDATE OF id, subject, predicate, object, context ON kg_facts" in trig_sql

        # Functional check: non-FTS update must NOT fire kg_facts_fts_au,
        # while FTS-indexed column and rowid `id` updates MUST fire it.
        conn.execute(
            "INSERT INTO kg_facts (id, subject, predicate, object, context, confidence, belief_status, tenant_id) "
            "VALUES (8701, 'AlphaFact', 'uses', 'BetaTool', 'ctx87', 0.5, 'active', 'default')"
        )
        assert conn.execute(
            "SELECT rowid FROM kg_facts_fts WHERE kg_facts_fts MATCH 'AlphaFact'"
        ).fetchall() == [(8701,)]

        # Delete FTS entry directly: an unscoped trigger would re-insert it on
        # confidence/belief_status/invalid_at updates; scoped trigger leaves it absent.
        conn.execute(
            "INSERT INTO kg_facts_fts(kg_facts_fts, rowid, subject, predicate, object, context) "
            "VALUES('delete', 8701, 'AlphaFact', 'uses', 'BetaTool', 'ctx87')"
        )
        conn.execute(
            "UPDATE kg_facts SET confidence = 0.9, belief_status = 'deprecated', invalid_at = 12345.0 "
            "WHERE id = 8701"
        )
        assert conn.execute(
            "SELECT rowid FROM kg_facts_fts WHERE kg_facts_fts MATCH 'AlphaFact'"
        ).fetchall() == []

        # Restore FTS row, then verify id, subject, predicate, object, context all sync FTS.
        conn.execute(
            "INSERT INTO kg_facts_fts(rowid, subject, predicate, object, context) "
            "VALUES (8701, 'AlphaFact', 'uses', 'BetaTool', 'ctx87')"
        )
        conn.execute("UPDATE kg_facts SET id = 8702 WHERE id = 8701")
        assert conn.execute(
            "SELECT rowid FROM kg_facts_fts WHERE kg_facts_fts MATCH 'AlphaFact'"
        ).fetchall() == [(8702,)]
        conn.execute("UPDATE kg_facts SET subject = 'GammaFact' WHERE id = 8702")
        assert conn.execute(
            "SELECT rowid FROM kg_facts_fts WHERE kg_facts_fts MATCH 'GammaFact'"
        ).fetchall() == [(8702,)]
        conn.execute("UPDATE kg_facts SET predicate = 'replaces' WHERE id = 8702")
        assert conn.execute(
            "SELECT rowid FROM kg_facts_fts WHERE kg_facts_fts MATCH 'replaces'"
        ).fetchall() == [(8702,)]
        conn.execute("UPDATE kg_facts SET object = 'DeltaTool' WHERE id = 8702")
        assert conn.execute(
            "SELECT rowid FROM kg_facts_fts WHERE kg_facts_fts MATCH 'DeltaTool'"
        ).fetchall() == [(8702,)]
        conn.execute("UPDATE kg_facts SET context = 'updatedctx' WHERE id = 8702")
        assert conn.execute(
            "SELECT rowid FROM kg_facts_fts WHERE kg_facts_fts MATCH 'updatedctx'"
        ).fetchall() == [(8702,)]

        # Roll back 87 -> 86
        migrate_down(conn, target_version=86)
        assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 86
        down_indexes = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert _EXPECTED_087_INDEXES.isdisjoint(down_indexes)
        down_trig = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='kg_facts_fts_au'"
        ).fetchone()[0]
        assert "UPDATE OF" not in down_trig
        # Data preserved across rollback
        assert conn.execute("SELECT subject FROM kg_facts WHERE id = 8702").fetchone() == ("GammaFact",)

        # Re-apply 86 -> current schema version
        run_migrations(conn)
        assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == SCHEMA_VERSION
        reup_indexes = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert _EXPECTED_087_INDEXES.issubset(reup_indexes)
        reup_trig = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='kg_facts_fts_au'"
        ).fetchone()[0]
        assert "UPDATE OF id, subject, predicate, object, context ON kg_facts" in reup_trig
    finally:
        conn.close()


def test_explain_query_plans_no_scan_or_temp_btree(tmp_path: Path) -> None:
    conn = _new_migrated_conn(tmp_path / "eqp.db")
    try:
        mem_rows = [
            (
                f"m{i}",
                f"content {i}",
                f"notes/m{i}.md",
                "[]",
                "2026-01-01T00:00:00Z",
                float(i % 100) / 100.0,
                5 if i % 20 == 0 else (4 if i % 10 == 0 else 2),
                1 if i % 50 == 0 else 0,
                "default",
            )
            for i in range(2000)
        ]
        conn.executemany(
            "INSERT INTO memories (id, content, source_file, tags, created_at, fitness_score, importance, pinned, tenant_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            mem_rows,
        )
        conn.executemany(
            "INSERT INTO kg_facts (id, subject, predicate, object, context, tenant_id) VALUES (?, ?, ?, ?, ?, ?)",
            [(i, f"S{i}", "p", f"O{i}", "", "default") for i in range(1, 501)],
        )
        conn.executemany(
            "INSERT INTO belief_assertions (fact_id, memory_id, belief_status, confidence, epistemic_source, evidence_chain, tenant_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(i, f"m{i}", "active", 0.8, "inferred", "[]", "default") for i in range(1, 501)],
        )
        conn.commit()

        # Trace the EXACT SQL executed by production recall helpers instead of synthetic SQL.
        captured: list[tuple[str, str, tuple]] = []

        class _TracingConn:
            def __init__(self, inner: sqlite3.Connection) -> None:
                self._inner = inner

            def execute(self, sql: str, params: tuple = ()):
                if "FROM memories" in sql:
                    captured.append(("memory_query", sql, tuple(params)))
                return self._inner.execute(sql, params)

        tracing = _TracingConn(conn)
        hi_rows = rc._fetch_high_importance(tracing, 5)
        pin_rows = rc._fetch_pinned(tracing, 5)
        assert hi_rows and pin_rows
        assert len(captured) == 2

        queries = [
            ("idx_memories_high_imp_active", captured[0][1], captured[0][2]),
            ("idx_memories_pinned_active", captured[1][1], captured[1][2]),
            (
                "idx_belief_assertions_memory_tenant",
                "SELECT id FROM belief_assertions WHERE memory_id = ? AND tenant_id = ?",
                ("m100", "default"),
            ),
        ]
        for expected_idx, sql, params in queries:
            plan_text = " | ".join(
                row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
            )
            assert expected_idx in plan_text, f"Expected {expected_idx} in plan: {plan_text}"
            assert "SCAN " not in plan_text, f"Unexpected table SCAN in plan: {plan_text}"
            assert "TEMP B-TREE" not in plan_text, f"Unexpected TEMP B-TREE in plan: {plan_text}"
    finally:
        conn.close()


def test_kg_facts_non_fts_update_trigger_skips_fts_writes(tmp_path: Path) -> None:
    conn = _new_migrated_conn(tmp_path / "trig_bench.db")
    try:
        conn.executemany(
            "INSERT INTO kg_facts (id, subject, predicate, object, context, confidence, tenant_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(i, f"Subj{i}", f"pred{i % 10}", f"Obj{i}", f"ctx {i}", 0.5, "default") for i in range(1, 501)],
        )
        conn.commit()

        # v87 scoped trigger: updating non-FTS column touches only the 500 kg_facts rows.
        before_scoped = conn.total_changes
        for i in range(1, 501):
            conn.execute("UPDATE kg_facts SET confidence = 0.75 WHERE id = ?", (i,))
        conn.commit()
        scoped_changes = conn.total_changes - before_scoped
        assert scoped_changes == 500, f"Expected exactly 500 row changes on v87, got {scoped_changes}"

        # v86 unscoped trigger: updating non-FTS column also fires FTS5 delete+reinsert writes.
        migrate_down(conn, target_version=86)
        before_unscoped = conn.total_changes
        for i in range(1, 501):
            conn.execute("UPDATE kg_facts SET confidence = 0.85 WHERE id = ?", (i,))
        conn.commit()
        unscoped_changes = conn.total_changes - before_unscoped
        assert unscoped_changes > scoped_changes, (
            f"Expected unscoped v86 changes ({unscoped_changes}) > scoped v87 ({scoped_changes})"
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 2. Vectorized PageRank parity & fallback
# ---------------------------------------------------------------------------


def _seed_graph(
    conn: sqlite3.Connection,
    node_ids: list[int],
    edges: list[tuple[int, int, float | str | None, str | None]],
) -> None:
    conn.executemany(
        "INSERT INTO kg_entities (id, name, entity_type, fingerprint, tenant_id) VALUES (?, ?, ?, ?, ?)",
        [(nid, f"E{nid}", "concept", f"fp-{nid}", "default") for nid in node_ids],
    )
    edge_rows = []
    for i, (src, tgt, w, invalid_at) in enumerate(edges):
        edge_rows.append((src, tgt, f"r{i}", w, invalid_at, "default"))
    conn.executemany(
        "INSERT INTO kg_edges (source_id, target_id, relation, weight, invalid_at, tenant_id) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        edge_rows,
    )
    conn.commit()


def test_pagerank_exact_parity_edge_cases(tmp_path: Path) -> None:
    # Empty graph
    conn_empty = _new_migrated_conn(tmp_path / "pr_empty.db")
    try:
        assert compute_pagerank(conn_empty) == {}
    finally:
        conn_empty.close()

    # Single node, no edges
    conn_one = _new_migrated_conn(tmp_path / "pr_one.db")
    try:
        _seed_graph(conn_one, [42], [])
        assert compute_pagerank(conn_one) == pytest.approx({42: 1.0}, abs=1e-9)
    finally:
        conn_one.close()

    # Mixed edge cases: non-contiguous IDs, dangling, self-loop, stale/invalid edge,
    # non-numeric weight, disconnected component, weighted edges.
    conn_mix = _new_migrated_conn(tmp_path / "pr_mix.db")
    try:
        conn_mix.execute("PRAGMA foreign_keys = OFF")
        node_ids = [10, 25, 100, 101, 500, 999]
        edges: list[tuple[int, int, float | str | None, str | None]] = [
            (10, 25, 2.0, None),
            (10, 25, 1.5, None),  # parallel multi-edge (different relation name)
            (10, 100, 1.0, ""),
            (25, 25, 1.5, None),  # self-loop
            (100, 10, "not-a-number", None),  # fallback weight 1.0
            (100, 101, 3.0, None),
            (500, 101, 0.0, None),  # zero-weight edge (valid_mask false branch)
            (10, 99999, 1.0, None),  # stale deleted target
            (99998, 10, 1.0, None),  # stale deleted source
            (10, 500, 1.0, "2026-01-01"),  # invalidated edge
            # 500 (out_degree == 0.0) and 999 are dangling / disconnected
        ]
        _seed_graph(conn_mix, node_ids, edges)

        ref = _ref_pagerank(conn_mix)
        got = compute_pagerank(conn_mix)
        assert set(got.keys()) == set(ref.keys())
        for nid in ref:
            assert got[nid] == pytest.approx(ref[nid], abs=1e-9)
    finally:
        conn_mix.close()


def test_pagerank_parity_random_and_numpy_fallback(tmp_path: Path) -> None:
    conn = _new_migrated_conn(tmp_path / "pr_rand.db")
    try:
        rng = random.Random(123)
        node_ids = [i * 3 for i in range(1, 301)]
        seen: set[tuple[int, int]] = set()
        edges: list[tuple[int, int, float | str | None, str | None]] = []
        while len(seen) < 900:
            s = rng.choice(node_ids)
            t = rng.choice(node_ids)
            if (s, t) not in seen:
                seen.add((s, t))
                edges.append((s, t, round(rng.uniform(0.2, 4.0), 3), None))
        _seed_graph(conn, node_ids, edges)

        ref = _ref_pagerank(conn)
        got_np = compute_pagerank(conn)
        for nid in ref:
            assert got_np[nid] == pytest.approx(ref[nid], abs=1e-9)

        # Verify ImportError fallback when numpy is unavailable
        real_import = builtins.__import__

        def block_numpy(name, *args, **kwargs):
            if name == "numpy":
                raise ImportError("numpy blocked for test")
            return real_import(name, *args, **kwargs)

        with patch.object(builtins, "__import__", side_effect=block_numpy):
            got_py = compute_pagerank(conn)
        for nid in ref:
            assert got_py[nid] == pytest.approx(ref[nid], abs=1e-9)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 3. Dense level-synchronous Brandes parity (exact & pivot modes)
# ---------------------------------------------------------------------------


def test_betweenness_exact_and_pivot_parity(tmp_path: Path) -> None:
    # Empty
    conn_empty = _new_migrated_conn(tmp_path / "bw_empty.db")
    try:
        assert compute_betweenness(conn_empty) == {}
    finally:
        conn_empty.close()

    # Path + star + disconnected + self-loop + non-contiguous IDs
    conn_small = _new_migrated_conn(tmp_path / "bw_small.db")
    try:
        node_ids = [5, 11, 22, 33, 44, 55, 77]
        edges: list[tuple[int, int, float | str | None, str | None]] = [
            (5, 11, 1.0, None),
            (11, 22, 1.0, None),
            (22, 33, 1.0, None),
            (22, 44, 1.0, None),
            (22, 22, 1.0, None),  # self-loop
            (55, 77, 1.0, None),  # disconnected pair
        ]
        _seed_graph(conn_small, node_ids, edges)
        for norm in (True, False):
            ref = _ref_betweenness(conn_small, normalized=norm, max_pivots=None)
            got = compute_betweenness(conn_small, normalized=norm, max_pivots=None)
            for nid in ref:
                assert got[nid] == pytest.approx(ref[nid], abs=1e-9)
    finally:
        conn_small.close()

    # Pivot sampling mode parity across multiple seeds
    conn_piv = _new_migrated_conn(tmp_path / "bw_piv.db")
    try:
        rng = random.Random(7)
        node_ids = list(range(1, 601))
        seen: set[tuple[int, int]] = set()
        edges = []
        while len(seen) < 1200:
            s = rng.randint(1, 600)
            t = rng.randint(1, 600)
            if s != t and (s, t) not in seen:
                seen.add((s, t))
                edges.append((s, t, 1.0, None))
        _seed_graph(conn_piv, node_ids, edges)
        for seed in (7, 42):
            for norm in (True, False):
                ref = _ref_betweenness(
                    conn_piv, normalized=norm, max_pivots=30, pivot_threshold=500, seed=seed
                )
                got = compute_betweenness(
                    conn_piv, normalized=norm, max_pivots=30, pivot_threshold=500, seed=seed
                )
                for nid in ref:
                    assert got[nid] == pytest.approx(ref[nid], abs=1e-9)
    finally:
        conn_piv.close()


def test_graph_analytics_8k_16k_smoke(tmp_path: Path) -> None:
    conn = _new_migrated_conn(tmp_path / "ga_8k.db")
    try:
        rng = random.Random(42)
        node_ids = list(range(1, 8001))
        seen: set[tuple[int, int]] = set()
        edges: list[tuple[int, int, float | str | None, str | None]] = []
        while len(seen) < 16000:
            s = rng.randint(1, 8000)
            t = rng.randint(1, 8000)
            if s != t and (s, t) not in seen:
                seen.add((s, t))
                edges.append((s, t, 1.0, None))
        _seed_graph(conn, node_ids, edges)

        pr = compute_pagerank(conn)
        assert len(pr) == 8000
        assert sum(pr.values()) == pytest.approx(1.0, abs=1e-5)

        bw = compute_betweenness(conn, normalized=True, max_pivots=60, pivot_threshold=500, seed=42)
        assert len(bw) == 8000
        assert all(0.0 <= v <= 1.0 for v in bw.values())
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 4. recall._fetch_user_profile zero-deepcopy warm cache path
# ---------------------------------------------------------------------------


def test_recall_fetch_user_profile_zero_deepcopy_on_warm_cache(tmp_path: Path) -> None:
    db = tmp_path / "memory.db"
    conn = _new_migrated_conn(db)
    conn.executemany(
        "INSERT INTO memories (id, content, source_file, tags, created_at, fitness_score, importance, pinned, tenant_id) "
        "VALUES (?, ?, ?, '[]', '2026-01-01T00:00:00Z', 0.5, 2, 0, 'default')",
        [(f"m{i}", f"mem {i}", f"notes/m{i}.md") for i in range(40)],
    )
    now = time.time()
    conn.executemany(
        "INSERT INTO user_profile_access_log (note_id, source, category, tags, accessed_at, tenant_id) "
        "VALUES (?, 'search', ?, ?, ?, 'default')",
        [(f"m{i}", f"cat{i % 10}", json.dumps([f"tag{i % 15}"]), now) for i in range(40)],
    )
    conn.commit()
    conn.close()
    user_profile.invalidate_user_profile_cache(db)

    dc_calls = 0
    real_dc = copy.deepcopy

    def counting_dc(*args, **kwargs):
        nonlocal dc_calls
        dc_calls += 1
        return real_dc(*args, **kwargs)

    with (
        patch("infra.config.get_config") as mock_cfg,
        patch("infra._lazy_imports.get_memory_paths", return_value=(tmp_path, tmp_path, tmp_path)),
        patch.object(copy, "deepcopy", side_effect=counting_dc),
        patch.object(user_profile, "PROFILE_ENABLED", True, create=True),
    ):
        mock_cfg.return_value.user_profile = True
        warm = rc._fetch_user_profile(db_path=str(db))
        assert warm is not None and warm["enabled"] is True

        dc_calls = 0
        profiles = [rc._fetch_user_profile(db_path=str(db)) for _ in range(5)]
        assert dc_calls == 0
        assert all(p is not None and p["total_accesses"] == 40 for p in profiles)

        # Verify full mutation isolation: mutating returned dict/lists must not
        # corrupt the cached profile for subsequent callers.
        orig_cat_len = len(profiles[0]["top_categories"])
        orig_tag_len = len(profiles[0]["top_tags"])
        orig_note_len = len(profiles[0]["top_notes"])
        profiles[0]["extra_key"] = "mutated"
        profiles[0]["top_categories"].append(("poisoned", 999.0))
        profiles[0]["top_tags"].clear()
        profiles[0]["top_notes"].clear()

        fresh = user_profile.get_user_profile(db_path=str(db))
        assert "extra_key" not in fresh
        assert len(fresh["top_categories"]) == orig_cat_len
        assert len(fresh["top_tags"]) == orig_tag_len
        assert len(fresh["top_notes"]) == orig_note_len
        assert fresh is not profiles[0]
        assert dc_calls == 0

        # Disabled flag still returns None cleanly.
        mock_cfg.return_value.user_profile = False
        assert rc._fetch_user_profile(db_path=str(db)) is None

        # recall_context forwards explicit db_path to _fetch_user_profile.
        mock_cfg.return_value.user_profile = True
        with patch.object(rc, "_fetch_user_profile", wraps=rc._fetch_user_profile) as spy:
            res = rc.recall_context(db_path=str(db), include_user_profile=True)
            assert spy.call_count == 1
            assert spy.call_args.kwargs.get("db_path") == str(db)
            assert res["sections"]["profile"]["total_accesses"] == 40


# ---------------------------------------------------------------------------
# 5. belief_lifecycle.retract_dependent_beliefs SQL pre-filter
# ---------------------------------------------------------------------------


def test_retract_dependent_beliefs_skips_empty_chains(tmp_path: Path) -> None:
    conn = _new_migrated_conn(tmp_path / "belief.db")
    try:
        conn.executemany(
            "INSERT INTO kg_facts (id, subject, predicate, object, tenant_id) VALUES (?, ?, ?, ?, ?)",
            [(i, f"S{i}", "p", f"O{i}", "default") for i in range(1, 7)],
        )
        conn.executemany(
            "INSERT INTO belief_assertions "
            "(fact_id, memory_id, belief_status, confidence, epistemic_source, evidence_chain, tenant_id) "
            "VALUES (?, NULL, ?, 0.8, 'inferred', ?, 'default')",
            [
                (1, "active", None),
                (2, "active", ""),
                (3, "active", "[]"),
                (4, "active", "[99]"),
                (5, "active", "[100]"),
                (6, "active", "not-json"),
            ],
        )
        conn.commit()

        real_loads = json.loads
        parsed_inputs: list[str] = []

        def spy_loads(s, *args, **kwargs):
            parsed_inputs.append(s)
            return real_loads(s, *args, **kwargs)

        with patch("belief.belief_lifecycle.json.loads", side_effect=spy_loads):
            retracted = retract_dependent_beliefs(conn, 99, tenant_id="default")

        assert retracted == 1
        assert parsed_inputs == ["[99]", "[100]", "not-json"]
        statuses = dict(
            conn.execute("SELECT fact_id, belief_status FROM belief_assertions ORDER BY fact_id").fetchall()
        )
        assert statuses == {
            1: "active",
            2: "active",
            3: "active",
            4: "deprecated",
            5: "active",
            6: "active",
        }
    finally:
        conn.close()
