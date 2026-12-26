"""Phase 7 & 9 Hybrid Fusion & Chunk Enhancement functions."""

from __future__ import annotations

import logging
import math
import os
import sqlite3
import threading
from pathlib import Path
from typing import TYPE_CHECKING

from concurrent.futures import ThreadPoolExecutor

from infra.error_counter import increment as _phase_inc
from search.scoring import _reciprocal_rank_fusion
from search.phases._db_utils import (
    _fetch_rows_by_ids,
    _get_memories_columns,
    _tenant_where_clause,
)

if TYPE_CHECKING:
    from infra.db import AnyConnection

# Shared ThreadPoolExecutor for vector, chunks, and SPLADE concurrent retrieval.
# Sized via MEMORY_HYBRID_WORKERS (default 6 = 2 concurrent searches × 3 channels).
# The old max_workers=3 gave exactly one search's worth of capacity: a second
# concurrent search queued behind the first, amplifying tail latency for
# multi-agent workloads. Thread creation cost is negligible vs model inference.
_HYBRID_EXECUTOR = ThreadPoolExecutor(
    max_workers=max(3, int(os.environ.get("MEMORY_HYBRID_WORKERS", "6"))),
    thread_name_prefix="hybrid-retrieval",
)

def _is_chunk_vec_enabled(sc: object | None = None) -> bool:
    """Resolve whether the 5th (chunk-vector) RRF channel is enabled.

    Env var ``MEMORY_CHUNK_VEC_CHANNEL`` takes precedence when explicitly set
    (preserving dynamic runtime/test overrides); otherwise reads
    ``SearchConfig.hybrid_chunk_vec_enabled`` from ``memory.toml`` /
    ``MemoryConfig``.
    """
    raw_env = os.environ.get("MEMORY_CHUNK_VEC_CHANNEL")
    if raw_env is not None and raw_env.strip():
        return raw_env.strip().lower() in ("1", "true", "yes", "on")
    from search.config import _coerce_bool, get_search_config

    if sc is None:
        sc = get_search_config()
    return _coerce_bool(getattr(sc, "hybrid_chunk_vec_enabled", True), True)


def _passes_score_threshold(hit: dict, thresh: float) -> bool:
    """Return True if a semantic/chunk-vec hit passes ``thresh``.

    Omitted ``"score"`` and ``"score": None`` both pass so legacy/mock hit
    dicts without scores are preserved cleanly. Non-numeric, ``bool``, or
    non-finite (``NaN``/``inf``) scores return ``False`` without raising.
    """
    if "score" not in hit:
        return True
    raw = hit.get("score")
    if raw is None:
        return True
    if isinstance(raw, bool):
        return False
    try:
        score = float(raw)
    except (TypeError, ValueError):
        return False
    return math.isfinite(score) and score >= thresh

# Cached corpus size to avoid COUNT(*) on every hybrid search.
# Invalidated when db_path changes or after 60 seconds.
_corpus_size_cache: dict[str, tuple[float, int]] = {}
_CORPUS_CACHE_TTL = 60.0
_corpus_cache_lock = threading.Lock()

logger = logging.getLogger(__name__)


def clear_fusion_caches() -> None:
    """Clear corpus size cache."""
    with _corpus_cache_lock:
        _corpus_size_cache.clear()



