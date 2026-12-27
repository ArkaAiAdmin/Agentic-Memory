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
import os
import re
import threading
import time
from collections import OrderedDict
from types import MappingProxyType
from typing import Any, Mapping, Optional

logger = logging.getLogger(__name__)

_enrichment_maps_local = threading.local()

_ENRICH_MAP_TTL_S = 60.0
_ENRICH_MAP_CACHE_MAX = 64
_JACCARD_ENTRY_MAX = 4096
_enrich_map_cache_lock = threading.Lock()
_enrich_map_cache: OrderedDict[tuple, tuple[float, tuple, Any, Any]] = OrderedDict()

_RE_WORD = re.compile(r"\w+")
_RE_CONCEPT_TOK = re.compile(r"\b\w[\w\-]+\b", re.UNICODE)


def _get_fast_sig_and_active(
    db_path: Any,
    pool: Any | None = None,
) -> tuple[tuple[str, tuple[int, int, int, bytes, int, int, bytes]] | None, bool]:
    """Compute ``(disk_change_signature(db_path), thread_has_active_pool_conn)`` once.

    Checks raw/abspath keys in ``pool._active_by_path_thread`` BEFORE calling
    ``disk_change_signature`` so active-connection callers (like
    ``search_memories``) skip the redundant filesystem stat+pread.
    """
    from infra._lazy_imports import connection_pool
    from infra.db_cache_guard import disk_change_signature

    target_pool = connection_pool if pool is None else pool
    if _thread_has_active_pool_conn(target_pool, db_path):
        return None, True
    fast = disk_change_signature(db_path)
    if fast is None:
        return None, True
    resolved_db = fast[0]
    raw = str(db_path)
    if resolved_db != raw and resolved_db != os.path.abspath(raw):
        if _thread_has_active_pool_conn(target_pool, db_path, resolved_db):
            return None, True
    return fast, False


def _get_guard_sig(
    db: Any,
    db_path: Any,
    shared_guard: dict[str, tuple[Any, tuple[str, tuple[int, int, int, bytes, int, int, bytes], int] | None]] | None,
) -> tuple[str, tuple[int, int, int, bytes, int, int, bytes], int] | None:
    """Return ``db_cache_guard_signature(db, db_path)``, reusing per-call snapshot."""
    from infra.db_cache_guard import db_cache_guard_signature

    key = str(db_path)
    if shared_guard is not None and key in shared_guard:
        saved_db, saved_sig = shared_guard[key]
        if saved_db is db:
            if saved_sig is None:
                if (
                    bool(getattr(db, "in_transaction", False))
                    or getattr(db, "total_changes", None) is None
                ):
                    return None
            elif (
                not bool(getattr(db, "in_transaction", False))
                and getattr(db, "total_changes", None) == saved_sig[2]
            ):
                return saved_sig
    sig = db_cache_guard_signature(db, db_path)
    if shared_guard is not None:
        shared_guard[key] = (db, sig)
    return sig


def clear_enrichment_caches() -> None:
    """Clear bounded TTL caches for concept, centrality, temporal priors, and Jaccard maps."""
    with _enrich_map_cache_lock:
        _enrich_map_cache.clear()


