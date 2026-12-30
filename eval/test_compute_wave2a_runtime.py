"""Targeted unit tests for Kernel Wave 2A:
- ONNX InferenceSession singleton & bounded SessionOptions
- Idle model eviction (deterministic, no sleep) & LRU index cache cap (max 4)
- f16 USearchVectorStore default, f32 backward-compat, atomic mmap Index.view() sidecars
- Chunked bulk model2vec rebuilds (512) & reranker micro-batching (Qwen3=8, BGE/CE=16)
- Lazy NFKC+SHA-256 on ANN misses only & chunked IN (...) (<=900) in _search_via_index
"""

from __future__ import annotations

import hashlib
import sqlite3
import sys
import threading
import time
import types
from collections import OrderedDict
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


# ---------------------------------------------------------------------------
# 1. ONNX InferenceSession singleton & bounded SessionOptions
# ---------------------------------------------------------------------------


def _make_fake_ort():
    created: list[dict] = []

    class _FakeExecutionMode:
        ORT_SEQUENTIAL = "ORT_SEQUENTIAL"
        ORT_PARALLEL = "ORT_PARALLEL"

    class _FakeSessionOptions:
        def __init__(self):
            self.log_severity_level = 0
            self.intra_op_num_threads = 0
            self.inter_op_num_threads = 0
            self.execution_mode = None
            self.enable_mem_pattern = None
            self.enable_cpu_mem_arena = None

    class _FakeInferenceSession:
        def __init__(self, path: str, sess_options=None):
            time.sleep(0.01)
            self.path = path
            self.sess_options = sess_options
            created.append({"path": path, "opts": sess_options, "session": self})

        def run(self, output_names, feed_dict):
            return [np.array([[0.95]], dtype=np.float32)]

    ort = types.ModuleType("onnxruntime")
    ort.ExecutionMode = _FakeExecutionMode
    ort.SessionOptions = _FakeSessionOptions
    ort.InferenceSession = _FakeInferenceSession
    return ort, created


def test_onnx_session_singleton_and_bounded_options(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import skill_extractor as se

    se.reset_onnx_sessions()
    model_a = tmp_path / "model_a.onnx"
    model_b = tmp_path / "model_b.onnx"
    model_a.write_bytes(b"fake-onnx-a")
    model_b.write_bytes(b"fake-onnx-b")

    ort, created = _make_fake_ort()
    monkeypatch.setenv("OMP_NUM_THREADS", "2")
    monkeypatch.delenv("MEMORY_ONNX_THREADS", raising=False)

    # Concurrent first-access for same path yields exactly one session
    results: list = []
    barrier = threading.Barrier(6)

    def worker():
        barrier.wait(timeout=5)
        results.append(se._get_onnx_session(model_a, ort))

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)

    assert len(created) == 1
    assert len({id(r) for r in results}) == 1
    opts = created[0]["opts"]
    assert opts.intra_op_num_threads == 2
    assert opts.inter_op_num_threads == 1
    assert opts.execution_mode == "ORT_SEQUENTIAL"
    assert opts.enable_mem_pattern is True
    assert opts.enable_cpu_mem_arena is False
    assert opts.log_severity_level == 3

    # Different model path gets its own cached session
    s_b = se._get_onnx_session(model_b, ort)
    assert s_b is not results[0]
    assert len(created) == 2

    # Idle eviction obeys TTL deterministically
    base_ts = se._ONNX_LAST_USED_AT
    assert se.unload_idle_onnx_sessions(idle_seconds=0, now=base_ts + 1000.0) == 0
    assert se.unload_idle_onnx_sessions(idle_seconds=60.0, now=base_ts + 30.0) == 0
    assert se.unload_idle_onnx_sessions(idle_seconds=60.0, now=base_ts + 61.0) == 2
    assert se.reset_onnx_sessions() == 0


