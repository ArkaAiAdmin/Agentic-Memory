"""Tests for Option 1 Wave 2 Lane 2A: chunk & vector hygiene.

Covers:
1. search.chunk_index._qw5_index_chunks_for cleans stale
   memory_chunk_embeddings and memory_chunk_vec_keys before replacing chunks,
   and degrades cleanly on minimal schemas.
2. save.cleanup.remove_chunks_and_embeddings_for_note removes
   memory_chunk_vec_keys and memory_chunk_embeddings (FK-safe order) before
   memory_chunks, respects tenant isolation, and handles missing tables.
3. rebuild_vec_index preserves multi-tenant tenant_id in memory_vec_keys,
   validates cached memory_embeddings by content_hash + dim + model_revision
   (rejecting mock revisions), writes refreshed real vectors back, and
   respects the W1 mock-model write guard.
4. rebuild_chunk_vec_index prunes orphan memory_chunk_embeddings and
   memory_chunk_vec_keys, repairs dim/revision mismatches using active
   model_revision, persists tenant_id when column exists, and respects
   the mock-model write guard.
"""

from __future__ import annotations

import hashlib
import sqlite3
import time
from pathlib import Path

import numpy as np
import pytest

import rebuild_vec_index as rvi
from infra.embedding_search import (
    MOCK_MODEL_REVISION,
    MODEL_REVISION,
    _MockEmbeddingModel,
    _cache_text,
    _chunk_cache_text,
    _chunk_content_hash,
    _content_hash,
)
from save.cleanup import remove_chunks_and_embeddings_for_note
from search.chunk_index import _qw5_ensure_schema, _qw5_index_chunks_for


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _FakeRealEncoder:
    """Deterministic non-mock encoder producing normalized float32 vectors."""

    is_mock = False

    def __init__(self, dim: int = 256, model_revision: str = MODEL_REVISION):
        self.dim = dim
        self.model_id = "test/bge-fake-256"
        self.model_revision = model_revision
        self.encoded_texts: list[str] = []

    def encode(self, texts: list[str]) -> np.ndarray:
        self.encoded_texts.extend(texts)
        out = np.empty((len(texts), self.dim), dtype=np.float32)
        for i, text in enumerate(texts):
            seed = int(hashlib.sha256(text.encode("utf-8")).hexdigest()[:8], 16)
            rng = np.random.default_rng(seed)
            vec = rng.standard_normal(self.dim).astype(np.float32)
            norm = float(np.linalg.norm(vec)) or 1.0
            out[i] = vec / norm
        return out


class _FakeSearchService:
    def __init__(self, model):
        self.model = model

    def wait_for_model(self, timeout_s: float = 30.0) -> None:
        return None

    def _effective_model_revision(self) -> str:
        return str(self.model.model_revision)


def _create_full_schema_db(
    db_path: Path,
    *,
    include_chunk_vec_tenant: bool = False,
    include_chunk_emb_tenant: bool = False,
) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(
        """
        CREATE TABLE memories (
            id TEXT PRIMARY KEY,
            content TEXT NOT NULL,
            source_file TEXT,
            tags TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            observed_at TEXT,
            category TEXT,
            title_slug TEXT,
            importance INTEGER DEFAULT 0,
            pinned INTEGER DEFAULT 0,
            fitness_score REAL DEFAULT 0.0,
            deleted_at TEXT,
            valid_to TEXT,
            superseded_by TEXT,
            hash TEXT,
            embedding_available INTEGER DEFAULT 0,
            tenant_id TEXT DEFAULT 'default'
        );

        CREATE TABLE memory_embeddings (
            memory_id TEXT PRIMARY KEY REFERENCES memories(id) ON DELETE CASCADE,
            content_hash TEXT NOT NULL,
            embedding BLOB NOT NULL,
            model_revision TEXT NOT NULL,
            dim INTEGER NOT NULL,
            updated_at REAL NOT NULL,
            tenant_id TEXT NOT NULL DEFAULT 'default'
        );

        CREATE TABLE memory_vec_idx (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            n_vectors INTEGER NOT NULL,
            dim INTEGER NOT NULL,
            metric TEXT NOT NULL,
            quantization TEXT NOT NULL,
            connectivity INTEGER NOT NULL,
            expansion_add INTEGER NOT NULL,
            expansion_search INTEGER NOT NULL,
            built_at REAL NOT NULL,
            index_blob BLOB NOT NULL,
            key_count INTEGER NOT NULL,
            model_id TEXT
        );

        CREATE TABLE memory_vec_keys (
            key INTEGER PRIMARY KEY,
            memory_id TEXT NOT NULL UNIQUE REFERENCES memories(id) ON DELETE CASCADE,
            tenant_id TEXT NOT NULL DEFAULT 'default'
        );

        CREATE TABLE memory_chunks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            parent_id TEXT NOT NULL,
            chunk_idx INTEGER NOT NULL,
            start_offset INTEGER NOT NULL,
            end_offset INTEGER NOT NULL,
            content TEXT NOT NULL,
            tenant_id TEXT NOT NULL DEFAULT 'default'
        );
        """
    )
    chunk_emb_tenant_col = (
        ",\n            tenant_id TEXT NOT NULL DEFAULT 'default'"
        if include_chunk_emb_tenant
        else ""
    )
    chunk_vec_tenant_col = (
        ",\n            tenant_id TEXT NOT NULL DEFAULT 'default'"
        if include_chunk_vec_tenant
        else ""
    )
    conn.executescript(
        f"""
        CREATE TABLE memory_chunk_embeddings (
            chunk_id INTEGER PRIMARY KEY,
            parent_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
            content_hash TEXT NOT NULL,
            embedding BLOB NOT NULL,
            model_revision TEXT NOT NULL,
            dim INTEGER NOT NULL,
            updated_at REAL NOT NULL{chunk_emb_tenant_col}
        );

        CREATE TABLE memory_chunk_vec_idx (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            n_vectors INTEGER NOT NULL,
            dim INTEGER NOT NULL,
            metric TEXT NOT NULL,
            quantization TEXT NOT NULL,
            connectivity INTEGER NOT NULL,
            expansion_add INTEGER NOT NULL,
            expansion_search INTEGER NOT NULL,
            built_at REAL NOT NULL,
            index_blob BLOB NOT NULL,
            key_count INTEGER NOT NULL
        );

        CREATE TABLE memory_chunk_vec_keys (
            key INTEGER PRIMARY KEY,
            chunk_id INTEGER NOT NULL REFERENCES memory_chunk_embeddings(chunk_id) ON DELETE CASCADE,
            parent_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE{chunk_vec_tenant_col}
        );
        """
    )
    conn.commit()
    return conn


