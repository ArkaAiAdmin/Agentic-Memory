"""Isolation tests for Rule 8 prod-DB connect guard and mock embedding protections."""

from __future__ import annotations

import hashlib
import sqlite3
import sys
import unittest
from importlib import import_module
from pathlib import Path
from unittest import mock
from urllib.parse import quote

import numpy as np
import pytest

from eval._fixtures import bootstrap_temp_db_clean
from eval.test_safety_wiring import _ProdDBGuarded
from infra.embedding_search import (
    MOCK_MODEL_REVISION,
    MODEL_REVISION,
    EmbeddingSearch,
    _MockEmbeddingModel,
    _cache_text,
    _content_hash,
)


def _load_conftest():
    conftest_path = Path(__file__).resolve().parent / "conftest.py"
    loaded = sys.modules.get("conftest")
    if loaded is not None and Path(getattr(loaded, "__file__", "")).resolve() == conftest_path:
        return loaded
    return import_module("eval.conftest")


class _ProdPathProxyConn:
    """Delegate sqlite3 calls to a real in-memory DB while simulating a prod file path."""

    def __init__(self, inner: sqlite3.Connection, fake_path: str):
        self._inner = inner
        self._fake_path = fake_path

    def execute(self, sql, *args, **kwargs):
        if isinstance(sql, str) and sql.strip().upper().startswith("PRAGMA DATABASE_LIST"):
            return _FakeCursor([(0, "main", self._fake_path)])
        return self._inner.execute(sql, *args, **kwargs)

    def executemany(self, *args, **kwargs):
        return self._inner.executemany(*args, **kwargs)

    def commit(self):
        return self._inner.commit()


class _FakeCursor:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _DimModel:
    def __init__(self, dim: int):
        self.dim = dim
        self.calls = 0

    def encode(self, texts, *args, **kwargs):
        self.calls += 1
        vecs = []
        for t in texts:
            seed = int(hashlib.sha256(str(t).encode("utf-8")).hexdigest()[:8], 16)
            rng = np.random.default_rng(seed + self.dim)
            v = rng.normal(size=self.dim).astype(np.float32)
            v /= max(float(np.linalg.norm(v)), 1e-8)
            vecs.append(v)
        return np.stack(vecs)


def _insert_memory(conn: sqlite3.Connection, mid: str, content: str, tenant_id: str = "default") -> None:
    now = "2026-12-26T00:00:00Z"
    conn.execute(
        "INSERT INTO memories (id, content, source_file, tags, created_at, updated_at, observed_at, tenant_id) "
        "VALUES (?, ?, ?, '[]', ?, ?, ?, ?)",
        (mid, content, f"{mid}.md", now, now, now, tenant_id),
    )
    conn.commit()


def _make_es_with_model(model, rev: str = MODEL_REVISION) -> EmbeddingSearch:
    es = EmbeddingSearch.__new__(EmbeddingSearch)
    es.np = np
    es.model = model
    es._model_revision = rev
    es._model_loaded = True
    es._model_load_failed = False
    es._QUERY_CACHE_ENABLED = False
    es._query_cache = {}
    es._QUERY_CACHE_MAX = 128
    return es


def test_conftest_blocks_non_readonly_prod_db_connections():
    cf = _load_conftest()
    home = Path.home()
    prod_paths = [
        str(home / ".config" / "agentic-memory" / "memory" / "memory.db"),
        str(home / ".config" / "agentic-memory" / "memory" / "journal.db"),
        str(home / "Library" / "Application Support" / "AgenticMemory" / "data" / "memory.db"),
        str(home / "Library" / "Application Support" / "AgenticMemory" / "memory" / "memory.db"),
    ]
    sentinel = object()
    with mock.patch.object(cf, "_ami_original_connect", return_value=sentinel):
        for p in prod_paths:
            with pytest.raises(RuntimeError, match="Rule 8"):
                sqlite3.connect(p)
            # bytes path must also be blocked
            with pytest.raises(RuntimeError, match="Rule 8"):
                sqlite3.connect(p.encode("utf-8"))
            # mode=rw URI must be blocked
            with pytest.raises(RuntimeError, match="Rule 8"):
                sqlite3.connect(f"file:{quote(p, safe='/')}?mode=rw", uri=True)
            # duplicate mode=ro&mode=rw must be blocked
            with pytest.raises(RuntimeError, match="Rule 8"):
                sqlite3.connect(f"file:{quote(p, safe='/')}?mode=ro&mode=rw", uri=True)
            # bytes URI with mode=rw must be blocked
            with pytest.raises(RuntimeError, match="Rule 8"):
                sqlite3.connect(f"file:{quote(p, safe='/')}?mode=rw".encode("utf-8"), uri=True)
            # mode=ro without uri=True must be blocked
            with pytest.raises(RuntimeError, match="Rule 8"):
                sqlite3.connect(f"file:{quote(p, safe='/')}?mode=ro")
            # Proper read-only URI (str and bytes) must be allowed
            assert sqlite3.connect(f"file:{quote(p, safe='/')}?mode=ro", uri=True) is sentinel
            assert sqlite3.connect(f"file:{quote(p, safe='/')}?mode=ro".encode("utf-8"), uri=True) is sentinel


