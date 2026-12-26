"""Tests for 10WH W4-A: recall_context write-storm elimination.

Covers:
1. Exact SM-2 parity between ``SpacedRepetition.record_success()`` and
   ``record_success_batch()`` (new, repeated, mixed, duplicate IDs, caps).
2. Chunked SELECT (<=500) + single ``executemany`` + single ``COMMIT``,
   empty-input no-op, bare ``str``/``bytes`` ``TypeError`` rejection, and
   rollback-on-failure before ``close()``.
3. Per-``(resolved_db_path, st_dev, st_ino)`` ``_ensure_table()`` guard,
   cache-clear helper, unlink/recreate invalidation (verified via DDL spy
   and changed inode), failure non-poisoning + session close, and concurrent
   thread safety.
4. ``recall._fetch_relevant`` wiring: skips SR on empty items, batches 2+
   items via ``record_success_batch``, uses ``record_success`` for 1 item,
   and skips wasted ``_count_memories`` cache probes after SR writes.
5. ``recall._count_memories`` cache: hit avoidance, same-connection write
   and transaction bypass, post-checkpoint WAL reuse invalidation via
   ``<db>-shm`` header, torn-SHM bypass, multi-reader cache sharing without
   ``PRAGMA data_version`` thrashing, ``tenant_id`` / ``include_global``
   isolation, and DB replacement invalidation.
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

    def test_bare_str_and_bytes_raise_type_error(self, tmp_path: Path) -> None:
        clear_review_schedule_cache()
        db_path = tmp_path / "bad_type.db"
        sr = SpacedRepetition(db_path, session_timeout=2.0)
        try:
            with (
                patch.object(sr.db, "execute", wraps=sr.db.execute) as m_exec,
                patch.object(sr.db, "executemany", wraps=sr.db.executemany) as m_em,
                patch.object(sr.db, "commit", wraps=sr.db.commit) as m_commit,
            ):
                with pytest.raises(TypeError, match="bare str or bytes"):
                    sr.record_success_batch("mem-123")
                with pytest.raises(TypeError, match="bare str or bytes"):
                    sr.record_success_batch(b"mem-123")  # type: ignore[arg-type]
                assert m_exec.call_count == 0
                assert m_em.call_count == 0
                assert m_commit.call_count == 0
        finally:
            sr.close()

        assert _fetch_all_schedule_rows(db_path) == []

    def test_mid_batch_executemany_failure_rolls_back_before_close(
        self, tmp_path: Path
    ) -> None:
        clear_review_schedule_cache()
        db_path = tmp_path / "mid_em_fail.db"
        sr = SpacedRepetition(db_path, session_timeout=2.0)
        orig_em = sr.db.executemany

        def partial_then_fail(sql, params):
            # Insert a valid row into the active transaction before raising so
            # we prove rollback (not just empty input) prevents commit-on-close.
            rows = list(params)
            orig_em(sql, rows[:1])
            raise sqlite3.OperationalError("simulated mid-executemany failure")

        try:
            with (
                patch.object(sr.db, "executemany", side_effect=partial_then_fail),
                pytest.raises(
                    sqlite3.OperationalError, match="simulated mid-executemany failure"
                ),
            ):
                sr.record_success_batch(["m-1", "m-2", "m-3"])
        finally:
            sr.close()

        assert _fetch_all_schedule_rows(db_path) == []

    def test_batch_commit_failure_rolls_back_before_close(self, tmp_path: Path) -> None:
        clear_review_schedule_cache()
        db_path = tmp_path / "batch_commit_fail.db"
        sr = SpacedRepetition(db_path, session_timeout=2.0)
        try:
            with (
                patch.object(
                    sr.db,
                    "commit",
                    side_effect=sqlite3.OperationalError("simulated commit failure"),
                ),
                pytest.raises(
                    sqlite3.OperationalError, match="simulated commit failure"
                ),
            ):
                sr.record_success_batch(["m-1", "m-2"])
        finally:
            sr.close()

        assert _fetch_all_schedule_rows(db_path) == []

    def test_record_success_commit_failure_rolls_back_before_close(
        self, tmp_path: Path
    ) -> None:
        clear_review_schedule_cache()
        db_path = tmp_path / "single_commit_fail.db"
        sr = SpacedRepetition(db_path, session_timeout=2.0)
        try:
            with (
                patch.object(
                    sr.db,
                    "commit",
                    side_effect=sqlite3.OperationalError("simulated single commit fail"),
                ),
                pytest.raises(
                    sqlite3.OperationalError, match="simulated single commit fail"
                ),
            ):
                sr.record_success("m-solo")
        finally:
            sr.close()

        assert _fetch_all_schedule_rows(db_path) == []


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
        decoy_path = tmp_path / "recreate_old.db"

        orig_exec = ProxyConnection.execute
        ddl_calls = 0

        def count_ddl(self, sql, *a, **kw):
            nonlocal ddl_calls
            if "CREATE TABLE IF NOT EXISTS review_schedule" in str(sql):
                ddl_calls += 1
            return orig_exec(self, sql, *a, **kw)

        with patch.object(ProxyConnection, "execute", count_ddl):
            sr1 = SpacedRepetition(db_path, session_timeout=2.0)
            key1 = sr1._db_key
            sr1.record_success("k1")
            sr1.close()
            assert ddl_calls == 1

            # Rename old DB aside so Linux/APFS cannot reuse its inode for the new DB.
            db_path.rename(decoy_path)
            for suffix in ("-wal", "-shm"):
                sidecar = Path(f"{db_path}{suffix}")
                if sidecar.exists():
                    sidecar.unlink()

            # Do NOT clear cache — st_ino change must trigger DDL recreation.
            sr2 = SpacedRepetition(db_path, session_timeout=2.0)
            key2 = sr2._db_key
            try:
                sr2.record_success("k2")
            finally:
                sr2.close()
            assert ddl_calls == 2

        assert key1 is not None and key2 is not None
        assert key2 != key1
        rows = _fetch_all_schedule_rows(db_path)
        assert [r[0] for r in rows] == ["k2"]

    def test_failed_ddl_does_not_poison_cache_and_closes_session(
        self, tmp_path: Path
    ) -> None:
        clear_review_schedule_cache()
        db_path = tmp_path / "poison.db"
        sr = SpacedRepetition(db_path, session_timeout=2.0)
        sr.close()
        clear_review_schedule_cache()

        orig_exec = ProxyConnection.execute
        orig_close = ProxyConnection.close
        should_fail = True
        close_calls = 0
        retained_errors: list[BaseException] = []

        def flaky_exec(self, sql, *a, **kw):
            if should_fail and "CREATE TABLE IF NOT EXISTS review_schedule" in str(sql):
                raise sqlite3.OperationalError("simulated ddl failure")
            return orig_exec(self, sql, *a, **kw)

        def spy_close(self):
            nonlocal close_calls
            close_calls += 1
            return orig_close(self)

        with (
            patch.object(ProxyConnection, "execute", flaky_exec),
            patch.object(ProxyConnection, "close", spy_close),
        ):
            try:
                SpacedRepetition(db_path, session_timeout=2.0)
                pytest.fail("Expected OperationalError from _ensure_table")
            except sqlite3.OperationalError as exc:
                # Retain exception/traceback to prove session cleanup does not rely on GC.
                retained_errors.append(exc)

            assert close_calls == 1
            should_fail = False
            sr_ok = SpacedRepetition(db_path, session_timeout=1.0)
            try:
                sr_ok.record_success("recovered")
            finally:
                sr_ok.close()

        assert len(retained_errors) == 1
        key = sr_mod._resolve_db_key(db_path)
        assert key in sr_mod._ENSURED_TABLES
        assert [r[0] for r in _fetch_all_schedule_rows(db_path)] == ["recovered"]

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

    def test_fetch_relevant_uses_record_success_for_single_item(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "single_rel.db"
        _create_memories_db(db_path)
        fake_results = [
            {"id": "only-1", "content": "sole match", "source_file": "notes/a.md"}
        ]
        mock_sr = MagicMock()
        with (
            patch(
                "infra._lazy_imports.search_memories",
                return_value={"results": fake_results},
            ),
            patch("spaced_repetition.SpacedRepetition", return_value=mock_sr),
        ):
            items = recall_mod._fetch_relevant(db_path, "sole", 5)
            assert len(items) == 1
            mock_sr.record_success.assert_called_once_with("only-1")
            mock_sr.record_success_batch.assert_not_called()
            mock_sr.close.assert_called_once()

    def test_recall_context_with_sr_writes_skips_count_cache_probe(
        self, tmp_path: Path
    ) -> None:
        clear_count_memories_cache()
        db_path = tmp_path / "sr_skip_probe.db"
        with open_db(db_path, pooled=False) as conn:
            _insert_mem(conn, "r-1")
            _insert_mem(conn, "r-2")
            conn.commit()

        fake_results = [
            {"id": "r-1", "content": "body 1", "source_file": "notes/a.md"},
            {"id": "r-2", "content": "body 2", "source_file": "notes/a.md"},
        ]
        with (
            patch(
                "infra._lazy_imports.search_memories",
                return_value={"results": fake_results},
            ),
            patch(
                "infra.db_cache_guard.db_cache_guard_signature",
                side_effect=AssertionError("should bypass cache probe after SR write"),
            ),
        ):
            res = recall_mod.recall_context(
                query="body",
                include_pinned=False,
                include_recent_digests=False,
                include_high_importance=False,
                include_user_profile=False,
                db_path=str(db_path),
            )
        assert res["total_memories"] == 2
        assert len(res["sections"]["relevant"]) == 2

        # Queryless recalls still populate and hit the cache.
        res_q1 = recall_mod.recall_context(
            query="",
            include_pinned=False,
            include_recent_digests=False,
            include_high_importance=False,
            include_user_profile=False,
            db_path=str(db_path),
        )
        assert res_q1["total_memories"] == 2
        assert len(recall_mod._COUNT_MEMORIES_CACHE) == 1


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

    def test_multi_reader_connections_share_cache_without_thrashing(
        self, tmp_path: Path
    ) -> None:
        clear_count_memories_cache()
        db_path = tmp_path / "multi_reader.db"
        _create_memories_db(db_path)

        r1 = sqlite3.connect(str(db_path))
        writer = sqlite3.connect(str(db_path))
        try:
            # Force divergent connection-local PRAGMA data_version values.
            _insert_mem(writer, "seed-1")
            writer.commit()
            _ = r1.execute("PRAGMA data_version").fetchone()

            _insert_mem(writer, "seed-2")
            writer.commit()
            r2 = sqlite3.connect(str(db_path))
            try:
                p1 = _CountingConnProxy(r1)
                p2 = _CountingConnProxy(r2)
                c1 = cast(AnyConnection, p1)
                c2 = cast(AnyConnection, p2)

                dv1 = r1.execute("PRAGMA data_version").fetchone()[0]
                dv2 = r2.execute("PRAGMA data_version").fetchone()[0]
                assert dv1 != dv2

                assert _count_memories(c1, db_path=db_path) == 2
                assert _count_memories(c2, db_path=db_path) == 2
                assert _count_memories(c1, db_path=db_path) == 2
                assert _count_memories(c2, db_path=db_path) == 2

                assert p1.count_queries == 1
                assert p2.count_queries == 0
            finally:
                r2.close()
        finally:
            r1.close()
            writer.close()

    def test_same_conn_invalidation_after_wal_checkpoint_passive(
        self, tmp_path: Path
    ) -> None:
        import os

        clear_count_memories_cache()
        db_path = tmp_path / "wal_reuse.db"
        _create_memories_db(db_path)

        conn = sqlite3.connect(str(db_path))
        proxy = _CountingConnProxy(conn)
        proxy_conn = cast(AnyConnection, proxy)
        try:
            # Pre-allocate -wal with a few frames, then passively checkpoint so
            # subsequent commits reuse -wal space with identical size & salt.
            for i in range(5):
                _insert_mem(conn, f"pre-{i}")
                conn.commit()
            conn.execute("PRAGMA wal_checkpoint(PASSIVE)")

            wal_path = Path(f"{db_path}-wal")
            assert wal_path.exists()
            wal_size_before = wal_path.stat().st_size

            # Freeze os.stat timestamps/sizes to simulate a same-tick filesystem.
            real_stat = os.stat
            frozen_stats = {
                os.path.realpath(str(db_path)): real_stat(str(db_path)),
                os.path.realpath(str(wal_path)): real_stat(str(wal_path)),
            }

            def fake_stat(path, *args, **kwargs):
                key = os.path.realpath(str(path))
                if key in frozen_stats:
                    return frozen_stats[key]
                return real_stat(path, *args, **kwargs)

            with patch("infra.db_cache_guard.os.stat", side_effect=fake_stat):
                assert _count_memories(proxy_conn, db_path=db_path) == 5
                assert proxy.count_queries == 1

                # Commit overwrites reused WAL frame with unchanged wal_size,
                # unchanged wal_salt, frozen mtime, and unchanged data_version.
                _insert_mem(conn, "reused-frame-1")
                conn.commit()
                assert wal_path.stat().st_size == wal_size_before

                assert _count_memories(proxy_conn, db_path=db_path) == 6
                assert proxy.count_queries == 2
        finally:
            conn.close()

    def test_torn_shm_header_bypasses_cache(self, tmp_path: Path) -> None:
        from infra.db_cache_guard import disk_change_signature

        clear_count_memories_cache()
        db_path = tmp_path / "torn_shm.db"
        _create_memories_db(db_path)
        conn = sqlite3.connect(str(db_path))
        proxy = _CountingConnProxy(conn)
        proxy_conn = cast(AnyConnection, proxy)
        try:
            _insert_mem(conn, "t-1")
            conn.commit()
            assert _count_memories(proxy_conn, db_path=db_path) == 1
            assert proxy.count_queries == 1

            # Simulate mismatched WAL-index header copies (torn mid-commit read).
            torn_bytes = (b"\x01" * 48) + (b"\x02" * 48)
            with patch("infra.db_cache_guard.os.pread", return_value=torn_bytes):
                assert disk_change_signature(db_path) is None
                assert _count_memories(proxy_conn, db_path=db_path) == 1
                assert proxy.count_queries == 2
        finally:
            conn.close()

    def test_db_replacement_invalidates_count_memories_cache(
        self, tmp_path: Path
    ) -> None:
        clear_count_memories_cache()
        db_path = tmp_path / "replace.db"
        backup_path = tmp_path / "replace_old.db"
        new_db_path = tmp_path / "replace_new.db"

        _create_memories_db(db_path)
        c1 = sqlite3.connect(str(db_path))
        try:
            _insert_mem(c1, "old-1")
            c1.commit()
            assert _count_memories(c1, db_path=db_path) == 1
        finally:
            c1.close()

        _create_memories_db(new_db_path)
        c_new = sqlite3.connect(str(new_db_path))
        try:
            _insert_mem(c_new, "new-1")
            _insert_mem(c_new, "new-2")
            _insert_mem(c_new, "new-3")
            c_new.commit()
        finally:
            c_new.close()

        # Move old DB aside so inode cannot be reused on replacement.
        db_path.rename(backup_path)
        for suffix in ("-wal", "-shm"):
            Path(f"{db_path}{suffix}").unlink(missing_ok=True)
        new_db_path.rename(db_path)

        c2 = sqlite3.connect(str(db_path))
        try:
            assert _count_memories(c2, db_path=db_path) == 3
        finally:
            c2.close()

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
