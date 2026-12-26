from __future__ import annotations

import logging

import re
import sqlite3
import sys
import time

from .kg_extract import (
    _content_hash,
    _extraction_cache_get,
    _extraction_cache_put,
    _is_file_path_entity,
    _MARKDOWN_STOPWORDS,
    extract_entities,
)
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from infra.db import AnyConnection

logger = logging.getLogger(__name__)


from infra.tenant_query import resolve_tenant_id as _resolve_tenant_id


def _get_edge_weight_params() -> tuple[float, float]:
    try:
        from infra._lazy_imports import get_config

        c = get_config()
        return (c.kg_edge_weight_increment, c.kg_edge_weight_cap)
    except Exception as e:
        logger.warning("_get_edge_weight_params failed: %s", e)
        return (0.1, 10.0)


def _jaccard_similarity(s1: str, s2: str) -> float:
    """Compute character bigram Jaccard similarity between two strings."""
    import re
    norm1 = re.sub(r"[^\w\s]", "", s1.lower().strip())
    norm2 = re.sub(r"[^\w\s]", "", s2.lower().strip())
    
    def get_ngrams(s: str, n: int = 2) -> set[str]:
        return set(s[i:i+n] for i in range(len(s)-n+1))
    
    g1, g2 = get_ngrams(norm1), get_ngrams(norm2)
    if not g1 or not g2:
        return 1.0 if norm1 == norm2 else 0.0
    return len(g1.intersection(g2)) / len(g1.union(g2))


def _upsert_entity(
    conn: AnyConnection, name: str, entity_type: str, now: float,
    description: str = "",
    tenant_id: str = "default",
) -> int:
    """Insert or update an entity. Returns the entity ID.
    
    Resolves entities using fingerprint, exact match, exact alias match,
    or fuzzy Jaccard similarity (in that order).
    Stores a content-keyed fingerprint to bridge the UNIQUE(fingerprint)
    constraint that migration 041 established on ``kg_entities``.
    """
    normalized = name.lower().strip()
    entity_type_norm = entity_type.lower().strip()
    
    # Fingerprint key: (name, entity_type, description) — same canonicalisation
    # as knowledge_graph.kg_crdt._compute_fingerprint.
    from knowledge_graph.kg_crdt import _compute_fingerprint as _cfp
    _fp = _cfp(name, entity_type, description)
    
    # 0. Fast path: fingerprint already matches an existing row.
    row = conn.execute(
        "SELECT id FROM kg_entities WHERE fingerprint = ? AND tenant_id = ?",
        (_fp, tenant_id),
    ).fetchone()
    if row:
        entity_id = row[0]
        if entity_id is None:
            raise RuntimeError(f"NULL entity id for {normalized!r}")
        conn.execute(
            "UPDATE kg_entities SET mentions = mentions + 1, updated_at = datetime('now') "
            "WHERE id = ? AND tenant_id = ?",
            (entity_id, tenant_id),
        )
        return int(entity_id)
    
    # 1. Exact match on name (case-insensitive on entity_type for backward
    #    compatibility with pre-normalization rows).
    row = conn.execute(
        "SELECT id FROM kg_entities WHERE LOWER(name) = ? AND LOWER(entity_type) = ? AND tenant_id = ?",
        (normalized, entity_type_norm, tenant_id),
    ).fetchone()
    
    # 2. Exact match on alias
    if not row:
        row = conn.execute(
            "SELECT entity_id FROM kg_entity_aliases a "
            "JOIN kg_entities e ON a.entity_id = e.id "
            "WHERE a.alias = ? AND LOWER(e.entity_type) = ? AND e.tenant_id = ?",
            (normalized, entity_type_norm, tenant_id),
        ).fetchone()
        
    # 3. Fuzzy match on existing entities or aliases
    if not row:
        best_match_id = None
        best_similarity = 0.0
        
        # Check existing entity names
        candidates = conn.execute(
            "SELECT id, name FROM kg_entities WHERE LOWER(entity_type) = ? AND tenant_id = ? ORDER BY mentions DESC LIMIT 500",
            (entity_type_norm, tenant_id)
        ).fetchall()
        for cid, cname in candidates:
            sim = _jaccard_similarity(normalized, cname.lower())
            if sim > best_similarity:
                best_similarity = sim
                best_match_id = cid
                
        # Check existing aliases
        if best_similarity < 0.85:
            alias_candidates = conn.execute(
                "SELECT a.entity_id, a.alias "
                "FROM kg_entity_aliases a JOIN kg_entities e ON a.entity_id = e.id "
                "WHERE LOWER(e.entity_type) = ? AND e.tenant_id = ? "
                "ORDER BY e.mentions DESC LIMIT 500",
                (entity_type_norm, tenant_id)
            ).fetchall()
            for cid, calias in alias_candidates:
                sim = _jaccard_similarity(normalized, calias.lower())
                if sim > best_similarity:
                    best_similarity = sim
                    best_match_id = cid
                    
        if best_similarity >= 0.85:
            # Found a fuzzy match, link it by adding an alias
            try:
                conn.execute(
                    "INSERT OR IGNORE INTO kg_entity_aliases (entity_id, alias) VALUES (?, ?)",
                    (best_match_id, normalized)
                )
            except Exception as e:
                logger.warning("_upsert_entity failed: %s", e)
            row = (best_match_id,)

    if row:
        entity_id = row[0]
        if entity_id is None:
            raise RuntimeError(f"NULL entity id for {normalized!r}")
        # Backfill fingerprint if the existing row lacks one (pre-migration-041 rows)
        conn.execute(
            "UPDATE kg_entities SET mentions = mentions + 1, updated_at = datetime('now'), "
            "fingerprint = COALESCE(fingerprint, ?) WHERE id = ? AND tenant_id = ?",
            (_fp, entity_id, tenant_id),
        )
        return int(entity_id)
    else:
        try:
            cur = conn.execute(
                "INSERT INTO kg_entities (name, entity_type, fingerprint, created_at, updated_at, tenant_id) "
                "VALUES (?, ?, ?, datetime('now'), datetime('now'), ?)",
                (normalized, entity_type, _fp, tenant_id),
            )
            if cur.lastrowid is None or cur.lastrowid == 0:
                raise RuntimeError(f"Failed to upsert entity: {name}")
            return cur.lastrowid
        except sqlite3.IntegrityError:
            # Race condition: another thread inserted between our SELECT and INSERT
            row = conn.execute(
                "SELECT id FROM kg_entities WHERE LOWER(name) = ? AND LOWER(entity_type) = ? AND tenant_id = ?",
                (normalized, entity_type_norm, tenant_id),
            ).fetchone()
            if row:
                raw_id = row[0]
                if raw_id is None:
                    raise RuntimeError(f"NULL entity id for {normalized!r}")
                conn.execute(
                    "UPDATE kg_entities SET mentions = mentions + 1, updated_at = datetime('now'), "
                    "fingerprint = COALESCE(fingerprint, ?) WHERE id = ? AND tenant_id = ?",
                    (_fp, raw_id, tenant_id),
                )
                return int(raw_id)
            raise