def test_conftest_allows_temp_and_memory_dbs(tmp_path: Path):
    mem_conn = sqlite3.connect(":memory:")
    try:
        assert mem_conn.execute("SELECT 1").fetchone()[0] == 1
    finally:
        mem_conn.close()

    tmp_db = tmp_path / "isolated.db"
    conn = sqlite3.connect(str(tmp_db))
    try:
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
        conn.commit()
        assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 0
    finally:
        conn.close()


def test_conftest_allows_prod_db_only_for_matching_guarded_path():
    cf = _load_conftest()
    guarded_prod = Path.home() / ".config" / "agentic-memory" / "memory" / "memory.db"
    other_prod = Path.home() / ".config" / "agentic-memory" / "memory" / "journal.db"
    sentinel = object()

    class _DummyGuarded(_ProdDBGuarded):
        def runTest(self):
            pass

    guard = _DummyGuarded(methodName="runTest")
    guard._guarded_db_path = guarded_prod
    with mock.patch.object(cf, "_ami_original_connect", return_value=sentinel):
        def _run_inside(self):
            assert sqlite3.connect(str(guarded_prod)) is sentinel
            with pytest.raises(RuntimeError, match="Rule 8"):
                sqlite3.connect(str(other_prod))

        _run_inside(guard)


def test_mock_embedding_model_uses_distinct_revision():
    mock_model = _MockEmbeddingModel(dim=128)
    assert mock_model.is_mock is True
    assert mock_model.model_revision == MOCK_MODEL_REVISION == "mock-128d"
    assert mock_model.model_revision != MODEL_REVISION

    es = EmbeddingSearch()
    es._load_model()
    assert es.model.is_mock is True
    assert es._model_revision == "mock-128d"
    assert es._effective_model_revision() == "mock-128d"


def test_mock_model_refuses_prod_like_write_without_env_opt_in(tmp_path: Path, monkeypatch):
    # Real schema in temp file, simulated prod path via proxy PRAGMA database_list.
    db_file = tmp_path / "sim_prod.db"
    bootstrap_temp_db_clean(db_file)
    conn = sqlite3.connect(str(db_file))
    try:
        _insert_memory(conn, "lessons/m1", "mock guard check", tenant_id="ami")
        proxy = _ProdPathProxyConn(conn, "/Users/example/.config/agentic-memory/memory/memory.db")
        es = _make_es_with_model(_MockEmbeddingModel(dim=128), rev=MODEL_REVISION)

        monkeypatch.delenv("MEMORY_ALLOW_MOCK_EMBEDDING_WRITE", raising=False)
        es.index_embedding(proxy, "lessons/m1", "mock guard check", tenant_id="ami")
        assert conn.execute("SELECT COUNT(*) FROM memory_embeddings").fetchone()[0] == 0
        assert es.index_embeddings_batch(proxy, [("lessons/m1", "mock guard check")], tenant_id="ami") == 0
        assert conn.execute("SELECT COUNT(*) FROM memory_embeddings").fetchone()[0] == 0

        monkeypatch.setenv("MEMORY_ALLOW_MOCK_EMBEDDING_WRITE", "1")
        es.index_embedding(proxy, "lessons/m1", "mock guard check", tenant_id="ami")
        row = conn.execute(
            "SELECT model_revision, dim, tenant_id FROM memory_embeddings WHERE memory_id = 'lessons/m1'"
        ).fetchone()
        assert row == ("mock-128d", 128, "ami")
    finally:
        conn.close()