def _thread_has_active_pool_conn(
    pool: Any, db_path: Any, resolved_db: str | None = None
) -> bool:
    """Return True if the current thread holds an active pooled connection for *db_path*.

    Fails closed (returns True) if the pool lacks ``_active_by_path_thread``
    tracking so open transactions and ``ProxyConnection`` handles always route
    through ``connection_pool.get`` + ``db_cache_guard_signature``.
    """
    active_map = getattr(pool, "_active_by_path_thread", None)
    if not isinstance(active_map, dict):
        return True
    tid = threading.current_thread().ident or 0
    raw = str(db_path)
    candidates = {raw, os.path.abspath(raw)}
    if resolved_db:
        candidates.add(resolved_db)
    lock = getattr(pool, "_lock", None)
    if lock is not None:
        with lock:
            return any(bool(active_map.get((p, tid))) for p in candidates)
    return any(bool(active_map.get((p, tid))) for p in candidates)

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

    inc_global = bool(get_include_global())
    _maps_key = (str(db_path), tenant_id, inc_global)
    _memo_active = bool(getattr(_enrichment_maps_local, "active", False))
    _cached_maps = getattr(_enrichment_maps_local, "entry", None) if _memo_active else None
    _concept_sig = ""
    _max_centrality: Optional[float] = None
    _fast_sig_computed = False
    _fast_sig: tuple[str, tuple[int, int, int, bytes, int, int, bytes]] | None = None
    _has_active_conn = True
    _shared_guard: dict[
        str,
        tuple[Any, tuple[str, tuple[int, int, int, bytes, int, int, bytes], int] | None],
    ] = {}

    def _ensure_fast_sig() -> tuple[
        tuple[str, tuple[int, int, int, bytes, int, int, bytes]] | None, bool
    ]:
        nonlocal _fast_sig_computed, _fast_sig, _has_active_conn
        if not _fast_sig_computed:
            _fast_sig, _has_active_conn = _get_fast_sig_and_active(db_path)
            _fast_sig_computed = True
        return _fast_sig, _has_active_conn

    try:
        if _cached_maps is not None and _cached_maps[0] == _maps_key:
            concept_map, _concept_sig, centrality_map, _max_centrality, temporal_priors = (
                _cached_maps[1]
            )
        else:
            _shared_fast: tuple[str, tuple[int, int, int, bytes, int, int, bytes]] | None = None
            _shared_active = True
            if tenant_id is not None and str(tenant_id).strip():
                _shared_fast, _shared_active = _ensure_fast_sig()
            if _load_concept_map is _ORIG_LOAD_CONCEPT_MAP:
                concept_map, _concept_sig = _load_concept_map_ro_with_sig(
                    db_path,
                    tenant_id=tenant_id,
                    _fast_sig=_shared_fast,
                    _has_active_conn=_shared_active,
                    _fast_sig_provided=_fast_sig_computed,
                    _shared_guard=_shared_guard,
                )
            else:
                concept_map = _load_concept_map(db_path, tenant_id=tenant_id)
                _concept_sig = _compute_concept_map_sig(concept_map) if concept_map else ""
            if _load_centrality_map is _ORIG_LOAD_CENTRALITY_MAP:
                centrality_map, _max_centrality = _load_centrality_map_ro_with_max(
                    db_path,
                    tenant_id=tenant_id,
                    _fast_sig=_shared_fast,
                    _has_active_conn=_shared_active,
                    _fast_sig_provided=_fast_sig_computed,
                    _shared_guard=_shared_guard,
                )
            else:
                centrality_map = _load_centrality_map(db_path, tenant_id=tenant_id)
                _max_centrality = max(centrality_map.values()) if centrality_map else 0.0
            if _load_temporal_priors is _ORIG_LOAD_TEMPORAL_PRIORS:
                temporal_priors = _load_temporal_priors_ro(
                    db_path,
                    tenant_id=tenant_id,
                    _fast_sig=_shared_fast,
                    _has_active_conn=_shared_active,
                    _fast_sig_provided=_fast_sig_computed,
                    _shared_guard=_shared_guard,
                )
            else:
                temporal_priors = _load_temporal_priors(db_path, tenant_id=tenant_id)
            if _memo_active:
                _enrichment_maps_local.entry = (
                    _maps_key,
                    (concept_map, _concept_sig, centrality_map, _max_centrality, temporal_priors),
                )
        if _load_jaccard_map is _ORIG_LOAD_JACCARD_MAP:
            jaccard_map = _load_jaccard_map_cached(
                items,
                query,
                db_path=db_path,
                _fast_sig=_fast_sig if _fast_sig_computed else None,
                _has_active_conn=_has_active_conn if _fast_sig_computed else None,
                _shared_guard=_shared_guard,
            )
        else:
            jaccard_map = _load_jaccard_map(items, query)
    except Exception as exc:  # pragma: no cover - best-effort envelope
        logger.warning("Enrichment metadata degraded to neutral (best-effort): %s", exc)
        concept_map, centrality_map, jaccard_map, temporal_priors = {}, {}, {}, {}
        _concept_sig = ""
        _max_centrality = None

    from search.scoring import _resolve_temporal_decay_config
    _td_cfg = _resolve_temporal_decay_config()
    _decay_weight = 0.15
    _centrality_enabled = False
    _cfg = None
    try:
        from infra._lazy_imports import get_config

        _cfg = get_config()
    except Exception:
        pass
    if _cfg is not None:
        try:
            _decay_weight = float(_cfg.temporal_decay_weight)
        except Exception:
            pass
        try:
            _centrality_enabled = str(_cfg.graph_centrality_boost).lower() in ("1", "true", "yes")
        except Exception:
            pass
    _now_ts = time.time() if as_of is None else as_of
    _q_word_tokens: Optional[set[str]] = None
    if query and jaccard_map:
        try:
            _q_word_tokens = set(_RE_WORD.findall(query.lower()))
        except Exception:
            _q_word_tokens = set()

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
        new_item["centrality_boost"] = _centrality_factor(
            new_item,
            centrality_map,
            _max_centrality=_max_centrality,
            _enabled=_centrality_enabled,
        )
        new_item["jaccard_surprise"] = _jaccard_factor(
            item, query, jaccard_map, _q_tokens=_q_word_tokens
        )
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


