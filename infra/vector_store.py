"""Vector store abstraction for the agentic-memory system.

This module provides a single ``VectorStore`` interface that abstracts
the underlying ANN library (usearch, faiss, hnswlib, etc.). The default
implementation uses usearch; tests can swap in ``NumpyVectorStore`` for
in-memory operation.

Why an abstraction (Phase 5.1):
  * usearch is fast but has heavy native deps. Tests / CI environments
    sometimes can't install it. The abstraction lets us run with a
    pure-Python fallback without changing call sites.
  * Future: we may want to swap usearch for faiss, milvus, or qdrant
    for distributed deployment. The interface is the contract.
  * The vec index code in embedding_search.py and rebuild_vec_index.py
    currently imports ``usearch.index.Index`` directly. This module
    centralizes that import behind a stable API.

Interface (the minimum a VectorStore must support):
  * ``add(key, vector)`` — insert or update a vector
  * ``remove(key)`` — delete a vector
  * ``search(query_vector, k)`` — return top-k (key, distance) pairs
  * ``save(blob)`` / ``load(blob)`` — serialize / deserialize the index
  * ``__len__()`` — number of indexed vectors
  * ``ndim`` / ``metric`` — properties
"""

from __future__ import annotations

import logging
logger = logging.getLogger(__name__)

import hashlib
import math
import os
import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

DEFAULT_USEARCH_DTYPE = "f16"
_SIDECAR_DIR_NAME = ".usearch_cache"
_SIDECAR_SAFE_PREFIX_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_SIDECAR_HEX_RE = re.compile(r"^[0-9a-f]{8,64}$")


