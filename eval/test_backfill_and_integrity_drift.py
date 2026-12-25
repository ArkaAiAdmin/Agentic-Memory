"""Tests for Wave 2 Lane 2C: backfill drift healing, integrity checks, and W1 R2 carry-over."""

from __future__ import annotations

import json
import sqlite3
import struct
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from eval._fixtures import bootstrap_temp_db_clean
from infra.memory_common import open_db


def _make_blob(dim: int, val: float = 0.25) -> bytes:
    return struct.pack(f"<{dim}f", *([val] * dim))


def _seed_md(root: Path, rel_path: str, content: str) -> None:
    p = root / rel_path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(f"---\nid: {rel_path[:-3]}\n---\n{content}", encoding="utf-8")


def _make_db(tmp_path: Path, name: str = "memory.db") -> Path:
    db_path = tmp_path / name
    bootstrap_temp_db_clean(db_path)
    return db_path


class _FakeModel:
    def __init__(self, dim: int = 8, is_mock: bool = False, revision: str = "real-v1"):
        self.dim = dim
        self.is_mock = is_mock
        self.model_revision = revision

    def encode(self, texts, **kwargs):
        out = []
        for idx, _t in enumerate(texts):
            v = np.full(self.dim, 0.1 + (idx * 0.01), dtype=np.float32)
            out.append(v)
        return np.vstack(out) if out else np.zeros((0, self.dim), dtype=np.float32)


class _FakeES:
    """Minimal embedding search stub that starts with model=None until _ensure_model()."""

    def __init__(self, dim: int = 8, is_mock: bool = False, revision: str = "real-v1"):
        self._dim = dim
        self._is_mock = is_mock
        self._revision = revision
        self.model = None
        self.np = None
        self.ensure_calls = 0
        self.batch_calls: list[tuple[str, list[str]]] = []

    def _ensure_model(self) -> bool:
        self.ensure_calls += 1
        if self.model is None:
            self.np = np
            self.model = _FakeModel(dim=self._dim, is_mock=self._is_mock, revision=self._revision)
        return True

    def _effective_model_revision(self) -> str:
        return self._revision

    def index_embeddings_batch(self, db, items, stale_days: int = 30, tenant_id: str = "default", **kwargs):
        self.batch_calls.append((tenant_id, [mid for mid, _ in items]))
        has_tenant = any(
            r[1] == "tenant_id" for r in db.execute("PRAGMA table_info(memory_embeddings)").fetchall()
        )
        for mid, _content in items:
            blob = _make_blob(self._dim, 0.5)
            if has_tenant:
                db.execute(
                    "INSERT OR REPLACE INTO memory_embeddings "
                    "(memory_id, content_hash, embedding, model_revision, dim, updated_at, tenant_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (mid, f"h-{mid}", blob, self._revision, self._dim, 1.0, tenant_id),
                )
            else:
                db.execute(
                    "INSERT OR REPLACE INTO memory_embeddings "
                    "(memory_id, content_hash, embedding, model_revision, dim, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (mid, f"h-{mid}", blob, self._revision, self._dim, 1.0),
                )
        return len(items)

    def index_chunk_embeddings_batch(self, db, chunks):
        for c in chunks:
            db.execute(
                "INSERT OR REPLACE INTO memory_chunk_embeddings "
                "(chunk_id, parent_id, content_hash, embedding, model_revision, dim, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    c["chunk_id"],
                    c["parent_id"],
                    f"ch-{c['chunk_id']}",
                    _make_blob(self._dim, 0.3),
                    self._revision,
                    self._dim,
                    1.0,
                ),
            )
        return len(chunks)


# ---------------------------------------------------------------------------
# 1. W1 R2 carry-over in save/pipeline.py
# ---------------------------------------------------------------------------


def test_save_pipeline_passes_tenant_id_and_sanitizes_auth_error(tmp_path, monkeypatch):
    from save import pipeline
    from infra.infrastructure import ErrorCode

    db_path = _make_db(tmp_path)
    monkeypatch.delenv("MEMORY_AUTH_FAIL_OPEN", raising=False)

    captured = {}

    def _deny(principal_id, action, resource, db_p, *, tenant_id=None):
        captured["principal_id"] = principal_id
        captured["action"] = action
        captured["resource"] = resource
        captured["tenant_id"] = tenant_id
        return False

    with patch("infra.authorizer.mcp_authorize", side_effect=_deny):
        res = pipeline.save_memory(
            content="hello world",
            category="lessons",
            title_slug="auth-tenant",
            tenant_id="ami",
            db_path=str(db_path),
        )
    assert captured["tenant_id"] == "ami"
    assert isinstance(res, str)
    assert f"[{ErrorCode.AUTHORIZATION_DENIED.value}]" in res

    def _boom(*args, **kwargs):
        raise RuntimeError("secret-internal-dsn-token-12345")

    with patch("infra.authorizer.mcp_authorize", side_effect=_boom):
        res2 = pipeline.save_memory(
            content="hello world",
            category="lessons",
            title_slug="auth-boom",
            tenant_id="ami",
            db_path=str(db_path),
        )
    assert isinstance(res2, str)
    assert f"[{ErrorCode.AUTHORIZATION_DENIED.value}]" in res2
    assert "secret-internal-dsn-token-12345" not in res2
    assert "Authorization system error." in res2


