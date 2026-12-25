"""Storage, indexing, journal, retention, vector, encoder, and pool tests (Lane 2A-2).

Covers F-007/P-001, F-008/P-002/P-018, F-009/P-003, F-027/P-009/P-012,
F-029/P-006/P-007, F-039/P-013/P-015/P-017/P-019, F-046, and R3-N2.
"""

from __future__ import annotations

import gzip
import importlib
import os
import sqlite3
import sys
import threading
import time
from collections import OrderedDict
from pathlib import Path
from unittest import mock

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _eqp(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> str:
    rows = conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
    return " | ".join(str(r[3]) for r in rows)


class TestMigration083IndexesAndEQP:
    """F-027 / P-009 / P-012 / P-019: net index reduction and covering-index EQP proofs."""

    def test_net_index_reduction_and_covering_eqp(self, tmp_path: Path) -> None:
        from infra.migration_runner import SCHEMA_VERSION, migrate_down, run_migrations

        db_path = tmp_path / "eqp.db"
        conn = sqlite3.connect(str(db_path))
        try:
            run_migrations(conn)
            assert conn.execute("SELECT version FROM schema_version WHERE id = 1").fetchone()[0] == SCHEMA_VERSION

            # Legacy duplicate index is also dropped when present on older DBs.
            conn.execute("CREATE INDEX IF NOT EXISTS idx_task_queue_type ON task_queue(task_type)")
            v83_before = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
            }
            assert "idx_task_queue_type" in v83_before

            # Migrate down to 82 and back up to 83 (including legacy dup cleanup).
            migrate_down(conn, target_version=82)
            v82_indexes = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
            }
            conn.execute("CREATE INDEX IF NOT EXISTS idx_task_queue_type ON task_queue(task_type)")
            run_migrations(conn)
            v83_indexes = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
            }
            assert "idx_task_queue_type" not in v83_indexes
            assert len(v83_indexes) < len(v82_indexes), (
                f"Expected net index shrink: v83={len(v83_indexes)} vs v82={len(v82_indexes)}"
            )

            # Seed enough rows so ANALYZE produces realistic plans.
            for i in range(60):
                conn.execute(
                    "INSERT INTO memories (id, content, source_file, created_at, updated_at, tenant_id, metadata) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        f"lessons/m-{i}",
                        f"body {i}",
                        f"lessons/m-{i}.md",
                        f"2026-12-01T00:00:{i:02d}Z",
                        f"2026-12-01T00:00:{i:02d}Z",
                        "tenant-a" if i % 2 == 0 else "tenant-b",
                        f'{{"project": "proj-{i % 3}"}}',
                    ),
                )
                conn.execute(
                    "INSERT INTO search_phase_stats (query_id, phase_name, latency_ms, created_at) "
                    "VALUES (?, ?, ?, ?)",
                    (f"q-{i}", "fts" if i % 2 == 0 else "vec", float(i), 1700000000.0 + i),
                )
                conn.execute(
                    "INSERT INTO memory_ctr_feedback (query_id, id, returned_at, clicked_at) VALUES (?, ?, ?, ?)",
                    (f"q-{i}", f"lessons/m-{i}", 1700000000.0 + i, 1700000001.0 + i if i % 5 == 0 else None),
                )
                conn.execute(
                    "INSERT INTO user_profile_access_log (note_id, source, category, tags, accessed_at, tenant_id) "
                    "VALUES (?, 'search', 'lessons', '[]', ?, 'tenant-a')",
                    (f"lessons/m-{i}", 1700000000.0 + i),
                )
                conn.execute(
                    "INSERT INTO splade_tokens (memory_id, vocab_id, weight, created_at, tenant_id) "
                    "VALUES (?, ?, ?, ?, 'tenant-a')",
                    (f"lessons/m-{i}", i % 5, 0.5 + (i * 0.01), 1700000000.0 + i),
                )
                conn.execute(
                    "INSERT INTO task_queue (task_type, payload, status, priority, created_at) "
                    "VALUES ('embed', '{}', ?, ?, ?)",
                    ("pending" if i < 3 else "completed", i, f"2026-12-01 00:00:{i:02d}"),
                )
                conn.execute(
                    "INSERT INTO saga_log (saga_id, saga_name, step_idx, step_name, status, ts) "
                    "VALUES (?, 'save', 0, 'write', 'done', '2026-12-01 00:00:00')",
                    (f"saga-{i}",),
                )
                conn.execute(
                    "INSERT INTO belief_assertions (memory_id, belief_status, confidence, epistemic_source, tenant_id) "
                    "VALUES (?, 'active', ?, 'agent', 'tenant-a')",
                    (f"lessons/m-{i}", float(i) / 100.0),
                )
            conn.commit()
            conn.execute("ANALYZE")

            p_stats = _eqp(
                conn,
                "SELECT phase_name, AVG(latency_ms) FROM search_phase_stats "
                "WHERE created_at >= ? GROUP BY phase_name",
                (1700000010.0,),
            )
            assert "idx_search_phase_stats_created_phase_lat" in p_stats
            assert "COVERING INDEX" in p_stats

            p_ctr = _eqp(
                conn,
                "SELECT COUNT(*) FROM memory_ctr_feedback WHERE clicked_at IS NOT NULL AND returned_at >= ?",
                (1700000010.0,),
            )
            assert "idx_ctr_returned_clicked" in p_ctr

            p_prof = _eqp(
                conn,
                "SELECT id FROM user_profile_access_log WHERE accessed_at >= ?",
                (1700000010.0,),
            )
            assert "idx_user_profile_access_log_accessed_at" in p_prof

            p_splade = _eqp(
                conn,
                "SELECT memory_id, weight FROM splade_tokens WHERE vocab_id = ?",
                (2,),
            )
            assert "idx_st_vocab_covering" in p_splade
            assert "COVERING INDEX" in p_splade

            p_belief = _eqp(
                conn,
                "SELECT id, confidence FROM belief_assertions WHERE belief_status = 'active' "
                "ORDER BY confidence DESC LIMIT 5",
            )
            assert "idx_belief_assertions_status_conf" in p_belief
            assert "USE TEMP B-TREE FOR ORDER BY" not in p_belief

            p_task = _eqp(
                conn,
                "SELECT id FROM task_queue WHERE status = 'pending' "
                "ORDER BY priority DESC, created_at ASC LIMIT 1",
            )
            assert "idx_task_queue_pending_priority" in p_task
            assert "USE TEMP B-TREE FOR ORDER BY" not in p_task

            p_saga = _eqp(
                conn,
                "SELECT step_idx, status FROM saga_log WHERE saga_id = ?",
                ("saga-1",),
            )
            assert "idx_saga_log_saga_step_status" in p_saga
            assert "COVERING INDEX" in p_saga

            p_proj = _eqp(
                conn,
                "SELECT id FROM memories WHERE deleted_at IS NULL AND json_extract(metadata, '$.project') = ?",
                ("proj-1",),
            )
            assert "idx_memories_project" in p_proj

            p_sync = _eqp(
                conn,
                "SELECT id FROM memories WHERE deleted_at IS NULL AND tenant_id = ? AND updated_at > ?",
                ("tenant-a", "2026-12-01T00:00:10Z"),
            )
            assert "idx_memories_tenant_updated" in p_sync
        finally:
            conn.close()


