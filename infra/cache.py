"""Cache utilities extracted from memory_mcp.py (God-object split Step 2).

Contains:
- Search result cache state and key generation.
- ``cache_stats()`` function.
- ``safety_wiring`` flag (BLK-1 production default).

Exports (via __all__):
    SEARCH_CACHE_MAX, SEARCH_CACHE_TTL, SEARCH_CACHE_TTL_ENABLED,
    safety_wiring, _search_cache, make_cache_key, cache_stats
"""

from __future__ import annotations

import logging
logger = logging.getLogger(__name__)

import hashlib
import sys
import threading
import time
from collections import OrderedDict
from pathlib import Path

__all__ = [
    "SEARCH_CACHE_MAX",
    "SEARCH_CACHE_TTL",  # noqa: F822 — dynamically resolved via __getattr__
    "SEARCH_CACHE_TTL_ENABLED",  # noqa: F822 — dynamically resolved via __getattr__
    "safety_wiring",
    "make_cache_key",
    "cache_stats",
]

# ---------------------------------------------------------------------------
# Search result cache state
# ---------------------------------------------------------------------------

SEARCH_CACHE_MAX: int = 200
_SEARCH_CACHE_QUERY_MAX: int = 128
# SEARCH_CACHE_TTL is dynamically resolved via __getattr__
# SEARCH_CACHE_TTL_ENABLED is dynamically resolved via __getattr__

# BLK-1 (2026-06-07): flipped to True so the prompt-injection demotion
# runs in production search paths by default. Tests and CLI scripts that
# explicitly want the pre-Wave-7 order can still pass safety_wiring=False
# (or set this constant back to False at the top of their module).
safety_wiring: bool = True

# The actual LRU cache instance.  Importable and directly mutated by
# search/save/clear paths in search_pipeline, save_pipeline, etc.
# Preserve existing container/lock identity across importlib.reload() so
# callers holding references to _search_cache stay synchronized.
_prev_search_cache = globals().get("_search_cache")
_search_cache: OrderedDict = (
    _prev_search_cache if _prev_search_cache is not None else OrderedDict()
)
_prev_search_cache_lock = globals().get("_search_cache_lock")
_search_cache_lock: threading.RLock = (
    _prev_search_cache_lock if _prev_search_cache_lock is not None else threading.RLock()
)
_fts5_cache_cleared: bool = bool(globals().get("_fts5_cache_cleared", False))

# Reverse index: maps note_id → set of cache_keys whose result includes
# that note.  Used for selective invalidation on single-note writes so
# the full cache is not cleared on every save.
_prev_cache_note_index = globals().get("_cache_note_index")
_cache_note_index: dict[str, set[str]] = (
    _prev_cache_note_index if _prev_cache_note_index is not None else {}
)
_prev_cache_note_index_lock = globals().get("_cache_note_index_lock")
_cache_note_index_lock: threading.Lock = (
    _prev_cache_note_index_lock if _prev_cache_note_index_lock is not None else threading.Lock()
)


# ---------------------------------------------------------------------------
# Cache key generation
# ---------------------------------------------------------------------------


def make_cache_key(
    db_path: Path,
    fts_query: str,
    limit: int,
    rerank: bool,
    boost_pinned: bool,
    recency_weight: float,
    include_invalid: bool,
    include_global: bool = True,
    deep_rerank: bool = False,
    hybrid: bool = False,
    synthesize: bool = False,
) -> str:
    """Build a stable, length-bounded cache key for search results.

    M6 fix: the previous key embedded ``str(db_path)`` and the full
    ``fts_query`` verbatim. Long queries bloated the key, and
    ``repr(Path)`` is not stable across pickle/unpickle round-trips.
    Now the query portion is truncated to ``_SEARCH_CACHE_QUERY_MAX``
    chars, and the path is stringified with ``as_posix()`` for a
    stable representation. The full query is preserved in the cached
    result, so no information is lost.

    The key also folds in the four major scoring flags
    (quality_gates, ctr_tuning, forgetting_curve, user_profile) so two
    searches with the same query but different flag settings get
    distinct cache entries.
    """
    q_part = fts_query
    if len(q_part) > _SEARCH_CACHE_QUERY_MAX:
        q_part = q_part[:_SEARCH_CACHE_QUERY_MAX] + f"...<{len(fts_query)}>"
    flag_part = ":".join(
        f"{name}={int(_flag_enabled(name))}"
        for name in (
            "quality_gates",
            "ctr_tuning",
            "forgetting_curve",
            "user_profile",
        )
    )
    flag_hash = hashlib.sha1(flag_part.encode("utf-8")).hexdigest()[:8]
    return (
        f"{db_path.as_posix() if hasattr(db_path, 'as_posix') else str(db_path)}"
        f":{q_part}:{limit}:{rerank}:{boost_pinned}"
        f":{recency_weight}:{include_invalid}:{include_global}"
        f":{deep_rerank}:{hybrid}:{synthesize}"
        f":{flag_hash}"
    )


