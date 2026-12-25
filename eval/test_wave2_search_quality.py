"""Wave 2 Stream A tests: hybrid config wiring, chunk_vec fix, paraphrase & long-doc retrieval.

Covers:
  - All [hybrid] fields forwarded from MemoryConfig -> SearchConfig -> _hybrid_fusion
  - Removal of the residual "session" in doc_id procedure boost in fusion.py
  - _search_chunks_via_index cosine distance -> similarity conversion (1.0 - dist)
  - Dynamic chunk_vec_enabled resolution (env override + SearchConfig/TOML default)
  - End-to-end paraphrase and long-document buried-fact retrieval with chunk_vec ON vs OFF
  - Ghost flags disabled honestly in memory.toml
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "eval") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "eval"))


def test_all_hybrid_fields_forwarded_from_memory_config_to_search_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MemoryConfig.hybrid fields flow through composed aliases into SearchConfig."""
    from infra import config as cfg_mod
    from search.config import _build_search_config

    toml_path = tmp_path / "memory.toml"
    toml_path.write_text(
        "[hybrid]\n"
        "fts_weight = 1.4\n"
        "semantic_weight = 0.9\n"
        "chunk_fts_weight = 0.7\n"
        "splade_weight = 0.4\n"
        "chunk_vec_weight = 0.65\n"
        "chunk_vec_enabled = false\n"
        "rrf_k = 50\n"
        "semantic_overfetch = 12\n"
        "rank_proxy_scale = 25.0\n",
        encoding="utf-8",
    )
    for var in (
        "MEMORY_HYBRID_FTS_WEIGHT",
        "MEMORY_HYBRID_SEMANTIC_WEIGHT",
        "MEMORY_HYBRID_CHUNK_FTS_WEIGHT",
        "MEMORY_HYBRID_SPLADE_WEIGHT",
        "MEMORY_HYBRID_CHUNK_VEC_WEIGHT",
        "MEMORY_CHUNK_VEC_CHANNEL",
        "MEMORY_HYBRID_RRF_K",
        "MEMORY_HYBRID_SEMANTIC_OVERFETCH",
        "MEMORY_HYBRID_RANK_PROXY_SCALE",
    ):
        monkeypatch.delenv(var, raising=False)

    cfg = cfg_mod._build_config_from_toml(cfg_mod._read_toml(toml_path))
    sc = _build_search_config(cfg)

    assert sc.hybrid_fts_weight == pytest.approx(1.4)
    assert sc.hybrid_semantic_weight == pytest.approx(0.9)
    assert sc.hybrid_chunk_fts_weight == pytest.approx(0.7)
    assert sc.hybrid_splade_weight == pytest.approx(0.4)
    assert sc.hybrid_chunk_vec_weight == pytest.approx(0.65)
    assert sc.hybrid_chunk_vec_enabled is False
    assert sc.hybrid_rrf_k == 50
    assert sc.hybrid_semantic_overfetch == 12
    assert sc.hybrid_rank_proxy_scale == pytest.approx(25.0)


def test_build_search_config_handles_magicmock_missing_fields() -> None:
    """MagicMock configs missing hybrid fields safely fall back to defaults."""
    from search.config import _build_search_config

    mock_cfg = mock.MagicMock(hybrid_semantic_overfetch=4)
    sc = _build_search_config(mock_cfg)
    assert sc.hybrid_semantic_overfetch == 4
    assert sc.hybrid_fts_weight == pytest.approx(1.0)
    assert sc.hybrid_semantic_weight == pytest.approx(1.0)
    assert sc.hybrid_chunk_fts_weight == pytest.approx(0.8)
    assert sc.hybrid_splade_weight == pytest.approx(0.6)
    assert sc.hybrid_chunk_vec_weight == pytest.approx(0.5)
    assert sc.hybrid_chunk_vec_enabled is True
    assert sc.hybrid_rrf_k == 45


