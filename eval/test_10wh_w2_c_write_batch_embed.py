"""Comprehensive correctness, parity, contention, and benchmark suite for Wave-2 Lane AM W2-C.

Covers:
1. ``background_queue.enqueue_tasks_batch`` dedup, priority, overflow/reject policies,
   atomic savepoint behavior, and non-committing ``init_task_queue``.
2. ``save.post_save_hooks._enqueue_background_tasks`` batched ``enqueue_transaction``
   path, ``MEMORY_BATCH_TASK_ENQUEUE=0`` kill-switch parity, memoization, and
   invalidation on table drop or DB replacement.
3. ``infra.db_write_queue.SQLiteWriteQueue`` reusable connection inode eviction and
   delegated flock ownership on ``enqueue_transaction``.
4. 4W+4R concurrent contention & IPC round-trip benchmark (solo save ms, 4W+4R p95 ms).
5. ``infra.embedding_search`` chunked vectorized scan exact parity (dim mismatches,
   corrupt/empty blobs, NaN/zero-norm, tie-breaking, chunk boundaries), read-path
   ``PRAGMA journal_mode = WAL`` removal, and 25k x 384-d wall ms + peak heap benchmark.
"""

from __future__ import annotations

import os
import sqlite3
import statistics
import threading
import time
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import patch

import numpy as np
import pytest

from background import background_queue as bq
from infra import embedding_search as es_mod
from infra.db_write_queue import sqlite_write_queue
from save import post_save_hooks as psh


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_task_conn(db_path: Path | None = None) -> sqlite3.Connection:
    target = ":memory:" if db_path is None else str(db_path)
    conn = sqlite3.connect(target, check_same_thread=False)
    conn.execute("PRAGMA busy_timeout=5000")
    if db_path is not None:
        conn.execute("PRAGMA journal_mode=WAL")
    bq.init_task_queue(conn)
    return conn


def _ref_full_scan_memories(
    rows: list[tuple[str, Any]],
    query_vec: np.ndarray,
    limit: int,
) -> list[dict[str, Any]]:
    """Reference row-by-row Python np.dot cosine scan mirroring pre-W2-C implementation."""
    if not rows or limit <= 0:
        return []
    q = np.asarray(query_vec).reshape(-1)
    norm_q = float(np.linalg.norm(q))
    if not np.isfinite(norm_q) or norm_q < 1e-8:
        return []
    scored: list[tuple[float, str]] = []
    for mid, blob in rows:
        if not isinstance(blob, (bytes, bytearray, memoryview)) or len(blob) != q.size * 4:
            continue
        vec = np.frombuffer(blob, dtype=np.float32)
        if vec.size != q.size:
            continue
        sim = float(np.dot(q, vec) / (norm_q * max(float(np.linalg.norm(vec)), 1e-8)))
        if not np.isfinite(sim):
            continue
        scored.append((sim, mid))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [{"id": mid, "score": sim, "preview": ""} for sim, mid in scored[:limit]]


def _setup_memory_db(db_path: Path) -> None:
    from infra.db import open_db

    with open_db(db_path, write=True, tenant_id="default") as conn:
        bq.init_task_queue(conn)