# ---------------------------------------------------------------------------
# 2. backfill/index_backfills.py
# ---------------------------------------------------------------------------


def test_backfill_embeddings_ensures_model_preserves_tenant_and_repairs_drift(tmp_path):
    from backfill.index_backfills import _backfill_embeddings

    db_path = _make_db(tmp_path)
    with open_db(db_path) as conn:
        conn.execute(
            "INSERT INTO memories (id, content, source_file, created_at, updated_at, observed_at, tenant_id) "
            "VALUES ('m_ami', 'alpha text', 'lessons/m_ami.md', '2026-01-01', '2026-01-01', '2026-01-01', 'ami'), "
            "('m_def', 'beta text', 'lessons/m_def.md', '2026-01-01', '2026-01-01', '2026-01-01', 'default'), "
            "('m_bad_dim', 'gamma text', 'lessons/m_bad_dim.md', '2026-01-01', '2026-01-01', '2026-01-01', 'ami'), "
            "('m_mock', 'delta text', 'lessons/m_mock.md', '2026-01-01', '2026-01-01', '2026-01-01', 'ami'), "
            "('m_ok', 'epsilon text', 'lessons/m_ok.md', '2026-01-01', '2026-01-01', '2026-01-01', 'ami')"
        )
        # Wrong dim blob (4 floats instead of 8)
        conn.execute(
            "INSERT INTO memory_embeddings (memory_id, content_hash, embedding, model_revision, dim, updated_at, tenant_id) "
            "VALUES ('m_bad_dim', 'h', ?, 'real-v1', 4, 1.0, 'ami')",
            (_make_blob(4),),
        )
        # Mock revision row
        conn.execute(
            "INSERT INTO memory_embeddings (memory_id, content_hash, embedding, model_revision, dim, updated_at, tenant_id) "
            "VALUES ('m_mock', 'h', ?, 'mock-128d', 8, 1.0, 'ami')",
            (_make_blob(8),),
        )
        # Healthy row should not be re-encoded
        conn.execute(
            "INSERT INTO memory_embeddings (memory_id, content_hash, embedding, model_revision, dim, updated_at, tenant_id) "
            "VALUES ('m_ok', 'h', ?, 'real-v1', 8, 1.0, 'ami')",
            (_make_blob(8),),
        )
        conn.commit()

        fake_es = _FakeES(dim=8, is_mock=False, revision="real-v1")
        assert fake_es.model is None
        with patch("infra.embedding_search.get_embedding_search", return_value=fake_es):
            written = _backfill_embeddings(conn, tenant_id=None)

        assert fake_es.ensure_calls >= 1
        assert written == 4
        rows = {
            r[0]: (r[1], r[2], r[3], r[4])
            for r in conn.execute(
                "SELECT memory_id, tenant_id, dim, length(embedding), model_revision FROM memory_embeddings"
            ).fetchall()
        }
        assert rows["m_ami"] == ("ami", 8, 32, "real-v1")
        assert rows["m_def"] == ("default", 8, 32, "real-v1")
        assert rows["m_bad_dim"] == ("ami", 8, 32, "real-v1")
        assert rows["m_mock"] == ("ami", 8, 32, "real-v1")
        assert rows["m_ok"] == ("ami", 8, 32, "real-v1")
        # Ensure m_ok was skipped
        reencoded = {mid for _t, mids in fake_es.batch_calls for mid in mids}
        assert "m_ok" not in reencoded


def test_backfill_chunks_incremental_preserves_tenant_id(tmp_path):
    from backfill.index_backfills import _backfill_chunks

    db_path = _make_db(tmp_path)
    with open_db(db_path) as conn:
        conn.execute(
            "INSERT INTO memories (id, content, source_file, created_at, updated_at, observed_at, tenant_id) "
            "VALUES ('c1', 'First existing memory content.', 'lessons/c1.md', '2026-01-01', '2026-01-01', '2026-01-01', 'default'), "
            "('c2', 'Second memory for ami tenant that needs chunking.', 'lessons/c2.md', '2026-01-01', '2026-01-01', '2026-01-01', 'ami')"
        )
        conn.execute(
            "INSERT INTO memory_chunks (parent_id, chunk_idx, start_offset, end_offset, content, tenant_id) "
            "VALUES ('c1', 0, 0, 30, 'First existing memory content.', 'default')"
        )
        conn.commit()

        processed = _backfill_chunks(conn, tenant_id=None)
        conn.commit()
        assert processed == 1
        c2_tenants = {
            r[0]
            for r in conn.execute(
                "SELECT tenant_id FROM memory_chunks WHERE parent_id = 'c2'"
            ).fetchall()
        }
        assert c2_tenants == {"ami"}