_ENTITY_BATCH_CHUNK = 499
_EDGE_PAIR_CHUNK = 240


def _upsert_entities_batch(
    conn: AnyConnection,
    entities: list[tuple[str, str]],
    now: float,
    tenant_id: str = "default",
) -> dict[str, int]:
    """Batch upsert entities via chunked SELECTs (<=500 params) and executemany.

    Preserves fingerprint, exact name, exact alias, and fuzzy Jaccard matching
    semantics from :func:`_upsert_entity` while cutting ProxyConnection round-trips.
    Returns mapping ``{normalized_name: entity_id}``.
    """
    if not entities:
        return {}

    from knowledge_graph.kg_crdt import _compute_fingerprint as _cfp

    # Aggregate duplicates preserving first-seen order and original entity_type casing.
    entries: dict[tuple[str, str], tuple[str, str, str, str, int]] = {}
    for name, entity_type in entities:
        normalized = name.lower().strip()
        entity_type_norm = entity_type.lower().strip()
        key = (normalized, entity_type_norm)
        prev = entries.get(key)
        if prev is None:
            entries[key] = (normalized, entity_type_norm, entity_type, _cfp(name, entity_type, ""), 1)
        else:
            entries[key] = (prev[0], prev[1], prev[2], prev[3], prev[4] + 1)

    resolved_ids: dict[tuple[str, str], int] = {}
    fp_updates: list[tuple[int, int, str]] = []
    backfill_updates: list[tuple[int, str, int, str]] = []

    # 0. Fast path: batch fingerprint lookup (<=499 + tenant_id <= 500 params).
    fp_to_keys: dict[str, list[tuple[str, str]]] = {}
    for key, (_, _, _, fp, _) in entries.items():
        fp_to_keys.setdefault(fp, []).append(key)
    all_fps = list(fp_to_keys.keys())
    for i in range(0, len(all_fps), _ENTITY_BATCH_CHUNK):
        chunk = all_fps[i : i + _ENTITY_BATCH_CHUNK]
        ph = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"SELECT fingerprint, id FROM kg_entities WHERE fingerprint IN ({ph}) AND tenant_id = ?",
            [*chunk, tenant_id],
        ).fetchall()
        for fp, eid in rows:
            if eid is None:
                continue
            eid_int = int(eid)
            for key in fp_to_keys.get(fp, ()):
                resolved_ids[key] = eid_int
                fp_updates.append((entries[key][4], eid_int, tenant_id))

    missing = [k for k in entries if k not in resolved_ids]

    # 1. Exact match on LOWER(name) and LOWER(entity_type).
    if missing:
        unique_names = list(dict.fromkeys(entries[k][0] for k in missing))
        name_type_to_id: dict[tuple[str, str], int] = {}
        for i in range(0, len(unique_names), _ENTITY_BATCH_CHUNK):
            chunk = unique_names[i : i + _ENTITY_BATCH_CHUNK]
            ph = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"SELECT LOWER(name), LOWER(entity_type), id FROM kg_entities "
                f"WHERE LOWER(name) IN ({ph}) AND tenant_id = ?",
                [*chunk, tenant_id],
            ).fetchall()
            for r_name, r_type, eid in rows:
                if eid is not None:
                    name_type_to_id[(r_name, r_type)] = int(eid)
        still_missing: list[tuple[str, str]] = []
        for key in missing:
            eid = name_type_to_id.get(key)
            if eid is not None:
                resolved_ids[key] = eid
                _, _, _, fp, count = entries[key]
                backfill_updates.append((count, fp, eid, tenant_id))
            else:
                still_missing.append(key)
        missing = still_missing

    # 2. Exact match on alias.
    if missing:
        unique_names = list(dict.fromkeys(entries[k][0] for k in missing))
        alias_type_to_id: dict[tuple[str, str], int] = {}
        for i in range(0, len(unique_names), _ENTITY_BATCH_CHUNK):
            chunk = unique_names[i : i + _ENTITY_BATCH_CHUNK]
            ph = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"SELECT a.alias, LOWER(e.entity_type), a.entity_id "
                f"FROM kg_entity_aliases a JOIN kg_entities e ON a.entity_id = e.id "
                f"WHERE a.alias IN ({ph}) AND e.tenant_id = ?",
                [*chunk, tenant_id],
            ).fetchall()
            for r_alias, r_type, eid in rows:
                if eid is not None:
                    alias_type_to_id[(r_alias, r_type)] = int(eid)
        still_missing = []
        for key in missing:
            eid = alias_type_to_id.get(key)
            if eid is not None:
                resolved_ids[key] = eid
                _, _, _, fp, count = entries[key]
                backfill_updates.append((count, fp, eid, tenant_id))
            else:
                still_missing.append(key)
        missing = still_missing

    # 3. Fuzzy Jaccard match (candidate lists cached per entity_type_norm)
    # plus intra-batch fingerprint & fuzzy deduplication against already-queued items.
    insert_groups: dict[str, list[tuple[str, str]]] = {}
    pending_queued_aliases: list[tuple[tuple[str, str], str]] = []
    if missing:
        name_cand_cache: dict[str, list[tuple[int, str]]] = {}
        alias_cand_cache: dict[str, list[tuple[int, str]]] = {}
        queued_by_type: dict[str, list[tuple[tuple[str, str], str]]] = {}
        queued_fp_canon: dict[str, tuple[str, str]] = {}
        new_aliases: list[tuple[int, str]] = []
        for key in missing:
            normalized, entity_type_norm, _, fp, count = entries[key]
            # Intra-batch fingerprint collision (e.g., collapsed whitespace or NFKC).
            if fp in queued_fp_canon:
                insert_groups[fp].append(key)
                continue
            if entity_type_norm not in name_cand_cache:
                name_cand_cache[entity_type_norm] = conn.execute(
                    "SELECT id, name FROM kg_entities WHERE LOWER(entity_type) = ? "
                    "AND tenant_id = ? ORDER BY mentions DESC LIMIT 500",
                    (entity_type_norm, tenant_id),
                ).fetchall()
            best_match_id = None
            best_similarity = 0.0
            for cid, cname in name_cand_cache[entity_type_norm]:
                sim = _jaccard_similarity(normalized, cname.lower())
                if sim > best_similarity:
                    best_similarity = sim
                    best_match_id = cid
            if best_similarity < 0.85:
                if entity_type_norm not in alias_cand_cache:
                    alias_cand_cache[entity_type_norm] = conn.execute(
                        "SELECT a.entity_id, a.alias "
                        "FROM kg_entity_aliases a JOIN kg_entities e ON a.entity_id = e.id "
                        "WHERE LOWER(e.entity_type) = ? AND e.tenant_id = ? "
                        "ORDER BY e.mentions DESC LIMIT 500",
                        (entity_type_norm, tenant_id),
                    ).fetchall()
                for cid, calias in alias_cand_cache[entity_type_norm]:
                    sim = _jaccard_similarity(normalized, calias.lower())
                    if sim > best_similarity:
                        best_similarity = sim
                        best_match_id = cid
            if best_similarity >= 0.85 and best_match_id is not None:
                eid_int = int(best_match_id)
                new_aliases.append((eid_int, normalized))
                resolved_ids[key] = eid_int
                backfill_updates.append((count, fp, eid_int, tenant_id))
                continue
            # Match against earlier canonical items queued in this same batch.
            best_queued_key: tuple[str, str] | None = None
            best_queued_sim = 0.0
            for qkey, qnorm in queued_by_type.get(entity_type_norm, ()):
                sim = _jaccard_similarity(normalized, qnorm)
                if sim > best_queued_sim:
                    best_queued_sim = sim
                    best_queued_key = qkey
            if best_queued_sim >= 0.85 and best_queued_key is not None:
                canon_fp = entries[best_queued_key][3]
                insert_groups[canon_fp].append(key)
                if normalized != entries[best_queued_key][0]:
                    pending_queued_aliases.append((best_queued_key, normalized))
            else:
                queued_fp_canon[fp] = key
                insert_groups[fp] = [key]
                queued_by_type.setdefault(entity_type_norm, []).append((key, normalized))
        if new_aliases:
            try:
                conn.executemany(
                    "INSERT OR IGNORE INTO kg_entity_aliases (entity_id, alias) VALUES (?, ?)",
                    new_aliases,
                )
            except Exception as e:
                logger.warning("_upsert_entities_batch alias insert failed: %s", e)

    # Batch INSERT brand-new entities (one row per unique canonical fingerprint).
    if insert_groups:
        unique_fps = list(insert_groups.keys())
        insert_rows = [
            (entries[insert_groups[fp][0]][0], entries[insert_groups[fp][0]][2], fp, tenant_id)
            for fp in unique_fps
        ]
        use_sp = False
        try:
            conn.execute("SAVEPOINT kg_batch_ins")
            use_sp = True
        except sqlite3.OperationalError:
            use_sp = False
        try:
            ins_cur = conn.executemany(
                "INSERT OR IGNORE INTO kg_entities "
                "(name, entity_type, fingerprint, created_at, updated_at, tenant_id) "
                "VALUES (?, ?, ?, datetime('now'), datetime('now'), ?)",
                insert_rows,
            )
            rowcount = getattr(ins_cur, "rowcount", -1)
            all_inserted = rowcount == len(insert_rows)
            all_ignored = rowcount == 0
            per_row_inserted: dict[str, bool] = {}
            if use_sp and not all_inserted and not all_ignored:
                conn.execute("ROLLBACK TO SAVEPOINT kg_batch_ins")
                for row, fp in zip(insert_rows, unique_fps):
                    rc = conn.execute(
                        "INSERT OR IGNORE INTO kg_entities "
                        "(name, entity_type, fingerprint, created_at, updated_at, tenant_id) "
                        "VALUES (?, ?, ?, datetime('now'), datetime('now'), ?)",
                        row,
                    )
                    per_row_inserted[fp] = getattr(rc, "rowcount", 0) > 0
                conn.execute("RELEASE SAVEPOINT kg_batch_ins")
            elif use_sp:
                conn.execute("RELEASE SAVEPOINT kg_batch_ins")
        except Exception:
            if use_sp:
                try:
                    conn.execute("ROLLBACK TO SAVEPOINT kg_batch_ins")
                    conn.execute("RELEASE SAVEPOINT kg_batch_ins")
                except Exception:
                    pass
            raise

        fp_id_map: dict[str, int] = {}
        for i in range(0, len(unique_fps), _ENTITY_BATCH_CHUNK):
            chunk = unique_fps[i : i + _ENTITY_BATCH_CHUNK]
            ph = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"SELECT fingerprint, id FROM kg_entities WHERE fingerprint IN ({ph}) AND tenant_id = ?",
                [*chunk, tenant_id],
            ).fetchall()
            for fp, eid in rows:
                if eid is not None:
                    fp_id_map[fp] = int(eid)

        resolved_fps = [fp for fp in unique_fps if fp in fp_id_map]
        unresolved_count = len(unique_fps) - len(resolved_fps)
        fallback_all_ignored = False
        if (
            not use_sp
            and not all_inserted
            and not all_ignored
            and isinstance(rowcount, int)
            and rowcount >= 0
            and resolved_fps
        ):
            r_ignored = len(insert_rows) - rowcount - unresolved_count
            if r_ignored >= len(resolved_fps):
                fallback_all_ignored = True
            elif r_ignored > 0:
                logger.debug(
                    "_upsert_entities_batch: %d/%d rows ignored without savepoint",
                    r_ignored,
                    len(resolved_fps),
                )

        extra_mentions: list[tuple[int, int, str]] = []
        unresolved_after_insert: list[tuple[str, list[tuple[str, str]], int]] = []
        for fp in unique_fps:
            group_keys = insert_groups[fp]
            total_count = sum(entries[k][4] for k in group_keys)
            eid_opt = fp_id_map.get(fp)
            if eid_opt is not None:
                for k in group_keys:
                    resolved_ids[k] = eid_opt
                if fp in per_row_inserted:
                    was_inserted = per_row_inserted[fp]
                elif all_inserted:
                    was_inserted = True
                elif all_ignored or fallback_all_ignored:
                    was_inserted = False
                else:
                    was_inserted = True
                extra = total_count - 1 if was_inserted else total_count
                if extra > 0:
                    extra_mentions.append((extra, eid_opt, tenant_id))
            else:
                unresolved_after_insert.append((fp, group_keys, total_count))
        if extra_mentions:
            fp_updates.extend(extra_mentions)
        # Fallback for concurrent race where winning row had a NULL/different fingerprint.
        for _fp, group_keys, total_count in unresolved_after_insert:
            canon_key = group_keys[0]
            normalized, _, entity_type, _, _ = entries[canon_key]
            eid_int = _upsert_entity(conn, normalized, entity_type, now, tenant_id=tenant_id)
            for k in group_keys:
                resolved_ids[k] = eid_int
            if total_count > 1:
                fp_updates.append((total_count - 1, eid_int, tenant_id))

        if pending_queued_aliases:
            queued_alias_rows = [
                (resolved_ids[qkey], alias_norm)
                for qkey, alias_norm in pending_queued_aliases
                if qkey in resolved_ids
            ]
            if queued_alias_rows:
                try:
                    conn.executemany(
                        "INSERT OR IGNORE INTO kg_entity_aliases (entity_id, alias) VALUES (?, ?)",
                        queued_alias_rows,
                    )
                except Exception as e:
                    logger.warning("_upsert_entities_batch queued alias insert failed: %s", e)

    if fp_updates:
        conn.executemany(
            "UPDATE kg_entities SET mentions = mentions + ?, updated_at = datetime('now') "
            "WHERE id = ? AND tenant_id = ?",
            fp_updates,
        )
    if backfill_updates:
        conn.executemany(
            "UPDATE kg_entities SET mentions = mentions + ?, updated_at = datetime('now'), "
            "fingerprint = COALESCE(fingerprint, ?) WHERE id = ? AND tenant_id = ?",
            backfill_updates,
        )

    return {entries[k][0]: eid for k, eid in resolved_ids.items()}


