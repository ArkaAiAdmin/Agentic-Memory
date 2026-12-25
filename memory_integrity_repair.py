"""Repair and recovery operations for memory_integrity.

Separated from read-only diagnostics in ``memory_integrity.py`` (SIMP-010).
Contains zero raw content-table SQL writes (``repair_kg_orphans`` stays in
``memory_integrity.py`` to preserve Rule 1 AST ratchet locality).
"""

from __future__ import annotations

import logging
import re
import sqlite3
from pathlib import Path
from typing import Any

from infra.memory_common import open_db

logger = logging.getLogger(__name__)

_FTS5_CONTENT_RE = re.compile(
    r"\bcontent\s*=\s*(?:'([^']*)'|\"([^\"]*)\"|([^\s,)]+))",
    re.IGNORECASE,
)
_FTS5_CONTENT_ROWID_RE = re.compile(
    r"\bcontent_rowid\s*=\s*(?:'([^']+)'|\"([^\"]+)\"|([^\s,)]+))",
    re.IGNORECASE,
)


def _fts5_external_content_info(db: Any, fts_name: str) -> tuple[str, str | None, str]:
    """Return ``(content_mode, content_table, rowid_col)`` for an FTS5 table.

    ``content_mode`` is ``"external"``, ``"contentless"``, or ``"internal"``.
    """
    row = db.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
        (fts_name,),
    ).fetchone()
    if not row or not row[0]:
        return "internal", None, "rowid"
    sql = str(row[0])
    content_match = _FTS5_CONTENT_RE.search(sql)
    if not content_match:
        return "internal", None, "rowid"
    content_table = next((g for g in content_match.groups() if g is not None), "")
    if not content_table:
        # content='' denotes a contentless FTS5 table, not external content.
        return "contentless", None, "rowid"
    rowid_match = _FTS5_CONTENT_ROWID_RE.search(sql)
    rowid_col = (
        next((g for g in rowid_match.groups() if g is not None), "rowid")
        if rowid_match
        else "rowid"
    )
    return "external", content_table, rowid_col


def _diag():
    import memory_integrity as _mi
    return _mi


