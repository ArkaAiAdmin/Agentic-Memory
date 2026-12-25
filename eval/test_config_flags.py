"""Unit tests for Gate 7A config flag wiring, dead-key removal, and SSOT checks."""

from __future__ import annotations

import tomllib
from pathlib import Path
from unittest.mock import patch

import pytest

from infra import config as cfg_mod

REPO_ROOT = Path(__file__).resolve().parent.parent

DEAD_TOML_KEYS = (
    ("search", "colbert_model"),
    ("search", "colbert_blend"),
    ("search", "colbert_max_candidates"),
    ("search", "colbert_min_query_tokens"),
    ("search", "splade_model"),
    ("search", "answer_rerank_blend"),
    ("search", "ctr_min_interactions"),
    ("memory", "auth", "sso", "default_tenant"),
)


def _load_repo_toml() -> dict:
    return tomllib.loads((REPO_ROOT / "memory.toml").read_text(encoding="utf-8"))


def test_repo_toml_preserves_model2vec_embedding_config() -> None:
    """Gate 6A: repo memory.toml keeps model2vec potion-base-8M defaults."""
    data = _load_repo_toml()
    emb = data.get("embedding", {})
    assert emb.get("backend") == "model2vec"
    assert emb.get("model_id") == "minishlab/potion-base-8M"


def test_dead_keys_removed_from_repo_toml() -> None:
    """All 8 genuinely dead keys from DC-013/BS-013 are removed from memory.toml."""
    data = _load_repo_toml()
    present = []
    for path in DEAD_TOML_KEYS:
        cur = data
        found = True
        for part in path:
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                found = False
                break
        if found:
            present.append(".".join(path))
    assert not present, f"Dead keys still present in memory.toml: {present}"


def test_auto_save_async_enabled_wired_from_toml_and_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """auto_save.async_enabled is parsed from TOML and overridden by MEMORY_ASYNC_AUTOSAVE."""
    toml_path = tmp_path / "memory.toml"
    toml_path.write_text("[auto_save]\nasync_enabled = false\n", encoding="utf-8")
    monkeypatch.delenv("MEMORY_ASYNC_AUTOSAVE", raising=False)
    toml_data = cfg_mod._read_toml(toml_path)
    cfg = cfg_mod._build_config_from_toml(toml_data)
    assert cfg.auto_save.async_enabled is False
    assert cfg.auto_save_async_enabled is False

    monkeypatch.setenv("MEMORY_ASYNC_AUTOSAVE", "1")
    cfg_env = cfg_mod._build_config_from_toml(toml_data)
    assert cfg_env.auto_save.async_enabled is True
    assert cfg_env.auto_save_async_enabled is True


def test_hybrid_chunk_fts_weight_wired_from_toml_and_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """hybrid.chunk_fts_weight is parsed from TOML and overridden by MEMORY_HYBRID_CHUNK_FTS_WEIGHT."""
    toml_path = tmp_path / "memory.toml"
    toml_path.write_text("[hybrid]\nchunk_fts_weight = 1.25\n", encoding="utf-8")
    monkeypatch.delenv("MEMORY_HYBRID_CHUNK_FTS_WEIGHT", raising=False)
    toml_data = cfg_mod._read_toml(toml_path)
    cfg = cfg_mod._build_config_from_toml(toml_data)
    assert cfg.hybrid.chunk_fts_weight == pytest.approx(1.25)
    assert cfg.hybrid_chunk_fts_weight == pytest.approx(1.25)

    monkeypatch.setenv("MEMORY_HYBRID_CHUNK_FTS_WEIGHT", "0.4")
    cfg_env = cfg_mod._build_config_from_toml(toml_data)
    assert cfg_env.hybrid.chunk_fts_weight == pytest.approx(0.4)
    assert cfg_env.hybrid_chunk_fts_weight == pytest.approx(0.4)


def test_log_llm_extraction_resolution_reuses_read_toml_cache() -> None:
    """_log_llm_extraction_resolution uses _read_toml instead of re-opening TOML directly."""
    with patch.object(cfg_mod, "_read_toml", return_value={"features": {"llm_extraction": True}}) as mock_read:
        cfg_mod._log_llm_extraction_resolution()
    mock_read.assert_called_once_with(cfg_mod._TOML_PATH)