class TestJournalCompactionAndSchemaShortCircuit:
    """F-008 / P-002 / P-018: single-table journal.db, incremental vacuum, pragma cache."""

    def test_journal_schema_short_circuit_and_auto_vacuum(self, tmp_path: Path) -> None:
        from infra.db import connection_pool, open_db
        from infra.write_journal import _INITIALIZED_JOURNAL_PATHS, _clear_local_conns, init_journal_db

        jpath = tmp_path / "journal.db"
        _INITIALIZED_JOURNAL_PATHS.discard(str(jpath))
        _clear_local_conns()
        try:
            init_journal_db(jpath)
            conn = connection_pool.get(str(jpath))
            try:
                tables = {
                    r[0]
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                    ).fetchall()
                }
                assert tables == {"write_journal", "journal_failed"}
                av = conn.execute("PRAGMA auto_vacuum").fetchone()[0]
                assert av == 2  # INCREMENTAL
            finally:
                connection_pool.put(conn)

            with open_db(jpath, write=False, pooled=False) as ro:
                tables2 = {
                    r[0]
                    for r in ro.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                    ).fetchall()
                }
                assert tables2 == {"write_journal", "journal_failed"}
        finally:
            connection_pool.close(str(jpath))
            _clear_local_conns()
            _INITIALIZED_JOURNAL_PATHS.discard(str(jpath))

    def test_enforce_journal_size_limit_reclaims_disk_and_keeps_pending(self, tmp_path: Path) -> None:
        from infra.write_journal import (
            _INITIALIZED_JOURNAL_PATHS,
            _clear_local_conns,
            _enforce_journal_size_limit,
            _get_journal_conn,
            _journal_file_size,
            init_journal_db,
        )

        jpath = tmp_path / "journal.db"
        _INITIALIZED_JOURNAL_PATHS.discard(str(jpath))
        _clear_local_conns()
        try:
            init_journal_db(jpath)
            conn = _get_journal_conn(jpath)
            payload = "x" * 4096
            for i in range(150):
                conn.execute(
                    "INSERT INTO write_journal "
                    "(note_id, agent_id, category, title_slug, content, status, processed_at) "
                    "VALUES (?, 'a1', 'lessons', ?, ?, 'applied', ?)",
                    (f"lessons/n-{i}", f"n-{i}", payload, f"2026-01-01 00:{i // 60:02d}:{i % 60:02d}"),
                )
            conn.execute(
                "INSERT INTO write_journal "
                "(note_id, agent_id, category, title_slug, content, status, processed_at) "
                "VALUES ('lessons/keep', 'a1', 'lessons', 'keep', 'pending body', 'pending', NULL)"
            )
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

            size_before = _journal_file_size(jpath)
            assert size_before > 200_000

            _enforce_journal_size_limit(jpath, conn=conn, size_limit=100_000)
            size_after = _journal_file_size(jpath)
            assert size_after < size_before * 0.5
            assert conn.execute("SELECT COUNT(*) FROM write_journal WHERE status='pending'").fetchone()[0] == 1
        finally:
            _clear_local_conns()
            _INITIALIZED_JOURNAL_PATHS.discard(str(jpath))

    def test_pragma_cache_preserved_until_inode_changes(self, tmp_path: Path) -> None:
        from save import pipeline

        db_path = tmp_path / "memory.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT)")
        conn.close()

        pipeline.clear_pragma_cache()
        assert pipeline._ensure_db_exists(db_path) is True
        with pipeline._pragma_cache_lock:
            pipeline._pragma_cache[str(db_path)] = {"id", "content"}

        # Repeated calls on the same inode keep cached PRAGMA columns intact.
        assert pipeline._ensure_db_exists(db_path) is True
        assert str(db_path) in pipeline._pragma_cache
        pipeline._invalidate_pragma_cache_if_replaced(db_path)
        assert str(db_path) in pipeline._pragma_cache

        # Replacing the file with a new inode invalidates the cache entry.
        tmp_new = tmp_path / "memory_new.db"
        conn2 = sqlite3.connect(str(tmp_new))
        conn2.execute("CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT, extra TEXT)")
        conn2.close()
        os.replace(str(tmp_new), str(db_path))
        pipeline._invalidate_pragma_cache_if_replaced(db_path)
        assert str(db_path) not in pipeline._pragma_cache


