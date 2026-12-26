"""Answer-level reranking for the search pipeline.

Phase 5: For each candidate, extract a 100–300 token snippet that best
answers the query, then score the snippet-query relevance using the
existing cross-encoder (ms-marco-MiniLM).  This catches cases where a
relevant answer is buried deep in a long document — the main pipeline
scores the whole document, but answer-rerank scores the best snippet.

Pre-computation: hot memo IDs can be pre-scored via cron to keep online
latency tight.  The pre-computed scores are stored in a temp table and
looked up at query time.
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from collections import OrderedDict
from typing import Any, Optional

logger = logging.getLogger(__name__)

_ANSWER_RERANK_BLEND = 0.3  # Weight for answer score in final blend
_SNIPPET_MAX_TOKENS = 300
_SNIPPET_MIN_TOKENS = 50
_PRECOMPUTE_TABLE = "answer_rerank_cache"
_SQL_IN_CHUNK = 500
_RERANK_LRU_MAX = 4096

_rerank_lru_lock = threading.Lock()
_rerank_lru: OrderedDict[tuple[str, int | None, str, str, str, str, str], tuple[float, str]] = (
    OrderedDict()
)


def clear_answer_rerank_cache() -> None:
    """Clear the bounded in-memory answer-rerank LRU cache."""
    with _rerank_lru_lock:
        _rerank_lru.clear()


def _resolve_model_id(model: Any) -> str:
    """Derive a stable cache identifier for the active reranker model."""
    if model is None:
        return "none"
    for attr in ("model_name", "name_or_path", "model_id"):
        val = getattr(model, attr, None)
        if val:
            return str(val)
    inner = getattr(model, "model", None)
    if inner is not None:
        cfg = getattr(inner, "config", None)
        val = getattr(cfg, "_name_or_path", None) if cfg is not None else None
        if val:
            return str(val)
    return f"{type(model).__module__}.{type(model).__qualname__}"


def _scoped_query_hash(query: str, tenant_id: str, model_id: str) -> str:
    """Compute a tenant- and model-scoped SHA-256 query hash."""
    payload = f"{tenant_id}\0{model_id}\0{query}".encode("utf-8", errors="replace")
    return hashlib.sha256(payload).hexdigest()[:16]


def _resolve_db_identity(db_path: Any) -> tuple[str, int | None]:
    """Return (resolved_path, inode) for safe cache keying across DB replacement."""
    if not db_path:
        return ("", None)
    p_str = str(db_path)
    if p_str == ":memory:":
        return (p_str, None)
    try:
        resolved = os.path.realpath(p_str)
        inode: int | None = os.stat(resolved).st_ino
        return (resolved, inode)
    except OSError:
        return (p_str, None)


def _content_digest(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest()[:16]


def _snippet_matches_content(snippet: str, content: str) -> bool:
    """Verify a DB-precomputed snippet still matches current memory content."""
    if not snippet:
        return not content
    return " ".join(snippet.split()) in " ".join(content.split())


def _ensure_cache_schema(conn: Any) -> None:
    """Create answer_rerank_cache table if it doesn't exist (no dropped 083 index)."""
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {_PRECOMPUTE_TABLE} (
            memory_id   TEXT NOT NULL,
            query_hash  TEXT NOT NULL,
            score       REAL NOT NULL,
            snippet     TEXT NOT NULL,
            created_at  REAL NOT NULL DEFAULT (unixepoch()),
            UNIQUE (memory_id, query_hash)
        )
        """
    )


def _extract_snippet(content: str, query: str, max_tokens: int = _SNIPPET_MAX_TOKENS) -> str:
    """Extract the most relevant snippet from content for the query.

    Uses a simple keyword-overlap scoring to find the best window.
    Returns a snippet of ~max_tokens words centered on the best match.
    """
    if not content or not query:
        return content[:max_tokens * 5] if content else ""

    query_words = set(w.lower() for w in query.split() if len(w) >= 3)
    if not query_words:
        # No meaningful query words — return first N tokens
        words = content.split()
        return " ".join(words[:max_tokens])

    words = content.split()
    if len(words) <= max_tokens:
        return content

    # Sliding window: score each window by query word overlap
    best_score = -1
    best_start = 0
    window_size = max_tokens
    step = max(1, window_size // 4)  # 25% overlap

    for start in range(0, len(words) - window_size + 1, step):
        window = words[start : start + window_size]
        window_set = set(w.lower() for w in window if len(w) >= 3)
        score = len(query_words & window_set)
        if score > best_score:
            best_score = score
            best_start = start

    # Expand slightly around best window for context
    expand = window_size // 4
    start = max(0, best_start - expand)
    end = min(len(words), best_start + window_size + expand)
    return " ".join(words[start:end])


def _score_snippet(
    query: str, snippet: str, model: Any = None
) -> float:
    """Score query-snippet relevance using cross-encoder.

    Returns a score in [0, 1].  Uses the existing ms-marco-MiniLM
    cross-encoder if available, otherwise falls back to keyword overlap.
    """
    if not query or not snippet:
        return 0.0

    if model is not None:
        try:
            raw = model.predict(
                [(query, snippet)], show_progress_bar=False, batch_size=1
            )
            # Normalize from [-10, 10] to [0, 1]
            return max(0.0, min(1.0, (float(raw[0]) + 10.0) / 20.0))
        except Exception as e:
            logger.debug("CE score failed, falling back to keyword: %s", e)

    # Fallback: keyword overlap score
    query_words = set(w.lower() for w in query.split() if len(w) >= 3)
    snippet_words = set(w.lower() for w in snippet.split() if len(w) >= 3)
    if not query_words or not snippet_words:
        return 0.0
    overlap = len(query_words & snippet_words)
    return min(1.0, overlap / max(1, len(query_words)))


def answer_rerank(
    conn: Any,
    query: str,
    candidates: list,
    db_path: Any = None,
    blend: float = _ANSWER_RERANK_BLEND,
    model: Any = None,
    display_scores: Optional[dict] = None,
    tenant_id: Optional[str] = None,
    max_candidates: Optional[int] = None,
) -> list:
    """Rerank candidates by answer-level relevance.

    For each candidate:
    1. Extract the best snippet for the query
    2. Score snippet-query relevance via cross-encoder
    3. Blend answer score with original final_score

    Args:
        conn: Database connection (read-only on this hot path; zero sync writes/DDL).
        query: Original query string.
        candidates: List of 12-tuple result rows, sorted by final_score.
        db_path: Path used for inode-aware in-memory LRU cache keying.
        blend: Weight for answer score in final blend.
        model: Optional cross-encoder model instance.
        display_scores: Optional mapping ``{note_id: display_score}`` from
            the post-rank enrichment envelope (search.enrichment). When
            provided, the answer-level blend starts from the *enriched*
            score (concept / centrality / neural-forget surprise already
            folded in) instead of the raw final_score.
        tenant_id: Tenant namespace for strict cache isolation.
        max_candidates: Optional cap on how many top candidates are scored;
            any trailing candidates past the cap are preserved untouched.
            Requires pre-sorted input and does NOT keep head and tail ``r[6]``
            scores on a comparable scale; callers that re-sort globally must
            truncate to ``max_candidates`` or partition head and tail.

    Returns:
        Re-ranked list with blended scores.
    """
    if not candidates or not query:
        return candidates

    tail_candidates: list = []
    if max_candidates is not None and 0 < max_candidates < len(candidates):
        tail_candidates = list(candidates[max_candidates:])
        candidates = candidates[:max_candidates]

    use_cache = model is not None
    eff_tenant = tenant_id or "default"
    model_id = _resolve_model_id(model)
    resolved_db, db_inode = _resolve_db_identity(db_path)
    query_hash = _scoped_query_hash(query, eff_tenant, model_id)
    cached_map: dict[str, tuple[float, str]] = {}
    lru_hits: dict[str, tuple[float, str]] = {}
    item_digests: dict[str, str] = {}

    if use_cache:
        lru_miss_ids: list[str] = []
        with _rerank_lru_lock:
            for item in candidates:
                if not isinstance(item, (list, tuple)) or len(item) < 7 or item[0] is None:
                    continue
                mid = str(item[0])
                content = str(item[1] or "")
                c_hash = _content_digest(content)
                item_digests[mid] = c_hash
                lru_key = (resolved_db, db_inode, eff_tenant, model_id, mid, c_hash, query_hash)
                hit = _rerank_lru.get(lru_key)
                if hit is not None:
                    _rerank_lru.move_to_end(lru_key)
                    lru_hits[mid] = hit
                else:
                    lru_miss_ids.append(mid)

        if lru_miss_ids and conn is not None:
            try:
                for start in range(0, len(lru_miss_ids), _SQL_IN_CHUNK):
                    chunk = lru_miss_ids[start : start + _SQL_IN_CHUNK]
                    placeholders = ",".join("?" for _ in chunk)
                    for mid, c_score, c_snippet in conn.execute(
                        f"SELECT memory_id, score, snippet FROM {_PRECOMPUTE_TABLE} "
                        f"WHERE query_hash = ? AND memory_id IN ({placeholders})",
                        (query_hash, *chunk),
                    ).fetchall():
                        cached_map[str(mid)] = (float(c_score), str(c_snippet))
            except Exception as _ce:
                logger.debug("answer_rerank batch cache lookup failed: %s", _ce)

    results = []
    lru_writes: list[tuple[tuple[str, int | None, str, str, str, str, str], tuple[float, str]]] = []
    for item in candidates:
        if not isinstance(item, (list, tuple)) or len(item) < 7:
            results.append(item)
            continue

        memory_id = item[0]
        mid_str = str(memory_id)
        content = item[1] or ""
        # Honor the enriched baseline when available; fall back to raw r[6].
        if display_scores and memory_id in display_scores:
            try:
                original_score = float(display_scores[memory_id])
            except (TypeError, ValueError):
                original_score = item[6]
        else:
            original_score = item[6]

        cached = None
        if use_cache:
            cached = lru_hits.get(mid_str)
            if cached is None:
                db_hit = cached_map.get(mid_str)
                if db_hit is not None and _snippet_matches_content(db_hit[1], content):
                    cached = db_hit

        if cached is not None:
            answer_score, snippet = cached
        else:
            snippet = _extract_snippet(content, query)
            answer_score = _score_snippet(query, snippet, model=model)
            if use_cache:
                c_hash = item_digests.get(mid_str) or _content_digest(str(content))
                lru_key = (
                    resolved_db,
                    db_inode,
                    eff_tenant,
                    model_id,
                    mid_str,
                    c_hash,
                    query_hash,
                )
                lru_writes.append((lru_key, (answer_score, snippet)))

        # Blend with original score
        blended = original_score * (1.0 - blend) + answer_score * blend
        new_item = list(item)
        new_item[6] = blended
        results.append(tuple(new_item))

    if lru_writes:
        with _rerank_lru_lock:
            for lru_key, val in lru_writes:
                _rerank_lru[lru_key] = val
                _rerank_lru.move_to_end(lru_key)
                while len(_rerank_lru) > _RERANK_LRU_MAX:
                    _rerank_lru.popitem(last=False)

    # Re-sort by updated final_score
    results.sort(
        key=lambda r: r[6] if isinstance(r, (list, tuple)) and len(r) > 6 else 0,
        reverse=True,
    )
    if tail_candidates:
        results.extend(tail_candidates)
    return results


def precompute_for_memory(
    conn: Any,
    memory_id: str,
    content: str,
    queries: list[str],
    model: Any = None,
    tenant_id: Optional[str] = None,
) -> int:
    """Pre-compute answer rerank scores for a memory against multiple queries.

    Called by cron to keep hot memo IDs pre-scored.  Returns the number
    of query-memo pairs scored.
    """
    if not content or not queries:
        return 0

    _ensure_cache_schema(conn)
    scored = 0
    now = time.time()
    eff_tenant = tenant_id or "default"
    model_id = _resolve_model_id(model)

    for query in queries:
        query_hash = _scoped_query_hash(query, eff_tenant, model_id)
        snippet = _extract_snippet(content, query)
        answer_score = _score_snippet(query, snippet, model=model)

        try:
            conn.execute(
                f"INSERT OR REPLACE INTO {_PRECOMPUTE_TABLE} "
                "(memory_id, query_hash, score, snippet, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (memory_id, query_hash, answer_score, snippet, now),
            )
            scored += 1
        except Exception as exc:
            logger.debug("precompute_for_memory failed for %s: %s", memory_id, exc)

    return scored


def clear_stale_cache(conn: Any, max_age_days: int = 7) -> int:
    """Remove stale entries from the answer rerank cache."""
    cutoff = time.time() - (max_age_days * 86400)
    cur = conn.execute(
        f"DELETE FROM {_PRECOMPUTE_TABLE} WHERE created_at < ?", (cutoff,)
    )
    return int(cur.rowcount)