def test_is_chunk_vec_enabled_honors_env_override_dynamically(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_is_chunk_vec_enabled resolves dynamically from env override or SearchConfig."""
    from search.phases.fusion import _is_chunk_vec_enabled

    monkeypatch.delenv("MEMORY_CHUNK_VEC_CHANNEL", raising=False)
    assert _is_chunk_vec_enabled(SimpleNamespace(hybrid_chunk_vec_enabled=True)) is True
    assert _is_chunk_vec_enabled(SimpleNamespace(hybrid_chunk_vec_enabled=False)) is False

    monkeypatch.setenv("MEMORY_CHUNK_VEC_CHANNEL", "0")
    assert _is_chunk_vec_enabled(SimpleNamespace(hybrid_chunk_vec_enabled=True)) is False

    monkeypatch.setenv("MEMORY_CHUNK_VEC_CHANNEL", "1")
    assert _is_chunk_vec_enabled(SimpleNamespace(hybrid_chunk_vec_enabled=False)) is True


def _pin_repo_config(monkeypatch: pytest.MonkeyPatch):
    """Pin config loader to REPO_ROOT/memory.toml and clear threshold env override."""
    from infra import config as cfg_mod
    from search.config import reload_search_config

    monkeypatch.setenv("MEMORY_CONFIG_PATH", str(REPO_ROOT / "memory.toml"))
    monkeypatch.setattr(cfg_mod, "_TOML_PATH", REPO_ROOT / "memory.toml")
    monkeypatch.delenv("MEMORY_EMBEDDING_SCORE_THRESHOLD", raising=False)
    cfg_mod.reset_config()
    reload_search_config()
    return cfg_mod, reload_search_config


def test_session_doc_id_hardcode_removed_from_fusion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Procedure queries must not artificially multiply 'session' doc_ids by 1.25."""
    from search.phases import fusion

    cfg_mod, reload_search_config = _pin_repo_config(monkeypatch)

    src = Path(fusion.__file__).read_text(encoding="utf-8")
    assert 'if "session" in doc_id' not in src

    from eval._fixtures import bootstrap_temp_db_clean

    db_path = tmp_path / "memory.db"
    bootstrap_temp_db_clean(db_path)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "INSERT INTO memories (id, content, source_file, tags, category, created_at, "
            "updated_at, observed_at, pinned, importance, tenant_id, fitness_score, "
            "access_count, metadata) VALUES "
            "('lessons/deploy-steps', 'how to deploy step by step', '', '[]', 'lessons', "
            "'2026-01-01', '2026-01-01', '2026-01-01', 0, 3, 'default', 0.5, 1, '{}'), "
            "('sessions/deploy-log', 'how to deploy step by step', '', '[]', 'sessions', "
            "'2026-01-01', '2026-01-01', '2026-01-01', 0, 3, 'default', 0.5, 1, '{}')"
        )
        conn.commit()

        fts_results = [
            ("lessons/deploy-steps", "how to deploy", "", "[]", "2026-01-01", -1.0, 0.5, 3, 0, None, "{}"),
            ("sessions/deploy-log", "how to deploy", "", "[]", "2026-01-01", -0.9, 0.5, 3, 0, None, "{}"),
        ]
        mock_es = mock.MagicMock()
        mock_es.search.return_value = []
        mock_es.search_chunks.return_value = []
        with mock.patch("infra._lazy_imports.get_embedding_search", return_value=mock_es), \
             mock.patch("search.phases.fusion._search_chunks_enhanced", return_value=[]):
            merged = fusion._hybrid_fusion(
                db=conn,
                results=fts_results,
                normalized_query="how to deploy the service step by step",
                fts_query='"deploy"',
                db_path=db_path,
                limit=5,
                repo_filter="",
            )
        # Higher FTS rank (lessons/deploy-steps) must stay ahead of sessions/deploy-log.
        assert [r[0] for r in merged[:2]] == ["lessons/deploy-steps", "sessions/deploy-log"]
    finally:
        conn.close()
        monkeypatch.undo()
        cfg_mod.reset_config()
        reload_search_config()