class TestRetentionAndAuditGzip:
    """F-009 / F-046: rolling TTL retention + verified gzip rotation of audit_sink archives."""

    def test_prune_ephemeral_tables_respects_ttls_and_incomplete_sagas(self, tmp_path: Path) -> None:
        from cron.cron_log_retention import prune_ephemeral_tables

        db_path = tmp_path / "ret.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE user_profile_access_log (id INTEGER PRIMARY KEY, accessed_at REAL)")
        conn.execute(
            "CREATE TABLE task_queue (id INTEGER PRIMARY KEY, status TEXT, completed_at TEXT, started_at TEXT, created_at TEXT)"
        )
        conn.execute("CREATE TABLE saga_log (id INTEGER PRIMARY KEY, saga_id TEXT, status TEXT, ts TEXT)")

        now_ts = 1_760_000_000.0
        # user_profile_access_log: 40d old deleted, 5d old kept
        conn.executemany(
            "INSERT INTO user_profile_access_log (accessed_at) VALUES (?)",
            [(now_ts - 40 * 86400,), (now_ts - 5 * 86400,)],
        )
        # task_queue: 30h completed deleted, 2h completed kept, 30h pending kept
        conn.executemany(
            "INSERT INTO task_queue (status, completed_at, created_at) VALUES (?, datetime(?, 'unixepoch'), datetime(?, 'unixepoch'))",
            [
                ("completed", now_ts - 30 * 3600, now_ts - 30 * 3600),
                ("completed", now_ts - 2 * 3600, now_ts - 2 * 3600),
                ("pending", None, now_ts - 30 * 3600),
            ],
        )
        # saga_log: old completed (intent+done) deleted, old incomplete kept, recent done kept
        conn.executemany(
            "INSERT INTO saga_log (saga_id, status, ts) VALUES (?, ?, datetime(?, 'unixepoch'))",
            [
                ("s-old-done", "intent", now_ts - 30 * 3600),
                ("s-old-done", "done", now_ts - 30 * 3600),
                ("s-old-open", "intent", now_ts - 30 * 3600),
                ("s-new-done", "intent", now_ts - 2 * 3600),
                ("s-new-done", "done", now_ts - 2 * 3600),
            ],
        )
        conn.commit()
        conn.close()

        stats = prune_ephemeral_tables(db_path, now_ts=now_ts)
        assert stats["user_profile_access_log"] == {"eligible": 1, "deleted": 1}
        assert stats["task_queue_24h"] == {"eligible": 1, "deleted": 1}
        assert stats["saga_log_done_24h"] == {"eligible": 2, "deleted": 2}

        check = sqlite3.connect(str(db_path))
        try:
            assert check.execute("SELECT COUNT(*) FROM user_profile_access_log").fetchone()[0] == 1
            assert check.execute("SELECT COUNT(*) FROM task_queue").fetchone()[0] == 2
            remaining_sagas = {r[0] for r in check.execute("SELECT saga_id FROM saga_log").fetchall()}
            assert remaining_sagas == {"s-old-open", "s-new-done"}
        finally:
            check.close()

    def test_compress_rotated_audit_sinks_verifies_and_removes_source(self, tmp_path: Path) -> None:
        from infra.audit import compress_rotated_audit_sinks

        active = tmp_path / "audit_sink.jsonl"
        r1 = tmp_path / "audit_sink.jsonl.1"
        r2 = tmp_path / "audit_sink.jsonl.2"
        body1 = ('{"event":"one"}\n' * 200).encode("utf-8")
        body2 = ('{"event":"two"}\n' * 200).encode("utf-8")
        active.write_bytes(b'{"event":"live"}\n')
        r1.write_bytes(body1)
        r2.write_bytes(body2)

        report = compress_rotated_audit_sinks(tmp_path)
        assert report["errors"] == []
        assert set(report["compressed"]) == {"audit_sink.jsonl.1.gz", "audit_sink.jsonl.2.gz"}
        assert active.exists()
        assert not r1.exists() and not r2.exists()
        assert gzip.decompress((tmp_path / "audit_sink.jsonl.1.gz").read_bytes()) == body1
        assert gzip.decompress((tmp_path / "audit_sink.jsonl.2.gz").read_bytes()) == body2
        assert report["bytes_after"] < report["bytes_before"]


