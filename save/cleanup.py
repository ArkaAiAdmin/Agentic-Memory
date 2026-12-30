"""Shared cleanup for memory-related rows.

B-3 fix (2026-06-22 follow-up): the saga rollback path and the
hard_delete_note() flow both need to clean up the rows that depend on a
``memories`` row (kg_edges, kg_entities that became unreferenced, and
backlinks).  Previously the cleanup logic was duplicated in
``memory_delete.py``; this module centralises it so the two callers
can't drift apart.

Why centralise?
    * ``memory_delete.hard_delete_note`` already calls three helpers
      (``_cascading_delete_relations``, ``_remove_from_indices``,
      ``_purge_orphaned_kg``) for the same job.  The saga rollback
      path didn't have an equivalent, which was the audit gap.
    * The cleanup has subtle ordering: orphaned ``kg_edges`` first
      (they reference ``kg_entities``), then orphaned ``kg_entities``
      (which are only considered orphaned once no edges and no facts
      reference them).  Easy to get wrong when duplicated.
    * Future operations (e.g. a soft-delete cascade, or a
      bulk-archive job) will need the same cleanup.  Centralising now
      keeps the rule "clean up related rows" in one place.

Public surface:
    * :func:`cleanup_memory_relations` — remove kg_edges, kg_entities,
      and backlinks rows tied to a given ``note_id`` (or that became
      orphaned as a result).

The functions are best-effort: each is wrapped in try/except so a
schema mismatch on a legacy DB logs and continues, not raises.  This
matches the convention in ``memory_delete._purge_orphaned_kg``.
"""

from __future__ import annotations

__all__ = [
    "cleanup_memory_relations",
    "remove_kg_relations_for_note",
    "remove_backlinks_for_note",
    "remove_backlinks_selective",
    "remove_chunks_and_embeddings_for_note",
    "collect_affected_kg_ids",
    "purge_subject_derived_rows",
    "purge_fts5_if_no_trigger",
    "rebuild_triggerless_fts5_after_delete",
]

import json
import logging
import re
import sqlite3
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from infra.db import AnyConnection

logger = logging.getLogger(__name__)


def _table_exists(conn: AnyConnection, table_name: str) -> bool:
    """Return True if *table_name* exists in the database.

    Cheap PRAGMA lookup; used to gate cleanup calls on older databases
    that may not have all tables.  Mirrors the helper in
    ``memory_delete.py`` (extracted 2026-06-22).
    """
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        ).fetchone()
        is not None
    )


def _has_column(conn: AnyConnection, table_name: str, column_name: str) -> bool:
    """Return True if *table_name* has *column_name*."""
    try:
        cols = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
        return any(r[1] == column_name for r in cols)
    except sqlite3.OperationalError:
        return False


def remove_backlinks_for_note(
    conn: AnyConnection, note_id: str, tenant_id: str | None = None
) -> int:
    """Delete backlinks rows where source_id (or its slug) equals *note_id*.

    By design, target_id may refer to non-existent notes (wiki-style
    "red links"), so we only delete when the source side matches.  We
    also match on the slug-only form because forward-references in
    some legacy code stored just the slug, not the full
    ``category/title`` form.

    Returns the number of rows actually deleted.  Logs and swallows
    on OperationalError so a schema mismatch is non-fatal.
    """
    if not _table_exists(conn, "backlinks"):
        return 0
    slug = note_id.split("/", 1)[1] if "/" in note_id else note_id
    try:
        if tenant_id is not None and _has_column(conn, "backlinks", "tenant_id"):
            cur = conn.execute(
                "DELETE FROM backlinks WHERE source_id IN (?, ?) AND tenant_id = ?",
                (note_id, slug, tenant_id),
            )
        else:
            cur = conn.execute(
                "DELETE FROM backlinks WHERE source_id IN (?, ?)",
                (note_id, slug),
            )
    except sqlite3.OperationalError as exc:
        logger.warning("remove_backlinks_for_note(%s): %r", note_id, exc)
        return 0
    deleted = cur.rowcount if cur.rowcount is not None else 0
    return int(deleted)


def remove_backlinks_selective(
    conn: AnyConnection,
    note_id: str,
    preserve_targets: set,
    tenant_id: str | None = None,
) -> int:
    """Delete backlinks for *note_id* whose ``target_id`` is not in *preserve_targets*.

    Used during UPDATE-style saga rollback so pre-existing backlinks survive
    while newly inserted backlinks written during the failed saga are removed
    (Rule 14).
    """
    if not preserve_targets:
        return remove_backlinks_for_note(conn, note_id, tenant_id=tenant_id)
    if not _table_exists(conn, "backlinks"):
        return 0
    slug = note_id.split("/", 1)[1] if "/" in note_id else note_id
    has_tenant = tenant_id is not None and _has_column(conn, "backlinks", "tenant_id")
    try:
        sel_sql = "SELECT source_id, target_id FROM backlinks WHERE source_id IN (?, ?)"
        sel_params: list[object] = [note_id, slug]
        if has_tenant:
            sel_sql += " AND tenant_id = ?"
            sel_params.append(tenant_id)
        rows = conn.execute(sel_sql, sel_params).fetchall()
    except sqlite3.OperationalError as exc:
        logger.warning("remove_backlinks_selective(%s) select: %r", note_id, exc)
        return 0

    to_delete_by_source: dict[str, list[str]] = {}
    null_sources: set[str] = set()
    for src, tgt in rows:
        if tgt not in preserve_targets:
            src_key = str(src)
            if tgt is None:
                null_sources.add(src_key)
            else:
                to_delete_by_source.setdefault(src_key, []).append(str(tgt))

    deleted = 0
    for src in null_sources:
        del_sql = "DELETE FROM backlinks WHERE source_id = ? AND target_id IS NULL"
        del_params: list[object] = [src]
        if has_tenant:
            del_sql += " AND tenant_id = ?"
            del_params.append(tenant_id)
        try:
            cur = conn.execute(del_sql, del_params)
            deleted += int(cur.rowcount or 0)
        except sqlite3.OperationalError as exc:
            logger.warning("remove_backlinks_selective(%s) delete null: %r", note_id, exc)

    for src, targets in to_delete_by_source.items():
        for chunk in _iter_chunks(targets, 900):
            ph = ",".join("?" for _ in chunk)
            del_sql = f"DELETE FROM backlinks WHERE source_id = ? AND target_id IN ({ph})"
            del_params = [src, *chunk]
            if has_tenant:
                del_sql += " AND tenant_id = ?"
                del_params.append(tenant_id)
            try:
                cur = conn.execute(del_sql, del_params)
                deleted += int(cur.rowcount or 0)
            except sqlite3.OperationalError as exc:
                logger.warning("remove_backlinks_selective(%s) delete: %r", note_id, exc)
    return deleted


def _iter_chunks(items: list | set | tuple, size: int = 900):
    """Yield slices of *items* capped at *size* so SQLite IN clauses stay under 999 vars."""
    seq = list(items)
    for i in range(0, len(seq), size):
        yield seq[i : i + size]


def _delete_crdt_append_rows(
    conn: AnyConnection,
    entity_ids: set[int],
    edge_ids: set[int],
    tenant_id: str | None,
) -> tuple[int, int]:
    """Delete CRDT append log entries BEFORE parent entity/edge rows are dropped."""
    ent_deleted = 0
    edge_deleted = 0
    if entity_ids and _table_exists(conn, "kg_entity_crdt_append"):
        has_tenant = tenant_id is not None and _has_column(conn, "kg_entity_crdt_append", "tenant_id")
        for chunk in _iter_chunks(entity_ids, 900):
            placeholders = ",".join("?" for _ in chunk)
            ent_params: list[object] = list(chunk)
            sql = f"DELETE FROM kg_entity_crdt_append WHERE entity_id IN ({placeholders})"
            if has_tenant:
                sql += " AND tenant_id = ?"
                ent_params.append(tenant_id)
            try:
                cur = conn.execute(sql, ent_params)
                ent_deleted += int(cur.rowcount or 0)
            except sqlite3.OperationalError as exc:
                logger.warning("remove_kg_relations_for_note kg_entity_crdt_append: %r", exc)
    if edge_ids and _table_exists(conn, "kg_edge_crdt_append"):
        has_tenant = tenant_id is not None and _has_column(conn, "kg_edge_crdt_append", "tenant_id")
        for chunk in _iter_chunks(edge_ids, 900):
            placeholders = ",".join("?" for _ in chunk)
            edge_params: list[object] = list(chunk)
            sql = f"DELETE FROM kg_edge_crdt_append WHERE edge_id IN ({placeholders})"
            if has_tenant:
                sql += " AND tenant_id = ?"
                edge_params.append(tenant_id)
            try:
                cur = conn.execute(sql, edge_params)
                edge_deleted += int(cur.rowcount or 0)
            except sqlite3.OperationalError as exc:
                logger.warning("remove_kg_relations_for_note kg_edge_crdt_append: %r", exc)
    return ent_deleted, edge_deleted


def _find_orphaned_edges_for_entities(
    conn: AnyConnection,
    affected_entity_ids: set[int],
    memory_entity_ids: set[int],
    tenant_id: str | None,
) -> set[int]:
    """Return edge IDs tied to *note_id* without touching unrelated factless edges.

    Only considers:
    - edges touching a ``memory``-typed entity for this exact note, OR
    - edges touching an entity referenced by this note's deleted ``kg_facts``
      when that entity has zero remaining ``kg_facts`` (in the same tenant).
    """
    if not (_table_exists(conn, "kg_edges") and _table_exists(conn, "kg_entities")):
        return set()
    edge_has_tenant = tenant_id is not None and _has_column(conn, "kg_edges", "tenant_id")
    fact_has_tenant = tenant_id is not None and _has_column(conn, "kg_facts", "tenant_id")
    edge_ids: set[int] = set()

    if memory_entity_ids:
        for chunk in _iter_chunks(memory_entity_ids, 450):
            ph = ",".join("?" for _ in chunk)
            mem_edge_params: list[object] = [*chunk, *chunk]
            sql = f"SELECT id FROM kg_edges WHERE (source_id IN ({ph}) OR target_id IN ({ph}))"
            if edge_has_tenant:
                sql += " AND tenant_id = ?"
                mem_edge_params.append(tenant_id)
            try:
                for r in conn.execute(sql, mem_edge_params).fetchall():
                    edge_ids.add(int(r[0]))
            except sqlite3.OperationalError as exc:
                logger.warning("_find_orphaned_edges_for_entities memory edges: %r", exc)

    if affected_entity_ids:
        orphaned_ids: set[int] = set()
        for eid in affected_entity_ids:
            fact_sql = (
                "SELECT 1 FROM kg_facts f JOIN kg_entities e ON e.id = ? "
                "WHERE (f.subject_entity_id = e.id OR f.object_entity_id = e.id "
                "OR f.subject = e.name OR f.object = e.name)"
            )
            f_params: list[object] = [eid]
            if fact_has_tenant:
                fact_sql += " AND f.tenant_id = ?"
                f_params.append(tenant_id)
            fact_sql += " LIMIT 1"
            try:
                if conn.execute(fact_sql, f_params).fetchone() is None:
                    orphaned_ids.add(eid)
            except sqlite3.OperationalError as exc:
                logger.warning("_find_orphaned_edges_for_entities check(%s): %r", eid, exc)
        if orphaned_ids:
            for chunk in _iter_chunks(orphaned_ids, 450):
                ph = ",".join("?" for _ in chunk)
                e_params: list[object] = [*chunk, *chunk]
                sql = f"SELECT id FROM kg_edges WHERE (source_id IN ({ph}) OR target_id IN ({ph}))"
                if edge_has_tenant:
                    sql += " AND tenant_id = ?"
                    e_params.append(tenant_id)
                try:
                    for r in conn.execute(sql, e_params).fetchall():
                        edge_ids.add(int(r[0]))
                except sqlite3.OperationalError as exc:
                    logger.warning("_find_orphaned_edges_for_entities fact edges: %r", exc)
    return edge_ids


