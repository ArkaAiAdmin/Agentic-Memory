"""Tests for 10WH Wave-2 Lane AM W2-B (search CPU, scoring, rerank, KG boost, enrichment, telemetry)."""

from __future__ import annotations

import json
import math
import random
import sqlite3
import time
from pathlib import Path
from types import MappingProxyType
from unittest.mock import patch

import pytest

from infra.db import _setup_tenant_view, set_include_global
from search import enrichment, scoring
from search.orchestrator import ScoreContext
from search.phases import kg_traversal, retrieve, telemetry
from search.rerankers import (
    _late_interaction_score,
    _late_interaction_score_batch,
    _precompute_query_ngrams,
    _tokenize_for_ce,
)


def _reference_compute_final_score(ctx: ScoreContext) -> float:
    """Reference pre-W2-B implementation for exact parity verification."""
    weights = ctx.weights if ctx.weights is not None else scoring._get_rerank_weights()
    now_ts = ctx.now_ts if ctx.now_ts is not None else time.time()
    try:
        rank = float(ctx.rank)
    except (TypeError, ValueError):
        rank = 0.0
    rank = max(-60.0, min(60.0, rank))
    bm25_score = 1.0 / (1.0 + math.exp(rank))
    fitness_score = ctx.fitness if ctx.fitness is not None else 0.5
    importance_val = ctx.importance if ctx.importance is not None else 3
    importance_normalized = importance_val / 5.0
    pinned_bonus = 1.0 if ctx.pinned and ctx.boost_pinned else 0.0
    tag_match = 0.0
    query_tokens = (
        ctx.query_tokens
        if ctx.query_tokens is not None
        else {t.lower() for t in scoring._RERANK_TOKEN_RE.findall(ctx.query) if len(t) >= 3}
    )
    if query_tokens:
        try:
            tags_list = json.loads(ctx.tags_json) if ctx.tags_json else []
        except Exception:
            tags_list = []
        if tags_list:
            tag_tokens = set()
            for t in tags_list:
                if not isinstance(t, str):
                    continue
                for token in scoring._RERANK_TOKEN_RE.findall(t):
                    if len(token) >= 3:
                        tag_tokens.add(token.lower())
            if tag_tokens:
                hits = len(query_tokens & tag_tokens)
                tag_match = min(1.0, hits / max(1, len(query_tokens)))
    created = ctx.created or ""
    last_accessed = ctx.last_accessed
    query_str = ctx.query or ""
    rel_off = scoring._extract_relative_time_offset_days.__wrapped__(query_str)
    td_cfg = ctx.td_config
    if rel_off is not None and created and now_ts:
        c_ts = scoring._parse_timestamp(created)
        if c_ts > 0:
            target_ts = float(now_ts) - (rel_off * 86400.0)
            delta_days = abs(c_ts - target_ts) / 86400.0
            sigma = max(2.5, rel_off * 0.15)
            recency_score = math.exp(-0.5 * (delta_days / sigma) ** 2)
        else:
            recency_score = scoring._temporal_decay_factor(
                created, now_ts, last_accessed=last_accessed, as_of=now_ts, td_config=td_cfg
            )
    else:
        recency_score = scoring._temporal_decay_factor(
            created, now_ts, last_accessed=last_accessed, as_of=now_ts, td_config=td_cfg
        )
    entailment_factor = 0.8 if ctx.is_entailed == 1 else 1.0
    rw = float(weights.get("recency", scoring._RERANK_WEIGHTS["recency"]))
    if ctx.recency_weight is not None and float(ctx.recency_weight) == 0.0:
        rw = 0.0
    bm25_w = float(weights.get("bm25", scoring._RERANK_WEIGHTS["bm25"]))
    fitness_w = float(weights.get("fitness", scoring._RERANK_WEIGHTS["fitness"]))
    importance_w = float(weights.get("importance", scoring._RERANK_WEIGHTS["importance"]))
    pinned_w = float(weights.get("pinned", scoring._RERANK_WEIGHTS["pinned"]))
    tag_w = float(weights.get("tag_match", scoring._RERANK_WEIGHTS["tag_match"]))
    if rw == 0.0:
        non_pinned_sum = bm25_w + fitness_w + importance_w + tag_w
        if non_pinned_sum > 0:
            scale = (1.0 - pinned_w) / non_pinned_sum
            bm25_w *= scale
            fitness_w *= scale
            importance_w *= scale
            tag_w *= scale
    raw = (
        bm25_w * bm25_score
        + fitness_w * fitness_score
        + importance_w * importance_normalized
        + pinned_w * pinned_bonus
        + tag_w * tag_match
        + rw * recency_score
    )
    if ctx.forget_score is not None:
        forget = max(0.0, min(1.0, float(ctx.forget_score)))
        raw = raw * (0.85 + 0.15 * forget)
    if rel_off is not None and created and now_ts:
        raw = raw * (0.05 + 0.95 * recency_score)
    return raw * entailment_factor


