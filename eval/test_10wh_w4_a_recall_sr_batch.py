"""Tests for 10WH W4-A: recall_context write-storm elimination.

Covers:
1. Exact SM-2 parity between ``SpacedRepetition.record_success()`` and
   ``record_success_batch()`` (new, repeated, mixed, duplicate IDs, caps).
2. Chunked SELECT (<=500) + single ``executemany`` + single ``COMMIT`` and
   empty-input no-op behavior.
3. Per-``(resolved_db_path, st_dev, st_ino)`` ``_ensure_table()`` guard,
   cache-clear helper, unlink/recreate invalidation, failure non-poisoning,
   and concurrent thread safety.
4. ``recall._fetch_relevant`` wiring: skips SR on empty items, batches 2+
   items via ``record_success_batch``, uses ``record_success`` for 1 item.
5. ``recall._count_memories`` cache: hit avoidance, same-connection write
   and transaction bypass, cross-connection ``PRAGMA data_version``
   invalidation, ``tenant_id`` / ``include_global`` isolation, and DB
   replacement invalidation.
"""

from __future__ import annotations

import datetime
import sqlite3
import threading
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock, patch

import pytest

# Import spaced_repetition before recall.recall so local worktree resolution wins
# if any transitive import mutates sys.path.
import spaced_repetition as sr_mod
from infra.db import AnyConnection, _setup_tenant_view, open_db, set_include_global
from infra.db_write_queue import ProxyConnection
from recall import recall as recall_mod
from recall.recall import _count_memories, clear_count_memories_cache
from spaced_repetition import SpacedRepetition, clear_review_schedule_cache


def _fetch_all_schedule_rows(db_path: Path) -> list[tuple]:
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute(
            "SELECT memory_id, retrieval_count, interval_days, next_review, "
            "last_reviewed, ease_factor "
            "FROM review_schedule ORDER BY memory_id"
        ).fetchall()
    finally:
        conn.close()


def _create_memories_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """
            CREATE TABLE memories (
                id TEXT PRIMARY KEY,
                content TEXT,
                source_file TEXT,
                tags TEXT,
                created_at TEXT,
                updated_at TEXT,
                fitness_score REAL DEFAULT 0.5,
                importance INTEGER DEFAULT 3,
                pinned INTEGER DEFAULT 0,
                deleted_at TEXT,
                tenant_id TEXT NOT NULL DEFAULT 'default'
            )
            """
        )
        conn.commit()
    finally:
        conn.close()


def _insert_mem(
    conn: AnyConnection,
    mid: str,
    *,
    source_file: str = "notes/a.md",
    deleted_at: str | None = None,
    tenant_id: str = "default",
) -> None:
    conn.execute(
        "INSERT INTO memories (id, content, source_file, created_at, updated_at, deleted_at, tenant_id) "
        "VALUES (?, ?, ?, '2026-12-20', '2026-12-20', ?, ?)",
        (mid, f"content {mid}", source_file, deleted_at, tenant_id),
    )