def test_backfill_chunk_embeddings_heals_missing_and_dim_mismatch(tmp_path):
    from backfill.index_backfills import _backfill_chunk_embeddings

    db_path = _make_db(tmp_path)
    with open_db(db_path) as conn:
        conn.execute(
            "INSERT INTO memories (id, content, source_file, created_at, updated_at, observed_at) "
            "VALUES ('m1', 'chunk host', 'lessons/m1.md', '2026-01-01', '2026-01-01', '2026-01-01')"
        )
        conn.execute(
            "INSERT INTO memory_chunks (id, parent_id, chunk_idx, start_offset, end_offset, content) "
            "VALUES (101, 'm1', 0, 0, 10, 'alpha chunk'), "
            "(102, 'm1', 1, 10, 20, 'beta chunk'), "
            "(103, 'm1', 2, 20, 30, 'gamma chunk')"
        )
        conn.execute(
            "INSERT INTO memory_chunk_embeddings (chunk_id, parent_id, content_hash, embedding, model_revision, dim, updated_at) "
            "VALUES (102, 'm1', 'ch', ?, 'real-v1', 4, 1.0), "
            "(103, 'm1', 'ch', ?, 'real-v1', 8, 1.0)",
            (_make_blob(4), _make_blob(8)),
        )
        conn.commit()

        fake_es = _FakeES(dim=8, is_mock=False, revision="real-v1")
        with patch("infra.embedding_search.get_embedding_search", return_value=fake_es):
            written = _backfill_chunk_embeddings(conn)

        assert written == 2
        rows = dict(
            conn.execute(
                "SELECT chunk_id, dim FROM memory_chunk_embeddings"
            ).fetchall()
        )
        assert rows == {101: 8, 102: 8, 103: 8}


def test_backfill_chunks_fts_heals_partial_drift(tmp_path):
    from backfill.index_backfills import _backfill_chunks_fts

    db_path = _make_db(tmp_path)
    with open_db(db_path) as conn:
        # Drop trigger temporarily to simulate historical partial FTS drift
        conn.execute("DROP TRIGGER IF EXISTS memory_chunks_ai")
        conn.execute(
            "INSERT INTO memories (id, content, source_file, created_at, updated_at, observed_at) "
            "VALUES ('p1', 'host note', 'lessons/p1.md', '2026-01-01', '2026-01-01', '2026-01-01')"
        )
        conn.execute(
            "INSERT INTO memory_chunks (id, parent_id, chunk_idx, start_offset, end_offset, content) "
            "VALUES (1, 'p1', 0, 0, 10, 'already indexed token'), "
            "(2, 'p1', 1, 10, 30, 'uniquedriftneedle token')"
        )
        conn.execute(
            "INSERT INTO memory_chunks_fts(rowid, content, parent_id, chunk_idx) "
            "VALUES (1, 'already indexed token', 'p1', 0)"
        )
        conn.commit()

        inserted = _backfill_chunks_fts(conn)
        conn.commit()
        assert inserted == 1
        hits = conn.execute(
            "SELECT rowid FROM memory_chunks_fts WHERE memory_chunks_fts MATCH 'uniquedriftneedle'"
        ).fetchall()
        assert [h[0] for h in hits] == [2]


def test_backfill_backlinks_heals_partial_drift_without_dupes(tmp_path):
    from backfill.index_backfills import _backfill_backlinks

    db_path = _make_db(tmp_path)
    with open_db(db_path) as conn:
        conn.execute(
            "INSERT INTO memories (id, content, source_file, created_at, updated_at, observed_at) "
            "VALUES ('a', 'links to [[b]]', 'a.md', '2026-01-01', '2026-01-01', '2026-01-01'), "
            "('b', 'links to [[c]]', 'b.md', '2026-01-01', '2026-01-01', '2026-01-01'), "
            "('c', 'target note', 'c.md', '2026-01-01', '2026-01-01', '2026-01-01')"
        )
        conn.execute("INSERT INTO backlinks (source_id, target_id) VALUES ('a', 'b')")
        conn.commit()

        added = _backfill_backlinks(conn)
        conn.commit()
        assert added == 1
        edges = conn.execute(
            "SELECT source_id, target_id FROM backlinks ORDER BY source_id, target_id"
        ).fetchall()
        assert edges == [("a", "b"), ("b", "c")]
        # Re-run is idempotent
        assert _backfill_backlinks(conn) == 0