def _reference_late_interaction_batch(
    query_ngrams: list, c_tokens: list, c_ngrams: list
) -> tuple[float, float]:
    """Reference pre-W2-B implementation with set union/intersection."""
    if not query_ngrams or not c_tokens or not c_ngrams:
        return 0.0, float(len(c_tokens))
    total_score = 0.0
    total_dist = 0
    max_possible = 0.0
    for qi, q_ngrams in enumerate(query_ngrams):
        if not q_ngrams:
            continue
        max_possible += 1.0
        best_sim = 0.0
        best_dist = len(c_tokens)
        for ci, c_ng in enumerate(c_ngrams):
            if not c_ng or not q_ngrams:
                continue
            inter = len(q_ngrams & c_ng)
            union = len(q_ngrams | c_ng)
            sim = inter / union if union > 0 else 0.0
            dist = abs(qi - ci)
            proximity = 1.0 / (1.0 + dist * 0.1)
            weighted = sim * proximity
            if weighted > best_sim:
                best_sim = weighted
                best_dist = dist
        total_score += best_sim
        total_dist += best_dist
    if max_possible <= 0:
        return 0.0, float(len(c_tokens))
    return min(1.0, total_score / max_possible), total_dist / max_possible


def test_compute_final_score_exact_parity_and_fast_paths() -> None:
    scoring.clear_scoring_caches()
    rng = random.Random(101)
    td_cfg = ("exponential", False, 30.0, 180.0)
    queries = [
        "redis caching latency spike",
        "what happened two weeks ago with postgres wal",
        "node.js .net react.ts migration",
        "",
    ]
    tag_variants = [
        None,
        "",
        "[]",
        '["redis", "cache", "node.js"]',
        '["alpha", 123, "react.ts", "xy"]',
        '["sqlite", "wal", "checkpoint"]',
        "{not-valid-json",
    ]
    now_ts = 1790000000.0
    for q in queries:
        rel_off = scoring._extract_relative_time_offset_days(q)
        q_toks = {t.lower() for t in scoring._RERANK_TOKEN_RE.findall(q) if len(t) >= 3}
        for tags_json in tag_variants:
            for rw in (0.0, 0.1):
                ctx = ScoreContext(
                    rank=rng.uniform(-12.0, 2.0),
                    fitness=rng.choice([None, 0.0, 0.5, 0.93]),
                    importance=rng.choice([None, 1, 3, 5]),
                    pinned=rng.choice([True, False]),
                    created=rng.choice([None, "2026-08-15T12:00:00Z", "bad-date"]),
                    tags_json=tags_json,
                    query=q,
                    boost_pinned=True,
                    recency_weight=rw,
                    now_ts=now_ts,
                    weights=scoring._RERANK_WEIGHTS,
                    is_entailed=rng.choice([None, 0, 1]),
                    query_tokens=None if rng.random() < 0.5 else q_toks,
                    forget_score=rng.choice([None, 0.0, 0.65, 1.0]),
                    td_config=td_cfg,
                )
                ref = _reference_compute_final_score(ctx)
                got_direct = scoring._compute_final_score(ctx)
                got_hoisted = scoring._compute_final_score(
                    ctx,
                    relative_offset_days=rel_off,
                    now_ts=now_ts,
                    query_tokens=q_toks,
                )
                assert math.isclose(got_direct, ref, rel_tol=0.0, abs_tol=1e-12)
                assert math.isclose(got_hoisted, ref, rel_tol=0.0, abs_tol=1e-12)

    # Empty / "[]" tags bypass json.loads completely
    with patch.object(scoring.json, "loads", side_effect=AssertionError("must skip json.loads")):
        assert scoring._parse_tag_tokens("") == frozenset()
        assert scoring._parse_tag_tokens(None) == frozenset()
        assert scoring._parse_tag_tokens("[]") == frozenset()

    # Non-empty valid tags hit bounded LRU on repeat
    scoring.clear_scoring_caches()
    first = scoring._parse_tag_tokens('["Alpha", "Beta-One", "xy"]')
    assert first == frozenset({"alpha", "beta-one"})
    info_before = scoring._parse_tag_tokens_cached.cache_info()
    assert info_before.misses == 1
    second = scoring._parse_tag_tokens('["Alpha", "Beta-One", "xy"]')
    assert second is first
    assert scoring._parse_tag_tokens_cached.cache_info().hits >= 1


