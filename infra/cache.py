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
import re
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

# The actual LRU cache instance is instantiated below once
# _IndexedSearchCache is defined.  Preserve existing container/lock identity
# across importlib.reload() so callers holding references stay synchronized.
_prev_search_cache = globals().get("_search_cache")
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
# Forward index: maps cache_key → set of note_ids registered for that entry.
# Keeps LRU eviction and clear() O(k) with zero orphan entries in
# _cache_note_index.
_prev_cache_key_notes = globals().get("_cache_key_notes")
_cache_key_notes: dict[str, set[str]] = (
    _prev_cache_key_notes if _prev_cache_key_notes is not None else {}
)
_prev_cache_note_index_lock = globals().get("_cache_note_index_lock")
_cache_note_index_lock: threading.Lock = (
    _prev_cache_note_index_lock if _prev_cache_note_index_lock is not None else threading.Lock()
)

_MISSING = object()
_UNKNOWN_TENANTS = frozenset({"", "unknown", "none", "null"})
_TID_ANCHOR_RE = re.compile(r":swm=[01]:uh=[01](?::hs=[01])?:tid=")
_MODE_CAT_RE = re.compile(r":mode=[^:]*:cat=(?P<cat>.*?):proj=", re.DOTALL)
_INCLUDE_GLOBAL_MODE_RE = re.compile(
    r":\d+:(?:True|False):(?:True|False):[^:]+:(?:True|False)"
    r":(?P<include_global>True|False)"
    r":(?:True|False):(?:True|False):(?:True|False)"
    r":[0-9a-f]{8}:mode="
)
_SCOPE_SENTINELS = (":tid=", ":ns=", ":aid=")
_FC_MCC_SUFFIX_RE = re.compile(r":fc=[01]:mcc=\d+$")


def _clear_index_entries() -> None:
    """Clear both note→keys and key→notes indexes (never acquires cache lock)."""
    with _cache_note_index_lock:
        _cache_note_index.clear()
        _cache_key_notes.clear()


def _unlink_cache_key(cache_key) -> None:
    """Remove ``cache_key`` from ``_cache_key_notes`` and ``_cache_note_index``."""
    with _cache_note_index_lock:
        nids = _cache_key_notes.pop(cache_key, None)
        if not nids:
            return
        for nid in nids:
            keys = _cache_note_index.get(nid)
            if keys is not None:
                keys.discard(cache_key)
                if not keys:
                    _cache_note_index.pop(nid, None)


def _normalize_tenant_id(tenant_id: str | None) -> str | None:
    """Return stripped tenant_id, or None when missing/empty/unknown."""
    if not isinstance(tenant_id, str):
        return None
    cleaned = tenant_id.strip()
    if cleaned.lower() in _UNKNOWN_TENANTS:
        return None
    return cleaned


def _normalize_category(category: str | None) -> str | None:
    """Return stripped lowercase category, or None when unfiltered/empty."""
    if not isinstance(category, str):
        return None
    cleaned = category.strip().lower()
    if not cleaned or cleaned == "none":
        return None
    return cleaned


def _extract_cache_key_scope(
    cache_key: object,
) -> tuple[str | None, str | None, bool | None]:
    """Extract ``(tenant_id, category, include_global)`` from a cache key.

    Fails closed (returns ``None`` for any component) when the expected
    structural delimiters are absent or appear ambiguously.
    """
    if not isinstance(cache_key, str):
        return (None, None, None)

    anchors = list(_TID_ANCHOR_RE.finditer(cache_key))
    if len(anchors) != 1:
        return (None, None, None)
    anchor = anchors[0]
    prefix = cache_key[: anchor.start()]
    tail = cache_key[anchor.end() :]

    ns_idx = tail.find(":ns=")
    if ns_idx == -1:
        return (None, None, None)
    raw_tid = tail[:ns_idx]
    after_ns = tail[ns_idx + 4 :]

    aid_idx = after_ns.find(":aid=")
    if aid_idx == -1:
        return (None, None, None)
    raw_ns = after_ns[:aid_idx]
    raw_aid = _FC_MCC_SUFFIX_RE.sub("", after_ns[aid_idx + 5 :], count=1)

    if any(":" in part for part in (raw_tid, raw_ns, raw_aid)):
        tid = None
    else:
        tid = _normalize_tenant_id(raw_tid)

    cat: str | None = None
    cat_matches = list(_MODE_CAT_RE.finditer(prefix))
    if len(cat_matches) == 1:
        raw_cat = cat_matches[0].group("cat")
        if ":cat=" not in raw_cat and ":proj=" not in raw_cat:
            cat = _normalize_category(raw_cat)

    include_global: bool | None = None
    ig_matches = list(_INCLUDE_GLOBAL_MODE_RE.finditer(prefix))
    if len(ig_matches) == 1:
        if len(cat_matches) == 1 and ig_matches[0].end() == cat_matches[0].start() + 6:
            raw_ig = ig_matches[0].group("include_global")
            if raw_ig == "True":
                include_global = True
            elif raw_ig == "False":
                include_global = False

    return (tid, cat, include_global)