def remove_kg_relations_for_note(
    conn: AnyConnection, note_id: str, tenant_id: str | None = None
) -> dict[str, int]:
    """Remove kg_edges / kg_entities / kg_facts rows tied to *note_id*.

    Scoped strictly by *tenant_id* when provided. Deletes CRDT append rows
    BEFORE dropping parent ``kg_entities``/``kg_edges`` rows, and preserves
    unrelated factless edges created manually or via CRDT sync.
    """
    counts = {
        "kg_facts": 0,
        "kg_edges": 0,
        "kg_entities": 0,
        "kg_entity_crdt_append": 0,
        "kg_edge_crdt_append": 0,
    }
    if not _table_exists(conn, "kg_facts"):
        return counts

    fact_has_tenant = tenant_id is not None and _has_column(conn, "kg_facts", "tenant_id")
    ent_exists = _table_exists(conn, "kg_entities")
    ent_has_tenant = ent_exists and tenant_id is not None and _has_column(conn, "kg_entities", "tenant_id")
    edge_has_tenant = _table_exists(conn, "kg_edges") and tenant_id is not None and _has_column(conn, "kg_edges", "tenant_id")

    # 1. Collect entities referenced by THIS note's facts BEFORE deleting facts.
    affected_entity_ids: set[int] = set()
    affected_names: set[str] = set()
    try:
        sel_sql = "SELECT subject_entity_id, object_entity_id, subject, object FROM kg_facts WHERE source_memory = ?"
        sel_params: list[object] = [note_id]
        if fact_has_tenant:
            sel_sql += " AND tenant_id = ?"
            sel_params.append(tenant_id)
        for s_id, o_id, s_name, o_name in conn.execute(sel_sql, sel_params).fetchall():
            if s_id is not None:
                affected_entity_ids.add(int(s_id))
            elif s_name:
                affected_names.add(str(s_name))
            if o_id is not None:
                affected_entity_ids.add(int(o_id))
            elif o_name:
                affected_names.add(str(o_name))
    except sqlite3.OperationalError as exc:
        logger.warning("remove_kg_relations_for_note(%s) collect facts: %r", note_id, exc)

    if ent_exists and affected_names:
        for chunk in _iter_chunks(affected_names, 900):
            ph = ",".join("?" for _ in chunk)
            n_params: list[object] = list(chunk)
            n_sql = f"SELECT id FROM kg_entities WHERE name IN ({ph})"
            if ent_has_tenant:
                n_sql += " AND tenant_id = ?"
                n_params.append(tenant_id)
            try:
                for (eid,) in conn.execute(n_sql, n_params).fetchall():
                    affected_entity_ids.add(int(eid))
            except sqlite3.OperationalError as exc:
                logger.warning("remove_kg_relations_for_note(%s) resolve names: %r", note_id, exc)

    # 2. Delete kg_facts for this note (and tenant).
    try:
        del_sql = "DELETE FROM kg_facts WHERE source_memory = ?"
        del_params: list[object] = [note_id]
        if fact_has_tenant:
            del_sql += " AND tenant_id = ?"
            del_params.append(tenant_id)
        cur = conn.execute(del_sql, del_params)
        counts["kg_facts"] = int(cur.rowcount or 0)
    except sqlite3.OperationalError as exc:
        logger.warning("remove_kg_relations_for_note(%s) kg_facts: %r", note_id, exc)

    if not ent_exists:
        return counts

    # 3. Collect memory-type kg_entities IDs BEFORE deleting CRDT append rows or entities.
    memory_entity_ids: set[int] = set()
    try:
        me_sql = "SELECT id FROM kg_entities WHERE name = ? AND entity_type = 'memory'"
        me_params: list[object] = [note_id]
        if ent_has_tenant:
            me_sql += " AND tenant_id = ?"
            me_params.append(tenant_id)
        for (eid,) in conn.execute(me_sql, me_params).fetchall():
            memory_entity_ids.add(int(eid))
    except sqlite3.OperationalError as exc:
        logger.warning("remove_kg_relations_for_note(%s) collect kg_entities: %r", note_id, exc)

    # 4. Compute only edges truly orphaned by THIS note (preserve unrelated factless edges).
    orphan_edge_ids = _find_orphaned_edges_for_entities(
        conn, affected_entity_ids, memory_entity_ids, tenant_id
    )

    # 5. Delete CRDT append entries BEFORE dropping parent edges/entities (F-020).
    ent_crdt_del, edge_crdt_del = _delete_crdt_append_rows(
        conn, memory_entity_ids, orphan_edge_ids, tenant_id
    )
    counts["kg_entity_crdt_append"] = ent_crdt_del
    counts["kg_edge_crdt_append"] = edge_crdt_del

    # 6. Delete orphan edges tied to this note.
    if orphan_edge_ids and _table_exists(conn, "kg_edges"):
        for chunk in _iter_chunks(orphan_edge_ids, 900):
            ph = ",".join("?" for _ in chunk)
            e_params: list[object] = list(chunk)
            e_sql = f"DELETE FROM kg_edges WHERE id IN ({ph})"
            if edge_has_tenant:
                e_sql += " AND tenant_id = ?"
                e_params.append(tenant_id)
            try:
                cur = conn.execute(e_sql, e_params)
                counts["kg_edges"] += int(cur.rowcount or 0)
            except sqlite3.OperationalError as exc:
                logger.warning("remove_kg_relations_for_note(%s) kg_edges: %r", note_id, exc)

    # 7. Delete memory-typed entity row for this note (shared entities survive).
    if memory_entity_ids:
        for chunk in _iter_chunks(memory_entity_ids, 900):
            ph = ",".join("?" for _ in chunk)
            m_params: list[object] = list(chunk)
            m_sql = f"DELETE FROM kg_entities WHERE id IN ({ph})"
            if ent_has_tenant:
                m_sql += " AND tenant_id = ?"
                m_params.append(tenant_id)
            try:
                cur = conn.execute(m_sql, m_params)
                counts["kg_entities"] += int(cur.rowcount or 0)
            except sqlite3.OperationalError as exc:
                logger.warning("remove_kg_relations_for_note(%s) kg_entities: %r", note_id, exc)
    return counts


def cleanup_memory_relations(
    conn: AnyConnection, note_id: str, tenant_id: str | None = None
) -> dict[str, int]:
    """Remove all dependent rows for *note_id* in one call.

    Scoped strictly by *tenant_id* when provided. Deletes CRDT append rows
    before parent ``kg_entities``/``kg_edges`` and preserves unrelated
    factless edges.
    """
    kg = remove_kg_relations_for_note(conn, note_id, tenant_id=tenant_id)
    backlinks = remove_backlinks_for_note(conn, note_id, tenant_id=tenant_id)
    return {
        "kg_facts": kg["kg_facts"],
        "kg_edges": kg["kg_edges"],
        "kg_entities": kg.get("kg_entities", 0),
        "kg_entity_crdt_append": kg.get("kg_entity_crdt_append", 0),
        "kg_edge_crdt_append": kg.get("kg_edge_crdt_append", 0),
        "backlinks": backlinks,
    }


def remove_chunks_and_embeddings_for_note(
    conn: AnyConnection, note_id: str, tenant_id: str | None = None
) -> dict[str, int]:
    """Remove chunks, chunk embeddings/vec keys, and note embeddings for *note_id*.

    Needed for UPDATE-style saga rollback: the ``memories`` row is
    restored (not deleted), so the ON DELETE CASCADE FK does not fire.
    Without explicit cleanup, chunks, chunk embeddings/vec keys, and
    embeddings written between the upsert and the rollback become orphans.

    Best-effort: each table is guarded by table/column checks and wrapped
    in try/except so a minimal or legacy schema logs and continues.
    """
    counts: dict[str, int] = {}
    chunk_ids: list[object] = []
    other_tenant_chunks = False

    if _table_exists(conn, "memory_chunks"):
        try:
            chunks_has_tenant = _has_column(conn, "memory_chunks", "tenant_id")
            sel_sql = "SELECT id FROM memory_chunks WHERE parent_id = ?"
            sel_params: list[object] = [note_id]
            if tenant_id is not None and chunks_has_tenant:
                sel_sql += " AND tenant_id = ?"
                sel_params.append(tenant_id)
                other_tenant_chunks = (
                    conn.execute(
                        "SELECT 1 FROM memory_chunks "
                        "WHERE parent_id = ? AND COALESCE(tenant_id, 'default') != ? LIMIT 1",
                        (note_id, tenant_id),
                    ).fetchone()
                    is not None
                )
            chunk_ids = [r[0] for r in conn.execute(sel_sql, sel_params).fetchall()]
        except Exception as exc:
            logger.warning("remove memory_chunks(%s) fetch ids: %r", note_id, exc)

    # Delete chunk vec keys before chunk embeddings (FK order), and before
    # deleting memory_chunks so chunk_ids remain resolvable.
    for table in ("memory_chunk_vec_keys", "memory_chunk_embeddings"):
        if not _table_exists(conn, table):
            continue
        deleted = 0
        try:
            tbl_has_tenant = tenant_id is not None and _has_column(conn, table, "tenant_id")
            if chunk_ids and _has_column(conn, table, "chunk_id"):
                for batch in _iter_chunks(chunk_ids, 900):
                    ph = ",".join("?" for _ in batch)
                    sql = f"DELETE FROM {table} WHERE chunk_id IN ({ph})"
                    params: list[object] = list(batch)
                    if tbl_has_tenant:
                        sql += " AND tenant_id = ?"
                        params.append(tenant_id)
                    cur = conn.execute(sql, params)
                    deleted += int(cur.rowcount or 0)
            if _has_column(conn, table, "parent_id") and (tbl_has_tenant or not other_tenant_chunks):
                sql = f"DELETE FROM {table} WHERE parent_id = ?"
                params = [note_id]
                if tbl_has_tenant:
                    sql += " AND tenant_id = ?"
                    params.append(tenant_id)
                cur = conn.execute(sql, params)
                deleted += int(cur.rowcount or 0)
            counts[table] = deleted
        except Exception as exc:
            logger.warning("remove %s(%s): %r", table, note_id, exc)

    for table, col in (
        ("memory_chunks", "parent_id"),
        ("memory_embeddings", "memory_id"),
        ("memory_vec_keys", "memory_id"),
    ):
        if not _table_exists(conn, table):
            continue
        try:
            sql = f"DELETE FROM {table} WHERE {col} = ?"
            params = [note_id]
            if tenant_id is not None and _has_column(conn, table, "tenant_id"):
                sql += " AND tenant_id = ?"
                params.append(tenant_id)
            cur = conn.execute(sql, params)
            counts[table] = int(cur.rowcount or 0)
        except Exception as exc:
            logger.warning("remove %s(%s): %r", table, note_id, exc)
    return counts


