"""Per-index backfill functions for the backfill pipeline.

Extracted from backfill_all.py (2026-06-20) as part of the god-module
decomposition. Contains the per-index rebuild functions that
``backfill_full`` and ``backfill_incremental`` call:

- _backfill_memories_from_markdown: load memories from .md files
- _backfill_fts: rebuild memories_fts from memories
- _backfill_embeddings: encode all memories into memory_embeddings
- _backfill_chunks: create memory_chunks for memories lacking them
- _backfill_chunks_fts: populate memory_chunks_fts from memory_chunks
- _backfill_backlinks: rebuild backlinks from [[wiki-links]]
- _backfill_vec_index_raw: build usearch vector index
- _backfill_crdt_vectors: backfill version vectors and logical clocks
- _backfill_tiers: backfill tier assignments

Behavior is identical to the inline versions. Re-exported from
backfill_all for backward compat.
"""

from __future__ import annotations

import logging

import json
import os
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from infra.db import AnyConnection


logger = logging.getLogger(__name__)


def _backfill_memories_from_markdown(conn, source_dir: Path, db_path: Path):
    """Scan markdown files and populate memories table (lightweight version)."""
    if not source_dir.exists():
        logger.warning("Source dir %s does not exist", source_dir)
        return

    # Count existing
    existing = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
    if existing > 0:
        return  # Already populated

    # Delegate to rebuild_index for full schema + markdown scan
    try:
        from rebuild_index import rebuild_index

        rebuild_index(str(source_dir), str(db_path))
    except Exception as e:
        logger.error("Could not rebuild memories from markdown: %s", e)


def _has_table(conn, name: str) -> bool:
    try:
        cur = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type in ('table', 'view') AND name = ?",
            (name,),
        )
        return cur.fetchone() is not None
    except Exception:
        return False


def _backfill_fts(conn, tenant_id: str | None = None):
    """Populate memories_fts from memories in a single transaction.

    Uses a ``SAVEPOINT``-wrapped ``delete-all`` + filtered ``INSERT``
    (matching ``infra/fts.py``) for external-content ``memories_fts`` tables
    when rebuilding all tenants so soft-deleted and empty-content rows are
    never indexed. Uses batched ``executemany`` for missing rows on
    standalone FTS5 tables (or tenant-scoped runs).
    """
    if not _has_table(conn, "memories_fts"):
        try:
            conn.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(id, content, tags, category, tokenize='porter unicode61')"
            )
        except Exception as e:
            logger.warning("Cannot create memories_fts: %s", e)
            return

    from infra.fts import _is_external_content_fts

    is_external = _is_external_content_fts(conn)

    if is_external and tenant_id is None:
        savepoint = "fts_backfill_sp"
        sp_active = False
        try:
            conn.execute(f"SAVEPOINT {savepoint}")
            sp_active = True
            conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('delete-all')")
            conn.execute(
                "INSERT INTO memories_fts(rowid, id, content, tags, category) "
                "SELECT rowid, id, content, tags, category FROM memories "
                "WHERE deleted_at IS NULL AND content IS NOT NULL AND content != ''"
            )
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
            sp_active = False
            logger.info("FTS rebuilt via delete-all + filtered insert")
            return
        except Exception as e:
            if sp_active:
                try:
                    conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                    conn.execute(f"RELEASE SAVEPOINT {savepoint}")
                except Exception as rb_err:
                    logger.debug("FTS savepoint rollback failed: %s", rb_err)
            logger.warning("FTS external rebuild failed, falling back to batch insert: %s", e)

    has_docsize = _has_table(conn, "memories_fts_docsize")
    where_clauses = ["m.deleted_at IS NULL", "m.content IS NOT NULL", "m.content != ''"]
    params: list[object] = []
    if tenant_id is not None:
        where_clauses.append("m.tenant_id = ?")
        params.append(tenant_id)
    if has_docsize:
        where_clauses.append("m.rowid NOT IN (SELECT id FROM memories_fts_docsize)")
    else:
        where_clauses.append(
            "NOT EXISTS (SELECT 1 FROM memories_fts f WHERE f.rowid = m.rowid)"
        )
    where_sql = " AND ".join(where_clauses)
    rows = conn.execute(
        f"SELECT m.rowid, m.id, m.content, m.tags, m.category "
        f"FROM memories m WHERE {where_sql}",
        params,
    ).fetchall()
    if not rows:
        logger.info("FTS backfill: up to date (0 missing rows)")
        return

    batch = [
        (rowid, mem_id, content, tags or "", category or "")
        for rowid, mem_id, content, tags, category in rows
        if content
    ]
    if not batch:
        logger.info("FTS backfill: up to date (0 non-empty rows)")
        return

    savepoint = "fts_backfill_sp"
    sp_active = False
    try:
        conn.execute(f"SAVEPOINT {savepoint}")
        sp_active = True
        conn.executemany(
            "INSERT INTO memories_fts(rowid, id, content, tags, category) VALUES (?, ?, ?, ?, ?)",
            batch,
        )
        conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        sp_active = False
        logger.info("FTS backfilled: %d rows (batched)", len(batch))
    except Exception as e:
        if sp_active:
            try:
                conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                conn.execute(f"RELEASE SAVEPOINT {savepoint}")
            except Exception as rb_err:
                logger.debug("FTS savepoint rollback failed: %s", rb_err)
        logger.debug("Batched FTS insert failed (%s); falling back per-row", e)
        inserted = 0
        for item in batch:
            try:
                conn.execute(
                    "INSERT INTO memories_fts(rowid, id, content, tags, category) VALUES (?, ?, ?, ?, ?)",
                    item,
                )
                inserted += 1
            except Exception as row_err:
                logger.debug("FTS insert failed for rowid %s: %s", item[0], row_err)
        logger.info("FTS backfilled: %d/%d rows (fallback)", inserted, len(batch))


