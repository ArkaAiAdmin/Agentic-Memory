from __future__ import annotations

import logging

import sqlite3
import threading
import time as _time
from collections import OrderedDict as _OrderedDict
from pathlib import Path
from typing import Any, cast

from .kg_schema import ensure_kg_schema
from .kg_db import index_kg_for_memory
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from infra.db import AnyConnection


logger = logging.getLogger(__name__)


# LRU+TTL cache for graph_search results. Reduces repeated FTS5/LIKE
# roundtrips in agentic loops where the same query is issued many times
# in quick succession. Entries are keyed by (query, limit, max_hops, as_of)
# and invalidated by TTL (default 60s) so DB updates are eventually
# reflected. Set _GRAPH_CACHE_TTL_S=0 to disable.
def _get_graph_cache_max() -> int:
    try:
        from infra._lazy_imports import get_config

        return int(get_config().graph_cache_max)
    except Exception as e:
        logger.warning("_get_graph_cache_max failed: %s", e)
        return 50


def _get_graph_cache_ttl_s() -> float:
    try:
        from infra._lazy_imports import get_config

        return float(get_config().graph_cache_ttl_s)
    except Exception as e:
        logger.warning("_get_graph_cache_ttl_s failed: %s", e)
        return 60.0


_GRAPH_CACHE_MAX = _get_graph_cache_max()
_GRAPH_CACHE_TTL_S = _get_graph_cache_ttl_s()
def _conn_db_key(conn: Any) -> str:
    try:
        row = conn.execute("PRAGMA database_list").fetchone()
        if row and len(row) > 2 and row[2]:
            return str(row[2])
    except Exception:
        pass
    return str(id(conn))


_graph_cache: _OrderedDict = _OrderedDict()
_graph_cache_lock = threading.Lock()


def _graph_cache_get(key: tuple) -> dict | None:
    """Return cached graph result if fresh, else None. Updates LRU order."""
    now = _time.monotonic()
    with _graph_cache_lock:
        entry = _graph_cache.get(key)
        if entry is None:
            return None
        ts, value = entry
        if _get_graph_cache_ttl_s() > 0 and (now - ts) > _get_graph_cache_ttl_s():
            _graph_cache.pop(key, None)
            return None
        _graph_cache.move_to_end(key)
        return cast(dict[Any, Any] | None, value)


def _graph_cache_put(key: tuple, value: dict) -> None:
    """Store a graph result in the LRU cache, evicting oldest if at capacity."""
    if _get_graph_cache_ttl_s() <= 0:
        return
    with _graph_cache_lock:
        _graph_cache[key] = (_time.monotonic(), value)
        _graph_cache.move_to_end(key)
        while len(_graph_cache) > _get_graph_cache_max():
            _graph_cache.popitem(last=False)


def clear_graph_cache() -> None:
    """Clear the graph_search cache. Useful for tests."""
    with _graph_cache_lock:
        _graph_cache.clear()


from infra.tenant_query import resolve_tenant_id as _resolve_tenant_id


def _match_query_entities(conn, query_lower: str, limit: int, tenant_id: str | None = None) -> list:
    """Find matching entities in the knowledge graph scoped to one tenant.

    Tries FTS5 first (with OR-based matching for multi-word queries);
    falls back through exact, prefix, then substring LIKE matches if
    FTS5 returns nothing. Returns up to ``limit * 3`` raw rows of
    (id, name, entity_type, mentions). Fails closed to ``'default'``.
    """
    resolved_tenant = _resolve_tenant_id(conn, tenant_id)
    entities: list = []
    try:
        import re as _re
        clean_tokens = [_re.sub(r'["\']', '', t).strip() for t in query_lower.split()]
        clean_tokens = [t for t in clean_tokens if t]
        if clean_tokens:
            if len(clean_tokens) == 1:
                fts_query = f'"{clean_tokens[0]}"'
            else:
                fts_query = " OR ".join(f'"{t}"' for t in clean_tokens)
            entities = conn.execute(
                "SELECT ge.id, ge.name, ge.entity_type, ge.mentions "
                "FROM kg_entities_fts "
                "JOIN kg_entities ge ON ge.rowid = kg_entities_fts.rowid "
                "WHERE kg_entities_fts MATCH ? AND ge.tenant_id = ? "
                "LIMIT ?",
                (fts_query, resolved_tenant, limit * 3),
            ).fetchall()
    except Exception:
        logger.warning("FTS5 query failed for entity search, falling back to LIKE scan")

    if not entities:
        entities = conn.execute(
            "SELECT id, name, entity_type, mentions FROM kg_entities "
            "WHERE name = ? AND tenant_id = ? LIMIT ?",
            (query_lower, resolved_tenant, limit * 3),
        ).fetchall()
    if not entities:
        entities = conn.execute(
            "SELECT id, name, entity_type, mentions FROM kg_entities "
            "WHERE name LIKE ? AND tenant_id = ? LIMIT ?",
            (f"{query_lower}%", resolved_tenant, limit * 3),
        ).fetchall()
    if not entities:
        entities = conn.execute(
            "SELECT id, name, entity_type, mentions FROM kg_entities "
            "WHERE name LIKE ? AND tenant_id = ? LIMIT ?",
            (f"%{query_lower}%", resolved_tenant, limit * 3),
        ).fetchall()
    return entities