def test_backfill_crdt_vectors_predicate_ignores_tier(tmp_path):
    from backfill.index_backfills import _backfill_crdt_vectors

    db_path = _make_db(tmp_path)
    with open_db(db_path) as conn:
        # Note with non-NULL tier but empty/NULL version_vector & clock 0 must be backfilled
        conn.execute(
            "INSERT INTO memories (id, content, source_file, created_at, updated_at, observed_at, tier, version_vector, logical_clock) "
            "VALUES ('n_empty', 'x', 'x.md', '2026-01-01', '2026-01-01', '2026-01-01', 'hot', '{}', 0), "
            "('n_null', 'y', 'y.md', '2026-01-01', '2026-01-01', '2026-01-01', 'warm', NULL, NULL), "
            "('n_set', 'z', 'z.md', '2026-01-01', '2026-01-01', '2026-01-01', NULL, '{\"a\":3}', 3)"
        )
        conn.commit()

        stats = _backfill_crdt_vectors(conn)
        conn.commit()
        assert stats["result"] == "completed"
        assert stats["backfilled"] == 2
        rows = dict(
            conn.execute(
                "SELECT id, logical_clock FROM memories"
            ).fetchall()
        )
        assert rows["n_empty"] == 1
        assert rows["n_null"] == 1
        assert rows["n_set"] == 3


# ---------------------------------------------------------------------------
# 3. health_check & backfill_incremental
# ---------------------------------------------------------------------------


def test_health_check_surfaces_all_drift_classes(tmp_path):
    from backfill.orchestrator import health_check

    db_path = _make_db(tmp_path)
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute(
            "INSERT INTO memories (id, content, source_file, created_at, updated_at, observed_at, tenant_id, tier) "
            "VALUES ('m1', 'first memory', 'lessons/m1.md', '2026-01-01', '2026-01-01', '2026-01-01', 'ami', 'hot'), "
            "('m2', 'second unchunked memory', 'lessons/m2.md', '2026-01-01', '2026-01-01', '2026-01-01', 'ami', NULL)"
        )
        conn.execute(
            "INSERT INTO memory_chunks (id, parent_id, chunk_idx, start_offset, end_offset, content) "
            "VALUES (10, 'm1', 0, 0, 12, 'first memory'), "
            "(11, 'm1', 1, 12, 24, 'second chunk')"
        )
        # Missing m2 embedding, m1 has dim mismatch + mock revision
        conn.execute(
            "INSERT INTO memory_embeddings (memory_id, content_hash, embedding, model_revision, dim, updated_at, tenant_id) "
            "VALUES ('m1', 'h', ?, 'mock-128d', 4, 1.0, 'ami')",
            (_make_blob(2),),
        )
        # Orphan chunk embedding (999) + live chunk 11 embedding missing vec key + missing chunk embedding for chunk 10
        conn.execute(
            "INSERT INTO memory_chunk_embeddings (chunk_id, parent_id, content_hash, embedding, model_revision, dim, updated_at) "
            "VALUES (11, 'm1', 'h', ?, 'real-v1', 4, 1.0), "
            "(999, 'ghost', 'h', ?, 'real-v1', 4, 1.0)",
            (_make_blob(4), _make_blob(2)),
        )
        # Vec key tenant mismatch ('default' vs 'ami')
        conn.execute(
            "INSERT INTO memory_vec_keys (key, memory_id, tenant_id) VALUES (1, 'm1', 'default')"
        )
        conn.commit()

    hc = health_check(db_path)
    assert hc["all_healthy"] is False
    drift = hc["drift"]
    assert drift["unchunked_memories"] == 1
    assert drift["null_tier_memories"] == 1
    assert drift["embeddings_missing"] == 1
    assert drift["embeddings_dim_mismatch"] == 1
    assert drift["embeddings_mock_revision"] == 1
    assert drift["chunk_embeddings_missing"] == 1
    assert drift["chunk_embeddings_orphan"] == 1
    assert drift["chunk_embeddings_dim_mismatch"] == 1
    assert drift["chunk_vec_keys_missing"] == 1
    assert drift["vec_key_tenant_mismatch"] == 1


def test_backfill_incremental_invokes_chunk_embeddings_before_vec_rebuild(tmp_path):
    from backfill import orchestrator

    db_path = _make_db(tmp_path)
    with open_db(db_path) as conn:
        conn.execute(
            "INSERT INTO memories (id, content, source_file, created_at, updated_at, observed_at, tenant_id) "
            "VALUES ('m1', 'first note', 'lessons/m1.md', '2026-01-01', '2026-01-01', '2026-01-01', 'ami'), "
            "('m2', 'second note', 'lessons/m2.md', '2026-01-01', '2026-01-01', '2026-01-01', 'ami')"
        )
        conn.execute(
            "INSERT INTO memory_chunks (id, parent_id, chunk_idx, start_offset, end_offset, content) "
            "VALUES (1, 'm1', 0, 0, 10, 'first note')"
        )
        conn.commit()

    call_order: list[str] = []

    def _rec(name, ret=None):
        def _fn(*args, **kwargs):
            call_order.append(name)
            return ret
        return _fn

    with (
        patch.object(orchestrator, "_backfill_chunks", side_effect=_rec("chunks")),
        patch.object(orchestrator, "_backfill_chunk_embeddings", side_effect=_rec("chunk_emb", 2)),
        patch.object(orchestrator, "_backfill_chunks_fts", side_effect=_rec("chunks_fts")),
        patch.object(orchestrator, "_backfill_embeddings", side_effect=_rec("emb", 2)),
        patch.object(orchestrator, "_backfill_backlinks", side_effect=_rec("backlinks")),
        patch.object(orchestrator, "_backfill_crdt_vectors", side_effect=_rec("crdt", {"result": "ok"})),
        patch.object(orchestrator, "_backfill_tiers", side_effect=_rec("tiers", {"result": "ok"})),
        patch.object(orchestrator, "_backfill_vec_index_raw", side_effect=_rec("vec")),
    ):
        res = orchestrator.backfill_incremental(db_path)

    assert res["result"] == "completed"
    assert "chunks" in call_order
    assert "chunk_emb" in call_order
    assert "vec" in call_order
    assert call_order.index("chunks") < call_order.index("chunk_emb") < call_order.index("vec")
    assert call_order.index("emb") < call_order.index("vec")