def _load_concept_map_ro_with_sig(
    db_path: Any,
    tenant_id: Optional[str] = None,
    *,
    _fast_sig: tuple[str, tuple[int, int, int, bytes, int, int, bytes]] | None = None,
    _has_active_conn: bool = True,
    _fast_sig_provided: bool = False,
    _shared_guard: dict[str, tuple[Any, tuple[str, tuple[int, int, int, bytes, int, int, bytes], int] | None]] | None = None,
) -> tuple[Mapping[str, frozenset[int]], str]:
    """Return read-only ``(MappingProxyType{concept_id: frozenset(entity_id)}, sig)``.

    Fast-paths warm hits using an on-disk stat+header signature before checking
    out a pooled connection, while preserving ``total_changes`` / ``in_transaction``
    / ``ProxyConnection`` safety via ``db_cache_guard_signature`` on misses.
    """
    from infra._lazy_imports import connection_pool
    from infra.db import get_include_global
    from infra.db_cache_guard import (
        db_cache_guard_signature,
        resolve_effective_tenant,
    )

    inc_global = bool(get_include_global())
    if tenant_id is not None and str(tenant_id).strip():
        if _fast_sig_provided:
            fast = _fast_sig
            has_active = _has_active_conn
        else:
            fast, has_active = _get_fast_sig_and_active(db_path, pool=connection_pool)
        if fast is not None and not has_active:
            resolved_db, disk_sig = fast
            fast_key = ("concepts", resolved_db, disk_sig[0], str(tenant_id).strip(), inc_global)
            now = time.monotonic()
            with _enrich_map_cache_lock:
                entry = _enrich_map_cache.get(fast_key)
                if entry is not None:
                    if (now - entry[0]) > _ENRICH_MAP_TTL_S:
                        _enrich_map_cache.pop(fast_key, None)
                    elif entry[1] == disk_sig:
                        _enrich_map_cache.move_to_end(fast_key)
                        return entry[2], entry[3]

    db = connection_pool.get(str(db_path), timeout=5.0, tenant_id=tenant_id)
    guard_before = None
    guard_after = None
    cache_key = None
    try:
        eff_tenant = resolve_effective_tenant(db, tenant_id)
        guard_before = _get_guard_sig(db, db_path, _shared_guard)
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
                        return entry[2], entry[3]
        rows = db.execute(
            "SELECT id, metadata FROM memories WHERE category = 'concepts' AND deleted_at IS NULL"
        ).fetchall()
        guard_after = db_cache_guard_signature(db, db_path) if guard_before is not None else None
    finally:
        try:
            connection_pool.put(db)
        except Exception:
            pass
    concept_entities: dict[str, frozenset[int]] = {}
    for note_id, meta_json in rows:
        if not meta_json:
            continue
        try:
            meta = json.loads(meta_json) if isinstance(meta_json, str) else meta_json
            concept_entities[note_id] = frozenset(
                int(e) for e in (meta.get("entities") or []) if e is not None
            )
        except Exception:
            continue
    ro_map: Mapping[str, frozenset[int]] = MappingProxyType(concept_entities)
    map_sig = _compute_concept_map_sig(ro_map) if ro_map else ""
    if (
        cache_key is not None
        and guard_before is not None
        and guard_after is not None
        and guard_after[1] == guard_before[1]
        and guard_after[2] == guard_before[2]
    ):
        with _enrich_map_cache_lock:
            _enrich_map_cache[cache_key] = (time.monotonic(), guard_before[1], ro_map, map_sig)
            _enrich_map_cache.move_to_end(cache_key)
            while len(_enrich_map_cache) > _ENRICH_MAP_CACHE_MAX:
                _enrich_map_cache.popitem(last=False)
    return ro_map, map_sig