def _merge_chunk_hits(chunk_hits: list) -> list:
    """Merge consecutive chunk hits from the same parent into a single result.

    Returns a list of (parent_id, best_chunk_idx, combined_text,
    combined_rank, chunk_count) tuples. Consecutive chunks from the same
    parent are merged; non-consecutive chunks from the same parent keep
    the best-scoring one.
    """
    if not chunk_hits:
        return []
    by_parent: dict = {}
    for hit in chunk_hits:
        parent_id = hit[0]
        if parent_id not in by_parent:
            by_parent[parent_id] = []
        by_parent[parent_id].append(hit)
    merged = []
    for parent_id, hits in by_parent.items():
        hits.sort(key=lambda h: h[1])
        groups = []
        current_group = [hits[0]]
        for h in hits[1:]:
            prev_idx = current_group[-1][1]
            if h[1] == prev_idx + 1:
                current_group.append(h)
            else:
                groups.append(current_group)
                current_group = [h]
        groups.append(current_group)
        for group in groups:
            best = min(group, key=lambda h: h[5])
            combined_text = " ".join((h[2] for h in group))
            combined_rank = min((h[5] for h in group))
            merged.append(
                (parent_id, best[1], combined_text, combined_rank, len(group))
            )
    merged.sort(key=lambda x: x[3])
    return merged


def _search_chunks_enhanced(
    db: AnyConnection,
    fts_query: str,
    limit: int,
    tenant_id: str = "default",
    include_global: bool = True,
    and_fts_query: str | None = None,
) -> list:
    """Enhanced chunk search that returns parent_id metadata directly.

    Returns (parent_id, chunk_idx, chunk_text, start_offset, end_offset,
    rank) tuples, same as _qw5_search_chunks but with parent_id included
    in the FTS index for faster merging. Scoped to ``tenant_id`` (and
    ``'default'`` when ``include_global=True``, Rule 5).

    When ``and_fts_query`` is supplied and differs from ``fts_query``,
    tries the selective AND query first and only falls back to the broad
    OR ``fts_query`` when fewer than ``limit`` hits are returned.
    """
    t_sql, t_params = _tenant_where_clause("mc", tenant_id, include_global)
    sql = (
        "SELECT mc.parent_id, mc.chunk_idx, mc.content,\n"
        "                      mc.start_offset, mc.end_offset, fts.rank\n"
        "               FROM memory_chunks_fts fts\n"
        "               JOIN memory_chunks mc ON mc.id = fts.rowid\n"
        f"               WHERE memory_chunks_fts MATCH ? AND {t_sql}\n"
        "               ORDER BY fts.rank\n"
        "               LIMIT ?"
    )
    try:
        if and_fts_query and and_fts_query != fts_query:
            try:
                and_rows = db.execute(sql, (and_fts_query, *t_params, limit)).fetchall()
            except sqlite3.OperationalError:
                and_rows = None
            if and_rows is not None:
                if len(and_rows) >= limit:
                    return and_rows
                or_rows = db.execute(sql, (fts_query, *t_params, limit)).fetchall()
                if not and_rows:
                    return or_rows
                if not or_rows:
                    return and_rows
                # Take fts.rank strictly from or_rows so two incompatible BM25 scales are never mixed.
                or_by_key = {(r[0], r[1]): r for r in or_rows}
                merged: list = []
                seen: set = set()
                for row in and_rows:
                    k = (row[0], row[1])
                    if k in seen:
                        continue
                    or_row = or_by_key.get(k)
                    if or_row is not None:
                        seen.add(k)
                        merged.append(or_row)
                        if len(merged) >= limit:
                            return merged
                for row in or_rows:
                    k = (row[0], row[1])
                    if k not in seen:
                        seen.add(k)
                        merged.append(row)
                        if len(merged) >= limit:
                            break
                return merged
        rows = db.execute(sql, (fts_query, *t_params, limit)).fetchall()
    except sqlite3.Error:
        return []
    return rows


