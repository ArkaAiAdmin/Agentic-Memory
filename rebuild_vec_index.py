#!/usr/bin/env python3
from __future__ import annotations

import logging
"""Sprint 4 / 8.2: rebuild the usearch HNSW vector index in-place.

Mirrors ``rebuild_index.py`` (the FTS5 + MEMORY.md regen script), but for
the vector index. Reads every memory in the DB, builds a usearch.Index
with f16 quantization + cosine metric, and persists the index as a
BLOB in the ``memory_vec_idx`` singleton table, with the
key -> memory_id map in ``memory_vec_keys``.

Unlike ``rebuild_index.py`` this script does NOT swap the DB file. It
operates in a single transaction (DELETE + INSERT) on the live DB. The
FP32 vectors stay in the existing ``memory_embeddings`` table for the
search path to rerank against.

Idempotent: re-running on the same DB clears the old index row + key map
and replaces them. Safe on an empty DB (early return, no rows written).

Usage:
    venv/bin/python rebuild_vec_index.py [db_path]
    venv/bin/python rebuild_vec_index.py /tmp/mem.db
"""

import contextlib
import hashlib
import json
import math
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, TYPE_CHECKING

from infra.memory_common import safe_close_db

logger = logging.getLogger(__name__)

import numpy as np
from usearch.index import Index as USearchIndex

from infra.embedding_search import (
    MOCK_MODEL_REVISION,
    MODEL_ID,
    MODEL_REVISION,
    _cache_text,
    _can_write_model_embeddings,
    _chunk_cache_text,
    _chunk_content_hash,
    _content_hash,
    _table_has_column,
    get_embedding_search,
)
from infra.vector_store import (
    _resolve_usearch_add_threads,
    _scalar_kind_to_dtype_str,
    _sidecar_dir_for_db,
)

if TYPE_CHECKING:
    from infra.db import AnyConnection

# Incremental delta HNSW threshold: when fewer than 15% of active vectors
# changed (and index metadata, blob integrity, and keys all match), patch
# the restored USearch index in-place via remove() + add(). At or above
# 15% churn (or on any mismatch/corruption/--force), rebuild from scratch.
INCREMENTAL_CHURN_THRESHOLD = 0.15
INCREMENTAL_CUMULATIVE_CHURN_THRESHOLD = 0.40
INCREMENTAL_MAX_CYCLES = 20
_STATE_MANIFEST_SCHEMA = 1


class _MockWriteBlocked(Exception):
    """Internal sentinel raised inside a write tx when mock writes are forbidden."""


class _ConcurrentWriteDetected(Exception):
    """Internal sentinel raised when DB state changed outside the computed delta."""


@contextlib.contextmanager
def _begin_immediate(conn: AnyConnection):
    """Execute an explicit BEGIN IMMEDIATE transaction with guaranteed rollback."""
    if getattr(conn, "in_transaction", False):
        conn.rollback()
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        if getattr(conn, "in_transaction", False):
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise
    else:
        if getattr(conn, "in_transaction", False):
            conn.execute("COMMIT")


def _is_mock_model(model) -> bool:
    """Return True if *model* is a synthetic/mock embedding fallback."""
    if model is None:
        return False
    if bool(getattr(model, "is_mock", False)):
        return True
    name = type(model).__name__
    return name == "_MockEmbeddingModel" or "mockembedding" in name.lower()


def _effective_model_id(model) -> str:
    """Return the real encoder model_id for *model* (never mask a mock)."""
    if _is_mock_model(model):
        return f"mock:{type(model).__name__}:dim={int(model.dim)}"
    for attr in ("model_id", "model_name"):
        val = getattr(model, attr, None)
        if val:
            return str(val)
    return _resolve_rebuild_model_id()


def _resolve_rebuild_model_id() -> str:
    """Resolve the effective embedding model_id for the rebuild row.

    Env var overrides the module constant; config.toml is the next fallback.
    Mirrors the resolution in ``EmbeddingSearch._load_model`` so the
    ``memory_vec_idx.model_id`` column always matches what the searcher
    actually uses.
    """
    env_id = os.environ.get("MEMORY_EMBEDDING_MODEL_ID")
    if env_id:
        return env_id
    try:
        from infra._lazy_imports import get_config
        cfg_id = getattr(get_config(), "embedding_model_id", None)
        if cfg_id:
            return str(cfg_id)
    except Exception as e:
        logger.warning("_resolve_rebuild_model_id failed: %s", e)
    return MODEL_ID


# Index settings. These are written into the memory_vec_idx singleton
# so the search path can re-instantiate the Index with the same params.
VEC_INDEX_METRIC = "cos"
VEC_INDEX_DTYPE = "f16"
VEC_INDEX_CONNECTIVITY = 16
VEC_INDEX_EXPANSION_ADD = 128
VEC_INDEX_EXPANSION_SEARCH = 64

# Chunk-level index settings (identical defaults)
CHUNK_VEC_INDEX_METRIC = "cos"
CHUNK_VEC_INDEX_DTYPE = "f16"
CHUNK_VEC_INDEX_CONNECTIVITY = 16
CHUNK_VEC_INDEX_EXPANSION_ADD = 128
CHUNK_VEC_INDEX_EXPANSION_SEARCH = 64


def _md5_to_uint64(memory_id: str) -> int:
    """Derive a stable uint64 key from a memory id.

    md5 first 8 bytes -> unsigned int, masked to signed int64 range
    (0..2^63-1) so the value fits in SQLite's INTEGER column. usearch
    accepts uint64 keys, but Python's sqlite3 module refuses values
    that exceed signed int64 — masking the high bit is the simplest
    way to make the key round-trip through both.

    Collision probability for 1M items: ~2.7e-7.
    """
    digest = hashlib.md5(memory_id.encode("utf-8")).digest()
    raw = int.from_bytes(digest[:8], "big", signed=False)
    return raw & ((1 << 63) - 1)


def _ensure_schema(conn: AnyConnection) -> None:
    """Run migrations so memory_vec_idx + memory_vec_keys exist."""
    try:
        from infra._lazy_imports import run_db_migrations

        run_db_migrations(conn)
    except Exception as e:
        logger.warning("Could not run migrations: %s", e)


def _effective_model_revision(es, model) -> str:
    """Return the active model revision tag (never masking a mock model)."""
    if _is_mock_model(model):
        return str(getattr(model, "model_revision", MOCK_MODEL_REVISION))
    fn = getattr(es, "_effective_model_revision", None)
    if callable(fn):
        rev = fn()
        if rev:
            return str(rev)
    return str(getattr(model, "model_revision", None) or MODEL_REVISION)


def _is_mock_revision(rev: str | None) -> bool:
    """Return True if *rev* identifies a synthetic/mock embedding revision."""
    if not rev:
        return False
    low = str(rev).lower()
    return low == MOCK_MODEL_REVISION or low.startswith("mock-") or low.startswith("mock:")


def _is_valid_cached_revision(
    cached_rev: str | None,
    model_rev: str,
    *,
    allow_mock: bool,
    has_rev_col: bool = True,
) -> bool:
    """Return True when a cached embedding's model_revision matches *model_rev*.

    Legacy DBs lacking the ``model_revision`` column (pre-migration schemas)
    should be migrated; when ``has_rev_col`` is False, a ``None`` cached
    revision is allowed only for non-mock models.
    """
    if not cached_rev:
        return (not has_rev_col) and (not _is_mock_revision(model_rev))
    if _is_mock_revision(cached_rev) and not allow_mock:
        return False
    return str(cached_rev) == model_rev


def _table_exists(conn: AnyConnection, table_name: str) -> bool:
    """Return True if *table_name* exists in *conn*."""
    try:
        return (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table_name,),
            ).fetchone()
            is not None
        )
    except sqlite3.OperationalError:
        return False


def _load_cached_embeddings(conn: AnyConnection) -> dict:
    """Read memory_embeddings into {memory_id: (content_hash, blob, model_revision, dim)}.

    Missing table -> empty dict (no cache available). Legacy schemas lacking
    model_revision/dim fall back cleanly with None for missing fields.
    """
    try:
        has_rev = _table_has_column(conn, "memory_embeddings", "model_revision")
        has_dim = _table_has_column(conn, "memory_embeddings", "dim")
        if has_rev and has_dim:
            rows = conn.execute(
                "SELECT memory_id, content_hash, embedding, model_revision, dim "
                "FROM memory_embeddings"
            ).fetchall()
            return {mid: (chash, blob, rev, dim) for mid, chash, blob, rev, dim in rows}
        rows = conn.execute(
            "SELECT memory_id, content_hash, embedding FROM memory_embeddings"
        ).fetchall()
        return {mid: (chash, blob, None, None) for mid, chash, blob in rows}
    except sqlite3.OperationalError:
        return {}


def _open_db_for_rebuild(db_path: Path) -> sqlite3.Connection:
    """Open with WAL + busy_timeout. Mirrors the open_db() policy."""
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        conn.execute("PRAGMA journal_mode = WAL;")
    except sqlite3.Error as e:
        logger.warning("Could not set WAL mode: %s", e)
    conn.execute("PRAGMA busy_timeout = 30000;")
    return conn


def _try_acquire_lock(lock_path, *, force: bool = False):
    """Acquire .vec_rebuild.lock using pluggable LockManager via file_lock wrapper.

    Returns the open lock file or None.
    """
    from infra.file_lock import acquire_flock_with_retry
    lock_file = None
    try:
        lock_file = open(lock_path, "w")
        acquired = acquire_flock_with_retry(
            lock_file,
            max_attempts=2 if force else 1,
            initial_backoff=0.1,
            backoff_multiplier=1.0,
            nonblocking=True,
            strict=False
        )
        if acquired:
            return lock_file
        if lock_file is not None:
            lock_file.close()
            lock_file = None
        raise BlockingIOError("Could not acquire vector rebuild lock")
    except Exception:
        if lock_file is not None:
            lock_file.close()
        raise


def _state_manifest_path(db_path: Path, kind: str) -> Path:
    """Return the atomic sidecar state manifest path for a DB's vec index."""
    sidecar_dir = _sidecar_dir_for_db(db_path)
    if sidecar_dir is None:
        sidecar_dir = db_path.parent / ".usearch_cache"
    db_tag = hashlib.sha256(str(db_path.resolve()).encode("utf-8")).hexdigest()[:12]
    return sidecar_dir / f"{kind}-{db_tag}.state.json"


def _blob_sha256(blob: bytes | memoryview | None) -> str:
    """Return SHA-256 hex digest for an index blob."""
    if not blob:
        return ""
    return hashlib.sha256(bytes(blob)).hexdigest()


def _expected_index_meta(
    *,
    dim: int,
    metric: str,
    quantization: str,
    connectivity: int,
    expansion_add: int,
    expansion_search: int,
    model_id: str,
    model_revision: str,
    contextual_enabled: bool,
) -> dict[str, Any]:
    """Build canonical metadata dict for fail-closed index comparison."""
    return {
        "dim": int(dim),
        "metric": str(metric),
        "quantization": str(quantization),
        "connectivity": int(connectivity),
        "expansion_add": int(expansion_add),
        "expansion_search": int(expansion_search),
        "model_id": str(model_id),
        "model_revision": str(model_revision),
        "contextual_enabled": bool(contextual_enabled),
    }


def _read_state_manifest(path: Path) -> dict[str, Any] | None:
    """Load and structurally validate an index state manifest (fail-closed)."""
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("schema") != _STATE_MANIFEST_SCHEMA:
        return None
    if not isinstance(data.get("meta"), dict):
        return None
    if not isinstance(data.get("items"), dict):
        return None
    if (
        not isinstance(data.get("blob_sha256"), str)
        or not isinstance(data.get("blob_len"), int)
        or isinstance(data.get("blob_len"), bool)
    ):
        return None
    if "built_at" not in data:
        return None
    cum_churn = data.get("cumulative_churn", 0.0)
    if (
        isinstance(cum_churn, bool)
        or not isinstance(cum_churn, (int, float))
        or not math.isfinite(float(cum_churn))
        or float(cum_churn) < 0.0
    ):
        return None
    inc_cycles = data.get("incremental_cycles", 0)
    if (
        isinstance(inc_cycles, bool)
        or not isinstance(inc_cycles, int)
        or inc_cycles < 0
    ):
        return None
    data["cumulative_churn"] = float(cum_churn)
    data["incremental_cycles"] = int(inc_cycles)
    return data