def _temporal_edge_clause(as_of: str | None) -> tuple[str, list]:
    """Build the temporal filter SQL fragment + params for kg_edges
    queries. Returns (" AND ...", params) so callers can splat the
    clause into a larger query string.

    Extracted 2026-06-22 from graph_search() — the same clause was
    inlined three times.
    """
    if as_of is not None:
        # Half-open interval [valid_at, invalid_at): use > not >=
        # to avoid double-validity at handoff instants.
        return (
            " AND e.valid_at <= ? AND (e.invalid_at IS NULL OR e.invalid_at > ?)",
            [as_of, as_of],
        )
    return " AND e.invalid_at IS NULL", []


def _row_to_edge_dict(edge) -> dict:
    """Convert a kg_edges SELECT row into the response dict shape.

    Extracted 2026-06-22 — used in both 1-hop and 2-hop edge assembly.
    """
    return {
        "id": edge[0],
        "source": edge[1],
        "source_type": edge[2],
        "relation": edge[3],
        "target": edge[4],
        "target_type": edge[5],
        "weight": edge[6],
    }


def _row_to_entity_dict(e) -> dict:
    """Convert a kg_entities SELECT row into the response dict shape.

    Extracted 2026-06-22.
    """
    return {
        "id": e[0],
        "name": e[1],
        "entity_type": e[2],
        "mentions": e[3],
    }


