"""Post-rank enrichment for the search pipeline (Phase 9b).

Enrichment runs after the Cross-Encoder (CE) reranking stage and attaches
KG/semantic signals that the CE model cannot see.  The four enrichment
factors -- concept boost, centrality boost, Jaccard-surprise penalty, and
temporal decay -- fold into ``display_score`` so the user-visible score
reflects these signals, while ``final_score`` stays locked to the CE ranking
per the RANK-FIRST LOCK design.

This is a deliberate engineering choice: the CE reranker (ms-marco-MiniLM)
operates on raw text similarity and has no access to knowledge-graph
structure, entity overlap, or neural-forget curves.  Enrichment signals are
exposed in the display envelope without perturbing the CE ranking order.

``final_score`` is immutable post-CE and is not mutated by enrichment.
``display_score`` is the user-visible enriched score and is always computed.
``final_score`` is mutated to influence ranking.  Both are available in the
result envelope for downstream consumers.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from collections import OrderedDict
from typing import Any, Optional

logger = logging.getLogger(__name__)

_enrichment_maps_local = threading.local()

_ENRICH_MAP_TTL_S = 60.0
_ENRICH_MAP_CACHE_MAX = 64
_enrich_map_cache_lock = threading.Lock()
_enrich_map_cache: OrderedDict[tuple, tuple[float, tuple, Any]] = OrderedDict()


def clear_enrichment_caches() -> None:
    """Clear bounded TTL caches for concept and centrality maps."""
    with _enrich_map_cache_lock:
        _enrich_map_cache.clear()

# -- Imported from search.scoring to avoid duplication --------------------
from search.scoring import _CONCEPT_BOOST, _CENTRALITY_BOOST_FACTOR
_CONCEPT_MEMBERSHIP_BOOST = 1.20
_MAX_BOOST = 1.50
_CENTRALITY_BOOST_MAX = 1.25


def _apply_post_rank_metadata(
    items: list,
    query: str,
    db_path: Any,
    as_of: Optional[float] = None,
    tenant_id: Optional[str] = None,
) -> list:
    """Attach enrichment metadata and adjust scores for each result item.

    Returns a NEW list with the SAME relative order as ``items``.  Adds
    keys (``concept_boost``, ``centrality_boost``, ``jaccard_surprise``,
    ``temporal_decay``) to each item dict, computes ``display_score``
    (user-visible enriched score), and multiplies enrichment factors into
    ``final_score`` so ranking reflects KG/semantic signals the CE reranker
    cannot see.

    Order preservation is structural: the function iterates ``items``
    strictly in order, copying each dict and appending the copy.  There is
    no code path that reorders or filters.
    """
    if not items:
        return list(items)
    from infra.db import get_include_global

    _maps_key = (str(db_path), tenant_id, get_include_global())
    _memo_active = bool(getattr(_enrichment_maps_local, "active", False))
    _cached_maps = getattr(_enrichment_maps_local, "entry", None) if _memo_active else None
    try:
        if _cached_maps is not None and _cached_maps[0] == _maps_key:
            concept_map, centrality_map, temporal_priors = _cached_maps[1]
        else:
            concept_map = _load_concept_map(db_path, tenant_id=tenant_id)
            centrality_map = _load_centrality_map(db_path, tenant_id=tenant_id)
            temporal_priors = _load_temporal_priors(db_path, tenant_id=tenant_id)
            if _memo_active:
                _enrichment_maps_local.entry = (
                    _maps_key,
                    (concept_map, centrality_map, temporal_priors),
                )
        jaccard_map = _load_jaccard_map(items, query)
    except Exception as exc:  # pragma: no cover - best-effort envelope
        logger.warning("Enrichment metadata degraded to neutral (best-effort): %s", exc)
        concept_map, centrality_map, jaccard_map, temporal_priors = {}, {}, {}, {}

    _concept_sig = _compute_concept_map_sig(concept_map) if concept_map else ""
    from search.scoring import _resolve_temporal_decay_config
    _td_cfg = _resolve_temporal_decay_config()
    _decay_weight = 0.15
    try:
        from infra._lazy_imports import get_config

        _decay_weight = float(get_config().temporal_decay_weight)
    except Exception:
        pass
    _now_ts = time.time() if as_of is None else as_of

    out = []
    for item in items:
        if not isinstance(item, dict):
            # Non-dict items pass through untouched; order preserved.
            out.append(item)
            continue
        new_item = dict(item)  # shallow copy: the original dict is never mutated
        new_item["concept_boost"] = _concept_factor(
            new_item, query, concept_map, _map_sig=_concept_sig
        )
        new_item["centrality_boost"] = _centrality_factor(new_item, centrality_map)
        new_item["jaccard_surprise"] = _jaccard_factor(item, query, jaccard_map)
        new_item["temporal_decay"] = _temporal_factor(
            item,
            as_of,
            temporal_priors,
            td_config=_td_cfg,
            decay_weight=_decay_weight,
            now_ts=_now_ts,
        )
        # CHANGE 8 / Option A1: surface the enrichment factors as a real,
        # user-visible ``display_score`` WITHOUT touching ``final_score`` (the
        # ranking key owned by the CE reranker under the RANK-FIRST LOCK).
        #
        # IMPORTANT (no double-count): ``temporal_decay`` is intentionally
        # EXCLUDED from the multiplier. Recency is already a first-class
        # channel (``recency``) inside ``_compute_final_score``
        # (search/scoring.py), so multiplying it in again would penalize old
        # notes twice. ``temporal_decay`` remains a reported envelope field
        # for transparency; the additional signals folded here are the ones
        # NOT already present in final_score: concept boost, KG centrality
        # boost, and the neural-forget Jaccard surprise term.
        try:
            _fs = float(new_item.get("final_score") or 0.0)
        except (TypeError, ValueError):
            _fs = 0.0
        _factors = (
            new_item["concept_boost"]
            * new_item["centrality_boost"]
            * new_item["jaccard_surprise"]
        )
        new_item["display_score"] = _fs * _factors
        # Option A1 / RANK-FIRST LOCK: final_score is owned by the CE reranker
        # and must NOT be mutated here.  enrichment only adds display_score and
        # metadata fields — the rank-first contract guarantees that post-rank
        # processing never changes the ranking order established by the CE.
        out.append(new_item)
    return out


def compute_display_scores(
    candidates: list,
    query: str,
    db_path: Any,
    as_of: Optional[float] = None,
    tenant_id: Optional[str] = None,
) -> dict:
    """Map ``{note_id: display_score}`` for raw candidate tuples.

    Reuses the same factor machinery as ``_apply_post_rank_metadata`` so the
    answer-rerank stage (which consumes 12-tuples, not result-item dicts) can
    start its blend from the enriched baseline without re-deriving factors.

    ``candidates`` are ``(id, content, source_file, tags, created, rank,
    final_score, ...)`` tuples. Returns an empty dict on any failure (the
    caller then falls back to the raw ``final_score``).
    """
    items = []
    for r in candidates:
        if not isinstance(r, (list, tuple)) or len(r) < 7:
            continue
        items.append(
            {
                "id": r[0],
                "source_file": r[2] if len(r) > 2 else None,
                "created": r[4] if len(r) > 4 else None,
                "last_accessed": r[10] if len(r) > 10 else None,
                "final_score": r[6],
                "metadata": (
                    json.loads(r[11]) if len(r) > 11 and r[11] and isinstance(r[11], str) else (r[11] if len(r) > 11 else None)
                ),
                "category": None,
            }
        )
    if not items:
        return {}
    try:
        enriched = _apply_post_rank_metadata(items, query, db_path, as_of=as_of, tenant_id=tenant_id)
    except Exception as exc:  # pragma: no cover - best-effort
        logger.debug("compute_display_scores degraded: %s", exc)
        return {}
    return {it["id"]: it.get("display_score", 0.0) for it in enriched}


# -- Table loaders (monkeypatchable in tests) -----------------------------


def _load_concept_map(db_path: Any, tenant_id: Optional[str] = None) -> dict[str, set[int]]:
    """Return ``{concept_note_id: set(entity_id)}`` for concept notes.

    Uses a bounded in-process TTL cache keyed by
    ``("concepts", resolved_db, db_inode, effective_tenant, include_global)``
    and validated against the on-disk change signature captured before the read
    so writes, rollbacks, ``ProxyConnection`` handles, and reopened connections
    cannot return stale data while concurrent threads share one entry.
    """
    from infra._lazy_imports import connection_pool
    from infra.db import get_include_global
    from infra.db_cache_guard import db_cache_guard_signature, resolve_effective_tenant

    inc_global = bool(get_include_global())
    db = connection_pool.get(str(db_path), timeout=5.0, tenant_id=tenant_id)
    guard_before = None
    guard_after = None
    cache_key = None
    try:
        eff_tenant = resolve_effective_tenant(db, tenant_id)
        guard_before = db_cache_guard_signature(db, db_path)
        if guard_before is not None:
            resolved_db, disk_sig, _tc_before = guard_before
            cache_key = ("concepts", resolved_db, disk_sig[0], eff_tenant, inc_global)
            now = time.monotonic()
            with _enrich_map_cache_lock:
                entry = _enrich_map_cache.get(cache_key)
                if entry is not None:
                    if (now - entry[0]) > _ENRICH_MAP_TTL_S:
                        _enrich_map_cache.pop(cache_key, None)
                    elif entry[1] == disk_sig:
                        _enrich_map_cache.move_to_end(cache_key)
                        return {k: set(v) for k, v in entry[2].items()}
        rows = db.execute(
            "SELECT id, metadata FROM memories WHERE category = 'concepts' AND deleted_at IS NULL"
        ).fetchall()
        guard_after = db_cache_guard_signature(db, db_path) if guard_before is not None else None
    finally:
        try:
            connection_pool.put(db)
        except Exception:
            pass
    concept_entities: dict[str, set[int]] = {}
    for note_id, meta_json in rows:
        if not meta_json:
            continue
        try:
            meta = json.loads(meta_json) if isinstance(meta_json, str) else meta_json
            concept_entities[note_id] = {
                int(e) for e in (meta.get("entities") or []) if e is not None
            }
        except Exception:
            continue
    if (
        cache_key is not None
        and guard_before is not None
        and guard_after is not None
        and guard_after[1] == guard_before[1]
        and guard_after[2] == guard_before[2]
    ):
        stored_copy = {k: set(v) for k, v in concept_entities.items()}
        with _enrich_map_cache_lock:
            _enrich_map_cache[cache_key] = (time.monotonic(), guard_before[1], stored_copy)
            _enrich_map_cache.move_to_end(cache_key)
            while len(_enrich_map_cache) > _ENRICH_MAP_CACHE_MAX:
                _enrich_map_cache.popitem(last=False)
    return concept_entities


def _load_centrality_map(db_path: Any, tenant_id: Optional[str] = None) -> dict[int, float]:
    """Return ``{entity_id: betweenness}`` for entities with centrality."""
    from infra._lazy_imports import connection_pool
    from infra.db import get_include_global
    from infra.db_cache_guard import db_cache_guard_signature, resolve_effective_tenant

    inc_global = bool(get_include_global())
    db = connection_pool.get(str(db_path), timeout=5.0, tenant_id=tenant_id)
    guard_before = None
    guard_after = None
    cache_key = None
    try:
        eff_tenant = resolve_effective_tenant(db, tenant_id)
        guard_before = db_cache_guard_signature(db, db_path)
        if guard_before is not None:
            resolved_db, disk_sig, _tc_before = guard_before
            cache_key = ("centrality", resolved_db, disk_sig[0], eff_tenant, inc_global)
            now = time.monotonic()
            with _enrich_map_cache_lock:
                entry = _enrich_map_cache.get(cache_key)
                if entry is not None:
                    if (now - entry[0]) > _ENRICH_MAP_TTL_S:
                        _enrich_map_cache.pop(cache_key, None)
                    elif entry[1] == disk_sig:
                        _enrich_map_cache.move_to_end(cache_key)
                        return dict(entry[2])
        rows = db.execute(
            "SELECT id, betweenness FROM kg_entities WHERE betweenness IS NOT NULL"
        ).fetchall()
        guard_after = db_cache_guard_signature(db, db_path) if guard_before is not None else None
    finally:
        try:
            connection_pool.put(db)
        except Exception:
            pass
    out = {int(eid): float(score) for eid, score in rows}
    if (
        cache_key is not None
        and guard_before is not None
        and guard_after is not None
        and guard_after[1] == guard_before[1]
        and guard_after[2] == guard_before[2]
    ):
        with _enrich_map_cache_lock:
            _enrich_map_cache[cache_key] = (time.monotonic(), guard_before[1], dict(out))
            _enrich_map_cache.move_to_end(cache_key)
            while len(_enrich_map_cache) > _ENRICH_MAP_CACHE_MAX:
                _enrich_map_cache.popitem(last=False)
    return out


def _load_jaccard_map(items: list, query: str) -> dict:
    """Return ``{note_id: last_access_query}`` for surprise scoring."""
    from adaptive_retention import get_last_access_queries_batch

    if not query:
        return {}
    ids = [it.get("id") for it in items if isinstance(it, dict) and it.get("id")]
    if not ids:
        return {}
    res: dict[str, Any] = get_last_access_queries_batch(ids)
    return res


# -- Per-item factor computations (mirror search.scoring exactly) ------------

_CONCEPT_FACTOR_CACHE_MAX = 4096
_concept_factor_lock = threading.Lock()
_concept_factor_cache: OrderedDict[tuple[str, str, str], float] = OrderedDict()


def _compute_concept_map_sig(concept_map: dict[str, set[int]]) -> str:
    """Compute a collision-resistant digest of concept_map once per call."""
    hasher = hashlib.blake2b(digest_size=16)
    for cid in sorted(concept_map):
        ents = sorted(concept_map[cid])
        hasher.update(str(cid).encode("utf-8", errors="replace"))
        hasher.update(b"\0")
        hasher.update(",".join(str(e) for e in ents).encode("ascii"))
        hasher.update(b"\n")
    return hasher.hexdigest()


def _concept_factor(
    item: dict,
    query: str,
    concept_map: dict[str, set[int]],
    *,
    _map_sig: str | None = None,
) -> float:
    if not concept_map or not query:
        return 1.0
    note_id = item.get("id", "")
    map_sig = _map_sig if _map_sig is not None else _compute_concept_map_sig(concept_map)
    cache_key = (str(note_id), query, map_sig)
    with _concept_factor_lock:
        cached = _concept_factor_cache.get(cache_key)
        if cached is not None:
            _concept_factor_cache.move_to_end(cache_key)
            return cached
    # M19 fix: use Unicode-aware regex to avoid dropping non-ASCII query tokens
    q_tokens = {
        t.lower() for t in re.findall(r"\b\w[\w\-]+\b", query.lower(), re.UNICODE) if len(t) >= 3
    }
    note_id = item.get("id")
    source_file = item.get("source_file")
    try:
        meta = item.get("metadata") or {}
        result_entities = {
            int(e) for e in (meta.get("entities") or []) if e is not None
        }
    except Exception:
        result_entities = set()
    boosted = 1.0
    for cid in sorted(concept_map):
        centities = concept_map[cid]
        if note_id == cid or cid in (source_file or ""):
            boosted = max(boosted, _CONCEPT_BOOST)
        elif result_entities and centities and (result_entities & centities):
            boosted = max(boosted, _CONCEPT_MEMBERSHIP_BOOST)
    if q_tokens:
        cname_tokens = set()
        for cid in concept_map:
            slug = cid.split("/")[-1] if "/" in cid else cid
            cname_tokens.update(slug.replace("-", " ").lower().split())
        if cname_tokens and (q_tokens & cname_tokens):
            boosted *= 1.10
    # Cap mirrors _apply_concept_boost: the final boosted score is
    # min(boosted, _MAX_BOOST * final_score), so for a positive score the
    # relative factor applied is min(boosted, _MAX_BOOST).
    result = min(boosted, _MAX_BOOST)
    with _concept_factor_lock:
        _concept_factor_cache[cache_key] = result
        _concept_factor_cache.move_to_end(cache_key)
        while len(_concept_factor_cache) > _CONCEPT_FACTOR_CACHE_MAX:
            _concept_factor_cache.popitem(last=False)
    return result


def _centrality_factor(item: dict, centrality_map: dict[int, float]) -> float:
    if not centrality_map:
        return 1.0
    try:
        from infra._lazy_imports import get_config

        if str(get_config().graph_centrality_boost).lower() not in ("1", "true", "yes"):
            return 1.0
    except Exception:
        return 1.0
    meta = item.get("metadata") or {}
    try:
        result_entities = [int(e) for e in (meta.get("entities") or []) if e is not None]
    except Exception:
        result_entities = []
    if not result_entities:
        return 1.0
    entity_centralities = [centrality_map[e] for e in result_entities if e in centrality_map]
    if not entity_centralities:
        return 1.0
    max_centrality = max(centrality_map.values())
    avg = sum(entity_centralities) / len(entity_centralities)
    normalized = avg / max(max_centrality, 1e-9)
    boost = 1.0 + normalized * (_CENTRALITY_BOOST_FACTOR - 1.0)
    return min(boost, _CENTRALITY_BOOST_MAX)


def _jaccard_factor(item: dict, query: str, jaccard_map: dict) -> float:
    if not query or not jaccard_map:
        return 1.0
    note_id = item.get("id")
    last_q = jaccard_map.get(note_id) if note_id else None
    if not last_q:
        return 1.0
    try:
        q_tokens = set(re.findall(r"\w+", query.lower()))
        last_tokens = set(re.findall(r"\w+", last_q.lower()))
    except Exception:
        return 1.0
    if not q_tokens or not last_tokens:
        return 1.0
    inter = len(q_tokens & last_tokens)
    union = len(q_tokens | last_tokens)
    jaccard = inter / union if union > 0 else 0.0
    surprise = 1.0 - jaccard
    return 1.0 - 0.1 * surprise


def _temporal_factor(
    item: dict,
    as_of: Optional[float],
    temporal_priors: Optional[dict[str, float]] = None,
    td_config: Optional[tuple[str, bool, float, float]] = None,
    decay_weight: Optional[float] = None,
    now_ts: Optional[float] = None,
) -> float:
    from search.scoring import _resolve_temporal_decay_config, _temporal_decay_factor

    if td_config is None:
        td_config = _resolve_temporal_decay_config()
    if decay_weight is None:
        decay_weight = 0.15
        try:
            from infra._lazy_imports import get_config

            decay_weight = float(get_config().temporal_decay_weight)
        except Exception:
            pass
    if td_config[0] == "off" or decay_weight <= 0:
        return 1.0
    created = item.get("created") or ""
    last_accessed = item.get("last_accessed")
    category = item.get("category")

    # Resolve half life: per-category DB prior -> per-category default -> global default
    half_life = None
    if category:
        if temporal_priors and category in temporal_priors:
            half_life = temporal_priors[category]
        elif category in DEFAULT_TEMPORAL_PRIORS:
            half_life = DEFAULT_TEMPORAL_PRIORS[category]

    if now_ts is None:
        now_ts = time.time() if as_of is None else as_of
    decay = _temporal_decay_factor(
        created, now_ts, last_accessed, as_of, half_life=half_life, td_config=td_config
    )
    return 1.0 - decay_weight + decay_weight * decay


DEFAULT_TEMPORAL_PRIORS = {
    "lessons": 180.0,
    "concepts": 730.0,
    "sessions": 14.0,
    "preferences": 90.0,
    "projects": 365.0,
    "decisions": 365.0,
    "facts": 90.0,
}


def _load_temporal_priors(db_path: Any, tenant_id: Optional[str] = None) -> dict[str, float]:
    """Return ``{category: half_life_days}`` from memory_temporal_priors."""
    from infra._lazy_imports import connection_pool

    db = connection_pool.get(str(db_path), timeout=5.0, tenant_id=tenant_id)
    try:
        rows = db.execute(
            "SELECT category, half_life_days FROM memory_temporal_priors"
        ).fetchall()
        return {str(cat): float(days) for cat, days in rows}
    except Exception:
        return {}
    finally:
        try:
            connection_pool.put(db)
        except Exception:
            pass
