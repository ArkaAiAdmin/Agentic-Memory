"""Comprehensive tests for PR-7: incremental delta HNSW + KG/FTS backfills.

Covers:
- Memory and chunk vector index:
  - 0-change up_to_date fast path (no re-encode, built_at unchanged)
  - <15% churn incremental delta path (add, update, delete, mixed)
  - Recall parity (>=99% top-K overlap vs full rebuild) across add/update/delete
  - Exact churn threshold boundary (14% incremental, 15% full rebuild)
  - --force (force=True) full rebuild parity
  - Fail-closed full rebuild on dim, model_id, model_revision, metric,
    quantization, contextual_enabled change, missing/corrupt manifest,
    corrupt/tampered index_blob, and missing key row in vec_keys
  - Tenant-only metadata update path
  - Mock-model guard preservation (refused without allow_mock, blocked_mock_write)
  - Atomic rollback preserves previous manifest and DB tables
  - Consolidated single DB open per rebuild call
- backfill/kg_backfills.py:
  - Incremental watermark skip on unchanged memories
  - Re-extraction on edited content (even without updated_at change)
  - Re-extraction on updated_at bump
  - Re-extraction when kg_facts rows were externally deleted
  - Retry on failed extraction (no watermark recorded on exception)
  - full=True forces full re-extraction and refreshes watermarks
  - backfill_full passes full=True to _backfill_kg_facts
- backfill/index_backfills.py:
  - Standalone FTS5 batched populate, partial missing heal, idempotent re-run
  - Tenant-scoped FTS5 backfill
  - External-content FTS5 VALUES('rebuild')
  - Exact FTS5 search parity
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest
from usearch.index import Index as USearchIndex

import rebuild_vec_index as rvi
from backfill.index_backfills import _backfill_fts
from backfill.kg_backfills import _backfill_kg_facts
from eval._fixtures import bootstrap_temp_db_clean
from infra.embedding_search import (
    _cache_text,
    _chunk_cache_text,
    _chunk_content_hash,
    _content_hash,
)


class _DetEncoder:
    """Deterministic unit-norm encoder for repeatable recall-parity tests."""

    def __init__(
        self,
        dim: int = 32,
        model_id: str = "det-model-v1",
        model_revision: str = "det-rev-v1",
        is_mock: bool = False,
    ):
        self.dim = dim
        self.model_id = model_id
        self.model_revision = model_revision
        self.is_mock = is_mock
        self.encoded_texts: list[str] = []

    def encode(self, texts, **kwargs):
        self.encoded_texts.extend(texts)
        out = np.empty((len(texts), self.dim), dtype=np.float32)
        for i, t in enumerate(texts):
            digest = hashlib.sha256(t.encode("utf-8")).digest()
            seed = int.from_bytes(digest[:8], "big") % (2**32)
            rng = np.random.default_rng(seed)
            v = rng.standard_normal(self.dim).astype(np.float32)
            v /= float(np.linalg.norm(v)) + 1e-8
            out[i] = v
        return out


class _DetES:
    def __init__(self, encoder):
        self.model = encoder

    def wait_for_model(self, timeout_s: float = 30.0) -> bool:
        return True

    def _effective_model_revision(self) -> str:
        return self.model.model_revision


class _MockEmbeddingModel:
    def __init__(self, dim: int = 32):
        self.dim = dim
        self.is_mock = True
        self.model_revision = "mock-det-v1"

    def encode(self, texts, **kwargs):
        return np.ones((len(texts), self.dim), dtype=np.float32)


def _seed_memories_and_chunks(
    db_path: Path, n: int, enc: _DetEncoder, *, with_chunks: bool = True
) -> None:
    bootstrap_temp_db_clean(db_path)
    now = "2026-12-26T10:00:00Z"
    mem_rows = []
    emb_rows = []
    chunk_rows = []
    cemb_rows = []
    texts = [
        f"note-{i:04d} topic-alpha-{i % 17} python sqlite hnsw memory payload {i}"
        for i in range(n)
    ]
    vecs = enc.encode([_cache_text(t) for t in texts])
    enc.encoded_texts.clear()
    for i, t in enumerate(texts):
        mid = f"lessons/m-{i:04d}"
        mem_rows.append((mid, t, f"lessons/m-{i:04d}.md", "[]", now, now, now, "lessons", "default"))
        emb_rows.append(
            (mid, _content_hash(_cache_text(t)), vecs[i].tobytes(), enc.model_revision, enc.dim, time.time(), "default")
        )
        if with_chunks:
            chunk_rows.append((i + 1, mid, 0, 0, len(t), t, now))
            cemb_rows.append(
                (i + 1, mid, _chunk_content_hash(_chunk_cache_text(t)), vecs[i].tobytes(), enc.model_revision, enc.dim, time.time())
            )
    conn = sqlite3.connect(str(db_path))
    try:
        with conn:
            conn.executemany(
                "INSERT INTO memories (id, content, source_file, tags, created_at, updated_at, observed_at, category, tenant_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                mem_rows,
            )
            conn.executemany(
                "INSERT INTO memory_embeddings (memory_id, content_hash, embedding, model_revision, dim, updated_at, tenant_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                emb_rows,
            )
            if with_chunks:
                conn.executemany(
                    "INSERT INTO memory_chunks (id, parent_id, chunk_idx, start_offset, end_offset, content, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    chunk_rows,
                )
                conn.executemany(
                    "INSERT INTO memory_chunk_embeddings (chunk_id, parent_id, content_hash, embedding, model_revision, dim, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    cemb_rows,
                )
    finally:
        conn.close()


def _load_vec_index_and_map(db_path: Path, *, chunk: bool = False) -> tuple[USearchIndex, dict[int, str]]:
    conn = sqlite3.connect(str(db_path))
    try:
        if chunk:
            blob = conn.execute("SELECT index_blob FROM memory_chunk_vec_idx WHERE id = 1").fetchone()[0]
            rows = conn.execute("SELECT key, chunk_id FROM memory_chunk_vec_keys").fetchall()
            key_map = {int(k): str(cid) for k, cid in rows}
        else:
            blob = conn.execute("SELECT index_blob FROM memory_vec_idx WHERE id = 1").fetchone()[0]
            rows = conn.execute("SELECT key, memory_id FROM memory_vec_keys").fetchall()
            key_map = {int(k): str(mid) for k, mid in rows}
    finally:
        conn.close()
    idx = USearchIndex.restore(bytes(blob))
    return idx, key_map


def _topk_overlap(
    idx_a: USearchIndex,
    map_a: dict[int, str],
    idx_b: USearchIndex,
    map_b: dict[int, str],
    queries: np.ndarray,
    k: int = 10,
) -> float:
    overlaps = []
    for q in queries:
        ra = idx_a.search(q, k)
        rb = idx_b.search(q, k)
        sa = {map_a[int(key)] for key in ra.keys}
        sb = {map_b[int(key)] for key in rb.keys}
        overlaps.append(len(sa & sb) / float(k))
    return float(np.mean(overlaps))


# ---------------------------------------------------------------------------
# Memory vec index tests
# ---------------------------------------------------------------------------


def test_memory_vec_fast_path_incremental_churn_and_force(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "memory.db"
    enc = _DetEncoder(dim=32)
    es = _DetES(enc)
    _seed_memories_and_chunks(db_path, 100, enc, with_chunks=False)
    monkeypatch.setattr(rvi, "get_embedding_search", lambda: es)

    open_calls = 0
    orig_open = rvi._open_db_for_rebuild

    def _counting_open(p):
        nonlocal open_calls
        open_calls += 1
        return orig_open(p)

    monkeypatch.setattr(rvi, "_open_db_for_rebuild", _counting_open)

    # Initial build: full, 1 consolidated DB open
    r1 = rvi.rebuild_vec_index(db_path)
    assert r1["mode"] == "full"
    assert r1["n_indexed"] == 100
    assert open_calls == 1

    conn = sqlite3.connect(str(db_path))
    built_at_1 = conn.execute("SELECT built_at FROM memory_vec_idx WHERE id = 1").fetchone()[0]
    conn.close()

    # 0-change fast path: up_to_date, no encode, built_at unchanged, 1 DB open
    enc.encoded_texts.clear()
    open_calls = 0
    r2 = rvi.rebuild_vec_index(db_path)
    assert r2["mode"] == "up_to_date"
    assert r2["status"] == "up_to_date"
    assert r2["n_indexed"] == 100
    assert r2["n_cache_misses"] == 0
    assert enc.encoded_texts == []
    assert open_calls == 1

    conn = sqlite3.connect(str(db_path))
    built_at_2 = conn.execute("SELECT built_at FROM memory_vec_idx WHERE id = 1").fetchone()[0]
    conn.close()
    assert built_at_2 == built_at_1

    # 14% churn (exact boundary below 15%): 5 add + 5 update + 4 delete = 14 / 101 = 13.86%
    conn = sqlite3.connect(str(db_path))
    now = "2026-12-26T10:05:00Z"
    with conn:
        for i in range(4):
            conn.execute("UPDATE memories SET deleted_at = ? WHERE id = ?", (now, f"lessons/m-{i:04d}"))
        for i in range(4, 9):
            conn.execute(
                "UPDATE memories SET content = ?, updated_at = ? WHERE id = ?",
                (f"updated-mem-{i} delta payload changed completely {i * 97}", now, f"lessons/m-{i:04d}"),
            )
        for i in range(100, 105):
            conn.execute(
                "INSERT INTO memories (id, content, source_file, tags, created_at, updated_at, observed_at, category, tenant_id) "
                "VALUES (?, ?, ?, '[]', ?, ?, ?, 'lessons', 'default')",
                (f"lessons/m-{i:04d}", f"brand-new-mem-{i} added payload {i * 131}", f"lessons/m-{i:04d}.md", now, now, now),
            )
    conn.close()

    enc.encoded_texts.clear()
    open_calls = 0
    r3 = rvi.rebuild_vec_index(db_path)
    assert r3["mode"] == "incremental"
    assert r3["n_indexed"] == 101
    assert r3["n_added"] == 5
    assert r3["n_removed"] == 4
    assert r3["n_updated"] == 5
    assert r3["churn_ratio"] < rvi.INCREMENTAL_CHURN_THRESHOLD
    assert len(enc.encoded_texts) == 10  # 5 updated + 5 added only
    assert open_calls == 1

    idx_inc, map_inc = _load_vec_index_and_map(db_path, chunk=False)

    # Compare recall parity against --force full rebuild
    r4 = rvi.rebuild_vec_index(db_path, force=True)
    assert r4["mode"] == "full"
    assert r4["rebuild_reason"] == "force"
    assert r4["n_indexed"] == 101
    idx_full, map_full = _load_vec_index_and_map(db_path, chunk=False)

    query_texts = [f"query-sample-{i} python sqlite hnsw {i}" for i in range(25)]
    queries = enc.encode(query_texts)
    overlap = _topk_overlap(idx_inc, map_inc, idx_full, map_full, queries, k=10)
    assert overlap >= 0.99, f"Expected >=0.99 recall overlap, got {overlap:.4f}"

    # >=15% churn (16 updates out of 101 = 15.84%) -> full rebuild fallback
    conn = sqlite3.connect(str(db_path))
    with conn:
        for i in range(10, 26):
            conn.execute(
                "UPDATE memories SET content = ?, updated_at = ? WHERE id = ?",
                (f"heavy-churn-{i} content replacement {i * 53}", now, f"lessons/m-{i:04d}"),
            )
    conn.close()
    r5 = rvi.rebuild_vec_index(db_path)
    assert r5["mode"] == "full"
    assert r5["rebuild_reason"] == "churn_threshold"
    assert r5["churn_ratio"] >= rvi.INCREMENTAL_CHURN_THRESHOLD
    assert r5["n_indexed"] == 101


def test_memory_vec_fail_closed_invariants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "fail_closed.db"
    enc = _DetEncoder(dim=32)
    es = _DetES(enc)
    _seed_memories_and_chunks(db_path, 40, enc, with_chunks=False)
    monkeypatch.setattr(rvi, "get_embedding_search", lambda: es)

    rvi.rebuild_vec_index(db_path)
    manifest_path = rvi._state_manifest_path(db_path, "mem")
    assert manifest_path.exists()

    # 1. Missing manifest -> full rebuild
    manifest_path.unlink()
    r = rvi.rebuild_vec_index(db_path)
    assert r["mode"] == "full"
    assert r["rebuild_reason"] == "missing_manifest"

    # 2. Corrupt manifest -> full rebuild
    manifest_path.write_text("{corrupt-json", encoding="utf-8")
    r = rvi.rebuild_vec_index(db_path)
    assert r["mode"] == "full"
    assert r["rebuild_reason"] == "missing_manifest"

    # 3. Corrupt index_blob (same length, flipped bytes) -> full rebuild
    conn = sqlite3.connect(str(db_path))
    orig_blob = bytes(conn.execute("SELECT index_blob FROM memory_vec_idx WHERE id = 1").fetchone()[0])
    flipped = bytes([orig_blob[0] ^ 0xFF]) + orig_blob[1:]
    with conn:
        conn.execute("UPDATE memory_vec_idx SET index_blob = ? WHERE id = 1", (flipped,))
    conn.close()
    r = rvi.rebuild_vec_index(db_path)
    assert r["mode"] == "full"
    assert r["rebuild_reason"] == "blob_mismatch"

    # 4. Dropped row in memory_vec_keys -> full rebuild
    conn = sqlite3.connect(str(db_path))
    with conn:
        conn.execute("DELETE FROM memory_vec_keys WHERE memory_id = 'lessons/m-0000'")
    conn.close()
    r = rvi.rebuild_vec_index(db_path)
    assert r["mode"] == "full"
    assert r["rebuild_reason"] == "keys_mismatch"

    # 5. Model id change -> full rebuild
    es_model2 = _DetES(_DetEncoder(dim=32, model_id="det-model-v2", model_revision="det-rev-v1"))
    monkeypatch.setattr(rvi, "get_embedding_search", lambda: es_model2)
    r = rvi.rebuild_vec_index(db_path)
    assert r["mode"] == "full"
    assert r["rebuild_reason"] == "metadata_mismatch"

    # 6. Model revision change -> full rebuild
    es_rev2 = _DetES(_DetEncoder(dim=32, model_id="det-model-v2", model_revision="det-rev-v2"))
    monkeypatch.setattr(rvi, "get_embedding_search", lambda: es_rev2)
    r = rvi.rebuild_vec_index(db_path)
    assert r["mode"] == "full"
    assert r["rebuild_reason"] == "metadata_mismatch"

    # 7. Dim change -> full rebuild
    es_dim64 = _DetES(_DetEncoder(dim=64, model_id="det-model-v2", model_revision="det-rev-v2"))
    monkeypatch.setattr(rvi, "get_embedding_search", lambda: es_dim64)
    r = rvi.rebuild_vec_index(db_path)
    assert r["mode"] == "full"
    assert r["rebuild_reason"] == "metadata_mismatch"
    assert r["dim"] == 64

    # 8. Metric change -> full rebuild
    monkeypatch.setattr(rvi, "VEC_INDEX_METRIC", "l2sq")
    r = rvi.rebuild_vec_index(db_path)
    assert r["mode"] == "full"
    assert r["rebuild_reason"] == "metadata_mismatch"
    assert r["metric"] == "l2sq"

    # 9. Quantization change -> full rebuild
    monkeypatch.setattr(rvi, "VEC_INDEX_DTYPE", "f32")
    r = rvi.rebuild_vec_index(db_path)
    assert r["mode"] == "full"
    assert r["rebuild_reason"] == "metadata_mismatch"
    assert r["quantization"] == "f32"

    # 10. Mock model refused without allow_mock and blocked when DB forbids mock writes
    mock_es = _DetES(_MockEmbeddingModel(dim=32))
    monkeypatch.setattr(rvi, "get_embedding_search", lambda: mock_es)
    with pytest.raises(RuntimeError, match="mock embedding model"):
        rvi.rebuild_vec_index(db_path, allow_mock=False)
    monkeypatch.setattr(rvi, "_can_write_model_embeddings", lambda _conn, _m: False)
    r_blk = rvi.rebuild_vec_index(db_path, allow_mock=True)
    assert r_blk["status"] == "blocked_mock_write"


def test_memory_vec_tenant_only_update(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "tenant_only.db"
    enc = _DetEncoder(dim=32)
    es = _DetES(enc)
    _seed_memories_and_chunks(db_path, 20, enc, with_chunks=False)
    monkeypatch.setattr(rvi, "get_embedding_search", lambda: es)

    rvi.rebuild_vec_index(db_path)
    conn = sqlite3.connect(str(db_path))
    blob_before = bytes(conn.execute("SELECT index_blob FROM memory_vec_idx WHERE id = 1").fetchone()[0])
    with conn:
        conn.execute("UPDATE memories SET tenant_id = 'acme' WHERE id = 'lessons/m-0001'")
    conn.close()

    enc.encoded_texts.clear()
    r = rvi.rebuild_vec_index(db_path)
    assert r["rebuild_reason"] == "tenant_metadata_only"
    assert enc.encoded_texts == []

    conn = sqlite3.connect(str(db_path))
    blob_after = bytes(conn.execute("SELECT index_blob FROM memory_vec_idx WHERE id = 1").fetchone()[0])
    tid = conn.execute("SELECT tenant_id FROM memory_vec_keys WHERE memory_id = 'lessons/m-0001'").fetchone()[0]
    conn.close()
    assert blob_after == blob_before
    assert tid == "acme"


# ---------------------------------------------------------------------------
# Chunk vec index tests
# ---------------------------------------------------------------------------


def test_chunk_vec_fast_path_incremental_recall_and_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "chunk_test.db"
    enc = _DetEncoder(dim=32)
    es = _DetES(enc)
    _seed_memories_and_chunks(db_path, 80, enc, with_chunks=True)
    monkeypatch.setattr(rvi, "get_embedding_search", lambda: es)

    open_calls = 0
    orig_open = rvi._open_db_for_rebuild

    def _counting_open(p):
        nonlocal open_calls
        open_calls += 1
        return orig_open(p)

    monkeypatch.setattr(rvi, "_open_db_for_rebuild", _counting_open)

    # Initial full build
    r1 = rvi.rebuild_chunk_vec_index(db_path)
    assert r1["mode"] == "full"
    assert r1["n_indexed"] == 80
    assert open_calls == 1

    # 0-change fast path
    enc.encoded_texts.clear()
    open_calls = 0
    r2 = rvi.rebuild_chunk_vec_index(db_path)
    assert r2["mode"] == "up_to_date"
    assert r2["status"] == "up_to_date"
    assert enc.encoded_texts == []
    assert open_calls == 1

    # <15% churn: delete 2, update 3, add 3 = 8/81 = 9.88%
    now = "2026-12-26T10:10:00Z"
    conn = sqlite3.connect(str(db_path))
    with conn:
        conn.execute("DELETE FROM memory_chunks WHERE id IN (1, 2)")
        for cid in (3, 4, 5):
            conn.execute(
                "UPDATE memory_chunks SET content = ? WHERE id = ?",
                (f"updated-chunk-{cid} new text payload {cid * 71}", cid),
            )
        for idx, cid in enumerate((81, 82, 83)):
            pid = f"lessons/m-{idx + 80:04d}"
            text = f"new-chunk-{cid} inserted payload {cid * 89}"
            conn.execute(
                "INSERT INTO memories (id, content, source_file, tags, created_at, updated_at, observed_at, category, tenant_id) "
                "VALUES (?, ?, ?, '[]', ?, ?, ?, 'lessons', 'default')",
                (pid, text, f"{pid}.md", now, now, now),
            )
            conn.execute(
                "INSERT INTO memory_chunks (id, parent_id, chunk_idx, start_offset, end_offset, content, created_at) "
                "VALUES (?, ?, 0, 0, ?, ?, ?)",
                (cid, pid, len(text), text, now),
            )
    conn.close()

    enc.encoded_texts.clear()
    r3 = rvi.rebuild_chunk_vec_index(db_path)
    assert r3["mode"] == "incremental"
    assert r3["n_indexed"] == 81
    assert r3["n_added"] == 3
    assert r3["n_removed"] == 2
    assert r3["n_updated"] == 3
    assert r3["n_orphan_vec_keys_pruned"] == 2
    idx_inc, map_inc = _load_vec_index_and_map(db_path, chunk=True)

    r4 = rvi.rebuild_chunk_vec_index(db_path, force=True)
    assert r4["mode"] == "full"
    assert r4["n_indexed"] == 81
    idx_full, map_full = _load_vec_index_and_map(db_path, chunk=True)

    queries = enc.encode([f"chunk-query-{i} hnsw {i}" for i in range(25)])
    overlap = _topk_overlap(idx_inc, map_inc, idx_full, map_full, queries, k=10)
    assert overlap >= 0.99, f"Expected >=0.99 chunk recall overlap, got {overlap:.4f}"

    # Pure add + update (<15%, 0 orphans) strictly takes incremental path
    conn = sqlite3.connect(str(db_path))
    with conn:
        for cid in (10, 11, 12):
            conn.execute(
                "UPDATE memory_chunks SET content = ? WHERE id = ?",
                (f"pure-update-chunk-{cid} delta test {cid * 43}", cid),
            )
        pid = "lessons/m-0090"
        text = "pure-add-chunk-90 delta test"
        conn.execute(
            "INSERT INTO memories (id, content, source_file, tags, created_at, updated_at, observed_at, category, tenant_id) "
            "VALUES (?, ?, ?, '[]', ?, ?, ?, 'lessons', 'default')",
            (pid, text, f"{pid}.md", now, now, now),
        )
        conn.execute(
            "INSERT INTO memory_chunks (id, parent_id, chunk_idx, start_offset, end_offset, content, created_at) "
            "VALUES (90, ?, 0, 0, ?, ?, ?)",
            (pid, len(text), text, now),
        )
    conn.close()
    enc.encoded_texts.clear()
    r5 = rvi.rebuild_chunk_vec_index(db_path)
    assert r5["mode"] == "incremental"
    assert r5["n_added"] == 1
    assert r5["n_updated"] == 3
    assert len(enc.encoded_texts) == 4
    idx_inc2, map_inc2 = _load_vec_index_and_map(db_path, chunk=True)
    rvi.rebuild_chunk_vec_index(db_path, force=True)
    idx_full2, map_full2 = _load_vec_index_and_map(db_path, chunk=True)
    assert _topk_overlap(idx_inc2, map_inc2, idx_full2, map_full2, queries, k=10) >= 0.99

    # >=15% churn -> full rebuild fallback
    conn = sqlite3.connect(str(db_path))
    with conn:
        for cid in range(20, 35):
            conn.execute(
                "UPDATE memory_chunks SET content = ? WHERE id = ?",
                (f"chunk-heavy-churn-{cid} payload {cid * 31}", cid),
            )
    conn.close()
    r6 = rvi.rebuild_chunk_vec_index(db_path)
    assert r6["mode"] == "full"
    assert r6["rebuild_reason"] == "churn_threshold"


# ---------------------------------------------------------------------------
# kg_backfills tests
# ---------------------------------------------------------------------------


def test_kg_backfill_incremental_watermark_and_full(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "kg.db"
    bootstrap_temp_db_clean(db_path)
    monkeypatch.setenv("MEMORY_KNOWLEDGE_GRAPH", "1")
    monkeypatch.setenv("MEMORY_LLM_EXTRACTION", "0")
    monkeypatch.setenv("MEMORY_LLM_HYBRID", "0")

    conn = sqlite3.connect(str(db_path))
    try:
        now = "2026-12-26T10:00:00Z"
        with conn:
            for i in range(5):
                conn.execute(
                    "INSERT INTO memories (id, content, source_file, tags, created_at, updated_at, observed_at, category, tenant_id) "
                    "VALUES (?, ?, ?, '[]', ?, ?, ?, 'lessons', 'default')",
                    (
                        f"lessons/kg-{i}",
                        f"Service {i} uses PostgreSQL database for durable state storage.",
                        f"lessons/kg-{i}.md",
                        now,
                        now,
                        now,
                    ),
                )

        calls: list[str] = []

        def _fake_extract(c, mem_id, content):
            calls.append(mem_id)
            c.execute(
                "INSERT OR REPLACE INTO kg_facts (subject, predicate, object, source_memory) "
                "VALUES (?, 'uses', 'postgresql', ?)",
                (mem_id, mem_id),
            )
            return {"facts": 1}

        with patch("fact.index_facts_for_memory", side_effect=_fake_extract):
            # Run 1: extracts all 5
            f1 = _backfill_kg_facts(conn, commit_every=2, progress_every=10)
            assert f1 == 5
            assert len(calls) == 5

            # Run 2: all unchanged -> skips all 5
            calls.clear()
            f2 = _backfill_kg_facts(conn, commit_every=2, progress_every=10)
            assert f2 == 0
            assert calls == []

            # Edit content WITHOUT changing updated_at -> must re-extract only kg-1
            with conn:
                conn.execute(
                    "UPDATE memories SET content = ? WHERE id = 'lessons/kg-1'",
                    ("Service 1 migrated from PostgreSQL to SQLite WAL storage.",),
                )
            calls.clear()
            f3 = _backfill_kg_facts(conn, commit_every=2, progress_every=10)
            assert f3 == 1
            assert calls == ["lessons/kg-1"]

            # Bump updated_at ONLY -> must re-extract only kg-2
            with conn:
                conn.execute(
                    "UPDATE memories SET updated_at = '2026-12-26T12:00:00Z' WHERE id = 'lessons/kg-2'"
                )
            calls.clear()
            f4 = _backfill_kg_facts(conn, commit_every=2, progress_every=10)
            assert f4 == 1
            assert calls == ["lessons/kg-2"]

            # Externally delete kg_facts for kg-3 -> must re-extract only kg-3
            with conn:
                conn.execute("DELETE FROM kg_facts WHERE source_memory = 'lessons/kg-3'")
            calls.clear()
            f5 = _backfill_kg_facts(conn, commit_every=2, progress_every=10)
            assert f5 == 1
            assert calls == ["lessons/kg-3"]

            # full=True -> must re-extract all 5
            calls.clear()
            f6 = _backfill_kg_facts(conn, commit_every=2, progress_every=10, full=True)
            assert f6 == 5
            assert len(calls) == 5
    finally:
        conn.close()


def test_kg_backfill_retries_failed_memory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "kg_retry.db"
    bootstrap_temp_db_clean(db_path)
    monkeypatch.setenv("MEMORY_KNOWLEDGE_GRAPH", "1")
    monkeypatch.setenv("MEMORY_LLM_EXTRACTION", "0")

    conn = sqlite3.connect(str(db_path))
    try:
        now = "2026-12-26T10:00:00Z"
        with conn:
            conn.execute(
                "INSERT INTO memories (id, content, source_file, tags, created_at, updated_at, observed_at, category, tenant_id) "
                "VALUES ('lessons/ok', 'Stable memory about Redis cache performance.', 'lessons/ok.md', '[]', ?, ?, ?, 'lessons', 'default'), "
                "('lessons/flaky', 'Flaky memory that errors on first extraction.', 'lessons/flaky.md', '[]', ?, ?, ?, 'lessons', 'default')",
                (now, now, now, now, now, now),
            )

        attempts: dict[str, int] = {}

        def _flaky_extract(c, mem_id, content):
            attempts[mem_id] = attempts.get(mem_id, 0) + 1
            if mem_id == "lessons/flaky" and attempts[mem_id] == 1:
                raise RuntimeError("transient extraction error")
            c.execute(
                "INSERT OR REPLACE INTO kg_facts (subject, predicate, object, source_memory) "
                "VALUES (?, 'mentions', 'cache', ?)",
                (mem_id, mem_id),
            )
            return {"facts": 1}

        with patch("fact.index_facts_for_memory", side_effect=_flaky_extract):
            _backfill_kg_facts(conn, commit_every=10, progress_every=10)
            _backfill_kg_facts(conn, commit_every=10, progress_every=10)

        assert attempts["lessons/ok"] == 1
        assert attempts["lessons/flaky"] == 2
    finally:
        conn.close()


def test_backfill_full_passes_full_true_to_kg_backfill(tmp_path: Path):
    from backfill import orchestrator

    db_path = tmp_path / "full_flag.db"
    source_dir = tmp_path / "md"
    source_dir.mkdir()
    bootstrap_temp_db_clean(db_path)

    seen_kwargs: dict = {}

    def _capture_kg(conn, commit_every=50, progress_every=100, **kwargs):
        seen_kwargs.update(kwargs)
        return 0

    with (
        patch.object(orchestrator, "_backfill_kg_facts", side_effect=_capture_kg),
        patch.object(orchestrator, "_backfill_vec_index_raw"),
        patch.object(orchestrator, "_backfill_chunk_vec_index_raw"),
        patch("rebuild_index.rebuild_index"),
    ):
        orchestrator.backfill_full(db_path=db_path, source_dir=source_dir)

    assert seen_kwargs.get("full") is True


def test_backfill_full_passes_force_true_to_vec_backfills(tmp_path: Path):
    from backfill import orchestrator

    db_path = tmp_path / "full_vec_force.db"
    source_dir = tmp_path / "md"
    source_dir.mkdir()
    bootstrap_temp_db_clean(db_path)

    vec_kwargs: dict = {}
    chunk_kwargs: dict = {}

    def _cap_vec(p, **kwargs):
        vec_kwargs.update(kwargs)

    def _cap_chunk(p, **kwargs):
        chunk_kwargs.update(kwargs)

    with (
        patch.object(orchestrator, "_backfill_kg_facts", return_value=0),
        patch.object(orchestrator, "_backfill_vec_index_raw", side_effect=_cap_vec),
        patch.object(orchestrator, "_backfill_chunk_vec_index_raw", side_effect=_cap_chunk),
        patch("rebuild_index.rebuild_index"),
    ):
        orchestrator.backfill_full(db_path=db_path, source_dir=source_dir)

    assert vec_kwargs.get("force") is True
    assert chunk_kwargs.get("force") is True


# ---------------------------------------------------------------------------
# _backfill_fts tests
# ---------------------------------------------------------------------------


def test_backfill_fts_batched_partial_tenant_and_search_parity(tmp_path: Path):
    db_path = tmp_path / "fts.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE memories (
                id TEXT PRIMARY KEY,
                content TEXT NOT NULL,
                tags TEXT,
                category TEXT,
                tenant_id TEXT DEFAULT 'default',
                deleted_at TEXT
            );
            CREATE VIRTUAL TABLE memories_fts USING fts5(
                id, content, tags, category, tokenize='porter unicode61'
            );
            """
        )
        rows = [
            ("lessons/a", "quantum entanglement cryptography protocol", json.dumps(["crypto"]), "lessons", "t1", None),
            ("lessons/b", "sqlite fts5 full text search optimization", json.dumps(["db"]), "lessons", "t2", None),
            ("lessons/c", "deleted memory should never appear", "[]", "lessons", "t1", "2026-01-01"),
            ("lessons/d", "hnsw incremental delta vector indexing", json.dumps(["vec"]), "lessons", "t1", None),
        ]
        with conn:
            conn.executemany("INSERT INTO memories VALUES (?, ?, ?, ?, ?, ?)", rows)

        # Tenant-scoped backfill only indexes t1 active rows
        _backfill_fts(conn, tenant_id="t1")
        assert conn.execute("SELECT COUNT(*) FROM memories_fts").fetchone()[0] == 2
        hits = conn.execute("SELECT id FROM memories_fts WHERE memories_fts MATCH 'cryptography'").fetchall()
        assert [r[0] for r in hits] == ["lessons/a"]
        assert conn.execute("SELECT id FROM memories_fts WHERE memories_fts MATCH 'sqlite'").fetchall() == []

        # Full backfill fills only missing rows (idempotent for existing t1 rows)
        _backfill_fts(conn)
        assert conn.execute("SELECT COUNT(*) FROM memories_fts").fetchone()[0] == 3
        hits = conn.execute("SELECT id FROM memories_fts WHERE memories_fts MATCH 'sqlite'").fetchall()
        assert [r[0] for r in hits] == ["lessons/b"]
        assert conn.execute("SELECT id FROM memories_fts WHERE memories_fts MATCH 'deleted'").fetchall() == []

        # Re-run is a no-op with identical search results
        _backfill_fts(conn)
        assert conn.execute("SELECT COUNT(*) FROM memories_fts").fetchone()[0] == 3
        all_ids = {r[0] for r in conn.execute("SELECT id FROM memories_fts").fetchall()}
        assert all_ids == {"lessons/a", "lessons/b", "lessons/d"}
    finally:
        conn.close()


