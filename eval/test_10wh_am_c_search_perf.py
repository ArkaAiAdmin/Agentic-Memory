"""Unit tests for 10WH PR AM-C search & embedding pipeline optimizations."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from unittest.mock import patch

from infra import embedding_search as es_mod
from infra import reranker as reranker_mod
from infra.db import set_include_global
from search import enrichment, scoring
from search.answer_rerank import answer_rerank
from search.phases.fusion import _search_chunks_enhanced
from search.phases.retrieve import _fts_search, _search_kg_facts
from search.query_parser import (
    _build_and_fts_query,
    _top_recent_source_files,
    _top_recent_tags,
    clear_query_parser_caches,
)


def test_build_and_fts_query_gates_phrases_and_boolean_ops() -> None:
    assert _build_and_fts_query("redis caching latency spike") == (
        "redis AND caching AND latency AND spike"
    )
    assert _build_and_fts_query("the redis and cache") == "redis AND cache"
    # Single content term -> None
    assert _build_and_fts_query("redis") is None
    assert _build_and_fts_query("the and of") is None
    # Quoted phrase -> None
    assert _build_and_fts_query('"redis caching" latency') is None
    # Explicit boolean operators -> None
    assert _build_and_fts_query("redis OR memcached") is None
    assert _build_and_fts_query("redis NOT cluster") is None
    assert _build_and_fts_query("redis NEAR cache") is None
    assert _build_and_fts_query("redis -cluster") is None


def test_and_first_fts_search_skips_or_when_satisfied_and_falls_back(tmp_path: Path) -> None:
    db_path = tmp_path / "fts.db"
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
        ("m1", "redis caching latency spike doc one", "default"),
        ("m2", "redis caching latency spike doc two", "default"),
        ("m3", "redis caching latency spike doc three", "tenant_a"),
        ("m4", "only redis here", "default"),
    ]
    for mid, content, tid in rows:
        conn.execute(
            "INSERT INTO memories (id, content, source_file, tags, created_at, observed_at, tenant_id) "
            "VALUES (?, ?, 'notes/a.md', '[]', '2026-01-01', '2026-01-01', ?)",
            (mid, content, tid),
        )
        conn.execute("INSERT INTO memories_fts (id, content) VALUES (?, ?)", (mid, content))
    conn.commit()

    # AND probe satisfies min_and_hits=2 with include_global=True -> m1, m2, m3 returned
    got = _fts_search(
        conn,
        "redis OR caching OR latency OR spike",
        limit=2,
        has_fitness=True,
        tenant_id="tenant_a",
        include_global=True,
        and_fts_query="redis AND caching AND latency AND spike",
        min_and_hits=2,
    )
    got_ids = [r[0] for r in got]
    assert {"m1", "m2", "m3"}.issubset(set(got_ids))
    assert "m4" not in got_ids  # OR fallback was skipped

    # Rule 5: include_global=False only returns tenant_a rows, triggering OR fallback when min_and_hits=2
    got_scoped = _fts_search(
        conn,
        "redis OR caching OR latency OR spike",
        limit=2,
        has_fitness=True,
        tenant_id="tenant_a",
        include_global=False,
        and_fts_query="redis AND caching AND latency AND spike",
        min_and_hits=2,
    )
    assert all(r[0] == "m3" for r in got_scoped)

    # AND probe short of threshold -> falls back to OR and keeps AND hits first without duplicates
    got_fb = _fts_search(
        conn,
        "redis OR only",
        limit=2,
        has_fitness=True,
        tenant_id="default",
        include_global=True,
        and_fts_query="redis AND caching AND latency AND spike",
        min_and_hits=4,
    )
    fb_ids = [r[0] for r in got_fb]
    assert fb_ids[0] in ("m1", "m2")
    assert "m4" in fb_ids
    assert len(fb_ids) == len(set(fb_ids))
    conn.close()


def test_and_first_chunks_and_kg_facts(tmp_path: Path) -> None:
    db_path = tmp_path / "chunks_kg.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE memory_chunks (id INTEGER PRIMARY KEY, parent_id TEXT, chunk_idx INTEGER, "
        "content TEXT, start_offset INTEGER, end_offset INTEGER, tenant_id TEXT DEFAULT 'default')"
    )
    conn.execute(
        "CREATE VIRTUAL TABLE memory_chunks_fts USING fts5(content, content='memory_chunks', content_rowid='id')"
    )
    conn.execute(
        "INSERT INTO memory_chunks VALUES (1, 'p1', 0, 'redis eviction cache latency', 0, 28, 'default')"
    )
    conn.execute(
        "INSERT INTO memory_chunks VALUES (2, 'p2', 0, 'redis only', 0, 10, 'default')"
    )
    conn.execute("INSERT INTO memory_chunks_fts (rowid, content) VALUES (1, 'redis eviction cache latency')")
    conn.execute("INSERT INTO memory_chunks_fts (rowid, content) VALUES (2, 'redis only')")

    conn.execute(
        "CREATE TABLE kg_facts (id INTEGER PRIMARY KEY, subject TEXT, predicate TEXT, object TEXT, "
        "confidence REAL, mention_count INTEGER, first_seen TEXT, last_seen TEXT, event_time TEXT, "
        "event_time_granularity TEXT, contradiction_score REAL, belief_status TEXT, epistemic_source TEXT, "
        "fact_type TEXT, invalid_at TEXT, superseded_by INTEGER, tenant_id TEXT DEFAULT 'default')"
    )
    conn.execute(
        "CREATE VIRTUAL TABLE kg_facts_fts USING fts5(subject, predicate, object, content='kg_facts', content_rowid='id')"
    )
    conn.execute(
        "INSERT INTO kg_facts (id, subject, predicate, object, confidence, tenant_id) "
        "VALUES (1, 'redis', 'has', 'eviction cache', 0.9, 'default')"
    )
    conn.execute(
        "INSERT INTO kg_facts (id, subject, predicate, object, confidence, tenant_id) "
        "VALUES (2, 'redis', 'uses', 'tcp', 0.8, 'default')"
    )
    conn.execute("INSERT INTO kg_facts_fts (rowid, subject, predicate, object) VALUES (1, 'redis', 'has', 'eviction cache')")
    conn.execute("INSERT INTO kg_facts_fts (rowid, subject, predicate, object) VALUES (2, 'redis', 'uses', 'tcp')")
    conn.commit()

    # Chunk AND hit satisfies limit=1 -> p2 not pulled in
    chk = _search_chunks_enhanced(
        conn,
        "redis OR only",
        limit=1,
        and_fts_query="redis AND eviction AND cache",
    )
    assert [r[0] for r in chk] == ["p1"]

    # Chunk AND short of limit=2 -> falls back and merges deduped
    chk_fb = _search_chunks_enhanced(
        conn,
        "redis OR only",
        limit=2,
        and_fts_query="redis AND eviction AND cache",
    )
    assert [r[0] for r in chk_fb] == ["p1", "p2"]

    # KG AND hit satisfies limit=1 -> fact 2 not pulled in
    kg = _search_kg_facts(
        conn,
        "redis OR tcp",
        limit=1,
        include_invalid=False,
        and_fts_query="redis AND eviction AND cache",
    )
    assert [r["id"] for r in kg] == [1]

    # KG AND short of limit=2 -> falls back and merges deduped
    kg_fb = _search_kg_facts(
        conn,
        "redis OR tcp",
        limit=2,
        include_invalid=False,
        and_fts_query="redis AND eviction AND cache",
    )
    assert [r["id"] for r in kg_fb] == [1, 2]
    conn.close()


def test_chunks_full_scan_short_circuits_empty_table(tmp_path: Path) -> None:
    db_path = tmp_path / "empty_chunk_emb.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE memory_chunk_embeddings (chunk_id INTEGER, parent_id TEXT, embedding BLOB)")
    conn.commit()
    es = es_mod.EmbeddingSearch()
    with patch.object(es, "_ensure_model", side_effect=AssertionError("must not load model")):
        assert es._search_chunks_full_scan(conn, "redis", 5) == []
    conn.close()


def test_unindexed_cache_invalidates_on_same_and_cross_connection_write(tmp_path: Path) -> None:
    es_mod.clear_unindexed_check_cache()
    db_path = tmp_path / "unidx.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE memories (id TEXT PRIMARY KEY, deleted_at TEXT)")
    conn.execute("CREATE TABLE memory_vec_keys (key INTEGER PRIMARY KEY, memory_id TEXT UNIQUE)")
    conn.execute("INSERT INTO memories VALUES ('m1', NULL)")
    conn.execute("INSERT INTO memory_vec_keys VALUES (1, 'm1')")
    conn.commit()

    meta = {"built_at": 1.0, "blob_len": 100, "n_vectors": 1}
    assert es_mod._has_unindexed_memories(conn, meta, db_path=db_path) is False
    # Cached clean hit
    assert es_mod._has_unindexed_memories(conn, meta, db_path=db_path) is False

    # Cross-connection write invalidates via PRAGMA data_version
    writer = sqlite3.connect(str(db_path))
    writer.execute("INSERT INTO memories VALUES ('m2', NULL)")
    writer.commit()
    writer.close()
    assert es_mod._has_unindexed_memories(conn, meta, db_path=db_path) is True

    # Index m2 on same connection -> total_changes invalidates back to False
    conn.execute("INSERT INTO memory_vec_keys VALUES (2, 'm2')")
    conn.commit()
    assert es_mod._has_unindexed_memories(conn, meta, db_path=db_path) is False
    conn.close()


def test_scoring_hoist_answer_rerank_cap_and_reranker_memoize() -> None:
    # Hoisted td_config makes zero _sp_lazy calls
    with patch.object(scoring, "_sp_lazy", side_effect=AssertionError("must not call _sp_lazy")):
        val = scoring._temporal_decay_factor(
            "2026-01-01T00:00:00Z",
            now_ts=1767225600.0,
            td_config=("exponential", False, 30.0, 180.0),
        )
        assert 0.0 < val <= 1.0

    # answer_rerank caps scoring pool and keeps tail rows untouched
    candidates = [
        (f"m{i}", f"redis caching note {i}", "a.md", "[]", "2026-01-01", -1.0, 0.5, 3, False, None, "{}")
        for i in range(10)
    ]
    out = answer_rerank(None, "redis caching", candidates, max_candidates=3)
    assert len(out) == 10
    assert [r[0] for r in out[3:]] == [f"m{i}" for i in range(3, 10)]
    assert all(r[6] == 0.5 for r in out[3:])

    # reranker memoizes missing transformers across repeated load attempts
    reranker_mod.reset_reranker_for_tests()
    rr = reranker_mod.Reranker()
    real_import = __import__

    def fake_import(name, *args, **kwargs):
        if name == "transformers":
            raise ModuleNotFoundError("No module named 'transformers'", name="transformers")
        return real_import(name, *args, **kwargs)

    with (
        patch.object(rr, "_resolve_device", return_value="cpu"),
        patch("builtins.__import__", side_effect=fake_import),
        patch.object(reranker_mod.logger, "info") as mock_info,
    ):
        assert rr.load() is False
        assert rr.load() is False
        assert reranker_mod._TRANSFORMERS_MISSING is True
        assert mock_info.call_count == 1
    reranker_mod.reset_reranker_for_tests()
    assert reranker_mod._TRANSFORMERS_MISSING is False


def test_concept_map_and_suggestion_caches_invalidate_on_write(tmp_path: Path) -> None:
    enrichment.clear_enrichment_caches()
    clear_query_parser_caches()
    db_path = tmp_path / "cache.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT, source_file TEXT, tags TEXT, "
        "category TEXT, observed_at TEXT, metadata TEXT, deleted_at TEXT, tenant_id TEXT DEFAULT 'default')"
    )
    conn.execute(
        "INSERT INTO memories VALUES ('c1', 'concept 1', 'concepts/c1.md', '[\"alpha\"]', "
        "'concepts', '2026-01-01', ?, NULL, 'default')",
        (json.dumps({"entities": [1, 2]}),),
    )
    conn.execute(
        "CREATE VIEW IF NOT EXISTS tenant_memories AS SELECT * FROM memories"
    )
    conn.commit()
    conn.close()

    try:
        cm1 = enrichment._load_concept_map(db_path)
        assert cm1 == {"c1": {1, 2}}
        # Mutating caller copy must not corrupt cached map
        cm1["c1"].add(999)
        cm1["injected"] = {42}
        cm2 = enrichment._load_concept_map(db_path)
        assert cm2 == {"c1": {1, 2}}

        set_include_global(True)
        sf1 = _top_recent_source_files(db_path, limit=5)
        t1 = _top_recent_tags(db_path, limit=5)
        assert sf1[0]["source_file"] == "concepts/c1.md"
        assert t1[0]["tag"] == '["alpha"]'
        # Mutating returned inner dict must not corrupt suggestion cache
        sf1[0]["source_file"] = "CORRUPTED"
        t1[0]["tag"] = "CORRUPTED"
        assert _top_recent_source_files(db_path, limit=5)[0]["source_file"] == "concepts/c1.md"
        assert _top_recent_tags(db_path, limit=5)[0]["tag"] == '["alpha"]'

        # External write invalidates both caches immediately
        w = sqlite3.connect(str(db_path))
        w.execute(
            "INSERT INTO memories (id, content, source_file, tags, category, observed_at, metadata, deleted_at, tenant_id) "
            "VALUES ('c2', 'concept 2', 'concepts/c2.md', '[\"beta\"]', "
            "'concepts', '2026-02-01', ?, NULL, 'default')",
            (json.dumps({"entities": [3]}),),
        )
        w.commit()
        w.close()

        cm3 = enrichment._load_concept_map(db_path)
        assert "c2" in cm3
        sf2 = _top_recent_source_files(db_path, limit=5)
        t2 = _top_recent_tags(db_path, limit=5)
        assert sf2[0]["source_file"] == "concepts/c2.md"
        assert t2[0]["tag"] == '["beta"]'
    finally:
        set_include_global(False)
        enrichment.clear_enrichment_caches()
        clear_query_parser_caches()


def test_r2_proxy_and_rollback_bypass_caches(tmp_path: Path) -> None:
    """Finding #1: ProxyConnection (no total_changes) and open txns bypass caches."""
    from infra.db_cache_guard import db_cache_guard_signature

    es_mod.clear_unindexed_check_cache()
    db_path = tmp_path / "proxy_txn.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE memories (id TEXT PRIMARY KEY, deleted_at TEXT)")
    conn.execute("CREATE TABLE memory_vec_keys (key INTEGER PRIMARY KEY, memory_id TEXT UNIQUE)")
    conn.execute("INSERT INTO memories VALUES ('m1', NULL)")
    conn.execute("INSERT INTO memory_vec_keys VALUES (1, 'm1')")
    conn.commit()

    meta = {"built_at": 1.0, "blob_len": 100, "n_vectors": 1}
    assert es_mod._has_unindexed_memories(conn, meta, db_path=db_path) is False

    # Open transaction: uncommitted unindexed row must be seen and never cached
    conn.execute("BEGIN")
    assert db_cache_guard_signature(conn, db_path) is None
    conn.execute("INSERT INTO memories VALUES ('m_uncommitted', NULL)")
    assert es_mod._has_unindexed_memories(conn, meta, db_path=db_path) is True
    conn.execute("ROLLBACK")
    assert es_mod._has_unindexed_memories(conn, meta, db_path=db_path) is False

    # Proxy-like handle without total_changes must bypass cache
    class _FakeProxy:
        in_transaction = False

        def execute(self, sql, params=()):
            return conn.execute(sql, params)

    fake_proxy = _FakeProxy()
    assert db_cache_guard_signature(fake_proxy, db_path) is None
    w = sqlite3.connect(str(db_path))
    w.execute("INSERT INTO memories VALUES ('m2', NULL)")
    w.commit()
    w.close()
    assert es_mod._has_unindexed_memories(fake_proxy, meta, db_path=db_path) is True
    conn.close()
    es_mod.clear_unindexed_check_cache()


