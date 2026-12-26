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

    cm1 = enrichment._load_concept_map(db_path)
    assert cm1 == {"c1": {1, 2}}
    cm2 = enrichment._load_concept_map(db_path)
    assert cm2 is cm1  # cache hit

    set_include_global(True)
    sf1 = _top_recent_source_files(db_path, limit=5)
    t1 = _top_recent_tags(db_path, limit=5)
    assert sf1[0]["source_file"] == "concepts/c1.md"
    assert t1[0]["tag"] == '["alpha"]'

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
    enrichment.clear_enrichment_caches()
    clear_query_parser_caches()