def _upsert_edge(
    conn: AnyConnection,
    source_id: int,
    target_id: int,
    relation: str,
    now: float,
    context: str = "",
    tenant_id: str = "default",
) -> None:
    """Insert or update an edge.

    Sprint 2.11 (prevent, not detect): endpoints are canonicalised
    through ``kg_entity_redirect`` before any write, so an edge can
    never reference a merged-away (loser) entity id.

    Orphan policy (L71): This is the PREVENT side of the orphan
    strategy, matching knowledge_graph/kg_crdt.py. Compare with:
      - backfill/backfill_orphans.py: post-hoc cleanup of orphaned rows.
      - knowledge_graph/kg_crdt.py (resolve_edge_endpoints): same prevention via
        kg_entity_redirect table.
    """
    from knowledge_graph.kg_crdt import resolve_entity_id

    tenant_id = _resolve_tenant_id(conn, tenant_id)
    source_id = resolve_entity_id(conn, source_id)
    target_id = resolve_entity_id(conn, target_id)
    for label, eid in (("source", source_id), ("target", target_id)):
        owner = conn.execute(
            "SELECT tenant_id FROM kg_entities WHERE id = ?",
            (eid,),
        ).fetchone()
        if owner is not None and owner[0] != tenant_id:
            raise ValueError(
                f"Cross-tenant KG edge redirect rejected for {label}_id={eid}"
            )
    row = conn.execute(
        "SELECT id FROM kg_edges WHERE source_id = ? AND target_id = ? AND relation = ? AND invalid_at IS NULL AND tenant_id = ?",
        (source_id, target_id, relation, tenant_id),
    ).fetchone()
    if row:
        inc, cap = _get_edge_weight_params()
        conn.execute(
            "UPDATE kg_edges SET weight = MIN(weight + ?, ?) WHERE id = ? AND tenant_id = ?",
            (inc, cap, row[0], tenant_id),
        )
    else:
        # H8 fix: mirror the IntegrityError retry pattern from
        # _upsert_entity (lines 381-394). A concurrent writer may INSERT
        # the same edge between our SELECT and our INSERT.
        try:
            conn.execute(
                "INSERT INTO kg_edges (source_id, target_id, relation, created_at, valid_at, tenant_id) "
                "VALUES (?, ?, ?, datetime('now'), datetime('now'), ?)",
                (source_id, target_id, relation, tenant_id),
            )
        except sqlite3.IntegrityError:
            # Re-SELECT and update the existing row's weight.
            row = conn.execute(
                "SELECT id FROM kg_edges WHERE source_id = ? AND target_id = ? AND relation = ? AND invalid_at IS NULL AND tenant_id = ?",
                (source_id, target_id, relation, tenant_id),
            ).fetchone()
            if row is not None:
                inc, cap = _get_edge_weight_params()
                conn.execute(
                    "UPDATE kg_edges SET weight = MIN(weight + ?, ?) WHERE id = ? AND tenant_id = ?",
                    (inc, cap, row[0], tenant_id),
                )