def test_r2_reopened_connection_invalidates_after_external_write(tmp_path: Path) -> None:
    """Finding #2: Reopened connections (even at reused id(conn)) see external writes."""
    es_mod.clear_unindexed_check_cache()
    db_path = tmp_path / "reopen.db"
    c1 = sqlite3.connect(str(db_path))
    c1.execute("CREATE TABLE memories (id TEXT PRIMARY KEY, deleted_at TEXT)")
    c1.execute("CREATE TABLE memory_vec_keys (key INTEGER PRIMARY KEY, memory_id TEXT UNIQUE)")
    c1.execute("INSERT INTO memories VALUES ('m1', NULL)")
    c1.execute("INSERT INTO memory_vec_keys VALUES (1, 'm1')")
    c1.commit()

    meta = {"built_at": 1.0, "blob_len": 100, "n_vectors": 1}
    assert es_mod._has_unindexed_memories(c1, meta, db_path=db_path) is False
    c1.close()

    w = sqlite3.connect(str(db_path))
    w.execute("INSERT INTO memories VALUES ('m2', NULL)")
    w.commit()
    w.close()

    c2 = sqlite3.connect(str(db_path))
    try:
        assert es_mod._has_unindexed_memories(c2, meta, db_path=db_path) is True
    finally:
        c2.close()
        es_mod.clear_unindexed_check_cache()


