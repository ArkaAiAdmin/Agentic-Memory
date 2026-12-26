"""Phase 5–6 Retrieval functions: FTS5 BM25 search, embedding fallback, KG facts search, reasoning expand."""

from __future__ import annotations

import collections
import logging
import os
import re
import sqlite3
import threading
from pathlib import Path
from typing import TYPE_CHECKING

from infra.error_counter import increment as _phase_inc
from search.config import get_search_config
from search.phases._db_utils import _fetch_rows_by_ids, _tenant_where_clause

if TYPE_CHECKING:
    from infra.db import AnyConnection

logger = logging.getLogger(__name__)


def _get_embedding_score_threshold() -> float:
    return get_search_config().embedding_score_threshold


def _exec_fts_with_and_fallback(
    db: AnyConnection,
    sql: str,
    fts_query: str,
    rest_params: tuple,
    fetch_limit: int,
    and_fts_query: str | None = None,
    min_and_hits: int | None = None,
    dedup_key_idx: int = 0,
) -> list:
    """Try a selective AND FTS5 probe before running a broad OR query.

    When ``and_fts_query`` is set and differs from ``fts_query``, execute the
    same SQL with ``and_fts_query`` first. Only fall back to ``fts_query`` (and
    merge/dedup with AND hits first) if the AND probe yields fewer than
    ``min_and_hits`` rows.
    """
    if not and_fts_query or and_fts_query == fts_query:
        return db.execute(sql, (fts_query, *rest_params, fetch_limit)).fetchall()

    threshold = fetch_limit if min_and_hits is None else max(1, min(fetch_limit, int(min_and_hits)))
    try:
        and_rows = db.execute(sql, (and_fts_query, *rest_params, fetch_limit)).fetchall()
    except sqlite3.OperationalError:
        return db.execute(sql, (fts_query, *rest_params, fetch_limit)).fetchall()

    if len(and_rows) >= threshold:
        return and_rows

    or_rows = db.execute(sql, (fts_query, *rest_params, fetch_limit)).fetchall()
    if not and_rows:
        return or_rows
    if not or_rows:
        return and_rows
    # Take fts.rank strictly from or_rows so two incompatible BM25 scales are never mixed.
    or_by_key = {r[dedup_key_idx]: r for r in or_rows}
    merged: list = []
    seen: set = set()
    for row in and_rows:
        k = row[dedup_key_idx]
        if k in seen:
            continue
        or_row = or_by_key.get(k)
        if or_row is not None:
            seen.add(k)
            merged.append(or_row)
            if len(merged) >= fetch_limit:
                return merged
    for row in or_rows:
        k = row[dedup_key_idx]
        if k not in seen:
            seen.add(k)
            merged.append(row)
            if len(merged) >= fetch_limit:
                break
    return merged


_FTS_MODE_CACHE_MAX = 64
_fts_mode_lock = threading.Lock()
# Key: (resolved_db, st_ino, main_schema_version) -> is_external_content_fts
# IMPORTANT: Only main-DB FTS mode is cached process-globally. Connection-local
# temp view state (tenant_memories) is NEVER shared across connections because
# PRAGMA temp.schema_version starts at 0 independently on every connection.
_fts_mode_cache: collections.OrderedDict[tuple[str, int, int], bool] = collections.OrderedDict()

_STD_TENANT_VIEW_RE = re.compile(
    r"^create\s+(?:temp(?:orary)?\s+)?view\s+(?:if\s+not\s+exists\s+)?tenant_memories\s+as\s+"
    r"select\s+\*\s+from\s+memories\s+where\s+"
    r"(?:tenant_id\s*=\s*tenant_id\(\s*\)\s+or\s+\(\s*is_global\(\s*\)\s*=\s*1\s+and\s+tenant_id\s*=\s*'default'\s*\)"
    r"|tenant_id\s+in\s*\(\s*tenant_id\(\s*\)\s*,\s*tenant_id_global\(\s*\)\s*\))$"
)


def clear_fts_mode_cache() -> None:
    """Clear cached main-DB FTS external-content inspection results."""
    with _fts_mode_lock:
        _fts_mode_cache.clear()


