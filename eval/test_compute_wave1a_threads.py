"""Targeted unit tests for Kernel Wave 1A thread clamps, usearch threads, and runner sizing."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CLAMP_VARS = {
    "RAYON_NUM_THREADS": "1",
    "OMP_NUM_THREADS": "1",
    "OPENBLAS_NUM_THREADS": "1",
    "MKL_NUM_THREADS": "1",
    "VECLIB_MAXIMUM_THREADS": "1",
    "NUMEXPR_NUM_THREADS": "1",
    "TOKENIZERS_PARALLELISM": "false",
}


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in CLAMP_VARS}
    if extra:
        env.update(extra)
    return env


@pytest.mark.parametrize("module_name", ["memory_mcp", "cli", "background.auto_save"])
def test_entrypoint_sets_thread_clamp_defaults(module_name: str) -> None:
    keys = list(CLAMP_VARS)
    code = (
        f"import json, os, {module_name}; "
        f"print(json.dumps({{k: os.environ.get(k) for k in {keys!r}}}))"
    )
    out = subprocess.check_output(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        env=_clean_env(),
        text=True,
        timeout=30,
    )
    assert json.loads(out.strip().splitlines()[-1]) == CLAMP_VARS


def test_memory_mcp_preserves_explicit_thread_override() -> None:
    out = subprocess.check_output(
        [
            sys.executable,
            "-c",
            "import json, os, memory_mcp; "
            "print(json.dumps({'rayon': os.environ.get('RAYON_NUM_THREADS'), "
            "'tok': os.environ.get('TOKENIZERS_PARALLELISM')}))",
        ],
        cwd=str(REPO_ROOT),
        env=_clean_env({"RAYON_NUM_THREADS": "4", "TOKENIZERS_PARALLELISM": "true"}),
        text=True,
        timeout=30,
    )
    assert json.loads(out.strip().splitlines()[-1]) == {"rayon": "4", "tok": "true"}


def test_resolve_usearch_add_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    from infra.vector_store import _resolve_usearch_add_threads

    monkeypatch.delenv("MEMORY_USEARCH_THREADS", raising=False)
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "dummy::test")
    assert _resolve_usearch_add_threads() == 1

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("SUITE_WORKERS", "4")
    assert _resolve_usearch_add_threads() == 1

    monkeypatch.delenv("SUITE_WORKERS", raising=False)
    with patch("os.cpu_count", return_value=15):
        assert _resolve_usearch_add_threads() == 4
    with patch("os.cpu_count", return_value=3):
        assert _resolve_usearch_add_threads() == 1
    with patch("os.cpu_count", return_value=9):
        assert _resolve_usearch_add_threads() == 3

    monkeypatch.setenv("MEMORY_USEARCH_THREADS", "2")
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "dummy::test")
    assert _resolve_usearch_add_threads() == 2

    monkeypatch.setenv("MEMORY_USEARCH_THREADS", "not-a-number")
    assert _resolve_usearch_add_threads() == 1


def test_usearch_vector_store_passes_explicit_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    import infra.vector_store as vs

    fake_idx = MagicMock()
    fake_idx.size = 1
    fake_matches = MagicMock()
    fake_matches.keys.tolist.return_value = [1]
    fake_matches.distances.tolist.return_value = [0.0]
    fake_idx.search.return_value = fake_matches

    monkeypatch.setattr(vs, "_build_usearch_index", lambda ndim, metric: fake_idx)
    monkeypatch.setenv("MEMORY_USEARCH_THREADS", "2")

    store = vs.USearchVectorStore(ndim=2, metric="cos")
    store.add(1, [1.0, 0.0])
    fake_idx.add.assert_called_once()
    assert fake_idx.add.call_args.kwargs["threads"] == 1

    hits = store.search([1.0, 0.0], 1)
    assert len(hits) == 1
    fake_idx.search.assert_called_once()
    assert fake_idx.search.call_args.kwargs["threads"] == 1


def test_all_usearch_search_and_add_sites_specify_threads() -> None:
    targets = {
        REPO_ROOT / "infra" / "embedding_search.py": {"search"},
        REPO_ROOT / "infra" / "vector_store.py": {"add", "search"},
        REPO_ROOT / "rebuild_vec_index.py": {"add"},
    }
    for path, methods in targets.items():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if node.func.attr not in methods:
                continue
            target = node.func.value
            is_idx_target = (
                (isinstance(target, ast.Name) and target.id in {"idx", "index"})
                or (isinstance(target, ast.Attribute) and target.attr == "_idx")
            )
            if is_idx_target:
                kw_names = {kw.arg for kw in node.keywords}
                assert "threads" in kw_names, (
                    f"{path.name}:{node.lineno} calls {node.func.attr} without threads="
                )


def test_memory_mcp_imports_only_stdlib_before_env_clamps() -> None:
    src = (REPO_ROOT / "memory_mcp.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    stdlib = sys.stdlib_module_names
    seen_setdefault = False
    for node in tree.body:
        if (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Attribute)
            and node.value.func.attr == "setdefault"
        ):
            seen_setdefault = True
            continue
        if not seen_setdefault:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] in stdlib, alias.name
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                assert node.module.split(".")[0] in stdlib, node.module
    assert seen_setdefault
    assert 'setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")' in src
    assert 'setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")' in (
        REPO_ROOT / "cli.py"
    ).read_text(encoding="utf-8")


def test_run_full_suite_worker_shard_and_env_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    from eval import run_full_suite as rfs

    with patch("os.cpu_count", return_value=15):
        assert rfs._resolve_default_workers({}) == 7
        assert rfs._resolve_default_workers({"T3CODE_THREAD_ID": "abc"}) == 4
        assert rfs._resolve_default_workers({"T3_ACP_MCP_ENDPOINT": "unix://x"}) == 4
        assert rfs._resolve_default_workers({"ANTIGRAVITY_APP_DATA_DIR": "/tmp"}) == 4
        assert rfs._resolve_default_workers({"T3_AGENT": "1"}) == 4

    with patch("os.cpu_count", return_value=10):
        assert rfs._resolve_default_workers({}) == 5

    with patch("os.cpu_count", return_value=20):
        assert rfs._resolve_default_workers({}) == 8

    with patch("os.cpu_count", return_value=2):
        assert rfs._resolve_default_workers({}) == 4

    with patch("os.cpu_count", return_value=None):
        assert rfs._resolve_default_workers({}) == 4

    assert rfs._resolve_num_shards(0, 5, True) == 0
    assert rfs._resolve_num_shards(100, 5, True) == 10
    assert rfs._resolve_num_shards(100, 5, False) == 15
    assert rfs._resolve_num_shards(7, 5, False) == 7
    assert rfs._resolve_shard_timeout(10) == 150
    assert rfs._resolve_shard_timeout(52) == 208

    monkeypatch.delenv("MEMORY_SQLITE_CACHE_SIZE", raising=False)
    monkeypatch.delenv("MEMORY_SQLITE_MMAP_SIZE", raising=False)
    env = rfs._build_base_env()
    assert env["MEMORY_SQLITE_CACHE_SIZE"] == "-2000"
    assert env["MEMORY_SQLITE_MMAP_SIZE"] == "0"
    assert env["RAYON_NUM_THREADS"] == "1"

    monkeypatch.setenv("MEMORY_SQLITE_CACHE_SIZE", "-8000")
    monkeypatch.setenv("MEMORY_SQLITE_MMAP_SIZE", "1048576")
    env_override = rfs._build_base_env()
    assert env_override["MEMORY_SQLITE_CACHE_SIZE"] == "-8000"
    assert env_override["MEMORY_SQLITE_MMAP_SIZE"] == "1048576"

    assert rfs._resolve_include_slow(["run_full_suite.py"], {}) is False
    assert rfs._resolve_include_slow(["run_full_suite.py"], {"INCLUDE_SLOW": "1"}) is True
    assert rfs._resolve_include_slow(["run_full_suite.py", "--fast"], {"INCLUDE_SLOW": "1"}) is False
    assert rfs._resolve_include_slow(["run_full_suite.py", "-m", "not slow"], {"INCLUDE_SLOW": "1"}) is False
    assert rfs._resolve_include_slow(["run_full_suite.py", "-m=not slow"], {"INCLUDE_SLOW": "1"}) is False
    assert rfs._resolve_include_slow(["run_full_suite.py", "--include-slow"], {"INCLUDE_SLOW": "0"}) is True
    assert rfs._resolve_include_slow(["run_full_suite.py"], {"INCLUDE_SLOW": "0"}) is False


def test_longmemeval_embedding_override_not_clobbered_by_ensure_model() -> None:
    src = (REPO_ROOT / "eval" / "longmemeval_s" / "run_eval_main_pipeline.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(src)
    # Confirm override assigns all required attributes and default branch calls _ensure_model()
    for attr in ("es.np", "es.model", "es._model_id", "es._model_revision", "es.is_transformer", "es._model_loaded"):
        assert f"{attr} =" in src, f"missing {attr} assignment in run_eval_main_pipeline.py"
    assert "_emb_model.dim = _emb_model.get_embedding_dimension()" in src
    assert "es._ensure_model()" in src

    # Behavioral check on real EmbeddingSearch: once those fields are set, _ensure_model() does not call _load_model()
    import numpy as np
    from infra.embedding_search import EmbeddingSearch

    es = EmbeddingSearch()

    class _FakeST:
        dim = 1024
        model_id = "BAAI/bge-m3"

        def get_embedding_dimension(self) -> int:
            return 1024

    fake_st = _FakeST()
    es.np = np
    es.model = fake_st
    es._model_id = "BAAI/bge-m3"
    es._model_revision = "BAAI/bge-m3"
    es.is_transformer = True
    es._model_load_failed = False
    es._model_loaded = True
    with patch.object(es, "_load_model", side_effect=AssertionError("must not clobber")):
        assert es._ensure_model() is True
    assert es.model is fake_st
    assert es._effective_model_revision() == "BAAI/bge-m3"
    assert tree is not None


def test_fixtures_template_hash_and_stale_cleanup_and_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import time
    from eval import _fixtures

    # 1. _compute_migrations_hash reacts to infra/db_migrations.py changes
    fake_root = tmp_path / "repo"
    (fake_root / "migrations").mkdir(parents=True)
    (fake_root / "migrations" / "001.sql").write_text("CREATE TABLE t(id INT);", encoding="utf-8")
    (fake_root / "fact").mkdir(parents=True)
    (fake_root / "fact" / "fact_schema.py").write_text("X = 1\n", encoding="utf-8")
    (fake_root / "infra").mkdir(parents=True)
    db_mig = fake_root / "infra" / "db_migrations.py"
    db_mig.write_text("def run_schema_setup(conn): pass\n", encoding="utf-8")
    monkeypatch.setattr(_fixtures, "_REPO_ROOT", fake_root)
    monkeypatch.setattr(_fixtures, "_MIGRATIONS_DIR", fake_root / "migrations")
    h1 = _fixtures._compute_migrations_hash()
    db_mig.write_text("def run_schema_setup(conn): conn.execute('SELECT 1')\n", encoding="utf-8")
    h2 = _fixtures._compute_migrations_hash()
    assert len(h1) == 64 and h1 != h2

    # 2. _cleanup_stale_templates skips files newer than min_age_s
    fresh = tmp_path / f"{_fixtures._TEMPLATE_PREFIX}fresh00000000000.db"
    old = tmp_path / f"{_fixtures._TEMPLATE_PREFIX}old0000000000000.db"
    keep = tmp_path / f"{_fixtures._TEMPLATE_PREFIX}keep000000000000.db"
    for p in (fresh, old, keep):
        p.write_bytes(b"sqlite")
    old_mtime = time.time() - 7200.0
    os.utime(old, (old_mtime, old_mtime))
    _fixtures._cleanup_stale_templates(tmp_path, keep.name, min_age_s=3600.0)
    assert fresh.exists()
    assert keep.exists()
    assert not old.exists()

    # 3. _clone_template_db retries once on FileNotFoundError
    real_tpl = tmp_path / "tpl.db"
    real_tpl.write_bytes(b"ok")
    calls = {"n": 0}

    def _fake_get():
        calls["n"] += 1
        return tmp_path / "missing.db" if calls["n"] == 1 else real_tpl

    monkeypatch.setattr(_fixtures, "_get_or_create_template_db", _fake_get)
    out = _fixtures._clone_template_db(tmp_path / "cloned.db")
    assert calls["n"] == 2
    assert out.read_bytes() == b"ok"
