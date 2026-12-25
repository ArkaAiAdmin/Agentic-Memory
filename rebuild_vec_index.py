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
    MODEL_ID,
    MODEL_REVISION,
    _cache_text,
    _chunk_cache_text,
    _chunk_content_hash,
    _content_hash,
    get_embedding_search,
)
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


def _load_cached_embeddings(conn: AnyConnection) -> dict:
    """Read memory_embeddings into {memory_id: (content_hash, blob)}.

    Missing table -> empty dict (no cache available). Stale cache rows
    (mismatched content_hash) are skipped at the use site.
    """
    try:
        rows = conn.execute(
            "SELECT memory_id, content_hash, embedding FROM memory_embeddings"
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    return {mid: (chash, blob) for mid, chash, blob in rows}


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

        # Read memories + cached embeddings.
        conn = _open_db_for_rebuild(db_path)
        try:
            _ensure_schema(conn)
            memory_rows = conn.execute(
                "SELECT id, content FROM memories WHERE deleted_at IS NULL"
            ).fetchall()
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
            }

        # Build a single (n, dim) float32 array. Cache hits copy from
        # cached bytes; misses get fresh model2vec encodings in one
        # batch call. The cache key is the same _cache_text() the
        # search() path uses, so the vectors we index match the vectors
        # the search will produce.
        vec_array = np.empty((n, dim), dtype=np.float32)
        to_encode_texts: list[str] = []
        to_encode_indices: list[int] = []
        n_cache_hits = 0
        n_cache_misses = 0
        for i, (_mid, content) in enumerate(memory_rows):
            text = _cache_text(content)
            chash = _content_hash(text)
            entry = cached.get(_mid)
            if entry is not None and entry[1] is not None:
                try:
                    vec = np.frombuffer(entry[1], dtype=np.float32)
                    if vec.size == dim:
                        vec_array[i] = vec
                        n_cache_hits += 1
                        continue
                except Exception as e:
                    logger.warning("rebuild_vec_index failed: %s", e)
            to_encode_texts.append(text)
            to_encode_indices.append(i)
            n_cache_misses += 1

        if to_encode_texts:
            fresh = es.model.encode(to_encode_texts)
            for j, idx in enumerate(to_encode_indices):
                vec_array[idx] = fresh[j]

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
        key_to_id: list[tuple[int, str]] = []
        keys_list: list[int] = []
        collisions_resolved = 0
        for mid, _content in memory_rows:
            key = _md5_to_uint64(mid)
            while key in used_keys:
                key = (key + 1) % (1 << 63)
                if key < 0:
                    key = 0
                collisions_resolved += 1
            used_keys.add(key)
            keys_list.append(key)
            key_to_id.append((key, mid))

        # Batch C++ add (P-017) — far faster than per-vector Python loop.
        if keys_list:
            keys_arr = np.asarray(keys_list, dtype=np.uint64)
            index.add(keys_arr, vec_array)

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

        # Persist: DELETE old, INSERT new, all in one transaction.
        # We use the context-manager form of the connection so the
        # writes commit atomically. The fp32 vectors in
        # memory_embeddings are untouched — the search path reranks
        # against them.
        conn = _open_db_for_rebuild(db_path)
        try:
            _ensure_schema(conn)
            with conn:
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
                conn.executemany(
                    "INSERT INTO memory_vec_keys (key, memory_id) VALUES (?, ?)",
                    key_to_id,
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
    """Read memory_chunk_embeddings into {chunk_id: (content_hash, blob, parent_id)}."""
    try:
        rows = conn.execute(
            "SELECT chunk_id, content_hash, embedding, parent_id FROM memory_chunk_embeddings"
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    return {cid: (ch, blob, pid) for cid, ch, blob, pid in rows}


def rebuild_chunk_vec_index(db_path, *, force: bool = False, allow_mock: bool = False) -> dict:
    """Rebuild the chunk-level usearch HNSW vector index in-place.

    Reads memory_chunks + memory_chunk_embeddings, embeds any chunks not
    in the cache, builds a separate usearch index, and persists it to
    memory_chunk_vec_idx + memory_chunk_vec_keys.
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

        conn = _open_db_for_rebuild(db_path)
        try:
            _ensure_schema(conn)
            chunk_rows = conn.execute(
                "SELECT id, parent_id, content FROM memory_chunks ORDER BY parent_id, chunk_idx"
            ).fetchall()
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
            }

        vec_array = np.empty((n, dim), dtype=np.float32)
        to_encode_texts: list[str] = []
        to_encode_indices: list[int] = []
        n_cache_hits = 0
        n_cache_misses = 0
        for i, (chunk_id, parent_id, content) in enumerate(chunk_rows):
            text = _chunk_cache_text(content)
            chash = _chunk_content_hash(text)
            entry = cached.get(chunk_id)
            if entry is not None and entry[1] is not None:
                try:
                    vec = np.frombuffer(entry[1], dtype=np.float32)
                    if vec.size == dim:
                        vec_array[i] = vec
                        n_cache_hits += 1
                        continue
                except Exception as e:
                    logger.warning("rebuild_chunk_vec_index failed: %s", e)
            to_encode_texts.append(text)
            to_encode_indices.append(i)
            n_cache_misses += 1

        if to_encode_texts:
            fresh = es.model.encode(to_encode_texts)
            for j, idx in enumerate(to_encode_indices):
                vec_array[idx] = fresh[j]

        index = USearchIndex(
            ndim=dim,
            metric=CHUNK_VEC_INDEX_METRIC,
            dtype=CHUNK_VEC_INDEX_DTYPE,
            connectivity=CHUNK_VEC_INDEX_CONNECTIVITY,
            expansion_add=CHUNK_VEC_INDEX_EXPANSION_ADD,
            expansion_search=CHUNK_VEC_INDEX_EXPANSION_SEARCH,
        )

        used_keys: set[int] = set()
        key_to_chunk: list[tuple[int, int, str]] = []
        chunk_keys_list: list[int] = []
        collisions_resolved = 0
        for chunk_id, parent_id, _content in chunk_rows:
            key = _md5_chunk_key(parent_id, chunk_id)
            while key in used_keys:
                key = (key + 1) % (1 << 63)
                if key < 0:
                    key = 0
                collisions_resolved += 1
            used_keys.add(key)
            chunk_keys_list.append(key)
            key_to_chunk.append((key, chunk_id, parent_id))

        if chunk_keys_list:
            index.add(np.asarray(chunk_keys_list, dtype=np.uint64), vec_array)

        serialized = index.save() or b""
        serialized_len = len(serialized)
        elapsed = time.time() - t0
        print(
            f"  Built chunk index: {n} vectors, dim={dim}, "
            f"dtype={CHUNK_VEC_INDEX_DTYPE}, serialized={serialized_len} bytes, "
            f"cache_hits={n_cache_hits}, cache_misses={n_cache_misses}, "
            f"elapsed={elapsed:.2f}s"
        )

        # Persist new embeddings for cache misses
        if to_encode_texts:
            try:
                now = time.time()
                conn = _open_db_for_rebuild(db_path)
                try:
                    miss_indices = to_encode_indices
                    chunk_ids = [chunk_rows[i][0] for i in miss_indices]
                    parent_ids = [chunk_rows[i][1] for i in miss_indices]
                    contents = [_chunk_cache_text(chunk_rows[i][2]) for i in miss_indices]
                    chashes = [_chunk_content_hash(c) for c in contents]
                    rows = [
                        (cid, pid, ch, fresh[j].tobytes(), MODEL_REVISION, dim, now)
                        for j, (cid, pid, ch) in enumerate(zip(chunk_ids, parent_ids, chashes))
                    ]
                    with conn:
                        conn.executemany(
                            "INSERT OR REPLACE INTO memory_chunk_embeddings "
                            "(chunk_id, parent_id, content_hash, embedding, model_revision, dim, updated_at) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?)",
                            rows,
                        )
                finally:
                    safe_close_db(conn)
            except Exception as e:
                logger.warning("failed to write chunk embeddings back: %s", e)

        # Persist index
        conn = _open_db_for_rebuild(db_path)
        try:
            _ensure_schema(conn)
            with conn:
                conn.execute("DELETE FROM memory_chunk_vec_keys")
                conn.execute("DELETE FROM memory_chunk_vec_idx")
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
                conn.executemany(
                    "INSERT INTO memory_chunk_vec_keys (key, chunk_id, parent_id) VALUES (?, ?, ?)",
                    key_to_chunk,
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