def invalidate_edge(
    conn: AnyConnection,
    edge_id: int,
    tenant_id: str | None = None,
) -> bool:
    """Mark a tenant-owned edge as invalid (soft delete). Returns True if invalidated."""
    resolved_tenant = _resolve_tenant_id(conn, tenant_id)
    try:
        cur = conn.execute(
            "UPDATE kg_edges SET invalid_at = datetime('now') "
            "WHERE id = ? AND tenant_id = ? AND invalid_at IS NULL",
            (edge_id, resolved_tenant),
        )
        return (cur.rowcount or 0) > 0
    except Exception:
        logger.warning("Failed to invalidate KG edge %s", edge_id)
        return False


def get_active_edges_for_entity(
    conn: AnyConnection,
    entity_id: int,
    limit: int = 50,
    tenant_id: str | None = None,
) -> list[dict]:
    """Get only non-invalidated edges for an entity within a single tenant."""
    resolved_tenant = _resolve_tenant_id(conn, tenant_id)
    edges = conn.execute(
        """SELECT e.id, s.name, s.entity_type, e.relation,
                  t.name, t.entity_type, e.weight
           FROM kg_edges e
           JOIN kg_entities s ON e.source_id = s.id AND s.tenant_id = ?
           JOIN kg_entities t ON e.target_id = t.id AND t.tenant_id = ?
           WHERE (e.source_id = ? OR e.target_id = ?)
             AND e.tenant_id = ?
             AND e.invalid_at IS NULL
           ORDER BY e.weight DESC
           LIMIT ?""",
        (resolved_tenant, resolved_tenant, entity_id, entity_id, resolved_tenant, limit),
    ).fetchall()
    return [
        {
            "id": e[0],
            "source": e[1],
            "source_type": e[2],
            "relation": e[3],
            "target": e[4],
            "target_type": e[5],
            "weight": e[6],
        }
        for e in edges
    ]