def remove_kg_facts_selective(
    conn: AnyConnection,
    note_id: str,
    preserve_ids: set,
    tenant_id: str | None = None,
    preserve_backlink_targets: set | None = None,
) -> dict[str, int]:
    """Remove kg_facts for note_id, preserving rows whose IDs are in preserve_ids.

    Sprint 1.1: Used during UPDATE-style saga rollback to preserve
    pre-existing kg_facts from before the update. Scoped by *tenant_id*
    when provided and preserves unrelated factless edges.
    """
    counts: dict[str, int] = {}
    fact_has_tenant = tenant_id is not None and _has_column(conn, "kg_facts", "tenant_id")
    ent_exists = _table_exists(conn, "kg_entities")
    ent_has_tenant = ent_exists and tenant_id is not None and _has_column(conn, "kg_entities", "tenant_id")
    edge_has_tenant = _table_exists(conn, "kg_edges") and tenant_id is not None and _has_column(conn, "kg_edges", "tenant_id")

    affected_entity_ids: set[int] = set()
    affected_names: set[str] = set()
    if _table_exists(conn, "kg_facts"):
        try:
            sel_sql = "SELECT subject_entity_id, object_entity_id, subject, object FROM kg_facts WHERE source_memory = ?"
            sel_params: list[object] = [note_id]
            if preserve_ids:
                ph = ",".join("?" for _ in preserve_ids)
                sel_sql += f" AND id NOT IN ({ph})"
                sel_params.extend(preserve_ids)
            if fact_has_tenant:
                sel_sql += " AND tenant_id = ?"
                sel_params.append(tenant_id)
            for s_id, o_id, s_name, o_name in conn.execute(sel_sql, sel_params).fetchall():
                if s_id is not None:
                    affected_entity_ids.add(int(s_id))
                elif s_name:
                    affected_names.add(str(s_name))
                if o_id is not None:
                    affected_entity_ids.add(int(o_id))
                elif o_name:
                    affected_names.add(str(o_name))
        except Exception as exc:
            logger.warning("remove_kg_facts_selective(%s) collect: %r", note_id, exc)
    if ent_exists and affected_names:
        for chunk in _iter_chunks(affected_names, 900):
            ph = ",".join("?" for _ in chunk)
            n_params: list[object] = list(chunk)
            n_sql = f"SELECT id FROM kg_entities WHERE name IN ({ph})"
            if ent_has_tenant:
                n_sql += " AND tenant_id = ?"
                n_params.append(tenant_id)
            try:
                for (eid,) in conn.execute(n_sql, n_params).fetchall():
                    affected_entity_ids.add(int(eid))
            except Exception as exc:
                logger.warning("remove_kg_facts_selective(%s) resolve names: %r", note_id, exc)

    try:
        sql = "DELETE FROM kg_facts WHERE source_memory = ?"
        params: list[object] = [note_id]
        if preserve_ids:
            placeholders = ",".join("?" for _ in preserve_ids)
            sql += f" AND id NOT IN ({placeholders})"
            params.extend(preserve_ids)
        if fact_has_tenant:
            sql += " AND tenant_id = ?"
            params.append(tenant_id)
        cur = conn.execute(sql, params)
        counts["kg_facts"] = int(cur.rowcount or 0)
    except Exception as exc:
        logger.warning("remove_kg_facts_selective(%s): %r", note_id, exc)

    # UPDATE-style saga rollback: note still survives when preserve_ids is non-empty,
    # so keep its memory-typed entity, edges, and pre-existing backlinks intact.
    # When preserve_backlink_targets is explicitly provided (saga UPDATE rollback),
    # still drop newly added backlinks that were not in the pre-update snapshot.
    if preserve_ids:
        counts["kg_edges"] = 0
        counts["kg_entities"] = 0
        counts["kg_entity_crdt_append"] = 0
        counts["kg_edge_crdt_append"] = 0
        if preserve_backlink_targets is not None:
            counts["backlinks"] = remove_backlinks_selective(
                conn, note_id, preserve_backlink_targets, tenant_id=tenant_id
            )
        else:
            counts["backlinks"] = 0
        return counts

    # Collect memory-typed entities before deleting CRDT append rows or entities.
    memory_entity_ids: set[int] = set()
    if ent_exists:
        try:
            me_sql = "SELECT id FROM kg_entities WHERE name = ? AND entity_type = 'memory'"
            me_params: list[object] = [note_id]
            if ent_has_tenant:
                me_sql += " AND tenant_id = ?"
                me_params.append(tenant_id)
            for (eid,) in conn.execute(me_sql, me_params).fetchall():
                memory_entity_ids.add(int(eid))
        except Exception as exc:
            logger.warning("remove_kg_facts_selective(%s) collect entities: %r", note_id, exc)

    orphan_edge_ids = _find_orphaned_edges_for_entities(
        conn, affected_entity_ids, memory_entity_ids, tenant_id
    )
    ent_crdt_del, edge_crdt_del = _delete_crdt_append_rows(
        conn, memory_entity_ids, orphan_edge_ids, tenant_id
    )
    counts["kg_entity_crdt_append"] = ent_crdt_del
    counts["kg_edge_crdt_append"] = edge_crdt_del

    counts["kg_edges"] = 0
    if orphan_edge_ids and _table_exists(conn, "kg_edges"):
        for chunk in _iter_chunks(orphan_edge_ids, 900):
            try:
                ph = ",".join("?" for _ in chunk)
                e_params: list[object] = list(chunk)
                e_sql = f"DELETE FROM kg_edges WHERE id IN ({ph})"
                if edge_has_tenant:
                    e_sql += " AND tenant_id = ?"
                    e_params.append(tenant_id)
                cur = conn.execute(e_sql, e_params)
                counts["kg_edges"] += int(cur.rowcount or 0)
            except Exception as exc:
                logger.warning("remove_kg_facts_selective(%s) kg_edges: %r", note_id, exc)

    counts["kg_entities"] = 0
    if memory_entity_ids:
        for chunk in _iter_chunks(memory_entity_ids, 900):
            try:
                ph = ",".join("?" for _ in chunk)
                m_params: list[object] = list(chunk)
                m_sql = f"DELETE FROM kg_entities WHERE id IN ({ph})"
                if ent_has_tenant:
                    m_sql += " AND tenant_id = ?"
                    m_params.append(tenant_id)
                cur = conn.execute(m_sql, m_params)
                counts["kg_entities"] += int(cur.rowcount or 0)
            except Exception as exc:
                logger.warning("remove_kg_facts_selective(%s) kg_entities: %r", note_id, exc)

    if preserve_backlink_targets is not None:
        counts["backlinks"] = remove_backlinks_selective(
            conn, note_id, preserve_backlink_targets, tenant_id=tenant_id
        )
    else:
        counts["backlinks"] = remove_backlinks_for_note(conn, note_id, tenant_id=tenant_id)
    return counts


def remove_chunks_selective(
    conn: AnyConnection, note_id: str, preserve_ids: set
) -> dict[str, int]:
    """Remove memory_chunks for note_id, preserving rows whose IDs are in preserve_ids.

    Sprint 1.1: Used during UPDATE-style saga rollback to preserve
    pre-existing chunks from before the update.
    """
    counts: dict[str, int] = {}
    try:
        if preserve_ids:
            placeholders = ",".join("?" * len(preserve_ids))
            cur = conn.execute(
                f"DELETE FROM memory_chunks WHERE parent_id = ? AND id NOT IN ({placeholders})",
                [note_id] + list(preserve_ids),
            )
        else:
            cur = conn.execute("DELETE FROM memory_chunks WHERE parent_id = ?", (note_id,))
        counts["memory_chunks"] = int(cur.rowcount or 0)
    except Exception as exc:
        logger.warning("remove_chunks_selective(%s): %r", note_id, exc)
    return counts


def remove_embeddings_selective(
    conn: AnyConnection, note_id: str, preserve_ids: set
) -> dict[str, int]:
    """Remove memory_embeddings for note_id, preserving rows whose IDs are in preserve_ids.

    Sprint 1.1: Used during UPDATE-style saga rollback to preserve
    pre-existing embeddings from before the update.
    """
    counts: dict[str, int] = {}
    try:
        if preserve_ids:
            placeholders = ",".join("?" * len(preserve_ids))
            cur = conn.execute(
                f"DELETE FROM memory_embeddings WHERE memory_id = ? AND id NOT IN ({placeholders})",
                [note_id] + list(preserve_ids),
            )
        else:
            cur = conn.execute(
                "DELETE FROM memory_embeddings WHERE memory_id = ?", (note_id,)
            )
        counts["memory_embeddings"] = int(cur.rowcount or 0)
    except Exception as exc:
        logger.warning("remove_embeddings_selective(%s): %r", note_id, exc)
    return counts


def delete_memory_row(
    conn: AnyConnection, note_id: str, *, tenant_id: str | None = None
) -> int:
    """Delete a single row from ``memories`` and clean all dependent relations (Rule 14)."""
    cleanup_memory_relations(conn, note_id, tenant_id=tenant_id)
    remove_chunks_and_embeddings_for_note(conn, note_id, tenant_id=tenant_id)
    if tenant_id is not None:
        cur = conn.execute(
            "DELETE FROM memories WHERE id = ? AND tenant_id = ?",
            (note_id, tenant_id),
        )
    else:
        cur = conn.execute("DELETE FROM memories WHERE id = ?", (note_id,))
    return int(cur.rowcount or 0)


def _positive_rowcount(rc: object) -> int:
    """Normalize DB-API cursor ``rowcount`` to a non-negative integer."""
    if isinstance(rc, int) and not isinstance(rc, bool) and rc > 0:
        return rc
    return 0


def _prefix_to_range(prefix: str) -> tuple[str, str] | None:
    """Convert a simple ASCII-letter-free trailing-``%`` prefix to ``[low, high)``.

    Returns ``None`` when ``prefix`` is empty, does not end with ``%``, contains
    inner ``%``/``_``/``\\`` characters, contains ASCII letters (``A``-``Z`` /
    ``a``-``z``) whose SQLite ``LIKE`` matching is case-insensitive by default,
    contains any UTF-16 surrogate code point (``U+D800``..``U+DFFF``, including
    lone ``U+DFFF``), or when incrementing the final code point would overflow
    Unicode or enter the surrogate range.  Callers fall back to ``LIKE`` in
    those cases for 100% behavioral parity.
    """
    if not prefix or not prefix.endswith("%"):
        return None
    base = prefix[:-1]
    if not base or "%" in base or "_" in base or "\\" in base:
        return None
    if any(
        ("a" <= ch <= "z")
        or ("A" <= ch <= "Z")
        or (0xD800 <= ord(ch) <= 0xDFFF)
        for ch in base
    ):
        return None
    next_cp = ord(base[-1]) + 1
    if next_cp > 0x10FFFF or (0xD800 <= next_cp <= 0xDFFF):
        return None
    return (base, base[:-1] + chr(next_cp))


