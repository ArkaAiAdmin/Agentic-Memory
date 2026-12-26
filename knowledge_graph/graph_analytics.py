"""Pure-Python graph analytics for the agentic-memory Knowledge Graph.

Provides PageRank, Betweenness centrality calculation, and DB updates.
"""

from __future__ import annotations

import collections
import logging
import random
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from infra.db import AnyConnection


logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# PageRank
# ---------------------------------------------------------------------------


def compute_pagerank(
    conn: AnyConnection,
    damping: float = 0.85,
    max_iters: int = 100,
    tol: float = 1e-6,
) -> dict[int, float]:
    """Compute PageRank scores for all active entities in the Knowledge Graph.

    Returns:
        Dict of {entity_id: pagerank_score}.
    """
    # 1. Fetch all entity IDs
    nodes = [r[0] for r in conn.execute("SELECT id FROM kg_entities ORDER BY id").fetchall()]
    N = len(nodes)
    if N == 0:
        return {}

    # Initialize pagerank scores
    pr = {node_id: 1.0 / N for node_id in nodes}

    # 2. Fetch active edges and compute out-degrees
    edges = conn.execute(
        "SELECT source_id, target_id, weight FROM kg_edges WHERE invalid_at IS NULL OR invalid_at = ''"
    ).fetchall()

    adj: dict[int, list[int]] = {nid: [] for nid in nodes}
    out_degree: dict[int, float] = {nid: 0.0 for nid in nodes}

    for src, tgt, w in edges:
        # Filter nodes that might have been deleted but have stale edges
        if src in adj and tgt in adj:
            adj[src].append(tgt)
            try:
                w_f = float(w)
            except (TypeError, ValueError):
                w_f = 1.0
            out_degree[src] += w_f

    dangling_nodes = [nid for nid in nodes if out_degree[nid] == 0.0]

    # 3. Power iteration
    for i in range(max_iters):
        next_pr = {nid: 0.0 for nid in nodes}

        # Distribute dangling node ranks
        dangling_sum = sum(pr[dn] for dn in dangling_nodes)
        dangling_share = dangling_sum / N

        for nid in nodes:
            next_pr[nid] += dangling_share

        # Distribute ranks along edges
        for src, targets in adj.items():
            if out_degree[src] > 0:
                share = pr[src] / out_degree[src]
                for tgt in targets:
                    next_pr[tgt] += share

        # Apply damping factor and calculate L1 difference
        diff = 0.0
        base_share = (1.0 - damping) / N
        for nid in nodes:
            next_pr[nid] = base_share + damping * next_pr[nid]
            diff += abs(next_pr[nid] - pr[nid])

        pr = next_pr

        if diff < tol:
            logger.debug("PageRank converged in %d iterations (diff=%f)", i + 1, diff)
            break

    return pr


def update_graph_analytics(conn: AnyConnection) -> dict[str, Any]:
    """Compute PageRank scores and update the centrality column in kg_entities.

    Returns:
        Dict with status statistics.
    """
    try:
        pr = compute_pagerank(conn)
        rows = [(round(score, 12), entity_id) for entity_id, score in pr.items()]
        if rows:
            conn.executemany(
                "UPDATE kg_entities SET centrality = ?, updated_at = datetime('now') WHERE id = ?",
                rows,
            )
        return {"entities_updated": len(rows)}
    except Exception as e:
        logger.exception("Failed to update graph centrality: %s", e)
        return {"entities_updated": 0, "error": str(e)}


# ---------------------------------------------------------------------------
# Betweenness centrality — Brandes algorithm
# ---------------------------------------------------------------------------


