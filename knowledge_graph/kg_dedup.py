#!/usr/bin/env python3
from __future__ import annotations

import logging
logger = logging.getLogger(__name__)
"""Cron wrapper: kg_dedup — auto-merge duplicate KG entities.

Merges entities with the same normalized name and type, plus fuzzy
semantic matching via embeddings.  Consolidates mentions, merges edges,
removes stale entries.

Usage:
    venv/bin/python kg_dedup.py [db_path] [--semantic] [--threshold=0.92]
"""

__all__ = [
    "dedup_entities",
    "compute_semantic_merge_candidates",
    "merge_entities",
    "main",
]
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from infra.infrastructure import resolve_active_memory_dir
from typing import TYPE_CHECKING, Callable, Any

if TYPE_CHECKING:
    from infra.db import AnyConnection


get_config: Callable[[], Any] | None = None
try:
    from config import get_config as _gc
    get_config = _gc
except Exception as e:
    logger.warning("operation failed: %s", e)


# ---------------------------------------------------------------------------
# Core merge logic (shared by exact and semantic dedup)
# ---------------------------------------------------------------------------

_IN_CHUNK_SIZE = 900


def _load_incident_edges(
    conn: AnyConnection,
    entity_ids: list[int],
) -> tuple[
    dict[int, list[Any]],
    dict[int, tuple[int | None, int | None]],
    dict[int, set[int]],
    dict[int, set[int]],
    dict[tuple[int | None, int | None, str], int],
]:
    """Load all outgoing and incoming kg_edges for *entity_ids* in bulk queries."""
    edges: dict[int, list[Any]] = {}
    orig_endpoints: dict[int, tuple[int | None, int | None]] = {}
    out_by_node: dict[int, set[int]] = {}
    in_by_node: dict[int, set[int]] = {}
    edge_key_to_id: dict[tuple[int | None, int | None, str], int] = {}

    if not entity_ids:
        return edges, orig_endpoints, out_by_node, in_by_node, edge_key_to_id

    rows_seen: dict[int, tuple[int, int | None, int | None, str]] = {}
    for start in range(0, len(entity_ids), _IN_CHUNK_SIZE):
        chunk = entity_ids[start : start + _IN_CHUNK_SIZE]
        ph = ",".join("?" for _ in chunk)
        for eid, src, tgt, rel in conn.execute(
            f"SELECT id, source_id, target_id, relation FROM kg_edges WHERE source_id IN ({ph})",
            chunk,
        ).fetchall():
            rows_seen[eid] = (eid, src, tgt, rel)
        for eid, src, tgt, rel in conn.execute(
            f"SELECT id, source_id, target_id, relation FROM kg_edges WHERE target_id IN ({ph})",
            chunk,
        ).fetchall():
            rows_seen[eid] = (eid, src, tgt, rel)

    for eid in sorted(rows_seen):
        _, src, tgt, rel = rows_seen[eid]
        edges[eid] = [src, tgt, rel]
        orig_endpoints[eid] = (src, tgt)
        if src is not None:
            out_by_node.setdefault(src, set()).add(eid)
        if tgt is not None:
            in_by_node.setdefault(tgt, set()).add(eid)
        edge_key_to_id.setdefault((src, tgt, rel), eid)

    return edges, orig_endpoints, out_by_node, in_by_node, edge_key_to_id


