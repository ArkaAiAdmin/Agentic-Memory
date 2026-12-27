"""10WH AM Wave-5 Lane A: save pipeline task-queue batching & chunk schema guard tests.

Covers:
1. ``save.pipeline._defer_indexing_background_tasks``:
   - Exact task list & payload parity with and without ``splade_enabled``.
   - ``max_queue_size`` and ``reject_policy`` forwarding and drop warnings.
   - ``MEMORY_BATCH_TASK_ENQUEUE=0`` kill-switch parity.
   - ``no such table`` invalidation + re-init + single retry.
   - Fail-safe handling when config/import raises (no ``UnboundLocalError``).
   - ``ProxyConnection`` IPC round-trip reduction (28/33 -> 7 per call) and
     end-to-end ``save_memory(defer_expensive=True)`` verification.
2. ``search.chunk_index``:
   - Zero ``executescript()`` calls (Python + C-level ``sys.setprofile``).
   - Transaction & SAVEPOINT atomicity (no implicit commit on DDL, rollback
     leaves zero tables and never poisons cache).
   - Per-``(resolved_path, st_ino, main_schema_version)`` metadata cache hits
     for ``_qw5_ensure_schema``, ``_table_exists``, and ``_table_has_column``
     both outside and inside active transactions.
   - Invalidation on ``PRAGMA main.schema_version`` change (committed and
     uncommitted DDL + rollback + ABA reuse check) and DB file replacement
     (``st_ino`` change).
   - Fail-closed behavior for ``:memory:``, URI paths, unlinked/unresolved
     paths, and broken ``PRAGMA`` responses.
   - LRU bound, symlink canonicalization, and re-exported SQL constants.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from background.background_queue import init_task_queue
from infra.db import open_db
from infra.db_write_queue import ProxyConnection, sqlite_write_queue
from save.pipeline import _defer_indexing_background_tasks, save_memory
from save.post_save_hooks import _invalidate_task_queue_init_cache
from search import chunk_index as ci
from search.chunk_index import (
    _CHUNK_SCHEMA_CACHE_MAX,
    _QW5_CHUNKS_SCHEMA_SQL,
    _QW5_CHUNKS_TRIGGERS_SQL,
    _qw5_ensure_schema,
    _qw5_index_chunks_for,
    _table_exists,
    _table_has_column,
    clear_chunk_schema_cache,
)


@pytest.fixture(autouse=True)
def _reset_caches():
    clear_chunk_schema_cache()
    yield
    clear_chunk_schema_cache()


def _make_cfg(
    *,
    splade_enabled: bool = False,
    max_queue_size: int = 500,
    reject_policy: str = "reject_new",
) -> SimpleNamespace:
    return SimpleNamespace(
        search=SimpleNamespace(splade_enabled=splade_enabled),
        background_max_queue_size=max_queue_size,
        background_reject_policy=reject_policy,
    )


def _fetch_queued_tasks(conn: sqlite3.Connection) -> list[tuple[str, dict, int]]:
    rows = conn.execute(
        "SELECT task_type, payload, priority FROM task_queue ORDER BY id ASC"
    ).fetchall()
    return [(str(r[0]), json.loads(r[1]), int(r[2])) for r in rows]


class _CountingConn:
    """Thin sqlite3.Connection wrapper counting metadata SQL probes."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self.sqlite_master_queries = 0
        self.table_info_queries = 0
        self.schema_version_queries = 0
        self.executescript_calls = 0
        self.commits = 0

    @property
    def in_transaction(self) -> bool:
        return self._conn.in_transaction

    def execute(self, sql: str, params=()):
        low = sql.lower()
        if "sqlite_master" in low:
            self.sqlite_master_queries += 1
        if "pragma table_info" in low:
            self.table_info_queries += 1
        if "pragma main.schema_version" in low:
            self.schema_version_queries += 1
        return self._conn.execute(sql, params)

    def executescript(self, sql_script: str):
        self.executescript_calls += 1
        return self._conn.executescript(sql_script)

    def commit(self) -> None:
        self.commits += 1
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def reset_counts(self) -> None:
        self.sqlite_master_queries = 0
        self.table_info_queries = 0
        self.schema_version_queries = 0
        self.executescript_calls = 0
        self.commits = 0


# ---------------------------------------------------------------------------
# 1. save.pipeline._defer_indexing_background_tasks
# ---------------------------------------------------------------------------