def test_feature_flags_include_toml_path() -> None:
    """Every entry in get_feature_flags() exposes a non-empty toml_path."""
    flags = cfg_mod.get_feature_flags()
    assert flags
    missing = [name for name, meta in flags.items() if not meta.get("toml_path")]
    assert not missing, f"Feature flags missing toml_path: {missing}"


def test_audit_config_flags_rejects_empty_introspection() -> None:
    """S1-P1-2: audit_config_flags fails closed on empty get_feature_flags()."""
    from scripts import audit_config_flags as acf

    errors = acf._validate_flags({}, {})
    assert errors
    assert "empty" in errors[0].lower()
    inv_errors = acf._check_inventory("# Header\n\n| Flag | Env | TOML | Cur | Def | Status |\n|---|---|---|---|---|---|\n")
    assert inv_errors


def test_audit_config_flags_rejects_blank_env_var_and_whitespace_toml_path() -> None:
    """S1-P1-2: reject missing/'—' env_var, whitespace toml_path, and unknown TOML keys."""
    from scripts import audit_config_flags as acf

    toml_data = {"features": {"ok_flag": True}}
    flags = {
        "bad_env": {"env_var": "—", "toml_path": "features.ok_flag", "value": True, "default": True},
        "blank_toml": {"env_var": "MEMORY_BLANK", "toml_path": "   ", "value": True, "default": True},
        "missing_toml": {"env_var": "MEMORY_MISS", "toml_path": "features.nope", "value": True, "default": True},
    }
    errors = acf._validate_flags(flags, toml_data)
    assert any("bad_env" in e and "env_var" in e for e in errors), errors
    assert any("blank_toml" in e and "toml_path" in e for e in errors), errors
    assert any("missing_toml" in e and "memory.toml" in e for e in errors), errors

    ws_row = "| `ws_flag` | `MEMORY_WS` | `   ` | `True` | `True` | Safe / Active |"
    row_errors = acf._check_inventory(ws_row)
    assert any("ws_flag" in e and "toml_path" in e for e in row_errors), row_errors
    env_row = "| `no_env` | `—` | `features.ok_flag` | `True` | `True` | Safe / Active |"
    env_errors = acf._check_inventory(env_row)
    assert any("no_env" in e and "env_var" in e for e in env_errors), env_errors


def test_audit_config_flags_check_fails_on_stale_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S1-P1-2: --check fails when docs/config-flag-inventory.md differs from generated output."""
    from scripts import audit_config_flags as acf

    stale = tmp_path / "config-flag-inventory.md"
    stale.write_text("# stale inventory\n", encoding="utf-8")
    monkeypatch.setattr(acf, "INVENTORY_PATH", stale)
    assert acf.main(["--check"]) == 1

    fresh = acf.generate_inventory() + "\n"
    stale.write_text(fresh, encoding="utf-8")
    assert acf.main(["--check"]) == 0


def test_temporal_kg_llm_tier_and_reconciled_keys_in_repo_toml() -> None:
    """S1-P2-5: all feature flag toml_paths exist in memory.toml and env var names match."""
    from scripts import audit_config_flags as acf

    toml_data = _load_repo_toml()
    flags = cfg_mod.get_feature_flags()
    assert flags["temporal_kg_llm_tier"]["env_var"] == "MEMORY_TEMPORAL_KG_LLM_TIER"
    assert flags["llm_allow_remote_code"]["toml_path"] == "features.llm_allow_remote_code"
    assert acf._validate_flags(flags, toml_data) == []


def test_infra_config_uses_stdlib_tomllib_without_tomli_fallback() -> None:
    """S2-P2-2: infra/config.py imports stdlib tomllib directly (no tomli fallback)."""
    src = (REPO_ROOT / "infra" / "config.py").read_text(encoding="utf-8")
    assert "import tomli" not in src
    assert "import tomllib\n" in src