def test_r2_answer_rerank_no_tail_leapfrog_in_orchestrator(tmp_path: Path) -> None:
    """Finding #3: _rerank_results truncates to _ar_cap so tail rows cannot leapfrog."""
    from search import orchestrator

    db_path = tmp_path / "ar.db"
    conn = sqlite3.connect(str(db_path))
    # 60 rows: head (0..49) have higher initial score than tail (50..59)
    rows = [
        (
            f"m{i}",
            f"redis cache note {i}",
            "notes/a.md",
            "[]",
            "2026-01-01T00:00:00",
            -1.0 - (60 - i) * 0.01,
            0.9,
            3,
            False,
            None,
            "{}",
            0,
            None,
        )
        for i in range(60)
    ]

    def _low_score_ar(db, query, candidates, **kwargs):
        out = []
        for item in candidates:
            lst = list(item)
            lst[6] = 0.01  # drastically lower than untouched tail scores
            out.append(tuple(lst))
        return out

    try:
        with (
            patch("search.answer_rerank.answer_rerank", side_effect=_low_score_ar),
            patch("search.enrichment.compute_display_scores", return_value={}),
            patch.object(orchestrator, "_apply_single_ce_rerank", side_effect=lambda q, s, **kw: s),
            patch.object(orchestrator, "_apply_late_interaction_rerank", side_effect=lambda q, s, **kw: s),
            patch.object(orchestrator, "compute_channel_weights", return_value=None),
        ):
            ranked, _ = orchestrator._rerank_results(
                db=conn,
                results=rows,
                query="redis cache",
                db_path=db_path,
                has_fitness=True,
                rerank=True,
                boost_pinned=False,
                recency_weight=0.0,
                limit=5,
                deep_rerank=False,
            )
        ranked_ids = {r[0] for r in ranked}
        tail_ids = {f"m{i}" for i in range(50, 60)}
        assert ranked_ids.isdisjoint(tail_ids)
        assert len(ranked) == 5
    finally:
        conn.close()