def _resolve_usearch_add_threads() -> int:
    """Resolve bounded C++ thread count for usearch batch Index.add calls."""
    raw = os.environ.get("MEMORY_USEARCH_THREADS", "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            logger.warning("Invalid MEMORY_USEARCH_THREADS=%r; using default", raw)
    if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("SUITE_WORKERS"):
        return 1
    return min(4, max(1, (os.cpu_count() or 4) // 3))


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SearchHit:
    """A single search result: the persisted key, the distance to the
    query, and the rank (0 = best).
    """

    key: int
    distance: float
    rank: int


@runtime_checkable
class VectorStore(Protocol):
    """Protocol every vector store must satisfy.

    Concrete implementations: USearchVectorStore, NumpyVectorStore.
    """

    ndim: int
    metric: str

    def __len__(self) -> int: ...
    def add(self, key: int, vector: list[float] | object) -> None: ...
    def remove(self, key: int) -> None: ...
    def search(self, query_vector: list[float] | object, k: int) -> list[SearchHit]: ...
    def save(self) -> bytes: ...
    @classmethod
    def load(cls, blob: bytes, ndim: int, metric: str) -> "VectorStore": ...


# ---------------------------------------------------------------------------
# Pure-Python fallback (NumpyVectorStore)
# ---------------------------------------------------------------------------


class NumpyVectorStore:
    """Brute-force cosine-similarity search backed by numpy.

    Use this for:
      * Tests where pulling in usearch's native deps is too heavy
      * Small corpora (≤ 10K vectors) where brute force is fast enough
      * CI environments where usearch's manylinux wheels are unavailable

    Public API matches the VectorStore protocol.
    """

    def __init__(self, ndim: int, metric: str = "cos") -> None:
        if metric not in ("cos", "l2sq", "ip"):
            raise ValueError(f"unsupported metric: {metric!r}")
        self.ndim = ndim
        self.metric = metric
        self._keys: list[int] = []
        self._vectors: list[list[float]] = []

    def __len__(self) -> int:
        return len(self._keys)

    def add(self, key: int, vector) -> None:
        vec_list = _to_list(vector, self.ndim)
        # If key already exists, update in place; else append.
        try:
            idx = self._keys.index(key)
            self._vectors[idx] = vec_list
        except ValueError:
            self._keys.append(key)
            self._vectors.append(vec_list)

    def remove(self, key: int) -> None:
        try:
            idx = self._keys.index(key)
            self._keys.pop(idx)
            self._vectors.pop(idx)
        except ValueError:
            # Silent: same contract as usearch (no error on missing key).
            pass

    def search(self, query_vector, k: int) -> list[SearchHit]:
        if k <= 0 or not self._keys:
            return []
        q = _to_list(query_vector, self.ndim)
        scores: list[tuple[float, int]] = []
        for key, vec in zip(self._keys, self._vectors):
            if self.metric == "cos":
                d = _cosine_distance(q, vec)
            elif self.metric == "l2sq":
                d = _l2sq_distance(q, vec)
            else:  # "ip" — inner product; smaller is "more similar" via -ip
                d = -_inner_product(q, vec)
            scores.append((d, key))
        scores.sort()
        return [
            SearchHit(key=key, distance=d, rank=i)
            for i, (d, key) in enumerate(scores[:k])
        ]

    def save(self) -> bytes:
        import json

        return json.dumps({"keys": self._keys, "vectors": self._vectors}).encode()

    @classmethod
    def load(cls, blob: bytes, ndim: int, metric: str) -> "NumpyVectorStore":
        import json

        data = json.loads(blob.decode())
        store = cls(ndim=ndim, metric=metric)
        store._keys = list(data["keys"])
        store._vectors = list(data["vectors"])
        return store


# ---------------------------------------------------------------------------
# usearch implementation (the default for production)
# ---------------------------------------------------------------------------


def _scalar_kind_to_dtype_str(kind: Any) -> str:
    """Normalize a usearch ``ScalarKind`` enum (or string) to a canonical dtype string."""
    if kind is None:
        return DEFAULT_USEARCH_DTYPE
    if isinstance(kind, str):
        return kind.lower()
    name = getattr(kind, "name", None)
    if isinstance(name, str) and name:
        return name.lower()
    return str(kind).lower()


class USearchVectorStore:
    """usearch-backed vector store (the default).

    Wraps the usearch index. Public API matches the VectorStore
    protocol. Falls back to a no-op ``add`` if usearch isn't installed
    so tests can run without the native dep, but ``search`` will raise
    a clear error in that case.
    """

    def __init__(self, ndim: int, metric: str = "cos", dtype: str = DEFAULT_USEARCH_DTYPE) -> None:
        if metric not in ("cos", "l2sq", "ip"):
            raise ValueError(f"unsupported metric: {metric!r}")
        self.ndim = ndim
        self.metric = metric
        self.dtype = dtype
        if dtype == DEFAULT_USEARCH_DTYPE:
            self._idx = _build_usearch_index(ndim, metric)
        else:
            self._idx = _build_usearch_index(ndim, metric, dtype)

    def _sync_dtype_from_idx(self) -> None:
        if self._idx is not None and hasattr(self._idx, "dtype"):
            self.dtype = _scalar_kind_to_dtype_str(self._idx.dtype)  # type: ignore[union-attr]

    def __len__(self) -> int:
        if self._idx is None:
            raise RuntimeError("Vector store not initialized (usearch not installed)")
        return int(self._idx.size)  # type: ignore[union-attr]

    def add(self, key: int, vector) -> None:
        if self._idx is None:
            return  # no-op when usearch unavailable
        self._idx.add(key, _to_float32_array(vector, self.ndim), threads=1)  # type: ignore[union-attr,arg-type]

    def remove(self, key: int) -> None:
        if self._idx is None:
            return
        try:
            self._idx.remove(key)  # type: ignore[union-attr]
        except Exception as e:
            logger.warning("remove failed: %s", e)
            logger.debug("usearch remove key=%s: %s", key, e)

    def search(self, query_vector, k: int) -> list[SearchHit]:
        if self._idx is None:
            raise RuntimeError(
                "usearch not installed; install with `pip install usearch` "
                "or use NumpyVectorStore for tests"
            )
        if k <= 0 or len(self) == 0:
            return []
        matches = self._idx.search(  # pyright: ignore[reportArgumentType]
            _to_float32_array(query_vector, self.ndim), k, threads=1
        )  # type: ignore[union-attr,arg-type]
        keys = [int(k) for k in matches.keys.tolist()]
        dists = [float(d) for d in matches.distances.tolist()]
        return [
            SearchHit(key=k, distance=d, rank=i)
            for i, (k, d) in enumerate(zip(keys, dists))
        ]

    def save(self) -> bytes:
        if self._idx is None:
            raise RuntimeError("usearch not installed")
        data = self._idx.save()  # type: ignore[union-attr]
        return bytes(data) if data is not None else b""

    def save_to_file(self, path: str | Path) -> Path:
        """Atomically persist the index to ``path`` via temp file + rename."""
        target = Path(path)
        return atomic_write_sidecar(target, self.save(), skip_if_exists_same_size=False)

    @classmethod
    def load(
        cls,
        blob: bytes,
        ndim: int,
        metric: str,
        dtype: str = DEFAULT_USEARCH_DTYPE,
    ) -> "USearchVectorStore":
        store = cls(ndim=ndim, metric=metric, dtype=dtype)
        if store._idx is None:
            raise RuntimeError("usearch not installed")
        store._idx.load(blob)  # type: ignore[union-attr]
        store._sync_dtype_from_idx()
        return store

    @classmethod
    def view(
        cls,
        path: str | Path,
        ndim: int,
        metric: str = "cos",
        dtype: str = DEFAULT_USEARCH_DTYPE,
    ) -> "USearchVectorStore":
        """Open a persisted usearch index via zero-copy mmap ``Index.view``."""
        store = cls(ndim=ndim, metric=metric, dtype=dtype)
        if store._idx is None:
            raise RuntimeError("usearch not installed")
        store._idx.view(str(path))  # type: ignore[union-attr]
        store._sync_dtype_from_idx()
        return store


def _usearch_mmap_enabled() -> bool:
    """Return True when mmap ``usearch.Index.view()`` sidecars are enabled."""
    raw = os.environ.get("MEMORY_USEARCH_MMAP", "1").strip().lower()
    return raw not in ("0", "false", "no", "off", "")


def _sidecar_dir_for_db(db_path: str | Path | None) -> Path | None:
    """Return a safe sidecar cache directory scoped next to ``db_path``.

    Returns None for in-memory DBs or empty/URI paths so we never pollute
    the working directory or git root.
    """
    override = os.environ.get("MEMORY_USEARCH_CACHE_DIR", "").strip()
    if override:
        try:
            return Path(override).expanduser().resolve()
        except Exception:
            return None
    if not db_path:
        return None
    raw = str(db_path).strip()
    if not raw or raw == ":memory:" or raw.startswith("file::memory:") or raw.startswith("file:"):
        return None
    try:
        resolved = Path(raw).expanduser().resolve()
    except Exception:
        return None
    return resolved.parent / _SIDECAR_DIR_NAME


def _sidecar_path(sidecar_dir: Path, prefix: str, content_hash: str) -> Path:
    """Build a traversal-safe immutable sidecar path inside ``sidecar_dir``."""
    safe_prefix = _SIDECAR_SAFE_PREFIX_RE.sub("", prefix or "vec") or "vec"
    safe_hash = content_hash.lower().strip()
    if not _SIDECAR_HEX_RE.match(safe_hash):
        raise ValueError(f"invalid sidecar content hash: {content_hash!r}")
    root = sidecar_dir.resolve()
    candidate = (root / f"{safe_prefix}-{safe_hash}.usearch").resolve()
    if candidate.parent != root:
        raise ValueError(f"sidecar path escapes cache dir: {candidate}")
    return candidate


def _prune_old_sidecars(sidecar_dir: Path, prefix: str, keep: Path) -> None:
    """Best-effort retention cap on immutable sidecars and stale temp files."""
    try:
        max_keep = max(1, int(os.environ.get("MEMORY_USEARCH_SIDECAR_MAX", "4")))
    except ValueError:
        max_keep = 4
    safe_prefix = _SIDECAR_SAFE_PREFIX_RE.sub("", prefix or "vec") or "vec"
    try:
        now = time.time()
        candidates: list[tuple[float, Path]] = []
        for entry in sidecar_dir.iterdir():
            if not entry.is_file():
                continue
            name = entry.name
            if name.startswith(".tmp-") and name.endswith(".usearch"):
                try:
                    if (now - entry.stat().st_mtime) > 3600.0:
                        entry.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            if name.startswith(f"{safe_prefix}-") and name.endswith(".usearch"):
                if entry.resolve() == keep.resolve():
                    continue
                try:
                    candidates.append((entry.stat().st_mtime, entry))
                except OSError:
                    pass
        candidates.sort(key=lambda item: item[0], reverse=True)
        for _mtime, old_path in candidates[max(0, max_keep - 1) :]:
            try:
                old_path.unlink(missing_ok=True)
            except OSError:
                pass
    except OSError:
        pass


def atomic_write_sidecar(
    sidecar_path: Path,
    blob: bytes,
    *,
    skip_if_exists_same_size: bool = False,
) -> Path:
    """Atomically write ``blob`` to ``sidecar_path`` via temp file + rename.

    Only pass ``skip_if_exists_same_size=True`` for immutable content-addressed
    paths (e.g. SHA-256 filenames). On such cache hits, ``mtime`` is refreshed
    so LRU sidecar eviction keeps hot files.
    """
    sidecar_path.parent.mkdir(parents=True, exist_ok=True)
    if skip_if_exists_same_size:
        try:
            if sidecar_path.exists() and sidecar_path.stat().st_size == len(blob):
                try:
                    os.utime(sidecar_path, None)
                except OSError:
                    pass
                return sidecar_path
        except OSError:
            pass
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(sidecar_path.parent),
            prefix=".tmp-",
            suffix=".usearch",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            tmp.write(blob)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, sidecar_path)
        tmp_path = None
        return sidecar_path
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def load_usearch_index_with_mmap(
    blob: bytes,
    ndim: int,
    metric: str,
    dtype: str | None = None,
    connectivity: int | None = None,
    expansion_add: int | None = None,
    expansion_search: int | None = None,
    sidecar_dir: Path | None = None,
    prefix: str = "vec",
    db_path: str | Path | None = None,
):
    """Load a usearch index via immutable content-addressed mmap sidecar when possible.

    Falls back transparently to in-memory ``idx.load(blob)`` if mmap is disabled,
    the sidecar directory is unavailable/unwritable, or ``view()`` fails/corrupts.
    """
    from usearch.index import Index as USearchIndex

    effective_dtype = dtype or DEFAULT_USEARCH_DTYPE
    kwargs: dict[str, object] = {
        "ndim": ndim,
        "metric": metric,
        "dtype": effective_dtype,
    }
    if connectivity is not None:
        kwargs["connectivity"] = connectivity
    if expansion_add is not None:
        kwargs["expansion_add"] = expansion_add
    if expansion_search is not None:
        kwargs["expansion_search"] = expansion_search

    effective_prefix = prefix
    if db_path:
        try:
            db_key = str(Path(db_path).expanduser().resolve())
            db_tag = hashlib.sha256(db_key.encode("utf-8")).hexdigest()[:8]
            effective_prefix = f"{prefix}-{db_tag}"
        except Exception:
            pass

    if _usearch_mmap_enabled() and sidecar_dir is not None and blob:
        digest = hashlib.sha256(blob).hexdigest()[:24]
        try:
            target = _sidecar_path(sidecar_dir, effective_prefix, digest)
            atomic_write_sidecar(target, blob, skip_if_exists_same_size=True)
            idx = USearchIndex(**kwargs)  # type: ignore[arg-type]
            idx.view(str(target))
            if int(idx.ndim) != int(ndim):
                raise ValueError(f"mmap index ndim mismatch: {idx.ndim} != {ndim}")
            _prune_old_sidecars(sidecar_dir, effective_prefix, keep=target)
            return idx
        except Exception as exc:
            logger.warning("usearch mmap view failed (%s); falling back to in-memory load", exc)
            try:
                target = _sidecar_path(sidecar_dir, effective_prefix, digest)
                target.unlink(missing_ok=True)
            except Exception:
                pass

    idx = USearchIndex(**kwargs)  # type: ignore[arg-type]
    idx.load(blob)
    return idx


def _build_usearch_index(ndim: int, metric: str, dtype: str = DEFAULT_USEARCH_DTYPE):
    """Build a usearch index, or return None if usearch isn't installed.

    Returning None lets the wrapper class no-op on add/remove and
    raise a clear error on search — useful in test environments
    where usearch is unavailable.
    """
    try:
        from usearch.index import Index
    except ImportError:
        logger.warning(
            "usearch not installed; USearchVectorStore will be a no-op. "
            "Install with `pip install usearch` for production use."
        )
        return None
    return Index(ndim=ndim, metric=metric, dtype=dtype)


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------


def get_vector_store(
    backend: str = "usearch",
    ndim: int = 256,
    metric: str = "cos",
    dtype: str | None = None,
) -> VectorStore:
    """Factory for vector stores.

    Args:
        backend: ``"usearch"`` (production), ``"numpy"`` (fallback / tests).
        ndim: Embedding dimension. 256 is the default for model2vec.
        metric: ``"cos"`` (cosine), ``"l2sq"`` (squared L2), or ``"ip"`` (inner product).
        dtype: Optional storage dtype for ``usearch`` (defaults to ``DEFAULT_USEARCH_DTYPE``).

    Returns:
        A VectorStore instance. Concrete type depends on backend.

    Raises:
        ValueError: if backend is unknown.
    """
    if backend == "usearch":
        return USearchVectorStore(
            ndim=ndim,
            metric=metric,
            dtype=dtype if dtype is not None else DEFAULT_USEARCH_DTYPE,
        )
    if backend == "numpy":
        return NumpyVectorStore(ndim=ndim, metric=metric)
    raise ValueError(
        f"unknown vector store backend: {backend!r}. "
        f"Valid: 'usearch' (default), 'numpy' (fallback)"
    )


def from_blob(
    backend: str,
    blob: bytes,
    ndim: int,
    metric: str = "cos",
    dtype: str | None = None,
) -> VectorStore:
    """Deserialize a vector store from a BLOB.

    Convenience wrapper around ``USearchVectorStore.load`` /
    ``NumpyVectorStore.load`` that picks the right class from
    ``backend``.
    """
    if backend == "usearch":
        return USearchVectorStore.load(
            blob,
            ndim=ndim,
            metric=metric,
            dtype=dtype if dtype is not None else DEFAULT_USEARCH_DTYPE,
        )
    if backend == "numpy":
        return NumpyVectorStore.load(blob, ndim=ndim, metric=metric)
    raise ValueError(f"unknown backend: {backend!r}")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _to_list(vector, ndim: int) -> list[float]:
    """Coerce a list, tuple, or numpy array to a flat list of floats.

    usearch wants a numpy ndarray; NumpyVectorStore uses plain Python
    lists to stay dependency-light.
    """
    if hasattr(vector, "tolist"):
        vector = vector.tolist()
    if len(vector) != ndim:
        raise ValueError(f"vector length {len(vector)} != ndim {ndim}")
    return [float(x) for x in vector]


def _to_float32_array(vector, ndim: int):
    """Coerce a vector to a 1-D float32 numpy array required by usearch 2.x."""
    import numpy as np

    vals = _to_list(vector, ndim)
    return np.asarray(vals, dtype=np.float32)


def _cosine_distance(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    if na == 0 or nb == 0:
        return 1.0
    sim = dot / (na * nb)
    # Clamp to [-1, 1] to absorb floating-point noise.
    sim = max(-1.0, min(1.0, sim))
    return 1.0 - sim


def _l2sq_distance(a: list[float], b: list[float]) -> float:
    return sum((x - y) ** 2 for x, y in zip(a, b))


def _inner_product(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


__all__ = [
    "DEFAULT_USEARCH_DTYPE",
    "VectorStore",
    "SearchHit",
    "NumpyVectorStore",
    "USearchVectorStore",
    "atomic_write_sidecar",
    "get_vector_store",
    "from_blob",
    "load_usearch_index_with_mmap",
]