def compute_betweenness(
    conn: AnyConnection,
    normalized: bool = True,
    max_pivots: int | None = 200,
    pivot_threshold: int = 500,
    seed: int = 42,
) -> dict[int, float]:
    """Compute betweenness centrality for all active KG entities (Brandes algorithm).

    Uses integer-indexed lists instead of per-source dicts for ~5x faster exact
    Brandes. For graphs larger than ``pivot_threshold`` nodes (when ``max_pivots``
    is set and smaller than ``N``), uses deterministic Brandes & Pich k-pivot
    sampling scaled by ``N / k``. Pass ``max_pivots=None`` for exact results at
    any graph size.

    Treats the KG as an undirected graph.

    Args:
        conn: Open database connection.
        normalized: If True, normalize scores by (N-1)*(N-2) for undirected
            graphs so the maximum possible score is 1.0 (sampled estimates are
            clamped to 1.0).
        max_pivots: Maximum number of BFS pivot sources when ``N > pivot_threshold``.
            ``None`` disables sampling and runs exact Brandes.
        pivot_threshold: Node count above which k-pivot sampling activates.
        seed: Deterministic RNG seed for pivot selection.

    Returns:
        Dict of {entity_id: betweenness_score}.
    """
    nodes = [r[0] for r in conn.execute("SELECT id FROM kg_entities ORDER BY id").fetchall()]
    N = len(nodes)
    if N == 0:
        return {}

    idx_of: dict[int, int] = {nid: i for i, nid in enumerate(nodes)}
    adj_sets: list[set[int]] = [set() for _ in range(N)]

    edges = conn.execute(
        "SELECT source_id, target_id FROM kg_edges WHERE invalid_at IS NULL OR invalid_at = ''"
    ).fetchall()

    for src, tgt in edges:
        si = idx_of.get(src)
        ti = idx_of.get(tgt)
        if si is not None and ti is not None:
            adj_sets[si].add(ti)
            adj_sets[ti].add(si)

    adj: list[list[int]] = [list(s) for s in adj_sets]
    del adj_sets

    use_sampling = max_pivots is not None and N > pivot_threshold and max_pivots < N
    if use_sampling:
        k = max(1, int(max_pivots))
        pivots = random.Random(seed).sample(range(N), k)
        scale = N / k
    else:
        pivots = list(range(N))
        scale = 1.0

    betweenness = [0.0] * N
    P: list[list[int]] = [[] for _ in range(N)]
    sigma = [0.0] * N
    delta = [0.0] * N
    dist = [-1] * N
    Q: collections.deque[int] = collections.deque()

    for s in pivots:
        S: list[int] = []
        sigma[s] = 1.0
        dist[s] = 0
        Q.append(s)

        while Q:
            v = Q.popleft()
            S.append(v)
            dv_next = dist[v] + 1
            sigma_v = sigma[v]
            for w_v in adj[v]:
                if dist[w_v] < 0:
                    Q.append(w_v)
                    dist[w_v] = dv_next
                if dist[w_v] == dv_next:
                    sigma[w_v] += sigma_v
                    P[w_v].append(v)

        for idx in range(len(S) - 1, -1, -1):
            w = S[idx]
            coeff = (1.0 + delta[w]) / sigma[w]
            for v in P[w]:
                delta[v] += sigma[v] * coeff
            if w != s:
                betweenness[w] += delta[w]
            # Reset touched entries in O(|S|) to avoid reallocating O(N) lists per pivot
            P[w].clear()
            sigma[w] = 0.0
            delta[w] = 0.0
            dist[w] = -1

    if scale != 1.0:
        for i in range(N):
            betweenness[i] *= scale

    if normalized and N > 2:
        divisor = float(max((N - 1) * (N - 2), 1))
        for i in range(N):
            score = betweenness[i] / divisor
            betweenness[i] = min(score, 1.0) if use_sampling else score

    return {nodes[i]: betweenness[i] for i in range(N)}


def update_betweenness(conn: AnyConnection, normalized: bool = True) -> dict[str, Any]:
    """Compute betweenness centrality and persist to kg_entities.betweenness.

    Returns:
        Dict with status statistics.
    """
    try:
        bw = compute_betweenness(conn, normalized=normalized)
        rows = [(round(score, 12), entity_id) for entity_id, score in bw.items()]
        if rows:
            conn.executemany(
                "UPDATE kg_entities SET betweenness = ?, updated_at = datetime('now') WHERE id = ?",
                rows,
            )
        return {"entities_updated": len(rows)}
    except Exception as e:
        logger.exception("Failed to update betweenness centrality: %s", e)
        return {"entities_updated": 0, "error": str(e)}


# ---------------------------------------------------------------------------
# Back-compat re-exports so prior importers keep working
# ---------------------------------------------------------------------------

__all__ = [
    "compute_pagerank",
    "update_graph_analytics",
    "compute_betweenness",
    "update_betweenness",
]