def _is_mock_revision_str(rev: str | None) -> bool:
    """Return True if *rev* identifies a synthetic/mock embedding revision."""
    if not rev:
        return False
    low = str(rev).lower()
    return low.startswith("mock-") or low.startswith("mock:")


def _backfill_embeddings(conn, tenant_id: str | None = None):
    """Batch-encode missing, dim-mismatched, or mock-revision memories into memory_embeddings.

    Always triggers ``es._ensure_model()`` so fresh CLI invocations load the
    configured embedding model instead of silently skipping. Preserves each
    memory's own ``memories.tenant_id`` when ``tenant_id`` is None.
    """
    try:
        from infra.embedding_search import _is_mock_model, get_embedding_search

        es = get_embedding_search()
        if not es._ensure_model():
            logger.warning("Embedding model unavailable — skipping embeddings backfill")
            return 0
    except Exception as e:
        logger.warning("Cannot load embedding model: %s", e)
        return 0

    if not _has_table(conn, "memories") or not _has_table(conn, "memory_embeddings"):
        return 0

    expected_dim = int(es.model.dim)
    expected_rev = (
        es._effective_model_revision()
        if hasattr(es, "_effective_model_revision")
        else str(getattr(es, "_model_revision", ""))
    )
    is_real_model = not _is_mock_model(es.model)

    mem_cols = {
        r[1] for r in conn.execute("PRAGMA table_info(memories)").fetchall()
    }
    has_mem_tenant = "tenant_id" in mem_cols
    has_deleted_at = "deleted_at" in mem_cols
    where_parts = ["deleted_at IS NULL"] if has_deleted_at else []
    params: list = []
    if tenant_id is not None and has_mem_tenant:
        where_parts.append("tenant_id = ?")
        params.append(tenant_id)
    where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
    tenant_expr = "tenant_id" if has_mem_tenant else "'default'"
    rows = conn.execute(
        f"SELECT id, content, {tenant_expr} FROM memories {where_sql}",
        params,
    ).fetchall()
    if not rows:
        return 0

    emb_cols = {
        r[1] for r in conn.execute("PRAGMA table_info(memory_embeddings)").fetchall()
    }
    has_emb_dim = "dim" in emb_cols
    has_emb_rev = "model_revision" in emb_cols
    dim_expr = "dim" if has_emb_dim else "NULL"
    rev_expr = "model_revision" if has_emb_rev else "NULL"
    existing_meta: dict[str, tuple[int | None, int | None, str]] = {}
    for mid, dim, blob_len, rev in conn.execute(
        f"SELECT memory_id, {dim_expr}, length(embedding), {rev_expr} FROM memory_embeddings"
    ).fetchall():
        existing_meta[mid] = (dim, blob_len, rev or "")

    by_tenant: dict[str, list[tuple[str, str]]] = {}
    for mid, content, row_tenant in rows:
        if not content:
            continue
        meta = existing_meta.get(mid)
        needs_embed = False
        if meta is None:
            needs_embed = True
        else:
            stored_dim, stored_len, stored_rev = meta
            dim_bad = (has_emb_dim and stored_dim != expected_dim) or (
                stored_len != expected_dim * 4
            )
            rev_bad = has_emb_rev and is_real_model and (
                not stored_rev
                or _is_mock_revision_str(stored_rev)
                or (expected_rev and stored_rev != expected_rev)
            )
            if dim_bad or rev_bad:
                needs_embed = True
        if needs_embed:
            eff_tenant = tenant_id if tenant_id is not None else (row_tenant or "default")
            by_tenant.setdefault(eff_tenant, []).append((mid, content))

    if not by_tenant:
        logger.info("Embeddings backfill: all %d active memories up to date", len(rows))
        return 0

    written = 0
    for eff_tenant, items in by_tenant.items():
        written += int(es.index_embeddings_batch(conn, items, tenant_id=eff_tenant) or 0)
    logger.info("Embeddings backfilled: %d rows", written)
    return written