def test_r2_recency_order_and_bm25_scale_consistency(tmp_path: Path) -> None:
    """Finding #4: recency_order disables AND-first; OR fallback uses or_rows rank."""
    db_path = tmp_path / "recency.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT, source_file TEXT, tags TEXT, "
        "created_at TEXT, observed_at TEXT, deleted_at TEXT, fitness_score REAL, importance INTEGER, "
        "pinned INTEGER, last_accessed TEXT, metadata TEXT, access_count INTEGER, score REAL, "
        "tenant_id TEXT DEFAULT 'default')"
    )
    conn.execute("CREATE VIRTUAL TABLE memories_fts USING fts5(id UNINDEXED, content)")
    rows = [
        ("old_all", "redis caching latency spike", "2025-01-01T00:00:00"),
        ("new_partial", "redis updated config today", "2026-06-01T00:00:00"),
    ]
    for mid, content, obs in rows:
        conn.execute(
            "INSERT INTO memories (id, content, source_file, tags, created_at, observed_at, tenant_id) "
            "VALUES (?, ?, 'a.md', '[]', ?, ?, 'default')",
            (mid, content, obs, obs),
        )
        conn.execute("INSERT INTO memories_fts (id, content) VALUES (?, ?)", (mid, content))
    conn.commit()

    got = _fts_search(
        conn,
        "redis OR caching OR latency OR spike",
        limit=2,
        has_fitness=True,
        recency_order=True,
        and_fts_query="redis AND caching AND latency AND spike",
        min_and_hits=1,
    )
    assert [r[0] for r in got] == ["new_partial", "old_all"]

    # On OR fallback, fts.rank for AND-matched rows must come from or_rows, not and_fts_query
    or_only = _fts_search(
        conn,
        "redis OR caching OR latency OR spike",
        limit=5,
        has_fitness=True,
        recency_order=False,
        and_fts_query=None,
    )
    or_rank_map = {r[0]: r[5] for r in or_only}
    fb = _fts_search(
        conn,
        "redis OR caching OR latency OR spike",
        limit=5,
        has_fitness=True,
        recency_order=False,
        and_fts_query="redis AND caching AND latency AND spike",
        min_and_hits=5,
    )
    for r in fb:
        assert r[5] == or_rank_map[r[0]]
    conn.close()


