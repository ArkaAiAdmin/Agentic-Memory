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

import argparse
import json
import logging
import math
import os
import sqlite3
import sys
import time
from pathlib import Path

from typing import Any

# Default cap on per-note indexing tasks enqueued in a single cron run so
# repair never floods tens of thousands of synchronous INSERT+COMMIT rows.
DEFAULT_MAX_BATCH = 200
# Hard wall-clock budget per run (well under the 120s cron timeout).
DEFAULT_TIME_BUDGET_S = 30.0
# Ephemeral auto-save records are excluded from repair/index-drift enforcement
# without deleting or mutating any user auto_save memories.
DEFAULT_EXCLUDE_CATEGORIES: frozenset[str] = frozenset({"auto_save"})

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


def _normalize_exclude_categories(
    exclude_categories: str | frozenset[str] | set[str] | tuple[str, ...] | list[str] | None,
) -> frozenset[str]:
    if exclude_categories is None:
        return DEFAULT_EXCLUDE_CATEGORIES
    if isinstance(exclude_categories, str):
        raw = exclude_categories.strip()
        return frozenset({raw}) if raw else frozenset()
    return frozenset(c.strip() for c in exclude_categories if isinstance(c, str) and c.strip())


def _memories_has_category_column(conn) -> bool:
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(memories)").fetchall()}
        return "category" in cols
    except Exception:
        return False


def _category_exclusion_sql(
    conn,
    exclude_categories: frozenset[str],
    *,
    alias: str = "",
) -> tuple[str, list[str]]:
    if not exclude_categories or not _memories_has_category_column(conn):
        return "", []
    ordered = sorted(exclude_categories)
    ph = ",".join("?" for _ in ordered)
    col = f"{alias}.category" if alias else "category"
    return f" AND COALESCE({col}, '') NOT IN ({ph})", ordered


def _count_excluded_memories(conn, exclude_categories: frozenset[str]) -> int:
    if not exclude_categories or not _memories_has_category_column(conn):
        return 0
    ordered = sorted(exclude_categories)
    ph = ",".join("?" for _ in ordered)
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM memories "
            "WHERE deleted_at IS NULL "
            "AND COALESCE(content, '') != '' "
            "AND created_at < datetime('now', '-1 hour') "
            f"AND COALESCE(category, '') IN ({ph})",
            ordered,
        ).fetchone()
        return int(row[0]) if row else 0
    except Exception:
        return 0


def _eligible_active_memory_ids(
    conn,
    *,
    exclude_categories: str | frozenset[str] | set[str] | tuple[str, ...] | list[str] | None = DEFAULT_EXCLUDE_CATEGORIES,
) -> list[str]:
    excl = _normalize_exclude_categories(exclude_categories)
    excl_sql, excl_params = _category_exclusion_sql(conn, excl)
    return [
        row[0]
        for row in conn.execute(
            "SELECT id FROM memories "
            "WHERE deleted_at IS NULL "
            "AND COALESCE(content, '') != '' "
            f"AND created_at < datetime('now', '-1 hour'){excl_sql}",
            excl_params,
        ).fetchall()
    ]


