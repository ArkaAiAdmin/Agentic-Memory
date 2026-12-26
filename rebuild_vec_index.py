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

import hashlib
import os
import sqlite3
import sys
import time
from pathlib import Path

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
from infra.vector_store import _resolve_usearch_add_threads
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from infra.db import AnyConnection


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


def rebuild_vec_index(db_path, *, force: bool = False, allow_mock: bool = False) -> dict:
    """Rebuild the vector index in-place.

    Returns a stats dict:
        {n_memories, n_indexed, n_skipped, dim, quantization, metric,
         serialized_bytes, elapsed_s, collisions_resolved, model_id}

    Raises:
        FileNotFoundError: if the DB doesn't exist.
        RuntimeError: if the embedding model isn't available or is a mock
            without ``allow_mock=True``.
    """
    db_path = Path(db_path).resolve()
    if not db_path.exists():
        raise FileNotFoundError(f"DB not found: {db_path}")

    # Sanity check: the memories table is created by rebuild_index.py,
    # not by run_db_migrations. If it's missing, the user probably
    # hasn't bootstrapped this DB yet. Surface a clear error.
    probe = sqlite3.connect(str(db_path), timeout=5.0)
    probe.execute("PRAGMA foreign_keys=ON")
    try:
        _ensure_schema(probe)
        tables = {
            r[0]
            for r in probe.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
    finally:
        probe.close()
    if "memories" not in tables:
        raise RuntimeError(
            "The `memories` table is missing. Run `rebuild_index.py` first "
            "(it creates the memories table from the source files), then "
            "re-run `rebuild_vec_index.py`."
        )

    # Cross-process lock so two rebuilds don't race.
    lock_path = db_path.parent / ".vec_rebuild.lock"
    lock_file = _try_acquire_lock(lock_path, force=force)

    try:
        t0 = time.time()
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

        # Read memories (preserving tenant_id and contextual metadata) + cached embeddings.
        import infra.embedding_search as _es_mod

        contextual_enabled = bool(getattr(_es_mod, "_CONTEXTUAL_ENABLED", False))
        conn = _open_db_for_rebuild(db_path)
        try:
            _ensure_schema(conn)
            if model_is_mock and allow_mock and not _can_write_model_embeddings(conn, es.model):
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
                    "elapsed_s": time.time() - t0,
                    "collisions_resolved": 0,
                    "model_id": model_id,
                    "n_embeddings_written": 0,
                }
            mem_has_tenant = _table_has_column(conn, "memories", "tenant_id")
            mem_has_tags = contextual_enabled and _table_has_column(conn, "memories", "tags")
            mem_has_source = contextual_enabled and _table_has_column(conn, "memories", "source_file")
            tenant_expr = "COALESCE(tenant_id, 'default')" if mem_has_tenant else "'default'"
            tags_expr = "tags" if mem_has_tags else "NULL"
            source_expr = "source_file" if mem_has_source else "NULL"
            memory_rows = conn.execute(
                f"SELECT id, content, {tenant_expr}, {tags_expr}, {source_expr} "
                "FROM memories WHERE deleted_at IS NULL"
            ).fetchall()
            has_emb_rev_col = _table_has_column(conn, "memory_embeddings", "model_revision")
            cached = _load_cached_embeddings(conn)
        finally:
            safe_close_db(conn)

        n = len(memory_rows)
        if n == 0:
            elapsed = time.time() - t0
            print("  No memories in DB. Nothing to index.")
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

        # Build a single (n, dim) float32 array. Cache hits must match
        # content_hash, dim (byte length and stored dim), and model_revision
        # (rejecting mock revisions when not allow_mock). Misses are freshly
        # encoded in one batch and written back so memory_embeddings converges
        # with memory_vec_idx.
        vec_array = np.empty((n, dim), dtype=np.float32)
        to_encode_texts: list[str] = []
        to_encode_indices: list[int] = []
        n_cache_hits = 0
        n_cache_misses = 0
        for i, (mid, content, _tenant_id, tags_json, source_file) in enumerate(memory_rows):
            if contextual_enabled:
                tags = _es_mod._parse_tags(tags_json) if tags_json else []
                category = mid.split("/")[0] if "/" in mid else ""
                text = _es_mod._embed_text_with_context(
                    content, category, tags, source_file or ""
                )
            else:
                text = _cache_text(content)
            chash = _content_hash(text)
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
                    try:
                        vec = np.frombuffer(cached_blob, dtype=np.float32)
                        if vec.size == dim:
                            vec_array[i] = vec
                            n_cache_hits += 1
                            continue
                    except Exception as e:
                        logger.warning("rebuild_vec_index failed: %s", e)
            to_encode_texts.append(text)
            to_encode_indices.append(i)
            n_cache_misses += 1

        fresh_vecs: list[np.ndarray] = []
        if to_encode_texts:
            fresh = es.model.encode(to_encode_texts)
            for j, idx in enumerate(to_encode_indices):
                vec = np.asarray(fresh[j], dtype=np.float32)
                vec_array[idx] = vec
                fresh_vecs.append(vec)

        # Build the usearch Index. usearch accepts the (n, dim) float32
        # array and casts to the index's f16 dtype internally.
        index = USearchIndex(
            ndim=dim,
            metric=VEC_INDEX_METRIC,
            dtype=VEC_INDEX_DTYPE,
            connectivity=VEC_INDEX_CONNECTIVITY,
            expansion_add=VEC_INDEX_EXPANSION_ADD,
            expansion_search=VEC_INDEX_EXPANSION_SEARCH,
        )

        # Stable uint64 keys; resolve any md5 collisions deterministically
        # by bumping the colliding key by 1 (mod 2^63 so it stays in
        # SQLite's signed int64 range).
        used_keys: set[int] = set()
        key_to_id: list[tuple[int, str, str]] = []
        keys_list: list[int] = []
        collisions_resolved = 0
        for mid, _content, tenant_id, _tags, _source in memory_rows:
            key = _md5_to_uint64(mid)
            while key in used_keys:
                key = (key + 1) % (1 << 63)
                if key < 0:
                    key = 0
                collisions_resolved += 1
            used_keys.add(key)
            keys_list.append(key)
            key_to_id.append((key, mid, tenant_id))

        # Batch C++ add (P-017) — far faster than per-vector Python loop.
        if keys_list:
            keys_arr = np.asarray(keys_list, dtype=np.uint64)
            index.add(keys_arr, vec_array, threads=_resolve_usearch_add_threads())

        # Serialize for storage. usearch Index.save() with no arg
        # returns the serialized bytes.
        serialized = index.save() or b""
        serialized_len = len(serialized)
        elapsed = time.time() - t0
        print(
            f"  Built index: {n} vectors, dim={dim}, "
            f"dtype={VEC_INDEX_DTYPE}, serialized={serialized_len} bytes, "
            f"cache_hits={n_cache_hits}, cache_misses={n_cache_misses}, "
            f"elapsed={elapsed:.2f}s"
        )

        # Persist: DELETE old vec keys/idx, INSERT new, and write back
        # refreshed memory_embeddings rows for cache/dim/revision misses
        # inside one atomic transaction. Valid cached fp32 vectors stay
        # untouched. Mock-model writes respect _can_write_model_embeddings.
        n_embeddings_written = 0
        conn = _open_db_for_rebuild(db_path)
        try:
            _ensure_schema(conn)
            if model_is_mock and allow_mock and not _can_write_model_embeddings(conn, es.model):
                logger.warning(
                    "Refusing rebuild_vec_index commit: DB forbids mock model writes"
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
                    "elapsed_s": time.time() - t0,
                    "collisions_resolved": 0,
                    "model_id": model_id,
                    "n_embeddings_written": 0,
                }
            vec_keys_has_tenant = _table_has_column(conn, "memory_vec_keys", "tenant_id")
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
                bool(fresh_vecs)
                and emb_table_exists
                and {"memory_id", "content_hash", "embedding"}.issubset(emb_cols)
                and (
                    not model_is_mock
                    or (allow_mock and _can_write_model_embeddings(conn, es.model))
                )
            )
            now = time.time()
            with conn:
                if can_write_embeddings:
                    refresh_ids = [(memory_rows[idx][0],) for idx in to_encode_indices]
                    conn.executemany(
                        "DELETE FROM memory_embeddings WHERE memory_id = ?",
                        refresh_ids,
                    )
                    emb_rows = []
                    for j, (idx, vec) in enumerate(zip(to_encode_indices, fresh_vecs)):
                        values = {
                            "memory_id": memory_rows[idx][0],
                            "content_hash": _content_hash(to_encode_texts[j]),
                            "embedding": vec.tobytes(),
                            "model_revision": model_rev,
                            "dim": int(vec.size),
                            "updated_at": now,
                            "tenant_id": memory_rows[idx][2],
                        }
                        emb_rows.append(tuple(values[c] for c in emb_cols))
                    col_sql = ", ".join(emb_cols)
                    ph_sql = ", ".join("?" for _ in emb_cols)
                    conn.executemany(
                        f"INSERT OR REPLACE INTO memory_embeddings ({col_sql}) "
                        f"VALUES ({ph_sql})",
                        emb_rows,
                    )
                    n_embeddings_written = len(emb_rows)

                conn.execute("DELETE FROM memory_vec_keys")
                conn.execute("DELETE FROM memory_vec_idx")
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
                        time.time(),
                        serialized,
                        len(key_to_id),
                        model_id,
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
        finally:
            safe_close_db(conn)

        return {
            "n_memories": n,
            "n_indexed": n,
            "n_skipped": 0,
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
    raw = hashlib.md5(f"{parent_id}\x00{chunk_idx}".encode("utf-8")).digest()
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
    """Rebuild the chunk-level usearch HNSW vector index in-place.

    Prunes orphan memory_chunk_embeddings / memory_chunk_vec_keys rows,
    validates cached chunk embeddings against content_hash, dim, and
    model_revision, re-encodes and writes back misses, builds a separate
    usearch index, and persists it to memory_chunk_vec_idx +
    memory_chunk_vec_keys (preserving tenant_id when present).
    """
    db_path = Path(db_path).resolve()
    if not db_path.exists():
        raise FileNotFoundError(f"DB not found: {db_path}")

    probe = sqlite3.connect(str(db_path), timeout=5.0)
    try:
        tables = {r[0] for r in probe.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    finally:
        probe.close()
    if "memory_chunks" not in tables:
        raise RuntimeError("The memory_chunks table is missing. Run rebuild_index.py first.")
    if "memory_chunk_embeddings" not in tables:
        raise RuntimeError("memory_chunk_embeddings table missing. Run migration 024 first.")

    lock_path = db_path.parent / ".vec_rebuild.lock"
    lock_file = _try_acquire_lock(lock_path, force=force)

    try:
        t0 = time.time()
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

        n_orphan_vec_keys_pruned = 0
        n_orphan_embeddings_pruned = 0
        conn = _open_db_for_rebuild(db_path)
        try:
            _ensure_schema(conn)
            if model_is_mock and allow_mock and not _can_write_model_embeddings(conn, es.model):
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
                    "elapsed_s": time.time() - t0,
                    "collisions_resolved": 0,
                    "model_id": model_id,
                    "n_orphan_vec_keys_pruned": 0,
                    "n_orphan_embeddings_pruned": 0,
                    "n_embeddings_written": 0,
                }
            # Prune orphans (FK order: vec keys before chunk embeddings)
            # before loading cached vectors or rebuilding.
            with conn:
                if _table_exists(conn, "memory_chunk_vec_keys"):
                    cur = conn.execute(
                        "DELETE FROM memory_chunk_vec_keys "
                        "WHERE chunk_id NOT IN (SELECT id FROM memory_chunks)"
                    )
                    n_orphan_vec_keys_pruned = int(cur.rowcount or 0)
                if _table_exists(conn, "memory_chunk_embeddings"):
                    cur = conn.execute(
                        "DELETE FROM memory_chunk_embeddings "
                        "WHERE chunk_id NOT IN (SELECT id FROM memory_chunks)"
                    )
                    n_orphan_embeddings_pruned = int(cur.rowcount or 0)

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
                chunk_rows = conn.execute(
                    f"SELECT c.id, c.parent_id, c.content, {tenant_expr} "
                    "FROM memory_chunks c "
                    "JOIN memories m ON m.id = c.parent_id "
                    f"{mem_where}"
                    "ORDER BY c.parent_id, c.chunk_idx"
                ).fetchall()
            elif chunk_has_tenant:
                chunk_rows = conn.execute(
                    "SELECT id, parent_id, content, COALESCE(tenant_id, 'default') "
                    "FROM memory_chunks ORDER BY parent_id, chunk_idx"
                ).fetchall()
            else:
                chunk_rows = [
                    (cid, pid, content, "default")
                    for cid, pid, content in conn.execute(
                        "SELECT id, parent_id, content FROM memory_chunks ORDER BY parent_id, chunk_idx"
                    ).fetchall()
                ]
            has_cemb_rev_col = _table_has_column(
                conn, "memory_chunk_embeddings", "model_revision"
            )
            cached = _load_chunk_cached_embeddings(conn)
        finally:
            safe_close_db(conn)

        n = len(chunk_rows)
        if n == 0:
            elapsed = time.time() - t0
            print("  No chunks in DB. Nothing to index.")
            return {
                "n_chunks": 0, "n_indexed": 0, "n_skipped": 0,
                "dim": dim, "quantization": CHUNK_VEC_INDEX_DTYPE,
                "metric": CHUNK_VEC_INDEX_METRIC, "serialized_bytes": 0,
                "elapsed_s": elapsed, "collisions_resolved": 0,
                "n_orphan_vec_keys_pruned": n_orphan_vec_keys_pruned,
                "n_orphan_embeddings_pruned": n_orphan_embeddings_pruned,
                "n_embeddings_written": 0,
            }

        vec_array = np.empty((n, dim), dtype=np.float32)
        to_encode_texts: list[str] = []
        to_encode_indices: list[int] = []
        n_cache_hits = 0
        n_cache_misses = 0
        for i, (chunk_id, _parent_id, content, _tenant_id) in enumerate(chunk_rows):
            text = _chunk_cache_text(content)
            chash = _chunk_content_hash(text)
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
                    try:
                        vec = np.frombuffer(cached_blob, dtype=np.float32)
                        if vec.size == dim:
                            vec_array[i] = vec
                            n_cache_hits += 1
                            continue
                    except Exception as e:
                        logger.warning("rebuild_chunk_vec_index failed: %s", e)
            to_encode_texts.append(text)
            to_encode_indices.append(i)
            n_cache_misses += 1

        fresh_vecs: list[np.ndarray] = []
        if to_encode_texts:
            fresh = es.model.encode(to_encode_texts)
            for j, idx in enumerate(to_encode_indices):
                vec = np.asarray(fresh[j], dtype=np.float32)
                vec_array[idx] = vec
                fresh_vecs.append(vec)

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
        for chunk_id, parent_id, _content, tenant_id in chunk_rows:
            key = _md5_chunk_key(parent_id, chunk_id)
            while key in used_keys:
                key = (key + 1) % (1 << 63)
                if key < 0:
                    key = 0
                collisions_resolved += 1
            used_keys.add(key)
            chunk_keys_list.append(key)
            key_to_chunk.append((key, chunk_id, parent_id, tenant_id))

        if chunk_keys_list:
            index.add(
                np.asarray(chunk_keys_list, dtype=np.uint64),
                vec_array,
                threads=_resolve_usearch_add_threads(),
            )

        serialized = index.save() or b""
        serialized_len = len(serialized)
        elapsed = time.time() - t0
        print(
            f"  Built chunk index: {n} vectors, dim={dim}, "
            f"dtype={CHUNK_VEC_INDEX_DTYPE}, serialized={serialized_len} bytes, "
            f"cache_hits={n_cache_hits}, cache_misses={n_cache_misses}, "
            f"orphans_pruned={n_orphan_embeddings_pruned}, elapsed={elapsed:.2f}s"
        )

        # Persist embedding writeback, vec keys, and index blob atomically
        # in a single transaction (deleting vec keys first to respect FK
        # ON DELETE CASCADE from memory_chunk_embeddings to memory_chunk_vec_keys).
        n_embeddings_written = 0
        conn = _open_db_for_rebuild(db_path)
        try:
            _ensure_schema(conn)
            if model_is_mock and allow_mock and not _can_write_model_embeddings(conn, es.model):
                logger.warning(
                    "Refusing rebuild_chunk_vec_index commit: DB forbids mock model writes"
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
                    "elapsed_s": time.time() - t0,
                    "collisions_resolved": 0,
                    "model_id": model_id,
                    "n_orphan_vec_keys_pruned": n_orphan_vec_keys_pruned,
                    "n_orphan_embeddings_pruned": n_orphan_embeddings_pruned,
                    "n_embeddings_written": 0,
                }
            chunk_vec_keys_has_tenant = _table_has_column(
                conn, "memory_chunk_vec_keys", "tenant_id"
            )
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
                bool(fresh_vecs)
                and cemb_table_exists
                and {"chunk_id", "parent_id", "content_hash", "embedding"}.issubset(cemb_cols)
            )
            emb_rows_to_write = []
            if can_write_embeddings:
                now = time.time()
                for j, (idx, vec) in enumerate(zip(to_encode_indices, fresh_vecs)):
                    values = {
                        "chunk_id": chunk_rows[idx][0],
                        "parent_id": chunk_rows[idx][1],
                        "content_hash": _chunk_content_hash(to_encode_texts[j]),
                        "embedding": vec.tobytes(),
                        "model_revision": model_rev,
                        "dim": int(vec.size),
                        "updated_at": now,
                        "tenant_id": chunk_rows[idx][3],
                    }
                    emb_rows_to_write.append(tuple(values[c] for c in cemb_cols))
                col_sql = ", ".join(cemb_cols)
                ph_sql = ", ".join("?" for _ in cemb_cols)

            with conn:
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
                        CHUNK_VEC_INDEX_EXPANSION_SEARCH, time.time(), serialized, len(key_to_chunk),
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
        finally:
            safe_close_db(conn)

        return {
            "n_chunks": n,
            "n_indexed": n,
            "n_skipped": 0,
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
            lock_file.close()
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
            "Clean up a stale .vec_rebuild.lock if the holder process "
            "is dead. Does NOT bypass a lock held by a live process."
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
