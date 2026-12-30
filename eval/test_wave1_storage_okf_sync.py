"""Focused tests for Wave 1 Lane 2: storage cleanup, journal, save/API/MCP, delete, OKF, and sync."""

from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import threading
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from infra.frontmatter import parse_frontmatter
from infra.migration_runner import run_migrations


def _make_schema92_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys=ON")
    run_migrations(conn)
    return conn


def _create_tombstones_table(conn: sqlite3.Connection) -> None:
    """Create Migration 093 gdpr_erasure_tombstones table if Lane 1 hasn't run yet."""
    conn.execute(
        """CREATE TABLE IF NOT EXISTS gdpr_erasure_tombstones (
            id TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL CHECK(tenant_id != ''),
            note_id TEXT,
            data_subject_hash TEXT NOT NULL,
            request_id TEXT NOT NULL,
            erased_at TEXT NOT NULL DEFAULT (datetime('now')),
            origin_agent_id TEXT
        )"""
    )
    conn.commit()


def _create_legal_holds_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS gdpr_legal_holds (
            id TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL CHECK(tenant_id != ''),
            data_subject_hash TEXT NOT NULL,
            reason TEXT NOT NULL,
            created_by TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            expires_at TEXT,
            released_at TEXT,
            released_by TEXT,
            status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','released'))
        )"""
    )
    conn.commit()


def _insert_memory(
    conn: sqlite3.Connection,
    note_id: str,
    *,
    tenant_id: str = "tenantA",
    sub: str | None = "alice",
    content: str = "secret canary",
    source_file: str | None = None,
    deleted_at: str | None = None,
) -> None:
    now = datetime.now(timezone.utc).isoformat()
    cat = note_id.split("/", 1)[0] if "/" in note_id else "lessons"
    src = source_file if source_file is not None else f"{note_id}.md"
    conn.execute(
        """INSERT INTO memories
           (id, content, source_file, tags, created_at, updated_at, observed_at,
            category, tier, metadata, tenant_id, data_subject_sub, deleted_at)
           VALUES (?, ?, ?, '[]', ?, ?, ?, ?, 'warm', '{}', ?, ?, ?)""",
        (note_id, content, src, now, now, now, cat, tenant_id, sub, deleted_at),
    )


# ---------------------------------------------------------------------------
# 1. save/cleanup.py
# ---------------------------------------------------------------------------


class TestSaveCleanup:
    def test_full_cascade_and_shared_kg_entity_null_fk(self, tmp_path: Path) -> None:
        from save.cleanup import collect_affected_kg_ids, purge_subject_derived_rows

        db_path = tmp_path / "memory.db"
        conn = _make_schema92_db(db_path)
        try:
            _insert_memory(conn, "lessons/alice-note", tenant_id="tenantA", sub="alice")
            _insert_memory(conn, "lessons/bob-note", tenant_id="tenantB", sub="bob")

            # Shared entity E, private A entity P_A, private B entity P_B
            conn.execute(
                "INSERT INTO kg_entities (id, name, entity_type, tenant_id) VALUES (1, 'SharedE', 'concept', 'tenantA')"
            )
            conn.execute(
                "INSERT INTO kg_entities (id, name, entity_type, tenant_id) VALUES (2, 'PrivA', 'person', 'tenantA')"
            )
            conn.execute(
                "INSERT INTO kg_entities (id, name, entity_type, tenant_id) VALUES (3, 'PrivB', 'person', 'tenantB')"
            )
            # Tenant A facts: one with NULL object_entity_id, one linking SharedE->PrivA
            conn.execute(
                """INSERT INTO kg_facts (id, subject, predicate, object, source_memory, subject_entity_id, object_entity_id, tenant_id)
                   VALUES (10, 'PrivA', 'uses', 'SharedE', 'lessons/alice-note', 2, 1, 'tenantA')"""
            )
            conn.execute(
                """INSERT INTO kg_facts (id, subject, predicate, object, source_memory, subject_entity_id, object_entity_id, tenant_id)
                   VALUES (11, 'PrivA', 'has', 'nullobj', 'lessons/alice-note', 2, NULL, 'tenantA')"""
            )
            # Tenant B fact referencing SharedE (id=1)
            conn.execute(
                """INSERT INTO kg_facts (id, subject, predicate, object, source_memory, subject_entity_id, object_entity_id, tenant_id)
                   VALUES (20, 'PrivB', 'owns', 'SharedE', 'lessons/bob-note', 3, 1, 'tenantB')"""
            )
            # Private A edge + Tenant B edge touching SharedE
            conn.execute(
                "INSERT INTO kg_edges (id, source_id, target_id, relation, tenant_id) VALUES (100, 2, 1, 'relA', 'tenantA')"
            )
            conn.execute(
                "INSERT INTO kg_edges (id, source_id, target_id, relation, tenant_id) VALUES (200, 3, 1, 'relB', 'tenantB')"
            )
            # CRDT append rows (no tenant_id column)
            conn.execute(
                "INSERT INTO kg_entity_crdt_append (entity_id, agent_id, op, version_vector, timestamp) VALUES (2, 'a', 'add', '{}', '2026-01-01')"
            )
            conn.execute(
                "INSERT INTO kg_edge_crdt_append (edge_id, source_id, target_id, relation, agent_id, version_vector, timestamp) VALUES (100, 2, 1, 'relA', 'a', '{}', '2026-01-01')"
            )
            # entailment_chains (NO ACTION FK to kg_facts) + belief_assertions + review queue
            conn.execute(
                """INSERT INTO entailment_chains (id, source_fact_ids, derived_fact_id, derivation_type, confidence, derived_at, tenant_id)
                   VALUES (1, '[10]', 11, 'transitive', 0.9, '2026-01-01', 'tenantA')"""
            )
            conn.execute(
                """INSERT INTO belief_assertions (id, fact_id, memory_id, belief_status, tenant_id, content)
                   VALUES (1, 10, 'lessons/alice-note', 'active', 'tenantA', 'alice belief')"""
            )
            conn.execute(
                "INSERT INTO belief_review_queue (id, belief_id, fact_id, reason, tenant_id) VALUES (1, 1, 10, 'check', 'tenantA')"
            )
            # Chunks, embeddings, vec keys, sparse tokens, HNSW blobs
            conn.execute(
                "INSERT INTO memory_chunks (id, parent_id, chunk_idx, start_offset, end_offset, content, tenant_id) VALUES (1, 'lessons/alice-note', 0, 0, 5, 'hello', 'tenantA')"
            )
            conn.execute(
                "INSERT INTO memory_embeddings (memory_id, content_hash, embedding, model_revision, dim, updated_at, tenant_id) VALUES ('lessons/alice-note', 'h', X'00', 'm', 1, '2026-01-01', 'tenantA')"
            )
            conn.execute(
                "INSERT INTO memory_vec_keys (key, memory_id, tenant_id) VALUES (1, 'lessons/alice-note', 'tenantA')"
            )
            conn.execute(
                "INSERT INTO memory_vec_idx (id, n_vectors, dim, metric, quantization, connectivity, expansion_add, expansion_search, built_at, index_blob, key_count) VALUES (1, 1, 1, 'cos', 'f32', 16, 64, 64, '2026-01-01', X'DEADBEEF', 1)"
            )
            conn.execute(
                "INSERT INTO colbert_tokens (memory_id, position, token_text, vec, tenant_id) VALUES ('lessons/alice-note', 0, 'tok', X'00', 'tenantA')"
            )
            conn.execute(
                "INSERT INTO splade_tokens (memory_id, vocab_id, weight, tenant_id) VALUES ('lessons/alice-note', 42, 1.0, 'tenantA')"
            )
            # Backlinks (full id + legacy slug suffix; seed slug with FK temporarily off, then re-enable FK for delete!)
            _insert_memory(conn, "other/note", tenant_id="tenantA", sub="other")
            conn.commit()
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute(
                "INSERT INTO backlinks (source_id, target_id, tenant_id) VALUES ('alice-note', 'other/note', 'tenantA')"
            )
            conn.execute(
                "INSERT INTO backlinks (source_id, target_id, tenant_id) VALUES ('other/note', 'lessons/alice-note', 'tenantA')"
            )
            conn.execute(
                "INSERT INTO backlinks (source_id, target_id, tenant_id) VALUES ('bob-note', 'other/b', 'tenantB')"
            )
            conn.commit()
            conn.execute("PRAGMA foreign_keys=ON")
            # Sessions, decision_threads, thread_events, compaction log
            conn.execute(
                "INSERT INTO sessions (id, started_at, agent_id, summary_note_id, tenant_id) VALUES ('s1', '2026-01-01', 'alice', 'lessons/alice-note', 'tenantA')"
            )
            conn.execute(
                "INSERT INTO decision_threads (id, session_id, title, created_at, tenant_id) VALUES ('dt1', 's1', 't', '2026-01-01', 'tenantA')"
            )
            conn.execute(
                "INSERT INTO thread_events (id, thread_id, session_id, seq, event_type, content, memory_id, created_at, tenant_id) VALUES ('te1', 'dt1', 's1', 1, 'claim', 'x', 'lessons/alice-note', '2026-01-01', 'tenantA')"
            )
            conn.execute(
                "INSERT INTO session_compaction_log (session_id, compacted_at, summary_note_id, recovered_note_ids, tenant_id) VALUES ('s1', '2026-01-01', 'lessons/alice-note', '[\"lessons/alice-note\"]', 'tenantA')"
            )
            # Queue, derived, archive, revision log, events, file_mtimes
            conn.execute(
                "INSERT INTO shared_memories (agent_id, content, category, shared_at, source_note_id, tenant_id) VALUES ('a', 'x', 'lessons', '2026-01-01', 'lessons/alice-note', 'tenantA')"
            )
            conn.execute(
                "INSERT INTO memory_skills (id, name, source_memory_id, topic, description, content_hash, created_at, updated_at, tenant_id) VALUES (1, 'n', 'lessons/alice-note', 't', 'd', 'h', '2026-01-01', '2026-01-01', 'tenantA')"
            )
            conn.execute(
                "INSERT INTO task_queue (task_type, payload, source_note_id) VALUES ('embed', '{\"note_id\":\"lessons/alice-note\"}', NULL)"
            )
            conn.execute(
                "INSERT INTO memory_archive (id, content, source_file, created_at, updated_at, tenant_id, data_subject_sub) VALUES ('lessons/alice-note', 'old', 'a.md', '2026-01-01', '2026-01-01', 'tenantA', 'alice')"
            )
            conn.execute(
                "INSERT INTO memory_revision_log (memory_id, revision_type, old_content, new_content) VALUES ('lessons/alice-note', 'amend', 'a', 'b')"
            )
            conn.execute(
                "INSERT INTO memory_events (event_type, note_id, payload) VALUES ('saved', 'lessons/alice-note', '{\"content\":\"canary\"}')"
            )
            conn.execute(
                "INSERT INTO graph_snapshots (captured_at, entity_count, edge_count, top_entities, tenant_id) VALUES ('2026-01-01', 2, 1, '[\"PrivA\"]', 'tenantA')"
            )
            conn.execute(
                "INSERT INTO file_mtimes (path, mtime, content_hash) VALUES ('lessons/alice-note.md', 1.0, 'h')"
            )
            conn.commit()

            kg_ids = collect_affected_kg_ids(conn, ["lessons/alice-note"], "tenantA")
            assert set(kg_ids["fact_ids"]) == {10, 11}
            assert 1 in kg_ids["entity_ids"] and 2 in kg_ids["entity_ids"]
            assert 100 in kg_ids["edge_ids"]

            counts = purge_subject_derived_rows(
                conn,
                ["lessons/alice-note"],
                "tenantA",
                md_paths=["lessons/alice-note.md"],
                kg_ids=kg_ids,
                data_subject_sub="alice",
            )
            conn.execute("DELETE FROM memories WHERE id = 'lessons/alice-note' AND tenant_id = 'tenantA'")
            conn.commit()

            assert counts.get("entailment_chains", 0) == 1
            assert counts.get("belief_assertions", 0) == 1
            assert counts.get("belief_review_queue", 0) == 1
            assert counts.get("kg_facts", 0) == 2
            assert counts.get("kg_edges", 0) == 1
            assert counts.get("kg_entities", 0) == 1  # PrivA deleted; SharedE survives!
            assert counts.get("kg_entity_crdt_append", 0) == 1
            assert counts.get("kg_edge_crdt_append", 0) == 1
            assert counts.get("memory_vec_idx", 0) == 1
            assert counts.get("backlinks", 0) == 2
            assert counts.get("sessions", 0) == 1
            assert counts.get("decision_threads", 0) == 1
            assert counts.get("thread_events", 0) == 1
            assert counts.get("session_compaction_log", 0) == 1
            assert counts.get("shared_memories", 0) == 1
            assert counts.get("memory_skills", 0) == 1
            assert counts.get("task_queue", 0) == 1
            assert counts.get("memory_archive", 0) == 1
            assert counts.get("memory_revision_log", 0) == 1
            assert counts.get("memory_events", 0) >= 2
            leftover_events = conn.execute(
                "SELECT event_type, payload FROM memory_events WHERE note_id='lessons/alice-note'"
            ).fetchall()
            # Trigger after_delete_memories_events fires when DELETE FROM memories runs after purge_subject_derived_rows.
            assert all(et == "memory_deleted" for et, _ in leftover_events)
            assert all("canary" not in str(p) for _, p in leftover_events)
            assert counts.get("graph_snapshots", 0) == 1
            assert counts.get("file_mtimes", 0) == 1

            # Verify Tenant B & SharedE survived intact
            remaining_entities = {r[0] for r in conn.execute("SELECT id FROM kg_entities").fetchall()}
            assert remaining_entities == {1, 3}
            remaining_edges = {r[0] for r in conn.execute("SELECT id FROM kg_edges").fetchall()}
            assert remaining_edges == {200}
            assert conn.execute("SELECT COUNT(*) FROM backlinks WHERE tenant_id='tenantB'").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM memories WHERE id='lessons/bob-note'").fetchone()[0] == 1
        finally:
            conn.close()

    def test_purge_fts5_if_no_trigger(self, tmp_path: Path) -> None:
        from save.cleanup import purge_fts5_if_no_trigger

        db_path = tmp_path / "fts.db"
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT)")
            conn.execute("CREATE VIRTUAL TABLE memories_fts USING fts5(content, content='memories', content_rowid='rowid')")
            conn.execute("INSERT INTO memories (id, content) VALUES ('lessons/a', 'erased canary')")
            conn.execute("INSERT INTO memories (id, content) VALUES ('lessons/b', 'keep me')")
            conn.execute("INSERT INTO memories_fts(rowid, content) VALUES (1, 'erased canary'), (2, 'keep me')")
            conn.commit()

            deleted = purge_fts5_if_no_trigger(conn, ["lessons/a"])
            assert deleted["memories_fts"] == 1
            hits = conn.execute("SELECT content FROM memories_fts WHERE memories_fts MATCH 'canary'").fetchall()
            assert hits == []
            keep = conn.execute("SELECT content FROM memories_fts WHERE memories_fts MATCH 'keep'").fetchall()
            assert len(keep) == 1
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# 2. infra/write_journal.py
# ---------------------------------------------------------------------------


class TestWriteJournalPurge:
    def test_purge_journal_for_subject_both_tables(self, tmp_path: Path) -> None:
        from infra.write_journal import _get_journal_conn, init_journal_db, purge_journal_for_subject

        jp = tmp_path / "journal.db"
        init_journal_db(jp)
        conn = _get_journal_conn(jp)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(journal_failed)").fetchall()}
        assert "data_subject_sub" in cols

        conn.execute(
            """INSERT INTO write_journal (note_id, agent_id, category, title_slug, content, tenant_id, data_subject_sub, metadata)
               VALUES ('lessons/a1', 'ag', 'lessons', 'a1', 'c', 'tenantA', 'alice', NULL)"""
        )
        conn.execute(
            """INSERT INTO write_journal (note_id, agent_id, category, title_slug, content, tenant_id, data_subject_sub, metadata)
               VALUES ('lessons/a2', 'ag', 'lessons', 'a2', 'c', 'tenantA', NULL, '{"data_subject_sub":"alice"}')"""
        )
        conn.execute(
            """INSERT INTO write_journal (note_id, agent_id, category, title_slug, content, tenant_id, data_subject_sub, metadata)
               VALUES ('lessons/b1', 'ag', 'lessons', 'b1', 'c', 'tenantB', 'alice', NULL)"""
        )
        conn.execute(
            """INSERT INTO journal_failed (note_id, agent_id, category, title_slug, content, tenant_id, data_subject_sub, error)
               VALUES ('lessons/a3', 'ag', 'lessons', 'a3', 'c', 'tenantA', 'alice', 'boom')"""
        )
        conn.commit()

        removed = purge_journal_for_subject(jp, "tenantA", "alice", memory_ids=["lessons/a1"])
        assert removed == 3
        rem = conn.execute("SELECT note_id, tenant_id FROM write_journal").fetchall()
        assert [(r[0], r[1]) for r in rem] == [("lessons/b1", "tenantB")]
        assert conn.execute("SELECT COUNT(*) FROM journal_failed").fetchone()[0] == 0


# ---------------------------------------------------------------------------
# 3. save/pipeline.py, mcp_memory.py, api_memories.py
# ---------------------------------------------------------------------------


class TestSavePipelineAndSurfaces:
    def test_build_memory_file_emits_tenant_and_subject_frontmatter(self) -> None:
        from save.pipeline import _build_memory_file

        md, meta, _, _ = _build_memory_file(
            content="Hello world",
            category="lessons",
            title_slug="hello",
            tags_list=["t1"],
            pinned=False,
            tenant_id="tenantA",
            data_subject_sub="alice",
        )
        fm, body = parse_frontmatter(md)
        assert fm["tenant_id"] == "tenantA"
        assert fm["data_subject_sub"] == "alice"
        assert "tenant_id" not in meta
        assert "data_subject_sub" not in meta
        assert "Hello world" in body

    def test_upsert_preserves_existing_data_subject_sub(self, tmp_path: Path) -> None:
        from save.pipeline import _upsert_memory_row

        db_path = tmp_path / "memory.db"
        conn = _make_schema92_db(db_path)
        try:
            now = datetime.now(timezone.utc).isoformat()
            _upsert_memory_row(
                db=conn,
                note_id="lessons/sub-keep",
                source_file="lessons/sub-keep.md",
                content="v1",
                tags_json="[]",
                now_iso=now,
                pinned=False,
                is_global=False,
                db_path=db_path,
                category="lessons",
                has_temporal=True,
                tenant_id="tenantA",
                data_subject_sub="alice",
            )
            # Attempt overwrite with different subject
            _upsert_memory_row(
                db=conn,
                note_id="lessons/sub-keep",
                source_file="lessons/sub-keep.md",
                content="v2",
                tags_json="[]",
                now_iso=now,
                pinned=False,
                is_global=False,
                db_path=db_path,
                category="lessons",
                has_temporal=True,
                tenant_id="tenantA",
                data_subject_sub="mallory",
            )
            row = conn.execute(
                "SELECT content, data_subject_sub FROM memories WHERE id='lessons/sub-keep'"
            ).fetchone()
            assert row == ("v2", "alice")
        finally:
            conn.close()

    def test_mcp_memory_save_validates_and_forwards_subject(self) -> None:
        from mcp_surface.mcp_memory import memory_save

        bad_values: list[Any] = [True, 123, "   ", "a\x00b", "a\nb", "x" * 513]
        for bad in bad_values:
            res = memory_save(content="hi", title_slug="s", data_subject_sub=bad)
            assert "INVALID_PARAMS" in res

        with (
            patch("infra.authorizer.mcp_authorize", return_value=True),
            patch("infra.authorizer.log_authorization_decision"),
            patch("mcp_surface.mcp_memory._resolve_principal_for_rbac", return_value=("p1", "tenantA")),
            patch("mcp_surface.mcp_verbs._resolve_tenant_for_verb", return_value=("tenantA", None)),
            patch("save_pipeline.save_memory_auto", return_value="lessons/s") as mock_save,
        ):
            res = memory_save(content="hi", category="lessons", title_slug="s", data_subject_sub="  alice  ")
            assert json.loads(res)["status"] == "success"
            assert mock_save.call_args.kwargs["data_subject_sub"] == "alice"

    def test_api_memories_subject_validation_and_gdpr_handler_removed(self, tmp_path: Path) -> None:
        from infra.api_memories import MemoriesMixin

        assert not hasattr(MemoriesMixin, "_handle_gdpr_erase")

        class _DummyMixin(MemoriesMixin):
            def _resolve_tenant_id(self) -> str:
                return "tenantA"

        dummy = _DummyMixin()
        dummy.server = types.SimpleNamespace(
            db_path=tmp_path / "memory.db",
            _db_lock=threading.Lock(),
            bump_write_epoch=lambda: None,
        )
        dummy._principal_id = "p1"

        bad_values: list[Any] = [True, 42, "  ", "a\x00b", "a\nb", "x" * 513]
        for bad in bad_values:
            code, payload = dummy._exec_add_memory({"content": "hi", "data_subject_sub": bad})
            assert code == 400
            assert payload["code"] == "INVALID_PARAMS"

        with patch("infra._lazy_imports.save_memory_auto", return_value="lessons/ok") as mock_save:
            code, payload = dummy._exec_add_memory(
                {"content": "hi", "category": "lessons", "title_slug": "ok", "data_subject_sub": " alice "}
            )
            assert code == 201
            assert payload["id"] == "lessons/ok"
            assert mock_save.call_args.kwargs["data_subject_sub"] == "alice"
            assert mock_save.call_args.kwargs["tenant_id"] == "tenantA"

    def test_patch_memory_enforces_tenant_isolation(self, tmp_path: Path) -> None:
        from save.pipeline import patch_memory

        db_path = tmp_path / "memory.db"
        conn = _make_schema92_db(db_path)
        _insert_memory(conn, "lessons/t1", tenant_id="tenantA", content="hello")
        conn.commit()
        conn.close()

        assert "AUTHORIZATION_DENIED" in patch_memory(db_path, "lessons/t1", additions=["x"], tenant_id="")
        assert "NOT_FOUND" in patch_memory(db_path, "lessons/t1", additions=["x"], tenant_id="tenantB")
        assert patch_memory(db_path, "lessons/t1", additions=["world"], tenant_id="tenantA") == "lessons/t1"


# ---------------------------------------------------------------------------
# 4. memory_delete.py
# ---------------------------------------------------------------------------


class TestMemoryDeleteHardening:
    def test_purge_expired_rbac_fail_closed(self, tmp_path: Path) -> None:
        from memory_delete import purge_expired

        db_path = tmp_path / "memory.db"
        conn = _make_schema92_db(db_path)
        old = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat()
        _insert_memory(conn, "lessons/old1", tenant_id="tenantA", deleted_at=old)
        conn.commit()
        conn.close()

        with patch("infra.authorizer.mcp_authorize", side_effect=RuntimeError("auth down")):
            assert purge_expired(db_path, tenant_id="tenantA") == 0

        conn = sqlite3.connect(str(db_path))
        assert conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 1
        conn.close()

    def test_purge_expired_respects_legal_holds_and_contained_unlink(self, tmp_path: Path) -> None:
        from memory_delete import purge_expired

        db_path = tmp_path / "memory.db"
        cat_dir = tmp_path / "lessons"
        cat_dir.mkdir()
        kept_md = cat_dir / "held.md"
        kept_md.write_text("held")
        del_md = cat_dir / "gone.md"
        del_md.write_text("gone")
        del_conflict = cat_dir / "gone.md.conflict-1-2"
        del_conflict.write_text("conflict")

        outside = tmp_path.parent / f"victim-{tmp_path.name}.md"
        outside.write_text("do not delete")

        try:
            conn = _make_schema92_db(db_path)
            _create_legal_holds_table(conn)
            old = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat()
            _insert_memory(conn, "lessons/held", tenant_id="tenantA", sub="alice", source_file="lessons/held.md", deleted_at=old)
            _insert_memory(conn, "lessons/gone", tenant_id="tenantA", sub="bob", source_file="lessons/gone.md", deleted_at=old)
            _insert_memory(conn, "lessons/escape", tenant_id="tenantA", sub="carol", source_file=str(outside), deleted_at=old)
            hold_hash = hashlib.sha256(b"tenantA:alice").hexdigest()
            conn.execute(
                "INSERT INTO gdpr_legal_holds (id, tenant_id, data_subject_hash, reason, created_by) VALUES ('h1', 'tenantA', ?, 'litigation', 'admin')",
                (hold_hash,),
            )
            conn.commit()
            conn.close()

            with patch("infra.authorizer.mcp_authorize", return_value=True):
                purged = purge_expired(db_path, tenant_id="tenantA")

            assert purged == 2  # gone + escape (DB row), held skipped
            assert kept_md.exists()
            assert not del_md.exists()
            assert not del_conflict.exists()
            assert outside.exists()
        finally:
            if outside.exists():
                outside.unlink()

    def test_purge_expired_legacy_schema_without_tenant_id(self, tmp_path: Path) -> None:
        from memory_delete import purge_expired

        db_path = tmp_path / "legacy.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE memories (id TEXT PRIMARY KEY, deleted_at TEXT)")
        conn.execute("CREATE TABLE kg_entities (id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute("CREATE TABLE kg_edges (id INTEGER PRIMARY KEY, source_id INT, target_id INT)")
        conn.execute("CREATE TABLE kg_facts (id INTEGER PRIMARY KEY, source_memory TEXT, subject TEXT, object TEXT)")
        old = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat()
        conn.execute("INSERT INTO memories VALUES ('lessons/legacy', ?)", (old,))
        conn.commit()
        conn.close()

        from contextlib import contextmanager

        @contextmanager
        def _raw_open(path: Any, **_kw: Any):
            raw = sqlite3.connect(str(path))
            try:
                yield raw
            finally:
                raw.close()

        with (
            patch("infra.authorizer.mcp_authorize", return_value=True),
            patch("memory_delete.open_db", side_effect=_raw_open),
        ):
            assert purge_expired(db_path, tenant_id="default") == 1


# ---------------------------------------------------------------------------
# 5. OKF export / import / MCP
# ---------------------------------------------------------------------------


class TestOkfHardening:
    def test_export_filters_tenant_and_subject_and_rejects_traversal(self, tmp_path: Path) -> None:
        from okf_export import okf_export

        db_path = tmp_path / "memory.db"
        conn = _make_schema92_db(db_path)
        _insert_memory(conn, "lessons/a1", tenant_id="tenantA", sub="alice", content="alice A")
        _insert_memory(conn, "lessons/a2", tenant_id="tenantA", sub="bob", content="bob A")
        _insert_memory(conn, "lessons/b1", tenant_id="tenantB", sub="alice", content="alice B")
        _insert_memory(conn, "../evil/bad", tenant_id="tenantA", sub="alice", content="bad")
        conn.commit()
        conn.close()

        out_dir = tmp_path / "export"
        res = okf_export(db_path, out_dir, tenant_id="tenantA", data_subject_sub="alice", validate=False)
        assert res["exported"] == 1
        assert res["errors"] == 1
        exported_md = (out_dir / "lessons" / "a1.md").read_text()
        fm, _ = parse_frontmatter(exported_md)
        assert fm["tenant_id"] == "tenantA"
        assert fm["data_subject_sub"] == "alice"
        assert not (out_dir / "lessons" / "a2.md").exists()
        assert not (out_dir / "lessons" / "b1.md").exists()

    def test_import_honors_overwrite_false_rejects_symlink_and_preserves_subject(self, tmp_path: Path) -> None:
        from okf_import import okf_import

        db_path = tmp_path / "memory.db"
        conn = _make_schema92_db(db_path)
        _insert_memory(conn, "lessons/existing", tenant_id="tenantA", sub="alice", content="keep")
        conn.commit()
        conn.close()

        imp_dir = tmp_path / "imp"
        (imp_dir / "lessons").mkdir(parents=True)
        (imp_dir / "lessons" / "existing.md").write_text(
            "---\ncategory: lessons\ntitle_slug: existing\ntenant_id: tenantA\ndata_subject_sub: alice\n---\nnew\n"
        )
        (imp_dir / "lessons" / "fresh.md").write_text(
            "---\ncategory: lessons\ntitle_slug: fresh\ntenant_id: tenantA\ndata_subject_sub: bob\n---\nhello\n"
        )
        secret = tmp_path / "secret.md"
        secret.write_text("---\ncategory: lessons\ntitle_slug: leak\n---\nsecret\n")
        sym = imp_dir / "lessons" / "leak.md"
        sym.symlink_to(secret)

        with patch("okf_import.save_memory_auto", return_value="lessons/fresh") as mock_save:
            res = okf_import(imp_dir, overwrite=False, db_path=db_path, tenant_id="tenantA")

        assert res["skipped"] == 1
        assert res["imported"] == 1
        assert res["errors"] == 1
        assert mock_save.call_args.kwargs["tenant_id"] == "tenantA"
        assert mock_save.call_args.kwargs["data_subject_sub"] == "bob"

    def test_mcp_okf_auth_containment_and_literal_confirm(self, tmp_path: Path) -> None:
        from mcp_surface.mcp_okf import memory_okf_export, memory_okf_import

        mem_root = tmp_path / "mem"
        mem_root.mkdir()
        db_path = mem_root / "memory.db"
        conn = _make_schema92_db(db_path)
        conn.close()

        with patch("infra.infrastructure.resolve_active_memory_dir", return_value=mem_root):
            res = memory_okf_export(str(tmp_path / "outside"))
            assert "INVALID_PARAMS" in res

            with (
                patch("mcp_surface.mcp_memory._resolve_principal_for_rbac", return_value=("p1", "tenantA")),
                patch("infra.authorizer.mcp_authorize", return_value=False),
                patch("infra.authorizer.log_authorization_decision"),
            ):
                res_denied = memory_okf_export(str(mem_root / "okf_out"))
                assert "AUTHORIZATION_DENIED" in res_denied

            with (
                patch("mcp_surface.mcp_memory._resolve_principal_for_rbac", return_value=("p1", "tenantA")),
                patch("infra.authorizer.mcp_authorize", return_value=True),
                patch("infra.authorizer.log_authorization_decision"),
                patch("okf_export.okf_export", return_value={"exported": 0}) as mock_exp,
            ):
                res_ok = memory_okf_export(str(mem_root / "okf_out"), data_subject_sub="alice")
                assert json.loads(res_ok)["exported"] == 0
                assert mock_exp.call_args.kwargs["tenant_id"] == "tenantA"
                assert mock_exp.call_args.kwargs["data_subject_sub"] == "alice"

            fake_confirms: list[Any] = ["yes", 1, False]
            for fake_confirm in fake_confirms:
                res_c = memory_okf_import(str(mem_root), overwrite=True, confirm=fake_confirm)
                assert "INVALID_PARAMS" in res_c

            res_out = memory_okf_import(str(tmp_path / "outside"))
            assert "INVALID_PARAMS" in res_out


# ---------------------------------------------------------------------------
# 6. infra/sync_server.py & infra/sync_client.py
# ---------------------------------------------------------------------------


def _make_sync_handler(db_path: Path, body: dict[str, Any], tenant_id: str = "tenantA"):
    from infra.sync_server import _SyncHandler

    h = _SyncHandler.__new__(_SyncHandler)
    h.server_tenant_id = tenant_id
    h.db_path = str(db_path)
    h.server_agent_id = "srv"
    raw = json.dumps(body).encode("utf-8")
    h.headers = {
        "Content-Length": str(len(raw)),
        "Authorization": "Bearer tok",
        "X-Tenant-ID": tenant_id,
    }
    h.rfile = io.BytesIO(raw)
    captured: dict[str, Any] = {}

    def _json_response(payload: dict[str, Any], status: int = 200) -> None:
        captured["status"] = status
        captured["payload"] = payload

    def _error(msg: str, status: int = 400) -> None:
        captured["status"] = status
        captured["payload"] = {"error": msg}

    h._json_response = _json_response
    h._error = _error
    h._authorize_push_request = lambda: body
    return h, captured


class TestSyncGdprTombstones:
    def test_push_drops_tombstoned_note_even_with_higher_clock(self, tmp_path: Path) -> None:
        db_path = tmp_path / "memory.db"
        conn = _make_schema92_db(db_path)
        _create_tombstones_table(conn)
        conn.execute(
            "INSERT INTO gdpr_erasure_tombstones (id, tenant_id, note_id, data_subject_hash, request_id) VALUES ('t1', 'tenantA', 'lessons/erased', 'h1', 'r1')"
        )
        conn.commit()
        conn.close()

        body = {
            "agent_id": "peer1",
            "notes": {
                "lessons/erased": {
                    "content": "resurrection",
                    "source_file": "lessons/erased.md",
                    "logical_clock": 999999,
                    "version_vector": '{"peer1":999999}',
                }
            },
        }
        h, cap = _make_sync_handler(db_path, body, tenant_id="tenantA")
        h._handle_push()
        assert cap["status"] == 200
        assert cap["payload"]["applied"] == 0
        assert cap["payload"]["rejected_tombstones"] == ["lessons/erased"]

        conn = sqlite3.connect(str(db_path))
        assert conn.execute("SELECT COUNT(*) FROM memories WHERE id='lessons/erased'").fetchone()[0] == 0
        conn.close()

    def test_handle_gdpr_tombstones_persists_and_deletes_local(self, tmp_path: Path) -> None:
        db_path = tmp_path / "memory.db"
        (tmp_path / "lessons").mkdir()
        md_file = tmp_path / "lessons" / "victim.md"
        md_file.write_text("canary")

        conn = _make_schema92_db(db_path)
        _create_tombstones_table(conn)
        _insert_memory(conn, "lessons/victim", tenant_id="tenantA", sub="alice", source_file="lessons/victim.md")
        _insert_memory(conn, "lessons/other", tenant_id="tenantB", sub="bob")
        conn.commit()
        conn.close()

        bad_h, bad_cap = _make_sync_handler(
            db_path,
            {"agent_id": "peer1", "tombstones": [{"note_id": "lessons/victim", "data_subject_hash": "h", "tenant_id": "tenantB"}]},
            tenant_id="tenantA",
        )
        bad_h._handle_gdpr_tombstones()
        assert bad_cap["status"] == 403

        h, cap = _make_sync_handler(
            db_path,
            {"agent_id": "peer1", "tombstones": [{"id": "tb1", "note_id": "lessons/victim", "data_subject_hash": "h_alice", "request_id": "req1"}]},
            tenant_id="tenantA",
        )
        h._handle_gdpr_tombstones()
        assert cap["status"] == 200
        assert cap["payload"]["persisted"] == 1
        assert cap["payload"]["erased_local"] == 1
        assert not md_file.exists()

        conn = sqlite3.connect(str(db_path))
        assert conn.execute("SELECT COUNT(*) FROM memories WHERE id='lessons/victim'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM memories WHERE id='lessons/other'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM gdpr_erasure_tombstones WHERE id='tb1'").fetchone()[0] == 1
        conn.close()

    def test_sync_client_push_tombstones_and_pull_skips_tombstoned(self, tmp_path: Path) -> None:
        from infra.sync_client import pull_from_peer, push_gdpr_tombstones

        db_path = tmp_path / "memory.db"
        conn = _make_schema92_db(db_path)
        _create_tombstones_table(conn)
        conn.execute(
            "INSERT INTO gdpr_erasure_tombstones (id, tenant_id, note_id, data_subject_hash, request_id) VALUES ('tb1', 'tenantA', 'lessons/dead', 'h_dead', 'r1')"
        )
        conn.commit()
        conn.close()

        with patch("infra.sync_client._json_post", return_value={"persisted": 1, "erased_local": 1}) as mock_post:
            res = push_gdpr_tombstones(
                db_path, "http://peer:9877", "p", "peer-ag", "loc-ag", tenant_id="tenantA"
            )
            assert res["persisted"] == 1
            assert mock_post.call_args.args[0].endswith("/crdt/gdpr-tombstones")
            assert mock_post.call_args.args[1]["tombstones"][0]["note_id"] == "lessons/dead"

        changes = {
            "changes": [
                {"id": "lessons/dead", "content": "zombie", "logical_clock": 9999},
                {"id": "lessons/live", "content": "alive", "logical_clock": 1},
            ]
        }
        with (
            patch("infra.sync_client._json_get", return_value=changes),
            patch("crdt.crdt_merge.crdt_save", return_value={"applied": True}) as mock_save,
        ):
            pres = pull_from_peer(
                db_path, "http://peer:9877", "p", "peer-ag", "loc-ag", tenant_id="tenantA"
            )
            assert pres["rejected"] == 1
            assert pres["applied"] == 1
            assert pres["rejected_tombstones"] == ["lessons/dead"]
            assert mock_save.call_count == 1
            assert mock_save.call_args.args[1] == "lessons/live"


class TestR2StorageOkfSyncRegressions:
    """Non-vacuous regression tests for Wave 1 R1 P0/P1/P2/NIT storage, OKF, and sync fixes."""

    def test_p0_1_json_contains_any_strict_and_tenant_scoped_queues(self, tmp_path: Path) -> None:
        from save.cleanup import _json_contains_any, purge_subject_derived_rows

        # Valid JSON miss MUST return False even when raw substring exists.
        assert _json_contains_any("[10, 21]", {"1"}) is False
        assert _json_contains_any('{"note": "alpha"}', {"a"}) is False
        assert _json_contains_any('{"id": "1"}', {"1"}) is True
        # Non-JSON text uses word/token boundary fallback.
        assert _json_contains_any("fact=10,21", {"1"}) is False
        assert _json_contains_any("fact=1 end", {"1"}) is True

        db_path = tmp_path / "queues.db"
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                "CREATE TABLE task_queue (id INTEGER PRIMARY KEY, source_note_id TEXT, payload TEXT)"
            )
            conn.execute(
                "CREATE TABLE dead_letter_messages (id INTEGER PRIMARY KEY, from_agent TEXT, to_agent TEXT, payload TEXT, tenant_id TEXT)"
            )
            conn.execute(
                "CREATE TABLE entailment_chains (id INTEGER PRIMARY KEY, chain_fact_ids TEXT, tenant_id TEXT)"
            )
            conn.execute(
                "INSERT INTO task_queue (id, source_note_id, payload) VALUES "
                "(1, 'lessons/other', '{\"tenant_id\":\"tenantB\",\"user\":\"a\"}'),"
                "(2, 'lessons/mine', '{\"tenant_id\":\"tenantA\",\"user\":\"a\"}'),"
                "(3, 'lessons/x', '{\"info\":\"alpha\"}')"
            )
            conn.execute(
                "INSERT INTO dead_letter_messages (id, from_agent, to_agent, payload, tenant_id) VALUES "
                "(1, 'a', 'other', '{\"x\":1}', 'tenantB'),"
                "(2, 'a', 'other', '{\"x\":1}', 'tenantA')"
            )
            conn.execute(
                "INSERT INTO entailment_chains (id, chain_fact_ids, tenant_id) VALUES (1, '[10, 21]', 'tenantA')"
            )
            conn.commit()

            purge_subject_derived_rows(
                conn,
                ["lessons/mine"],
                "tenantA",
                kg_ids={"fact_ids": [1], "entity_ids": [], "edge_ids": []},
                data_subject_sub="a",
            )
            conn.commit()
            assert [r[0] for r in conn.execute("SELECT id FROM task_queue ORDER BY id").fetchall()] == [1, 3]
            assert [r[0] for r in conn.execute("SELECT id FROM dead_letter_messages ORDER BY id").fetchall()] == [1]
            assert conn.execute("SELECT COUNT(*) FROM entailment_chains").fetchone()[0] == 1
        finally:
            conn.close()

    def test_p0_2_triggerless_external_fts5_rebuild_after_derived_delete(self, tmp_path: Path) -> None:
        from save.cleanup import purge_fts5_if_no_trigger, rebuild_triggerless_fts5_after_delete

        db_path = tmp_path / "ext_fts.db"
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT, tags TEXT, category TEXT)")
            conn.execute("CREATE TABLE memory_events (id INTEGER PRIMARY KEY, event_type TEXT, note_id TEXT, payload TEXT)")
            conn.execute(
                "CREATE TRIGGER after_delete_memories_events AFTER DELETE ON memories BEGIN "
                "INSERT INTO memory_events(event_type, note_id, payload) VALUES('memory_deleted', OLD.id, '{}'); END"
            )
            conn.execute(
                "CREATE VIRTUAL TABLE memories_fts USING fts5(id UNINDEXED, content, tags, category, content='memories', content_rowid='rowid')"
            )
            conn.execute("CREATE TABLE kg_facts (id INTEGER PRIMARY KEY, subject TEXT, predicate TEXT, object TEXT)")
            conn.execute(
                "CREATE VIRTUAL TABLE kg_facts_fts USING fts5(subject, predicate, object, content='kg_facts', content_rowid='rowid')"
            )
            conn.execute("INSERT INTO memories (id, content, tags, category) VALUES ('m1', 'SECRET_MEM_TOK', '', 'l'), ('m2', 'KEEP_MEM_TOK', '', 'l')")
            conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('rebuild')")
            conn.execute("INSERT INTO kg_facts (id, subject, predicate, object) VALUES (1, 'Alice', 'knows', 'SECRET_FACT_TOK'), (2, 'Bob', 'knows', 'KEEP_FACT_TOK')")
            conn.execute("INSERT INTO kg_facts_fts(kg_facts_fts) VALUES('rebuild')")
            conn.commit()

            assert conn.execute("SELECT COUNT(*) FROM memories_fts WHERE memories_fts MATCH 'SECRET_MEM_TOK'").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM kg_facts_fts WHERE kg_facts_fts MATCH 'SECRET_FACT_TOK'").fetchone()[0] == 1

            purge_fts5_if_no_trigger(conn, ["m1"], rebuild_derived=False)
            conn.execute("DELETE FROM memories WHERE id='m1'")
            conn.execute("DELETE FROM kg_facts WHERE id=1")
            rebuild_triggerless_fts5_after_delete(conn, {"kg_facts": 1})
            conn.commit()

            assert conn.execute("SELECT COUNT(*) FROM memories_fts WHERE memories_fts MATCH 'SECRET_MEM_TOK'").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM memories_fts WHERE memories_fts MATCH 'KEEP_MEM_TOK'").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM kg_facts_fts WHERE kg_facts_fts MATCH 'SECRET_FACT_TOK'").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM kg_facts_fts WHERE kg_facts_fts MATCH 'KEEP_FACT_TOK'").fetchone()[0] == 1
        finally:
            conn.close()

    def test_p1_4_okf_export_refuses_index_md_symlink(self, tmp_path: Path) -> None:
        from okf_export import okf_export

        db_path = tmp_path / "memory.db"
        conn = _make_schema92_db(db_path)
        _insert_memory(conn, "lessons/ok", tenant_id="tenantA", sub="alice")
        conn.commit()
        conn.close()

        victim = tmp_path / "victim.md"
        victim.write_text("DO_NOT_OVERWRITE", encoding="utf-8")
        out_dir = tmp_path / "okf_out"
        out_dir.mkdir()
        (out_dir / "index.md").symlink_to(victim)

        res = okf_export(db_path, out_dir, tenant_id="tenantA")
        assert res["errors"] >= 1
        assert victim.read_text(encoding="utf-8") == "DO_NOT_OVERWRITE"

    def test_p1_5_mcp_okf_export_requires_literal_confirm_on_overwrite(self) -> None:
        from mcp_surface.mcp_okf import memory_okf_export

        r_missing = memory_okf_export(output_dir="/tmp/okf_dummy", overwrite=True)
        assert "INVALID_PARAMS" in r_missing
        r_int = memory_okf_export(output_dir="/tmp/okf_dummy", overwrite=True, confirm=1)
        assert "INVALID_PARAMS" in r_int

    def test_p2_1_purge_journal_rejects_empty_tenant(self, tmp_path: Path) -> None:
        from infra.write_journal import purge_journal_for_subject

        with pytest.raises(ValueError):
            purge_journal_for_subject(tmp_path / "journal.db", "", "alice")
        with pytest.raises(ValueError):
            purge_journal_for_subject(tmp_path / "journal.db", "   ", "alice")

    def test_p2_5_chunk_vec_keys_deleted_before_embeddings(self, tmp_path: Path) -> None:
        from save.cleanup import purge_subject_derived_rows

        conn = sqlite3.connect(str(tmp_path / "vec.db"))
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute(
                "CREATE TABLE memory_chunk_embeddings (id INTEGER PRIMARY KEY, parent_id TEXT)"
            )
            conn.execute(
                "CREATE TABLE memory_chunk_vec_keys (key INTEGER PRIMARY KEY, parent_id TEXT, emb_id INTEGER REFERENCES memory_chunk_embeddings(id) ON DELETE CASCADE)"
            )
            conn.execute("INSERT INTO memory_chunk_embeddings VALUES (10, 'm1')")
            conn.execute("INSERT INTO memory_chunk_vec_keys VALUES (100, 'm1', 10)")
            conn.commit()
            counts = purge_subject_derived_rows(conn, ["m1"], "tenantA")
            assert counts["memory_chunk_vec_keys"] == 1
            assert counts["memory_chunk_embeddings"] == 1
        finally:
            conn.close()

    def test_p2_7_api_memories_routes_via_client_save_and_512_limit(self, tmp_path: Path) -> None:
        from infra.api_memories import MemoriesMixin

        db_path = tmp_path / "memory.db"
        conn = _make_schema92_db(db_path)
        conn.close()

        class _MemHandler(MemoriesMixin):
            def __init__(self) -> None:
                self.server = SimpleNamespace(
                    db_path=db_path,
                    _db_lock=threading.Lock(),
                    bump_write_epoch=lambda: None,
                )
                self._principal_id = "p1"

            def _resolve_tenant_id(self) -> str:
                return "tenantA"

        h = _MemHandler()
        st_bad_nl, _ = h._exec_add_memory(
            {"content": "hello", "data_subject_sub": "alice\npinned: true"}
        )
        assert st_bad_nl == 400
        st_bad_len, _ = h._exec_add_memory(
            {"content": "hello", "data_subject_sub": "x" * 513}
        )
        assert st_bad_len == 400

        called = {}

        class _FakeClient:
            def __init__(self, db_path):
                called["db_path"] = db_path

            def save(self, **kw):
                called["kw"] = kw
                return "lessons/routed"

        with patch("infra.api_server.MemoryClient", _FakeClient):
            st_ok, body = h._exec_add_memory(
                {"content": "hello", "data_subject_sub": "s" * 300}
            )
        assert st_ok == 201
        assert called["kw"]["data_subject_sub"] == "s" * 300

    def test_p1_8_sync_server_rejects_non_string_tombstone_and_invalidates_usearch(self, tmp_path: Path) -> None:
        from infra.write_journal import _get_journal_conn, init_journal_db

        db_path = tmp_path / "memory.db"
        journal_path = tmp_path / "journal.db"
        usearch_file = tmp_path / "memory.usearch"
        usearch_file.write_bytes(b"stale-vec")
        init_journal_db(journal_path)
        jconn = _get_journal_conn(journal_path)
        jconn.execute(
            "INSERT INTO write_journal (note_id, agent_id, category, title_slug, content, tenant_id, data_subject_sub) "
            "VALUES ('lessons/v1', 'ag', 'lessons', 'v1', 'c', 'tenantA', 'alice')"
        )
        jconn.commit()
        jconn.close()

        conn = _make_schema92_db(db_path)
        _create_tombstones_table(conn)
        _insert_memory(conn, "lessons/v1", tenant_id="tenantA", sub="alice")
        conn.execute("CREATE TABLE IF NOT EXISTS memory_events (id INTEGER PRIMARY KEY, event_type TEXT, note_id TEXT, payload TEXT)")
        conn.execute("INSERT INTO memory_events (event_type, note_id, payload) VALUES ('saved', 'lessons/v1', '{}')")
        conn.commit()
        conn.close()

        bad_h, bad_cap = _make_sync_handler(
            db_path,
            {"agent_id": "peer1", "tombstones": [{"note_id": 123, "data_subject_hash": "h"}]},
            tenant_id="tenantA",
        )
        bad_h._handle_gdpr_tombstones()
        assert bad_cap["status"] == 400

        ok_h, ok_cap = _make_sync_handler(
            db_path,
            {"agent_id": "peer1", "tombstones": [{"id": "tb2", "note_id": "lessons/v1", "data_subject_hash": "h"}]},
            tenant_id="tenantA",
        )
        ok_h._handle_gdpr_tombstones()
        assert ok_cap["status"] == 200
        assert ok_cap["payload"]["erased_local"] == 1
        assert not usearch_file.exists()
        jconn = _get_journal_conn(journal_path)
        assert jconn.execute("SELECT COUNT(*) FROM write_journal").fetchone()[0] == 0
        jconn.close()
        conn = sqlite3.connect(str(db_path))
        assert conn.execute("SELECT COUNT(*) FROM memory_events WHERE note_id='lessons/v1'").fetchone()[0] == 0
        conn.close()

    def test_nit_2_kg_push_skips_tombstoned_source_memory(self, tmp_path: Path) -> None:
        db_path = tmp_path / "memory.db"
        conn = _make_schema92_db(db_path)
        _create_tombstones_table(conn)
        conn.execute(
            "INSERT INTO gdpr_erasure_tombstones (id, tenant_id, note_id, data_subject_hash, request_id) "
            "VALUES ('tb-kg', 'tenantA', 'lessons/erased-kg', 'h1', 'r1')"
        )
        conn.commit()
        conn.close()

        h, cap = _make_sync_handler(
            db_path,
            {
                "agent_id": "peer1",
                "entity_ops": [
                    {"entity_id": 1, "name": "stale", "source_memory": "lessons/erased-kg"},
                    {"entity_id": 2, "name": "fresh", "source_memory": "lessons/live-kg"},
                ],
                "kg_facts": [
                    {"source_memory": "lessons/erased-kg", "subject": "a", "predicate": "p", "object": "b"},
                ],
            },
            tenant_id="tenantA",
        )
        h._handle_kg_push()
        assert cap["status"] == 200
        assert cap["payload"]["rejected_tombstones"] == 2
        assert cap["payload"]["entity_ops"] == 1

    def test_nit_3_sync_with_peer_subject_only_tombstone_with_env_key(self, tmp_path: Path, monkeypatch) -> None:
        from infra.crypto import generate_ed25519_keypair
        from infra.gdpr import _hash_subject
        from infra.sync_client import sync_with_peer

        priv, _pub = generate_ed25519_keypair()
        monkeypatch.setenv("MEMORY_GDPR_SIGNING_KEY", priv.decode("ascii"))

        db_a = tmp_path / "peer_a.db"
        db_b = tmp_path / "peer_b.db"
        ca = _make_schema92_db(db_a)
        _create_tombstones_table(ca)
        sub_hash = _hash_subject("alice@cross-peer", "tenantA", db_path=db_a)
        ca.execute(
            "INSERT INTO gdpr_erasure_tombstones (id, tenant_id, note_id, data_subject_hash, request_id) "
            "VALUES ('tb-subj', 'tenantA', NULL, ?, 'r-subj')",
            (sub_hash,),
        )
        ca.commit()
        ca.close()

        cb = _make_schema92_db(db_b)
        _create_tombstones_table(cb)
        _insert_memory(cb, "lessons/alice-only", tenant_id="tenantA", sub="alice@cross-peer")
        _insert_memory(cb, "lessons/bob-keep", tenant_id="tenantA", sub="bob@cross-peer")
        cb.commit()
        cb.close()

        def _fake_post(url: str, data: dict, timeout: int = 30):
            if url.endswith("/crdt/gdpr-tombstones"):
                h, cap = _make_sync_handler(db_b, data, tenant_id="tenantA")
                h._handle_gdpr_tombstones()
                return cap["payload"] if cap["status"] == 200 else None
            return {"applied": 0, "conflict": 0, "rejected": 0, "total": 0}

        with (
            patch("infra.sync_client._json_post", side_effect=_fake_post),
            patch("infra.sync_client._json_get", return_value={"changes": []}),
        ):
            res = sync_with_peer(
                db_a, "http://peer-b:9877", "peer-b", "b", "a", tenant_id="tenantA"
            )
        assert res["success"] is True
        assert res["tombstones"]["erased_local"] == 1
        cb = sqlite3.connect(str(db_b))
        assert cb.execute("SELECT COUNT(*) FROM memories WHERE id='lessons/alice-only'").fetchone()[0] == 0
        assert cb.execute("SELECT COUNT(*) FROM memories WHERE id='lessons/bob-keep'").fetchone()[0] == 1
        cb.close()

    def test_p2_4_purge_expired_usearch_journal_and_root_alias(self, tmp_path: Path) -> None:
        from infra.write_journal import _get_journal_conn, init_journal_db
        from memory_delete import _resolve_contained_memory_path, purge_expired

        # Root alias containment (e.g. symlinked parent like macOS /var -> /private/var).
        real_root = tmp_path / "real_mem"
        real_root.mkdir()
        alias_root = tmp_path / "alias_mem"
        alias_root.symlink_to(real_root)
        target = real_root / "lessons" / "a.md"
        target.parent.mkdir(parents=True)
        target.write_text("hi", encoding="utf-8")
        resolved = _resolve_contained_memory_path(real_root, str(alias_root / "lessons" / "a.md"))
        assert resolved == target.resolve()

        db_path = real_root / "memory.db"
        journal_path = real_root / "journal.db"
        usearch_file = real_root / "memory.usearch"
        usearch_file.write_bytes(b"vec")
        init_journal_db(journal_path)
        jconn = _get_journal_conn(journal_path)
        jconn.execute(
            "INSERT INTO write_journal (note_id, agent_id, category, title_slug, content, tenant_id, data_subject_sub) "
            "VALUES ('lessons/exp', 'ag', 'lessons', 'exp', 'c', 'tenantA', 'alice')"
        )
        jconn.commit()
        jconn.close()

        conn = _make_schema92_db(db_path)
        conn.execute(
            "INSERT INTO memories (id, content, source_file, deleted_at, tenant_id, data_subject_sub) "
            "VALUES ('lessons/exp', 'old', 'lessons/a.md', '2020-01-01T00:00:00', 'tenantA', 'alice')"
        )
        conn.commit()
        conn.close()

        assert purge_expired(db_path, tenant_id="tenantA") == 1
        assert not target.exists()
        assert not usearch_file.exists()
        jconn = _get_journal_conn(journal_path)
        assert jconn.execute("SELECT COUNT(*) FROM write_journal").fetchone()[0] == 0
        jconn.close()