def test_late_interaction_exact_parity_including_ties() -> None:
    rng = random.Random(202)
    vocab = [
        "redis", "cache", "caching", "cached", "latency", "postgres", "sqlite",
        "vector", "hnsw", "index", "query", "planner", "ab", "x", "migration",
        "tenant", "isolation", "reranker", "colbert", "telemetry", "buffer",
    ]
    for _ in range(80):
        q = " ".join(rng.choices(vocab, k=rng.randint(1, 25)))
        d = " ".join(rng.choices(vocab, k=rng.randint(1, 35)))
        q_ngs = _precompute_query_ngrams(q)
        c_toks = _tokenize_for_ce(d)
        c_ngs = [
            {t[i : i + 3] for i in range(len(t) - 2)} if len(t) >= 3 else set()
            for t in c_toks
        ]
        ref_s, ref_d = _reference_late_interaction_batch(q_ngs, c_toks, c_ngs)
        got_s, got_d = _late_interaction_score_batch(q_ngs, c_toks, c_ngs)
        li_s, li_d = _late_interaction_score(q, d)
        assert math.isclose(got_s, ref_s, rel_tol=0.0, abs_tol=1e-12)
        assert math.isclose(got_d, ref_d, rel_tol=0.0, abs_tol=1e-12)
        assert math.isclose(li_s, ref_s, rel_tol=0.0, abs_tol=1e-12)
        assert math.isclose(li_d, ref_d, rel_tol=0.0, abs_tol=1e-12)

    # Explicit tie-breaking check: identical tokens at ci=0 and ci=2 for qi=1
    q_ngs = _precompute_query_ngrams("aa alpha")
    c_toks = ["alpha", "beta", "alpha"]
    c_ngs = [{t[i : i + 3] for i in range(len(t) - 2)} for t in c_toks]
    assert _late_interaction_score_batch(q_ngs, c_toks, c_ngs) == _reference_late_interaction_batch(
        q_ngs, c_toks, c_ngs
    )
    # Disjoint / short-token edge cases
    assert _late_interaction_score_batch([], c_toks, c_ngs) == (0.0, 3.0)
    assert _late_interaction_score_batch([{"xyz"}], ["ab", "cd"], [set(), set()]) == (0.0, 2.0)
    assert _late_interaction_score_batch([set()], ["alpha"], [{"alp", "lph", "pha"}]) == (0.0, 1.0)


def test_phase_ten_kg_boost_deterministic_and_stops_scanning() -> None:
    # Build 500 candidates; once 20 tokens are filled, tail rows must not be regex-scanned.
    cands = [
        (f"lessons/alpha-topic-{i}", f"CustomEntity{i} UniqueToken{i} BetaWorker{i} GammaNode{i} " * 20)
        for i in range(500)
    ]
    seen_1, toks_1 = kg_traversal._extract_kg_boost_tokens(cands, "redis caching")
    seen_2, toks_2 = kg_traversal._extract_kg_boost_tokens(cands, "redis caching")
    assert toks_1 == toks_2
    assert len(toks_1) == kg_traversal._KG_BOOST_TOKEN_BUDGET
    assert toks_1[:2] == ["redis", "caching"]
    assert len(seen_1) == 500
    assert seen_1 == seen_2

    # Verify tail content regex scanning stops early once budget is filled
    scan_calls = 0
    real_finditer = kg_traversal._PROPER_NOUN_RE.finditer

    class _CountingPattern:
        def finditer(self, text):
            nonlocal scan_calls
            scan_calls += 1
            return real_finditer(text)

    with patch.object(kg_traversal, "_PROPER_NOUN_RE", _CountingPattern()):
        seen_3, toks_3 = kg_traversal._extract_kg_boost_tokens(cands, "redis caching")
    assert toks_3 == toks_1
    assert len(seen_3) == 500
    assert scan_calls < 20  # instead of 500 full scans


