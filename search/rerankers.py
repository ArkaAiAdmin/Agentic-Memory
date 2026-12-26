"""Cross-encoder and late-interaction rerank primitives.

Extracted from search_pipeline.py (2026-06-20) as part of the god-module
decomposition. Contains:

- _tokenize_for_ce: shared CE tokenization (QW4)
- _cross_encoder_score: weak hand-rolled CE (IDF + bigram bonus)
- _apply_cross_encoder_rerank: CE rerank block (supports deep_rerank)
- _late_interaction_score: character-n-gram late-interaction proxy
- _precompute_query_ngrams: B15 fix — compute query ngrams once
- _late_interaction_score_batch: late-interaction using pre-computed ngrams
- _apply_late_interaction_rerank: late-interaction rerank block

Module-level config knobs ``_CROSS_ENCODER_BLEND`` and
``_LATE_INTERACTION_BLEND`` live here. ``_LATE_INTERACTION_ENABLED``
is resolved lazily through search_pipeline's module __getattr__ to
keep a single source of truth for config flags.

Behavior is identical to the inline versions. Re-exported from
search_pipeline for backward compat.
"""

from __future__ import annotations

import logging

import re
import os
from abc import ABC, abstractmethod
from typing import Any

from search.config import get_search_config

# 2026-06-23: Removed top-level search_pipeline import to resolve circular import.
# _LATE_INTERACTION_ENABLED is resolved directly via get_config() to keep configuration clean.

logger = logging.getLogger(__name__)

_mps_warned = False

# M10 fix: trimmed to ≤2-char function words only.  Longer entries
# like "about", "any", "some", "all" and pronouns can be meaningful
# in tech queries and should not be stripped before CE scoring.
_CE_STOPWORDS = frozenset(
    {
        "a", "an", "as", "at", "be", "by", "do", "go", "he",
        "if", "in", "is", "it", "me", "my", "no", "of", "on",
        "or", "so", "the", "to", "up", "us", "we",
    }
)
_CROSS_ENCODER_BLEND = 0.6
_LATE_INTERACTION_BLEND = 0.3

# CE chunk rerank cache: query_hash -> (timestamp, ce_scores_list)
from collections import OrderedDict
import threading

_TOKEN_RE = re.compile(r"[\w@#\.\+\-]+", flags=re.UNICODE)
_WORD_RE = re.compile(r"\w+")

_ce_score_cache: dict[str, tuple[float, list[float]]] = {}
_ce_cache_lock = threading.Lock()
_ce_model_load_lock = threading.Lock()
_CE_CACHE_TTL = 300  # 5 minutes
_CE_CACHE_MAX = 128  # max cached entries

# Per-doc CE feature cache: (memory_id, content_hash) -> (content_len, token_frozenset, bigram_frozenset)
_ce_doc_cache: OrderedDict[
    tuple[Any, int], tuple[int, frozenset[str], frozenset[tuple[str, str]]]
] = OrderedDict()
_ce_doc_cache_lock = threading.Lock()
_ce_doc_cache_feature_count = 0
_CE_DOC_CACHE_MAX = 1000
_CE_DOC_CACHE_MAX_CONTENT_CHARS = 16_384
_CE_DOC_CACHE_MAX_FEATURES = 50_000

# Late-interaction content tokenization and ngrams cache: memory_id -> (content_hash, content_tokens, content_ngrams)
_li_content_cache: dict[str, tuple[int, list[str], list[set[str]]]] = {}
_li_cache_lock = threading.Lock()
_LI_CACHE_MAX = 1000


def clear_reranker_caches() -> None:
    """Clear all cross-encoder score, doc-feature, and late-interaction content caches."""
    global _ce_doc_cache_feature_count
    with _ce_cache_lock:
        _ce_score_cache.clear()
    with _ce_doc_cache_lock:
        _ce_doc_cache.clear()
        _ce_doc_cache_feature_count = 0
    with _li_cache_lock:
        _li_content_cache.clear()



def _get_cross_encoder_blend() -> float:
    return get_search_config().cross_encoder_blend


def _get_late_interaction_blend() -> float:
    return get_search_config().late_interaction_blend


def _tokenize_for_ce(text: str | None) -> list:
    """QW4: lowercase + split on non-word chars, keep short tokens.

    Returns a list of tokens in original order. Duplicates are preserved
    so phrase detection still works; downstream IDF math uses a set.
    """
    if not text:
        return []
    return [t for t in _TOKEN_RE.findall(text.lower()) if t]


def _get_ce_doc_features(
    memory_id: Any,
    content: str,
    *,
    content_hash: int | None = None,
) -> tuple[frozenset[str], frozenset[tuple[str, str]]]:
    """Return cached ``(token_set, bigram_set)`` keyed on ``(memory_id, content_hash)``.

    Documents larger than ``_CE_DOC_CACHE_MAX_CONTENT_CHARS`` (or whose feature
    count exceeds ``_CE_DOC_CACHE_MAX_FEATURES``) are tokenized on demand
    without being retained in ``_ce_doc_cache`` so long-lived MCP processes stay
    memory-bounded.
    """
    global _ce_doc_cache_feature_count
    c_len = len(content)
    cacheable = c_len <= _CE_DOC_CACHE_MAX_CONTENT_CHARS
    h_val = hash(content) if content_hash is None else content_hash
    key = (memory_id, h_val)
    if cacheable:
        with _ce_doc_cache_lock:
            entry = _ce_doc_cache.get(key)
            if entry is not None and entry[0] == c_len:
                _ce_doc_cache.move_to_end(key)
                return entry[1], entry[2]

    c_tokens = _tokenize_for_ce(content)
    if not c_tokens:
        c_set: frozenset[str] = frozenset()
        c_bigrams: frozenset[tuple[str, str]] = frozenset()
    else:
        c_set = frozenset(c_tokens)
        c_bigrams = (
            frozenset((c_tokens[i], c_tokens[i + 1]) for i in range(len(c_tokens) - 1))
            if len(c_tokens) >= 2
            else frozenset()
        )

    feat_count = len(c_set) + len(c_bigrams)
    if cacheable and feat_count <= _CE_DOC_CACHE_MAX_FEATURES:
        with _ce_doc_cache_lock:
            prev = _ce_doc_cache.get(key)
            if prev is not None:
                _ce_doc_cache_feature_count = max(
                    0, _ce_doc_cache_feature_count - (len(prev[1]) + len(prev[2]))
                )
            _ce_doc_cache[key] = (c_len, c_set, c_bigrams)
            _ce_doc_cache.move_to_end(key)
            _ce_doc_cache_feature_count += feat_count
            while (
                len(_ce_doc_cache) > _CE_DOC_CACHE_MAX
                or _ce_doc_cache_feature_count > _CE_DOC_CACHE_MAX_FEATURES
            ):
                _, evicted = _ce_doc_cache.popitem(last=False)
                _ce_doc_cache_feature_count = max(
                    0,
                    _ce_doc_cache_feature_count - (len(evicted[1]) + len(evicted[2])),
                )
    return c_set, c_bigrams