def test_backfill_fts_external_content_rebuild(tmp_path: Path):
    from infra.fts import _create_fts5_table

    db_path = tmp_path / "fts_ext.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE memories (
                id TEXT PRIMARY KEY,
                content TEXT NOT NULL,
                tags TEXT,
                category TEXT,
                tenant_id TEXT DEFAULT 'default',
                deleted_at TEXT
            );
            """
        )
        _create_fts5_table(conn)
        with conn:
            conn.executemany(
                "INSERT INTO memories VALUES (?, ?, ?, ?, ?, ?)",
                [
                    ("lessons/live", "external content live token alpha", "[]", "lessons", "default", None),
                    ("lessons/soft", "softdeleted ghost token beta", "[]", "lessons", "default", "2026-01-01T00:00:00Z"),
                    ("lessons/empty", "", "[]", "lessons", "default", None),
                ],
            )
            # Trigger inserted live only; verify backfill stays clean even with soft-deleted & empty rows
            conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('delete-all')")
        _backfill_fts(conn)

        # 1. Only live non-empty rows are searchable and counted in docsize
        assert conn.execute(
            "SELECT id FROM memories_fts WHERE memories_fts MATCH 'alpha'"
        ).fetchall() == [("lessons/live",)]
        assert conn.execute(
            "SELECT id FROM memories_fts WHERE memories_fts MATCH 'beta'"
        ).fetchall() == []
        assert conn.execute("SELECT COUNT(*) FROM memories_fts_docsize").fetchone()[0] == 1

        # 2. Post-backfill hard-delete of soft-deleted row leaves zero ghost docsize rows
        with conn:
            conn.execute("DELETE FROM memories WHERE id = 'lessons/soft'")
        assert conn.execute("SELECT COUNT(*) FROM memories_fts_docsize").fetchone()[0] == 1

        # 3. Insert another soft-deleted row, re-run backfill, then restore it cleanly
        with conn:
            conn.execute(
                "INSERT INTO memories VALUES ('lessons/restored', 'restored delta token gamma', '[]', 'lessons', 'default', '2026-01-02T00:00:00Z')"
            )
        _backfill_fts(conn)
        assert conn.execute(
            "SELECT id FROM memories_fts WHERE memories_fts MATCH 'gamma'"
        ).fetchall() == []
        with conn:
            conn.execute("UPDATE memories SET deleted_at = NULL WHERE id = 'lessons/restored'")
        assert conn.execute(
            "SELECT id FROM memories_fts WHERE memories_fts MATCH 'gamma'"
        ).fetchall() == [("lessons/restored",)]
        assert conn.execute("SELECT COUNT(*) FROM memories_fts_docsize").fetchone()[0] == 2
    finally:
        conn.close()


def test_backfill_fts_external_content_quoted_and_multiline(tmp_path: Path):
    db_path = tmp_path / "fts_ext_quoted.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE memories (
                id TEXT PRIMARY KEY,
                content TEXT NOT NULL,
                tags TEXT,
                category TEXT,
                tenant_id TEXT DEFAULT 'default',
                deleted_at TEXT
            );
            CREATE VIRTUAL TABLE memories_fts USING fts5(
                id, content, tags, category,
                content="memories",\tcontent_rowid="rowid",
                tokenize='unicode61'
            );
            """
        )
        with conn:
            conn.executemany(
                "INSERT INTO memories VALUES (?, ?, ?, ?, ?, ?)",
                [
                    ("lessons/q1", "quoted external active token", "[]", "lessons", "default", None),
                    ("lessons/q2", "quoted external deleted token", "[]", "lessons", "default", "2026-01-01"),
                ],
            )
        _backfill_fts(conn)
        assert conn.execute(
            "SELECT id FROM memories_fts WHERE memories_fts MATCH 'active'"
        ).fetchall() == [("lessons/q1",)]
        assert conn.execute(
            "SELECT id FROM memories_fts WHERE memories_fts MATCH 'deleted'"
        ).fetchall() == []
        assert conn.execute("SELECT COUNT(*) FROM memories_fts_docsize").fetchone()[0] == 1
    finally:
        conn.close()


