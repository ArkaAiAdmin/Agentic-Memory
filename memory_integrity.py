"""Memory DB integrity checker.

Detects silent corruption in the agentic-memory SQLite database:
- Missing required tables (memories, backlinks)
- FTS5 index drift (external-content table out of sync with memories)
- Orphan backlinks / chunks (references to deleted memories)
- Orphan notes (memories with no backlinks)
- Missing .md files (saga recovery scenario)
- Supersession health (T3.5: fact-level temporal KG)
- Deep mode: PRAGMA integrity_check + foreign_key_check

Returns structured findings with severity (critical / warning / info / ok).

Scenario 7 fix (2026-06-22): the ``recover_orphan_files`` function
re-creates .md files for memories whose file is missing on disk
(e.g. the saga crashed between the DB upsert and the file write).
"""

from __future__ import annotations

import logging

__all__ = [
    "check_index_integrity",
    "main",
    "recover_orphan_files",
    "find_orphan_files",
    "repair_fts_drift",
    "find_kg_orphans",
    "repair_kg_orphans",
    "repair_vec_orphans",
    "repair_chunk_embedding_orphans",
]

import argparse
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

from infra.memory_common import open_db
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from infra.db import AnyConnection


logger = logging.getLogger(__name__)


_REQUIRED_TABLES = frozenset({"memories", "backlinks"})
_OPTIONAL_TABLES = frozenset({"memories_fts", "memory_chunks"})
_SEVERITY_RANK = {"critical": 0, "warning": 1, "info": 2, "ok": 3}


def _get_table_names(db: AnyConnection) -> set[str]:
    return {
        row[0]
        for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
        ).fetchall()
    }


def _get_memories_count(db: AnyConnection) -> int:
    """Count active (non-deleted) memories for FTS5 comparison."""
    try:
        cols = {row[1] for row in db.execute("PRAGMA table_info(memories)").fetchall()}
        if "deleted_at" in cols:
            row = db.execute(
                "SELECT COUNT(*) FROM memories WHERE deleted_at IS NULL"
            ).fetchone()
            if row is not None:
                return int(row[0])
    except sqlite3.DatabaseError:
        pass
    row = db.execute("SELECT COUNT(*) FROM memories").fetchone()
    if row is None:
        return 0
    return int(row[0])


def _get_fts_indexed_count(db: AnyConnection, tables: set[str]) -> int | None:
    """Count documents actually indexed in the FTS5 structure.

    For external-content FTS5, the virtual table's COUNT(*) and rowid
    both fall back to the content table, so they cannot reveal drift.
    The internal ``memories_fts_idx`` shadow table holds one row per
    indexed document and is the reliable signal.

    For non-external-content FTS5 (current), COUNT(*) on the virtual
    table directly returns the number of indexed documents.
    """
    if "memories_fts" not in tables:
        return None

    # Check if FTS5 uses external content
    try:
        sql_row = db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='memories_fts'"
        ).fetchone()
        if sql_row and sql_row[0]:
            create_sql = sql_row[0].lower()
            # Check for external content FTS5 (both quoted and unquoted)
            if "content=memories" in create_sql or "content='memories'" in create_sql:
                # External content FTS5 - use memories_fts_docsize (one row per indexed doc)
                if "memories_fts_docsize" in tables:
                    cnt = db.execute("SELECT COUNT(*) FROM memories_fts_docsize").fetchone()
                    return int(cnt[0]) if cnt else 0
                if "memories_fts_idx" in tables:
                    cnt = db.execute("SELECT COUNT(*) FROM memories_fts_idx").fetchone()
                    return int(cnt[0]) if cnt else 0
                return None
    except sqlite3.DatabaseError:
        pass

    # Non-external content FTS5 - virtual table COUNT(*) is accurate
    try:
        cnt = db.execute("SELECT COUNT(*) FROM memories_fts").fetchone()
        return int(cnt[0]) if cnt else 0
    except sqlite3.DatabaseError:
        return None


def _table_has_column(db: AnyConnection, table: str, column: str) -> bool:
    if not table or not table.replace("_", "").isalnum():
        return False
    if not column or not column.replace("_", "").isalnum():
        return False
    try:
        rows = db.execute(f"PRAGMA table_info({table})").fetchall()
    except sqlite3.DatabaseError:
        return False
    return any(row[1] == column for row in rows)


def _get_orphaned_backlinks(db: AnyConnection) -> list[dict[str, Any]]:
    """Find backlinks whose source_id no longer exists in memories.

    By design, target_id may refer to non-existent notes (wiki-style
    "red links"), so we only flag missing source_id.
    """
    try:
        rows = db.execute(
            """
            SELECT bl.source_id, bl.target_id
            FROM backlinks bl
            LEFT JOIN memories ms ON ms.id = bl.source_id AND ms.deleted_at IS NULL
            WHERE ms.id IS NULL
            """
        ).fetchall()
    except sqlite3.DatabaseError:
        return []

    if not rows:
        return []

    orphans: list[dict[str, Any]] = []
    for src, tgt in rows:
        orphans.append(
            {
                "id": f"orphan-backlink-{src}->{tgt}",
                "check": "orphan_backlinks",
                "severity": "warning",
                "message": (
                    f"Backlink source note {src!r} no longer exists (target {tgt!r})"
                ),
            }
        )
    return orphans


def _get_orphaned_chunks(
    db: AnyConnection, tables: set[str]
) -> list[dict[str, Any]]:
    if "memory_chunks" not in tables:
        return []
    if "memories" not in tables:
        return []
    if not _table_has_column(db, "memory_chunks", "parent_id"):
        return []
    try:
        rows = db.execute(
            """
            SELECT c.parent_id, c.chunk_idx
            FROM memory_chunks c
            LEFT JOIN memories m ON m.id = c.parent_id AND m.deleted_at IS NULL
            WHERE m.id IS NULL
            """
        ).fetchall()
    except sqlite3.DatabaseError:
        return []

    return [
        {
            "id": f"orphan-chunk-{note_id}-{chunk_idx}",
            "check": "orphan_chunks",
            "severity": "warning",
            "message": f"Chunk {chunk_idx} of note {note_id!r} has no memory",
        }
        for note_id, chunk_idx in rows
    ]


def _get_orphaned_notes(
    db: AnyConnection, tables: set[str]
) -> list[dict[str, Any]]:
    if "backlinks" not in tables:
        return []
    try:
        backlink_count_row = db.execute("SELECT COUNT(*) FROM backlinks").fetchone()
        backlink_count = int(backlink_count_row[0]) if backlink_count_row is not None else 0
    except sqlite3.DatabaseError:
        backlink_count = 0
    if backlink_count == 0:
        return []
    rows = db.execute(
        """
        SELECT m.id FROM memories m
        WHERE m.deleted_at IS NULL
        AND NOT EXISTS (
            SELECT 1 FROM backlinks b
            WHERE b.source_id = m.id OR b.target_id = m.id
        )
        """
    ).fetchall()

    return [
        {
            "id": f"orphan-note-{r[0]}",
            "check": "orphan_notes",
            "severity": "info",
            "message": f"Memory {r[0]!r} has no backlinks (most notes are unlinked — this is normal)",
        }
        for r in rows
    ]


def _check_fts5_mismatch(
    db: AnyConnection, tables: set[str]
) -> dict[str, Any] | None:
    if "memories" not in tables:
        return None
    if "memories_fts" not in tables:
        return None
    indexed = _get_fts_indexed_count(db, tables)
    if indexed is None:
        if "memories_fts" in tables and "memories_fts_idx" not in tables:
            try:
                row = db.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='memories_fts'"
                ).fetchone()
                if (
                    row
                    and row[0]
                    and (
                        "content=memories" in row[0].lower()
                        or "content='memories'" in row[0].lower()
                    )
                ):
                    return {
                        "id": "fts5-shadow-missing",
                        "check": "fts5_mismatch",
                        "severity": "warning",
                        "message": "FTS5 shadow table memories_fts_idx is missing — FTS index is likely corrupted",
                    }
            except sqlite3.DatabaseError:
                pass
        return None
    mem_count = _get_memories_count(db)
    if mem_count == indexed:
        return None
    return {
        "id": "fts5-mismatch",
        "check": "fts5_mismatch",
        "severity": "warning",
        "message": (f"FTS5 index has {indexed} documents but memories has {mem_count}"),
    }