def test_r2_build_and_fts_query_syntax_chars_and_quoting() -> None:
    """Finding #5: Bail on FTS5 syntax chars and phrase-quote non-word tokens."""
    assert _build_and_fts_query("content:redis cache") is None
    assert _build_and_fts_query("auth* token*") is None
    assert _build_and_fts_query("redis^2 cache") is None
    assert _build_and_fts_query("(redis cache)") is None
    assert _build_and_fts_query("(-cluster redis)") is None
    assert _build_and_fts_query("foo[0] bar") is None
    assert _build_and_fts_query("foo.bar user@host") == '"foo.bar" AND "user@host"'
    assert _build_and_fts_query("issue#123 latency") == '"issue#123" AND latency'


def test_r2_memory_db_and_cross_tenant_cache_isolation(tmp_path: Path) -> None:
    """Finding #7: :memory: is uncached and tenant/include_global isolate caches."""
    from infra.db import _setup_tenant_view
    from infra.db_cache_guard import db_cache_guard_signature

    enrichment.clear_enrichment_caches()
    clear_query_parser_caches()
    mem_conn = sqlite3.connect(":memory:")
    assert db_cache_guard_signature(mem_conn, ":memory:") is None
    mem_conn.close()

    db_path = tmp_path / "tenants.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT, source_file TEXT, tags TEXT, "
        "category TEXT, observed_at TEXT, metadata TEXT, deleted_at TEXT, tenant_id TEXT DEFAULT 'default')"
    )
    conn.execute(
        "INSERT INTO memories VALUES ('g1', 'global', 'g.md', '[\"global\"]', 'concepts', "
        "'2026-01-01', ?, NULL, 'default')",
        (json.dumps({"entities": [1]}),),
    )
    conn.execute(
        "INSERT INTO memories VALUES ('a1', 'tenant a', 'a.md', '[\"ta\"]', 'concepts', "
        "'2026-02-01', ?, NULL, 'tenant_a')",
        (json.dumps({"entities": [2]}),),
    )
    _setup_tenant_view(conn, "tenant_a")
    conn.commit()
    conn.close()

    try:
        set_include_global(False)
        sf_local = _top_recent_source_files(db_path, limit=5, tenant_id="tenant_a")
        assert [r["source_file"] for r in sf_local] == ["a.md"]

        set_include_global(True)
        sf_global = _top_recent_source_files(db_path, limit=5, tenant_id="tenant_a")
        assert {r["source_file"] for r in sf_global} == {"a.md", "g.md"}
    finally:
        set_include_global(False)
        enrichment.clear_enrichment_caches()
        clear_query_parser_caches()