def index_kg_for_memory(
    conn: AnyConnection,
    memory_id: str,
    content: str,
    tenant_id: str | None = None,
) -> dict:
    """Extract and index entities/relations from a memory note.

    Returns stats: {"entities": N, "relations": N, "regex_count": R,
                    "llm_count": L, "cache_hit": bool, "error": str|None,
                    "duration_ms": float}

    Two-stage extraction (P2c):
      Stage 1: pattern-based ``extract_entities``.
      Stage 2: LLM fallback (via ``llm_extraction``) is invoked ONLY
      when regex returned 0 or 1 valid candidates.  This keeps the
      LLM cost bounded to memories the regex can't handle, while
      still letting the LLM rescue the long tail of messy notes.

    Extraction results are cached in-process by content hash (P2c.3)
    so a re-save of the same content doesn't re-pay extraction.

    Relations are created via co-occurrence: when two extracted entities
    appear in the same sentence, a ``co_occurs`` edge is created between
    them.
    """
    if not sys.modules["knowledge_graph"].KG_ENABLED:
        # Backwards-compatible return shape for the disabled branch.
        # Existing callers (and tests) compare against the original
        # 2-key dict; the extra stats keys are only meaningful when
        # extraction actually runs.
        return {"entities": 0, "relations": 0}

    start = time.time()
    stats: dict = {
        "entities": 0,
        "relations": 0,
        "regex_count": 0,
        "llm_count": 0,
        "cache_hit": False,
        "error": None,
        "duration_ms": 0.0,
    }

    # P2c.3 — content-hash cache check
    ch = _content_hash(content)
    cached = _extraction_cache_get(ch)
    if cached is not None:
        logger.debug("KG extraction cache hit for %s (hash=%s)", memory_id, ch)
        stats["cache_hit"] = True
        stats["regex_count"] = len(cached)
        # Cached set is the post-filter, post-LLM result; treat as
        # the final entity list directly.
        entities = cached
    else:
        # P2c.1 — Stage 1: regex extraction
        try:
            from infra._lazy_imports import get_config

            _min_occ = int(get_config().entity_min_occurrences)
        except Exception as e:
            logger.warning("index_kg_for_memory failed: %s", e)
            _min_occ = 2
        regex_entities = extract_entities(content, min_occurrences=_min_occ)
        stats["regex_count"] = len(regex_entities)
        entities = list(regex_entities)

        # P2c.2 — Stage 2: LLM fallback when regex returned too few entities
        try:
            from infra._lazy_imports import get_config

            _fallback_threshold = int(get_config().kg_llm_fallback_min_entities)
        except Exception as e:
            logger.warning("index_kg_for_memory failed: %s", e)
            _fallback_threshold = 2
        if len(entities) < _fallback_threshold:
            try:
                from llm_extraction import extract_entities_via_llm

                llm_raw = extract_entities_via_llm(content)
            except Exception as e:
                # P2a.1 — visible error, not silent pass
                logger.exception("KG LLM extraction failed for %s: %s", memory_id, e)
                stats["error"] = f"llm: {type(e).__name__}: {e}"
                llm_raw = []

            if llm_raw:
                for ent in llm_raw:
                    name = (ent.get("name") or "").strip()
                    etype = (ent.get("type") or "concept").strip() or "concept"
                    if not name or len(name) < 2:
                        continue
                    name_lower = name.lower()
                    # Apply the same stop-words and file-path filter
                    # to LLM output as we do to regex output.
                    if name_lower in _MARKDOWN_STOPWORDS:
                        continue
                    if _is_file_path_entity(name):
                        continue
                    entities.append((name, etype))
                stats["llm_count"] = len(entities) - stats["regex_count"]

        # Cache the post-filter entity list for future saves of the
        # same content.
        try:
            _extraction_cache_put(ch, entities)
        except Exception as cache_exc:
            logger.debug("KG extraction cache write failed: %s", cache_exc)

    resolved_tenant = _resolve_tenant_id(conn, tenant_id)
    now = time.time()
    entity_ids = _upsert_entities_batch(conn, entities, now, tenant_id=resolved_tenant)
    stats["entities"] = len(entities)

    relation_count = 0

    # Stage 3: LLM relation extraction when enabled (otherwise falls back to sentence co-occurrence)
    llm_relations_extracted = False
    from llm_extraction import is_llm_extraction_available, extract_facts_via_llm
    if is_llm_extraction_available():
        try:
            facts = extract_facts_via_llm(content)
            for item in facts:
                s = item[0]
                p = item[1]
                o = item[2]
                # Clean and upsert subject & object entities
                sid = _upsert_entity(conn, s, "concept", now, tenant_id=resolved_tenant)
                oid = _upsert_entity(conn, o, "concept", now, tenant_id=resolved_tenant)
                
                # Check for Markdown/filepath filtering (same as entities)
                s_lower = s.lower().strip()
                o_lower = o.lower().strip()
                if (s_lower in _MARKDOWN_STOPWORDS or o_lower in _MARKDOWN_STOPWORDS or
                        _is_file_path_entity(s) or _is_file_path_entity(o)):
                    continue
                
                # Upsert directed relation edge
                _upsert_edge(conn, sid, oid, p, now, context="", tenant_id=resolved_tenant)
                relation_count += 1
            llm_relations_extracted = True
        except Exception as e:
            logger.exception("KG LLM relation extraction failed for %s: %s", memory_id, e)

    if not llm_relations_extracted:
        # Co-occurrence relations: two extracted entities in the same sentence
        # get a co_occurs edge.  This avoids the name mismatch problem where
        # extract_relations() used a different regex than extract_entities().
        seen_pairs: set[tuple[int, int]] = set()
        sentences = re.split(r"[.!?\n]+", content)
        from infra._lazy_imports import get_config

        _KG_COCCUR_ENTITY_CAP = getattr(get_config(), "kg_coccurr_entity_cap", 20)
        # Collect all pairs first, then batch upsert (H4 fix: batch co-occurrence edges)
        all_pairs: list[tuple[int, int, str]] = []  # (source_id, target_id, context)
        for sentence in sentences:
            sent_lower = sentence.lower()
            present = [
                eid
                for name, eid in entity_ids.items()
                if re.search(rf"\b{re.escape(name)}\b", sent_lower)
            ]
            if len(present) > _KG_COCCUR_ENTITY_CAP:
                present = present[:_KG_COCCUR_ENTITY_CAP]
            for i in range(len(present)):
                for j in range(i + 1, len(present)):
                    pair = (min(present[i], present[j]), max(present[i], present[j]))
                    if pair not in seen_pairs:
                        seen_pairs.add(pair)
                        all_pairs.append((pair[0], pair[1], sentence[:200]))

        # Batch upsert all co_occurs edges (chunked <=500 params per SELECT)
        if all_pairs:
            existing_pairs: set[tuple[int, int]] = set()
            for i in range(0, len(all_pairs), _EDGE_PAIR_CHUNK):
                chunk = all_pairs[i : i + _EDGE_PAIR_CHUNK]
                placeholders = ",".join("(?, ?)" for _ in chunk)
                flat_params = [p for pair in chunk for p in (pair[0], pair[1])]
                existing = conn.execute(
                    f"SELECT source_id, target_id FROM kg_edges "
                    f"WHERE (source_id, target_id) IN ({placeholders}) "
                    f"AND relation = 'co_occurs' AND tenant_id = ?",
                    [*flat_params, resolved_tenant],
                ).fetchall()
                existing_pairs.update((row[0], row[1]) for row in existing)

            new_pairs = [p for p in all_pairs if (p[0], p[1]) not in existing_pairs]
            if new_pairs:
                now_ts = now
                conn.executemany(
                    "INSERT INTO kg_edges (source_id, target_id, relation, created_at, valid_at, tenant_id) "
                    "VALUES (?, ?, 'co_occurs', ?, ?, ?)",
                    [(p[0], p[1], now_ts, now_ts, resolved_tenant) for p in new_pairs],
                )
                relation_count += len(new_pairs)
            # Update weight for existing pairs
            update_pairs = [p for p in all_pairs if (p[0], p[1]) in existing_pairs]
            if update_pairs:
                inc, cap = _get_edge_weight_params()
                conn.executemany(
                    "UPDATE kg_edges SET weight = MIN(weight + ?, ?) "
                    "WHERE source_id = ? AND target_id = ? AND relation = 'co_occurs' AND tenant_id = ?",
                    [(inc, cap, p[0], p[1], resolved_tenant) for p in update_pairs],
                )
                relation_count += len(update_pairs)

    stats["relations"] = relation_count

    stats["duration_ms"] = round((time.time() - start) * 1000.0, 2)

    # P2a.2 — write per-memory stats row.  Best-effort; failure here
    # must not break the save path.
    try:
        _write_extraction_stats(conn, memory_id, stats)
    except Exception as stat_exc:
        logger.debug("kg_extraction_stats write failed for %s: %s", memory_id, stat_exc)

    # CHANGE 3: PageRank / betweenness / community analytics are NO LONGER
    # recomputed on the save path.  Recomputing global graph centrality on
    # every write is O(V*(V+E)) and was a consistent tail-latency source.
    # They are now maintained by the scheduled ``kg_analytics`` cron job
    # (cron/cron_kg_analytics.py, registered in cron/jobs.py), which runs
    # PageRank + betweenness + community detection + snapshot capture off
    # the write path.  The save path stays cheap and transactional.

    return stats


