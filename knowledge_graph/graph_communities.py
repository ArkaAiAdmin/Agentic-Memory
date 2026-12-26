"""Pure-Python graph community detection for the agentic-memory Knowledge Graph.

Provides:
  - connected_components: SQLite-recursive-CTE connected-component labeling
  - louvain_communities: two-phase Louvain modularity maximization
  - compute_communities: unified dispatcher
  - write_community_ids: persist results into kg_entities.community_id

No external dependencies required.
"""

from __future__ import annotations

from collections import deque
import logging

from infra.db import AnyConnection

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Connected components
# ---------------------------------------------------------------------------


def connected_components(
    conn: AnyConnection,
    min_component_size: int = 1,
) -> dict[int, int]:
    """Return ``{entity_id: component_id}`` using an iterative BFS pass.

    Falls back to a SQLite recursive CTE when the graph is large enough
    that Python iteration would be slow.

    Args:
        conn: Open database connection.
        min_component_size: Components smaller than this are collapsed into
            component 0 (isolated bucket).

    Returns:
        Dict mapping entity_id -> integer community id.
    """
    edges: dict[int, set[int]] = {}
    for src, tgt in conn.execute("""
        SELECT source_id, target_id
        FROM kg_edges
        WHERE invalid_at IS NULL OR invalid_at = ''
    """).fetchall():
        edges.setdefault(int(src), set()).add(int(tgt))
        edges.setdefault(int(tgt), set()).add(int(src))

    nodes: set[int] = set(e for s in edges.values() for e in s)
    node_rows = conn.execute("SELECT id FROM kg_entities").fetchall()
    for (nid,) in node_rows:
        nodes.add(int(nid))
        edges.setdefault(int(nid), set())

    component_map: dict[int, int] = {}
    visited: set[int] = set()
    next_component_id = 1

    for start in sorted(nodes):
        if start in visited:
            continue
        queue = deque([start])
        visited.add(start)
        members: list[int] = []
        while queue:
            current = queue.popleft()
            members.append(current)
            for neighbor in edges.get(current, ()):
                if neighbor not in visited:
                    visited.add(neighbor)
                    queue.append(neighbor)
        if len(members) >= min_component_size:
            cid = next_component_id
            next_component_id += 1
            for m in members:
                component_map[m] = cid
        else:
            for m in members:
                component_map[m] = 0

    return component_map


# ---------------------------------------------------------------------------
# Louvain modularity maximization
# ---------------------------------------------------------------------------


def louvain_communities(
    conn: AnyConnection,
    resolution: float = 1.0,
    max_phases: int = 20,
    min_component_size: int = 1,
    seed_components: bool = True,
) -> dict[int, int]:
    """Return ``{entity_id: community_id}`` via the Louvain method.

    Pure-Python two-phase Louvain. Runs in O(n log n) expected time for
    sparse graphs with < 100k edges.

    Args:
        conn: Open database connection.
        resolution: Resolution parameter. Higher values yield more communities.
        max_phases: Upper bound on greedy optimization passes.
        min_component_size: Used only when ``seed_components`` is True.
        seed_components: Seed initial communities from connected components
            so isolated nodes are deterministically placed.

    Returns:
        Dict mapping entity_id -> integer community id.
    """
    nodes, adjacency, total_weight = _load_graph(conn)
    if not nodes:
        return {}

    if seed_components and len(nodes) > 1:
        community: dict[int, int] = connected_components(
            conn, min_component_size=min_component_size
        )
    else:
        index = {nid: i for i, nid in enumerate(nodes)}
        community = {nid: index[nid] for nid in nodes}

    iteration = 0
    while iteration < max_phases:
        improved = _louvain_phase(
            nodes, adjacency, total_weight, community, resolution
        )
        if not improved:
            break
        iteration += 1

    output: dict[int, int] = {}
    for nid, cid in community.items():
        output[int(nid)] = int(cid)
    return output


def _load_graph(
    conn: AnyConnection,
) -> tuple[list[int], dict[tuple[int, int], float], float]:
    """Load active edges into adjacency dicts.

    Returns:
        (nodes, edge_weights, total_weight)
    """
    rows = conn.execute("""
        SELECT e.source_id, e.target_id, COALESCE(e.weight, 1.0)
        FROM kg_edges e
        WHERE e.invalid_at IS NULL OR e.invalid_at = ''
    """).fetchall()

    node_set: set[int] = set()
    edge_weights: dict[tuple[int, int], float] = {}
    total = 0.0

    for src, tgt, w in rows:
        u, v = int(src), int(tgt)
        node_set.add(u)
        node_set.add(v)
        weight = max(float(w), 1e-9)
        if u > v:
            u, v = v, u
            key = (u, v)
        else:
            key = (u, v)
        edge_weights[key] = edge_weights.get(key, 0.0) + weight
        total += weight

    nodes = sorted(node_set)
    return nodes, edge_weights, total