def test_r2_reranker_submodule_error_does_not_trip_missing_flag() -> None:
    """Finding #8: Submodule ImportError inside from_pretrained does not block BGE fallback."""
    reranker_mod.reset_reranker_for_tests()
    rr = reranker_mod.Reranker()

    class _FakeTokenizer:
        @staticmethod
        def from_pretrained(*args, **kwargs):
            raise ModuleNotFoundError("No module named 'transformers.models.qwen3'", name="transformers.models.qwen3")

    class _FakeCausal:
        @staticmethod
        def from_pretrained(*args, **kwargs):
            return None

    class _FakeSeqCls:
        @staticmethod
        def from_pretrained(*args, **kwargs):
            return None

    import types

    fake_tf = types.SimpleNamespace(
        AutoTokenizer=_FakeTokenizer,
        AutoModelForCausalLM=_FakeCausal,
        AutoModelForSequenceClassification=_FakeSeqCls,
    )
    with (
        patch.dict("sys.modules", {"transformers": fake_tf}),
        patch.object(rr, "_resolve_device", return_value="cpu"),
        patch.object(rr, "_load_bge", return_value=False) as mock_bge,
    ):
        assert rr.load() is False
        assert reranker_mod._TRANSFORMERS_MISSING is False
        assert mock_bge.call_count == 1
    reranker_mod.reset_reranker_for_tests()