def _insert_memory(
    conn: sqlite3.Connection,
    memory_id: str,
    content: str,
    tenant_id: str | None = "default",
) -> None:
    now = "2026-12-26T00:00:00Z"
    conn.execute(
        "INSERT INTO memories (id, content, created_at, updated_at, observed_at, tenant_id) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (memory_id, content, now, now, now, tenant_id),
    )


def _insert_chunk_vec_row(
    conn: sqlite3.Connection,
    key: int,
    chunk_id: int,
    parent_id: str,
    content: str,
    vec: np.ndarray,
    model_revision: str = MODEL_REVISION,
) -> None:
    now = time.time()
    conn.execute(
        "INSERT INTO memory_chunk_embeddings "
        "(chunk_id, parent_id, content_hash, embedding, model_revision, dim, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            chunk_id,
            parent_id,
            _chunk_content_hash(_chunk_cache_text(content)),
            vec.astype(np.float32).tobytes(),
            model_revision,
            int(vec.size),
            now,
        ),
    )
    conn.execute(
        "INSERT INTO memory_chunk_vec_keys (key, chunk_id, parent_id) VALUES (?, ?, ?)",
        (key, chunk_id, parent_id),
    )


# ---------------------------------------------------------------------------
# 1. search.chunk_index._qw5_index_chunks_for
# ---------------------------------------------------------------------------


class TestQw5IndexChunksCleanup:
    def test_reindex_cleans_chunk_embeddings_and_vec_keys(self, tmp_path: Path):
        db_path = tmp_path / "memory.db"
        conn = _create_full_schema_db(db_path)
        try:
            _insert_memory(conn, "note-a", "Alpha content")
            _insert_memory(conn, "note-b", "Beta content")

            _qw5_index_chunks_for(conn, "note-a", "Old alpha text. " * 20)
            _qw5_index_chunks_for(conn, "note-b", "Keep beta text. " * 20)
            cid_a = conn.execute(
                "SELECT id FROM memory_chunks WHERE parent_id = 'note-a'"
            ).fetchone()[0]
            cid_b = conn.execute(
                "SELECT id FROM memory_chunks WHERE parent_id = 'note-b'"
            ).fetchone()[0]

            vec = np.ones(8, dtype=np.float32)
            _insert_chunk_vec_row(conn, 101, cid_a, "note-a", "Old alpha text.", vec)
            # Also add a stale row whose chunk_id no longer matches memory_chunks
            _insert_chunk_vec_row(conn, 102, 99999, "note-a", "Stale orphan text.", vec)
            _insert_chunk_vec_row(conn, 201, cid_b, "note-b", "Keep beta text.", vec)
            conn.commit()

            # Re-index note-a: must wipe both cid_a and stale 99999, preserve note-b.
            _qw5_index_chunks_for(conn, "note-a", "Brand new alpha text.")
            conn.commit()

            assert conn.execute(
                "SELECT COUNT(*) FROM memory_chunk_embeddings WHERE parent_id = 'note-a'"
            ).fetchone()[0] == 0
            assert conn.execute(
                "SELECT COUNT(*) FROM memory_chunk_vec_keys WHERE parent_id = 'note-a'"
            ).fetchone()[0] == 0
            assert conn.execute(
                "SELECT chunk_id FROM memory_chunk_embeddings"
            ).fetchall() == [(cid_b,)]
            assert conn.execute(
                "SELECT chunk_id FROM memory_chunk_vec_keys"
            ).fetchall() == [(cid_b,)]

            # Zero orphans remain in either table.
            assert conn.execute(
                "SELECT COUNT(*) FROM memory_chunk_embeddings "
                "WHERE chunk_id NOT IN (SELECT id FROM memory_chunks)"
            ).fetchone()[0] == 0
            assert conn.execute(
                "SELECT COUNT(*) FROM memory_chunk_vec_keys "
                "WHERE chunk_id NOT IN (SELECT id FROM memory_chunks)"
            ).fetchone()[0] == 0
        finally:
            conn.close()

    def test_reindex_graceful_on_minimal_schema(self, tmp_path: Path):
        db_path = tmp_path / "minimal.db"
        conn = sqlite3.connect(str(db_path))
        try:
            _qw5_ensure_schema(conn)
            n1 = _qw5_index_chunks_for(conn, "m1", "First version.")
            n2 = _qw5_index_chunks_for(conn, "m1", "Second version.")
            conn.commit()
            assert n1 == 1 and n2 == 1
            rows = conn.execute(
                "SELECT content FROM memory_chunks WHERE parent_id = 'm1'"
            ).fetchall()
            assert rows == [("Second version.",)]
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# 2. save.cleanup.remove_chunks_and_embeddings_for_note
# ---------------------------------------------------------------------------