# ---------------------------------------------------------------------------
# 4. memory_integrity, repair_chunk_embedding_orphans & cli.py doctor
# ---------------------------------------------------------------------------


def test_check_index_integrity_surfaces_all_new_findings(tmp_path, monkeypatch):
    from memory_integrity import check_index_integrity, _check_config_toml_divergence

    db_path = _make_db(tmp_path)
    _seed_md(tmp_path, "lessons/m1.md", "hello")
    _seed_md(tmp_path, "lessons/m2.md", "world")

    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute(
            "INSERT INTO memories (id, content, source_file, created_at, updated_at, observed_at, tenant_id) "
            "VALUES ('m1', 'hello', 'lessons/m1.md', '2026-01-01', '2026-01-01', '2026-01-01', 'ami'), "
            "('m2', 'world', 'lessons/m2.md', '2026-01-01', '2026-01-01', '2026-01-01', 'default')"
        )
        # Isolated KG entity + isolated pair edge (also exercises parenthesization fix)
        conn.execute(
            "INSERT INTO kg_entities (id, name, entity_type) "
            "VALUES (1, 'iso_a', 'entity'), (2, 'iso_b', 'entity')"
        )
        conn.execute(
            "INSERT INTO kg_edges (source_id, target_id, relation) VALUES (1, 2, 'rel')"
        )
        # memory_embeddings count, dim & mock drift
        conn.execute(
            "INSERT INTO memory_embeddings (memory_id, content_hash, embedding, model_revision, dim, updated_at, tenant_id) "
            "VALUES ('m1', 'h', ?, 'mock-128d', 4, 1.0, 'ami')",
            (_make_blob(2),),
        )
        # Orphan chunk embedding + dim mismatch + vec key count drift
        conn.execute(
            "INSERT INTO memory_chunk_embeddings (chunk_id, parent_id, content_hash, embedding, model_revision, dim, updated_at) "
            "VALUES (555, 'ghost', 'h', ?, 'real-v1', 4, 1.0)",
            (_make_blob(2),),
        )
        conn.execute(
            "INSERT INTO memory_chunk_vec_keys (key, chunk_id, parent_id) VALUES (1, 555, 'ghost'), (2, 556, 'ghost')"
        )
        # memory_vec_keys.tenant_id mismatch
        conn.execute(
            "INSERT INTO memory_vec_keys (key, memory_id, tenant_id) VALUES (1, 'm1', 'default')"
        )
        conn.commit()

    # Fake MEMORY_HOME with divergent config/memory.toml
    fake_home = tmp_path / "app_support"
    (fake_home / "config").mkdir(parents=True)
    (fake_home / "config" / "memory.toml").write_text("[general]\nmode = 'divergent'\n", encoding="utf-8")
    monkeypatch.setenv("MEMORY_HOME", str(fake_home))

    res = check_index_integrity(db_path)
    assert res["ok"] is False
    checks = {f["check"] for f in res["findings"]}
    ids = {f["id"] for f in res["findings"]}
    assert "kg_orphans" in checks
    assert "kg-orphan-entities" in ids
    assert "kg-orphan-edges" in ids
    assert "embedding_drift" in checks
    assert "embedding_dim_drift" in checks
    assert "embedding_mock_revision" in checks
    assert "chunk_embedding_orphans" in checks
    assert "chunk_embedding_dim_drift" in checks
    assert "chunk_vec_keys_drift" in checks
    assert "vec_key_tenant_mismatch" in checks
    assert "config_toml_divergence" in checks

    # Matching TOMLs produce no divergence finding
    a_toml = tmp_path / "a.toml"
    b_toml = tmp_path / "b.toml"
    a_toml.write_text("k = 1\n", encoding="utf-8")
    b_toml.write_text("k = 1\n", encoding="utf-8")
    assert _check_config_toml_divergence(db_path, app_support_toml=a_toml, repo_toml=b_toml) is None