def test_memory_vec_incremental_with_write_vec_key_and_fk_cascade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """P1: incremental delta succeeds after _write_vec_key pre-insert & FK-cascade delete."""
    from save.pipeline import _write_vec_key

    db_path = tmp_path / "inc_prod_churn.db"
    enc = _DetEncoder(dim=32)
    es = _DetES(enc)
    _seed_memories_and_chunks(db_path, 50, enc, with_chunks=False)
    monkeypatch.setattr(rvi, "get_embedding_search", lambda: es)

    r1 = rvi.rebuild_vec_index(db_path)
    assert r1["mode"] == "full"

    now = "2026-12-26T11:00:00Z"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        with conn:
            # Real hard-delete with FK cascade removes memory_vec_keys row for m-0000
            conn.execute("DELETE FROM memories WHERE id = 'lessons/m-0000'")
            # Real save_memory pre-inserts into memory_vec_keys via _write_vec_key
            new_id = "lessons/m-saved"
            conn.execute(
                "INSERT INTO memories (id, content, source_file, tags, created_at, updated_at, observed_at, category, tenant_id) "
                "VALUES (?, ?, ?, '[]', ?, ?, ?, 'lessons', 'default')",
                (new_id, "newly saved memory via saga pipeline", f"{new_id}.md", now, now, now),
            )
            _write_vec_key(conn, new_id)
    finally:
        conn.close()

    r2 = rvi.rebuild_vec_index(db_path)
    assert r2["mode"] == "incremental"
    assert r2["n_added"] == 1
    assert r2["n_removed"] == 1
    assert r2["n_indexed"] == 50

    conn = sqlite3.connect(str(db_path))
    try:
        mem_ids = {r[0] for r in conn.execute("SELECT memory_id FROM memory_vec_keys").fetchall()}
    finally:
        conn.close()
    assert "lessons/m-0000" not in mem_ids
    assert "lessons/m-saved" in mem_ids