def test_r2_load_vec_index_fast_path_dim_and_pre_read_guard(tmp_path: Path) -> None:
    """Finding #6: fast path checks dim/model_id and cold load captures guard pre-read."""
    db_path = tmp_path / "vec_guard.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE memory_vec_idx ("
        "id INTEGER PRIMARY KEY, n_vectors INTEGER, dim INTEGER, metric TEXT, "
        "quantization TEXT, connectivity INTEGER, expansion_add INTEGER, "
        "expansion_search INTEGER, index_blob BLOB, built_at REAL, model_id TEXT)"
    )
    conn.execute(
        "INSERT INTO memory_vec_idx VALUES (1, 1, 4, 'cos', 'f32', 16, 64, 32, ?, 1.0, 'model-a')",
        (b"1234",),
    )
    conn.commit()

    es = es_mod.EmbeddingSearch.__new__(es_mod.EmbeddingSearch)
    es._vec_index_cache = __import__("collections").OrderedDict()
    es._vec_index_cache_max = 8
    es._index_cache_lock = __import__("threading").RLock()
    es._vec_index_ver = __import__("collections").OrderedDict()
    es.model = type("_M", (), {"dim": 4, "model_id": "model-a"})()

    sentinel_idx = object()
    call_order: list[str] = []
    real_guard = __import__("infra.db_cache_guard", fromlist=["db_cache_guard_signature"]).db_cache_guard_signature

    def _spy_guard(db, path=None):
        call_order.append("guard")
        return real_guard(db, path)

    with (
        patch("infra.db_cache_guard.db_cache_guard_signature", side_effect=_spy_guard),
        patch("infra.vector_store.load_usearch_index_with_mmap", return_value=sentinel_idx),
    ):
        idx, meta = es._load_vec_index(db_path, conn)
        assert idx is sentinel_idx
        assert meta is not None and meta["dim"] == 4
        # Pre-read and post-read guards both captured during cold load
        assert len(call_order) == 2

        # Fast-path hit when dim & model_id match
        idx2, _ = es._load_vec_index(db_path, conn)
        assert idx2 is sentinel_idx

        # Dim mismatch on fast path must invalidate instead of returning stale index
        es.model.dim = 8
        idx3, meta3 = es._load_vec_index(db_path, conn)
        assert idx3 is None and meta3 is None
    conn.close()


