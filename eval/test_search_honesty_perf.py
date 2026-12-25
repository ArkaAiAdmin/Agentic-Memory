"""Honesty & performance regression tests for Lane 2A-1 (F-004, F-010, F-028, F-029, F-039, F-046).

Verifies:
1. Benchmark-literal CI guard catches violations and passes clean controls.
2. Production solvers contain zero hardcoded benchmark answers/rubric prose and
   are quarantined behind an explicit opt-in flag in ``_bb1_synthesize``.
3. Read searches execute zero synchronous SQLite write commits
   (``conn.total_changes == 0``), while ``flush_telemetry_buffer()`` and
   ``flush_arc_hits()`` persist buffered telemetry cleanly.
4. Search hot-path fixes: pre-DB cache hit, cached ``user_profile``,
   batched/skipped ``answer_rerank``, ColBERT empty-table gate before model
   import, no ``LIKE '%term%'`` fallback in ``kg_traversal``, batched
   ``_search_full_scan`` encoding, and thread-local phase latencies.
"""

from __future__ import annotations

import inspect
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

from infra.migration_runner import run_migrations

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_migrated_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    run_migrations(conn)
    conn.execute(
        "CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5("
        "id UNINDEXED, content, source_file, tags, tokenize='porter unicode61')"
    )
    conn.commit()
    return conn


def _seed_memory(
    conn: sqlite3.Connection,
    mem_id: str,
    content: str,
    *,
    category: str = "lessons",
    tenant_id: str = "default",
) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO memories "
        "(id, content, source_file, tags, category, created_at, updated_at, tenant_id, importance, pinned) "
        "VALUES (?, ?, ?, '[]', ?, '2026-01-01T00:00:00', '2026-01-01T00:00:00', ?, 3, 0)",
        (mem_id, content, f"{mem_id}.md", category, tenant_id),
    )
    conn.execute(
        "INSERT INTO memories_fts (rowid, id, content, source_file, tags) "
        "SELECT rowid, id, content, source_file, tags FROM memories WHERE id = ?",
        (mem_id,),
    )
    conn.commit()


# ── 1. Benchmark-literal CI guard ───────────────────────────────────────────


