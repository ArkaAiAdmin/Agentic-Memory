"""Tests for Wave 3 Lane 3B: daily log_retention cadence, worker hygiene,
cron_compact auto_vacuum warning, and W2 R2 backfill/orchestrator nits.

Uses isolated tmp_path and in-memory SQLite databases exclusively (Rule 8).
"""

from __future__ import annotations

import datetime
import inspect
import sqlite3
import struct
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "cron") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "cron"))

from eval._fixtures import bootstrap_temp_db_clean


def _make_blob(dim: int, val: float = 0.25) -> bytes:
    return struct.pack(f"<{dim}f", *([val] * dim))


def _make_db(tmp_path: Path, name: str = "memory.db") -> Path:
    db_path = tmp_path / name
    bootstrap_temp_db_clean(db_path)
    return db_path


class _FakeModel:
    def __init__(self, dim: int = 4, revision: str = "real-v1"):
        self.dim = dim
        self.is_mock = False
        self.model_revision = revision

    def encode(self, texts, **kwargs):
        return np.vstack([np.full(self.dim, 0.2, dtype=np.float32) for _ in texts])


class _FakeES:
    """EmbeddingSearch-like stub that preserves index_embedding tenant_id logic."""

    def __init__(self, dim: int = 4, revision: str = "real-v1"):
        self.model = _FakeModel(dim=dim, revision=revision)
        self.np = np
        self.calls: list[dict] = []

    def _effective_model_revision(self) -> str:
        return self.model.model_revision

    def index_embedding(
        self,
        db,
        memory_id: str,
        content: str,
        category: str = "",
        tags=None,
        source_file: str = "",
        tenant_id: str | None = None,
    ) -> None:
        self.calls.append(
            {
                "memory_id": memory_id,
                "content": content,
                "category": category,
                "source_file": source_file,
                "tenant_id": tenant_id,
            }
        )
        eff_tenant = tenant_id
        if eff_tenant is None:
            row = db.execute(
                "SELECT tenant_id FROM memories WHERE id = ? AND deleted_at IS NULL LIMIT 1",
                (memory_id,),
            ).fetchone()
            eff_tenant = row[0] if row and row[0] else "default"
        db.execute(
            "INSERT OR REPLACE INTO memory_embeddings "
            "(memory_id, content_hash, embedding, model_revision, dim, updated_at, tenant_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                memory_id,
                "h-test",
                _make_blob(self.model.dim),
                self.model.model_revision,
                self.model.dim,
                1.0,
                eff_tenant,
            ),
        )


# ---------------------------------------------------------------------------
# 1. cron/jobs.py — daily log_retention cadence
# ---------------------------------------------------------------------------


def test_log_retention_schedule_is_daily_0315_and_scheduler_compatible():
    from cron.jobs import JOBS
    from cron.scheduler import _is_due, get_due_jobs

    assert "log_retention" in JOBS
    job = JOBS["log_retention"]
    assert job["freq"] == "1d"
    assert job["offset_min"] == 195
    assert "dow" not in job
    assert job["script"] == "cron/enqueue_task.py"
    assert job["args"] == ["--task-type", "cron_log_retention"]

    # Should fire at 03:15 every day of the week (no dow restriction).
    for day in range(1, 8):
        due_time = datetime.datetime(2026, 6, day, 3, 15, tzinfo=datetime.timezone.utc)
        assert _is_due(job, due_time) is True
        assert "log_retention" in get_due_jobs(due_time)

        not_due_time = datetime.datetime(2026, 6, day, 3, 20, tzinfo=datetime.timezone.utc)
        assert _is_due(job, not_due_time) is False


# ---------------------------------------------------------------------------
# 2. background/background_worker.py — handle_embedding_index
# ---------------------------------------------------------------------------


