"""Focused tests for CW-R2-K1 and CW-R2-K2 performance fixes.

CW-R2-K1 (infra/embedding_search.py):
  - _search_chunks_via_index forces CROSS JOIN so SQLite drives from
    memory_chunk_vec_keys INTEGER PRIMARY KEY instead of scanning memories.
  - _embed_query uses a thread-safe lock + per-key singleflight so concurrent
    cold callers invoke the encoder once, enforce LRU eviction under lock,
    and wake waiters cleanly on exception or None return.

CW-R2-K2 (infra/quality_gates.py):
  - quality_stats hoists _MIN_CONTENT_LENGTH once before querying SQLite.
  - quality_stats computes total_notes, too_short, and avg_content_length
    in SQL with exact Python str.strip() Unicode whitespace parity.
"""

from __future__ import annotations

import math
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from collections import OrderedDict
from pathlib import Path
from unittest import mock

import numpy as np

# Ensure tests run against this worktree (not ~/.config/agentic-memory).
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class _FakeMatches:
    def __init__(self, keys: list[int], distances: list[float]):
        self.keys = np.array(keys, dtype=np.int64)
        self.distances = np.array(distances, dtype=np.float32)


class _FakeIndex:
    def __init__(self, keys: list[int], distances: list[float]):
        self._keys = keys
        self._distances = distances

    def search(self, query_vec, k, threads=1):
        return _FakeMatches(self._keys, self._distances)


class _RecordingDB:
    """Thin wrapper around sqlite3.Connection that records executed SQL."""

    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn
        self.queries: list[tuple[str, tuple]] = []

    def execute(self, sql: str, params=()):
        self.queries.append((sql, tuple(params)))
        return self._conn.execute(sql, params)