def _assemble_1hop(
    conn, entities: list, entity_ids: list, limit: int, as_of: str | None,
    tenant_id: str | None = None,
) -> tuple[list, list, set, dict]:
    """Fetch 1-hop edges for the matched entities. Returns
    ``(edge_list, endpoint_entities, hop1_ids, name_to_id)``.

    The endpoint_entities list contains the rows for entities that
    were referenced as edge endpoints but weren't in the original
    matched-entities set. The caller merges these into entity_map so
    callers see 1-hop neighbors in the response.

    Extracted 2026-06-22 from graph_search().  H5 fix: batch endpoint
    entity lookups instead of N+1 queries.
    """
    edge_list: list = []
    endpoint_entities: list = []
    name_to_id: dict = {e[1]: e[0] for e in entities}
    hop1_ids: set = set()
    if not entity_ids:
        return edge_list, endpoint_entities, hop1_ids, name_to_id

    resolved_tenant = _resolve_tenant_id(conn, tenant_id)
    placeholders = ",".join("?" * len(entity_ids))
    temporal_clause, temporal_params = _temporal_edge_clause(as_of)
    edges = conn.execute(
        f"""WITH matched_edges AS (
               SELECT e.id, e.source_id, e.target_id, e.relation, e.weight
               FROM kg_edges e
               WHERE e.source_id IN ({placeholders})
               AND e.tenant_id = ?
               {temporal_clause}
               UNION
               SELECT e.id, e.source_id, e.target_id, e.relation, e.weight
               FROM kg_edges e
               WHERE e.target_id IN ({placeholders})
               AND e.tenant_id = ?
               {temporal_clause}
           )
           SELECT e.id, s.name, s.entity_type, e.relation,
                  t.name, t.entity_type, e.weight
           FROM matched_edges e
           JOIN kg_entities s ON e.source_id = s.id AND s.tenant_id = ?
           JOIN kg_entities t ON e.target_id = t.id AND t.tenant_id = ?
           ORDER BY e.weight DESC
           LIMIT ?""",
        entity_ids
        + [resolved_tenant]
        + temporal_params
        + entity_ids
        + [resolved_tenant]
        + temporal_params
        + [resolved_tenant, resolved_tenant, limit * 3],
    ).fetchall()

    # H5 fix: collect all endpoint names first, then batch lookup
    endpoint_names: set[str] = set()
    for edge in edges:
        edge_list.append(_row_to_edge_dict(edge))
        for ep_name in (edge[1], edge[4]):
            if ep_name not in name_to_id:
                endpoint_names.add(ep_name)
            if ep_name in name_to_id:
                hop1_ids.add(name_to_id[ep_name])

    # Batch lookup for endpoint entities (H5 fix: single query instead of N+1)
    if endpoint_names:
        ep_placeholders = ",".join("?" * len(endpoint_names))
        ep_rows = conn.execute(
            f"SELECT id, name, entity_type, mentions FROM kg_entities "
            f"WHERE name IN ({ep_placeholders}) AND tenant_id = ?",
            list(endpoint_names) + [resolved_tenant],
        ).fetchall()
        for ep_row in ep_rows:
            name_to_id[ep_row[1]] = ep_row[0]
            endpoint_entities.append(ep_row)
            hop1_ids.add(ep_row[0])

    return edge_list, endpoint_entities, hop1_ids, name_to_id


def _assemble_2hop(
    conn,
    hop1_ids: set,
    entity_map: dict,
    limit: int,
    as_of: str | None,
    tenant_id: str | None = None,
) -> list:
    """Find 2-hop neighbors of the 1-hop entities and return their
    edges. Capped at 10 new 2-hop entity IDs and ``limit`` edges.

    Extracted 2026-06-22 from graph_search().
    """
    if not hop1_ids:
        return []
    resolved_tenant = _resolve_tenant_id(conn, tenant_id)
    already_ids = set(entity_map.keys())
    hop1_list = list(hop1_ids)
    placeholders = ",".join("?" * len(hop1_list))
    temporal_clause, temporal_params = _temporal_edge_clause(as_of)
    hop2_raw = conn.execute(
        f"""SELECT e.target_id
            FROM kg_edges e
            WHERE e.source_id IN ({placeholders})
            AND e.tenant_id = ?
            {temporal_clause}
            UNION
            SELECT e.source_id
            FROM kg_edges e
            WHERE e.target_id IN ({placeholders})
            AND e.tenant_id = ?
            {temporal_clause}""",
        hop1_list
        + [resolved_tenant]
        + temporal_params
        + hop1_list
        + [resolved_tenant]
        + temporal_params,
    ).fetchall()
    hop2_ids = [r[0] for r in hop2_raw if r[0] not in already_ids][:10]
    if not hop2_ids:
        return []
    placeholders2 = ",".join("?" * len(hop2_ids))
    hop2_entities = conn.execute(
        f"""SELECT id, name, entity_type, mentions
            FROM kg_entities
            WHERE id IN ({placeholders2}) AND tenant_id = ?""",
        hop2_ids + [resolved_tenant],
    ).fetchall()
    for e in hop2_entities:
        if e[0] not in entity_map:
            entity_map[e[0]] = _row_to_entity_dict(e)
    hop2_edges = conn.execute(
        f"""WITH matched_edges AS (
                SELECT e.id, e.source_id, e.target_id, e.relation, e.weight
                FROM kg_edges e
                WHERE e.source_id IN ({placeholders2})
                AND e.tenant_id = ?
                {temporal_clause}
                UNION
                SELECT e.id, e.source_id, e.target_id, e.relation, e.weight
                FROM kg_edges e
                WHERE e.target_id IN ({placeholders2})
                AND e.tenant_id = ?
                {temporal_clause}
            )
            SELECT e.id, s.name, s.entity_type, e.relation,
                   t.name, t.entity_type, e.weight
            FROM matched_edges e
            JOIN kg_entities s ON e.source_id = s.id AND s.tenant_id = ?
            JOIN kg_entities t ON e.target_id = t.id AND t.tenant_id = ?
            ORDER BY e.weight DESC
            LIMIT ?""",
        hop2_ids
        + [resolved_tenant]
        + temporal_params
        + hop2_ids
        + [resolved_tenant]
        + temporal_params
        + [resolved_tenant, resolved_tenant, limit],
    ).fetchall()
    return [_row_to_edge_dict(edge) for edge in hop2_edges]