class TestDeferIndexingBatch:
    @pytest.mark.parametrize("splade_enabled", [False, True])
    def test_exact_task_list_and_payload_parity(self, tmp_path: Path, monkeypatch, splade_enabled: bool):
        """Batched enqueue matches legacy sequential enqueue task-for-task and payload-for-payload."""
        db_batch = tmp_path / "batch.db"
        db_legacy = tmp_path / "legacy.db"
        cfg = _make_cfg(splade_enabled=splade_enabled, max_queue_size=50, reject_policy="reject_new")

        with mock.patch("infra._lazy_imports.get_config", return_value=cfg):
            # Batched path
            monkeypatch.setenv("MEMORY_BATCH_TASK_ENQUEUE", "1")
            _invalidate_task_queue_init_cache(db_batch)
            conn_b = sqlite3.connect(str(db_batch))
            try:
                with mock.patch(
                    "background.background_queue.enqueue_tasks_batch",
                    wraps=__import__("background.background_queue", fromlist=["enqueue_tasks_batch"]).enqueue_tasks_batch,
                ) as mock_batch:
                    _defer_indexing_background_tasks(
                        db_batch,
                        "decisions/n1",
                        "hello world",
                        "decisions/n1.md",
                        belief_status="corroborated",
                        epistemic_source="user",
                        asserting_agent_id="agent-7",
                        evidence_chain=["ev-1", "ev-2"],
                        fact_type="decision",
                        conn=conn_b,
                        category="decisions",
                        tags=["perf", "10wh"],
                        tenant_id="tenant-a",
                    )
                assert mock_batch.call_count == 1
                assert mock_batch.call_args.kwargs["max_queue_size"] == 50
                assert mock_batch.call_args.kwargs["reject_policy"] == "reject_new"
                batch_rows = _fetch_queued_tasks(conn_b)
            finally:
                conn_b.close()

            # Legacy sequential kill-switch path
            monkeypatch.setenv("MEMORY_BATCH_TASK_ENQUEUE", "0")
            _invalidate_task_queue_init_cache(db_legacy)
            conn_l = sqlite3.connect(str(db_legacy))
            try:
                _defer_indexing_background_tasks(
                    db_legacy,
                    "decisions/n1",
                    "hello world",
                    "decisions/n1.md",
                    belief_status="corroborated",
                    epistemic_source="user",
                    asserting_agent_id="agent-7",
                    evidence_chain=["ev-1", "ev-2"],
                    fact_type="decision",
                    conn=conn_l,
                    category="decisions",
                    tags=["perf", "10wh"],
                    tenant_id="tenant-a",
                )
                legacy_rows = _fetch_queued_tasks(conn_l)
            finally:
                conn_l.close()

        expected_count = 6 if splade_enabled else 5
        assert len(batch_rows) == expected_count
        assert batch_rows == legacy_rows
        task_types = [t[0] for t in batch_rows]
        assert task_types[:5] == [
            "embedding_index",
            "kg_and_fact_index",
            "semantic_backlinks",
            "chunk_embedding_index",
            "colbert_index",
        ]
        if splade_enabled:
            assert task_types[5] == "splade_index"

    def test_backpressure_reject_new_and_reject_old(self, tmp_path: Path, monkeypatch, caplog):
        """max_queue_size and reject_policy are enforced accurately in batched mode."""
        monkeypatch.setenv("MEMORY_BATCH_TASK_ENQUEUE", "1")
        db_path = tmp_path / "bp.db"
        _invalidate_task_queue_init_cache(db_path)
        conn = sqlite3.connect(str(db_path))
        try:
            init_task_queue(conn)
            conn.execute(
                "INSERT INTO task_queue (task_type, payload, status) VALUES ('pre', '{}', 'pending')"
            )
            conn.execute(
                "INSERT INTO task_queue (task_type, payload, status) VALUES ('pre2', '{}', 'pending')"
            )
            conn.commit()

            # cap=3 with 2 pending -> only 1 of 5 new tasks queued; warnings logged for drops
            cfg_new = _make_cfg(max_queue_size=3, reject_policy="reject_new")
            with mock.patch("infra._lazy_imports.get_config", return_value=cfg_new), \
                 caplog.at_level("WARNING", logger="save.pipeline"):
                _defer_indexing_background_tasks(db_path, "n/1", "body", "n/1.md", conn=conn)
            pending = conn.execute(
                "SELECT COUNT(*) FROM task_queue WHERE status = 'pending'"
            ).fetchone()[0]
            assert pending == 3
            assert any("background task dropped" in r.message for r in caplog.records)

            # reject_old with cap=3 keeps newest 3 pending tasks without overflowing
            cfg_old = _make_cfg(max_queue_size=3, reject_policy="reject_old")
            with mock.patch("infra._lazy_imports.get_config", return_value=cfg_old):
                _defer_indexing_background_tasks(db_path, "n/2", "body2", "n/2.md", conn=conn)
            pending_after_old = conn.execute(
                "SELECT COUNT(*) FROM task_queue WHERE status = 'pending'"
            ).fetchone()[0]
            assert pending_after_old == 3
        finally:
            conn.close()

    def test_retries_once_on_no_such_table(self, tmp_path: Path, monkeypatch):
        """If task_queue is dropped after init cache warm-up, invalidates cache and retries once."""
        monkeypatch.setenv("MEMORY_BATCH_TASK_ENQUEUE", "1")
        db_path = tmp_path / "retry.db"
        _invalidate_task_queue_init_cache(db_path)
        cfg = _make_cfg(splade_enabled=False, max_queue_size=100, reject_policy="reject_new")
        conn = sqlite3.connect(str(db_path))
        try:
            with mock.patch("infra._lazy_imports.get_config", return_value=cfg):
                # Warm cache
                _defer_indexing_background_tasks(db_path, "n/1", "body1", "n/1.md", conn=conn)
                # Drop table behind cache's back
                conn.execute("DROP TABLE task_queue")
                conn.commit()
                # Must recreate and succeed on retry
                _defer_indexing_background_tasks(db_path, "n/2", "body2", "n/2.md", conn=conn)
            rows = _fetch_queued_tasks(conn)
            assert len(rows) == 5
            assert all(r[1]["memory_id"] == "n/2" for r in rows)
        finally:
            conn.close()

    def test_fail_safe_when_get_config_raises_no_unbound_local(self, tmp_path: Path, caplog):
        """Config failure before bq_conn assignment logs warning cleanly (no UnboundLocalError)."""
        db_path = tmp_path / "fail.db"
        with mock.patch("infra._lazy_imports.get_config", side_effect=RuntimeError("cfg boom")), \
             caplog.at_level("WARNING", logger="save.pipeline"):
            _defer_indexing_background_tasks(str(db_path), "n/1", "body", "n/1.md", conn=None)  # type: ignore[arg-type]
        assert any("cfg boom" in r.message for r in caplog.records)

    def test_proxy_ipc_round_trip_reduction_and_str_db_path(self, tmp_path: Path, monkeypatch):
        """Batched steady-state enqueue uses <= 8 ProxyConnection IPC calls (down from 28/33)."""
        monkeypatch.setenv("MEMORY_BATCH_TASK_ENQUEUE", "1")
        db_path = tmp_path / "ipc.db"
        _invalidate_task_queue_init_cache(db_path)
        with open_db(db_path) as conn:
            conn.commit()

        for splade in (False, True):
            cfg = _make_cfg(splade_enabled=splade, max_queue_size=5000, reject_policy="reject_new")
            with mock.patch("infra._lazy_imports.get_config", return_value=cfg):
                sess = sqlite_write_queue.start_session(db_path)
                try:
                    # Warm and commit task_queue initialization before measuring steady-state IPC.
                    sess.execute("BEGIN IMMEDIATE")
                    _defer_indexing_background_tasks(
                        str(db_path), f"warm/{splade}", "warmup", "w.md", conn=sess  # type: ignore[arg-type]
                    )
                    sess.commit()
                    sess.execute("BEGIN IMMEDIATE")
                    orig_exec = ProxyConnection.execute
                    orig_many = ProxyConnection.executemany
                    counts = {"execute": 0, "executemany": 0}

                    def spy_exec(self, sql, *a, **kw):
                        counts["execute"] += 1
                        return orig_exec(self, sql, *a, **kw)

                    def spy_many(self, sql, *a, **kw):
                        counts["executemany"] += 1
                        return orig_many(self, sql, *a, **kw)

                    with mock.patch.object(ProxyConnection, "execute", spy_exec), \
                         mock.patch.object(ProxyConnection, "executemany", spy_many):
                        _defer_indexing_background_tasks(
                            db_path, f"m/{splade}", "content", "m.md", conn=sess
                        )
                    sess.commit()
                finally:
                    sess.close()

            total_ipc = counts["execute"] + counts["executemany"]
            assert total_ipc <= 8, f"expected <=8 IPC calls (splade={splade}), got {counts}"

    def test_save_memory_defer_expensive_enqueues_expected_tasks(self, tmp_path: Path, monkeypatch):
        """End-to-end save_memory(defer_expensive=True) writes all expected deferred tasks."""
        monkeypatch.setenv("AGENTIC_MEMORY_DISABLE_EMBED_DAEMON", "1")
        monkeypatch.setenv("AGENTIC_MEMORY_EMBEDDING_ENABLED", "0")
        monkeypatch.setenv("MEMORY_BATCH_TASK_ENQUEUE", "1")
        db_path = tmp_path / "e2e.db"
        _invalidate_task_queue_init_cache(db_path)
        with open_db(db_path) as conn:
            conn.commit()

        save_memory(
            content="End to end deferred save benchmark note.",
            category="note",
            title_slug="w5a-e2e",
            tags=["w5a"],
            db_path=str(db_path),
            defer_expensive=True,
        )

        conn = sqlite3.connect(str(db_path))
        try:
            types = {r[0] for r in conn.execute("SELECT task_type FROM task_queue").fetchall()}
        finally:
            conn.close()
        assert {
            "embedding_index",
            "kg_and_fact_index",
            "semantic_backlinks",
            "chunk_embedding_index",
            "colbert_index",
        }.issubset(types)