def _backfill_chunks(conn, tenant_id: str | None = None):
    """Incrementally create memory_chunks for active memories lacking them.

    Never early-returns when ``memory_chunks`` is already non-empty; preserves
    each memory's own ``memories.tenant_id`` when the column exists.
    """
    try:
        from search.chunk_index import _qw5_index_chunks_for
    except ImportError:
        try:
            from search_pipeline import _qw5_index_chunks_for
        except ImportError:
            logger.warning("Cannot import _qw5_index_chunks_for — skipping chunks")
            return 0

    if not _has_table(conn, "memories"):
        return 0

    mem_cols = {
        r[1] for r in conn.execute("PRAGMA table_info(memories)").fetchall()
    }
    has_mem_tenant = "tenant_id" in mem_cols
    has_deleted_at = "deleted_at" in mem_cols
    where_parts = ["deleted_at IS NULL"] if has_deleted_at else []
    params: list = []
    if tenant_id is not None and has_mem_tenant:
        where_parts.append("tenant_id = ?")
        params.append(tenant_id)
    where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
    tenant_expr = "tenant_id" if has_mem_tenant else "'default'"
    rows = conn.execute(
        f"SELECT id, content, {tenant_expr} FROM memories {where_sql}",
        params,
    ).fetchall()

    existing_parents: set[str] = set()
    if _has_table(conn, "memory_chunks"):
        existing_parents = {
            r[0]
            for r in conn.execute("SELECT DISTINCT parent_id FROM memory_chunks").fetchall()
        }

    count = 0
    for mem_id, content, row_tenant in rows:
        if not content or mem_id in existing_parents:
            continue
        eff_tenant = tenant_id if tenant_id is not None else (row_tenant or "default")
        try:
            _qw5_index_chunks_for(conn, mem_id, content, tenant_id=eff_tenant)
            count += 1
        except Exception as e:
            logger.warning("Chunk backfill failed for %s: %s", mem_id, e)
    logger.info("Chunks backfilled: %d memories processed", count)
    return count