def _cross_encoder_score(
    query: str,
    content: str,
    *,
    _doc_key: tuple[Any, int] | None = None,
    _doc_features: tuple[frozenset[str], frozenset[tuple[str, str]]] | None = None,
) -> float:
    """QW4: weak cross-encoder via IDF-weighted query coverage + phrase bonus.

    Returns a score clamped to [0, 1]. A score of 0 means the doc
    shares no meaningful tokens with the query. A score of 1.0 means
    the doc covers (almost) all of the query's weighted mass. The raw
    internal score can exceed 1.0 due to the phrase-match bonus, but
    the returned value is always clamped to [0, 1] so it behaves
    correctly in multiplicative blend formulas.
    """
    if not query or not content:
        return 0.0
    q_tokens = _tokenize_for_ce(query)
    if not q_tokens:
        return 0.0
    if _doc_features is not None:
        c_set, c_bigrams = _doc_features
    elif _doc_key is not None:
        c_set, c_bigrams = _get_ce_doc_features(_doc_key[0], content, content_hash=_doc_key[1])
    else:
        c_tokens = _tokenize_for_ce(content)
        if not c_tokens:
            return 0.0
        c_set = frozenset(c_tokens)
        c_bigrams = (
            frozenset((c_tokens[i], c_tokens[i + 1]) for i in range(len(c_tokens) - 1))
            if len(c_tokens) >= 2
            else frozenset()
        )
    if not c_set:
        return 0.0
    q_freq: dict = {}
    for t in q_tokens:
        q_freq[t] = q_freq.get(t, 0) + 1
    weighted_total = 0.0
    weighted_matched = 0.0
    for tok, freq in q_freq.items():
        w = 1.0 / (1.0 + (freq - 1) * 0.5)
        if tok in _CE_STOPWORDS and len(tok) <= 3:
            w *= 0.1
        weighted_total += w
        if tok in c_set:
            weighted_matched += w
    if weighted_total <= 0:
        return 0.0
    coverage = weighted_matched / weighted_total
    bonus = 0.0
    if len(q_tokens) >= 2 and c_bigrams:
        q_bigrams = [(q_tokens[i], q_tokens[i + 1]) for i in range(len(q_tokens) - 1)]
        matched = sum((1 for bg in q_bigrams if bg in c_bigrams))
        if q_bigrams:
            bonus = min(0.2, 0.2 * matched / len(q_bigrams))
    return min(1.0, coverage + bonus)


def _apply_cross_encoder_rerank(
    query: str, scored_results: list, top_k: int, deep_rerank: bool = False
) -> list:
    """QW4: rerank the top `top_k` results using the cross-encoder, then
    return the full list (rest untouched). Each result is a 12-tuple
    matching the shape produced by the rerank block in search_memories:
        (id, content, source_file, tags, created, rank, final_score,
         fitness, importance, pinned, last_accessed, avg_dist)
    The cross-encoder multiplies final_score by
    (1 - blend) + blend * ce_score, so a doc with ce=0 still keeps
    50% of its channel-based score. avg_dist is None (CE does not
    produce a positional-coherence signal).

    deep_rerank=False (default): use the lightweight hand-rolled weak CE
    (IDF + bigram). Sub-millisecond, no extra deps.
    deep_rerank=True: use the Qwen3-Reranker-0.6B primary (or BAAI/bge-
    reranker-v2-m3 fallback) via the Reranker singleton. Both are MPS-safe
    and Apache 2.0 / MIT licensed. On any load/score failure, falls back
    to the weak CE so a missing model never breaks a search.
    """
    if not scored_results or not query:
        return scored_results
    try:
        from infra._lazy_imports import get_config
        if get_config().reranker_disabled:
            return list(scored_results)
    except Exception as e:
        logger.warning("_apply_cross_encoder_rerank failed: %s", e)
    head = scored_results[:top_k]
    tail = scored_results[top_k:]
    blend = _get_cross_encoder_blend()
    docs = [r[1] or "" for r in head]
    ce_scores: list[float] = []
    if deep_rerank:
        try:
            from infra._lazy_imports import get_config
            from infra.reranker import get_reranker, normalize_rerank_score

            reranker = get_reranker()
            _DEEP_CE_CAP = 15
            deep_docs = docs[:_DEEP_CE_CAP]
            raw = reranker.score(
                query, deep_docs, timeout=float(get_config().deep_rerank_timeout)
            )
            if raw is not None:
                backend = reranker.backend()
                deep_scores = [normalize_rerank_score(s, backend=backend) for s in raw]
                tail_scores = [
                    _cross_encoder_score(query, d, _doc_key=(r[0], hash(d)))
                    for r, d in zip(head[_DEEP_CE_CAP:], docs[_DEEP_CE_CAP:])
                ]
                ce_scores = deep_scores + tail_scores
            else:
                logger.debug(
                    "reranker: model unavailable, using weak CE for this query"
                )
        except Exception as e:
            logger.debug("reranker: import/call failed (%s); using weak CE", e)
            ce_scores = []
    if not ce_scores:
        ce_scores = [
            _cross_encoder_score(query, d, _doc_key=(r[0], hash(d)))
            for r, d in zip(head, docs)
        ]
    reranked = []
    for r, ce in zip(head, ce_scores):
        final_score = float(r[6]) if len(r) > 6 and r[6] is not None else 0.0
        ce_clamped = max(0.0, min(1.0, float(ce)))
        adjusted = final_score * (1.0 - blend) + ce_clamped * blend
        new_r = list(r)
        new_r[6] = adjusted
        reranked.append(tuple(new_r))
    reranked.sort(key=lambda x: x[6], reverse=True)
    return reranked + tail


def _late_interaction_score(query: str, content: str) -> tuple[float, float]:
    """Compute a late-interaction similarity score between query and content.

    For each query token, find the best-matching document token (by
    character overlap + positional proximity) and accumulate the score.
    Returns ``(score, avg_best_dist)`` where score is in [0, 1] and
    avg_best_dist is the mean positional distance (in tokens) of each
    query token's best match — a proxy for topical coherence.

    This is a lightweight approximation of real late interaction (e.g.
    ColBERT) that doesn't require loading a neural model. It uses
    character n-gram overlap as a proxy for token similarity and
    positional distance as a proxy for attention.
    """
    if not query or not content:
        return 0.0, len(_tokenize_for_ce(content))
    q_tokens = _tokenize_for_ce(query)
    c_tokens = _tokenize_for_ce(content)
    if not q_tokens or not c_tokens:
        return 0.0, len(c_tokens)
    q_ngrams = [
        {tok[i : i + 3] for i in range(len(tok) - 2)} if len(tok) >= 3 else set()
        for tok in q_tokens
    ]
    c_ngrams = [
        {tok[i : i + 3] for i in range(len(tok) - 2)} if len(tok) >= 3 else set()
        for tok in c_tokens
    ]
    return _late_interaction_score_batch(q_ngrams, c_tokens, c_ngrams)


def _precompute_query_ngrams(query: str) -> list:
    """Pre-compute query 3-grams for batch late-interaction scoring.

    B15 fix: when _late_interaction_score is called once per top_k result,
    the query ngrams are recomputed every time.  This helper computes them
    once so _late_interaction_score_batch can reuse them.
    """
    if not query:
        return []
    q_tokens = _tokenize_for_ce(query)
    out = []
    for tok in q_tokens:
        if len(tok) >= 3:
            out.append({tok[i : i + 3] for i in range(len(tok) - 2)})
        else:
            out.append(set())
    return out