class _IndexedSearchCache(OrderedDict):
    """OrderedDict subclass keeping note/key reverse indexes synchronized."""

    def clear(self) -> None:
        with _search_cache_lock:
            super().clear()
            _clear_index_entries()

    def pop(self, key, default=_MISSING):
        with _search_cache_lock:
            val = super().pop(key, _MISSING)
            if val is _MISSING:
                if default is _MISSING:
                    raise KeyError(key)
                return default
            _unlink_cache_key(key)
            return val

    def popitem(self, last: bool = True):
        with _search_cache_lock:
            key, val = super().popitem(last=last)
            _unlink_cache_key(key)
            return key, val

    def __delitem__(self, key) -> None:
        with _search_cache_lock:
            super().__delitem__(key)
            _unlink_cache_key(key)

    def __setitem__(self, key, value) -> None:
        with _search_cache_lock:
            if key in self:
                _unlink_cache_key(key)
            super().__setitem__(key, value)

    def update(self, *args, **kwargs) -> None:
        with _search_cache_lock:
            if len(args) > 1:
                raise TypeError(
                    f"update expected at most 1 argument, got {len(args)}"
                )
            if args:
                other = args[0]
                if hasattr(other, "keys"):
                    for key in other.keys():
                        self[key] = other[key]
                else:
                    for key, value in other:
                        self[key] = value
            for key, value in kwargs.items():
                self[key] = value


_search_cache: OrderedDict = (
    _prev_search_cache if _prev_search_cache is not None else _IndexedSearchCache()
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
    clean_ids = (
        {nid for nid in note_ids if isinstance(nid, str) and nid}
        if note_ids
        else set()
    )
    if not clean_ids:
        with _search_cache_lock:
            _unlink_cache_key(cache_key)
        return
    with _search_cache_lock:
        if cache_key not in _search_cache:
            return
        with _cache_note_index_lock:
            prev_ids = _cache_key_notes.pop(cache_key, None)
            if prev_ids:
                for old_nid in prev_ids:
                    if old_nid not in clean_ids:
                        keys = _cache_note_index.get(old_nid)
                        if keys is not None:
                            keys.discard(cache_key)
                            if not keys:
                                _cache_note_index.pop(old_nid, None)
            _cache_key_notes[cache_key] = set(clean_ids)
            for nid in clean_ids:
                _cache_note_index.setdefault(nid, set()).add(cache_key)


def invalidate_cache_for_note(
    note_id: str,
    tenant_id: str | None = None,
    category: str | None = None,
) -> int:
    """Evict all cache entries that contain the given note_id.

    Returns the number of entries evicted.  When ``note_id`` is not tracked
    (e.g. a newly saved note), falls back to tenant-scoped invalidation:
    evicting same-tenant entries matching ``category`` or unfiltered (plus
    any entries lacking a valid tenant tag, fail-closed).  If ``tenant_id``
    is missing/empty/unknown, clears the entire search cache fail-closed.

    Uses try_lock to avoid blocking searcher threads — if the lock is
    already held, the invalidation is skipped (the cache may be stale
    but the system won't deadlock).
    """
    if not _search_cache_lock.acquire(blocking=False):
        return 0
    evicted = 0
    try:
        norm_tenant = _normalize_tenant_id(tenant_id)
        if norm_tenant is None:
            evicted = len(_search_cache)
            _search_cache.clear()
            _clear_index_entries()
            return evicted

        is_default_tenant = norm_tenant == "default"
        candidate_keys: list[str] = []
        if isinstance(note_id, str) and note_id:
            with _cache_note_index_lock:
                keys = _cache_note_index.get(note_id)
                if keys:
                    for k in list(keys):
                        key_tid, _, key_include_global = _extract_cache_key_scope(k)
                        if (
                            key_tid is None
                            or key_tid == norm_tenant
                            or (is_default_tenant and key_include_global is not False)
                        ):
                            keys.discard(k)
                            candidate_keys.append(k)
                    if not keys:
                        _cache_note_index.pop(note_id, None)

        for k in candidate_keys:
            if k in _search_cache:
                _search_cache.pop(k, None)
                evicted += 1
            else:
                _unlink_cache_key(k)

        if evicted > 0:
            return evicted

        norm_category = _normalize_category(category)
        fallback_keys: list[str] = []
        for k in list(_search_cache.keys()):
            key_tid, key_cat, key_include_global = _extract_cache_key_scope(k)
            if key_tid is None:
                fallback_keys.append(k)
            elif key_tid == norm_tenant or (
                is_default_tenant and key_include_global is not False
            ):
                if norm_category is None or key_cat is None or key_cat == norm_category:
                    fallback_keys.append(k)

        for k in fallback_keys:
            if k in _search_cache:
                _search_cache.pop(k, None)
                evicted += 1
        return evicted
    finally:
        _search_cache_lock.release()


def clear_all_caches() -> None:
    """Clear all search, vector, CE, scoring, skill, and fusion caches across the pipeline."""
    global _fts5_cache_cleared
    with _search_cache_lock:
        _search_cache.clear()
        _clear_index_entries()
        _fts5_cache_cleared = True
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
    """Thread-safe cache insertion with LRU eviction and index cleanup."""
    with _search_cache_lock:
        _unlink_cache_key(key)
        _search_cache[key] = (time.time(), value)
        _search_cache.move_to_end(key)
        limit = max(0, max_size)
        while _search_cache and len(_search_cache) > limit:
            evicted_key, _ = _search_cache.popitem(last=False)
            _unlink_cache_key(evicted_key)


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