def repair_fts_drift(db_path: Path, *, dry_run: bool = False) -> dict[str, Any]:
    """Repair FTS5 drift by triggering an INSERT INTO fts(fts) VALUES('rebuild').

    Scenario 11 fix (2026-06-22): the FTS5 index can drift from the
    ``memories`` table if an FTS insert fails.  This function runs
    the standard rebuild (same as ``cron/cron_rebuild_fts.py``)
    and returns a report.

    Args:
        db_path: path to memory.db
        dry_run: if True, report what would be done without writing.

    Returns:
        dict with keys:
          - was_drifted (bool): True iff FTS5 was out of sync at the start
          - rebuild_ran (bool): True iff the rebuild command was issued
          - was_repaired (bool): True iff the post-rebuild FTS count == memories count
          - indexed_before (int): FTS count before
          - indexed_after (int): FTS count after
          - memories_count (int): memories row count
    """
    db_path = Path(db_path)
    result: dict[str, Any] = {
        "was_drifted": False,
        "rebuild_ran": False,
        "was_repaired": False,
        "indexed_before": 0,
        "indexed_after": 0,
        "memories_count": 0,
    }
    if not db_path.exists():
        return result
    with open_db(db_path, write=not dry_run) as db:
        tables = _diag()._get_table_names(db)
        if "memories" not in tables or "memories_fts" not in tables:
            return result
        mem_count = _diag()._get_memories_count(db)
        indexed = _diag()._get_fts_indexed_count(db, tables)
        result["memories_count"] = mem_count
        result["indexed_before"] = indexed or 0
        if indexed is None or mem_count == indexed:
            # No drift detected — nothing to do.
            return result
        result["was_drifted"] = True
        if dry_run:
            return result
        # Choose clearing strategy per FTS5 content mode:
        #   - external: clear via VALUES('delete-all') and repopulate active
        #     rows for soft-deletable sources (memories), or VALUES('rebuild')
        #     for unconditional external-content tables.
        #   - contentless (content=''): DELETE FROM raises OperationalError,
        #     so clear via VALUES('delete-all') and repopulate from source.
        #   - internal: DELETE FROM and repopulate from source (filtering out
        #     soft-deleted rows when rebuilding from memories).
        try:
            fts_tables = [
                row[0]
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND sql LIKE '%USING fts5%'"
                ).fetchall()
            ]
            for fts_name in fts_tables:
                content_mode, content_table, rowid_col = _fts5_external_content_info(
                    db, fts_name
                )
                # Prefer explicit content= target for external-content FTS5;
                # fall back to the ``<source>_fts`` naming convention.
                source = (
                    content_table
                    if content_mode == "external" and content_table
                    else fts_name[: -len("_fts")] if fts_name.endswith("_fts") else ""
                )
                if not source or source not in tables:
                    continue
                fts_cols = {
                    row[1]
                    for row in db.execute(f'PRAGMA table_info("{fts_name}")').fetchall()
                }
                source_cols = {
                    row[1]
                    for row in db.execute(f'PRAGMA table_info("{source}")').fetchall()
                }
                common = sorted(fts_cols & source_cols)
                if not common:
                    logger.warning(
                        "repair_fts_drift: %s has no columns in "
                        "common with %s; skipping",
                        fts_name,
                        source,
                    )
                    continue
                cols_sql = ", ".join(f'"{c}"' for c in common)
                where_clause = (
                    " WHERE deleted_at IS NULL"
                    if source == "memories" and "deleted_at" in source_cols
                    else ""
                )
                if content_mode == "external":
                    if source == "memories" and "deleted_at" in source_cols:
                        db.execute(
                            f'INSERT INTO "{fts_name}"("{fts_name}") '
                            "VALUES('delete-all')"
                        )
                        db.execute(
                            f'INSERT INTO "{fts_name}"(rowid, {cols_sql}) '
                            f'SELECT "{rowid_col}", {cols_sql} FROM "{source}"'
                            f"{where_clause}"
                        )
                    else:
                        db.execute(
                            f'INSERT INTO "{fts_name}"("{fts_name}") '
                            "VALUES('rebuild')"
                        )
                elif content_mode == "contentless":
                    db.execute(
                        f'INSERT INTO "{fts_name}"("{fts_name}") '
                        "VALUES('delete-all')"
                    )
                    db.execute(
                        f'INSERT INTO "{fts_name}"(rowid, {cols_sql}) '
                        f'SELECT "{rowid_col}", {cols_sql} FROM "{source}"'
                        f"{where_clause}"
                    )
                else:
                    db.execute(f'DELETE FROM "{fts_name}"')
                    db.execute(
                        f'INSERT INTO "{fts_name}"(rowid, {cols_sql}) '
                        f'SELECT rowid, {cols_sql} FROM "{source}"'
                        f"{where_clause}"
                    )
            db.commit()
            result["rebuild_ran"] = True
        except sqlite3.DatabaseError as e:
            logger.warning("repair_fts_drift: rebuild failed: %s", e)
            return result
        # Re-check.
        indexed_after = _diag()._get_fts_indexed_count(db, tables)
        result["indexed_after"] = indexed_after or 0
        result["was_repaired"] = (
            indexed_after is not None and indexed_after == mem_count
        )
    return result

