"""FTS5-related helpers.

Extracted from memory_common.py during the 6-module refactor.

Provides:
  * ``cleanup_fts5_orphans(conn)``: remove FTS5 entries for soft-deleted/missing rows.
  * ``migrate_fts5_external_content(conn)``: idempotent migration to external-content
    ``memories_fts`` (``content='memories', content_rowid='rowid'``) with column-scoped
    ``memories_au`` trigger + ``optimize``.
  * ``_migrate_fts5_porter_tokenizer(conn)`` (internal migration helper).
  * ``_migrate_ensure_fts_triggers(conn)`` (internal migration helper).

The migration helpers are also re-exported by memory_common so existing
callers can still import them via ``from memory_common import _migrate_fts5_...``.
"""

from __future__ import annotations

import logging
import re
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from infra.db import AnyConnection

logger = logging.getLogger(__name__)

__all__ = ["cleanup_fts5_orphans", "migrate_fts5_external_content"]

_FTS_TEXT_COLUMNS = "id, content, tags, category, deleted_at"


def _is_external_content_fts(conn: AnyConnection) -> bool:
    """Return True if ``memories_fts`` is configured as external-content on ``memories``."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='memories_fts'"
    ).fetchone()
    if not row or not row[0]:
        return False
    norm = "".join((row[0] or "").lower().split()).replace('"', "'")
    return "content='memories'" in norm and "content_rowid='rowid'" in norm


def _is_valid_memories_ai(conn: AnyConnection) -> bool:
    """Return True if ``memories_ai`` skips soft-deleted rows."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='memories_ai'"
    ).fetchone()
    if not row or not row[0]:
        return False
    norm = " ".join((row[0] or "").lower().split()).replace('"', "'")
    return (
        "after insert on memories" in norm
        and "when new.deleted_at is null" in norm
        and "insert into memories_fts" in norm
    )


def _is_valid_memories_ad(conn: AnyConnection, external_content: bool) -> bool:
    """Return True if ``memories_ad`` matches the table's external-content mode."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='memories_ad'"
    ).fetchone()
    if not row or not row[0]:
        return False
    norm = " ".join((row[0] or "").lower().split()).replace('"', "'")
    if external_content:
        return (
            "after delete on memories" in norm
            and "when old.deleted_at is null" in norm
            and "'delete'" in norm
            and "insert into memories_fts(memories_fts" in norm
        )
    return (
        "after delete on memories" in norm
        and "delete from memories_fts" in norm
    )


def _is_scoped_memories_au(
    conn: AnyConnection, external_content: bool | None = None
) -> bool:
    """Return True if ``memories_au`` is scoped to text/soft-delete columns with WHEN.

    When *external_content* is provided, also verifies that the trigger body
    uses the matching delete strategy (``'delete'`` command for external-content
    vs ``DELETE FROM memories_fts`` for legacy content-bearing tables).
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='memories_au'"
    ).fetchone()
    if not row or not row[0]:
        return False
    norm = " ".join((row[0] or "").lower().split()).replace('"', "'")
    base_ok = (
        "after update of " in norm
        and " when " in norm
        and "deleted_at" in norm
    )
    if not base_ok:
        return False
    if external_content is True:
        return "'delete'" in norm and "insert into memories_fts(memories_fts" in norm
    if external_content is False:
        return "delete from memories_fts" in norm
    return True


def _memories_ai_sql() -> str:
    return (
        "CREATE TRIGGER memories_ai AFTER INSERT ON memories "
        "WHEN new.deleted_at IS NULL BEGIN "
        "INSERT INTO memories_fts(rowid, id, content, tags, category) "
        "VALUES (new.rowid, new.id, new.content, new.tags, new.category); END"
    )


def _memories_ad_sql(external_content: bool) -> str:
    if external_content:
        return (
            "CREATE TRIGGER memories_ad AFTER DELETE ON memories "
            "WHEN old.deleted_at IS NULL BEGIN "
            "INSERT INTO memories_fts(memories_fts, rowid, id, content, tags, category) "
            "VALUES ('delete', old.rowid, old.id, old.content, old.tags, old.category); END"
        )
    return (
        "CREATE TRIGGER memories_ad AFTER DELETE ON memories BEGIN "
        "DELETE FROM memories_fts WHERE rowid = old.rowid; END"
    )


def _memories_au_sql(external_content: bool) -> str:
    when_clause = (
        "WHEN ("
        "old.id IS NOT new.id "
        "OR old.content IS NOT new.content "
        "OR old.tags IS NOT new.tags "
        "OR old.category IS NOT new.category "
        "OR (old.deleted_at IS NULL) != (new.deleted_at IS NULL)"
        ") "
    )
    if external_content:
        return (
            f"CREATE TRIGGER memories_au AFTER UPDATE OF {_FTS_TEXT_COLUMNS} ON memories "
            f"{when_clause}BEGIN "
            "INSERT INTO memories_fts(memories_fts, rowid, id, content, tags, category) "
            "SELECT 'delete', old.rowid, old.id, old.content, old.tags, old.category "
            "WHERE old.deleted_at IS NULL; "
            "INSERT INTO memories_fts(rowid, id, content, tags, category) "
            "SELECT new.rowid, new.id, new.content, new.tags, new.category "
            "WHERE new.deleted_at IS NULL; END"
        )
    return (
        f"CREATE TRIGGER memories_au AFTER UPDATE OF {_FTS_TEXT_COLUMNS} ON memories "
        f"{when_clause}BEGIN "
        "DELETE FROM memories_fts WHERE rowid = old.rowid; "
        "INSERT INTO memories_fts(rowid, id, content, tags, category) "
        "SELECT new.rowid, new.id, new.content, new.tags, new.category "
        "WHERE new.deleted_at IS NULL; END"
    )