def test_repair_chunk_embedding_orphans_dry_run_and_apply(tmp_path):
    from memory_integrity import repair_chunk_embedding_orphans

    db_path = _make_db(tmp_path)
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute(
            "INSERT INTO memories (id, content, source_file, created_at, updated_at, observed_at) "
            "VALUES ('live', 'content', 'lessons/live.md', '2026-01-01', '2026-01-01', '2026-01-01')"
        )
        conn.execute(
            "INSERT INTO memory_chunks (id, parent_id, chunk_idx, start_offset, end_offset, content) "
            "VALUES (10, 'live', 0, 0, 7, 'content')"
        )
        conn.execute(
            "INSERT INTO memory_chunk_embeddings (chunk_id, parent_id, content_hash, embedding, model_revision, dim, updated_at) "
            "VALUES (10, 'live', 'h', ?, 'real-v1', 4, 1.0), "
            "(99, 'deleted', 'h', ?, 'real-v1', 4, 1.0)",
            (_make_blob(4), _make_blob(4)),
        )
        conn.execute(
            "INSERT INTO memory_chunk_vec_keys (key, chunk_id, parent_id) "
            "VALUES (1, 10, 'live'), (2, 99, 'deleted')"
        )
        conn.commit()

    dry = repair_chunk_embedding_orphans(db_path, dry_run=True)
    assert dry["was_orphaned"] is True
    assert dry["orphans"]["memory_chunk_embeddings"] == [99]
    assert dry["orphans"]["memory_chunk_vec_keys"] == [99]
    assert dry["deleted_chunk_embeddings"] == 0
    assert dry["deleted_chunk_vec_keys"] == 0

    applied = repair_chunk_embedding_orphans(db_path, dry_run=False)
    assert applied["was_orphaned"] is True
    assert applied["deleted_chunk_vec_keys"] == 1
    assert applied["deleted_chunk_embeddings"] == 1

    with sqlite3.connect(str(db_path)) as conn:
        assert conn.execute("SELECT chunk_id FROM memory_chunk_embeddings").fetchall() == [(10,)]
        assert conn.execute("SELECT chunk_id FROM memory_chunk_vec_keys").fetchall() == [(10,)]


def test_cli_doctor_displays_kg_orphans_with_correct_keys(tmp_path, capsys, monkeypatch):
    import cli

    db_path = _make_db(tmp_path)
    _seed_md(tmp_path, "lessons/m1.md", "hello")
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute(
            "INSERT INTO memories (id, content, source_file, created_at, updated_at, observed_at) "
            "VALUES ('m1', 'hello', 'lessons/m1.md', '2026-01-01', '2026-01-01', '2026-01-01')"
        )
        conn.execute(
            "INSERT INTO kg_entities (id, name, entity_type) VALUES (1, 'e1', 'entity'), (2, 'e2', 'entity')"
        )
        conn.execute(
            "INSERT INTO kg_edges (source_id, target_id, relation) VALUES (1, 2, 'rel')"
        )
        conn.commit()

    monkeypatch.setattr(sys, "argv", ["cli.py", "doctor", "--json"])
    with (
        patch("infra.infrastructure.resolve_active_memory_dir", return_value=tmp_path),
        pytest.raises(SystemExit),
    ):
        cli.doctor_main()

    out = capsys.readouterr().out
    payload = json.loads(out)
    kg_check = next(c for c in payload["checks"] if c["check"] == "kg_orphans")
    assert kg_check["severity"] == "warning"
    assert "2 orphan entities" in kg_check["detail"]
    assert "1 orphan edges" in kg_check["detail"]