def test_handle_embedding_index_db_fallback_and_note_id_and_tenant(tmp_path: Path):
    from background.background_worker import handle_embedding_index

    db_path = _make_db(tmp_path)
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "INSERT INTO memories (id, content, category, source_file, created_at, updated_at, observed_at, tenant_id, deleted_at) "
        "VALUES "
        "('lessons/m1', 'fallback body', 'lessons', 'lessons/m1.md', '2026-01-01', '2026-01-01', '2026-01-01', 'acme', NULL), "
        "('lessons/m2', 'legacy note id body', 'lessons', 'lessons/m2.md', '2026-01-01', '2026-01-01', '2026-01-01', 'beta', NULL), "
        "('lessons/deleted', 'should skip', 'lessons', 'lessons/deleted.md', '2026-01-01', '2026-01-01', '2026-01-01', 'acme', '2026-01-02'), "
        "('lessons/empty', '', 'lessons', 'lessons/empty.md', '2026-01-01', '2026-01-01', '2026-01-01', 'acme', NULL)"
    )
    conn.commit()

    fake_es = _FakeES(dim=4)
    with patch("infra._lazy_imports.get_embedding_search", return_value=fake_es):
        # Missing content -> DB fallback preserves tenant_id='acme'
        res1 = handle_embedding_index({"memory_id": "lessons/m1"}, conn, db_path)
        assert "embedding indexed for lessons/m1" == res1

        # Legacy note_id fallback when memory_id is omitted
        res2 = handle_embedding_index({"note_id": "lessons/m2"}, conn, db_path)
        assert "embedding indexed for lessons/m2" == res2

        # Soft-deleted memory is skipped
        res_del = handle_embedding_index({"memory_id": "lessons/deleted"}, conn, db_path)
        assert res_del.startswith("skipped:")

        # Empty content in DB is skipped
        res_empty = handle_embedding_index({"memory_id": "lessons/empty"}, conn, db_path)
        assert res_empty.startswith("skipped:")

        # Wrong tenant_id scopes out the row and skips
        res_tenant = handle_embedding_index(
            {"memory_id": "lessons/m1", "tenant_id": "other-tenant"}, conn, db_path
        )
        assert res_tenant.startswith("skipped:")

        # Missing memory_id and note_id skips
        res_missing = handle_embedding_index({}, conn, db_path)
        assert res_missing.startswith("skipped:")

    rows = dict(
        conn.execute("SELECT memory_id, tenant_id FROM memory_embeddings").fetchall()
    )
    assert rows == {"lessons/m1": "acme", "lessons/m2": "beta"}
    conn.close()


def test_handle_embedding_index_passes_tenant_id_when_supported(tmp_path: Path):
    from background.background_worker import handle_embedding_index
    from save.indexers import _index_embedding as real_index_embedding

    assert "tenant_id" in inspect.signature(real_index_embedding).parameters

    db_path = _make_db(tmp_path)
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "INSERT INTO memories (id, content, category, source_file, created_at, updated_at, observed_at, tenant_id) "
        "VALUES ('lessons/t1', 'tenant body', 'lessons', 'lessons/t1.md', '2026-01-01', '2026-01-01', '2026-01-01', 'org-9')"
    )
    conn.commit()

    # Exercise the real save.indexers._index_embedding end-to-end with _FakeES.
    fake_es = _FakeES(dim=4)
    with patch("infra._lazy_imports.get_embedding_search", return_value=fake_es):
        res = handle_embedding_index(
            {"memory_id": "lessons/t1", "tenant_id": "org-9"}, conn, db_path
        )

    assert res == "embedding indexed for lessons/t1"
    assert len(fake_es.calls) == 1
    assert fake_es.calls[0] == {
        "memory_id": "lessons/t1",
        "content": "tenant body",
        "category": "lessons",
        "source_file": "lessons/t1.md",
        "tenant_id": "org-9",
    }
    row = conn.execute(
        "SELECT tenant_id FROM memory_embeddings WHERE memory_id = 'lessons/t1'"
    ).fetchone()
    assert row == ("org-9",)
    conn.close()