def _create_chunk_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE memories (
            id TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL DEFAULT 'default',
            fitness_score REAL NOT NULL DEFAULT 0.0,
            content TEXT,
            deleted_at TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX idx_memories_tenant_fitness_active
            ON memories(tenant_id, fitness_score DESC)
            WHERE deleted_at IS NULL
        """
    )
    conn.execute(
        """
        CREATE TABLE memory_chunk_vec_keys (
            key INTEGER PRIMARY KEY,
            chunk_id INTEGER NOT NULL,
            parent_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        "CREATE INDEX idx_chunk_vec_keys_parent ON memory_chunk_vec_keys(parent_id)"
    )
    conn.execute(
        "CREATE INDEX idx_chunk_vec_keys_chunk ON memory_chunk_vec_keys(chunk_id)"
    )


def _make_es(cache_enabled: bool = True, cache_max: int = 128):
    from infra.embedding_search import EmbeddingSearch

    # Deliberately bypass __init__ to also verify lazy lock/inflight init.
    es = EmbeddingSearch.__new__(EmbeddingSearch)
    es.np = np
    es.model = mock.MagicMock()
    es.model.dim = 4
    es.model.encode.side_effect = lambda texts: np.ones((len(texts), 4), dtype=np.float32)
    es._QUERY_CACHE_ENABLED = cache_enabled
    es._query_cache = OrderedDict()
    es._QUERY_CACHE_MAX = cache_max
    es._model_loaded = True
    es._model_load_failed = False
    es._should_use_embedding_daemon = lambda: False
    es._ensure_model = lambda: True
    return es


class TestR2K1ChunkVecCrossJoin(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory(prefix="cw_r2_k1_")
        self._env_patch = mock.patch.dict(
            os.environ, {"MEMORY_DATA_DIR": self._tmpdir.name}
        )
        self._env_patch.start()
        self.db_path = Path(self._tmpdir.name) / "test.db"
        self.conn = sqlite3.connect(str(self.db_path))
        _create_chunk_schema(self.conn)

    def tearDown(self):
        self.conn.close()
        self._env_patch.stop()
        self._tmpdir.cleanup()

    def test_eqp_drives_from_chunk_vec_keys_integer_pk_before_memories(self):
        # Populate enough active default-tenant rows that we verify CROSS JOIN
        # pins memory_chunk_vec_keys ahead of memories with index SEARCH on both
        # tables (with 6 candidate keys on SQLite 3.55.0, plain JOIN happens to
        # pick the same plan, so we also assert the explicit CROSS JOIN SQL).
        memories = [(f"m-{i}", "default", float(i), f"note {i}", None) for i in range(600)]
        keys = [(i + 1, i + 1000, f"m-{i}") for i in range(600)]
        self.conn.executemany(
            "INSERT INTO memories (id, tenant_id, fitness_score, content, deleted_at) "
            "VALUES (?, ?, ?, ?, ?)",
            memories,
        )
        self.conn.executemany(
            "INSERT INTO memory_chunk_vec_keys (key, chunk_id, parent_id) "
            "VALUES (?, ?, ?)",
            keys,
        )
        self.conn.commit()
        self.conn.execute("ANALYZE")

        es = _make_es()
        rec_db = _RecordingDB(self.conn)
        candidate_keys = [1, 5, 10, 50, 100, 250]
        idx = _FakeIndex(candidate_keys, [0.1, 0.2, 0.3, 0.4, 0.5, 0.6])
        meta = {"n_vectors": 600, "metric": "cos"}

        results = es._search_chunks_via_index(
            idx, meta, rec_db, "hello", limit=10, tenant_id="default", include_global=False
        )
        self.assertEqual(len(results), len(candidate_keys))

        # Locate the exact SELECT issued by _search_chunks_via_index.
        join_queries = [
            (sql, params) for sql, params in rec_db.queries if "memory_chunk_vec_keys" in sql
        ]
        self.assertEqual(len(join_queries), 1)
        sql, params = join_queries[0]
        self.assertIn("CROSS JOIN memories m ON m.id = k.parent_id", sql)

        eqp_rows = self.conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
        details = [str(row[3]) for row in eqp_rows]

        k_idx = next((i for i, d in enumerate(details) if " k " in f" {d} " or "memory_chunk_vec_keys" in d), None)
        m_idx = next((i for i, d in enumerate(details) if " m " in f" {d} " or "memories" in d), None)
        self.assertIsNotNone(k_idx, f"Expected memory_chunk_vec_keys in EQP: {details}")
        self.assertIsNotNone(m_idx, f"Expected memories in EQP: {details}")
        self.assertLess(k_idx, m_idx, f"Expected k before m in EQP: {details}")
        self.assertIn("INTEGER PRIMARY KEY", details[k_idx], f"EQP: {details}")
        self.assertIn("SEARCH", details[m_idx], f"EQP: {details}")

    def test_multi_tenant_include_global_soft_delete_and_nonfinite_parity(self):
        rows = [
            ("t1-active", "tenant-a", 1.0, "a", None),
            ("t1-deleted", "tenant-a", 1.0, "b", "2026-01-01T00:00:00Z"),
            ("t2-active", "tenant-b", 1.0, "c", None),
            ("default-active", "default", 1.0, "d", None),
            ("default-deleted", "default", 1.0, "e", "2026-01-01T00:00:00Z"),
        ]
        keys = [
            (1, 101, "t1-active"),
            (2, 102, "t1-deleted"),
            (3, 103, "t2-active"),
            (4, 104, "default-active"),
            (5, 105, "default-deleted"),
            (6, 106, "t1-active"),  # non-finite distance must be filtered
            (7, 107, "t1-active"),  # +inf distance must be filtered
        ]
        self.conn.executemany("INSERT INTO memories VALUES (?, ?, ?, ?, ?)", rows)
        self.conn.executemany("INSERT INTO memory_chunk_vec_keys VALUES (?, ?, ?)", keys)
        self.conn.commit()

        es = _make_es()
        meta = {"n_vectors": 7, "metric": "cos"}
        cand_keys = [1, 2, 3, 4, 5, 6, 7]
        dists = [0.2, 0.01, 0.02, 0.1, 0.03, float("nan"), float("inf")]
        idx = _FakeIndex(cand_keys, dists)

        # Without include_global: only tenant-a active row survives.
        res_private = es._search_chunks_via_index(
            idx, meta, self.conn, "q", limit=10, tenant_id="tenant-a", include_global=False
        )
        self.assertEqual([r["parent_id"] for r in res_private], ["t1-active"])
        self.assertAlmostEqual(res_private[0]["score"], 0.8, places=5)

        # With include_global: default-active (score 0.9) ranks ahead of t1-active (0.8).
        res_global = es._search_chunks_via_index(
            idx, meta, self.conn, "q", limit=10, tenant_id="tenant-a", include_global=True
        )
        self.assertEqual([r["parent_id"] for r in res_global], ["default-active", "t1-active"])

        # Confirm exact parity against plain INNER JOIN query.
        from infra.embedding_search import _tenant_where_clause

        clause, t_params = _tenant_where_clause("m", "tenant-a", True)
        ph = ",".join("?" for _ in cand_keys)
        ref_rows = self.conn.execute(
            f"SELECT k.key, k.chunk_id, k.parent_id "
            f"FROM memory_chunk_vec_keys k "
            f"JOIN memories m ON m.id = k.parent_id "
            f"WHERE k.key IN ({ph}) AND m.deleted_at IS NULL{clause}",
            (*cand_keys, *t_params),
        ).fetchall()
        ref_map = {int(r[0]): (r[1], r[2]) for r in ref_rows}
        expected: dict[str, tuple[float, int]] = {}
        for i, k in enumerate(cand_keys):
            if k not in ref_map or not math.isfinite(dists[i]):
                continue
            cid, pid = ref_map[k]
            sc = max(-1.0, min(1.0, 1.0 - dists[i]))
            if pid not in expected or sc > expected[pid][0]:
                expected[pid] = (sc, cid)
        expected_ids = [
            pid for pid, _ in sorted(expected.items(), key=lambda kv: kv[1][0], reverse=True)
        ]
        self.assertEqual([r["parent_id"] for r in res_global], expected_ids)

        # Empty candidate_keys returns [] without issuing any SQL query.
        rec_db = _RecordingDB(self.conn)
        empty_res = es._search_chunks_via_index(
            _FakeIndex([], []), meta, rec_db, "q", limit=10, tenant_id="tenant-a"
        )
        self.assertEqual(empty_res, [])
        self.assertEqual(rec_db.queries, [])


class TestR2K1EmbedQuerySingleflight(unittest.TestCase):
    @staticmethod
    def _make_tracking_event_cls(expected_waiters: int, all_waiters_entered: threading.Event):
        orig_event = threading.Event
        waiters_lock = threading.Lock()
        waiters_waiting = 0

        class _TrackingEvent:
            def __init__(self):
                self._ev = orig_event()

            def set(self):
                return self._ev.set()

            def is_set(self):
                return self._ev.is_set()

            def clear(self):
                return self._ev.clear()

            def wait(self, timeout=None):
                nonlocal waiters_waiting
                with waiters_lock:
                    waiters_waiting += 1
                    if waiters_waiting >= expected_waiters:
                        all_waiters_entered.set()
                return self._ev.wait(timeout=timeout)

        return _TrackingEvent

    def test_concurrent_cold_query_encodes_exactly_once(self):
        from infra import embedding_search

        es = _make_es(cache_enabled=True, cache_max=16)
        n_threads = 4
        start_barrier = threading.Barrier(n_threads)
        encoder_entered = threading.Event()
        all_waiters_entered = threading.Event()
        release_encoder = threading.Event()
        count_lock = threading.Lock()
        call_count = 0

        def slow_encode(texts):
            nonlocal call_count
            with count_lock:
                call_count += 1
            encoder_entered.set()
            if not release_encoder.wait(timeout=5.0):
                raise TimeoutError("encoder release timed out")
            return np.array([[0.25, 0.5, 0.75, 1.0]], dtype=np.float32)

        es.model.encode.side_effect = slow_encode

        results: list = [None] * n_threads
        errors: list[BaseException] = []

        def worker(idx: int):
            try:
                start_barrier.wait(timeout=5.0)
                results[idx] = es._embed_query("shared cold query")
            except BaseException as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
        tracking_event = self._make_tracking_event_cls(n_threads - 1, all_waiters_entered)
        with mock.patch.object(embedding_search.threading, "Event", tracking_event):
            for t in threads:
                t.start()

            self.assertTrue(encoder_entered.wait(timeout=5.0))
            self.assertTrue(
                all_waiters_entered.wait(timeout=5.0),
                "waiter threads did not enter singleflight Event.wait()",
            )
            release_encoder.set()

            for t in threads:
                t.join(timeout=5.0)
                self.assertFalse(t.is_alive(), "worker thread deadlocked")

        self.assertEqual(errors, [])
        self.assertEqual(call_count, 1)
        for r in results:
            self.assertTrue(np.array_equal(r, results[0]))
        self.assertEqual(len(es._query_cache), 1)
        self.assertEqual(es._query_inflight, {})

    def test_encoder_exception_wakes_waiters_and_retry_succeeds(self):
        from infra import embedding_search

        es = _make_es(cache_enabled=True, cache_max=16)
        start_barrier = threading.Barrier(2)
        entered_first = threading.Event()
        all_waiters_entered = threading.Event()
        release_first = threading.Event()
        count_lock = threading.Lock()
        call_count = 0

        def fail_once_encode(texts):
            nonlocal call_count
            with count_lock:
                call_count += 1
                attempt = call_count
            if attempt == 1:
                entered_first.set()
                release_first.wait(timeout=5.0)
                raise RuntimeError("transient encoder failure")
            return np.array([[1.0, 2.0, 3.0, 4.0]], dtype=np.float32)

        es.model.encode.side_effect = fail_once_encode

        outcomes: list[tuple[str, object]] = []
        outcomes_lock = threading.Lock()

        def worker():
            start_barrier.wait(timeout=5.0)
            try:
                vec = es._embed_query("flaky query")
                with outcomes_lock:
                    outcomes.append(("ok", vec))
            except RuntimeError as exc:
                with outcomes_lock:
                    outcomes.append(("err", str(exc)))

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        tracking_event = self._make_tracking_event_cls(1, all_waiters_entered)
        with mock.patch.object(embedding_search.threading, "Event", tracking_event):
            t1.start()
            t2.start()

            self.assertTrue(entered_first.wait(timeout=5.0))
            self.assertTrue(
                all_waiters_entered.wait(timeout=5.0),
                "waiter thread did not enter singleflight Event.wait()",
            )
            release_first.set()

            t1.join(timeout=5.0)
            t2.join(timeout=5.0)
            self.assertFalse(t1.is_alive())
            self.assertFalse(t2.is_alive())

        # Exactly one thread hit the transient exception, the woken waiter retried and succeeded.
        statuses = sorted(s for s, _ in outcomes)
        self.assertEqual(statuses, ["err", "ok"])
        self.assertEqual(call_count, 2)
        self.assertEqual(es._query_inflight, {})

        # Subsequent call hits cache without calling encoder again.
        cached = es._embed_query("flaky query")
        self.assertTrue(np.array_equal(cached, np.array([1.0, 2.0, 3.0, 4.0], dtype=np.float32)))
        self.assertEqual(call_count, 2)

    def test_cache_caller_mutation_does_not_corrupt_cached_vector(self):
        es = _make_es(cache_enabled=True, cache_max=16)
        expected = np.array([0.25, 0.5, 0.75, 1.0], dtype=np.float32)
        es.model.encode.side_effect = lambda texts: np.array([expected], dtype=np.float32)

        v1 = es._embed_query("mut-test")
        self.assertTrue(v1.flags.writeable)
        v1[:] = 999.0

        key = es._cache_key("mut-test", "", None, "")
        cached_entry = es._query_cache[key]
        self.assertFalse(cached_entry.flags.writeable)
        self.assertTrue(np.array_equal(cached_entry, expected))

        v2 = es._embed_query("mut-test")
        self.assertIsNot(v1, v2)
        self.assertIsNot(v2, cached_entry)
        self.assertTrue(v2.flags.writeable)
        self.assertTrue(np.array_equal(v2, expected))
        v2[:] = -1.0

        v3 = es._embed_query("mut-test")
        self.assertTrue(np.array_equal(v3, expected))
        self.assertEqual(es.model.encode.call_count, 1)

    def test_same_thread_reentrant_embed_query_does_not_deadlock(self):
        es = _make_es(cache_enabled=True, cache_max=16)
        reentered = False
        inner_vec = None
        outer_vec = None
        errors: list[BaseException] = []
        call_count = 0

        def reentrant_encode(texts):
            nonlocal reentered, inner_vec, call_count
            call_count += 1
            if not reentered:
                reentered = True
                inner_vec = es._embed_query("reenter")
                return np.array([[2.0, 2.0, 2.0, 2.0]], dtype=np.float32)
            return np.array([[1.0, 1.0, 1.0, 1.0]], dtype=np.float32)

        es.model.encode.side_effect = reentrant_encode

        def run():
            nonlocal outer_vec
            try:
                outer_vec = es._embed_query("reenter")
            except BaseException as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        t = threading.Thread(target=run)
        t.start()
        t.join(timeout=5.0)
        self.assertFalse(t.is_alive(), "same-thread re-entrant _embed_query deadlocked")
        self.assertEqual(errors, [])
        self.assertEqual(call_count, 2)
        self.assertTrue(np.array_equal(inner_vec, np.array([1.0, 1.0, 1.0, 1.0], dtype=np.float32)))
        self.assertTrue(np.array_equal(outer_vec, np.array([2.0, 2.0, 2.0, 2.0], dtype=np.float32)))
        self.assertEqual(es._query_inflight, {})

        # Subsequent call hits cache without re-invoking encoder.
        cached = es._embed_query("reenter")
        self.assertTrue(np.array_equal(cached, np.array([2.0, 2.0, 2.0, 2.0], dtype=np.float32)))
        self.assertEqual(call_count, 2)

    def test_zero_max_cache_skips_singleflight_serialization(self):
        es = _make_es(cache_enabled=True, cache_max=0)
        both_in_encoder = threading.Barrier(2)
        errors: list[BaseException] = []
        results: list = [None, None]

        def concurrent_encode(texts):
            # If singleflight serialized callers when cache_max <= 0, this barrier
            # would deadlock until timeout.
            both_in_encoder.wait(timeout=5.0)
            return np.array([[0.5, 0.5, 0.5, 0.5]], dtype=np.float32)

        es.model.encode.side_effect = concurrent_encode

        def worker(idx: int):
            try:
                results[idx] = es._embed_query("uncached-concurrent")
            except BaseException as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        t1 = threading.Thread(target=worker, args=(0,))
        t2 = threading.Thread(target=worker, args=(1,))
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)
        self.assertFalse(t1.is_alive())
        self.assertFalse(t2.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(es.model.encode.call_count, 2)
        self.assertEqual(len(es._query_cache), 0)
        self.assertFalse(hasattr(es, "_query_inflight"))
        for r in results:
            self.assertTrue(np.array_equal(r, np.array([0.5, 0.5, 0.5, 0.5], dtype=np.float32)))

    def test_none_return_does_not_poison_cache_or_inflight(self):
        es = _make_es(cache_enabled=True, cache_max=4)
        available = False
        es._ensure_model = lambda: available

        self.assertIsNone(es._embed_query("cold-none"))
        self.assertEqual(es._query_cache, OrderedDict())
        self.assertEqual(es._query_inflight, {})

        available = True
        vec = es._embed_query("cold-none")
        self.assertIsNotNone(vec)
        self.assertEqual(len(es._query_cache), 1)
        self.assertEqual(es._query_inflight, {})

    def test_lru_eviction_and_zero_max_under_lock(self):
        es = _make_es(cache_enabled=True, cache_max=2)
        es._embed_query("a")
        es._embed_query("b")
        es._embed_query("a")  # promote 'a' so 'b' becomes LRU
        es._embed_query("c")
        self.assertEqual(len(es._query_cache), 2)
        keys = [k[0] for k in es._query_cache.keys()]
        self.assertEqual(keys, ["a", "c"])

        es_zero = _make_es(cache_enabled=True, cache_max=0)
        vec = es_zero._embed_query("x")
        self.assertIsNotNone(vec)
        self.assertEqual(len(es_zero._query_cache), 0)
        self.assertFalse(hasattr(es_zero, "_query_inflight"))


class TestR2K2QualityStats(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory(prefix="cw_r2_k2_")
        self._env_patch = mock.patch.dict(
            os.environ, {"MEMORY_DATA_DIR": self._tmpdir.name}
        )
        self._env_patch.start()
        self.conn = sqlite3.connect(":memory:")

    def tearDown(self):
        self.conn.close()
        self._env_patch.stop()
        self._tmpdir.cleanup()

    def _create_tables(self, with_tenant_view: bool = True):
        self.conn.execute(
            "CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT, deleted_at TEXT)"
        )
        if with_tenant_view:
            self.conn.execute(
                "CREATE TEMP VIEW tenant_memories AS SELECT * FROM memories"
            )

    @staticmethod
    def _reference_stats(contents: list[str | None], min_len: int) -> dict:
        total = len(contents)
        too_short = sum(1 for c in contents if len((c or "").strip()) < min_len)
        avg = sum(len((c or "").strip()) for c in contents) / max(total, 1)
        return {
            "enabled": True,
            "total_notes": total,
            "too_short": too_short,
            "avg_content_length": round(avg, 1),
            "min_content_length": min_len,
        }

    def test_unicode_whitespace_constant_matches_python(self):
        from infra import quality_gates as qg

        expected = "".join(chr(i) for i in range(0x110000) if chr(i).isspace())
        self.assertEqual(qg._UNICODE_WHITESPACE, expected)

    def test_empty_corpus_exact_shape(self):
        from infra import quality_gates as qg

        self._create_tables(with_tenant_view=True)
        got = qg.quality_stats(self.conn)
        self.assertEqual(
            got,
            {
                "enabled": True,
                "total_notes": 0,
                "too_short": 0,
                "avg_content_length": 0.0,
                "min_content_length": int(qg._MIN_CONTENT_LENGTH),
            },
        )

    def test_exact_parity_across_null_ascii_and_unicode_whitespace(self):
        from infra import quality_gates as qg

        self._create_tables(with_tenant_view=True)
        min_len = int(qg._MIN_CONTENT_LENGTH)
        all_ws = qg._UNICODE_WHITESPACE

        samples: list[str | None] = [
            None,
            "",
            "   \t\n\r\v\f\x1c\x1d\x1e\x1f  ",
            "\u00a0\u2003\u3000\u2028\u2029\x85",  # Unicode whitespace only
            "\u00a0" + "x" * (min_len - 1) + "\u2003",  # min_len - 1 after strip
            "\u2000" + "y" * min_len + "\u3000",  # exact min_len after strip
            "\u202f" + "z" * (min_len + 5) + "\ufeff",  # \ufeff is NOT Python isspace
            "\u180e" + "a" * (min_len - 1) + "\u180e",  # \u180e is NOT Python isspace
            "ab\u00a0\u2003cd",  # internal Unicode whitespace must be preserved
            "🎉日本語" + all_ws + "end",  # multi-byte UTF-8 + internal whitespace
            "   " + "k" * 100 + "   ",
            all_ws + "short" + all_ws,
        ]
        for i, c in enumerate(samples):
            self.conn.execute(
                "INSERT INTO memories (id, content, deleted_at) VALUES (?, ?, NULL)",
                (f"m-{i}", c),
            )
        # Soft-deleted rows must be ignored.
        self.conn.execute(
            "INSERT INTO memories VALUES ('del-1', 'deleted row content here', '2026-01-01')"
        )
        self.conn.commit()

        self.assertEqual(
            qg.quality_stats(self.conn),
            self._reference_stats(samples, min_len),
        )

    def test_memories_fallback_when_tenant_view_absent(self):
        from infra import quality_gates as qg

        self._create_tables(with_tenant_view=False)
        min_len = int(qg._MIN_CONTENT_LENGTH)
        samples = [None, "\u00a0hi\u2003", "a" * (min_len + 10)]
        for i, c in enumerate(samples):
            self.conn.execute(
                "INSERT INTO memories VALUES (?, ?, NULL)", (f"fb-{i}", c)
            )
        self.conn.commit()

        self.assertEqual(
            qg.quality_stats(self.conn),
            self._reference_stats(samples, min_len),
        )

    def test_limit_10000_semantics_preserved(self):
        from infra import quality_gates as qg

        self._create_tables(with_tenant_view=True)
        self.conn.executemany(
            "INSERT INTO memories VALUES (?, ?, NULL)",
            [(f"r-{i}", "x" * 30) for i in range(10_050)],
        )
        self.conn.commit()

        got = qg.quality_stats(self.conn)
        self.assertEqual(got["total_notes"], 10_000)
        self.assertEqual(got["too_short"], 0)
        self.assertEqual(got["avg_content_length"], 30.0)

    def test_min_content_length_looked_up_once_not_per_row(self):
        from infra import quality_gates as qg

        self._create_tables(with_tenant_view=True)
        self.conn.executemany(
            "INSERT INTO memories VALUES (?, ?, NULL)",
            [(f"n-{i}", "note " * 10) for i in range(120)],
        )
        self.conn.commit()

        lookups = 0
        orig_getattr = qg.__getattr__

        def spy_getattr(name: str):
            nonlocal lookups
            if name == "_MIN_CONTENT_LENGTH":
                lookups += 1
            return orig_getattr(name)

        # Ensure _MIN_CONTENT_LENGTH is not cached in module globals before spying.
        qg.__dict__.pop("_MIN_CONTENT_LENGTH", None)
        with mock.patch.object(qg, "__getattr__", side_effect=spy_getattr):
            stats = qg.quality_stats(self.conn)

        self.assertEqual(stats["total_notes"], 120)
        self.assertLessEqual(lookups, 2, f"Expected <=2 lookups, got {lookups}")
        self.assertEqual(lookups, 1)


if __name__ == "__main__":
    unittest.main()