def test_backfill_incremental_rebuilds_vec_when_embeddings_repaired_and_chunk_drift(tmp_path):
    from backfill import orchestrator

    db_path = _make_db(tmp_path)
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute(
            "INSERT INTO memories (id, content, source_file, created_at, updated_at, observed_at, tenant_id, tier) "
            "VALUES ('m1', 'hello world', 'lessons/m1.md', '2026-01-01', '2026-01-01', '2026-01-01', 'default', 'hot')"
        )
        conn.execute(
            "INSERT INTO memory_chunks (id, parent_id, chunk_idx, start_offset, end_offset, content) "
            "VALUES (10, 'm1', 0, 0, 11, 'hello world')"
        )
        # Healthy vec_idx / vec_keys counts, yet memory_embeddings has mock revision
        conn.execute(
            "INSERT INTO memory_embeddings (memory_id, content_hash, embedding, model_revision, dim, updated_at) "
            "VALUES ('m1', 'h', ?, 'mock-128d', 4, 1.0)",
            (_make_blob(4),),
        )
        conn.execute(
            "INSERT INTO memory_vec_idx "
            "(id, n_vectors, dim, metric, quantization, connectivity, expansion_add, expansion_search, built_at, index_blob, key_count) "
            "VALUES (1, 1, 4, 'cos', 'f16', 16, 128, 64, 1.0, X'01', 1)"
        )
        conn.execute("INSERT INTO memory_vec_keys (key, memory_id) VALUES (1, 'm1')")
        # Orphan chunk embedding
        conn.execute(
            "INSERT INTO memory_chunk_embeddings (chunk_id, parent_id, content_hash, embedding, model_revision, dim, updated_at) "
            "VALUES (10, 'm1', 'h', ?, 'real-v1', 4, 1.0), (999, 'ghost', 'h', ?, 'real-v1', 4, 1.0)",
            (_make_blob(4), _make_blob(4)),
        )
        conn.execute(
            "INSERT INTO memory_chunk_vec_keys (key, chunk_id, parent_id) VALUES (1, 10, 'm1')"
        )
        conn.commit()

    calls: list[str] = []
    with (
        patch.object(orchestrator, "_backfill_embeddings", side_effect=lambda *a, **k: (calls.append("emb"), 1)[1]),
        patch.object(orchestrator, "_backfill_chunk_embeddings", side_effect=lambda *a, **k: (calls.append("cemb"), 0)[1]),
        patch.object(orchestrator, "_backfill_vec_index_raw", side_effect=lambda *a, **k: calls.append("vec")),
        patch.object(orchestrator, "_backfill_chunk_vec_index_raw", side_effect=lambda *a, **k: calls.append("cvec")),
        patch.object(orchestrator, "_backfill_kg_facts", return_value=0),
        patch.object(orchestrator, "_backfill_kg_graph"),
        patch.object(orchestrator, "_backfill_backlinks"),
        patch.object(orchestrator, "_backfill_crdt_vectors", return_value={"result": "ok"}),
        patch.object(orchestrator, "_backfill_tiers", return_value={"result": "ok"}),
    ):
        res = orchestrator.backfill_incremental(db_path)

    assert res["result"] == "completed"
    assert "emb" in calls
    assert "vec" in calls
    assert "cvec" in calls
    assert calls.index("emb") < calls.index("vec")