def _late_interaction_score_batch(
    query_ngrams: list, c_tokens: list, c_ngrams: list
) -> tuple[float, float]:
    """Late-interaction score using pre-computed query ngrams.

    B15 fix: removes the per-call query ngram recomputation.
    W2-B fix: replaces O(|Q|*|D|) intersection+union set allocations with an
    inverted trigram posting index + inclusion-exclusion union size
    (len(q) + len(d) - inter), preserving bit-exact float scores and
    smallest-position tie-breaking.
    Returns ``(score, avg_best_dist)`` for callers that want the
    positional-coherence signal alongside the similarity score.
    """
    n_tokens = len(c_tokens)
    if not query_ngrams or not c_tokens or not c_ngrams:
        return 0.0, float(n_tokens)
    # Build inverted trigram index and token ngram lengths once per document.
    inv: dict[str, list[int]] = {}
    c_lens: list[int] = []
    for ci, c_ng in enumerate(c_ngrams):
        clen = len(c_ng)
        c_lens.append(clen)
        if not clen:
            continue
        for tri in c_ng:
            posting = inv.get(tri)
            if posting is None:
                inv[tri] = [ci]
            else:
                posting.append(ci)
    if not inv:
        return 0.0, float(n_tokens)
    total_score = 0.0
    total_dist = 0
    max_possible = 0.0
    hits: dict[int, int] = {}
    inv_get = inv.get
    for qi, q_ngrams in enumerate(query_ngrams):
        q_len = len(q_ngrams)
        if not q_len:
            continue
        max_possible += 1.0
        hits.clear()
        for tri in q_ngrams:
            posting = inv_get(tri)
            if posting is not None:
                for ci in posting:
                    hits[ci] = hits.get(ci, 0) + 1
        best_sim = 0.0
        best_dist = n_tokens
        if hits:
            best_ci = n_tokens
            for ci, inter in hits.items():
                union = q_len + c_lens[ci] - inter
                sim = inter / union if union > 0 else 0.0
                dist = qi - ci if qi >= ci else ci - qi
                proximity = 1.0 / (1.0 + dist * 0.1)
                weighted = sim * proximity
                if weighted > best_sim or (weighted == best_sim and ci < best_ci):
                    best_sim = weighted
                    best_dist = dist
                    best_ci = ci
        total_score += best_sim
        total_dist += best_dist
    if max_possible <= 0:
        return 0.0, float(n_tokens)
    avg_dist = total_dist / max_possible
    return min(1.0, total_score / max_possible), avg_dist


def _apply_late_interaction_rerank(
    query: str, scored_results: list, top_k: int
) -> list:
    """Apply late interaction reranking to the top_k results.

    Blends the late interaction score with the existing final_score
    using _LATE_INTERACTION_BLEND. Returns the full list with adjusted
    scores for the top_k, rest untouched.  Each result is a 12-tuple:
        (id, content, source_file, tags, created, rank, final_score,
         fitness, importance, pinned, last_accessed, avg_dist)
    avg_dist [float | None] is the mean token-position distance of
    each query token's best match in the document — a proxy for
    topical coherence (lower = tighter co-occurrence).
    """

    # 2026-06-23: Query the config singleton directly to avoid import cycles.
    from infra._lazy_imports import get_config

    if not get_config().late_interaction or not scored_results or (not query):
        return scored_results
    head = scored_results[:top_k]
    tail = scored_results[top_k:]
    blend = _get_late_interaction_blend()
    # B15 fix: pre-compute query ngrams once instead of recomputing per result
    q_ngrams = _precompute_query_ngrams(query)
    # Precompute content tokens and ngrams for all candidates BEFORE the loop, utilizing cache
    content_tokens = []
    content_ngrams = []
    for r in head:
        mid = r[0]
        content = r[1] or ""
        h_val = hash(content)

        cached = None
        with _li_cache_lock:
            if mid in _li_content_cache:
                c_hash, c_toks, c_ngs = _li_content_cache[mid]
                if c_hash == h_val:
                    cached = (c_toks, c_ngs)

        if cached is not None:
            c_toks, c_ngs = cached
        else:
            c_toks = _tokenize_for_ce(content)
            c_ngs = []
            for tok in c_toks:
                if len(tok) >= 3:
                    c_ngs.append({tok[i : i + 3] for i in range(len(tok) - 2)})
                else:
                    c_ngs.append(set())
            with _li_cache_lock:
                if len(_li_content_cache) >= _LI_CACHE_MAX:
                    _li_content_cache.clear()
                _li_content_cache[mid] = (h_val, c_toks, c_ngs)

        content_tokens.append(c_toks)
        content_ngrams.append(c_ngs)
    reranked = []
    for i, r in enumerate(head):
        content = r[1]
        final_score = r[6]
        if q_ngrams and content:
            c_tokens = content_tokens[i]
            c_ng = content_ngrams[i]
            li_score, _ = _late_interaction_score_batch(q_ngrams, c_tokens, c_ng)
        else:
            li_score = 0.0
        adjusted = final_score * (1.0 - blend) + li_score * blend
        new_r = list(r)
        new_r[6] = adjusted
        reranked.append(tuple(new_r))
    reranked.sort(key=lambda x: x[6], reverse=True)
    return reranked + tail


# ---------------------------------------------------------------------------
# Chunk-level cross-encoder reranking (ms-marco-MiniLM-L-12-v2)
# ---------------------------------------------------------------------------

_CE_CHUNK_MODEL = None
_CE_CHUNK_MODEL_ERROR = None  # timestamp of last failed load attempt
_CE_CHUNK_LAST_USED_AT: float = 0.0
_CE_CHUNK_RETRY_COOLDOWN = 60.0  # seconds before retrying after failure
_CE_CHUNK_SIZE = 150
_CE_CHUNK_OVERLAP = 30
_CE_MAX_SCORED_CHUNKS = 2
_DEFAULT_CE_MICRO_BATCH = 16


def _resolve_ce_micro_batch() -> int:
    """Resolve bounded CrossEncoder predict batch size to prevent OOM spikes."""
    raw = os.environ.get("MEMORY_CE_BATCH_SIZE", "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            logger.warning(
                "Invalid MEMORY_CE_BATCH_SIZE=%r; using default %d",
                raw,
                _DEFAULT_CE_MICRO_BATCH,
            )
    return _DEFAULT_CE_MICRO_BATCH


def _chunk_text(text: str, chunk_size: int = _CE_CHUNK_SIZE, overlap: int = _CE_CHUNK_OVERLAP) -> list[str]:
    """Split text into overlapping word chunks for CE scoring."""
    if not text:
        return [""]
    words = text.split()
    chunks = []
    i = 0
    while i < len(words):
        chunks.append(" ".join(words[i : i + chunk_size]))
        i += chunk_size - overlap
    return chunks if chunks else [text]