class TestRebuildVecIndexIntegrityAndBatch:
    """F-007 / P-001 / P-017: refuse mock unless --allow-mock, real model_id, batch add."""

    def test_refuses_mock_by_default_and_batches_with_allow_mock(self, tmp_path: Path) -> None:
        import rebuild_vec_index as rvi
        from infra.embedding_search import _MockEmbeddingModel
        from infra.migration_runner import run_migrations

        db_path = tmp_path / "vec.db"
        conn = sqlite3.connect(str(db_path))
        run_migrations(conn)
        conn.execute(
            "INSERT INTO memories (id, content, source_file, created_at) "
            "VALUES ('lessons/a', 'alpha text', 'lessons/a.md', '2026-12-01T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO memories (id, content, source_file, created_at) "
            "VALUES ('lessons/b', 'beta text', 'lessons/b.md', '2026-12-01T00:00:00Z')"
        )
        conn.commit()
        conn.close()

        fake_es = mock.MagicMock()
        fake_es.model = _MockEmbeddingModel(dim=32)

        with mock.patch.object(rvi, "get_embedding_search", return_value=fake_es):
            with pytest.raises(RuntimeError, match="Refusing to rebuild vector index"):
                rvi.rebuild_vec_index(db_path)

            stats = rvi.rebuild_vec_index(db_path, allow_mock=True)
            assert stats["dim"] == 32
            assert stats["n_indexed"] == 2
            assert stats["model_id"] == "mock:_MockEmbeddingModel:dim=32"

        check = sqlite3.connect(str(db_path))
        try:
            row = check.execute("SELECT n_vectors, dim, model_id FROM memory_vec_idx WHERE id=1").fetchone()
            assert row == (2, 32, "mock:_MockEmbeddingModel:dim=32")
            assert check.execute("SELECT COUNT(*) FROM memory_vec_keys").fetchone()[0] == 2
        finally:
            check.close()


