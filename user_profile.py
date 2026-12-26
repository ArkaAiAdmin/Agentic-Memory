"""User Profiling for agentic-memory.

Tracks what topics, categories, and tags the user frequently accesses.
Builds a preference profile for personalized search ranking.

Opt-in via MEMORY_USER_PROFILE=1.
"""

from __future__ import annotations

import logging
logger = logging.getLogger(__name__)

import json
import os
import threading
import time
from collections import Counter, OrderedDict
from pathlib import Path

from config import resolve_db_path
from infra.db_write_queue import sqlite_write_queue
from infra.memory_common import GLOBAL_MEM_DIR

__all__ = [
    "PROFILE_ENABLED",  # noqa: F822 — dynamically resolved via __getattr__
    "record_access",
    "get_user_profile",
    "personalize_results",
    "profile_stats",
]

# PROFILE_ENABLED is dynamically resolved via __getattr__

_ACCESS_WINDOW_DAYS = 90
_MAX_PROFILE_SIZE = 50
_RECENCY_HALF_LIFE_DAYS = 30  # days for exponential decay of access weight
_PROFILE_CACHE_TTL_SEC = 60.0
_PROFILE_CACHE_MAX = 256
_profile_cache_lock = threading.Lock()
_profile_cache: OrderedDict[tuple[str, int | None, int, int, str], tuple[float, dict]] = (
    OrderedDict()
)
_profile_write_epochs: dict[str, int] = {}


def _resolve_profile_tenant(tenant_id: str | None = None) -> str:
    try:
        from infra.tenant_query import resolve_tenant_id

        return resolve_tenant_id(None, tenant_id)
    except Exception as exc:
        logger.debug("user_profile tenant resolution fallback: %s", exc)
        return tenant_id or "default"


def invalidate_user_profile_cache(db_path: str | Path | None = None) -> None:
    """Bump write epoch and clear cached user profiles (call on profile/DB writes)."""
    with _profile_cache_lock:
        if db_path is None:
            _profile_write_epochs.clear()
            _profile_cache.clear()
            return
        key = str(resolve_db_path(str(db_path)))
        _profile_write_epochs[key] = _profile_write_epochs.get(key, 0) + 1
        stale = [k for k in _profile_cache if k[0] == key]
        for k in stale:
            _profile_cache.pop(k, None)


def _profile_cache_key(
    db: str, window_days: int, tenant_id: str = "default"
) -> tuple[str, int | None, int, int, str]:
    resolved = str(resolve_db_path(db))
    try:
        inode: int | None = os.stat(resolved).st_ino
    except OSError:
        inode = None
    epoch = _profile_write_epochs.get(resolved, 0)
    return (resolved, inode, window_days, epoch, tenant_id)


def _clone_profile(profile: dict) -> dict:
    """Return an isolated shallow-structural clone of a user profile dict.

    ``top_categories``, ``top_tags``, and ``top_notes`` store immutable
    ``(str, float | int)`` tuples, so copying the outer dict and each list
    provides full mutation isolation without ``copy.deepcopy`` overhead.
    """
    cloned = dict(profile)
    for key in ("top_categories", "top_tags", "top_notes"):
        val = cloned.get(key)
        if isinstance(val, list):
            cloned[key] = list(val)
    return cloned


def _store_profile_cache(
    cache_key: tuple[str, int | None, int, int, str], profile: dict
) -> None:
    """Store a defensive copy only if the write epoch has not advanced."""
    resolved, _, _, expected_epoch, _ = cache_key
    with _profile_cache_lock:
        if _profile_write_epochs.get(resolved, 0) != expected_epoch:
            return
        _profile_cache[cache_key] = (time.monotonic(), _clone_profile(profile))
        _profile_cache.move_to_end(cache_key)
        while len(_profile_cache) > _PROFILE_CACHE_MAX:
            _profile_cache.popitem(last=False)
try:
    from config import get_config as _get_up_cfg

    _ACCESS_WINDOW_DAYS = int(getattr(_get_up_cfg(), "user_profile_window_days", 90))
    _MAX_PROFILE_SIZE = int(getattr(_get_up_cfg(), "user_profile_max_size", 50))
    _RECENCY_HALF_LIFE_DAYS = int(
        getattr(_get_up_cfg(), "user_profile_recency_half_life_days", 30)
    )
except Exception as e:
    logger.warning("operation failed: %s", e)


def _decay_weight(days_since_access: float) -> float:
    """Exponential decay weight based on days since last access."""
    return 2 ** (-days_since_access / _RECENCY_HALF_LIFE_DAYS)