def test_backfill_full_clears_chunk_vec_keys_and_rebuilds_chunk_vec_idx(tmp_path):
    from backfill import orchestrator

    db_path = _make_db(tmp_path)
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute(
            "INSERT INTO memories (id, content, source_file, created_at, updated_at, observed_at) "
            "VALUES ('m1', 'hello', 'lessons/m1.md', '2026-01-01', '2026-01-01', '2026-01-01')"
        )
        conn.execute(
            "INSERT INTO memory_chunks (id, parent_id, chunk_idx, start_offset, end_offset, content) "
            "VALUES (10, 'm1', 0, 0, 5, 'hello')"
        )
        conn.execute(
            "INSERT INTO memory_chunk_embeddings (chunk_id, parent_id, content_hash, embedding, model_revision, dim, updated_at) "
            "VALUES (10, 'm1', 'h', ?, 'real-v1', 4, 1.0)",
            (_make_blob(4),),
        )
        conn.execute(
            "INSERT INTO memory_chunk_vec_keys (key, chunk_id, parent_id) VALUES (1, 10, 'm1')"
        )
        conn.commit()

    calls: list[str] = []
    with (
        patch("rebuild_index.rebuild_index"),
        patch.object(orchestrator, "_backfill_chunks", side_effect=lambda *a, **k: calls.append("chunks")),
        patch.object(orchestrator, "_backfill_chunks_fts", side_effect=lambda *a, **k: calls.append("cfts")),
        patch.object(orchestrator, "_backfill_chunk_embeddings", side_effect=lambda *a, **k: (calls.append("cemb"), 0)[1]),
        patch.object(orchestrator, "_backfill_kg_facts", return_value=0),
        patch.object(orchestrator, "_backfill_kg_graph"),
        patch.object(orchestrator, "_backfill_backlinks"),
        patch.object(orchestrator, "_backfill_crdt_vectors", return_value={"result": "ok"}),
        patch.object(orchestrator, "_backfill_tiers", return_value={"result": "ok"}),
        patch.object(orchestrator, "_backfill_shared_memories", return_value={"result": "ok"}),
        patch.object(orchestrator, "_backfill_vec_index_raw", side_effect=lambda *a, **k: calls.append("vec")),
        patch.object(orchestrator, "_backfill_chunk_vec_index_raw", side_effect=lambda *a, **k: calls.append("cvec")),
    ):
        res = orchestrator.backfill_full(db_path, tmp_path)

    assert res["result"] == "completed"
    assert calls.index("cemb") < calls.index("vec") < calls.index("cvec")
    with sqlite3.connect(str(db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM memory_chunk_vec_keys").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM memory_chunk_embeddings").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM memory_chunks").fetchone()[0] == 0


def test_health_check_minimal_schema_and_deleted_parent_and_mock_colon(tmp_path):
    from backfill.orchestrator import health_check

    # Minimal schema without dim or model_revision columns
    min_db = tmp_path / "minimal.db"
    with sqlite3.connect(str(min_db)) as conn:
        conn.executescript(
            """
            CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT);
            CREATE TABLE memory_embeddings (memory_id TEXT PRIMARY KEY, content_hash TEXT, embedding BLOB);
            INSERT INTO memories VALUES ('m1', 'hello');
            INSERT INTO memory_embeddings VALUES ('m1', 'h', X'00000000');
            """
        )
    hc_min = health_check(min_db)
    assert "drift" in hc_min

    # Full schema: deleted parent chunk ignored, empty chunk FTS ignored,
    # mock: revision detected, orphan chunk vec key detected distinctly
    db_path = _make_db(tmp_path, "drift_edges.db")
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute(
            "INSERT INTO memories (id, content, source_file, created_at, updated_at, observed_at, deleted_at) "
            "VALUES ('live', 'text', 'a.md', '2026-01-01', '2026-01-01', '2026-01-01', NULL), "
            "('dead', 'text', 'b.md', '2026-01-01', '2026-01-01', '2026-01-01', '2026-01-02')"
        )
        conn.execute(
            "INSERT INTO memory_chunks (id, parent_id, chunk_idx, start_offset, end_offset, content) "
            "VALUES (1, 'live', 0, 0, 4, 'text'), "
            "(2, 'dead', 0, 0, 4, 'dead'), "
            "(3, 'live', 1, 0, 0, '')"
        )
        conn.execute(
            "INSERT INTO memory_chunk_embeddings (chunk_id, parent_id, content_hash, embedding, model_revision, dim, updated_at) "
            "VALUES (1, 'live', 'h', ?, 'mock:test:dim=4', 4, 1.0)",
            (_make_blob(4),),
        )
        conn.execute(
            "INSERT INTO memory_chunk_vec_keys (key, chunk_id, parent_id) "
            "VALUES (1, 1, 'live'), (2, 777, 'ghost')"
        )
        conn.commit()

    hc = health_check(db_path)
    drift = hc["drift"]
    assert drift["chunk_embeddings_missing"] == 0
    assert drift["chunk_embeddings_mock_revision"] == 1
    assert drift["chunk_vec_keys_missing"] == 0
    assert drift["chunk_vec_keys_orphan"] == 1


def test_config_toml_divergence_skips_temp_db_with_live_memory_home(tmp_path, monkeypatch):
    from memory_integrity import _check_config_toml_divergence

    db_path = _make_db(tmp_path)
    live_home = Path("/nonexistent_live_home_outside_tmp/app_support")
    monkeypatch.setenv("MEMORY_HOME", str(live_home))
    assert _check_config_toml_divergence(db_path) is None


def test_check_embedding_drift_ignores_empty_and_catches_equal_missing_plus_orphan(tmp_path):
    from memory_integrity import check_index_integrity

    db_path = _make_db(tmp_path)
    _seed_md(tmp_path, "lessons/ok.md", "ok")
    _seed_md(tmp_path, "lessons/empty.md", "")
    _seed_md(tmp_path, "lessons/missing.md", "missing")
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute(
            "INSERT INTO memories (id, content, source_file, created_at, updated_at, observed_at) "
            "VALUES ('ok', 'ok body', 'lessons/ok.md', '2026-01-01', '2026-01-01', '2026-01-01'), "
            "('empty', '', 'lessons/empty.md', '2026-01-01', '2026-01-01', '2026-01-01'), "
            "('missing', 'needs emb', 'lessons/missing.md', '2026-01-01', '2026-01-01', '2026-01-01')"
        )
        # 2 embeddings (ok + orphan) == 2 non-empty active (ok + missing) -> equal COUNT(*)!
        conn.execute(
            "INSERT INTO memory_embeddings (memory_id, content_hash, embedding, model_revision, dim, updated_at) "
            "VALUES ('ok', 'h', ?, 'real-v1', 4, 1.0), "
            "('orphan', 'h', ?, 'mock:test:dim=4', 4, 1.0)",
            (_make_blob(4), _make_blob(4)),
        )
        conn.commit()

    res = check_index_integrity(db_path)
    drift = next(f for f in res["findings"] if f["id"] == "embedding-count-drift")
    assert "missing=1" in drift["message"]
    assert "orphan=1" in drift["message"]
    assert any(f["id"] == "embedding-mock-revision" for f in res["findings"])


def test_repair_chunk_embedding_orphans_distinct_and_needs_rebuild_flag(tmp_path):
    from memory_integrity import repair_chunk_embedding_orphans

    db_path = _make_db(tmp_path)
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute(
            "INSERT INTO memory_chunk_vec_keys (key, chunk_id, parent_id) "
            "VALUES (1, 99, 'ghost'), (2, 99, 'ghost')"
        )
        conn.commit()

    dry = repair_chunk_embedding_orphans(db_path, dry_run=True)
    assert dry["orphans"]["memory_chunk_vec_keys"] == [99]
    assert dry["needs_chunk_vec_rebuild"] is False

    applied = repair_chunk_embedding_orphans(db_path, dry_run=False)
    assert applied["deleted_chunk_vec_keys"] == 2
    assert applied["needs_chunk_vec_rebuild"] is True