def _write_state_manifest(
    path: Path,
    *,
    built_at: float | str,
    blob: bytes,
    meta: dict[str, Any],
    items: dict[str, list[Any]],
    cumulative_churn: float = 0.0,
    incremental_cycles: int = 0,
) -> None:
    """Atomically write the index state manifest via temp file + fsync + replace."""
    payload = {
        "schema": _STATE_MANIFEST_SCHEMA,
        "built_at": built_at,
        "blob_len": len(blob),
        "blob_sha256": _blob_sha256(blob),
        "meta": meta,
        "items": items,
        "cumulative_churn": round(float(cumulative_churn), 6),
        "incremental_cycles": int(incremental_cycles),
    }
    tmp_path: str | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=".tmp-",
            suffix=".state.json",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            json.dump(payload, tmp, separators=(",", ":"), sort_keys=True)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    except OSError as exc:
        logger.warning("Could not write vec state manifest %s: %s", path, exc)
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _metric_kind_matches(metric_kind: Any, expected_metric: str) -> bool:
    """Return True when a restored USearch index metric matches expected_metric."""
    name = getattr(metric_kind, "name", None)
    low = (str(name) if name is not None else str(metric_kind)).lower()
    exp = expected_metric.lower()
    if exp in ("cos", "cosine"):
        return "cos" in low
    if exp in ("l2sq", "l2"):
        return "l2" in low
    if exp in ("ip", "inner"):
        return "ip" in low or "inner" in low
    return low == exp


def _verify_existing_index_state(
    conn: AnyConnection,
    *,
    idx_table: str,
    keys_table: str,
    id_col: str,
    expected_meta: dict[str, Any],
    manifest_path: Path,
    has_model_id_col: bool,
    has_tenant_col: bool,
) -> tuple[dict[str, Any] | None, str]:
    """Validate existing singleton index blob, metadata, keys, and manifest.

    Returns ``(state_dict, "ok")`` when all invariants pass, or
    ``(None, reason)`` to fail closed to a full rebuild.
    """
    if not _table_exists(conn, idx_table) or not _table_exists(conn, keys_table):
        return None, "no_existing_index"

    model_sel = "model_id" if has_model_id_col else "NULL"
    try:
        row = conn.execute(
            f"SELECT n_vectors, dim, metric, quantization, connectivity, "
            f"expansion_add, expansion_search, built_at, index_blob, key_count, {model_sel} "
            f"FROM {idx_table} WHERE id = 1"
        ).fetchone()
    except sqlite3.Error:
        return None, "no_existing_index"

    if row is None:
        return None, "no_existing_index"

    (
        n_vectors,
        dim,
        metric,
        quantization,
        connectivity,
        expansion_add,
        expansion_search,
        built_at,
        raw_blob,
        key_count,
        stored_model_id,
    ) = row
    if not raw_blob:
        return None, "missing_blob"
    blob = bytes(raw_blob)

    if (
        n_vectors is None
        or key_count is None
        or int(n_vectors) != int(key_count)
        or dim is None
        or int(dim) != expected_meta["dim"]
        or str(metric) != expected_meta["metric"]
        or str(quantization) != expected_meta["quantization"]
        or connectivity is None
        or int(connectivity) != expected_meta["connectivity"]
        or expansion_add is None
        or int(expansion_add) != expected_meta["expansion_add"]
        or expansion_search is None
        or int(expansion_search) != expected_meta["expansion_search"]
    ):
        return None, "metadata_mismatch"

    if has_model_id_col and str(stored_model_id or "") != expected_meta["model_id"]:
        return None, "metadata_mismatch"

    manifest = _read_state_manifest(manifest_path)
    if manifest is None:
        return None, "missing_manifest"

    if manifest.get("meta") != expected_meta:
        return None, "metadata_mismatch"
    if str(manifest.get("built_at")) != str(built_at):
        return None, "blob_mismatch"
    if int(manifest.get("blob_len", -1)) != len(blob):
        return None, "blob_mismatch"
    if manifest.get("blob_sha256") != _blob_sha256(blob):
        return None, "blob_mismatch"

    manifest_items = manifest["items"]
    if len(manifest_items) != int(n_vectors):
        return None, "keys_mismatch"

    prior_keys: dict[str, tuple[int, str]] = {}
    used_manifest_keys: set[int] = set()
    for sk, entry in manifest_items.items():
        if not isinstance(entry, list) or len(entry) < 2:
            return None, "missing_manifest"
        raw_key = entry[0]
        if isinstance(raw_key, bool):
            return None, "missing_manifest"
        try:
            key_int = int(raw_key)
        except (TypeError, ValueError):
            return None, "missing_manifest"
        if not isinstance(entry[1], str):
            return None, "missing_manifest"
        if key_int in used_manifest_keys:
            return None, "keys_mismatch"
        used_manifest_keys.add(key_int)
        tenant_val = (
            str(entry[2]) if len(entry) > 2 and entry[2] is not None else "default"
        )
        prior_keys[str(sk)] = (key_int, tenant_val)

    tenant_expr = "COALESCE(tenant_id, 'default')" if has_tenant_col else "'default'"
    try:
        key_rows = conn.execute(
            f"SELECT key, {id_col}, {tenant_expr} FROM {keys_table}"
        ).fetchall()
    except sqlite3.Error:
        return None, "keys_mismatch"

    db_keys: dict[str, tuple[int, str]] = {}
    for key, item_id, tenant_id in key_rows:
        sk = str(item_id)
        if sk in db_keys:
            return None, "keys_mismatch"
        db_keys[sk] = (int(key), str(tenant_id))

    return (
        {
            "blob": blob,
            "built_at": built_at,
            "existing_keys": prior_keys,
            "db_keys": db_keys,
            "manifest_items": manifest_items,
            "cumulative_churn": float(manifest.get("cumulative_churn", 0.0)),
            "incremental_cycles": int(manifest.get("incremental_cycles", 0)),
        },
        "ok",
    )


def _check_keys_parity(
    prior_keys: dict[str, tuple[int, str]],
    db_keys: dict[str, tuple[int, str]],
    *,
    retained_ids: set[str],
    allowed_extra_ids: set[str],
    tenant_only_ids: set[str],
    has_tenant_col: bool,
    live_ids_filter: set[str] | None = None,
) -> bool:
    """Verify vec_keys matches canonical prior state for all retained IDs.

    Allows expected churn in added/removed/updated IDs (and orphan chunk keys
    excluded via *live_ids_filter*), while failing closed on any missing or
    tampered retained row or unexpected extra row outside the delta.
    """
    for rid in retained_ids:
        cur = db_keys.get(rid)
        prev = prior_keys.get(rid)
        if cur is None or prev is None:
            return False
        if cur[0] != prev[0]:
            return False
        if has_tenant_col and rid not in tenant_only_ids and cur[1] != prev[1]:
            return False

    allowed_ids = set(prior_keys.keys()) | allowed_extra_ids
    for item_id in db_keys:
        if live_ids_filter is not None and item_id not in live_ids_filter:
            continue
        if item_id not in allowed_ids:
            return False
    return True


def _unlink_manifest(path: Path) -> None:
    """Remove a sidecar state manifest if present."""
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.debug("Could not unlink vec state manifest %s: %s", path, exc)


def _read_db_keys(
    conn: AnyConnection,
    keys_table: str,
    id_col: str,
    has_tenant_col: bool,
) -> dict[str, tuple[int, str]] | None:
    """Read {item_id: (key, tenant_id)} from *keys_table*; None on duplicate/error."""
    tenant_expr = "COALESCE(tenant_id, 'default')" if has_tenant_col else "'default'"
    try:
        rows = conn.execute(
            f"SELECT key, {id_col}, {tenant_expr} FROM {keys_table}"
        ).fetchall()
    except sqlite3.Error:
        return None
    out: dict[str, tuple[int, str]] = {}
    for key, item_id, tenant_id in rows:
        sk = str(item_id)
        if sk in out:
            return None
        out[sk] = (int(key), str(tenant_id))
    return out


def _mem_rows_signature(
    memory_rows: list[tuple[Any, ...]],
    *,
    contextual_enabled: bool,
    es_mod: Any,
) -> tuple[dict[str, str], dict[str, str]]:
    """Compute (curr_chash, curr_tenant) snapshot for active memories."""
    chash_map: dict[str, str] = {}
    tenant_map: dict[str, str] = {}
    for mid, content, tenant_id, tags_json, source_file in memory_rows:
        if contextual_enabled:
            tags = es_mod._parse_tags(tags_json) if tags_json else []
            category = mid.split("/")[0] if "/" in mid else ""
            text = es_mod._embed_text_with_context(
                content, category, tags, source_file or ""
            )
        else:
            text = _cache_text(content)
        chash_map[mid] = _content_hash(text)
        tenant_map[mid] = str(tenant_id)
    return chash_map, tenant_map


def _chunk_rows_signature(
    chunk_rows: list[tuple[Any, ...]],
) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """Compute (curr_chash, curr_tenant, parent_by_str) snapshot for chunks."""
    chash_map: dict[str, str] = {}
    tenant_map: dict[str, str] = {}
    parent_map: dict[str, str] = {}
    for chunk_id, parent_id, content, tenant_id in chunk_rows:
        sk = str(chunk_id)
        chash_map[sk] = _chunk_content_hash(_chunk_cache_text(content))
        tenant_map[sk] = str(tenant_id)
        parent_map[sk] = str(parent_id)
    return chash_map, tenant_map, parent_map


def _prune_chunk_orphans_in_tx(conn: AnyConnection) -> tuple[int, int]:
    """Prune orphan chunk vec keys and chunk embeddings inside an active tx."""
    n_keys = 0
    n_emb = 0
    if _table_exists(conn, "memory_chunk_vec_keys"):
        cur = conn.execute(
            "DELETE FROM memory_chunk_vec_keys "
            "WHERE chunk_id NOT IN (SELECT id FROM memory_chunks)"
        )
        n_keys = int(cur.rowcount or 0)
    if _table_exists(conn, "memory_chunk_embeddings"):
        cur = conn.execute(
            "DELETE FROM memory_chunk_embeddings "
            "WHERE chunk_id NOT IN (SELECT id FROM memory_chunks)"
        )
        n_emb = int(cur.rowcount or 0)
    return n_keys, n_emb


def _restore_and_verify_index(
    blob: bytes,
    *,
    expected_meta: dict[str, Any],
    expected_count: int,
) -> USearchIndex | None:
    """Restore a serialized USearch index and verify its structural metadata."""
    try:
        idx = USearchIndex.restore(blob)
    except Exception as exc:
        logger.warning("USearchIndex.restore failed; falling back to full rebuild: %s", exc)
        return None

    if idx is None:
        return None
    try:
        if len(idx) != expected_count:
            logger.warning(
                "Restored USearch index count mismatch (%d != %d); full rebuild",
                len(idx),
                expected_count,
            )
            return None
        if int(idx.ndim) != expected_meta["dim"]:
            return None
        if not _metric_kind_matches(idx.metric, expected_meta["metric"]):
            return None
        if _scalar_kind_to_dtype_str(idx.dtype) != expected_meta["quantization"]:
            return None
        if int(idx.connectivity) != expected_meta["connectivity"]:
            return None
        if int(idx.expansion_add) != expected_meta["expansion_add"]:
            return None
        if int(idx.expansion_search) != expected_meta["expansion_search"]:
            return None
    except Exception as exc:
        logger.warning("Restored USearch index validation failed: %s", exc)
        return None
    return idx


def _assign_unique_key(base_key: int, used_keys: set[int]) -> tuple[int, int]:
    """Resolve uint64 key collisions within signed SQLite int64 range."""
    key = base_key
    collisions = 0
    while key in used_keys:
        key = (key + 1) % (1 << 63)
        key = max(key, 0)
        collisions += 1
    used_keys.add(key)
    return key, collisions


def _classify_index_diff(
    prev_state: dict[str, Any],
    curr_chash: dict[str, str],
    curr_tenant: dict[str, str],
    cache_miss_set: set[str],
    *,
    has_tenant_col: bool,
    curr_parent: dict[str, str] | None = None,
) -> tuple[set[str], set[str], set[str], set[str], float]:
    """Compare current DB items against verified previous index state."""
    prev_keys_map: dict[str, tuple[int, str]] = prev_state["existing_keys"]
    prev_items: dict[str, list[Any]] = prev_state["manifest_items"]
    prev_ids = set(prev_keys_map.keys())
    curr_ids = set(curr_chash.keys())
    removed_ids = prev_ids - curr_ids
    added_ids = curr_ids - prev_ids
    updated_ids: set[str] = set()
    tenant_only_ids: set[str] = set()
    for item_id in prev_ids & curr_ids:
        entry = prev_items[item_id]
        prev_parent = str(entry[3]) if len(entry) > 3 else None
        parent_changed = (
            curr_parent is not None
            and prev_parent is not None
            and prev_parent != curr_parent[item_id]
        )
        if entry[1] != curr_chash[item_id] or item_id in cache_miss_set or parent_changed:
            updated_ids.add(item_id)
        elif has_tenant_col and prev_keys_map[item_id][1] != curr_tenant[item_id]:
            tenant_only_ids.add(item_id)
    changed_ids = removed_ids | added_ids | updated_ids
    churn_ratio = len(changed_ids) / max(len(prev_ids), len(curr_ids), 1)
    return removed_ids, added_ids, updated_ids, tenant_only_ids, churn_ratio