def _rebuild_md_for_memory(orphan: dict[str, Any]) -> str:
    """Reconstruct the .md file body from the DB row.

    Mirrors the frontmatter format that ``_build_memory_file``
    writes — keeping the structure round-trippable is more
    important than prettiness, because the next save will
    re-serialise it anyway.
    """
    import json as _json

    lines: list[str] = ["---"]
    if orphan.get("created_at"):
        lines.append(f"created: {orphan['created_at']}")
    if orphan.get("updated_at"):
        lines.append(f"updated: {orphan['updated_at']}")
    if orphan.get("observed_at"):
        lines.append(f"observed_at: {orphan['observed_at']}")
    tags_str = ""
    if orphan.get("tags_json"):
        try:
            tags = _json.loads(orphan["tags_json"])
            if isinstance(tags, list):
                tags_str = ", ".join(str(t) for t in tags)
        except (ValueError, TypeError):
            pass
    lines.append(f"tags: [{tags_str}]")
    lines.append(f"pinned: {'true' if orphan.get('pinned') else 'false'}")
    lines.append("related: []")
    valid_from = orphan.get("created_at") or ""
    lines.append(f"valid_from: {valid_from}")
    lines.append("valid_to: null")
    lines.append("superseded_by: null")
    lines.append("---")
    lines.append("")
    lines.append(orphan.get("content", ""))
    return "\n".join(lines)