def delete_memories_by_id_prefix(
    conn: AnyConnection,
    prefix: str,
    *,
    tenant_id: str | None = None,
    escape: str | None = None,
) -> int:
    """Delete memories whose ``id`` starts with ``prefix`` and clean dependent rows (Rule 14).

    Uses a primary-key range seek (``id >= ? AND id < ?``) only when
    :func:`_prefix_to_range` guarantees 100% behavioral parity with SQLite's
    default ASCII case-insensitive ``LIKE`` (and ``escape`` is ``None``).
    All other patterns fall back to ``LIKE`` (with optional ``ESCAPE``).

    After cleaning dependent rows for matched IDs, deletes strictly those
    ``(id, tenant_id)`` tuples in chunked primary-key ``IN (...)`` batches —
    returning ``0`` immediately on a miss to avoid a redundant second scan and
    close the SELECT-to-DELETE TOCTOU window.
    """
    if escape is not None and (not isinstance(escape, str) or len(escape) != 1):
        raise ValueError("escape must be a single character string or None")

    id_range = _prefix_to_range(prefix) if escape is None else None
    if id_range is not None:
        low, high = id_range
        if tenant_id is not None:
            target_rows = conn.execute(
                "SELECT id, tenant_id FROM memories WHERE id >= ? AND id < ? AND tenant_id = ?",
                (low, high, tenant_id),
            ).fetchall()
        else:
            target_rows = conn.execute(
                "SELECT id, tenant_id FROM memories WHERE id >= ? AND id < ?",
                (low, high),
            ).fetchall()
    elif escape is not None:
        if tenant_id is not None:
            target_rows = conn.execute(
                "SELECT id, tenant_id FROM memories WHERE id LIKE ? ESCAPE ? AND tenant_id = ?",
                (prefix, escape, tenant_id),
            ).fetchall()
        else:
            target_rows = conn.execute(
                "SELECT id, tenant_id FROM memories WHERE id LIKE ? ESCAPE ?",
                (prefix, escape),
            ).fetchall()
    elif tenant_id is not None:
        target_rows = conn.execute(
            "SELECT id, tenant_id FROM memories WHERE id LIKE ? AND tenant_id = ?",
            (prefix, tenant_id),
        ).fetchall()
    else:
        target_rows = conn.execute(
            "SELECT id, tenant_id FROM memories WHERE id LIKE ?",
            (prefix,),
        ).fetchall()

    if not target_rows:
        return 0

    for row_id, row_tenant in target_rows:
        eff_t = tenant_id if tenant_id is not None else row_tenant
        cleanup_memory_relations(conn, row_id, tenant_id=eff_t)
        remove_chunks_and_embeddings_for_note(conn, row_id, tenant_id=eff_t)

    # Delete strictly the cleaned (id, tenant_id) rows via PK IN (...) batches
    # (no redundant second range/LIKE scan, no SELECT->DELETE TOCTOU window).
    deleted = 0
    chunk_size = 500
    if tenant_id is not None:
        ids = [row_id for row_id, _ in target_rows]
        for i in range(0, len(ids), chunk_size):
            batch = ids[i : i + chunk_size]
            ph = ",".join("?" for _ in batch)
            cur = conn.execute(
                f"DELETE FROM memories WHERE id IN ({ph}) AND tenant_id = ?",
                (*batch, tenant_id),
            )
            deleted += _positive_rowcount(cur.rowcount)
    else:
        by_tenant: dict[str | None, list[str]] = {}
        for row_id, row_tenant in target_rows:
            by_tenant.setdefault(row_tenant, []).append(row_id)
        for row_tenant, ids in by_tenant.items():
            for i in range(0, len(ids), chunk_size):
                batch = ids[i : i + chunk_size]
                ph = ",".join("?" for _ in batch)
                if row_tenant is None:
                    cur = conn.execute(
                        f"DELETE FROM memories WHERE id IN ({ph}) AND tenant_id IS NULL",
                        batch,
                    )
                else:
                    cur = conn.execute(
                        f"DELETE FROM memories WHERE id IN ({ph}) AND tenant_id = ?",
                        (*batch, row_tenant),
                    )
                deleted += _positive_rowcount(cur.rowcount)
    return deleted


def delete_memories_by_source_prefix(
    conn: AnyConnection,
    prefixes: tuple[str, ...],
    *,
    tenant_id: str | None = None,
    tenant_scoped: bool = False,
) -> int:
    """Delete memories whose ``source_file`` matches any LIKE prefix and clean dependent rows."""
    if not prefixes:
        return 0
    like_sql = " OR ".join("source_file LIKE ?" for _ in prefixes)
    params: list[object] = list(prefixes)
    where = f"({like_sql})"
    if tenant_id is not None:
        where += " AND tenant_id = ?"
        params.append(tenant_id)
    elif tenant_scoped:
        where += " AND tenant_id = tenant_id()"
    target_rows = conn.execute(
        f"SELECT id, tenant_id FROM memories WHERE {where}",
        params,
    ).fetchall()
    for row_id, row_tenant in target_rows:
        eff_t = tenant_id if tenant_id is not None else row_tenant
        cleanup_memory_relations(conn, row_id, tenant_id=eff_t)
        remove_chunks_and_embeddings_for_note(conn, row_id, tenant_id=eff_t)
    cur = conn.execute(f"DELETE FROM memories WHERE {where}", params)
    return int(cur.rowcount or 0)


def cleanup_orphaned_kg_rows(
    conn: AnyConnection,
    *,
    dry_run: bool = False,
    tenant_id: str | None = None,
) -> dict[str, int | str]:
    """Remove KG facts, edges, and entities orphaned from live memories.

    Deletes CRDT append log rows BEFORE parent edges/entities (F-020),
    checks both subject/object IDs and names so live object-only entities
    survive, and scopes by *tenant_id* when provided.
    """
    stats: dict[str, int | str] = {}
    fact_has_tenant = tenant_id is not None and _has_column(conn, "kg_facts", "tenant_id")
    edge_has_tenant = tenant_id is not None and _has_column(conn, "kg_edges", "tenant_id")
    ent_has_tenant = tenant_id is not None and _has_column(conn, "kg_entities", "tenant_id")

    try:
        f_where = "NOT EXISTS (SELECT 1 FROM memories m WHERE m.id = f.source_memory"
        f_params: list[object] = []
        if fact_has_tenant:
            f_where += " AND m.tenant_id = f.tenant_id) AND f.tenant_id = ?"
            f_params.append(tenant_id)
        else:
            f_where += ")"
        row = conn.execute(
            f"SELECT COUNT(*) FROM kg_facts f WHERE {f_where}",
            f_params,
        ).fetchone()
        orphaned_facts = int(row[0]) if row else 0
        if orphaned_facts > 0 and not dry_run:
            conn.execute(
                f"DELETE FROM kg_facts WHERE id IN (SELECT f.id FROM kg_facts f WHERE {f_where})",
                f_params,
            )
        stats["orphaned_kg_facts"] = orphaned_facts
    except sqlite3.OperationalError:
        stats["orphaned_kg_facts"] = "no table"

    try:
        e_where = (
            "(NOT EXISTS (SELECT 1 FROM kg_entities ent WHERE ent.id = e.source_id"
            + (" AND ent.tenant_id = e.tenant_id)" if edge_has_tenant else ")")
            + " OR NOT EXISTS (SELECT 1 FROM kg_entities ent WHERE ent.id = e.target_id"
            + (" AND ent.tenant_id = e.tenant_id))" if edge_has_tenant else "))")
        )
        e_params: list[object] = []
        if edge_has_tenant:
            e_where += " AND e.tenant_id = ?"
            e_params.append(tenant_id)
        edge_rows = conn.execute(
            f"SELECT e.id FROM kg_edges e WHERE {e_where}",
            e_params,
        ).fetchall()
        orphan_edge_ids = {int(r[0]) for r in edge_rows}
        orphaned_edges = len(orphan_edge_ids)
        if orphaned_edges > 0 and not dry_run:
            _delete_crdt_append_rows(conn, set(), orphan_edge_ids, tenant_id)
            for chunk in _iter_chunks(orphan_edge_ids, 900):
                ph = ",".join("?" for _ in chunk)
                del_params: list[object] = list(chunk)
                del_sql = f"DELETE FROM kg_edges WHERE id IN ({ph})"
                if edge_has_tenant:
                    del_sql += " AND tenant_id = ?"
                    del_params.append(tenant_id)
                conn.execute(del_sql, del_params)
        stats["orphaned_kg_edges"] = orphaned_edges
    except sqlite3.OperationalError:
        stats["orphaned_kg_edges"] = "no table"

    try:
        has_subj_id = _has_column(conn, "kg_facts", "subject_entity_id")
        has_obj_id = _has_column(conn, "kg_facts", "object_entity_id")
        fact_ref_parts = ["f.subject = e.name", "f.object = e.name"]
        if has_subj_id:
            fact_ref_parts.append("f.subject_entity_id = e.id")
        if has_obj_id:
            fact_ref_parts.append("f.object_entity_id = e.id")
        fact_ref_sql = " OR ".join(fact_ref_parts)
        fact_tenant_join = " AND f.tenant_id = e.tenant_id" if ent_has_tenant and _has_column(conn, "kg_facts", "tenant_id") else ""
        edge_tenant_join = " AND e2.tenant_id = e.tenant_id" if ent_has_tenant and _has_column(conn, "kg_edges", "tenant_id") else ""
        ent_where = (
            f"NOT EXISTS (SELECT 1 FROM kg_edges e2 WHERE (e2.source_id = e.id OR e2.target_id = e.id){edge_tenant_join}) "
            f"AND NOT EXISTS (SELECT 1 FROM kg_facts f WHERE ({fact_ref_sql}){fact_tenant_join})"
        )
        ent_params: list[object] = []
        if ent_has_tenant:
            ent_where += " AND e.tenant_id = ?"
            ent_params.append(tenant_id)
        ent_rows = conn.execute(
            f"SELECT e.id FROM kg_entities e WHERE {ent_where}",
            ent_params,
        ).fetchall()
        orphan_entity_ids = {int(r[0]) for r in ent_rows}
        orphaned_entities = len(orphan_entity_ids)
        if orphaned_entities > 0 and not dry_run:
            _delete_crdt_append_rows(conn, orphan_entity_ids, set(), tenant_id)
            for chunk in _iter_chunks(orphan_entity_ids, 900):
                ph = ",".join("?" for _ in chunk)
                del_params = list(chunk)
                del_sql = f"DELETE FROM kg_entities WHERE id IN ({ph})"
                if ent_has_tenant:
                    del_sql += " AND tenant_id = ?"
                    del_params.append(tenant_id)
                conn.execute(del_sql, del_params)
        stats["orphaned_kg_entities"] = orphaned_entities
    except sqlite3.OperationalError:
        stats["orphaned_kg_entities"] = "no table"

    return stats


def _has_trigger(conn: AnyConnection, trigger_name: str) -> bool:
    """Return True if SQLite trigger *trigger_name* exists."""
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name=?",
            (trigger_name,),
        ).fetchone()
        is not None
    )


def _exec_delete_count(conn: AnyConnection, sql: str, params: list[Any] | tuple[Any, ...]) -> int:
    """Execute a DELETE/UPDATE statement and return non-negative rowcount."""
    cur = conn.execute(sql, params)
    return _positive_rowcount(cur.rowcount)