def _apply_incremental_hnsw(
    prev_blob: bytes,
    *,
    expected_meta: dict[str, Any],
    prev_keys_map: dict[str, tuple[int, str]],
    removed_ids: set[str],
    added_ids: set[str],
    updated_ids: set[str],
    target_count: int,
    resolve_vec: Any,
    base_key_fn: Any,
    add_sort_key: Any | None = None,
) -> tuple[bytes, dict[str, int], set[str], list[str], int] | None:
    """Restore USearch index and apply remove()+add() delta in-place.

    Returns ``(serialized_blob, new_keys_by_id, retained_ids, add_ids, collisions)``
    on success, or ``None`` to fail closed to a full rebuild.
    """
    inc_idx = _restore_and_verify_index(
        prev_blob,
        expected_meta=expected_meta,
        expected_count=len(prev_keys_map),
    )
    if inc_idx is None:
        return None

    remove_ids = removed_ids | updated_ids
    remove_keys = [prev_keys_map[item_id][0] for item_id in remove_ids]
    if not all(int(k) in inc_idx for k in remove_keys):
        return None

    add_ids = (
        sorted(added_ids | updated_ids, key=add_sort_key)
        if add_sort_key is not None
        else sorted(added_ids | updated_ids)
    )
    add_vecs_list: list[np.ndarray] = []
    for item_id in add_ids:
        vec = resolve_vec(item_id)
        if vec is None:
            return None
        add_vecs_list.append(vec)

    try:
        if remove_keys:
            inc_idx.remove(np.asarray(remove_keys, dtype=np.uint64))

        retained_ids = set(prev_keys_map.keys()) - removed_ids - updated_ids
        used_keys: set[int] = {prev_keys_map[item_id][0] for item_id in retained_ids}
        new_keys_by_id: dict[str, int] = {
            item_id: prev_keys_map[item_id][0] for item_id in retained_ids
        }
        collisions_resolved = 0
        add_keys_list: list[int] = []
        for item_id in add_ids:
            if item_id in updated_ids and prev_keys_map[item_id][0] not in used_keys:
                key = prev_keys_map[item_id][0]
                used_keys.add(key)
            else:
                key, col = _assign_unique_key(base_key_fn(item_id), used_keys)
                collisions_resolved += col
            new_keys_by_id[item_id] = key
            add_keys_list.append(key)

        if add_keys_list:
            inc_idx.add(
                np.asarray(add_keys_list, dtype=np.uint64),
                np.vstack(add_vecs_list).astype(np.float32, copy=False),
                threads=_resolve_usearch_add_threads(),
            )

        if len(inc_idx) != target_count:
            logger.warning(
                "Post-delta index size mismatch (%d != %d); full rebuild",
                len(inc_idx),
                target_count,
            )
            return None

        serialized = inc_idx.save() or b""
        return serialized, new_keys_by_id, retained_ids, add_ids, collisions_resolved
    except Exception as exc:
        logger.warning(
            "Incremental vec index update failed (%s); falling back to full rebuild",
            exc,
        )
        return None