class TestOptionalMLEncoders:
    """F-029 / P-006 / P-007: torch-free ColBERT import, NumPy MaxSim, SPLADE fast-fail & mask."""

    def test_colbert_imports_without_torch_and_maxsim_matches_reference(self) -> None:
        import infra.colbert_encoder as ce

        importlib.reload(ce)
        assert callable(ce.maxsim_score)
        assert ce.maxsim_score([], [[1.0, 2.0]]) == 0.0
        assert ce.maxsim_score([[0.0, 0.0]], [[1.0, 2.0]]) == 0.0

        rng = np.random.default_rng(42)
        q = rng.normal(size=(8, 32)).astype(np.float32)
        d = rng.normal(size=(24, 32)).astype(np.float32)
        d[0] = 0.0  # exercise zero-norm path

        def _ref_maxsim(qv_list: list[list[float]], dv_list: list[list[float]]) -> float:
            total = 0.0
            for qv in qv_list:
                best = -1.0
                qa = np.array(qv, dtype=np.float64)
                nq = float(np.linalg.norm(qa))
                for dv in dv_list:
                    da = np.array(dv, dtype=np.float64)
                    nd = float(np.linalg.norm(da))
                    s = 0.0 if (nq < 1e-9 or nd < 1e-9) else float(np.dot(qa, da) / (nq * nd))
                    if s > best:
                        best = s
                total += max(0.0, best)
            return total

        got = ce.maxsim_score(q, d)
        expected = _ref_maxsim(q.tolist(), d.tolist())
        assert abs(got - expected) < 1e-4

    def test_splade_import_error_cached_and_extract_helper(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import infra.splade_encoder as se

        monkeypatch.setattr(se, "_splade_import_error", True)
        monkeypatch.setattr(se, "_splade_load_attempted", True)
        monkeypatch.setenv("MEMORY_SPLADE_RETRY", "1")
        monkeypatch.setenv("MEMORY_TEST_SPLADE", "1")
        t0 = time.perf_counter()
        for _ in range(100):
            assert se._get_splade_model() == (None, None)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 20.0

        # Minimal fake tensor verifying >0.01 filter + single .cpu().tolist() transfer.
        class _FakeTensor:
            def __init__(self, arr: np.ndarray) -> None:
                self._arr = np.asarray(arr, dtype=np.float32)

            def __gt__(self, other: float) -> _FakeTensor:
                return _FakeTensor(self._arr > other)

            def __getitem__(self, idx: _FakeTensor) -> _FakeTensor:
                return _FakeTensor(self._arr[idx._arr.astype(np.int64)])

            def squeeze(self, dim: int = -1) -> _FakeTensor:
                return _FakeTensor(np.squeeze(self._arr, axis=dim))

            def numel(self) -> int:
                return int(self._arr.size)

            def cpu(self) -> _FakeTensor:
                return self

            def tolist(self):
                return self._arr.tolist()

        class _FakeTorch:
            @staticmethod
            def nonzero(mask: _FakeTensor, as_tuple: bool = False) -> _FakeTensor:
                idx = np.argwhere(mask._arr.astype(bool))
                return _FakeTensor(idx.astype(np.int64))

        monkeypatch.setattr(se, "torch", _FakeTorch)
        vec = _FakeTensor([0.0, 0.005, 0.5, 0.01, 2.0])
        pairs = se._extract_sparse_pairs(vec, threshold=0.01)
        assert [(int(k), round(v, 3)) for k, v in pairs] == [(4, 2.0), (2, 0.5)]


class TestPoolWriteQueueAndWorker:
    """F-039 / P-013 / P-015 / P-019 / R3-N2."""

    def test_pool_pragmas_ordered_dict_and_r3_n2(self, tmp_path: Path) -> None:
        from infra.db import _ConnectionPool

        pool = _ConnectionPool(max_size=4)
        db_path = str(tmp_path / "pool.db")
        try:
            assert isinstance(pool._pool, OrderedDict)
            conn = pool.get(db_path)
            assert conn.execute("PRAGMA cache_size").fetchone()[0] == -65536
            assert conn.execute("PRAGMA temp_store").fetchone()[0] == 2  # MEMORY
            assert pool.get_depth(conn) == 1

            # R3-N2: evicting a stale handle must not wipe replacement conn state.
            key = (db_path, threading.current_thread().ident or 0, "default")
            stale_conn = sqlite3.connect(":memory:")
            pool._evict_and_close_conn(key, stale_conn)
            assert pool._pool.get(key) is conn
            assert pool.get_depth(conn) == 1
            pool.put(conn)
            assert pool.get_depth(conn) == 0
        finally:
            pool.close_all()

    def test_proxy_connection_row_factory_no_memory_db(self, tmp_path: Path) -> None:
        from infra.db_write_queue import ProxyConnection, sqlite_write_queue

        db_path = tmp_path / "wq.db"
        conn = sqlite_write_queue.start_session(db_path)
        try:
            assert isinstance(conn, ProxyConnection)
            conn.row_factory = sqlite3.Row
            conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT)")
            conn.execute("INSERT INTO t (id, name) VALUES (1, 'alpha')")
            conn.commit()
            real_connect = sqlite3.connect
            with mock.patch("infra.db_write_queue.sqlite3.connect", side_effect=AssertionError("unexpected :memory: DB")) as m:
                row = conn.execute("SELECT id, name FROM t WHERE id = 1").fetchone()
                m.assert_not_called()
            assert row is not None
            assert row[0] == 1
            assert row["name"] == "alpha"
            assert row.keys() == ["id", "name"]
            assert real_connect is sqlite3.connect
        finally:
            conn.close()

    def test_worker_wakeup_event_exits_promptly(self, tmp_path: Path) -> None:
        import background.background_worker as bw

        db_path = tmp_path / "worker.db"
        bw._shutdown = False
        bw._wakeup_event.clear()
        t = threading.Thread(target=bw.run_worker, kwargs={"db_path": db_path, "interval": 30, "once": False}, daemon=True)
        t.start()
        time.sleep(0.15)
        t0 = time.monotonic()
        bw._handle_signal(0, None)
        t.join(timeout=3.0)
        elapsed = time.monotonic() - t0
        bw._shutdown = False
        bw._wakeup_event.clear()
        assert not t.is_alive()
        assert elapsed < 1.5