def test_memory_vec_concurrent_write_reconciles_without_unindexed_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """P1: concurrent save_memory + _write_vec_key during encode() never leaves unindexed vec_keys."""
    from save.pipeline import _write_vec_key

    db_path = tmp_path / "inc_concurrent.db"
    enc = _DetEncoder(dim=32)
    es = _DetES(enc)
    _seed_memories_and_chunks(db_path, 40, enc, with_chunks=False)
    monkeypatch.setattr(rvi, "get_embedding_search", lambda: es)

    assert rvi.rebuild_vec_index(db_path)["mode"] == "full"

    now = "2026-12-26T11:10:00Z"
    conn = sqlite3.connect(str(db_path))
    with conn:
        conn.execute(
            "INSERT INTO memories (id, content, source_file, tags, created_at, updated_at, observed_at, category, tenant_id) "
            "VALUES ('lessons/m-delta', 'delta memory before encode', 'lessons/m-delta.md', '[]', ?, ?, ?, 'lessons', 'default')",
            (now, now, now),
        )
    conn.close()

    injected = {"done": False}
    orig_encode = enc.encode

    def _encode_with_race(texts, **kwargs):
        out = orig_encode(texts, **kwargs)
        if not injected["done"]:
            injected["done"] = True
            c2 = sqlite3.connect(str(db_path))
            with c2:
                c2.execute(
                    "INSERT INTO memories (id, content, source_file, tags, created_at, updated_at, observed_at, category, tenant_id) "
                    "VALUES ('lessons/m-race', 'concurrently saved memory during encode', 'lessons/m-race.md', '[]', ?, ?, ?, 'lessons', 'default')",
                    (now, now, now),
                )
                _write_vec_key(c2, "lessons/m-race")
            c2.close()
        return out

    monkeypatch.setattr(enc, "encode", _encode_with_race)
    r = rvi.rebuild_vec_index(db_path)
    assert r["mode"] == "full"
    assert r["rebuild_reason"] == "concurrent_modification"
    assert r["n_indexed"] == 42

    idx, key_map = _load_vec_index_and_map(db_path, chunk=False)
    assert len(idx) == 42
    assert "lessons/m-race" in set(key_map.values())
    assert "lessons/m-delta" in set(key_map.values())