def _hybrid_fusion(
    db: AnyConnection,
    results: list,
    normalized_query: str,
    fts_query: str,
    db_path: Path,
    limit: int,
    repo_filter: str,
    category: str | None = None,
    chunk_hits_out: list | None = None,
    embedding_weight_override: float | None = None,
    tenant_id: str | None = None,
    project: str | None = None,
    include_global: bool | None = None,
    and_fts_query: str | None = None,
) -> list:
    """Merge FTS, semantic, chunk FTS, and SPLADE results using RRF.

    FIX 4: when ``chunk_hits_out`` is provided (a list), the merged chunk
    FTS hits are appended to it so the caller can thread them into
    ``_enhance_with_chunks`` without re-querying the chunk index. This
    keeps the return type a flat result list (as callers/tests expect).
    """
    try:
        from infra._lazy_imports import get_embedding_search
        from search.budget_aware import compute_adaptive_overfetch

        _es = get_embedding_search()
        # Adaptive overfetch based on corpus size (cached to avoid COUNT(*) per query)
        import time as _time
        _cache_key = str(db_path) if db_path else "__none__"
        _now = _time.time()
        _corpus_size = 1000  # default
        try:
            if db is not None:
                with _corpus_cache_lock:
                    if _cache_key in _corpus_size_cache:
                        _cached_ts, _cached_size = _corpus_size_cache[_cache_key]
                        if _now - _cached_ts < _CORPUS_CACHE_TTL:
                            _corpus_size = _cached_size
                        else:
                            _row = db.execute("SELECT COUNT(*) FROM tenant_memories WHERE deleted_at IS NULL").fetchone()
                            _corpus_size = _row[0] if _row else 1000
                            _corpus_size_cache[_cache_key] = (_now, _corpus_size)
                    else:
                        _row = db.execute("SELECT COUNT(*) FROM tenant_memories WHERE deleted_at IS NULL").fetchone()
                        _corpus_size = _row[0] if _row else 1000
                        _corpus_size_cache[_cache_key] = (_now, _corpus_size)
        except Exception:
            _corpus_size = 1000
        from search.config import get_search_config
        _sc = get_search_config()
        _base_overfetch = int(getattr(_sc, "hybrid_semantic_overfetch", 8))
        _overfetch = compute_adaptive_overfetch(_corpus_size, _base_overfetch)
        _rrf_k = int(getattr(_sc, "hybrid_rrf_k", 45))
        _rank_scale = float(getattr(_sc, "hybrid_rank_proxy_scale", 30.0))
        _fts_w = float(getattr(_sc, "hybrid_fts_weight", 1.0))
        _sem_w = float(getattr(_sc, "hybrid_semantic_weight", 1.0))
        if embedding_weight_override is not None:
            _sem_w = embedding_weight_override
        _chunk_fts_w = float(getattr(_sc, "hybrid_chunk_fts_weight", 0.8))
        _splade_w = float(getattr(_sc, "hybrid_splade_weight", 0.6))
        _chunk_vec_w = float(getattr(_sc, "hybrid_chunk_vec_weight", 0.5))
        _chunk_vec_enabled = _is_chunk_vec_enabled(_sc)
        _sem_score_thresh = float(getattr(_sc, "embedding_score_threshold", 0.25))

        fts_ranked = [r[0] for r in results]
        from infra.db import get_include_global, set_include_global

        _caller_include_global = (
            get_include_global() if include_global is None else bool(include_global)
        )
        _eff_tenant = tenant_id if tenant_id else "default"

        def _do_vector() -> list:
            set_include_global(_caller_include_global)
            try:
                res = _es.search(
                    normalized_query,
                    db_path,
                    limit=limit * _overfetch,
                    tenant_id=tenant_id,
                    include_global=_caller_include_global,
                )
                return res if isinstance(res, list) else []
            except Exception as _vec_exc:
                _phase_inc("search.fusion.vector", _vec_exc)
                logger.debug("vector channel skipped: %s", _vec_exc)
                return []
            finally:
                set_include_global(False)

        def _do_chunks() -> list:
            if not (db_path and Path(db_path).exists()):
                return []
            set_include_global(_caller_include_global)
            thread_conn = None
            try:
                from infra._lazy_imports import connection_pool

                thread_conn = connection_pool.get(str(db_path), timeout=5.0, tenant_id=tenant_id)
                _chk_extra = {"and_fts_query": and_fts_query} if and_fts_query is not None else {}
                hits = _search_chunks_enhanced(
                    thread_conn,
                    fts_query,
                    limit=limit * 2,
                    tenant_id=_eff_tenant,
                    include_global=_caller_include_global,
                    **_chk_extra,
                )
                return _merge_chunk_hits(hits)
            except Exception as _chk_exc:
                _phase_inc("search.fusion.chunks", _chk_exc)
                logger.debug("chunk FTS channel skipped: %s", _chk_exc)
                return []
            finally:
                if thread_conn is not None:
                    try:
                        from infra._lazy_imports import connection_pool

                        connection_pool.put(thread_conn)
                    except Exception as _put_exc:
                        logger.debug("chunk FTS pool.put failed: %s", _put_exc)
                set_include_global(False)

        def _do_splade() -> list:
            if not (db_path and Path(db_path).exists()):
                return []
            set_include_global(_caller_include_global)
            thread_conn = None
            try:
                from infra.splade_encoder import encode_sparse
                from search.splade_index import splade_search

                query_sparse = encode_sparse(normalized_query)
                if not query_sparse:
                    return []
                from infra._lazy_imports import connection_pool

                thread_conn = connection_pool.get(str(db_path), timeout=5.0, tenant_id=tenant_id)
                splade_results = splade_search(
                    thread_conn,
                    query_sparse,
                    top_k=limit * _overfetch,
                    tenant_id=_eff_tenant,
                    include_global=_caller_include_global,
                )
                return [mid for mid, _ in splade_results]
            except Exception as _splade_exc:
                _phase_inc("search.fusion.splade", _splade_exc)
                logger.debug("SPLADE search skipped: %s", _splade_exc)
                return []
            finally:
                if thread_conn is not None:
                    try:
                        from infra._lazy_imports import connection_pool

                        connection_pool.put(thread_conn)
                    except Exception as _put_exc:
                        logger.debug("SPLADE pool.put failed: %s", _put_exc)
                set_include_global(False)

        def _do_chunk_vec() -> list:
            """Chunk-level dense channel (5th RRF channel).

            Closes the half-wired multi-vector feature: save-time indexing
            populates memory_chunk_embeddings, but no read path ever consumed
            it. Session-level dense truncates content to the first 500 chars,
            so answers buried mid-session are invisible to the semantic
            channel — chunk-level dense sees every ~405-char chunk.
            Returns parent_ids ranked by best-chunk score.
            """
            if not _chunk_vec_enabled:
                return []
            if not (db_path and Path(db_path).exists()):
                return []
            set_include_global(_caller_include_global)
            thread_conn = None
            try:
                from infra._lazy_imports import connection_pool

                thread_conn = connection_pool.get(str(db_path), timeout=5.0, tenant_id=tenant_id)
                hits = _es.search_chunks(
                    thread_conn,
                    normalized_query,
                    limit=limit * 2,
                    db_path=str(db_path),
                    tenant_id=tenant_id,
                    include_global=_caller_include_global,
                )
                return [
                    h["parent_id"]
                    for h in (hits or [])
                    if isinstance(h, dict)
                    and h.get("parent_id")
                    and _passes_score_threshold(h, _sem_score_thresh)
                ]
            except Exception as _cv_exc:
                _phase_inc("search.fusion.chunk_vec", _cv_exc)
                logger.debug("chunk-vec channel skipped: %s", _cv_exc)
                return []
            finally:
                if thread_conn is not None:
                    try:
                        from infra._lazy_imports import connection_pool

                        connection_pool.put(thread_conn)
                    except Exception as _put_exc:
                        logger.debug("chunk-vec pool.put failed: %s", _put_exc)
                set_include_global(False)

        fut_v = _HYBRID_EXECUTOR.submit(_do_vector)
        fut_c = _HYBRID_EXECUTOR.submit(_do_chunks)
        fut_s = _HYBRID_EXECUTOR.submit(_do_splade)
        fut_cv = _HYBRID_EXECUTOR.submit(_do_chunk_vec)
        _es_results = fut_v.result()
        merged_chunks = fut_c.result()
        splade_ranked = fut_s.result()
        chunk_vec_ranked = fut_cv.result()

        sem_ranked = [
            h.get("id")
            for h in _es_results
            if isinstance(h, dict)
            and h.get("id")
            and _passes_score_threshold(h, _sem_score_thresh)
        ]
        if chunk_hits_out is not None:
            chunk_hits_out.append(merged_chunks)
        chunk_fts_ranked = [p_id for p_id, _, _, _, _ in merged_chunks]

        # Query-type aware channel calibration.
        # NOTE: this block previously contained keyword-regex calibrations
        # (UI-element nouns, procedural phrases). Those were DEAD CODE: the
        # module never imported ``re``, so every regex call raised NameError
        # inside this try and was silently swallowed. They contributed nothing
        # to any validated baseline and have been removed. Only the q_type
        # channel weights below were ever live.
        # q_type is initialized BEFORE the try so a calibration
        # failure can never raise NameError at the adaptive-weighting branch
        # below (which would abort fusion and silently drop 3 of 4 channels).
        q_type = "general"
        try:
            from search.query_parser import _detect_query_type
            q_type = _detect_query_type(normalized_query)
            if q_type in ("factual", "multihop", "temporal", "inference"):
                # Conversational or factual question: boost dense semantic & sparse neural channels
                # to prevent high BM25 term frequencies on conversational filler words from dominating rank 1
                _sem_w *= 1.25
                _splade_w *= 1.20
                _chunk_fts_w *= 1.10
                _fts_w *= 0.85
            elif q_type == "code":
                # Code/symbol query: prioritize exact lexical FTS
                _fts_w *= 1.30
                _sem_w *= 0.85
        except Exception as _qtype_exc:
            logger.debug("query type calibration skipped: %s", _qtype_exc)

        # Adaptive weighting:
        # 1. Boost semantic for abstract/synonym queries when FTS has few results
        # 2. When FTS has high-confidence lexical results (>20) and query is not multi-hop,
        #    prioritize lexical channels over dense neural noise
        fts_count = len(fts_ranked)
        _sem_boost_threshold = int(getattr(_sc, "hybrid_sem_boost_threshold", 0))
        if _sem_boost_threshold > 0 and fts_count < _sem_boost_threshold:
            _sem_w = _sem_w * 2.0
            logger.debug("hybrid_fusion: boosting semantic weight for abstract query (fts=%d)", fts_count)
        elif fts_count >= 20 and q_type not in ("multihop", "inference"):
            _fts_w *= 1.20
            _chunk_fts_w *= 1.15
            _sem_w *= 0.80

        # Fusion over Document FTS, Semantic, Chunk FTS, SPLADE, and
        # (config-gated) Chunk-vector channels.
        _rrf_lists = [fts_ranked, sem_ranked, chunk_fts_ranked, splade_ranked]
        _rrf_weights = [_fts_w, _sem_w, _chunk_fts_w, _splade_w]
        if _chunk_vec_enabled:
            _rrf_lists.append(chunk_vec_ranked)
            _rrf_weights.append(_chunk_vec_w)
        rrf = _reciprocal_rank_fusion(_rrf_lists, k=_rrf_k, weights=_rrf_weights)

        # Single-channel rescue: documents appearing in only 1 channel
        # but ranking high there get a floor score so they aren't buried.
        # This is domain-agnostic — it boosts ANY high-ranking single-channel
        # hit, not just specific topics.
        _channel_presence: dict[str, int] = {}
        for ch_ranked in _rrf_lists:
            for rank, doc_id in enumerate(ch_ranked):
                if doc_id:
                    _channel_presence[doc_id] = _channel_presence.get(doc_id, 0) + 1
        _SINGLE_CHANNEL_FLOOR_RANK = 15  # top-N in a single channel
        _SINGLE_CHANNEL_FLOOR_SCORE = 0.008  # enough to surface in top-20
        for ch_ranked in _rrf_lists:
            for rank, doc_id in enumerate(ch_ranked):
                if doc_id and _channel_presence.get(doc_id, 0) == 1 and rank < _SINGLE_CHANNEL_FLOOR_RANK:
                    current = rrf.get(doc_id, 0.0)
                    if current < _SINGLE_CHANNEL_FLOOR_SCORE:
                        rrf[doc_id] = _SINGLE_CHANNEL_FLOOR_SCORE
                        logger.debug(
                            "single-channel rescue: %s rank=%d floor=%.4f",
                            doc_id, rank, _SINGLE_CHANNEL_FLOOR_SCORE,
                        )
        existing_ids = {r[0]: i for i, r in enumerate(results)}
        new_hit_ids: list = []
        new_hit_seen: set = set()
        for hit_id in sem_ranked + chunk_fts_ranked + splade_ranked + (
            chunk_vec_ranked if _chunk_vec_enabled else []
        ):
            if hit_id and hit_id not in existing_ids and hit_id not in new_hit_seen:
                new_hit_seen.add(hit_id)
                new_hit_ids.append(hit_id)
        cat_params = (category,) if (category and "m.category = ?" in repo_filter) else ()
        new_hit_rows = _fetch_rows_by_ids(
            db,
            new_hit_ids,
            extra_filter=repo_filter,
            extra_params=cat_params,
            tenant_id=_eff_tenant,
            include_global=_caller_include_global,
            **({"project": project} if project else {}),
        )
        semantic_only = []
        for hit_id in new_hit_ids:
            row = new_hit_rows.get(hit_id)
            if not row:
                continue
            (
                mid,
                content,
                source_file,
                tags_json,
                created,
                fitness,
                importance,
                pinned,
            ) = row[:8]
            last_accessed = row[8] if len(row) > 8 else None
            metadata_json = row[9] if len(row) > 9 else None
            rank_proxy = -rrf.get(hit_id, 0.0) * _rank_scale
            semantic_only.append(
                (
                    mid,
                    content,
                    source_file,
                    tags_json,
                    created,
                    rank_proxy,
                    fitness,
                    importance,
                    pinned,
                    last_accessed,
                    metadata_json,
                )
            )
        # P1-8 fix: merge FTS + semantic results and sort by RRF score.
        # Append RRF-based rank_proxy at a dedicated field (index 14) so
        # the original FTS rank at index 5 is preserved for downstream
        # consumers that rely on it.
        _RRF_FIELD_IDX = 14
        merged = []
        for r in results:
            hit_id = r[0]
            rrf_score = rrf.get(hit_id, 0.0)
            r_list = list(r)
            # Pad to _RRF_FIELD_IDX + 1 if needed
            while len(r_list) <= _RRF_FIELD_IDX:
                r_list.append(None)
            r_list[_RRF_FIELD_IDX] = -rrf_score * _rank_scale
            merged.append(tuple(r_list))
        for r in semantic_only:
            hit_id = r[0]
            rrf_score = rrf.get(hit_id, 0.0)
            r_list = list(r)
            while len(r_list) <= _RRF_FIELD_IDX:
                r_list.append(None)
            r_list[_RRF_FIELD_IDX] = -rrf_score * _rank_scale
            merged.append(tuple(r_list))
        merged.sort(
            key=lambda x: (
                x[_RRF_FIELD_IDX]
                if len(x) > _RRF_FIELD_IDX and x[_RRF_FIELD_IDX] is not None
                else (x[5] if len(x) > 5 and x[5] is not None else 0.0),
                str(x[0]) if len(x) > 0 and x[0] is not None else "",
            )
        )
        return merged
    except Exception as e:
        _phase_inc("search.hybrid_fusion", e)
        logger.warning("hybrid_fusion failed: %s", e)
        return results