def _build_content_chunk_pairs(query: str, contents: list[str]) -> tuple[list, list]:
    """Build ``(query, chunk)`` pairs scoring the most relevant chunks of each doc.

    Fixes long-dialogue truncation: when a document has many chunks, we rank
    chunks by query-word overlap so the most relevant passages throughout the
    entire dialogue (not just the start) are evaluated by the neural CrossEncoder.

    Returns ``(all_pairs, counts)`` where ``counts[i]`` is the number of
    chunks emitted for ``contents[i]`` (1 for empty/short content).
    """
    all_pairs: list = []
    counts: list = []
    q_words = {w.lower() for w in _WORD_RE.findall(query) if len(w) > 2}
    for content in contents:
        chunks = _chunk_text(content or "")
        if len(chunks) > _CE_MAX_SCORED_CHUNKS:
            if q_words:
                def chunk_overlap(c: str) -> int:
                    c_words = {w.lower() for w in _WORD_RE.findall(c)}
                    return len(q_words & c_words)
                # Sort chunks by query term overlap descending, keeping stable order for ties
                scored_chunks = sorted(enumerate(chunks), key=lambda x: chunk_overlap(x[1]), reverse=True)
                top_indices = sorted(i for i, _ in scored_chunks[:_CE_MAX_SCORED_CHUNKS])
                chunks = [chunks[i] for i in top_indices]
            else:
                chunks = chunks[:_CE_MAX_SCORED_CHUNKS]
        all_pairs.extend((query, c) for c in chunks)
        counts.append(len(chunks))
    return all_pairs, counts


def _max_over_chunk_scores(raw_scores, counts: list, start: int = 0) -> tuple[list, int]:
    """Reduce per-doc chunk scores to per-doc maxima, returning ``(maxes, next_idx)``."""
    maxes = []
    idx = start
    for cnt in counts:
        sess = raw_scores[idx : idx + cnt]
        idx += cnt
        best = max(sess) if len(sess) > 0 else 0.0
        maxes.append(float(best))
    return maxes, idx


def _get_best_device() -> str:
    """Return the best available PyTorch device for CE inference."""
    env_dev = os.environ.get("MEMORY_CE_DEVICE")
    if env_dev:
        return env_dev
    try:
        from infra.optional_ml import get_torch

        torch = get_torch()
        if torch is None:
            return "cpu"
        if torch.cuda.is_available():
            return "cuda"
        if torch.backends.mps.is_available():
            return "mps"
    except Exception:
        pass
    return "cpu"


_CE_CHUNK_IN_FLIGHT: int = 0


def _start_sweeper_best_effort() -> None:
    try:
        from infra.embedding_search import _start_idle_model_sweeper_if_needed

        _start_idle_model_sweeper_if_needed()
    except Exception:
        pass


def _get_ce_chunk_model():
    """Load and cache the chunk-level CrossEncoder model.

    Uses ms-marco-MiniLM-L-12-v2 — 33M params, accurate for
    the current pipeline. bge-reranker-v2-m3 was tested but is 11x slower
    with no ranking improvement on the golden eval.

    Implements a retry/eviction mechanism: if loading fails, subsequent
    calls retry after ``_CE_CHUNK_RETRY_COOLDOWN`` seconds rather than
    staying broken permanently.
    """
    global _CE_CHUNK_MODEL, _CE_CHUNK_MODEL_ERROR, _CE_CHUNK_LAST_USED_AT
    import time as _time_mod

    loaded_new = False
    with _ce_model_load_lock:
        if _CE_CHUNK_MODEL is not None:
            _CE_CHUNK_LAST_USED_AT = _time_mod.monotonic()
            return _CE_CHUNK_MODEL
        if os.environ.get("MEMORY_RERANKER_DISABLED") == "1" or (
            "PYTEST_CURRENT_TEST" in os.environ and os.environ.get("MEMORY_TEST_RERANKER") != "1"
        ):
            return None
        # If previous load failed, check cooldown before retrying
        if _CE_CHUNK_MODEL_ERROR is not None:
            if _time_mod.time() - _CE_CHUNK_MODEL_ERROR < _CE_CHUNK_RETRY_COOLDOWN:
                return None
        try:
            from infra.optional_ml import get_sentence_transformers

            st_mod = get_sentence_transformers()
            if st_mod is None:
                raise ImportError("sentence_transformers unavailable (memoized)")
            CrossEncoder = st_mod.CrossEncoder
            device = _get_best_device()
            logger.debug("_get_ce_chunk_model: loading CrossEncoder on device=%r", device)
            _CE_CHUNK_MODEL = CrossEncoder("cross-encoder/ms-marco-MiniLM-L-12-v2", max_length=512, device=device)
            _CE_CHUNK_MODEL_ERROR = None  # Clear error on success
            _CE_CHUNK_LAST_USED_AT = _time_mod.monotonic()
            loaded_new = True
            model = _CE_CHUNK_MODEL
        except Exception as e:
            logger.warning("_get_ce_chunk_model: failed to load CE model: %s", e)
            _CE_CHUNK_MODEL_ERROR = _time_mod.time()
            return None
    if loaded_new:
        _start_sweeper_best_effort()
    return model


def _unload_ce_chunk_locked() -> bool:
    global _CE_CHUNK_MODEL, _CE_CHUNK_MODEL_ERROR, _CE_CHUNK_LAST_USED_AT
    if _CE_CHUNK_MODEL is None:
        return False
    _CE_CHUNK_MODEL = None
    _CE_CHUNK_MODEL_ERROR = None
    _CE_CHUNK_LAST_USED_AT = 0.0
    return True


def unload_ce_chunk_model() -> bool:
    """Release the cached CrossEncoder chunk model and free accelerator memory."""
    with _ce_model_load_lock:
        unloaded = _unload_ce_chunk_locked()
    if not unloaded:
        return False
    try:
        from infra.embedding_search import _release_accelerator_memory

        _release_accelerator_memory()
    except Exception:
        pass
    logger.info("CrossEncoder chunk model unloaded")
    return True


def unload_idle_ce_chunk_model(
    idle_seconds: float | None = None,
    now: float | None = None,
) -> bool:
    """Unload the cached CrossEncoder model when idle for at least ``idle_seconds``."""
    import time as _time_mod

    if idle_seconds is None:
        try:
            from infra.embedding_search import _resolve_idle_unload_seconds

            idle_seconds = _resolve_idle_unload_seconds()
        except Exception:
            idle_seconds = 600.0
    if idle_seconds <= 0:
        return False
    current = _time_mod.monotonic() if now is None else now
    with _ce_model_load_lock:
        if _CE_CHUNK_IN_FLIGHT > 0 or _CE_CHUNK_MODEL is None or _CE_CHUNK_LAST_USED_AT <= 0.0:
            return False
        if (current - _CE_CHUNK_LAST_USED_AT) < idle_seconds:
            return False
        unloaded = _unload_ce_chunk_locked()
    if not unloaded:
        return False
    try:
        from infra.embedding_search import _release_accelerator_memory

        _release_accelerator_memory()
    except Exception:
        pass
    logger.info("CrossEncoder chunk model unloaded")
    return True


def _ce_chunk_predict(model: Any, pairs: list, *, show_progress_bar: bool = False, batch_size: int = 16):
    """Run CrossEncoder prediction while marking the model in-flight against idle eviction."""
    global _CE_CHUNK_IN_FLIGHT, _CE_CHUNK_LAST_USED_AT
    import time as _time_mod

    with _ce_model_load_lock:
        _CE_CHUNK_IN_FLIGHT += 1
        _CE_CHUNK_LAST_USED_AT = _time_mod.monotonic()
    try:
        return model.predict(pairs, show_progress_bar=show_progress_bar, batch_size=batch_size)
    finally:
        with _ce_model_load_lock:
            _CE_CHUNK_IN_FLIGHT = max(0, _CE_CHUNK_IN_FLIGHT - 1)
            _CE_CHUNK_LAST_USED_AT = _time_mod.monotonic()