def graph_search(
    conn: AnyConnection,
    query: str,
    limit: int = 10,
    max_hops: int = 2,
    as_of: str | None = None,
    tenant_id: str | None = None,
) -> dict:
    """Search the knowledge graph for entities matching the query.

    Returns entities with their edges, ranked by relevance.
    Temporal decay is applied: newer entities rank higher.

    as_of: ISO-8601 timestamp. When set, only edges that were valid
    at that point in time are returned (valid_at <= as_of AND
    (invalid_at IS NULL OR invalid_at >= as_of)).

    Decomposed 2026-06-22: entity matching, 1-hop assembly, 2-hop
    assembly, and row-dict shaping are now named helpers. The
    orchestrator reads as a 4-step pipeline.
    """
    import sys

    if not sys.modules["knowledge_graph"].KG_ENABLED:
        return {"entities": [], "edges": []}

    resolved_tenant = _resolve_tenant_id(conn, tenant_id)

    query_lower = query.lower().strip()
    db_key = _conn_db_key(conn)
    cache_key = (resolved_tenant, db_key, query_lower, limit, max_hops, as_of)
    cached = _graph_cache_get(cache_key)
    if cached is not None:
        return cached

    entities = _match_query_entities(conn, query_lower, limit, tenant_id=resolved_tenant)
    if not entities:
        return {"entities": [], "edges": []}

    entity_ids = [e[0] for e in entities]
    entity_map = {e[0]: _row_to_entity_dict(e) for e in entities}

    edge_list, endpoint_entities, hop1_ids, _name_to_id = _assemble_1hop(
        conn, entities, entity_ids, limit, as_of, tenant_id=resolved_tenant
    )
    # Merge in 1-hop endpoints so callers see neighbor entities.
    for ep in endpoint_entities:
        if ep[0] not in entity_map:
            entity_map[ep[0]] = _row_to_entity_dict(ep)

    if max_hops >= 2:
        edge_list.extend(_assemble_2hop(conn, hop1_ids, entity_map, limit, as_of, tenant_id=resolved_tenant))

    # Deduplicate edges between 1-hop and 2-hop expansions
    seen_edge_ids: set[int] = set()
    unique_edges = []
    for e in edge_list:
        if e["id"] not in seen_edge_ids:
            seen_edge_ids.add(e["id"])
            unique_edges.append(e)

    result = {"entities": list(entity_map.values()), "edges": unique_edges}
    _graph_cache_put(cache_key, result)
    return result


# ---------------------------------------------------------------------------
# Graph Stats
# ---------------------------------------------------------------------------


