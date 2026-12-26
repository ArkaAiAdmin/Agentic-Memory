"""Pure-Python graph analytics for the agentic-memory Knowledge Graph.

Provides PageRank, Betweenness centrality calculation, and DB updates.
"""

from __future__ import annotations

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

    Packs nodes to dense ``0..N-1`` indices and runs vectorized power iteration
    with NumPy when available, falling back to a pure-Python loop if NumPy is
    not installed. Preserves exact damping, dangling-node redistribution, and
    out-degree weighting semantics.

    Returns:
        Dict of {entity_id: pagerank_score}.
    """
    # 1. Fetch all entity IDs
    nodes = [r[0] for r in conn.execute("SELECT id FROM kg_entities ORDER BY id").fetchall()]
    N = len(nodes)
    if N == 0:
        return {}

    # 2. Fetch active edges
    edges = conn.execute(
        "SELECT source_id, target_id, weight FROM kg_edges WHERE invalid_at IS NULL OR invalid_at = ''"
    ).fetchall()

    try:
        import numpy as np
    except ImportError:
        np = None  # type: ignore[assignment]

    if np is not None:
        idx_of: dict[int, int] = {nid: i for i, nid in enumerate(nodes)}
        src_list: list[int] = []
        tgt_list: list[int] = []
        out_deg_list = [0.0] * N

        for src, tgt, w in edges:
            si = idx_of.get(src)
            ti = idx_of.get(tgt)
            if si is not None and ti is not None:
                src_list.append(si)
                tgt_list.append(ti)
                try:
                    w_f = float(w)
                except (TypeError, ValueError):
                    w_f = 1.0
                out_deg_list[si] += w_f

        out_degree = np.asarray(out_deg_list, dtype=np.float64)
        dangling_idx = np.flatnonzero(out_degree == 0.0)

        if src_list:
            src_all = np.asarray(src_list, dtype=np.intp)
            tgt_all = np.asarray(tgt_list, dtype=np.intp)
            valid_mask = out_degree[src_all] > 0.0
            if valid_mask.all():
                src_arr = src_all
                tgt_arr = tgt_all
            else:
                src_arr = src_all[valid_mask]
                tgt_arr = tgt_all[valid_mask]
            inv_out_arr = 1.0 / out_degree[src_arr]
        else:
            src_arr = np.empty(0, dtype=np.intp)
            tgt_arr = np.empty(0, dtype=np.intp)
            inv_out_arr = np.empty(0, dtype=np.float64)

        has_edges = src_arr.size > 0
        has_dangling = dangling_idx.size > 0
        pr = np.full(N, 1.0 / N, dtype=np.float64)
        base_share = (1.0 - damping) / N

        for i in range(max_iters):
            dangling_share = float(pr[dangling_idx].sum()) / N if has_dangling else 0.0
            if has_edges:
                rank_flow = np.bincount(
                    tgt_arr, weights=pr[src_arr] * inv_out_arr, minlength=N
                )
                next_pr = base_share + damping * (rank_flow + dangling_share)
            else:
                next_pr = np.full(N, base_share + damping * dangling_share, dtype=np.float64)

            diff = float(np.abs(next_pr - pr).sum())
            pr = next_pr

            if diff < tol:
                logger.debug("PageRank converged in %d iterations (diff=%f)", i + 1, diff)
                break

        return dict(zip(nodes, pr.tolist()))

    # Pure-Python fallback when NumPy is unavailable
    pr_dict = {node_id: 1.0 / N for node_id in nodes}
    adj: dict[int, list[int]] = {nid: [] for nid in nodes}
    out_degree_dict: dict[int, float] = {nid: 0.0 for nid in nodes}

    for src, tgt, w in edges:
        if src in adj and tgt in adj:
            adj[src].append(tgt)
            try:
                w_f = float(w)
            except (TypeError, ValueError):
                w_f = 1.0
            out_degree_dict[src] += w_f

    dangling_nodes = [nid for nid in nodes if out_degree_dict[nid] == 0.0]

    for i in range(max_iters):
        next_pr_dict = {nid: 0.0 for nid in nodes}
        dangling_share = sum(pr_dict[dn] for dn in dangling_nodes) / N
        for nid in nodes:
            next_pr_dict[nid] += dangling_share
        for src, targets in adj.items():
            if out_degree_dict[src] > 0:
                share = pr_dict[src] / out_degree_dict[src]
                for tgt in targets:
                    next_pr_dict[tgt] += share

        diff = 0.0
        base_share = (1.0 - damping) / N
        for nid in nodes:
            next_pr_dict[nid] = base_share + damping * next_pr_dict[nid]
            diff += abs(next_pr_dict[nid] - pr_dict[nid])

        pr_dict = next_pr_dict

        if diff < tol:
            logger.debug("PageRank converged in %d iterations (diff=%f)", i + 1, diff)
            break

    return pr_dict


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
        if si is not None and ti is not None and si != ti:
            adj_sets[si].add(ti)
            adj_sets[ti].add(si)

    adj: list[list[int]] = [list(s) for s in adj_sets]
    del adj_sets

    use_sampling = max_pivots is not None and N > pivot_threshold and max_pivots < N
    if use_sampling and max_pivots is not None:
        k = max(1, int(max_pivots))
        pivots = random.Random(seed).sample(range(N), k)
        scale = N / k
    else:
        pivots = list(range(N))
        scale = 1.0

    betweenness = [0.0] * N
    sigma = [0.0] * N
    delta = [0.0] * N
    dist = [-1] * N
    P: list[list[int]] = [[] for _ in range(N)]
    # Level-synchronous BFS over dense 0..N-1 adjacency avoids deque overhead
    # while keeping predecessor lists P[w] so the backward pass iterates only
    # shortest-path DAG edges O(|E_dag|) instead of scanning all adj[w] O(2|E|).
    for s in pivots:
        sigma[s] = 1.0
        dist[s] = 0
        frontier = [s]
        levels: list[list[int]] = []
        d = 0

        while frontier:
            levels.append(frontier)
            d += 1
            nxt: list[int] = []
            nxt_append = nxt.append
            for v in frontier:
                sv = sigma[v]
                for w_v in adj[v]:
                    dw = dist[w_v]
                    if dw < 0:
                        dist[w_v] = d
                        sigma[w_v] = sv
                        P[w_v].append(v)
                        nxt_append(w_v)
                    elif dw == d:
                        sigma[w_v] += sv
                        P[w_v].append(v)
            frontier = nxt

        # Walk levels strictly bottom-up, stopping at level 1 so s (level 0)
        # is never added to betweenness.
        for level_idx in range(len(levels) - 1, 0, -1):
            for w in levels[level_idx]:
                coeff = (1.0 + delta[w]) / sigma[w]
                pw = P[w]
                for v in pw:
                    delta[v] += sigma[v] * coeff
                pw.clear()
                betweenness[w] += delta[w]
                sigma[w] = 0.0
                delta[w] = 0.0
                dist[w] = -1
        sigma[s] = 0.0
        delta[s] = 0.0
        dist[s] = -1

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