def inspect_vec_index_health(
    conn,
    *,
    expected_model_id: str | None = None,
    expected_dim: int | None = None,
    eligible_active_count: int | None = None,
    exclude_categories: str | frozenset[str] | set[str] | tuple[str, ...] | list[str] | None = DEFAULT_EXCLUDE_CATEGORIES,
) -> dict[str, Any]:
    """Check memory_vec_idx count, dim, model_id, and blob against active encoder."""
    model_id, exp_dim = resolve_active_encoder_spec(expected_model_id, expected_dim)
    excl = _normalize_exclude_categories(exclude_categories)
    if eligible_active_count is None:
        excl_sql, excl_params = _category_exclusion_sql(conn, excl)
        eligible_active_count = conn.execute(
            "SELECT COUNT(*) FROM memories "
            "WHERE deleted_at IS NULL "
            "AND COALESCE(content, '') != '' "
            f"AND created_at < datetime('now', '-1 hour'){excl_sql}",
            excl_params,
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
        excl_join_sql, excl_join_params = _category_exclusion_sql(conn, excl, alias="m")
        vec_keys_count = conn.execute(
            "SELECT COUNT(*) FROM memory_vec_keys vk "
            "INNER JOIN memories m ON m.id = vk.memory_id "
            "WHERE m.deleted_at IS NULL "
            "AND COALESCE(m.content, '') != '' "
            f"AND m.created_at < datetime('now', '-1 hour'){excl_join_sql}",
            excl_join_params,
        ).fetchone()[0]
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
    exclude_categories: frozenset[str] | set[str] | tuple[str, ...] | list[str] | None = DEFAULT_EXCLUDE_CATEGORIES,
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
        excl = _normalize_exclude_categories(exclude_categories)
        eligible_ids = _eligible_active_memory_ids(conn, exclude_categories=excl)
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
                    exclude_categories=excl,
                )
                if health["healthy"]:
                    return []
                logger.warning(
                    "find_unindexed_memories detected corrupt/stale memory_vec_idx: %s",
                    health["reasons"],
                )
                return eligible_ids
            return eligible_ids

        excl_sql, excl_params = _category_exclusion_sql(conn, excl, alias="m")
        missing_embeddings = [
            row[0]
            for row in conn.execute(
                "SELECT m.id FROM memories m "
                "LEFT JOIN memory_embeddings e ON e.memory_id = m.id "
                "WHERE e.memory_id IS NULL "
                "AND m.deleted_at IS NULL "
                "AND COALESCE(m.content, '') != '' "
                f"AND m.created_at < datetime('now', '-1 hour'){excl_sql}",
                excl_params,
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
                exclude_categories=excl,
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


def find_unvectorized_memories(
    conn,
    *,
    exclude_categories: frozenset[str] | set[str] | tuple[str, ...] | list[str] | None = DEFAULT_EXCLUDE_CATEGORIES,
) -> list[str]:
    """Find memory IDs that exist but lack vec_keys.

    Only considers active non-empty memories older than 1 hour (excluding
    configured categories such as ``auto_save`` by default).
    """
    try:
        excl = _normalize_exclude_categories(exclude_categories)
        excl_sql, excl_params = _category_exclusion_sql(conn, excl, alias="m")
        return [row[0] for row in conn.execute(
            "SELECT m.id FROM memories m "
            "LEFT JOIN memory_vec_keys v ON v.memory_id = m.id "
            "WHERE v.memory_id IS NULL "
            "AND m.deleted_at IS NULL "
            "AND COALESCE(m.content, '') != '' "
            f"AND m.created_at < datetime('now', '-1 hour'){excl_sql}",
            excl_params,
        ).fetchall()]
    except Exception as exc:
        logger.warning("find_unvectorized_memories query failed: %s", exc)
        return []


def cleanup_permanently_failed_tasks(conn, days: int = 7) -> int:
    """Remove permanently-failed tasks older than `days` days.

    Preserves any caller-owned outer transaction using a SAVEPOINT.
    Returns the number of rows deleted.
    """
    safe_days = max(0, int(days))
    in_outer = bool(getattr(conn, "in_transaction", False))
    sp_open = False
    try:
        if in_outer:
            conn.execute("SAVEPOINT repair_cleanup_failed_sp")
            sp_open = True
        cur = conn.execute(
            "DELETE FROM task_queue "
            "WHERE status = 'failed' "
            "AND attempts >= max_attempts "
            "AND created_at < datetime('now', ?)",
            (f"-{safe_days} days",),
        )
        deleted = int(cur.rowcount or 0)
        if sp_open:
            conn.execute("RELEASE SAVEPOINT repair_cleanup_failed_sp")
        else:
            conn.commit()
        return deleted
    except Exception as exc:
        if sp_open:
            try:
                conn.execute("ROLLBACK TO SAVEPOINT repair_cleanup_failed_sp")
                conn.execute("RELEASE SAVEPOINT repair_cleanup_failed_sp")
            except Exception:
                pass
        logger.warning("cleanup_permanently_failed_tasks failed: %s", exc)
        return 0


def _fetch_memory_payloads(
    conn,
    memory_ids: list[str],
    *,
    deadline: float | None = None,
) -> tuple[dict[str, dict[str, Any]], int, bool]:
    """Fetch ``{memory_id, content, tenant_id}`` payloads in bounded SQL chunks.

    Returns ``(payloads_by_id, skipped_empty_content, budget_exhausted)``.
    Gracefully defaults ``tenant_id`` to ``'default'`` on legacy/test schemas
    without that column.
    """
    if not memory_ids:
        return {}, 0, False
    cols = {row[1] for row in conn.execute("PRAGMA table_info(memories)").fetchall()}
    has_tenant = "tenant_id" in cols
    tenant_expr = "COALESCE(tenant_id, 'default')" if has_tenant else "'default'"
    has_deleted = "deleted_at" in cols
    deleted_clause = " AND deleted_at IS NULL" if has_deleted else ""

    payloads: dict[str, dict[str, Any]] = {}
    skipped_empty = 0
    budget_exhausted = False
    chunk_size = 900
    for start in range(0, len(memory_ids), chunk_size):
        if deadline is not None and time.monotonic() >= deadline:
            budget_exhausted = True
            break
        chunk = memory_ids[start : start + chunk_size]
        ph = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"SELECT id, content, {tenant_expr} FROM memories "
            f"WHERE id IN ({ph}){deleted_clause}",
            chunk,
        ).fetchall()
        for mid, content, tenant_id in rows:
            if not content:
                skipped_empty += 1
                continue
            payloads[mid] = {
                "memory_id": mid,
                "content": content,
                "tenant_id": tenant_id or "default",
            }
    return payloads, skipped_empty, budget_exhausted


def _has_active_vec_rebuild(conn) -> bool:
    """Return True if a ``vec_index_rebuild`` task is already pending or processing."""
    row = conn.execute(
        "SELECT 1 FROM task_queue "
        "WHERE task_type = 'vec_index_rebuild' "
        "AND status IN ('pending', 'processing') "
        "LIMIT 1"
    ).fetchone()
    return row is not None


def _canonicalize_payload(raw: str | dict[str, Any]) -> tuple[str, str | None]:
    """Return ``(canonical_json, memory_id_or_none)`` for deduplication."""
    if isinstance(raw, dict):
        obj: Any = raw
        canonical = json.dumps(raw, sort_keys=True, default=str)
    else:
        try:
            obj = json.loads(raw)
            canonical = json.dumps(obj, sort_keys=True, default=str)
        except (TypeError, ValueError):
            obj = None
            canonical = str(raw)
    mem_id = obj.get("memory_id") if isinstance(obj, dict) else None
    return canonical, (str(mem_id) if mem_id is not None else None)


def _batch_enqueue_tasks(
    conn,
    tasks: list[tuple[str, dict[str, Any], int]],
    *,
    vec_rebuild_task: tuple[dict[str, Any], int] | None = None,
) -> dict[str, Any]:
    """Deduplicate and insert ``(task_type, payload, priority)`` rows in one transaction.

    Checks active ``vec_index_rebuild`` tasks (``pending`` or ``processing``)
    inside the same ``BEGIN IMMEDIATE`` / ``SAVEPOINT`` transaction to close
    TOCTOU races, and deduplicates against both ``pending`` and ``processing``
    rows using canonicalized JSON and ``(task_type, memory_id)``.
    """
    if not tasks and vec_rebuild_task is None:
        return {
            "count": 0,
            "vec_rebuild_inserted": False,
            "inserted_memory_ids": set(),
        }

    in_outer = bool(getattr(conn, "in_transaction", False))
    if in_outer:
        conn.execute("SAVEPOINT repair_batch_enqueue_sp")
        sp_open = True
    else:
        conn.execute("BEGIN IMMEDIATE")
        sp_open = False

    try:
        all_tasks = list(tasks)
        if vec_rebuild_task is not None and not _has_active_vec_rebuild(conn):
            vr_payload, vr_priority = vec_rebuild_task
            all_tasks.insert(0, ("vec_index_rebuild", vr_payload, vr_priority))

        if not all_tasks:
            if sp_open:
                conn.execute("RELEASE SAVEPOINT repair_batch_enqueue_sp")
            else:
                conn.commit()
            return {
                "count": 0,
                "vec_rebuild_inserted": False,
                "inserted_memory_ids": set(),
            }

        serialized: list[tuple[str, str, int, str | None]] = []
        for task_type, payload, priority in all_tasks:
            canonical, mem_id = _canonicalize_payload(payload)
            serialized.append((task_type, canonical, int(priority), mem_id))
        task_types = sorted({t[0] for t in serialized})

        ph = ",".join("?" for _ in task_types)
        existing_canonical: set[tuple[str, str]] = set()
        existing_mem_ids: set[tuple[str, str]] = set()
        for row_type, row_payload in conn.execute(
            f"SELECT task_type, payload FROM task_queue "
            f"WHERE status IN ('pending', 'processing') AND task_type IN ({ph})",
            task_types,
        ).fetchall():
            canon, mem_id = _canonicalize_payload(row_payload)
            existing_canonical.add((row_type, canon))
            if mem_id is not None:
                existing_mem_ids.add((row_type, mem_id))

        to_insert: list[tuple[str, str, int]] = []
        seen_canonical: set[tuple[str, str]] = set()
        seen_mem_ids: set[tuple[str, str]] = set()
        vec_rebuild_inserted = False
        inserted_memory_ids: set[str] = set()
        for task_type, payload_json, priority, mem_id in serialized:
            key = (task_type, payload_json)
            mem_key = (task_type, mem_id) if mem_id is not None else None
            if (
                key in existing_canonical
                or key in seen_canonical
                or (mem_key is not None and (mem_key in existing_mem_ids or mem_key in seen_mem_ids))
            ):
                continue
            seen_canonical.add(key)
            if mem_key is not None:
                seen_mem_ids.add(mem_key)
                inserted_memory_ids.add(mem_id)
            if task_type == "vec_index_rebuild":
                vec_rebuild_inserted = True
            to_insert.append((task_type, payload_json, priority))

        if to_insert:
            conn.executemany(
                "INSERT INTO task_queue (task_type, payload, priority) VALUES (?, ?, ?)",
                to_insert,
            )

        if sp_open:
            conn.execute("RELEASE SAVEPOINT repair_batch_enqueue_sp")
        else:
            conn.commit()
        return {
            "count": len(to_insert),
            "vec_rebuild_inserted": vec_rebuild_inserted,
            "inserted_memory_ids": inserted_memory_ids,
        }
    except Exception:
        if sp_open:
            conn.execute("ROLLBACK TO SAVEPOINT repair_batch_enqueue_sp")
            conn.execute("RELEASE SAVEPOINT repair_batch_enqueue_sp")
        else:
            conn.rollback()
        raise


def repair_unindexed(
    conn,
    *,
    expected_model_id: str | None = None,
    expected_dim: int | None = None,
    max_batch: int = DEFAULT_MAX_BATCH,
    time_budget_s: float = DEFAULT_TIME_BUDGET_S,
    exclude_categories: str | frozenset[str] | set[str] | tuple[str, ...] | list[str] | None = DEFAULT_EXCLUDE_CATEGORIES,
) -> dict:
    """Main repair logic with bounded single-transaction batch enqueue and time budget.

    Emits ``{"memory_id": id, "content": content, "tenant_id": tenant_id}``
    matching ``background/background_worker.py`` handlers. When
    ``inspect_vec_index_health`` reports an unhealthy index (e.g., dim/count
    mismatch), enqueues a single deduplicated ``vec_index_rebuild`` task plus
    at most ``max_batch`` ``embedding_index`` tasks instead of ``3 * N`` tasks.
    Ephemeral categories (default: ``{"auto_save"}``) are excluded without
    deleting or mutating any memory rows.
    """
    from background.background_queue import init_task_queue

    started = time.monotonic()
    if isinstance(time_budget_s, bool):
        raise ValueError("time_budget_s must be a finite non-negative number, not bool")
    try:
        budget_val = float(time_budget_s)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"time_budget_s must be a finite non-negative number, got {time_budget_s!r}"
        ) from exc
    if not math.isfinite(budget_val) or budget_val < 0.0:
        raise ValueError(
            f"time_budget_s must be finite and >= 0, got {time_budget_s!r}"
        )
    safe_time_budget_s = budget_val
    deadline = started + safe_time_budget_s
    budget_exhausted = False
    if isinstance(max_batch, bool) or not isinstance(max_batch, int):
        raise ValueError(
            f"max_batch must be an int (not bool), got {type(max_batch).__name__}"
        )
    safe_max_batch = max(0, max_batch)
    effective_excluded = _normalize_exclude_categories(exclude_categories)

    if safe_time_budget_s == 0.0 or time.monotonic() >= deadline:
        summary = {
            "unindexed_found": 0,
            "unvectorized_found": 0,
            "total_repaired": 0,
            "tasks_enqueued": 0,
            "vec_index_rebuild_enqueued": False,
            "max_batch": safe_max_batch,
            "capped": False,
            "skipped_empty_content": 0,
            "stale_tasks_cleaned": 0,
            "excluded_categories": sorted(effective_excluded),
            "excluded_count": 0,
            "time_budget_s": safe_time_budget_s,
            "budget_exhausted": True,
            "elapsed_s": round(time.monotonic() - started, 4),
            "vec_index_health": {"healthy": None, "reasons": ["budget_exhausted"]},
        }
        logger.info("repair_unindexed complete: %s", summary)
        return summary

    has_task_queue = (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_queue'"
        ).fetchone()
        is not None
    )
    if not has_task_queue:
        init_task_queue(conn)

    excluded_count = _count_excluded_memories(conn, effective_excluded)
    health = inspect_vec_index_health(
        conn,
        expected_model_id=expected_model_id,
        expected_dim=expected_dim,
        exclude_categories=effective_excluded,
    )
    unindexed = set(
        find_unindexed_memories(
            conn,
            expected_model_id=expected_model_id,
            expected_dim=expected_dim,
            exclude_categories=effective_excluded,
        )
    )
    unvectorized = (
        set()
        if time.monotonic() >= deadline
        else set(find_unvectorized_memories(conn, exclude_categories=effective_excluded))
    )
    if time.monotonic() >= deadline:
        budget_exhausted = True
    all_needing_repair = sorted(unindexed | unvectorized)
    capped = len(all_needing_repair) > safe_max_batch
    batch_ids = [] if budget_exhausted else all_needing_repair[:safe_max_batch]

    payloads_by_id, skipped_empty, fetch_exhausted = _fetch_memory_payloads(
        conn, batch_ids, deadline=deadline
    )
    budget_exhausted = budget_exhausted or fetch_exhausted

    tasks_to_enqueue: list[tuple[str, dict[str, Any], int]] = []
    vec_rebuild_task: tuple[dict[str, Any], int] | None = None

    if not budget_exhausted:
        if not health["healthy"]:
            if batch_ids or health.get("active_count", 0) > 0:
                reasons_tag = ",".join(str(r) for r in health.get("reasons", [])[:5])
                vec_rebuild_task = (
                    {
                        "force": True,
                        "reason": f"repair_unindexed:{reasons_tag or 'unhealthy'}",
                    },
                    10,
                )
            for memory_id in batch_ids:
                if time.monotonic() >= deadline:
                    budget_exhausted = True
                    break
                payload = payloads_by_id.get(memory_id)
                if payload is None:
                    continue
                tasks_to_enqueue.append(("embedding_index", payload, 0))
        else:
            for memory_id in batch_ids:
                if time.monotonic() >= deadline:
                    budget_exhausted = True
                    break
                payload = payloads_by_id.get(memory_id)
                if payload is None:
                    continue
                if memory_id in unindexed or memory_id in unvectorized:
                    tasks_to_enqueue.append(("embedding_index", payload, 0))
                    tasks_to_enqueue.append(("kg_and_fact_index", payload, 0))
                tasks_to_enqueue.append(("semantic_backlinks", payload, 0))

    batch_result = (
        {"count": 0, "vec_rebuild_inserted": False, "inserted_memory_ids": set()}
        if budget_exhausted and not tasks_to_enqueue and vec_rebuild_task is None
        else _batch_enqueue_tasks(
            conn,
            tasks_to_enqueue,
            vec_rebuild_task=vec_rebuild_task,
        )
    )
    cleaned = 0 if time.monotonic() >= deadline else cleanup_permanently_failed_tasks(conn)

    summary = {
        "unindexed_found": len(unindexed),
        "unvectorized_found": len(unvectorized),
        "total_repaired": len(batch_result["inserted_memory_ids"]),
        "tasks_enqueued": batch_result["count"],
        "vec_index_rebuild_enqueued": batch_result["vec_rebuild_inserted"],
        "max_batch": safe_max_batch,
        "capped": capped,
        "skipped_empty_content": skipped_empty,
        "stale_tasks_cleaned": cleaned,
        "excluded_categories": sorted(effective_excluded),
        "excluded_count": excluded_count,
        "time_budget_s": safe_time_budget_s,
        "budget_exhausted": budget_exhausted,
        "elapsed_s": round(time.monotonic() - started, 4),
        "vec_index_health": health,
    }
    logger.info("repair_unindexed complete: %s", summary)
    return summary