def rebuild_vec_index(db_path, *, force: bool = False, allow_mock: bool = False) -> dict:
    """Rebuild (or incrementally update) the vector index in-place.

    Uses a fast-path no-op when metadata, index blob hash, vec keys, and all
    memory content hashes/cached embeddings are unchanged. Uses incremental
    ``USearchIndex.restore()`` + ``remove()`` + ``add()`` when active churn is
    strictly below ``INCREMENTAL_CHURN_THRESHOLD`` (15%) and ``force`` is False.
    Fails closed to a full rebuild on ``force=True``, ``>=15%`` churn, missing
    or corrupt index/manifest, or any schema/dim/model/metric/quant mismatch.

    Raises:
        FileNotFoundError: if the DB doesn't exist.
        RuntimeError: if the embedding model isn't available or is a mock
            without ``allow_mock=True``.
    """
    db_path = Path(db_path).resolve()
    if not db_path.exists():
        raise FileNotFoundError(f"DB not found: {db_path}")

    # Cross-process lock so two rebuilds don't race.
    lock_path = db_path.parent / ".vec_rebuild.lock"
    lock_file = _try_acquire_lock(lock_path, force=force)

    try:
        t0 = time.perf_counter()
        es = get_embedding_search()
        es.wait_for_model(timeout_s=30.0)
        if es.model is None:
            raise RuntimeError(
                "Embedding model unavailable. Run with venv python + model2vec installed."
            )
        if _is_mock_model(es.model) and not allow_mock:
            raise RuntimeError(
                f"Refusing to rebuild vector index with mock embedding model "
                f"{type(es.model).__name__} (dim={int(es.model.dim)}). "
                "Install the configured embedding backend or pass --allow-mock explicitly."
            )
        dim = int(es.model.dim)
        model_id = _effective_model_id(es.model)
        model_rev = _effective_model_revision(es, es.model)
        model_is_mock = _is_mock_model(es.model)

        import infra.embedding_search as _es_mod

        contextual_enabled = bool(getattr(_es_mod, "_CONTEXTUAL_ENABLED", False))
        expected_meta = _expected_index_meta(
            dim=dim,
            metric=VEC_INDEX_METRIC,
            quantization=VEC_INDEX_DTYPE,
            connectivity=VEC_INDEX_CONNECTIVITY,
            expansion_add=VEC_INDEX_EXPANSION_ADD,
            expansion_search=VEC_INDEX_EXPANSION_SEARCH,
            model_id=model_id,
            model_revision=model_rev,
            contextual_enabled=contextual_enabled,
        )
        manifest_path = _state_manifest_path(db_path, "mem")

        # Consolidated single DB connection for probe, validation, read, and commit.
        conn = _open_db_for_rebuild(db_path)
        try:
            _ensure_schema(conn)
            if not _table_exists(conn, "memories"):
                raise RuntimeError(
                    "The `memories` table is missing. Run `rebuild_index.py` first "
                    "(it creates the memories table from the source files), then "
                    "re-run `rebuild_vec_index.py`."
                )
            def _blocked_result() -> dict:
                logger.warning(
                    "Refusing rebuild_vec_index: DB forbids mock model writes"
                )
                return {
                    "status": "blocked_mock_write",
                    "blocked_reason": "mock_writes_forbidden",
                    "n_memories": 0,
                    "n_indexed": 0,
                    "n_skipped": 0,
                    "dim": dim,
                    "quantization": VEC_INDEX_DTYPE,
                    "metric": VEC_INDEX_METRIC,
                    "serialized_bytes": 0,
                    "elapsed_s": time.perf_counter() - t0,
                    "collisions_resolved": 0,
                    "model_id": model_id,
                    "n_embeddings_written": 0,
                }

            if model_is_mock and allow_mock and not _can_write_model_embeddings(conn, es.model):
                return _blocked_result()

            mem_has_tenant = _table_has_column(conn, "memories", "tenant_id")
            mem_has_tags = contextual_enabled and _table_has_column(conn, "memories", "tags")
            mem_has_source = contextual_enabled and _table_has_column(conn, "memories", "source_file")
            tenant_expr = "COALESCE(tenant_id, 'default')" if mem_has_tenant else "'default'"
            tags_expr = "tags" if mem_has_tags else "NULL"
            source_expr = "source_file" if mem_has_source else "NULL"
            mem_select_sql = (
                f"SELECT id, content, {tenant_expr}, {tags_expr}, {source_expr} "
                "FROM memories WHERE deleted_at IS NULL"
            )
            memory_rows = conn.execute(mem_select_sql).fetchall()

            n = len(memory_rows)
            if n == 0:
                try:
                    with _begin_immediate(conn):
                        if model_is_mock and allow_mock and not _can_write_model_embeddings(conn, es.model):
                            raise _MockWriteBlocked()
                        if _table_exists(conn, "memory_vec_keys"):
                            conn.execute("DELETE FROM memory_vec_keys")
                        if _table_exists(conn, "memory_vec_idx"):
                            conn.execute("DELETE FROM memory_vec_idx")
                except _MockWriteBlocked:
                    return _blocked_result()
                _unlink_manifest(manifest_path)
                elapsed = time.perf_counter() - t0
                print("  No memories in DB. Cleared vector index.")
                return {
                    "n_memories": 0,
                    "n_indexed": 0,
                    "n_skipped": 0,
                    "dim": dim,
                    "quantization": VEC_INDEX_DTYPE,
                    "metric": VEC_INDEX_METRIC,
                    "serialized_bytes": 0,
                    "elapsed_s": elapsed,
                    "collisions_resolved": 0,
                    "n_embeddings_written": 0,
                }

            has_emb_rev_col = _table_has_column(conn, "memory_embeddings", "model_revision")
            vec_keys_has_tenant = _table_has_column(conn, "memory_vec_keys", "tenant_id")
            idx_has_model_id = _table_has_column(conn, "memory_vec_idx", "model_id")
            cached = _load_cached_embeddings(conn)

            # Classify cache hits/misses without allocating the full (n, dim) matrix yet.
            row_idx_by_id: dict[str, int] = {}
            curr_chash: dict[str, str] = {}
            curr_tenant: dict[str, str] = {}
            curr_text: dict[str, str] = {}
            cached_blob_by_id: dict[str, bytes] = {}
            cache_miss_ids: list[str] = []
            for i, (mid, content, tenant_id, tags_json, source_file) in enumerate(memory_rows):
                if contextual_enabled:
                    tags = _es_mod._parse_tags(tags_json) if tags_json else []
                    category = mid.split("/")[0] if "/" in mid else ""
                    text = _es_mod._embed_text_with_context(
                        content, category, tags, source_file or ""
                    )
                else:
                    text = _cache_text(content)
                chash = _content_hash(text)
                row_idx_by_id[mid] = i
                curr_chash[mid] = chash
                curr_tenant[mid] = str(tenant_id)
                curr_text[mid] = text

                entry = cached.get(mid)
                if entry is not None:
                    cached_hash = entry[0]
                    cached_blob = entry[1]
                    cached_rev = entry[2] if len(entry) > 2 else None
                    cached_dim = entry[3] if len(entry) > 3 else None
                    if (
                        cached_blob is not None
                        and cached_hash == chash
                        and len(cached_blob) == dim * 4
                        and (cached_dim is None or int(cached_dim) == dim)
                        and _is_valid_cached_revision(
                            cached_rev,
                            model_rev,
                            allow_mock=allow_mock,
                            has_rev_col=has_emb_rev_col,
                        )
                    ):
                        cached_blob_by_id[mid] = bytes(cached_blob)
                        continue
                cache_miss_ids.append(mid)

            n_cache_misses = len(cache_miss_ids)
            n_cache_hits = n - n_cache_misses
            cache_miss_set = set(cache_miss_ids)

            if force:
                prev_state, state_reason = None, "force"
            else:
                prev_state, state_reason = _verify_existing_index_state(
                    conn,
                    idx_table="memory_vec_idx",
                    keys_table="memory_vec_keys",
                    id_col="memory_id",
                    expected_meta=expected_meta,
                    manifest_path=manifest_path,
                    has_model_id_col=idx_has_model_id,
                    has_tenant_col=vec_keys_has_tenant,
                )

            rebuild_reason = state_reason
            removed_ids: set[str] = set()
            added_ids: set[str] = set()
            updated_ids: set[str] = set()
            tenant_only_ids: set[str] = set()
            churn_ratio = 1.0

            prev_cumulative_churn = 0.0
            prev_incremental_cycles = 0
            keys_parity_ok = False
            if prev_state is not None:
                prev_keys_map: dict[str, tuple[int, str]] = prev_state["existing_keys"]
                prev_db_keys: dict[str, tuple[int, str]] = prev_state["db_keys"]
                prev_cumulative_churn = float(prev_state.get("cumulative_churn", 0.0))
                prev_incremental_cycles = int(prev_state.get("incremental_cycles", 0))
                removed_ids, added_ids, updated_ids, tenant_only_ids, churn_ratio = (
                    _classify_index_diff(
                        prev_state,
                        curr_chash,
                        curr_tenant,
                        cache_miss_set,
                        has_tenant_col=vec_keys_has_tenant,
                    )
                )
                changed_ids = removed_ids | added_ids | updated_ids
                retained_ids = set(prev_keys_map.keys()) - removed_ids - updated_ids
                curr_ids = set(curr_chash.keys())
                keys_parity_ok = _check_keys_parity(
                    prev_keys_map,
                    prev_db_keys,
                    retained_ids=retained_ids,
                    allowed_extra_ids=added_ids,
                    tenant_only_ids=tenant_only_ids,
                    has_tenant_col=vec_keys_has_tenant,
                )

                # Fast path: 0 changes and metadata/blob/keys all exactly verified.
                if (
                    not changed_ids
                    and not tenant_only_ids
                    and keys_parity_ok
                    and set(prev_db_keys.keys()) == set(prev_keys_map.keys())
                ):
                    elapsed = time.perf_counter() - t0
                    return {
                        "status": "up_to_date",
                        "mode": "up_to_date",
                        "rebuild_reason": "up_to_date",
                        "n_memories": n,
                        "n_indexed": n,
                        "n_skipped": n,
                        "n_added": 0,
                        "n_removed": 0,
                        "n_updated": 0,
                        "churn_ratio": 0.0,
                        "dim": dim,
                        "quantization": VEC_INDEX_DTYPE,
                        "metric": VEC_INDEX_METRIC,
                        "serialized_bytes": len(prev_state["blob"]),
                        "elapsed_s": elapsed,
                        "collisions_resolved": 0,
                        "model_id": model_id,
                        "n_cache_hits": n_cache_hits,
                        "n_cache_misses": 0,
                        "n_embeddings_written": 0,
                    }

                # Metadata-only tenant_id update (no vector changes).
                if (
                    not changed_ids
                    and tenant_only_ids
                    and keys_parity_ok
                    and set(prev_db_keys.keys()) == set(prev_keys_map.keys())
                ):
                    new_manifest_items = {
                        mid: [prev_keys_map[mid][0], curr_chash[mid], curr_tenant[mid]]
                        for mid in curr_ids
                    }
                    try:
                        with _begin_immediate(conn):
                            if model_is_mock and allow_mock and not _can_write_model_embeddings(conn, es.model):
                                raise _MockWriteBlocked()
                            live_rows = conn.execute(mem_select_sql).fetchall()
                            live_chash, live_tenant = _mem_rows_signature(
                                live_rows,
                                contextual_enabled=contextual_enabled,
                                es_mod=_es_mod,
                            )
                            if live_chash != curr_chash or live_tenant != curr_tenant:
                                raise _ConcurrentWriteDetected()
                            live_keys = _read_db_keys(
                                conn, "memory_vec_keys", "memory_id", vec_keys_has_tenant
                            )
                            if (
                                live_keys is None
                                or set(live_keys.keys()) != set(prev_keys_map.keys())
                                or not _check_keys_parity(
                                    prev_keys_map,
                                    live_keys,
                                    retained_ids=retained_ids,
                                    allowed_extra_ids=set(),
                                    tenant_only_ids=tenant_only_ids,
                                    has_tenant_col=vec_keys_has_tenant,
                                )
                            ):
                                raise _ConcurrentWriteDetected()
                            conn.executemany(
                                "UPDATE memory_vec_keys SET tenant_id = ? WHERE memory_id = ?",
                                [(curr_tenant[mid], mid) for mid in tenant_only_ids],
                            )
                        _write_state_manifest(
                            manifest_path,
                            built_at=prev_state["built_at"],
                            blob=prev_state["blob"],
                            meta=expected_meta,
                            items=new_manifest_items,
                            cumulative_churn=prev_cumulative_churn,
                            incremental_cycles=prev_incremental_cycles,
                        )
                        elapsed = time.perf_counter() - t0
                        return {
                            "status": "up_to_date",
                            "mode": "incremental",
                            "rebuild_reason": "tenant_metadata_only",
                            "n_memories": n,
                            "n_indexed": n,
                            "n_skipped": n,
                            "n_added": 0,
                            "n_removed": 0,
                            "n_updated": 0,
                            "churn_ratio": 0.0,
                            "dim": dim,
                            "quantization": VEC_INDEX_DTYPE,
                            "metric": VEC_INDEX_METRIC,
                            "serialized_bytes": len(prev_state["blob"]),
                            "elapsed_s": elapsed,
                            "collisions_resolved": 0,
                            "model_id": model_id,
                            "n_cache_hits": n_cache_hits,
                            "n_cache_misses": 0,
                            "n_embeddings_written": 0,
                        }
                    except _MockWriteBlocked:
                        return _blocked_result()
                    except _ConcurrentWriteDetected:
                        keys_parity_ok = False
                        rebuild_reason = "concurrent_modification"

            # Encode cache misses once (reused by incremental or full fallback).
            fresh_vec_by_id: dict[str, np.ndarray] = {}
            if cache_miss_ids:
                encode_texts = [curr_text[mid] for mid in cache_miss_ids]
                fresh = es.model.encode(encode_texts)
                for j, mid in enumerate(cache_miss_ids):
                    fresh_vec_by_id[mid] = np.asarray(fresh[j], dtype=np.float32)

            def _resolve_vec(mid: str) -> np.ndarray | None:
                vec = fresh_vec_by_id.get(mid)
                if vec is not None:
                    return vec
                blob = cached_blob_by_id.get(mid)
                if blob is not None:
                    try:
                        arr = np.frombuffer(blob, dtype=np.float32)
                        if arr.size == dim:
                            return arr
                    except Exception as exc:
                        logger.warning("rebuild_vec_index buffer decode failed: %s", exc)
                return None

            emb_table_exists = _table_exists(conn, "memory_embeddings")
            emb_cols = (
                [
                    c
                    for c in (
                        "memory_id",
                        "content_hash",
                        "embedding",
                        "model_revision",
                        "dim",
                        "updated_at",
                        "tenant_id",
                    )
                    if _table_has_column(conn, "memory_embeddings", c)
                ]
                if emb_table_exists
                else []
            )
            can_write_embeddings = (
                bool(fresh_vec_by_id)
                and emb_table_exists
                and {"memory_id", "content_hash", "embedding"}.issubset(emb_cols)
                and (
                    not model_is_mock
                    or (allow_mock and _can_write_model_embeddings(conn, es.model))
                )
            )

            def _build_emb_rows(now_ts: float) -> tuple[list[tuple[str]], list[tuple[Any, ...]], str, str]:
                refresh_ids = [(mid,) for mid in cache_miss_ids]
                emb_rows: list[tuple[Any, ...]] = []
                for mid in cache_miss_ids:
                    vec = fresh_vec_by_id[mid]
                    values = {
                        "memory_id": mid,
                        "content_hash": curr_chash[mid],
                        "embedding": vec.tobytes(),
                        "model_revision": model_rev,
                        "dim": int(vec.size),
                        "updated_at": now_ts,
                        "tenant_id": curr_tenant[mid],
                    }
                    emb_rows.append(tuple(values[c] for c in emb_cols))
                col_sql = ", ".join(emb_cols)
                ph_sql = ", ".join("?" for _ in emb_cols)
                return refresh_ids, emb_rows, col_sql, ph_sql

            # Incremental delta HNSW path (<15% churn and within cumulative budget).
            cumulative_budget_ok = (
                prev_cumulative_churn + churn_ratio < INCREMENTAL_CUMULATIVE_CHURN_THRESHOLD
            )
            cycles_budget_ok = prev_incremental_cycles < INCREMENTAL_MAX_CYCLES
            if (
                prev_state is not None
                and keys_parity_ok
                and churn_ratio < INCREMENTAL_CHURN_THRESHOLD
                and cumulative_budget_ok
                and cycles_budget_ok
            ):
                prev_keys_map = prev_state["existing_keys"]
                delta = _apply_incremental_hnsw(
                    prev_state["blob"],
                    expected_meta=expected_meta,
                    prev_keys_map=prev_keys_map,
                    removed_ids=removed_ids,
                    added_ids=added_ids,
                    updated_ids=updated_ids,
                    target_count=n,
                    resolve_vec=_resolve_vec,
                    base_key_fn=_md5_to_uint64,
                )
                if delta is not None:
                    serialized, new_keys_by_id, retained_ids, add_ids, collisions_resolved = delta
                    # Delete pre-existing vec_keys for removed/updated AND added IDs
                    # (handles _write_vec_key pre-inserts on save_memory).
                    delete_key_ids = removed_ids | updated_ids | added_ids
                    serialized_len = len(serialized)
                    now_ts = time.time()
                    n_embeddings_written = 0
                    try:
                        with _begin_immediate(conn):
                            if model_is_mock and allow_mock and not _can_write_model_embeddings(conn, es.model):
                                raise _MockWriteBlocked()
                            live_rows = conn.execute(mem_select_sql).fetchall()
                            live_chash, live_tenant = _mem_rows_signature(
                                live_rows,
                                contextual_enabled=contextual_enabled,
                                es_mod=_es_mod,
                            )
                            if live_chash != curr_chash or live_tenant != curr_tenant:
                                raise _ConcurrentWriteDetected()
                            live_keys = _read_db_keys(
                                conn, "memory_vec_keys", "memory_id", vec_keys_has_tenant
                            )
                            if live_keys is None or not _check_keys_parity(
                                prev_keys_map,
                                live_keys,
                                retained_ids=retained_ids,
                                allowed_extra_ids=added_ids,
                                tenant_only_ids=tenant_only_ids,
                                has_tenant_col=vec_keys_has_tenant,
                            ):
                                raise _ConcurrentWriteDetected()

                            if can_write_embeddings:
                                refresh_ids, emb_rows, col_sql, ph_sql = _build_emb_rows(now_ts)
                                conn.executemany(
                                    "DELETE FROM memory_embeddings WHERE memory_id = ?",
                                    refresh_ids,
                                )
                                conn.executemany(
                                    f"INSERT OR REPLACE INTO memory_embeddings ({col_sql}) "
                                    f"VALUES ({ph_sql})",
                                    emb_rows,
                                )
                                n_embeddings_written = len(emb_rows)
                            if delete_key_ids:
                                conn.executemany(
                                    "DELETE FROM memory_vec_keys WHERE memory_id = ?",
                                    [(mid,) for mid in delete_key_ids],
                                )
                            if tenant_only_ids and vec_keys_has_tenant:
                                conn.executemany(
                                    "UPDATE memory_vec_keys SET tenant_id = ? WHERE memory_id = ?",
                                    [(curr_tenant[mid], mid) for mid in tenant_only_ids],
                                )
                            if add_ids:
                                if vec_keys_has_tenant:
                                    conn.executemany(
                                        "INSERT INTO memory_vec_keys (key, memory_id, tenant_id) "
                                        "VALUES (?, ?, ?)",
                                        [
                                            (new_keys_by_id[mid], mid, curr_tenant[mid])
                                            for mid in add_ids
                                        ],
                                    )
                                else:
                                    conn.executemany(
                                        "INSERT INTO memory_vec_keys (key, memory_id) VALUES (?, ?)",
                                        [(new_keys_by_id[mid], mid) for mid in add_ids],
                                    )
                            if idx_has_model_id:
                                conn.execute(
                                    "UPDATE memory_vec_idx SET "
                                    "n_vectors = ?, built_at = ?, index_blob = ?, "
                                    "key_count = ?, model_id = ? WHERE id = 1",
                                    (n, now_ts, serialized, n, model_id),
                                )
                            else:
                                conn.execute(
                                    "UPDATE memory_vec_idx SET "
                                    "n_vectors = ?, built_at = ?, index_blob = ?, "
                                    "key_count = ? WHERE id = 1",
                                    (n, now_ts, serialized, n),
                                )

                        manifest_items = {
                            mid: [new_keys_by_id[mid], curr_chash[mid], curr_tenant[mid]]
                            for mid in new_keys_by_id
                        }
                        new_cum_churn = prev_cumulative_churn + churn_ratio
                        new_inc_cycles = prev_incremental_cycles + 1
                        _write_state_manifest(
                            manifest_path,
                            built_at=now_ts,
                            blob=serialized,
                            meta=expected_meta,
                            items=manifest_items,
                            cumulative_churn=new_cum_churn,
                            incremental_cycles=new_inc_cycles,
                        )
                        elapsed = time.perf_counter() - t0
                        print(
                            f"  Incremental index update: {n} vectors "
                            f"(+{len(added_ids)} -{len(removed_ids)} ~{len(updated_ids)}), "
                            f"dim={dim}, serialized={serialized_len} bytes, elapsed={elapsed:.3f}s"
                        )
                        return {
                            "mode": "incremental",
                            "rebuild_reason": "incremental_delta",
                            "n_memories": n,
                            "n_indexed": n,
                            "n_skipped": len(retained_ids),
                            "n_added": len(added_ids),
                            "n_removed": len(removed_ids),
                            "n_updated": len(updated_ids),
                            "churn_ratio": round(churn_ratio, 6),
                            "cumulative_churn": round(new_cum_churn, 6),
                            "incremental_cycles": new_inc_cycles,
                            "dim": dim,
                            "quantization": VEC_INDEX_DTYPE,
                            "metric": VEC_INDEX_METRIC,
                            "serialized_bytes": serialized_len,
                            "elapsed_s": elapsed,
                            "collisions_resolved": collisions_resolved,
                            "model_id": model_id,
                            "n_cache_hits": n_cache_hits,
                            "n_cache_misses": n_cache_misses,
                            "n_embeddings_written": n_embeddings_written,
                        }
                    except _MockWriteBlocked:
                        return _blocked_result()
                    except _ConcurrentWriteDetected:
                        logger.warning(
                            "Concurrent write detected during incremental vec index update; "
                            "reconciling with full rebuild"
                        )
                        rebuild_reason = "concurrent_modification"
                        memory_rows = conn.execute(mem_select_sql).fetchall()
                        n = len(memory_rows)
                        if n == 0:
                            try:
                                with _begin_immediate(conn):
                                    if model_is_mock and allow_mock and not _can_write_model_embeddings(conn, es.model):
                                        raise _MockWriteBlocked()
                                    if _table_exists(conn, "memory_vec_keys"):
                                        conn.execute("DELETE FROM memory_vec_keys")
                                    if _table_exists(conn, "memory_vec_idx"):
                                        conn.execute("DELETE FROM memory_vec_idx")
                            except _MockWriteBlocked:
                                return _blocked_result()
                            _unlink_manifest(manifest_path)
                            elapsed = time.perf_counter() - t0
                            return {
                                "n_memories": 0,
                                "n_indexed": 0,
                                "n_skipped": 0,
                                "dim": dim,
                                "quantization": VEC_INDEX_DTYPE,
                                "metric": VEC_INDEX_METRIC,
                                "serialized_bytes": 0,
                                "elapsed_s": elapsed,
                                "collisions_resolved": 0,
                                "n_embeddings_written": 0,
                            }
                        prev_chash = curr_chash
                        row_idx_by_id = {}
                        curr_chash = {}
                        curr_tenant = {}
                        curr_text = {}
                        for i, (mid, content, tenant_id, tags_json, source_file) in enumerate(memory_rows):
                            if contextual_enabled:
                                tags = _es_mod._parse_tags(tags_json) if tags_json else []
                                category = mid.split("/")[0] if "/" in mid else ""
                                text = _es_mod._embed_text_with_context(
                                    content, category, tags, source_file or ""
                                )
                            else:
                                text = _cache_text(content)
                            chash = _content_hash(text)
                            row_idx_by_id[mid] = i
                            curr_chash[mid] = chash
                            curr_tenant[mid] = str(tenant_id)
                            curr_text[mid] = text
                            if prev_chash.get(mid) != chash:
                                cached_blob_by_id.pop(mid, None)
                                fresh_vec_by_id.pop(mid, None)
                        live_id_set = set(curr_chash.keys())
                        cache_miss_ids = [
                            mid
                            for mid in cache_miss_ids
                            if mid in live_id_set and mid in fresh_vec_by_id
                        ]
                        cache_miss_set = set(cache_miss_ids)
                        cached_blob_by_id = {
                            mid: b for mid, b in cached_blob_by_id.items() if mid in live_id_set
                        }
                        fresh_vec_by_id = {
                            mid: v for mid, v in fresh_vec_by_id.items() if mid in live_id_set
                        }
                else:
                    rebuild_reason = "restore_failed"
            elif prev_state is not None:
                if not keys_parity_ok:
                    rebuild_reason = "keys_mismatch"
                elif churn_ratio >= INCREMENTAL_CHURN_THRESHOLD:
                    rebuild_reason = "churn_threshold"
                elif not cumulative_budget_ok:
                    rebuild_reason = "cumulative_churn_threshold"
                elif not cycles_budget_ok:
                    rebuild_reason = "incremental_cycles_threshold"

            # Full rebuild path (fail-closed fallback or --force or >=15% churn).
            vec_array = np.empty((n, dim), dtype=np.float32)
            fallback_misses: list[str] = []
            for i, (mid, _content, _tid, _tags, _src) in enumerate(memory_rows):
                vec = _resolve_vec(mid)
                if vec is None:
                    fallback_misses.append(mid)
                else:
                    vec_array[i] = vec
            if fallback_misses:
                extra = es.model.encode([curr_text[mid] for mid in fallback_misses])
                for j, mid in enumerate(fallback_misses):
                    v = np.asarray(extra[j], dtype=np.float32)
                    fresh_vec_by_id[mid] = v
                    vec_array[row_idx_by_id[mid]] = v
                    if mid not in cache_miss_set:
                        cache_miss_ids.append(mid)
                        cache_miss_set.add(mid)
                n_cache_misses = len(cache_miss_ids)
                n_cache_hits = n - n_cache_misses
                can_write_embeddings = (
                    bool(fresh_vec_by_id)
                    and emb_table_exists
                    and {"memory_id", "content_hash", "embedding"}.issubset(emb_cols)
                    and (
                        not model_is_mock
                        or (allow_mock and _can_write_model_embeddings(conn, es.model))
                    )
                )

            index = USearchIndex(
                ndim=dim,
                metric=VEC_INDEX_METRIC,
                dtype=VEC_INDEX_DTYPE,
                connectivity=VEC_INDEX_CONNECTIVITY,
                expansion_add=VEC_INDEX_EXPANSION_ADD,
                expansion_search=VEC_INDEX_EXPANSION_SEARCH,
            )

            used_keys: set[int] = set()
            key_to_id: list[tuple[int, str, str]] = []
            keys_list: list[int] = []
            collisions_resolved = 0
            manifest_items = {}
            for mid, _content, _tenant_id, _tags, _source in memory_rows:
                tid = curr_tenant[mid]
                key, col = _assign_unique_key(_md5_to_uint64(mid), used_keys)
                collisions_resolved += col
                keys_list.append(key)
                key_to_id.append((key, mid, tid))
                manifest_items[mid] = [key, curr_chash[mid], tid]

            if keys_list:
                keys_arr = np.asarray(keys_list, dtype=np.uint64)
                index.add(keys_arr, vec_array, threads=_resolve_usearch_add_threads())

            serialized = index.save() or b""
            serialized_len = len(serialized)
            now_ts = time.time()
            n_embeddings_written = 0

            try:
                with _begin_immediate(conn):
                    if model_is_mock and allow_mock and not _can_write_model_embeddings(conn, es.model):
                        raise _MockWriteBlocked()
                    live_rows = conn.execute(mem_select_sql).fetchall()
                    live_chash, live_tenant = _mem_rows_signature(
                        live_rows,
                        contextual_enabled=contextual_enabled,
                        es_mod=_es_mod,
                    )
                    if live_chash != curr_chash or live_tenant != curr_tenant:
                        raise RuntimeError(
                            "Concurrent modification detected during vector index rebuild; retry"
                        )
                    if can_write_embeddings:
                        refresh_ids, emb_rows, col_sql, ph_sql = _build_emb_rows(now_ts)
                        conn.executemany(
                            "DELETE FROM memory_embeddings WHERE memory_id = ?",
                            refresh_ids,
                        )
                        conn.executemany(
                            f"INSERT OR REPLACE INTO memory_embeddings ({col_sql}) "
                            f"VALUES ({ph_sql})",
                            emb_rows,
                        )
                        n_embeddings_written = len(emb_rows)

                    conn.execute("DELETE FROM memory_vec_keys")
                    conn.execute("DELETE FROM memory_vec_idx")
                    if idx_has_model_id:
                        conn.execute(
                            "INSERT INTO memory_vec_idx "
                            "(id, n_vectors, dim, metric, quantization, connectivity, "
                            " expansion_add, expansion_search, built_at, index_blob, key_count, model_id) "
                            "VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                n,
                                dim,
                                VEC_INDEX_METRIC,
                                VEC_INDEX_DTYPE,
                                VEC_INDEX_CONNECTIVITY,
                                VEC_INDEX_EXPANSION_ADD,
                                VEC_INDEX_EXPANSION_SEARCH,
                                now_ts,
                                serialized,
                                len(key_to_id),
                                model_id,
                            ),
                        )
                    else:
                        conn.execute(
                            "INSERT INTO memory_vec_idx "
                            "(id, n_vectors, dim, metric, quantization, connectivity, "
                            " expansion_add, expansion_search, built_at, index_blob, key_count) "
                            "VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                n,
                                dim,
                                VEC_INDEX_METRIC,
                                VEC_INDEX_DTYPE,
                                VEC_INDEX_CONNECTIVITY,
                                VEC_INDEX_EXPANSION_ADD,
                                VEC_INDEX_EXPANSION_SEARCH,
                                now_ts,
                                serialized,
                                len(key_to_id),
                            ),
                        )
                    if vec_keys_has_tenant:
                        conn.executemany(
                            "INSERT INTO memory_vec_keys (key, memory_id, tenant_id) VALUES (?, ?, ?)",
                            key_to_id,
                        )
                    else:
                        conn.executemany(
                            "INSERT INTO memory_vec_keys (key, memory_id) VALUES (?, ?)",
                            [(k, mid) for k, mid, _tid in key_to_id],
                        )
            except _MockWriteBlocked:
                return _blocked_result()

            _write_state_manifest(
                manifest_path,
                built_at=now_ts,
                blob=serialized,
                meta=expected_meta,
                items=manifest_items,
                cumulative_churn=0.0,
                incremental_cycles=0,
            )
            elapsed = time.perf_counter() - t0
            print(
                f"  Built index: {n} vectors, dim={dim}, "
                f"dtype={VEC_INDEX_DTYPE}, serialized={serialized_len} bytes, "
                f"cache_hits={n_cache_hits}, cache_misses={n_cache_misses}, "
                f"elapsed={elapsed:.2f}s"
            )
        finally:
            safe_close_db(conn)

        return {
            "mode": "full",
            "rebuild_reason": rebuild_reason,
            "n_memories": n,
            "n_indexed": n,
            "n_skipped": 0,
            "n_added": len(added_ids) if prev_state is not None else n,
            "n_removed": len(removed_ids),
            "n_updated": len(updated_ids),
            "churn_ratio": round(churn_ratio, 6),
            "cumulative_churn": 0.0,
            "incremental_cycles": 0,
            "dim": dim,
            "quantization": VEC_INDEX_DTYPE,
            "metric": VEC_INDEX_METRIC,
            "serialized_bytes": serialized_len,
            "elapsed_s": elapsed,
            "collisions_resolved": collisions_resolved,
            "model_id": model_id,
            "n_cache_hits": n_cache_hits,
            "n_cache_misses": n_cache_misses,
            "n_embeddings_written": n_embeddings_written,
        }
    finally:
        if lock_file is not None:
            from infra.file_lock import release_flock
            release_flock(lock_file)
            try:
                lock_path.unlink()
            except OSError as exc:
                logger.debug("rebuild_vec_index: cannot unlink lock %s: %s", lock_path, exc)