def test_has_chunk_vec_drift_edge_cases(tmp_path: Path):
    from background.background_worker import _has_chunk_vec_drift

    db_path = _make_db(tmp_path)
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys = OFF")

    # 1. Empty chunk embeddings and empty keys/idx -> no drift
    assert _has_chunk_vec_drift(conn) is False

    # 2. Empty chunk embeddings with stale memory_chunk_vec_keys -> drift (cleanup needed)
    conn.execute(
        "INSERT INTO memory_chunk_vec_keys (key, chunk_id, parent_id) VALUES (1, 99, 'gone')"
    )
    conn.commit()
    assert _has_chunk_vec_drift(conn) is True

    # 3. Empty chunk embeddings, no keys, stale memory_chunk_vec_idx counts -> drift
    conn.execute("DELETE FROM memory_chunk_vec_keys")
    conn.execute(
        "INSERT INTO memory_chunk_vec_idx "
        "(id, n_vectors, dim, metric, quantization, connectivity, expansion_add, expansion_search, built_at, index_blob, key_count) "
        "VALUES (1, 1, 4, 'cos', 'f16', 16, 128, 64, 1.0, X'01', 1)"
    )
    conn.commit()
    assert _has_chunk_vec_drift(conn) is True

    # 4. Soft-deleted parent only (ce_count > 0, active_ce_count == 0), no idx row, no keys -> NO drift
    conn.execute("DELETE FROM memory_chunk_vec_idx")
    conn.execute(
        "INSERT INTO memories (id, content, source_file, created_at, updated_at, observed_at, deleted_at) "
        "VALUES ('dead', 'gone', 'dead.md', '2026-01-01', '2026-01-01', '2026-01-01', '2026-01-02')"
    )
    conn.execute(
        "INSERT INTO memory_chunks (id, parent_id, chunk_idx, start_offset, end_offset, content) "
        "VALUES (10, 'dead', 0, 0, 4, 'gone')"
    )
    conn.execute(
        "INSERT INTO memory_chunk_embeddings (chunk_id, parent_id, content_hash, embedding, model_revision, dim, updated_at) "
        "VALUES (10, 'dead', 'h', ?, 'real-v1', 4, 1.0)",
        (_make_blob(4),),
    )
    conn.commit()
    assert _has_chunk_vec_drift(conn) is False

    # 5. Soft-deleted parent only with stale vec_keys -> drift (cleanup needed)
    conn.execute(
        "INSERT INTO memory_chunk_vec_keys (key, chunk_id, parent_id) VALUES (1, 10, 'dead')"
    )
    conn.commit()
    assert _has_chunk_vec_drift(conn) is True

    conn.close()


# ---------------------------------------------------------------------------
# 3. background/background_worker.py — handle_vec_index_rebuild
# ---------------------------------------------------------------------------


