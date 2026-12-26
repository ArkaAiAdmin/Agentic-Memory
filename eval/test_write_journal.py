"""Tests for the CQRS write-journal module.

Covers:
- init_journal_db schema creation
- enqueue/dequeue/apply/purge round-trip
- get_pending_by_agent / get_entry_by_note_id
- reset_stuck_processing recovery
- concurrent enqueues from multiple threads
- end-to-end save_memory_journal → dequeue → materialize round-trip
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from pathlib import Path

import pytest

from infra.write_journal import (
    _clear_local_conns,
    dequeue_pending,
    enqueue_write,
    get_entry_by_note_id,
    get_pending_by_agent,
    init_journal_db,
    journal_stats,
    mark_applied,
    mark_failed,
    purge_applied,
    reset_stuck_processing,
    wait_for_note_id,
)
from save.pipeline import SaveRequest, save_memory_journal

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_journal(tmp_path: Path) -> Path:
    """Create a fresh journal DB in tmp_path."""
    jp = tmp_path / "journal.db"
    init_journal_db(jp)
    _clear_local_conns()
    return jp


def _make_req(content="test", category="lessons", title_slug="slug", tags=None, importance=3):
    return SaveRequest(
        content=content,
        category=category,
        title_slug=title_slug,
        tags=tags or [],
        importance=importance,
    )

# ---------------------------------------------------------------------------
# Schema / init
# ---------------------------------------------------------------------------

class TestInitJournalDb:
    def test_creates_table(self, tmp_path: Path):
        jp = _make_journal(tmp_path)
        conn = sqlite3.connect(str(jp))
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='write_journal'"
        ).fetchall()
        conn.close()
        assert len(rows) == 1

    def test_creates_indexes(self, tmp_path: Path):
        jp = _make_journal(tmp_path)
        conn = sqlite3.connect(str(jp))
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name IN "
            "('idx_journal_status', 'idx_journal_agent')"
        ).fetchall()
        conn.close()
        assert len(rows) == 2

    def test_idempotent(self, tmp_path: Path):
        jp = _make_journal(tmp_path)
        init_journal_db(jp)  # second call
        conn = sqlite3.connect(str(jp))
        rows = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='write_journal'"
        ).fetchone()
        conn.close()
        assert rows[0] == 1

# ---------------------------------------------------------------------------
# Enqueue / dequeue / status cycle
# ---------------------------------------------------------------------------

class TestJournalLifecycle:
    def test_enqueue_returns_note_id(self, tmp_path: Path):
        jp = _make_journal(tmp_path)
        nid = enqueue_write(jp, _make_req(), "agent-1")
        assert nid == "lessons/slug"

    def test_enqueue_persists_row(self, tmp_path: Path):
        jp = _make_journal(tmp_path)
        nid = enqueue_write(jp, _make_req(content="alpha"), "a1")
        entry = get_entry_by_note_id(jp, nid)
        assert entry is not None
        assert entry["content"] == "alpha"
        assert entry["status"] == "pending"
        assert entry["agent_id"] == "a1"

    def test_dequeue_empty_when_nothing_pending(self, tmp_path: Path):
        jp = _make_journal(tmp_path)
        entries = dequeue_pending(jp)
        assert entries == []

    def test_dequeue_claims_pending(self, tmp_path: Path):
        jp = _make_journal(tmp_path)
        nid = enqueue_write(jp, _make_req(), "a1")
        entries = dequeue_pending(jp, batch_size=10)
        assert len(entries) == 1
        assert entries[0]["note_id"] == nid
        assert entries[0]["status"] == "processing"

    def test_dequeue_excludes_already_processing(self, tmp_path: Path):
        jp = _make_journal(tmp_path)
        enqueue_write(jp, _make_req(), "a1")
        dequeue_pending(jp, batch_size=10)
        # second dequeue should return empty
        entries = dequeue_pending(jp)
        assert entries == []

    def test_mark_applied(self, tmp_path: Path):
        jp = _make_journal(tmp_path)
        nid = enqueue_write(jp, _make_req(), "a1")
        entries = dequeue_pending(jp)
        mark_applied(jp, entries[0]["id"])
        entry = get_entry_by_note_id(jp, nid)
        assert entry is not None
        assert entry["status"] == "applied"
        assert entry["processed_at"] is not None

    def test_mark_failed(self, tmp_path: Path):
        jp = _make_journal(tmp_path)
        nid = enqueue_write(jp, _make_req(), "a1")
        entries = dequeue_pending(jp)
        mark_failed(jp, entries[0]["id"], "boom")
        entry = get_entry_by_note_id(jp, nid)
        assert entry is not None
        assert entry["status"] == "failed"
        assert entry["error"] == "boom"

    def test_purge_applied(self, tmp_path: Path):
        jp = _make_journal(tmp_path)
        enqueue_write(jp, _make_req(), "a1")
        entries = dequeue_pending(jp)
        mark_applied(jp, entries[0]["id"])
        purged = purge_applied(jp, max_age_days=0)
        assert purged == 1
        assert journal_stats(jp)["total"] == 0

    def test_wait_for_note_id(self, tmp_path: Path):
        jp = _make_journal(tmp_path)
        nid = enqueue_write(jp, _make_req(), "a1")
        entries = dequeue_pending(jp)
        mark_applied(jp, entries[0]["id"])
        result = wait_for_note_id(jp, nid, timeout=2.0)
        assert result["status"] == "applied"

    def test_wait_for_note_id_times_out(self, tmp_path: Path):
        jp = _make_journal(tmp_path)
        nid = enqueue_write(jp, _make_req(), "a1")
        with pytest.raises(TimeoutError):
            wait_for_note_id(jp, nid, timeout=0.5)


# ---------------------------------------------------------------------------
# get_pending_by_agent / get_entry_by_note_id
# ---------------------------------------------------------------------------

class TestQueries:
    def test_get_pending_by_agent_filters(self, tmp_path: Path):
        jp = _make_journal(tmp_path)
        enqueue_write(jp, _make_req(), "agent-A")
        enqueue_write(jp, _make_req(title_slug="s2"), "agent-B")
        pending_a = get_pending_by_agent(jp, "agent-A")
        assert len(pending_a) == 1
        assert pending_a[0]["agent_id"] == "agent-A"

    def test_get_pending_by_agent_excludes_applied(self, tmp_path: Path):
        jp = _make_journal(tmp_path)
        enqueue_write(jp, _make_req(), "agent-A")
        entries = dequeue_pending(jp)
        mark_applied(jp, entries[0]["id"])
        pending_a = get_pending_by_agent(jp, "agent-A")
        assert pending_a == []


# ---------------------------------------------------------------------------
# reset_stuck_processing
# ---------------------------------------------------------------------------

class TestResetStuckProcessing:
    def test_resets_old_processing(self, tmp_path: Path):
        jp = _make_journal(tmp_path)
        enqueue_write(jp, _make_req(), "a1")
        entries = dequeue_pending(jp)
        # Overwrite processed_at to make it "old"
        conn = sqlite3.connect(str(jp))
        conn.execute(
            "UPDATE write_journal SET processed_at=datetime('now', '-2 hours') WHERE id=?",
            (entries[0]["id"],),
        )
        conn.commit()
        conn.close()
        reset_cnt = reset_stuck_processing(jp, max_age_seconds=0)
        assert reset_cnt == 1

    def test_does_not_reset_recent_processing(self, tmp_path: Path):
        jp = _make_journal(tmp_path)
        enqueue_write(jp, _make_req(), "a1")
        dequeue_pending(jp, batch_size=10)
        reset_cnt = reset_stuck_processing(jp, max_age_seconds=30)
        assert reset_cnt == 0


# ---------------------------------------------------------------------------
# Concurrent enqueues
# ---------------------------------------------------------------------------

class TestConcurrentEnqueues:
    def test_n_threads_n_unique_note_ids(self, tmp_path: Path):
        jp = _make_journal(tmp_path)
        n_threads = 10
        results: list[str] = []
        errors: list[Exception] = []
        barrier = threading.Barrier(n_threads)

        def _enqueue(i: int):
            try:
                barrier.wait()
                nid = enqueue_write(jp, _make_req(title_slug=f"t{i}"), f"agent-{i}")
                results.append(nid)
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=_enqueue, args=(i,)) for i in range(n_threads)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()

        alive = [th for th in threads if th.is_alive()]
        assert not alive, f"{len(alive)} thread(s) did not finish"
        assert not errors, f"Errors during concurrent enqueue: {errors}"
        assert len(results) == n_threads
        assert len(set(results)) == n_threads, "All note_ids must be unique"

        stats = journal_stats(jp)
        assert stats["pending"] == n_threads


# ---------------------------------------------------------------------------
# save_memory_journal (integration, needs a real DB)
# ---------------------------------------------------------------------------

class TestSaveMemoryJournal:
    def _setup_env(self, tmp_path: Path):
        """Create a memory.db + journal.db in tmp_path and point MEMORY_DB_PATH."""
        self._db_path = str(tmp_path / "memory.db")
        os.environ["MEMORY_DB_PATH"] = self._db_path
        conn = sqlite3.connect(self._db_path)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS memories ("
            "id TEXT PRIMARY KEY, content TEXT, category TEXT, tags TEXT, "
            "pinned INTEGER DEFAULT 0, importance INTEGER DEFAULT 3, "
            "source_file TEXT, observed_at TEXT, created_at TEXT, updated_at TEXT, "
            "access_count INTEGER DEFAULT 0, search_score REAL DEFAULT 0, "
            "embedding BLOB, vec_key INTEGER, tenant_id TEXT DEFAULT 'default', "
            "repo_id TEXT, tier TEXT, title_slug TEXT, is_global INTEGER DEFAULT 0, "
            "metadata TEXT, success_score REAL DEFAULT 0, fitness_score REAL DEFAULT 0, "
            "importance_score REAL DEFAULT 0, valid_from TEXT, valid_to TEXT, "
            "superseded_by TEXT, deleted_at TEXT"
            ")"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS memory_field_crdt ("
            "id TEXT PRIMARY KEY, field_name TEXT, field_value TEXT, "
            "vector_clock TEXT, last_write_agent TEXT, updated_at TEXT, "
            "version INTEGER DEFAULT 1"
            ")"
        )
        conn.commit()
        conn.close()
        _clear_local_conns()
        return tmp_path

    def test_enqueues_to_journal(self, tmp_path: Path):
        self._setup_env(tmp_path)
        nid = save_memory_journal(
            content="journal test",
            category="lessons",
            title_slug="e2e-journal",
            tags=["test"],
        )
        assert nid == "lessons/e2e-journal"
        # Verify in journal
        journal_path = tmp_path / "journal.db"
        init_journal_db(journal_path)
        entry = get_entry_by_note_id(journal_path, nid)
        assert entry is not None
        assert entry["content"] == "journal test"
        assert entry["status"] == "pending"

    def test_save_request_passthrough(self, tmp_path: Path):
        self._setup_env(tmp_path)
        req = SaveRequest(
            content="req content",
            category="decisions",
            title_slug="asm",
            tags=["a", "b"],
            importance=5,
            pinned=True,
        )
        nid = save_memory_journal(req)
        assert nid == "decisions/asm"
        journal_path = tmp_path / "journal.db"
        init_journal_db(journal_path)
        entry = get_entry_by_note_id(journal_path, nid)
        assert entry is not None
        assert entry["importance"] == 5
        assert entry["pinned"] == 1
        assert json.loads(entry["tags"]) == ["a", "b"]

    def test_rejects_invalid_category(self, tmp_path: Path):
        self._setup_env(tmp_path)
        with pytest.raises(Exception):
            save_memory_journal(content="ok", category="bad/cat", title_slug="x")

    def test_rejects_invalid_slug(self, tmp_path: Path):
        self._setup_env(tmp_path)
        with pytest.raises(Exception):
            save_memory_journal(content="ok", category="lessons", title_slug="a" * 200)


# ---------------------------------------------------------------------------
# materialize_journal_entry (unit — savedb round-tip tested elsewhere)
# ---------------------------------------------------------------------------

class TestMaterializeJournalEntry:
    def test_reconstructs_save_request(self, tmp_path: Path):
        """materialize_journal_entry must reconstruct a valid SaveRequest from entry dict."""
        jp = _make_journal(tmp_path)
        nid = enqueue_write(jp, _make_req(content="reconstruct me", category="decisions",
                                          title_slug="asm", tags=["a", "b"], importance=5), "a1")
        entries = dequeue_pending(jp)
        entry = entries[0]

        # Verify the entry has all fields we need for reconstruction
        assert entry["note_id"] == nid
        assert entry["content"] == "reconstruct me"
        assert entry["category"] == "decisions"
        assert entry["title_slug"] == "asm"
        assert entry["importance"] == 5
        assert entry["pinned"] == 0
        assert entry["is_global"] == 0
        assert json.loads(entry["tags"]) == ["a", "b"]

        # The actual DB write path requires a live migration-ready DB + write-queue.
        # That's covered by test_integration_save_pipeline.py's materialize
        # round-trips. Here we verify the entry-to-SaveRequest contract.
        mark_applied(jp, entry["id"])
        purge_applied(jp, max_age_days=0)


# ---------------------------------------------------------------------------
# save_memory_auto fallback behavior
# ---------------------------------------------------------------------------

class TestSaveMemoryAutoFallback:
    """Tests for write_journal_fallback_sync feature."""

    def test_falls_back_to_sync_when_backlog_and_flag_on(self, tmp_path: Path, monkeypatch):
        """When journal backlog is full and fallback flag is on, save_memory_auto should call save_memory."""
        from unittest import mock
        from save.pipeline import save_memory_auto

        monkeypatch.setenv("MEMORY_WRITE_JOURNAL_ENABLED", "1")
        monkeypatch.setenv("MEMORY_WRITE_JOURNAL_FALLBACK_SYNC", "1")

        with mock.patch("save.pipeline.save_memory_journal", side_effect=RuntimeError(
            "write_journal backlog at 1000 pending entries (threshold=1000). "
            "Worker may be down — check background_worker and drain journal.db"
        )), mock.patch("save.pipeline.save_memory", return_value="lessons/fallback-test") as mock_sync:
            result = save_memory_auto(content="fallback test", category="lessons", title_slug="fallback-test")
            assert result == "lessons/fallback-test"
            mock_sync.assert_called_once()

    def test_raises_when_backlog_and_flag_off(self, tmp_path: Path, monkeypatch):
        """When journal backlog is full and fallback flag is off, save_memory_auto should raise."""
        from unittest import mock
        from save.pipeline import save_memory_auto

        monkeypatch.setenv("MEMORY_WRITE_JOURNAL_ENABLED", "1")
        monkeypatch.setenv("MEMORY_WRITE_JOURNAL_FALLBACK_SYNC", "0")

        with mock.patch("save.pipeline.save_memory_journal", side_effect=RuntimeError(
            "write_journal backlog at 1000 pending entries (threshold=1000). "
            "Worker may be down — check background_worker and drain journal.db"
        )), mock.patch("save.pipeline.save_memory", return_value="lessons/fallback-test") as mock_sync:
            with pytest.raises(RuntimeError, match="backlog"):
                save_memory_auto(content="no fallback", category="lessons", title_slug="no-fallback")
            mock_sync.assert_not_called()

    def test_uses_journal_when_no_backlog(self, tmp_path: Path, monkeypatch):
        """When journal is healthy, save_memory_auto should use the journal path."""
        from unittest import mock
        from save.pipeline import save_memory_auto

        monkeypatch.setenv("MEMORY_WRITE_JOURNAL_ENABLED", "1")
        monkeypatch.setenv("MEMORY_WRITE_JOURNAL_FALLBACK_SYNC", "1")

        with mock.patch("save.pipeline.save_memory_journal", return_value="lessons/journal-test") as mock_journal, \
             mock.patch("save.pipeline.save_memory", return_value="lessons/sync-test") as mock_sync:
            result = save_memory_auto(content="journal path", category="lessons", title_slug="journal-test")
            assert result == "lessons/journal-test"
            mock_journal.assert_called_once()
            mock_sync.assert_not_called()


class TestJournalGlobalTenantParity:
    """save_memory_journal(..., is_global=True) must resolve tenant_id='default'
    and enforce RBAC parity with save/pipeline.py (Option 1 follow-up #3).
    """

    def _setup_tenant_db(self, tmp_path: Path) -> Path:
        from infra.db_migrations import run_schema_setup
        from infra.rbac import grant_role, seed_default_roles

        db_path = tmp_path / "memory.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA journal_mode=WAL")
        run_schema_setup(conn)
        seed_default_roles(conn, tenant_id="default")
        conn.execute(
            "INSERT OR IGNORE INTO principals (id, kind, tenant_id, display_name) "
            "VALUES ('agent-a', 'agent', 'agent-a', 'agent-a')"
        )
        for rname in ("memory:read", "memory:write", "memory:delete"):
            row = conn.execute(
                "SELECT id FROM roles WHERE name = ? AND tenant_id = 'default'",
                (rname,),
            ).fetchone()
            assert row is not None
            grant_role(conn, "agent-a", row[0])
        conn.commit()
        conn.close()
        return db_path

    def test_resolve_effective_tenant_respects_is_global(self, tmp_path: Path):
        from save.journal import _resolve_effective_tenant

        db_path = self._setup_tenant_db(tmp_path)
        assert _resolve_effective_tenant(None, "agent-a", db_path, is_global=False) == "agent-a"
        assert _resolve_effective_tenant(None, "agent-a", db_path, is_global=True) == "default"
        assert _resolve_effective_tenant("custom-t", "agent-a", db_path, is_global=True) == "custom-t"

    def test_global_write_denied_for_non_admin_and_allowed_as_default_for_ops_admin(
        self, tmp_path: Path, monkeypatch
    ):
        from agent_context import clear_agent, init_agent
        from infra.rbac import grant_role
        from infra.write_journal import dequeue_pending
        from save.journal import save_memory_journal

        db_path = self._setup_tenant_db(tmp_path)
        journal_path = tmp_path / "journal.db"
        monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
        monkeypatch.setenv("MEMORY_AUTH_MODE", "closed")
        init_agent("agent-a", namespace="agent-a")
        try:
            # 1. Non-admin tenant-scoped principal denied writing to global ('default').
            denied = save_memory_journal(
                "attempt global poison",
                category="lessons",
                title_slug="global-denied",
                is_global=True,
                db_path=str(db_path),
            )
            assert denied.startswith("Error [AUTHORIZATION_DENIED]"), f"expected denial, got {denied!r}"
            assert not journal_path.exists() or dequeue_pending(journal_path) == []

            # 2. Grant global ops:admin (tenant_id='default') -> succeeds with tenant_id='default'.
            with sqlite3.connect(str(db_path)) as conn:
                row = conn.execute(
                    "SELECT id FROM roles WHERE name = 'ops:admin' AND tenant_id = 'default'"
                ).fetchone()
                assert row is not None
                grant_role(conn, "agent-a", row[0])
                conn.commit()

            saved = save_memory_journal(
                "authorized global write",
                category="lessons",
                title_slug="global-allowed",
                is_global=True,
                db_path=str(db_path),
            )
            assert saved == "lessons/global-allowed", f"expected note_id, got {saved!r}"
            pending = dequeue_pending(journal_path)
            assert len(pending) == 1
            assert pending[0]["tenant_id"] == "default"
            assert pending[0]["is_global"] == 1
        finally:
            clear_agent()