def _md5_chunk_key(parent_id: str, chunk_idx: int) -> int:
    """Derive a stable uint64 key from (parent_id, chunk_idx)."""
    raw = hashlib.md5(f"{parent_id}\x00{chunk_idx}".encode()).digest()
    val = int.from_bytes(raw[:8], "big", signed=False)
    return val & ((1 << 63) - 1)


def _load_chunk_cached_embeddings(conn: AnyConnection) -> dict:
    """Read memory_chunk_embeddings into {chunk_id: (content_hash, blob, parent_id, model_revision, dim)}."""
    try:
        has_rev = _table_has_column(conn, "memory_chunk_embeddings", "model_revision")
        has_dim = _table_has_column(conn, "memory_chunk_embeddings", "dim")
        if has_rev and has_dim:
            rows = conn.execute(
                "SELECT chunk_id, content_hash, embedding, parent_id, model_revision, dim "
                "FROM memory_chunk_embeddings"
            ).fetchall()
            return {cid: (ch, blob, pid, rev, dim) for cid, ch, blob, pid, rev, dim in rows}
        rows = conn.execute(
            "SELECT chunk_id, content_hash, embedding, parent_id FROM memory_chunk_embeddings"
        ).fetchall()
        return {cid: (ch, blob, pid, None, None) for cid, ch, blob, pid in rows}
    except sqlite3.OperationalError:
        return {}


