"""Graph Traversal Engine for Agentic Memory Knowledge Graph.

Provides:
  * ``find_shortest_path(conn, source_name, target_name, max_depth)`` - BFS pathfinding.
  * ``find_neighbors(conn, entity_name, direction, relation_types, max_depth)`` - Neighbors query.
  * ``traverse_graph(conn, start_name, edge_patterns)`` - Pattern-matching path crawler.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from infra.db import AnyConnection

# P0-3 fix: enforce entity_min_occurrences from memory.toml
_ENTITY_MIN_OCCURRENCES = 2


from infra.tenant_query import resolve_tenant_id as _resolve_tenant_id


_SQL_IN_CHUNK_SIZE = 400


def _chunked(seq: List[int], size: int = _SQL_IN_CHUNK_SIZE):
    """Yield slices of ``seq`` of at most ``size`` items."""
    for i in range(0, len(seq), size):
        yield seq[i : i + size]


def _fetch_entity_meta(
    conn: AnyConnection,
    entity_ids: Any,
    tenant_id: str,
    include_id: bool = False,
) -> Dict[int, Dict[str, Any]]:
    """Bulk-fetch entity metadata in chunks safe for SQLite parameter limits."""
    ids = list(entity_ids)
    if not ids:
        return {}
    entities_map: Dict[int, Dict[str, Any]] = {}
    for chunk in _chunked(ids):
        placeholders = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"SELECT id, name, entity_type FROM kg_entities WHERE id IN ({placeholders}) AND tenant_id = ?",
            [*chunk, tenant_id],
        ).fetchall()
        if include_id:
            for r in rows:
                entities_map[r[0]] = {"id": r[0], "name": r[1], "entity_type": r[2]}
        else:
            for r in rows:
                entities_map[r[0]] = {"name": r[1], "entity_type": r[2]}
    return entities_map


def find_shortest_path(
    conn: AnyConnection,
    source_name: str,
    target_name: str,
    max_depth: int = 5,
    tenant_id: str | None = None,
) -> Optional[List[Dict[str, Any]]]:
    """Find the shortest path between two entities by name using batched frontier BFS.

    Fails closed to ``'default'`` when tenant_id is omitted.
    """
    resolved_tenant = _resolve_tenant_id(conn, tenant_id)

    # 1. Resolve source and target IDs strictly within resolved_tenant
    source_row = conn.execute(
        "SELECT id FROM kg_entities WHERE name = ? AND tenant_id = ?",
        (source_name, resolved_tenant),
    ).fetchone()
    target_row = conn.execute(
        "SELECT id FROM kg_entities WHERE name = ? AND tenant_id = ?",
        (target_name, resolved_tenant),
    ).fetchone()

    if not source_row or not target_row:
        return None

    source_id = source_row[0]
    target_id = target_row[0]

    if source_id == target_id:
        entity_info_row = conn.execute(
            "SELECT id, name, entity_type FROM kg_entities WHERE id = ? AND tenant_id = ?",
            (source_id, resolved_tenant),
        ).fetchone()
        if entity_info_row is None:
            return None
        return [{"id": entity_info_row[0], "name": entity_info_row[1], "entity_type": entity_info_row[2]}]

    if max_depth < 1:
        return None

    # 2. Iterative batched frontier BFS with shared visited/parent map.
    # Avoids unbounded recursive CTE expansion and string instr(visited) scans
    # while hitting idx_kg_edges_current (tenant_id, source_id) WHERE invalid_at IS NULL.
    # Partial-index invariant: matches kg_search.py by filtering e.invalid_at IS NULL
    # (legacy invalid_at = '' rows are excluded here, unlike traverse_graph / analytics).
    parent: Dict[int, tuple[int, str]] = {}
    visited: set[int] = {source_id}
    frontier: List[int] = [source_id]
    found = False

    for _depth in range(max_depth):
        next_frontier: List[int] = []
        for chunk in _chunked(frontier):
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"""
                SELECT e.source_id, e.target_id, e.relation
                FROM kg_edges e
                JOIN kg_entities nxt ON nxt.id = e.target_id AND nxt.tenant_id = ?
                WHERE e.source_id IN ({placeholders})
                  AND e.tenant_id = ?
                  AND e.invalid_at IS NULL
                """,
                [resolved_tenant, *chunk, resolved_tenant],
            ).fetchall()
            for src_id, tgt_id, rel in rows:
                if tgt_id in visited:
                    continue
                visited.add(tgt_id)
                parent[tgt_id] = (src_id, rel)
                if tgt_id == target_id:
                    found = True
                    break
                next_frontier.append(tgt_id)
            if found:
                break
        if found or not next_frontier:
            break
        frontier = next_frontier

    if not found:
        return None

    # Reconstruct path from target back to source
    path_ids: List[int] = []
    path_rels: List[str] = []
    cur = target_id
    while cur != source_id:
        path_ids.append(cur)
        prev, rel = parent[cur]
        path_rels.append(rel)
        cur = prev
    path_ids.append(source_id)
    path_ids.reverse()
    path_rels.reverse()

    # Bulk-fetch all entity metadata for the path to avoid N+1 queries
    entities_map = _fetch_entity_meta(conn, path_ids, resolved_tenant, include_id=True)

    # Reconstruct the alternating list
    result = []
    for i, pid in enumerate(path_ids):
        ent_meta = entities_map.get(pid)
        if not ent_meta:
            return None  # Integrity error: entity missing
        result.append(ent_meta)
        if i < len(path_rels):
            result.append({"relation": path_rels[i]})

    return result


def find_neighbors(
    conn: AnyConnection,
    entity_name: str,
    direction: str = "out",
    relation_types: Optional[List[str]] = None,
    max_depth: int = 1,
    tenant_id: str | None = None,
) -> List[Dict[str, Any]]:
    """Retrieve neighbors for a starting entity name up to a given depth.

    Args:
        conn: SQLite connection.
        entity_name: Start entity name.
        direction: "out" | "in" | "both".
        relation_types: Optional filter list of relation type strings.
        max_depth: Depth of neighborhood crawl (default 1).
        tenant_id: Tenant identity for tenant isolation.

    Returns:
        List of edges representing neighbor relationships:
        [
            {
                "source": {"name": "A", "entity_type": "concept"},
                "target": {"name": "B", "entity_type": "code"},
                "relation": "defines",
                "weight": 1.0,
                "depth": 1
            }
        ]
    """
    resolved_tenant = _resolve_tenant_id(conn, tenant_id)
    start_row = conn.execute(
        "SELECT id FROM kg_entities WHERE name = ? AND tenant_id = ?",
        (entity_name, resolved_tenant),
    ).fetchone()
    if not start_row:
        return []

    start_id = start_row[0]

    # Validate inputs
    if direction not in ("out", "in", "both"):
        direction = "out"
    if max_depth < 1:
        max_depth = 1

    # Iterative batched BFS with SQL split by direction so SQLite hits
    # idx_kg_edges_current (tenant_id, source_id) for 'out' and
    # idx_kg_edges_target (target_id) for 'in' instead of scanning all edges.
    # Partial-index invariant: filters e.invalid_at IS NULL to match kg_search.py
    # and hit idx_kg_edges_current (legacy invalid_at = '' rows are excluded here,
    # unlike traverse_graph, graph_analytics, and graph_communities).
    #
    # Ancestor-dominator tracking (`dom[u]` = nodes present on every shortest path
    # from start_id to u) replaces a blanket `prior_visited` filter:
    # - Exact per-path CTE parity holds for max_depth <= 3, including same-depth
    #   cross-edges and cross-branch edges (e.g. s->a, s->b, b->c, c->a).
    # - For max_depth >= 4, this remains a layered BFS: each node is expanded
    #   only at its shortest BFS layer (detour re-expansions are not traversed).
    dom: Dict[int, set[int]] = {start_id: set()}
    visited: set[int] = {start_id}
    seen_edges: set[int] = set()
    frontier: List[int] = [start_id]
    rows: List[tuple[Any, ...]] = []
    do_out = direction in ("out", "both")
    do_in = direction in ("in", "both")

    for depth in range(1, max_depth + 1):
        if not frontier:
            break
        expand_next = depth < max_depth
        next_frontier: set[int] = set()
        for chunk in _chunked(frontier):
            placeholders = ",".join("?" for _ in chunk)
            if do_out:
                out_rows = conn.execute(
                    f"""
                    SELECT e.id, e.source_id, e.target_id, e.relation, e.weight
                    FROM kg_edges e
                    JOIN kg_entities nxt ON nxt.id = e.target_id AND nxt.tenant_id = ?
                    WHERE e.source_id IN ({placeholders})
                      AND e.tenant_id = ?
                      AND e.invalid_at IS NULL
                    """,
                    [resolved_tenant, *chunk, resolved_tenant],
                ).fetchall()
                for edge_id, src_id, tgt_id, rel, weight in out_rows:
                    src_dom = dom[src_id]
                    if tgt_id in src_dom or tgt_id == src_id or edge_id in seen_edges:
                        continue
                    seen_edges.add(edge_id)
                    rows.append((edge_id, src_id, tgt_id, rel, weight, depth))
                    if expand_next and tgt_id not in visited:
                        next_frontier.add(tgt_id)
                        cand_dom = src_dom | {src_id}
                        if tgt_id in dom:
                            dom[tgt_id] &= cand_dom
                        else:
                            dom[tgt_id] = cand_dom
            if do_in:
                in_rows = conn.execute(
                    f"""
                    SELECT e.id, e.source_id, e.target_id, e.relation, e.weight
                    FROM kg_edges e
                    JOIN kg_entities nxt ON nxt.id = e.source_id AND nxt.tenant_id = ?
                    WHERE e.target_id IN ({placeholders})
                      AND e.tenant_id = ?
                      AND e.invalid_at IS NULL
                    """,
                    [resolved_tenant, *chunk, resolved_tenant],
                ).fetchall()
                for edge_id, src_id, tgt_id, rel, weight in in_rows:
                    tgt_dom = dom[tgt_id]
                    if src_id in tgt_dom or src_id == tgt_id or edge_id in seen_edges:
                        continue
                    seen_edges.add(edge_id)
                    rows.append((edge_id, src_id, tgt_id, rel, weight, depth))
                    if expand_next and src_id not in visited:
                        next_frontier.add(src_id)
                        cand_dom = tgt_dom | {tgt_id}
                        if src_id in dom:
                            dom[src_id] &= cand_dom
                        else:
                            dom[src_id] = cand_dom
        visited.update(next_frontier)
        frontier = list(next_frontier)

    if not rows:
        return []

    # Filter relation types if provided (best done in Python since relations list is small)
    if relation_types:
        rel_set = {r.lower() for r in relation_types}
        rows = [r for r in rows if r[3].lower() in rel_set]

    # Fetch unique entity IDs to resolve metadata in chunked queries
    entity_ids = set()
    for r in rows:
        entity_ids.add(r[1])
        entity_ids.add(r[2])

    entities_map = _fetch_entity_meta(conn, entity_ids, resolved_tenant, include_id=False)

    results = []
    for r in rows:
        edge_id, src_id, tgt_id, rel, weight, depth = r
        src_meta = entities_map.get(src_id)
        tgt_meta = entities_map.get(tgt_id)
        if src_meta and tgt_meta:
            results.append(
                {
                    "source": src_meta,
                    "target": tgt_meta,
                    "relation": rel,
                    "weight": weight,
                    "depth": depth,
                }
            )

    return results


def traverse_graph(
    conn: AnyConnection,
    start_name: str,
    edge_patterns: List[str],
    tenant_id: str | None = None,
) -> List[List[Dict[str, Any]]]:
    """Crawl the graph following a specific sequence of relation types.

    Example:
        edge_patterns = ["defines", "imports"]
        Returns all paths: StartNode -[defines]-> MidNode -[imports]-> EndNode

    Returns:
        List of paths, where each path is a list of dicts alternating between entities and relations.
    """
    if not edge_patterns:
        return []

    resolved_tenant = _resolve_tenant_id(conn, tenant_id)

    # We dynamically build the query with joins to maximize SQLite planner speed.
    # We join N edges and N entities, scoped strictly to resolved_tenant.
    num_joins = len(edge_patterns)
    select_parts = ["e0.id as id0, e0.name as name0, e0.entity_type as type0"]
    join_parts = []
    params: List[Any] = []

    for idx, rel in enumerate(edge_patterns):
        select_parts.append(f"edge{idx}.relation as rel{idx}")
        select_parts.append(f"e{idx+1}.id as id{idx+1}, e{idx+1}.name as name{idx+1}, e{idx+1}.entity_type as type{idx+1}")

        tenant_edge_join = f" AND edge{idx}.tenant_id = ?"
        tenant_ent_join = f" AND e{idx+1}.tenant_id = ?"
        if rel == "*":
            join_parts.append(
                f"JOIN kg_edges edge{idx} ON edge{idx}.source_id = e{idx}.id AND (edge{idx}.invalid_at IS NULL OR edge{idx}.invalid_at = ''){tenant_edge_join}"
            )
        else:
            join_parts.append(
                f"JOIN kg_edges edge{idx} ON edge{idx}.source_id = e{idx}.id AND edge{idx}.relation = ? AND (edge{idx}.invalid_at IS NULL OR edge{idx}.invalid_at = ''){tenant_edge_join}"
            )
            params.append(rel)
        join_parts.append(
            f"JOIN kg_entities e{idx+1} ON e{idx+1}.id = edge{idx}.target_id{tenant_ent_join}"
        )
        params.append(resolved_tenant)
        params.append(resolved_tenant)

    select_clause = ", ".join(select_parts)
    joins_clause = "\n    ".join(join_parts)

    query = f"""
    SELECT
        {select_clause}
    FROM kg_entities e0
    {joins_clause}
    WHERE e0.name = ? AND e0.tenant_id = ?
    """
    params.append(start_name)
    params.append(resolved_tenant)

    rows = conn.execute(query, params).fetchall()

    paths = []
    for row in rows:
        path = []
        # Reconstruct path from row values
        # Column structure:
        # idx 0,1,2: Entity0 (id, name, type)
        # idx 3: Rel0
        # idx 4,5,6: Entity1 (id, name, type)
        # idx 7: Rel1
        # ...
        col_idx = 0
        for i in range(num_joins + 1):
            ent = {
                "id": row[col_idx],
                "name": row[col_idx+1],
                "entity_type": row[col_idx+2],
            }
            path.append(ent)
            col_idx += 3
            if i < num_joins:
                rel_dict = {"relation": row[col_idx]}
                path.append(rel_dict)
                col_idx += 1
        paths.append(path)

    return paths


def find_cross_session_graph_walk(
    conn: AnyConnection,
    seed_entities: list[str],
    max_hops: int = 2,
    decay_factor: float = 0.7,
    limit: int = 20,
    tenant_id: str | None = None,
) -> list[dict[str, Any]]:
    """Traverse graph starting from seed entities across session boundaries up to max_hops.

    Strictly scoped to ``resolved_tenant`` (fails closed to ``'default'``).
    """
    if not seed_entities or max_hops < 1:
        return []

    clean_seeds = [s.strip() for s in seed_entities if s.strip()]
    if not clean_seeds:
        return []

    resolved_tenant = _resolve_tenant_id(conn, tenant_id)
    placeholders = ",".join("?" for _ in clean_seeds)
    seed_rows = conn.execute(
        f"SELECT id, name, entity_type FROM kg_entities "
        f"WHERE name IN ({placeholders}) AND tenant_id = ?",
        [*clean_seeds, resolved_tenant],
    ).fetchall()
    if not seed_rows:
        return []

    seed_ids = {r[0] for r in seed_rows}
    seed_id_list = list(seed_ids)
    seed_ph = ",".join("?" for _ in seed_id_list)

    # CTE recursive search for multi-hop neighbors within resolved_tenant
    query = f"""
    WITH RECURSIVE walk(current_id, visited, depth, edge_id, path_ids, path_rels, weight_prod) AS (
        SELECT
            id,
            ',' || id || ',',
            0,
            NULL,
            ',' || id || ',',
            ',',
            1.0
        FROM kg_entities
        WHERE id IN ({seed_ph}) AND tenant_id = ?

        UNION ALL

        SELECT
            CASE WHEN w.current_id = e.source_id THEN e.target_id ELSE e.source_id END,
            w.visited || (CASE WHEN w.current_id = e.source_id THEN e.target_id ELSE e.source_id END) || ',',
            w.depth + 1,
            e.id,
            w.path_ids || (CASE WHEN w.current_id = e.source_id THEN e.target_id ELSE e.source_id END) || ',',
            w.path_rels || e.relation || ',',
            w.weight_prod * COALESCE(e.weight, 1.0)
        FROM walk w
        JOIN kg_edges e ON (e.source_id = w.current_id OR e.target_id = w.current_id)
        JOIN kg_entities nxt ON nxt.id = (
            CASE WHEN w.current_id = e.source_id THEN e.target_id ELSE e.source_id END
        ) AND nxt.tenant_id = ?
        WHERE w.depth < ?
          AND e.tenant_id = ?
          AND (e.invalid_at IS NULL OR e.invalid_at = '')
          AND instr(w.visited, ',' || (CASE WHEN w.current_id = e.source_id THEN e.target_id ELSE e.source_id END) || ',') = 0
    )
    SELECT current_id, depth, path_ids, path_rels, weight_prod
    FROM walk
    WHERE depth > 0
    ORDER BY depth ASC, weight_prod DESC
    """

    rows = conn.execute(
        query,
        [*seed_id_list, resolved_tenant, resolved_tenant, max_hops, resolved_tenant],
    ).fetchall()
    if not rows:
        return []

    all_entity_ids = set()
    walk_records = []
    seen_entities = set(seed_ids)

    for r in rows:
        curr_id, depth, path_ids_str, path_rels_str, weight_prod = r
        if curr_id in seen_entities and depth > 1:
            continue
        seen_entities.add(curr_id)

        p_ids = [int(x) for x in path_ids_str.split(",") if x]
        p_rels = [x for x in path_rels_str.split(",") if x]
        all_entity_ids.update(p_ids)

        score = float(weight_prod) * (decay_factor ** depth)
        walk_records.append({
            "target_id": curr_id,
            "depth": depth,
            "path_ids": p_ids,
            "path_rels": p_rels,
            "score": round(score, 4),
        })

    all_ph = ",".join("?" for _ in all_entity_ids)
    ent_rows = conn.execute(
        f"SELECT id, name, entity_type FROM kg_entities "
        f"WHERE id IN ({all_ph}) AND tenant_id = ?",
        [*list(all_entity_ids), resolved_tenant],
    ).fetchall()
    ent_dict = {r[0]: {"id": r[0], "name": r[1], "entity_type": r[2]} for r in ent_rows}

    # Fetch active facts for target entities within resolved_tenant
    target_ids = [w["target_id"] for w in walk_records]
    target_id_set = set(target_ids)
    fact_dict: dict[int, list[dict]] = {}
    if target_ids:
        tgt_ph = ",".join("?" for _ in target_ids)
        try:
            fact_rows = conn.execute(
                f"""SELECT id, subject, predicate, object, confidence, source_memory,
                          subject_entity_id, object_entity_id
                   FROM kg_facts
                   WHERE (subject_entity_id IN ({tgt_ph}) OR object_entity_id IN ({tgt_ph}))
                     AND tenant_id = ?
                     AND (superseded_by IS NULL)
                     AND (invalid_at IS NULL OR invalid_at = '')
                   LIMIT 50""",
                [*target_ids, *target_ids, resolved_tenant],
            ).fetchall()
            for fr in fact_rows:
                f_item = {
                    "id": fr[0],
                    "subject": fr[1],
                    "predicate": fr[2],
                    "object": fr[3],
                    "confidence": fr[4],
                    "source_memory": fr[5],
                }
                sub_id = fr[6]
                obj_id = fr[7]
                if sub_id is not None and sub_id in target_id_set:
                    fact_dict.setdefault(sub_id, []).append(f_item)
                if obj_id is not None and obj_id in target_id_set and obj_id != sub_id:
                    fact_dict.setdefault(obj_id, []).append(f_item)
        except Exception:
            pass

    results = []
    for w in walk_records[:limit]:
        tgt_meta = ent_dict.get(w["target_id"])
        if not tgt_meta:
            continue

        path = []
        for i, pid in enumerate(w["path_ids"]):
            p_ent = ent_dict.get(pid)
            if p_ent:
                path.append(p_ent)
            if i < len(w["path_rels"]):
                path.append({"relation": w["path_rels"][i]})

        results.append({
            "entity": tgt_meta,
            "hop": w["depth"],
            "score": w["score"],
            "path": path,
            "connected_facts": fact_dict.get(w["target_id"], [])[:5],
        })

    return results