def collect_affected_kg_ids(
    conn: AnyConnection,
    memory_ids: list[str],
    tenant_id: str,
) -> dict[str, list[Any]]:
    """Collect KG fact/entity/edge IDs linked to *memory_ids* BEFORE deleting facts.

    Must run prior to deleting ``kg_facts`` so shared/private entity IDs and
    dependent ``entailment_chains`` / ``belief_assertions`` / ``kg_edges`` are
    captured accurately.
    """
    mem_ids = list(dict.fromkeys(str(m) for m in memory_ids if m))
    fact_ids: set[int] = set()
    entity_ids: set[int] = set()
    entity_names: set[str] = set()
    edge_ids: set[int] = set()

    if not mem_ids:
        return {"fact_ids": [], "entity_ids": [], "edge_ids": []}

    if _table_exists(conn, "kg_facts"):
        fact_has_tenant = _has_column(conn, "kg_facts", "tenant_id")
        has_subj_id = _has_column(conn, "kg_facts", "subject_entity_id")
        has_obj_id = _has_column(conn, "kg_facts", "object_entity_id")
        sel_cols = ["id"]
        if has_subj_id:
            sel_cols.append("subject_entity_id")
        if has_obj_id:
            sel_cols.append("object_entity_id")
        has_subj_name = _has_column(conn, "kg_facts", "subject")
        has_obj_name = _has_column(conn, "kg_facts", "object")
        if has_subj_name:
            sel_cols.append("subject")
        if has_obj_name:
            sel_cols.append("object")

        for chunk in _iter_chunks(mem_ids, 900):
            ph = ",".join("?" for _ in chunk)
            sql = f"SELECT {', '.join(sel_cols)} FROM kg_facts WHERE source_memory IN ({ph})"
            params: list[Any] = list(chunk)
            if fact_has_tenant and tenant_id:
                sql += " AND tenant_id = ?"
                params.append(tenant_id)
            try:
                for row in conn.execute(sql, params).fetchall():
                    idx = 0
                    fid = row[idx]
                    idx += 1
                    if fid is not None:
                        fact_ids.add(int(fid))
                    if has_subj_id:
                        sid = row[idx]
                        idx += 1
                        if sid is not None:
                            entity_ids.add(int(sid))
                    if has_obj_id:
                        oid = row[idx]
                        idx += 1
                        if oid is not None:
                            entity_ids.add(int(oid))
                    if has_subj_name:
                        sname = row[idx]
                        idx += 1
                        if sname:
                            entity_names.add(str(sname))
                    if has_obj_name:
                        oname = row[idx]
                        idx += 1
                        if oname:
                            entity_names.add(str(oname))
            except sqlite3.OperationalError as exc:
                logger.warning("collect_affected_kg_ids kg_facts: %r", exc)

    if _table_exists(conn, "kg_entities"):
        ent_has_tenant = _has_column(conn, "kg_entities", "tenant_id")
        if entity_names:
            for chunk in _iter_chunks(entity_names, 900):
                ph = ",".join("?" for _ in chunk)
                sql = f"SELECT id FROM kg_entities WHERE name IN ({ph})"
                params = list(chunk)
                if ent_has_tenant and tenant_id:
                    sql += " AND tenant_id = ?"
                    params.append(tenant_id)
                try:
                    for (eid,) in conn.execute(sql, params).fetchall():
                        entity_ids.add(int(eid))
                except sqlite3.OperationalError as exc:
                    logger.warning("collect_affected_kg_ids entity names: %r", exc)
        # Include memory-typed entities directly representing erased notes.
        if _has_column(conn, "kg_entities", "entity_type"):
            for chunk in _iter_chunks(mem_ids, 900):
                ph = ",".join("?" for _ in chunk)
                sql = f"SELECT id FROM kg_entities WHERE entity_type = 'memory' AND name IN ({ph})"
                params = list(chunk)
                if ent_has_tenant and tenant_id:
                    sql += " AND tenant_id = ?"
                    params.append(tenant_id)
                try:
                    for (eid,) in conn.execute(sql, params).fetchall():
                        entity_ids.add(int(eid))
                except sqlite3.OperationalError as exc:
                    logger.warning("collect_affected_kg_ids memory entities: %r", exc)

    if entity_ids and _table_exists(conn, "kg_edges"):
        edge_has_tenant = _has_column(conn, "kg_edges", "tenant_id")
        for chunk in _iter_chunks(entity_ids, 450):
            ph = ",".join("?" for _ in chunk)
            sql = f"SELECT id FROM kg_edges WHERE (source_id IN ({ph}) OR target_id IN ({ph}))"
            params = [*chunk, *chunk]
            if edge_has_tenant and tenant_id:
                sql += " AND tenant_id = ?"
                params.append(tenant_id)
            try:
                for (ed_id,) in conn.execute(sql, params).fetchall():
                    edge_ids.add(int(ed_id))
            except sqlite3.OperationalError as exc:
                logger.warning("collect_affected_kg_ids kg_edges: %r", exc)

    return {
        "fact_ids": sorted(fact_ids),
        "entity_ids": sorted(entity_ids),
        "edge_ids": sorted(edge_ids),
    }


def _has_fts_after_delete_trigger(
    conn: AnyConnection,
    parent_table: str,
    fts_table: str,
) -> bool:
    """Return True if *parent_table* has an AFTER DELETE trigger updating *fts_table*."""
    try:
        rows = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND tbl_name=?",
            (parent_table,),
        ).fetchall()
    except sqlite3.OperationalError:
        return False
    fts_low = fts_table.lower()
    for (sql,) in rows:
        if not sql:
            continue
        if fts_low in sql.lower() and re.search(r"\bAFTER\s+DELETE\b", sql, re.IGNORECASE):
            return True
    return False


def _is_external_content_fts_table(conn: AnyConnection, fts_table: str) -> bool:
    """Return True if *fts_table* was created with an external ``content=`` table."""
    try:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
            (fts_table,),
        ).fetchone()
    except sqlite3.OperationalError:
        return False
    if not row or not row[0]:
        return False
    return bool(re.search(r"\bcontent\s*=", str(row[0]), re.IGNORECASE))


def _json_contains_any(raw: object, needles: set[str]) -> bool:
    """Return True if *raw* (JSON string or text) strictly matches any token in *needles*.

    On valid JSON, performs exact DFS matching over parsed keys and scalar values
    and returns ``False`` on miss (never falls back to substring matching).
    Word/token-bounded regex fallback runs only when ``json.loads()`` raises.
    """
    if not raw or not needles:
        return False
    text = str(raw)
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        for n in needles:
            if not n:
                continue
            if re.search(rf"(?<![A-Za-z0-9_]){re.escape(n)}(?![A-Za-z0-9_])", text):
                return True
        return False
    stack: list[Any] = [parsed]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            stack.extend(cur.values())
            stack.extend(cur.keys())
        elif isinstance(cur, list):
            stack.extend(cur)
        elif cur is not None and str(cur) in needles:
            return True
    return False


def _untenant_json_matches(
    raw: object,
    tenant_id: str,
    mem_id_set: set[str],
    text_needles: set[str],
) -> bool:
    """Tenant-safe matcher for JSON payloads in tables without a ``tenant_id`` column.

    If the payload parses to a dict with ``tenant_id``, requires an exact match
    before checking *text_needles*. Otherwise matches only exact *mem_id_set*
    tokens (never bare subject strings across tenants).
    """
    if not raw:
        return False
    text = str(raw)
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return bool(mem_id_set) and _json_contains_any(text, mem_id_set)
    if isinstance(parsed, dict) and "tenant_id" in parsed:
        row_tid = parsed.get("tenant_id")
        if not isinstance(row_tid, str) or row_tid.strip() != tenant_id:
            return False
        return _json_contains_any(text, text_needles)
    if not mem_id_set:
        return False
    return _json_contains_any(text, mem_id_set)


def _delete_by_in(
    conn: AnyConnection,
    table: str,
    col: str,
    values: list[Any] | set[Any],
    *,
    tenant_id: str | None = None,
) -> int:
    """Delete rows from *table* matching ``col IN (values)`` with optional tenant scope."""
    if not values or not _table_exists(conn, table) or not _has_column(conn, table, col):
        return 0
    has_tid = tenant_id is not None and bool(tenant_id) and _has_column(conn, table, "tenant_id")
    total = 0
    for chunk in _iter_chunks(values, 900):
        ph = ",".join("?" for _ in chunk)
        sql = f"DELETE FROM {table} WHERE {col} IN ({ph})"
        params: list[Any] = list(chunk)
        if has_tid:
            sql += " AND tenant_id = ?"
            params.append(tenant_id)
        try:
            total += _exec_delete_count(conn, sql, params)
        except sqlite3.OperationalError as exc:
            logger.warning("purge_subject_derived_rows %s.%s: %r", table, col, exc)
    return total


def _fts_table_columns(conn: AnyConnection, fts_table: str) -> list[str]:
    try:
        cols = conn.execute(f"PRAGMA table_info({fts_table})").fetchall()
        return [str(c[1]) for c in cols if c[1]]
    except sqlite3.OperationalError:
        return []


def _delete_external_fts_pre_delete(
    conn: AnyConnection,
    fts_table: str,
    parent_table: str,
    target_rowids: list[int],
) -> tuple[int, bool]:
    """Delete *target_rowids* from external-content *fts_table* before parent delete.

    Returns ``(deleted_count, needs_rebuild)``.
    """
    if not target_rowids:
        return 0, False
    fts_cols = _fts_table_columns(conn, fts_table)
    parent_cols = set(_fts_table_columns(conn, parent_table))
    if not fts_cols or not all(c in parent_cols for c in fts_cols):
        return 0, True

    col_list = ", ".join(fts_cols)
    ph_cols = ", ".join("?" for _ in fts_cols)
    cnt = 0
    found_rowids: set[int] = set()
    for chunk in _iter_chunks(target_rowids, 900):
        ph = ",".join("?" for _ in chunk)
        try:
            rows = conn.execute(
                f"SELECT rowid, {col_list} FROM {parent_table} WHERE rowid IN ({ph})",
                list(chunk),
            ).fetchall()
            for row in rows:
                rid = int(row[0])
                found_rowids.add(rid)
                conn.execute(
                    f"INSERT INTO {fts_table}({fts_table}, rowid, {col_list}) "
                    f"VALUES('delete', ?, {ph_cols})",
                    [rid, *row[1:]],
                )
                cnt += 1
        except sqlite3.OperationalError as exc:
            logger.warning("purge_fts5_if_no_trigger %s delete cmd: %r", fts_table, exc)
            return cnt, True

    missing = set(target_rowids) - found_rowids
    if missing and _table_exists(conn, f"{fts_table}_docsize"):
        for chunk in _iter_chunks(sorted(missing), 900):
            ph = ",".join("?" for _ in chunk)
            try:
                hit = conn.execute(
                    f"SELECT 1 FROM {fts_table}_docsize WHERE id IN ({ph}) LIMIT 1",
                    list(chunk),
                ).fetchone()
                if hit is not None:
                    return cnt, True
            except sqlite3.OperationalError:
                return cnt, True
    return cnt, False


_DERIVED_FTS_PARENT_MAP: tuple[tuple[str, str], ...] = (
    ("memory_chunks_fts", "memory_chunks"),
    ("kg_entities_fts", "kg_entities"),
    ("kg_facts_fts", "kg_facts"),
    ("ui_state_inventory_fts", "ui_state_inventory"),
)