def _seed_tenant_fts_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE memories (
            id TEXT PRIMARY KEY,
            content TEXT,
            source_file TEXT,
            tags TEXT,
            created_at TEXT,
            observed_at TEXT,
            deleted_at TEXT,
            fitness_score REAL,
            importance INTEGER,
            pinned INTEGER,
            last_accessed TEXT,
            metadata TEXT,
            access_count INTEGER,
            score REAL,
            tenant_id TEXT DEFAULT 'default'
        )
        """
    )
    conn.execute("CREATE VIRTUAL TABLE memories_fts USING fts5(id UNINDEXED, content)")
    rows = [
        ("m-def", "cobalt zephyr architecture note", "default", '{"project": "p1"}'),
        ("m-a", "cobalt zephyr tenant alpha private", "tenant_a", '{"project": "p1"}'),
        ("m-b", "cobalt zephyr tenant bravo private", "tenant_b", '{"project": "p1"}'),
    ]
    for mid, content, tid, meta in rows:
        conn.execute(
            "INSERT INTO memories (id, content, source_file, tags, created_at, observed_at, metadata, tenant_id) "
            "VALUES (?, ?, 'a.md', '[]', '2026-01-01', '2026-01-01', ?, ?)",
            (mid, content, meta, tid),
        )
        rowid = conn.execute("SELECT rowid FROM memories WHERE id = ?", (mid,)).fetchone()[0]
        conn.execute("INSERT INTO memories_fts (rowid, id, content) VALUES (?, ?, ?)", (rowid, mid, content))
    conn.commit()
    _setup_tenant_view(conn, "tenant_a")
    return conn


def test_fts_rowid_join_tenant_isolation_kill_switch_and_query_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = _seed_tenant_fts_db(tmp_path / "fts_iso.db")
    try:
        set_include_global(False)
        monkeypatch.setenv("MEMORY_SEARCH_ROWID_JOIN", "1")
        strict_on = retrieve._fts_search(
            conn, "cobalt", limit=10, has_fitness=True, tenant_id="tenant_a", include_global=False
        )
        assert [r[0] for r in strict_on] == ["m-a"]

        set_include_global(True)
        global_on = retrieve._fts_search(
            conn, "cobalt", limit=10, has_fitness=True, tenant_id="tenant_a", include_global=True
        )
        assert {r[0] for r in global_on} == {"m-a", "m-def"}

        # Kill-switch restores tenant_memories join with identical results
        monkeypatch.setenv("MEMORY_SEARCH_ROWID_JOIN", "0")
        set_include_global(False)
        strict_off = retrieve._fts_search(
            conn, "cobalt", limit=10, has_fitness=True, tenant_id="tenant_a", include_global=False
        )
        set_include_global(True)
        global_off = retrieve._fts_search(
            conn, "cobalt", limit=10, has_fitness=True, tenant_id="tenant_a", include_global=True
        )
        assert [r[0] for r in strict_off] == [r[0] for r in strict_on]
        assert {r[0] for r in global_off} == {r[0] for r in global_on}

        # Verify SQLite uses INTEGER PRIMARY KEY rowid seek
        plan = conn.execute(
            "EXPLAIN QUERY PLAN SELECT m.id FROM memories_fts fts "
            "JOIN memories m ON m.rowid = fts.rowid AND m.id = fts.id "
            "WHERE memories_fts MATCH 'cobalt' AND m.deleted_at IS NULL AND m.tenant_id = 'tenant_a'"
        ).fetchall()
        plan_text = " ".join(str(r[-1]) for r in plan)
        assert "INTEGER PRIMARY KEY" in plan_text or "rowid=?" in plan_text

        # Even if FTS rowid drifts, m.id = fts.id prevents cross-tenant leakage
        conn.execute("DELETE FROM memories_fts WHERE rowid = 2")
        conn.execute("INSERT INTO memories_fts (rowid, id, content) VALUES (2, 'm-b', 'driftprobe')")
        conn.commit()
        monkeypatch.setenv("MEMORY_SEARCH_ROWID_JOIN", "1")
        leaked = retrieve._fts_search(
            conn, "driftprobe", limit=10, has_fitness=True, tenant_id="tenant_a", include_global=False
        )
        assert leaked == []
    finally:
        set_include_global(False)
        conn.close()


def test_enrichment_centrality_filter_immutable_cache_and_pool_skip(tmp_path: Path) -> None:
    from eval._fixtures import bootstrap_temp_db_clean
    from infra._lazy_imports import connection_pool

    enrichment.clear_enrichment_caches()
    db_path = tmp_path / "enrich.db"
    bootstrap_temp_db_clean(db_path)
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "INSERT INTO memories (id, content, source_file, category, tags, created_at, updated_at, observed_at, metadata, deleted_at, tenant_id) "
        "VALUES ('concepts/c1', 'concept one', 'concepts/c1.md', 'concepts', '[]', datetime('now'), datetime('now'), datetime('now'), ?, NULL, 'default')",
        (json.dumps({"entities": [1, 2]}),),
    )
    conn.executemany(
        "INSERT INTO kg_entities (id, name, entity_type, betweenness, tenant_id) VALUES (?, ?, 'concept', ?, 'default')",
        [(1, "ent_one", 0.75), (2, "ent_two", 0.0), (3, "ent_three", None), (4, "ent_four", 0.25)],
    )
    conn.commit()
    conn.close()

    try:
        set_include_global(True)
        # Only positive betweenness rows (1 and 4) are loaded; 0.0 and NULL excluded
        cent_ro, max_val = enrichment._load_centrality_map_ro_with_max(db_path, tenant_id="default")
        assert isinstance(cent_ro, MappingProxyType)
        assert dict(cent_ro) == {1: 0.75, 4: 0.25}
        assert max_val == 0.75

        concept_ro, concept_sig = enrichment._load_concept_map_ro_with_sig(db_path, tenant_id="default")
        assert isinstance(concept_ro, MappingProxyType)
        assert isinstance(concept_ro["concepts/c1"], frozenset)
        assert concept_sig == enrichment._compute_concept_map_sig(concept_ro)

        # Warm hit with explicit tenant_id skips connection_pool.get completely
        with patch.object(connection_pool, "get", side_effect=AssertionError("pool must not be hit")):
            cent_ro2, max_val2 = enrichment._load_centrality_map_ro_with_max(db_path, tenant_id="default")
            concept_ro2, concept_sig2 = enrichment._load_concept_map_ro_with_sig(db_path, tenant_id="default")
        assert cent_ro2 is cent_ro
        assert max_val2 == max_val
        assert concept_ro2 is concept_ro
        assert concept_sig2 == concept_sig

        # Public wrappers still return mutable copies that cannot corrupt cached entry
        pub_c = enrichment._load_concept_map(db_path, tenant_id="default")
        pub_c["concepts/c1"].add(999)
        assert 999 not in concept_ro["concepts/c1"]
        pub_cent = enrichment._load_centrality_map(db_path, tenant_id="default")
        pub_cent[1] = 999.0
        assert cent_ro[1] == 0.75

        # External write invalidates immediately
        w = sqlite3.connect(str(db_path))
        w.execute(
            "INSERT INTO kg_entities (id, name, entity_type, betweenness, tenant_id) "
            "VALUES (5, 'ent_five', 'concept', 1.5, 'default')"
        )
        w.commit()
        w.close()
        cent_ro3, max_val3 = enrichment._load_centrality_map_ro_with_max(db_path, tenant_id="default")
        assert cent_ro3[5] == 1.5
        assert max_val3 == 1.5
    finally:
        set_include_global(False)
        enrichment.clear_enrichment_caches()
        connection_pool.clear()


def test_telemetry_resolve_path_and_inode_memo_and_single_call_enqueue(tmp_path: Path) -> None:
    telemetry.clear_path_inode_cache()
    db_path = tmp_path / "tel.db"
    db_path.write_bytes(b"")

    with patch.object(telemetry.os, "stat", wraps=telemetry.os.stat) as mock_stat:
        r1 = telemetry._resolve_path_and_inode(db_path)
        calls_first = mock_stat.call_count
        for _ in range(49):
            r_next = telemetry._resolve_path_and_inode(db_path)
            assert r_next == r1
        # Zero additional stat syscalls across all 49 warm calls
        assert mock_stat.call_count == calls_first
        assert calls_first <= 2

    # _record_search_telemetry resolves once across many result items
    telemetry.clear_path_inode_cache()
    items = [{"id": f"m{i}"} for i in range(15)]
    with patch.object(
        telemetry, "_resolve_path_and_inode", wraps=telemetry._resolve_path_and_inode
    ) as mock_res:
        with patch.object(telemetry, "_enqueue") as mock_enq:
            telemetry._record_search_telemetry(
                db=None,
                query_id="q1",
                result_items=items,
                ctr_weights=None,
                db_path=db_path,
                tenant_id="default",
            )
        assert mock_res.call_count == 1
        assert mock_enq.call_count == 45