def _load_concept_map(db_path: Any, tenant_id: Optional[str] = None) -> dict[str, set[int]]:
    """Return mutable ``{concept_note_id: set(entity_id)}`` for concept notes.

    Backed by the immutable cached entry from :func:`_load_concept_map_ro_with_sig`
    so caller mutations never corrupt the shared cache.
    """
    ro_map, _sig = _load_concept_map_ro_with_sig(db_path, tenant_id=tenant_id)
    return {k: set(v) for k, v in ro_map.items()}


def _load_centrality_map_ro_with_max(
    db_path: Any,
    tenant_id: Optional[str] = None,
    *,
    _fast_sig: tuple[str, tuple[int, int, int, bytes, int, int, bytes]] | None = None,
    _has_active_conn: bool = True,
    _fast_sig_provided: bool = False,
    _shared_guard: dict[str, tuple[Any, tuple[str, tuple[int, int, int, bytes, int, int, bytes], int] | None]] | None = None,
) -> tuple[Mapping[int, float], float]:
    """Return read-only ``(MappingProxyType{entity_id: betweenness}, max_betweenness)``.

    Queries ``betweenness IS NOT NULL`` so peripheral ``0.0`` entities remain
    in ``_centrality_factor``'s denominator, and fast-paths warm hits via
    on-disk stat+header signature before checking out a pooled connection when
    the current thread holds no active pooled connection.
    """
    from infra._lazy_imports import connection_pool
    from infra.db import get_include_global
    from infra.db_cache_guard import (
        db_cache_guard_signature,
        resolve_effective_tenant,
    )

    inc_global = bool(get_include_global())
    if tenant_id is not None and str(tenant_id).strip():
        if _fast_sig_provided:
            fast = _fast_sig
            has_active = _has_active_conn
        else:
            fast, has_active = _get_fast_sig_and_active(db_path, pool=connection_pool)
        if fast is not None and not has_active:
            resolved_db, disk_sig = fast
            fast_key = (
                "centrality",
                resolved_db,
                disk_sig[0],
                str(tenant_id).strip(),
                inc_global,
            )
            now = time.monotonic()
            with _enrich_map_cache_lock:
                entry = _enrich_map_cache.get(fast_key)
                if entry is not None:
                    if (now - entry[0]) > _ENRICH_MAP_TTL_S:
                        _enrich_map_cache.pop(fast_key, None)
                    elif entry[1] == disk_sig:
                        _enrich_map_cache.move_to_end(fast_key)
                        return entry[2], entry[3]

    db = connection_pool.get(str(db_path), timeout=5.0, tenant_id=tenant_id)
    guard_before = None
    guard_after = None
    cache_key = None
    try:
        eff_tenant = resolve_effective_tenant(db, tenant_id)
        guard_before = _get_guard_sig(db, db_path, _shared_guard)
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
                        return entry[2], entry[3]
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
    max_val = max(out.values()) if out else 0.0
    ro_map: Mapping[int, float] = MappingProxyType(out)
    if (
        cache_key is not None
        and guard_before is not None
        and guard_after is not None
        and guard_after[1] == guard_before[1]
        and guard_after[2] == guard_before[2]
    ):
        with _enrich_map_cache_lock:
            _enrich_map_cache[cache_key] = (time.monotonic(), guard_before[1], ro_map, max_val)
            _enrich_map_cache.move_to_end(cache_key)
            while len(_enrich_map_cache) > _ENRICH_MAP_CACHE_MAX:
                _enrich_map_cache.popitem(last=False)
    return ro_map, max_val