class TestRemoveChunksAndEmbeddingsCleanup:
    def test_cleans_chunk_vec_keys_and_chunk_embeddings_fk_safe(self, tmp_path: Path):
        db_path = tmp_path / "memory.db"
        conn = _create_full_schema_db(db_path)
        try:
            _insert_memory(conn, "n1", "Note one")
            _insert_memory(conn, "n2", "Note two")
            _qw5_index_chunks_for(conn, "n1", "Chunk one")
            _qw5_index_chunks_for(conn, "n2", "Chunk two")
            cid1 = conn.execute(
                "SELECT id FROM memory_chunks WHERE parent_id = 'n1'"
            ).fetchone()[0]
            cid2 = conn.execute(
                "SELECT id FROM memory_chunks WHERE parent_id = 'n2'"
            ).fetchone()[0]

            vec = np.ones(8, dtype=np.float32)
            _insert_chunk_vec_row(conn, 1, cid1, "n1", "Chunk one", vec)
            # Stale chunk_id belonging to n1
            _insert_chunk_vec_row(conn, 2, 88888, "n1", "Stale chunk", vec)
            _insert_chunk_vec_row(conn, 3, cid2, "n2", "Chunk two", vec)

            now = time.time()
            for mid, key in (("n1", 11), ("n2", 22)):
                conn.execute(
                    "INSERT INTO memory_embeddings "
                    "(memory_id, content_hash, embedding, model_revision, dim, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (mid, _content_hash(mid), vec.tobytes(), MODEL_REVISION, 8, now),
                )
                conn.execute(
                    "INSERT INTO memory_vec_keys (key, memory_id) VALUES (?, ?)",
                    (key, mid),
                )
            conn.commit()

            counts = remove_chunks_and_embeddings_for_note(conn, "n1")
            conn.commit()

            assert counts["memory_chunk_vec_keys"] == 2
            assert counts["memory_chunk_embeddings"] == 2
            assert counts["memory_chunks"] == 1
            assert counts["memory_embeddings"] == 1
            assert counts["memory_vec_keys"] == 1

            # n2 remains completely intact.
            assert conn.execute(
                "SELECT chunk_id FROM memory_chunk_embeddings"
            ).fetchall() == [(cid2,)]
            assert conn.execute(
                "SELECT chunk_id FROM memory_chunk_vec_keys"
            ).fetchall() == [(cid2,)]
            assert conn.execute(
                "SELECT memory_id FROM memory_embeddings"
            ).fetchall() == [("n2",)]
        finally:
            conn.close()

    def test_respects_tenant_scope_when_chunk_emb_lacks_tenant_id(self, tmp_path: Path):
        db_path = tmp_path / "memory.db"
        conn = _create_full_schema_db(db_path)
        try:
            _insert_memory(conn, "shared-id", "Body", tenant_id="ami")
            conn.execute(
                "INSERT INTO memory_chunks (parent_id, chunk_idx, start_offset, end_offset, content, tenant_id) "
                "VALUES (?, 0, 0, 5, 'ami-c', 'ami')",
                ("shared-id",),
            )
            ami_cid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            conn.execute(
                "INSERT INTO memory_chunks (parent_id, chunk_idx, start_offset, end_offset, content, tenant_id) "
                "VALUES (?, 1, 0, 5, 'def-c', 'default')",
                ("shared-id",),
            )
            def_cid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

            vec = np.ones(4, dtype=np.float32)
            _insert_chunk_vec_row(conn, 1, ami_cid, "shared-id", "ami-c", vec)
            _insert_chunk_vec_row(conn, 2, def_cid, "shared-id", "def-c", vec)
            conn.commit()

            counts = remove_chunks_and_embeddings_for_note(
                conn, "shared-id", tenant_id="ami"
            )
            conn.commit()

            assert counts["memory_chunk_vec_keys"] == 1
            assert counts["memory_chunk_embeddings"] == 1
            assert counts["memory_chunks"] == 1
            assert conn.execute(
                "SELECT chunk_id FROM memory_chunk_embeddings"
            ).fetchall() == [(def_cid,)]
            assert conn.execute(
                "SELECT chunk_id FROM memory_chunk_vec_keys"
            ).fetchall() == [(def_cid,)]
        finally:
            conn.close()

    def test_graceful_when_optional_tables_missing(self, tmp_path: Path):
        db_path = tmp_path / "minimal.db"
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                "CREATE TABLE memory_chunks (id INTEGER PRIMARY KEY, parent_id TEXT, content TEXT)"
            )
            conn.execute(
                "INSERT INTO memory_chunks (parent_id, content) VALUES ('n1', 'hello')"
            )
            conn.commit()

            counts = remove_chunks_and_embeddings_for_note(conn, "n1")
            assert counts == {"memory_chunks": 1}
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# 3. rebuild_vec_index
# ---------------------------------------------------------------------------