def _use_rowid_fts_join() -> bool:
    """Kill-switch for direct rowid FTS join (MEMORY_SEARCH_ROWID_JOIN, default '1')."""
    return os.environ.get("MEMORY_SEARCH_ROWID_JOIN", "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def _is_ext_fts_cached(db: AnyConnection) -> bool:
    """Return whether ``memories_fts`` is external-content, cached per main DB schema."""
    cache_key: tuple[str, int, int] | None = None
    try:
        raw_path = getattr(db, "db_path", None) or getattr(db, "_db_path", None)
        if not raw_path:
            dl_row = db.execute("PRAGMA database_list").fetchone()
            raw_path = dl_row[2] if dl_row and len(dl_row) >= 3 and dl_row[2] else ""
        if raw_path and str(raw_path) != ":memory:":
            resolved = os.path.realpath(str(raw_path))
            st_ino = os.stat(resolved).st_ino
            main_sv = db.execute("PRAGMA main.schema_version").fetchone()
            if main_sv is not None:
                cache_key = (resolved, int(st_ino), int(main_sv[0]))
                with _fts_mode_lock:
                    cached = _fts_mode_cache.get(cache_key)
                    if cached is not None:
                        _fts_mode_cache.move_to_end(cache_key)
                        return cached
    except Exception:
        cache_key = None

    try:
        from infra.fts import _is_external_content_fts

        is_ext_fts = bool(_is_external_content_fts(db))
    except Exception:
        is_ext_fts = False

    if cache_key is not None:
        with _fts_mode_lock:
            _fts_mode_cache[cache_key] = is_ext_fts
            _fts_mode_cache.move_to_end(cache_key)
            while len(_fts_mode_cache) > _FTS_MODE_CACHE_MAX:
                _fts_mode_cache.popitem(last=False)
    return is_ext_fts


def _inspect_tenant_view(db: AnyConnection) -> tuple[bool, bool]:
    """Inspect connection-local ``tenant_memories`` view without cross-connection caching."""
    has_view = False
    is_std_view = False
    view_sql: str | None = None
    for master in ("sqlite_temp_master", "sqlite_master"):
        try:
            row = db.execute(
                f"SELECT sql FROM {master} WHERE type = 'view' AND name = 'tenant_memories'"
            ).fetchone()
            if row is not None:
                has_view = True
                view_sql = str(row[0] or "")
                break
        except Exception:
            continue
    if has_view and view_sql:
        norm = " ".join(view_sql.lower().split()).rstrip(";").strip()
        is_std_view = bool(_STD_TENANT_VIEW_RE.match(norm))
    return has_view, is_std_view


def _inspect_fts_and_tenant_view(db: AnyConnection) -> tuple[bool, bool, bool]:
    """Return ``(is_external_content_fts, has_tenant_view, is_standard_tenant_view)``."""
    is_ext_fts = _is_ext_fts_cached(db)
    has_view, is_std_view = _inspect_tenant_view(db)
    return is_ext_fts, has_view, is_std_view


def _can_bypass_tenant_view(
    db: AnyConnection,
    tenant_id: str | None,
    include_global: bool,
    has_view: bool,
    is_std_view: bool,
) -> bool:
    """Return True only when querying raw ``memories`` matches ``tenant_memories`` exactly."""
    if not has_view:
        return True
    if not is_std_view:
        return False
    req_tenant = str(tenant_id).strip() if tenant_id is not None else ""
    if not req_tenant:
        return False
    try:
        from infra.db import get_include_global

        if bool(include_global) != bool(get_include_global()):
            return False
        row = db.execute("SELECT tenant_id()").fetchone()
        conn_tenant = str(row[0]).strip() if row is not None and row[0] is not None else ""
        return bool(conn_tenant) and conn_tenant == req_tenant
    except Exception:
        return False


def _fts_search(
    db: AnyConnection,
    fts_query: str,
    limit: int,
    has_fitness: bool,
    repo_filter: str = "",
    tag_filter_sql: str = "",
    tag_filter_params: tuple = (),
    category: str | None = None,
    prefilter_ids: set[str] | None = None,
    recency_order: bool = False,
    tenant_id: str | None = None,
    include_global: bool = True,
    project: str | None = None,
    and_fts_query: str | None = None,
    min_and_hits: int | None = None,
) -> list:
    _t_clause, _tenant_params = _tenant_where_clause("m", tenant_id, include_global)
    _tenant_sql = f" AND {_t_clause}"

    _project_sql = (
        " AND m.metadata IS NOT NULL AND json_valid(m.metadata)"
        " AND json_extract(m.metadata, '$.project') = ?"
        if project else ""
    )
    _project_params: tuple = (project,) if project else ()

    if prefilter_ids:
        _id_list = ",".join("?" for _ in prefilter_ids)
        _prefilter_sql = f" AND m.id IN ({_id_list})"
        _prefilter_params: tuple = tuple(prefilter_ids)
    else:
        _prefilter_sql = ""
        _prefilter_params = ()

    _base_filter = repo_filter + tag_filter_sql + _tenant_sql + _project_sql + _prefilter_sql
    _is_ext_fts, _has_view, _is_std_view = _inspect_fts_and_tenant_view(db)
    _bypass_view = _use_rowid_fts_join() and _can_bypass_tenant_view(
        db, tenant_id, include_global, _has_view, _is_std_view
    )
    if _bypass_view:
        # Safe to query base memories directly: explicit _tenant_sql matches
        # the active standard tenant_memories view (or no view is installed).
        # Only use m.rowid = fts.rowid when memories_fts is external-content;
        # content-bearing FTS5 tables fall back to m.id = fts.id to avoid
        # silent drops on independent/VACUUM-shifted rowids.
        if _is_ext_fts:
            _join_sql = "JOIN memories m ON m.rowid = fts.rowid"
        else:
            _join_sql = "JOIN memories m ON m.id = fts.id"
    else:
        _target_table = "tenant_memories" if _has_view else "memories"
        _join_sql = f"JOIN {_target_table} m ON m.id = fts.id"

    _order = "m.observed_at DESC" if recency_order else "fts.rank"
    _rest_params = tag_filter_params + _tenant_params + _project_params + _prefilter_params
    _fetch_limit = limit * 2
    _eff_min_hits = min_and_hits if min_and_hits is not None else min(_fetch_limit, max(limit, 10))
    _sql = (
        f"SELECT m.id, m.content, m.source_file, m.tags, m.created_at, fts.rank,\n"
        f"             {'m.fitness_score, m.importance, m.pinned' if has_fitness else 'NULL, NULL, NULL'}, m.last_accessed, m.metadata, m.access_count,\n"
        "             m.score\n"
        "      FROM memories_fts fts\n"
        f"      {_join_sql}\n"
        f"      WHERE memories_fts MATCH ? AND m.deleted_at IS NULL{_base_filter}\n"
        f"      ORDER BY {_order}\n"
        "      LIMIT ?"
    )
    _eff_and_query = None if recency_order else and_fts_query
    res = _exec_fts_with_and_fallback(
        db,
        _sql,
        fts_query,
        _rest_params,
        _fetch_limit,
        and_fts_query=_eff_and_query,
        min_and_hits=_eff_min_hits,
    )
    if not res and tag_filter_sql:
        _base_filter_fallback = repo_filter + _tenant_sql + _project_sql + _prefilter_sql
        _rest_fallback = _tenant_params + _project_params + _prefilter_params
        _sql_fallback = (
            f"SELECT m.id, m.content, m.source_file, m.tags, m.created_at, fts.rank,\n"
            f"             {'m.fitness_score, m.importance, m.pinned' if has_fitness else 'NULL, NULL, NULL'}, m.last_accessed, m.metadata, m.access_count,\n"
            "             m.score\n"
            "      FROM memories_fts fts\n"
            f"      {_join_sql}\n"
            f"      WHERE memories_fts MATCH ? AND m.deleted_at IS NULL{_base_filter_fallback}\n"
            f"      ORDER BY {_order}\n"
            "      LIMIT ?"
        )
        res = _exec_fts_with_and_fallback(
            db,
            _sql_fallback,
            fts_query,
            _rest_fallback,
            _fetch_limit,
            and_fts_query=_eff_and_query,
            min_and_hits=_eff_min_hits,
        )
    return res


def _fallback_embedding_search(
    db: AnyConnection,
    normalized_query: str,
    db_path: Path,
    limit: int,
    repo_filter: str,
    category: str = "",
    tag_filter_sql: str = "",
    tag_filter_params: tuple = (),
    project: str | None = None,
    tenant_id: str = "default",
    include_global: bool = True,
) -> list:
    """Try embedding search as fallback when FTS returns nothing."""
    try:
        from infra._lazy_imports import get_embedding_search

        _es = get_embedding_search()
        _es_limit = max(limit * 20, 200) if project else limit * 10
        _es_results = _es.search(
            normalized_query,
            db_path,
            limit=_es_limit,
            category=category,
            tenant_id=tenant_id,
            include_global=include_global,
        )
        if not isinstance(_es_results, list) or not _es_results:
            return []

        _es_results = [
            hit
            for hit in _es_results
            if float(hit.get("score", 0.0)) >= _get_embedding_score_threshold()
        ]
        if not _es_results:
            return []
        hit_ids = [hit.get("id") for hit in _es_results if hit.get("id")]
        _cat_params = (category,) if (category and "m.category = ?" in repo_filter) else ()
        _extra_filter = repo_filter + (tag_filter_sql if tag_filter_sql else "")
        _params = _cat_params + (tag_filter_params if tag_filter_sql else ())
        rows_map = _fetch_rows_by_ids(
            db,
            hit_ids,
            extra_filter=_extra_filter,
            extra_params=_params,
            tenant_id=tenant_id,
            include_global=include_global,
            **({"project": project} if project else {}),
        )

        fb_rows = []
        for hit in _es_results:
            hit_id = hit.get("id")
            if not hit_id:
                continue
            row = rows_map.get(hit_id)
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
            forget_score = row[11] if len(row) > 11 else None
            es_score = float(hit.get("score", 0.0))
            rank = -es_score
            fb_rows.append(
                (
                    mid,
                    content,
                    source_file,
                    tags_json,
                    created,
                    rank,
                    fitness,
                    importance,
                    pinned,
                    last_accessed,
                    metadata_json,
                    access_count,
                    forget_score,
                )
            )
        return fb_rows
    except Exception as e:
        _phase_inc("search.embedding_fallback", e)
        logger.warning("_fallback_embedding_search failed: %s", e)
        return []


def _search_kg_facts(
    db: AnyConnection,
    fts_query: str,
    limit: int,
    include_invalid: bool,
    as_of: float | None = None,
    belief_status: str | None = None,
    epistemic_source: str | None = None,
    fact_type: str | None = None,
    tenant_id: str = "default",
    include_global: bool = True,
    and_fts_query: str | None = None,
) -> list[dict]:
    """Surfaces structured facts (``subject --[predicate]--> object``) alongside
    the memory results.  Uses the same FTS5 query string as the memories
    search so tokenization is consistent.  Superseded and invalidated facts
    are excluded by default (``include_invalid=False``).

    ``as_of`` is Sprint 5 time-travel: when set, only facts valid at the
    given epoch are returned (via the temporal validity filter from
    ``fact_temporal._temporal_fact_clause``).

    Sprint 1 belief filter params:
    - ``belief_status``: if set, only return facts with this status (active, retracted, deprecated, unconfirmed)
    - ``epistemic_source``: if set, only return facts from this source (agent, auto_save, hook, import, cron)
    - ``fact_type``: if set, only return facts of this type (observation, agent_inference, external_stated, hypothesis, derived)

    A3.3: derived facts (is_entailed=1) are discounted in confidence (×0.8)
    so directly observed facts outrank inferred ones.  is_entailed=0 facts
    are excluded entirely (they were invalidated by a superseded source).

    Returns a list of dicts sorted by FTS5 BM25 rank (best first).  Returns
    an empty list if the kg_facts table is missing or empty — never raises.
    """
    try:
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kg_facts'"
        ).fetchone():
            return []
        # A3.3: is_entailed is added by migration 034; skip the discount logic
        # when the column is absent (e.g. pre-migration test DBs).
        _has_is_entailed = any(
            row[1] == "is_entailed"
            for row in db.execute("PRAGMA table_info(kg_facts)").fetchall()
        )
        invalid_filter = ""
        belief_params: list = []
        if not include_invalid and as_of is None:
            invalid_filter = (
                " AND kf.invalid_at IS NULL"
                " AND kf.superseded_by IS NULL"
            )
        elif as_of is not None:
            from fact.fact_temporal import _temporal_fact_clause

            clause, t_params = _temporal_fact_clause(as_of)
            invalid_filter = (
                " AND (kf.superseded_by IS NULL)"
                + clause.replace("f.", "kf.")
            )
            belief_params = t_params
        belief_filter = ""
        if belief_status is not None:
            belief_filter += " AND kf.belief_status = ?"
            belief_params.append(belief_status)
        if epistemic_source is not None:
            belief_filter += " AND kf.epistemic_source = ?"
            belief_params.append(epistemic_source)
        if fact_type is not None:
            belief_filter += " AND kf.fact_type = ?"
            belief_params.append(fact_type)
        _is_entailed_idx = 14  # default offset when is_entailed is NOT selected
        if _has_is_entailed:
            _is_entailed_idx = 15
            select_cols = (
                "kf.id, kf.subject, kf.predicate, kf.object, kf.confidence, "
                "kf.mention_count, kf.first_seen, kf.last_seen, kf.event_time, "
                "kf.event_time_granularity, kf.contradiction_score, kg_facts_fts.rank, "
                "kf.belief_status, kf.epistemic_source, kf.fact_type, "
                "kf.is_entailed "
            )
        else:
            select_cols = (
                "kf.id, kf.subject, kf.predicate, kf.object, kf.confidence, "
                "kf.mention_count, kf.first_seen, kf.last_seen, kf.event_time, "
                "kf.event_time_granularity, kf.contradiction_score, kg_facts_fts.rank, "
                "kf.belief_status, kf.epistemic_source, kf.fact_type "
            )
        _kg_t_sql, _kg_t_params = _tenant_where_clause("kf", tenant_id, include_global)
        _kg_sql = (
            "SELECT " + select_cols + "FROM kg_facts_fts "
            "JOIN kg_facts kf ON kf.rowid = kg_facts_fts.rowid "
            f"WHERE kg_facts_fts MATCH ? AND {_kg_t_sql}{invalid_filter}{belief_filter} "
            "ORDER BY kg_facts_fts.rank "
            "LIMIT ?"
        )
        rows = _exec_fts_with_and_fallback(
            db,
            _kg_sql,
            fts_query,
            (*_kg_t_params, *belief_params),
            limit,
            and_fts_query=and_fts_query,
            min_and_hits=limit,
        )
    except sqlite3.Error:
        logger.warning("KG fact search failed; returning empty list", exc_info=True)
        return []

    results = []
    for r in rows:
        is_entailed = 0
        if _has_is_entailed and len(r) > _is_entailed_idx:
            is_entailed = 1 if r[_is_entailed_idx] else 0
        # A3.3: discount inferred (is_entailed=1) facts by 0.8 so directly
        # observed facts outrank derived knowledge.  Direct facts
        # (is_entailed=0) pass through unchanged.
        confidence = r[4] or 0.0
        if is_entailed == 1:
            confidence = round(confidence * 0.8, 4)
        result_entry: dict = {
            "id": r[0],
            "subject": r[1],
            "predicate": r[2],
            "object": r[3],
            "confidence": confidence,
            "mention_count": r[5],
            "first_seen": r[6],
            "last_seen": r[7],
            "event_time": r[8],
            "event_time_granularity": r[9],
            "contradiction_score": r[10],
            "fts_rank": r[11],
            "belief_status": r[12],
            "epistemic_source": r[13],
            "fact_type": r[14],
        }
        if _has_is_entailed:
            result_entry["is_entailed"] = is_entailed
        results.append(result_entry)
    return results