def test_handle_vec_index_rebuild_detects_chunk_drift_and_honors_subsystems(tmp_path: Path):
    from background.background_worker import handle_vec_index_rebuild

    db_path = _make_db(tmp_path)
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute(
        "INSERT INTO memories (id, content, source_file, created_at, updated_at, observed_at) "
        "VALUES ('m1', 'hello world', 'lessons/m1.md', '2026-01-01', '2026-01-01', '2026-01-01')"
    )
    # memory_vec_idx itself is healthy / synced
    conn.execute(
        "INSERT INTO memory_embeddings (memory_id, content_hash, embedding, model_revision, dim, updated_at) "
        "VALUES ('m1', 'h', ?, 'real-v1', 4, 1.0)",
        (_make_blob(4),),
    )
    conn.execute(
        "INSERT INTO memory_vec_idx "
        "(id, n_vectors, dim, metric, quantization, connectivity, expansion_add, expansion_search, built_at, index_blob, key_count) "
        "VALUES (1, 1, 4, 'cos', 'f16', 16, 128, 64, 1.0, X'01', 1)"
    )
    conn.execute("INSERT INTO memory_vec_keys (key, memory_id) VALUES (1, 'm1')")
    # Chunk embedding exists, but memory_chunk_vec_keys and memory_chunk_vec_idx are empty -> drift!
    conn.execute(
        "INSERT INTO memory_chunks (id, parent_id, chunk_idx, start_offset, end_offset, content) "
        "VALUES (10, 'm1', 0, 0, 11, 'hello world')"
    )
    conn.execute(
        "INSERT INTO memory_chunk_embeddings (chunk_id, parent_id, content_hash, embedding, model_revision, dim, updated_at) "
        "VALUES (10, 'm1', 'h', ?, 'real-v1', 4, 1.0)",
        (_make_blob(4),),
    )
    conn.commit()

    recorded_cmds: list[list[str]] = []

    def _fake_run(cmd, **kwargs):
        recorded_cmds.append(list(cmd))
        return MagicMock(returncode=0, stdout="ok", stderr="")

    with patch("subprocess.run", side_effect=_fake_run):
        res_drift = handle_vec_index_rebuild({"reason": "auto"}, conn, db_path)
    assert "vec_idx rebuilt (vec_idx,chunk_vec_idx)" in res_drift
    assert recorded_cmds[-1][-2:] == ["--subsystems", "vec_idx,chunk_vec_idx"]

    # Now bring chunk vec index/keys in sync -> only vec_idx requested
    conn.execute(
        "INSERT INTO memory_chunk_vec_keys (key, chunk_id, parent_id) VALUES (1, 10, 'm1')"
    )
    conn.execute(
        "INSERT INTO memory_chunk_vec_idx "
        "(id, n_vectors, dim, metric, quantization, connectivity, expansion_add, expansion_search, built_at, index_blob, key_count) "
        "VALUES (1, 1, 4, 'cos', 'f16', 16, 128, 64, 1.0, X'01', 1)"
    )
    conn.commit()

    with patch("subprocess.run", side_effect=_fake_run):
        res_clean = handle_vec_index_rebuild({"reason": "auto"}, conn, db_path)
    assert res_clean.startswith("vec_idx rebuilt: auto")
    assert recorded_cmds[-1][-2:] == ["--subsystems", "vec_idx"]

    # Explicit payload["subsystems"] (list form) is honored even when healthy
    with patch("subprocess.run", side_effect=_fake_run):
        res_explicit = handle_vec_index_rebuild(
            {"reason": "manual", "subsystems": ["vec_idx", "chunk_vec_idx"]},
            conn,
            db_path,
        )
    assert "vec_idx,chunk_vec_idx" in res_explicit
    assert recorded_cmds[-1][-2:] == ["--subsystems", "vec_idx,chunk_vec_idx"]

    # Invalid subsystem name raises ValueError
    with pytest.raises(ValueError, match="Unknown rebuild subsystems"):
        handle_vec_index_rebuild({"subsystems": "bogus_idx"}, conn, db_path)

    # Current rebuild_vec_index.py contention stderr is handled gracefully
    with patch(
        "subprocess.run",
        return_value=MagicMock(
            returncode=3,
            stdout="",
            stderr="ERROR: another chunk rebuild is running (use --force to clear stale lock)",
        ),
    ):
        res_skip = handle_vec_index_rebuild(
            {"reason": "manual", "subsystems": "vec_idx,chunk_vec_idx"}, conn, db_path
        )
    assert "skipped" in res_skip
    assert "another rebuild is in progress" in res_skip

    conn.close()


# ---------------------------------------------------------------------------
# 4. cron/cron_compact.py — auto_vacuum warning and chunk_vec_idx rebuild
# ---------------------------------------------------------------------------


def test_cron_compact_check_integrity_warns_only_on_auto_vacuum_zero(
    tmp_path: Path, capsys
):
    import cron_compact

    db_none = tmp_path / "av_none.db"
    c0 = sqlite3.connect(str(db_none))
    c0.execute("PRAGMA auto_vacuum = NONE")
    c0.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
    c0.commit()
    c0.close()

    cron_compact.check_integrity(db_none)
    out0 = capsys.readouterr().out
    assert "auto_vacuum=0" in out0
    assert "PRAGMA auto_vacuum=INCREMENTAL; VACUUM;" in out0

    db_inc = tmp_path / "av_inc.db"
    c2 = sqlite3.connect(str(db_inc))
    c2.execute("PRAGMA auto_vacuum = INCREMENTAL")
    c2.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
    c2.commit()
    c2.close()

    cron_compact.check_integrity(db_inc)
    out2 = capsys.readouterr().out
    assert "WARNING:" not in out2
    assert "auto_vacuum=0" not in out2

    src = (REPO_ROOT / "cron" / "cron_compact.py").read_text(encoding="utf-8")
    assert '"--subsystems", "vec_idx,chunk_vec_idx"' in src