def _backfill_chunk_embeddings(conn, tenant_id: str | None = None) -> int:
    """Populate missing, dim-mismatched, or mock-revision rows in memory_chunk_embeddings."""
    if not _has_table(conn, "memory_chunks") or not _has_table(
        conn, "memory_chunk_embeddings"
    ):
        return 0
    try:
        from infra.embedding_search import _is_mock_model, get_embedding_search

        es = get_embedding_search()
        if not es._ensure_model():
            logger.warning(
                "Embedding model unavailable — skipping chunk embeddings backfill"
            )
            return 0
    except Exception as e:
        logger.warning("Cannot load embedding model for chunk embeddings: %s", e)
        return 0

    expected_dim = int(es.model.dim)
    expected_rev = (
        es._effective_model_revision()
        if hasattr(es, "_effective_model_revision")
        else str(getattr(es, "_model_revision", ""))
    )
    is_real_model = not _is_mock_model(es.model)

    has_memories = _has_table(conn, "memories")
    mem_cols = (
        {r[1] for r in conn.execute("PRAGMA table_info(memories)").fetchall()}
        if has_memories
        else set()
    )
    join_sql = "JOIN memories m ON m.id = c.parent_id" if has_memories else ""
    where_parts: list[str] = []
    params: list = []
    if has_memories and "deleted_at" in mem_cols:
        where_parts.append("m.deleted_at IS NULL")
    if tenant_id is not None and has_memories and "tenant_id" in mem_cols:
        where_parts.append("m.tenant_id = ?")
        params.append(tenant_id)
    where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""

    ce_cols = {
        r[1]
        for r in conn.execute("PRAGMA table_info(memory_chunk_embeddings)").fetchall()
    }
    has_ce_dim = "dim" in ce_cols
    has_ce_rev = "model_revision" in ce_cols
    ce_dim_expr = "e.dim" if has_ce_dim else "NULL"
    ce_rev_expr = "e.model_revision" if has_ce_rev else "NULL"

    rows = conn.execute(
        f"""
        SELECT c.id, c.parent_id, c.content, e.chunk_id, {ce_dim_expr},
               length(e.embedding), {ce_rev_expr}
        FROM memory_chunks c
        {join_sql}
        LEFT JOIN memory_chunk_embeddings e ON e.chunk_id = c.id
        {where_sql}
        """,
        params,
    ).fetchall()

    to_embed: list[dict] = []
    for cid, pid, content, e_cid, e_dim, e_len, e_rev in rows:
        if not content:
            continue
        rev = e_rev or ""
        needs_embed = (
            e_cid is None
            or (has_ce_dim and e_dim != expected_dim)
            or e_len != expected_dim * 4
            or (
                has_ce_rev
                and is_real_model
                and (
                    not rev
                    or _is_mock_revision_str(rev)
                    or (expected_rev and rev != expected_rev)
                )
            )
        )
        if needs_embed:
            to_embed.append({"chunk_id": cid, "parent_id": pid, "content": content})

    if not to_embed:
        logger.info("Chunk embeddings backfill: all chunks up to date")
        return 0

    written = 0
    for i in range(0, len(to_embed), 256):
        batch = to_embed[i : i + 256]
        written += int(es.index_chunk_embeddings_batch(conn, batch) or 0)
    logger.info("Chunk embeddings backfilled: %d rows", written)
    return written