def test_fusion_filters_low_similarity_semantic_hits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Semantic hits below embedding_score_threshold must not enter RRF fusion."""
    from eval._fixtures import bootstrap_temp_db_clean
    from search.phases import fusion

    cfg_mod, reload_search_config = _pin_repo_config(monkeypatch)

    db_path = tmp_path / "memory.db"
    bootstrap_temp_db_clean(db_path)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "INSERT INTO memories (id, content, source_file, tags, category, created_at, "
            "updated_at, observed_at, pinned, importance, tenant_id, fitness_score, "
            "access_count, metadata) VALUES "
            "('lessons/fts-exact', 'exact keyword note', '', '[]', 'lessons', "
            "'2026-01-01', '2026-01-01', '2026-01-01', 0, 3, 'default', 0.5, 1, '{}'), "
            "('lessons/sem-good', 'high sim neighbor', '', '[]', 'lessons', "
            "'2026-01-01', '2026-01-01', '2026-01-01', 0, 3, 'default', 0.5, 1, '{}'), "
            "('lessons/sem-noise', 'low sim noise', '', '[]', 'lessons', "
            "'2026-01-01', '2026-01-01', '2026-01-01', 0, 3, 'default', 0.5, 1, '{}')"
        )
        conn.commit()
        mock_es = mock.MagicMock()
        mock_es.search.return_value = [
            {"id": "lessons/sem-good", "score": 0.62},
            {"id": "lessons/sem-noise", "score": 0.12},
        ]
        mock_es.search_chunks.return_value = []
        fts_results = [
            ("lessons/fts-exact", "exact keyword note", "", "[]", "2026-01-01", -1.0, 0.5, 3, 0, None, "{}"),
        ]
        with mock.patch("infra._lazy_imports.get_embedding_search", return_value=mock_es), \
             mock.patch("search.phases.fusion._search_chunks_enhanced", return_value=[]):
            merged = fusion._hybrid_fusion(
                db=conn,
                results=fts_results,
                normalized_query="exact keyword",
                fts_query='"exact"',
                db_path=db_path,
                limit=5,
                repo_filter="",
            )
        ids = [r[0] for r in merged]
        assert "lessons/fts-exact" in ids
        assert "lessons/sem-good" in ids
        assert "lessons/sem-noise" not in ids
    finally:
        conn.close()
        monkeypatch.undo()
        cfg_mod.reset_config()
        reload_search_config()


def test_search_chunks_via_index_converts_cosine_distance_to_similarity(tmp_path: Path) -> None:
    """_search_chunks_via_index must return 1.0 - distance (higher = more similar)."""
    import numpy as np
    from eval._fixtures import bootstrap_temp_db_clean
    from infra.embedding_search import EmbeddingSearch

    db_path = tmp_path / "memory.db"
    bootstrap_temp_db_clean(db_path)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "INSERT INTO memories (id, content, source_file, tags, category, created_at, "
            "updated_at, observed_at, pinned, importance, tenant_id, fitness_score, "
            "access_count, metadata) VALUES "
            "('doc/close', 'close chunk', '', '[]', 'lessons', '2026-01-01', '2026-01-01', "
            "'2026-01-01', 0, 3, 'default', 0.5, 1, '{}'), "
            "('doc/far', 'far chunk', '', '[]', 'lessons', '2026-01-01', '2026-01-01', "
            "'2026-01-01', 0, 3, 'default', 0.5, 1, '{}')"
        )
        conn.execute(
            "INSERT INTO memory_chunk_vec_keys (key, chunk_id, parent_id) VALUES (1, 10, 'doc/close'), (2, 20, 'doc/far')"
        )
        conn.commit()

        fake_matches = SimpleNamespace(
            keys=np.array([1, 2], dtype=np.int64),
            distances=np.array([0.15, 0.95], dtype=np.float32),
        )
        fake_idx = mock.MagicMock()
        fake_idx.search.return_value = fake_matches

        es = object.__new__(EmbeddingSearch)
        with mock.patch.object(es, "_ensure_model", return_value=True), \
             mock.patch.object(es, "_embed_query", return_value=np.zeros(4, dtype=np.float32)):
            ranked = es._search_chunks_via_index(
                fake_idx,
                {"n_vectors": 2},
                conn,
                "test query",
                limit=2,
                tenant_id="default",
                include_global=True,
            )

        assert ranked is not None
        assert [r["parent_id"] for r in ranked] == ["doc/close", "doc/far"]
        assert ranked[0]["score"] == pytest.approx(0.85, abs=1e-5)
        assert ranked[1]["score"] == pytest.approx(0.05, abs=1e-5)
    finally:
        conn.close()


def test_memory_toml_ghost_flags_disabled_honestly() -> None:
    """Ghost flags for empty/uninstalled subsystems must default to false in memory.toml."""
    data = tomllib.loads((REPO_ROOT / "memory.toml").read_text(encoding="utf-8"))
    search = data["search"]
    features = data["features"]
    hybrid = data["hybrid"]

    for key in (
        "contextual_retrieval",
        "contextual_enrichment",
        "colbert_enabled",
        "splade_enabled",
        "answer_rerank_enabled",
        "ctr_weight_learning",
    ):
        assert search[key] is False, f"search.{key} should be false"

    for key in (
        "knowledge_compilation",
        "graph_evolution_tracking",
        "ner_spacy_enabled",
    ):
        assert features[key] is False, f"features.{key} should be false"

    assert hybrid["fts_weight"] == pytest.approx(1.0)
    assert hybrid["semantic_weight"] == pytest.approx(1.0)
    assert hybrid["chunk_fts_weight"] == pytest.approx(0.8)
    assert hybrid["splade_weight"] == pytest.approx(0.6)
    assert hybrid["chunk_vec_weight"] == pytest.approx(0.5)
    assert hybrid["chunk_vec_enabled"] is True
    assert hybrid["rrf_k"] == 45
    assert "hybrid_splade_weight" not in search


def test_hybrid_with_chunk_vec_recovers_buried_long_doc_and_paraphrases() -> None:
    """Subprocess-isolated end-to-end check with real model2vec + chunk_vec_idx.

    Running in a clean subprocess prevents pytest conftest's _MockEmbeddingModel
    from shadowing the real minishlab/potion-base-8M backend (Hard Rule 20).
    """
    import subprocess

    script = r'''
import os, shutil, sqlite3, sys, tempfile
from pathlib import Path
REPO_ROOT = Path.cwd()
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "eval"))
from _fixtures import bootstrap_temp_db_clean, populate_eval_memory_indexes_batch, set_benchmark_env
from infra.embedding_search import chunk_memory
from rebuild_vec_index import rebuild_chunk_vec_index, rebuild_vec_index
from retrieval_benchmark import _insert_memory
from search.orchestrator import search_memories

set_benchmark_env()
tmpdir = Path(tempfile.mkdtemp(prefix="wave2_e2e_"))
db_path = tmpdir / "memory.db"
os.environ["MEMORY_DB_PATH"] = str(db_path)
os.environ["MEMORY_ESCAPE_HATCH"] = "ignore-stability;wave2-e2e-test;wave2_test;14400;60"

try:
    bootstrap_temp_db_clean(db_path)
    filler = (
        "During the quarterly platform planning meeting the engineering group reviewed routine calendar scheduling, "
        "office equipment budgets, lunch catering vendors, and badge renewal reminders.\n\n"
        "Conference travel approvals, laptop refresh cycles, parking permit allocations, and holiday support rotations "
        "were confirmed. No architectural changes were proposed during the first portion of the agenda.\n\n"
        "Stakeholders confirmed the standing Tuesday standup time and archived obsolete slide decks from last year. "
        "Facilities updated thermostat schedules across the third floor and restocked whiteboard markers in room B.\n\n"
    )
    docs = [
        ("sessions/long-q4-platform-notes", "sessions", ["platform"],
         filler * 2 + "Buried decision: the payment gateway webhook retries must use exponential backoff capped at 45 minutes with dead-letter queue alerts."),
        ("sessions/long-onboarding-log", "sessions", ["onboarding"],
         filler * 2 + "Buried fact: staging bastion SSH keys expire every eighteen hours and engineers renew short-lived certificates via step-ca."),
        ("decisions/adopt-saga-pattern", "decisions", ["architecture"],
         "We adopted the saga orchestration pattern for multi-step write transactions with rollback compensating actions."),
        ("lessons/docker-basics", "lessons", ["docker"],
         "Docker packages applications and dependencies into reproducible Linux containers for consistent deployment."),
        ("lessons/css-grid-layout", "lessons", ["css"],
         "Use CSS Grid with minmax and auto-fit for responsive two-dimensional page layouts without media queries."),
        ("lessons/postgres-vacuum-tuning", "lessons", ["postgres"],
         "Lower autovacuum_vacuum_scale_factor on large hot tables to prevent transaction ID wraparound and bloat."),
    ]
    items = []
    for nid, cat, tags, content in docs:
        _insert_memory(db_path, nid, cat, tags, content)
        items.append((nid, content, "", None))

    conn = sqlite3.connect(str(db_path), timeout=30.0)
    try:
        populate_eval_memory_indexes_batch(conn, items, use_llm_facts=False)
        for nid, _, _, content in docs:
            if len(content) > 600:
                conn.execute("DELETE FROM memory_chunks WHERE parent_id = ?", (nid,))
                for idx, ch in enumerate(chunk_memory(content)):
                    conn.execute(
                        "INSERT INTO memory_chunks (parent_id, chunk_idx, content, start_offset, end_offset, tenant_id) "
                        "VALUES (?, ?, ?, ?, ?, 'default')",
                        (nid, idx, ch["content"], ch["start_offset"], ch["end_offset"]),
                    )
        conn.execute("DELETE FROM memory_chunks_fts")
        conn.execute("INSERT INTO memory_chunks_fts (rowid, content) SELECT id, content FROM memory_chunks")
        conn.commit()
    finally:
        conn.close()

    rebuild_vec_index(str(db_path), force=True)
    rebuild_chunk_vec_index(str(db_path), force=True)

    os.environ["MEMORY_CHUNK_VEC_CHANNEL"] = "0"
    res_cv_off = search_memories(
        db_path, "short-lived developer tunnel access keys expiry",
        limit=5, include_global=True, rerank=False, include_facts=False,
        safety_wiring=False, tenant_id="default",
    )
    ids_cv_off = [r["id"] for r in res_cv_off.get("results", [])]

    os.environ["MEMORY_CHUNK_VEC_CHANNEL"] = "1"
    res_cv_on = search_memories(
        db_path, "short-lived developer tunnel access keys expiry",
        limit=5, include_global=True, rerank=False, include_facts=False,
        safety_wiring=False, tenant_id="default",
    )
    ids_cv_on = [r["id"] for r in res_cv_on.get("results", [])]
    assert "sessions/long-onboarding-log" in ids_cv_on[:3], f"chunk_vec missed buried doc: {ids_cv_on}"
    if "sessions/long-onboarding-log" in ids_cv_off:
        assert ids_cv_on.index("sessions/long-onboarding-log") <= ids_cv_off.index("sessions/long-onboarding-log"), (
            f"chunk_vec ON ranked buried doc worse than OFF: on={ids_cv_on}, off={ids_cv_off}"
        )

    res_fts = search_memories(
        db_path, "software containerisation packaging apps reproducibly",
        limit=5, mode="fts", light=True, include_global=True, rerank=False,
        include_facts=False, safety_wiring=False, tenant_id="default",
    )
    res_hyb = search_memories(
        db_path, "software containerisation packaging apps reproducibly",
        limit=5, mode="hybrid", include_global=True, rerank=False,
        include_facts=False, safety_wiring=False, tenant_id="default",
    )
    hyb_ids = [r["id"] for r in res_hyb.get("results", [])]
    fts_ids = [r["id"] for r in res_fts.get("results", [])]
    assert "lessons/docker-basics" in hyb_ids[:2], f"hybrid missed paraphrase: {hyb_ids} (fts={fts_ids})"
    print("OK", ids_cv_off[:3], ids_cv_on[:3], hyb_ids[:2])
finally:
    shutil.rmtree(tmpdir, ignore_errors=True)
'''
    env = os.environ.copy()
    env.pop("PYTEST_CURRENT_TEST", None)
    env.pop("MEMORY_EMBEDDING_DISABLED", None)
    env["MEMORY_CONFIG_PATH"] = str(REPO_ROOT / "memory.toml")
    env["KMP_DUPLICATE_LIB_OK"] = "TRUE"
    env["OMP_NUM_THREADS"] = "1"
    env["OBJC_DISABLE_INITIALIZE_FORK_SAFETY"] = "YES"
    env["HF_HUB_OFFLINE"] = "1"
    env["MEMORY_QUERY_CACHE"] = "0"
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"


def test_passes_score_threshold_and_fusion_handles_none_and_non_numeric_scores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fusion score threshold helper handles omitted/None/bad/non-finite scores safely."""
    from eval._fixtures import bootstrap_temp_db_clean
    from search.phases import fusion

    helper = fusion._passes_score_threshold
    assert helper({"id": "a"}, 0.25) is True
    assert helper({"id": "a", "score": None}, 0.25) is True
    assert helper({"id": "a", "score": 0.5}, 0.25) is True
    assert helper({"id": "a", "score": 0.1}, 0.25) is False
    assert helper({"id": "a", "score": True}, 0.25) is False
    assert helper({"id": "a", "score": "not-a-float"}, 0.25) is False
    assert helper({"id": "a", "score": float("nan")}, 0.25) is False
    assert helper({"id": "a", "score": float("inf")}, 0.25) is False
    assert helper({"id": "a", "score": float("-inf")}, 0.25) is False

    cfg_mod, reload_search_config = _pin_repo_config(monkeypatch)

    db_path = tmp_path / "memory.db"
    bootstrap_temp_db_clean(db_path)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "INSERT INTO memories (id, content, source_file, tags, category, created_at, "
            "updated_at, observed_at, pinned, importance, tenant_id, fitness_score, "
            "access_count, metadata) VALUES "
            "('lessons/fts-1', 'exact keyword', '', '[]', 'lessons', '2026-01-01', '2026-01-01', '2026-01-01', 0, 3, 'default', 0.5, 1, '{}'), "
            "('lessons/sem-none', 'none score', '', '[]', 'lessons', '2026-01-01', '2026-01-01', '2026-01-01', 0, 3, 'default', 0.5, 1, '{}'), "
            "('lessons/sem-bad', 'bad score', '', '[]', 'lessons', '2026-01-01', '2026-01-01', '2026-01-01', 0, 3, 'default', 0.5, 1, '{}'), "
            "('lessons/cv-none', 'chunk none', '', '[]', 'lessons', '2026-01-01', '2026-01-01', '2026-01-01', 0, 3, 'default', 0.5, 1, '{}'), "
            "('lessons/cv-nan', 'chunk nan', '', '[]', 'lessons', '2026-01-01', '2026-01-01', '2026-01-01', 0, 3, 'default', 0.5, 1, '{}')"
        )
        conn.commit()
        mock_es = mock.MagicMock()
        mock_es.search.return_value = [
            {"id": "lessons/sem-none", "score": None},
            {"id": "lessons/sem-bad", "score": "bad"},
        ]
        mock_es.search_chunks.return_value = [
            {"parent_id": "lessons/cv-none", "score": None},
            {"parent_id": "lessons/cv-nan", "score": float("nan")},
        ]
        fts_results = [
            ("lessons/fts-1", "exact keyword", "", "[]", "2026-01-01", -1.0, 0.5, 3, 0, None, "{}"),
        ]
        with mock.patch("infra._lazy_imports.get_embedding_search", return_value=mock_es), \
             mock.patch("search.phases.fusion._search_chunks_enhanced", return_value=[]):
            merged = fusion._hybrid_fusion(
                db=conn,
                results=fts_results,
                normalized_query="exact keyword",
                fts_query='"exact"',
                db_path=db_path,
                limit=10,
                repo_filter="",
            )
        ids = [r[0] for r in merged]
        assert "lessons/fts-1" in ids
        assert "lessons/sem-none" in ids
        assert "lessons/cv-none" in ids
        assert "lessons/sem-bad" not in ids
        assert "lessons/cv-nan" not in ids
    finally:
        conn.close()
        monkeypatch.undo()
        cfg_mod.reset_config()
        reload_search_config()


