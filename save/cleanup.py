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
]

import logging
import sqlite3
from typing import TYPE_CHECKING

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