def rebuild_triggerless_fts5_after_delete(
    conn: AnyConnection,
    deleted_counts: dict[str, int] | None = None,
    *,
    force_tables: set[str] | None = None,
) -> dict[str, int]:
    """Rebuild or prune triggerless derived FTS5 tables AFTER parent row deletes.

    Detects ``AFTER DELETE`` triggers dynamically from ``sqlite_master`` by
    ``tbl_name``. External-content FTS5 tables cannot drop tokens via ``DELETE``
    after their content rows vanish, so this runs ``VALUES('rebuild')``.
    """
    rebuilt: dict[str, int] = {}
    forced = force_tables or set()

    if "memories_fts" in forced and _table_exists(conn, "memories_fts"):
        if not _has_fts_after_delete_trigger(conn, "memories", "memories_fts"):
            try:
                if _is_external_content_fts_table(conn, "memories_fts"):
                    conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('rebuild')")
                    rebuilt["memories_fts"] = 1
            except sqlite3.OperationalError as exc:
                logger.warning("rebuild_triggerless_fts5_after_delete memories_fts: %r", exc)

    for fts_table, parent_table in _DERIVED_FTS_PARENT_MAP:
        if not _table_exists(conn, fts_table):
            continue
        if _has_fts_after_delete_trigger(conn, parent_table, fts_table):
            continue
        should_run = (
            fts_table in forced
            or deleted_counts is None
            or deleted_counts.get(parent_table, 0) > 0
            or not _table_exists(conn, parent_table)
        )
        if not should_run:
            continue
        cnt = 0
        try:
            if not _table_exists(conn, parent_table):
                if _is_external_content_fts_table(conn, fts_table):
                    conn.execute(f"INSERT INTO {fts_table}({fts_table}) VALUES('delete-all')")
                else:
                    cnt += _exec_delete_count(conn, f"DELETE FROM {fts_table}", ())
                cnt = max(cnt, 1)
            elif _is_external_content_fts_table(conn, fts_table):
                conn.execute(f"INSERT INTO {fts_table}({fts_table}) VALUES('rebuild')")
                cnt = 1
            else:
                orphan_rows = conn.execute(
                    f"SELECT rowid FROM {fts_table} WHERE rowid NOT IN (SELECT rowid FROM {parent_table})"
                ).fetchall()
                orphan_ids = [int(r[0]) for r in orphan_rows]
                for chunk in _iter_chunks(orphan_ids, 900):
                    ph = ",".join("?" for _ in chunk)
                    cnt += _exec_delete_count(
                        conn,
                        f"DELETE FROM {fts_table} WHERE rowid IN ({ph})",
                        list(chunk),
                    )
        except sqlite3.OperationalError as exc:
            logger.warning("rebuild_triggerless_fts5_after_delete %s: %r", fts_table, exc)
        rebuilt[fts_table] = cnt

    return rebuilt


def purge_fts5_if_no_trigger(
    conn: AnyConnection,
    memory_ids: list[str],
    rowids: list[int] | None = None,
    *,
    rebuild_derived: bool = True,
    deferred_fts: set[str] | None = None,
) -> dict[str, int]:
    """Remove stale FTS5 rows when corresponding AFTER DELETE triggers are absent.

    For external-content ``memories_fts``, issues FTS5 ``'delete'`` commands
    pre-delete (while ``memories`` rows still exist) and falls back to
    ``'rebuild'`` if rowids are missing from the content table or still present
    in ``memories_fts_docsize``. For triggerless derived external-content FTS5
    tables, callers deleting derived rows afterward should invoke
    :func:`rebuild_triggerless_fts5_after_delete` post-delete.
    """
    deleted: dict[str, int] = {}
    mem_ids = list(dict.fromkeys(str(m) for m in memory_ids if m))

    # memories_fts
    if _table_exists(conn, "memories_fts") and not _has_fts_after_delete_trigger(
        conn, "memories", "memories_fts"
    ):
        target_rowids: list[int] = list(
            dict.fromkeys(int(r) for r in (rowids or []) if r is not None)
        )
        if not target_rowids and mem_ids and _table_exists(conn, "memories"):
            for chunk in _iter_chunks(mem_ids, 900):
                ph = ",".join("?" for _ in chunk)
                try:
                    rows = conn.execute(
                        f"SELECT rowid FROM memories WHERE id IN ({ph})",
                        list(chunk),
                    ).fetchall()
                    target_rowids.extend(int(r[0]) for r in rows)
                except sqlite3.OperationalError as exc:
                    logger.warning("purge_fts5_if_no_trigger memories rowids: %r", exc)
        cnt = 0
        if _is_external_content_fts_table(conn, "memories_fts"):
            cnt, needs_rebuild = _delete_external_fts_pre_delete(
                conn, "memories_fts", "memories", target_rowids
            )
            if needs_rebuild:
                if deferred_fts is not None:
                    deferred_fts.add("memories_fts")
                else:
                    try:
                        conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('rebuild')")
                        cnt = max(cnt, 1)
                    except sqlite3.OperationalError as exc:
                        logger.warning("purge_fts5_if_no_trigger memories_fts rebuild: %r", exc)
        else:
            for chunk in _iter_chunks(target_rowids, 900):
                ph = ",".join("?" for _ in chunk)
                try:
                    cnt += _exec_delete_count(
                        conn,
                        f"DELETE FROM memories_fts WHERE rowid IN ({ph})",
                        list(chunk),
                    )
                except sqlite3.OperationalError as exc:
                    logger.warning("purge_fts5_if_no_trigger memories_fts: %r", exc)
        deleted["memories_fts"] = cnt

    if rebuild_derived:
        rebuilt = rebuild_triggerless_fts5_after_delete(conn, deleted_counts=None)
        deleted.update(rebuilt)

    return deleted