def graph_stats(conn: AnyConnection, tenant_id: str | None = None) -> dict:
    """Return statistics about the knowledge graph."""
    import sys

    if not sys.modules["knowledge_graph"].KG_ENABLED:
        return {"enabled": False}

    resolved_tenant = _resolve_tenant_id(conn, tenant_id)

    try:
        entity_count_row = conn.execute(
            "SELECT COUNT(*) FROM kg_entities WHERE tenant_id = ?",
            (resolved_tenant,),
        ).fetchone()
        edge_count_row = conn.execute(
            "SELECT COUNT(*) FROM kg_edges WHERE tenant_id = ?",
            (resolved_tenant,),
        ).fetchone()
        entity_count = int(entity_count_row[0]) if entity_count_row is not None else 0
        edge_count = int(edge_count_row[0]) if edge_count_row is not None else 0

        # Type distribution
        type_dist = {}
        t_rows = conn.execute(
            "SELECT entity_type, COUNT(*) FROM kg_entities WHERE tenant_id = ? GROUP BY entity_type",
            (resolved_tenant,),
        ).fetchall()
        for row in t_rows:
            type_dist[row[0]] = row[1]

        # Relation distribution
        rel_dist = {}
        r_rows = conn.execute(
            "SELECT relation, COUNT(*) FROM kg_edges WHERE tenant_id = ? GROUP BY relation",
            (resolved_tenant,),
        ).fetchall()
        for row in r_rows:
            rel_dist[row[0]] = row[1]

        # Most connected entities
        top_entities = conn.execute(
            """SELECT e.name, e.entity_type,
                      COALESCE(src.cnt, 0) + COALESCE(tgt.cnt, 0) as connections
               FROM kg_entities e
               LEFT JOIN (
                   SELECT source_id, COUNT(*) AS cnt
                   FROM kg_edges WHERE tenant_id = ? GROUP BY source_id
               ) src ON e.id = src.source_id
               LEFT JOIN (
                   SELECT target_id, COUNT(*) AS cnt
                   FROM kg_edges WHERE tenant_id = ? GROUP BY target_id
               ) tgt ON e.id = tgt.target_id
               WHERE e.tenant_id = ?
               ORDER BY connections DESC
               LIMIT 5""",
            (resolved_tenant, resolved_tenant, resolved_tenant),
        ).fetchall()

        return {
            "enabled": True,
            "entities": entity_count,
            "entity_count": entity_count,
            "edges": edge_count,
            "edge_count": edge_count,
            "entity_types": type_dist,
            "relations": rel_dist,
            "most_connected": [
                {"name": r[0], "type": r[1], "connections": r[2]}
                for r in top_entities
            ],
        }
    except sqlite3.OperationalError:
        return {"enabled": True, "error": "KG tables not initialized"}


# ---------------------------------------------------------------------------
# DB-lifecycle wrappers (T3-item3: push conn mgmt out of MCP layer)
# ---------------------------------------------------------------------------


def graph_search_db(
    db_path: str | Path, query: str, limit: int = 10, max_hops: int = 2,
    tenant_id: str | None = None,
) -> dict:
    """graph_search with connection lifecycle managed."""
    from infra.memory_common import connection_pool, safe_close_db

    effective_tenant = _resolve_tenant_id(None, tenant_id)
    conn = connection_pool.get(str(db_path), timeout=30.0, tenant_id=effective_tenant)
    try:
        conn.execute("PRAGMA busy_timeout = 30000;")
        ensure_kg_schema(conn)
        return graph_search(
            conn, query, limit=limit, max_hops=max_hops, tenant_id=effective_tenant
        )
    finally:
        safe_close_db(conn)


def graph_stats_db(db_path: str | Path, tenant_id: str | None = None) -> dict:
    """graph_stats with connection lifecycle managed."""
    from infra.memory_common import connection_pool, safe_close_db

    effective_tenant = _resolve_tenant_id(None, tenant_id)
    conn = connection_pool.get(str(db_path), timeout=30.0, tenant_id=effective_tenant)
    try:
        conn.execute("PRAGMA busy_timeout = 30000;")
        ensure_kg_schema(conn)
        return graph_stats(conn, tenant_id=effective_tenant)
    finally:
        safe_close_db(conn)


def index_kg_for_memory_db(
    db_path: str | Path,
    memory_id: str,
    content: str,
    tenant_id: str | None = None,
) -> dict:
    """index_kg_for_memory + index_facts_for_memory with connection lifecycle managed."""
    from infra.memory_common import connection_pool, safe_close_db

    effective_tenant = _resolve_tenant_id(None, tenant_id)
    conn = connection_pool.get(str(db_path), timeout=30.0, tenant_id=effective_tenant)
    try:
        conn.execute("PRAGMA busy_timeout = 30000;")
        ensure_kg_schema(conn)
        result = index_kg_for_memory(
            conn, memory_id, content, tenant_id=effective_tenant
        )
        from fact import ensure_facts_schema, index_facts_for_memory

        ensure_facts_schema(conn)
        index_facts_for_memory(conn, memory_id, content, tenant_id=effective_tenant)
        conn.commit()
        return result
    finally:
        safe_close_db(conn)