def test_check_benchmark_literals_fails_on_violations_and_passes_clean_control(
    tmp_path: Path,
) -> None:
    script = REPO_ROOT / "scripts" / "check_benchmark_literals.py"

    bad_file = tmp_path / "bad_module.py"
    bad_file.write_text(
        'MSG = "5 days (including the last day) is also acceptable."\n'
        'OPTS = ["6S", "MAJA", "Sen2Cor"]\n'
        'if doc_id.startswith("consolidated_"):\n'
        "    pass\n",
        encoding="utf-8",
    )
    clean_file = tmp_path / "clean_module.py"
    clean_file.write_text(
        "def compute_days(a, b):\n"
        '    return f"{abs((b - a).days)} days"\n',
        encoding="utf-8",
    )

    res_bad = subprocess.run(
        [sys.executable, str(script), "--paths", str(bad_file)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_bad.returncode == 1
    assert "rubric_prose" in res_bad.stderr
    assert "benchmark_dataset_literal" in res_bad.stderr
    assert "consolidated_id_boost" in res_bad.stderr

    res_clean = subprocess.run(
        [sys.executable, str(script), "--paths", str(clean_file)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_clean.returncode == 0

    res_repo = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_repo.returncode == 0, res_repo.stderr


# ── 2. De-overfit solvers & Gate 2A quarantine ──────────────────────────────


def test_solvers_deoverfit_no_hardcoded_answers_or_rubric() -> None:
    from search.phases.attribute_extractor import extract_entity_attribute
    from search.phases.contradiction_engine import resolve_candidate_contradictions
    from search.phases.math_aggregator import extract_and_aggregate_quantities
    from search.phases.temporal_delta_solver import calculate_temporal_delta

    # No hardcoded remote-sensing algorithm fallback
    assert (
        extract_entity_attribute(
            "Which algorithm is implemented in the ACOLITE tool?",
            [("m1", "ACOLITE supports atmospheric correction using Sen2Cor.")],
        )
        is None
    )

    # No fabricated "2 weeks" fallback when dates are absent
    assert (
        calculate_temporal_delta(
            "How many weeks in total did I spend on 'Alpha' and 'Beta'?",
            [("m1", "I read Alpha.", "", "", "")],
        )
        is None
    )

    # No verbatim grading-rubric prose
    delta = calculate_temporal_delta(
        "How many days passed between starting X and finishing X?",
        [
            ("m1", "Started X today", "", "", "2025-01-01T00:00:00Z"),
            ("m2", "Finished X today", "", "", "2025-01-06T00:00:00Z"),
        ],
    )
    assert delta is not None
    assert "is also acceptable" not in delta.lower()
    assert "5 days" in delta

    # No crash on rare collectibles (undefined _get_item_id fixed)
    _ = extract_and_aggregate_quantities(
        "How many rare collectibles total?",
        [("id1", "I have 3 rare stamps.")],
    )

    # Contradiction engine uses bounded proportional adjustments (no 10x+10 / 0.001 wipe)
    cands = [
        ("old", "I moved to Austin.", "old.md", "[]", "2024-01-01", 0.0, 1.0),
        ("new", "I moved to Boston.", "new.md", "[]", "2025-01-01", 0.0, 1.0),
    ]
    resolved = resolve_candidate_contradictions(cands, query="Where do I live?")
    scores = {r[0]: r[6] for r in resolved}
    assert scores["new"] > scores["old"]
    assert scores["old"] >= 0.4
    assert scores["new"] <= 2.0


def test_bb1_synthesize_quarantines_heuristic_solvers_by_default() -> None:
    from search.synthesis import _bb1_synthesize

    results = [
        ("m1", "I spent $100 on books and $50 on pens.", "m1.md", "[]", "2025-01-01", -1.0, 1.0),
    ]
    default_out = _bb1_synthesize("What is the total amount I spent on books and pens?", results)
    assert "Calculated Total:" not in default_out["answer"]

    opt_in_out = _bb1_synthesize(
        "What is the total amount I spent on books and pens?",
        results,
        allow_heuristic_solvers=True,
    )
    assert "Calculated Total:" in opt_in_out["answer"]


def test_fusion_keeps_chunk_fts_weight_and_drops_consolidated_boost() -> None:
    src = (REPO_ROOT / "search" / "phases" / "fusion.py").read_text(encoding="utf-8")
    assert "hybrid_chunk_fts_weight" in src
    assert 'startswith("consolidated_")' not in src
    assert "new_hit_seen" in src


# ── 3. Async telemetry & ARC buffering (total_changes == 0 on read search) ──


def test_read_search_zero_sync_writes_and_flush_persists(tmp_path: Path) -> None:
    from infra.db import connection_pool
    from search.orchestrator import _search_cache, _search_cache_lock, search_memories
    from search.phases.telemetry import flush_telemetry_buffer

    db_path = tmp_path / "telemetry_test.db"
    conn = _make_migrated_db(db_path)
    _seed_memory(
        conn,
        "lessons/zero-write-check",
        "Zero synchronous write telemetry buffering keeps SQLite reads lock-free.",
        tenant_id="tenant-a",
    )
    conn.close()

    flush_telemetry_buffer(db_path)
    with _search_cache_lock:
        _search_cache.clear()

    pooled = connection_pool.get(str(db_path), tenant_id="tenant-a")
    before_changes = pooled.total_changes
    try:
        res = search_memories(
            db_path,
            "zero synchronous write telemetry buffering",
            mode="fts",
            limit=5,
            tenant_id="tenant-a",
            include_global=True,
        )
        after_changes = pooled.total_changes
    finally:
        connection_pool.put(pooled)

    assert res["count"] >= 1
    assert after_changes == before_changes

    flushed = flush_telemetry_buffer(db_path)
    assert flushed > 0

    verify_conn = sqlite3.connect(str(db_path))
    try:
        ctr_cnt = verify_conn.execute("SELECT COUNT(*) FROM memory_ctr_feedback").fetchone()[0]
        int_cnt = verify_conn.execute(
            "SELECT COUNT(*) FROM memory_search_interaction WHERE tenant_id = ?",
            ("tenant-a",),
        ).fetchone()[0]
        stats_cnt = verify_conn.execute("SELECT COUNT(*) FROM search_phase_stats").fetchone()[0]
        la_val = verify_conn.execute(
            "SELECT last_accessed FROM memories WHERE id = ?",
            ("lessons/zero-write-check",),
        ).fetchone()[0]
    finally:
        verify_conn.close()

    assert ctr_cnt >= 1
    assert int_cnt >= 1
    assert stats_cnt >= 1
    assert la_val is not None


def test_arc_hit_ring_buffers_and_flushes_in_one_batch(tmp_path: Path) -> None:
    from infra.arc_cache import ARCCache, enqueue_arc_hits, flush_arc_hits

    db_path = tmp_path / "arc_ring.db"
    cache = ARCCache(db_path)
    cache.record_eviction("m1", "cold")
    cache.close()

    enqueue_arc_hits(db_path, ["m1", "m2", "m3"])
    # Flush drains all buffered hits cleanly and promotes the ghost hit
    flushed = flush_arc_hits(db_path)
    assert flushed == 3

    check = ARCCache(db_path)
    try:
        assert check.check_ghost("m1") is True
        stats = check.get_stats()
        assert stats.get("recent_total", 0) >= 3
        assert "recent:m2" in stats
    finally:
        check.close()


# ── 4. Hot-path fixes (cache-before-DB, profile cache, rerank, ColBERT, etc.) ─


def test_search_cache_hit_skips_pool_and_drift_report(tmp_path: Path) -> None:
    from infra import config_drift
    from infra.db import connection_pool
    from search.orchestrator import _search_cache, _search_cache_lock, search_memories

    db_path = tmp_path / "cache_pre_db.db"
    conn = _make_migrated_db(db_path)
    _seed_memory(conn, "lessons/cached-item", "Precompiled cache lookup avoids drift checks.")
    conn.close()

    with _search_cache_lock:
        _search_cache.clear()

    first = search_memories(
        db_path,
        "precompiled cache lookup",
        mode="fts",
        limit=5,
        include_global=True,
    )
    assert first["count"] >= 1

    with (
        patch.object(connection_pool, "get", side_effect=AssertionError("pool.get called on cache hit")),
        patch.object(config_drift, "build_drift_report", side_effect=AssertionError("drift report called on cache hit")),
    ):
        second = search_memories(
            db_path,
            "precompiled cache lookup",
            mode="fts",
            limit=5,
            include_global=True,
        )
    assert second["count"] == first["count"]
    assert second["query_id"] != first["query_id"]


def test_user_profile_caches_and_invalidates(tmp_path: Path) -> None:
    import user_profile
    from infra.db import connection_pool

    db_path = tmp_path / "profile_cache.db"
    conn = _make_migrated_db(db_path)
    conn.execute(
        "INSERT INTO user_profile_access_log (note_id, source, category, tags, accessed_at) "
        "VALUES ('m1', 'search', 'lessons', '[\"perf\"]', ?)",
        (time.time(),),
    )
    conn.commit()
    conn.close()

    user_profile.invalidate_user_profile_cache(db_path)
    with patch("infra.config.get_config") as mock_cfg:
        mock_cfg.return_value.user_profile = True
        p1 = user_profile.get_user_profile(db_path=str(db_path))
        assert p1["total_accesses"] == 1

        with patch.object(connection_pool, "get", side_effect=AssertionError("DB hit despite warm profile cache")):
            p2 = user_profile.get_user_profile(db_path=str(db_path))
        assert p2 == p1

        user_profile.invalidate_user_profile_cache(db_path)
        wconn = sqlite3.connect(str(db_path))
        wconn.execute(
            "INSERT INTO user_profile_access_log (note_id, source, category, tags, accessed_at) "
            "VALUES ('m2', 'search', 'lessons', '[\"perf\"]', ?)",
            (time.time(),),
        )
        wconn.commit()
        wconn.close()

        p3 = user_profile.get_user_profile(db_path=str(db_path))
        assert p3["total_accesses"] == 2


def test_answer_rerank_skips_writes_when_model_is_none(tmp_path: Path) -> None:
    from search.answer_rerank import answer_rerank

    db_path = tmp_path / "ar_test.db"
    conn = _make_migrated_db(db_path)
    candidates = [
        ("m1", "Alpha beta gamma delta", "m1.md", "[]", "2026-01-01", -1.0, 0.8),
        ("m2", "Unrelated text here", "m2.md", "[]", "2026-01-01", -2.0, 0.7),
    ]
    before = conn.total_changes
    out = answer_rerank(conn, "alpha beta", candidates, model=None)
    assert conn.total_changes == before
    assert len(out) == 2
    conn.close()


def test_answer_rerank_batches_lookup_when_model_present(tmp_path: Path) -> None:
    from search.answer_rerank import answer_rerank

    db_path = tmp_path / "ar_batch.db"
    conn = _make_migrated_db(db_path)
    select_queries: list[str] = []

    class _TracingConn:
        def execute(self, sql: str, params=()):
            if "SELECT" in sql.upper() and "answer_rerank_cache" in sql:
                select_queries.append(sql)
            return conn.execute(sql, params)

        def executemany(self, sql: str, seq):
            return conn.executemany(sql, seq)

    class _DummyModel:
        def predict(self, pairs, show_progress_bar=False, batch_size=1):
            return [2.0 for _ in pairs]

    candidates = [
        (f"m{i}", f"Alpha content {i}", f"m{i}.md", "[]", "2026-01-01", -float(i), 0.5)
        for i in range(5)
    ]
    out = answer_rerank(_TracingConn(), "alpha content", candidates, model=_DummyModel())
    assert len(out) == 5
    assert len(select_queries) == 1
    assert " IN (" in select_queries[0].upper()
    conn.close()


def test_colbert_rerank_checks_empty_table_before_encoder_import(tmp_path: Path) -> None:
    from search.colbert_rerank import colbert_rerank

    db_path = tmp_path / "cb_test.db"
    conn = _make_migrated_db(db_path)
    candidates = [("m1", "one two three four", "m1.md", "[]", "2026-01-01", -1.0, 0.5)]

    with patch.dict(sys.modules, {"infra.colbert_encoder": None}):
        out = colbert_rerank(conn, "one two three", candidates)
    assert out == candidates
    conn.close()


def test_kg_traversal_has_no_like_wildcard_fallback() -> None:
    src = (REPO_ROOT / "search" / "phases" / "kg_traversal.py").read_text(encoding="utf-8")
    assert "content LIKE ?" not in src
    assert "id LIKE ?" not in src


def test_embedding_full_scan_batches_encode_calls(tmp_path: Path) -> None:
    from infra.embedding_search import EmbeddingSearch

    db_path = tmp_path / "es_batch.db"
    conn = _make_migrated_db(db_path)
    for i in range(4):
        _seed_memory(conn, f"lessons/b{i}", f"Batched embedding scan item {i}")

    encode_calls: list[int] = []

    class _CountingModel:
        dim = 4

        def encode(self, texts, batch_size=None):
            encode_calls.append(len(texts))
            return np.ones((len(texts), self.dim), dtype=np.float32)

    es = EmbeddingSearch.__new__(EmbeddingSearch)
    es.model = _CountingModel()
    es.np = np
    es._model_revision = "test-rev"
    es._ensure_model = lambda: True
    es._embed_query = lambda *a, **kw: np.ones((1, 4), dtype=np.float32)

    res = es._search_full_scan(conn, "batched item", limit=3, tenant_id="default")
    assert isinstance(res, list)
    assert len(res) == 3
    # All 4 cache misses encoded in ONE batched call instead of 4 single-row calls.
    assert encode_calls == [4]
    conn.close()


def test_orchestrator_phase_latencies_thread_local() -> None:
    from search.orchestrator import _phase_latencies_local, _record_phase_latency

    results: dict[str, dict[str, float]] = {}

    def _worker(name: str, delay: float) -> None:
        _phase_latencies_local.latencies = {}
        t0 = time.time() - delay
        _record_phase_latency(name, t0)
        time.sleep(0.02)
        results[name] = dict(_phase_latencies_local.latencies)

    t1 = threading.Thread(target=_worker, args=("thread_a", 0.01))
    t2 = threading.Thread(target=_worker, args=("thread_b", 0.05))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert set(results["thread_a"].keys()) == {"thread_a"}
    assert set(results["thread_b"].keys()) == {"thread_b"}
    assert "thread_b" not in results["thread_a"]
    assert "thread_a" not in results["thread_b"]


def test_orchestrator_signature_preserves_include_global_default() -> None:
    from search.orchestrator import search_memories

    sig = inspect.signature(search_memories)
    assert sig.parameters["include_global"].default is True


# ── 5. R1 Fix Lane 1 regressions (S1-1, S1-3..S1-7, S1-10..S1-12, S2-3, S2-12) ─


def test_answer_rerank_no_sync_writes_no_idx_arc_memory_and_tenant_content_isolation(
    tmp_path: Path,
) -> None:
    from search.answer_rerank import (
        _ensure_cache_schema,
        answer_rerank,
        clear_answer_rerank_cache,
    )

    clear_answer_rerank_cache()
    db_path = tmp_path / "ar_iso.db"
    conn = _make_migrated_db(db_path)

    # S2-3: _ensure_cache_schema must not recreate dropped idx_arc_memory index
    conn.execute("DROP INDEX IF EXISTS idx_arc_memory")
    conn.commit()
    _ensure_cache_schema(conn)
    idx_names = {
        row[1] for row in conn.execute("PRAGMA index_list(answer_rerank_cache)").fetchall()
    }
    assert "idx_arc_memory" not in idx_names

    class _CountingModel:
        def __init__(self, name: str, val: float) -> None:
            self.model_name = name
            self.val = val
            self.calls = 0

        def predict(self, pairs, show_progress_bar=False, batch_size=1):
            self.calls += len(pairs)
            return [self.val for _ in pairs]

    model_a = _CountingModel("model-a", 4.0)
    model_b = _CountingModel("model-b", -4.0)
    cands = [("m1", "Alpha beta gamma content v1", "m1.md", "[]", "2026-01-01", -1.0, 0.5)]

    before_changes = conn.total_changes
    out1 = answer_rerank(conn, "alpha beta", cands, db_path=db_path, model=model_a, tenant_id="t_a")
    assert conn.total_changes == before_changes
    assert conn.in_transaction is False
    assert model_a.calls == 1

    # Same tenant/model/content hits in-memory LRU
    out2 = answer_rerank(conn, "alpha beta", cands, db_path=db_path, model=model_a, tenant_id="t_a")
    assert model_a.calls == 1
    assert out2[0][6] == pytest.approx(out1[0][6])

    # Different tenant misses LRU
    answer_rerank(conn, "alpha beta", cands, db_path=db_path, model=model_a, tenant_id="t_b")
    assert model_a.calls == 2

    # Different model misses LRU
    out_b = answer_rerank(conn, "alpha beta", cands, db_path=db_path, model=model_b, tenant_id="t_a")
    assert model_b.calls == 1
    assert out_b[0][6] != pytest.approx(out1[0][6])

    # Edited content misses LRU
    edited = [("m1", "Alpha beta gamma content v2 edited", "m1.md", "[]", "2026-01-01", -1.0, 0.5)]
    answer_rerank(conn, "alpha beta", edited, db_path=db_path, model=model_a, tenant_id="t_a")
    assert model_a.calls == 3

    # >999 candidates chunk IN (...) queries without sqlite3.OperationalError
    many_cands = [
        (f"bulk_{i}", f"Alpha content {i}", f"b{i}.md", "[]", "2026-01-01", -1.0, 0.5)
        for i in range(1050)
    ]
    select_chunks: list[str] = []

    class _ChunkTracingConn:
        def execute(self, sql: str, params=()):
            if "answer_rerank_cache" in sql and "SELECT" in sql.upper():
                select_chunks.append(sql)
            return conn.execute(sql, params)

    out_many = answer_rerank(
        _ChunkTracingConn(), "alpha content", many_cands, db_path=db_path, model=model_a, tenant_id="t_bulk"
    )
    assert len(out_many) == 1050
    assert len(select_chunks) == 3  # 500 + 500 + 50
    conn.close()


def test_contradiction_engine_handles_negative_ce_logits() -> None:
    from search.phases.contradiction_engine import resolve_candidate_contradictions

    # Negative CE logits: newer memory must still rank ABOVE stale memory
    cands = [
        ("old", "I moved to Austin.", "old.md", "[]", "2024-01-01", 0.0, -4.0),
        ("new", "I moved to Boston.", "new.md", "[]", "2025-01-01", 0.0, -4.0),
    ]
    resolved = resolve_candidate_contradictions(cands, query="Where do I live?")
    assert resolved[0][0] == "new"
    assert resolved[1][0] == "old"
    assert resolved[0][6] > resolved[1][6]

    # Reverse input order (newer first, stale second)
    cands_rev = [
        ("new", "I moved to Boston.", "new.md", "[]", "2025-01-01", 0.0, -4.0),
        ("old", "I moved to Austin.", "old.md", "[]", "2024-01-01", 0.0, -4.0),
    ]
    resolved_rev = resolve_candidate_contradictions(cands_rev, query="Where do I live?")
    assert resolved_rev[0][0] == "new"
    assert resolved_rev[1][0] == "old"
    assert resolved_rev[0][6] > resolved_rev[1][6]


def test_fusion_propagates_include_global_and_no_cross_thread_db(tmp_path: Path) -> None:
    from infra.db import get_include_global, set_include_global
    from search.phases import fusion

    db_path = tmp_path / "fusion_ig.db"
    conn = _make_migrated_db(db_path)
    _seed_memory(conn, "m1", "fusion include global propagation", tenant_id="t1")
    conn.close()

    observed_ig: list[bool] = []
    observed_kwargs: list[tuple[str | None, bool | None]] = []

    def _spy_chunks(thread_conn, fts_q, limit=10, tenant_id=None, include_global=None):
        observed_ig.append(get_include_global())
        observed_kwargs.append((tenant_id, include_global))
        return []

    src = (REPO_ROOT / "search" / "phases" / "fusion.py").read_text(encoding="utf-8")
    hybrid_src = src.split("def _enhance_with_chunks(", 1)[0]
    assert "set_include_global(_caller_include_global)" in hybrid_src
    assert "_search_chunks_enhanced(db," not in hybrid_src
    assert "splade_search(db," not in hybrid_src

    read_conn = sqlite3.connect(str(db_path))
    set_include_global(True)
    try:
        with patch.object(fusion, "_search_chunks_enhanced", side_effect=_spy_chunks):
            fusion._hybrid_fusion(
                read_conn,
                [("m1", "fusion include global propagation", "m1.md", "[]", "2026-01-01", -1.0)],
                "fusion include global",
                "fusion",
                db_path,
                5,
                None,
                tenant_id="t1",
            )
    finally:
        set_include_global(False)
        read_conn.close()

    assert observed_ig == [True]
    assert observed_kwargs == [("t1", True)]


def test_telemetry_and_arc_skip_replaced_db_inode_and_no_wal_pragma(tmp_path: Path) -> None:
    from infra.arc_cache import ARCCache, enqueue_arc_hits, flush_arc_hits
    from search.phases.telemetry import enqueue_last_accessed, flush_telemetry_buffer

    tel_src = (REPO_ROOT / "search" / "phases" / "telemetry.py").read_text(encoding="utf-8")
    assert "PRAGMA journal_mode = WAL" not in tel_src
    assert "_flusher_stop.set()" in tel_src

    arc_src = (REPO_ROOT / "infra" / "arc_cache.py").read_text(encoding="utf-8")
    assert "_arc_flush_exec_lock" in arc_src
    assert "_arc_flusher_stop.set()" in arc_src

    db_path = tmp_path / "replaced.db"
    conn1 = _make_migrated_db(db_path)
    _seed_memory(conn1, "m1", "Original DB memory")
    conn1.close()

    c1 = ARCCache(db_path)
    c1.record_eviction("m1", "cold")
    c1.close()

    enqueue_last_accessed(db_path, ["m1"], "2026-01-01T00:00:00", tenant_id="default")
    enqueue_arc_hits(db_path, ["m1"])

    # Replace the DB file at the same path (new inode)
    other_path = tmp_path / "other.db"
    conn2 = _make_migrated_db(other_path)
    _seed_memory(conn2, "m1", "Recreated DB memory")
    conn2.close()
    db_path.unlink()
    other_path.rename(db_path)

    assert flush_telemetry_buffer(db_path) == 0
    assert flush_arc_hits(db_path) == 0

    chk = sqlite3.connect(str(db_path))
    try:
        la = chk.execute("SELECT last_accessed FROM memories WHERE id = 'm1'").fetchone()[0]
        assert la is None
    finally:
        chk.close()


def test_memory_cache_zero_bypasses_pre_db_cache_and_deleted_db_evicts(tmp_path: Path) -> None:
    from infra.db import connection_pool
    from search.orchestrator import (
        _raw_cache_aliases,
        _search_cache,
        _search_cache_lock,
        search_memories,
    )

    db_path = tmp_path / "cache_bypass.db"
    conn = _make_migrated_db(db_path)
    _seed_memory(conn, "lessons/bypass-1", "Cache bypass cold benchmark check")
    conn.close()

    with _search_cache_lock:
        _search_cache.clear()
        _raw_cache_aliases.clear()

    # Warm cache with MEMORY_CACHE=1
    with patch.dict("os.environ", {"MEMORY_CACHE": "1"}):
        r1 = search_memories(db_path, "cache bypass cold benchmark", mode="fts", limit=5)
        assert r1["count"] >= 1

    # S1-6: alias map keeps single LRU entry in _search_cache
    with _search_cache_lock:
        assert len(_search_cache) == 1

    # S2-12: MEMORY_CACHE=0 MUST bypass pre-DB cache and actually hit connection_pool.get
    pool_calls = 0
    orig_get = connection_pool.get

    def _counting_get(*args, **kwargs):
        nonlocal pool_calls
        pool_calls += 1
        return orig_get(*args, **kwargs)

    with (
        patch.dict("os.environ", {"MEMORY_CACHE": "0"}),
        patch.object(connection_pool, "get", side_effect=_counting_get),
    ):
        r2 = search_memories(db_path, "cache bypass cold benchmark", mode="fts", limit=5)
        assert r2["count"] >= 1
    assert pool_calls >= 1

    # S1-6: deleted DB must evict stale cached entry when checking pre-DB cache
    with _search_cache_lock:
        assert len(_search_cache) == 1
    db_path.unlink()
    r3 = search_memories(db_path, "cache bypass cold benchmark", mode="fts", limit=5)
    assert r3["count"] == 0


def test_user_profile_tenant_isolation_and_deepcopy(tmp_path: Path) -> None:
    import user_profile

    db_path = tmp_path / "profile_tenant.db"
    conn = _make_migrated_db(db_path)
    now = time.time()
    conn.execute(
        "INSERT INTO user_profile_access_log (note_id, source, category, tags, accessed_at, tenant_id) "
        "VALUES ('m_a', 'search', 'alpha_cat', '[\"tag_a\"]', ?, 'tenant_a')",
        (now,),
    )
    conn.execute(
        "INSERT INTO user_profile_access_log (note_id, source, category, tags, accessed_at, tenant_id) "
        "VALUES ('m_b', 'search', 'beta_cat', '[\"tag_b\"]', ?, 'tenant_b')",
        (now,),
    )
    conn.commit()
    conn.close()

    user_profile.invalidate_user_profile_cache(db_path)
    with patch("infra.config.get_config") as mock_cfg:
        mock_cfg.return_value.user_profile = True
        pa = user_profile.get_user_profile(db_path=str(db_path), tenant_id="tenant_a")
        pb = user_profile.get_user_profile(db_path=str(db_path), tenant_id="tenant_b")

        assert [c[0] for c in pa["top_categories"]] == ["alpha_cat"]
        assert [c[0] for c in pb["top_categories"]] == ["beta_cat"]

        # Mutating returned nested list must NOT poison the cache
        pa["top_categories"].clear()
        pa_again = user_profile.get_user_profile(db_path=str(db_path), tenant_id="tenant_a")
        assert [c[0] for c in pa_again["top_categories"]] == ["alpha_cat"]


def test_colbert_maxsim_handles_ragged_and_mismatched_shapes() -> None:
    from search.colbert_rerank import maxsim_score

    assert maxsim_score([[1.0, 0.0]], [[1.0, 0.0, 0.0]]) == 0.0
    assert maxsim_score([[]], [[]]) == 0.0
    assert maxsim_score([[1.0, 0.0], [1.0]], [[1.0, 0.0]]) == 0.0


def test_check_benchmark_literals_catches_broad_consolidated_and_oracle_abs(tmp_path: Path) -> None:
    script = REPO_ROOT / "scripts" / "check_benchmark_literals.py"
    bad = tmp_path / "bad_r1.py"
    bad.write_text(
        'if row[0].startswith("consolidated_"):\n'
        "    pass\n"
        'if q_type.endswith("-abs"):\n'
        "    pass\n",
        encoding="utf-8",
    )
    res = subprocess.run(
        [sys.executable, str(script), "--paths", str(bad)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 1
    assert "consolidated_id_boost" in res.stderr
    assert "oracle_abs_branch" in res.stderr