def test_memory_vec_zero_rows_and_manifest_and_budget_and_mock_recheck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """P2 + NIT: n==0 cleanup, cumulative budget, corrupt manifest types, mock recheck, contextual_enabled, atomic rollback."""
    db_path = tmp_path / "p2_vec.db"
    enc = _DetEncoder(dim=32)
    es = _DetES(enc)
    _seed_memories_and_chunks(db_path, 40, enc, with_chunks=True)
    monkeypatch.setattr(rvi, "get_embedding_search", lambda: es)

    rvi.rebuild_vec_index(db_path)
    rvi.rebuild_chunk_vec_index(db_path)
    manifest_mem = rvi._state_manifest_path(db_path, "mem")
    manifest_chunk = rvi._state_manifest_path(db_path, "chunk")

    # 1. Corrupt manifest with non-integer key / non-string hash fails closed (no crash)
    mdata = json.loads(manifest_mem.read_text(encoding="utf-8"))
    first_id = next(iter(mdata["items"]))
    bad_key_data = json.loads(json.dumps(mdata))
    bad_key_data["items"][first_id][0] = "not-an-int"
    manifest_mem.write_text(json.dumps(bad_key_data), encoding="utf-8")
    r_bad_key = rvi.rebuild_vec_index(db_path)
    assert r_bad_key["mode"] == "full"
    assert r_bad_key["rebuild_reason"] == "missing_manifest"

    mdata = json.loads(manifest_mem.read_text(encoding="utf-8"))
    bad_hash_data = json.loads(json.dumps(mdata))
    bad_hash_data["items"][first_id][1] = 12345
    manifest_mem.write_text(json.dumps(bad_hash_data), encoding="utf-8")
    r_bad_hash = rvi.rebuild_vec_index(db_path)
    assert r_bad_hash["mode"] == "full"
    assert r_bad_hash["rebuild_reason"] == "missing_manifest"

    # 2. contextual_enabled change forces full rebuild (metadata_mismatch)
    import infra.embedding_search as _es_mod

    monkeypatch.setattr(_es_mod, "_CONTEXTUAL_ENABLED", True)
    r_ctx = rvi.rebuild_vec_index(db_path)
    assert r_ctx["mode"] == "full"
    assert r_ctx["rebuild_reason"] == "metadata_mismatch"
    monkeypatch.setattr(_es_mod, "_CONTEXTUAL_ENABLED", False)
    rvi.rebuild_vec_index(db_path)

    # 3. Cumulative churn budget forces compacting full rebuild and resets counters
    mdata = json.loads(manifest_mem.read_text(encoding="utf-8"))
    mdata["cumulative_churn"] = 0.38
    mdata["incremental_cycles"] = 5
    manifest_mem.write_text(json.dumps(mdata), encoding="utf-8")
    now = "2026-12-26T12:00:00Z"
    conn = sqlite3.connect(str(db_path))
    with conn:
        conn.execute(
            "UPDATE memories SET content = 'budget trigger updated content payload' WHERE id = 'lessons/m-0001'"
        )
    conn.close()
    r_cum = rvi.rebuild_vec_index(db_path)
    assert r_cum["mode"] == "full"
    assert r_cum["rebuild_reason"] == "cumulative_churn_threshold"
    assert r_cum["cumulative_churn"] == 0.0
    assert r_cum["incremental_cycles"] == 0

    # 4. Incremental cycle budget forces compacting full rebuild
    mdata = json.loads(manifest_mem.read_text(encoding="utf-8"))
    mdata["cumulative_churn"] = 0.05
    mdata["incremental_cycles"] = rvi.INCREMENTAL_MAX_CYCLES
    manifest_mem.write_text(json.dumps(mdata), encoding="utf-8")
    conn = sqlite3.connect(str(db_path))
    with conn:
        conn.execute(
            "UPDATE memories SET content = 'cycle budget trigger payload' WHERE id = 'lessons/m-0002'"
        )
    conn.close()
    r_cyc = rvi.rebuild_vec_index(db_path)
    assert r_cyc["mode"] == "full"
    assert r_cyc["rebuild_reason"] == "incremental_cycles_threshold"

    # 5. Atomic rollback preserves previous manifest and DB tables on commit failure
    manifest_before = manifest_mem.read_text(encoding="utf-8")
    conn = sqlite3.connect(str(db_path))
    blob_before = bytes(conn.execute("SELECT index_blob FROM memory_vec_idx WHERE id = 1").fetchone()[0])
    with conn:
        conn.execute(
            "UPDATE memories SET content = 'rollback test content payload' WHERE id = 'lessons/m-0003'"
        )
        conn.execute(
            "CREATE TRIGGER abort_vec_idx BEFORE UPDATE ON memory_vec_idx "
            "BEGIN SELECT RAISE(ABORT, 'simulated commit failure'); END;"
        )
    conn.close()
    with pytest.raises(sqlite3.IntegrityError, match="simulated commit failure"):
        rvi.rebuild_vec_index(db_path)
    assert manifest_mem.read_text(encoding="utf-8") == manifest_before
    conn = sqlite3.connect(str(db_path))
    blob_after = bytes(conn.execute("SELECT index_blob FROM memory_vec_idx WHERE id = 1").fetchone()[0])
    assert blob_after == blob_before
    with conn:
        conn.execute("DROP TRIGGER abort_vec_idx")
    conn.close()

    # 6. Pre-commit _can_write_model_embeddings re-check blocks mock write inside write tx
    mock_es = _DetES(_MockEmbeddingModel(dim=32))
    monkeypatch.setattr(rvi, "get_embedding_search", lambda: mock_es)
    calls = {"n": 0}

    def _flip_mock_guard(_conn, _model):
        calls["n"] += 1
        return calls["n"] == 1  # Allowed initially, forbidden inside write tx

    monkeypatch.setattr(rvi, "_can_write_model_embeddings", _flip_mock_guard)
    r_mock_blk = rvi.rebuild_vec_index(db_path, allow_mock=True)
    assert r_mock_blk["status"] == "blocked_mock_write"
    assert calls["n"] >= 2

    # 7. Chunk orphan pruning is atomic with commit (encode failure leaves orphans intact)
    monkeypatch.setattr(rvi, "get_embedding_search", lambda: es)
    conn = sqlite3.connect(str(db_path))
    with conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("DELETE FROM memory_chunks WHERE id = 1")
        conn.execute(
            "INSERT INTO memory_chunks (id, parent_id, chunk_idx, start_offset, end_offset, content, created_at) "
            "VALUES (999, 'lessons/m-0001', 1, 0, 20, 'encode fail chunk text', ?)",
            (now,),
        )
    conn.close()

    def _boom_encode(texts, **kwargs):
        raise RuntimeError("boom during encode")

    monkeypatch.setattr(enc, "encode", _boom_encode)
    with pytest.raises(RuntimeError, match="boom during encode"):
        rvi.rebuild_chunk_vec_index(db_path)
    conn = sqlite3.connect(str(db_path))
    orphan_cnt = conn.execute(
        "SELECT COUNT(*) FROM memory_chunk_vec_keys WHERE chunk_id = 1"
    ).fetchone()[0]
    conn.close()
    assert orphan_cnt == 1

    # 8. n == 0 clears vec_idx / vec_keys and unlinks sidecar manifest for both mem and chunk
    conn = sqlite3.connect(str(db_path))
    with conn:
        conn.execute("DELETE FROM memory_chunks")
        conn.execute("DELETE FROM memories")
    conn.close()
    assert rvi.rebuild_chunk_vec_index(db_path)["n_indexed"] == 0
    assert rvi.rebuild_vec_index(db_path)["n_indexed"] == 0
    assert not manifest_mem.exists()
    assert not manifest_chunk.exists()
    conn = sqlite3.connect(str(db_path))
    assert conn.execute("SELECT COUNT(*) FROM memory_vec_idx").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM memory_vec_keys").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM memory_chunk_vec_idx").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM memory_chunk_vec_keys").fetchone()[0] == 0
    conn.close()


