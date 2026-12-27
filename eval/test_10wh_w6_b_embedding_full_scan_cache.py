"""Tests and benchmark for AM Wave-6 Lane W6-B: bounded full-scan matrix cache."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

from typing import Any

import numpy as np
import pytest

from infra import embedding_search as es_mod


def _make_es(dim: int, rev: str = "w6-b-rev") -> Any:
    class _FakeModel:
        def __init__(self, d: int) -> None:
            self.dim = d
            self.model_revision = rev

        def encode(self, texts, **_kwargs):
            rng = np.random.default_rng(123)
            out = rng.standard_normal((len(texts), self.dim)).astype(np.float32)
            norms = np.linalg.norm(out, axis=1, keepdims=True)
            return out / np.maximum(norms, 1e-8)

    es: Any = es_mod.EmbeddingSearch.__new__(es_mod.EmbeddingSearch)
    es.np = np
    es.model = _FakeModel(dim)
    es._model_lock = threading.RLock()
    es._model_snapshot_cond = threading.Condition(es._model_lock)
    es._model_in_flight = 0
    es._last_used = time.monotonic()
    es._CHUNK_SEARCH_ENABLED = False
    es._effective_model_revision = lambda: rev
    es._should_use_embedding_daemon = lambda: False
    es._load_vec_index = lambda *_args, **_kwargs: (None, None)
    es._arc_track_hits = lambda *_args, **_kwargs: None
    es._can_write_embeddings = lambda *_args, **_kwargs: True
    es._query_cache_enabled = False
    es._QUERY_CACHE_ENABLED = False

    def _embed_query(query, category="", tags=None, source_file=""):
        # Deterministic embedding sensitive to query + contextual fields
        key = f"{query}|{category}|{','.join(tags or [])}|{source_file}"
        seed = int.from_bytes(key.encode("utf-8")[:8].ljust(8, b"\0"), "little") % (2**31)
        v = np.random.default_rng(seed).standard_normal(dim).astype(np.float32)
        return v / np.maximum(np.linalg.norm(v), 1e-8)

    es._embed_query = _embed_query
    return es


def _create_db(db_path: Path, *, wal: bool = False) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    if wal:
        conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute(
        """
        CREATE TABLE memories (
            id TEXT PRIMARY KEY,
            content TEXT NOT NULL,
            source_file TEXT,
            tags TEXT,
            tenant_id TEXT NOT NULL DEFAULT 'default',
            deleted_at REAL,
            updated_at REAL NOT NULL DEFAULT 1.0
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE memory_embeddings (
            memory_id TEXT PRIMARY KEY,
            content_hash TEXT NOT NULL,
            embedding BLOB NOT NULL,
            model_revision TEXT NOT NULL,
            dim INTEGER NOT NULL,
            updated_at REAL NOT NULL DEFAULT 1.0,
            tenant_id TEXT NOT NULL DEFAULT 'default'
        )
        """
    )
    conn.commit()
    return conn


def _seed_rows(
    conn: sqlite3.Connection,
    rows: list[tuple[str, str, str, list[str], str, np.ndarray]],
    *,
    rev: str = "w6-b-rev",
) -> None:
    mem_vals = []
    emb_vals = []
    for mid, content, source_file, tags, tenant_id, vec in rows:
        mem_vals.append((mid, content, source_file, json.dumps(tags), tenant_id, None, 1.0))
        chash = es_mod._content_hash(es_mod._cache_text(content))
        v32 = np.asarray(vec, dtype=np.float32)
        emb_vals.append((mid, chash, v32.tobytes(), rev, int(v32.size), 1.0, tenant_id))
    conn.executemany(
        "INSERT INTO memories (id, content, source_file, tags, tenant_id, deleted_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        mem_vals,
    )
    conn.executemany(
        "INSERT INTO memory_embeddings "
        "(memory_id, content_hash, embedding, model_revision, dim, updated_at, tenant_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        emb_vals,
    )
    conn.commit()


def _rand_unit_vecs(n: int, dim: int, seed: int = 42) -> np.ndarray:
    rng = np.random.default_rng(seed)
    mat = rng.standard_normal((n, dim)).astype(np.float32)
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    return mat / np.maximum(norms, 1e-8)


@pytest.fixture(autouse=True)
def _clean_cache():
    es_mod.clear_vec_cache()
    yield
    es_mod.clear_vec_cache()


def test_import_origin_is_worktree() -> None:
    mod_file = Path(es_mod.__file__).resolve()
    expected_root = Path(__file__).resolve().parent.parent
    assert mod_file.is_relative_to(expected_root), f"Unexpected module origin: {mod_file}"


def test_exact_topk_parity_and_mutation_safety(tmp_path: Path) -> None:
    db_path = tmp_path / "parity.db"
    dim = 32
    vecs = _rand_unit_vecs(120, dim, seed=7)
    # Include exact ties in vectors to verify tie-breaking parity.
    vecs[15] = vecs[10]
    vecs[25] = vecs[10]
    conn = _create_db(db_path)
    try:
        rows = [
            (
                f"lessons/m-{i:04d}",
                f"Memory content number {i} " + ("x" * 250),
                f"src/file_{i % 5}.md",
                [f"tag-{i % 3}", "common"],
                "default",
                vecs[i],
            )
            for i in range(120)
        ]
        _seed_rows(conn, rows)
        es = _make_es(dim)

        queries = [
            ("alpha query", 10, "", None, ""),
            ("beta query", 15, "lessons", ["common"], "src/file_1.md"),
            ("gamma query", 5, "", ["tag-0"], ""),
        ]
        for q, limit, cat, tags, src in queries:
            es_mod.clear_vec_cache()
            cold = es._search_full_scan(
                conn, q, limit, category=cat, tags=tags, source_file=src, tenant_id="default"
            )
            assert len(es_mod._full_scan_cache) == 1
            warm = es._search_full_scan(
                conn, q, limit, category=cat, tags=tags, source_file=src, tenant_id="default"
            )
            assert isinstance(cold, list) and isinstance(warm, list)
            assert len(cold) == len(warm) == limit
            for c, w in zip(cold, warm):
                assert c["id"] == w["id"]
                assert c["source"] == w["source"]
                assert c["tags"] == w["tags"]
                assert c["preview"] == w["preview"]
                assert c["score"] == pytest.approx(w["score"], abs=1e-6)

            # Mutating returned results must not corrupt cached entries.
            warm[0]["tags"].append("mutated")
            warm[0]["id"] = "corrupted"
            warm2 = es._search_full_scan(
                conn, q, limit, category=cat, tags=tags, source_file=src, tenant_id="default"
            )
            assert warm2[0]["id"] == cold[0]["id"]
            assert warm2[0]["tags"] == cold[0]["tags"]

        # limit <= 0 returns [] on warm path too
        assert es._search_full_scan(conn, "alpha query", 0, tenant_id="default") == []
        assert es._search_full_scan(conn, "alpha query", -3, tenant_id="default") == []
    finally:
        conn.close()


@pytest.mark.parametrize("wal", [False, True])
def test_same_connection_insert_update_soft_delete_and_delete_invalidate(
    tmp_path: Path, wal: bool
) -> None:
    db_path = tmp_path / f"same_conn_{'wal' if wal else 'del'}.db"
    dim = 16
    es = _make_es(dim)
    q_vec = es._embed_query("target")
    other_vec = -q_vec
    conn = _create_db(db_path, wal=wal)
    try:
        _seed_rows(
            conn,
            [
                ("m/1", "first memory", "a.md", ["t1"], "default", other_vec),
                ("m/2", "second memory", "b.md", ["t2"], "default", other_vec),
            ],
        )
        # Prime cache
        r0 = es._search_full_scan(conn, "target", 5, tenant_id="default")
        assert len(es_mod._full_scan_cache) == 1
        assert [r["id"] for r in r0] == ["m/1", "m/2"]

        # 1. Same-connection INSERT with highest-scoring vector
        _seed_rows(conn, [("m/3", "new winner", "c.md", ["t3"], "default", q_vec)])
        r1 = es._search_full_scan(conn, "target", 5, tenant_id="default")
        assert r1[0]["id"] == "m/3"
        assert r1[0]["preview"] == "new winner"

        # 2. Same-connection UPDATE content WITHOUT bumping updated_at
        new_content = "updated content without timestamp bump"
        new_hash = es_mod._content_hash(es_mod._cache_text(new_content))
        conn.execute(
            "UPDATE memories SET content = ?, source_file = 'updated.md', tags = ? WHERE id = 'm/3'",
            (new_content, json.dumps(["fresh"])),
        )
        conn.execute(
            "UPDATE memory_embeddings SET content_hash = ? WHERE memory_id = 'm/3'",
            (new_hash,),
        )
        conn.commit()
        r2 = es._search_full_scan(conn, "target", 5, tenant_id="default")
        assert r2[0]["id"] == "m/3"
        assert r2[0]["preview"] == new_content
        assert r2[0]["source"] == "updated.md"
        assert r2[0]["tags"] == ["fresh"]

        # 3. Same-connection content-hash drift (update memories.content only)
        drifted_content = "drifted content triggers re-encode"
        conn.execute("UPDATE memories SET content = ? WHERE id = 'm/3'", (drifted_content,))
        conn.commit()
        es._can_write_embeddings = lambda *_a, **_kw: True
        r_drift = es._search_full_scan(conn, "target", 5, tenant_id="default")
        assert any(r["preview"] == drifted_content for r in r_drift)

        # Warm again with updated embeddings
        r_warm = es._search_full_scan(conn, "target", 5, tenant_id="default")
        assert any(r["preview"] == drifted_content for r in r_warm)

        # 4. Same-connection soft-delete (deleted_at)
        conn.execute("UPDATE memories SET deleted_at = 999.0 WHERE id = 'm/3'")
        conn.commit()
        r3 = es._search_full_scan(conn, "target", 5, tenant_id="default")
        assert "m/3" not in [r["id"] for r in r3]

        # 5. Same-connection hard DELETE
        conn.execute("DELETE FROM memories WHERE id = 'm/1'")
        conn.commit()
        r4 = es._search_full_scan(conn, "target", 5, tenant_id="default")
        assert [r["id"] for r in r4] == ["m/2"]
    finally:
        conn.close()


@pytest.mark.parametrize("wal", [False, True])
def test_cross_connection_and_uncommitted_writes(tmp_path: Path, wal: bool) -> None:
    db_path = tmp_path / f"cross_conn_{'wal' if wal else 'del'}.db"
    dim = 16
    es = _make_es(dim)
    q_vec = es._embed_query("needle")
    other_vec = -q_vec
    conn1 = _create_db(db_path, wal=wal)
    conn2 = sqlite3.connect(str(db_path))
    try:
        _seed_rows(conn1, [("m/base", "base doc", "base.md", [], "default", other_vec)])
        # Prime cache via conn1
        assert [r["id"] for r in es._search_full_scan(conn1, "needle", 5, tenant_id="default")] == [
            "m/base"
        ]
        assert len(es_mod._full_scan_cache) == 1

        # Cross-connection write on conn2 immediately invalidates conn1's cached view.
        _seed_rows(conn2, [("m/ext", "external winner", "ext.md", ["x"], "default", q_vec)])
        r_after = es._search_full_scan(conn1, "needle", 5, tenant_id="default")
        assert r_after[0]["id"] == "m/ext"
        assert r_after[0]["preview"] == "external winner"

        # Uncommitted same-connection write bypasses cache and does not poison it on rollback.
        conn1.execute("DELETE FROM memories WHERE id = 'm/ext'")
        assert conn1.in_transaction is True
        r_uncommitted = es._search_full_scan(conn1, "needle", 5, tenant_id="default")
        assert "m/ext" not in [r["id"] for r in r_uncommitted]
        conn1.rollback()
        r_rolled_back = es._search_full_scan(conn1, "needle", 5, tenant_id="default")
        assert r_rolled_back[0]["id"] == "m/ext"
    finally:
        conn1.close()
        conn2.close()


def test_cross_process_write_invalidates(tmp_path: Path) -> None:
    db_path = tmp_path / "xproc.db"
    dim = 16
    es = _make_es(dim)
    q_vec = es._embed_query("xproc")
    conn = _create_db(db_path, wal=True)
    try:
        _seed_rows(conn, [("m/old", "old doc", "old.md", [], "default", -q_vec)])
        assert es._search_full_scan(conn, "xproc", 5, tenant_id="default")[0]["id"] == "m/old"

        script = (
            "import json, sqlite3, sys; "
            "p, b, h = sys.argv[1], bytes.fromhex(sys.argv[2]), sys.argv[3]; "
            "c = sqlite3.connect(p); "
            "c.execute(\"INSERT INTO memories (id, content, source_file, tags, tenant_id, deleted_at, updated_at) "
            "VALUES ('m/sub', 'subprocess doc', 'sub.md', '[]', 'default', NULL, 1.0)\"); "
            "c.execute(\"INSERT INTO memory_embeddings (memory_id, content_hash, embedding, model_revision, dim, updated_at, tenant_id) "
            "VALUES ('m/sub', ?, ?, 'w6-b-rev', 16, 1.0, 'default')\", (h, b)); "
            "c.commit(); c.close()"
        )
        new_hash = es_mod._content_hash(es_mod._cache_text("subprocess doc"))
        subprocess.run(
            [sys.executable, "-c", script, str(db_path), q_vec.tobytes().hex(), new_hash],
            check=True,
        )
        res = es._search_full_scan(conn, "xproc", 5, tenant_id="default")
        assert res[0]["id"] == "m/sub"
        assert res[0]["preview"] == "subprocess doc"
    finally:
        conn.close()


def test_db_file_replacement_invalidates(tmp_path: Path) -> None:
    db_path = tmp_path / "replace.db"
    tmp_db = tmp_path / "replace_new.db"
    dim = 16
    es = _make_es(dim)
    v = es._embed_query("swap")
    c1 = _create_db(db_path)
    _seed_rows(c1, [("m/old", "old file", "old.md", [], "default", v)])
    assert es._search_full_scan(c1, "swap", 5, tenant_id="default")[0]["id"] == "m/old"
    c1.close()

    c2 = _create_db(tmp_db)
    _seed_rows(c2, [("m/new", "replaced file", "new.md", [], "default", v)])
    c2.close()
    os.replace(tmp_db, db_path)

    c3 = sqlite3.connect(str(db_path))
    try:
        res = es._search_full_scan(c3, "swap", 5, tenant_id="default")
        assert [r["id"] for r in res] == ["m/new"]
    finally:
        c3.close()


def test_tenant_and_include_global_isolation(tmp_path: Path) -> None:
    db_path = tmp_path / "tenants.db"
    dim = 16
    es = _make_es(dim)
    v = es._embed_query("shared")
    conn = _create_db(db_path)
    try:
        _seed_rows(
            conn,
            [
                ("g/1", "global row", "g.md", [], "default", v),
                ("a/1", "tenant a row", "a.md", [], "tenant_a", v),
                ("b/1", "tenant b secret", "b.md", [], "tenant_b", v),
            ],
        )
        r_a = es._search_full_scan(conn, "shared", 10, tenant_id="tenant_a", include_global=False)
        assert {r["id"] for r in r_a} == {"a/1"}

        r_a_global = es._search_full_scan(
            conn, "shared", 10, tenant_id="tenant_a", include_global=True
        )
        assert {r["id"] for r in r_a_global} == {"a/1", "g/1"}

        r_b = es._search_full_scan(conn, "shared", 10, tenant_id="tenant_b", include_global=False)
        assert {r["id"] for r in r_b} == {"b/1"}

        # Repeat warm hits stay strictly isolated
        r_a_warm = es._search_full_scan(
            conn, "shared", 10, tenant_id="tenant_a", include_global=False
        )
        assert {r["id"] for r in r_a_warm} == {"a/1"}
        r_b_warm = es._search_full_scan(
            conn, "shared", 10, tenant_id="tenant_b", include_global=False
        )
        assert {r["id"] for r in r_b_warm} == {"b/1"}
    finally:
        conn.close()


def test_clear_reset_lru_and_row_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dim = 8
    es = _make_es(dim)
    v = es._embed_query("cap")
    conns = []
    try:
        # 1. clear_vec_cache() drops cache entries
        p0 = tmp_path / "c0.db"
        c0 = _create_db(p0)
        conns.append(c0)
        _seed_rows(c0, [("m/0", "doc 0", "0.md", [], "default", v)])
        es._search_full_scan(c0, "cap", 5, tenant_id="default")
        assert len(es_mod._full_scan_cache) == 1
        es_mod.clear_vec_cache()
        assert len(es_mod._full_scan_cache) == 0
        assert es_mod._full_scan_cache_bytes == 0

        # 2. reset_embedding_search() drops cache entries
        es._search_full_scan(c0, "cap", 5, tenant_id="default")
        assert len(es_mod._full_scan_cache) == 1
        es_mod.reset_embedding_search()
        assert len(es_mod._full_scan_cache) == 0
        assert es_mod._full_scan_cache_bytes == 0

        # 3. LRU bound = _FULL_SCAN_CACHE_MAX_ENTRIES (4)
        for i in range(1, 7):
            pi = tmp_path / f"c{i}.db"
            ci = _create_db(pi)
            conns.append(ci)
            _seed_rows(ci, [(f"m/{i}", f"doc {i}", f"{i}.md", [], "default", v)])
            es._search_full_scan(ci, "cap", 5, tenant_id="default")
        assert len(es_mod._full_scan_cache) == es_mod._FULL_SCAN_CACHE_MAX_ENTRIES

        # 4. Row cap skips caching
        es_mod.clear_vec_cache()
        monkeypatch.setattr(es_mod, "_FULL_SCAN_CACHE_MAX_ROWS", 1)
        p_big = tmp_path / "big.db"
        c_big = _create_db(p_big)
        conns.append(c_big)
        _seed_rows(
            c_big,
            [
                ("m/a", "doc a", "a.md", [], "default", v),
                ("m/b", "doc b", "b.md", [], "default", v),
            ],
        )
        res = es._search_full_scan(c_big, "cap", 5, tenant_id="default")
        assert len(res) == 2
        assert len(es_mod._full_scan_cache) == 0

        # 5. Byte cap evicts LRU entries and skips oversized matrices
        monkeypatch.setattr(es_mod, "_FULL_SCAN_CACHE_MAX_ROWS", 50_000)
        one_row_bytes = int(np.asarray(v, dtype=np.float32).nbytes)
        monkeypatch.setattr(es_mod, "_FULL_SCAN_CACHE_MAX_BYTES", one_row_bytes * 2)
        es_mod.clear_vec_cache()
        b_dbs = []
        for i in range(3):
            pb = tmp_path / f"b{i}.db"
            cb = _create_db(pb)
            conns.append(cb)
            b_dbs.append(cb)
            _seed_rows(cb, [(f"mb/{i}", f"byte doc {i}", f"b{i}.md", [], "default", v)])
        es._search_full_scan(b_dbs[0], "cap", 5, tenant_id="default")
        es._search_full_scan(b_dbs[1], "cap", 5, tenant_id="default")
        assert len(es_mod._full_scan_cache) == 2
        assert es_mod._full_scan_cache_bytes == one_row_bytes * 2
        # Touch b0 so b1 is LRU, then insert b2 -> evicts b1
        es._search_full_scan(b_dbs[0], "cap", 5, tenant_id="default")
        es._search_full_scan(b_dbs[2], "cap", 5, tenant_id="default")
        assert len(es_mod._full_scan_cache) == 2
        assert es_mod._full_scan_cache_bytes == one_row_bytes * 2
        cached_paths = {Path(k[0]).name for k in es_mod._full_scan_cache}
        assert cached_paths == {"b0.db", "b2.db"}

        # Matrix larger than byte cap is skipped
        es_mod.clear_vec_cache()
        monkeypatch.setattr(es_mod, "_FULL_SCAN_CACHE_MAX_BYTES", one_row_bytes - 1)
        es._search_full_scan(b_dbs[0], "cap", 5, tenant_id="default")
        assert len(es_mod._full_scan_cache) == 0
        assert es_mod._full_scan_cache_bytes == 0

        # Non-empty guard holds when MAX_ENTRIES is monkeypatched to 0
        monkeypatch.setattr(es_mod, "_FULL_SCAN_CACHE_MAX_BYTES", one_row_bytes * 4)
        monkeypatch.setattr(es_mod, "_FULL_SCAN_CACHE_MAX_ENTRIES", 0)
        es._search_full_scan(b_dbs[0], "cap", 5, tenant_id="default")
        assert len(es_mod._full_scan_cache) == 0
        assert es_mod._full_scan_cache_bytes == 0
    finally:
        for c in conns:
            c.close()


def test_concurrent_full_scan_cache_readers_and_writers(tmp_path: Path) -> None:
    db_path = tmp_path / "concurrent.db"
    dim = 16
    vecs = _rand_unit_vecs(24, dim, seed=99)
    init_conn = _create_db(db_path, wal=True)
    _seed_rows(
        init_conn,
        [
            (f"m/{i:02d}", f"concurrent doc {i}", f"c{i % 3}.md", ["conc"], "default", vecs[i])
            for i in range(24)
        ],
    )
    init_conn.close()

    es = _make_es(dim)
    errors: list[BaseException] = []

    def reader(tid: int) -> None:
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        try:
            for step in range(25):
                res = es._search_full_scan(conn, f"q-{tid}-{step}", 5, tenant_id="default")
                assert len(res) == 5
                assert all(r["id"].startswith("m/") for r in res)
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)
        finally:
            conn.close()

    def writer() -> None:
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        try:
            for step in range(15):
                v_new = vecs[step % len(vecs)]
                mid = f"m/w-{step:02d}"
                content = f"writer doc {step}"
                chash = es_mod._content_hash(es_mod._cache_text(content))
                conn.execute(
                    "INSERT OR REPLACE INTO memories "
                    "(id, content, source_file, tags, tenant_id, deleted_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, NULL, ?)",
                    (mid, content, "w.md", json.dumps(["conc"]), "default", 2.0 + step),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO memory_embeddings "
                    "(memory_id, content_hash, embedding, model_revision, dim, updated_at, tenant_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (mid, chash, v_new.astype(np.float32).tobytes(), "w6-b-rev", dim, 2.0 + step, "default"),
                )
                conn.commit()
                if step % 3 == 0:
                    es_mod.clear_full_scan_cache()
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)
        finally:
            conn.close()

    readers = [threading.Thread(target=reader, args=(i,)) for i in range(4)]
    w = threading.Thread(target=writer)
    w.start()
    for t in readers:
        t.start()
    for t in readers:
        t.join(timeout=15.0)
    w.join(timeout=15.0)

    assert not errors, f"Concurrent access raised errors: {errors!r}"
    check_conn = sqlite3.connect(str(db_path))
    try:
        all_rows = es._search_full_scan(check_conn, "final check", 100, tenant_id="default")
        assert {r["id"] for r in all_rows} >= {f"m/w-{s:02d}" for s in range(15)}
    finally:
        check_conn.close()


def test_memory_db_not_cached_and_safe() -> None:
    dim = 8
    es = _make_es(dim)
    v = es._embed_query("mem")
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(
            "CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT, source_file TEXT, tags TEXT, "
            "tenant_id TEXT DEFAULT 'default', deleted_at REAL, updated_at REAL NOT NULL DEFAULT 1.0)"
        )
        conn.execute(
            "CREATE TABLE memory_embeddings (memory_id TEXT PRIMARY KEY, content_hash TEXT, "
            "embedding BLOB, model_revision TEXT, dim INTEGER, updated_at REAL, tenant_id TEXT DEFAULT 'default')"
        )
        _seed_rows(conn, [("m/1", "mem row", "mem.md", [], "default", v)])
        res1 = es._search_full_scan(conn, "mem", 5, tenant_id="default")
        assert res1[0]["id"] == "m/1"
        assert len(es_mod._full_scan_cache) == 0
        conn.execute("UPDATE memories SET content = 'mem updated' WHERE id = 'm/1'")
        conn.commit()
        res2 = es._search_full_scan(conn, "mem", 5, tenant_id="default")
        assert res2[0]["preview"] == "mem updated"
    finally:
        conn.close()


def test_model_rev_change_misses_cache(tmp_path: Path) -> None:
    db_path = tmp_path / "rev.db"
    dim = 16
    es1 = _make_es(dim, rev="rev-1")
    es2 = _make_es(dim, rev="rev-2")
    v = es1._embed_query("rev")
    conn = _create_db(db_path)
    try:
        _seed_rows(conn, [("m/1", "rev doc", "r.md", [], "default", v)], rev="rev-1")
        r1 = es1._search_full_scan(conn, "rev", 5, tenant_id="default")
        assert r1[0]["id"] == "m/1"
        assert len(es_mod._full_scan_cache) == 1

        # rev-2 must NOT hit rev-1 cache entry; misses trigger re-encode under rev-2
        es2._can_write_embeddings = lambda *_a, **_kw: False
        r2 = es2._search_full_scan(conn, "rev", 5, tenant_id="default")
        assert r2[0]["id"] == "m/1"
        assert len(es_mod._full_scan_cache) == 1
        assert all(k[4] == "rev-1" for k in es_mod._full_scan_cache)
    finally:
        conn.close()


def test_full_scan_cache_benchmark_4800_rows(tmp_path: Path) -> None:
    db_path = tmp_path / "bench_4800.db"
    n_rows = 4800
    dim = 384
    vecs = _rand_unit_vecs(n_rows, dim, seed=2026)
    conn = _create_db(db_path, wal=True)
    try:
        rows = [
            (
                f"lessons/b-{i:05d}",
                f"Benchmark memory entry {i}: deterministic content payload for cache speedup test.",
                f"notes/n-{i % 10}.md",
                ["bench", f"g{i % 4}"],
                "default",
                vecs[i],
            )
            for i in range(n_rows)
        ]
        _seed_rows(conn, rows)
        es = _make_es(dim)

        cold_times = []
        for i in range(5):
            es_mod.clear_vec_cache()
            t0 = time.perf_counter()
            cold_res = es._search_full_scan(conn, f"bench query {i}", 10, tenant_id="default")
            cold_times.append((time.perf_counter() - t0) * 1000.0)
            assert len(cold_res) == 10

        # Populate once, then measure warm calls across distinct queries
        es_mod.clear_vec_cache()
        ref = es._search_full_scan(conn, "warm verify", 10, tenant_id="default")
        warm_times = []
        for i in range(20):
            t0 = time.perf_counter()
            warm_res = es._search_full_scan(conn, f"bench query {i % 5}", 10, tenant_id="default")
            warm_times.append((time.perf_counter() - t0) * 1000.0)
            assert len(warm_res) == 10

        # Parity check on warm vs cold
        es_mod.clear_vec_cache()
        cold_check = es._search_full_scan(conn, "warm verify", 10, tenant_id="default")
        warm_check = es._search_full_scan(conn, "warm verify", 10, tenant_id="default")
        assert [r["id"] for r in cold_check] == [r["id"] for r in warm_check] == [r["id"] for r in ref]

        cold_med = float(np.median(cold_times))
        warm_med = float(np.median(warm_times))
        speedup = cold_med / warm_med if warm_med > 0 else float("inf")
        line = (
            f"W6-B 4800x384 benchmark: cold_med={cold_med:.3f}ms warm_med={warm_med:.3f}ms "
            f"speedup={speedup:.2f}x\n"
        )
        (tmp_path / "10wh-w6-am-b-bench.log").write_text(line, encoding="utf-8")
        print(line.strip())
        assert speedup >= 5.0, f"Expected >=5x speedup, got {speedup:.2f}x ({cold_med:.3f} -> {warm_med:.3f}ms)"
    finally:
        conn.close()