def test_mock_model_allows_temp_db_write(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "temp_ok.db"
    bootstrap_temp_db_clean(db_file)
    conn = sqlite3.connect(str(db_file))
    try:
        _insert_memory(conn, "lessons/t1", "temp mock ok", tenant_id="ami")
        monkeypatch.delenv("MEMORY_ALLOW_MOCK_EMBEDDING_WRITE", raising=False)
        es = _make_es_with_model(_MockEmbeddingModel(dim=128), rev=MOCK_MODEL_REVISION)
        es.index_embedding(conn, "lessons/t1", "temp mock ok", tenant_id="ami")
        row = conn.execute(
            "SELECT model_revision, dim, tenant_id FROM memory_embeddings WHERE memory_id = 'lessons/t1'"
        ).fetchone()
        assert row == ("mock-128d", 128, "ami")
    finally:
        conn.close()


def test_index_embedding_cache_requires_memory_id_and_matching_dim(tmp_path: Path):
    db_file = tmp_path / "cache_dim.db"
    bootstrap_temp_db_clean(db_file)
    conn = sqlite3.connect(str(db_file))
    try:
        _insert_memory(conn, "m1", "identical content", tenant_id="ami")
        _insert_memory(conn, "m2", "identical content", tenant_id="default")

        # Seed a stale dim=128 row for m1 with the SAME content_hash and MODEL_REVISION.
        chash = _content_hash(_cache_text("identical content"))
        stale_blob = np.zeros(128, dtype=np.float32).tobytes()
        conn.execute(
            "INSERT INTO memory_embeddings "
            "(memory_id, content_hash, embedding, model_revision, dim, updated_at, tenant_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("m1", chash, stale_blob, MODEL_REVISION, 128, 1.0, "ami"),
        )
        conn.commit()

        model_256 = _DimModel(256)
        es = _make_es_with_model(model_256, rev=MODEL_REVISION)

        # Must re-encode m1 because stored dim=128 != model dim=256.
        es.index_embedding(conn, "m1", "identical content", tenant_id="ami")
        assert model_256.calls == 1
        row_m1 = conn.execute(
            "SELECT dim, length(embedding), tenant_id FROM memory_embeddings WHERE memory_id = 'm1'"
        ).fetchone()
        assert row_m1 == (256, 256 * 4, "ami")

        # Must NOT skip m2 even though content_hash, model_revision, and dim match m1.
        es.index_embedding(conn, "m2", "identical content", tenant_id="default")
        assert model_256.calls == 2
        row_m2 = conn.execute(
            "SELECT dim, length(embedding), tenant_id FROM memory_embeddings WHERE memory_id = 'm2'"
        ).fetchone()
        assert row_m2 == (256, 256 * 4, "default")

        # Now m1 is a genuine cache hit (matching memory_id, content_hash, rev, dim, blob len).
        es.index_embedding(conn, "m1", "identical content", tenant_id="ami")
        assert model_256.calls == 2
    finally:
        conn.close()


def test_index_embeddings_batch_persists_per_row_tenant_id(tmp_path: Path):
    db_file = tmp_path / "batch_tenant.db"
    bootstrap_temp_db_clean(db_file)
    conn = sqlite3.connect(str(db_file))
    try:
        _insert_memory(conn, "a1", "alpha ami", tenant_id="ami")
        _insert_memory(conn, "d1", "delta default", tenant_id="default")

        es = _make_es_with_model(_DimModel(256), rev=MODEL_REVISION)
        written = es.index_embeddings_batch(conn, [("a1", "alpha ami"), ("d1", "delta default")])
        assert written == 2

        tenants = dict(
            conn.execute("SELECT memory_id, tenant_id FROM memory_embeddings").fetchall()
        )
        assert tenants == {"a1": "ami", "d1": "default"}

        # Explicit non-default tenant_id overrides.
        written2 = es.index_embeddings_batch(conn, [("d1", "delta default")], tenant_id="acme")
        assert written2 == 1
        assert (
            conn.execute(
                "SELECT tenant_id FROM memory_embeddings WHERE memory_id = 'd1'"
            ).fetchone()[0]
            == "acme"
        )
    finally:
        conn.close()


def test_index_embedding_none_tenant_looks_up_memory_and_repairs_stale_tenant(tmp_path: Path):
    db_file = tmp_path / "none_tenant.db"
    bootstrap_temp_db_clean(db_file)
    conn = sqlite3.connect(str(db_file))
    try:
        _insert_memory(conn, "ami/m1", "tenant lookup check", tenant_id="ami")
        chash = _content_hash(_cache_text("tenant lookup check"))
        valid_blob = np.zeros(256, dtype=np.float32).tobytes()
        conn.execute(
            "INSERT INTO memory_embeddings "
            "(memory_id, content_hash, embedding, model_revision, dim, updated_at, tenant_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("ami/m1", chash, valid_blob, MODEL_REVISION, 256, 1.0, "default"),
        )
        conn.commit()

        es = _make_es_with_model(_DimModel(256), rev=MODEL_REVISION)
        # tenant_id=None must look up 'ami' from memories and repair stale 'default' cache row
        es.index_embedding(conn, "ami/m1", "tenant lookup check", tenant_id=None)
        row = conn.execute(
            "SELECT tenant_id FROM memory_embeddings WHERE memory_id = 'ami/m1'"
        ).fetchone()
        assert row == ("ami",)
    finally:
        conn.close()


def test_search_full_scan_and_indexed_writeback_preserve_tenant_id(tmp_path: Path):
    db_file = tmp_path / "search_wb_tenant.db"
    bootstrap_temp_db_clean(db_file)
    conn = sqlite3.connect(str(db_file))
    try:
        _insert_memory(conn, "ami/s1", "hello full scan tenant", tenant_id="ami")
        es = _make_es_with_model(_DimModel(256), rev=MODEL_REVISION)
        res = es._search_full_scan(conn, "hello", limit=5, tenant_id="ami", include_global=False)
        assert isinstance(res, list) and len(res) == 1
        assert (
            conn.execute(
                "SELECT tenant_id FROM memory_embeddings WHERE memory_id = 'ami/s1'"
            ).fetchone()[0]
            == "ami"
        )

        # Now test _search_indexed lazy write-back with a missing cache row
        conn.execute("DELETE FROM memory_embeddings WHERE memory_id = 'ami/s1'")
        conn.execute(
            "INSERT OR REPLACE INTO memory_vec_keys (key, memory_id) VALUES (101, 'ami/s1')"
        )
        conn.commit()

        class _FakeMatches:
            keys = np.array([101], dtype=np.uint64)
            distances = np.array([0.1], dtype=np.float32)

        class _FakeIndex:
            def search(self, _qv, _k, threads: int = 1):
                assert threads == 1
                return _FakeMatches()

        res_idx = es._search_via_index(
            _FakeIndex(),
            {"dim": 256, "metric": "cos", "n_vectors": 1},
            conn,
            "hello",
            limit=5,
            tenant_id="ami",
            include_global=False,
        )
        assert isinstance(res_idx, list) and len(res_idx) == 1
        assert (
            conn.execute(
                "SELECT tenant_id FROM memory_embeddings WHERE memory_id = 'ami/s1'"
            ).fetchone()[0]
            == "ami"
        )
    finally:
        conn.close()


def test_index_embeddings_batch_uses_self_np(tmp_path: Path):
    db_file = tmp_path / "batch_self_np.db"
    bootstrap_temp_db_clean(db_file)
    conn = sqlite3.connect(str(db_file))
    try:
        _insert_memory(conn, "n1", "uses self np", tenant_id="ami")
        calls = {"count": 0}

        class _SpyNP:
            float32 = np.float32

            def asarray(self, arr, dtype=None):
                calls["count"] += 1
                return np.asarray(arr, dtype=dtype)

        es = _make_es_with_model(_DimModel(256), rev=MODEL_REVISION)
        es.np = _SpyNP()
        written = es.index_embeddings_batch(conn, [("n1", "uses self np")], tenant_id="ami")
        assert written == 1
        assert calls["count"] == 1
    finally:
        conn.close()