# ---------------------------------------------------------------------------
# 2. search.chunk_index schema guard & executescript elimination
# ---------------------------------------------------------------------------


class TestChunkSchemaGuard:
    def test_zero_executescript_and_fts_triggers_work(self, tmp_path: Path):
        """_qw5_ensure_schema uses zero executescript (Python + C-level) and wires FTS triggers."""
        db_path = tmp_path / "no_script.db"
        raw = sqlite3.connect(str(db_path))
        conn = _CountingConn(raw)
        c_scripts = 0

        def prof(frame, event, arg):
            nonlocal c_scripts
            if event == "c_call" and getattr(arg, "__name__", "") == "executescript":
                c_scripts += 1

        try:
            sys.setprofile(prof)
            try:
                _qw5_ensure_schema(conn)
            finally:
                sys.setprofile(None)

            assert conn.executescript_calls == 0
            assert c_scripts == 0

            # Verify table, index, FTS virtual table, and triggers exist and stay synced
            _qw5_index_chunks_for(raw, "p1", "Quantum entanglement experiments succeed reliably.")
            raw.commit()
            fts_hit = raw.execute(
                "SELECT parent_id FROM memory_chunks_fts WHERE memory_chunks_fts MATCH 'entanglement'"
            ).fetchall()
            assert len(fts_hit) == 1 and fts_hit[0][0] == "p1"

            # Re-indexing deletes old FTS rows via trigger
            _qw5_index_chunks_for(raw, "p1", "Completely different orchard harvest notes.")
            raw.commit()
            assert raw.execute(
                "SELECT parent_id FROM memory_chunks_fts WHERE memory_chunks_fts MATCH 'entanglement'"
            ).fetchall() == []
            assert len(
                raw.execute(
                    "SELECT parent_id FROM memory_chunks_fts WHERE memory_chunks_fts MATCH 'orchard'"
                ).fetchall()
            ) == 1
        finally:
            raw.close()

    def test_in_transaction_and_savepoint_rollback_safety(self, tmp_path: Path):
        """DDL inside BEGIN IMMEDIATE or SAVEPOINT never commits implicitly and never poisons cache."""
        db_path = tmp_path / "txn.db"
        raw = sqlite3.connect(str(db_path))
        conn = _CountingConn(raw)
        try:
            raw.execute("CREATE TABLE sentinel (id INTEGER PRIMARY KEY)")
            raw.commit()

            # 1. Outer BEGIN IMMEDIATE + _qw5_ensure_schema + ROLLBACK
            raw.execute("BEGIN IMMEDIATE")
            raw.execute("INSERT INTO sentinel (id) VALUES (1)")
            _qw5_ensure_schema(conn)
            assert raw.in_transaction is True
            assert conn.commits == 0
            assert conn.executescript_calls == 0
            raw.rollback()

            assert raw.execute("SELECT COUNT(*) FROM sentinel").fetchone()[0] == 0
            assert (
                raw.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_chunks'"
                ).fetchone()
                is None
            )

            # 2. Must NOT have poisoned cache: subsequent call must create memory_chunks!
            _qw5_ensure_schema(raw)
            assert (
                raw.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_chunks'"
                ).fetchone()
                is not None
            )

            # 3. SAVEPOINT rollback safety inside an active transaction
            raw.execute("DROP TABLE memory_chunks")
            raw.commit()
            clear_chunk_schema_cache()
            raw.execute("BEGIN IMMEDIATE")
            raw.execute("INSERT INTO sentinel (id) VALUES (2)")
            raw.execute("SAVEPOINT chunk_sp")
            _qw5_ensure_schema(raw)
            raw.execute("ROLLBACK TO SAVEPOINT chunk_sp")
            raw.execute("RELEASE SAVEPOINT chunk_sp")
            raw.commit()

            assert raw.execute("SELECT COUNT(*) FROM sentinel").fetchone()[0] == 1
            assert (
                raw.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_chunks'"
                ).fetchone()
                is None
            )
        finally:
            raw.close()

    def test_cache_hit_outside_and_inside_transaction(self, tmp_path: Path):
        """Steady-state calls emit 0 sqlite_master and 0 PRAGMA table_info queries."""
        db_path = tmp_path / "cache.db"
        raw = sqlite3.connect(str(db_path))
        conn = _CountingConn(raw)
        try:
            _qw5_ensure_schema(raw)
            # Warm outside txn
            assert _table_exists(raw, "memory_chunks") is True
            assert _table_exists(raw, "memory_chunk_vec_keys") is False
            assert _table_exists(raw, "memory_chunk_embeddings") is False
            assert _table_has_column(raw, "memory_chunks", "tenant_id") is False

            conn.reset_counts()
            for _ in range(10):
                _qw5_ensure_schema(conn)
                assert _table_exists(conn, "memory_chunks") is True
                assert _table_exists(conn, "memory_chunk_vec_keys") is False
                assert _table_has_column(conn, "memory_chunks", "tenant_id") is False
            assert conn.sqlite_master_queries == 0
            assert conn.table_info_queries == 0

            # Also verify steady-state inside an active transaction on a fresh cache
            clear_chunk_schema_cache()
            raw.execute("BEGIN IMMEDIATE")
            _qw5_index_chunks_for(conn, "p1", "Warmup pass 1 inside txn.")
            raw.commit()
            raw.execute("BEGIN IMMEDIATE")
            _qw5_index_chunks_for(conn, "p1", "Warmup pass 2 promotes via mode=ro.")
            raw.commit()

            conn.reset_counts()
            raw.execute("BEGIN IMMEDIATE")
            for i in range(10):
                _qw5_index_chunks_for(conn, f"p{i}", f"Cached note {i}.")
            raw.commit()
            assert conn.sqlite_master_queries == 0
            assert conn.table_info_queries == 0
        finally:
            raw.close()

    def test_invalidation_on_schema_version_and_aba_safety(self, tmp_path: Path):
        """Schema changes invalidate cache immediately; rolled-back DDL cannot trigger ABA poisoning."""
        db_path = tmp_path / "sv.db"
        raw = sqlite3.connect(str(db_path))
        try:
            _qw5_ensure_schema(raw)
            assert _table_has_column(raw, "memory_chunks", "tenant_id") is False
            assert _table_exists(raw, "memory_chunk_embeddings") is False

            # Simulate uncommitted ALTER TABLE + probe + ROLLBACK
            raw.execute("BEGIN IMMEDIATE")
            raw.execute("ALTER TABLE memory_chunks ADD COLUMN tenant_id TEXT DEFAULT 'default'")
            assert _table_has_column(raw, "memory_chunks", "tenant_id") is True
            raw.rollback()

            # Unrelated committed DDL bumps schema_version to the exact same integer (ABA test)
            raw.execute("CREATE TABLE unrelated_tbl (id INTEGER PRIMARY KEY)")
            raw.commit()
            assert _table_has_column(raw, "memory_chunks", "tenant_id") is False

            # Committed ALTER TABLE + CREATE TABLE must be observed immediately
            raw.execute("ALTER TABLE memory_chunks ADD COLUMN tenant_id TEXT DEFAULT 'default'")
            raw.execute("CREATE TABLE memory_chunk_embeddings (chunk_id INTEGER PRIMARY KEY, parent_id TEXT)")
            raw.commit()
            assert _table_has_column(raw, "memory_chunks", "tenant_id") is True
            assert _table_exists(raw, "memory_chunk_embeddings") is True
            assert _table_has_column(raw, "memory_chunk_embeddings", "tenant_id") is False

            # Dropping memory_chunks must cause _qw5_ensure_schema to recreate it
            raw.execute("DROP TABLE memory_chunks")
            raw.commit()
            _qw5_ensure_schema(raw)
            assert (
                raw.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_chunks'"
                ).fetchone()
                is not None
            )
        finally:
            raw.close()

    def test_invalidation_on_inode_replacement(self, tmp_path: Path):
        """Replacing DB file on disk (new st_ino) invalidates cached metadata."""
        db_path = tmp_path / "replace.db"
        c1 = sqlite3.connect(str(db_path))
        try:
            _qw5_ensure_schema(c1)
            assert _table_has_column(c1, "memory_chunks", "tenant_id") is False
            ino1 = os.stat(db_path).st_ino
        finally:
            c1.close()

        # Replace DB file with a brand new file containing tenant_id column
        replacement = tmp_path / "replacement.db"
        c2 = sqlite3.connect(str(replacement))
        try:
            c2.execute(
                "CREATE TABLE memory_chunks ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, parent_id TEXT, chunk_idx INTEGER, "
                "start_offset INTEGER, end_offset INTEGER, content TEXT, tenant_id TEXT)"
            )
            c2.commit()
        finally:
            c2.close()
        os.replace(replacement, db_path)
        ino2 = os.stat(db_path).st_ino
        assert ino1 != ino2

        c3 = sqlite3.connect(str(db_path))
        try:
            assert _table_has_column(c3, "memory_chunks", "tenant_id") is True
        finally:
            c3.close()

    def test_fail_closed_memory_uri_and_missing_path(self, tmp_path: Path):
        """:memory:, file::memory: URIs, deleted paths, and broken PRAGMAs never cache."""
        # Two separate :memory: DBs must never alias
        m1 = sqlite3.connect(":memory:")
        m2 = sqlite3.connect(":memory:")
        try:
            _qw5_ensure_schema(m1)
            assert _table_has_column(m1, "memory_chunks", "tenant_id") is False
            assert (
                m2.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_chunks'"
                ).fetchone()
                is None
            )
            _qw5_ensure_schema(m2)
            assert (
                m2.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_chunks'"
                ).fetchone()
                is not None
            )
            assert len(ci._chunk_schema_cache) == 0
        finally:
            m1.close()
            m2.close()

        # file::memory: URI fails closed
        u = sqlite3.connect("file::memory:?cache=shared", uri=True)
        try:
            _qw5_ensure_schema(u)
            assert len(ci._chunk_schema_cache) == 0
        finally:
            u.close()

        # Unlinked file fails closed (os.stat fails)
        gone = tmp_path / "gone.db"
        gconn = sqlite3.connect(str(gone))
        try:
            os.unlink(gone)
            _qw5_ensure_schema(gconn)
            assert len(ci._chunk_schema_cache) == 0
        finally:
            gconn.close()

        # Broken PRAGMA database_list fails closed
        class _BrokenPragma:
            in_transaction = False

            def execute(self, sql: str, params=()):
                if "database_list" in sql:
                    raise sqlite3.OperationalError("boom")
                raise AssertionError(sql)

        assert ci._resolve_chunk_cache_key(_BrokenPragma()) is None

    def test_symlink_canonicalization_and_cache_bound(self, tmp_path: Path):
        """Symlinks share one canonical cache entry, and cache size never exceeds MAX."""
        real_db = tmp_path / "real.db"
        link_db = tmp_path / "link.db"
        c_real = sqlite3.connect(str(real_db))
        try:
            _qw5_ensure_schema(c_real)
        finally:
            c_real.close()
        os.symlink(real_db, link_db)

        c_link = sqlite3.connect(str(link_db))
        try:
            _qw5_ensure_schema(c_link)
            assert len(ci._chunk_schema_cache) == 1
        finally:
            c_link.close()

        # Bound check
        with ci._chunk_schema_lock:
            for i in range(_CHUNK_SCHEMA_CACHE_MAX + 25):
                ci._get_or_create_meta_unlocked((f"/fake/{i}.db", 0, i, 1))
            assert len(ci._chunk_schema_cache) <= _CHUNK_SCHEMA_CACHE_MAX

    def test_reexported_sql_constants_valid(self):
        """Backward-compatible SQL string constants execute cleanly."""
        conn = sqlite3.connect(":memory:")
        try:
            conn.executescript(_QW5_CHUNKS_SCHEMA_SQL)
            conn.executescript(_QW5_CHUNKS_TRIGGERS_SQL)
            names = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type IN ('table', 'trigger')"
                ).fetchall()
            }
            assert {
                "memory_chunks",
                "memory_chunks_fts",
                "memory_chunks_ai",
                "memory_chunks_ad",
                "memory_chunks_au",
            }.issubset(names)
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# 3. R2 review remediation regressions
# ---------------------------------------------------------------------------