# ---------------------------------------------------------------------------
# 5. backfill/orchestrator.py — W2 R2 carry-over nits
# ---------------------------------------------------------------------------


def test_health_check_chunk_vec_keys_missing_excludes_soft_deleted_parents(tmp_path: Path):
    from backfill.orchestrator import health_check

    db_path = _make_db(tmp_path)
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
            "(2, 'dead', 0, 0, 4, 'dead')"
        )
        conn.execute(
            "INSERT INTO memory_chunk_embeddings (chunk_id, parent_id, content_hash, embedding, model_revision, dim, updated_at) "
            "VALUES (1, 'live', 'h', ?, 'real-v1', 4, 1.0), "
            "(2, 'dead', 'h', ?, 'real-v1', 4, 1.0)",
            (_make_blob(4), _make_blob(4)),
        )
        conn.execute(
            "INSERT INTO memory_chunk_vec_keys (key, chunk_id, parent_id) "
            "VALUES (1, 1, 'live')"
        )
        conn.commit()

    hc = health_check(db_path)
    assert hc["drift"]["chunk_vec_keys_missing"] == 0


def test_backfill_incremental_rebuilds_vec_and_chunk_vec_on_dim_mismatch_zero_writes(
    tmp_path: Path,
):
    from backfill import orchestrator

    db_path = _make_db(tmp_path)
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute(
            "INSERT INTO memories (id, content, source_file, created_at, updated_at, observed_at, tenant_id, tier) "
            "VALUES ('m1', 'hello world', 'lessons/m1.md', '2026-01-01', '2026-01-01', '2026-01-01', 'default', 'hot')"
        )
        # Healthy vec_idx/vec_keys counts, but memory_embeddings blob dim mismatches expected dim=4
        conn.execute(
            "INSERT INTO memory_embeddings (memory_id, content_hash, embedding, model_revision, dim, updated_at) "
            "VALUES ('m1', 'h', ?, 'real-v1', 8, 1.0)",
            (_make_blob(8),),
        )
        conn.execute(
            "INSERT INTO memory_vec_idx "
            "(id, n_vectors, dim, metric, quantization, connectivity, expansion_add, expansion_search, built_at, index_blob, key_count) "
            "VALUES (1, 1, 4, 'cos', 'f16', 16, 128, 64, 1.0, X'01', 1)"
        )
        conn.execute("INSERT INTO memory_vec_keys (key, memory_id) VALUES (1, 'm1')")
        conn.execute(
            "INSERT INTO memory_chunks (id, parent_id, chunk_idx, start_offset, end_offset, content) "
            "VALUES (10, 'm1', 0, 0, 11, 'hello world')"
        )
        # Healthy chunk_vec_keys, but chunk embedding blob dim mismatches expected dim=4
        conn.execute(
            "INSERT INTO memory_chunk_embeddings (chunk_id, parent_id, content_hash, embedding, model_revision, dim, updated_at) "
            "VALUES (10, 'm1', 'h', ?, 'real-v1', 8, 1.0)",
            (_make_blob(8),),
        )
        conn.execute(
            "INSERT INTO memory_chunk_vec_idx "
            "(id, n_vectors, dim, metric, quantization, connectivity, expansion_add, expansion_search, built_at, index_blob, key_count) "
            "VALUES (1, 1, 4, 'cos', 'f16', 16, 128, 64, 1.0, X'01', 1)"
        )
        conn.execute(
            "INSERT INTO memory_chunk_vec_keys (key, chunk_id, parent_id) VALUES (1, 10, 'm1')"
        )
        conn.commit()

    calls: list[str] = []
    with (
        patch.object(orchestrator, "_backfill_embeddings", return_value=0),
        patch.object(orchestrator, "_backfill_chunk_embeddings", return_value=0),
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
    assert "vec" in calls
    assert "cvec" in calls