def _load_centrality_map(db_path: Any, tenant_id: Optional[str] = None) -> dict[int, float]:
    """Return mutable ``{entity_id: betweenness}`` for entities with non-NULL betweenness."""
    ro_map, _max_val = _load_centrality_map_ro_with_max(db_path, tenant_id=tenant_id)
    return dict(ro_map)


def _lookup_jaccard_cache(
    cache_key: tuple,
    disk_sig: tuple,
    unique_ids: list[str],
) -> tuple[dict[str, Any], list[str]]:
    """Return ``(hits, missing_ids)`` for *cache_key* if fresh and matching *disk_sig*."""
    now = time.monotonic()
    out: dict[str, Any] = {}
    missing_ids: list[str] = []
    with _enrich_map_cache_lock:
        entry = _enrich_map_cache.get(cache_key)
        if entry is None:
            return out, unique_ids
        if (now - entry[0]) > _ENRICH_MAP_TTL_S or entry[1] != disk_sig:
            _enrich_map_cache.pop(cache_key, None)
            return out, unique_ids
        cached_map: dict[str, Any] = entry[2]
        for nid in unique_ids:
            if nid in cached_map:
                out[nid] = cached_map[nid]
            else:
                missing_ids.append(nid)
        if not missing_ids:
            _enrich_map_cache.move_to_end(cache_key)
    return out, missing_ids


def _store_jaccard_cache(
    cache_key: tuple,
    disk_sig: tuple,
    fetched: dict[str, Any],
) -> None:
    """Merge *fetched* into *cache_key* if *disk_sig* still matches, bounded by cap."""
    if not fetched or len(fetched) > _JACCARD_ENTRY_MAX:
        return
    with _enrich_map_cache_lock:
        existing = _enrich_map_cache.get(cache_key)
        now_after = time.monotonic()
        if (
            existing is not None
            and (now_after - existing[0]) <= _ENRICH_MAP_TTL_S
            and existing[1] == disk_sig
        ):
            merged: dict[str, Any] = existing[2]
            if len(merged) + len(fetched) > _JACCARD_ENTRY_MAX:
                _enrich_map_cache[cache_key] = (now_after, disk_sig, dict(fetched), None)
            else:
                merged.update(fetched)
                # Preserve existing[0] so older cached note IDs expire at _ENRICH_MAP_TTL_S.
                _enrich_map_cache[cache_key] = (existing[0], disk_sig, merged, None)
        else:
            _enrich_map_cache[cache_key] = (now_after, disk_sig, dict(fetched), None)
        _enrich_map_cache.move_to_end(cache_key)
        while len(_enrich_map_cache) > _ENRICH_MAP_CACHE_MAX:
            _enrich_map_cache.popitem(last=False)