def test_search_config_coercion_and_bounds() -> None:
    """Coercion rejects bool/MagicMock/non-finite values and enforces bounds."""
    from search.config import _build_search_config, _coerce_bool, _coerce_float, _coerce_int

    assert _coerce_float(float("nan"), 0.25) == pytest.approx(0.25)
    assert _coerce_float(float("inf"), 0.25) == pytest.approx(0.25)
    assert _coerce_float(float("-inf"), 0.25) == pytest.approx(0.25)
    assert _coerce_float("1e400", 0.25) == pytest.approx(0.25)
    assert _coerce_float(True, 0.25) == pytest.approx(0.25)
    assert _coerce_float(mock.MagicMock(), 0.25) == pytest.approx(0.25)

    assert _coerce_int(float("inf"), 45) == 45
    assert _coerce_int(float("nan"), 45) == 45
    assert _coerce_int(True, 45) == 45
    assert _coerce_int(mock.MagicMock(), 45) == 45
    assert _coerce_int(12.0, 45) == 12

    assert _coerce_bool(1, False) is True
    assert _coerce_bool(0, True) is False
    assert _coerce_bool(2, True) is True
    assert _coerce_bool(-1, False) is False
    assert _coerce_bool("yes", False) is True
    assert _coerce_bool("off", True) is False
    assert _coerce_bool(mock.MagicMock(), True) is True

    bad_bounds = SimpleNamespace(
        hybrid_rrf_k=0,
        hybrid_semantic_overfetch=-2,
        hybrid_rank_proxy_scale=0.0,
        hybrid_fts_weight=-1.0,
        hybrid_semantic_weight=-0.5,
        hybrid_chunk_fts_weight=-0.2,
        hybrid_splade_weight=-0.1,
        hybrid_chunk_vec_weight=-0.3,
        embedding_score_threshold=float("nan"),
    )
    sc = _build_search_config(bad_bounds)
    assert sc.hybrid_rrf_k == 45
    assert sc.hybrid_semantic_overfetch == 8
    assert sc.hybrid_rank_proxy_scale == pytest.approx(30.0)
    assert sc.hybrid_fts_weight == pytest.approx(1.0)
    assert sc.hybrid_semantic_weight == pytest.approx(1.0)
    assert sc.hybrid_chunk_fts_weight == pytest.approx(0.8)
    assert sc.hybrid_splade_weight == pytest.approx(0.6)
    assert sc.hybrid_chunk_vec_weight == pytest.approx(0.5)
    assert sc.embedding_score_threshold == pytest.approx(0.25)

    mock_cfg = mock.MagicMock()
    sc_mock = _build_search_config(mock_cfg)
    assert sc_mock.rerank_half_life_days == pytest.approx(180.0)
    assert sc_mock.embedding_prefilter_enabled is True
    assert sc_mock.embedding_prefilter_k == 200
    assert sc_mock.embedding_prefilter_k_small == 50
    assert sc_mock.embedding_prefilter_k_large == 500