class TestR2RemediationRegressions:
    def test_qw5_ensure_schema_retains_exception_capture_contract(self):
        """Matches eval/test_production_hardening.py inspect.getsource contract."""
        import inspect

        source = inspect.getsource(_qw5_ensure_schema)
        assert "except Exception as e" in source
        lines = source.split("\n")
        for i, line in enumerate(lines):
            if line.strip().startswith("except Exception as e"):
                for j in range(i + 1, min(i + 4, len(lines))):
                    nxt = lines[j].strip()
                    if nxt:
                        assert nxt != "pass"
                        break
                break

    def test_non_txn_schema_version_toctou_discards_stale_cache(self, tmp_path: Path):
        """If schema_version changes between key resolve and probe, do not cache."""
        db_path = tmp_path / "toctou.db"
        raw = sqlite3.connect(str(db_path))
        try:
            _qw5_ensure_schema(raw)
            clear_chunk_schema_cache()

            class _BumpingConn:
                in_transaction = False

                def __init__(self, inner: sqlite3.Connection) -> None:
                    self._inner = inner
                    self._sv_calls = 0

                def execute(self, sql: str, params=()):
                    if "pragma main.schema_version" in sql.lower():
                        self._sv_calls += 1
                        cur_sv = self._inner.execute(sql, params).fetchone()[0]
                        val = cur_sv if self._sv_calls == 1 else cur_sv + 1
                        return SimpleNamespace(fetchone=lambda: (val,))
                    return self._inner.execute(sql, params)

            bconn = _BumpingConn(raw)
            assert _table_exists(bconn, "memory_chunks") is True
            assert len(ci._chunk_schema_cache) == 0

            bconn._sv_calls = 0
            assert _table_has_column(bconn, "memory_chunks", "tenant_id") is False
            assert len(ci._chunk_schema_cache) == 0
        finally:
            raw.close()

    def test_empty_and_case_insensitive_memory_paths_fail_closed(self, tmp_path: Path):
        """Empty PRAGMA database_list paths, mixed-case :memory:/file: URIs return None."""
        class _FakeDb:
            in_transaction = False

            def __init__(self, db_file: str) -> None:
                self._db_file = db_file

            def execute(self, sql: str, params=()):
                if "database_list" in sql:
                    return SimpleNamespace(fetchall=lambda: [(0, "main", self._db_file)])
                return SimpleNamespace(fetchone=lambda: (1,))

        for bad in ("", "   ", ":MEMORY:", "FILE::memory:?cache=shared", "file:memdb1?mode=memory&cache=shared"):
            assert ci._resolve_chunk_cache_key(_FakeDb(bad)) is None

        # Valid file DB key includes st_dev (4-tuple).
        real_db = tmp_path / "devkey.db"
        raw = sqlite3.connect(str(real_db))
        try:
            key = ci._resolve_chunk_cache_key(raw)
            assert key is not None and len(key) == 4
            assert key[1] == int(os.stat(os.path.realpath(real_db)).st_dev)
        finally:
            raw.close()

    def test_uri_ro_timeout_zero_and_outside_txn_skips_uri(self, tmp_path: Path):
        """Promotion outside txn uses primary conn (no sqlite3.connect); in-txn uses timeout=0.0."""
        db_path = tmp_path / "ro_lock.db"
        raw = sqlite3.connect(str(db_path))
        try:
            _qw5_ensure_schema(raw)
            key = ci._resolve_chunk_cache_key(raw)
            assert key is not None
            clear_chunk_schema_cache()
            ci._stage_pending_key(key, ci._chunk_schema_gen)

            # Outside txn: must NOT call sqlite3.connect (URI connection).
            with mock.patch("search.chunk_index.sqlite3.connect", side_effect=AssertionError("unexpected URI connect")):
                meta = ci._get_or_promote_meta(raw, key)
            assert meta is not None and meta.ensured is True

            # Inside txn: _read_committed_chunk_meta must pass timeout=0.0.
            clear_chunk_schema_cache()
            ci._stage_pending_key(key, ci._chunk_schema_gen)
            seen_timeouts: list[float | None] = []
            real_connect = sqlite3.connect

            def spy_connect(*args, **kwargs):
                seen_timeouts.append(kwargs.get("timeout"))
                return real_connect(*args, **kwargs)

            raw.execute("BEGIN IMMEDIATE")
            try:
                with mock.patch("search.chunk_index.sqlite3.connect", side_effect=spy_connect):
                    meta2 = ci._get_or_promote_meta(raw, key)
                assert meta2 is not None and meta2.ensured is True
                assert seen_timeouts == [0.0]
            finally:
                raw.rollback()
        finally:
            raw.close()

    def test_task_queue_init_cache_no_rollback_poisoning(self, tmp_path: Path):
        """In-txn init + rollback must never poison _task_queue_init_cache."""
        from save import post_save_hooks as psh

        db_path = tmp_path / "tq_rb.db"
        _invalidate_task_queue_init_cache(db_path)
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("CREATE TABLE sentinel (id INTEGER PRIMARY KEY)")
            conn.commit()
            key = (str(db_path.resolve()), os.stat(db_path.resolve()).st_ino)

            # 1. Init inside active txn + ROLLBACK -> must NOT populate init cache
            conn.execute("BEGIN IMMEDIATE")
            psh._ensure_task_queue_initialized(conn, db_path)
            assert key not in psh._task_queue_init_cache
            assert key in psh._task_queue_init_pending
            conn.rollback()

            assert (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_queue'"
                ).fetchone()
                is None
            )

            # 2. Next call inside txn must detect table absent and re-create it
            conn.execute("BEGIN IMMEDIATE")
            psh._ensure_task_queue_initialized(conn, db_path)
            assert (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_queue'"
                ).fetchone()
                is not None
            )
            conn.commit()

            # 3. Subsequent call inside txn promotes to _task_queue_init_cache
            conn.execute("BEGIN IMMEDIATE")
            psh._ensure_task_queue_initialized(conn, db_path)
            conn.commit()
            assert key in psh._task_queue_init_cache
            assert key not in psh._task_queue_init_pending
        finally:
            conn.close()
            _invalidate_task_queue_init_cache(db_path)

    def test_qw5_ensure_schema_partial_ddl_failure_rolls_back(self, tmp_path: Path):
        """Mid-DDL failure leaves zero partial tables and no stranded transaction."""
        db_path = tmp_path / "partial_ddl.db"
        raw = sqlite3.connect(str(db_path))
        try:
            class _FailOnFtsConn:
                def __init__(self, inner: sqlite3.Connection) -> None:
                    self._inner = inner

                @property
                def in_transaction(self) -> bool:
                    return self._inner.in_transaction

                def execute(self, sql: str, params=()):
                    if "CREATE VIRTUAL TABLE" in sql:
                        raise sqlite3.OperationalError("fts boom")
                    return self._inner.execute(sql, params)

                def commit(self) -> None:
                    self._inner.commit()

                def rollback(self) -> None:
                    self._inner.rollback()

            # Outside txn
            _qw5_ensure_schema(_FailOnFtsConn(raw))
            assert raw.in_transaction is False
            assert (
                raw.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_chunks'"
                ).fetchone()
                is None
            )

            # Inside outer txn (savepoint rollback preserves outer row)
            raw.execute("CREATE TABLE outer_tbl (id INTEGER PRIMARY KEY)")
            raw.commit()
            raw.execute("BEGIN IMMEDIATE")
            raw.execute("INSERT INTO outer_tbl (id) VALUES (42)")
            _qw5_ensure_schema(_FailOnFtsConn(raw))
            raw.commit()
            assert raw.execute("SELECT COUNT(*) FROM outer_tbl").fetchone()[0] == 1
            assert (
                raw.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_chunks'"
                ).fetchone()
                is None
            )
        finally:
            raw.close()