class TestRebuildVecIndexHygiene:
    def test_preserves_tenant_id_and_repairs_dim_and_mock_revision(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        db_path = tmp_path / "memory.db"
        conn = _create_full_schema_db(db_path)
        encoder = _FakeRealEncoder(dim=256, model_revision=MODEL_REVISION)
        monkeypatch.setattr(rvi, "get_embedding_search", lambda: _FakeSearchService(encoder))
        monkeypatch.setattr(rvi, "_ensure_schema", lambda _conn: None)

        try:
            _insert_memory(conn, "ami-1", "AMI tenant memory", tenant_id="ami")
            _insert_memory(conn, "def-1", "Default tenant memory", tenant_id="default")
            _insert_memory(conn, "null-1", "Null tenant memory", tenant_id=None)
            _insert_memory(conn, "valid-1", "Already valid 256-dim memory", tenant_id="ami")

            now = time.time()
            # Corrupted 128-dim mock vector on ami-1
            mock_128 = np.full(128, 0.25, dtype=np.float32)
            conn.execute(
                "INSERT INTO memory_embeddings "
                "(memory_id, content_hash, embedding, model_revision, dim, updated_at, tenant_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    "ami-1",
                    _content_hash(_cache_text("AMI tenant memory")),
                    mock_128.tobytes(),
                    MOCK_MODEL_REVISION,
                    128,
                    now,
                    "default",
                ),
            )
            # Wrong-revision 256-dim vector on def-1
            stale_256 = np.full(256, 0.5, dtype=np.float32)
            conn.execute(
                "INSERT INTO memory_embeddings "
                "(memory_id, content_hash, embedding, model_revision, dim, updated_at, tenant_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    "def-1",
                    _content_hash(_cache_text("Default tenant memory")),
                    stale_256.tobytes(),
                    "mock-256d",
                    256,
                    now,
                    "default",
                ),
            )
            # Valid cached 256-dim vector on valid-1 — must remain a cache hit untouched
            valid_vec = encoder.encode([_cache_text("Already valid 256-dim memory")])[0]
            encoder.encoded_texts.clear()
            conn.execute(
                "INSERT INTO memory_embeddings "
                "(memory_id, content_hash, embedding, model_revision, dim, updated_at, tenant_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    "valid-1",
                    _content_hash(_cache_text("Already valid 256-dim memory")),
                    valid_vec.tobytes(),
                    MODEL_REVISION,
                    256,
                    now - 100.0,
                    "ami",
                ),
            )
            conn.commit()
        finally:
            conn.close()

        stats = rvi.rebuild_vec_index(db_path)
        assert stats["n_indexed"] == 4
        assert stats["dim"] == 256
        assert stats["n_cache_hits"] == 1
        assert stats["n_cache_misses"] == 3
        assert stats["n_embeddings_written"] == 3
        assert len(encoder.encoded_texts) == 3

        conn = sqlite3.connect(str(db_path))
        try:
            vec_keys = dict(
                conn.execute("SELECT memory_id, tenant_id FROM memory_vec_keys").fetchall()
            )
            assert vec_keys == {
                "ami-1": "ami",
                "def-1": "default",
                "null-1": "default",
                "valid-1": "ami",
            }

            emb_rows = {
                mid: (ch, len(blob), rev, dim, tid)
                for mid, ch, blob, rev, dim, tid in conn.execute(
                    "SELECT memory_id, content_hash, embedding, model_revision, dim, tenant_id "
                    "FROM memory_embeddings"
                ).fetchall()
            }
            assert set(emb_rows.keys()) == {"ami-1", "def-1", "null-1", "valid-1"}
            for mid, expected_tid, expected_text in (
                ("ami-1", "ami", "AMI tenant memory"),
                ("def-1", "default", "Default tenant memory"),
                ("null-1", "default", "Null tenant memory"),
                ("valid-1", "ami", "Already valid 256-dim memory"),
            ):
                ch, blob_len, rev, dim, tid = emb_rows[mid]
                assert ch == _content_hash(_cache_text(expected_text))
                assert blob_len == 256 * 4
                assert rev == MODEL_REVISION
                assert dim == 256
                assert tid == expected_tid

            # valid-1 row was not rewritten (preserved earlier updated_at)
            valid_updated = conn.execute(
                "SELECT updated_at FROM memory_embeddings WHERE memory_id = 'valid-1'"
            ).fetchone()[0]
            assert valid_updated == pytest.approx(now - 100.0)
        finally:
            conn.close()

    def test_composite_pk_replaces_stale_hash_row(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        db_path = tmp_path / "memory.db"
        conn = sqlite3.connect(str(db_path))
        conn.executescript(
            """
            CREATE TABLE memories (
                id TEXT PRIMARY KEY,
                content TEXT NOT NULL,
                deleted_at TEXT,
                tenant_id TEXT DEFAULT 'default'
            );
            CREATE TABLE memory_embeddings (
                memory_id TEXT NOT NULL,
                content_hash TEXT NOT NULL,
                embedding BLOB,
                model_revision TEXT NOT NULL,
                dim INTEGER NOT NULL,
                updated_at REAL NOT NULL,
                tenant_id TEXT NOT NULL DEFAULT 'default',
                PRIMARY KEY (memory_id, content_hash)
            );
            CREATE TABLE memory_vec_idx (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                n_vectors INTEGER, dim INTEGER, metric TEXT, quantization TEXT,
                connectivity INTEGER, expansion_add INTEGER, expansion_search INTEGER,
                built_at REAL, index_blob BLOB, key_count INTEGER, model_id TEXT
            );
            CREATE TABLE memory_vec_keys (
                key INTEGER PRIMARY KEY,
                memory_id TEXT NOT NULL UNIQUE,
                tenant_id TEXT NOT NULL DEFAULT 'default'
            );
            """
        )
        conn.execute(
            "INSERT INTO memories (id, content, tenant_id) VALUES ('m1', 'Updated body', 'ami')"
        )
        conn.execute(
            "INSERT INTO memory_embeddings "
            "(memory_id, content_hash, embedding, model_revision, dim, updated_at, tenant_id) "
            "VALUES ('m1', 'old-hash', ?, 'mock-128d', 128, 1.0, 'default')",
            (np.zeros(128, dtype=np.float32).tobytes(),),
        )
        conn.commit()
        conn.close()

        encoder = _FakeRealEncoder(dim=256)
        monkeypatch.setattr(rvi, "get_embedding_search", lambda: _FakeSearchService(encoder))
        monkeypatch.setattr(rvi, "_ensure_schema", lambda _conn: None)

        rvi.rebuild_vec_index(db_path)

        conn = sqlite3.connect(str(db_path))
        try:
            rows = conn.execute(
                "SELECT content_hash, dim, model_revision, tenant_id FROM memory_embeddings WHERE memory_id = 'm1'"
            ).fetchall()
            assert rows == [
                (_content_hash(_cache_text("Updated body")), 256, MODEL_REVISION, "ami")
            ]
        finally:
            conn.close()

    def test_mock_model_refused_without_flag_and_write_guarded_when_non_temp(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        db_path = tmp_path / "memory.db"
        conn = _create_full_schema_db(db_path)
        _insert_memory(conn, "m1", "Mock guard note", tenant_id="ami")
        conn.commit()
        conn.close()

        mock_model = _MockEmbeddingModel(dim=128)
        monkeypatch.setattr(rvi, "get_embedding_search", lambda: _FakeSearchService(mock_model))
        monkeypatch.setattr(rvi, "_ensure_schema", lambda _conn: None)

        with pytest.raises(RuntimeError, match="mock embedding model"):
            rvi.rebuild_vec_index(db_path, allow_mock=False)

        # Simulate non-temp DB so W1 mock write guard blocks entire rebuild
        monkeypatch.setattr(rvi, "_can_write_model_embeddings", lambda _conn, _m: False)
        stats = rvi.rebuild_vec_index(db_path, allow_mock=True)
        assert stats["status"] == "blocked_mock_write"
        assert stats["n_indexed"] == 0
        assert stats["n_embeddings_written"] == 0

        conn = sqlite3.connect(str(db_path))
        try:
            assert conn.execute("SELECT COUNT(*) FROM memory_embeddings").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM memory_vec_keys").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM memory_vec_idx").fetchone()[0] == 0
        finally:
            conn.close()

    def test_legacy_schema_without_tenant_columns(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        db_path = tmp_path / "legacy.db"
        conn = sqlite3.connect(str(db_path))
        conn.executescript(
            """
            CREATE TABLE memories (
                id TEXT PRIMARY KEY,
                content TEXT NOT NULL,
                deleted_at TEXT
            );
            CREATE TABLE memory_embeddings (
                memory_id TEXT PRIMARY KEY,
                content_hash TEXT NOT NULL,
                embedding BLOB NOT NULL
            );
            CREATE TABLE memory_vec_idx (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                n_vectors INTEGER, dim INTEGER, metric TEXT, quantization TEXT,
                connectivity INTEGER, expansion_add INTEGER, expansion_search INTEGER,
                built_at REAL, index_blob BLOB, key_count INTEGER, model_id TEXT
            );
            CREATE TABLE memory_vec_keys (
                key INTEGER PRIMARY KEY,
                memory_id TEXT NOT NULL UNIQUE
            );
            """
        )
        conn.execute("INSERT INTO memories (id, content) VALUES ('leg-1', 'Legacy content')")
        conn.commit()
        conn.close()

        encoder = _FakeRealEncoder(dim=256)
        monkeypatch.setattr(rvi, "get_embedding_search", lambda: _FakeSearchService(encoder))
        monkeypatch.setattr(rvi, "_ensure_schema", lambda _conn: None)

        stats = rvi.rebuild_vec_index(db_path)
        assert stats["n_indexed"] == 1
        conn = sqlite3.connect(str(db_path))
        try:
            assert conn.execute("SELECT memory_id FROM memory_vec_keys").fetchall() == [
                ("leg-1",)
            ]
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# 4. rebuild_chunk_vec_index
# ---------------------------------------------------------------------------


class TestRebuildChunkVecIndexHygiene:
    def test_prunes_orphans_repairs_dim_and_persists_tenant_id(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        db_path = tmp_path / "memory.db"
        conn = _create_full_schema_db(db_path, include_chunk_vec_tenant=True)
        encoder = _FakeRealEncoder(dim=256, model_revision=MODEL_REVISION)
        monkeypatch.setattr(rvi, "get_embedding_search", lambda: _FakeSearchService(encoder))
        monkeypatch.setattr(rvi, "_ensure_schema", lambda _conn: None)

        try:
            _insert_memory(conn, "ami-note", "AMI parent note", tenant_id="ami")
            _insert_memory(conn, "def-note", "Default parent note", tenant_id="default")
            # Insert chunk rows whose own tenant_id defaulted to 'default' to
            # verify rebuild inherits memories.tenant_id ('ami').
            conn.execute(
                "INSERT INTO memory_chunks (parent_id, chunk_idx, start_offset, end_offset, content, tenant_id) "
                "VALUES ('ami-note', 0, 0, 15, 'Bad 128d chunk', 'default')"
            )
            cid_bad = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            conn.execute(
                "INSERT INTO memory_chunks (parent_id, chunk_idx, start_offset, end_offset, content, tenant_id) "
                "VALUES ('def-note', 0, 0, 16, 'Valid 256d chunk', 'default')"
            )
            cid_ok = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

            # Orphan chunk embedding & vec key (chunk_id=77777 does not exist in memory_chunks)
            _insert_chunk_vec_row(
                conn, 9001, 77777, "ami-note", "Ghost chunk", np.ones(128, dtype=np.float32), MOCK_MODEL_REVISION
            )
            # Corrupted 128-dim mock chunk embedding
            _insert_chunk_vec_row(
                conn, 9002, cid_bad, "ami-note", "Bad 128d chunk", np.ones(128, dtype=np.float32), MOCK_MODEL_REVISION
            )
            # Valid 256-dim cached chunk embedding
            valid_vec = encoder.encode([_chunk_cache_text("Valid 256d chunk")])[0]
            encoder.encoded_texts.clear()
            _insert_chunk_vec_row(
                conn, 9003, cid_ok, "def-note", "Valid 256d chunk", valid_vec, MODEL_REVISION
            )
            conn.commit()
        finally:
            conn.close()

        stats = rvi.rebuild_chunk_vec_index(db_path)
        assert stats["n_chunks"] == 2
        assert stats["n_indexed"] == 2
        assert stats["n_orphan_vec_keys_pruned"] == 1
        assert stats["n_orphan_embeddings_pruned"] == 1
        assert stats["n_cache_hits"] == 1
        assert stats["n_cache_misses"] == 1
        assert stats["n_embeddings_written"] == 1

        conn = sqlite3.connect(str(db_path))
        try:
            emb_rows = {
                cid: (len(blob), rev, dim)
                for cid, blob, rev, dim in conn.execute(
                    "SELECT chunk_id, embedding, model_revision, dim FROM memory_chunk_embeddings"
                ).fetchall()
            }
            assert set(emb_rows.keys()) == {cid_bad, cid_ok}
            assert emb_rows[cid_bad] == (256 * 4, MODEL_REVISION, 256)
            assert emb_rows[cid_ok] == (256 * 4, MODEL_REVISION, 256)

            key_rows = {
                cid: (pid, tid)
                for cid, pid, tid in conn.execute(
                    "SELECT chunk_id, parent_id, tenant_id FROM memory_chunk_vec_keys"
                ).fetchall()
            }
            assert key_rows == {
                cid_bad: ("ami-note", "ami"),
                cid_ok: ("def-note", "default"),
            }
        finally:
            conn.close()

    def test_prunes_orphans_even_when_no_chunks_exist(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        db_path = tmp_path / "empty_chunks.db"
        conn = _create_full_schema_db(db_path)
        _insert_memory(conn, "p1", "Parent")
        _insert_chunk_vec_row(
            conn, 55, 12345, "p1", "Orphan only", np.ones(128, dtype=np.float32), MOCK_MODEL_REVISION
        )
        conn.commit()
        conn.close()

        encoder = _FakeRealEncoder(dim=256)
        monkeypatch.setattr(rvi, "get_embedding_search", lambda: _FakeSearchService(encoder))
        monkeypatch.setattr(rvi, "_ensure_schema", lambda _conn: None)

        stats = rvi.rebuild_chunk_vec_index(db_path)
        assert stats["n_chunks"] == 0
        assert stats["n_orphan_vec_keys_pruned"] == 1
        assert stats["n_orphan_embeddings_pruned"] == 1

        conn = sqlite3.connect(str(db_path))
        try:
            assert conn.execute("SELECT COUNT(*) FROM memory_chunk_vec_keys").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM memory_chunk_embeddings").fetchone()[0] == 0
        finally:
            conn.close()

    def test_mock_chunk_write_tags_mock_revision_never_real(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        db_path = tmp_path / "mock_chunks.db"
        conn = _create_full_schema_db(db_path)
        _insert_memory(conn, "p1", "Parent")
        conn.execute(
            "INSERT INTO memory_chunks (parent_id, chunk_idx, start_offset, end_offset, content) "
            "VALUES ('p1', 0, 0, 10, 'Hello text')"
        )
        cid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.commit()
        conn.close()

        mock_model = _MockEmbeddingModel(dim=128)
        monkeypatch.setattr(rvi, "get_embedding_search", lambda: _FakeSearchService(mock_model))
        monkeypatch.setattr(rvi, "_ensure_schema", lambda _conn: None)

        with pytest.raises(RuntimeError, match="mock embedding model"):
            rvi.rebuild_chunk_vec_index(db_path, allow_mock=False)

        stats = rvi.rebuild_chunk_vec_index(db_path, allow_mock=True)
        assert stats["n_embeddings_written"] == 1

        conn = sqlite3.connect(str(db_path))
        try:
            row = conn.execute(
                "SELECT model_revision, dim, length(embedding) FROM memory_chunk_embeddings WHERE chunk_id = ?",
                (cid,),
            ).fetchone()
            assert row == (MOCK_MODEL_REVISION, 128, 128 * 4)
        finally:
            conn.close()

    def test_rebuild_chunk_vec_index_blocks_mock_without_touching_tables(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        db_path = tmp_path / "blocked_chunks.db"
        conn = _create_full_schema_db(db_path)
        _insert_memory(conn, "p1", "Parent")
        conn.execute(
            "INSERT INTO memory_chunks (id, parent_id, chunk_idx, start_offset, end_offset, content) "
            "VALUES (10, 'p1', 0, 0, 10, 'Hello text')"
        )
        real_vec = np.ones(8, dtype=np.float32)
        _insert_chunk_vec_row(conn, 55, 10, "p1", "Hello text", real_vec)
        conn.execute(
            "INSERT INTO memory_chunk_vec_idx "
            "(id, n_vectors, dim, metric, quantization, connectivity, expansion_add, expansion_search, built_at, index_blob, key_count) "
            "VALUES (1, 1, 8, 'cos', 'f16', 16, 128, 64, 1.0, X'01', 1)"
        )
        conn.commit()
        conn.close()

        mock_model = _MockEmbeddingModel(dim=128)
        monkeypatch.setattr(rvi, "get_embedding_search", lambda: _FakeSearchService(mock_model))
        monkeypatch.setattr(rvi, "_ensure_schema", lambda _conn: None)
        monkeypatch.setattr(rvi, "_can_write_model_embeddings", lambda _conn, _m: False)

        stats = rvi.rebuild_chunk_vec_index(db_path, allow_mock=True)
        assert stats["status"] == "blocked_mock_write"
        assert stats["n_indexed"] == 0
        assert stats["n_embeddings_written"] == 0

        conn = sqlite3.connect(str(db_path))
        try:
            assert conn.execute("SELECT dim FROM memory_chunk_embeddings WHERE chunk_id = 10").fetchone() == (8,)
            assert conn.execute("SELECT key FROM memory_chunk_vec_keys WHERE chunk_id = 10").fetchone() == (55,)
            assert conn.execute("SELECT dim FROM memory_chunk_vec_idx WHERE id = 1").fetchone() == (8,)
        finally:
            conn.close()

    def test_rebuild_chunk_vec_index_atomic_rollback_on_writeback_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        db_path = tmp_path / "atomic_chunks.db"
        conn = _create_full_schema_db(db_path)
        _insert_memory(conn, "p1", "Parent")
        conn.execute(
            "INSERT INTO memory_chunks (id, parent_id, chunk_idx, start_offset, end_offset, content) "
            "VALUES (10, 'p1', 0, 0, 10, 'Keep me'), "
            "(11, 'p1', 1, 10, 20, 'Trigger fail')"
        )
        real_vec = np.ones(8, dtype=np.float32)
        _insert_chunk_vec_row(conn, 55, 10, "p1", "Keep me", real_vec)
        conn.execute(
            "INSERT INTO memory_chunk_vec_idx "
            "(id, n_vectors, dim, metric, quantization, connectivity, expansion_add, expansion_search, built_at, index_blob, key_count) "
            "VALUES (1, 1, 8, 'cos', 'f16', 16, 128, 64, 1.0, X'01', 1)"
        )
        conn.execute(
            """
            CREATE TRIGGER abort_chunk_emb_11
            BEFORE INSERT ON memory_chunk_embeddings
            WHEN NEW.chunk_id = 11
            BEGIN
                SELECT RAISE(ABORT, 'simulated chunk writeback failure');
            END;
            """
        )
        conn.commit()
        conn.close()

        encoder = _FakeRealEncoder(dim=8, model_revision=MODEL_REVISION)
        monkeypatch.setattr(rvi, "get_embedding_search", lambda: _FakeSearchService(encoder))
        monkeypatch.setattr(rvi, "_ensure_schema", lambda _conn: None)

        with pytest.raises(sqlite3.IntegrityError, match="simulated chunk writeback failure"):
            rvi.rebuild_chunk_vec_index(db_path)

        conn = sqlite3.connect(str(db_path))
        try:
            # Atomic rollback preserves original vec key, vec idx, and embedding
            assert conn.execute("SELECT key, chunk_id FROM memory_chunk_vec_keys").fetchall() == [(55, 10)]
            assert conn.execute("SELECT n_vectors, dim FROM memory_chunk_vec_idx WHERE id = 1").fetchone() == (1, 8)
            assert conn.execute("SELECT chunk_id FROM memory_chunk_embeddings").fetchall() == [(10,)]
        finally:
            conn.close()

    def test_rebuild_chunk_vec_index_skips_deleted_and_missing_parents(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        db_path = tmp_path / "skip_deleted.db"
        conn = _create_full_schema_db(db_path)
        _insert_memory(conn, "live", "Active parent")
        _insert_memory(conn, "gone", "Soft-deleted parent")
        conn.execute("UPDATE memories SET deleted_at = '2026-12-26T01:00:00Z' WHERE id = 'gone'")
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute(
            "INSERT INTO memory_chunks (id, parent_id, chunk_idx, start_offset, end_offset, content) "
            "VALUES (1, 'live', 0, 0, 10, 'Live chunk'), "
            "(2, 'gone', 0, 0, 10, 'Deleted parent chunk'), "
            "(3, 'missing_parent', 0, 0, 10, 'Missing parent chunk')"
        )
        conn.commit()
        conn.close()

        encoder = _FakeRealEncoder(dim=8, model_revision=MODEL_REVISION)
        monkeypatch.setattr(rvi, "get_embedding_search", lambda: _FakeSearchService(encoder))
        monkeypatch.setattr(rvi, "_ensure_schema", lambda _conn: None)

        stats = rvi.rebuild_chunk_vec_index(db_path)
        assert stats["n_indexed"] == 1

        conn = sqlite3.connect(str(db_path))
        try:
            assert conn.execute("SELECT chunk_id FROM memory_chunk_vec_keys").fetchall() == [(1,)]
            assert conn.execute("SELECT chunk_id FROM memory_chunk_embeddings").fetchall() == [(1,)]
        finally:
            conn.close()


class TestWave2R1AdditionalHygiene:
    def test_qw5_index_chunks_for_preserves_tenant_and_isolates_other_tenants(self, tmp_path: Path):
        db_path = tmp_path / "tenant_chunks.db"
        conn = _create_full_schema_db(db_path, include_chunk_emb_tenant=True, include_chunk_vec_tenant=True)
        try:
            _insert_memory(conn, "shared-note", "Tenant content", tenant_id="ami")
            n_ami = _qw5_index_chunks_for(conn, "shared-note", "AMI initial text.", tenant_id="ami")
            n_def = _qw5_index_chunks_for(conn, "shared-note", "Default initial text.", tenant_id="default")
            assert n_ami == 1 and n_def == 1

            ami_rows = conn.execute(
                "SELECT id, tenant_id, content FROM memory_chunks WHERE parent_id = 'shared-note' ORDER BY tenant_id"
            ).fetchall()
            assert [r[1] for r in ami_rows] == ["ami", "default"]
            ami_cid, def_cid = ami_rows[0][0], ami_rows[1][0]

            vec = np.ones(4, dtype=np.float32)
            now = time.time()
            for cid, tid, key in ((ami_cid, "ami", 1), (def_cid, "default", 2)):
                conn.execute(
                    "INSERT INTO memory_chunk_embeddings "
                    "(chunk_id, parent_id, content_hash, embedding, model_revision, dim, updated_at, tenant_id) "
                    "VALUES (?, 'shared-note', 'h', ?, ?, 4, ?, ?)",
                    (cid, vec.tobytes(), MODEL_REVISION, now, tid),
                )
                conn.execute(
                    "INSERT INTO memory_chunk_vec_keys (key, chunk_id, parent_id, tenant_id) "
                    "VALUES (?, ?, 'shared-note', ?)",
                    (key, cid, tid),
                )
            conn.commit()

            # Re-index only 'ami' tenant
            _qw5_index_chunks_for(conn, "shared-note", "AMI replaced text.", tenant_id="ami")
            conn.commit()

            rows = conn.execute(
                "SELECT tenant_id, content FROM memory_chunks WHERE parent_id = 'shared-note' ORDER BY tenant_id"
            ).fetchall()
            assert rows == [("ami", "AMI replaced text."), ("default", "Default initial text.")]
            assert conn.execute("SELECT chunk_id, tenant_id FROM memory_chunk_embeddings").fetchall() == [
                (def_cid, "default")
            ]
            assert conn.execute("SELECT chunk_id, tenant_id FROM memory_chunk_vec_keys").fetchall() == [
                (def_cid, "default")
            ]
        finally:
            conn.close()

    def test_remove_chunks_handles_null_tenant_id(self, tmp_path: Path):
        db_path = tmp_path / "null_tenant.db"
        conn = sqlite3.connect(str(db_path))
        try:
            conn.executescript(
                """
                CREATE TABLE memory_chunks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    parent_id TEXT NOT NULL,
                    content TEXT NOT NULL,
                    tenant_id TEXT
                );
                CREATE TABLE memory_chunk_embeddings (
                    chunk_id INTEGER PRIMARY KEY,
                    parent_id TEXT NOT NULL
                );
                """
            )
            conn.execute(
                "INSERT INTO memory_chunks (parent_id, content, tenant_id) VALUES ('n1', 'null-t', NULL)"
            )
            null_cid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            conn.execute(
                "INSERT INTO memory_chunks (parent_id, content, tenant_id) VALUES ('n1', 'ami-t', 'ami')"
            )
            ami_cid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            conn.execute(
                "INSERT INTO memory_chunk_embeddings (chunk_id, parent_id) VALUES (?, 'n1'), (?, 'n1')",
                (null_cid, ami_cid),
            )
            conn.commit()

            remove_chunks_and_embeddings_for_note(conn, "n1", tenant_id="ami")
            conn.commit()
            assert conn.execute("SELECT chunk_id FROM memory_chunk_embeddings").fetchall() == [(null_cid,)]
        finally:
            conn.close()

    def test_rebuild_vec_index_preserves_contextual_embeddings(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        import infra.embedding_search as es_mod

        db_path = tmp_path / "contextual.db"
        conn = _create_full_schema_db(db_path)
        _insert_memory(conn, "lessons/ctx-1", "Contextual body text", tenant_id="default")
        conn.execute(
            "UPDATE memories SET tags = '[\"alpha\"]', source_file = 'lessons/ctx-1.md' WHERE id = 'lessons/ctx-1'"
        )
        monkeypatch.setattr(es_mod, "_CONTEXTUAL_ENABLED", True)
        ctx_text = es_mod._embed_text_with_context(
            "Contextual body text", "lessons", ["alpha"], "lessons/ctx-1.md"
        )
        assert ctx_text != _cache_text("Contextual body text")
        encoder = _FakeRealEncoder(dim=8, model_revision=MODEL_REVISION)
        ctx_vec = encoder.encode([ctx_text])[0]
        conn.execute(
            "INSERT INTO memory_embeddings "
            "(memory_id, content_hash, embedding, model_revision, dim, updated_at, tenant_id) "
            "VALUES (?, ?, ?, ?, 8, ?, 'default')",
            ("lessons/ctx-1", _content_hash(ctx_text), ctx_vec.tobytes(), MODEL_REVISION, time.time() - 50.0),
        )
        conn.commit()
        conn.close()

        encoder.encoded_texts.clear()
        monkeypatch.setattr(rvi, "get_embedding_search", lambda: _FakeSearchService(encoder))
        monkeypatch.setattr(rvi, "_ensure_schema", lambda _conn: None)

        stats = rvi.rebuild_vec_index(db_path)
        assert stats["n_cache_hits"] == 1
        assert stats["n_cache_misses"] == 0
        assert stats["n_embeddings_written"] == 0
        assert encoder.encoded_texts == []

    def test_rebuild_vec_index_legacy_missing_model_revision_col(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        db_path = tmp_path / "legacy_norev.db"
        conn = sqlite3.connect(str(db_path))
        conn.executescript(
            """
            CREATE TABLE memories (
                id TEXT PRIMARY KEY,
                content TEXT NOT NULL,
                deleted_at TEXT
            );
            CREATE TABLE memory_embeddings (
                memory_id TEXT PRIMARY KEY,
                content_hash TEXT NOT NULL,
                embedding BLOB NOT NULL
            );
            CREATE TABLE memory_vec_idx (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                n_vectors INTEGER, dim INTEGER, metric TEXT, quantization TEXT,
                connectivity INTEGER, expansion_add INTEGER, expansion_search INTEGER,
                built_at REAL, index_blob BLOB, key_count INTEGER, model_id TEXT
            );
            CREATE TABLE memory_vec_keys (
                key INTEGER PRIMARY KEY,
                memory_id TEXT NOT NULL UNIQUE
            );
            """
        )
        vec = np.ones(8, dtype=np.float32)
        conn.execute("INSERT INTO memories VALUES ('m1', 'Legacy note', NULL)")
        conn.execute(
            "INSERT INTO memory_embeddings VALUES ('m1', ?, ?)",
            (_content_hash(_cache_text("Legacy note")), vec.tobytes()),
        )
        conn.commit()
        conn.close()

        encoder = _FakeRealEncoder(dim=8, model_revision=MODEL_REVISION)
        monkeypatch.setattr(rvi, "get_embedding_search", lambda: _FakeSearchService(encoder))
        monkeypatch.setattr(rvi, "_ensure_schema", lambda _conn: None)

        stats = rvi.rebuild_vec_index(db_path)
        assert stats["n_cache_hits"] == 1
        assert stats["n_cache_misses"] == 0
        assert encoder.encoded_texts == []