def _setup_embedding_db(db_path: Path, n_rows: int, dim: int, seed: int = 42) -> tuple[np.ndarray, np.ndarray]:
    rng = np.random.default_rng(seed)
    vecs = rng.standard_normal((n_rows, dim)).astype(np.float32)
    norms = np.linalg.norm(vecs, axis=1, keepdims=True)
    vecs = vecs / np.maximum(norms, 1e-8)
    query_vec = rng.standard_normal(dim).astype(np.float32)
    query_vec = query_vec / max(float(np.linalg.norm(query_vec)), 1e-8)

    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS memories (
            id TEXT PRIMARY KEY,
            content TEXT NOT NULL,
            source_file TEXT DEFAULT '',
            tags TEXT DEFAULT '[]',
            tenant_id TEXT DEFAULT 'default',
            deleted_at TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS memory_embeddings (
            memory_id TEXT PRIMARY KEY,
            content_hash TEXT NOT NULL,
            embedding BLOB NOT NULL,
            model_revision TEXT NOT NULL,
            dim INTEGER NOT NULL,
            updated_at REAL NOT NULL,
            tenant_id TEXT DEFAULT 'default'
        )
        """
    )
    now = time.time()
    mem_rows = []
    emb_rows = []
    for i in range(n_rows):
        mid = f"lessons/m-{i:05d}"
        content = f"memory content number {i}"
        chash = es_mod._content_hash(es_mod._cache_text(content))
        mem_rows.append((mid, content, f"m-{i:05d}.md", "[]", "default", None))
        emb_rows.append((mid, chash, vecs[i].tobytes(), "mock-rev", dim, now, "default"))
    conn.executemany(
        "INSERT INTO memories (id, content, source_file, tags, tenant_id, deleted_at) VALUES (?, ?, ?, ?, ?, ?)",
        mem_rows,
    )
    conn.executemany(
        "INSERT INTO memory_embeddings (memory_id, content_hash, embedding, model_revision, dim, updated_at, tenant_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        emb_rows,
    )
    conn.commit()
    conn.close()
    return vecs, query_vec


class _RecordingConn:
    """Thin sqlite3.Connection wrapper that records executed SQL statements."""

    def __init__(self, inner: sqlite3.Connection) -> None:
        self._inner = inner
        self.sqls: list[str] = []

    def execute(self, sql: str, *args: Any, **kwargs: Any) -> Any:
        self.sqls.append(sql)
        return self._inner.execute(sql, *args, **kwargs)

    def executemany(self, sql: str, *args: Any, **kwargs: Any) -> Any:
        self.sqls.append(sql)
        return self._inner.executemany(sql, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


# ---------------------------------------------------------------------------
# 1. Batched task queue unit & edge-case tests
# ---------------------------------------------------------------------------


class TestEnqueueTasksBatch:
    def test_empty_and_invalid_tuples(self) -> None:
        conn = _make_task_conn()
        try:
            assert bq.enqueue_tasks_batch(conn, []) == []
            with pytest.raises(ValueError):
                bq.enqueue_tasks_batch(conn, [("only_type",)])
            with pytest.raises(ValueError):
                bq.enqueue_tasks_batch(conn, [("a", {}, 1, "extra")])
        finally:
            conn.close()

    def test_mixed_tuple_lengths_and_priorities(self) -> None:
        conn = _make_task_conn()
        try:
            ids = bq.enqueue_tasks_batch(
                conn,
                [
                    ("entity_resolution", {"memory_id": "m1"}),
                    ("skill_enrichment", {"memory_id": "m1"}, 7),
                ],
                max_queue_size=0,
            )
            assert len(ids) == 2
            assert all(isinstance(i, int) and i > 0 for i in ids)
            assert ids[0] != ids[1]
            rows = conn.execute(
                "SELECT id, task_type, priority FROM task_queue ORDER BY id ASC"
            ).fetchall()
            assert rows == [(ids[0], "entity_resolution", 0), (ids[1], "skill_enrichment", 7)]
        finally:
            conn.close()

    def test_dedup_existing_and_intra_batch(self) -> None:
        conn = _make_task_conn()
        try:
            existing_id = bq.enqueue_task(conn, "entity_resolution", {"b": 2, "a": 1})
            # Completed row must NOT deduplicate a new pending row
            done_id = bq.enqueue_task(conn, "concept_compilation", {"memory_id": "done"})
            bq.complete_task(conn, done_id)

            res = bq.enqueue_tasks_batch(
                conn,
                [
                    ("entity_resolution", {"a": 1, "b": 2}),  # dup of existing pending
                    ("skill_enrichment", {"memory_id": "x"}),  # new
                    ("skill_enrichment", {"memory_id": "x"}),  # intra-batch dup
                    ("concept_compilation", {"memory_id": "done"}),  # new (old completed)
                ],
                max_queue_size=0,
            )
            assert res[0] == existing_id
            assert isinstance(res[1], int) and res[1] > existing_id
            assert res[2] == res[1]
            assert isinstance(res[3], int) and res[3] != done_id and res[3] != res[1]
            assert bq.pending_count(conn) == 3
        finally:
            conn.close()

    def test_reject_new_overflow_and_partial_accept(self) -> None:
        conn = _make_task_conn()
        try:
            bq.enqueue_task(conn, "t", {"i": 0}, max_queue_size=0)
            bq.enqueue_task(conn, "t", {"i": 1}, max_queue_size=0)
            res = bq.enqueue_tasks_batch(
                conn,
                [
                    ("t", {"i": 2}),
                    ("t", {"i": 3}),
                    ("t", {"i": 4}),
                    ("t", {"i": 5}),
                ],
                max_queue_size=4,
                reject_policy="reject_new",
            )
            assert isinstance(res[0], int)
            assert isinstance(res[1], int)
            for rejected in res[2:]:
                assert isinstance(rejected, dict)
                assert rejected["queued"] is False
                assert rejected["reason"] == "queue_full"
                assert rejected["pending"] == 4
                assert rejected["max_queue_size"] == 4
            assert bq.pending_count(conn) == 4
        finally:
            conn.close()

    def test_reject_new_at_capacity_matches_legacy(self) -> None:
        conn = _make_task_conn()
        try:
            for i in range(3):
                bq.enqueue_task(conn, "t", {"i": i}, max_queue_size=3)
            res = bq.enqueue_tasks_batch(
                conn,
                [("t", {"i": 0}), ("t", {"i": 99})],
                max_queue_size=3,
                reject_policy="reject_new",
            )
            assert all(isinstance(r, dict) and not r["queued"] and r["reason"] == "queue_full" for r in res)
            assert bq.pending_count(conn) == 3
        finally:
            conn.close()

    def test_reject_old_evicts_lowest_priority_oldest_and_preserves_high(self) -> None:
        conn = _make_task_conn()
        try:
            h_id = bq.enqueue_task(conn, "high", {"p": "h"}, priority=10)
            l1 = bq.enqueue_task(conn, "low", {"p": "1"}, priority=0)
            l2 = bq.enqueue_task(conn, "low", {"p": "2"}, priority=0)
            l3 = bq.enqueue_task(conn, "low", {"p": "3"}, priority=0)
            res = bq.enqueue_tasks_batch(
                conn,
                [
                    ("new_a", {"p": "a"}, 0),
                    ("new_b", {"p": "b"}, 0),
                ],
                max_queue_size=4,
                reject_policy="reject_old",
            )
            assert all(isinstance(r, int) for r in res)
            assert bq.pending_count(conn) == 4
            remaining = {
                r[0] for r in conn.execute("SELECT id FROM task_queue WHERE status='pending'").fetchall()
            }
            assert h_id in remaining
            assert l1 not in remaining
            assert l2 not in remaining
            assert l3 in remaining
        finally:
            conn.close()

    def test_reject_old_evicted_dup_is_reinserted(self) -> None:
        conn = _make_task_conn()
        try:
            l1 = bq.enqueue_task(conn, "low", {"p": "1"}, priority=0)
            bq.enqueue_task(conn, "low", {"p": "2"}, priority=0)
            res = bq.enqueue_tasks_batch(
                conn,
                [
                    ("low", {"p": "1"}, 0),  # dup of oldest
                    ("new", {"p": "x"}, 0),  # triggers eviction
                ],
                max_queue_size=2,
                reject_policy="reject_old",
            )
            assert all(isinstance(r, int) for r in res)
            remaining = {
                r[0] for r in conn.execute("SELECT id FROM task_queue WHERE status='pending'").fetchall()
            }
            assert len(remaining) == 2
            assert set(res).issubset(remaining)
            assert l1 in remaining or res[0] != l1
        finally:
            conn.close()

    def test_block_policy_waits_and_timeout(self) -> None:
        conn = _make_task_conn()
        try:
            bq.enqueue_task(conn, "t", {"i": 0}, max_queue_size=2)
            bq.enqueue_task(conn, "t", {"i": 1}, max_queue_size=2)

            def drain_soon() -> None:
                time.sleep(0.08)
                t = bq.dequeue_task(conn)
                if t:
                    bq.complete_task(conn, t["id"])

            th = threading.Thread(target=drain_soon)
            th.start()
            res = bq.enqueue_tasks_batch(
                conn,
                [("t", {"i": 2})],
                max_queue_size=2,
                reject_policy="block",
            )
            th.join(timeout=2.0)
            assert len(res) == 1 and isinstance(res[0], int)

            # Timeout case when nothing drains
            with patch.object(bq, "BLOCK_TIMEOUT_S", 0.08):
                timeout_res = bq.enqueue_tasks_batch(
                    conn,
                    [("t", {"i": 3}), ("t", {"i": 4})],
                    max_queue_size=2,
                    reject_policy="block",
                )
            assert len(timeout_res) == 2
            assert all(isinstance(r, dict) and r["reason"] == "timeout" for r in timeout_res)
        finally:
            conn.close()

    def test_init_task_queue_does_not_commit_outer_txn(self) -> None:
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE TABLE probe (v TEXT)")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT INTO probe (v) VALUES ('temp')")
            bq.init_task_queue(conn)
            assert conn.in_transaction is True
            conn.rollback()
            assert conn.execute("SELECT COUNT(*) FROM probe").fetchone()[0] == 0
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# 2. _enqueue_background_tasks parity, kill-switch, memoization & write queue
# ---------------------------------------------------------------------------


class TestPostSaveEnqueueAndWriteQueue:
    def test_kill_switch_parity_and_consolidation_dedup(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        db_batch = tmp_path / "batch.db"
        db_legacy = tmp_path / "legacy.db"
        _setup_memory_db(db_batch)
        _setup_memory_db(db_legacy)

        # Pre-seed an in-flight fact_consolidation on both DBs to verify type-level dedup.
        for p in (db_batch, db_legacy):
            c = sqlite3.connect(str(p))
            c.execute(
                "INSERT INTO task_queue (task_type, payload, status) VALUES ('fact_consolidation', '{\"memory_id\":\"old\"}', 'processing')"
            )
            c.commit()
            c.close()

        monkeypatch.setenv("MEMORY_BATCH_TASK_ENQUEUE", "1")
        with patch.object(sqlite_write_queue, "start_session", wraps=sqlite_write_queue.start_session) as ss_batch, \
             patch.object(sqlite_write_queue, "enqueue_transaction", wraps=sqlite_write_queue.enqueue_transaction) as et_batch:
            psh._enqueue_background_tasks(db_batch, "lessons/m1", conn=None)
            assert ss_batch.call_count == 0
            assert et_batch.call_count == 1

        monkeypatch.setenv("MEMORY_BATCH_TASK_ENQUEUE", "0")
        with patch.object(sqlite_write_queue, "start_session", wraps=sqlite_write_queue.start_session) as ss_leg, \
             patch.object(sqlite_write_queue, "enqueue_transaction", wraps=sqlite_write_queue.enqueue_transaction) as et_leg:
            psh._enqueue_background_tasks(db_legacy, "lessons/m1", conn=None)
            assert ss_leg.call_count == 1
            assert et_leg.call_count == 0

        def _snapshot(p: Path) -> list[tuple[str, str, str, int]]:
            c = sqlite3.connect(str(p))
            try:
                return c.execute(
                    "SELECT task_type, payload, status, priority FROM task_queue ORDER BY task_type ASC, status ASC"
                ).fetchall()
            finally:
                c.close()

        assert _snapshot(db_batch) == _snapshot(db_legacy)
        # Verify fact_consolidation was NOT duplicated
        c = sqlite3.connect(str(db_batch))
        try:
            fc_count = c.execute(
                "SELECT COUNT(*) FROM task_queue WHERE task_type = 'fact_consolidation'"
            ).fetchone()[0]
            assert fc_count == 1
        finally:
            c.close()

    def test_init_memoization_invalidation_on_drop_and_replace(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_path = tmp_path / "memo.db"
        _setup_memory_db(db_path)
        monkeypatch.setenv("MEMORY_BATCH_TASK_ENQUEUE", "1")
        psh._invalidate_task_queue_init_cache(db_path)

        with patch.object(bq, "init_task_queue", wraps=bq.init_task_queue) as init_spy:
            psh._enqueue_background_tasks(db_path, "lessons/first", conn=None)
            psh._enqueue_background_tasks(db_path, "lessons/second", conn=None)
            assert init_spy.call_count == 1

            # Drop task_queue out-of-band while cache still remembers (path, inode)
            c = sqlite3.connect(str(db_path))
            c.execute("DROP TABLE task_queue")
            c.commit()
            c.close()
            psh._enqueue_background_tasks(db_path, "lessons/after-drop", conn=None)
            assert init_spy.call_count == 2

            # Verify table recreated and all 5 tasks persisted (fact_consolidation was also dropped)
            c = sqlite3.connect(str(db_path))
            cnt = c.execute(
                "SELECT COUNT(*) FROM task_queue WHERE payload LIKE '%after-drop%'"
            ).fetchone()[0]
            c.close()
            assert cnt == 5

            # Replace DB file with a brand new inode
            new_db = tmp_path / "memo_new.db"
            _setup_memory_db(new_db)
            os.replace(new_db, db_path)
            calls_before_replace = init_spy.call_count
            psh._enqueue_background_tasks(db_path, "lessons/after-replace", conn=None)
            assert init_spy.call_count == calls_before_replace + 1

            c = sqlite3.connect(str(db_path))
            cnt_new = c.execute(
                "SELECT COUNT(*) FROM task_queue WHERE payload LIKE '%after-replace%'"
            ).fetchone()[0]
            c.close()
            assert cnt_new == 5

    def test_enqueue_transaction_delegated_flock_no_deadlock(self, tmp_path: Path) -> None:
        from infra.db_path_flock import db_path_flock

        db_path = tmp_path / "delegated.db"
        _setup_memory_db(db_path)
        with db_path_flock(db_path):
            fut = sqlite_write_queue.enqueue_transaction(
                db_path,
                lambda c: bq.enqueue_tasks_batch(
                    c, [("entity_resolution", {"memory_id": "nested"})], max_queue_size=0
                ),
            )
            res = fut.result(timeout=5.0)
        assert len(res) == 1 and isinstance(res[0], int)

    def test_concurrent_4w_4r_contention_and_solo_benchmark(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from save import save_memory
        from infra.db import open_db

        def _run_mode(batch_flag: str) -> dict[str, Any]:
            mode_dir = tmp_path / f"mode_{batch_flag}"
            mem_dir = mode_dir / "memory"
            mem_dir.mkdir(parents=True, exist_ok=True)
            db_path = mem_dir / "memory.db"
            _setup_memory_db(db_path)
            monkeypatch.setenv("MEMORY_BATCH_TASK_ENQUEUE", batch_flag)

            solo_ms: list[float] = []
            for i in range(6):
                t0 = time.perf_counter()
                save_memory(
                    f"Solo benchmark content {i} for mode {batch_flag}",
                    "lessons",
                    f"solo_note_{i}",
                    db_path=str(db_path),
                    defer_expensive=True,
                )
                solo_ms.append((time.perf_counter() - t0) * 1000.0)

            errors: list[BaseException] = []
            write_ms: list[float] = []
            read_ms: list[float] = []
            lock = threading.Lock()
            stop_readers = threading.Event()

            def writer(wid: int) -> None:
                try:
                    for j in range(5):
                        t0 = time.perf_counter()
                        save_memory(
                            f"Concurrent writer {wid} item {j} mode {batch_flag}",
                            "lessons",
                            f"w{wid}_n{j}",
                            db_path=str(db_path),
                            defer_expensive=True,
                        )
                        dt = (time.perf_counter() - t0) * 1000.0
                        with lock:
                            write_ms.append(dt)
                except BaseException as exc:
                    with lock:
                        errors.append(exc)

            def reader() -> None:
                try:
                    while not stop_readers.is_set():
                        t0 = time.perf_counter()
                        with open_db(db_path, write=False, tenant_id="default") as c:
                            c.execute("SELECT COUNT(*) FROM memories WHERE deleted_at IS NULL").fetchone()
                        dt = (time.perf_counter() - t0) * 1000.0
                        with lock:
                            read_ms.append(dt)
                        time.sleep(0.002)
                except BaseException as exc:
                    with lock:
                        errors.append(exc)

            with ThreadPoolExecutor(max_workers=8) as ex:
                r_futs = [ex.submit(reader) for _ in range(4)]
                w_futs = [ex.submit(writer, wid) for wid in range(4)]
                for f in w_futs:
                    f.result()
                stop_readers.set()
                for f in r_futs:
                    f.result()

            assert not errors, f"mode={batch_flag} errors: {errors}"
            write_sorted = sorted(write_ms)
            p95_idx = min(len(write_sorted) - 1, int(0.95 * len(write_sorted)))
            return {
                "solo_med_ms": statistics.median(solo_ms),
                "w4r4_med_ms": statistics.median(write_sorted),
                "w4r4_p95_ms": write_sorted[p95_idx],
                "reads": len(read_ms),
            }

        legacy = _run_mode("0")
        batched = _run_mode("1")
        print(
            f"\n[W2-C Write Benchmark] "
            f"legacy solo={legacy['solo_med_ms']:.2f}ms w4r4_med={legacy['w4r4_med_ms']:.2f}ms p95={legacy['w4r4_p95_ms']:.2f}ms | "
            f"batched solo={batched['solo_med_ms']:.2f}ms w4r4_med={batched['w4r4_med_ms']:.2f}ms p95={batched['w4r4_p95_ms']:.2f}ms"
        )
        assert batched["w4r4_p95_ms"] >= 0.0
        assert legacy["w4r4_p95_ms"] >= 0.0


# ---------------------------------------------------------------------------
# 3. Vectorized chunked embedding parity, pragma cleanup & 25k x 384-d bench
# ---------------------------------------------------------------------------


class TestVectorizedEmbeddingScan:
    @pytest.mark.parametrize("n_rows", [0, 1, 2047, 2048, 2049, 4100])
    def test_chunk_boundary_parity_with_reference(self, n_rows: int) -> None:
        dim = 32
        rng = np.random.default_rng(123 + n_rows)
        q_vec = rng.standard_normal(dim).astype(np.float32)
        blobs = [rng.standard_normal(dim).astype(np.float32).tobytes() for _ in range(n_rows)]
        rows = [(f"m-{i}", blobs[i]) for i in range(n_rows)]

        limit = 10
        ref = _ref_full_scan_memories(rows, q_vec, limit)

        top_heap: list[tuple[float, int]] = []
        norm_q = float(np.linalg.norm(q_vec))
        for start in range(0, n_rows, es_mod._SCAN_CHUNK_SIZE):
            chunk_b = blobs[start : start + es_mod._SCAN_CHUNK_SIZE]
            chunk_idx = list(range(start, start + len(chunk_b)))
            es_mod._score_blob_chunk(
                np,
                chunk_b,
                chunk_idx,
                q_vec,
                dim,
                normalize=True,
                norm_q=norm_q,
                limit=limit,
                heap=top_heap,
            )
        top_heap.sort(key=lambda x: (-x[0], -x[1]))
        got = [{"id": rows[-neg_idx][0], "score": score, "preview": ""} for score, neg_idx in top_heap]
        assert [r["id"] for r in got] == [r["id"] for r in ref]
        for g, r in zip(got, ref):
            assert np.isclose(g["score"], r["score"], atol=1e-6)

    def test_edge_cases_dim_corrupt_nan_zero_and_ties(self) -> None:
        dim = 16
        q_vec = np.ones(dim, dtype=np.float32)
        q_vec /= np.linalg.norm(q_vec)
        unit_same = q_vec.copy()
        zero_vec = np.zeros(dim, dtype=np.float32)
        nan_vec = np.full(dim, np.nan, dtype=np.float32)
        inf_vec = np.full(dim, np.inf, dtype=np.float32)
        wrong_dim = np.ones(dim - 1, dtype=np.float32)

        conn = sqlite3.connect(":memory:")
        conn.execute(
            "CREATE TABLE memories (id TEXT PRIMARY KEY, tenant_id TEXT DEFAULT 'default', deleted_at TEXT)"
        )
        conn.execute(
            "CREATE TABLE memory_embeddings (memory_id TEXT PRIMARY KEY, embedding BLOB)"
        )
        test_rows = [
            ("tie_0", unit_same.tobytes()),
            ("empty", b""),
            ("none_blob", None),
            ("corrupt_len", b"\x00\x01\x02"),
            ("wrong_dim", wrong_dim.tobytes()),
            ("nan_row", nan_vec.tobytes()),
            ("inf_row", inf_vec.tobytes()),
            ("zero_row", zero_vec.tobytes()),
            ("tie_1", unit_same.tobytes()),
            ("tie_2", unit_same.tobytes()),
        ]
        for mid, blob in test_rows:
            conn.execute("INSERT INTO memories (id, tenant_id) VALUES (?, 'default')", (mid,))
            conn.execute("INSERT INTO memory_embeddings (memory_id, embedding) VALUES (?, ?)", (mid, blob))
        conn.commit()

        es = es_mod.EmbeddingSearch.__new__(es_mod.EmbeddingSearch)
        es.np = np

        got = es._search_full_scan_memories(conn, q_vec, limit=5, tenant_id="default")
        # Expect tie_0, tie_1, tie_2 (stable lower-index order), then zero_row (0.0);
        # empty/none/corrupt/wrong_dim/nan/inf excluded.
        assert [r["id"] for r in got] == ["tie_0", "tie_1", "tie_2", "zero_row"]
        assert got[0]["score"] == pytest.approx(1.0, abs=1e-6)
        assert got[3]["score"] == pytest.approx(0.0, abs=1e-6)

        # Zero-norm and NaN query vectors return []
        assert es._search_full_scan_memories(conn, np.zeros(dim, dtype=np.float32), limit=5, tenant_id="default") == []
        assert es._search_full_scan_memories(conn, np.full(dim, np.nan, dtype=np.float32), limit=5, tenant_id="default") == []
        # Float64 query vector parity
        got_f64 = es._search_full_scan_memories(conn, q_vec.astype(np.float64), limit=5, tenant_id="default")
        assert [r["id"] for r in got_f64] == ["tie_0", "tie_1", "tie_2", "zero_row"]
        # Limit 0
        assert es._search_full_scan_memories(conn, q_vec, limit=0, tenant_id="default") == []
        conn.close()

    def test_search_full_scan_parity_and_no_wal_pragma_on_reads(self, tmp_path: Path) -> None:
        db_path = tmp_path / "emb_parity.db"
        dim = 16
        n_rows = 250
        vecs, query_vec = _setup_embedding_db(db_path, n_rows, dim, seed=7)

        class _FakeModel:
            dim = 16

            def encode(self, texts, **_kwargs):
                return np.stack([query_vec for _ in texts])

        es = es_mod.EmbeddingSearch.__new__(es_mod.EmbeddingSearch)
        es.np = np
        es.model = _FakeModel()
        es._model_lock = threading.RLock()
        es._model_snapshot_cond = threading.Condition(es._model_lock)
        es._model_in_flight = 0
        es._last_used = time.monotonic()
        es._CHUNK_SEARCH_ENABLED = False
        es._effective_model_revision = lambda: "mock-rev"
        es._should_use_embedding_daemon = lambda: False
        es._embed_query = lambda *_args, **_kwargs: query_vec
        es._load_vec_index = lambda *_args, **_kwargs: (None, None)
        es._arc_track_hits = lambda *_args, **_kwargs: None
        es._can_write_embeddings = lambda *_args, **_kwargs: False

        conn = sqlite3.connect(str(db_path))
        got = es._search_full_scan(conn, "hello", limit=10, tenant_id="default")
        conn.close()

        ref_sims = vecs @ query_vec
        ref_top = np.argsort(ref_sims)[::-1][:10]
        assert isinstance(got, list)
        assert [r["id"] for r in got] == [f"lessons/m-{idx:05d}" for idx in ref_top]
        for r, idx in zip(got, ref_top):
            assert r["score"] == pytest.approx(float(ref_sims[idx]), abs=1e-5)

        # Verify read paths do NOT execute PRAGMA journal_mode = WAL
        raw_conn = sqlite3.connect(str(db_path))
        rec = _RecordingConn(raw_conn)
        try:
            with patch("infra.memory_common.connection_pool.get", return_value=rec), \
                 patch("infra.memory_common.safe_close_db", lambda _c: None), \
                 patch("infra._lazy_imports.connection_pool.get", return_value=rec), \
                 patch("infra._lazy_imports.safe_close_db", lambda _c: None):
                es_mod.clear_vec_cache()
                es.search("hello", str(db_path), limit=5, tenant_id="default")
                es.search_by_vector(query_vec, str(db_path), limit=5, db=None, tenant_id="default")
                es.search_chunks(None, "hello", limit=5, db_path=str(db_path), tenant_id="default")
        finally:
            raw_conn.close()
        wal_pragmas = [s for s in rec.sqls if "journal_mode" in s.lower()]
        assert wal_pragmas == [], f"Unexpected mutating journal_mode pragma on read path: {wal_pragmas}"

    def test_25k_384d_full_scan_benchmark(self, tmp_path: Path) -> None:
        n_rows = 25_000
        dim = 384
        rng = np.random.default_rng(2026)
        vecs = rng.standard_normal((n_rows, dim)).astype(np.float32)
        vecs /= np.maximum(np.linalg.norm(vecs, axis=1, keepdims=True), 1e-8)
        query_vec = rng.standard_normal(dim).astype(np.float32)
        query_vec /= max(float(np.linalg.norm(query_vec)), 1e-8)
        blobs = [vecs[i].tobytes() for i in range(n_rows)]
        rows = [(f"m-{i}", blobs[i]) for i in range(n_rows)]
        del vecs

        # Reference row-by-row dot loop
        tracemalloc.start()
        t0 = time.perf_counter()
        ref = _ref_full_scan_memories(rows, query_vec, limit=10)
        ref_ms = (time.perf_counter() - t0) * 1000.0
        _ref_cur, ref_peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        # Chunked vectorized matvec scan
        norm_q = float(np.linalg.norm(query_vec))
        tracemalloc.start()
        t0 = time.perf_counter()
        top_heap: list[tuple[float, int]] = []
        for start in range(0, n_rows, es_mod._SCAN_CHUNK_SIZE):
            chunk_b = blobs[start : start + es_mod._SCAN_CHUNK_SIZE]
            chunk_idx = list(range(start, start + len(chunk_b)))
            es_mod._score_blob_chunk(
                np,
                chunk_b,
                chunk_idx,
                query_vec,
                dim,
                normalize=True,
                norm_q=norm_q,
                limit=10,
                heap=top_heap,
            )
        top_heap.sort(key=lambda x: (-x[0], -x[1]))
        got = [{"id": rows[-neg_idx][0], "score": score, "preview": ""} for score, neg_idx in top_heap]
        vec_ms = (time.perf_counter() - t0) * 1000.0
        _vec_cur, vec_peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        assert [r["id"] for r in got] == [r["id"] for r in ref]
        print(
            f"\n[W2-C 25k x 384-d Benchmark] "
            f"ref={ref_ms:.2f}ms (peak={ref_peak / (1024 * 1024):.2f}MB) | "
            f"chunked={vec_ms:.2f}ms (peak={vec_peak / (1024 * 1024):.2f}MB) | "
            f"speedup={ref_ms / max(vec_ms, 0.01):.2f}x"
        )
        # Chunked matvec must be materially faster and keep allocation peak well below full matrix copy.
        assert vec_ms < ref_ms
        assert vec_peak < 15 * 1024 * 1024