def _plan_pair_merge(
    keep_id: int,
    merge_id: int,
    edges: dict[int, list[Any]],
    out_by_node: dict[int, set[int]],
    in_by_node: dict[int, set[int]],
    edge_key_to_id: dict[tuple[int | None, int | None, str], int],
    deleted_eids: set[int],
    weight_bumps: dict[int, int],
) -> int:
    """Apply a single (merge_id -> keep_id) edge merge plan in memory.

    Returns the number of redirected/merged edges (matching sequential SQL behavior:
    self-loops on merge_id are dropped without incrementing the count; merge->keep
    becomes a keep->keep self-loop; colliding edges bump existing weight by +0.1).
    """
    edges_redirected = 0

    # Redirect outgoing edges (skip self-loops on merge entity)
    for eid in sorted(out_by_node.get(merge_id, ())):
        if eid in deleted_eids:
            continue
        src, tgt, rel = edges[eid]
        if src != merge_id or tgt is None or tgt == merge_id:
            continue
        old_key = (src, tgt, rel)
        new_key = (keep_id, tgt, rel)
        if edge_key_to_id.get(old_key) == eid:
            del edge_key_to_id[old_key]
        out_by_node[merge_id].discard(eid)
        existing_id = edge_key_to_id.get(new_key)
        if existing_id is not None and existing_id != eid:
            weight_bumps[existing_id] = weight_bumps.get(existing_id, 0) + 1
            deleted_eids.add(eid)
            weight_bumps.pop(eid, None)
            edges.pop(eid, None)
            if tgt in in_by_node:
                in_by_node[tgt].discard(eid)
        else:
            edges[eid][0] = keep_id
            edge_key_to_id[new_key] = eid
            out_by_node.setdefault(keep_id, set()).add(eid)
        edges_redirected += 1

    # Redirect incoming edges (skip self-loops on merge entity)
    for eid in sorted(in_by_node.get(merge_id, ())):
        if eid in deleted_eids:
            continue
        src, tgt, rel = edges[eid]
        if tgt != merge_id or src is None or src == merge_id:
            continue
        old_key = (src, tgt, rel)
        new_key = (src, keep_id, rel)
        if edge_key_to_id.get(old_key) == eid:
            del edge_key_to_id[old_key]
        in_by_node[merge_id].discard(eid)
        existing_id = edge_key_to_id.get(new_key)
        if existing_id is not None and existing_id != eid:
            weight_bumps[existing_id] = weight_bumps.get(existing_id, 0) + 1
            deleted_eids.add(eid)
            weight_bumps.pop(eid, None)
            edges.pop(eid, None)
            if src in out_by_node:
                out_by_node[src].discard(eid)
        else:
            edges[eid][1] = keep_id
            edge_key_to_id[new_key] = eid
            in_by_node.setdefault(keep_id, set()).add(eid)
        edges_redirected += 1

    # Drop any remaining self-loops / orphaned edges referencing merge_id
    remaining_ids = list(out_by_node.pop(merge_id, ())) + list(
        in_by_node.pop(merge_id, ())
    )
    for eid in remaining_ids:
        if eid in deleted_eids:
            continue
        row = edges.pop(eid, None)
        if row is not None:
            r_src, r_tgt, r_rel = row
            r_key = (r_src, r_tgt, r_rel)
            if edge_key_to_id.get(r_key) == eid:
                del edge_key_to_id[r_key]
            if r_src in out_by_node:
                out_by_node[r_src].discard(eid)
            if r_tgt in in_by_node:
                in_by_node[r_tgt].discard(eid)
        weight_bumps.pop(eid, None)
        deleted_eids.add(eid)

    return edges_redirected


def _apply_edge_plan(
    conn: AnyConnection,
    edges: dict[int, list[Any]],
    orig_endpoints: dict[int, tuple[int | None, int | None]],
    deleted_eids: set[int],
    weight_bumps: dict[int, int],
) -> None:
    """Apply planned edge deletes, endpoint redirects, and weight bumps via executemany."""
    if deleted_eids:
        conn.executemany(
            "DELETE FROM kg_edges WHERE id = ?",
            [(eid,) for eid in sorted(deleted_eids)],
        )

    redirect_rows: list[tuple[int, int, int]] = []
    for eid, (cur_src, cur_tgt, _) in edges.items():
        if (cur_src, cur_tgt) != orig_endpoints[eid]:
            redirect_rows.append((cur_src, cur_tgt, eid))
    if redirect_rows:
        conn.executemany(
            "UPDATE kg_edges SET source_id = ?, target_id = ? WHERE id = ?",
            redirect_rows,
        )

    if weight_bumps:
        bump_rows = [
            (0.1 * count, eid)
            for eid, count in weight_bumps.items()
            if count > 0 and eid not in deleted_eids
        ]
        if bump_rows:
            conn.executemany(
                "UPDATE kg_edges SET weight = weight + ? WHERE id = ?",
                bump_rows,
            )