def _enhance_with_chunks(
    db: AnyConnection,
    results: list,
    fts_query: str,
    limit: int,
    include_invalid: bool,
    repo_filter: str,
    category: str | None = None,
    merged_chunks: list | None = None,
    project: str | None = None,
    tenant_id: str = "default",
    include_global: bool = True,
    and_fts_query: str | None = None,
) -> list:
    """Add chunk-level matches to results.

    FIX 4: when ``merged_chunks`` is supplied (the chunk FTS hits already
    computed by ``_hybrid_fusion``), reuse it instead of re-querying the
    chunk index, avoiding a redundant FTS pass over ``memory_chunks_fts``.
    """
    try:
        if merged_chunks is None:
            chunk_hits = _search_chunks_enhanced(
                db,
                fts_query,
                limit=limit * 2,
                tenant_id=tenant_id,
                include_global=include_global,
                and_fts_query=and_fts_query,
            )
            if not chunk_hits:
                return results
            merged_chunks = _merge_chunk_hits(chunk_hits)
        if not merged_chunks:
            return results
        seen_ids = {r[0] for r in results}
        chunk_parent_ids = [p_id for p_id, _, _, _, _ in merged_chunks if p_id not in seen_ids]
        if not chunk_parent_ids:
            return results
        chunk_params = (category,) if (category and "m.category = ?" in repo_filter) else ()
        chunk_rows = _fetch_rows_by_ids(
            db,
            chunk_parent_ids,
            extra_filter=repo_filter,
            extra_params=chunk_params,
            tenant_id=tenant_id,
            include_global=include_global,
            **({"project": project} if project else {}),
        )
        # P0-6 fix (2026-06-23): batch the valid_to check instead of
        # one query per chunk hit. Previously we ran a separate
        # ``SELECT valid_to FROM memories WHERE id = ?`` inside the
        # loop below, which is an N+1 query that can dominate search
        # latency for queries that return many chunk hits. Now we
        # collect all the unique parent_ids that need checking, do a
        # single ``SELECT id, valid_to FROM memories WHERE id IN
        # (...)``, and build a set of invalid ids to skip.
        invalid_ids: set[str] = set()
        if not include_invalid:
            cols = _get_memories_columns(db)
            if "valid_to" in cols:
                check_ids = [
                    p_id
                    for p_id, _, _, _, _ in merged_chunks
                    if p_id not in seen_ids and p_id in chunk_rows
                ]
                if check_ids:
                    placeholders = ",".join("?" * len(check_ids))
                    t_sql, t_params = _tenant_where_clause("", tenant_id, include_global)
                    _rows = db.execute(
                        f"SELECT id, valid_to FROM tenant_memories WHERE {t_sql} AND id IN ({placeholders})",
                        [*t_params, *check_ids],
                    ).fetchall()
                    invalid_ids = {row[0] for row in _rows if row[1] not in (None, "")}
        for parent_id, chunk_idx, chunk_text, chunk_rank, chunk_count in merged_chunks:
            if parent_id in seen_ids:
                continue
            if parent_id in invalid_ids:
                continue
            row = chunk_rows.get(parent_id)
            if not row:
                continue
            (
                mid,
                content,
                source_file,
                tags_json,
                created,
                fitness,
                importance,
                pinned,
            ) = row[:8]
            last_accessed = row[8] if len(row) > 8 else None
            metadata_json = row[9] if len(row) > 9 else None
            access_count = row[10] if len(row) > 10 else 1
            boost = 1.0 + (chunk_count - 1) * 0.1 if chunk_count > 1 else 1.0
            results.append(
                (
                    mid,
                    content,
                    source_file,
                    tags_json,
                    created,
                    chunk_rank * boost,
                    fitness,
                    importance,
                    pinned,
                    last_accessed,
                    metadata_json,
                    access_count,
                )
            )
            seen_ids.add(parent_id)

    except Exception as _chunk_exc:
        _phase_inc("search.chunk_enhancement", _chunk_exc)
        logger.warning("chunk_enhancement failed: %s", _chunk_exc)
    return results