def record_access(
    note_id: str,
    source: str = "search",
    category: str | None = None,
    tags: list[str] | None = None,
    db_path: str | None = None,
    tenant_id: str | None = None,
) -> bool:
    """Record that a note was accessed by the user.

    Args:
        note_id: the note that was accessed
        source: how it was accessed (search, list, explicit_read)
        category: note category (for topic tracking)
        tags: note tags (for topic tracking)
        db_path: optional path to memory.db
        tenant_id: tenant namespace for multi-tenant isolation

    Returns:
        True if recorded successfully
    """
    import sys

    if not sys.modules[__name__].PROFILE_ENABLED:
        return False

    if db_path is not None:
        local_mem = resolve_db_path(db_path).parent
        global_mem = Path(GLOBAL_MEM_DIR)
    else:
        try:
            from infra._lazy_imports import get_memory_paths

            _, local_mem, global_mem = get_memory_paths()
        except ImportError:
            return False
    db = db_path if db_path is not None else str(local_mem / "memory.db")
    eff_tenant = _resolve_profile_tenant(tenant_id)

    def _run_write(conn):
        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_profile_access_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                note_id TEXT NOT NULL,
                source TEXT DEFAULT 'search',
                category TEXT,
                tags TEXT,
                accessed_at REAL NOT NULL,
                tenant_id TEXT NOT NULL DEFAULT 'default'
            )
        """)
        cols = {row[1] for row in conn.execute("PRAGMA table_info(user_profile_access_log)").fetchall()}
        if "tenant_id" in cols:
            conn.execute(
                "INSERT INTO user_profile_access_log (note_id, source, category, tags, accessed_at, tenant_id) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (note_id, source, category, json.dumps(tags or []), time.time(), eff_tenant),
            )
        else:
            conn.execute(
                "INSERT INTO user_profile_access_log (note_id, source, category, tags, accessed_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (note_id, source, category, json.dumps(tags or []), time.time()),
            )

    try:
        future = sqlite_write_queue.enqueue_transaction(Path(db), _run_write)
        future.result(timeout=10.0)
        invalidate_user_profile_cache(db)
        return True
    except Exception as _e:
        logger.warning("record_access failed: %s", _e)
        import logging

        logging.getLogger(__name__).debug("user_profile.record_access: error: %s", _e)
        return False


def get_user_profile(
    db_path: str | None = None,
    window_days: int = _ACCESS_WINDOW_DAYS,
    tenant_id: str | None = None,
) -> dict:
    """Build a user preference profile from access history.

    Returns:
        dict with:
        - top_categories: list of (category, score) sorted by access frequency
        - top_tags: list of (tag, score) sorted by access frequency
        - top_notes: list of (note_id, access_count) sorted by access count
        - total_accesses: total number of access events in window
        - active_days: number of distinct days with accesses
    """
    from infra._lazy_imports import get_config

    if not get_config().user_profile:
        return {"enabled": False}

    if db_path is not None:
        local_mem = resolve_db_path(db_path).parent
        global_mem = Path(GLOBAL_MEM_DIR)
    else:
        try:
            from infra._lazy_imports import get_memory_paths

            _, local_mem, global_mem = get_memory_paths()
        except ImportError:
            return {"enabled": True, "error": "memory_common not found"}
    db = db_path if db_path is not None else str(local_mem / "memory.db")
    eff_tenant = _resolve_profile_tenant(tenant_id)

    now_mono = time.monotonic()
    with _profile_cache_lock:
        cache_key = _profile_cache_key(db, window_days, eff_tenant)
        cached = _profile_cache.get(cache_key)
        if cached is not None and (now_mono - cached[0]) < _PROFILE_CACHE_TTL_SEC:
            _profile_cache.move_to_end(cache_key)
            return _clone_profile(cached[1])

    try:
        from infra.db import connection_pool
        conn = connection_pool.get(db, tenant_id=eff_tenant)
        try:
            cutoff = time.time() - (window_days * 86400)
            try:
                rows = conn.execute(
                    "SELECT note_id, category, tags, accessed_at "
                    "FROM user_profile_access_log "
                    "WHERE accessed_at > ? AND tenant_id = ?",
                    (cutoff, eff_tenant),
                ).fetchall()
            except Exception as _tbl_exc:
                err_msg = str(_tbl_exc).lower()
                if "no such table" in err_msg:
                    rows = []
                elif "no such column" in err_msg:
                    rows = conn.execute(
                        "SELECT note_id, category, tags, accessed_at "
                        "FROM user_profile_access_log WHERE accessed_at > ?",
                        (cutoff,),
                    ).fetchall()
                else:
                    raise
        finally:
            connection_pool.put(conn)

        if not rows:
            empty_profile = {
                "enabled": True,
                "top_categories": [],
                "top_tags": [],
                "top_notes": [],
                "total_accesses": 0,
                "active_days": 0,
            }
            _store_profile_cache(cache_key, empty_profile)
            return _clone_profile(empty_profile)

        now = time.time()
        cat_scores: dict[str, float] = {}
        tag_scores: dict[str, float] = {}
        note_counts: Counter[str] = Counter()
        active_days: set[str] = set()

        for note_id, category, tags_json, accessed_at in rows:
            days_ago = (now - accessed_at) / 86400
            weight = _decay_weight(days_ago)

            if category:
                cat_scores[category] = cat_scores.get(category, 0.0) + weight
            try:
                tags = json.loads(tags_json) if tags_json else []
                for tag in tags:
                    tag_scores[tag] = tag_scores.get(tag, 0.0) + weight
            except (json.JSONDecodeError, TypeError):
                pass

            note_counts[note_id] += 1
            day_str = time.strftime("%Y-%m-%d", time.localtime(accessed_at))
            active_days.add(day_str)

        profile = {
            "enabled": True,
            "top_categories": sorted(cat_scores.items(), key=lambda x: x[1], reverse=True)[:_MAX_PROFILE_SIZE],
            "top_tags": sorted(tag_scores.items(), key=lambda x: x[1], reverse=True)[:_MAX_PROFILE_SIZE],
            "top_notes": note_counts.most_common(_MAX_PROFILE_SIZE),
            "total_accesses": len(rows),
            "active_days": len(active_days),
        }
        _store_profile_cache(cache_key, profile)
        return _clone_profile(profile)
    except Exception as e:
        logger.warning("get_user_profile failed: %s", e)
        return {"enabled": True, "error": str(e)}


def personalize_results(
    results: list[dict], profile: dict | None = None, boost_factor: float = 1.5
) -> list[dict]:
    """Re-rank search results based on user profile.

    Boosts results whose category or tags match the user's frequent access patterns.

    Args:
        results: search results with optional "category" and "tags" fields
        profile: user profile dict (from get_user_profile). If None, fetched automatically.
        boost_factor: how much to boost matching results (1.0 = no boost)

    Returns:
        re-sorted results list
    """
    import sys

    if not sys.modules[__name__].PROFILE_ENABLED or not results:
        return results

    if profile is None:
        profile = get_user_profile()
    if not profile.get("enabled") or profile.get("error"):
        return results

    # Build lookup sets from profile
    cat_pref = {cat: score for cat, score in profile.get("top_categories", [])}
    tag_pref = {tag: score for tag, score in profile.get("top_tags", [])}

    if not cat_pref and not tag_pref:
        return results

    max_cat = max(cat_pref.values()) if cat_pref else 1
    max_tag = max(tag_pref.values()) if tag_pref else 1

    for r in results:
        score_key = "final_score" if "final_score" in r else "score"
        base_score = r.get(score_key, 0.0) or 0.0
        boost = 0.0

        cat = r.get("category", "")
        if cat and cat in cat_pref:
            boost += (cat_pref[cat] / max_cat) * (boost_factor - 1.0)

        tags = r.get("tags", [])
        if isinstance(tags, str):
            try:
                tags = json.loads(tags)
            except (json.JSONDecodeError, TypeError):
                tags = [t.strip() for t in tags.split(",") if t.strip()]

        for tag in tags:
            if tag in tag_pref:
                boost += (tag_pref[tag] / max_tag) * (boost_factor - 1.0) * 0.5

        new_score = base_score * (1.0 + min(boost, boost_factor - 1.0))
        r[score_key] = new_score
        if score_key == "final_score":
            r["score"] = new_score

    results.sort(
        key=lambda x: float(x.get("final_score", 0.0) if "final_score" in x else x.get("score", 0.0)),
        reverse=True,
    )
    return results


def profile_stats(db_path: str | None = None) -> dict:
    """Return user profiling statistics."""
    from infra._lazy_imports import get_config

    if not get_config().user_profile:
        return {"enabled": False}

    if db_path is not None:
        local_mem = resolve_db_path(db_path).parent
        global_mem = Path(GLOBAL_MEM_DIR)
    else:
        try:
            from infra._lazy_imports import get_memory_paths

            _, local_mem, global_mem = get_memory_paths()
        except ImportError:
            return {"enabled": True, "error": "memory_common not found"}
    db = db_path if db_path is not None else str(local_mem / "memory.db")

    try:
        from infra.db import connection_pool
        conn = connection_pool.get(db)
        try:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS user_profile_access_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    note_id TEXT NOT NULL,
                    source TEXT DEFAULT 'search',
                    category TEXT,
                    tags TEXT,
                    accessed_at REAL NOT NULL
                )
            """)
            total_row = conn.execute(
                "SELECT COUNT(*) FROM user_profile_access_log"
            ).fetchone()
            total = int(total_row[0]) if total_row is not None else 0
            recent_row = conn.execute(
                "SELECT COUNT(*) FROM user_profile_access_log WHERE accessed_at > ?",
                (time.time() - 86400,),
            ).fetchone()
            recent = int(recent_row[0]) if recent_row is not None else 0
            unique_notes_row = conn.execute(
                "SELECT COUNT(DISTINCT note_id) FROM user_profile_access_log"
            ).fetchone()
            unique_notes = int(unique_notes_row[0]) if unique_notes_row is not None else 0
            return {
                "enabled": True,
                "total_access_events": total,
                "access_events_last_24h": recent,
                "unique_notes_accessed": unique_notes,
            }
        finally:
            connection_pool.put(conn)
    except Exception as _e:
        logger.warning("profile_stats failed: %s", _e)
        import logging

        logging.getLogger(__name__).debug("user_profile.profile_stats: error: %s", _e)
        return {"enabled": True, "error": "stats unavailable"}


from infra.memory_common import make_lazy_getattr

__getattr__ = make_lazy_getattr({"PROFILE_ENABLED": ("features", lambda f: f.user_profile)})