def _check_vector_index_mismatch(
    db: AnyConnection, tables: set[str]
) -> dict[str, Any] | None:
    if "memories" not in tables:
        return None
    if "memory_vec_keys" not in tables:
        return None
    if "memory_vec_idx" not in tables:
        return None
    try:
        # If the vector index has never been built, don't flag a mismatch
        idx_exists_row = db.execute("SELECT 1 FROM memory_vec_idx WHERE id=1").fetchone()
        if not idx_exists_row:
            return None

        mem_cols = {
            r[1] for r in db.execute("PRAGMA table_info(memories)").fetchall()
        }
        if "category" in mem_cols:
            # Align vector-index policy with repair_unindexed: exclude ephemeral
            # auto_save rows (plus soft-deleted / empty rows when columns exist)
            # without deleting or mutating user memories.
            filters = ["COALESCE(m.category, '') != 'auto_save'"]
            if "deleted_at" in mem_cols:
                filters.append("m.deleted_at IS NULL")
            if "content" in mem_cols:
                filters.append("COALESCE(m.content, '') != ''")
            where_sql = " AND ".join(filters)
            mem_count_row = db.execute(
                f"SELECT COUNT(*) FROM memories m WHERE {where_sql}"
            ).fetchone()
            vec_keys_count_row = db.execute(
                "SELECT COUNT(*) FROM memory_vec_keys vk "
                f"INNER JOIN memories m ON m.id = vk.memory_id WHERE {where_sql}"
            ).fetchone()
        else:
            vec_keys_count_row = db.execute("SELECT COUNT(*) FROM memory_vec_keys").fetchone()
            mem_count_row = db.execute("SELECT COUNT(*) FROM memories").fetchone()
        vec_keys_count = int(vec_keys_count_row[0]) if vec_keys_count_row is not None else 0
        mem_count = int(mem_count_row[0]) if mem_count_row is not None else 0
        if vec_keys_count != mem_count:
            return {
                "id": "vector-index-mismatch",
                "check": "vector_index_mismatch",
                "severity": "warning",
                "message": (
                    f"Vector index has {vec_keys_count} keys but memories has {mem_count}"
                ),
            }
    except sqlite3.DatabaseError:
        pass
    return None


def _check_pragma_integrity(db: AnyConnection) -> list[dict[str, Any]]:
    try:
        db.execute("PRAGMA wal_checkpoint(PASSIVE)")
    except sqlite3.DatabaseError:
        pass
    try:
        rows = db.execute("PRAGMA integrity_check").fetchall()
    except sqlite3.DatabaseError as e:
        return [
            {
                "id": "db-corrupt",
                "check": "db_integrity",
                "severity": "critical",
                "message": f"PRAGMA integrity_check failed: {e}",
            }
        ]

    if len(rows) == 1 and rows[0][0] == "ok":
        return []

    findings: list[dict[str, Any]] = []
    for idx, row in enumerate(rows):
        if row[0] == "ok":
            continue
        findings.append(
            {
                "id": f"integrity-error-{idx}",
                "check": "db_integrity",
                "severity": "critical",
                "message": f"PRAGMA integrity_check: {row[0]}",
            }
        )
    return findings


def _check_fk_violations(db: AnyConnection) -> list[dict[str, Any]]:
    try:
        rows = db.execute("PRAGMA foreign_key_check").fetchall()
    except sqlite3.DatabaseError:
        return []

    findings: list[dict[str, Any]] = []
    for row in rows:
        findings.append(
            {
                "id": f"fk-violation-{row[0]}-{row[1]}-{row[2]}",
                "check": "foreign_keys",
                "severity": "critical",
                "message": (
                    f"FK violation in table {row[0]} rowid {row[1]} -> {row[2]}"
                ),
            }
        )
    return findings


def _check_supersession_health(
    db_path: str | Path,
    tables: set[str] | None = None,
) -> list[dict[str, Any]]:
    """T3.5: surface fact-level supersession health (temporal KG).

    Reports:
      * total superseded facts (info: expected to grow over time)
      * total superseding facts (info)
      * high-confidence contradictions (contradiction_score == 1.0) in
        the last 7 days (info: visible signal that the auto-detector
        is working)
      * a sample of the most recent 5 supersession events (info)

    These are reported as "info" severity, not warning — supersession
    IS the desired behavior of the temporal KG.  A warning would be
    raised if facts with contradiction_score < 0.5 were auto-applied
    (low confidence), but the current detector always uses 1.0
    (deterministic), so that case is impossible for now.

    Opens a separate read-only URI connection so this check works even
    when the live ``auto_save.py daemon`` holds the flock on the main
    DB.  SQLite's WAL mode allows concurrent readers alongside a
    single writer.
    """
    findings: list[dict[str, Any]] = []
    db_path = Path(db_path)
    if not db_path.exists():
        return findings
    if tables is not None and "kg_facts" not in tables:
        return findings
    try:
        ro_uri = f"file:{db_path}?mode=ro"
        with sqlite3.connect(ro_uri, uri=True) as db:
            resolved_tables = _get_table_names(db) if tables is None else tables
            if "kg_facts" not in resolved_tables:
                return findings

            total_superseded = db.execute(
                "SELECT COUNT(*) FROM kg_facts WHERE superseded_by IS NOT NULL"
            ).fetchone()[0]
            total_superseding = db.execute(
                "SELECT COUNT(*) FROM kg_facts WHERE supersedes IS NOT NULL"
            ).fetchone()[0]
            if total_superseded == 0 and total_superseding == 0:
                # No supersession activity — emit a single info finding so
                # the check is visible in --temporal-summary output.
                findings.append(
                    {
                        "id": "supersession-none",
                        "check": "temporal_supersession",
                        "severity": "info",
                        "message": (
                            "0 fact-level supersession events recorded "
                            "(temporal KG is clean)."
                        ),
                    }
                )
                return findings

            # Recent events (last 7 days, transaction_time)
            week_ago = time.time() - 7 * 86400
            recent = db.execute(
                "SELECT COUNT(*) FROM kg_facts "
                "WHERE superseded_by IS NOT NULL AND transaction_time > ?",
                (week_ago,),
            ).fetchone()[0]

            findings.append(
                {
                    "id": "supersession-totals",
                    "check": "temporal_supersession",
                    "severity": "info",
                    "message": (
                        f"Fact-level supersession: {total_superseded} "
                        f"superseded, {total_superseding} superseding; "
                        f"{recent} in last 7 days"
                    ),
                }
            )

            # Sample of the most recent 5 supersession events.
            rows = db.execute(
                "SELECT id, subject, predicate, object, superseded_by, "
                "       invalidation_reason, contradiction_score, "
                "       transaction_time "
                "FROM kg_facts WHERE superseded_by IS NOT NULL "
                "ORDER BY transaction_time DESC LIMIT 5"
            ).fetchall()
            for r in rows:
                findings.append(
                    {
                        "id": f"supersession-event-{r[0]}",
                        "check": "temporal_supersession",
                        "severity": "info",
                        "message": (
                            f"  fact {r[0]}: {r[1]} {r[2]} {r[3]!r} → "
                            f"superseded by {r[4]} "
                            f"(reason: {r[5] or '?'}, score: {r[6]})"
                        ),
                    }
                )
    except sqlite3.OperationalError as e:
        findings.append(
            {
                "id": "supersession-error",
                "check": "temporal_supersession",
                "severity": "warning",
                "message": f"Could not read supersession data: {e}",
            }
        )
    return findings


def temporal_summary(db_path: str | Path) -> dict[str, Any]:
    """T3.5: focused supersession stats for the --temporal-summary CLI.

    Returns a small dict suitable for printing; never raises on missing
    columns (pre-v18 DBs just return zero counts).

    Opens the DB in **read-only URI mode** so it never contends with the
    live ``auto_save.py daemon``'s flock.  This is safe because the
    function only reads (no writes) and SQLite's WAL mode allows
    concurrent readers alongside a single writer.
    """
    db_path = Path(db_path)
    summary: dict[str, Any] = {
        "schema_version": None,
        "facts_total": 0,
        "facts_with_event_time": 0,
        "facts_superseded": 0,
        "facts_superseding": 0,
        "supersessions_last_7d": 0,
        "supersessions_by_reason": {},
    }
    if not db_path.exists():
        return summary
    try:
        # Read-only URI bypasses the flock — WAL allows concurrent reads.
        ro_uri = f"file:{db_path}?mode=ro"
        with sqlite3.connect(ro_uri, uri=True) as db:
            summary["schema_version"] = db.execute(
                "SELECT version FROM schema_version"
            ).fetchone()[0]
            tables = _get_table_names(db)
            if "kg_facts" in tables:
                summary["facts_total"] = db.execute(
                    "SELECT COUNT(*) FROM kg_facts"
                ).fetchone()[0]
                summary["facts_with_event_time"] = db.execute(
                    "SELECT COUNT(*) FROM kg_facts WHERE event_time IS NOT NULL"
                ).fetchone()[0]
                summary["facts_superseded"] = db.execute(
                    "SELECT COUNT(*) FROM kg_facts WHERE superseded_by IS NOT NULL"
                ).fetchone()[0]
                summary["facts_superseding"] = db.execute(
                    "SELECT COUNT(*) FROM kg_facts WHERE supersedes IS NOT NULL"
                ).fetchone()[0]
                week_ago = time.time() - 7 * 86400
                summary["supersessions_last_7d"] = db.execute(
                    "SELECT COUNT(*) FROM kg_facts "
                    "WHERE superseded_by IS NOT NULL AND transaction_time > ?",
                    (week_ago,),
                ).fetchone()[0]
                # Group by reason for distribution visibility
                for row in db.execute(
                    "SELECT COALESCE(invalidation_reason, 'unknown') AS reason, "
                    "       COUNT(*) AS n "
                    "FROM kg_facts WHERE superseded_by IS NOT NULL "
                    "GROUP BY reason ORDER BY n DESC"
                ).fetchall():
                    summary["supersessions_by_reason"][row[0]] = row[1]
    except sqlite3.OperationalError as e:
        summary["error"] = str(e)
    return summary