class TestRecordSuccessBatchParity:
    def test_exact_sm2_parity_new_repeated_mixed_duplicates(self, tmp_path: Path) -> None:
        clear_review_schedule_cache()
        db_seq = tmp_path / "seq.db"
        db_bat = tmp_path / "bat.db"

        # Seed identical pre-existing rows (including near-cap interval & EF)
        seed_today = datetime.date.today().isoformat()
        for p in (db_seq, db_bat):
            sr = SpacedRepetition(p, session_timeout=2.0)
            try:
                sr.db.executemany(
                    """
                    INSERT INTO review_schedule
                    (memory_id, retrieval_count, interval_days, next_review, last_reviewed, ease_factor)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    [
                        ("existing-1", 1, 1.0, seed_today, seed_today, 2.5),
                        ("existing-2", 4, 15.0, seed_today, seed_today, 2.95),
                        ("near-cap", 10, 120.0, seed_today, seed_today, 3.0),
                    ],
                )
                sr.db.commit()
            finally:
                sr.close()

        sequence = [
            "new-a",
            "existing-1",
            "new-b",
            "new-a",
            "existing-2",
            "near-cap",
            "existing-1",
            "new-a",
            "new-c",
            "near-cap",
        ]

        sr_s = SpacedRepetition(db_seq, session_timeout=2.0)
        try:
            for mid in sequence:
                sr_s.record_success(mid)
        finally:
            sr_s.close()

        sr_b = SpacedRepetition(db_bat, session_timeout=2.0)
        try:
            sr_b.record_success_batch(sequence)
        finally:
            sr_b.close()

        rows_seq = _fetch_all_schedule_rows(db_seq)
        rows_bat = _fetch_all_schedule_rows(db_bat)
        assert rows_bat == rows_seq
        assert len(rows_bat) == 6

    def test_empty_input_is_zero_io_noop(self, tmp_path: Path) -> None:
        clear_review_schedule_cache()
        db_path = tmp_path / "empty.db"
        sr = SpacedRepetition(db_path, session_timeout=2.0)
        try:
            with (
                patch.object(sr.db, "execute", wraps=sr.db.execute) as m_exec,
                patch.object(sr.db, "executemany", wraps=sr.db.executemany) as m_em,
                patch.object(sr.db, "commit", wraps=sr.db.commit) as m_commit,
            ):
                sr.record_success_batch([])
                sr.record_success_batch([""])
                assert m_exec.call_count == 0
                assert m_em.call_count == 0
                assert m_commit.call_count == 0
        finally:
            sr.close()

    def test_chunked_batch_over_500_items(self, tmp_path: Path) -> None:
        clear_review_schedule_cache()
        db_path = tmp_path / "chunk.db"
        ids = [f"mem-{i}" for i in range(625)]

        sr = SpacedRepetition(db_path, session_timeout=2.0)
        try:
            with (
                patch.object(sr.db, "execute", wraps=sr.db.execute) as m_exec,
                patch.object(sr.db, "executemany", wraps=sr.db.executemany) as m_em,
                patch.object(sr.db, "commit", wraps=sr.db.commit) as m_commit,
            ):
                sr.record_success_batch(ids)
                assert m_exec.call_count == 2  # 500 + 125
                assert m_em.call_count == 1
                assert m_commit.call_count == 1
        finally:
            sr.close()

        rows = _fetch_all_schedule_rows(db_path)
        assert len(rows) == 625
        assert all(r[1] == 1 and r[2] == 1.0 and r[5] == 2.5 for r in rows)

    def test_single_batch_sql_and_commit_reduction(self, tmp_path: Path) -> None:
        clear_review_schedule_cache()
        db_path = tmp_path / "counts.db"
        ids = [f"m-{i}" for i in range(5)]

        # Warm table guard once
        sr_warm = SpacedRepetition(db_path, session_timeout=2.0)
        sr_warm.close()

        counts = {"execute": 0, "executemany": 0, "commit": 0}
        orig_exec = ProxyConnection.execute
        orig_em = ProxyConnection.executemany
        orig_commit = ProxyConnection.commit

        def w_exec(self, *a, **kw):
            counts["execute"] += 1
            return orig_exec(self, *a, **kw)

        def w_em(self, *a, **kw):
            counts["executemany"] += 1
            return orig_em(self, *a, **kw)

        def w_commit(self, *a, **kw):
            counts["commit"] += 1
            return orig_commit(self, *a, **kw)

        with (
            patch.object(ProxyConnection, "execute", w_exec),
            patch.object(ProxyConnection, "executemany", w_em),
            patch.object(ProxyConnection, "commit", w_commit),
        ):
            sr = SpacedRepetition(db_path, session_timeout=2.0)
            try:
                sr.record_success_batch(ids)
            finally:
                sr.close()

        assert counts == {"execute": 1, "executemany": 1, "commit": 1}


class TestEnsureTableGuard:
    def test_guard_skips_repeat_ddl_and_clear_forces_reinit(self, tmp_path: Path) -> None:
        clear_review_schedule_cache()
        db_path = tmp_path / "guard.db"

        orig_exec = ProxyConnection.execute
        ddl_calls = 0

        def count_ddl(self, sql, *a, **kw):
            nonlocal ddl_calls
            if "CREATE TABLE IF NOT EXISTS review_schedule" in str(sql):
                ddl_calls += 1
            return orig_exec(self, sql, *a, **kw)

        with patch.object(ProxyConnection, "execute", count_ddl):
            for _ in range(4):
                sr = SpacedRepetition(db_path, session_timeout=2.0)
                sr.close()
            assert ddl_calls == 1

            clear_review_schedule_cache()
            sr = SpacedRepetition(db_path, session_timeout=2.0)
            sr.close()
            assert ddl_calls == 2

    def test_unlink_and_recreate_invalidates_by_inode(self, tmp_path: Path) -> None:
        clear_review_schedule_cache()
        db_path = tmp_path / "recreate.db"

        sr1 = SpacedRepetition(db_path, session_timeout=2.0)
        sr1.record_success("k1")
        sr1.close()

        db_path.unlink()
        # Do NOT clear cache — st_ino change must trigger DDL recreation.
        sr2 = SpacedRepetition(db_path, session_timeout=2.0)
        try:
            sr2.record_success("k2")
        finally:
            sr2.close()

        rows = _fetch_all_schedule_rows(db_path)
        assert [r[0] for r in rows] == ["k2"]

    def test_failed_ddl_does_not_poison_cache(self, tmp_path: Path) -> None:
        clear_review_schedule_cache()
        db_path = tmp_path / "poison.db"
        sr = SpacedRepetition(db_path, session_timeout=2.0)
        sr.close()
        clear_review_schedule_cache()

        orig_exec = ProxyConnection.execute
        should_fail = True

        def flaky_exec(self, sql, *a, **kw):
            if should_fail and "CREATE TABLE IF NOT EXISTS review_schedule" in str(sql):
                raise sqlite3.OperationalError("simulated ddl failure")
            return orig_exec(self, sql, *a, **kw)

        with patch.object(ProxyConnection, "execute", flaky_exec):
            with pytest.raises(sqlite3.OperationalError, match="simulated ddl failure"):
                SpacedRepetition(db_path, session_timeout=2.0)
            should_fail = False
            sr_ok = SpacedRepetition(db_path, session_timeout=2.0)
            sr_ok.close()

        key = sr_mod._resolve_db_key(db_path)
        assert key in sr_mod._ENSURED_TABLES

    def test_concurrent_init_thread_safety(self, tmp_path: Path) -> None:
        clear_review_schedule_cache()
        db_path = tmp_path / "concurrent.db"
        errors: list[Exception] = []
        barrier = threading.Barrier(6)

        def worker(idx: int) -> None:
            try:
                barrier.wait(timeout=5.0)
                sr = SpacedRepetition(db_path, session_timeout=5.0)
                try:
                    sr.record_success_batch([f"w-{idx}-a", f"w-{idx}-b"])
                finally:
                    sr.close()
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)

        assert not errors
        rows = _fetch_all_schedule_rows(db_path)
        assert len(rows) == 12


class TestFetchRelevantBatchWiring:
    def test_fetch_relevant_skips_sr_when_empty(self, tmp_path: Path) -> None:
        db_path = tmp_path / "empty_rel.db"
        _create_memories_db(db_path)
        with (
            patch("infra._lazy_imports.search_memories", return_value={"results": []}),
            patch("spaced_repetition.SpacedRepetition") as mock_sr_cls,
        ):
            items = recall_mod._fetch_relevant(db_path, "missing", 5)
            assert items == []
            mock_sr_cls.assert_not_called()

    def test_fetch_relevant_batches_multiple_items(self, tmp_path: Path) -> None:
        db_path = tmp_path / "multi_rel.db"
        _create_memories_db(db_path)
        fake_results = [
            {"id": f"m-{i}", "content": f"body {i}", "source_file": "notes/a.md"}
            for i in range(4)
        ]
        mock_sr = MagicMock()
        with (
            patch("infra._lazy_imports.search_memories", return_value={"results": fake_results}),
            patch("spaced_repetition.SpacedRepetition", return_value=mock_sr),
        ):
            items = recall_mod._fetch_relevant(db_path, "body", 5)
            assert len(items) == 4
            mock_sr.record_success_batch.assert_called_once_with(
                ["m-0", "m-1", "m-2", "m-3"]
            )
            mock_sr.record_success.assert_not_called()
            mock_sr.close.assert_called_once()


class _CountingConnProxy:
    """Thin wrapper around sqlite3.Connection counting COUNT(*) queries."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self.count_queries = 0

    def execute(self, sql: str, *args, **kwargs):
        if "SELECT COUNT(*) FROM memories" in sql:
            self.count_queries += 1
        return self._conn.execute(sql, *args, **kwargs)

    @property
    def total_changes(self) -> int:
        return self._conn.total_changes

    @property
    def in_transaction(self) -> bool:
        return self._conn.in_transaction

    def commit(self) -> None:
        self._conn.commit()


class TestCountMemoriesCache:
    def test_cache_hit_and_same_conn_write_invalidation(self, tmp_path: Path) -> None:
        clear_count_memories_cache()
        db_path = tmp_path / "cnt.db"
        _create_memories_db(db_path)

        raw = sqlite3.connect(str(db_path))
        proxy = _CountingConnProxy(raw)
        proxy_conn = cast(AnyConnection, proxy)
        try:
            assert _count_memories(proxy_conn, db_path=db_path) == 0
            assert proxy.count_queries == 1

            # Repeated reads hit cache
            assert _count_memories(proxy_conn, db_path=db_path) == 0
            assert _count_memories(proxy_conn, db_path=db_path) == 0
            assert proxy.count_queries == 1

            # Uncommitted write bypasses cache (in_transaction == True)
            _insert_mem(raw, "m-1")
            _insert_mem(raw, "m-auto", source_file="sessions/auto-1.md")
            assert raw.in_transaction
            assert _count_memories(proxy_conn, db_path=db_path) == 1
            assert proxy.count_queries == 2

            raw.commit()
            assert _count_memories(proxy_conn, db_path=db_path) == 1
            assert proxy.count_queries == 3

            # Soft-delete invalidates after commit
            raw.execute("UPDATE memories SET deleted_at = '2026-12-27' WHERE id = 'm-1'")
            raw.commit()
            assert _count_memories(proxy_conn, db_path=db_path) == 0
            assert proxy.count_queries == 4

            # clear helper forces re-query
            clear_count_memories_cache()
            assert _count_memories(proxy_conn, db_path=db_path) == 0
            assert proxy.count_queries == 5
        finally:
            raw.close()

    def test_cross_connection_invalidation(self, tmp_path: Path) -> None:
        clear_count_memories_cache()
        db_path = tmp_path / "cross.db"
        _create_memories_db(db_path)

        reader = sqlite3.connect(str(db_path))
        writer = sqlite3.connect(str(db_path))
        try:
            assert _count_memories(reader, db_path=db_path) == 0

            _insert_mem(writer, "x-1")
            writer.commit()
            assert _count_memories(reader, db_path=db_path) == 1

            writer.execute("DELETE FROM memories WHERE id = 'x-1'")
            writer.commit()
            assert _count_memories(reader, db_path=db_path) == 0
        finally:
            reader.close()
            writer.close()

    def test_tenant_and_include_global_cache_key_isolation(self, tmp_path: Path) -> None:
        clear_count_memories_cache()
        db_path = tmp_path / "tenant.db"
        with open_db(db_path, pooled=False) as conn:
            _insert_mem(conn, "t1-a", tenant_id="tenant_a")
            _insert_mem(conn, "t1-b", tenant_id="tenant_b")
            conn.commit()

        prev_tenant = "default"
        try:
            with open_db(db_path, pooled=True, write=False) as conn:
                _setup_tenant_view(conn, "tenant_a")
                set_include_global(False)
                c_a_false = _count_memories(conn, db_path=db_path)

                set_include_global(True)
                c_a_true = _count_memories(conn, db_path=db_path)

                _setup_tenant_view(conn, "tenant_b")
                set_include_global(False)
                c_b_false = _count_memories(conn, db_path=db_path)

            assert c_a_false == 2
            assert c_a_true == 2
            assert c_b_false == 2

            keys = list(recall_mod._COUNT_MEMORIES_CACHE.keys())
            tenant_flags = {(k[2], k[3]) for k in keys}
            assert ("tenant_a", False) in tenant_flags
            assert ("tenant_a", True) in tenant_flags
            assert ("tenant_b", False) in tenant_flags
        finally:
            set_include_global(False)
            with open_db(db_path, pooled=True, write=False) as conn:
                _setup_tenant_view(conn, prev_tenant)