def test_onnx_skill_worthy_reuses_singleton(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import skill_extractor as se

    se.reset_onnx_sessions()
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    (models_dir / "skill_classifier_v1.onnx").write_bytes(b"fake")
    ort, created = _make_fake_ort()
    monkeypatch.setitem(sys.modules, "onnxruntime", ort)
    monkeypatch.setattr(se, "__file__", str(tmp_path / "skill_extractor.py"))

    assert se._is_skill_worthy_onnx("run docker deploy") is True
    assert se._is_skill_worthy_onnx("setup install configure") is True
    assert len(created) == 1
    se.reset_onnx_sessions()


# ---------------------------------------------------------------------------
# 2. Idle model eviction & LRU index cache cap
# ---------------------------------------------------------------------------


def test_idle_unload_models_evicts_and_reloads(monkeypatch: pytest.MonkeyPatch) -> None:
    import infra.colbert_encoder as colbert
    import infra.embedding_search as es_mod
    import infra.reranker as rr_mod
    import infra.splade_encoder as splade
    import knowledge_graph.ner_spacy as spacy_mod
    import search.rerankers as ce_mod

    monkeypatch.setenv("MEMORY_MODEL_IDLE_UNLOAD_SECONDS", "120")
    assert es_mod._resolve_idle_unload_seconds() == 120.0
    monkeypatch.setenv("MEMORY_MODEL_IDLE_UNLOAD_SECONDS", "0")
    assert es_mod._resolve_idle_unload_seconds() == 0.0

    # Prepare embedding singleton
    es = es_mod.EmbeddingSearch()
    es._ensure_model()
    assert es.model is not None
    t0 = 1000.0
    es._last_used_at = t0

    # Prepare reranker singleton
    rr = rr_mod.Reranker()
    rr._model = object()
    rr._tokenizer = object()
    rr._backend = "bge"
    rr._device = "cpu"
    rr._load_attempted = True
    rr._last_used_at = t0

    # Prepare CE chunk model
    monkeypatch.setattr(ce_mod, "_CE_CHUNK_MODEL", object())
    monkeypatch.setattr(ce_mod, "_CE_CHUNK_LAST_USED_AT", t0)

    # Prepare SPLADE / ColBERT / spaCy
    monkeypatch.setattr(splade, "_splade_model", object())
    monkeypatch.setattr(splade, "_splade_tokenizer", object())
    monkeypatch.setattr(splade, "_splade_load_attempted", True)
    monkeypatch.setattr(splade, "_splade_last_used_at", t0)

    monkeypatch.setattr(colbert, "_colbert_model", object())
    monkeypatch.setattr(colbert, "_colbert_tokenizer", object())
    monkeypatch.setattr(colbert, "_colbert_projection", object())
    monkeypatch.setattr(colbert, "_colbert_load_attempted", True)
    monkeypatch.setattr(colbert, "_colbert_last_used_at", t0)

    monkeypatch.setattr(spacy_mod, "_SPACY_MODEL", object())
    monkeypatch.setattr(spacy_mod, "_SPACY_LAST_USED_AT", t0)

    old_es = es_mod._es_singleton
    old_rr = rr_mod._reranker_instance
    try:
        es_mod._es_singleton = es
        rr_mod._reranker_instance = rr

        # Before TTL: nothing evicted
        not_yet = es_mod.unload_idle_models(idle_seconds=60.0, now=t0 + 59.0)
        assert not any(v for v in not_yet.values())
        assert es.model is not None
        assert rr.is_loaded()

        # At/after TTL: all idle models evicted
        evicted = es_mod.unload_idle_models(idle_seconds=60.0, now=t0 + 60.0)
        assert evicted["embedding"] is True
        assert evicted["reranker"] is True
        assert evicted["ce_chunk"] is True
        assert evicted["splade"] is True
        assert evicted["colbert"] is True
        assert evicted["spacy"] is True
        assert es.model is None
        assert not rr.is_loaded()
        assert ce_mod._CE_CHUNK_MODEL is None
        assert splade._splade_model is None
        assert colbert._colbert_model is None
        assert spacy_mod._SPACY_MODEL is None

        # Transparent reload on next call
        assert es._ensure_model() is True
        assert es.model is not None
    finally:
        es_mod._es_singleton = old_es
        rr_mod._reranker_instance = old_rr


def test_index_caches_are_lru_capped_at_4() -> None:
    from infra.embedding_search import EmbeddingSearch

    es = EmbeddingSearch()
    assert isinstance(es._vec_index_cache, OrderedDict)
    assert isinstance(es._chunk_index_cache, OrderedDict)
    assert es._vec_index_cache_max == 4
    assert es._chunk_index_cache_max == 4

    for cache, cap in (
        (es._vec_index_cache, es._vec_index_cache_max),
        (es._chunk_index_cache, es._chunk_index_cache_max),
    ):
        for i in range(6):
            es._index_cache_put(cache, f"db{i}", (f"idx{i}", {"i": i}), cap)
            if i == 3:
                # Touch db0 so db1 becomes the LRU entry
                assert es._index_cache_get(cache, "db0") is not None
        assert len(cache) == 4
        assert "db0" in cache
        assert "db1" not in cache
        assert "db2" not in cache
        assert "db3" in cache and "db4" in cache and "db5" in cache


# ---------------------------------------------------------------------------
# 3. f16 USearchVectorStore + content-addressed mmap Index.view() sidecars
# ---------------------------------------------------------------------------


def test_usearch_f16_default_and_f32_backward_compat(tmp_path: Path) -> None:
    from usearch.index import Index, ScalarKind

    from infra.vector_store import USearchVectorStore

    store = USearchVectorStore(ndim=4, metric="cos")
    assert store.dtype == "f16"
    assert store._idx is not None
    assert store._idx.dtype == ScalarKind.F16
    store.add(1, [1.0, 0.0, 0.0, 0.0])
    store.add(2, [0.0, 1.0, 0.0, 0.0])
    hits = store.search([1.0, 0.0, 0.0, 0.0], k=1)
    assert hits[0].key == 1

    # Save & view via mmap
    sidecar = tmp_path / "idx_f16.usearch"
    store.save_to_file(sidecar)
    viewed = USearchVectorStore.view(sidecar, ndim=4, metric="cos")
    assert viewed.search([0.0, 1.0, 0.0, 0.0], k=1)[0].key == 2

    # Legacy f32 blob loads cleanly into default USearchVectorStore.load
    legacy = Index(ndim=4, metric="cos", dtype="f32")
    legacy.add(np.array([42], dtype=np.int64), np.array([[0.0, 0.0, 1.0, 0.0]], dtype=np.float32), threads=1)
    legacy_blob = legacy.save()
    loaded = USearchVectorStore.load(legacy_blob, ndim=4, metric="cos")
    assert loaded._idx is not None
    assert loaded._idx.dtype == ScalarKind.F32
    assert loaded.search([0.0, 0.0, 1.0, 0.0], k=1)[0].key == 42


def test_mmap_sidecar_atomic_traversal_and_corruption_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from usearch.index import Index

    from infra.vector_store import (
        _sidecar_dir_for_db,
        _sidecar_path,
        load_usearch_index_with_mmap,
    )

    assert _sidecar_dir_for_db(":memory:") is None
    assert _sidecar_dir_for_db("file::memory:?cache=shared") is None

    sidecar_dir = tmp_path / ".usearch_cache"
    with pytest.raises(ValueError):
        _sidecar_path(sidecar_dir, "vec", "../../etc/passwd")

    idx = Index(ndim=4, metric="cos", dtype="f16")
    idx.add(np.array([7, 8], dtype=np.int64), np.array([[1, 0, 0, 0], [0, 1, 0, 0]], dtype=np.float32), threads=1)
    blob = idx.save()
    expected_digest = hashlib.sha256(blob).hexdigest()[:24]

    loaded = load_usearch_index_with_mmap(
        blob, ndim=4, metric="cos", dtype="f16", sidecar_dir=sidecar_dir, prefix="vec"
    )
    assert loaded.search(np.array([1, 0, 0, 0], dtype=np.float32), 1, threads=1).keys.tolist() == [7]
    expected_file = sidecar_dir / f"vec-{expected_digest}.usearch"
    assert expected_file.exists()
    assert not list(sidecar_dir.glob(".tmp-*"))

    # Disable mmap -> works without creating new sidecars
    monkeypatch.setenv("MEMORY_USEARCH_MMAP", "0")
    no_mmap_dir = tmp_path / "no_mmap"
    loaded2 = load_usearch_index_with_mmap(
        blob, ndim=4, metric="cos", dtype="f16", sidecar_dir=no_mmap_dir, prefix="vec"
    )
    assert loaded2.search(np.array([0, 1, 0, 0], dtype=np.float32), 1, threads=1).keys.tolist() == [8]
    assert not no_mmap_dir.exists()

    # Corrupt sidecar / failing view() -> falls back cleanly to in-memory load
    monkeypatch.setenv("MEMORY_USEARCH_MMAP", "1")
    with patch.object(Index, "view", side_effect=OSError("mmap unsupported")):
        loaded3 = load_usearch_index_with_mmap(
            blob, ndim=4, metric="cos", dtype="f16", sidecar_dir=tmp_path / "fb", prefix="vec"
        )
    assert loaded3.search(np.array([1, 0, 0, 0], dtype=np.float32), 1, threads=1).keys.tolist() == [7]


# ---------------------------------------------------------------------------
# 4. Chunking bulk model2vec rebuilds & reranker forward passes
# ---------------------------------------------------------------------------


def test_index_embeddings_batch_chunks_at_512(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from infra.embedding_search import EmbeddingSearch

    monkeypatch.delenv("MEMORY_EMBED_REBUILD_CHUNK_SIZE", raising=False)
    conn = sqlite3.connect(str(tmp_path / "bulk.db"))
    conn.execute(
        "CREATE TABLE memory_embeddings ("
        "memory_id TEXT, content_hash TEXT, embedding BLOB, "
        "model_revision TEXT, dim INTEGER, updated_at REAL, "
        "PRIMARY KEY (memory_id, content_hash, model_revision))"
    )
    es = EmbeddingSearch()
    es._ensure_model()

    encode_calls: list[int] = []
    orig_encode = es.model.encode

    def spy_encode(texts, *args, **kwargs):
        encode_calls.append(len(texts))
        return orig_encode(texts)

    with patch.object(es.model, "encode", side_effect=spy_encode):
        items = [(f"m{i}", f"content number {i}") for i in range(1100)]
        written = es.index_embeddings_batch(conn, items)

    assert written == 1100
    assert encode_calls == [512, 512, 76]
    assert conn.execute("SELECT COUNT(*) FROM memory_embeddings").fetchone()[0] == 1100
    conn.close()


def test_reranker_micro_batching_qwen3_bge_and_ce(monkeypatch: pytest.MonkeyPatch) -> None:
    import infra.reranker as rr_mod
    import search.rerankers as ce_mod

    monkeypatch.delenv("MEMORY_RERANKER_DISABLED", raising=False)
    monkeypatch.delenv("MEMORY_RERANKER_QWEN3_BATCH", raising=False)
    monkeypatch.delenv("MEMORY_RERANKER_BGE_BATCH", raising=False)
    monkeypatch.delenv("MEMORY_CE_BATCH_SIZE", raising=False)

    # Fake torch module
    fake_torch = types.ModuleType("torch")

    class _NoGrad:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    fake_torch.no_grad = lambda: _NoGrad()
    fake_torch.exp = lambda arr: _FakeTensor(np.exp(arr._arr))
    monkeypatch.setitem(sys.modules, "torch", fake_torch)

    class _FakeTensor:
        def __init__(self, arr: np.ndarray):
            self._arr = arr

        def to(self, device):
            return self

        def squeeze(self, axis):
            return _FakeTensor(np.squeeze(self._arr, axis=axis))

        def float(self):
            return self

        def cpu(self):
            return self

        def tolist(self):
            return self._arr.tolist()

        def __getitem__(self, item):
            return _FakeTensor(self._arr[item])

        def __add__(self, other):
            return _FakeTensor(self._arr + other._arr)

        def __truediv__(self, other):
            return _FakeTensor(self._arr / other._arr)

        def __array__(self, dtype=None):
            return np.asarray(self._arr, dtype=dtype)

    # Qwen3 micro-batch = 8
    q_sizes: list[int] = []

    class _FakeQwenTok:
        unk_token_id = 0

        def convert_tokens_to_ids(self, tok):
            return 1 if tok == "yes" else 2

        def __call__(self, texts, **kwargs):
            q_sizes.append(len(texts))
            return {"input_ids": _FakeTensor(np.zeros((len(texts), 3), dtype=np.int64))}

    class _FakeQwenModel:
        def __call__(self, **enc):
            n = enc["input_ids"]._arr.shape[0]
            logits = np.zeros((n, 3, 4), dtype=np.float32)
            logits[:, -1, 1] = 2.0  # yes
            logits[:, -1, 2] = 0.0  # no
            return types.SimpleNamespace(logits=_FakeTensor(logits))

    rr = rr_mod.Reranker()
    rr._model = _FakeQwenModel()
    rr._tokenizer = _FakeQwenTok()
    rr._backend = "qwen3"
    rr._device = "cpu"
    q_scores = rr._score_qwen3("q", [f"doc {i}" for i in range(17)])
    assert q_scores is not None and len(q_scores) == 17
    assert q_sizes == [8, 8, 1]

    # BGE micro-batch = 16
    b_sizes: list[int] = []

    class _FakeEnc(dict):
        def to(self, device):
            return self

    class _FakeBgeTok:
        def __call__(self, pairs, **kwargs):
            b_sizes.append(len(pairs))
            return _FakeEnc(input_ids=np.zeros((len(pairs), 2), dtype=np.int64))

    class _FakeBgeModel:
        def __call__(self, **enc):
            n = enc["input_ids"].shape[0]
            return types.SimpleNamespace(logits=_FakeTensor(np.arange(n, dtype=np.float32).reshape(n, 1)))

    rr._model = _FakeBgeModel()
    rr._tokenizer = _FakeBgeTok()
    rr._backend = "bge"
    b_scores = rr._score_bge("q", [f"doc {i}" for i in range(33)])
    assert b_scores is not None and len(b_scores) == 33
    assert b_sizes == [16, 16, 1]

    # CE chunk rerank uses batch_size=16 by default
    assert ce_mod._resolve_ce_micro_batch() == 16
    monkeypatch.setenv("MEMORY_CE_BATCH_SIZE", "12")
    assert ce_mod._resolve_ce_micro_batch() == 12
    monkeypatch.delenv("MEMORY_CE_BATCH_SIZE", raising=False)

    fake_ce = MagicMock()
    fake_ce.predict.side_effect = lambda pairs, **kwargs: [0.5] * len(pairs)
    monkeypatch.setattr(ce_mod, "_get_ce_chunk_model", lambda: fake_ce)
    ce_mod.clear_reranker_caches()
    scored = [
        (f"id{i}", f"some document content number {i} alpha beta", "s.md", "[]", 0.0, i, 0.2 + i * 0.01, 1.0, 0.5, 0, 0.0, None)
        for i in range(10)
    ]
    ce_mod._apply_ce_chunk_rerank("alpha beta query", scored, top_k=10)
    assert fake_ce.predict.called
    assert fake_ce.predict.call_args.kwargs["batch_size"] == 16


# ---------------------------------------------------------------------------
# 5. Lazy NFKC+SHA-256 on ANN misses only & chunked IN (...) (<=900)
# ---------------------------------------------------------------------------


def _build_indexed_db(db_path: Path, n_rows: int, dim: int = 8, omit_cached: set[int] | None = None):
    from usearch.index import Index

    omit_cached = omit_cached or set()
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE memories (
            id TEXT PRIMARY KEY,
            content TEXT,
            source_file TEXT,
            tags TEXT,
            tenant_id TEXT DEFAULT 'default',
            deleted_at REAL
        );
        CREATE TABLE memory_embeddings (
            memory_id TEXT PRIMARY KEY,
            content_hash TEXT,
            embedding BLOB,
            model_revision TEXT,
            dim INTEGER,
            updated_at REAL,
            tenant_id TEXT DEFAULT 'default'
        );
        CREATE TABLE memory_vec_keys (
            key INTEGER PRIMARY KEY,
            memory_id TEXT UNIQUE
        );
        """
    )
    rng = np.random.RandomState(7)
    vecs = rng.randn(n_rows, dim).astype(np.float32)
    vecs /= np.linalg.norm(vecs, axis=1, keepdims=True)
    keys = np.arange(1, n_rows + 1, dtype=np.int64)

    idx = Index(ndim=dim, metric="cos", dtype="f16")
    idx.add(keys, vecs, threads=1)

    mem_rows = []
    key_rows = []
    emb_rows = []
    for i in range(n_rows):
        mid = f"mem-{i}"
        mem_rows.append((mid, f"memory content {i}", "src.md", "[]", "default", None))
        key_rows.append((i + 1, mid))
        if i not in omit_cached:
            emb_rows.append((mid, "precomputed", vecs[i].tobytes(), "mock-8d", dim, time.time(), "default"))
    conn.executemany("INSERT INTO memories VALUES (?, ?, ?, ?, ?, ?)", mem_rows)
    conn.executemany("INSERT INTO memory_vec_keys VALUES (?, ?)", key_rows)
    conn.executemany("INSERT INTO memory_embeddings VALUES (?, ?, ?, ?, ?, ?, ?)", emb_rows)
    conn.commit()
    meta = {
        "n_vectors": n_rows,
        "dim": dim,
        "metric": "cos",
        "quantization": "f16",
        "built_at": time.time(),
        "blob_len": len(idx.save()),
        "model_id": "mock",
    }
    return conn, idx, meta, vecs


def test_search_via_index_lazy_hash_on_misses_only(tmp_path: Path) -> None:
    import infra.embedding_search as es_mod

    db_path = tmp_path / "lazy.db"
    es = es_mod.EmbeddingSearch()
    es.np = np
    es.model = es_mod._MockEmbeddingModel(dim=8)
    es._model_revision = "mock-8d"
    es._model_loaded = True

    # 1. All cache hits -> 0 calls to _cache_text / _content_hash
    conn, idx, meta, _vecs = _build_indexed_db(db_path, n_rows=20, dim=8)
    with (
        patch.object(es_mod, "_cache_text", wraps=es_mod._cache_text) as spy_norm,
        patch.object(es_mod, "_content_hash", wraps=es_mod._content_hash) as spy_hash,
    ):
        res = es._search_via_index(idx, meta, conn, "query", limit=5, tenant_id="default")
    assert isinstance(res, list) and len(res) == 5
    assert spy_norm.call_count == 0
    assert spy_hash.call_count == 0
    conn.close()

    # 2. Exactly 3 cache misses -> exactly 3 calls to _cache_text / _content_hash
    db_path2 = tmp_path / "lazy_miss.db"
    conn2, idx2, meta2, _ = _build_indexed_db(db_path2, n_rows=20, dim=8, omit_cached={2, 5, 9})
    with (
        patch.object(es_mod, "_cache_text", wraps=es_mod._cache_text) as spy_norm2,
        patch.object(es_mod, "_content_hash", wraps=es_mod._content_hash) as spy_hash2,
    ):
        res2 = es._search_via_index(idx2, meta2, conn2, "query", limit=5, tenant_id="default")
    assert isinstance(res2, list) and len(res2) == 5
    assert spy_norm2.call_count == 3
    assert spy_hash2.call_count == 3
    conn2.close()


def test_search_via_index_chunks_in_clauses_over_999(tmp_path: Path) -> None:
    import infra.embedding_search as es_mod

    db_path = tmp_path / "chunk_in.db"
    es = es_mod.EmbeddingSearch()
    es.np = np
    es.model = es_mod._MockEmbeddingModel(dim=8)
    es._model_revision = "mock-8d"
    es._model_loaded = True

    conn, idx, meta, _vecs = _build_indexed_db(db_path, n_rows=1205, dim=8)
    # limit=250 forces ann_k=1205 (> SQLite's 999 variable limit)
    res = es._search_via_index(idx, meta, conn, "query", limit=250, tenant_id="default")
    assert isinstance(res, list)
    assert len(res) == 250
    scores = [r["score"] for r in res]
    assert scores == sorted(scores, reverse=True)
    conn.close()


# ---------------------------------------------------------------------------
# 6. Wave 2 R1 remediation regression tests (P1-3, P1-4, P2-2, P2-5, P2-6, NIT-2)
# ---------------------------------------------------------------------------


def test_p1_3_save_to_file_always_overwrites_same_size(tmp_path: Path) -> None:
    from infra.vector_store import USearchVectorStore

    target = tmp_path / "idx.usearch"
    s1 = USearchVectorStore(ndim=4, metric="cos")
    s1.add(1, [1.0, 0.0, 0.0, 0.0])
    s1.add(2, [0.0, 1.0, 0.0, 0.0])
    blob1 = s1.save()
    s1.save_to_file(target)

    # Rebuild with identical count/ndim/dtype -> identical serialized byte length
    s2 = USearchVectorStore(ndim=4, metric="cos")
    s2.add(10, [0.0, 0.0, 1.0, 0.0])
    s2.add(20, [0.0, 0.0, 0.0, 1.0])
    blob2 = s2.save()
    assert len(blob1) == len(blob2)
    s2.save_to_file(target)

    reloaded = USearchVectorStore.view(target, ndim=4, metric="cos")
    assert reloaded.search([0.0, 0.0, 1.0, 0.0], k=1)[0].key == 10


def test_p2_5_dtype_sync_from_blob_and_sidecar_mtime_and_db_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    from usearch.index import Index

    from infra.vector_store import (
        USearchVectorStore,
        from_blob,
        get_vector_store,
        load_usearch_index_with_mmap,
    )

    legacy = Index(ndim=4, metric="cos", dtype="f32")
    legacy.add(np.array([1], dtype=np.int64), np.array([[1.0, 0.0, 0.0, 0.0]], dtype=np.float32), threads=1)
    legacy_blob = legacy.save()

    restored = from_blob("usearch", legacy_blob, ndim=4, metric="cos")
    assert isinstance(restored, USearchVectorStore)
    assert restored.dtype == "f32"

    explicit = get_vector_store("usearch", ndim=4, metric="cos", dtype="f32")
    assert isinstance(explicit, USearchVectorStore)
    assert explicit.dtype == "f32"

    # Shared cache dir with retention=1 keeps separate DBs' active sidecars
    monkeypatch.setenv("MEMORY_USEARCH_SIDECAR_MAX", "1")
    monkeypatch.setenv("MEMORY_USEARCH_MMAP", "1")
    shared_dir = tmp_path / "shared_cache"
    db_a = tmp_path / "a.db"
    db_b = tmp_path / "b.db"
    load_usearch_index_with_mmap(
        legacy_blob, ndim=4, metric="cos", dtype="f32", sidecar_dir=shared_dir, prefix="vec", db_path=db_a
    )
    load_usearch_index_with_mmap(
        legacy_blob, ndim=4, metric="cos", dtype="f32", sidecar_dir=shared_dir, prefix="vec", db_path=db_b
    )
    sidecars = sorted(shared_dir.glob("vec-*.usearch"))
    assert len(sidecars) == 2

    # Cache hit refreshes mtime
    old_ts = 1_600_000_000.0
    for sc in sidecars:
        os.utime(sc, (old_ts, old_ts))
    load_usearch_index_with_mmap(
        legacy_blob, ndim=4, metric="cos", dtype="f32", sidecar_dir=shared_dir, prefix="vec", db_path=db_a
    )
    mtimes = {sc.name: sc.stat().st_mtime for sc in sidecars}
    assert any(m > old_ts for m in mtimes.values())
    assert any(m == old_ts for m in mtimes.values())


def test_p1_4_idle_eviction_skips_inflight_and_locks_fast_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import infra.colbert_encoder as colbert
    import infra.embedding_search as es_mod
    import infra.reranker as rr_mod
    import infra.splade_encoder as splade
    import knowledge_graph.ner_spacy as spacy_mod
    import search.rerankers as ce_mod

    t0 = 100.0
    t_expired = 1000.0

    # EmbeddingSearch skips eviction while _in_flight > 0
    es = es_mod.EmbeddingSearch()
    es.model = object()
    es._model_loaded = True
    es._last_used_at = t0
    es._in_flight = 1
    assert es.unload_if_idle(idle_seconds=10.0, now=t_expired) is False
    assert es.model is not None
    es._in_flight = 0
    assert es.unload_if_idle(idle_seconds=10.0, now=t_expired) is True
    assert es.model is None

    # Reranker skips eviction while _in_flight > 0
    rr = rr_mod.Reranker()
    rr._model = object()
    rr._tokenizer = object()
    rr._backend = "bge"
    rr._device = "cpu"
    rr._last_used_at = t0
    rr._in_flight = 1
    assert rr.unload_if_idle(idle_seconds=10.0, now=t_expired) is False
    assert rr.is_loaded()
    rr._in_flight = 0
    assert rr.unload_if_idle(idle_seconds=10.0, now=t_expired) is True
    assert not rr.is_loaded()

    # ColBERT, SPLADE, CE chunk, spaCy skip eviction while in-flight
    monkeypatch.setattr(colbert, "_colbert_model", object())
    monkeypatch.setattr(colbert, "_colbert_tokenizer", object())
    monkeypatch.setattr(colbert, "_colbert_projection", object())
    monkeypatch.setattr(colbert, "_colbert_last_used_at", t0)
    monkeypatch.setattr(colbert, "_colbert_in_flight", 1)
    assert colbert.unload_idle_colbert_model(idle_seconds=10.0, now=t_expired) is False
    monkeypatch.setattr(colbert, "_colbert_in_flight", 0)
    assert colbert.unload_idle_colbert_model(idle_seconds=10.0, now=t_expired) is True

    monkeypatch.setattr(splade, "_splade_model", object())
    monkeypatch.setattr(splade, "_splade_tokenizer", object())
    monkeypatch.setattr(splade, "_splade_last_used_at", t0)
    monkeypatch.setattr(splade, "_splade_in_flight", 1)
    assert splade.unload_idle_splade_model(idle_seconds=10.0, now=t_expired) is False
    monkeypatch.setattr(splade, "_splade_in_flight", 0)
    assert splade.unload_idle_splade_model(idle_seconds=10.0, now=t_expired) is True

    monkeypatch.setattr(ce_mod, "_CE_CHUNK_MODEL", object())
    monkeypatch.setattr(ce_mod, "_CE_CHUNK_LAST_USED_AT", t0)
    monkeypatch.setattr(ce_mod, "_CE_CHUNK_IN_FLIGHT", 1)
    assert ce_mod.unload_idle_ce_chunk_model(idle_seconds=10.0, now=t_expired) is False
    monkeypatch.setattr(ce_mod, "_CE_CHUNK_IN_FLIGHT", 0)
    assert ce_mod.unload_idle_ce_chunk_model(idle_seconds=10.0, now=t_expired) is True

    monkeypatch.setattr(spacy_mod, "_SPACY_MODEL", object())
    monkeypatch.setattr(spacy_mod, "_SPACY_LAST_USED_AT", t0)
    monkeypatch.setattr(spacy_mod, "_SPACY_IN_FLIGHT", 1)
    assert spacy_mod.unload_idle_spacy_model(idle_seconds=10.0, now=t_expired) is False
    monkeypatch.setattr(spacy_mod, "_SPACY_IN_FLIGHT", 0)
    assert spacy_mod.unload_idle_spacy_model(idle_seconds=10.0, now=t_expired) is True


def test_p2_2_idle_sweeper_ignores_unittest_and_stops_cleanly() -> None:
    import os
    import subprocess

    env = dict(os.environ)
    env.pop("PYTEST_CURRENT_TEST", None)
    env.pop("MEMORY_DISABLE_IDLE_SWEEPER", None)
    env["MEMORY_MODEL_IDLE_UNLOAD_SECONDS"] = "120"
    out = subprocess.check_output(
        [
            sys.executable,
            "-c",
            "import unittest, infra.embedding_search as es; "
            "assert 'unittest' in __import__('sys').modules; "
            "es._start_idle_model_sweeper_if_needed(); "
            "started = es._idle_sweeper_started; "
            "es._stop_idle_model_sweeper(); "
            "print(started, es._idle_sweeper_stop.is_set())",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        text=True,
    ).strip()
    assert out == "True True"


def test_p2_6_chunked_embedding_writes_atomic_savepoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from infra.embedding_search import EmbeddingSearch

    monkeypatch.setenv("MEMORY_EMBED_REBUILD_CHUNK_SIZE", "10")
    conn = sqlite3.connect(str(tmp_path / "atomic_bulk.db"))
    conn.execute(
        "CREATE TABLE memory_embeddings ("
        "memory_id TEXT PRIMARY KEY, content_hash TEXT, embedding BLOB, "
        "model_revision TEXT, dim INTEGER, updated_at REAL)"
    )
    conn.execute(
        "CREATE TABLE memory_chunk_embeddings ("
        "chunk_id TEXT PRIMARY KEY, parent_id TEXT, content_hash TEXT, "
        "embedding BLOB, model_revision TEXT, dim INTEGER, updated_at REAL)"
    )
    es = EmbeddingSearch()
    es._ensure_model()
    orig_encode = es.model.encode

    calls = 0

    def fail_on_second(texts, *args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("mid-batch boom")
        return orig_encode(texts)

    with patch.object(es.model, "encode", side_effect=fail_on_second):
        items = [(f"m{i}", f"content {i}") for i in range(25)]
        assert es.index_embeddings_batch(conn, items) == 0
    assert conn.execute("SELECT COUNT(*) FROM memory_embeddings").fetchone()[0] == 0

    calls = 0
    with patch.object(es.model, "encode", side_effect=fail_on_second):
        chunks = [{"chunk_id": f"c{i}", "parent_id": f"m{i}", "content": f"chunk {i}"} for i in range(25)]
        assert es.index_chunk_embeddings_batch(conn, chunks) == 0
    assert conn.execute("SELECT COUNT(*) FROM memory_chunk_embeddings").fetchone()[0] == 0
    conn.close()


def test_nit_2_onnx_session_mtime_lru_and_per_key_idle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    import skill_extractor as se

    se.reset_onnx_sessions()
    monkeypatch.setattr(se, "_ONNX_SESSIONS_MAX", 2)
    ort, created = _make_fake_ort()

    m1 = tmp_path / "m1.onnx"
    m2 = tmp_path / "m2.onnx"
    m3 = tmp_path / "m3.onnx"
    m1.write_bytes(b"v1")
    m2.write_bytes(b"m2")
    m3.write_bytes(b"m3")

    s1 = se._get_onnx_session(m1, ort)
    assert se._get_onnx_session(m1, ort) is s1
    assert len(created) == 1

    # Modifying artifact on disk invalidates stale session
    m1.write_bytes(b"v2-updated")
    os.utime(m1, (time.time() + 10, time.time() + 10))
    s1_new = se._get_onnx_session(m1, ort)
    assert s1_new is not s1
    assert len(created) == 2

    # LRU cap of 2 evicts oldest when inserting 3rd distinct model
    se._get_onnx_session(m2, ort)
    se._get_onnx_session(m3, ort)
    assert len(se._ONNX_SESSIONS) == 2

    # Per-key idle eviction drops only stale entry
    keys = list(se._ONNX_SESSIONS.keys())
    se._ONNX_SESSION_LAST_USED[keys[0]] = 100.0
    se._ONNX_SESSION_LAST_USED[keys[1]] = 500.0
    evicted = se.unload_idle_onnx_sessions(idle_seconds=60.0, now=520.0)
    assert evicted == 1
    assert len(se._ONNX_SESSIONS) == 1
    assert keys[1] in se._ONNX_SESSIONS
    se.reset_onnx_sessions()