def _format_summary(findings: list[dict[str, Any]]) -> str:
    critical_count = sum(1 for f in findings if f["severity"] == "critical")
    warning_count = sum(1 for f in findings if f["severity"] == "warning")
    if critical_count == 0 and warning_count == 0:
        return "OK"
    parts = [f"{critical_count} critical"]
    parts.append("1 warning" if warning_count == 1 else f"{warning_count} warnings")
    return " ".join(parts)


def _add_required_table_findings(
    tables: set[str], findings: list[dict[str, Any]]
) -> None:
    for req in _REQUIRED_TABLES:
        if req not in tables:
            findings.append(
                {
                    "id": f"missing-table-{req}",
                    "check": "required_tables",
                    "severity": "critical",
                    "message": f"Required table {req!r} is missing",
                }
            )


def _fetch_count(db: AnyConnection, sql: str, params: tuple[Any, ...] = ()) -> int:
    """Execute a COUNT(*) query and return its integer result (0 if empty)."""
    row = db.execute(sql, params).fetchone()
    return int(row[0]) if row is not None else 0


def _check_embedding_drift(
    db: AnyConnection, tables: set[str]
) -> list[dict[str, Any]]:
    """Detect memory_embeddings count, dimension, and mock-revision drift."""
    if "memory_embeddings" not in tables or "memories" not in tables:
        return []
    findings: list[dict[str, Any]] = []
    try:
        emb_count = _fetch_count(db, "SELECT COUNT(*) FROM memory_embeddings")
        vec_idx_dim: int | None = None
        has_vec_idx = False
        if "memory_vec_idx" in tables:
            row = db.execute("SELECT dim FROM memory_vec_idx WHERE id = 1").fetchone()
            if row is not None:
                has_vec_idx = True
                if row[0]:
                    vec_idx_dim = int(row[0])

        if (emb_count > 0 or has_vec_idx) and "memories" in tables:
            mem_cols = {
                r[1] for r in db.execute("PRAGMA table_info(memories)").fetchall()
            }
            has_deleted = "deleted_at" in mem_cols
            m_active = "m.deleted_at IS NULL" if has_deleted else "1=1"
            m_cat = (
                "AND COALESCE(m.category, '') != 'auto_save'"
                if "category" in mem_cols
                else ""
            )
            missing_cnt = _fetch_count(
                db,
                f"SELECT COUNT(*) FROM memories m "
                f"LEFT JOIN memory_embeddings e ON e.memory_id = m.id "
                f"WHERE {m_active} AND COALESCE(m.content, '') != '' {m_cat} "
                "AND e.memory_id IS NULL",
            )
            orphan_where = (
                "m.id IS NULL OR m.deleted_at IS NOT NULL"
                if has_deleted
                else "m.id IS NULL"
            )
            orphan_cnt = _fetch_count(
                db,
                f"SELECT COUNT(*) FROM memory_embeddings e "
                f"LEFT JOIN memories m ON m.id = e.memory_id "
                f"WHERE {orphan_where}",
            )
            if missing_cnt > 0 or orphan_cnt > 0:
                active_non_empty = _fetch_count(
                    db,
                    f"SELECT COUNT(*) FROM memories m "
                    f"WHERE {m_active} AND COALESCE(m.content, '') != '' {m_cat}",
                )
                findings.append(
                    {
                        "id": "embedding-count-drift",
                        "check": "embedding_drift",
                        "severity": "warning",
                        "message": (
                            f"memory_embeddings drift: missing={missing_cnt}, "
                            f"orphan={orphan_cnt} (embeddings={emb_count}, "
                            f"active_non_empty={active_non_empty})"
                        ),
                    }
                )

        if emb_count > 0:
            bad_blob_cnt = _fetch_count(
                db,
                "SELECT COUNT(*) FROM memory_embeddings "
                "WHERE embedding IS NULL OR length(embedding) != dim * 4",
            )
            dims = [
                r[0]
                for r in db.execute(
                    "SELECT DISTINCT dim FROM memory_embeddings"
                ).fetchall()
            ]
            vec_dim_mismatch = 0
            if vec_idx_dim is not None:
                vec_dim_mismatch = _fetch_count(
                    db,
                    "SELECT COUNT(*) FROM memory_embeddings WHERE dim != ?",
                    (vec_idx_dim,),
                )
            if bad_blob_cnt > 0 or len(dims) > 1 or vec_dim_mismatch > 0:
                findings.append(
                    {
                        "id": "embedding-dim-drift",
                        "check": "embedding_dim_drift",
                        "severity": "warning",
                        "message": (
                            f"memory_embeddings dim mismatch: bad_blobs={bad_blob_cnt}, "
                            f"distinct_dims={dims}, vec_idx_mismatch={vec_dim_mismatch}"
                        ),
                    }
                )

            mock_cnt = _fetch_count(
                db,
                "SELECT COUNT(*) FROM memory_embeddings "
                "WHERE LOWER(model_revision) LIKE 'mock-%' "
                "OR LOWER(model_revision) LIKE 'mock:%'",
            )
            if mock_cnt > 0:
                findings.append(
                    {
                        "id": "embedding-mock-revision",
                        "check": "embedding_mock_revision",
                        "severity": "warning",
                        "message": (
                            f"memory_embeddings contains {mock_cnt} rows encoded "
                            "with a mock model revision"
                        ),
                    }
                )
    except sqlite3.DatabaseError as exc:
        logger.debug("_check_embedding_drift failed: %s", exc)
    return findings


def _check_chunk_embedding_drift(
    db: AnyConnection, tables: set[str]
) -> list[dict[str, Any]]:
    """Detect memory_chunk_embeddings orphans, dim drift, and chunk vec key drift."""
    if "memory_chunk_embeddings" not in tables:
        return []
    findings: list[dict[str, Any]] = []
    try:
        chunk_emb_cnt = _fetch_count(
            db, "SELECT COUNT(*) FROM memory_chunk_embeddings"
        )
        if "memory_chunks" in tables:
            orphan_cnt = _fetch_count(
                db,
                "SELECT COUNT(*) FROM memory_chunk_embeddings ce "
                "LEFT JOIN memory_chunks c ON c.id = ce.chunk_id "
                "WHERE c.id IS NULL",
            )
            if orphan_cnt > 0:
                findings.append(
                    {
                        "id": "chunk-embedding-orphans",
                        "check": "chunk_embedding_orphans",
                        "severity": "warning",
                        "message": (
                            f"Found {orphan_cnt} orphan memory_chunk_embeddings rows "
                            "absent from memory_chunks"
                        ),
                    }
                )

        if chunk_emb_cnt > 0:
            cvec_dim: int | None = None
            has_cvec_idx = False
            if "memory_chunk_vec_idx" in tables:
                row = db.execute(
                    "SELECT dim FROM memory_chunk_vec_idx WHERE id = 1"
                ).fetchone()
                if row is not None:
                    has_cvec_idx = True
                    if row[0]:
                        cvec_dim = int(row[0])

            bad_blob_cnt = _fetch_count(
                db,
                "SELECT COUNT(*) FROM memory_chunk_embeddings "
                "WHERE embedding IS NULL OR length(embedding) != dim * 4",
            )
            dims = [
                r[0]
                for r in db.execute(
                    "SELECT DISTINCT dim FROM memory_chunk_embeddings"
                ).fetchall()
            ]
            dim_mismatch = 0
            if cvec_dim is not None:
                dim_mismatch = _fetch_count(
                    db,
                    "SELECT COUNT(*) FROM memory_chunk_embeddings WHERE dim != ?",
                    (cvec_dim,),
                )
            if bad_blob_cnt > 0 or len(dims) > 1 or dim_mismatch > 0:
                findings.append(
                    {
                        "id": "chunk-embedding-dim-drift",
                        "check": "chunk_embedding_dim_drift",
                        "severity": "warning",
                        "message": (
                            f"memory_chunk_embeddings dim mismatch: bad_blobs={bad_blob_cnt}, "
                            f"distinct_dims={dims}, vec_idx_mismatch={dim_mismatch}"
                        ),
                    }
                )

            mock_cnt = _fetch_count(
                db,
                "SELECT COUNT(*) FROM memory_chunk_embeddings "
                "WHERE LOWER(model_revision) LIKE 'mock-%' "
                "OR LOWER(model_revision) LIKE 'mock:%'",
            )
            if mock_cnt > 0:
                findings.append(
                    {
                        "id": "chunk-embedding-mock-revision",
                        "check": "chunk_embedding_mock_revision",
                        "severity": "warning",
                        "message": (
                            f"memory_chunk_embeddings contains {mock_cnt} rows "
                            "encoded with a mock model revision"
                        ),
                    }
                )

            if "memory_chunk_vec_keys" in tables:
                vk_cnt = _fetch_count(
                    db, "SELECT COUNT(*) FROM memory_chunk_vec_keys"
                )
                if (vk_cnt > 0 or has_cvec_idx) and vk_cnt != chunk_emb_cnt:
                    findings.append(
                        {
                            "id": "chunk-vec-keys-drift",
                            "check": "chunk_vec_keys_drift",
                            "severity": "warning",
                            "message": (
                                f"memory_chunk_vec_keys has {vk_cnt} rows but "
                                f"memory_chunk_embeddings has {chunk_emb_cnt}"
                            ),
                        }
                    )
        elif "memory_chunk_vec_keys" in tables:
            vk_cnt = _fetch_count(
                db, "SELECT COUNT(*) FROM memory_chunk_vec_keys"
            )
            if vk_cnt > 0:
                findings.append(
                    {
                        "id": "chunk-vec-keys-drift",
                        "check": "chunk_vec_keys_drift",
                        "severity": "warning",
                        "message": (
                            f"memory_chunk_vec_keys has {vk_cnt} rows but "
                            "memory_chunk_embeddings is empty"
                        ),
                    }
                )
    except sqlite3.DatabaseError as exc:
        logger.debug("_check_chunk_embedding_drift failed: %s", exc)
    return findings