def _fetch_jaccard_batch(
    ids: list[str],
    actual_db: str,
    *,
    conn: Any = None,
) -> tuple[dict[str, Any], bool]:
    """Fetch last-access queries, returning ``(data, cacheable)``.

    Uses the internal status-aware helper when ``get_last_access_queries_batch``
    is unpatched so transient pool/lock/DB errors are never negative-cached.
    """
    from adaptive_retention import get_last_access_queries_batch
    import background.adaptive_retention as _ar_real

    if get_last_access_queries_batch is _ar_real._ORIG_GET_LAST_ACCESS_QUERIES_BATCH:
        return _ar_real._get_last_access_queries_batch_with_status(
            ids, db_path=actual_db, conn=conn
        )
    return get_last_access_queries_batch(ids), True


def _load_jaccard_map_cached(
    items: list,
    query: str,
    *,
    db_path: Any = None,
    _fast_sig: tuple[str, tuple[int, int, int, bytes, int, int, bytes]] | None = None,
    _has_active_conn: bool | None = None,
    _shared_guard: dict[str, tuple[Any, tuple[str, tuple[int, int, int, bytes, int, int, bytes], int] | None]] | None = None,
) -> dict:
    """Return ``{note_id: last_access_query}`` with disk-signature caching.

    Deduplicates note IDs and caches ``memory_audit_log`` lookups keyed by
    ``(resolved_db, st_ino, eff_tenant, inc_global)`` + ``disk_sig``.  Uses a
    pool-free fast path when the current thread holds no active pooled
    connection, and falls back to ``db_cache_guard_signature`` when one is held
    so clean read connections (e.g. ``search_memories``) still hit the cache
    while uncommitted transactions and ``ProxyConnection`` handles bypass it.
    """
    from adaptive_retention import get_last_access_queries_batch

    if not query:
        return {}
    unique_ids = list(
        dict.fromkeys(
            nid for it in items if isinstance(it, dict) and (nid := it.get("id"))
        )
    )
    if not unique_ids:
        return {}

    try:
        from infra._lazy_imports import connection_pool, get_memory_paths
        from infra.db import get_include_global
        from infra.db_cache_guard import disk_change_signature

        _, local_mem, _ = get_memory_paths()
        actual_db = str(local_mem / "memory.db")
    except Exception:
        return get_last_access_queries_batch(unique_ids)

    same_db = db_path is not None and actual_db == str(db_path)
    if same_db and _has_active_conn is not None:
        has_active = _has_active_conn
    else:
        has_active = _thread_has_active_pool_conn(connection_pool, actual_db)

    inc_global = bool(get_include_global())
    resolved_db = ""
    disk_sig: tuple[int, int, int, bytes, int, int, bytes] | None = None
    if not has_active:
        fast = (
            _fast_sig
            if (same_db and _fast_sig is not None)
            else disk_change_signature(actual_db)
        )
        if fast is None:
            fetched_fb, _ = _fetch_jaccard_batch(unique_ids, actual_db)
            return fetched_fb
        resolved_db, disk_sig = fast
        raw_abs = os.path.abspath(actual_db)
        if resolved_db != actual_db and resolved_db != raw_abs:
            if _thread_has_active_pool_conn(connection_pool, actual_db, resolved_db):
                has_active = True

    if not has_active and disk_sig is not None:
        cache_key = ("jaccard", resolved_db, disk_sig[0], "default", inc_global)
        out, missing_ids = _lookup_jaccard_cache(cache_key, disk_sig, unique_ids)
        if not missing_ids:
            return out
        fetched, cacheable = _fetch_jaccard_batch(missing_ids, actual_db)
        for nid in missing_ids:
            out[nid] = fetched.get(nid)
        if cacheable:
            after = disk_change_signature(actual_db)
            if after is not None and after[1] == disk_sig:
                _store_jaccard_cache(cache_key, disk_sig, fetched)
        return out

    from infra.db_cache_guard import db_cache_guard_signature, resolve_effective_tenant

    try:
        db = connection_pool.get(actual_db, timeout=5.0)
    except Exception as exc:
        logger.warning("Jaccard enrichment degraded (pool checkout failed): %s", exc)
        return {nid: None for nid in unique_ids}

    guard_before = None
    guard_after = None
    pool_cache_key = None
    out_p: dict[str, Any] = {}
    missing_p: list[str] = []
    cacheable_p = False
    try:
        eff_tenant = resolve_effective_tenant(db, None)
        guard_before = _get_guard_sig(db, actual_db, _shared_guard)
        if guard_before is None:
            fetched_u, _ = _fetch_jaccard_batch(unique_ids, actual_db, conn=db)
            return fetched_u
        p_resolved, p_disk_sig, _tc_before = guard_before
        pool_cache_key = ("jaccard", p_resolved, p_disk_sig[0], eff_tenant, inc_global)
        out_p, missing_p = _lookup_jaccard_cache(pool_cache_key, p_disk_sig, unique_ids)
        if not missing_p:
            return out_p
        fetched_p, cacheable_p = _fetch_jaccard_batch(missing_p, actual_db, conn=db)
        guard_after = db_cache_guard_signature(db, actual_db)
    finally:
        try:
            connection_pool.put(db)
        except Exception:
            pass

    for nid in missing_p:
        out_p[nid] = fetched_p.get(nid)
    if (
        cacheable_p
        and pool_cache_key is not None
        and guard_before is not None
        and guard_after is not None
        and guard_after[1] == guard_before[1]
        and guard_after[2] == guard_before[2]
    ):
        _store_jaccard_cache(pool_cache_key, guard_before[1], fetched_p)
    return out_p