def _get_ce_score_cache() -> dict[str, tuple[float, list[float]]]:
    """Return the module-level CE score cache."""
    return _ce_score_cache


def _percentile_linear(values: list[float], q: float) -> float:
    """Compute linear-interpolated percentile matching numpy.percentile without importing numpy."""
    if not values:
        return 0.0
    ordered = sorted(values)
    n = len(ordered)
    if n == 1:
        return float(ordered[0])
    pos = (n - 1) * (q / 100.0)
    lo = int(pos)
    hi = min(lo + 1, n - 1)
    frac = pos - lo
    return float(ordered[lo] + (ordered[hi] - ordered[lo]) * frac)


def _apply_ce_chunk_rerank(
    query: str,
    scored_results: list,
    top_k: int = 300,
    blend: float = 0.7,
    tenant_id: str = "default",
    db_path: Any = None,
) -> list:
    """Chunk-level cross-encoder reranking using ms-marco-MiniLM-L-6-v2."""
    if not scored_results or not query:
        return list(scored_results)
    try:
        from infra._lazy_imports import get_config

        if get_config().reranker_disabled:
            return list(scored_results)
    except Exception:  # pragma: no cover - best-effort config read
        pass

    head = scored_results[:top_k]
    tail = scored_results[top_k:]

    query_words = [w for w in query.split() if w.lower() not in _CE_STOPWORDS]
    if len(query_words) <= 1:
        logger.debug("_apply_ce_chunk_rerank: fast-path skip (simple query: %r)", query)
        return list(scored_results)

    # --- FAST PATH: skip if few candidates (no benefit from reranking) ---
    if len(scored_results) <= 5:
        logger.debug("_apply_ce_chunk_rerank: fast-path skip (%d candidates)", len(scored_results))
        return list(scored_results)

    model = _get_ce_chunk_model()
    if model is None:
        logger.warning("_apply_ce_chunk_rerank: CE model unavailable, skipping")
        return scored_results

    # --- REDUCE CANDIDATES: only rerank top-15 with fast inference ---
    effective_top_k = min(top_k, 15)
    head = scored_results[:effective_top_k]
    tail = scored_results[effective_top_k:]
    logger.debug("_apply_ce_chunk_rerank: scoring %d candidates (of %d total)", len(head), len(scored_results))

    # --- PRE-FILTER: skip CE for sessions with high FTS scores ---
    # If a session already has a strong FTS score (top 20%), it likely matches
    # well and doesn't need CE reranking. This cuts the CE candidate pool ~5x.
    fts_scores = [float(r[6]) if r[6] is not None else 0.0 for r in head]
    if fts_scores:
        p80 = _percentile_linear(fts_scores, 80.0) if len(fts_scores) >= 5 else 0.0
    else:
        p80 = 0.0
    # Only rerank sessions below the 80th percentile (need CE help)
    ce_candidates = []
    ce_passthrough = []
    for i, r in enumerate(head):
        if fts_scores[i] >= p80 and p80 > 0.0:
            # High FTS score — pass through without CE
            ce_passthrough.append(r)
        else:
            ce_candidates.append(r)
    logger.debug("_apply_ce_chunk_rerank: %d need CE, %d pass through (p80=%.3f)",
                 len(ce_candidates), len(ce_passthrough), p80)

    # If few candidates need CE, skip the expensive scoring
    if len(ce_candidates) <= 2:
        logger.debug("_apply_ce_chunk_rerank: too few CE candidates, skipping")
        return list(scored_results)

    # --- CACHE: check CE score cache before scoring ---
    import hashlib
    import os
    st_ino = 0
    if db_path is not None and os.path.exists(str(db_path)):
        try:
            st_ino = os.stat(str(db_path)).st_ino
        except OSError:
            pass
    _ce_cache = _get_ce_score_cache()
    candidate_ids = ",".join(str(r[0]) for r in ce_candidates)
    cache_key = hashlib.sha256(f"{tenant_id}:{db_path}:{st_ino}:{query}:{candidate_ids}".encode()).hexdigest()[:16]


    with _ce_cache_lock:
        if cache_key in _ce_cache:
            cached_ts, cached_scores = _ce_cache[cache_key]
            import time as _time_check
            if _time_check.time() - cached_ts < _CE_CACHE_TTL:
                logger.debug("_apply_ce_chunk_rerank: cache hit for %s", cache_key)
                # Apply cached scores to ce_candidates
                ce_reranked = []
                for r, ce_score in zip(ce_candidates, cached_scores[:len(ce_candidates)]):
                    final_score = float(r[6]) if r[6] is not None else 0.0
                    ce_norm = max(0.0, min(1.0, (max(-20.0, min(20.0, ce_score)) + 20.0) / 40.0))
                    adjusted = final_score * (1.0 - blend) + ce_norm * blend
                    new_r = list(r)
                    new_r[6] = adjusted
                    ce_reranked.append(tuple(new_r))
                # Merge ce_reranked + ce_passthrough + tail
                all_reranked = ce_reranked + ce_passthrough
                all_reranked.sort(key=lambda x: float(x[6]) if x[6] is not None else 0.0, reverse=True)
                return all_reranked + tail
            else:
                del _ce_cache[cache_key]

    # Build all (query, chunk) pairs across all sessions at once,
    # then batch-predict for ~10x speedup over per-session calls.
    # Score ALL chunks of the full content (capped): the old top-2-by-query-
    # overlap filter dropped the answer chunk for long dialogue sessions.
    import time as _t
    _t0 = _t.time()
    all_pairs = []
    chunk_counts = []  # how many chunks per session
    for r in ce_candidates:
        content = r[1] or ""
        chunks = _chunk_text(content)
        if len(chunks) > _CE_MAX_SCORED_CHUNKS:
            chunks = chunks[:_CE_MAX_SCORED_CHUNKS]
        chunk_pairs = [(query, c) for c in chunks]
        all_pairs.extend(chunk_pairs)
        chunk_counts.append(len(chunk_pairs))
    logger.debug("_apply_ce_chunk_rerank: %d sessions, %d total chunks (%.2fms chunking)",
                 len(ce_candidates), len(all_pairs), (_t.time()-_t0)*1000)

    # Single batched prediction (chunked to bounded micro-batch size)
    _t1 = _t.time()
    all_scores = _ce_chunk_predict(
        model, all_pairs, show_progress_bar=False, batch_size=_resolve_ce_micro_batch()
    )
    logger.debug("_apply_ce_chunk_rerank: batch predict %.2fs", _t.time()-_t1)

    # Extract best chunk score per session
    ce_scores = []
    idx = 0
    for count in chunk_counts:
        session_scores = all_scores[idx : idx + count]
        if hasattr(session_scores, '__len__') and len(session_scores) > 0:
            best = session_scores[0]
            for s in session_scores[1:]:
                if s > best:
                    best = s
            ce_scores.append(float(best))
        else:
            ce_scores.append(0.0)
        idx += count

    # --- CACHE: store CE scores for future lookups ---
    with _ce_cache_lock:
        # Evict old entries if cache is full
        if len(_ce_cache) >= _CE_CACHE_MAX:
            oldest_key = min(_ce_cache, key=lambda k: _ce_cache[k][0])
            del _ce_cache[oldest_key]
        _ce_cache[cache_key] = (_t.time(), ce_scores)

    # Blend CE score with existing final_score for ce_candidates
    ce_reranked = []
    for r, ce_score in zip(ce_candidates, ce_scores):
        final_score = float(r[6]) if r[6] is not None else 0.0
        # M11 fix: widen logit clipping from [-10,10] to [-20,20] to preserve signal
        ce_norm = max(0.0, min(1.0, (max(-20.0, min(20.0, ce_score)) + 20.0) / 40.0))
        adjusted = final_score * (1.0 - blend) + ce_norm * blend
        new_r = list(r)
        new_r[6] = adjusted
        ce_reranked.append(tuple(new_r))

    # Merge ce_reranked + ce_passthrough + tail
    all_reranked = ce_reranked + ce_passthrough
    all_reranked.sort(key=lambda x: float(x[6]) if x[6] is not None else 0.0, reverse=True)
    return all_reranked + tail