def recover_orphan_files(
    db_path: Path,
    memory_root: Path,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Re-create .md files for memories whose file is missing on disk.

    Scenario 7 fix (2026-06-22): the saga can crash between the DB
    upsert and the file write.  This function finds the resulting
    backward orphans and regenerates the .md files from the DB
    content (the DB is the canonical source of truth — the .md
    file is just a serialised view).

    Args:
        db_path: path to memory.db
        memory_root: path to the memory root (parent of category/
            subdirectories — the source_file is relative to this).
        dry_run: if True, report what would be recovered without
            writing any files.

    Returns:
        dict with keys:
          - recovered (list[str]): memory_ids whose file was re-created
          - failed (list[tuple[str, str]]): (memory_id, error) for failures
          - orphans (list[dict]): the full list of detected orphans
            (useful for callers that want to log or display)
    """
    db_path = Path(db_path)
    memory_root = Path(memory_root)
    recovered: list[str] = []
    failed: list[tuple[str, str]] = []
    if not db_path.exists():
        return {"recovered": [], "failed": [], "orphans": []}
    with open_db(db_path, write=False) as db:
        orphans = _diag().find_orphan_files(db, memory_root)
    for orphan in orphans:
        mid = orphan["memory_id"]
        md_path = Path(orphan["md_path"])
        body = _rebuild_md_for_memory(orphan)
        if dry_run:
            logger.info(
                "recover_orphan_files: would re-create %s (%d bytes)",
                md_path,
                len(body),
            )
            continue
        try:
            md_path.parent.mkdir(parents=True, exist_ok=True)
            # atomic_write lives in memory_common (re-exported at the
            # top of save_pipeline).  Importing here avoids a circular
            # import with memory_common at module-load time.
            from infra.memory_common import atomic_write

            atomic_write(md_path, body, encoding="utf-8")
            recovered.append(mid)
            logger.info(
                "recover_orphan_files: re-created %s for %s",
                md_path,
                mid,
            )
        except Exception as e:
            failed.append((mid, f"{type(e).__name__}: {e}"))
            logger.warning(
                "recover_orphan_files: failed to re-create %s: %s",
                md_path,
                e,
            )
    return {
        "recovered": recovered,
        "failed": failed,
        "orphans": orphans,
    }

def reap_forward_orphan_files(
    db_path: Path,
    memory_root: Path,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Delete .md files that have no corresponding memories row (W1).

    Safe to run at startup: a ``.md`` without a DB row is by definition
    not a real memory, so removing it cannot lose committed data.  The
    canonical DB row, if it exists, is untouched.
    """
    db_path = Path(db_path)
    memory_root = Path(memory_root)
    reaped: list[str] = []
    failed: list[tuple[str, str]] = []
    if not db_path.exists():
        return {"reaped": reaped, "failed": failed, "orphans": []}
    with open_db(db_path, write=False) as db:
        orphans = _diag().find_forward_orphan_files(db, memory_root)
    for orphan in orphans:
        p = Path(orphan["md_path"])
        if dry_run:
            logger.info("reap_forward_orphans: would delete %s", p)
            continue
        try:
            p.unlink()
            reaped.append(orphan["note_id"])
            logger.info("reap_forward_orphans: deleted %s", p)
        except Exception as e:
            failed.append((orphan["note_id"], f"{type(e).__name__}: {e}"))
            logger.warning("reap_forward_orphans: failed to delete %s: %s", p, e)
    return {"reaped": reaped, "failed": failed, "orphans": orphans}

def reconcile_orphan_files(
    db_path: Path,
    memory_root: Path,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Self-heal partial save state at startup (W1).

    Combines the two directions:
      * backward orphans (DB row, missing ``.md``) are re-created from
        the DB via ``recover_orphan_files``;
      * forward orphans (``.md`` on disk, no DB row — the crash window
        between the saga's file write and DB commit) are reaped.

    After this runs, no partial memory survives a crash: either the DB
    row and ``.md`` both exist, or neither does.
    """
    backward = _diag().recover_orphan_files(db_path, memory_root, dry_run=dry_run)
    forward = _diag().reap_forward_orphan_files(db_path, memory_root, dry_run=dry_run)
    return {
        "backward_recovered": backward.get("recovered", []),
        "backward_failed": backward.get("failed", []),
        "forward_reaped": forward.get("reaped", []),
        "forward_failed": forward.get("failed", []),
    }

def repair_vec_orphans(db_path: Path, *, dry_run: bool = False) -> dict[str, Any]:
    """Delete orphan memory_vec_keys and memory_embeddings rows.

    H2 fix (2026-07-29): the background worker's ``_check_and_reconcile_vec_drift``
    used to raw-DELETE these tables directly, bypassing the saga.  This helper
    centralises the cleanup behind ``open_db`` so the file-lock and write-lock
    are acquired properly, matching the ``repair_kg_orphans`` pattern.

    Args:
        db_path: path to memory.db
        dry_run: if True, report what would be deleted without writing.

    Returns:
        dict with keys:
          - was_orphaned (bool): True iff any orphan rows were found
          - deleted_vec_keys (int)
          - deleted_embeddings (int)
          - orphans (dict): the full per-table list of orphans
    """
    db_path = Path(db_path)
    result: dict[str, Any] = {
        "was_orphaned": False,
        "deleted_vec_keys": 0,
        "deleted_embeddings": 0,
        "orphans": {"memory_vec_keys": [], "memory_embeddings": []},
    }
    if not db_path.exists():
        return result
    with open_db(db_path, write=not dry_run) as db:
        vec_orphans = [
            row[0]
            for row in db.execute(
                "SELECT vk.memory_id FROM memory_vec_keys vk "
                "LEFT JOIN memories m ON m.id = vk.memory_id "
                "WHERE m.id IS NULL"
            ).fetchall()
        ]
        emb_orphans = [
            row[0]
            for row in db.execute(
                "SELECT e.memory_id FROM memory_embeddings e "
                "LEFT JOIN memories m ON m.id = e.memory_id "
                "WHERE m.id IS NULL"
            ).fetchall()
        ]
        result["orphans"] = {
            "memory_vec_keys": vec_orphans,
            "memory_embeddings": emb_orphans,
        }
        if not vec_orphans and not emb_orphans:
            return result
        result["was_orphaned"] = True
        if dry_run:
            return result
        try:
            if vec_orphans:
                placeholders = ",".join("?" for _ in vec_orphans)
                cur = db.execute(
                    f"DELETE FROM memory_vec_keys WHERE memory_id IN ({placeholders})",
                    vec_orphans,
                )
                result["deleted_vec_keys"] = int(cur.rowcount or 0)
        except sqlite3.DatabaseError as exc:
            logger.warning("repair_vec_orphans: vec_keys delete failed: %s", exc)
        try:
            if emb_orphans:
                placeholders = ",".join("?" for _ in emb_orphans)
                cur = db.execute(
                    f"DELETE FROM memory_embeddings WHERE memory_id IN ({placeholders})",
                    emb_orphans,
                )
                result["deleted_embeddings"] = int(cur.rowcount or 0)
        except sqlite3.DatabaseError as exc:
            logger.warning("repair_vec_orphans: embeddings delete failed: %s", exc)
        db.commit()
    return result


def repair_chunk_embedding_orphans(
    db_path: Path, *, dry_run: bool = False
) -> dict[str, Any]:
    """Delete orphan memory_chunk_embeddings and memory_chunk_vec_keys rows.

    Finds rows whose ``chunk_id`` is absent from ``memory_chunks`` and
    removes ``memory_chunk_vec_keys`` children first, then
    ``memory_chunk_embeddings`` rows.
    """
    db_path = Path(db_path)
    result: dict[str, Any] = {
        "was_orphaned": False,
        "deleted_chunk_vec_keys": 0,
        "deleted_chunk_embeddings": 0,
        "needs_chunk_vec_rebuild": False,
        "orphans": {"memory_chunk_vec_keys": [], "memory_chunk_embeddings": []},
    }
    if not db_path.exists():
        return result
    with open_db(db_path, write=not dry_run) as db:
        tables = _diag()._get_table_names(db)
        if "memory_chunks" not in tables:
            return result
        has_chunk_emb = "memory_chunk_embeddings" in tables
        has_chunk_vk = "memory_chunk_vec_keys" in tables
        if not has_chunk_emb and not has_chunk_vk:
            return result

        chunk_emb_orphans: list[int] = []
        chunk_vk_orphans: list[int] = []
        if has_chunk_emb:
            chunk_emb_orphans = [
                row[0]
                for row in db.execute(
                    "SELECT ce.chunk_id FROM memory_chunk_embeddings ce "
                    "LEFT JOIN memory_chunks c ON c.id = ce.chunk_id "
                    "WHERE c.id IS NULL"
                ).fetchall()
            ]
        if has_chunk_vk:
            chunk_vk_orphans = [
                row[0]
                for row in db.execute(
                    "SELECT DISTINCT vk.chunk_id FROM memory_chunk_vec_keys vk "
                    "LEFT JOIN memory_chunks c ON c.id = vk.chunk_id "
                    "WHERE c.id IS NULL"
                ).fetchall()
            ]

        result["orphans"] = {
            "memory_chunk_vec_keys": chunk_vk_orphans,
            "memory_chunk_embeddings": chunk_emb_orphans,
        }
        if not chunk_emb_orphans and not chunk_vk_orphans:
            return result
        result["was_orphaned"] = True
        if dry_run:
            return result

        try:
            if chunk_vk_orphans:
                for i in range(0, len(chunk_vk_orphans), 900):
                    batch = chunk_vk_orphans[i : i + 900]
                    placeholders = ",".join("?" for _ in batch)
                    cur = db.execute(
                        f"DELETE FROM memory_chunk_vec_keys WHERE chunk_id IN ({placeholders})",
                        batch,
                    )
                    result["deleted_chunk_vec_keys"] += int(cur.rowcount or 0)
        except sqlite3.DatabaseError as exc:
            logger.warning(
                "repair_chunk_embedding_orphans: chunk_vec_keys delete failed: %s", exc
            )
        try:
            if chunk_emb_orphans:
                for i in range(0, len(chunk_emb_orphans), 900):
                    batch = chunk_emb_orphans[i : i + 900]
                    placeholders = ",".join("?" for _ in batch)
                    cur = db.execute(
                        f"DELETE FROM memory_chunk_embeddings WHERE chunk_id IN ({placeholders})",
                        batch,
                    )
                    result["deleted_chunk_embeddings"] += int(cur.rowcount or 0)
        except sqlite3.DatabaseError as exc:
            logger.warning(
                "repair_chunk_embedding_orphans: chunk_embeddings delete failed: %s",
                exc,
            )
        result["needs_chunk_vec_rebuild"] = result["deleted_chunk_vec_keys"] > 0
        db.commit()
    return result