def _check_vec_key_tenant_mismatch(
    db: AnyConnection, tables: set[str]
) -> dict[str, Any] | None:
    """Detect memory_vec_keys.tenant_id values disagreeing with memories.tenant_id."""
    if "memory_vec_keys" not in tables or "memories" not in tables:
        return None
    if not (
        _table_has_column(db, "memory_vec_keys", "tenant_id")
        and _table_has_column(db, "memories", "tenant_id")
    ):
        return None
    try:
        cnt = _fetch_count(
            db,
            "SELECT COUNT(*) FROM memory_vec_keys vk "
            "JOIN memories m ON m.id = vk.memory_id "
            "WHERE COALESCE(vk.tenant_id, 'default') != COALESCE(m.tenant_id, 'default')",
        )
    except sqlite3.DatabaseError as exc:
        logger.debug("_check_vec_key_tenant_mismatch failed: %s", exc)
        return None
    if cnt == 0:
        return None
    return {
        "id": "vec-key-tenant-mismatch",
        "check": "vec_key_tenant_mismatch",
        "severity": "warning",
        "message": (
            f"Found {cnt} memory_vec_keys rows whose tenant_id disagrees "
            "with memories.tenant_id"
        ),
    }


def _check_config_toml_divergence(
    db_path: Path,
    *,
    app_support_toml: Path | None = None,
    repo_toml: Path | None = None,
) -> dict[str, Any] | None:
    """Flag divergence between App Support config/memory.toml and repo memory.toml.

    Guards against leaking live host config divergence into temp/test DBs
    unless explicit paths or a ``MEMORY_HOME`` override are supplied.
    """
    import hashlib
    import os
    import tempfile

    if app_support_toml is None and repo_toml is None:
        try:
            resolved_db = Path(db_path).resolve()
        except OSError:
            resolved_db = Path(db_path)
        temp_roots = (
            Path(tempfile.gettempdir()).resolve(),
            Path("/tmp").resolve(),
            Path("/private/tmp").resolve(),
            Path("/var/folders").resolve(),
        )
        if any(resolved_db.is_relative_to(root) for root in temp_roots):
            env_home = os.environ.get("MEMORY_HOME")
            if not env_home:
                return None
            try:
                resolved_home = Path(env_home).resolve()
            except OSError:
                return None
            home_in_temp = any(resolved_home.is_relative_to(root) for root in temp_roots)
            home_contains_db = resolved_db.is_relative_to(resolved_home)
            if not (home_in_temp or home_contains_db):
                return None
        try:
            from infra.memory_config import get_memory_home

            app_support_toml = get_memory_home() / "config" / "memory.toml"
        except Exception:
            return None
        repo_toml = Path(__file__).resolve().parent / "memory.toml"

    if app_support_toml is None or repo_toml is None:
        return None
    try:
        if not (app_support_toml.is_file() and repo_toml.is_file()):
            return None
        if app_support_toml.resolve() == repo_toml.resolve():
            return None
        app_bytes = app_support_toml.read_bytes()
        repo_bytes = repo_toml.read_bytes()
        if app_bytes == repo_bytes:
            return None
        app_sha = hashlib.sha256(app_bytes).hexdigest()[:12]
        repo_sha = hashlib.sha256(repo_bytes).hexdigest()[:12]
        return {
            "id": "config-toml-divergence",
            "check": "config_toml_divergence",
            "severity": "warning",
            "message": (
                f"Active config/memory.toml (sha256:{app_sha}, {len(app_bytes)}B) "
                f"diverges from repo memory.toml (sha256:{repo_sha}, {len(repo_bytes)}B)"
            ),
        }
    except OSError as exc:
        logger.debug("_check_config_toml_divergence skipped: %s", exc)
        return None


def check_index_integrity(db_path: str | Path, deep: bool = False) -> dict[str, Any]:
    """Check the integrity of the memory DB at db_path.

    Args:
        db_path: Path to the SQLite memory database.
        deep: If True, also run PRAGMA integrity_check and
            PRAGMA foreign_key_check (slower).

    Returns:
        dict with keys:
          - ok (bool): True iff no critical or warning findings.
          - findings (list[dict]): Each finding has id, check,
            severity, message.
          - summary (str): One-line human summary.
    """
    db_path = Path(db_path)
    findings: list[dict[str, Any]] = []

    if not db_path.exists():
        findings.append(
            {
                "id": "db-missing",
                "check": "db_exists",
                "severity": "critical",
                "message": f"Database file does not exist: {db_path}",
            }
        )
        return {
            "ok": False,
            "findings": sorted(findings, key=lambda f: _SEVERITY_RANK[f["severity"]]),
            "summary": _format_summary(findings),
        }

    try:
        with open_db(db_path, write=False) as db:
            tables = _get_table_names(db)

            _add_required_table_findings(tables, findings)

            if "memories" in tables:
                fts_finding = _check_fts5_mismatch(db, tables)
                if fts_finding:
                    findings.append(fts_finding)

            if "memories" in tables and "memory_vec_keys" in tables:
                vec_finding = _check_vector_index_mismatch(db, tables)
                if vec_finding:
                    findings.append(vec_finding)

            if "memories" in tables and "backlinks" in tables:
                findings.extend(_get_orphaned_backlinks(db))

            findings.extend(_get_orphaned_chunks(db, tables))

            if "memories" in tables:
                findings.extend(_get_orphaned_notes(db, tables))

            findings.extend(_check_embedding_drift(db, tables))
            findings.extend(_check_chunk_embedding_drift(db, tables))
            tenant_finding = _check_vec_key_tenant_mismatch(db, tables)
            if tenant_finding:
                findings.append(tenant_finding)

            kg_orphans = find_kg_orphans(db, tables=tables)
            if kg_orphans.get("kg_entities"):
                findings.append(
                    {
                        "id": "kg-orphan-entities",
                        "check": "kg_orphans",
                        "severity": "warning",
                        "message": (
                            f"Found {len(kg_orphans['kg_entities'])} isolated orphan "
                            "kg_entities rows"
                        ),
                    }
                )
            if kg_orphans.get("kg_edges"):
                findings.append(
                    {
                        "id": "kg-orphan-edges",
                        "check": "kg_orphans",
                        "severity": "warning",
                        "message": (
                            f"Found {len(kg_orphans['kg_edges'])} orphan kg_edges rows"
                        ),
                    }
                )

            toml_finding = _check_config_toml_divergence(db_path)
            if toml_finding:
                findings.append(toml_finding)

            # Scenario 7 (2026-06-22): surface backward orphans
            # (memories with no .md file on disk) as warnings.  This is
            # a silent-data-corruption signal — the DB has content
            # the user can no longer read in their editor.  The
            # ``--recover-orphan-files`` CLI option re-creates them.
            memory_root = db_path.resolve().parent
            if memory_root.exists():
                for orphan in find_orphan_files(db, memory_root, tables=tables):
                    findings.append(
                        {
                            "id": f"missing-md-{orphan['memory_id']}",
                            "check": "missing_md_file",
                            "severity": "warning",
                            "message": (
                                f"Memory {orphan['memory_id']!r} has no .md "
                                f"file at {orphan['md_path']} (saga crashed "
                                f"between DB upsert and file write; run "
                                f"--recover-orphan-files to fix)"
                            ),
                        }
                    )
                # Forward orphans (vec_keys without memories) — should
                # be impossible under the FK, but scan defensively.
                for orphan in find_orphan_vec_keys(db, tables=tables):
                    findings.append(
                        {
                            "id": f"orphan-vec-key-{orphan['key']}",
                            "check": "orphan_vec_key",
                            "severity": "warning",
                            "message": (
                                f"vec_key {orphan['key']} points to "
                                f"missing memory {orphan['memory_id']!r} "
                                f"(FK violation; should not be possible)"
                            ),
                        }
                    )

            # T3.5: temporal KG supersession health (always included,
            # not gated on --deep — it's cheap and useful for live ops).
            # Pass db_path (not db) so this check opens its own read-only
            # connection and works even when the live auto-save daemon
            # holds the flock on the main DB.
            findings.extend(_check_supersession_health(db_path, tables=tables))

            if deep:
                findings.extend(_check_pragma_integrity(db))
                findings.extend(_check_fk_violations(db))

    except sqlite3.DatabaseError as e:
        findings.append(
            {
                "id": "db-corrupt",
                "check": "db_open",
                "severity": "critical",
                "message": f"SQLite error opening database: {e}",
            }
        )
    except Exception as e:
        logger.warning("check_index_integrity failed: %s", e)
        findings.append(
            {
                "id": "integrity-unexpected-error",
                "check": "unexpected_error",
                "severity": "warning",
                "message": f"Unexpected error during integrity check: {type(e).__name__}: {e}",
            }
        )

    has_problems = any(f["severity"] in ("critical", "warning") for f in findings)
    if not has_problems:
        findings.append(
            {
                "id": "index-clean",
                "check": "overall",
                "severity": "ok",
                "message": "Memory index integrity check passed",
            }
        )

    findings.sort(key=lambda f: _SEVERITY_RANK[f["severity"]])
    ok = not has_problems

    return {
        "ok": ok,
        "findings": findings,
        "summary": _format_summary(findings),
    }