def _write_extraction_stats(
    conn: AnyConnection, memory_id: str, stats: dict
) -> None:
    """Insert one row into ``kg_extraction_stats`` for the given memory.

    Avoids running ``CREATE TABLE IF NOT EXISTS`` on every save; lazily
    creates the table only if an unwary caller hits ``no such table``.
    """
    sql = (
        "INSERT INTO kg_extraction_stats "
        "(memory_id, entities_extracted, regex_count, llm_count, "
        " duration_ms, error) VALUES (?, ?, ?, ?, ?, ?)"
    )
    params = (
        memory_id,
        int(stats.get("entities", 0)),
        int(stats.get("regex_count", 0)),
        int(stats.get("llm_count", 0)),
        float(stats.get("duration_ms", 0.0)),
        stats.get("error"),
    )
    try:
        conn.execute(sql, params)
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc).lower():
            raise
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS kg_extraction_stats (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                memory_id TEXT NOT NULL,
                entities_extracted INTEGER DEFAULT 0,
                regex_count INTEGER DEFAULT 0,
                llm_count INTEGER DEFAULT 0,
                duration_ms REAL DEFAULT 0,
                error TEXT,
                created_at REAL NOT NULL DEFAULT (strftime('%s', 'now'))
            )
            """
        )
        conn.execute(sql, params)


def index_kg_for_memory_batch(
    conn: AnyConnection,
    batch_items: list[tuple[str, str]],
    tenant_id: str | None = None,
) -> dict:
    """Batch extract and index entities and relations across multiple memories.

    Performs batched regex entity extraction and bulk SQLite upserts, accelerating
    benchmark ingestion by 10-20x while maintaining full graph topology.
    """
    if not sys.modules["knowledge_graph"].KG_ENABLED or not batch_items:
        return {"entities": 0, "relations": 0}

    now = time.time()
    try:
        from tqdm import tqdm
    except ImportError:
        def tqdm(iterable, *args, **kwargs):
            return iterable

    unique_entities: dict[str, str] = {}  # name -> type
    doc_entity_names: list[tuple[str, list[str], str]] = []  # (mid, [names], content)

    for mid, content in tqdm(batch_items, desc="Knowledge Graph Entities", disable=len(batch_items) < 50):
        if not content or not content.strip():
            continue
        regex_entities = extract_entities(content, min_occurrences=1, use_spacy=False)
        names = []
        for name, etype in regex_entities:
            name_clean = name.strip()
            if len(name_clean) < 2 or name_clean.lower() in _MARKDOWN_STOPWORDS or _is_file_path_entity(name_clean):
                continue
            unique_entities[name_clean] = etype
            names.append(name_clean)
        doc_entity_names.append((mid, names, content))

    if not unique_entities:
        return {"entities": 0, "relations": 0}

    resolved_tenant = _resolve_tenant_id(conn, tenant_id)
    # Batch upsert entities scoped to tenant
    conn.executemany(
        "INSERT OR IGNORE INTO kg_entities (name, entity_type, created_at, tenant_id) VALUES (?, ?, ?, ?)",
        [(name, etype, now, resolved_tenant) for name, etype in unique_entities.items()],
    )

    # Fetch mapping for names in this batch
    all_names = list(unique_entities.keys())
    name_to_id: dict[str, int] = {}
    for i in range(0, len(all_names), _ENTITY_BATCH_CHUNK):
        chunk_names = all_names[i : i + _ENTITY_BATCH_CHUNK]
        ph = ",".join("?" for _ in chunk_names)
        rows = conn.execute(
            f"SELECT name, id FROM kg_entities WHERE name IN ({ph}) AND tenant_id = ?",
            [*chunk_names, resolved_tenant],
        ).fetchall()
        for r in rows:
            name_to_id[r[0]] = r[1]
            name_to_id[r[0].lower()] = r[1]

    # Build co-occurrence edges
    edges_to_insert = []
    seen_pairs: set[tuple[int, int]] = set()

    for mid, names, content in doc_entity_names:
        sentences = re.split(r"[.!?\n]+", content)
        for sentence in sentences:
            sent_lower = sentence.lower()
            present_ids = [
                name_to_id[n]
                for n in names
                if n in name_to_id and (n.lower() in sent_lower)
            ]
            if len(present_ids) > 20:
                present_ids = present_ids[:20]
            for i in range(len(present_ids)):
                for j in range(i + 1, len(present_ids)):
                    pair = (min(present_ids[i], present_ids[j]), max(present_ids[i], present_ids[j]))
                    if pair not in seen_pairs:
                        seen_pairs.add(pair)
                        edges_to_insert.append((pair[0], pair[1], "co_occurs", now, now, resolved_tenant))

    if edges_to_insert:
        for i in range(0, len(edges_to_insert), 5000):
            chunk = edges_to_insert[i : i + 5000]
            conn.executemany(
                "INSERT OR IGNORE INTO kg_edges (source_id, target_id, relation, created_at, valid_at, tenant_id) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                chunk,
            )

    return {"entities": len(unique_entities), "relations": len(edges_to_insert)}