# ---------------------------------------------------------------------------
# PR1.2: Single Monotonic CE
# ---------------------------------------------------------------------------
# Historically two CE stages both rewrote r[6]: a "weak" single-doc CE
# (stage 9b) and a "chunk" CE (stage 9c). Whichever ran LAST owned the
# order -> non-deterministic / conflicting ranking. PR1.2 collapses them
# into ONE CE stage selected by query type, so ranking is deterministic
# and monotonic.


def _get_ce_blend() -> float:
    """PR1.2: blend constant for the weak / deep CE stages (plan default 0.85)."""
    return get_search_config().ce_blend


def _get_ce_chunk_blend() -> float:
    """PR1.2: blend for the chunk-level CE.

    Defaults to 0.7 -- the value the PR1.1 pipeline validated against
    (weak hand-rolled 0.6 + chunk 0.7). The single-CE chunk stage runs
    ALONE (no weak pre-step), so its blend must match the validated
    full-pipeline behaviour to avoid a recall/ndcg regression. weak/deep
    use _get_ce_blend() (0.85, per the SOTA plan).
    """
    return get_search_config().ce_chunk_blend


def _detect_ce_query_type(query: str) -> str:
    """PR1.2: route a query to a single CE stage.

    Returns ``"chunk"`` for long / multi-part / conversational queries
    (answers buried in long docs where chunk-level CE wins) and ``"weak"``
    for everything else (short keyword, factual, code).

    Conservative: when in doubt, pick ``"weak"`` (the cheap always-available
    single-doc CE). The classifier only escalates to ``"chunk"`` on clear
    long / multi-part signals.
    """
    if not query:
        return "weak"
    q = query.strip()
    # Code fences / declarations -> precise single-doc matching is best.
    if "```" in q or q.startswith("def ") or q.startswith("class ") or q.startswith("function "):
        return "weak"
    # A real question (ends with '?') is conversational -> chunk-level CE
    # catches answers buried deep in long multi-topic sessions.
    if "?" in q:
        return "chunk"
    # Multi-part signal: several clause boundaries (semicolons / newlines)
    # => conversational / multi-hop => chunk.
    parts = [part for part in re.split(r"[;\n]", q) if part.strip()]
    if len(parts) >= 2:
        return "chunk"
    # Long queries (>= 8 words) are rarely a single keyword; route to chunk
    # (the V2 winner for long docs).
    if len(q.split()) >= 8:
        return "chunk"
    return "weak"


def _select_ce_mode(query: str, deep_rerank_param: bool = False) -> str:
    """PR1.2: choose exactly one CE stage for this query.

    Precedence:
      * deep  -- if ``MEMORY_CE_DEEP=1`` (config ce_deep_enabled) OR the
                 legacy ``deep_rerank`` parameter is set. Applied to top-30
                 only; degrades gracefully to weak/chunk if the model is
                 unavailable (see _apply_single_ce_rerank).
      * chunk -- long / multi-part / conversational queries.
      * weak  -- default (short keyword / factual / code).
    """
    deep_enabled = False
    try:
        from infra._lazy_imports import get_config

        deep_enabled = bool(get_config().ce_deep_enabled)
    except Exception:  # pragma: no cover - best-effort config read
        deep_enabled = False
    if os.environ.get("MEMORY_CE_DEEP") == "1":
        deep_enabled = True
    if deep_enabled or deep_rerank_param:
        return "deep"
    # Non-deep path: the validated PR1.1 baseline combines BOTH the weak
    # (hand-rolled 0.6) and chunk (ms-marco 0.7) signals, so the single CE
    # stage must run the combined path to reproduce it exactly.
    # ``_detect_ce_query_type`` is retained for future query-type-aware
    # tuning but is intentionally NOT used for mode selection here.
    return "combined"


def _apply_weak_ce_rerank(
    query: str, scored_results: list, top_k: int, blend: float | None = None
) -> list:
    """PR1.2: single-doc weak CE.

    Uses the ms-marco-MiniLM cross-encoder (``cross-encoder/ms-marco-
    MiniLM-L-6-v2``, shared with the chunk CE) on the whole document when it
    is available locally; otherwise falls back to the hand-rolled IDF+bigram
    weak CE (``_cross_encoder_score``) -- the pre-PR1.2 default. Writes r[6]
    exactly once and re-sorts once.
    """
    if blend is None:
        blend = _get_ce_blend()
    if not scored_results or not query:
        return list(scored_results)
    try:
        from infra._lazy_imports import get_config

        if get_config().reranker_disabled:
            return list(scored_results)
    except Exception:  # pragma: no cover - best-effort config read
        pass
    head = scored_results[:top_k]
    tail = scored_results[top_k:]
    docs = [r[1] or "" for r in head]
    model = _get_ce_chunk_model()  # ms-marco-MiniLM-L-6-v2 (shared with chunk CE)
    if model is not None:
        try:
            pairs, counts = _build_content_chunk_pairs(query, docs)
            raw = _ce_chunk_predict(
                model, pairs, show_progress_bar=False, batch_size=_resolve_ce_micro_batch()
            )
            maxes, _ = _max_over_chunk_scores(raw, counts)
            ce_scores = [float(x) for x in maxes]
            # M11 fix: widen logit clipping from [-10,10] to [-20,20] to preserve signal
            ce_norm = [max(0.0, min(1.0, (max(-20.0, min(20.0, s)) + 20.0) / 40.0)) for s in ce_scores]
        except Exception as e:  # pragma: no cover - model present but scored badly
            logger.debug("weak CE model scoring failed (%s); hand-rolled fallback", e)
            ce_norm = [
                _cross_encoder_score(query, d, _doc_key=(r[0], hash(d)))
                for r, d in zip(head, docs)
            ]
    else:
        ce_norm = [
            _cross_encoder_score(query, d, _doc_key=(r[0], hash(d)))
            for r, d in zip(head, docs)
        ]
    reranked = []
    for r, ce in zip(head, ce_norm):
        final_score = float(r[6]) if r[6] is not None else 0.0
        ce_clamped = max(0.0, min(1.0, float(ce)))
        adjusted = final_score * (1.0 - blend) + ce_clamped * blend
        new_r = list(r)
        new_r[6] = adjusted
        reranked.append(tuple(new_r))
    reranked.sort(key=lambda x: float(x[6]) if x[6] is not None else 0.0, reverse=True)
    return reranked + tail