def merge_entities(
    conn: AnyConnection,
    keep_id: int,
    merge_id: int,
    dry_run: bool = False,
) -> dict:
    """Merge *merge_id* into *keep_id*: transfer edges, sum mentions, delete stale.

    Returns {"edges_redirected": N} (always — even in dry_run for reporting).
    """
    if keep_id == merge_id:
        return {"edges_redirected": 0}

    mention_rows = conn.execute(
        "SELECT id, mentions FROM kg_entities WHERE id IN (?, ?)",
        (keep_id, merge_id),
    ).fetchall()
    mentions_by_id = {row[0]: row[1] for row in mention_rows}
    if keep_id not in mentions_by_id or merge_id not in mentions_by_id:
        return {"edges_redirected": 0}

    edges_redirected = 0
    if not dry_run:
        # Sum mentions
        total = (mentions_by_id[keep_id] or 0) + (mentions_by_id[merge_id] or 0)
        conn.execute(
            "UPDATE kg_entities SET mentions = ?, updated_at = datetime('now') WHERE id = ?",
            (total, keep_id),
        )
        # Load all outgoing and incoming edges for keep_id & merge_id in 2 bulk queries
        edges, orig_endpoints, out_by_node, in_by_node, edge_key_to_id = (
            _load_incident_edges(conn, [keep_id, merge_id])
        )
        deleted_eids: set[int] = set()
        weight_bumps: dict[int, int] = {}
        edges_redirected = _plan_pair_merge(
            keep_id,
            merge_id,
            edges,
            out_by_node,
            in_by_node,
            edge_key_to_id,
            deleted_eids,
            weight_bumps,
        )
        _apply_edge_plan(conn, edges, orig_endpoints, deleted_eids, weight_bumps)
        conn.execute("DELETE FROM kg_entities WHERE id = ?", (merge_id,))

    return {"edges_redirected": edges_redirected}


# ---------------------------------------------------------------------------
# Exact dedup (existing behavior)
# ---------------------------------------------------------------------------


def dedup_entities(conn: AnyConnection, dry_run: bool = False) -> dict:
    """Find and merge duplicate KG entities by exact name+type match.

    Strategy: group by (name, entity_type), keep the entity with
    highest mentions (tie-break: lowest id), merge mentions from all
    duplicates into it, redirect all edges to the kept entity, delete
    the stale rows.

    Returns: {"groups_found": N, "entities_merged": N, "edges_redirected": N}
    """
    tables = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kg_entities'"
    ).fetchone()
    if not tables:
        return {
            "groups_found": 0,
            "entities_merged": 0,
            "edges_redirected": 0,
            "dry_run": dry_run,
        }

    # Fetch all duplicate groups and their member rows in a single query,
    # preserving exact keep order (highest mentions, lowest id).
    dup_rows = conn.execute("""
        SELECT e.id, e.name, e.entity_type, e.mentions
        FROM kg_entities e
        JOIN (
            SELECT name, entity_type
            FROM kg_entities
            GROUP BY name, entity_type
            HAVING COUNT(*) > 1
        ) d ON e.name IS d.name AND e.entity_type IS d.entity_type
        ORDER BY e.name, e.entity_type, COALESCE(e.mentions, 0) DESC, e.id ASC
    """).fetchall()

    groups: dict[tuple[Any, Any], list[tuple[int, int]]] = {}
    for eid, name, etype, mentions in dup_rows:
        groups.setdefault((name, etype), []).append((eid, mentions or 0))

    groups_found = len(groups)
    entities_merged = 0
    edges_redirected = 0

    if not groups:
        return {
            "groups_found": 0,
            "entities_merged": 0,
            "edges_redirected": 0,
            "dry_run": dry_run,
        }

    merge_plans: list[tuple[int, list[int], int]] = []
    all_entity_ids: list[int] = []
    for rows in groups.values():
        if len(rows) < 2:
            continue
        keep_id = rows[0][0]
        delete_ids = [r[0] for r in rows[1:]]
        total_mentions = sum(r[1] for r in rows)
        merge_plans.append((keep_id, delete_ids, total_mentions))
        all_entity_ids.append(keep_id)
        all_entity_ids.extend(delete_ids)

    if dry_run:
        entities_merged = sum(len(delete_ids) for _, delete_ids, _ in merge_plans)
        return {
            "groups_found": groups_found,
            "entities_merged": entities_merged,
            "edges_redirected": 0,
            "dry_run": True,
        }

    # Wrap all group merges in a single transaction for atomicity on raw
    # connections.  Proxy connections already inside a session transaction
    # keep started_tx=False so caller transaction ownership is preserved.
    started_tx = False
    if not getattr(conn, "in_transaction", False):
        conn.execute("BEGIN IMMEDIATE")
        started_tx = True
    try:
        edges, orig_endpoints, out_by_node, in_by_node, edge_key_to_id = (
            _load_incident_edges(conn, all_entity_ids)
        )
        deleted_eids: set[int] = set()
        weight_bumps: dict[int, int] = {}
        mention_updates: list[tuple[int, int]] = []
        delete_entity_rows: list[tuple[int]] = []

        for keep_id, delete_ids, total_mentions in merge_plans:
            mention_updates.append((total_mentions, keep_id))
            for did in delete_ids:
                edges_redirected += _plan_pair_merge(
                    keep_id,
                    did,
                    edges,
                    out_by_node,
                    in_by_node,
                    edge_key_to_id,
                    deleted_eids,
                    weight_bumps,
                )
                delete_entity_rows.append((did,))
                entities_merged += 1

        if mention_updates:
            conn.executemany(
                "UPDATE kg_entities SET mentions = ?, updated_at = datetime('now') WHERE id = ?",
                mention_updates,
            )
        _apply_edge_plan(conn, edges, orig_endpoints, deleted_eids, weight_bumps)
        if delete_entity_rows:
            conn.executemany(
                "DELETE FROM kg_entities WHERE id = ?",
                delete_entity_rows,
            )
        if started_tx:
            conn.commit()
    except Exception:
        if started_tx:
            try:
                conn.rollback()
            except Exception:
                pass
        raise

    return {
        "groups_found": groups_found,
        "entities_merged": entities_merged,
        "edges_redirected": edges_redirected,
        "dry_run": dry_run,
    }