def _load_jaccard_map(items: list, query: str) -> dict:
    """Return ``{note_id: last_access_query}`` for surprise scoring."""
    return _load_jaccard_map_cached(items, query)


# -- Per-item factor computations (mirror search.scoring exactly) ------------

_CONCEPT_FACTOR_CACHE_MAX = 4096
_concept_factor_lock = threading.Lock()
_concept_factor_cache: OrderedDict[tuple[str, str, str], float] = OrderedDict()


def _compute_concept_map_sig(concept_map: Mapping[str, Any]) -> str:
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
    concept_map: Mapping[str, Any],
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
        t.lower() for t in _RE_CONCEPT_TOK.findall(query.lower()) if len(t) >= 3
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


def _centrality_factor(
    item: dict,
    centrality_map: Mapping[int, float],
    *,
    _max_centrality: Optional[float] = None,
    _enabled: Optional[bool] = None,
) -> float:
    if not centrality_map:
        return 1.0
    if _enabled is None:
        try:
            from infra._lazy_imports import get_config

            _enabled = str(get_config().graph_centrality_boost).lower() in ("1", "true", "yes")
        except Exception:
            return 1.0
    if not _enabled:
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
    max_centrality = (
        _max_centrality if _max_centrality is not None else max(centrality_map.values())
    )
    avg = sum(entity_centralities) / len(entity_centralities)
    normalized = avg / max(max_centrality, 1e-9)
    boost = 1.0 + normalized * (_CENTRALITY_BOOST_FACTOR - 1.0)
    return min(boost, _CENTRALITY_BOOST_MAX)


def _jaccard_factor(
    item: dict,
    query: str,
    jaccard_map: dict,
    *,
    _q_tokens: Optional[set[str]] = None,
) -> float:
    if not query or not jaccard_map:
        return 1.0
    note_id = item.get("id")
    last_q = jaccard_map.get(note_id) if note_id else None
    if not last_q:
        return 1.0
    try:
        q_tokens = (
            _q_tokens if _q_tokens is not None else set(_RE_WORD.findall(query.lower()))
        )
        last_tokens = set(_RE_WORD.findall(last_q.lower()))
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