def test_memory_vec_multi_round_recall_parity_n500(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """NIT: multi-round incremental updates at N>=500 preserve >=0.99 top-K recall parity."""
    db_path = tmp_path / "recall_n500.db"
    enc = _DetEncoder(dim=32)
    es = _DetES(enc)
    _seed_memories_and_chunks(db_path, 500, enc, with_chunks=False)
    monkeypatch.setattr(rvi, "get_embedding_search", lambda: es)

    assert rvi.rebuild_vec_index(db_path)["mode"] == "full"
    now = "2026-12-26T12:30:00Z"

    for rnd in range(3):
        conn = sqlite3.connect(str(db_path))
        with conn:
            base = rnd * 10
            for i in range(base, base + 5):
                conn.execute(
                    "UPDATE memories SET deleted_at = ? WHERE id = ?",
                    (now, f"lessons/m-{i:04d}"),
                )
            for i in range(base + 5, base + 10):
                conn.execute(
                    "UPDATE memories SET content = ?, updated_at = ? WHERE id = ?",
                    (f"round-{rnd}-updated-{i} hnsw recall parity check", now, f"lessons/m-{i:04d}"),
                )
            for i in range(5):
                nid = f"lessons/r{rnd}-new-{i}"
                conn.execute(
                    "INSERT INTO memories (id, content, source_file, tags, created_at, updated_at, observed_at, category, tenant_id) "
                    "VALUES (?, ?, ?, '[]', ?, ?, ?, 'lessons', 'default')",
                    (nid, f"round-{rnd}-added-{i} new vector payload", f"{nid}.md", now, now, now),
                )
        conn.close()
        res = rvi.rebuild_vec_index(db_path)
        assert res["mode"] == "incremental"

    idx_inc, map_inc = _load_vec_index_and_map(db_path, chunk=False)
    res_full = rvi.rebuild_vec_index(db_path, force=True)
    assert res_full["mode"] == "full"
    idx_full, map_full = _load_vec_index_and_map(db_path, chunk=False)

    queries = enc.encode([f"n500-query-{i} python hnsw" for i in range(40)])
    overlap = _topk_overlap(idx_inc, map_inc, idx_full, map_full, queries, k=10)
    assert overlap >= 0.99, f"Expected >=0.99 recall overlap at N=500, got {overlap:.4f}"


def test_kg_backfill_r2_disabled_mode_partial_shared_and_savepoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """P1/P2: disabled short-circuit, skipped non-stamping, mode change, partial loss, shared triple, savepoint, commit failure."""
    db_path = tmp_path / "kg_r2.db"
    bootstrap_temp_db_clean(db_path)
    monkeypatch.setenv("MEMORY_LLM_EXTRACTION", "0")
    monkeypatch.setenv("MEMORY_LLM_HYBRID", "0")

    conn = sqlite3.connect(str(db_path))
    try:
        now = "2026-12-26T10:00:00Z"
        with conn:
            for mid, text in (
                ("lessons/m1", "Service alpha uses PostgreSQL and Redis for storage and cache."),
                ("lessons/m2", "Service beta shares PostgreSQL fact with service alpha note."),
                ("lessons/skip", "Filtered note that should never be watermark stamped."),
                ("lessons/zero", "Valid note producing zero facts under regex mode."),
                ("lessons/boom", "Note that inserts a partial fact before throwing an exception."),
            ):
                conn.execute(
                    "INSERT INTO memories (id, content, source_file, tags, created_at, updated_at, observed_at, category, tenant_id) "
                    "VALUES (?, ?, ?, '[]', ?, ?, ?, 'lessons', 'default')",
                    (mid, text, f"{mid}.md", now, now, now),
                )

        # 1. Disabled KG short-circuits with zero watermarks
        monkeypatch.setenv("MEMORY_KNOWLEDGE_GRAPH", "0")
        assert _backfill_kg_facts(conn) == 0
        assert conn.execute("SELECT COUNT(*) FROM kg_fact_extraction_state").fetchone()[0] == 0

        monkeypatch.setenv("MEMORY_KNOWLEDGE_GRAPH", "1")
        calls: list[str] = []

        def _extract(c, mem_id, content):
            calls.append(mem_id)
            if mem_id == "lessons/skip":
                return {"facts": 0, "skipped": True, "skip_reason": "filtered"}
            if mem_id == "lessons/zero":
                return {"facts": 0, "mode": "regex", "triples": []}
            if mem_id == "lessons/boom":
                c.execute(
                    "INSERT INTO kg_facts (subject, predicate, object, source_memory) "
                    "VALUES ('partial_subj', 'partial_pred', 'partial_obj', ?)",
                    (mem_id,),
                )
                raise RuntimeError("mid-memory failure")
            if mem_id == "lessons/m1":
                c.execute(
                    "INSERT OR REPLACE INTO kg_facts (subject, predicate, object, source_memory) "
                    "VALUES ('alpha', 'uses', 'postgres', ?)",
                    (mem_id,),
                )
                c.execute(
                    "INSERT OR REPLACE INTO kg_facts (subject, predicate, object, source_memory) "
                    "VALUES ('alpha', 'uses', 'redis', ?)",
                    (mem_id,),
                )
                return {
                    "facts": 2,
                    "mode": "regex",
                    "triples": [["alpha", "uses", "postgres"], ["alpha", "uses", "redis"]],
                }
            # m2 shares triple with m1 and reassigns source_memory to m2
            c.execute(
                "INSERT OR REPLACE INTO kg_facts (subject, predicate, object, source_memory) "
                "VALUES ('alpha', 'uses', 'postgres', ?)",
                (mem_id,),
            )
            return {
                "facts": 1,
                "mode": "regex",
                "triples": [["alpha", "uses", "postgres"]],
            }

        with patch("fact.index_facts_for_memory", side_effect=_extract):
            _backfill_kg_facts(conn, commit_every=1, progress_every=10)

            # Savepoint rolled back partial fact from lessons/boom
            assert conn.execute(
                "SELECT COUNT(*) FROM kg_facts WHERE source_memory = 'lessons/boom'"
            ).fetchone()[0] == 0
            # Filtered skip was NOT stamped
            assert conn.execute(
                "SELECT COUNT(*) FROM kg_fact_extraction_state WHERE memory_id = 'lessons/skip'"
            ).fetchone()[0] == 0

            # Run 2: m1 and m2 do NOT ping-pong even though m1 lost ownership of shared triple
            calls.clear()
            _backfill_kg_facts(conn, commit_every=10, progress_every=10)
            assert "lessons/m1" not in calls
            assert "lessons/m2" not in calls
            assert "lessons/zero" not in calls
            assert "lessons/skip" in calls  # still unstamped
            assert "lessons/boom" in calls  # retried

            # Delete 1 of 2 facts for m1 -> partial loss heals!
            with conn:
                conn.execute(
                    "DELETE FROM kg_facts WHERE subject = 'alpha' AND object = 'redis'"
                )
            calls.clear()
            _backfill_kg_facts(conn, commit_every=10, progress_every=10)
            assert "lessons/m1" in calls
            assert "lessons/m2" not in calls

            # Switching extraction policy to LLM re-extracts previously 0-fact note
            monkeypatch.setenv("MEMORY_LLM_EXTRACTION", "1")
            monkeypatch.setenv("MEMORY_LLM_HYBRID", "1")
            calls.clear()
            _backfill_kg_facts(conn, commit_every=10, progress_every=10)
            assert "lessons/zero" in calls
    finally:
        conn.close()


def test_kg_backfill_commit_failure_and_gdpr_delete_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """P1/P2: commit failure rolls back watermarks; error step does not commit; memory_delete and gdpr erase watermark rows."""
    from infra.gdpr import gdpr_erase
    from memory_delete import _remove_from_indices

    db_path = tmp_path / "kg_commit_gdpr.db"
    bootstrap_temp_db_clean(db_path)
    monkeypatch.setenv("MEMORY_KNOWLEDGE_GRAPH", "1")
    monkeypatch.setenv("MEMORY_LLM_EXTRACTION", "0")
    monkeypatch.setenv("MEMORY_LLM_HYBRID", "0")

    class _FlakyCommitConn:
        def __init__(self, real):
            self._real = real
            self.commits = 0
            self.fail_next = True

        def execute(self, *args, **kwargs):
            return self._real.execute(*args, **kwargs)

        def executescript(self, *args, **kwargs):
            return self._real.executescript(*args, **kwargs)

        def executemany(self, *args, **kwargs):
            return self._real.executemany(*args, **kwargs)

        def rollback(self):
            return self._real.rollback()

        @property
        def in_transaction(self):
            return self._real.in_transaction

        def commit(self):
            self.commits += 1
            if self.fail_next:
                self.fail_next = False
                raise sqlite3.OperationalError("database is locked")
            return self._real.commit()

    real = sqlite3.connect(str(db_path))
    try:
        now = "2026-12-26T10:00:00Z"
        with real:
            real.execute(
                "INSERT INTO memories (id, content, source_file, tags, created_at, updated_at, observed_at, category, tenant_id, data_subject_sub) "
                "VALUES ('lessons/c1', 'Memory c1 for commit failure rollback verification.', 'lessons/c1.md', '[]', ?, ?, ?, 'lessons', 'default', NULL), "
                "('lessons/t1', 'Tenant memory t1 for GDPR erasure verification.', 'lessons/t1.md', '[]', ?, ?, ?, 'lessons', 'tenant-erase', 'sub-1')",
                (now, now, now, now, now, now),
            )

        def _fake(c, mid, content):
            c.execute(
                "INSERT OR REPLACE INTO kg_facts (subject, predicate, object, source_memory) "
                "VALUES (?, 'uses', 'sqlite', ?)",
                (mid, mid),
            )
            return {"facts": 1, "triples": [[mid, "uses", "sqlite"]]}

        wrapped = _FlakyCommitConn(real)
        with patch("fact.index_facts_for_memory", side_effect=_fake):
            f_fail = _backfill_kg_facts(wrapped, commit_every=10, progress_every=10)
        assert f_fail == 0
        assert real.execute("SELECT COUNT(*) FROM kg_fact_extraction_state").fetchone()[0] == 0
        assert real.execute("SELECT COUNT(*) FROM kg_facts").fetchone()[0] == 0

        # Error steps while processed % commit_every == 0 do NOT trigger extra commits
        def _one_ok_then_err(c, mid, content):
            if mid == "lessons/c1":
                return _fake(c, mid, content)
            raise RuntimeError("boom on second")

        wrapped_err = _FlakyCommitConn(real)
        wrapped_err.fail_next = False
        with patch("fact.index_facts_for_memory", side_effect=_one_ok_then_err):
            _backfill_kg_facts(wrapped_err, commit_every=1, progress_every=10)
        # Only 1 commit (for processed=1); final commit sees 0 pending and skips
        assert wrapped_err.commits == 1

        # Succeeding run persists both watermarks
        with patch("fact.index_facts_for_memory", side_effect=_fake):
            f_ok = _backfill_kg_facts(real, commit_every=10, progress_every=10)
        assert f_ok == 1
        assert real.execute("SELECT COUNT(*) FROM kg_fact_extraction_state").fetchone()[0] == 2

        # memory_delete._remove_from_indices clears lessons/c1
        with real:
            _remove_from_indices(real, "lessons/c1")
        assert real.execute(
            "SELECT COUNT(*) FROM kg_fact_extraction_state WHERE memory_id = 'lessons/c1'"
        ).fetchone()[0] == 0

        # GDPR erasure clears tenant-erase watermark
        res = gdpr_erase(real, principal_id="admin", data_subject_sub="sub-1", tenant_id="tenant-erase")
        assert res["rows_deleted"]["kg_fact_extraction_state"] == 1
        assert real.execute(
            "SELECT COUNT(*) FROM kg_fact_extraction_state WHERE memory_id = 'lessons/t1'"
        ).fetchone()[0] == 0
    finally:
        real.close()