def _flag_enabled(name: str) -> bool:
    """Resolve a config boolean flag by dotted name without throwing."""
    try:
        from infra._lazy_imports import get_config

        return bool(getattr(get_config(), name, False))
    except Exception as e:
        logger.warning("_flag_enabled failed: %s", e)
        return False


# ---------------------------------------------------------------------------
# Cache stats
# ---------------------------------------------------------------------------


def cache_stats() -> dict:
    """Return stats for both FTS5 and query embedding caches."""
    # FTS5 cache stats.
    fts5_entries = len(_search_cache)
    now = time.time()
    fts5_expired = 0
    fts5_active = 0
    this_mod = sys.modules[__name__]
    for ts, _ in _search_cache.values():
        if this_mod.SEARCH_CACHE_TTL_ENABLED and (now - ts) > this_mod.SEARCH_CACHE_TTL:
            fts5_expired += 1
        else:
            fts5_active += 1
    return {
        "fts5_cache": {
            "entries": fts5_entries,
            "max": SEARCH_CACHE_MAX,
            "ttl_enabled": this_mod.SEARCH_CACHE_TTL_ENABLED,
            "ttl_seconds": this_mod.SEARCH_CACHE_TTL,
            "active": fts5_active,
            "expired": fts5_expired,
        },
        "fts5_cache_cleared_on_write": getattr(this_mod, "_fts5_cache_cleared", False),
    }


def register_cache_note_ids(cache_key: str, note_ids: list[str]) -> None:
    """Register that a cache entry contains these note_ids.

    Called after a successful cache put so that selective invalidation
    can evict only the entries affected by a write.
    """
    if not note_ids:
        return
    with _cache_note_index_lock:
        for nid in note_ids:
            _cache_note_index.setdefault(nid, set()).add(cache_key)


def invalidate_cache_for_note(note_id: str) -> int:
    """Evict all cache entries that contain the given note_id.

    Returns the number of entries evicted.  Falls back to a full clear
    if the note is not tracked (e.g. cache was populated before this
    function was wired up).

    Uses try_lock to avoid blocking searcher threads — if the lock is
    already held, the invalidation is skipped (the cache may be stale
    but the system won't deadlock).
    """
    with _cache_note_index_lock:
        keys = _cache_note_index.pop(note_id, None)
    if keys is None:
        if _search_cache_lock.acquire(blocking=False):
            try:
                _search_cache.clear()
            finally:
                _search_cache_lock.release()
        return 0
    evicted = 0
    if _search_cache_lock.acquire(blocking=False):
        try:
            for k in keys:
                if k in _search_cache:
                    _search_cache.pop(k, None)
                    evicted += 1
        finally:
            _search_cache_lock.release()
    return evicted


def clear_all_caches() -> None:
    """Clear all search, vector, CE, scoring, skill, and fusion caches across the pipeline."""
    global _fts5_cache_cleared
    with _search_cache_lock:
        _search_cache.clear()
        _fts5_cache_cleared = True
    with _cache_note_index_lock:
        _cache_note_index.clear()
    try:
        from infra.embedding_search import clear_vec_cache

        clear_vec_cache()
    except Exception:
        pass
    try:
        from search.rerankers import clear_reranker_caches

        clear_reranker_caches()
    except Exception:
        pass
    try:
        from search.scoring import clear_scoring_caches

        clear_scoring_caches()
    except Exception:
        pass
    try:
        from search.skill_lookup import clear_skill_caches

        clear_skill_caches()
    except Exception:
        pass
    try:
        from search.phases.fusion import clear_fusion_caches

        clear_fusion_caches()
    except Exception:
        pass
    try:
        from search.phases._db_utils import clear_db_utils_caches

        clear_db_utils_caches()
    except Exception:
        pass
    try:
        from search.orchestrator import clear_orchestrator_caches

        clear_orchestrator_caches()
    except Exception:
        pass



def cache_put(key, value, max_size: int = SEARCH_CACHE_MAX) -> None:
    """Thread-safe cache insertion with LRU eviction."""
    with _search_cache_lock:
        _search_cache[key] = (time.time(), value)
        _search_cache.move_to_end(key)
        while len(_search_cache) > max_size:
            _search_cache.popitem(last=False)


def cache_touch(key) -> None:
    """Thread-safe LRU touch: mark key as most-recently-used."""
    with _search_cache_lock:
        if key in _search_cache:
            _search_cache.move_to_end(key)


from infra.memory_common import make_lazy_getattr

__getattr__ = make_lazy_getattr(
    {
        "SEARCH_CACHE_TTL": "fts5_cache_ttl",
        "SEARCH_CACHE_TTL_ENABLED": "fts5_cache",
    }
)