def purge_subject_derived_rows(
    conn: AnyConnection,
    memory_ids: list[str],
    tenant_id: str,
    *,
    md_paths: list[str] | None = None,
    kg_ids: dict[str, list[Any]] | None = None,
    data_subject_sub: str | None = None,
) -> dict[str, int]:
    """Delete all subject/memory-derived rows in strict FK-safe order (Schema 92).

    Returns ``{table_name: rows_deleted}``. Every table is guarded with
    ``_table_exists`` and column checks so legacy schemas work cleanly.
    """
    counts: dict[str, int] = {}

    def _add(tbl: str, n: int) -> None:
        if n:
            counts[tbl] = counts.get(tbl, 0) + int(n)

    mem_ids = list(dict.fromkeys(str(m) for m in (memory_ids or []) if m))
    slug_ids = list(dict.fromkeys(m.split("/", 1)[-1] for m in mem_ids))
    bl_ids = list(dict.fromkeys(mem_ids + slug_ids))
    sub = data_subject_sub.strip() if isinstance(data_subject_sub, str) and data_subject_sub.strip() else None
    text_needles = set(mem_ids)
    if sub:
        text_needles.add(sub)

    if kg_ids is None:
        kg_ids = collect_affected_kg_ids(conn, mem_ids, tenant_id)
    fact_ids = [int(x) for x in kg_ids.get("fact_ids", []) if x is not None]
    fact_id_strs = {str(x) for x in fact_ids}
    entity_ids = {int(x) for x in kg_ids.get("entity_ids", []) if x is not None}
    # 1. entailment_chains (FK NO ACTION -> must delete BEFORE kg_facts)
    if fact_ids and _table_exists(conn, "entailment_chains"):
        _add(
            "entailment_chains",
            _delete_by_in(conn, "entailment_chains", "derived_fact_id", fact_ids, tenant_id=tenant_id),
        )
        if _has_column(conn, "entailment_chains", "source_fact_ids"):
            ec_has_tid = bool(tenant_id) and _has_column(conn, "entailment_chains", "tenant_id")
            sql = "SELECT id, source_fact_ids FROM entailment_chains"
            params: list[Any] = []
            if ec_has_tid:
                sql += " WHERE tenant_id = ?"
                params.append(tenant_id)
            ec_ids: list[Any] = []
            try:
                for row_id, src_json in conn.execute(sql, params).fetchall():
                    if _json_contains_any(src_json, fact_id_strs):
                        ec_ids.append(row_id)
            except sqlite3.OperationalError as exc:
                logger.warning("purge_subject_derived_rows entailment_chains scan: %r", exc)
            _add("entailment_chains", _delete_by_in(conn, "entailment_chains", "id", ec_ids, tenant_id=tenant_id))

    # 2. belief_review_queue & belief_assertions (BEFORE kg_facts)
    matching_belief_ids: set[Any] = set()
    if _table_exists(conn, "belief_assertions"):
        ba_has_tid = bool(tenant_id) and _has_column(conn, "belief_assertions", "tenant_id")
        if mem_ids and _has_column(conn, "belief_assertions", "memory_id"):
            for chunk in _iter_chunks(mem_ids, 900):
                ph = ",".join("?" for _ in chunk)
                sql = f"SELECT id FROM belief_assertions WHERE memory_id IN ({ph})"
                params = list(chunk)
                if ba_has_tid:
                    sql += " AND tenant_id = ?"
                    params.append(tenant_id)
                try:
                    matching_belief_ids.update(r[0] for r in conn.execute(sql, params).fetchall())
                except sqlite3.OperationalError as exc:
                    logger.warning("purge_subject_derived_rows belief_assertions mem: %r", exc)
        if fact_ids and _has_column(conn, "belief_assertions", "fact_id"):
            for chunk in _iter_chunks(fact_ids, 900):
                ph = ",".join("?" for _ in chunk)
                sql = f"SELECT id FROM belief_assertions WHERE fact_id IN ({ph})"
                params = list(chunk)
                if ba_has_tid:
                    sql += " AND tenant_id = ?"
                    params.append(tenant_id)
                try:
                    matching_belief_ids.update(r[0] for r in conn.execute(sql, params).fetchall())
                except sqlite3.OperationalError as exc:
                    logger.warning("purge_subject_derived_rows belief_assertions fact: %r", exc)

    if _table_exists(conn, "belief_review_queue"):
        _add(
            "belief_review_queue",
            _delete_by_in(conn, "belief_review_queue", "fact_id", fact_ids, tenant_id=tenant_id),
        )
        _add(
            "belief_review_queue",
            _delete_by_in(conn, "belief_review_queue", "belief_id", matching_belief_ids, tenant_id=tenant_id),
        )
    if _table_exists(conn, "belief_assertions"):
        _add(
            "belief_assertions",
            _delete_by_in(conn, "belief_assertions", "id", matching_belief_ids, tenant_id=tenant_id),
        )
        _add(
            "belief_assertions",
            _delete_by_in(conn, "belief_assertions", "memory_id", mem_ids, tenant_id=tenant_id),
        )
        _add(
            "belief_assertions",
            _delete_by_in(conn, "belief_assertions", "fact_id", fact_ids, tenant_id=tenant_id),
        )

    # 3 & 4. kg_facts, kg_fact_extraction_state, kg_extraction_stats
    # (CRDT append rows are deleted right before their orphaned parent edges/entities in steps 5 & 6
    # so shared cross-tenant entities retain their CRDT append history.)
    if mem_ids:
        _add("kg_facts", _delete_by_in(conn, "kg_facts", "source_memory", mem_ids, tenant_id=tenant_id))
        _add("kg_fact_extraction_state", _delete_by_in(conn, "kg_fact_extraction_state", "memory_id", mem_ids))
        _add("kg_extraction_stats", _delete_by_in(conn, "kg_extraction_stats", "memory_id", mem_ids))

    # 5. Tenant-scoped kg_edges: delete ONLY edges where tenant_id = ? and an endpoint entity
    # is no longer referenced by any surviving kg_facts (NULL-safe NOT EXISTS — never NOT IN!).
    memory_entity_ids: set[int] = set()
    if mem_ids and _table_exists(conn, "kg_entities") and _has_column(conn, "kg_entities", "entity_type"):
        ent_has_tid = bool(tenant_id) and _has_column(conn, "kg_entities", "tenant_id")
        for chunk in _iter_chunks(mem_ids, 900):
            ph = ",".join("?" for _ in chunk)
            sql = f"SELECT id FROM kg_entities WHERE entity_type = 'memory' AND name IN ({ph})"
            params = list(chunk)
            if ent_has_tid:
                sql += " AND tenant_id = ?"
                params.append(tenant_id)
            try:
                memory_entity_ids.update(int(r[0]) for r in conn.execute(sql, params).fetchall())
            except sqlite3.OperationalError as exc:
                logger.warning("purge_subject_derived_rows memory_entity_ids: %r", exc)

    orphan_edge_ids: set[int] = set()
    if entity_ids and _table_exists(conn, "kg_edges"):
        edge_has_tid = bool(tenant_id) and _has_column(conn, "kg_edges", "tenant_id")
        facts_exist = _table_exists(conn, "kg_facts")
        fact_has_tid = facts_exist and bool(tenant_id) and _has_column(conn, "kg_facts", "tenant_id")
        has_subj_id = facts_exist and _has_column(conn, "kg_facts", "subject_entity_id")
        has_obj_id = facts_exist and _has_column(conn, "kg_facts", "object_entity_id")
        entities_exist = _table_exists(conn, "kg_entities")

        # Identify which candidate entity_ids have zero surviving kg_facts (NULL-safe).
        unreferenced_eids: set[int] = set(memory_entity_ids)
        if facts_exist and entities_exist:
            ref_parts = ["(f.subject = e.name AND e.name IS NOT NULL)", "(f.object = e.name AND e.name IS NOT NULL)"]
            if has_subj_id:
                ref_parts.append("(f.subject_entity_id = e.id AND f.subject_entity_id IS NOT NULL)")
            if has_obj_id:
                ref_parts.append("(f.object_entity_id = e.id AND f.object_entity_id IS NOT NULL)")
            ref_sql = " OR ".join(ref_parts)
            ft_clause = " AND f.tenant_id = ?" if fact_has_tid else ""
            for chunk in _iter_chunks(entity_ids, 900):
                ph = ",".join("?" for _ in chunk)
                sql = (
                    f"SELECT e.id FROM kg_entities e WHERE e.id IN ({ph}) "
                    f"AND NOT EXISTS (SELECT 1 FROM kg_facts f WHERE ({ref_sql}){ft_clause})"
                )
                params = list(chunk)
                if fact_has_tid:
                    params.append(tenant_id)
                try:
                    unreferenced_eids.update(int(r[0]) for r in conn.execute(sql, params).fetchall())
                except sqlite3.OperationalError as exc:
                    logger.warning("purge_subject_derived_rows unreferenced_eids: %r", exc)
        else:
            unreferenced_eids.update(entity_ids)

        if unreferenced_eids:
            for chunk in _iter_chunks(unreferenced_eids, 450):
                ph = ",".join("?" for _ in chunk)
                sql = f"SELECT id FROM kg_edges WHERE (source_id IN ({ph}) OR target_id IN ({ph}))"
                params = [*chunk, *chunk]
                if edge_has_tid:
                    sql += " AND tenant_id = ?"
                    params.append(tenant_id)
                try:
                    orphan_edge_ids.update(int(r[0]) for r in conn.execute(sql, params).fetchall())
                except sqlite3.OperationalError as exc:
                    logger.warning("purge_subject_derived_rows orphan_edge_ids: %r", exc)

    # Delete CRDT append rows for orphan edges BEFORE dropping kg_edges
    if orphan_edge_ids:
        _, edge_app_del = _delete_crdt_append_rows(conn, set(), orphan_edge_ids, tenant_id)
        _add("kg_edge_crdt_append", edge_app_del)
        _add("kg_edge_crdt", _delete_by_in(conn, "kg_edge_crdt", "edge_id", orphan_edge_ids, tenant_id=tenant_id))
        _add("kg_edges", _delete_by_in(conn, "kg_edges", "id", orphan_edge_ids, tenant_id=tenant_id))

    # 6. Orphaned kg_entities (tenant-scoped, NULL-safe NOT EXISTS on both kg_facts & kg_edges)
    deleted_entity_names: set[str] = set()
    orphan_entity_ids: set[int] = set()
    if entity_ids and _table_exists(conn, "kg_entities"):
        ent_has_tid = bool(tenant_id) and _has_column(conn, "kg_entities", "tenant_id")
        facts_exist = _table_exists(conn, "kg_facts")
        edges_exist = _table_exists(conn, "kg_edges")
        has_subj_id = facts_exist and _has_column(conn, "kg_facts", "subject_entity_id")
        has_obj_id = facts_exist and _has_column(conn, "kg_facts", "object_entity_id")

        where_parts: list[str] = []
        if facts_exist:
            fact_refs = []
            if has_subj_id:
                fact_refs.append("(f.subject_entity_id = e.id AND f.subject_entity_id IS NOT NULL)")
            if has_obj_id:
                fact_refs.append("(f.object_entity_id = e.id AND f.object_entity_id IS NOT NULL)")
            if _has_column(conn, "kg_facts", "subject"):
                fact_refs.append("(f.subject = e.name AND e.name IS NOT NULL)")
            if _has_column(conn, "kg_facts", "object"):
                fact_refs.append("(f.object = e.name AND e.name IS NOT NULL)")
            if fact_refs:
                where_parts.append(f"NOT EXISTS (SELECT 1 FROM kg_facts f WHERE {' OR '.join(fact_refs)})")
        if edges_exist:
            # Check ALL surviving edges (across tenants) so shared entity IDs never orphan another tenant's edge.
            where_parts.append(
                "NOT EXISTS (SELECT 1 FROM kg_edges ed WHERE (ed.source_id = e.id OR ed.target_id = e.id))"
            )

        for chunk in _iter_chunks(entity_ids, 900):
            ph = ",".join("?" for _ in chunk)
            sql = f"SELECT e.id, e.name FROM kg_entities e WHERE e.id IN ({ph})"
            params = list(chunk)
            if ent_has_tid:
                sql += " AND e.tenant_id = ?"
                params.append(tenant_id)
            if where_parts:
                sql += " AND " + " AND ".join(where_parts)
            try:
                for eid, ename in conn.execute(sql, params).fetchall():
                    orphan_entity_ids.add(int(eid))
                    if ename:
                        deleted_entity_names.add(str(ename))
            except sqlite3.OperationalError as exc:
                logger.warning("purge_subject_derived_rows orphan_entity_ids: %r", exc)

        if orphan_entity_ids:
            ent_app_del, _ = _delete_crdt_append_rows(conn, orphan_entity_ids, set(), tenant_id)
            _add("kg_entity_crdt_append", ent_app_del)
            _add(
                "kg_entity_crdt",
                _delete_by_in(conn, "kg_entity_crdt", "entity_id", orphan_entity_ids, tenant_id=tenant_id),
            )
            if _table_exists(conn, "kg_entity_redirect"):
                _add(
                    "kg_entity_redirect",
                    _delete_by_in(conn, "kg_entity_redirect", "loser_id", orphan_entity_ids, tenant_id=tenant_id),
                )
                _add(
                    "kg_entity_redirect",
                    _delete_by_in(conn, "kg_entity_redirect", "winner_id", orphan_entity_ids, tenant_id=tenant_id),
                )
            _add("kg_entities", _delete_by_in(conn, "kg_entities", "id", orphan_entity_ids, tenant_id=tenant_id))

    # Scrub/invalidate graph_snapshots mentioning deleted entity names
    if deleted_entity_names and _table_exists(conn, "graph_snapshots"):
        gs_has_tid = bool(tenant_id) and _has_column(conn, "graph_snapshots", "tenant_id")
        sql = "SELECT id, top_entities, new_entities, removed_entities FROM graph_snapshots"
        params = []
        if gs_has_tid:
            sql += " WHERE tenant_id = ?"
            params.append(tenant_id)
        gs_ids: list[Any] = []
        try:
            for gid, top_e, new_e, rem_e in conn.execute(sql, params).fetchall():
                if (
                    _json_contains_any(top_e, deleted_entity_names)
                    or _json_contains_any(new_e, deleted_entity_names)
                    or _json_contains_any(rem_e, deleted_entity_names)
                ):
                    gs_ids.append(gid)
        except sqlite3.OperationalError as exc:
            logger.warning("purge_subject_derived_rows graph_snapshots: %r", exc)
        _add("graph_snapshots", _delete_by_in(conn, "graph_snapshots", "id", gs_ids, tenant_id=tenant_id))

    # 7. Chunks, embeddings, vec keys, sparse/late-interaction tokens, and HNSW BLOB invalidation
    mem_vec_removed = 0
    chunk_vec_removed = 0
    if mem_ids:
        _add("memory_chunks", _delete_by_in(conn, "memory_chunks", "parent_id", mem_ids))
        emb_del = _delete_by_in(conn, "memory_embeddings", "memory_id", mem_ids, tenant_id=tenant_id)
        vk_del = _delete_by_in(conn, "memory_vec_keys", "memory_id", mem_ids, tenant_id=tenant_id)
        _add("memory_embeddings", emb_del)
        _add("memory_vec_keys", vk_del)
        mem_vec_removed = emb_del + vk_del

        c_vk_del = _delete_by_in(conn, "memory_chunk_vec_keys", "parent_id", mem_ids)
        c_emb_del = _delete_by_in(conn, "memory_chunk_embeddings", "parent_id", mem_ids)
        _add("memory_chunk_vec_keys", c_vk_del)
        _add("memory_chunk_embeddings", c_emb_del)
        chunk_vec_removed = c_emb_del + c_vk_del

        _add("colbert_tokens", _delete_by_in(conn, "colbert_tokens", "memory_id", mem_ids, tenant_id=tenant_id))
        _add("splade_tokens", _delete_by_in(conn, "splade_tokens", "memory_id", mem_ids, tenant_id=tenant_id))

    if mem_vec_removed and _table_exists(conn, "memory_vec_idx"):
        try:
            _add("memory_vec_idx", _exec_delete_count(conn, "DELETE FROM memory_vec_idx", ()))
        except sqlite3.OperationalError as exc:
            logger.warning("purge_subject_derived_rows memory_vec_idx: %r", exc)
    if chunk_vec_removed and _table_exists(conn, "memory_chunk_vec_idx"):
        try:
            _add("memory_chunk_vec_idx", _exec_delete_count(conn, "DELETE FROM memory_chunk_vec_idx", ()))
        except sqlite3.OperationalError as exc:
            logger.warning("purge_subject_derived_rows memory_chunk_vec_idx: %r", exc)

    # 8. Backlinks (match BOTH full memory_id AND slug suffix on source_id and target_id)
    if bl_ids and _table_exists(conn, "backlinks"):
        _add("backlinks", _delete_by_in(conn, "backlinks", "source_id", bl_ids, tenant_id=tenant_id))
        _add("backlinks", _delete_by_in(conn, "backlinks", "target_id", bl_ids, tenant_id=tenant_id))

    # 9. CRDT, archive, revision log, outbox events
    if mem_ids:
        _add("memory_field_crdt", _delete_by_in(conn, "memory_field_crdt", "memory_id", mem_ids, tenant_id=tenant_id))
        _add("memory_archive", _delete_by_in(conn, "memory_archive", "id", mem_ids, tenant_id=tenant_id))
        _add("memory_revision_log", _delete_by_in(conn, "memory_revision_log", "memory_id", mem_ids))
        _add("memory_events", _delete_by_in(conn, "memory_events", "note_id", mem_ids))
    if sub and _table_exists(conn, "memory_archive") and _has_column(conn, "memory_archive", "data_subject_sub"):
        sql = "DELETE FROM memory_archive WHERE data_subject_sub = ?"
        params = [sub]
        if tenant_id and _has_column(conn, "memory_archive", "tenant_id"):
            sql += " AND tenant_id = ?"
            params.append(tenant_id)
        try:
            _add("memory_archive", _exec_delete_count(conn, sql, params))
        except sqlite3.OperationalError as exc:
            logger.warning("purge_subject_derived_rows memory_archive sub: %r", exc)

    # 10. Sessions & coordination FKs (NO ACTION!)
    if mem_ids:
        _add("thread_events", _delete_by_in(conn, "thread_events", "memory_id", mem_ids, tenant_id=tenant_id))
    if _table_exists(conn, "session_compaction_log"):
        if mem_ids:
            _add(
                "session_compaction_log",
                _delete_by_in(conn, "session_compaction_log", "summary_note_id", mem_ids, tenant_id=tenant_id),
            )
        if mem_ids and _has_column(conn, "session_compaction_log", "recovered_note_ids"):
            scl_has_tid = bool(tenant_id) and _has_column(conn, "session_compaction_log", "tenant_id")
            sql = "SELECT id, recovered_note_ids FROM session_compaction_log"
            params = []
            if scl_has_tid:
                sql += " WHERE tenant_id = ?"
                params.append(tenant_id)
            scl_ids: list[Any] = []
            try:
                for row_id, rec in conn.execute(sql, params).fetchall():
                    if _json_contains_any(rec, set(mem_ids)):
                        scl_ids.append(row_id)
            except sqlite3.OperationalError as exc:
                logger.warning("purge_subject_derived_rows session_compaction_log scan: %r", exc)
            _add(
                "session_compaction_log",
                _delete_by_in(conn, "session_compaction_log", "id", scl_ids, tenant_id=tenant_id),
            )

    sess_ids: set[Any] = set()
    if _table_exists(conn, "sessions"):
        s_has_tid = bool(tenant_id) and _has_column(conn, "sessions", "tenant_id")
        if mem_ids and _has_column(conn, "sessions", "summary_note_id"):
            for chunk in _iter_chunks(mem_ids, 900):
                ph = ",".join("?" for _ in chunk)
                sql = f"SELECT id FROM sessions WHERE summary_note_id IN ({ph})"
                params = list(chunk)
                if s_has_tid:
                    sql += " AND tenant_id = ?"
                    params.append(tenant_id)
                try:
                    sess_ids.update(r[0] for r in conn.execute(sql, params).fetchall())
                except sqlite3.OperationalError as exc:
                    logger.warning("purge_subject_derived_rows sessions mem: %r", exc)
        if sub and _has_column(conn, "sessions", "agent_id"):
            sql = "SELECT id FROM sessions WHERE agent_id = ?"
            params = [sub]
            if s_has_tid:
                sql += " AND tenant_id = ?"
                params.append(tenant_id)
            try:
                sess_ids.update(r[0] for r in conn.execute(sql, params).fetchall())
            except sqlite3.OperationalError as exc:
                logger.warning("purge_subject_derived_rows sessions agent: %r", exc)
    if sess_ids:
        _add("thread_events", _delete_by_in(conn, "thread_events", "session_id", sess_ids, tenant_id=tenant_id))
        _add("decision_threads", _delete_by_in(conn, "decision_threads", "session_id", sess_ids, tenant_id=tenant_id))
        _add(
            "session_compaction_log",
            _delete_by_in(conn, "session_compaction_log", "session_id", sess_ids, tenant_id=tenant_id),
        )
        _add("sessions", _delete_by_in(conn, "sessions", "id", sess_ids, tenant_id=tenant_id))

    if _table_exists(conn, "agent_messages"):
        if sub:
            _add("agent_messages", _delete_by_in(conn, "agent_messages", "from_agent", [sub], tenant_id=tenant_id))
            _add("agent_messages", _delete_by_in(conn, "agent_messages", "to_agent", [sub], tenant_id=tenant_id))
        if text_needles and _has_column(conn, "agent_messages", "payload"):
            am_has_tid = bool(tenant_id) and _has_column(conn, "agent_messages", "tenant_id")
            sql = "SELECT id, payload FROM agent_messages"
            params = []
            if am_has_tid:
                sql += " WHERE tenant_id = ?"
                params.append(tenant_id)
            am_ids: list[Any] = []
            try:
                for row_id, payload in conn.execute(sql, params).fetchall():
                    if _json_contains_any(payload, text_needles):
                        am_ids.append(row_id)
            except sqlite3.OperationalError as exc:
                logger.warning("purge_subject_derived_rows agent_messages scan: %r", exc)
            _add("agent_messages", _delete_by_in(conn, "agent_messages", "id", am_ids, tenant_id=tenant_id))

    if _table_exists(conn, "shared_tasks"):
        if sub:
            _add("shared_tasks", _delete_by_in(conn, "shared_tasks", "assigned_to", [sub], tenant_id=tenant_id))
            _add("shared_tasks", _delete_by_in(conn, "shared_tasks", "created_by", [sub], tenant_id=tenant_id))
        if mem_ids and _has_column(conn, "shared_tasks", "description"):
            st_has_tid = bool(tenant_id) and _has_column(conn, "shared_tasks", "tenant_id")
            sql = "SELECT id, description FROM shared_tasks"
            params = []
            if st_has_tid:
                sql += " WHERE tenant_id = ?"
                params.append(tenant_id)
            st_ids: list[Any] = []
            try:
                for row_id, desc in conn.execute(sql, params).fetchall():
                    if desc and any(m in str(desc) for m in mem_ids):
                        st_ids.append(row_id)
            except sqlite3.OperationalError as exc:
                logger.warning("purge_subject_derived_rows shared_tasks scan: %r", exc)
            _add("shared_tasks", _delete_by_in(conn, "shared_tasks", "id", st_ids, tenant_id=tenant_id))

    mem_id_set = set(mem_ids)
    if _table_exists(conn, "dead_letter_messages"):
        dl_has_tid = bool(tenant_id) and _has_column(conn, "dead_letter_messages", "tenant_id")
        if sub and dl_has_tid:
            _add(
                "dead_letter_messages",
                _delete_by_in(conn, "dead_letter_messages", "from_agent", [sub], tenant_id=tenant_id),
            )
            _add(
                "dead_letter_messages",
                _delete_by_in(conn, "dead_letter_messages", "to_agent", [sub], tenant_id=tenant_id),
            )
        if text_needles and _has_column(conn, "dead_letter_messages", "payload"):
            dl_ids: list[Any] = []
            sql = "SELECT id, payload FROM dead_letter_messages"
            params: list[Any] = []
            if dl_has_tid:
                sql += " WHERE tenant_id = ?"
                params.append(tenant_id)
            try:
                for row_id, payload in conn.execute(sql, params).fetchall():
                    matched = (
                        _json_contains_any(payload, text_needles)
                        if dl_has_tid
                        else _untenant_json_matches(payload, tenant_id, mem_id_set, text_needles)
                    )
                    if matched:
                        dl_ids.append(row_id)
            except sqlite3.OperationalError as exc:
                logger.warning("purge_subject_derived_rows dead_letter_messages scan: %r", exc)
            _add(
                "dead_letter_messages",
                _delete_by_in(conn, "dead_letter_messages", "id", dl_ids, tenant_id=tenant_id),
            )

    # 11. Derived / UI / Queue / Feedback / Access logs / file_mtimes
    if mem_ids:
        _add("shared_memories", _delete_by_in(conn, "shared_memories", "source_note_id", mem_ids, tenant_id=tenant_id))
        _add("memory_skills", _delete_by_in(conn, "memory_skills", "source_memory_id", mem_ids, tenant_id=tenant_id))
        _add(
            "ui_state_inventory",
            _delete_by_in(conn, "ui_state_inventory", "source_memory", mem_ids, tenant_id=tenant_id),
        )
        _add("answer_rerank_cache", _delete_by_in(conn, "answer_rerank_cache", "memory_id", mem_ids))
        _add("drift_alarms", _delete_by_in(conn, "drift_alarms", "memory_id", mem_ids, tenant_id=tenant_id))
        _add("memory_ctr_feedback", _delete_by_in(conn, "memory_ctr_feedback", "id", mem_ids))
        _add(
            "memory_search_interaction",
            _delete_by_in(conn, "memory_search_interaction", "memory_id", mem_ids, tenant_id=tenant_id),
        )
        _add("review_schedule", _delete_by_in(conn, "review_schedule", "memory_id", mem_ids, tenant_id=tenant_id))
        _add("user_access_log", _delete_by_in(conn, "user_access_log", "note_id", mem_ids, tenant_id=tenant_id))
        _add(
            "user_profile_access_log",
            _delete_by_in(conn, "user_profile_access_log", "note_id", mem_ids, tenant_id=tenant_id),
        )
        _add("arc_ghosts", _delete_by_in(conn, "arc_ghosts", "memory_id", mem_ids))

    if _table_exists(conn, "task_queue"):
        tq_has_tid = bool(tenant_id) and _has_column(conn, "task_queue", "tenant_id")
        if mem_ids:
            _add(
                "task_queue",
                _delete_by_in(conn, "task_queue", "source_note_id", mem_ids, tenant_id=tenant_id),
            )
        if text_needles and _has_column(conn, "task_queue", "payload"):
            tq_ids: list[Any] = []
            sql = "SELECT id, payload FROM task_queue"
            params = []
            if tq_has_tid:
                sql += " WHERE tenant_id = ?"
                params.append(tenant_id)
            try:
                for row_id, payload in conn.execute(sql, params).fetchall():
                    matched = (
                        _json_contains_any(payload, text_needles)
                        if tq_has_tid
                        else _untenant_json_matches(payload, tenant_id, mem_id_set, text_needles)
                    )
                    if matched:
                        tq_ids.append(row_id)
            except sqlite3.OperationalError as exc:
                logger.warning("purge_subject_derived_rows task_queue scan: %r", exc)
            _add(
                "task_queue",
                _delete_by_in(conn, "task_queue", "id", tq_ids, tenant_id=tenant_id),
            )

    if md_paths and _table_exists(conn, "file_mtimes"):
        norm_paths = list(dict.fromkeys(str(p) for p in md_paths if p))
        _add("file_mtimes", _delete_by_in(conn, "file_mtimes", "path", norm_paths))

    return counts


def delete_memories_by_ids(
    conn: AnyConnection,
    memory_ids: list[str],
    tenant_id: str,
) -> int:
    """Delete ``memories`` rows matching *memory_ids* scoped strictly to *tenant_id*.

    Centralised in ``save.cleanup`` (Rule 1 exempt) so callers such as
    ``infra/sync_server.py`` do not issue raw ``DELETE FROM memories`` SQL.
    """
    mem_ids = list(dict.fromkeys(str(m) for m in (memory_ids or []) if m))
    if not mem_ids or not _table_exists(conn, "memories"):
        return 0
    has_tid = bool(tenant_id) and _has_column(conn, "memories", "tenant_id")
    deleted = 0
    for chunk in _iter_chunks(mem_ids, 900):
        ph = ",".join("?" for _ in chunk)
        sql = f"DELETE FROM memories WHERE id IN ({ph})"
        params: list[Any] = list(chunk)
        if has_tid:
            sql += " AND tenant_id = ?"
            params.append(tenant_id)
        deleted += _exec_delete_count(conn, sql, params)
    return deleted
