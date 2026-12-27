"""Backlink generation functions for the save pipeline.

Extracted from save_pipeline.py (2026-06-20) as part of the god-module
decomposition. Contains:

- _auto_fts_backlinks: FTS5 content-overlap backlinks
- _auto_semantic_backlinks: embedding-space semantic edges in KG
- _auto_backlink_multi_part: "part-1/part-2/part-3" series backlinks

Behavior is identical to the inline versions. Re-exported from
save_pipeline for backward compat.
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from typing import Optional

from infra.memory_common import open_db, atomic_write
from save.cleanup import _has_column

logger = logging.getLogger(__name__)


def _resolve_backlink_tenant(db, tenant_id: str | None = None) -> str:
    """Resolve the active tenant_id for backlink writes."""
    if tenant_id and str(tenant_id).strip():
        return str(tenant_id).strip()
    try:
        row = db.execute("SELECT tenant_id()").fetchone()
        if row and row[0]:
            return str(row[0])
    except sqlite3.Error:
        pass
    return "default"


def insert_backlink(
    db,
    source_id: str,
    target_id: str,
    tenant_id: str | None = None,
    *,
    _has_tenant: bool | None = None,
) -> None:
    """Insert a directed backlink edge via the centralized save/backlinks module."""
    has_tenant = (
        _has_column(db, "backlinks", "tenant_id")
        if _has_tenant is None
        else _has_tenant
    )
    if has_tenant:
        eff_tenant = _resolve_backlink_tenant(db, tenant_id)
        db.execute(
            "INSERT OR IGNORE INTO backlinks (source_id, target_id, tenant_id) VALUES (?, ?, ?)",
            (source_id, target_id, eff_tenant),
        )
    else:
        db.execute(
            "INSERT OR IGNORE INTO backlinks (source_id, target_id) VALUES (?, ?)",
            (source_id, target_id),
        )


def _auto_fts_backlinks(
    db, note_id: str, content: str, max_links: int = 3, tenant_id: str | None = None
) -> None:
    """Create bidirectional backlinks based on FTS5 content overlap.

    Extracts significant terms from content, queries memories_fts for notes
    with shared terms, and inserts bidirectional backlinks into the backlinks
    table.  Does not modify any file on disk.
    """
    import re as _re

    try:
        words = _re.findall(r"\b[a-zA-Z]{3,}\b", content.lower())
        if not words:
            return
        search_terms = list(set(words))[:20]
        if not search_terms:
            return

        has_mem_tenant = _has_column(db, "memories", "tenant_id")
        has_backlink_tenant = _has_column(db, "backlinks", "tenant_id")
        eff_tenant = (
            _resolve_backlink_tenant(db, tenant_id)
            if (has_mem_tenant or has_backlink_tenant)
            else None
        )

        related: list[str] = []
        seen: set[str] = set()
        terms = search_terms[:5]
        combined_match = " OR ".join('"' + t.replace('"', '""') + '"' for t in terms)
        try:
            if has_mem_tenant:
                rows = db.execute(
                    """SELECT m.id
                       FROM memories_fts fts
                       JOIN memories m ON m.rowid = fts.rowid
                       WHERE memories_fts MATCH ?
                       AND m.id != ?
                       AND m.deleted_at IS NULL
                       AND m.tenant_id = ?
                       ORDER BY rank
                       LIMIT ?""",
                    (combined_match, note_id, eff_tenant, max_links),
                ).fetchall()
            else:
                rows = db.execute(
                    """SELECT m.id
                       FROM memories_fts fts
                       JOIN memories m ON m.rowid = fts.rowid
                       WHERE memories_fts MATCH ?
                       AND m.id != ?
                       AND m.deleted_at IS NULL
                       ORDER BY rank
                       LIMIT ?""",
                    (combined_match, note_id, max_links),
                ).fetchall()
            for (rid,) in rows:
                if rid not in seen:
                    seen.add(rid)
                    related.append(rid)
        except Exception:
            for term in terms:
                try:
                    safe_term = '"' + term.replace('"', '""') + '"'
                    if has_mem_tenant:
                        rows = db.execute(
                            """SELECT m.id
                               FROM memories_fts fts
                               JOIN memories m ON m.rowid = fts.rowid
                               WHERE memories_fts MATCH ?
                               AND m.id != ?
                               AND m.deleted_at IS NULL
                               AND m.tenant_id = ?
                               ORDER BY rank
                               LIMIT ?""",
                            (safe_term, note_id, eff_tenant, max_links),
                        ).fetchall()
                    else:
                        rows = db.execute(
                            """SELECT m.id
                               FROM memories_fts fts
                               JOIN memories m ON m.rowid = fts.rowid
                               WHERE memories_fts MATCH ?
                               AND m.id != ?
                               AND m.deleted_at IS NULL
                               ORDER BY rank
                               LIMIT ?""",
                            (safe_term, note_id, max_links),
                        ).fetchall()
                    for (rid,) in rows:
                        if rid not in seen:
                            seen.add(rid)
                            related.append(rid)
                except Exception:
                    logger.warning(
                        "FTS backlink search failed for term '%s' on note %s", term, note_id
                    )
                    continue

        if not related:
            return

        if has_backlink_tenant:
            bl_rows = []
            for target_id in related[:max_links]:
                bl_rows.append((note_id, target_id, eff_tenant))
                bl_rows.append((target_id, note_id, eff_tenant))
            db.executemany(
                "INSERT OR IGNORE INTO backlinks (source_id, target_id, tenant_id) VALUES (?, ?, ?)",
                bl_rows,
            )
        else:
            bl_rows_no_tenant = []
            for target_id in related[:max_links]:
                bl_rows_no_tenant.append((note_id, target_id))
                bl_rows_no_tenant.append((target_id, note_id))
            db.executemany(
                "INSERT OR IGNORE INTO backlinks (source_id, target_id) VALUES (?, ?)",
                bl_rows_no_tenant,
            )
    except Exception as e:
        logger.debug("Auto-FTS-backlinks skipped for %s: %s", note_id, e)


def _auto_semantic_backlinks(
    db,
    note_id: str,
    content: str,
    top_k: int = 5,
    db_path: str | None = None,
    *,
    include_fts: bool = False,
    tenant_id: str | None = None,
) -> None:
    """Create KG 'semantically_related' edges between this memory and its
    nearest neighbors in embedding space.

    When ``include_fts=True`` (explicitly set by background worker tasks), also
    runs deferred ``_auto_fts_backlinks`` before checking embeddings so
    ``defer_expensive=True`` saves still receive tenant-scoped FTS backlinks
    asynchronously without blocking the write transaction.

    Uses the usearch vector index (via ``EmbeddingSearch.search_by_vector``).
    Inserts bidirectional ``semantically_related`` edges into ``kg_edges``.

    The similarity threshold (0.30) is deliberately low to cast a wide net;
    the ranking pipeline's RRF fusion will surface the truly relevant ones.
    """
    if include_fts and content:
        eff_tenant = (
            str(tenant_id).strip()
            if tenant_id is not None and str(tenant_id).strip()
            else None
        )
        has_mem_tenant = False
        lookup_failed = False
        if eff_tenant is None:
            try:
                has_mem_tenant = _has_column(db, "memories", "tenant_id")
                if has_mem_tenant:
                    trow = db.execute(
                        "SELECT tenant_id FROM memories WHERE id = ? AND deleted_at IS NULL",
                        (note_id,),
                    ).fetchone()
                    if trow and trow[0]:
                        eff_tenant = str(trow[0]).strip() or None
            except sqlite3.Error as exc:
                lookup_failed = True
                logger.debug(
                    "Auto-FTS-backlinks tenant lookup failed for %s (fail-closed): %s",
                    note_id,
                    exc,
                )
        if lookup_failed or (has_mem_tenant and eff_tenant is None):
            logger.debug(
                "Auto-FTS-backlinks skipped for %s: tenant_id unavailable (fail-closed)",
                note_id,
            )
        else:
            _auto_fts_backlinks(db, note_id, content, tenant_id=eff_tenant)

    try:
        row = db.execute(
            "SELECT embedding FROM memory_embeddings WHERE memory_id = ?", (note_id,)
        ).fetchone()
        if not row:
            return
        import numpy as np

        query_vec = np.frombuffer(row[0], dtype=np.float32).astype(np.float32)
        if np.linalg.norm(query_vec) < 1e-8:
            return

        from infra._lazy_imports import get_embedding_search

        es = get_embedding_search()
        if not es._should_use_embedding_daemon():
            if es.model is None and not es._model_load_failed:
                es.wait_for_model(timeout_s=5.0)
            if es.model is None:
                return

        if db_path is None:
            db_path = db.execute("PRAGMA database_list").fetchone()[2]

        results = es.search_by_vector(query_vec, db_path, limit=top_k, db=db)
        if not results:
            return

        scores = [
            (r["id"], float(r["score"]))
            for r in results
            if r["score"] >= 0.30 and r["id"] != note_id
        ]
        if not scores:
            return
        # Query existing relation + memory entities first (earliest id ASC)
        # so migrated DBs without UNIQUE(name, entity_type) never duplicate rows
        # or overwrite canonical IDs with newly inserted NULL-fingerprint rows.
        mem_names = list(dict.fromkeys([note_id, *(tid for tid, _ in scores)]))
        has_kg_tenant = _has_column(db, "kg_entities", "tenant_id")
        sem_tenant: str | None = None
        if has_kg_tenant:
            sem_tenant = (
                str(tenant_id).strip()
                if tenant_id is not None and str(tenant_id).strip()
                else None
            )
            if sem_tenant is None and _has_column(db, "memories", "tenant_id"):
                try:
                    trow = db.execute(
                        "SELECT tenant_id FROM memories WHERE id = ?",
                        (note_id,),
                    ).fetchone()
                    if trow and trow[0]:
                        sem_tenant = str(trow[0]).strip() or None
                except sqlite3.Error:
                    pass
            if sem_tenant is None:
                sem_tenant = "default"

        rel_id = None
        mem_id_map: dict[str, int] = {}

        def _lookup_entities(target_names: list[str], include_rel: bool) -> None:
            nonlocal rel_id
            if not target_names and not include_rel:
                return
            if not target_names:
                if has_kg_tenant:
                    rows = db.execute(
                        "SELECT name, entity_type, id FROM kg_entities "
                        "WHERE tenant_id = ? AND entity_type = 'relation' "
                        "AND name = 'semantically_related' ORDER BY id ASC",
                        (sem_tenant,),
                    ).fetchall()
                else:
                    rows = db.execute(
                        "SELECT name, entity_type, id FROM kg_entities "
                        "WHERE entity_type = 'relation' "
                        "AND name = 'semantically_related' ORDER BY id ASC",
                    ).fetchall()
                for r_name, r_type, r_id in rows:
                    if r_type == "relation" and r_name == "semantically_related" and rel_id is None:
                        rel_id = r_id
                return
            for i in range(0, len(target_names), 499):
                chunk = target_names[i : i + 499]
                ph = ",".join("?" for _ in chunk)
                if include_rel and i == 0:
                    if has_kg_tenant:
                        sql = (
                            f"SELECT name, entity_type, id FROM kg_entities "
                            f"WHERE tenant_id = ? AND ("
                            f"(entity_type = 'relation' AND name = 'semantically_related') "
                            f"OR (entity_type = 'memory' AND name IN ({ph}))) "
                            f"ORDER BY id ASC"
                        )
                        params: list[object] = [sem_tenant, *chunk]
                    else:
                        sql = (
                            f"SELECT name, entity_type, id FROM kg_entities "
                            f"WHERE (entity_type = 'relation' AND name = 'semantically_related') "
                            f"OR (entity_type = 'memory' AND name IN ({ph})) "
                            f"ORDER BY id ASC"
                        )
                        params = list(chunk)
                else:
                    if has_kg_tenant:
                        sql = (
                            f"SELECT name, entity_type, id FROM kg_entities "
                            f"WHERE tenant_id = ? AND entity_type = 'memory' AND name IN ({ph}) "
                            f"ORDER BY id ASC"
                        )
                        params = [sem_tenant, *chunk]
                    else:
                        sql = (
                            f"SELECT name, entity_type, id FROM kg_entities "
                            f"WHERE entity_type = 'memory' AND name IN ({ph}) "
                            f"ORDER BY id ASC"
                        )
                        params = list(chunk)
                for r_name, r_type, r_id in db.execute(sql, params).fetchall():
                    if r_type == "relation" and r_name == "semantically_related":
                        if rel_id is None:
                            rel_id = r_id
                    elif r_type == "memory":
                        mem_id_map.setdefault(r_name, r_id)

        _lookup_entities(mem_names, include_rel=True)
        need_rel = rel_id is None
        missing_mems = [n for n in mem_names if n not in mem_id_map]
        if need_rel or missing_mems:
            if has_kg_tenant:
                entity_rows_t: list[tuple[str, str, str]] = []
                if need_rel:
                    entity_rows_t.append(("semantically_related", "relation", sem_tenant or "default"))
                entity_rows_t.extend((n, "memory", sem_tenant or "default") for n in missing_mems)
                db.executemany(
                    "INSERT OR IGNORE INTO kg_entities (name, entity_type, tenant_id) VALUES (?, ?, ?)",
                    entity_rows_t,
                )
            else:
                entity_rows: list[tuple[str, str]] = []
                if need_rel:
                    entity_rows.append(("semantically_related", "relation"))
                entity_rows.extend((n, "memory") for n in missing_mems)
                db.executemany(
                    "INSERT OR IGNORE INTO kg_entities (name, entity_type) VALUES (?, ?)",
                    entity_rows,
                )
            _lookup_entities(missing_mems, include_rel=need_rel)
        if rel_id is None:
            return
        src_id = mem_id_map.get(note_id)
        if src_id is None:
            return
        edge_rows = []
        edges_created = 0
        for target_id, score in scores:
            tgt_id = mem_id_map.get(target_id)
            if tgt_id is None:
                continue
            edge_rows.append((src_id, tgt_id, "semantically_related", score))
            edge_rows.append((tgt_id, src_id, "semantically_related", score))
            edges_created += 1
        if edge_rows:
            db.executemany(
                "INSERT OR IGNORE INTO kg_edges (source_id, target_id, relation, weight) VALUES (?, ?, ?, ?)",
                edge_rows,
            )
        if edges_created > 0:
            logger.debug(
                "Auto-backlinks: created %d semantic edges for %s",
                edges_created,
                note_id,
            )
    except Exception as e:
        logger.debug("Auto-semantic-backlinks skipped for %s: %s", note_id, e)


def _auto_backlink_multi_part(
    db_path: Path,
    note_id: str,
    category: str,
    title_slug: str,
    conn: Optional[sqlite3.Connection] = None,
) -> Optional[list]:
    """Auto-backlink multi-part memories (e.g., part-1, part-2, part-3).

    Detects if title_slug matches pattern like 'foo-part-N' or 'foo-part-N-of-M'
    and adds backlinks to all other parts in the same series.

    Memories table has no ``title_slug`` column — it is encoded in the
    ``id`` as ``{category}/{title_slug}``.  This function queries by ``id``
    LIKE pattern and extracts the slug from the ``id``.

    Behavior:
        * ``conn=None`` (legacy call): opens its own connection, does
          DB UPDATEs + ``.md`` writes + commit, returns ``None``.
        * ``conn`` provided (save_memory path): does DB UPDATEs only on
          the caller's connection.  Returns a list of ``(pid, new_content)``
          tuples for the caller to write to ``.md`` files *after* its
          DB transaction is committed, so a crash between the UPDATE and
          the .md write leaves DB and disk consistently un-done (the next
          saga step would roll both back together).

    Returns ``None`` for non-matching slugs (preserves the legacy
    "returns nothing" contract that mutation tests assert on).
    """
    import re

    match = re.match("^(.+)-part-(\\d+)(?:-of-(\\d+))?$", title_slug)
    if not match:
        return None
    base, part_num_str, total_str = match.groups()
    int(part_num_str)
    int(total_str) if total_str else None
    like_pattern = f"{category}/{base}-part-%"

    def _query(db):
        return db.execute(
            "SELECT id FROM tenant_memories WHERE id LIKE ?", (like_pattern,)
        ).fetchall()

    def _read_content(db, pid):
        row = db.execute(
            "SELECT content, tenant_id FROM tenant_memories WHERE id = ?", (pid,)
        ).fetchone()
        return (row[0], row[1]) if row else (None, None)

    def _write_content(db, pid, nc, row_tenant):
        if not isinstance(row_tenant, str) or not row_tenant.strip():
            return False
        # Direct tenant-scoped PK seek avoids tenant_memories INSTEAD OF UPDATE scan
        cur = db.execute(
            "UPDATE memories SET content = ? WHERE id = ? AND tenant_id = ?",
            (nc, pid, row_tenant),
        )
        rc = cur.rowcount
        return isinstance(rc, int) and not isinstance(rc, bool) and rc > 0

    if conn is not None:
        parts = _query(conn)
    else:
        with open_db(db_path) as db:
            parts = _query(db)
    if len(parts) < 2:
        return None
    siblings = []
    for (pid,) in parts:
        slug = pid.split("/", 1)[1] if "/" in pid else pid
        m = re.match("^(.+)-part-(\\d+)(?:-of-(\\d+))?$", slug)
        if m:
            pnum = int(m.group(2))
            siblings.append((pnum, pid, slug))
    if not siblings:
        return None
    siblings.sort(key=lambda x: x[0])
    sibling_ids = [f"[[{pid}]]" for _, pid, _ in siblings]
    prefix = f"**Part of:** {', '.join(sibling_ids)}\n\n"
    import re as _re

    _backlink_re = _re.compile("^\\*\\*Part of:\\*\\*.*?\\n\\n", _re.MULTILINE)
    if conn is not None:
        pending_writes: list[tuple[str, str]] = []
        for _, pid, _ in siblings:
            content, row_tenant = _read_content(conn, pid)
            if content is None:
                continue
            stripped = _backlink_re.sub("", content)
            new_content = prefix + stripped
            if new_content != content and _write_content(
                conn, pid, new_content, row_tenant
            ):
                pending_writes.append((pid, new_content))
        # Note: caller-provided conn means the caller owns the transaction
        # boundary. We do NOT commit here — the caller is responsible for
        # committing (or rolling back) the outer transaction.
        return pending_writes if pending_writes else None
    else:
        with open_db(db_path) as db:
            for _, pid, _ in siblings:
                content, row_tenant = _read_content(db, pid)
                if content is None:
                    continue
                stripped = _backlink_re.sub("", content)
                new_content = prefix + stripped
                if new_content != content and _write_content(
                    db, pid, new_content, row_tenant
                ):
                    _md_path = db_path.parent / f"{pid}.md"
                    if _md_path.exists():
                        atomic_write(_md_path, new_content, encoding="utf-8")
            db.commit()
        return None