def _reasoning_expand(
    db_path: Path,
    query: str,
    limit: int = 5,
    conn=None,
    tenant_id: str = "default",
    include_global: bool = True,
) -> list[str]:
    """A3.1: expand a natural-language query using entailment-chain objects.

    When the query contains an entailment-predicate keyword (``is a``,
    ``type of``, ``part of``, ``instance of``, ``subclass of``,
    ``located in``, or ``has part``), look up KG facts that were derived
    via ``entailment_chains`` and return their ``object`` terms as
    expansion tokens.

    Returns ``[]`` (no expansion) when no entailment predicate is detected
    or when the DB lookup yields nothing.
    """
    _ENTAILMENT_PREDICATES = (
        "is_a",
        "is_type_of",
        "subclass_of",
        "instance_of",
        "part_of",
        "has_part",
        "located_in",
    )
    # Normalize query lower-case for predicate detection.
    q_lower = query.lower()
    matched_predicate: str | None = None
    for pred in _ENTAILMENT_PREDICATES:
        # Support both with and without internal underscores in the user query.
        readable = pred.replace("_", " ")
        if readable in q_lower or (pred == "is_a" and re.search(r"\bis\s+(?:a|an)\b", q_lower)):
            matched_predicate = pred
            break
    if matched_predicate is None:
        return []
    # Extract entity term: take the longest word sequence around the predicate.
    parts = re.split(
        r"\b(?:is a|is an|is type of|subclass of|instance of|part of|has part|located in)\b",
        q_lower,
        flags=re.IGNORECASE,
    )
    entity_candidates = [
        p.strip()
        for p in parts
        if p.strip() and not re.fullmatch(r"[A-Za-z ]{1,4}", p.strip())
    ]
    entity_term = max(entity_candidates, key=len) if entity_candidates else query
    # Collapse multi-word entity into a single LIKE token set.
    # M20 fix: escape % and _ in user-controlled tokens to prevent
    # unintended LIKE wildcard expansion.
    tokens = re.findall(r"[A-Za-z][A-Za-z\-_/]+", entity_term)
    filtered_tokens = [
        t.replace("%", "\\%").replace("_", "\\_")
        for t in tokens
        if len(t) > 2
    ]
    like_pattern = "%" + "%".join(filtered_tokens) + "%" if filtered_tokens else "%" + entity_term.replace("%", "\\%").replace("_", "\\_") + "%"
    _pooled_conn = None
    if conn is None:
        try:
            from infra._lazy_imports import connection_pool
            _pooled_conn = connection_pool.get(str(db_path), timeout=10.0, tenant_id=tenant_id)
            conn = _pooled_conn
        except Exception as exc:
            logger.warning("reasoning_expand connection failed: %s", exc)
            return []
    try:
        _re_t_sql, _re_t_params = _tenant_where_clause("kf", tenant_id, include_global)
        rows = conn.execute(
            f"""
            SELECT DISTINCT kf.object
            FROM kg_facts kf
            JOIN entailment_chains ec ON ec.derived_fact_id = kf.id
            WHERE kf.predicate IN ('is_a','is_type_of','instance_of',
                                   'part_of','has_part','located_in','subclass_of')
              AND kf.belief_status = 'active'
              AND kf.is_entailed = 1
              AND {_re_t_sql}
              AND (kf.subject LIKE ? ESCAPE '\\' OR kf.object LIKE ? ESCAPE '\\')
            LIMIT ?
            """,
            (*_re_t_params, like_pattern, like_pattern, limit),
        ).fetchall()
        return [row[0] for row in rows if row[0]]
    except Exception as exc:
        logger.warning("reasoning_expand failed: %s", exc)
        return []
    finally:
        if _pooled_conn is not None:
            try:
                from infra._lazy_imports import connection_pool
                connection_pool.put(_pooled_conn)
            except Exception as e:
                logger.warning("reasoning_expand: connection_pool.put failed: %s", e)