# ---------------------------------------------------------------------------
# Scenario 11 fix (2026-06-22): FTS5 drift auto-healing
# ---------------------------------------------------------------------------
#
# The FTS5 index can drift from the ``memories`` table when an FTS
# insert fails (disk-full, schema mismatch, interrupted
# transaction).  The existing ``_check_fts5_mismatch`` reports the
# drift as a warning, but offers no remediation.  This module
# adds ``repair_fts_drift`` which runs the standard
# ``INSERT INTO fts(fts) VALUES('rebuild')`` to trigger SQLite's
# B-tree reconstruction — the same path the daily
# ``cron/cron_rebuild_fts.py`` uses.
# ---------------------------------------------------------------------------


from memory_integrity_repair import (
    repair_fts_drift as repair_fts_drift,
    _rebuild_md_for_memory as _rebuild_md_for_memory,
    recover_orphan_files as recover_orphan_files,
    reap_forward_orphan_files as reap_forward_orphan_files,
    reconcile_orphan_files as reconcile_orphan_files,
    repair_vec_orphans as repair_vec_orphans,
    repair_chunk_embedding_orphans as repair_chunk_embedding_orphans,
)


# ---------------------------------------------------------------------------
# Scenario 7 fix (2026-06-22): orphan-file detection + recovery
# ---------------------------------------------------------------------------
#
# A "backward orphan" is a memories row whose source_file (.md path)
# is missing on disk.  This happens when the saga crashes between
# the DB upsert (step 1) and the file write (step 3) — e.g. SIGKILL,
# OOM, or power loss.  The DB has the canonical content, but the
# .md file is gone.  Without recovery, the next search hit on this
# note would surface content the user can no longer read in their
# editor.
#
# Forward orphans (vec_keys without memories) cannot exist under the
# FK constraint (memory_vec_keys.memory_id REFERENCES memories(id) ON
# DELETE CASCADE).  We still scan for them defensively, in case the
# schema was migrated without the FK or a manual DB edit broke it.
# ---------------------------------------------------------------------------


def _scan_existing_rel_paths_detail(
    memory_root: Path,
    *,
    include_broken_symlinks: bool = False,
    max_depth: int | None = None,
    strict_errors: bool = False,
) -> tuple[bool, set[str], set[str]]:
    """Collect existing relative POSIX paths and fallback dirs under ``memory_root``.

    Returns ``(scan_ok, existing, fallback_dirs)``:
    - ``scan_ok`` is False when ``memory_root`` cannot be traversed/listed (or an
      entry cannot be inspected).  When ``strict_errors`` is True, any nested
      ``os.scandir`` / ``entry.is_dir`` / symlink ``stat`` ``OSError`` also
      returns ``scan_ok=False`` so callers never falsely treat unreadable
      subtree entries as missing.
    - ``existing`` holds exact-case relative POSIX paths for every entry in
      searchable directories and symlinks encountered directly.  When
      ``include_broken_symlinks`` is False (default), broken symlinks are omitted
      so ``find_orphan_files`` treats them as missing; when True, broken symlinks
      are included to match ``Path.rglob("*.md")`` parity for
      ``find_forward_orphan_files``.
    - ``fallback_dirs`` holds relative POSIX paths of directories that were not
      descended into (live symlinked directories, or non-searchable directories
      when ``strict_errors`` is True).  Callers of ``find_orphan_files`` must
      fall back to ``Path.exists()`` for any candidate under a fallback dir.
    """
    existing: set[str] = set()
    fallback_dirs: set[str] = set()
    root_str = os.fspath(memory_root)
    if not os.access(root_str, os.X_OK):
        return False, set(), set()
    if max_depth is not None and max_depth <= 0:
        return True, existing, fallback_dirs
    stack: list[tuple[str, str, int]] = [(root_str, "", 0)]

    while stack:
        cur_dir, prefix, depth = stack.pop()
        can_descend = max_depth is None or depth + 1 < max_depth
        try:
            with os.scandir(cur_dir) as it:
                for entry in it:
                    rel = f"{prefix}{entry.name}" if prefix else entry.name
                    try:
                        is_link = entry.is_symlink()
                    except OSError:
                        return False, set(), set()
                    if is_link:
                        if include_broken_symlinks:
                            existing.add(rel)
                            continue
                        try:
                            st = os.stat(entry.path)
                        except (FileNotFoundError, NotADirectoryError):
                            continue
                        except OSError:
                            if strict_errors:
                                return False, set(), set()
                            continue
                        existing.add(rel)
                        if (st.st_mode & 0o170000) == 0o040000:
                            fallback_dirs.add(rel)
                        continue
                    existing.add(rel)
                    if not can_descend:
                        continue
                    try:
                        is_dir = entry.is_dir(follow_symlinks=False)
                    except OSError:
                        if strict_errors:
                            return False, set(), set()
                        continue
                    if is_dir:
                        if os.access(entry.path, os.X_OK):
                            stack.append((entry.path, f"{rel}/", depth + 1))
                        elif strict_errors:
                            fallback_dirs.add(rel)
        except OSError:
            if not prefix or strict_errors:
                return False, set(), set()

    return True, existing, fallback_dirs


def _scan_existing_rel_paths(
    memory_root: Path,
    *,
    include_broken_symlinks: bool = False,
    max_depth: int | None = None,
) -> tuple[bool, set[str]]:
    """Collect existing relative POSIX paths under ``memory_root`` via ``os.scandir``."""
    scan_ok, existing, _fallback_dirs = _scan_existing_rel_paths_detail(
        memory_root,
        include_broken_symlinks=include_broken_symlinks,
        max_depth=max_depth,
        strict_errors=False,
    )
    return scan_ok, existing


def _is_normal_rel_path(source_file: str) -> bool:
    """Return True when ``source_file`` is a simple normalized ASCII POSIX relpath."""
    return (
        not source_file.startswith("/")
        and not source_file.endswith("/")
        and "\\" not in source_file
        and ":" not in source_file
        and ".." not in source_file
        and "//" not in source_file
        and "\x00" not in source_file
        and source_file != "."
        and not source_file.startswith("./")
        and "/./" not in source_file
        and not source_file.endswith("/.")
        and source_file.isascii()
    )


def _has_fallback_prefix(rel_lower: str, fallback_dirs_lower: set[str]) -> bool:
    """Return True if any directory prefix of ``rel_lower`` needs Path.exists()."""
    idx = rel_lower.find("/")
    while idx != -1:
        if rel_lower[:idx] in fallback_dirs_lower:
            return True
        idx = rel_lower.find("/", idx + 1)
    return False