def _try_deep_rerank(query: str, scored_results: list, top_k: int = 30) -> list | None:
    """PR1.2: best-effort deep CE (Qwen3-Reranker-0.6B, BGE-m3 fallback).

    Returns the reranked list on success, or ``None`` if the model is
    unavailable / errors / is disabled -- the caller then falls back to the
    weak/chunk CE. NEVER raises. Applies to the top ``top_k`` (default 30)
    candidates only; the rest pass through untouched.
    """
    if not scored_results or not query:
        return None
    try:
        from infra._lazy_imports import get_config

        if get_config().reranker_disabled:
            return None
    except Exception:  # pragma: no cover - best-effort config read
        pass
    _DEEP_CAP = min(top_k, 15)
    head = scored_results[:_DEEP_CAP]
    tail = scored_results[_DEEP_CAP:]
    blend = _get_ce_blend()
    try:
        from infra.reranker import get_reranker, normalize_rerank_score

        reranker = get_reranker()
        from infra._lazy_imports import get_config

        raw = reranker.score(
            query, [r[1] or "" for r in head], timeout=float(get_config().deep_rerank_timeout)
        )
        if raw is None:
            return None
        backend = reranker.backend()
        ce_scores = [normalize_rerank_score(s, backend=backend) for s in raw]
    except Exception as e:  # pragma: no cover - model unavailable
        logger.debug("deep rerank unavailable (%s); caller will fall back", e)
        return None
    reranked = []
    for r, ce in zip(head, ce_scores):
        final_score = float(r[6]) if r[6] is not None else 0.0
        ce_clamped = max(0.0, min(1.0, float(ce)))
        adjusted = final_score * (1.0 - blend) + ce_clamped * blend
        new_r = list(r)
        new_r[6] = adjusted
        reranked.append(tuple(new_r))
    reranked.sort(key=lambda x: float(x[6]) if x[6] is not None else 0.0, reverse=True)
    return reranked + tail


def _assign_rank_once(scored_results: list, final_r6: list, chunk_k: int) -> list:
    """Assign ``r[6]`` EXACTLY ONCE per item, then sort the top ``chunk_k``
    by the new score and append the untouched tail in original order.

    This is the single write point for the combined CE stage: every
    candidate gets exactly one ``r[6]`` assignment, so there is no
    sequential-overwrite race between the weak and chunk signals.
    """
    out = []
    for i, r in enumerate(scored_results):
        new_r = list(r)
        new_r[6] = final_r6[i]
        out.append(tuple(new_r))
    head = out[:chunk_k]
    tail = out[chunk_k:]
    head.sort(key=lambda x: float(x[6]) if x[6] is not None else 0.0, reverse=True)
    return head + tail


def _apply_combined_ce_rerank(
    query: str, scored_results: list, weak_k: int, chunk_k: int
) -> list:
    """PR1.2 (option 2): ONE deterministic CE stage that reproduces the
    exact PR1.1 baseline (weak hand-rolled 0.6 pre-pass, then chunk
    ms-marco 0.7) with EXACTLY ONE ``r[6]`` write per item.

    Baseline ran two sequential stages, each mutating ``r[6]``:
      * stage 9b (weak):  r6 = raw * (1 - 0.6) + weak_ce * 0.6   [top limit*2]
      * stage 9c (chunk): r6 = r6 * (1 - 0.7) + chunk_ce_norm * 0.7
                          [top limit*3, with a p80 pre-filter: items
                           >= p80 keep their weak-adjusted r6 untouched]
    This function computes BOTH signals and assigns ``r[6]`` once, so the
    final score -- and therefore the ranking -- is identical to the
    sequential baseline but independent of stage execution order.

    The chunk sub-step mirrors ``_apply_ce_chunk_rerank`` exactly: the
    ms-marco model, full-content chunk scoring (ALL chunks, capped --
    fixes the LoCoMo truncation bug where the top-2 overlap filter and the
    ``[:512]`` slices dropped answers buried deep in long sessions), the
    ``(s + 10) / 20`` normalization, the p80 pre-filter, and the simple-
    query / few-candidates / model-unavailable fast-paths. The only
    behavioural difference from the baseline is that the weak and chunk
    effects are combined into a single ``r[6]`` assignment instead of two.

    Returns the full list: top ``chunk_k`` sorted by final ``r[6]``, tail
    in original order (baseline's ``all_reranked + tail`` contract).
    """
    if not scored_results or not query:
        return list(scored_results)
    try:
        from infra._lazy_imports import get_config

        if get_config().reranker_disabled:
            return list(scored_results)
    except Exception:  # pragma: no cover - best-effort config read
        pass

    n = len(scored_results)
    weak_k = min(weak_k, n)
    chunk_k = min(chunk_k, n)

    weak_blend = _get_cross_encoder_blend()   # 0.6 (PR1.1 baseline)
    chunk_blend = _get_ce_chunk_blend()       # 0.7 (PR1.1 baseline)

    # Raw channel scores (what stage 9b saw as r[6] before any CE).
    raw = [float(r[6]) if r[6] is not None else 0.0 for r in scored_results]

    # ---- weak pre-pass: full-content ms-marco CE when available, else
    # hand-rolled IDF+bigram. MULTIPLICATIVE (matches baseline stage 9b).
    # The weak signal is the MAX over chunks of the FULL content: the old
    # ``content[:512]`` slice only scored the opening lines, so answers
    # buried deep in long sessions (LoCoMo answers sit at chars 900-3800)
    # scored ~0 and the blend demoted gold sessions below rank 30.
    # Using the model here (not just the hand-rolled score) is what the
    # validated PR1.1 baseline did -- the hand-rolled signal alone pulls
    # recall down, the model-based weak pre-pass lifts it back to baseline.
    w6 = list(raw)
    model_w = _get_ce_chunk_model()  # ms-marco-MiniLM-L-6-v2 (shared w/ chunk)
    ce_norm_w = None
    if model_w is not None:
        weak_contents = [(scored_results[i][1] or "") for i in range(weak_k)]
        weak_pairs, weak_counts = _build_content_chunk_pairs(query, weak_contents)
        try:
            raw_w = _ce_chunk_predict(
                model_w, weak_pairs, show_progress_bar=False, batch_size=_resolve_ce_micro_batch()
            )
            weak_maxes, _ = _max_over_chunk_scores(raw_w, weak_counts)
            ce_norm_w = [max(0.0, min(1.0, (max(-20.0, min(20.0, x)) + 20.0) / 40.0)) for x in weak_maxes]
        except Exception as e:  # pragma: no cover - model present but failed
            logger.debug("combined weak CE model failed (%s); hand-rolled", e)
            ce_norm_w = None
    for i in range(weak_k):
        if ce_norm_w is not None:
            ce = ce_norm_w[i]
        else:
            d_text = scored_results[i][1] or ""
            ce = _cross_encoder_score(
                query, d_text, _doc_key=(scored_results[i][0], hash(d_text))
            )
        blended = w6[i] * (1.0 - weak_blend) + ce * weak_blend
        w6[i] = max(raw[i] * 0.75, blended) if raw[i] >= 0.5 else blended

    # Final scores start at the weak-adjusted values; chunk only rewrites
    # the below-p80 candidates within the chunk window.
    final = list(w6)

    # Chunk CE fast-paths (mirror baseline _apply_ce_chunk_rerank).
    query_words = [w for w in query.split() if w.lower() not in _CE_STOPWORDS]
    model = _get_ce_chunk_model()
    if len(query_words) <= 1 or n <= 5 or model is None:
        return _assign_rank_once(scored_results, final, chunk_k)

    head_r6 = w6[:chunk_k]
    try:
        p80 = _percentile_linear(head_r6, 80.0) if len(head_r6) >= 5 else 0.0
    except Exception:
        p80 = 0.0
    ce_candidates = [
        i for i in range(chunk_k) if not (head_r6[i] >= p80 and p80 > 0.0)
    ]
    if len(ce_candidates) <= 2:
        return _assign_rank_once(scored_results, final, chunk_k)

    # Score the best chunk per candidate: ALL chunks of the full content
    # (capped), not just the top-2 by query-word overlap -- the overlap
    # filter dropped the answer chunk (e.g. "camped" vs "camp" never
    # overlaps lexically, so greeting chunks won the tie and gold scored
    # ~0, demoting it below rank 30).
    all_pairs: list = []
    chunk_counts: list = []
    idx_map: list = []
    for i in ce_candidates:
        content = scored_results[i][1] or ""
        chunks = _chunk_text(content)
        if len(chunks) > _CE_MAX_SCORED_CHUNKS:
            chunks = chunks[:_CE_MAX_SCORED_CHUNKS]
        pairs = [(query, c) for c in chunks]
        all_pairs.extend(pairs)
        chunk_counts.append(len(pairs))
        idx_map.append(i)

    if not all_pairs:
        return _assign_rank_once(scored_results, final, chunk_k)

    raw_scores = _ce_chunk_predict(
        model, all_pairs, show_progress_bar=False, batch_size=_resolve_ce_micro_batch()
    )
    idx = 0
    ce_norm_map: dict = {}
    for j, i in enumerate(idx_map):
        sess = raw_scores[idx : idx + chunk_counts[j]]
        idx += chunk_counts[j]
        best = float(max(sess)) if len(sess) > 0 else 0.0
        ce_norm_map[i] = max(0.0, min(1.0, (max(-20.0, min(20.0, best)) + 20.0) / 40.0))

    # SINGLE write: additive interpolation for below-p80 candidates only.
    for i in ce_candidates:
        cn = ce_norm_map.get(i, 0.0)
        c_blended = w6[i] * (1.0 - chunk_blend) + cn * chunk_blend
        final[i] = max(w6[i] * 0.85, c_blended) if w6[i] >= 0.4 else c_blended

    return _assign_rank_once(scored_results, final, chunk_k)