def _backfill_chunks_fts(conn):
    """Populate missing memory_chunks_fts rows from memory_chunks (heals partial drift)."""
    if not _has_table(conn, "memory_chunks") or not _has_table(
        conn, "memory_chunks_fts"
    ):
        return 0
    try:
        fts_sql_row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='memory_chunks_fts'"
        ).fetchone()
        fts_sql = (fts_sql_row[0] or "").lower() if fts_sql_row else ""
        is_external = (
            "content=memory_chunks" in fts_sql or "content='memory_chunks'" in fts_sql
        )
        fts_cols = {
            row[1]
            for row in conn.execute("PRAGMA table_info(memory_chunks_fts)").fetchall()
        }
        has_parent_idx = "parent_id" in fts_cols and "chunk_idx" in fts_cols
        cols_sel = (
            "c.id, c.content, c.parent_id, c.chunk_idx"
            if has_parent_idx
            else "c.id, c.content"
        )

        if is_external and _has_table(conn, "memory_chunks_fts_docsize"):
            rows = conn.execute(
                f"SELECT {cols_sel} FROM memory_chunks c "
                "WHERE c.id NOT IN (SELECT id FROM memory_chunks_fts_docsize)"
            ).fetchall()
        elif not is_external:
            rows = conn.execute(
                f"SELECT {cols_sel} FROM memory_chunks c "
                "WHERE c.id NOT IN (SELECT rowid FROM memory_chunks_fts)"
            ).fetchall()
        else:
            conn.execute(
                "INSERT INTO memory_chunks_fts(memory_chunks_fts) VALUES('rebuild')"
            )
            logger.info("Chunks FTS rebuilt via VALUES('rebuild')")
            return 0
    except Exception as e:
        logger.warning("_backfill_chunks_fts failed: %s", e)
        return 0

    inserted = 0
    for row in rows:
        cid, content = row[0], row[1]
        if not content:
            continue
        try:
            if has_parent_idx:
                conn.execute(
                    "INSERT INTO memory_chunks_fts(rowid, content, parent_id, chunk_idx) "
                    "VALUES (?, ?, ?, ?)",
                    (cid, content, row[2], row[3]),
                )
            else:
                conn.execute(
                    "INSERT INTO memory_chunks_fts(rowid, content) VALUES (?, ?)",
                    (cid, content),
                )
            inserted += 1
        except Exception as e:
            logger.warning("_backfill_chunks_fts failed for chunk %s: %s", cid, e)
    logger.info("Chunks FTS backfilled: %d missing rows", inserted)
    return inserted


def _backfill_backlinks(conn):
    """Incrementally backfill backlinks from [[wiki-links]] without duplicates."""
    if not _has_table(conn, "backlinks") or not _has_table(conn, "memories"):
        return 0
    try:
        existing_edges = {
            (r[0], r[1])
            for r in conn.execute("SELECT source_id, target_id FROM backlinks").fetchall()
        }
    except Exception as e:
        logger.warning("_backfill_backlinks failed: %s", e)
        return 0

    rows = conn.execute(
        "SELECT id, content, source_file FROM memories WHERE deleted_at IS NULL"
    ).fetchall()
    all_ids = {r[0] for r in rows}
    count = 0
    for mid, content, source_file in rows:
        if not content:
            continue
        links = re.findall(r"\[\[(.*?)\]\]", content)
        for link in links:
            target = (
                link.split("|")[0].strip().replace(".md", "").lower().replace("\\", "/")
            )
            if target in all_ids and target != mid and (mid, target) not in existing_edges:
                try:
                    from save.backlinks import insert_backlink

                    insert_backlink(conn, mid, target)
                    existing_edges.add((mid, target))
                    count += 1
                except Exception as e:
                    logger.warning("_backfill_backlinks failed: %s", e)
    logger.info("Backlinks backfilled: %d links", count)
    return count


def _backfill_vec_index_raw(db_path: Path, *, force: bool = False):
    """Build usearch vector index from memory_embeddings.

    Runs outside the connection pool to avoid lock conflicts —
    rebuild_vec_index opens its own connections internally.
    """
    try:
        from rebuild_vec_index import rebuild_vec_index

        stats = rebuild_vec_index(str(db_path), force=force)
        logger.info("Vector index rebuilt: %s", stats.get("n_indexed", 0))
    except Exception as e:
        logger.warning("Vector index rebuild failed: %s", e)


def _backfill_chunk_vec_index_raw(db_path: Path, *, force: bool = False):
    """Build chunk-level usearch vector index from memory_chunk_embeddings.

    Runs outside the connection pool to avoid lock conflicts —
    rebuild_chunk_vec_index opens its own connections internally.
    """
    try:
        from rebuild_vec_index import rebuild_chunk_vec_index

        stats = rebuild_chunk_vec_index(str(db_path), force=force)
        logger.info("Chunk vector index rebuilt: %s", stats.get("n_indexed", 0))
    except Exception as e:
        logger.warning("Chunk vector index rebuild failed: %s", e)