# ---------------------------------------------------------------------------
# Semantic dedup (new)
# ---------------------------------------------------------------------------


def compute_semantic_merge_candidates(
    conn: AnyConnection,
    threshold: float | None = None,
    max_pairs: int = 100,
) -> list[dict]:
    """Find entity pairs with similar names (cosine similarity > threshold).

    Uses the existing model2vec embedding model to encode entity names.
    Only compares entities within the same entity_type to avoid merging
    "Google Inc" (org) with "Google" (place).

    Args:
        conn: SQLite connection with kg_entities table.
        threshold: Cosine similarity threshold (0.0–1.0). Default from
            config ``kg_dedup_threshold`` (0.92).
        max_pairs: Maximum merge candidates to return (safety cap).

    Returns:
        List of dicts: [{"keep_id": N, "merge_id": N, "keep_name": str,
                         "merge_name": str, "similarity": float}, ...]
    """
    if max_pairs <= 0:
        return []
    if threshold is None:
        threshold = get_config().kg_dedup_threshold if get_config is not None else 0.92
    try:
        from infra._lazy_imports import get_embedding_search

        es = get_embedding_search()
        if es.model is None:
            return []
        np = es.np
        if np is None:
            return []
    except Exception as e:
        logger.warning("compute_semantic_merge_candidates failed: %s", e)
        import logging

        logging.getLogger(__name__).debug(
            "semantic dedup: embedding model unavailable: %s", e
        )
        return []

    # Fetch all entities grouped by type (include mentions to avoid N+1 lookup)
    entities = conn.execute(
        "SELECT id, name, entity_type, mentions FROM kg_entities ORDER BY entity_type, name"
    ).fetchall()
    if len(entities) < 2:
        return []

    import heapq

    # Group by entity_type
    by_type: dict[str, list[tuple[int, str, int]]] = {}
    for eid, name, etype, mentions in entities:
        by_type.setdefault(etype or "unknown", []).append((eid, name, mentions or 0))

    # Bounded min-heap storing (rounded_sim, -seq, candidate) so ties preserve
    # exact original (etype, i, j) scan order while bounding RAM to O(max_pairs).
    heap: list[tuple[float, int, dict]] = []
    seq = 0
    block_size = 256
    prefilter = threshold - 1e-6

    for etype, group in by_type.items():
        if len(group) < 2:
            continue
        ids = [g[0] for g in group]
        names = [g[1] for g in group]
        mentions_list = [g[2] for g in group]
        # Encode all names at once (batch is fast)
        vectors = es.encode(names)
        if vectors is None or len(vectors) != len(names):
            continue
        # Row-blocked upper-triangle cosine similarity (avoids O(N^2) dense matrix)
        n = len(ids)
        for i0 in range(0, n, block_size):
            i1 = min(i0 + block_size, n)
            rows_len = i1 - i0
            block_sim = np.dot(vectors[i0:i1], vectors[i0:].T)
            tri_r, tri_c = np.tril_indices(rows_len)
            block_sim[tri_r, tri_c] = -np.inf
            hit_rows, hit_cols = np.nonzero(block_sim >= prefilter)
            for r_idx, c_idx in zip(hit_rows.tolist(), hit_cols.tolist()):
                sim = float(block_sim[r_idx, c_idx])
                if sim < threshold:
                    continue
                i = i0 + r_idx
                j = i0 + c_idx
                # Keep the entity with higher mention count or lower index
                keep_idx, merge_idx = i, j
                if mentions_list[merge_idx] > mentions_list[keep_idx]:
                    keep_idx, merge_idx = j, i
                rounded_sim = round(sim, 4)
                item = (
                    rounded_sim,
                    -seq,
                    {
                        "keep_id": ids[keep_idx],
                        "merge_id": ids[merge_idx],
                        "keep_name": names[keep_idx],
                        "merge_name": names[merge_idx],
                        "entity_type": etype,
                        "similarity": rounded_sim,
                    },
                )
                seq += 1
                if len(heap) < max_pairs:
                    heapq.heappush(heap, item)
                elif (rounded_sim, -seq + 1) > (heap[0][0], heap[0][1]):
                    heapq.heapreplace(heap, item)

    heap.sort(key=lambda x: (-x[0], -x[1]))
    return [x[2] for x in heap]