def test_r2_search_via_index_backfills_and_filters_deleted_misses(tmp_path: Path) -> None:
    """Finding #9: miss fetch checks deleted_at/tenant and top_scored backfills from scored[limit:]."""
    import numpy as np

    db_path = tmp_path / "idx_backfill.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT, source_file TEXT, "
        "tags TEXT, deleted_at TEXT, tenant_id TEXT DEFAULT 'default')"
    )
    conn.execute("CREATE TABLE memory_vec_keys (key INTEGER PRIMARY KEY, memory_id TEXT UNIQUE)")
    conn.execute(
        "CREATE TABLE memory_embeddings (memory_id TEXT PRIMARY KEY, content_hash TEXT, "
        "embedding BLOB, model_revision TEXT, tenant_id TEXT DEFAULT 'default')"
    )
    conn.execute("INSERT INTO memories VALUES ('m1', 'first', 'a.md', '[]', NULL, 'default')")
    conn.execute("INSERT INTO memories VALUES ('m2', 'second', 'b.md', '[]', NULL, 'default')")
    conn.execute("INSERT INTO memories VALUES ('m3', 'deleted', 'c.md', '[]', '2026-01-01', 'default')")
    conn.execute("INSERT INTO memory_vec_keys VALUES (1, 'm1'), (2, 'm2'), (3, 'm3')")
    vec = np.array([1.0, 0.0], dtype=np.float32)
    for mid in ("m1", "m2", "m3"):
        conn.execute(
            "INSERT INTO memory_embeddings VALUES (?, 'h', ?, 'r1', 'default')",
            (mid, vec.tobytes()),
        )
    conn.commit()

    class _FakeMatches:
        keys = np.array([1, 2, 3])
        distances = np.array([0.1, 0.2, 0.3])

    class _FakeIdx:
        def __len__(self):
            return 3

        def search(self, q, count, **kwargs):
            return _FakeMatches()

    es = es_mod.EmbeddingSearch.__new__(es_mod.EmbeddingSearch)
    es.np = np
    es.model = type(
        "_M",
        (),
        {
            "dim": 2,
            "model_id": "m",
            "encode": lambda _self, texts: np.array([vec for _ in texts], dtype=np.float32),
        },
    )()
    es._should_use_embedding_daemon = lambda: False
    es._ensure_model = lambda: True
    es._save_embedding_batch = lambda *a, **k: None
    es._embed_query = lambda *a, **k: vec
    fake_meta = {"dim": 2, "n_vectors": 3, "built_at": 1.0, "blob_len": 1, "metric": "cos"}

    # Simulate m1 being deleted between initial candidate filter and final metadata fetch
    real_execute = conn.execute
    meta_query_seen = False

    class _ConnProxy:
        def execute(self, sql, params=()):
            nonlocal meta_query_seen
            if "SELECT id, source_file, tags, substr(content, 1, 200)" in sql and not meta_query_seen:
                meta_query_seen = True
                conn.execute("UPDATE memories SET deleted_at = '2026-02-01' WHERE id = 'm1'")
            return real_execute(sql, params)

    with patch.object(es_mod, "_has_unindexed_memories", return_value=False):
        out = es._search_via_index(
            _FakeIdx(),
            fake_meta,
            _ConnProxy(),
            "test query",
            limit=1,
            tenant_id="default",
            include_global=True,
            db_path=db_path,
        )
    assert [r["id"] for r in out] == ["m2"]
    conn.close()