def _recreate_memory_fts_triggers(conn: AnyConnection, external_content: bool) -> None:
    conn.execute("DROP TRIGGER IF EXISTS memories_ai")
    conn.execute("DROP TRIGGER IF EXISTS memories_ad")
    conn.execute("DROP TRIGGER IF EXISTS memories_au")
    conn.execute(_memories_ai_sql())
    conn.execute(_memories_ad_sql(external_content))
    conn.execute(_memories_au_sql(external_content))


def cleanup_fts5_orphans(conn: AnyConnection) -> int:
    """Remove FTS5 entries for soft-deleted or missing memories.

    Handles both external-content ``memories_fts`` (checking
    ``memories_fts_docsize`` against live ``memories`` rows) and legacy
    content-bearing ``memories_fts``.

    Returns the number of orphaned entries removed.
    """
    try:
        if _is_external_content_fts(conn):
            orphan_row = conn.execute(
                "SELECT COUNT(*) FROM memories_fts_docsize d "
                "LEFT JOIN memories m ON d.id = m.rowid "
                "WHERE m.rowid IS NULL OR m.deleted_at IS NOT NULL"
            ).fetchone()
            orphan_count = int(orphan_row[0]) if orphan_row is not None else 0
            if orphan_count == 0:
                return 0
            conn.execute("SAVEPOINT fts_cleanup_sp")
            try:
                conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('delete-all')")
                conn.execute(
                    "INSERT INTO memories_fts(rowid, id, content, tags, category) "
                    "SELECT rowid, id, content, tags, category FROM memories WHERE deleted_at IS NULL"
                )
                conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('optimize')")
                conn.execute("RELEASE SAVEPOINT fts_cleanup_sp")
            except Exception:
                try:
                    conn.execute("ROLLBACK TO SAVEPOINT fts_cleanup_sp")
                    conn.execute("RELEASE SAVEPOINT fts_cleanup_sp")
                except Exception:
                    pass
                raise
            conn.commit()
            return orphan_count

        cur = conn.execute(
            "DELETE FROM memories_fts WHERE rowid IN ("
            "SELECT fts.rowid FROM memories_fts fts LEFT JOIN memories m ON fts.rowid = m.rowid WHERE m.rowid IS NULL OR m.deleted_at IS NOT NULL"
            ")"
        )
        conn.commit()
        return cur.rowcount if cur.rowcount is not None else 0
    except Exception as exc:
        logger.warning("FTS5 orphan cleanup failed: %s", exc)
        return 0


def _create_fts5_table(conn: AnyConnection) -> None:
    """Create external-content memories_fts virtual table and scoped sync triggers.

    Uses ``content='memories', content_rowid='rowid'`` so FTS5 never duplicates
    raw note text on disk. ``id`` is ``UNINDEXED`` so UUIDs do not dilute BM25
    IDF scores. ``unicode61`` (without porter stemming) matches eval recall.

    ``memories_au`` is scoped to ``AFTER UPDATE OF id, content, tags, category,
    deleted_at`` with a ``WHEN`` guard so non-text updates (pin, access_count,
    metadata, decay, score, etc.) trigger 0 FTS5 writes.
    """
    conn.execute(
        "CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5("
        "id UNINDEXED, content, tags, category, "
        "content='memories', content_rowid='rowid', tokenize='unicode61')"
    )
    external = _is_external_content_fts(conn)
    if external:
        conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('delete-all')")
    else:
        conn.execute("DELETE FROM memories_fts")
    conn.execute(
        "INSERT INTO memories_fts(rowid, id, content, tags, category) "
        "SELECT rowid, id, content, tags, category FROM memories WHERE deleted_at IS NULL"
    )
    _recreate_memory_fts_triggers(conn, external_content=external)