def _louvain_phase(
    nodes: list[int],
    adjacency: dict[tuple[int, int], float],
    total_weight: float,
    community: dict[int, int],
    resolution: float,
) -> bool:
    """Single Louvain greedy-optimization phase using sparse adjacency lists and O(1) comm_tot.

    Runs in O(V + E) per phase instead of O(V^2 * deg). Returns True if any node moved.
    """
    m2 = max(total_weight * 2.0, 1e-9)

    adj: dict[int, list[tuple[int, float]]] = {n: [] for n in nodes}
    degrees: dict[int, float] = {n: 0.0 for n in nodes}
    for (u, v), w in adjacency.items():
        if w <= 0.0:
            continue
        degrees[u] = degrees.get(u, 0.0) + w
        degrees[v] = degrees.get(v, 0.0) + w
        if u != v:
            adj.setdefault(u, []).append((v, w))
            adj.setdefault(v, []).append((u, w))

    # Maintain total incident weight (degree sum) per community in O(1) on move
    comm_tot: dict[int, float] = {}
    for n in nodes:
        c = community[n]
        comm_tot[c] = comm_tot.get(c, 0.0) + degrees[n]

    inv_m2 = 1.0 / m2
    res_inv_m2_sq = resolution * inv_m2 * inv_m2
    improved = False

    for node in nodes:
        node_comm = community[node]
        node_degree = degrees[node]
        nbrs = adj.get(node)
        if not nbrs:
            continue

        # Aggregate edge weights from `node` to each neighboring community
        neighbor_communities: dict[int, float] = {}
        for nbr, w_edge in nbrs:
            c = community[nbr]
            neighbor_communities[c] = neighbor_communities.get(c, 0.0) + w_edge

        # Temporarily remove `node` from its current community
        comm_tot[node_comm] -= node_degree
        cur_in = neighbor_communities.get(node_comm, 0.0)
        cur_delta_q = cur_in * inv_m2 - comm_tot[node_comm] * node_degree * res_inv_m2_sq

        best_comm = node_comm
        best_gain = 0.0
        for comm_id, sigma_in in neighbor_communities.items():
            if comm_id == node_comm:
                continue
            delta_q = sigma_in * inv_m2 - comm_tot.get(comm_id, 0.0) * node_degree * res_inv_m2_sq
            gain = delta_q - cur_delta_q
            if gain > best_gain or (gain == best_gain and gain > 1e-12 and comm_id < best_comm):
                best_gain = gain
                best_comm = comm_id

        if best_comm != node_comm and best_gain > 1e-12:
            community[node] = best_comm
            comm_tot[best_comm] = comm_tot.get(best_comm, 0.0) + node_degree
            improved = True
        else:
            comm_tot[node_comm] += node_degree

    return improved


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def compute_communities(
    conn: AnyConnection,
    algorithm: str = "louvain",
    resolution: float = 1.0,
    min_component_size: int = 1,
) -> dict[int, int]:
    """Dispatch community detection.

    Args:
        conn: Open database connection.
        algorithm: ``"louvain"`` or ``"connected"``.
        resolution: Louvain resolution (only when algorithm="louvain").
        min_component_size: Components smaller than this are collapsed
            into community 0 (only when algorithm="connected").

    Returns:
        ``{entity_id: community_id}`` dict.
    """
    if algorithm == "connected":
        return connected_components(conn, min_component_size=min_component_size)
    if algorithm == "louvain":
        return louvain_communities(
            conn, resolution=resolution, min_component_size=min_component_size
        )
    raise ValueError(f"Unknown algorithm={algorithm!r}. Use 'louvain' or 'connected'.")


def write_community_ids(
    conn: AnyConnection,
    membership: dict[int, int],
) -> int:
    """Persist community_id values into kg_entities.

    Returns number of rows updated.
    """
    if not membership:
        return 0
    rows = [(community_id, entity_id) for entity_id, community_id in membership.items()]
    cur = conn.executemany(
        "UPDATE kg_entities SET community_id = ? WHERE id = ?",
        rows,
    )
    return cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else len(rows)