def _load_temporal_priors_ro(
    db_path: Any,
    tenant_id: Optional[str] = None,
    *,
    _fast_sig: tuple[str, tuple[int, int, int, bytes, int, int, bytes]] | None = None,
    _has_active_conn: bool = True,
    _fast_sig_provided: bool = False,
    _shared_guard: dict[str, tuple[Any, tuple[str, tuple[int, int, int, bytes, int, int, bytes], int] | None]] | None = None,
) -> Mapping[str, float]:
    """Return read-only ``{category: half_life_days}`` from memory_temporal_priors.

    Uses the same disk-signature + ``db_cache_guard_signature`` + TTL cache as
    concept and centrality maps so warm enrichment calls skip redundant pool
    checkouts and SQL reads while invalidating immediately on any DB change.
    """
    from infra._lazy_imports import connection_pool
    from infra.db import get_include_global
    from infra.db_cache_guard import (
        db_cache_guard_signature,
        resolve_effective_tenant,
    )

    inc_global = bool(get_include_global())
    if tenant_id is not None and str(tenant_id).strip():
        if _fast_sig_provided:
            fast = _fast_sig
            has_active = _has_active_conn
        else:
            fast, has_active = _get_fast_sig_and_active(db_path, pool=connection_pool)
        if fast is not None and not has_active:
            resolved_db, disk_sig = fast
            fast_key = (
                "temporal_priors",
                resolved_db,
                disk_sig[0],
                str(tenant_id).strip(),
                inc_global,
            )
            now = time.monotonic()
            with _enrich_map_cache_lock:
                entry = _enrich_map_cache.get(fast_key)
                if entry is not None:
                    if (now - entry[0]) > _ENRICH_MAP_TTL_S:
                        _enrich_map_cache.pop(fast_key, None)
                    elif entry[1] == disk_sig:
                        _enrich_map_cache.move_to_end(fast_key)
                        return entry[2]

    db = connection_pool.get(str(db_path), timeout=5.0, tenant_id=tenant_id)
    guard_before = None
    guard_after = None
    cache_key = None
    try:
        eff_tenant = resolve_effective_tenant(db, tenant_id)
        guard_before = _get_guard_sig(db, db_path, _shared_guard)
        if guard_before is not None:
            resolved_db, disk_sig, _tc_before = guard_before
            cache_key = (
                "temporal_priors",
                resolved_db,
                disk_sig[0],
                eff_tenant,
                inc_global,
            )
            now = time.monotonic()
            with _enrich_map_cache_lock:
                entry = _enrich_map_cache.get(cache_key)
                if entry is not None:
                    if (now - entry[0]) > _ENRICH_MAP_TTL_S:
                        _enrich_map_cache.pop(cache_key, None)
                    elif entry[1] == disk_sig:
                        _enrich_map_cache.move_to_end(cache_key)
                        return entry[2]
        rows = db.execute(
            "SELECT category, half_life_days FROM memory_temporal_priors"
        ).fetchall()
        guard_after = db_cache_guard_signature(db, db_path) if guard_before is not None else None
        out = {str(cat): float(days) for cat, days in rows}
    except Exception:
        return {}
    finally:
        try:
            connection_pool.put(db)
        except Exception:
            pass
    ro_map: Mapping[str, float] = MappingProxyType(out)
    if (
        cache_key is not None
        and guard_before is not None
        and guard_after is not None
        and guard_after[1] == guard_before[1]
        and guard_after[2] == guard_before[2]
    ):
        with _enrich_map_cache_lock:
            _enrich_map_cache[cache_key] = (time.monotonic(), guard_before[1], ro_map, None)
            _enrich_map_cache.move_to_end(cache_key)
            while len(_enrich_map_cache) > _ENRICH_MAP_CACHE_MAX:
                _enrich_map_cache.popitem(last=False)
    return ro_map


def _load_temporal_priors(db_path: Any, tenant_id: Optional[str] = None) -> dict[str, float]:
    """Return ``{category: half_life_days}`` from memory_temporal_priors."""
    return dict(_load_temporal_priors_ro(db_path, tenant_id=tenant_id))


_ORIG_LOAD_CONCEPT_MAP = _load_concept_map
_ORIG_LOAD_CENTRALITY_MAP = _load_centrality_map
_ORIG_LOAD_TEMPORAL_PRIORS = _load_temporal_priors
_ORIG_LOAD_JACCARD_MAP = _load_jaccard_map