def find_orphan_files(
    db: AnyConnection,
    memory_root: Path,
    tables: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Return memories rows whose .md file is missing on disk.

    Each entry has: memory_id, source_file, content, tags_json,
    created_at, updated_at, observed_at, pinned, importance, md_path.
    The DB content is included so the caller can recover the file
    without a second SELECT.
    """
    resolved_tables = _get_table_names(db) if tables is None else tables
    if "memories" not in resolved_tables:
        return []
    findings: list[dict[str, Any]] = []
    try:
        rows = db.execute(
            """
            SELECT id, source_file, content, tags, created_at, updated_at,
                   observed_at, pinned, importance
            FROM memories
            WHERE deleted_at IS NULL
              AND source_file IS NOT NULL
              AND source_file != ''
            """
        ).fetchall()
    except sqlite3.DatabaseError as e:
        logger.warning("find_orphan_files: SELECT failed: %s", e)
        return findings
    if not rows:
        return findings

    scan_ok, existing, fallback_dirs = _scan_existing_rel_paths_detail(
        memory_root, strict_errors=True
    )
    root_str = os.fspath(memory_root)
    root_is_empty = root_str in ("", ".")
    root_prefix = root_str if root_str.endswith(os.sep) else f"{root_str}{os.sep}"
    existing_lower: set[str] | None = None
    fallback_dirs_lower: set[str] = set()

    for r in rows:
        (
            mid,
            source_file,
            content,
            tags_json,
            created_at,
            updated_at,
            observed_at,
            pinned,
            importance,
        ) = r
        if scan_ok and source_file in existing:
            continue
        if scan_ok and _is_normal_rel_path(source_file):
            if existing_lower is None:
                existing_lower = {p.lower() for p in existing}
                if fallback_dirs:
                    fallback_dirs_lower = {d.lower() for d in fallback_dirs}
            rel_lower = source_file.lower()
            need_exists = rel_lower in existing_lower or (
                bool(fallback_dirs_lower)
                and _has_fallback_prefix(rel_lower, fallback_dirs_lower)
            )
            if not need_exists:
                rel_native = (
                    source_file if os.sep == "/" else source_file.replace("/", os.sep)
                )
                md_path_str = (
                    rel_native if root_is_empty else f"{root_prefix}{rel_native}"
                )
            else:
                md_path = memory_root / source_file
                if md_path.exists():
                    continue
                md_path_str = str(md_path)
        else:
            md_path = memory_root / source_file
            if md_path.exists():
                continue
            md_path_str = str(md_path)

        findings.append(
            {
                "memory_id": mid,
                "source_file": source_file,
                "content": content,
                "tags_json": tags_json,
                "created_at": created_at,
                "updated_at": updated_at,
                "observed_at": observed_at,
                "pinned": bool(pinned),
                "importance": importance,
                "md_path": md_path_str,
            }
        )
    return findings


def find_orphan_vec_keys(
    db: AnyConnection,
    tables: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Defensive: return memory_vec_keys rows whose memory_id is gone.

    The FK constraint ``memory_id REFERENCES memories(id) ON DELETE
    CASCADE`` should make this impossible.  We scan defensively to
    surface schema-migration bugs or manual DB edits.
    """
    resolved_tables = _get_table_names(db) if tables is None else tables
    if "memory_vec_keys" not in resolved_tables or "memories" not in resolved_tables:
        return []
    try:
        rows = db.execute(
            """
            SELECT v.key, v.memory_id
            FROM memory_vec_keys v
            LEFT JOIN memories m ON v.memory_id = m.id
            WHERE m.id IS NULL
            """
        ).fetchall()
    except sqlite3.DatabaseError as e:
        logger.warning("find_orphan_vec_keys: SELECT failed: %s", e)
        return []
    return [{"key": r[0], "memory_id": r[1]} for r in rows]




def find_forward_orphan_files(
    db: AnyConnection,
    memory_root: Path,
    tables: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Return .md files on disk whose memories row no longer exists.

    A "forward orphan" is the mirror image of ``find_orphan_files``: a
    ``.md`` file present on disk but with no corresponding ``memories``
    row.  This is exactly the partial-state window W1 closes — a crash
    between the saga's ``.md`` write and the DB transaction commit can
    leave a dangling ``.md`` with no DB row.  These are safe to delete
    because the DB is the canonical source of truth.

    MEMORY.md (the human index) and ``.conflict-*`` / ``.flock`` files
    are never reported.
    """
    resolved_tables = _get_table_names(db) if tables is None else tables
    if "memories" not in resolved_tables:
        return []
    findings: list[dict[str, Any]] = []
    try:
        rows = db.execute(
            "SELECT id FROM memories WHERE deleted_at IS NULL"
        ).fetchall()
    except sqlite3.DatabaseError:
        return findings
    live_ids = {r[0] for r in rows}

    scan_ok, existing = _scan_existing_rel_paths(
        memory_root, include_broken_symlinks=True, max_depth=2
    )
    if scan_ok:
        for rel in existing:
            # Only consider entries that look like category/title_slug.md.
            if not rel.endswith(".md"):
                continue
            slash = rel.find("/")
            if slash == -1 or rel.find("/", slash + 1) != -1:
                continue
            name = rel[slash + 1 :]
            # Skip the human index and conflict sidecar files.
            if name == "MEMORY.md" or ".conflict" in name:
                continue
            stem = name if name == ".md" else name[:-3]
            note_id = f"{rel[:slash]}/{stem}"
            if note_id not in live_ids:
                findings.append({"note_id": note_id, "md_path": str(memory_root / rel)})
        return findings

    if not memory_root.exists():
        return findings
    for md_path in memory_root.rglob("*.md"):
        rel = md_path.relative_to(memory_root).as_posix()
        name = md_path.name
        # Skip the human index and conflict/lock sidecar files.
        if name == "MEMORY.md" or ".conflict" in name or md_path.suffix == ".lock":
            continue
        # Only consider files that look like category/title_slug.md.
        parts = rel.split("/")
        if len(parts) != 2:
            continue
        note_id = f"{parts[0]}/{md_path.stem}"
        if note_id not in live_ids:
            findings.append({"note_id": note_id, "md_path": str(md_path)})
    return findings




# ---------------------------------------------------------------------------
# B-3 fix (2026-06-22 follow-up): KG / backlinks orphan detection + repair
# ---------------------------------------------------------------------------
#
# A "KG orphan" is one of:
#   1. kg_edges rows whose source_id or target_id references an entity
#      that is no longer referenced by any kg_facts row.
#   2. kg_entities rows that are not referenced by any kg_facts row
#      AND not referenced by any kg_edges row.
#   3. backlinks rows whose source_id does not exist in the memories
#      table (target_id is allowed to be missing — wiki-style "red
#      links" are by design).
#
# These can accumulate from:
#   * Pre-migration-017 hard_delete_note() calls (before the
#     cascade FK was added).
#   * Saga rollbacks before the B-3 fix landed.
#   * Manual SQL edits or a partial migration.
#
# This module adds ``find_kg_orphans`` and ``repair_kg_orphans`` —
# mirroring the existing ``find_orphan_files`` / ``recover_orphan_files``
# pair from Scenario 7 (2026-06-22).
# ---------------------------------------------------------------------------


def find_kg_orphans(
    db: AnyConnection,
    tables: set[str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Return orphan rows in kg_edges, kg_entities, and backlinks.

    Returns a dict with three keys:
      - "kg_edges":   list of {id, source_id, target_id, relation}
      - "kg_entities": list of {id, name, entity_type}
      - "backlinks":  list of {source_id, target_id}

    An entity is an orphan when it has **no kg_facts reference** AND
    **no kg_edges reference** — both must be empty.  An edge is an
    orphan only when **both** endpoints are fact-less AND neither
    endpoint is connected (via any chain of kg_edges) to an entity
    that appears in kg_facts (bridge edges are preserved).

    Each list contains the rows that would be deleted by
    ``repair_kg_orphans``.  Pure read-only — no side effects.
    """
    resolved_tables = _get_table_names(db) if tables is None else tables
    out: dict[str, list[dict[str, Any]]] = {
        "kg_edges": [],
        "kg_entities": [],
        "kg_facts_null_source": [],
        "backlinks": [],
    }

    has_kg_core = (
        "kg_edges" in resolved_tables
        and "kg_entities" in resolved_tables
        and "kg_facts" in resolved_tables
    )
    if has_kg_core:
        try:
            rows = db.execute(
                """
                SELECT id, source_id, target_id, relation
                FROM kg_edges
                WHERE source_id IN (
                    SELECT id FROM kg_entities
                    WHERE name NOT IN (SELECT subject FROM kg_facts WHERE subject IS NOT NULL)
                       AND name NOT IN (SELECT object FROM kg_facts WHERE object IS NOT NULL)
                       AND id NOT IN (
                           SELECT DISTINCT e1.id FROM kg_entities e1
                           JOIN kg_edges e2 ON e2.source_id = e1.id OR e2.target_id = e1.id
                           JOIN kg_entities mid ON mid.id = e2.source_id OR mid.id = e2.target_id
                           WHERE mid.name IN (SELECT subject FROM kg_facts WHERE subject IS NOT NULL)
                              OR mid.name IN (SELECT object FROM kg_facts WHERE object IS NOT NULL)
                       )
                )
                AND target_id IN (
                    SELECT id FROM kg_entities
                    WHERE name NOT IN (SELECT subject FROM kg_facts WHERE subject IS NOT NULL)
                       AND name NOT IN (SELECT object FROM kg_facts WHERE object IS NOT NULL)
                       AND id NOT IN (
                           SELECT DISTINCT e1.id FROM kg_entities e1
                           JOIN kg_edges e2 ON e2.source_id = e1.id OR e2.target_id = e1.id
                           JOIN kg_entities mid ON mid.id = e2.source_id OR mid.id = e2.target_id
                           WHERE mid.name IN (SELECT subject FROM kg_facts WHERE subject IS NOT NULL)
                              OR mid.name IN (SELECT object FROM kg_facts WHERE object IS NOT NULL)
                       )
                )
                """
            ).fetchall()
        except sqlite3.DatabaseError as exc:
            logger.warning("find_kg_orphans: kg_edges SELECT failed: %s", exc)
            rows = []
        out["kg_edges"] = [
            {"id": r[0], "source_id": r[1], "target_id": r[2], "relation": r[3]}
            for r in rows
        ]

    if has_kg_core:
        try:
            rows = db.execute(
                """
                SELECT e.id, e.name, e.entity_type
                FROM kg_entities e
                WHERE NOT EXISTS (
                    SELECT 1 FROM kg_facts f
                    WHERE f.subject = e.name OR f.object = e.name
                )
                AND NOT EXISTS (
                    SELECT 1 FROM kg_edges e2
                    JOIN kg_entities mid ON mid.id = e2.source_id OR mid.id = e2.target_id
                    WHERE (e2.source_id = e.id OR e2.target_id = e.id)
                      AND (mid.name IN (SELECT subject FROM kg_facts WHERE subject IS NOT NULL)
                           OR mid.name IN (SELECT object FROM kg_facts WHERE object IS NOT NULL))
                )
                """
            ).fetchall()
        except sqlite3.DatabaseError as exc:
            logger.warning("find_kg_orphans: kg_entities SELECT failed: %s", exc)
            rows = []
        out["kg_entities"] = [
            {"id": r[0], "name": r[1], "entity_type": r[2]} for r in rows
        ]

    if "kg_facts" in resolved_tables:
        try:
            rows = db.execute(
                "SELECT id, subject, predicate, object FROM kg_facts WHERE source_memory IS NULL"
            ).fetchall()
            out["kg_facts_null_source"] = [
                {"id": r[0], "subject": r[1], "predicate": r[2], "object": r[3]} for r in rows
            ]
        except sqlite3.DatabaseError as exc:
            logger.warning("find_kg_orphans: kg_facts null source SELECT failed: %s", exc)

    if "backlinks" in resolved_tables and "memories" in resolved_tables:
        try:
            rows = db.execute(
                """
                SELECT b.source_id, b.target_id
                FROM backlinks b
                LEFT JOIN memories m ON m.id = b.source_id
                    AND m.deleted_at IS NULL
                WHERE m.id IS NULL
                """
            ).fetchall()
        except sqlite3.DatabaseError as exc:
            logger.warning("find_kg_orphans: backlinks SELECT failed: %s", exc)
            rows = []
        out["backlinks"] = [{"source_id": r[0], "target_id": r[1]} for r in rows]

    return out


def repair_kg_orphans(db_path: Path, *, dry_run: bool = False) -> dict[str, Any]:
    """Delete orphan kg_edges, kg_entities, and backlinks rows.

    B-3 fix (2026-06-22 follow-up): the saga rollback path (and pre-fix
    hard_delete_note calls) can leave orphan rows in these tables.
    ``find_kg_orphans`` reports them; this function removes them.

    Args:
        db_path: path to memory.db
        dry_run: if True, report what would be deleted without writing.

    Returns:
        dict with keys:
          - was_orphaned (bool): True iff any orphan rows were found
          - deleted_kg_edges (int)
          - deleted_kg_entities (int)
          - deleted_backlinks (int)
          - orphans (dict): the full per-table list of orphans
            (same shape as ``find_kg_orphans`` output)
    """
    db_path = Path(db_path)
    result: dict[str, Any] = {
        "was_orphaned": False,
        "deleted_kg_edges": 0,
        "deleted_kg_entities": 0,
        "deleted_backlinks": 0,
        "orphans": {"kg_edges": [], "kg_entities": [], "backlinks": []},
    }
    if not db_path.exists():
        return result
    with open_db(db_path, write=not dry_run) as db:
        orphans = find_kg_orphans(db)
        result["orphans"] = orphans
        if not any(orphans.values()):
            return result
        result["was_orphaned"] = True
        if dry_run:
            return result
        # Delete in order: kg_edges first (so the kg_entities cleanup
        # sees the post-delete state), then kg_entities, then
        # backlinks.  Each is wrapped in a try/except so a partial
        # failure still leaves us with a useful result.
        try:
            if orphans["kg_edges"]:
                ids = [r["id"] for r in orphans["kg_edges"]]
                placeholders = ",".join("?" for _ in ids)
                cur = db.execute(
                    f"DELETE FROM kg_edges WHERE id IN ({placeholders})",
                    ids,
                )
                result["deleted_kg_edges"] = int(cur.rowcount or 0)
        except sqlite3.DatabaseError as exc:
            logger.warning("repair_kg_orphans: kg_edges delete failed: %s", exc)
        try:
            if orphans["kg_entities"]:
                ids = [r["id"] for r in orphans["kg_entities"]]
                placeholders = ",".join("?" for _ in ids)
                cur = db.execute(
                    f"DELETE FROM kg_entities WHERE id IN ({placeholders})",
                    ids,
                )
                result["deleted_kg_entities"] = int(cur.rowcount or 0)
        except sqlite3.DatabaseError as exc:
            logger.warning("repair_kg_orphans: kg_entities delete failed: %s", exc)
        try:
            if orphans["backlinks"]:
                # Backlinks have a composite PK; delete by both columns.
                for row in orphans["backlinks"]:
                    cur = db.execute(
                        "DELETE FROM backlinks WHERE source_id = ? AND target_id = ?",
                        (row["source_id"], row["target_id"]),
                    )
                    result["deleted_backlinks"] += int(cur.rowcount or 0)
        except sqlite3.DatabaseError as exc:
            logger.warning("repair_kg_orphans: backlinks delete failed: %s", exc)
        db.commit()
    return result




def _parse_iso_date(s: str) -> float:
    """Parse an ISO date 'YYYY-MM-DD' (or full ISO datetime) to epoch."""
    from datetime import datetime, timezone

    try:
        if "T" in s:
            dt = datetime.fromisoformat(s)
        else:
            dt = datetime.fromisoformat(s)
        return dt.replace(tzinfo=timezone.utc).timestamp()
    except ValueError as e:
        raise ValueError(f"could not parse date {s!r} as ISO: {e}")


def _run_temporal_query_cli(db_path: "Path", args: list[str]) -> int:
    """T4.6: dispatcher for ``--temporal-query`` CLI flag.

    The flag takes 1-3 positional args: ``OP [ARG1 [ARG2]]``:
      * ``at_time <iso_date> [text_filter]`` — facts valid at the date,
        optionally filtered by a substring of subject/predicate/object.
      * ``chain <fact_id>`` — walk the ``superseded_by`` chain.
      * ``changed_since <iso_date>`` — facts inserted or invalidated
        since the date.

    Opens a read-only URI connection so it works even when the live
    auto-save daemon holds the flock.
    """
    from fact.fact_temporal import (
        query_facts_at_time,
        query_fact_supersession_chain,
        query_facts_changed_since,
    )

    if not args:
        print(
            "ERROR: --temporal-query requires an operation: "
            "'at_time' / 'chain' / 'changed_since'",
            file=sys.stderr,
        )
        return 1
    op = args[0]
    rest = args[1:]
    db_path = Path(db_path)
    if not db_path.exists():
        print(f"ERROR: db not found: {db_path}", file=sys.stderr)
        return 1

    try:
        ro_uri = f"file:{db_path}?mode=ro"
        with sqlite3.connect(ro_uri, uri=True) as db:
            if op == "at_time":
                if not rest:
                    print(
                        "ERROR: 'at_time' requires an ISO date (e.g. 2026-03-15)",
                        file=sys.stderr,
                    )
                    return 1
                as_of = _parse_iso_date(rest[0])
                text = rest[1] if len(rest) > 1 else None
                rows = query_facts_at_time(db, as_of, query=text, limit=100)
                print(
                    f"Facts valid at {rest[0]} (epoch {as_of:.0f})"
                    + (f" matching {text!r}" if text else "")
                    + f": {len(rows)}"
                )
                for r in rows:
                    print(
                        f"  [{r['id']:5d}] {r['subject']} {r['predicate']} "
                        f"{r['object']!r}"
                        + (
                            f" (event_time={r['event_time']:.0f}, "
                            f"granularity={r['event_time_granularity']})"
                            if r["event_time"] is not None
                            else ""
                        )
                    )
            elif op == "chain":
                if not rest:
                    print("ERROR: 'chain' requires a fact_id", file=sys.stderr)
                    return 1
                try:
                    fact_id = int(rest[0])
                except ValueError:
                    print(
                        f"ERROR: fact_id must be an integer, got {rest[0]!r}",
                        file=sys.stderr,
                    )
                    return 1
                rows = query_fact_supersession_chain(db, fact_id)
                print(f"Supersession chain for fact {fact_id}: {len(rows)} link(s)")
                for r in rows:
                    print(
                        f"  [{r['id']:5d}] {r['subject']} {r['predicate']} "
                        f"{r['object']!r}"
                        + (
                            f"  ← superseded by {r['superseded_by']} "
                            f"(reason: {r['invalidation_reason']})"
                            if r["superseded_by"] is not None
                            else "  (head of chain)"
                        )
                    )
            elif op == "changed_since":
                if not rest:
                    print(
                        "ERROR: 'changed_since' requires an ISO date",
                        file=sys.stderr,
                    )
                    return 1
                since_ts = _parse_iso_date(rest[0])
                rows = query_facts_changed_since(db, since_ts, limit=100)
                print(
                    f"Facts changed since {rest[0]} (epoch {since_ts:.0f}): {len(rows)}"
                )
                for r in rows:
                    changed_at = r["invalid_at"] or r["transaction_time"]
                    print(
                        f"  [{r['id']:5d}] {r['subject']} {r['predicate']} "
                        f"{r['object']!r}  @ {changed_at:.0f}"
                    )
            else:
                print(
                    f"ERROR: unknown operation {op!r}; "
                    "expected 'at_time' / 'chain' / 'changed_since'",
                    file=sys.stderr,
                )
                return 1
            return 0
    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check agentic-memory DB integrity")
    parser.add_argument("db_path", type=Path, help="Path to memory DB")
    parser.add_argument("--deep", action="store_true", help="Run deep integrity checks")
    parser.add_argument(
        "--recover-orphan-files",
        action="store_true",
        help=(
            "Re-create .md files for memories whose file is missing on disk. "
            "Scenario 7 fix (2026-06-22): the saga can crash between the DB "
            "upsert and the file write, leaving a 'backward orphan' (DB row "
            "with no .md file).  This recovers them by regenerating the .md "
            "from the DB content (the DB is the canonical source of truth)."
        ),
    )
    parser.add_argument(
        "--repair-fts-drift",
        action="store_true",
        help=(
            "Run the FTS5 rebuild to repair drift between memories and "
            "memory_fts.  Scenario 11 fix (2026-06-22): the FTS5 index can "
            "drift from the memories table if an FTS insert fails.  This "
            "re-runs the standard rebuild (same as cron/cron_rebuild_fts.py) "
            "and verifies the post-rebuild count matches the memories count."
        ),
    )
    parser.add_argument(
        "--repair-kg-orphans",
        action="store_true",
        help=(
            "Delete orphan rows in kg_edges, kg_entities, and backlinks.  "
            "B-3 fix (2026-06-22 follow-up): saga rollbacks and pre-fix "
            "hard_delete_note calls can leave orphan rows in these tables.  "
            "This finds and removes them.  Use --dry-run to preview."
        ),
    )
    parser.add_argument(
        "--memory-root",
        type=Path,
        default=None,
        help=(
            "Path to the memory root directory (parent of category/ "
            "subdirectories).  Defaults to <db_path.parent>.  Required "
            "if --recover-orphan-files is set and the memory root is not "
            "the DB's parent directory."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="With --recover-orphan-files, report what would be done without writing.",
    )
    parser.add_argument(
        "--temporal-summary",
        action="store_true",
        help=(
            "T3.5: print focused fact-level temporal KG stats "
            "(schema version, total facts, event_time coverage, "
            "supersession counts, reasons distribution). "
            "Useful for a quick health check of the temporal subsystem."
        ),
    )
    parser.add_argument(
        "--temporal-query",
        nargs="+",
        metavar=("OP", "ARG"),
        help=(
            "T4.6: time-aware query on the fact KG.  OP is one of: "
            "'at_time' / 'chain' / 'changed_since'.  ARG format depends on OP: "
            "'at_time <iso_date> [text_filter]', 'chain <fact_id>', "
            "'changed_since <iso_date>'.  Examples: "
            "--temporal-query at_time 2026-03-15, "
            "--temporal-query at_time 2026-03-15 'python', "
            "--temporal-query chain 42, "
            "--temporal-query changed_since 2026-06-20."
        ),
    )
    args = parser.parse_args(argv)

    if args.recover_orphan_files:
        memory_root = args.memory_root or args.db_path.resolve().parent
        result = recover_orphan_files(args.db_path, memory_root, dry_run=args.dry_run)
        mode = " (dry run)" if args.dry_run else ""
        print(f"Orphan files detected: {len(result['orphans'])}{mode}")
        for orphan in result["orphans"]:
            print(f"  - {orphan['memory_id']}: {orphan['md_path']}")
        if not args.dry_run:
            print(f"Recovered: {len(result['recovered'])}")
            for mid in result["recovered"]:
                print(f"  + {mid}")
            if result["failed"]:
                print(f"Failed: {len(result['failed'])}")
                for mid, err in result["failed"]:
                    print(f"  ! {mid}: {err}")
                return 1
        return 0

    if args.repair_fts_drift:
        result = repair_fts_drift(args.db_path, dry_run=args.dry_run)
        mode = " (dry run)" if args.dry_run else ""
        print(f"FTS drift check{mode}:")
        print(f"  memories count:     {result['memories_count']}")
        print(f"  FTS count (before): {result['indexed_before']}")
        if result["was_drifted"]:
            print(f"  FTS count (after):  {result['indexed_after']}")
            print(f"  rebuild_ran:        {result['rebuild_ran']}")
            print(f"  was_repaired:       {result['was_repaired']}")
            if not result["was_repaired"]:
                return 1
        else:
            print("  No drift detected — nothing to do.")
        return 0

    if args.repair_kg_orphans:
        result = repair_kg_orphans(args.db_path, dry_run=args.dry_run)
        mode = " (dry run)" if args.dry_run else ""
        print(f"KG orphan check{mode}:")
        print(f"  kg_edges orphans:    {len(result['orphans']['kg_edges'])}")
        print(f"  kg_entities orphans: {len(result['orphans']['kg_entities'])}")
        print(f"  backlinks orphans:   {len(result['orphans']['backlinks'])}")
        if result["was_orphaned"]:
            print(
                f"  deleted: kg_edges={result['deleted_kg_edges']}, "
                f"kg_entities={result['deleted_kg_entities']}, "
                f"backlinks={result['deleted_backlinks']}"
            )
        else:
            print("  No orphans detected — nothing to do.")
        return 0

    if args.temporal_summary:
        # T3.5: focused fact-level temporal KG stats
        summary = temporal_summary(args.db_path)
        print("Temporal KG summary (T3.5):")
        if summary.get("error"):
            print(f"  error: {summary['error']}")
            return 1
        print(f"  schema_version:           {summary['schema_version']}")
        print(f"  facts_total:              {summary['facts_total']}")
        print(
            f"  facts_with_event_time:    {summary['facts_with_event_time']} "
            f"({100.0 * summary['facts_with_event_time'] / max(summary['facts_total'], 1):.1f}%)"
        )
        print(f"  facts_superseded:         {summary['facts_superseded']}")
        print(f"  facts_superseding:        {summary['facts_superseding']}")
        print(f"  supersessions_last_7d:    {summary['supersessions_last_7d']}")
        if summary["supersessions_by_reason"]:
            print("  supersessions_by_reason:")
            for reason, n in summary["supersessions_by_reason"].items():
                print(f"    {reason}: {n}")
        return 0

    if args.temporal_query:
        # T4.6: time-aware query via the CLI
        return _run_temporal_query_cli(args.db_path, args.temporal_query)

    result = check_index_integrity(args.db_path, deep=args.deep)

    status = "OK" if result["ok"] else "FAIL"
    print(f"Status : {status}")
    print(f"Summary: {result['summary']}")
    print(f"Findings ({len(result['findings'])}):")
    for f in result["findings"]:
        sev = f["severity"].upper()
        print(f"  [{sev:8s}] {f['check']:20s} {f['message']}")

    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
