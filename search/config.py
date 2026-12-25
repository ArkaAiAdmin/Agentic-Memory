"""Typed, validated view of the search-relevant subset of ``MemoryConfig``.

Historically the search pipeline performed 8+ independent ``get_config()``
lookups — one per ``_get_*`` getter — each with its own ad-hoc fallback and
JSON parse.  ``SearchConfig`` collapses that into a single pydantic model
built once per process via :func:`get_search_config`.

Every default mirrors the prior ``_get_*`` getter fallbacks exactly, so a
default config produces identical behaviour.  Values are sourced from the
live ``MemoryConfig`` singleton; if a field is missing or unreadable the
prior fallback is used.
"""

from __future__ import annotations

import json
import logging
import math
import threading
from typing import Any, Optional

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

# Mirrors the prior ``_RERANK_WEIGHTS`` module constant in search/scoring.py.
_DEFAULT_RERANK_WEIGHTS: dict[str, float] = {
    "bm25": 0.40,
    "fitness": 0.20,
    "importance": 0.15,
    "pinned": 0.10,
    "recency": 0.10,
    "tag_match": 0.05,
}


class SearchConfig(BaseModel):
    """Search-relevant config, validated and typed.

    Field defaults are the canonical fallbacks used before this model
    existed.  Do not change a default without also updating the matching
    ``_get_*`` getter it replaced (and its test).
    """

    rerank_weights: dict[str, float] = Field(
        default_factory=lambda: dict(_DEFAULT_RERANK_WEIGHTS)
    )
    strong_bm25_threshold: float = 0.95
    rerank_half_life_days: float = 180.0
    cross_encoder_blend: float = 0.6
    late_interaction_blend: float = 0.3
    ce_blend: float = 0.85
    ce_chunk_blend: float = 0.7
    embedding_score_threshold: float = 0.25
    embedding_prefilter_enabled: bool = True
    embedding_prefilter_k: int = 200
    # Adaptive: these scale with corpus size for better precision/recall tradeoff
    embedding_prefilter_k_small: int = 50     # for corpora < 1000 notes
    embedding_prefilter_k_large: int = 500    # for corpora > 10000 notes
    embedding_threshold_small: float = 0.35   # higher threshold for small corpora (less noise)
    embedding_threshold_large: float = 0.20   # lower threshold for large corpora (more recall)
    # RRF & hybrid fusion channel weights (forwarded from MemoryConfig.hybrid)
    hybrid_fts_weight: float = 1.0
    hybrid_semantic_weight: float = 1.0
    hybrid_chunk_fts_weight: float = 0.8
    hybrid_splade_weight: float = 0.6
    hybrid_chunk_vec_weight: float = 0.5
    hybrid_chunk_vec_enabled: bool = True
    hybrid_rrf_k: int = 45
    hybrid_semantic_overfetch: int = 8
    hybrid_rank_proxy_scale: float = 30.0
    temporal_decay_weight: float = 0.15
    entity_boost_factor: float = 1.15
    inference_embedding_downweight: float = 0.3
    temporal_compare_boost: float = 1.1
    hybrid_sem_boost_threshold: int = 0  # 0 = disabled; set >0 to boost semantic when FTS < threshold
    search_compute_budget_ms: float = 200.0


def _coerce_float(value: Any, default: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, str, bytes)):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return parsed if math.isfinite(parsed) else default


def _coerce_nonneg_float(value: Any, default: float) -> float:
    parsed = _coerce_float(value, default)
    return parsed if parsed >= 0.0 else default


def _coerce_int(value: Any, default: int) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float, str, bytes)):
        return default
    if isinstance(value, float) and not math.isfinite(value):
        return default
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _coerce_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
    return default