def migrate_fts5_external_content(conn: AnyConnection) -> dict[str, Any]:
    """Safely and idempotently migrate ``memories_fts`` to external-content mode.

    If ``memories_fts`` already uses ``content='memories', content_rowid='rowid'``,
    ``tokenize='unicode61'`` (no porter), and ``id UNINDEXED``, this only updates
    sync triggers if ``memories_au`` is unscoped. Otherwise, drops and recreates
    ``memories_fts`` inside a SAVEPOINT, indexes active rows, installs scoped
    triggers, and runs ``optimize``.
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='memories_fts'"
    ).fetchone()
    if row:
        create_sql = row[0] or ""
        has_porter = "porter" in create_sql.lower()
        has_id_unindexed = bool(
            re.search(r'[(,]\s*["\']?id["\']?\s+unindexed\b', create_sql, re.IGNORECASE)
        )
        is_external = _is_external_content_fts(conn)
        if not has_porter and has_id_unindexed and is_external:
            triggers_ok = (
                _is_valid_memories_ai(conn)
                and _is_valid_memories_ad(conn, True)
                and _is_scoped_memories_au(conn, external_content=True)
            )
            triggers_updated = False
            if not triggers_ok:
                _recreate_memory_fts_triggers(conn, external_content=True)
                triggers_updated = True
            count_row = conn.execute("SELECT COUNT(*) FROM memories_fts_docsize").fetchone()
            count = int(count_row[0]) if count_row is not None else 0
            return {
                "migrated": False,
                "triggers_updated": triggers_updated,
                "optimized": False,
                "indexed_rows": count,
            }

    for attempt in range(3):
        try:
            conn.execute("SAVEPOINT fts5_ext_sp")
            try:
                if row:
                    conn.execute("DROP TABLE IF EXISTS memories_fts")
                _create_fts5_table(conn)
                conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('optimize')")
                conn.execute("RELEASE SAVEPOINT fts5_ext_sp")
            except Exception as e:
                logger.warning("migrate_fts5_external_content failed: %s", e)
                try:
                    conn.execute("ROLLBACK TO SAVEPOINT fts5_ext_sp")
                    conn.execute("RELEASE SAVEPOINT fts5_ext_sp")
                except Exception:
                    pass
                raise
            count_row = conn.execute("SELECT COUNT(*) FROM memories WHERE deleted_at IS NULL").fetchone()
            count = int(count_row[0]) if count_row is not None else 0
            return {
                "migrated": True,
                "triggers_updated": True,
                "optimized": True,
                "indexed_rows": count,
            }
        except Exception as e:
            logger.warning("migrate_fts5_external_content attempt %d failed: %s", attempt + 1, e)
            if attempt == 2:
                raise
            time.sleep(0.05 * (attempt + 1))

    return {"migrated": False, "triggers_updated": False, "optimized": False, "indexed_rows": 0}


def _migrate_fts5_porter_tokenizer(conn: AnyConnection) -> None:
    """Create or upgrade memories_fts to external-content unicode61 + scoped triggers.

    Retains its historic name for compatibility with callers in db_migrations.py
    and memory_common.py. Delegates to :func:`migrate_fts5_external_content`.
    """
    try:
        migrate_fts5_external_content(conn)
    except Exception as e:
        logger.warning("_migrate_fts5_porter_tokenizer failed: %s", e)


def _migrate_ensure_fts_triggers(conn: AnyConnection) -> None:
    """Recreate the FTS5 sync triggers if missing (or upgrade unscoped memories_au).

    Supports both external-content and legacy content-bearing ``memories_fts``
    virtual tables.
    """
    fts_exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories_fts'"
    ).fetchone()
    if not fts_exists:
        return
    external = _is_external_content_fts(conn)
    existing = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger'"
        ).fetchall()
    }
    if "memories_ai" not in existing or not _is_valid_memories_ai(conn):
        conn.execute("DROP TRIGGER IF EXISTS memories_ai")
        conn.execute(_memories_ai_sql())
    if "memories_ad" not in existing or not _is_valid_memories_ad(conn, external):
        conn.execute("DROP TRIGGER IF EXISTS memories_ad")
        conn.execute(_memories_ad_sql(external))
    if "memories_au" not in existing or not _is_scoped_memories_au(conn, external_content=external):
        conn.execute("DROP TRIGGER IF EXISTS memories_au")
        conn.execute(_memories_au_sql(external))
    # Recreate kg_entities_fts triggers if the kg_entities table was
    # dropped and recreated by a later migration (e.g. 041) which
    # destroys triggers created by migration 000.
    kg_fts_exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kg_entities_fts'"
    ).fetchone()
    if kg_fts_exists:
        if "kg_entities_fts_ai" not in existing:
            conn.execute(
                "CREATE TRIGGER kg_entities_fts_ai AFTER INSERT ON kg_entities BEGIN"
                " INSERT INTO kg_entities_fts(rowid, name, entity_type)"
                " VALUES (new.id, new.name, new.entity_type); END"
            )
        if "kg_entities_fts_ad" not in existing:
            conn.execute(
                "CREATE TRIGGER kg_entities_fts_ad AFTER DELETE ON kg_entities BEGIN"
                " INSERT INTO kg_entities_fts(kg_entities_fts, rowid, name, entity_type)"
                " VALUES ('delete', old.id, old.name, old.entity_type); END"
            )
        if "kg_entities_fts_au" not in existing:
            conn.execute(
                "CREATE TRIGGER kg_entities_fts_au"
                " AFTER UPDATE OF id, name, entity_type ON kg_entities BEGIN"
                " INSERT INTO kg_entities_fts(kg_entities_fts, rowid, name, entity_type)"
                " VALUES ('delete', old.id, old.name, old.entity_type);"
                " INSERT INTO kg_entities_fts(rowid, name, entity_type)"
                " VALUES (new.id, new.name, new.entity_type); END"
            )