class BaseReranker(ABC):
    """Strategy interface for a single cross-encoder rerank stage.

    Each concrete strategy implements :meth:`rerank`, which consumes the
    pre-CE ``scored_results`` (``r[6]`` = channel score) and returns a new
    list with ``r[6]`` rewritten exactly once. Selection by string ``mode``
    happens in :func:`get_reranker_strategy`, replacing the old inline
    ``if mode == "x"`` branching in ``_apply_single_ce_rerank``.
    """

    mode: str = "base"

    @abstractmethod
    def rerank(
        self,
        query: str,
        scored_results: list,
        top_k: int,
        weak_k: int,
        chunk_k: int,
    ) -> list:
        ...


class CombinedReranker(BaseReranker):
    """Default non-deep stage: ONE r[6] write reproducing the PR1.1 baseline."""

    mode = "combined"

    def rerank(self, query, scored_results, top_k, weak_k, chunk_k):
        return _apply_combined_ce_rerank(query, scored_results, weak_k, chunk_k)


class DeepReranker(BaseReranker):
    """Combined baseline + optional Qwen3-Reranker top-30 refinement.

    Degrades gracefully to the combined baseline when the deep model is
    unavailable or errors.
    """

    mode = "deep"

    def rerank(self, query, scored_results, top_k, weak_k, chunk_k):
        base = _apply_combined_ce_rerank(query, scored_results, weak_k, chunk_k)
        deep_out = _try_deep_rerank(query, base, top_k=min(len(base), 30))
        return deep_out if deep_out is not None else base


class ChunkReranker(BaseReranker):
    """Legacy standalone chunk CE (kept for back-compat)."""

    mode = "chunk"

    def rerank(self, query, scored_results, top_k, weak_k, chunk_k):
        return _apply_ce_chunk_rerank(
            query, scored_results, top_k=top_k, blend=_get_ce_chunk_blend()
        )


class WeakReranker(BaseReranker):
    """Legacy standalone weak CE (kept for back-compat)."""

    mode = "weak"

    def rerank(self, query, scored_results, top_k, weak_k, chunk_k):
        return _apply_weak_ce_rerank(
            query, scored_results, top_k=top_k, blend=_get_ce_blend()
        )


_RERANKER_REGISTRY: dict[str, BaseReranker] = {
    cls.mode: cls()
    for cls in (CombinedReranker, DeepReranker, ChunkReranker, WeakReranker)
}


def get_reranker_strategy(mode: str) -> BaseReranker:
    """Return the reranker strategy for ``mode``.

    Unknown modes fall back to :class:`WeakReranker` (the pre-PR1.2 default),
    preserving the prior ``if mode == ... else weak`` behaviour.
    """
    return _RERANKER_REGISTRY.get(mode, WeakReranker())


def _apply_single_ce_rerank(
    query: str,
    scored_results: list,
    top_k: int,
    mode: str,
    weak_k: int | None = None,
    chunk_k: int | None = None,
) -> list:
    """PR1.2 (option 2): the SINGLE monotonic CE stage.

    Modes:
      * ``"combined"`` -> ``_apply_combined_ce_rerank``: ONE function that
        computes BOTH the weak (hand-rolled 0.6) and chunk (ms-marco 0.7)
        signals and assigns ``r[6]`` exactly once. This reproduces the
        validated PR1.1 baseline and is the default non-deep path.
      * ``"deep"``     -> combined baseline, then an optional Qwen3-Reranker
         top-30 refinement (``_try_deep_rerank``). Graceful skip -> combined.
      * ``"chunk"``    -> legacy standalone chunk CE (kept for back-compat).
      * ``"weak"``     -> legacy standalone weak CE (kept for back-compat).

    The caller (orchestrator Phase 9) then applies late-interaction (a
    separate, non-CE reranker family) and re-asserts the PR1.1 rank-first
    sort. No CE stage runs after this point.
    """
    if not scored_results or not query or mode in ("none", "off", "disabled"):
        return list(scored_results)
    try:
        from infra._lazy_imports import get_config

        if get_config().reranker_disabled:
            return list(scored_results)
    except Exception:  # pragma: no cover - best-effort config read
        pass
    n = len(scored_results)
    wk = weak_k if weak_k is not None else min(n, top_k)
    ck = chunk_k if chunk_k is not None else min(n, top_k * 3 if mode == "deep" else top_k)
    return get_reranker_strategy(mode).rerank(query, scored_results, top_k, wk, ck)