def _build_search_config(cfg: object = None) -> SearchConfig:
    """Construct a ``SearchConfig`` from the live ``MemoryConfig``.

    Preserves the exact fallback semantics of the legacy ``_get_*`` getters:
    a missing/unreadable field falls back to its canonical default rather
    than raising.
    """
    if cfg is None:
        try:
            from infra._lazy_imports import get_config

            cfg = get_config()
        except Exception as e:  # pragma: no cover - defensive
            logger.warning("get_config() unavailable; using SearchConfig defaults: %s", e)
            return SearchConfig()

    # rerank_weights: empty/None -> default dict (mirrors _get_rerank_weights).
    rerank_weights = _DEFAULT_RERANK_WEIGHTS
    try:
        raw = getattr(cfg, "rerank_weights", None)
        if raw:
            parsed = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
            if isinstance(parsed, dict):
                rerank_weights = {k: float(v) for k, v in parsed.items()}
    except Exception:
        rerank_weights = _DEFAULT_RERANK_WEIGHTS

    # rerank_half_life_days: legacy nested path rerank.half_life_days fallback.
    _missing = object()
    try:
        _raw_hl = getattr(cfg, "rerank_half_life_days", _missing)
    except Exception:
        _raw_hl = _missing
    rerank_half_life_days = _coerce_float(_raw_hl, float("nan"))
    if not math.isfinite(rerank_half_life_days):
        try:
            _rerank = getattr(cfg, "rerank", None)
            _raw_nested_hl = getattr(_rerank, "half_life_days", _missing) if _rerank is not None else _missing
        except Exception:
            _raw_nested_hl = _missing
        rerank_half_life_days = _coerce_float(_raw_nested_hl, 180.0)

    hybrid_rrf_k = _coerce_int(getattr(cfg, "hybrid_rrf_k", 45), 45)
    if hybrid_rrf_k < 1:
        hybrid_rrf_k = 45
    hybrid_semantic_overfetch = _coerce_int(
        getattr(cfg, "hybrid_semantic_overfetch", 8), 8
    )
    if hybrid_semantic_overfetch < 1:
        hybrid_semantic_overfetch = 8
    hybrid_rank_proxy_scale = _coerce_float(
        getattr(cfg, "hybrid_rank_proxy_scale", 30.0), 30.0
    )
    if hybrid_rank_proxy_scale <= 0.0:
        hybrid_rank_proxy_scale = 30.0

    return SearchConfig(
        rerank_weights=rerank_weights,
        strong_bm25_threshold=_coerce_float(
            getattr(cfg, "strong_bm25_threshold", 0.95), 0.95
        ),
        rerank_half_life_days=rerank_half_life_days,
        cross_encoder_blend=_coerce_float(
            getattr(cfg, "cross_encoder_blend", 0.6), 0.6
        ),
        late_interaction_blend=_coerce_float(
            getattr(cfg, "late_interaction_blend", 0.3), 0.3
        ),
        ce_blend=_coerce_float(getattr(cfg, "ce_blend", 0.85), 0.85),
        ce_chunk_blend=_coerce_float(getattr(cfg, "ce_chunk_blend", 0.7), 0.7),
        embedding_score_threshold=_coerce_float(
            getattr(cfg, "embedding_score_threshold", 0.25), 0.25
        ),
        embedding_prefilter_enabled=_coerce_bool(
            getattr(cfg, "embedding_prefilter_enabled", True), True
        ),
        embedding_prefilter_k=_coerce_int(
            getattr(cfg, "embedding_prefilter_k", 200), 200
        ),
        temporal_decay_weight=_coerce_float(
            getattr(cfg, "temporal_decay_weight", 0.15), 0.15
        ),
        entity_boost_factor=_coerce_float(
            getattr(cfg, "entity_boost_factor", 1.15), 1.15
        ),
        inference_embedding_downweight=_coerce_float(
            getattr(cfg, "inference_embedding_downweight", 0.3), 0.3
        ),
        embedding_prefilter_k_small=_coerce_int(
            getattr(cfg, "embedding_prefilter_k_small", 50), 50
        ),
        embedding_prefilter_k_large=_coerce_int(
            getattr(cfg, "embedding_prefilter_k_large", 500), 500
        ),
        embedding_threshold_small=_coerce_float(
            getattr(cfg, "embedding_threshold_small", 0.35), 0.35
        ),
        embedding_threshold_large=_coerce_float(
            getattr(cfg, "embedding_threshold_large", 0.20), 0.20
        ),
        hybrid_fts_weight=_coerce_nonneg_float(
            getattr(cfg, "hybrid_fts_weight", 1.0), 1.0
        ),
        hybrid_semantic_weight=_coerce_nonneg_float(
            getattr(cfg, "hybrid_semantic_weight", 1.0), 1.0
        ),
        hybrid_chunk_fts_weight=_coerce_nonneg_float(
            getattr(cfg, "hybrid_chunk_fts_weight", 0.8), 0.8
        ),
        hybrid_splade_weight=_coerce_nonneg_float(
            getattr(cfg, "hybrid_splade_weight", 0.6), 0.6
        ),
        hybrid_chunk_vec_weight=_coerce_nonneg_float(
            getattr(cfg, "hybrid_chunk_vec_weight", 0.5), 0.5
        ),
        hybrid_chunk_vec_enabled=_coerce_bool(
            getattr(cfg, "hybrid_chunk_vec_enabled", True), True
        ),
        hybrid_rrf_k=hybrid_rrf_k,
        hybrid_semantic_overfetch=hybrid_semantic_overfetch,
        hybrid_rank_proxy_scale=hybrid_rank_proxy_scale,
        hybrid_sem_boost_threshold=_coerce_int(
            getattr(cfg, "hybrid_sem_boost_threshold", 0), 0
        ),
        search_compute_budget_ms=_coerce_float(
            getattr(cfg, "search_compute_budget_ms", 200.0), 200.0
        ),
    )


_cache: Optional[SearchConfig] = None
_cache_cfg_ref: object = None
_lock = threading.Lock()


def _current_raw_config() -> object:
    try:
        from infra._lazy_imports import get_config

        return get_config()
    except Exception:
        return None


def get_search_config() -> SearchConfig:
    """Return the process-wide ``SearchConfig``.

    Rebuilds only when the underlying ``MemoryConfig`` singleton changes
    (by object identity while retaining a reference to prevent CPython
    ``id()`` reuse across ephemeral test configs), which covers test
    re-patching and any future hot-reload. In production ``get_config()``
    is a stable singleton, so this returns a cached instance after the
    first call.
    """
    global _cache, _cache_cfg_ref
    cfg = _current_raw_config()
    if _cache is None or cfg is not _cache_cfg_ref:
        with _lock:
            cfg = _current_raw_config()
            if _cache is None or cfg is not _cache_cfg_ref:
                _cache = _build_search_config(cfg)
                _cache_cfg_ref = cfg
    return _cache


def reload_search_config() -> SearchConfig:
    """Force a rebuild of the cached ``SearchConfig``.

    Call this from the config hot-reload path so the cached view tracks a
    reloaded ``MemoryConfig``.
    """
    global _cache, _cache_cfg_ref
    with _lock:
        try:
            from infra._lazy_imports import get_config

            cfg = get_config()
        except Exception:
            cfg = None
        _cache = _build_search_config(cfg)
        _cache_cfg_ref = cfg
    return _cache