def _backfill_crdt_vectors(conn: AnyConnection) -> dict:
    """Backfill version vectors and logical clocks for memories lacking them."""
    _predicate = (
        "(version_vector IS NULL OR version_vector = '{}') "
        "AND COALESCE(logical_clock, 0) = 0"
    )
    missing_row = conn.execute(
        f"SELECT COUNT(*) FROM memories WHERE {_predicate}"
    ).fetchone()
    missing = int(missing_row[0]) if missing_row is not None else 0

    if missing == 0:
        return {"result": "ok", "count": 0}

    from config import get_config

    cfg = get_config()
    agent_id = cfg.agent_id or os.environ.get("MEMORY_AGENT_ID") or "local"
    count = 0

    rows = conn.execute(
        f"SELECT id, created_at FROM memories WHERE {_predicate}"
    ).fetchall()

    from save.pipeline import update_memory_columns

    for note_id, created_at in rows:
        vv = json.dumps({agent_id: 1})
        update_memory_columns(
            conn, note_id, {"version_vector": vv, "logical_clock": 1}
        )
        count += 1

    logger.info("CRDT vectors backfilled: %d/%d memories", count, missing)
    return {"result": "completed", "backfilled": count, "total_missing": missing}


def _backfill_tiers(conn: AnyConnection) -> dict:
    """Backfill tier assignments for memories with NULL tier."""
    from self_directed import _assign_tier, compute_importance

    missing_row = conn.execute(
        "SELECT COUNT(*) FROM memories WHERE tier IS NULL"
    ).fetchone()
    missing = int(missing_row[0]) if missing_row is not None else 0

    if missing == 0:
        return {"result": "ok", "count": 0}

    count = 0
    hots = warms = colds = 0
    rows = conn.execute("SELECT id FROM memories WHERE tier IS NULL").fetchall()

    for (note_id,) in rows:
        importance = compute_importance(conn, note_id)
        tier = _assign_tier(importance)
        try:
            from save.pipeline import update_memory_columns

            update_memory_columns(
                conn, note_id, {"tier": tier, "importance_score": importance}
            )
            count += 1
            if tier == "hot":
                hots += 1
            elif tier == "warm":
                warms += 1
            else:
                colds += 1
        except Exception as e:
            logger.warning("_backfill_tiers failed: %s", e)

    logger.info(
        "Tiers backfilled: %d/%d (hot=%d warm=%d cold=%d)",
        count,
        missing,
        hots,
        warms,
        colds,
    )
    return {
        "result": "completed",
        "backfilled": count,
        "total_missing": missing,
        "hot": hots,
        "warm": warms,
        "cold": colds,
        "skipped": missing - count,
    }


def _backfill_shared_memories(conn, source_dir: Path) -> dict:
    """Restore shared_memories from sidecar JSON files.

    Each sidecar is a `*.shared.json` file sitting alongside the source
    markdown note.  It contains a JSON array of share records written
    by ``_write_shared_sidecar`` in ``memory_sharing.py``.

    Idempotent: uses ``INSERT OR IGNORE`` so re-running the backfill
    does not create duplicates.
    """
    try:
        from memory_sharing import _load_shared_sidecars, _SHARED_TABLE
    except ImportError:
        return {"result": "skipped", "reason": "memory_sharing unavailable"}

    entries = _load_shared_sidecars(source_dir)
    if not entries:
        return {"result": "ok", "count": 0}

    count = 0
    for entry in entries:
        try:
            conn.execute(
                f"INSERT OR IGNORE INTO {_SHARED_TABLE} "
                "(id, agent_id, content, category, tags, shared_at, "
                "source_note_id, metadata, target_agent_id, shared_with, tenant_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    entry.get("shared_id", ""),
                    entry.get("agent_id", ""),
                    entry.get("content", ""),
                    entry.get("category"),
                    entry.get("tags"),
                    entry.get("shared_at", time.time()),
                    entry.get("source_note_id"),
                    entry.get("metadata"),
                    entry.get("target_agent_id"),
                    entry.get("shared_with"),
                    entry.get("tenant_id", "default"),
                ),
            )
            count += 1
        except Exception as e:
            logger.warning("_backfill_shared_memories failed: %s", e)

    logger.info("Shared memories backfilled: %d entries", count)
    return {"result": "completed", "count": count}