def dedup_entities_semantic(
    conn: AnyConnection,
    threshold: float | None = None,
    dry_run: bool = False,
) -> dict:
    """Run semantic entity deduplication using embedding similarity.

    Calls compute_semantic_merge_candidates() then merge_entities() for
    each pair above threshold.  Returns stats dict.
    """
    if threshold is None:
        threshold = get_config().kg_dedup_threshold if get_config is not None else 0.92
    candidates = compute_semantic_merge_candidates(conn, threshold=threshold)
    if not candidates:
        return {
            "semantic_groups_found": 0,
            "semantic_entities_merged": 0,
            "semantic_edges_redirected": 0,
            "dry_run": dry_run,
        }

    entities_merged = 0
    edges_redirected = 0
    merged_ids: set[int] = set()  # Prevent double-merge

    started_tx = False
    if not dry_run and not getattr(conn, "in_transaction", False):
        conn.execute("BEGIN IMMEDIATE")
        started_tx = True
    try:
        for c in candidates:
            keep_id = c["keep_id"]
            merge_id = c["merge_id"]
            # Skip if either was already merged in this pass
            if keep_id in merged_ids or merge_id in merged_ids:
                continue
            result = merge_entities(conn, keep_id, merge_id, dry_run=dry_run)
            edges_redirected += result["edges_redirected"]
            entities_merged += 1
            merged_ids.add(merge_id)
            merged_ids.add(keep_id)  # M27: also track keep_id
        if started_tx:
            conn.commit()
    except Exception:
        if started_tx:
            try:
                conn.rollback()
            except Exception:
                pass
        raise

    return {
        "semantic_groups_found": len(candidates),
        "semantic_entities_merged": entities_merged,
        "semantic_edges_redirected": edges_redirected,
        "dry_run": dry_run,
    }


def main():
    dry_run = "--dry-run" in sys.argv
    semantic = "--semantic" in sys.argv
    default_threshold = (
        get_config().kg_dedup_threshold if get_config is not None else 0.92
    )
    threshold = default_threshold
    for arg in sys.argv[1:]:
        if arg.startswith("--threshold="):
            try:
                threshold = float(arg.split("=", 1)[1])
            except ValueError:
                pass
    env = os.environ.get("MEMORY_DB_PATH")
    db_path = (
        Path(env) if env is not None else resolve_active_memory_dir() / "memory.db"
    )
    for arg in sys.argv[1:]:
        if not arg.startswith("--"):
            db_path = Path(arg)

    if not db_path.exists():
        print(f"ERROR: no memory.db at {db_path}")
        sys.exit(1)

    from infra.db_write_queue import sqlite_write_queue
    conn = sqlite_write_queue.start_session(db_path)
    try:
        stats = dedup_entities(conn, dry_run=dry_run)
        print(
            f"KG dedup (exact): {stats['groups_found']} duplicate groups, "
            f"{stats['entities_merged']} entities merged, "
            f"{stats['edges_redirected']} edges redirected"
            f"{' (dry run)' if dry_run else ''}"
        )

        if semantic:
            sem_stats = dedup_entities_semantic(
                conn, threshold=threshold, dry_run=dry_run
            )
            print(
                f"KG dedup (semantic, threshold={threshold}): "
                f"{sem_stats['semantic_groups_found']} candidates, "
                f"{sem_stats['semantic_entities_merged']} entities merged, "
                f"{sem_stats['semantic_edges_redirected']} edges redirected"
                f"{' (dry run)' if dry_run else ''}"
            )
            stats.update(sem_stats)
    finally:
        conn.close()
    return stats


if __name__ == "__main__":
    main()
