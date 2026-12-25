#!/usr/bin/env python3
"""Phase 4A: Orphan index repair cron job.

Finds memories that exist in the DB but lack embeddings or vec_keys
(indicating permanently-failed background indexing tasks) and
re-enqueues the appropriate background tasks for them.

Also cleans up permanently-failed tasks older than 7 days from
the task_queue table.

Runs every 6 hours. The 1-hour grace period avoids re-enqueuing tasks
for memories that were just saved and whose background tasks are still
pending.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import sys
from pathlib import Path

from typing import Any

# Ensure repo root is on sys.path for imports.
_repo_root = Path(__file__).resolve().parent.parent
if str(_repo_root) not in sys.path:
    sys.path.insert(0, str(_repo_root))

logger = logging.getLogger(__name__)

# Known output dimensions for supported local embedding models so cron checks
# can detect mock/corrupt index dimensions without triggering model downloads.
KNOWN_MODEL_DIMS: dict[str, int] = {
    "BAAI/bge-base-en-v1.5": 768,
    "BAAI/bge-small-en-v1.5": 384,
    "BAAI/bge-large-en-v1.5": 1024,
    "minishlab/potion-base-8M": 256,
    "minishlab/potion-base-4M": 128,
    "minishlab/potion-base-2M": 64,
    "sentence-transformers/all-MiniLM-L6-v2": 384,
    "sentence-transformers/all-mpnet-base-v2": 768,
}


def resolve_active_encoder_spec(
    expected_model_id: str | None = None,
    expected_dim: int | None = None,
) -> tuple[str | None, int | None]:
    """Resolve active encoder (model_id, dim) without downloading models."""
    model_id = expected_model_id
    if model_id is None:
        env_model = os.environ.get("MEMORY_EMBEDDING_MODEL_ID")
        if env_model:
            model_id = env_model
        else:
            try:
                from infra._lazy_imports import get_config

                cfg_model = getattr(get_config(), "embedding_model_id", None)
                if cfg_model:
                    model_id = str(cfg_model)
            except Exception as exc:
                logger.debug("resolve_active_encoder_spec config lookup failed: %s", exc)
            if not model_id:
                try:
                    from infra.embedding_search import MODEL_ID

                    model_id = MODEL_ID
                except Exception as exc:
                    logger.debug("resolve_active_encoder_spec MODEL_ID lookup failed: %s", exc)

    dim = expected_dim
    if dim is None:
        env_dim = os.environ.get("MEMORY_EMBEDDING_DIM")
        if env_dim:
            try:
                parsed = int(env_dim)
                if parsed > 0:
                    dim = parsed
            except ValueError:
                logger.warning("Ignoring invalid MEMORY_EMBEDDING_DIM=%r", env_dim)
    if dim is None:
        try:
            import infra.embedding_search as es_mod

            singleton = getattr(es_mod, "_embedding_search_instance", None)
            loaded_model = getattr(singleton, "model", None) if singleton is not None else None
            if (
                loaded_model is not None
                and getattr(singleton, "_model_loaded", False)
                and not isinstance(loaded_model, es_mod._MockEmbeddingModel)
            ):
                live_dim = getattr(loaded_model, "dim", None)
                if isinstance(live_dim, int) and live_dim > 0:
                    dim = live_dim
        except Exception as exc:
            logger.debug("resolve_active_encoder_spec live dim lookup failed: %s", exc)
    if dim is None and model_id:
        dim = KNOWN_MODEL_DIMS.get(model_id)
    return model_id, dim


def _eligible_active_memory_ids(conn) -> list[str]:
    return [
        row[0]
        for row in conn.execute(
            "SELECT id FROM memories "
            "WHERE deleted_at IS NULL "
            "AND created_at < datetime('now', '-1 hour')"
        ).fetchall()
    ]


def inspect_vec_index_health(
    conn,
    *,
    expected_model_id: str | None = None,
    expected_dim: int | None = None,
    eligible_active_count: int | None = None,
) -> dict[str, Any]:
    """Check memory_vec_idx count, dim, model_id, and blob against active encoder."""
    model_id, exp_dim = resolve_active_encoder_spec(expected_model_id, expected_dim)
    if eligible_active_count is None:
        eligible_active_count = conn.execute(
            "SELECT COUNT(*) FROM memories "
            "WHERE deleted_at IS NULL "
            "AND created_at < datetime('now', '-1 hour')"
        ).fetchone()[0]

    health: dict[str, Any] = {
        "healthy": True,
        "reasons": [],
        "active_count": eligible_active_count,
        "vec_keys_count": None,
        "vec_idx_n_vectors": None,
        "vec_idx_key_count": None,
        "vec_idx_dim": None,
        "vec_idx_model_id": None,
        "expected_dim": exp_dim,
        "expected_model_id": model_id,
    }
    reasons: list[str] = health["reasons"]

    try:
        vec_keys_count = conn.execute("SELECT COUNT(*) FROM memory_vec_keys").fetchone()[0]
        health["vec_keys_count"] = vec_keys_count
    except Exception as exc:
        reasons.append(f"vec_keys_unavailable:{exc}")
        health["healthy"] = False
        return health

    if eligible_active_count == 0:
        return health

    try:
        cols = {
            row[1]
            for row in conn.execute("PRAGMA table_info(memory_vec_idx)").fetchall()
        }
    except Exception as exc:
        reasons.append(f"vec_idx_unavailable:{exc}")
        health["healthy"] = False
        return health

    if not cols:
        reasons.append("missing_vec_idx_table")
        health["healthy"] = False
        return health

    has_model_col = "model_id" in cols
    select_model = "model_id" if has_model_col else "NULL"
    row = conn.execute(
        f"SELECT n_vectors, key_count, dim, {select_model}, length(index_blob) "
        "FROM memory_vec_idx WHERE id = 1"
    ).fetchone()
    if row is None:
        reasons.append("missing_vec_idx")
        health["healthy"] = False
        return health

    n_vectors, key_count, stored_dim, stored_model_id, blob_len = row
    health["vec_idx_n_vectors"] = n_vectors
    health["vec_idx_key_count"] = key_count
    health["vec_idx_dim"] = stored_dim
    health["vec_idx_model_id"] = stored_model_id

    if not blob_len:
        reasons.append("empty_vec_idx_blob")
    if stored_dim is None or stored_dim <= 0:
        reasons.append(f"invalid_dim:{stored_dim}")
    elif exp_dim is not None and stored_dim != exp_dim:
        reasons.append(f"dim_mismatch:{stored_dim}!={exp_dim}")
    if model_id:
        if not has_model_col or not stored_model_id:
            reasons.append(f"model_id_mismatch:{stored_model_id or ''}!={model_id}")
        elif stored_model_id != model_id:
            reasons.append(f"model_id_mismatch:{stored_model_id}!={model_id}")
    if n_vectors is None or n_vectors < eligible_active_count:
        reasons.append(f"count_mismatch:{n_vectors}<{eligible_active_count}")
    if key_count != n_vectors:
        reasons.append(f"key_count_mismatch:{key_count}!={n_vectors}")
    if vec_keys_count < eligible_active_count:
        reasons.append(f"vec_keys_count_mismatch:{vec_keys_count}<{eligible_active_count}")

    health["healthy"] = len(reasons) == 0
    return health


def find_unindexed_memories(
    conn,
    *,
    expected_model_id: str | None = None,
    expected_dim: int | None = None,
) -> list[str]:
    """Find memory IDs that need embedding/vector-index repair.

    Only considers memories older than 1 hour to avoid racing with
    in-flight background tasks for recently-saved memories.

    When ``memory_embeddings`` is empty while ``memory_vec_keys`` is populated,
    verify ``memory_vec_idx`` count, ``dim``, ``model_id``, and blob integrity
    against the active encoder before returning ``[]``. Any mismatch flags all
    eligible active memories so self-healing repairs instead of masking drift.
    """
    try:
        eligible_ids = _eligible_active_memory_ids(conn)
        if not eligible_ids:
            return []

        try:
            has_embeddings = conn.execute(
                "SELECT 1 FROM memory_embeddings LIMIT 1"
            ).fetchone() is not None
        except sqlite3.OperationalError:
            has_embeddings = False
        try:
            has_vec_keys = conn.execute(
                "SELECT 1 FROM memory_vec_keys LIMIT 1"
            ).fetchone() is not None
        except sqlite3.OperationalError:
            has_vec_keys = False

        if not has_embeddings:
            if has_vec_keys:
                health = inspect_vec_index_health(
                    conn,
                    expected_model_id=expected_model_id,
                    expected_dim=expected_dim,
                    eligible_active_count=len(eligible_ids),
                )
                if health["healthy"]:
                    return []
                logger.warning(
                    "find_unindexed_memories detected corrupt/stale memory_vec_idx: %s",
                    health["reasons"],
                )
                return eligible_ids
            return eligible_ids

        missing_embeddings = [
            row[0]
            for row in conn.execute(
                "SELECT m.id FROM memories m "
                "LEFT JOIN memory_embeddings e ON e.memory_id = m.id "
                "WHERE e.memory_id IS NULL "
                "AND m.deleted_at IS NULL "
                "AND m.created_at < datetime('now', '-1 hour')"
            ).fetchall()
        ]
        # Even with legacy memory_embeddings populated, flag corrupt vec_idx rows.
        has_vec_idx_row = False
        try:
            has_vec_idx_row = (
                conn.execute("SELECT 1 FROM memory_vec_idx WHERE id = 1").fetchone()
                is not None
            )
        except Exception:
            has_vec_idx_row = False
        if has_vec_idx_row or has_vec_keys:
            health = inspect_vec_index_health(
                conn,
                expected_model_id=expected_model_id,
                expected_dim=expected_dim,
                eligible_active_count=len(eligible_ids),
            )
            if not health["healthy"]:
                logger.warning(
                    "find_unindexed_memories detected corrupt/stale memory_vec_idx: %s",
                    health["reasons"],
                )
                return eligible_ids
        return missing_embeddings
    except Exception as exc:
        logger.warning("find_unindexed_memories query failed: %s", exc)
        return []


def find_unvectorized_memories(conn) -> list[str]:
    """Find memory IDs that exist but lack vec_keys.

    Only considers memories older than 1 hour.
    """
    try:
        return [row[0] for row in conn.execute(
            "SELECT m.id FROM memories m "
            "LEFT JOIN memory_vec_keys v ON v.memory_id = m.id "
            "WHERE v.memory_id IS NULL "
            "AND m.deleted_at IS NULL "
            "AND m.created_at < datetime('now', '-1 hour')"
        ).fetchall()]
    except Exception as exc:
        logger.warning("find_unvectorized_memories query failed: %s", exc)
        return []


def cleanup_permanently_failed_tasks(conn, days: int = 7) -> int:
    """Remove permanently-failed tasks older than `days` days.

    Returns the number of rows deleted.
    """
    try:
        cur = conn.execute(
            "DELETE FROM task_queue "
            "WHERE status = 'failed' "
            "AND attempts >= max_attempts "
            "AND created_at < datetime('now', ?)",
            (f"-{days} days",),
        )
        conn.commit()
        return cur.rowcount
    except Exception as exc:
        logger.warning("cleanup_permanently_failed_tasks failed: %s", exc)
        return 0


def repair_unindexed(
    conn,
    *,
    expected_model_id: str | None = None,
    expected_dim: int | None = None,
) -> dict:
    """Main repair logic. Returns a summary dict."""
    from background.background_queue import init_task_queue, enqueue_task

    init_task_queue(conn)

    health = inspect_vec_index_health(
        conn,
        expected_model_id=expected_model_id,
        expected_dim=expected_dim,
    )
    unindexed = set(
        find_unindexed_memories(
            conn,
            expected_model_id=expected_model_id,
            expected_dim=expected_dim,
        )
    )
    unvectorized = set(find_unvectorized_memories(conn))
    all_needing_repair = unindexed | unvectorized

    enqueued = 0
    for note_id in all_needing_repair:
        try:
            if note_id in unindexed or note_id in unvectorized:
                enqueue_task(conn, "embedding_index", {"note_id": note_id})
                enqueue_task(conn, "kg_and_fact_index", {"note_id": note_id})
            enqueue_task(conn, "semantic_backlinks", {"note_id": note_id})
            enqueued += 1
        except Exception as exc:
            logger.warning(
                "repair_unindexed: failed to enqueue tasks for %s: %s",
                note_id, exc,
            )

    cleaned = cleanup_permanently_failed_tasks(conn)

    summary = {
        "unindexed_found": len(unindexed),
        "unvectorized_found": len(unvectorized),
        "total_repaired": enqueued,
        "stale_tasks_cleaned": cleaned,
        "vec_index_health": health,
    }
    logger.info("repair_unindexed complete: %s", summary)
    return summary


def main():
    """Entry point when run as a standalone cron script."""
    logging.basicConfig(level=logging.INFO)

    # Flock protection: ensure only one instance runs at a time.
    try:
        from _flock import acquire_lock_or_exit
    except ImportError:
        # Fallback if _flock is not importable from cwd
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from _flock import acquire_lock_or_exit
    acquire_lock_or_exit("cron_repair_unindexed")

    try:
        from infra._lazy_imports import open_db
        from infra.infrastructure import resolve_active_memory_dir
    except ImportError as exc:
        logger.error("Cannot import required modules: %s", exc)
        sys.exit(1)

    env_db = os.environ.get("MEMORY_DB_PATH")
    db_path = Path(env_db) if env_db else resolve_active_memory_dir() / "memory.db"
    with open_db(db_path) as conn:
        result = repair_unindexed(conn)

    print(f"Repair complete: {result}")


if __name__ == "__main__":
    main()