def main(argv: list[str] | None = None):
    """Entry point when run as a standalone cron script."""
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(
        description="Repair unindexed/unvectorized memories in bounded batches."
    )
    parser.add_argument(
        "--max-batch",
        type=int,
        default=DEFAULT_MAX_BATCH,
        help=f"Maximum memories to enqueue per run (default: {DEFAULT_MAX_BATCH}).",
    )
    parser.add_argument(
        "--time-budget-s",
        type=float,
        default=DEFAULT_TIME_BUDGET_S,
        help=f"Wall-clock time budget in seconds per run (default: {DEFAULT_TIME_BUDGET_S}).",
    )
    parser.add_argument(
        "--include-auto-save",
        action="store_true",
        default=False,
        help="Include category='auto_save' memories during repair.",
    )
    args = parser.parse_args(argv)
    if args.max_batch < 0:
        parser.error("--max-batch must be >= 0")
    if not math.isfinite(args.time_budget_s) or args.time_budget_s < 0:
        parser.error("--time-budget-s must be a finite number >= 0")
    exclude_categories = frozenset() if args.include_auto_save else DEFAULT_EXCLUDE_CATEGORIES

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
        result = repair_unindexed(
            conn,
            max_batch=args.max_batch,
            time_budget_s=args.time_budget_s,
            exclude_categories=exclude_categories,
        )

    print(f"Repair complete: {result}")


if __name__ == "__main__":
    main()