def test_legacy_search_hybrid_splade_weight_toml_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Legacy [search].hybrid_splade_weight falls back cleanly when [hybrid].splade_weight is absent."""
    from infra import config as cfg_mod

    monkeypatch.delenv("MEMORY_HYBRID_SPLADE_WEIGHT", raising=False)

    legacy_toml = tmp_path / "legacy.toml"
    legacy_toml.write_text("[search]\nhybrid_splade_weight = 0.35\n", encoding="utf-8")
    cfg = cfg_mod._build_config_from_toml(cfg_mod._read_toml(legacy_toml))
    assert cfg.hybrid.splade_weight == pytest.approx(0.35)

    both_toml = tmp_path / "both.toml"
    both_toml.write_text(
        "[search]\nhybrid_splade_weight = 0.35\n\n[hybrid]\nsplade_weight = 0.8\n",
        encoding="utf-8",
    )
    cfg_both = cfg_mod._build_config_from_toml(cfg_mod._read_toml(both_toml))
    assert cfg_both.hybrid.splade_weight == pytest.approx(0.8)

    monkeypatch.setenv("MEMORY_HYBRID_SPLADE_WEIGHT", "0.2")
    cfg_env = cfg_mod._build_config_from_toml(cfg_mod._read_toml(legacy_toml))
    assert cfg_env.hybrid.splade_weight == pytest.approx(0.2)


def test_search_chunks_via_index_guards_metric_nan_and_overshoot(tmp_path: Path) -> None:
    """_search_chunks_via_index rejects non-cosine indexes, skips NaN, and clamps [-1, 1]."""
    import numpy as np
    from eval._fixtures import bootstrap_temp_db_clean
    from infra.embedding_search import EmbeddingSearch

    db_path = tmp_path / "memory.db"
    bootstrap_temp_db_clean(db_path)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "INSERT INTO memories (id, content, source_file, tags, category, created_at, "
            "updated_at, observed_at, pinned, importance, tenant_id, fitness_score, "
            "access_count, metadata) VALUES "
            "('doc/over', 'overshoot', '', '[]', 'lessons', '2026-01-01', '2026-01-01', '2026-01-01', 0, 3, 'default', 0.5, 1, '{}'), "
            "('doc/nan', 'nan', '', '[]', 'lessons', '2026-01-01', '2026-01-01', '2026-01-01', 0, 3, 'default', 0.5, 1, '{}'), "
            "('doc/low', 'low', '', '[]', 'lessons', '2026-01-01', '2026-01-01', '2026-01-01', 0, 3, 'default', 0.5, 1, '{}')"
        )
        conn.execute(
            "INSERT INTO memory_chunk_vec_keys (key, chunk_id, parent_id) VALUES "
            "(1, 10, 'doc/over'), (2, 20, 'doc/nan'), (3, 30, 'doc/low')"
        )
        conn.commit()

        es = object.__new__(EmbeddingSearch)
        with mock.patch.object(es, "_ensure_model", return_value=True), \
             mock.patch.object(es, "_embed_query", return_value=np.zeros(4, dtype=np.float32)):
            non_cos = es._search_chunks_via_index(
                mock.MagicMock(),
                {"n_vectors": 3, "metric": "l2"},
                conn,
                "q",
                limit=3,
                tenant_id="default",
                include_global=True,
            )
            assert non_cos is None

            fake_matches = SimpleNamespace(
                keys=np.array([2, 1, 3], dtype=np.int64),
                distances=np.array([float("nan"), -0.02, 2.05], dtype=np.float32),
            )
            fake_idx = mock.MagicMock()
            fake_idx.search.return_value = fake_matches
            ranked = es._search_chunks_via_index(
                fake_idx,
                {"n_vectors": 3, "metric": "cosine"},
                conn,
                "q",
                limit=3,
                tenant_id="default",
                include_global=True,
            )
        assert ranked is not None
        assert [r["parent_id"] for r in ranked] == ["doc/over", "doc/low"]
        assert ranked[0]["score"] == pytest.approx(1.0)
        assert ranked[1]["score"] == pytest.approx(-1.0)
    finally:
        conn.close()


def test_supplementary_base_rank_guards_dicts_and_non_finite() -> None:
    """_supplementary_base_rank skips dict rows, non-numeric, bool, and non-finite ranks."""
    from search.phases.kg_traversal import _supplementary_base_rank

    rows = [
        {"a": 1, "b": 2, "c": 3, "d": 4, "e": 5, "f": 6},
        ("short",),
        ("id", "c", "s", "t", "d", float("nan")),
        ("id", "c", "s", "t", "d", float("inf")),
        ("id", "c", "s", "t", "d", "bad"),
        ("id", "c", "s", "t", "d", True),
        ("id", "c", "s", "t", "d", -4.2),
        ("id", "c", "s", "t", "d", -1.5),
    ]
    assert _supplementary_base_rank(rows) == pytest.approx(-1.5)
    assert _supplementary_base_rank([{"a": 1, "b": 2, "c": 3, "d": 4, "e": 5, "f": 6}]) == pytest.approx(0.0)


def test_is_chunk_vec_enabled_handles_empty_whitespace_and_bool_coercion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Empty/whitespace env var falls back to SearchConfig coerced via _coerce_bool."""
    from search.phases.fusion import _is_chunk_vec_enabled

    monkeypatch.setenv("MEMORY_CHUNK_VEC_CHANNEL", "")
    assert _is_chunk_vec_enabled(SimpleNamespace(hybrid_chunk_vec_enabled=True)) is True
    monkeypatch.setenv("MEMORY_CHUNK_VEC_CHANNEL", "   ")
    assert _is_chunk_vec_enabled(SimpleNamespace(hybrid_chunk_vec_enabled=False)) is False

    monkeypatch.delenv("MEMORY_CHUNK_VEC_CHANNEL", raising=False)
    assert _is_chunk_vec_enabled(SimpleNamespace(hybrid_chunk_vec_enabled=0)) is False
    assert _is_chunk_vec_enabled(SimpleNamespace(hybrid_chunk_vec_enabled="false")) is False
    assert _is_chunk_vec_enabled(SimpleNamespace(hybrid_chunk_vec_enabled=mock.MagicMock())) is True


def test_resolve_backlink_tenant_strips_whitespace() -> None:
    """Whitespace-only tenant_id falls back cleanly; padded tenant_id is stripped."""
    from save.backlinks import _resolve_backlink_tenant

    conn = sqlite3.connect(":memory:")
    try:
        assert _resolve_backlink_tenant(conn, "  acme  ") == "acme"
        assert _resolve_backlink_tenant(conn, "   ") == "default"
        conn.create_function("tenant_id", 0, lambda: "udf-tenant")
        assert _resolve_backlink_tenant(conn, "   ") == "udf-tenant"
    finally:
        conn.close()