def rebuild_chunk_vec_index(db_path, *, force: bool = False, allow_mock: bool = False) -> dict:
    """Rebuild (or incrementally update) the chunk-level usearch HNSW vector index in-place.

    Prunes orphan memory_chunk_embeddings / memory_chunk_vec_keys rows,
    validates cached chunk embeddings against content_hash, dim, and
    model_revision, uses a fast-path no-op when unchanged, incrementally
    patches via ``USearchIndex.restore()`` + ``remove()`` + ``add()`` when
    churn is below ``INCREMENTAL_CHURN_THRESHOLD`` (15%), and fails closed
    to a full rebuild on ``force=True``, ``>=15%`` churn, or any mismatch.
    """
    db_path = Path(db_path).resolve()
    if not db_path.exists():
        raise FileNotFoundError(f"DB not found: {db_path}")

    lock_path = db_path.parent / ".vec_rebuild.lock"
    lock_file = _try_acquire_lock(lock_path, force=force)

    try:
        t0 = time.perf_counter()
        es = get_embedding_search()
        es.wait_for_model(timeout_s=30.0)
        if es.model is None:
            raise RuntimeError("Embedding model unavailable. Run with venv python + model2vec installed.")
        if _is_mock_model(es.model) and not allow_mock:
            raise RuntimeError(
                f"Refusing to rebuild chunk vector index with mock embedding model "
                f"{type(es.model).__name__} (dim={int(es.model.dim)}). "
                "Install the configured embedding backend or pass --allow-mock explicitly."
            )
        dim = int(es.model.dim)
        model_id = _effective_model_id(es.model)
        model_rev = _effective_model_revision(es, es.model)
        model_is_mock = _is_mock_model(es.model)

        expected_meta = _expected_index_meta(
            dim=dim,
            metric=CHUNK_VEC_INDEX_METRIC,
            quantization=CHUNK_VEC_INDEX_DTYPE,
            connectivity=CHUNK_VEC_INDEX_CONNECTIVITY,
            expansion_add=CHUNK_VEC_INDEX_EXPANSION_ADD,
            expansion_search=CHUNK_VEC_INDEX_EXPANSION_SEARCH,
            model_id=model_id,
            model_revision=model_rev,
            contextual_enabled=False,
        )
        manifest_path = _state_manifest_path(db_path, "chunk")

        n_orphan_vec_keys_pruned = 0
        n_orphan_embeddings_pruned = 0
        # Consolidated single DB connection for probe, orphan prune, read, and commit.
        conn = _open_db_for_rebuild(db_path)
        try:
            _ensure_schema(conn)
            if not _table_exists(conn, "memory_chunks"):
                raise RuntimeError("The memory_chunks table is missing. Run rebuild_index.py first.")
            if not _table_exists(conn, "memory_chunk_embeddings"):
                raise RuntimeError("memory_chunk_embeddings table missing. Run migration 024 first.")
            def _blocked_chunk_result() -> dict:
                logger.warning(
                    "Refusing rebuild_chunk_vec_index: DB forbids mock model writes"
                )
                return {
                    "status": "blocked_mock_write",
                    "blocked_reason": "mock_writes_forbidden",
                    "n_chunks": 0,
                    "n_indexed": 0,
                    "n_skipped": 0,
                    "dim": dim,
                    "quantization": CHUNK_VEC_INDEX_DTYPE,
                    "metric": CHUNK_VEC_INDEX_METRIC,
                    "serialized_bytes": 0,
                    "elapsed_s": time.perf_counter() - t0,
                    "collisions_resolved": 0,
                    "model_id": model_id,
                    "n_orphan_vec_keys_pruned": 0,
                    "n_orphan_embeddings_pruned": 0,
                    "n_embeddings_written": 0,
                }

            if model_is_mock and allow_mock and not _can_write_model_embeddings(conn, es.model):
                return _blocked_chunk_result()

            # Validate existing index state BEFORE pruning orphan vec keys so
            # small chunk deletions (<15% churn) take the incremental delta path
            # instead of falsely triggering keys_mismatch. Orphan pruning itself
            # is folded into the final atomic commit transaction below.
            chunk_vec_keys_has_tenant = _table_has_column(
                conn, "memory_chunk_vec_keys", "tenant_id"
            )
            if force:
                prev_state, state_reason = None, "force"
            else:
                prev_state, state_reason = _verify_existing_index_state(
                    conn,
                    idx_table="memory_chunk_vec_idx",
                    keys_table="memory_chunk_vec_keys",
                    id_col="chunk_id",
                    expected_meta=expected_meta,
                    manifest_path=manifest_path,
                    has_model_id_col=False,
                    has_tenant_col=chunk_vec_keys_has_tenant,
                )

            mem_exists = _table_exists(conn, "memories")
            mem_has_tenant = mem_exists and _table_has_column(conn, "memories", "tenant_id")
            mem_has_deleted = mem_exists and _table_has_column(conn, "memories", "deleted_at")
            chunk_has_tenant = _table_has_column(conn, "memory_chunks", "tenant_id")
            mem_where = "WHERE m.deleted_at IS NULL " if mem_has_deleted else ""
            if mem_exists:
                if mem_has_tenant and chunk_has_tenant:
                    tenant_expr = "COALESCE(m.tenant_id, c.tenant_id, 'default')"
                elif mem_has_tenant:
                    tenant_expr = "COALESCE(m.tenant_id, 'default')"
                elif chunk_has_tenant:
                    tenant_expr = "COALESCE(c.tenant_id, 'default')"
                else:
                    tenant_expr = "'default'"
                chunk_select_sql = (
                    f"SELECT c.id, c.parent_id, c.content, {tenant_expr} "
                    "FROM memory_chunks c "
                    "JOIN memories m ON m.id = c.parent_id "
                    f"{mem_where}"
                    "ORDER BY c.parent_id, c.chunk_idx"
                )
            elif chunk_has_tenant:
                chunk_select_sql = (
                    "SELECT id, parent_id, content, COALESCE(tenant_id, 'default') "
                    "FROM memory_chunks ORDER BY parent_id, chunk_idx"
                )
            else:
                chunk_select_sql = (
                    "SELECT id, parent_id, content, 'default' "
                    "FROM memory_chunks ORDER BY parent_id, chunk_idx"
                )
            chunk_rows = conn.execute(chunk_select_sql).fetchall()

            n = len(chunk_rows)
            if n == 0:
                try:
                    with _begin_immediate(conn):
                        if model_is_mock and allow_mock and not _can_write_model_embeddings(conn, es.model):
                            raise _MockWriteBlocked()
                        n_orphan_vec_keys_pruned, n_orphan_embeddings_pruned = (
                            _prune_chunk_orphans_in_tx(conn)
                        )
                        if _table_exists(conn, "memory_chunk_vec_keys"):
                            conn.execute("DELETE FROM memory_chunk_vec_keys")
                        if _table_exists(conn, "memory_chunk_vec_idx"):
                            conn.execute("DELETE FROM memory_chunk_vec_idx")
                except _MockWriteBlocked:
                    return _blocked_chunk_result()
                _unlink_manifest(manifest_path)
                elapsed = time.perf_counter() - t0
                print("  No chunks in DB. Cleared chunk vector index.")
                return {
                    "n_chunks": 0, "n_indexed": 0, "n_skipped": 0,
                    "dim": dim, "quantization": CHUNK_VEC_INDEX_DTYPE,
                    "metric": CHUNK_VEC_INDEX_METRIC, "serialized_bytes": 0,
                    "elapsed_s": elapsed, "collisions_resolved": 0,
                    "n_orphan_vec_keys_pruned": n_orphan_vec_keys_pruned,
                    "n_orphan_embeddings_pruned": n_orphan_embeddings_pruned,
                    "n_embeddings_written": 0,
                }

            has_cemb_rev_col = _table_has_column(
                conn, "memory_chunk_embeddings", "model_revision"
            )
            cached = _load_chunk_cached_embeddings(conn)

            row_idx_by_id: dict[str, int] = {}
            chunk_id_by_str: dict[str, int] = {}
            parent_by_str: dict[str, str] = {}
            curr_chash: dict[str, str] = {}
            curr_tenant: dict[str, str] = {}
            curr_text: dict[str, str] = {}
            cached_blob_by_str: dict[str, bytes] = {}
            cache_miss_ids: list[str] = []

            for i, (chunk_id, parent_id, content, tenant_id) in enumerate(chunk_rows):
                sk = str(chunk_id)
                text = _chunk_cache_text(content)
                chash = _chunk_content_hash(text)
                row_idx_by_id[sk] = i
                chunk_id_by_str[sk] = int(chunk_id)
                parent_by_str[sk] = str(parent_id)
                curr_chash[sk] = chash
                curr_tenant[sk] = str(tenant_id)
                curr_text[sk] = text

                entry = cached.get(chunk_id)
                if entry is not None:
                    cached_hash = entry[0]
                    cached_blob = entry[1]
                    cached_rev = entry[3] if len(entry) > 3 else None
                    cached_dim = entry[4] if len(entry) > 4 else None
                    if (
                        cached_blob is not None
                        and cached_hash == chash
                        and len(cached_blob) == dim * 4
                        and (cached_dim is None or int(cached_dim) == dim)
                        and _is_valid_cached_revision(
                            cached_rev,
                            model_rev,
                            allow_mock=allow_mock,
                            has_rev_col=has_cemb_rev_col,
                        )
                    ):
                        cached_blob_by_str[sk] = bytes(cached_blob)
                        continue
                cache_miss_ids.append(sk)

            n_cache_misses = len(cache_miss_ids)
            n_cache_hits = n - n_cache_misses
            cache_miss_set = set(cache_miss_ids)

            rebuild_reason = state_reason
            removed_ids: set[str] = set()
            added_ids: set[str] = set()
            updated_ids: set[str] = set()
            tenant_only_ids: set[str] = set()
            churn_ratio = 1.0

            prev_cumulative_churn = 0.0
            prev_incremental_cycles = 0
            keys_parity_ok = False
            if prev_state is not None:
                prev_keys_map: dict[str, tuple[int, str]] = prev_state["existing_keys"]
                prev_db_keys: dict[str, tuple[int, str]] = prev_state["db_keys"]
                prev_cumulative_churn = float(prev_state.get("cumulative_churn", 0.0))
                prev_incremental_cycles = int(prev_state.get("incremental_cycles", 0))
                removed_ids, added_ids, updated_ids, tenant_only_ids, churn_ratio = (
                    _classify_index_diff(
                        prev_state,
                        curr_chash,
                        curr_tenant,
                        cache_miss_set,
                        has_tenant_col=chunk_vec_keys_has_tenant,
                        curr_parent=parent_by_str,
                    )
                )
                changed_ids = removed_ids | added_ids | updated_ids
                retained_ids = set(prev_keys_map.keys()) - removed_ids - updated_ids
                curr_ids = set(curr_chash.keys())
                keys_parity_ok = _check_keys_parity(
                    prev_keys_map,
                    prev_db_keys,
                    retained_ids=retained_ids,
                    allowed_extra_ids=added_ids,
                    tenant_only_ids=tenant_only_ids,
                    has_tenant_col=chunk_vec_keys_has_tenant,
                    live_ids_filter=curr_ids,
                )

                if (
                    not changed_ids
                    and not tenant_only_ids
                    and keys_parity_ok
                    and set(prev_db_keys.keys()) == set(prev_keys_map.keys())
                ):
                    try:
                        with _begin_immediate(conn):
                            if model_is_mock and allow_mock and not _can_write_model_embeddings(conn, es.model):
                                raise _MockWriteBlocked()
                            n_orphan_vec_keys_pruned, n_orphan_embeddings_pruned = (
                                _prune_chunk_orphans_in_tx(conn)
                            )
                    except _MockWriteBlocked:
                        return _blocked_chunk_result()
                    elapsed = time.perf_counter() - t0
                    return {
                        "status": "up_to_date",
                        "mode": "up_to_date",
                        "rebuild_reason": "up_to_date",
                        "n_chunks": n,
                        "n_indexed": n,
                        "n_skipped": n,
                        "n_added": 0,
                        "n_removed": 0,
                        "n_updated": 0,
                        "churn_ratio": 0.0,
                        "dim": dim,
                        "quantization": CHUNK_VEC_INDEX_DTYPE,
                        "metric": CHUNK_VEC_INDEX_METRIC,
                        "serialized_bytes": len(prev_state["blob"]),
                        "elapsed_s": elapsed,
                        "collisions_resolved": 0,
                        "model_id": model_id,
                        "n_cache_hits": n_cache_hits,
                        "n_cache_misses": 0,
                        "n_orphan_vec_keys_pruned": n_orphan_vec_keys_pruned,
                        "n_orphan_embeddings_pruned": n_orphan_embeddings_pruned,
                        "n_embeddings_written": 0,
                    }

                if (
                    not changed_ids
                    and tenant_only_ids
                    and keys_parity_ok
                    and set(prev_db_keys.keys()) == set(prev_keys_map.keys())
                ):
                    new_manifest_items = {
                        sk: [prev_keys_map[sk][0], curr_chash[sk], curr_tenant[sk], parent_by_str[sk]]
                        for sk in curr_ids
                    }
                    try:
                        with _begin_immediate(conn):
                            if model_is_mock and allow_mock and not _can_write_model_embeddings(conn, es.model):
                                raise _MockWriteBlocked()
                            live_rows = conn.execute(chunk_select_sql).fetchall()
                            live_chash, live_tenant, live_parent = _chunk_rows_signature(live_rows)
                            if (
                                live_chash != curr_chash
                                or live_tenant != curr_tenant
                                or live_parent != parent_by_str
                            ):
                                raise _ConcurrentWriteDetected()
                            live_keys = _read_db_keys(
                                conn, "memory_chunk_vec_keys", "chunk_id", chunk_vec_keys_has_tenant
                            )
                            if (
                                live_keys is None
                                or set(live_keys.keys()) != set(prev_keys_map.keys())
                                or not _check_keys_parity(
                                    prev_keys_map,
                                    live_keys,
                                    retained_ids=retained_ids,
                                    allowed_extra_ids=set(),
                                    tenant_only_ids=tenant_only_ids,
                                    has_tenant_col=chunk_vec_keys_has_tenant,
                                    live_ids_filter=curr_ids,
                                )
                            ):
                                raise _ConcurrentWriteDetected()
                            n_orphan_vec_keys_pruned, n_orphan_embeddings_pruned = (
                                _prune_chunk_orphans_in_tx(conn)
                            )
                            conn.executemany(
                                "UPDATE memory_chunk_vec_keys SET tenant_id = ? WHERE chunk_id = ?",
                                [(curr_tenant[sk], chunk_id_by_str[sk]) for sk in tenant_only_ids],
                            )
                        _write_state_manifest(
                            manifest_path,
                            built_at=prev_state["built_at"],
                            blob=prev_state["blob"],
                            meta=expected_meta,
                            items=new_manifest_items,
                            cumulative_churn=prev_cumulative_churn,
                            incremental_cycles=prev_incremental_cycles,
                        )
                        elapsed = time.perf_counter() - t0
                        return {
                            "status": "up_to_date",
                            "mode": "incremental",
                            "rebuild_reason": "tenant_metadata_only",
                            "n_chunks": n,
                            "n_indexed": n,
                            "n_skipped": n,
                            "n_added": 0,
                            "n_removed": 0,
                            "n_updated": 0,
                            "churn_ratio": 0.0,
                            "dim": dim,
                            "quantization": CHUNK_VEC_INDEX_DTYPE,
                            "metric": CHUNK_VEC_INDEX_METRIC,
                            "serialized_bytes": len(prev_state["blob"]),
                            "elapsed_s": elapsed,
                            "collisions_resolved": 0,
                            "model_id": model_id,
                            "n_cache_hits": n_cache_hits,
                            "n_cache_misses": 0,
                            "n_orphan_vec_keys_pruned": n_orphan_vec_keys_pruned,
                            "n_orphan_embeddings_pruned": n_orphan_embeddings_pruned,
                            "n_embeddings_written": 0,
                        }
                    except _MockWriteBlocked:
                        return _blocked_chunk_result()
                    except _ConcurrentWriteDetected:
                        keys_parity_ok = False
                        rebuild_reason = "concurrent_modification"

            fresh_vec_by_str: dict[str, np.ndarray] = {}
            if cache_miss_ids:
                fresh = es.model.encode([curr_text[sk] for sk in cache_miss_ids])
                for j, sk in enumerate(cache_miss_ids):
                    fresh_vec_by_str[sk] = np.asarray(fresh[j], dtype=np.float32)

            def _resolve_chunk_vec(sk: str) -> np.ndarray | None:
                vec = fresh_vec_by_str.get(sk)
                if vec is not None:
                    return vec
                blob = cached_blob_by_str.get(sk)
                if blob is not None:
                    try:
                        arr = np.frombuffer(blob, dtype=np.float32)
                        if arr.size == dim:
                            return arr
                    except Exception as exc:
                        logger.warning("rebuild_chunk_vec_index buffer decode failed: %s", exc)
                return None

            cemb_table_exists = _table_exists(conn, "memory_chunk_embeddings")
            cemb_cols = (
                [
                    c
                    for c in (
                        "chunk_id",
                        "parent_id",
                        "content_hash",
                        "embedding",
                        "model_revision",
                        "dim",
                        "updated_at",
                        "tenant_id",
                    )
                    if _table_has_column(conn, "memory_chunk_embeddings", c)
                ]
                if cemb_table_exists
                else []
            )
            can_write_embeddings = (
                bool(fresh_vec_by_str)
                and cemb_table_exists
                and {"chunk_id", "parent_id", "content_hash", "embedding"}.issubset(cemb_cols)
                and (
                    not model_is_mock
                    or (allow_mock and _can_write_model_embeddings(conn, es.model))
                )
            )

            def _build_chunk_emb_rows(now_ts: float) -> tuple[list[tuple[Any, ...]], str, str]:
                emb_rows: list[tuple[Any, ...]] = []
                for sk in cache_miss_ids:
                    vec = fresh_vec_by_str[sk]
                    values = {
                        "chunk_id": chunk_id_by_str[sk],
                        "parent_id": parent_by_str[sk],
                        "content_hash": curr_chash[sk],
                        "embedding": vec.tobytes(),
                        "model_revision": model_rev,
                        "dim": int(vec.size),
                        "updated_at": now_ts,
                        "tenant_id": curr_tenant[sk],
                    }
                    emb_rows.append(tuple(values[c] for c in cemb_cols))
                col_sql = ", ".join(cemb_cols)
                ph_sql = ", ".join("?" for _ in cemb_cols)
                return emb_rows, col_sql, ph_sql

            cumulative_budget_ok = (
                prev_cumulative_churn + churn_ratio < INCREMENTAL_CUMULATIVE_CHURN_THRESHOLD
            )
            cycles_budget_ok = prev_incremental_cycles < INCREMENTAL_MAX_CYCLES
            if (
                prev_state is not None
                and keys_parity_ok
                and churn_ratio < INCREMENTAL_CHURN_THRESHOLD
                and cumulative_budget_ok
                and cycles_budget_ok
            ):
                prev_keys_map = prev_state["existing_keys"]
                delta = _apply_incremental_hnsw(
                    prev_state["blob"],
                    expected_meta=expected_meta,
                    prev_keys_map=prev_keys_map,
                    removed_ids=removed_ids,
                    added_ids=added_ids,
                    updated_ids=updated_ids,
                    target_count=n,
                    resolve_vec=_resolve_chunk_vec,
                    base_key_fn=lambda sk: _md5_chunk_key(parent_by_str[sk], chunk_id_by_str[sk]),
                    add_sort_key=lambda sk: chunk_id_by_str[sk],
                )
                if delta is not None:
                    serialized, new_keys_by_str, retained_ids, add_ids, collisions_resolved = delta
                    delete_key_ids = removed_ids | updated_ids | added_ids
                    serialized_len = len(serialized)
                    now_ts = time.time()
                    n_embeddings_written = 0
                    try:
                        with _begin_immediate(conn):
                            if model_is_mock and allow_mock and not _can_write_model_embeddings(conn, es.model):
                                raise _MockWriteBlocked()
                            live_rows = conn.execute(chunk_select_sql).fetchall()
                            live_chash, live_tenant, live_parent = _chunk_rows_signature(live_rows)
                            if (
                                live_chash != curr_chash
                                or live_tenant != curr_tenant
                                or live_parent != parent_by_str
                            ):
                                raise _ConcurrentWriteDetected()
                            live_keys = _read_db_keys(
                                conn, "memory_chunk_vec_keys", "chunk_id", chunk_vec_keys_has_tenant
                            )
                            if live_keys is None or not _check_keys_parity(
                                prev_keys_map,
                                live_keys,
                                retained_ids=retained_ids,
                                allowed_extra_ids=added_ids,
                                tenant_only_ids=tenant_only_ids,
                                has_tenant_col=chunk_vec_keys_has_tenant,
                                live_ids_filter=set(curr_chash.keys()),
                            ):
                                raise _ConcurrentWriteDetected()

                            # FK-safe order: orphan prune + delete vec keys before replacing embeddings.
                            n_orphan_vec_keys_pruned, n_orphan_embeddings_pruned = (
                                _prune_chunk_orphans_in_tx(conn)
                            )
                            if delete_key_ids:
                                conn.executemany(
                                    "DELETE FROM memory_chunk_vec_keys WHERE chunk_id = ?",
                                    [(int(sk),) for sk in delete_key_ids],
                                )
                            if can_write_embeddings:
                                emb_rows, col_sql, ph_sql = _build_chunk_emb_rows(now_ts)
                                conn.executemany(
                                    f"INSERT OR REPLACE INTO memory_chunk_embeddings ({col_sql}) "
                                    f"VALUES ({ph_sql})",
                                    emb_rows,
                                )
                                n_embeddings_written = len(emb_rows)
                            if tenant_only_ids and chunk_vec_keys_has_tenant:
                                conn.executemany(
                                    "UPDATE memory_chunk_vec_keys SET tenant_id = ? WHERE chunk_id = ?",
                                    [
                                        (curr_tenant[sk], chunk_id_by_str[sk])
                                        for sk in tenant_only_ids
                                    ],
                                )
                            if add_ids:
                                if chunk_vec_keys_has_tenant:
                                    conn.executemany(
                                        "INSERT INTO memory_chunk_vec_keys "
                                        "(key, chunk_id, parent_id, tenant_id) "
                                        "VALUES (?, ?, ?, ?)",
                                        [
                                            (
                                                new_keys_by_str[sk],
                                                chunk_id_by_str[sk],
                                                parent_by_str[sk],
                                                curr_tenant[sk],
                                            )
                                            for sk in add_ids
                                        ],
                                    )
                                else:
                                    conn.executemany(
                                        "INSERT INTO memory_chunk_vec_keys "
                                        "(key, chunk_id, parent_id) VALUES (?, ?, ?)",
                                        [
                                            (
                                                new_keys_by_str[sk],
                                                chunk_id_by_str[sk],
                                                parent_by_str[sk],
                                            )
                                            for sk in add_ids
                                        ],
                                    )
                            conn.execute(
                                "UPDATE memory_chunk_vec_idx SET "
                                "n_vectors = ?, built_at = ?, index_blob = ?, key_count = ? "
                                "WHERE id = 1",
                                (n, now_ts, serialized, n),
                            )

                        manifest_items = {
                            sk: [new_keys_by_str[sk], curr_chash[sk], curr_tenant[sk], parent_by_str[sk]]
                            for sk in new_keys_by_str
                        }
                        new_cum_churn = prev_cumulative_churn + churn_ratio
                        new_inc_cycles = prev_incremental_cycles + 1
                        _write_state_manifest(
                            manifest_path,
                            built_at=now_ts,
                            blob=serialized,
                            meta=expected_meta,
                            items=manifest_items,
                            cumulative_churn=new_cum_churn,
                            incremental_cycles=new_inc_cycles,
                        )
                        elapsed = time.perf_counter() - t0
                        print(
                            f"  Incremental chunk index update: {n} vectors "
                            f"(+{len(added_ids)} -{len(removed_ids)} ~{len(updated_ids)}), "
                            f"dim={dim}, serialized={serialized_len} bytes, elapsed={elapsed:.3f}s"
                        )
                        return {
                            "mode": "incremental",
                            "rebuild_reason": "incremental_delta",
                            "n_chunks": n,
                            "n_indexed": n,
                            "n_skipped": len(retained_ids),
                            "n_added": len(added_ids),
                            "n_removed": len(removed_ids),
                            "n_updated": len(updated_ids),
                            "churn_ratio": round(churn_ratio, 6),
                            "cumulative_churn": round(new_cum_churn, 6),
                            "incremental_cycles": new_inc_cycles,
                            "dim": dim,
                            "quantization": CHUNK_VEC_INDEX_DTYPE,
                            "metric": CHUNK_VEC_INDEX_METRIC,
                            "serialized_bytes": serialized_len,
                            "elapsed_s": elapsed,
                            "collisions_resolved": collisions_resolved,
                            "model_id": model_id,
                            "n_cache_hits": n_cache_hits,
                            "n_cache_misses": n_cache_misses,
                            "n_orphan_vec_keys_pruned": n_orphan_vec_keys_pruned,
                            "n_orphan_embeddings_pruned": n_orphan_embeddings_pruned,
                            "n_embeddings_written": n_embeddings_written,
                        }
                    except _MockWriteBlocked:
                        return _blocked_chunk_result()
                    except _ConcurrentWriteDetected:
                        logger.warning(
                            "Concurrent write detected during incremental chunk vec index update; "
                            "reconciling with full rebuild"
                        )
                        rebuild_reason = "concurrent_modification"
                        chunk_rows = conn.execute(chunk_select_sql).fetchall()
                        n = len(chunk_rows)
                        if n == 0:
                            try:
                                with _begin_immediate(conn):
                                    if model_is_mock and allow_mock and not _can_write_model_embeddings(conn, es.model):
                                        raise _MockWriteBlocked()
                                    n_orphan_vec_keys_pruned, n_orphan_embeddings_pruned = (
                                        _prune_chunk_orphans_in_tx(conn)
                                    )
                                    if _table_exists(conn, "memory_chunk_vec_keys"):
                                        conn.execute("DELETE FROM memory_chunk_vec_keys")
                                    if _table_exists(conn, "memory_chunk_vec_idx"):
                                        conn.execute("DELETE FROM memory_chunk_vec_idx")
                            except _MockWriteBlocked:
                                return _blocked_chunk_result()
                            _unlink_manifest(manifest_path)
                            elapsed = time.perf_counter() - t0
                            return {
                                "n_chunks": 0, "n_indexed": 0, "n_skipped": 0,
                                "dim": dim, "quantization": CHUNK_VEC_INDEX_DTYPE,
                                "metric": CHUNK_VEC_INDEX_METRIC, "serialized_bytes": 0,
                                "elapsed_s": elapsed, "collisions_resolved": 0,
                                "n_orphan_vec_keys_pruned": n_orphan_vec_keys_pruned,
                                "n_orphan_embeddings_pruned": n_orphan_embeddings_pruned,
                                "n_embeddings_written": 0,
                            }
                        prev_chash = curr_chash
                        row_idx_by_id = {}
                        chunk_id_by_str = {}
                        parent_by_str = {}
                        curr_chash = {}
                        curr_tenant = {}
                        curr_text = {}
                        for i, (chunk_id, parent_id, content, tenant_id) in enumerate(chunk_rows):
                            sk = str(chunk_id)
                            text = _chunk_cache_text(content)
                            chash = _chunk_content_hash(text)
                            row_idx_by_id[sk] = i
                            chunk_id_by_str[sk] = int(chunk_id)
                            parent_by_str[sk] = str(parent_id)
                            curr_chash[sk] = chash
                            curr_tenant[sk] = str(tenant_id)
                            curr_text[sk] = text
                            if prev_chash.get(sk) != chash:
                                cached_blob_by_str.pop(sk, None)
                                fresh_vec_by_str.pop(sk, None)
                        live_id_set = set(curr_chash.keys())
                        cache_miss_ids = [
                            sk
                            for sk in cache_miss_ids
                            if sk in live_id_set and sk in fresh_vec_by_str
                        ]
                        cache_miss_set = set(cache_miss_ids)
                        cached_blob_by_str = {
                            sk: b for sk, b in cached_blob_by_str.items() if sk in live_id_set
                        }
                        fresh_vec_by_str = {
                            sk: v for sk, v in fresh_vec_by_str.items() if sk in live_id_set
                        }
                else:
                    rebuild_reason = "restore_failed"
            elif prev_state is not None:
                if not keys_parity_ok:
                    rebuild_reason = "keys_mismatch"
                elif churn_ratio >= INCREMENTAL_CHURN_THRESHOLD:
                    rebuild_reason = "churn_threshold"
                elif not cumulative_budget_ok:
                    rebuild_reason = "cumulative_churn_threshold"
                elif not cycles_budget_ok:
                    rebuild_reason = "incremental_cycles_threshold"

            # Full rebuild path.
            vec_array = np.empty((n, dim), dtype=np.float32)
            fallback_misses: list[str] = []
            for i, (chunk_id, _parent_id, _content, _tenant_id) in enumerate(chunk_rows):
                sk = str(chunk_id)
                vec = _resolve_chunk_vec(sk)
                if vec is None:
                    fallback_misses.append(sk)
                else:
                    vec_array[i] = vec
            if fallback_misses:
                extra = es.model.encode([curr_text[sk] for sk in fallback_misses])
                for j, sk in enumerate(fallback_misses):
                    v = np.asarray(extra[j], dtype=np.float32)
                    fresh_vec_by_str[sk] = v
                    vec_array[row_idx_by_id[sk]] = v
                    if sk not in cache_miss_set:
                        cache_miss_ids.append(sk)
                        cache_miss_set.add(sk)
                n_cache_misses = len(cache_miss_ids)
                n_cache_hits = n - n_cache_misses
                can_write_embeddings = (
                    bool(fresh_vec_by_str)
                    and cemb_table_exists
                    and {"chunk_id", "parent_id", "content_hash", "embedding"}.issubset(cemb_cols)
                    and (
                        not model_is_mock
                        or (allow_mock and _can_write_model_embeddings(conn, es.model))
                    )
                )

            index = USearchIndex(
                ndim=dim,
                metric=CHUNK_VEC_INDEX_METRIC,
                dtype=CHUNK_VEC_INDEX_DTYPE,
                connectivity=CHUNK_VEC_INDEX_CONNECTIVITY,
                expansion_add=CHUNK_VEC_INDEX_EXPANSION_ADD,
                expansion_search=CHUNK_VEC_INDEX_EXPANSION_SEARCH,
            )

            used_keys: set[int] = set()
            key_to_chunk: list[tuple[int, int, str, str]] = []
            chunk_keys_list: list[int] = []
            collisions_resolved = 0
            manifest_items = {}
            for chunk_id, parent_id, _content, _tenant_id in chunk_rows:
                sk = str(chunk_id)
                tid = curr_tenant[sk]
                key, col = _assign_unique_key(_md5_chunk_key(parent_id, chunk_id), used_keys)
                collisions_resolved += col
                chunk_keys_list.append(key)
                key_to_chunk.append((key, chunk_id, parent_id, tid))
                manifest_items[sk] = [key, curr_chash[sk], tid, parent_id]

            if chunk_keys_list:
                index.add(
                    np.asarray(chunk_keys_list, dtype=np.uint64),
                    vec_array,
                    threads=_resolve_usearch_add_threads(),
                )

            serialized = index.save() or b""
            serialized_len = len(serialized)
            now_ts = time.time()
            n_embeddings_written = 0
            emb_rows_to_write: list[tuple[Any, ...]] = []
            col_sql = ""
            ph_sql = ""
            if can_write_embeddings:
                emb_rows_to_write, col_sql, ph_sql = _build_chunk_emb_rows(now_ts)

            try:
                with _begin_immediate(conn):
                    if model_is_mock and allow_mock and not _can_write_model_embeddings(conn, es.model):
                        raise _MockWriteBlocked()
                    live_rows = conn.execute(chunk_select_sql).fetchall()
                    live_chash, live_tenant, live_parent = _chunk_rows_signature(live_rows)
                    if (
                        live_chash != curr_chash
                        or live_tenant != curr_tenant
                        or live_parent != parent_by_str
                    ):
                        raise RuntimeError(
                            "Concurrent modification detected during chunk vector index rebuild; retry"
                        )
                    n_orphan_vec_keys_pruned, n_orphan_embeddings_pruned = (
                        _prune_chunk_orphans_in_tx(conn)
                    )
                    conn.execute("DELETE FROM memory_chunk_vec_keys")
                    conn.execute("DELETE FROM memory_chunk_vec_idx")
                    if emb_rows_to_write:
                        conn.executemany(
                            f"INSERT OR REPLACE INTO memory_chunk_embeddings ({col_sql}) "
                            f"VALUES ({ph_sql})",
                            emb_rows_to_write,
                        )
                        n_embeddings_written = len(emb_rows_to_write)
                    conn.execute(
                        "INSERT INTO memory_chunk_vec_idx "
                        "(id, n_vectors, dim, metric, quantization, connectivity, "
                        " expansion_add, expansion_search, built_at, index_blob, key_count) "
                        "VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            n, dim, CHUNK_VEC_INDEX_METRIC, CHUNK_VEC_INDEX_DTYPE,
                            CHUNK_VEC_INDEX_CONNECTIVITY, CHUNK_VEC_INDEX_EXPANSION_ADD,
                            CHUNK_VEC_INDEX_EXPANSION_SEARCH, now_ts, serialized, len(key_to_chunk),
                        ),
                    )
                    if chunk_vec_keys_has_tenant:
                        conn.executemany(
                            "INSERT INTO memory_chunk_vec_keys (key, chunk_id, parent_id, tenant_id) "
                            "VALUES (?, ?, ?, ?)",
                            key_to_chunk,
                        )
                    else:
                        conn.executemany(
                            "INSERT INTO memory_chunk_vec_keys (key, chunk_id, parent_id) "
                            "VALUES (?, ?, ?)",
                            [(k, cid, pid) for k, cid, pid, _tid in key_to_chunk],
                        )
            except _MockWriteBlocked:
                return _blocked_chunk_result()

            _write_state_manifest(
                manifest_path,
                built_at=now_ts,
                blob=serialized,
                meta=expected_meta,
                items=manifest_items,
                cumulative_churn=0.0,
                incremental_cycles=0,
            )
            elapsed = time.perf_counter() - t0
            print(
                f"  Built chunk index: {n} vectors, dim={dim}, "
                f"dtype={CHUNK_VEC_INDEX_DTYPE}, serialized={serialized_len} bytes, "
                f"cache_hits={n_cache_hits}, cache_misses={n_cache_misses}, "
                f"orphans_pruned={n_orphan_embeddings_pruned}, elapsed={elapsed:.2f}s"
            )
        finally:
            safe_close_db(conn)

        return {
            "mode": "full",
            "rebuild_reason": rebuild_reason,
            "n_chunks": n,
            "n_indexed": n,
            "n_skipped": 0,
            "n_added": len(added_ids) if prev_state is not None else n,
            "n_removed": len(removed_ids),
            "n_updated": len(updated_ids),
            "churn_ratio": round(churn_ratio, 6),
            "cumulative_churn": 0.0,
            "incremental_cycles": 0,
            "dim": dim,
            "quantization": CHUNK_VEC_INDEX_DTYPE,
            "metric": CHUNK_VEC_INDEX_METRIC,
            "serialized_bytes": serialized_len,
            "elapsed_s": elapsed,
            "collisions_resolved": collisions_resolved,
            "model_id": model_id,
            "n_cache_hits": n_cache_hits,
            "n_cache_misses": n_cache_misses,
            "n_orphan_vec_keys_pruned": n_orphan_vec_keys_pruned,
            "n_orphan_embeddings_pruned": n_orphan_embeddings_pruned,
            "n_embeddings_written": n_embeddings_written,
        }
    finally:
        if lock_file is not None:
            from infra.file_lock import release_flock
            release_flock(lock_file)
            try:
                lock_path.unlink()
            except OSError as exc:
                logger.debug("rebuild_chunk_vec_index: cannot unlink lock %s: %s", lock_path, exc)


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="Rebuild the agentic-memory vector index."
    )
    parser.add_argument(
        "db_path",
        nargs="?",
        default="memory/memory.db",
        help="Path to the memory.db file (default: memory/memory.db).",
    )
    parser.add_argument(
        "--subsystems",
        type=str,
        default="fts5,embeddings,kg,backlinks,chunks,audit,vec_idx,chunk_vec_idx",
        help=(
            "Comma-separated list of subsystems to rebuild. "
            "Valid: fts5,embeddings,kg,backlinks,chunks,audit,vec_idx,chunk_vec_idx. "
            "Default: all."
        ),
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "Force a full vector index rebuild (bypassing incremental delta and "
            "no-op fast paths) and clean up a stale .vec_rebuild.lock if the "
            "holder process is dead. Does NOT bypass a lock held by a live process."
        ),
    )
    parser.add_argument(
        "--allow-mock",
        action="store_true",
        help="Allow rebuilding with a mock fallback embedding model (default: refuse).",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )

    requested = {s.strip() for s in args.subsystems.split(",") if s.strip()}
    valid = {"fts5", "embeddings", "kg", "backlinks", "chunks", "audit", "vec_idx", "chunk_vec_idx"}
    bad = requested - valid
    if bad:
        print(
            f"ERROR: unknown subsystems: {sorted(bad)}. Valid: {sorted(valid)}",
            file=sys.stderr,
        )
        return 4

    vec_requested = "vec_idx" in requested
    chunk_requested = "chunk_vec_idx" in requested
    if not vec_requested and not chunk_requested:
        print(
            "vec_idx or chunk_vec_idx not in subsystems; skipping "
            "(caller wanted other rebuilds only).",
            file=sys.stderr,
        )
        return 0

    db_path = args.db_path
    results = {}

    if vec_requested:
        try:
            results["vec_idx"] = rebuild_vec_index(
                db_path, force=args.force, allow_mock=args.allow_mock
            )
        except FileNotFoundError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return 1
        except RuntimeError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return 2
        except BlockingIOError:
            print("ERROR: another vec rebuild is running (use --force to clear stale lock)", file=sys.stderr)
            return 3

    if chunk_requested:
        try:
            results["chunk_vec_idx"] = rebuild_chunk_vec_index(
                db_path, force=args.force, allow_mock=args.allow_mock
            )
        except FileNotFoundError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return 1
        except RuntimeError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return 2
        except BlockingIOError:
            print("ERROR: another chunk rebuild is running (use --force to clear stale lock)", file=sys.stderr)
            return 3

    print("\n=== Vector index rebuild complete ===")
    for name, stats in results.items():
        print(f"  [{name}]")
        for k, v in stats.items():
            print(f"    {k}: {v}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
