#!/usr/bin/env python3
"""Semantic search using model2vec embeddings.

Note: Requires model2vec + numpy installed in the agentic-memory venv.
Run with: ~/.config/agentic-memory/venv/bin/python embedding_search.py <query>
"""

from __future__ import annotations

import atexit
import gc
import hashlib
import heapq
import json
import logging
import math
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unicodedata
from collections import OrderedDict
from pathlib import Path
from typing import Any, Optional, cast

from infra.memory_config import install_root

# C1 fix: Set a default HuggingFace Hub download timeout so model loads
# don't block indefinitely when HF Hub is unreachable or slow.
os.environ.setdefault("HF_HUB_DOWNLOAD_TIMEOUT", "30")

import numpy as np

# Vector-search result cache. Same LRU+TTL pattern as knowledge_graph.
# 20 entries / 30s TTL balances hit rate with staleness: a freshly-
# inserted memory is reflected within 30s, and the cache can't grow
# unbounded under a long agentic loop.
import threading as _threading
import time as _time
from collections import OrderedDict as _OrderedDict

logger = logging.getLogger(__name__)

_VEC_CACHE_MAX = 20
_VEC_CACHE_TTL_S = 30.0
try:
    from config import get_config as _get_vec_cache_cfg

    _VEC_CACHE_MAX = int(getattr(_get_vec_cache_cfg(), "vec_cache_max", 20))
    _VEC_CACHE_TTL_S = float(getattr(_get_vec_cache_cfg(), "vec_cache_ttl_s", 30.0))
except Exception:
    logger.warning("Failed to read vec cache config")
    pass
_vec_cache: _OrderedDict[tuple, tuple[float, list[dict]]] = _OrderedDict()
_vec_cache_lock = _threading.Lock()


def _vec_cache_get(key: tuple) -> list[dict] | None:
    now = _time.monotonic()
    with _vec_cache_lock:
        entry = _vec_cache.get(key)
        if entry is None:
            return None
        ts, value = entry
        if _VEC_CACHE_TTL_S > 0 and (now - ts) > _VEC_CACHE_TTL_S:
            _vec_cache.pop(key, None)
            return None
        _vec_cache.move_to_end(key)
        return value


def _vec_cache_put(key: tuple, value) -> None:
    if _VEC_CACHE_TTL_S <= 0:
        return
    with _vec_cache_lock:
        _vec_cache[key] = (_time.monotonic(), value)
        _vec_cache.move_to_end(key)
        while len(_vec_cache) > _VEC_CACHE_MAX:
            _vec_cache.popitem(last=False)


def clear_vec_cache() -> None:
    """Clear the vector search cache. Useful for tests."""
    with _vec_cache_lock:
        _vec_cache.clear()
    clear_unindexed_check_cache()
    clear_full_scan_cache()


_FULL_SCAN_CACHE_MAX_ENTRIES = 4
_FULL_SCAN_CACHE_MAX_ROWS = 50_000
_FULL_SCAN_CACHE_MAX_BYTES = 256 * 1024 * 1024
_full_scan_cache_lock = _threading.Lock()
_full_scan_cache: _OrderedDict[
    tuple[str, int, str, bool, str, int],
    tuple[tuple, Any, tuple[str, ...], tuple[Any, ...], tuple[Any, ...], tuple[str, ...], int],
] = _OrderedDict()
_full_scan_cache_bytes = 0


def clear_full_scan_cache() -> None:
    """Clear the cached fp32 full-scan embedding matrices."""
    global _full_scan_cache_bytes
    with _full_scan_cache_lock:
        _full_scan_cache.clear()
        _full_scan_cache_bytes = 0


def _full_scan_cache_get(
    cache_key: tuple[str, int, str, bool, str, int],
    disk_sig: tuple,
) -> tuple[Any, tuple[str, ...], tuple[Any, ...], tuple[Any, ...], tuple[str, ...]] | None:
    global _full_scan_cache_bytes
    with _full_scan_cache_lock:
        entry = _full_scan_cache.get(cache_key)
        if entry is None:
            return None
        if entry[0] != disk_sig:
            _full_scan_cache.pop(cache_key, None)
            _full_scan_cache_bytes = max(0, _full_scan_cache_bytes - entry[6])
            return None
        _full_scan_cache.move_to_end(cache_key)
        return (entry[1], entry[2], entry[3], entry[4], entry[5])


def _full_scan_cache_put(
    cache_key: tuple[str, int, str, bool, str, int],
    disk_sig: tuple,
    mat: Any,
    ids: tuple[str, ...],
    sources: tuple[Any, ...],
    tags_raw: tuple[Any, ...],
    previews: tuple[str, ...],
) -> None:
    global _full_scan_cache_bytes
    nbytes = int(getattr(mat, "nbytes", 0))
    if nbytes <= 0 or nbytes > _FULL_SCAN_CACHE_MAX_BYTES:
        return
    entry = (disk_sig, mat, ids, sources, tags_raw, previews, nbytes)
    with _full_scan_cache_lock:
        old = _full_scan_cache.pop(cache_key, None)
        if old is not None:
            _full_scan_cache_bytes = max(0, _full_scan_cache_bytes - old[6])
        _full_scan_cache[cache_key] = entry
        _full_scan_cache_bytes += nbytes
        _full_scan_cache.move_to_end(cache_key)
        while _full_scan_cache and (
            len(_full_scan_cache) > _FULL_SCAN_CACHE_MAX_ENTRIES
            or _full_scan_cache_bytes > _FULL_SCAN_CACHE_MAX_BYTES
        ):
            _, evicted = _full_scan_cache.popitem(last=False)
            _full_scan_cache_bytes = max(0, _full_scan_cache_bytes - evicted[6])


_UNINDEXED_CHECK_CACHE_MAX = 64
_unindexed_check_lock = _threading.Lock()
_unindexed_check_cache: _OrderedDict[tuple, tuple[tuple, tuple, bool]] = _OrderedDict()


def clear_unindexed_check_cache() -> None:
    """Clear the cached unindexed-memories check state."""
    with _unindexed_check_lock:
        _unindexed_check_cache.clear()


def _db_inode_for_conn(db: Any, db_path: str | Path | None = None) -> int | None:
    target = str(db_path) if db_path else ""
    if not target:
        try:
            row = db.execute("PRAGMA database_list").fetchone()
            target = row[2] if row is not None and len(row) > 2 else ""
        except Exception:
            return None
    if not target or target == ":memory:":
        return None
    try:
        return os.stat(os.path.realpath(target)).st_ino
    except OSError:
        return None


def _has_unindexed_memories(
    db: Any,
    meta: dict,
    db_path: str | Path | None = None,
) -> bool:
    """Fast check for whether any active memory lacks a row in memory_vec_keys.

    Caches per DB keyed by ``(resolved_db, db_inode)`` and validated against
    the on-disk change signature captured before the read (plus index meta) so
    same-connection writes, cross-connection commits, rollbacks,
    ``ProxyConnection`` handles, reopened connections reusing ``id(conn)``,
    index rebuilds, and DB replacements all invalidate immediately while
    steady-state novel searches skip the 60k ``NOT EXISTS`` scan.
    """
    from infra.db_cache_guard import db_cache_guard_signature

    meta_sig = (meta.get("built_at"), meta.get("blob_len"), meta.get("n_vectors"))
    guard_before = db_cache_guard_signature(db, db_path)
    cache_key = None
    if guard_before is not None:
        resolved_db, disk_sig, _tc_before = guard_before
        cache_key = (resolved_db, disk_sig[0])
        with _unindexed_check_lock:
            entry = _unindexed_check_cache.get(cache_key)
            if entry is not None and entry[0] == disk_sig and entry[1] == meta_sig:
                _unindexed_check_cache.move_to_end(cache_key)
                return entry[2]
    try:
        row = db.execute(
            "SELECT 1 FROM memories m "
            "WHERE m.deleted_at IS NULL "
            "AND NOT EXISTS "
            "  (SELECT 1 FROM memory_vec_keys k WHERE k.memory_id = m.id) "
            "LIMIT 1"
        ).fetchone()
        has_unindexed = row is not None
    except sqlite3.OperationalError:
        return True
    if cache_key is not None and guard_before is not None:
        guard_after = db_cache_guard_signature(db, db_path)
        if (
            guard_after is not None
            and guard_after[1] == guard_before[1]
            and guard_after[2] == guard_before[2]
        ):
            with _unindexed_check_lock:
                _unindexed_check_cache[cache_key] = (guard_before[1], meta_sig, has_unindexed)
                _unindexed_check_cache.move_to_end(cache_key)
                while len(_unindexed_check_cache) > _UNINDEXED_CHECK_CACHE_MAX:
                    _unindexed_check_cache.popitem(last=False)
    return has_unindexed


def reset_embedding_search() -> None:
    """Drop the EmbeddingSearch singleton so the next get_embedding_search()
    call creates a fresh instance that re-reads env vars + config.

    Useful for tests that change MEMORY_EMBEDDING_* env vars mid-process
    and need the new settings picked up.
    """
    global _es_singleton
    _es_singleton = None
    clear_full_scan_cache()


__all__ = [
    "MOCK_MODEL_REVISION",
    "MODEL_ID",
    "MODEL_REVISION",
    "UNINDEXED_SAFETY_NET_LIMIT",
    "EmbeddingSearch",
    "get_embedding_search",
    "unload_idle_models",
]

# H3 fix: this venv check was producing stdout output on import, which
# corrupts the MCP-server's first response. Promote to a logger.warning
# so the message is still visible (when logs are configured) but does not
# pollute the agent's stdout.
venv_python = install_root() / "venv" / "bin" / "python"
if (
    sys.executable != str(venv_python)
    and not (
        Path(sys.executable).parents[1] / ".config" / "agentic-memory" / "venv"
    ).exists()
):
    import logging as _logging

    _logging.getLogger(__name__).warning(
        "For semantic search, run with the venv python: %s %s <query>",
        venv_python,
        __file__,
    )


# Pinned model identity.
# StaticModel.from_pretrained() does not accept a `revision` kwarg, so we
# resolve the pinned snapshot ourselves via huggingface_hub.snapshot_download
# and feed the resulting local path to from_pretrained. This guarantees the
# same weights across machines and reruns, so embedding scores are stable.
MODEL_ID = "BAAI/bge-base-en-v1.5"
MODEL_REVISION = "a5beb1e3e68b9ab74eb54cfd186867f64f240e1a"
MOCK_MODEL_REVISION = "mock-128d"
# To refresh the pin run:
#   ~/.config/agentic-memory/venv/bin/python -c "from huggingface_hub import HfApi; print(HfApi().model_info('BAAI/bge-base-en-v1.5').sha)"


# Cap on the unindexed-memory safety-net LEFT JOIN inside the indexed
# search path. The unindexed set is "memories added since the last
# rebuild_vec_index run"; on a healthy workflow that should be small
# (a few hundred). The cap keeps the SQL bounded at O(LIMIT) instead
# of O(N) so end-to-end search latency stays flat on 100K+ corpora.
# If a user has truly added more than this many memories without a
# rebuild, `rebuild_vec_index` is the right answer and runs in seconds.
UNINDEXED_SAFETY_NET_LIMIT = 1000
_SQL_IN_CHUNK_SIZE = 900
_DEFAULT_BULK_EMBED_CHUNK_SIZE = 512
_DEFAULT_INDEX_CACHE_MAX = 4
_DEFAULT_IDLE_UNLOAD_SECONDS = 600.0


_SCAN_CHUNK_SIZE = 2048


def _push_top_k(
    heap: list[tuple[float, int]],
    scores: Any,
    row_indices: Any,
    limit: int,
    np_mod: Any,
) -> None:
    """Merge finite scores into a bounded min-heap keeping top-`limit`.

    Stores ``(score, -row_idx)`` so eviction drops lowest score first and,
    on exact ties, drops the larger ``row_idx`` (preserving original row order).
    Non-finite scores (NaN/inf) are skipped cleanly so ordering never corrupts.
    """
    n = len(row_indices)
    if limit <= 0 or n == 0:
        return
    finite_mask = np_mod.isfinite(scores)
    all_finite = bool(finite_mask.all())
    if not all_finite:
        if not bool(finite_mask.any()):
            return
        neg_inf = (
            np_mod.float64(-np_mod.inf)
            if scores.dtype == np_mod.float64
            else np_mod.float32(-np_mod.inf)
        )
        scores = np_mod.where(finite_mask, scores, neg_inf)
    if n > limit:
        part = np_mod.argpartition(scores, -limit)
        kth_val = scores[part[-limit]]
        cand_pos = np_mod.flatnonzero(scores >= kth_val)
    else:
        cand_pos = range(n)
    for pos in cand_pos:
        if not all_finite and not bool(finite_mask[pos]):
            continue
        item = (float(scores[pos]), -row_indices[pos])
        if len(heap) < limit:
            heapq.heappush(heap, item)
        elif item > heap[0]:
            heapq.heapreplace(heap, item)


def _score_blob_chunk(
    np_mod: Any,
    blobs: list[bytes],
    row_indices: list[int],
    q_vec: Any,
    dim: int,
    *,
    normalize: bool = False,
    norm_q: float = 1.0,
    limit: int,
    heap: list[tuple[float, int]],
) -> None:
    """Score a contiguous chunk of float32 embedding blobs via BLAS matvec."""
    if not blobs or limit <= 0:
        return
    raw = b"".join(blobs)
    mat = np_mod.frombuffer(raw, dtype=np_mod.float32).reshape(len(blobs), dim)
    dots = mat @ q_vec
    if normalize:
        norms = np_mod.linalg.norm(mat, axis=1)
        min_norm = np_mod.float32(1e-8)
        denom = norm_q * np_mod.maximum(norms, min_norm)
        with np_mod.errstate(invalid="ignore", divide="ignore"):
            scores = dots / denom
    else:
        scores = dots
    _push_top_k(heap, scores, row_indices, limit, np_mod)


def _chunked(seq: list, size: int = _SQL_IN_CHUNK_SIZE):
    """Yield contiguous slices of ``seq`` with length at most ``size``."""
    step = max(1, size)
    for i in range(0, len(seq), step):
        yield seq[i : i + step]


def _resolve_bulk_embed_chunk_size() -> int:
    """Resolve bulk embedding rebuild chunk size (default 512) to bound peak RAM."""
    raw = os.environ.get("MEMORY_EMBED_REBUILD_CHUNK_SIZE", "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            logger.warning(
                "Invalid MEMORY_EMBED_REBUILD_CHUNK_SIZE=%r; using default %d",
                raw,
                _DEFAULT_BULK_EMBED_CHUNK_SIZE,
            )
    return _DEFAULT_BULK_EMBED_CHUNK_SIZE


def _resolve_index_cache_max(env_key: str, default: int = _DEFAULT_INDEX_CACHE_MAX) -> int:
    """Resolve LRU cap for cached usearch indexes."""
    raw = os.environ.get(env_key, "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            logger.warning("Invalid %s=%r; using default %d", env_key, raw, default)
    return max(1, default)


def _resolve_idle_unload_seconds() -> float:
    """Read idle model eviction TTL from env override or config.embedding.idle_unload_seconds."""
    for env_key in (
        "MEMORY_MODEL_IDLE_UNLOAD_SECONDS",
        "MEMORY_LLM_EXTRACTION_IDLE_UNLOAD_SECONDS",
    ):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            try:
                return float(raw)
            except ValueError:
                logger.warning("Invalid %s=%r; falling back to config", env_key, raw)
    try:
        from infra._lazy_imports import get_config

        cfg = get_config()
        emb_cfg = getattr(cfg, "embedding", None)
        if emb_cfg is not None and hasattr(emb_cfg, "idle_unload_seconds"):
            return float(emb_cfg.idle_unload_seconds)
        if hasattr(cfg, "embedding_idle_unload_seconds"):
            return float(cfg.embedding_idle_unload_seconds)
    except Exception:
        pass
    return _DEFAULT_IDLE_UNLOAD_SECONDS


def _release_accelerator_memory() -> None:
    """Best-effort GC + MPS/CUDA cache release without importing torch eagerly."""
    gc.collect()
    torch_mod = sys.modules.get("torch")
    if torch_mod is None:
        return
    try:
        mps = getattr(torch_mod, "mps", None)
        if mps is not None and hasattr(mps, "empty_cache"):
            backends = getattr(torch_mod, "backends", None)
            mps_backend = getattr(backends, "mps", None) if backends is not None else None
            if mps_backend is not None and getattr(mps_backend, "is_available", lambda: False)():
                mps.empty_cache()
    except Exception:
        pass
    try:
        cuda = getattr(torch_mod, "cuda", None)
        if cuda is not None and getattr(cuda, "is_available", lambda: False)():
            cuda.empty_cache()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Cache key helper
# ---------------------------------------------------------------------------


def _cache_text(content: str) -> str:
    """The exact 500-char NFKC-normalized text we embed + hash for cache keys.

    Centralized so the rebuild_index.py batch writer and the live search
    path can never drift apart: if either side changes the truncation or
    normalization, both will produce identical content_hashes, so the
    cache stays valid across rebuilds and live updates.
    """
    if not content:
        return ""
    return unicodedata.normalize("NFKC", content[:500])


def _content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _parse_tags(tags_json: str) -> list:
    """Parse a JSON tags string into a list. Returns [] on failure."""
    if not tags_json:
        return []
    try:
        result = json.loads(tags_json)
        return result if isinstance(result, list) else []
    except (json.JSONDecodeError, TypeError):
        return []


def _get_memories_table(db: Any) -> str:
    """Return 'tenant_memories' if present in TEMP or main schema, else 'memories'."""
    for master in ("sqlite_temp_master", "sqlite_master"):
        try:
            row = db.execute(
                f"SELECT 1 FROM {master} WHERE (type='view' OR type='table') AND name='tenant_memories'"
            ).fetchone()
            if row is not None:
                return "tenant_memories"
        except Exception:
            continue
    return "memories"


from infra.tenant_query import resolve_tenant_id as _resolve_tenant_id


def _tenant_where_clause(
    alias: str,
    tenant_id: str,
    include_global: bool = False,
) -> tuple[str, tuple[str, ...]]:
    """Build an explicit parameterized tenant filter SQL fragment."""
    col = f"{alias}.tenant_id" if alias else "tenant_id"
    if include_global and tenant_id != "default":
        return (f" AND ({col} = ? OR {col} = 'default')", (tenant_id,))
    return (f" AND {col} = ?", (tenant_id,))


# ---------------------------------------------------------------------------
# Contextual Retrieval (Anthropic 2024-09)
# ---------------------------------------------------------------------------
# Opt-in via MEMORY_CONTEXTUAL_RETRIEVAL=1. When enabled, a short context
# prefix (category + tags + source_file) is prepended to the content before
# embedding, so the vector captures "what kind of note is this?" alongside
# the raw text. At search time the same prefix logic applies to the query.

# _CONTEXTUAL_ENABLED is dynamically resolved via __getattr__


def _build_context_prefix(
    category: str = "", tags: Optional[list] = None, source_file: str = ""
) -> str:
    """Build a short context string to prepend before embedding.

    Returns a string like "[lessons | python, testing] " or "" if no
    useful context can be derived. Kept short (< 80 chars) so it doesn't
    dominate the 500-char embedding budget.
    """
    parts = []
    if category:
        parts.append(category)
    if tags:
        tag_str = ", ".join(tags[:5])
        parts.append(tag_str)
    if not parts and source_file:
        # Extract the top-level folder from the source path
        sf = source_file.replace("\\", "/")
        top = sf.split("/")[0] if "/" in sf else ""
        if top:
            parts.append(top)
    if not parts:
        return ""
    return "[" + " | ".join(parts) + "] "


def _embed_text_with_context(
    content: str, category: str = "", tags: Optional[list] = None, source_file: str = ""
) -> str:
    """Return the text to embed, with optional context prefix.

    When MEMORY_CONTEXTUAL_RETRIEVAL=1, prepends a context string.
    Otherwise returns the raw content (NFKC-normalized, truncated to 500).
    """
    import sys

    _self = sys.modules[__name__]
    base = unicodedata.normalize("NFKC", content)[:500]
    if not _self._CONTEXTUAL_ENABLED:
        return base
    prefix = _build_context_prefix(category, tags, source_file)
    if not prefix:
        return base
    # Reserve space: prefix + base must fit in 500 chars.
    max_base = 500 - len(prefix)
    if max_base <= 0:
        return base
    return prefix + base[:max_base]


# ---------------------------------------------------------------------------
# Module-level helpers shared across backends
# ---------------------------------------------------------------------------


class _TransformerModelWrapper:
    """Pure-transformers mean-pooling wrapper (shared by the transformers and
    auto-detect fallback paths so the class body lives once at module scope).
    """

    def __init__(self, tokenizer, model) -> None:
        self.tokenizer = tokenizer
        self.model = model
        self.dim = self.model.config.hidden_size

    def encode(self, texts) -> Any:
        from infra.optional_ml import get_torch

        torch = get_torch()
        if torch is None:
            raise ImportError("torch unavailable (memoized)")

        inputs = self.tokenizer(
            texts,
            padding=True,
            truncation=True,
            return_tensors="pt",
        )
        with torch.no_grad():
            outputs = self.model(**inputs)
        attention_mask = inputs["attention_mask"]
        token_embeddings = outputs[0]
        input_mask_expanded = (
            attention_mask.unsqueeze(-1).expand(token_embeddings.size()).float()
        )
        sum_embeddings = torch.sum(token_embeddings * input_mask_expanded, 1)
        sum_mask = torch.clamp(input_mask_expanded.sum(1), min=1e-9)
        embeddings = sum_embeddings / sum_mask
        embeddings = torch.nn.functional.normalize(embeddings, p=2, dim=1)
        return embeddings.cpu().numpy()


def _disable_hf_progress_bars() -> None:
    """Silence huggingface_hub download progress bars (version-tolerant)."""
    try:
        from huggingface_hub.utils.tqdm import disable_progress_bars  # type: ignore[attr-defined]
        disable_progress_bars()
    except ImportError:
        try:
            from huggingface_hub.utils import disable_progress_bars  # type: ignore[attr-defined]
            disable_progress_bars()
        except ImportError:
            pass


def _is_mock_model(model: Any) -> bool:
    """Return True if *model* is a synthetic mock embedding model."""
    if model is None:
        return False
    if bool(getattr(model, "is_mock", False)):
        return True
    return type(model).__name__ == "_MockEmbeddingModel"


def _is_temp_or_memory_db(db_path: str | Path | None) -> bool:
    """Return True if *db_path* is in-memory or inside a system temp directory."""
    if not db_path:
        return False
    from urllib.parse import parse_qs, unquote, urlparse

    s = str(db_path)
    if s == ":memory:" or s.startswith("file::memory:"):
        return True
    if s.startswith("file:"):
        parsed = urlparse(s)
        if "memory" in parse_qs(parsed.query).get("mode", ()):
            return True
        s = unquote(parsed.path)
        if not s:
            return False
    try:
        resolved = Path(s).expanduser().resolve()
    except Exception:
        return False
    temp_roots = [Path(tempfile.gettempdir()).resolve(), Path("/tmp").resolve()]
    for candidate in (Path("/var/folders"), Path("/private/var/folders")):
        if candidate.exists():
            temp_roots.append(candidate.resolve())
    for root in temp_roots:
        try:
            resolved.relative_to(root)
            return True
        except ValueError:
            continue
    return False


def _db_file_path(db) -> str | None:
    """Return the main SQLite file path for *db*, or ':memory:' for in-memory DBs."""
    try:
        rows = db.execute("PRAGMA database_list").fetchall()
        for _seq, name, file_path in rows:
            if name == "main":
                return file_path or ":memory:"
    except Exception:
        return None
    return None


def _can_write_model_embeddings(db, model: Any) -> bool:
    """Refuse writing mock vectors to non-temp DBs unless explicitly opted in."""
    if not _is_mock_model(model):
        return True
    if os.environ.get("MEMORY_ALLOW_MOCK_EMBEDDING_WRITE") == "1":
        return True
    db_file = _db_file_path(db)
    if db_file and _is_temp_or_memory_db(db_file):
        return True
    logger.warning(
        "Refusing to write mock embeddings (%s) to non-temp DB %r "
        "(set MEMORY_ALLOW_MOCK_EMBEDDING_WRITE=1 to override)",
        getattr(model, "model_revision", MOCK_MODEL_REVISION),
        db_file,
    )
    return False


def _table_has_column(db, table: str, column: str) -> bool:
    """Return True if *table* contains *column* in the current schema."""
    try:
        rows = db.execute(f"PRAGMA table_info({table})").fetchall()
        return any(r[1] == column for r in rows)
    except Exception:
        return False


class _MockEmbeddingModel:
    is_mock: bool = True

    def __init__(self, dim: int = 128):
        self.dim = dim
        self.is_mock = True
        self.model_revision = MOCK_MODEL_REVISION if dim == 128 else f"mock-{dim}d"

    def encode(self, texts, *args, **kwargs):
        import numpy as np
        if isinstance(texts, str):
            texts = [texts]
        vecs = []
        for t in texts:
            h = int(hashlib.md5(str(t).encode("utf-8")).hexdigest(), 16)
            rng = np.random.RandomState(h % (2**32))
            v = rng.randn(self.dim).astype(np.float32)
            norm = float(np.linalg.norm(v))
            if norm > 0:
                v = v / norm
            vecs.append(v)
        return np.array(vecs)


# ---------------------------------------------------------------------------
# Search class
# ---------------------------------------------------------------------------

_EMBEDDING_INIT_LOCK = threading.Lock()


class EmbeddingSearch:
    model: Any
    np: Any

    def __init__(self):
        self.model = None
        self.np = None
        self.is_transformer = False
        self._model_revision = MODEL_REVISION  # resolved at _load_model time
        # Per-process cache of loaded usearch Indexes. Keyed by db_path;
        # value is (Index, meta_dict). The cache is invalidated when the
        # singleton row's built_at or blob length changes (i.e. a rebuild
        # happened) or when the persisted dim no longer matches the
        # current model. Test isolation: tests that need a clean cache
        # can call self.clear_vec_index_cache().
        self._vec_index_cache: OrderedDict[str, tuple[Any, dict]] = OrderedDict()
        self._vec_index_cache_max = _resolve_index_cache_max("MEMORY_VEC_INDEX_CACHE_MAX")
        self._index_cache_lock = threading.RLock()
        # Query embedding cache (LRU 128) — opt-in via MEMORY_QUERY_CACHE=1
        # Maps query_text -> embedding_vector (numpy array).
        self._query_cache: OrderedDict = OrderedDict()
        self._query_cache_lock = threading.Lock()
        self._query_inflight: dict[tuple, tuple[threading.Event, int]] = {}
        from infra._lazy_imports import get_config
        self._QUERY_CACHE_MAX = get_config().query_cache_max
        self._QUERY_CACHE_ENABLED = get_config().query_cache
        self._chunk_index_cache: OrderedDict[str, tuple[Any, dict]] = OrderedDict()
        self._chunk_index_cache_max = _resolve_index_cache_max("MEMORY_CHUNK_INDEX_CACHE_MAX")
        self._CHUNK_SEARCH_ENABLED = os.environ.get("MEMORY_CHUNK_SEARCH", "1") not in ("0", "false", "no")
        # Lazy model load: load on first use instead of background thread
        # Background thread was hanging; synchronous first-use is more reliable.
        self._model_loaded = False
        self._model_load_failed = False
        self._model_load_attempts = 0
        self._last_used_at: float = 0.0
        self._in_flight: int = 0
        self._load_lock = threading.Lock()

    def _get_load_lock(self) -> threading.Lock:
        lock = getattr(self, "_load_lock", None)
        if lock is None:
            with _EMBEDDING_INIT_LOCK:
                lock = getattr(self, "_load_lock", None)
                if lock is None:
                    lock = threading.Lock()
                    self._load_lock = lock
        return lock

    def _touch_last_used(self) -> None:
        self._last_used_at = time.monotonic()

    def _unload_model_locked(self) -> bool:
        if self.model is None and not getattr(self, "_model_loaded", False):
            return False
        self.model = None
        self._model_loaded = False
        self._model_load_failed = False
        self._model_load_attempts = 0
        self._last_used_at = 0.0
        return True

    def _acquire_model_snapshot(self) -> tuple[Any, Any]:
        """Atomically snapshot ``(model, np)`` and mark the model in-flight."""
        with self._get_load_lock():
            model = self.model
            np_mod = getattr(self, "np", None)
            if model is None or np_mod is None:
                return None, None
            self._in_flight = getattr(self, "_in_flight", 0) + 1
            self._last_used_at = time.monotonic()
            return model, np_mod

    def _release_model_snapshot(self) -> None:
        with self._get_load_lock():
            self._in_flight = max(0, getattr(self, "_in_flight", 0) - 1)
            self._last_used_at = time.monotonic()

    def unload_model(self) -> bool:
        """Release the loaded embedding model and free accelerator memory."""
        with self._get_load_lock():
            unloaded = self._unload_model_locked()
        if not unloaded:
            return False
        _release_accelerator_memory()
        logger.info("Embedding model unloaded")
        return True

    def unload_if_idle(
        self,
        idle_seconds: float | None = None,
        now: float | None = None,
    ) -> bool:
        """Unload the embedding model when idle for at least ``idle_seconds``."""
        if idle_seconds is None:
            from infra.embedding_daemon_client import is_daemon_server_process

            if is_daemon_server_process():
                return False
        ttl = _resolve_idle_unload_seconds() if idle_seconds is None else float(idle_seconds)
        if ttl <= 0:
            return False
        current = time.monotonic() if now is None else now
        with self._get_load_lock():
            last_used = getattr(self, "_last_used_at", 0.0)
            if getattr(self, "_in_flight", 0) > 0 or self.model is None or last_used <= 0.0:
                return False
            if (current - last_used) < ttl:
                return False
            unloaded = self._unload_model_locked()
        if not unloaded:
            return False
        _release_accelerator_memory()
        logger.info("Embedding model unloaded")
        return True

    def _ensure_model(self) -> bool:
        """Try to load the embedding model if not yet loaded.

        Returns True if the model is ready, False if loading failed or
        the model is genuinely unavailable.  Call this at the top of any
        public method that needs the model so callers get a single
        lazy-load attempt instead of scattered None-checks.
        """
        if self.model is not None and getattr(self, "np", None) is not None:
            self._touch_last_used()
            return True
        with self._get_load_lock():
            if getattr(self, "_model_loaded", False) or getattr(self, "_model_load_failed", False):
                ok = self.model is not None and getattr(self, "np", None) is not None
                if ok:
                    self._touch_last_used()
                return ok
            self._load_model()
            if self.model is not None and getattr(self, "np", None) is not None:
                self._touch_last_used()
                _start_idle_model_sweeper_if_needed()
                return True
        return False

    @staticmethod
    def _cache_key(query: str, category: str, tags: Optional[list], source_file: str) -> tuple:
        """Build a cache key that includes context-dependent parameters.

        The embedding of a query depends on category, tags, and source_file
        because ``_embed_text_with_context`` prepends context strings.
        Keying on query alone would return stale embeddings when the same
        query text is used with different filters.
        """
        return (query, category, tuple(tags) if tags else (), source_file)

    def _ensure_np(self) -> Any:
        """Lazily import numpy without loading embedding model weights."""
        np_mod = getattr(self, "np", None)
        if np_mod is None:
            import numpy as np

            self.np = np
            np_mod = np
        return np_mod

    def _is_mock_active(self) -> bool:
        """Return True if the active local or proxied daemon model is synthetic/mock."""
        if self.model is not None:
            return _is_mock_model(self.model)
        if bool(getattr(self, "_is_mock_model", False)):
            return True
        rev = str(getattr(self, "_model_revision", ""))
        return rev == MOCK_MODEL_REVISION or rev.startswith("mock")

    def _can_write_embeddings(self, db: Any) -> bool:
        """Refuse writing mock embeddings (local or daemon-proxied) to non-temp DBs."""
        if not self._is_mock_active():
            return True
        if os.environ.get("MEMORY_ALLOW_MOCK_EMBEDDING_WRITE") == "1":
            return True
        db_file = _db_file_path(db)
        if db_file and _is_temp_or_memory_db(db_file):
            return True
        logger.warning(
            "Refusing to write mock embeddings (%s) to non-temp DB %r "
            "(set MEMORY_ALLOW_MOCK_EMBEDDING_WRITE=1 to override)",
            self._effective_model_revision(),
            db_file,
        )
        return False

    def _effective_model_id(self) -> str:
        """Return the active embedding model_id from env, model, daemon, config, or default."""
        env_mid = os.environ.get("MEMORY_EMBEDDING_MODEL_ID")
        if env_mid:
            return str(env_mid)
        if self.model is not None:
            m_mid = getattr(self.model, "model_id", None) or getattr(self.model, "model_name", None)
            if m_mid:
                return str(m_mid)
        cached_mid = getattr(self, "_model_id", None)
        if cached_mid:
            return str(cached_mid)
        try:
            from infra._lazy_imports import get_config

            cfg_mid = getattr(get_config(), "embedding_model_id", None)
            if cfg_mid:
                return str(cfg_mid)
        except Exception as cfg_exc:
            logger.debug("_effective_model_id config lookup failed: %s", cfg_exc)
        return MODEL_ID

    def _should_use_embedding_daemon(self) -> bool:
        """True when opt-in daemon proxy should handle encoding (never overrides loaded/mock model)."""
        if getattr(self, "model", None) is not None:
            return False
        from infra.embedding_daemon_client import is_shared_embedding_daemon_enabled

        return is_shared_embedding_daemon_enabled()

    def _encode_via_daemon(self, texts: Any) -> Any:
        """Fetch float32 embeddings from the local daemon (chunked), or None to fail open."""
        text_list = [texts] if isinstance(texts, str) else list(texts)
        if not text_list:
            return None
        from infra.embedding_daemon_client import (
            MAX_EMBED_TEXTS,
            MAX_EMBED_TOTAL_CHARS,
            embed_texts,
        )

        # Split into batches respecting both text-count and total-char server caps.
        batches: list[list[str]] = []
        cur_batch: list[str] = []
        cur_chars = 0
        for item in text_list:
            if not isinstance(item, str) or len(item) > MAX_EMBED_TOTAL_CHARS:
                return None
            item_len = len(item)
            if cur_batch and (
                len(cur_batch) >= MAX_EMBED_TEXTS or cur_chars + item_len > MAX_EMBED_TOTAL_CHARS
            ):
                batches.append(cur_batch)
                cur_batch = []
                cur_chars = 0
            cur_batch.append(item)
            cur_chars += item_len
        if cur_batch:
            batches.append(cur_batch)

        np_mod = self._ensure_np()
        parts: list[Any] = []
        expected_dim: int | None = None
        last_result: Any = None
        for batch in batches:
            result = embed_texts(batch)
            if result is None:
                return None
            if expected_dim is None:
                expected_dim = result.dim
            elif result.dim != expected_dim:
                return None
            arr = (
                np_mod.frombuffer(result.data, dtype="<f4")
                .reshape(result.rows, result.dim)
                .astype(np_mod.float32, copy=True)
            )
            if not np_mod.isfinite(arr).all():
                return None
            parts.append(arr)
            last_result = result

        if last_result is not None:
            if last_result.model_revision:
                self._model_revision = last_result.model_revision
            if getattr(last_result, "model_id", ""):
                self._model_id = last_result.model_id
            self._is_mock_model = bool(getattr(last_result, "is_mock", False))
            self._last_daemon_dim = int(last_result.dim)

        return parts[0] if len(parts) == 1 else np_mod.vstack(parts)

    def _get_query_cache_state(self) -> tuple[threading.Lock, dict[tuple, tuple[threading.Event, int]]]:
        lock = getattr(self, "_query_cache_lock", None)
        inflight = getattr(self, "_query_inflight", None)
        if lock is None or inflight is None:
            with _EMBEDDING_INIT_LOCK:
                lock = getattr(self, "_query_cache_lock", None)
                if lock is None:
                    lock = threading.Lock()
                    self._query_cache_lock = lock
                inflight = getattr(self, "_query_inflight", None)
                if inflight is None:
                    inflight = {}
                    self._query_inflight = inflight
        return lock, inflight

    def _embed_query(self, query: str, category: str = "", tags: Optional[list] = None, source_file: str = "") -> Any:
        """Get query embedding with optional thread-safe LRU cache, singleflight, and daemon proxy fallback."""
        def _copy_vec(vec: Any) -> Any:
            return vec.copy() if hasattr(vec, "copy") else vec

        key = self._cache_key(query, category, tags, source_file)
        query_cache_enabled = bool(self._QUERY_CACHE_ENABLED) and int(self._QUERY_CACHE_MAX) > 0
        cache_lock: threading.Lock | None = None
        inflight: dict[tuple, tuple[threading.Event, int]] | None = None
        event: threading.Event | None = None
        tid = threading.get_ident()
        is_leader = False
        if query_cache_enabled:
            cache_lock, inflight = self._get_query_cache_state()
            while True:
                with cache_lock:
                    if key in self._query_cache:
                        self._query_cache.move_to_end(key)
                        return _copy_vec(self._query_cache[key])
                    existing = inflight.get(key)
                    if existing is None:
                        event = threading.Event()
                        inflight[key] = (event, tid)
                        is_leader = True
                        break
                    existing_event, owner_tid = existing
                    if owner_tid == tid:
                        # Same-thread re-entrancy (e.g., encoder hook/callback):
                        # compute directly instead of deadlocking on our own event.
                        break
                existing_event.wait()

        try:
            text = _embed_text_with_context(query, category=category, tags=tags, source_file=source_file)
            query_vec: Any = None
            if self._should_use_embedding_daemon():
                daemon_vecs = self._encode_via_daemon([text])
                if daemon_vecs is not None:
                    query_vec = daemon_vecs[0]  # shape (dim,)
            if query_vec is None:
                if not self._ensure_model():
                    return None
                query_vec = self.model.encode([text])
                if query_vec.ndim == 1:
                    query_vec = query_vec.reshape(1, -1)
                query_vec = query_vec[0]  # shape (dim,)
            if query_cache_enabled and cache_lock is not None:
                cached_vec = _copy_vec(query_vec)
                if hasattr(cached_vec, "setflags"):
                    cached_vec.setflags(write=False)
                with cache_lock:
                    if self._QUERY_CACHE_MAX > 0:
                        self._query_cache[key] = cached_vec
                        self._query_cache.move_to_end(key)
                        while len(self._query_cache) > self._QUERY_CACHE_MAX:
                            self._query_cache.popitem(last=False)
                return _copy_vec(cached_vec)
            return query_vec
        finally:
            if is_leader and cache_lock is not None and inflight is not None and event is not None:
                with cache_lock:
                    if inflight.get(key) == (event, tid):
                        del inflight[key]
                event.set()

    def _effective_model_revision(self) -> str:
        """Return the active revision tag, never impersonating real weights for mocks."""
        if _is_mock_model(self.model):
            return str(getattr(self.model, "model_revision", MOCK_MODEL_REVISION))
        return str(getattr(self, "_model_revision", MODEL_REVISION))

    def _load_model(self, config=None) -> None:
        is_testing = (
            "pytest" in sys.modules
            or "unittest" in sys.modules
            or "PYTEST_CURRENT_TEST" in os.environ
        )
        if os.environ.get("MEMORY_EMBEDDING_DISABLED") == "1" or (
            is_testing and os.environ.get("MEMORY_TEST_EMBEDDING") != "1"
        ):
            import numpy as np

            self.np = np
            self.model = _MockEmbeddingModel(dim=128)
            self._model_revision = self.model.model_revision
            self.is_transformer = False
            self.loaded = True
            self._model_loaded = True
            return

        # C1 fix: resolve local_files_only from env.  When set, all HF calls
        # use local cache only — no network.  Local cache is always tried
        # first regardless; on OSError/ValueError (model not cached) we
        # retry without the flag so the model downloads, unless local_only
        # is True (pytest or HF_HUB_OFFLINE) in which case we fail fast.
        _local_only = os.environ.get("HF_HUB_OFFLINE") == "1" or "PYTEST_CURRENT_TEST" in os.environ
        backend = "auto"
        try:
            import numpy as np

            self.np = np

            cfg = config
            if cfg is None:
                try:
                    from infra._lazy_imports import get_config
                    cfg = get_config()
                except Exception as _wp_exc:
                    logger.warning("_load_model: broad except swallowed: %s", _wp_exc)
                    cfg = None

            if cfg is not None:
                resolved = getattr(cfg, "embedding_backend", "auto") or "auto"
                if resolved.lower() not in ("", "auto", "model2vec", "sentence-transformers", "transformers"):
                    logger.warning("embedding.backend=%r unrecognised, falling back to auto", resolved)
                    resolved = "auto"
                backend = resolved.lower()

            model_id = os.environ.get("MEMORY_EMBEDDING_MODEL_ID", MODEL_ID)
            if cfg is not None:
                cfg_model_id = getattr(cfg, "embedding_model_id", None)
                if cfg_model_id and not os.environ.get("MEMORY_EMBEDDING_MODEL_ID"):
                    model_id = cfg_model_id

            model_revision = os.environ.get("MEMORY_EMBEDDING_MODEL_REVISION")
            if model_revision is None:
                model_revision = getattr(cfg, "embedding_model_revision", "")
            # "auto"/empty → None: let HuggingFace Hub pick the default branch.
            # Only a non-empty explicit value overrides the default.
            if not model_revision:
                model_revision = None

            if backend == "model2vec":
                from model2vec import StaticModel

                _disable_hf_progress_bars()
                rev_kw = model_revision if model_id == MODEL_ID else (model_revision or None)
                # C1 fix: try local cache first
                local_path = self._snapshot_download_with_fallback(
                    model_id, rev_kw, _local_only
                )
                self.model = StaticModel.from_pretrained(local_path)
                self.model.model_id = model_id
                self._model_id = model_id
                self.is_transformer = False
            elif backend == "sentence-transformers":
                device = os.environ.get("MEMORY_EMBEDDING_DEVICE")
                st_kwargs: dict[str, Any] = {"revision": model_revision or None}
                if device:
                    st_kwargs["device"] = device
                # C1 fix: try local cache first, then fall back to download
                self.model = self._load_sentence_transformer_with_fallback(
                    model_id, st_kwargs, _local_only
                )
                self.model.dim = self.model.get_embedding_dimension()
                self.model.model_id = model_id
                self._model_id = model_id
                self.is_transformer = True
                self._model_revision = model_id  # sentence-transformers: model_id is the authority
            elif backend == "transformers":
                model_kwargs: dict[str, Any] = {}
                if model_revision:
                    model_kwargs["revision"] = model_revision
                # C1 fix: try local cache first
                tokenizer, model = self._load_transformers_with_fallback(
                    model_id, model_kwargs, _local_only
                )
                self.model = _TransformerModelWrapper(tokenizer, model)
                self.model.model_id = model_id
                self._model_id = model_id
                self.is_transformer = True
                self._model_revision = model_id  # transformers: model_id is the authority
            else:
                if "potion" in model_id or "model2vec" in model_id:
                    from model2vec import StaticModel

                    _disable_hf_progress_bars()
                    rev_kw = model_revision if model_id == MODEL_ID else None
                    local_path = self._snapshot_download_with_fallback(
                        model_id, rev_kw, _local_only
                    )
                    self.model = StaticModel.from_pretrained(local_path)
                    self.model.model_id = model_id
                    self._model_id = model_id
                    self.is_transformer = False
                else:
                    try:
                        from infra.optional_ml import get_sentence_transformers

                        if get_sentence_transformers() is None:
                            raise ImportError("sentence_transformers unavailable (memoized)")
                        self.model = self._load_sentence_transformer_with_fallback(
                            model_id, {}, _local_only
                        )
                        self.model.dim = self.model.get_embedding_dimension()
                        self.model.model_id = model_id
                        self._model_id = model_id
                        self.is_transformer = True
                        self._model_revision = model_id  # sentence-transformers path: model_id is the authority
                    except ImportError:
                        tokenizer, model = self._load_transformers_with_fallback(
                            model_id, {}, _local_only
                        )
                        self.model = _TransformerModelWrapper(tokenizer, model)
                        self.model.model_id = model_id
                        self._model_id = model_id
                        self.is_transformer = True
                        self._model_revision = model_id  # transformers backstop: model_id is the authority
            if self.is_transformer and self.model is not None:
                use_fp16 = os.environ.get("MEMORY_EMBEDDING_FP16", "1") == "1"
                if use_fp16 and hasattr(self.model, "half"):
                    dev = getattr(self.model, "device", None)
                    if dev is not None and getattr(dev, "type", "") in ("mps", "cuda"):
                        try:
                            self.model.half()
                            logger.info("Enabled FP16 half-precision on %s for embedding model", dev.type)
                        except Exception as fp16_err:
                            logger.debug("FP16 conversion skipped: %s", fp16_err)
            self._model_loaded = True
        except Exception as e:
            # C3 fix: bounded retry — only permanently fail after max attempts
            self._model_load_attempts += 1
            max_attempts = int(os.environ.get("MEMORY_EMBEDDING_MAX_RETRIES", "3"))
            if self._model_load_attempts >= max_attempts:
                logger.error(
                    "Embedding model load failed %d/%d times, giving up: %s",
                    self._model_load_attempts, max_attempts, e,
                )
                self._model_load_failed = True
            else:
                logger.warning(
                    "Embedding model load attempt %d/%d failed: %s",
                    self._model_load_attempts, max_attempts, e,
                )
            self.model = None

    # -- C1 fix: local-first download helpers --------------------------------

    def _snapshot_download_with_fallback(self, model_id, revision, local_only):
        """Try local_files_only first; fall back to network download."""
        from huggingface_hub import snapshot_download
        try:
            return snapshot_download(
                repo_id=model_id, revision=revision, local_files_only=True,
            )
        except (OSError, ValueError):
            if local_only:
                raise
            logger.info("Model %s not in local cache, downloading...", model_id)
        return snapshot_download(repo_id=model_id, revision=revision)

    def _load_sentence_transformer_with_fallback(self, model_id, st_kwargs, local_only):
        """Try local_files_only first; fall back to network download."""
        from infra.optional_ml import get_sentence_transformers

        st_mod = get_sentence_transformers()
        if st_mod is None:
            raise ImportError("sentence_transformers unavailable (memoized)")
        SentenceTransformer = st_mod.SentenceTransformer
        try:
            return SentenceTransformer(model_id, local_files_only=True, **st_kwargs)
        except (OSError, ValueError):
            if local_only:
                raise
            logger.info("SentenceTransformer %s not in local cache, downloading...", model_id)
        return SentenceTransformer(model_id, **st_kwargs)

    def _load_transformers_with_fallback(self, model_id, model_kwargs, local_only):
        """Try local_files_only first; fall back to network download. Returns (tokenizer, model)."""
        from transformers import AutoTokenizer, AutoModel
        try:
            tok = AutoTokenizer.from_pretrained(model_id, local_files_only=True, **model_kwargs)
            mdl = AutoModel.from_pretrained(model_id, local_files_only=True, **model_kwargs)
            return tok, mdl
        except (OSError, ValueError):
            if local_only:
                raise
            logger.info("Transformers model %s not in local cache, downloading...", model_id)
        tok = AutoTokenizer.from_pretrained(model_id, **model_kwargs)
        mdl = AutoModel.from_pretrained(model_id, **model_kwargs)
        return tok, mdl

    def wait_for_model(self, timeout_s: float = 60.0) -> bool:
        """Block until the model finishes loading or loading is declared failed.

        Returns True if the model is ready, False if loading failed or timed
        out.  Safe to call from tests and CLI entry points that require the
        model before proceeding.

        Re-calls _ensure_model() on each iteration to support bounded retry:
        if the first attempt failed but retries remain, the next poll will
        re-trigger the load.
        """
        import time

        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self._model_loaded:
                return True
            if self._model_load_failed:
                return False
            self._ensure_model()
            time.sleep(0.1)
        return bool(self._model_loaded)

    def encode(self, texts) -> np.ndarray | None:
        text_list = [texts] if isinstance(texts, str) else list(texts)
        use_daemon = self._should_use_embedding_daemon()
        if not text_list:
            if use_daemon:
                np_mod = self._ensure_np()
                dim = int(getattr(self, "_last_daemon_dim", 0) or 0)
                return np_mod.empty((0, dim), dtype=np_mod.float32)
            if not self._ensure_model():
                return None
            # model2vec raises on empty input; return an empty (0, dim) array
            # so callers (and tests) can rely on a stable shape contract.
            return self.np.empty((0, self.model.dim), dtype=self.np.float32)
        if use_daemon:
            daemon_vecs = self._encode_via_daemon(text_list)
            if daemon_vecs is not None:
                return daemon_vecs
        if not self._ensure_model():
            return None
        if getattr(self, "is_transformer", False) and hasattr(
            self.model, "get_sentence_embedding_dimension"
        ):
            vectors = self.model.encode(text_list, normalize_embeddings=True)
        else:
            vectors = self.model.encode(text_list)
        # L2-norm check: only validate in debug mode to avoid performance overhead
        import os as _os

        if _os.environ.get("AGENTIC_MEMORY_DEBUG_NORMS"):
            norms = self.np.linalg.norm(vectors, axis=1)
            if not self.np.allclose(norms, 1.0, atol=0.01):
                worst = int(self.np.argmax(self.np.abs(norms - 1.0)))
                raise ValueError(
                    f"Embedding L2 norm assertion failed: vector[{worst}] has "
                    f"norm={float(norms[worst]):.6f}, expected ~1.0 (atol=0.01). "
                    f"All norms={norms.tolist()}"
                )
        return vectors

    # ------------------------------------------------------------------
    # Cache write helpers — used by rebuild_index.py and _update_memory_
    # index_incremental in memory_mcp.py. Best-effort: a failed cache
    # write MUST NOT abort the calling operation; the search path will
    # just recompute the embedding on the next read.
    # ------------------------------------------------------------------

    def index_embedding(
        self,
        db,
        memory_id: str,
        content: str,
        category: str = "",
        tags: Optional[list] = None,
        source_file: str = "",
        tenant_id: str | None = None,
    ) -> None:
        """Compute and persist the embedding for a single memory row.

        No-op if the model can't be loaded. Best-effort — wraps the INSERT
        in try/except so callers (rebuild, save, incremental update) can
        call it without needing their own error handling.

        When MEMORY_CONTEXTUAL_RETRIEVAL=1, prepends a context prefix
        (category, tags, source_file) before embedding so the vector
        captures semantic context alongside raw text.
        """
        use_daemon = self.model is None and self._should_use_embedding_daemon()
        if not use_daemon:
            if self.model is None or getattr(self, "np", None) is None:
                if not self._model_loaded and not self._model_load_failed:
                    self._load_model()
                if self.model is None:
                    return
            if not _can_write_model_embeddings(db, self.model):
                return
        try:
            if tenant_id is None:
                looked_up_tenant = None
                try:
                    if _table_has_column(db, "memories", "tenant_id"):
                        t_row = db.execute(
                            "SELECT tenant_id FROM memories "
                            "WHERE id = ? AND deleted_at IS NULL LIMIT 1",
                            (memory_id,),
                        ).fetchone()
                        if t_row and t_row[0]:
                            looked_up_tenant = t_row[0]
                except Exception as _te:
                    logger.debug("Failed to query tenant_id for index_embedding of %s: %s", memory_id, _te)
                effective_tenant = looked_up_tenant or _resolve_tenant_id(db, None)
            else:
                effective_tenant = _resolve_tenant_id(db, tenant_id)
            if not category or not tags or not source_file:
                try:
                    row = db.execute(
                        "SELECT category, tags, source_file FROM memories "
                        "WHERE id = ? AND deleted_at IS NULL AND tenant_id = ?",
                        (memory_id, effective_tenant),
                    ).fetchone()
                    if row:
                        db_category, db_tags_json, db_source_file = row
                        if not category and db_category:
                            category = db_category
                        if not tags and db_tags_json:
                            tags = _parse_tags(db_tags_json)
                        if not source_file and db_source_file:
                            source_file = db_source_file
                except Exception as _re:
                    logger.debug("Failed to query DB metadata for index_embedding of %s: %s", memory_id, _re)

            text = _embed_text_with_context(content, category, tags, source_file)
            chash = _content_hash(text)
            has_tenant_col = _table_has_column(db, "memory_embeddings", "tenant_id")
            if use_daemon:
                encoded = self._encode_via_daemon([text])
                if encoded is None:
                    if not self._ensure_model():
                        return
                    if not _can_write_model_embeddings(db, self.model):
                        return
                    vec = self.np.asarray(self.model.encode([text])[0], dtype=self.np.float32)
                else:
                    if not self._can_write_embeddings(db):
                        return
                    vec = self._ensure_np().asarray(encoded[0], dtype=self.np.float32)
                model_rev = self._effective_model_revision()
                model_dim = int(vec.size)
                # Skip rewrite when an identical row is already cached.
                if has_tenant_col:
                    existing = db.execute(
                        "SELECT dim, embedding, tenant_id FROM memory_embeddings "
                        "WHERE memory_id = ? AND content_hash = ? AND model_revision = ?",
                        (memory_id, chash, model_rev),
                    ).fetchone()
                else:
                    existing = db.execute(
                        "SELECT dim, embedding FROM memory_embeddings "
                        "WHERE memory_id = ? AND content_hash = ? AND model_revision = ?",
                        (memory_id, chash, model_rev),
                    ).fetchone()
                if existing is not None:
                    stored_dim, stored_blob = existing[0], existing[1]
                    stored_tenant = existing[2] if has_tenant_col else effective_tenant
                    if (
                        stored_dim == model_dim
                        and stored_blob is not None
                        and len(stored_blob) == model_dim * 4
                        and (not has_tenant_col or stored_tenant == effective_tenant)
                    ):
                        return
            else:
                model_rev = self._effective_model_revision()
                model_dim = int(self.model.dim)
                # Require matching memory_id, content_hash, model_revision, dim,
                # AND tenant_id (when column exists) so stale-dim blobs or stale
                # tenant tags never satisfy a cache lookup.
                if has_tenant_col:
                    existing = db.execute(
                        "SELECT dim, embedding, tenant_id FROM memory_embeddings "
                        "WHERE memory_id = ? AND content_hash = ? AND model_revision = ?",
                        (memory_id, chash, model_rev),
                    ).fetchone()
                else:
                    existing = db.execute(
                        "SELECT dim, embedding FROM memory_embeddings "
                        "WHERE memory_id = ? AND content_hash = ? AND model_revision = ?",
                        (memory_id, chash, model_rev),
                    ).fetchone()
                if existing is not None:
                    stored_dim, stored_blob = existing[0], existing[1]
                    stored_tenant = existing[2] if has_tenant_col else effective_tenant
                    if (
                        stored_dim == model_dim
                        and stored_blob is not None
                        and len(stored_blob) == model_dim * 4
                        and (not has_tenant_col or stored_tenant == effective_tenant)
                    ):
                        return
                vec = self.np.asarray(self.model.encode([text])[0], dtype=self.np.float32)
            now = time.time()
            if has_tenant_col:
                db.execute(
                    "INSERT OR REPLACE INTO memory_embeddings "
                    "(memory_id, content_hash, embedding, model_revision, dim, updated_at, tenant_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        memory_id,
                        chash,
                        vec.tobytes(),
                        model_rev,
                        int(vec.size),
                        now,
                        effective_tenant,
                    ),
                )
            else:
                db.execute(
                    "INSERT OR REPLACE INTO memory_embeddings "
                    "(memory_id, content_hash, embedding, model_revision, dim, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        memory_id,
                        chash,
                        vec.tobytes(),
                        model_rev,
                        int(vec.size),
                        now,
                    ),
                )
        except Exception as e:
            logger.warning("index_embedding failed for %s: %s", memory_id, e)

    def index_embeddings_batch(self, db, items: list, stale_days: int = 30, tenant_id: str = "default", **kwargs) -> int:
        """Batch-index a list of (memory_id, content) tuples.

        Returns the number of rows actually written (skips model2vec-
        unavailable case and DB write failures). Best-effort and atomic via
        a SQLite SAVEPOINT across all chunks.
        """
        if not items:
            return 0
        use_daemon = self.model is None and self._should_use_embedding_daemon()
        model: Any = None
        np_mod: Any = None
        held_snapshot = False
        if use_daemon:
            np_mod = self._ensure_np()
        else:
            if not self._ensure_model():
                return 0
            model, np_mod = self._acquire_model_snapshot()
            held_snapshot = True
            if model is None or np_mod is None:
                self._release_model_snapshot()
                return 0
        sp_name: str | None = None
        try:
            if not use_daemon and not _can_write_model_embeddings(db, model):
                return 0
            import sys

            _self = sys.modules[__name__]
            # Look up metadata for contextual retrieval if enabled. Bound
            # the scan to rows that need re-embedding (no embedding or
            # stale by `stale_days`) so we don't full-scan 4k+ rows on
            # every batch.
            meta_map = {}
            if _self._CONTEXTUAL_ENABLED:
                try:
                    _cutoff = time.time() - (stale_days * 86400)
                    mid = "unknown"
                    tbl = _get_memories_table(db)
                    for mid, content, tags, source_file in db.execute(
                        f"SELECT m.id, m.content, m.tags, m.source_file "
                        f"FROM {tbl} m LEFT JOIN memory_embeddings e "
                        f"  ON e.memory_id = m.id "
                        f"WHERE m.deleted_at IS NULL "
                        f"  AND (e.memory_id IS NULL OR e.updated_at < ?)",
                        (_cutoff,),
                    ).fetchall():
                        meta_map[mid] = (tags, source_file)
                except Exception:
                    logger.warning(
                        "Failed to load metadata for memory %s during encode", mid
                    )
                    pass

            texts_all_count = len(items)
            outer_chunk_size = _resolve_bulk_embed_chunk_size()
            batch_size = int(os.environ.get("MEMORY_EMBED_BATCH_SIZE", "128"))
            model_rev = self._effective_model_revision()
            has_tenant_col = _table_has_column(db, "memory_embeddings", "tenant_id")
            explicit_non_default = bool(tenant_id and tenant_id != "default")
            fallback_tenant = (
                tenant_id if explicit_non_default else _resolve_tenant_id(db, tenant_id)
            )
            now = time.time()
            total_written = 0

            sp_candidate = f"_emb_batch_{id(items) & 0xFFFFFFFF:x}"
            try:
                db.execute(f"SAVEPOINT {sp_candidate}")
                sp_name = sp_candidate
            except Exception:
                sp_name = None

            for chunk_items in _chunked(items, outer_chunk_size):
                self._touch_last_used()
                texts = []
                for mid, content in chunk_items:
                    if _self._CONTEXTUAL_ENABLED and mid in meta_map:
                        tags_json, source_file = meta_map[mid]
                        tags = _parse_tags(tags_json) if tags_json else []
                        category = mid.split("/")[0] if "/" in mid else ""
                        texts.append(
                            _embed_text_with_context(content, category, tags, source_file)
                        )
                    else:
                        texts.append(_cache_text(content))

                chashes = [_content_hash(t) for t in texts]
                if use_daemon:
                    vecs = self._encode_via_daemon(texts)
                    if vecs is None:
                        if not self._ensure_model():
                            break
                        model, np_mod = self._acquire_model_snapshot()
                        held_snapshot = True
                        if model is None or np_mod is None or not _can_write_model_embeddings(db, model):
                            break
                        use_daemon = False
                        try:
                            vecs = model.encode(
                                texts,
                                batch_size=min(batch_size, len(texts)),
                                show_progress_bar=texts_all_count > 50,
                            )
                        except TypeError:
                            vecs = model.encode(texts)
                    else:
                        if not self._can_write_embeddings(db):
                            if sp_name is not None:
                                db.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                                db.execute(f"RELEASE SAVEPOINT {sp_name}")
                                sp_name = None
                            return 0
                    model_rev = self._effective_model_revision()
                else:
                    try:
                        vecs = model.encode(
                            texts,
                            batch_size=min(batch_size, len(texts)),
                            show_progress_bar=texts_all_count > 50,
                        )
                    except TypeError:
                        vecs = model.encode(texts)

                rows: list[tuple[Any, ...]]
                if has_tenant_col:
                    row_tenants: dict[str, str] = {}
                    if not explicit_non_default:
                        mids = [mid for mid, _ in chunk_items]
                        for id_chunk in _chunked(mids, _SQL_IN_CHUNK_SIZE):
                            ph = ",".join("?" for _ in id_chunk)
                            try:
                                for mid, m_tid in db.execute(
                                    f"SELECT id, tenant_id FROM memories WHERE id IN ({ph})",
                                    id_chunk,
                                ).fetchall():
                                    if m_tid:
                                        row_tenants[mid] = m_tid
                            except sqlite3.OperationalError:
                                break
                    rows = [
                        (
                            mid,
                            ch,
                            (vec_arr := np_mod.asarray(vec, dtype=np_mod.float32)).tobytes(),
                            model_rev,
                            int(vec_arr.size),
                            now,
                            tenant_id if explicit_non_default else (row_tenants.get(mid) or fallback_tenant),
                        )
                        for (mid, _content), ch, vec in zip(chunk_items, chashes, vecs)
                    ]
                    db.executemany(
                        "INSERT OR REPLACE INTO memory_embeddings "
                        "(memory_id, content_hash, embedding, model_revision, dim, updated_at, tenant_id) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        rows,
                    )
                else:
                    rows = [
                        (
                            mid,
                            ch,
                            (vec_arr := np_mod.asarray(vec, dtype=np_mod.float32)).tobytes(),
                            model_rev,
                            int(vec_arr.size),
                            now,
                        )
                        for (mid, _content), ch, vec in zip(chunk_items, chashes, vecs)
                    ]
                    db.executemany(
                        "INSERT OR REPLACE INTO memory_embeddings "
                        "(memory_id, content_hash, embedding, model_revision, dim, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        rows,
                    )
                total_written += len(rows)

            if sp_name is not None:
                db.execute(f"RELEASE SAVEPOINT {sp_name}")
                sp_name = None
            return total_written
        except Exception as e:
            if sp_name is not None:
                try:
                    db.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                    db.execute(f"RELEASE SAVEPOINT {sp_name}")
                except Exception:
                    pass
            logger.warning("index_embeddings_batch failed: %s", e)
            return 0
        finally:
            if held_snapshot:
                self._release_model_snapshot()

    # ------------------------------------------------------------------
    # Cache-aware search
    # ------------------------------------------------------------------

    def clear_vec_index_cache(self) -> None:
        """Drop the in-process usearch index cache.

        Test helper. Production code does not need this — the cache
        self-invalidates when the singleton row's built_at changes.
        """
        with self._index_cache_lock:
            self._vec_index_cache.clear()
            _ver_map = getattr(self, "_vec_index_ver", None)
            if _ver_map is not None:
                _ver_map.clear()

    def clear_chunk_index_cache(self) -> None:
        """Drop the in-process chunk usearch index cache."""
        with self._index_cache_lock:
            self._chunk_index_cache.clear()

    def _index_cache_get(self, cache: OrderedDict, key: str) -> tuple[Any, dict] | None:
        with self._index_cache_lock:
            entry = cache.get(key)
            if entry is not None:
                cache.move_to_end(key)
            return entry

    def _index_cache_put(self, cache: OrderedDict, key: str, value: tuple[Any, dict], max_entries: int) -> None:
        cap = max(1, int(max_entries))
        with self._index_cache_lock:
            cache[key] = value
            cache.move_to_end(key)
            while len(cache) > cap:
                cache.popitem(last=False)

    # ------------------------------------------------------------------
    # Vector index (usearch) integration — Sprint 4 / P2 #8
    # ------------------------------------------------------------------

    def _resolve_vec_model_id(self) -> tuple[str, bool]:
        """Resolve ``(current_model_id, has_known_model_id)`` consistently."""
        current_model_id = os.environ.get("MEMORY_EMBEDDING_MODEL_ID")
        if not current_model_id and self.model is not None:
            current_model_id = (
                getattr(self.model, "model_id", None)
                or getattr(self.model, "model_name", None)
            )
        if not current_model_id:
            current_model_id = getattr(self, "_model_id", None)
        if not current_model_id:
            try:
                from infra._lazy_imports import get_config

                cfg_model_id = getattr(get_config(), "embedding_model_id", None)
                if cfg_model_id:
                    current_model_id = str(cfg_model_id)
            except Exception as cfg_exc:
                logger.debug("_load_vec_index config model_id lookup failed: %s", cfg_exc)
        if not current_model_id:
            current_model_id = MODEL_ID
        has_known_model_id = bool(
            os.environ.get("MEMORY_EMBEDDING_MODEL_ID")
            or self.model is not None
            or getattr(self, "_model_id", None)
        )
        return current_model_id, has_known_model_id

    def _drop_vec_index_ver(self, cache_key: str) -> None:
        with self._index_cache_lock:
            _ver_map = getattr(self, "_vec_index_ver", None)
            if _ver_map is not None:
                _ver_map.pop(cache_key, None)

    def _store_vec_index_ver(
        self,
        cache_key: str,
        guard_before: tuple | None,
        guard_after: tuple | None,
    ) -> None:
        if (
            guard_before is None
            or guard_after is None
            or guard_after[1] != guard_before[1]
            or guard_after[2] != guard_before[2]
        ):
            self._drop_vec_index_ver(cache_key)
            return
        with self._index_cache_lock:
            _ver_map = getattr(self, "_vec_index_ver", None)
            if _ver_map is None:
                _ver_map = OrderedDict()
                self._vec_index_ver = _ver_map
            _ver_map[cache_key] = guard_before[1]
            _ver_map.move_to_end(cache_key)
            while len(_ver_map) > 64:
                _ver_map.popitem(last=False)

    def _load_vec_index(
        self, db_path, db
    ) -> tuple[Any, dict | None] | tuple[None, None]:
        """Try to load the persisted usearch index for this DB.

        Returns (Index, meta_dict) on success, (None, None) if the
        index is missing, corrupt, dimension-mismatched, or any error
        occurs. The caller MUST treat None as "fall back to full scan".

        The loaded Index + meta are cached in self._vec_index_cache so
        subsequent searches on the same DB don't re-parse the BLOB
        (10K vectors is ~5MB; parsing that per call would erase the
        ANN speedup).

        Cache invalidation: validates against the on-disk cross-process change
        signature captured before any SELECT (plus built_at / blob_len /
        model_id / dim checks) so writes, rollbacks, ProxyConnection handles,
        and reopened connections cannot return stale data.
        """
        from infra.db_cache_guard import db_cache_guard_signature

        cache_key = str(db_path)
        _vec_cache_obj = getattr(self, "_vec_index_cache", None)
        if _vec_cache_obj is None:
            return None, None
        guard_before = db_cache_guard_signature(db, db_path)
        cached_fast = self._index_cache_get(_vec_cache_obj, cache_key)
        if cached_fast is not None and guard_before is not None:
            with self._index_cache_lock:
                _ver_map = getattr(self, "_vec_index_ver", None)
                _stored_sig = _ver_map.get(cache_key) if _ver_map is not None else None
            if _stored_sig is not None and _stored_sig == guard_before[1]:
                _fast_meta = cached_fast[1]
                _fast_dim = _fast_meta.get("dim")
                _fast_mid = _fast_meta.get("model_id") or ""
                _cur_mid, _has_known_mid = self._resolve_vec_model_id()
                _dim_ok = self.model is None or _fast_dim == int(self.model.dim)
                _mid_ok = (
                    not _has_known_mid
                    or not _fast_mid
                    or _fast_mid == _cur_mid
                )
                if _dim_ok and _mid_ok:
                    return cached_fast
        try:
            row = db.execute(
                "SELECT n_vectors, dim, metric, quantization, connectivity, "
                "       expansion_add, expansion_search, built_at, length(index_blob), "
                "       COALESCE(model_id, '') "
                "FROM memory_vec_idx WHERE id=1"
            ).fetchone()
        except sqlite3.OperationalError:
            self._drop_vec_index_ver(cache_key)
            return None, None  # table missing
        if row is None:
            self._drop_vec_index_ver(cache_key)
            return None, None  # no index built yet
        (
            n_vectors,
            dim,
            metric,
            qdtype,
            connectivity,
            exp_add,
            exp_s,
            built_at,
            blob_len,
            stored_model_id,
        ) = row
        meta = {
            "n_vectors": n_vectors,
            "dim": dim,
            "metric": metric,
            "quantization": qdtype,
            "connectivity": connectivity,
            "expansion_add": exp_add,
            "expansion_search": exp_s,
            "built_at": built_at,
            "blob_len": blob_len,
            "model_id": stored_model_id,
        }

        # Cache hit? Only reuse if both the timestamp AND the BLOB
        # length are stable. (Two rebuilds within the same second can
        # produce the same built_at; the BLOB length is the tiebreaker.)
        # Also reject the cache when the embedding model changed — the
        # persisted vectors are stale if model_id differs.
        current_model_id, has_known_model_id = self._resolve_vec_model_id()
        cached = self._index_cache_get(self._vec_index_cache, cache_key)
        if (
            cached is not None
            and cached[1]["built_at"] == built_at
            and cached[1]["blob_len"] == blob_len
            and cached[1].get("model_id") == stored_model_id
            and (not has_known_model_id or not stored_model_id or stored_model_id == current_model_id)
            and (self.model is None or dim == int(self.model.dim))
        ):
            guard_after = db_cache_guard_signature(db, db_path) if guard_before is not None else None
            self._store_vec_index_ver(cache_key, guard_before, guard_after)
            return cached

        # Model_id drift: embeddings were built with a different model.
        # Invalidate the index so the caller falls back to full scan /
        # rebuild (applies to daemon-propagated _model_id even when model is None).
        if stored_model_id and has_known_model_id and stored_model_id != current_model_id:
            self._drop_vec_index_ver(cache_key)
            logger.warning(
                "vec index model_id drift: stored=%r current=%r — index invalidated",
                stored_model_id,
                current_model_id,
            )
            return None, None

        # Dim mismatch between persisted index and current model —
        # refuse to use the index. Caller will fall back to full scan.
        if self.model is not None and dim != int(self.model.dim):
            self._drop_vec_index_ver(cache_key)
            return None, None

        # Load the BLOB via immutable content-addressed mmap sidecar when possible.
        try:
            blob = db.execute(
                "SELECT index_blob FROM memory_vec_idx WHERE id=1"
            ).fetchone()[0]
            from infra.vector_store import _sidecar_dir_for_db, load_usearch_index_with_mmap

            idx = load_usearch_index_with_mmap(
                blob,
                ndim=dim,
                metric=metric,
                dtype=qdtype,
                connectivity=connectivity,
                expansion_add=exp_add,
                expansion_search=exp_s,
                sidecar_dir=_sidecar_dir_for_db(db_path),
                prefix="vec",
                db_path=db_path,
            )
        except Exception as e:
            # Corrupt BLOB, dimension mismatch with what's actually
            # in the bytes, missing usearch, whatever. Caller falls
            # back to full scan; we DO NOT cache the failure so the
            # next call gets a fresh attempt.
            self._drop_vec_index_ver(cache_key)
            logger.warning("usearch index load failed for %s: %s", db_path, e)
            return None, None

        self._index_cache_put(self._vec_index_cache, cache_key, (idx, meta), self._vec_index_cache_max)
        guard_after = db_cache_guard_signature(db, db_path) if guard_before is not None else None
        self._store_vec_index_ver(cache_key, guard_before, guard_after)
        return idx, meta

    def _search_via_index(
        self,
        idx,
        meta,
        db,
        query,
        limit,
        category="",
        tags=None,
        source_file="",
        tenant_id=None,
        include_global: bool = False,
        db_path: str | Path | None = None,
    ) -> str | list[dict] | None:
        """ANN top-K + FP32 rerank. Returns list[dict] like _search_full_scan,
        or None if the indexed path should fall back (any error inside).

        Two-stage:
          1. ANN: usearch top-200 (or fewer for tiny DBs) by cosine.
          2. Rerank: load FP32 vectors from memory_embeddings for the
             candidates and re-sort by exact cosine. Falls back to
             re-encoding for cache misses / stale rows.

        New memories added since the last index rebuild are still
        discoverable: a LEFT JOIN against memory_vec_keys surfaces them,
        and they are reranked alongside the ANN candidates.
        """
        if not self._should_use_embedding_daemon() and not self._ensure_model():
            return None
        raw_metric = meta.get("metric")
        metric = "cos" if raw_metric is None else str(raw_metric).strip().lower()
        if metric not in ("cos", "cosine"):
            return None
        n_vectors = meta["n_vectors"]
        if n_vectors == 0:
            return []

        # Adaptive k: cap at n_vectors. 200 was too low when sessions
        # dominate 97% of the index — non-session entries would get
        # pruned before making the candidate pool. Increase to 2000
        # (but no higher) so non-session content survives the ANN cut
        # without triggering the re-encode-all fallback for large k.
        ann_k = min(max(limit * 5, 500), n_vectors, 2000)

        query_vec = self._embed_query(query, category=category, tags=tags, source_file=source_file)
        if query_vec is None:
            return None

        # Catch model_id drift on the very first daemon-proxied query (before _load_vec_index knew it).
        stored_model_id = meta.get("model_id") or ""
        daemon_model_id = getattr(self, "_model_id", None) or ""
        if stored_model_id and daemon_model_id and stored_model_id != daemon_model_id:
            logger.warning(
                "vec index model_id drift after daemon query: stored=%r current=%r — index invalidated",
                stored_model_id,
                daemon_model_id,
            )
            return None

        try:
            matches = idx.search(query_vec, ann_k, threads=1)
        except Exception as e:
            logger.warning("usearch search failed: %s", e)
            return None

        candidate_keys = [int(k) for k in matches.keys.tolist()]

        # Pull key -> memory_id for the ANN candidates (chunked <=900 params).
        key_to_mid: dict = {}
        if candidate_keys:
            try:
                for key_chunk in _chunked(candidate_keys, _SQL_IN_CHUNK_SIZE):
                    placeholders = ",".join("?" for _ in key_chunk)
                    for k, mid in db.execute(
                        f"SELECT key, memory_id FROM memory_vec_keys "
                        f"WHERE key IN ({placeholders})",
                        key_chunk,
                    ).fetchall():
                        key_to_mid[int(k)] = mid
            except sqlite3.OperationalError:
                pass

        # Surface unindexed memories too. After a `memory_save` that
        # hasn't been followed by a rebuild, the new row exists in
        # `memories` but not in `memory_vec_keys` — without this merge
        # step it would be invisible to search. Skip the full 60k
        # NOT EXISTS scan when our (data_version, total_changes, meta)
        # check confirms zero unindexed rows exist.
        effective_tenant = _resolve_tenant_id(db, tenant_id)
        unindexed_ids: list = []
        if _has_unindexed_memories(db, meta, db_path=db_path):
            unindexed_clause, unindexed_tparams = _tenant_where_clause(
                "m", effective_tenant, include_global
            )
            try:
                unindexed = db.execute(
                    f"SELECT m.id FROM memories m "
                    f"WHERE m.deleted_at IS NULL{unindexed_clause} "
                    f"AND NOT EXISTS "
                    f"  (SELECT 1 FROM memory_vec_keys k WHERE k.memory_id = m.id) "
                    f"LIMIT ?",
                    (*unindexed_tparams, UNINDEXED_SAFETY_NET_LIMIT),
                ).fetchall()
            except sqlite3.OperationalError:
                unindexed = []
            unindexed_ids = [r[0] for r in unindexed]

        # Combine: ANN candidates (in order) + unindexed (appended).
        candidate_mids: list = []
        seen: set = set()
        for k in candidate_keys:
            mid = key_to_mid.get(k)
            if mid and mid not in seen:
                seen.add(mid)
                candidate_mids.append(mid)
        for mid in unindexed_ids:
            if mid not in seen:
                seen.add(mid)
                candidate_mids.append(mid)

        if not candidate_mids:
            return []

        # Fetch only lightweight IDs (+ tenant_id) for tenant authorization;
        # defer full content/source_file/tags until after scoring & top-k
        # selection (or cache-miss re-encode).
        tenant_filter, fetch_tparams = _tenant_where_clause(
            "", effective_tenant, include_global
        )
        has_mem_tenant = _table_has_column(db, "memories", "tenant_id")
        has_emb_tenant = _table_has_column(db, "memory_embeddings", "tenant_id")
        mem_id_select = (
            "SELECT id, tenant_id FROM memories "
            if has_mem_tenant
            else "SELECT id FROM memories "
        )
        mem_tenant_by_id: dict = {}
        try:
            for mid_chunk in _chunked(candidate_mids, _SQL_IN_CHUNK_SIZE):
                placeholders = ",".join("?" for _ in mid_chunk)
                for row in db.execute(
                    f"{mem_id_select}"
                    f"WHERE id IN ({placeholders}) AND deleted_at IS NULL{tenant_filter}",
                    (*mid_chunk, *fetch_tparams),
                ).fetchall():
                    mem_tenant_by_id[row[0]] = (
                        row[1] if has_mem_tenant and len(row) > 1 and row[1] else effective_tenant
                    )
        except sqlite3.OperationalError:
            return []
        if not mem_tenant_by_id:
            return []

        # Fetch FP32 cache rows strictly for tenant-authorized candidates (chunked <=900).
        cached: dict = {}
        allowed_mids = list(mem_tenant_by_id.keys())
        try:
            for emb_chunk in _chunked(allowed_mids, _SQL_IN_CHUNK_SIZE):
                emb_placeholders = ",".join("?" for _ in emb_chunk)
                for mid, chash, emb_blob, rev in db.execute(
                    f"SELECT memory_id, content_hash, embedding, model_revision "
                    f"FROM memory_embeddings WHERE memory_id IN ({emb_placeholders})",
                    emb_chunk,
                ).fetchall():
                    cached[mid] = (chash, emb_blob, rev)
        except sqlite3.OperationalError:
            # memory_embeddings table missing — rerank will re-encode
            # everything. Slower, but correct.
            cached = {}

        # Rerank: compute exact cosine for each candidate. Write back
        # any re-encodes we had to do (best-effort).
        dim = meta["dim"]
        # Map key to usearch distance for fast fallback scoring
        mid_to_dist = {}
        for k, dist in zip(candidate_keys, matches.distances.tolist()):
            mid = key_to_mid.get(k)
            if mid:
                mid_to_dist[mid] = float(dist)

        items: list = []  # (mid, vec, chash)
        to_save: list = []
        miss_mids: list = []
        miss_indices: list = []
        for mid in candidate_mids:
            if mid not in mem_tenant_by_id:
                continue
            entry = cached.get(mid)
            vec = None
            if entry is not None:
                try:
                    v = self.np.frombuffer(entry[1], dtype=self.np.float32)
                    if v.size == dim:
                        vec = v
                except Exception:
                    vec = None
            if vec is None and len(miss_mids) < 10:
                miss_mids.append(mid)
                miss_indices.append(len(items))
            items.append((mid, vec, None))

        if miss_mids:
            miss_content: dict = {}
            try:
                placeholders = ",".join("?" for _ in miss_mids)
                for m_id, m_content in db.execute(
                    f"SELECT id, content FROM memories "
                    f"WHERE id IN ({placeholders}) AND deleted_at IS NULL{tenant_filter}",
                    (*miss_mids, *fetch_tparams),
                ).fetchall():
                    miss_content[m_id] = m_content
            except sqlite3.OperationalError:
                pass
            text_to_encode: list = []
            text_to_indices: list = []
            for m_id, idx_in_items in zip(miss_mids, miss_indices):
                raw_content = miss_content.get(m_id)
                if raw_content is None:
                    continue
                text = _cache_text(raw_content)
                chash = _content_hash(text)
                items[idx_in_items] = (m_id, None, chash)
                text_to_encode.append(text)
                text_to_indices.append(idx_in_items)
            if text_to_encode:
                fresh = None
                if self._should_use_embedding_daemon():
                    fresh = self._encode_via_daemon(text_to_encode)
                if fresh is None and self._ensure_model():
                    try:
                        fresh = self.model.encode(text_to_encode)
                    except Exception as e:
                        fresh = None
                        logger.warning("batch re-encode failed: %s", e)
                if fresh is not None:
                    for k, index_in_items in enumerate(text_to_indices):
                        mid, _old_vec, chash = items[index_in_items]
                        items[index_in_items] = (mid, fresh[k], chash)
                        row_tenant = mem_tenant_by_id.get(mid, effective_tenant)
                        to_save.append((mid, chash, fresh[k], dim, row_tenant))

        # Check if all items have vectors for exact matmul
        valid = [(mid, vec) for mid, vec, _c in items if vec is not None]
        if len(valid) == len(items) and len(valid) > 0:
            vec_matrix = self.np.stack([v for _mid, v in valid])
            sims = vec_matrix @ query_vec  # (n,) — one matmul
            scored = list(zip(sims.tolist(), [mid for mid, _v in valid]))
        else:
            # Score directly using usearch cosine distances
            scored = []
            for mid, vec, _chash in items:
                if vec is not None:
                    sim = float(self.np.dot(vec, query_vec))
                else:
                    dist = mid_to_dist.get(mid, 1.0)
                    sim = 1.0 - dist
                scored.append((sim, mid))

        _allow_writeback = self._can_write_embeddings(db)
        if to_save and _allow_writeback:
            try:
                now = time.time()
                model_rev = self._effective_model_revision()
                with db:
                    if has_emb_tenant:
                        db.executemany(
                            "INSERT OR REPLACE INTO memory_embeddings "
                            "(memory_id, content_hash, embedding, model_revision, dim, updated_at, tenant_id) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?)",
                            [
                                (mid, chash, vec.tobytes(), model_rev, dim, now, row_tid)
                                for mid, chash, vec, dim, row_tid in to_save
                            ],
                        )
                    else:
                        db.executemany(
                            "INSERT OR REPLACE INTO memory_embeddings "
                            "(memory_id, content_hash, embedding, model_revision, dim, updated_at) "
                            "VALUES (?, ?, ?, ?, ?, ?)",
                            [
                                (mid, chash, vec.tobytes(), model_rev, dim, now)
                                for mid, chash, vec, dim, _row_tid in to_save
                            ],
                        )
            except Exception as e:
                if isinstance(e, sqlite3.OperationalError) and ("locked" in str(e).lower() or "busy" in str(e).lower()):
                    logger.debug("failed to write embeddings back (database busy/locked): %s", e)
                else:
                    logger.warning("failed to write embeddings back: %s", e)

        scored.sort(key=lambda x: x[0], reverse=True)
        top_scored = scored[:limit]
        if not top_scored:
            return []
        meta_by_id: dict = {}

        def _fetch_meta(mids: list) -> bool:
            try:
                for mid_chunk in _chunked(mids, _SQL_IN_CHUNK_SIZE):
                    placeholders = ",".join("?" for _ in mid_chunk)
                    for mid, src, tags_json, preview in db.execute(
                        f"SELECT id, source_file, tags, substr(content, 1, 200) "
                        f"FROM memories WHERE id IN ({placeholders}) AND deleted_at IS NULL{tenant_filter}",
                        (*mid_chunk, *fetch_tparams),
                    ).fetchall():
                        meta_by_id[mid] = (src, tags_json, preview)
                return True
            except sqlite3.OperationalError:
                return False

        if not _fetch_meta([mid for _sim, mid in top_scored]):
            return []
        # Backfill from scored[limit:] if any top candidate was concurrently deleted.
        cursor = limit
        while len(meta_by_id) < len(top_scored) and cursor < len(scored):
            needed = len(top_scored) - len(meta_by_id)
            batch_mids = [mid for _sim, mid in scored[cursor : cursor + max(needed, 16)]]
            cursor += len(batch_mids)
            if not _fetch_meta(batch_mids):
                break
        results = []
        for sim, mid in scored:
            m_row = meta_by_id.get(mid)
            if m_row is None:
                continue
            src, tags_json, preview = m_row
            results.append(
                {
                    "id": mid,
                    "source": src,
                    "tags": json.loads(tags_json) if tags_json else [],
                    "score": sim,
                    "preview": preview if preview else "",
                }
            )
            if len(results) >= limit:
                break
        return results

    def _search_full_scan(
        self,
        db,
        query,
        limit,
        category="",
        tags=None,
        source_file="",
        tenant_id=None,
        include_global: bool = False,
    ) -> str | list[dict]:
        """The pre-Sprint-4 search path: encode every memory and dot-product.

        Used as the fallback whenever the index is absent, corrupt, or
        the indexed path returns None. Always enforces explicit tenant filtering.
        """
        use_daemon = self.model is None and self._should_use_embedding_daemon()
        query_vec: Any = None
        if use_daemon:
            np_mod = self._ensure_np()
            query_vec = self._embed_query(
                query, category=category, tags=tags, source_file=source_file
            )
            if query_vec is None:
                return "Embedding model not loaded."
            model_dim = int(query_vec.size)
        else:
            if not self._ensure_model():
                return "Embedding model not loaded."
            np_mod = self.np
            model_dim = int(self.model.dim)
        # Get all memories (the candidate set) scoped to the resolved tenant.
        # Query base `memories` directly because _tenant_where_clause enforces
        # explicit parameterized tenant + include_global filtering without
        # conflicting with the thread-local tenant_memories view.
        effective_tenant = _resolve_tenant_id(db, tenant_id)
        include_global_flag = bool(include_global)
        model_rev = self._effective_model_revision()
        expected_bytes = model_dim * 4

        from infra.db_cache_guard import db_cache_guard_signature

        guard_before = db_cache_guard_signature(db)
        fs_cache_key: tuple[str, int, str, bool, str, int] | None = None
        if guard_before is not None and model_dim > 0:
            resolved_db, disk_sig_before, _tc_before = guard_before
            fs_cache_key = (
                resolved_db,
                disk_sig_before[0],
                effective_tenant,
                include_global_flag,
                model_rev,
                model_dim,
            )
            cached_scan = _full_scan_cache_get(fs_cache_key, disk_sig_before)
            if cached_scan is not None:
                c_mat, c_ids, c_sources, c_tags_raw, c_previews = cached_scan
                if query_vec is None:
                    query_vec = self._embed_query(
                        query, category=category, tags=tags, source_file=source_file
                    )
                if query_vec is None:
                    return "Embedding model not loaded."
                if limit <= 0:
                    return []
                q_vec = np_mod.asarray(query_vec).reshape(-1)
                if q_vec.dtype != np_mod.float64:
                    q_vec = q_vec.astype(np_mod.float32, copy=False)
                top_heap_cached: list[tuple[float, int]] = []
                scores_cached = c_mat @ q_vec
                _push_top_k(top_heap_cached, scores_cached, range(len(c_ids)), limit, np_mod)
                if not top_heap_cached:
                    return []
                top_heap_cached.sort(key=lambda x: (-x[0], -x[1]))
                return [
                    {
                        "id": c_ids[idx],
                        "source": c_sources[idx],
                        "tags": json.loads(c_tags_raw[idx]) if c_tags_raw[idx] else [],
                        "score": score,
                        "preview": c_previews[idx],
                    }
                    for score, neg_idx in top_heap_cached
                    for idx in (-neg_idx,)
                ]

        tenant_clause, tenant_params = _tenant_where_clause(
            "", effective_tenant, include_global
        )
        has_mem_tenant = _table_has_column(db, "memories", "tenant_id")
        has_emb_tenant = _table_has_column(db, "memory_embeddings", "tenant_id")
        mem_select = (
            "SELECT id, content, source_file, tags, tenant_id FROM memories "
            if has_mem_tenant
            else "SELECT id, content, source_file, tags FROM memories "
        )
        rows = db.execute(
            f"{mem_select}"
            f"WHERE deleted_at IS NULL{tenant_clause}",
            tenant_params,
        ).fetchall()
        if not rows:
            return "No memories found."

        # Encode query once upfront so cached embedding blobs can be scored and
        # discarded chunk-by-chunk instead of materializing the full N x dim matrix.
        if query_vec is None:
            query_vec = self._embed_query(query, category=category, tags=tags, source_file=source_file)
        if query_vec is None:
            return "Embedding model not loaded."
        q_vec = np_mod.asarray(query_vec).reshape(-1)
        if q_vec.dtype != np_mod.float64:
            q_vec = q_vec.astype(np_mod.float32, copy=False)

        to_save: list[tuple[str, str, Any, int, str]] = []
        miss_meta: list[tuple[int, str, str, str]] = []
        miss_texts: list[str] = []
        top_heap: list[tuple[float, int]] = []
        can_query_cache = True
        total_rows = len(rows)
        can_cache_scan = (
            fs_cache_key is not None
            and guard_before is not None
            and total_rows <= _FULL_SCAN_CACHE_MAX_ROWS
            and total_rows * expected_bytes <= _FULL_SCAN_CACHE_MAX_BYTES
        )
        cache_blobs: list[bytes] | None = [] if can_cache_scan else None

        for chunk_start in range(0, total_rows, _SCAN_CHUNK_SIZE):
            chunk_rows = rows[chunk_start : chunk_start + _SCAN_CHUNK_SIZE]
            chunk_cached: dict = {}
            if can_query_cache:
                chunk_ids = [r[0] for r in chunk_rows]
                try:
                    for i in range(0, len(chunk_ids), 900):
                        sub_ids = chunk_ids[i : i + 900]
                        ph = ",".join("?" for _ in sub_ids)
                        for mid, chash, emb_blob, rev in db.execute(
                            f"SELECT memory_id, content_hash, embedding, model_revision "
                            f"FROM memory_embeddings WHERE memory_id IN ({ph})",
                            sub_ids,
                        ).fetchall():
                            chunk_cached[mid] = (chash, emb_blob, rev)
                except sqlite3.OperationalError:
                    chunk_cached = {}
                    can_query_cache = False
                    cache_blobs = None

            hit_blobs: list[bytes] = []
            hit_indices: list[int] = []
            for offset, row in enumerate(chunk_rows):
                row_idx = chunk_start + offset
                mid = row[0]
                content = row[1]
                row_tenant = (row[4] if has_mem_tenant and len(row) > 4 and row[4] else effective_tenant)
                text = _cache_text(content)
                chash = _content_hash(text)
                entry = chunk_cached.get(mid)
                if entry is not None and entry[0] == chash and entry[2] == model_rev:
                    blob = entry[1]
                    if isinstance(blob, (bytes, bytearray, memoryview)) and len(blob) == expected_bytes:
                        hit_blobs.append(blob if isinstance(blob, bytes) else bytes(blob))
                        hit_indices.append(row_idx)
                        continue
                cache_blobs = None
                miss_meta.append((row_idx, mid, chash, row_tenant))
                miss_texts.append(text)

            if cache_blobs is not None and hit_blobs:
                cache_blobs.extend(hit_blobs)

            if hit_blobs and limit > 0:
                _score_blob_chunk(
                    np_mod,
                    hit_blobs,
                    hit_indices,
                    q_vec,
                    model_dim,
                    normalize=False,
                    limit=limit,
                    heap=top_heap,
                )

        if miss_texts:
            encoded_via_daemon = None
            if self.model is None and self._should_use_embedding_daemon():
                encoded_via_daemon = self._encode_via_daemon(miss_texts)
            if encoded_via_daemon is not None:
                model_rev = self._effective_model_revision()
                miss_vecs = []
                miss_idx_list = []
                for (row_idx, mid, chash, row_tenant), vec in zip(miss_meta, encoded_via_daemon):
                    miss_vecs.append(vec)
                    miss_idx_list.append(row_idx)
                    to_save.append((mid, chash, vec, int(vec.size), row_tenant))
                if miss_vecs and limit > 0:
                    miss_mat = np_mod.stack(miss_vecs)
                    miss_scores = miss_mat @ q_vec
                    _push_top_k(top_heap, miss_scores, miss_idx_list, limit, np_mod)
            else:
                if not self._ensure_model():
                    return "Embedding model not loaded."
                snap_model, _snap_np = self._acquire_model_snapshot()
                if snap_model is None:
                    return "Embedding model not loaded."
                try:
                    embed_chunk_size = _resolve_bulk_embed_chunk_size()
                    for start in range(0, len(miss_texts), embed_chunk_size):
                        self._touch_last_used()
                        sub_texts = miss_texts[start : start + embed_chunk_size]
                        sub_meta = miss_meta[start : start + embed_chunk_size]
                        try:
                            encoded_batch = snap_model.encode(
                                sub_texts, batch_size=min(128, len(sub_texts))
                            )
                        except TypeError:
                            encoded_batch = snap_model.encode(sub_texts)
                        miss_vecs = []
                        miss_idx_list = []
                        for (row_idx, mid, chash, row_tenant), vec in zip(sub_meta, encoded_batch):
                            miss_vecs.append(vec)
                            miss_idx_list.append(row_idx)
                            to_save.append((mid, chash, vec, model_dim, row_tenant))
                        if miss_vecs and limit > 0:
                            miss_mat = np_mod.stack(miss_vecs)
                            miss_scores = miss_mat @ q_vec
                            _push_top_k(top_heap, miss_scores, miss_idx_list, limit, np_mod)
                finally:
                    self._release_model_snapshot()

        # Best-effort save-back. Wrapped in a single transaction so it's
        # fast; failures here are non-fatal because we already scored the
        # in-memory vectors for this call.
        _allow_writeback = self._can_write_embeddings(db)
        if to_save and _allow_writeback:
            try:
                now = time.time()
                try:
                    db.execute("PRAGMA busy_timeout = 50;")
                except Exception as _wp_exc:
                    logger.warning("_search_full_scan: broad except swallowed: %s", _wp_exc)
                    pass
                try:
                    with db:
                        if has_emb_tenant:
                            db.executemany(
                                "INSERT OR REPLACE INTO memory_embeddings "
                                "(memory_id, content_hash, embedding, model_revision, dim, updated_at, tenant_id) "
                                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                                [
                                    (mid, chash, vec.tobytes(), model_rev, dim, now, row_tid)
                                    for mid, chash, vec, dim, row_tid in to_save
                                ],
                            )
                        else:
                            db.executemany(
                                "INSERT OR REPLACE INTO memory_embeddings "
                                "(memory_id, content_hash, embedding, model_revision, dim, updated_at) "
                                "VALUES (?, ?, ?, ?, ?, ?)",
                                [
                                    (mid, chash, vec.tobytes(), model_rev, dim, now)
                                    for mid, chash, vec, dim, _row_tid in to_save
                                ],
                            )
                finally:
                    try:
                        db.execute("PRAGMA busy_timeout = 30000;")
                    except Exception as _wp_exc:
                        logger.warning("_search_full_scan: broad except swallowed: %s", _wp_exc)
                        pass
            except Exception as e:
                if isinstance(e, sqlite3.OperationalError) and ("locked" in str(e).lower() or "busy" in str(e).lower()):
                    logger.debug("failed to write embeddings back (database busy/locked): %s", e)
                else:
                    logger.warning("failed to write embeddings back: %s", e)

        if (
            not miss_texts
            and not to_save
            and cache_blobs is not None
            and fs_cache_key is not None
            and guard_before is not None
            and len(cache_blobs) == total_rows
        ):
            guard_after = db_cache_guard_signature(db)
            if (
                guard_after is not None
                and guard_after[1] == guard_before[1]
                and guard_after[2] == guard_before[2]
            ):
                cache_mat = np_mod.frombuffer(
                    b"".join(cache_blobs), dtype=np_mod.float32
                ).reshape(total_rows, model_dim)
                cache_mat.setflags(write=False)
                _full_scan_cache_put(
                    fs_cache_key,
                    guard_before[1],
                    cache_mat,
                    tuple(r[0] for r in rows),
                    tuple(r[2] for r in rows),
                    tuple(r[3] for r in rows),
                    tuple(r[1][:200] if r[1] else "" for r in rows),
                )

        if not top_heap:
            return []

        top_heap.sort(key=lambda x: (-x[0], -x[1]))

        results = []
        for score, neg_idx in top_heap:
            row = rows[-neg_idx]
            results.append(
                {
                    "id": row[0],
                    "source": row[2],
                    "tags": json.loads(row[3]) if row[3] else [],
                    "score": score,
                    "preview": row[1][:200] if row[1] else "",
                }
            )
        return results

    def search_by_vector(
        self,
        query_vec,
        db_path,
        limit=5,
        db=None,
        tenant_id: str | None = None,
        include_global: bool = False,
    ) -> list[dict] | str:
        """Search by vector directly (no text encoding needed).

        Uses the usearch index (with ANN + FP32 rerank) when available.
        Falls back to a tenant-scoped full scan if the index is missing or corrupt.
        """
        from infra._lazy_imports import connection_pool

        self._ensure_np()
        own_db = False
        effective_tenant = _resolve_tenant_id(db, tenant_id)
        if db is None:
            db = connection_pool.get(str(db_path), timeout=30.0, tenant_id=effective_tenant)
            own_db = True

        try:
            if own_db:
                db.execute("PRAGMA busy_timeout = 30000;")
            effective_tenant = _resolve_tenant_id(db, tenant_id)
            idx, meta = self._load_vec_index(db_path, db)
            if idx is not None and meta is not None and meta.get("n_vectors", 0) > 0:
                try:
                    ann_k = min(200, meta["n_vectors"])
                    matches = idx.search(query_vec, ann_k, threads=1)
                    candidate_keys = [int(k) for k in matches.keys.tolist()]
                except Exception:
                    logger.warning("Failed to search vec index")
                    candidate_keys = []

                key_to_mid = {}
                if candidate_keys:
                    placeholders = ",".join("?" for _ in candidate_keys)
                    try:
                        rows = db.execute(
                            f"SELECT key, memory_id FROM memory_vec_keys "
                            f"WHERE key IN ({placeholders})",
                            candidate_keys,
                        ).fetchall()
                    except sqlite3.OperationalError:
                        rows = []
                    key_to_mid = {int(k): mid for k, mid in rows}

                candidate_mids = []
                seen = set()
                for k in candidate_keys:
                    mid = key_to_mid.get(k)
                    if mid and mid not in seen:
                        seen.add(mid)
                        candidate_mids.append(mid)

                if candidate_mids:
                    placeholders = ",".join("?" for _ in candidate_mids)
                    tenant_filter, fetch_tparams = _tenant_where_clause(
                        "", effective_tenant, include_global
                    )
                    mem_rows = db.execute(
                        f"SELECT id, content, source_file, tags FROM memories "
                        f"WHERE id IN ({placeholders}) AND deleted_at IS NULL{tenant_filter}",
                        (*candidate_mids, *fetch_tparams),
                    ).fetchall()
                    mem_by_id = {r[0]: r for r in mem_rows}
                    if not mem_by_id:
                        return []

                    cached = {}
                    allowed_mids = list(mem_by_id.keys())
                    emb_placeholders = ",".join("?" for _ in allowed_mids)
                    try:
                        for mid, chash, emb_blob, rev in db.execute(
                            f"SELECT memory_id, content_hash, embedding, model_revision "
                            f"FROM memory_embeddings WHERE memory_id IN ({emb_placeholders})",
                            allowed_mids,
                        ).fetchall():
                            cached[mid] = (chash, emb_blob, rev)
                    except sqlite3.OperationalError:
                        cached = {}

                    dim = meta["dim"]
                    valid = []
                    for mid in candidate_mids:
                        row = mem_by_id.get(mid)
                        if row is None:
                            continue
                        entry = cached.get(mid)
                        if entry is not None:
                            try:
                                v = self.np.frombuffer(entry[1], dtype=self.np.float32)
                                if v.size == dim:
                                    valid.append((row, v))
                            except Exception:
                                logger.warning(
                                    "Failed to decode cached vector for rerank"
                                )

                    if valid:
                        vec_matrix = self.np.stack([v for _row, v in valid])
                        sims = vec_matrix @ query_vec
                        valid = [(sims[i], row) for i, (row, _) in enumerate(valid)]
                        valid.sort(key=lambda x: x[0], reverse=True)
                        results = []
                        for sim, row in valid[:limit]:
                            results.append(
                                {
                                    "id": row[0],
                                    "source": row[2],
                                    "tags": json.loads(row[3]) if row[3] else [],
                                    "score": sim,
                                    "preview": row[1][:200] if row[1] else "",
                                }
                            )
                        return results
            return self._search_full_scan_memories(
                db,
                query_vec,
                limit,
                tenant_id=effective_tenant,
                include_global=include_global,
            )
        finally:
            if own_db:
                from infra._lazy_imports import safe_close_db

                safe_close_db(db)

    def _search_full_scan_memories(
        self,
        db,
        query_vec,
        limit,
        tenant_id: str | None = None,
        include_global: bool = False,
    ) -> list[dict]:
        """Fallback: scan tenant-scoped memory_embeddings and compute cosine similarity."""
        self._ensure_np()
        effective_tenant = _resolve_tenant_id(db, tenant_id)
        tenant_clause, tenant_params = _tenant_where_clause(
            "m", effective_tenant, include_global
        )
        try:
            rows = db.execute(
                f"SELECT me.memory_id, me.embedding "
                f"FROM memory_embeddings me "
                f"JOIN memories m ON m.id = me.memory_id "
                f"WHERE m.deleted_at IS NULL{tenant_clause} "
                f"LIMIT 500",
                tenant_params,
            ).fetchall()
        except sqlite3.OperationalError:
            return []
        if not rows or limit <= 0:
            return []
        np_mod = self.np
        q_vec = np_mod.asarray(query_vec).reshape(-1)
        if q_vec.size == 0:
            return []
        norm_q = float(np_mod.linalg.norm(q_vec))
        if not math.isfinite(norm_q) or norm_q < 1e-8:
            return []
        if q_vec.dtype != np_mod.float64:
            q_vec = q_vec.astype(np_mod.float32, copy=False)
        dim = int(q_vec.size)
        expected_bytes = dim * 4
        top_heap: list[tuple[float, int]] = []
        chunk_blobs: list[bytes] = []
        chunk_indices: list[int] = []
        for idx, (mid, blob) in enumerate(rows):
            if not isinstance(blob, (bytes, bytearray, memoryview)) or len(blob) != expected_bytes:
                logger.warning("Skipping embedding with invalid size for memory %s", mid)
                continue
            chunk_blobs.append(blob if isinstance(blob, bytes) else bytes(blob))
            chunk_indices.append(idx)
            if len(chunk_blobs) >= _SCAN_CHUNK_SIZE:
                _score_blob_chunk(
                    np_mod,
                    chunk_blobs,
                    chunk_indices,
                    q_vec,
                    dim,
                    normalize=True,
                    norm_q=norm_q,
                    limit=limit,
                    heap=top_heap,
                )
                chunk_blobs = []
                chunk_indices = []
        if chunk_blobs:
            _score_blob_chunk(
                np_mod,
                chunk_blobs,
                chunk_indices,
                q_vec,
                dim,
                normalize=True,
                norm_q=norm_q,
                limit=limit,
                heap=top_heap,
            )
        top_heap.sort(key=lambda x: (-x[0], -x[1]))
        return [
            {"id": rows[-neg_idx][0], "score": score, "preview": ""}
            for score, neg_idx in top_heap
        ]

    def search(
        self,
        query,
        db_path,
        limit=5,
        category="",
        tags=None,
        source_file="",
        tenant_id=None,
        include_global: bool = False,
    ) -> str | list[dict]:
        if not self._should_use_embedding_daemon() and not self._ensure_model():
            return "Embedding search unavailable. Install model2vec: pip install model2vec numpy"

        from infra.memory_common import connection_pool

        tags_tuple = tuple(tags or [])
        if tenant_id is not None:
            effective_tenant = _resolve_tenant_id(None, tenant_id)
            _cache_extras = (
                category,
                tags_tuple,
                source_file,
                effective_tenant,
                bool(include_global),
            )
            cache_key = (str(db_path), query, limit, _cache_extras)
            cached = _vec_cache_get(cache_key)
            if cached is not None:
                return cached
            db = connection_pool.get(str(db_path), timeout=30.0, tenant_id=effective_tenant)
        else:
            # When tenant_id is omitted, check out db first so SELECT tenant_id()
            # on a nested same-thread connection informs the cache key.
            db = connection_pool.get(str(db_path), timeout=30.0, tenant_id=None)

        try:
            if tenant_id is None:
                effective_tenant = _resolve_tenant_id(db, None)
                _cache_extras = (
                    category,
                    tags_tuple,
                    source_file,
                    effective_tenant,
                    bool(include_global),
                )
                cache_key = (str(db_path), query, limit, _cache_extras)
                cached = _vec_cache_get(cache_key)
                if cached is not None:
                    return cached
            db.execute("PRAGMA busy_timeout = 30000;")
            # Try the indexed path first. Any failure inside
            # _search_via_index returns None, which we treat as
            # "fall back to full scan".
            idx, meta = self._load_vec_index(db_path, db)
            if idx is not None and meta is not None and meta.get("n_vectors", 0) > 0:
                try:
                    indexed_result = self._search_via_index(
                        idx,
                        meta,
                        db,
                        query,
                        limit,
                        category=category,
                        tags=tags,
                        source_file=source_file,
                        tenant_id=effective_tenant,
                        include_global=include_global,
                        db_path=db_path,
                    )
                    if indexed_result is not None:
                        self._arc_track_hits(indexed_result, db_path)
                        _vec_cache_put(cache_key, indexed_result)
                        return indexed_result
                except Exception as e:
                    logger.warning(
                        "indexed search failed, falling back to full scan: %s", e
                    )
            result = self._search_full_scan(
                db,
                query,
                limit,
                category=category,
                tags=tags,
                source_file=source_file,
                tenant_id=effective_tenant,
                include_global=include_global,
            )
            if isinstance(result, list):
                self._arc_track_hits(result, db_path)
            _vec_cache_put(cache_key, result)
            return result
        finally:
            from infra.memory_common import safe_close_db

            safe_close_db(db)

    def _arc_track_hits(self, results: str | list, db_path) -> None:
        """Buffer embedding-search hits for batched async ARC persistence.

        Avoids 80-160 synchronous SQLite write transactions per search (P-004).
        Call ``infra.arc_cache.flush_arc_hits()`` to drain immediately.
        """
        if not results:
            return
        try:
            from infra.db import _local_state
            if getattr(_local_state, "in_save_pipeline", False):
                return

            from infra.arc_cache import enqueue_arc_hits

            mids = [
                r["id"]
                for r in results
                if isinstance(r, dict) and r.get("id")
            ]
            if mids:
                enqueue_arc_hits(db_path, mids)
        except Exception as e:
            logger.debug("ARC hit-tracking skipped: %s", e)


    def index_chunk_embeddings_batch(self, db, chunks: list[dict]) -> int:
        if not chunks:
            return 0
        use_daemon = self.model is None and self._should_use_embedding_daemon()
        model: Any = None
        held_snapshot = False
        if not use_daemon:
            if not self._ensure_model():
                return 0
            model, _np_mod = self._acquire_model_snapshot()
            held_snapshot = True
            if model is None:
                self._release_model_snapshot()
                return 0
        sp_name: str | None = None
        try:
            if not use_daemon and not _can_write_model_embeddings(db, model):
                return 0
            outer_chunk_size = _resolve_bulk_embed_chunk_size()
            now = time.time()
            model_rev = self._effective_model_revision()
            total_written = 0
            sp_candidate = f"_chunk_emb_batch_{id(chunks) & 0xFFFFFFFF:x}"
            try:
                db.execute(f"SAVEPOINT {sp_candidate}")
                sp_name = sp_candidate
            except Exception:
                sp_name = None
            for chunk_batch in _chunked(chunks, outer_chunk_size):
                self._touch_last_used()
                texts = [_chunk_cache_text(c["content"]) for c in chunk_batch]
                chashes = [_chunk_content_hash(t) for t in texts]
                if use_daemon:
                    vecs = self._encode_via_daemon(texts)
                    if vecs is None:
                        if not self._ensure_model():
                            break
                        model, _np_mod = self._acquire_model_snapshot()
                        held_snapshot = True
                        if model is None or not _can_write_model_embeddings(db, model):
                            break
                        use_daemon = False
                        try:
                            vecs = model.encode(
                                texts, batch_size=min(128, len(texts))
                            )
                        except TypeError:
                            vecs = model.encode(texts)
                    else:
                        if not self._can_write_embeddings(db):
                            if sp_name is not None:
                                db.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                                db.execute(f"RELEASE SAVEPOINT {sp_name}")
                                sp_name = None
                            return 0
                    model_rev = self._effective_model_revision()
                else:
                    try:
                        vecs = model.encode(
                            texts, batch_size=min(128, len(texts))
                        )
                    except TypeError:
                        vecs = model.encode(texts)
                rows = [
                    (
                        c.get("chunk_id"),
                        c["parent_id"],
                        ch,
                        vec.tobytes(),
                        model_rev,
                        int(vec.size),
                        now,
                    )
                    for c, ch, vec in zip(chunk_batch, chashes, vecs)
                ]
                db.executemany(
                    "INSERT OR REPLACE INTO memory_chunk_embeddings "
                    "(chunk_id, parent_id, content_hash, embedding, model_revision, dim, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    rows,
                )
                total_written += len(rows)
            if sp_name is not None:
                db.execute(f"RELEASE SAVEPOINT {sp_name}")
                sp_name = None
            return total_written
        except Exception as e:
            if sp_name is not None:
                try:
                    db.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                    db.execute(f"RELEASE SAVEPOINT {sp_name}")
                except Exception:
                    pass
            logger.warning("index_chunk_embeddings_batch failed: %s", e)
            return 0
        finally:
            if held_snapshot:
                self._release_model_snapshot()

    def _load_chunk_vec_index(self, db_path, db) -> tuple[Any, dict | None] | tuple[None, None]:
        cache_key = str(db_path)
        try:
            row = db.execute(
                "SELECT n_vectors, dim, metric, quantization, connectivity, "
                "       expansion_add, expansion_search, built_at, length(index_blob) "
                "FROM memory_chunk_vec_idx WHERE id=1"
            ).fetchone()
        except sqlite3.OperationalError:
            return None, None
        if row is None:
            return None, None
        (n_vectors, dim, metric, qdtype, connectivity, exp_add, exp_s, built_at, blob_len) = row
        meta = {
            "n_vectors": n_vectors, "dim": dim, "metric": metric,
            "quantization": qdtype, "connectivity": connectivity,
            "expansion_add": exp_add, "expansion_search": exp_s,
            "built_at": built_at, "blob_len": blob_len,
        }
        cached = self._index_cache_get(self._chunk_index_cache, cache_key)
        if cached is not None and cached[1]["built_at"] == built_at and cached[1]["blob_len"] == blob_len:
            return cast(tuple[Any, dict[Any, Any] | None], cached)
        if self.model is not None and dim != int(self.model.dim):
            return None, None
        try:
            blob = db.execute("SELECT index_blob FROM memory_chunk_vec_idx WHERE id=1").fetchone()[0]
            from infra.vector_store import _sidecar_dir_for_db, load_usearch_index_with_mmap

            idx = load_usearch_index_with_mmap(
                blob,
                ndim=dim,
                metric=metric,
                dtype=qdtype,
                connectivity=connectivity,
                expansion_add=exp_add,
                expansion_search=exp_s,
                sidecar_dir=_sidecar_dir_for_db(db_path),
                prefix="chunk",
                db_path=db_path,
            )
        except Exception as e:
            logger.warning("chunk usearch index load failed for %s: %s", db_path, e)
            return None, None
        self._index_cache_put(self._chunk_index_cache, cache_key, (idx, meta), self._chunk_index_cache_max)
        return idx, meta

    def _search_chunks_via_index(
        self,
        idx,
        meta,
        db,
        query,
        limit,
        category="",
        tags=None,
        source_file="",
        tenant_id: str | None = None,
        include_global: bool = False,
    ) -> list[dict] | None:
        if not self._should_use_embedding_daemon() and not self._ensure_model():
            return None
        raw_metric = meta.get("metric")
        metric = "cos" if raw_metric is None else str(raw_metric).strip().lower()
        if metric not in ("cos", "cosine"):
            return None
        n_vectors = meta["n_vectors"]
        if n_vectors == 0:
            return []
        ann_k = min(200, n_vectors)
        query_vec = self._embed_query(query, category=category, tags=tags, source_file=source_file)
        if query_vec is None:
            return None

        # Catch model_id drift on the very first daemon-proxied query (before _load_vec_index knew it).
        stored_model_id = meta.get("model_id") or ""
        daemon_model_id = getattr(self, "_model_id", None) or ""
        if stored_model_id and daemon_model_id and stored_model_id != daemon_model_id:
            logger.warning(
                "vec index model_id drift after daemon query: stored=%r current=%r — index invalidated",
                stored_model_id,
                daemon_model_id,
            )
            return None
        try:
            matches = idx.search(query_vec, ann_k, threads=1)
        except Exception as e:
            logger.warning("chunk usearch search failed: %s", e)
            return None
        candidate_keys = [int(k) for k in matches.keys.tolist()]
        if not candidate_keys:
            return []
        effective_tenant = _resolve_tenant_id(db, tenant_id)
        tenant_clause, tenant_params = _tenant_where_clause(
            "m", effective_tenant, include_global
        )
        placeholders = ",".join("?" for _ in candidate_keys)
        try:
            rows = db.execute(
                f"SELECT k.key, k.chunk_id, k.parent_id "
                f"FROM memory_chunk_vec_keys k "
                f"CROSS JOIN memories m ON m.id = k.parent_id "
                f"WHERE k.key IN ({placeholders}) AND m.deleted_at IS NULL{tenant_clause}",
                (*candidate_keys, *tenant_params),
            ).fetchall()
        except sqlite3.OperationalError:
            return None
        key_map = {int(r[0]): {"chunk_id": r[1], "parent_id": r[2]} for r in rows}
        mid_scores: dict = {}
        for index_in_matches, k in enumerate(candidate_keys):
            entry = key_map.get(k)
            if entry is None:
                continue
            parent_id = entry["parent_id"]
            # usearch returns cosine distance (0 = identical, 2 = opposite);
            # convert to cosine similarity so higher score means closer match,
            # matching _search_via_index and _search_chunks_full_scan.
            dist = float(matches.distances[index_in_matches])
            if not math.isfinite(dist):
                continue
            score = max(-1.0, min(1.0, 1.0 - dist))
            if parent_id not in mid_scores or score > mid_scores[parent_id]["score"]:
                mid_scores[parent_id] = {"parent_id": parent_id, "score": score, "chunk_id": entry["chunk_id"]}
        ranked = sorted(mid_scores.values(), key=lambda x: x["score"], reverse=True)[:limit]
        return ranked

    def _search_chunks_full_scan(
        self,
        db,
        query,
        limit,
        category="",
        tags=None,
        source_file="",
        tenant_id: str | None = None,
        include_global: bool = False,
    ) -> list[dict]:
        # Short-circuit empty memory_chunk_embeddings before model load or
        # the 3-table 120k join.
        try:
            if db.execute("SELECT 1 FROM memory_chunk_embeddings LIMIT 1").fetchone() is None:
                return []
        except sqlite3.OperationalError:
            return []
        if not self._should_use_embedding_daemon() and not self._ensure_model():
            return []
        np_mod = self._ensure_np()
        effective_tenant = _resolve_tenant_id(db, tenant_id)
        tenant_clause, tenant_params = _tenant_where_clause(
            "m", effective_tenant, include_global
        )
        try:
            rows = db.execute(
                f"SELECT mc.chunk_id, mc.parent_id, mc.embedding "
                f"FROM memory_chunk_embeddings mc "
                f"JOIN memory_chunks ck ON ck.id = mc.chunk_id "
                f"JOIN memories m ON m.id = mc.parent_id "
                f"WHERE m.deleted_at IS NULL{tenant_clause}",
                tenant_params,
            ).fetchall()
        except sqlite3.OperationalError:
            return []
        if not rows:
            return []
        query_vec = self._embed_query(query, category=category, tags=tags, source_file=source_file)
        if query_vec is None:
            return []
        dim_val = int(query_vec.size)
        mid_scores: dict = {}
        for chunk_id, parent_id, emb_blob in rows:
            try:
                vec = np_mod.frombuffer(emb_blob, dtype=np_mod.float32)
                if vec.size != dim_val:
                    continue
                score = float(np_mod.dot(vec, query_vec))
                if parent_id not in mid_scores or score > mid_scores[parent_id]["score"]:
                    mid_scores[parent_id] = {"parent_id": parent_id, "score": score, "chunk_id": chunk_id}
            except Exception as _wp_exc:
                logger.warning("_search_chunks_full_scan: broad except swallowed: %s", _wp_exc)
                continue
        ranked = sorted(mid_scores.values(), key=lambda x: x["score"], reverse=True)[:limit]
        return ranked

    def search_chunks(
        self,
        db,
        query,
        limit=5,
        db_path=None,
        tenant_id: str | None = None,
        include_global: bool = False,
    ) -> list[dict]:
        from infra.memory_common import connection_pool as _cp
        _path = Path(db_path) if db_path else None
        if _path is None:
            try:
                from infra.memory_config import get_memory_paths
                _, local_mem, _ = get_memory_paths()
                _path = local_mem / "memory.db"
            except Exception as _wp_exc:
                logger.warning("search_chunks: broad except swallowed: %s", _wp_exc)
                _path = Path("memory/memory.db")
        _db = db
        own_db = False
        effective_tenant = _resolve_tenant_id(_db, tenant_id)
        if _db is None:
            _db = _cp.get(str(_path), timeout=30.0, tenant_id=effective_tenant)
            own_db = True
        try:
            if own_db:
                _db.execute("PRAGMA busy_timeout = 30000;")
            effective_tenant = _resolve_tenant_id(_db, tenant_id)
            if not self._CHUNK_SEARCH_ENABLED:
                return self._search_chunks_full_scan(
                    _db,
                    query,
                    limit,
                    tenant_id=effective_tenant,
                    include_global=include_global,
                )
            idx, meta = self._load_chunk_vec_index(_path, _db)
            if idx is not None and meta is not None and meta.get("n_vectors", 0) > 0:
                result = self._search_chunks_via_index(
                    idx,
                    meta,
                    _db,
                    query,
                    limit,
                    tenant_id=effective_tenant,
                    include_global=include_global,
                )
                if result is not None:
                    return result
            return self._search_chunks_full_scan(
                _db,
                query,
                limit,
                tenant_id=effective_tenant,
                include_global=include_global,
            )
        finally:
            if own_db:
                from infra.memory_common import safe_close_db
                safe_close_db(_db)


# ---------------------------------------------------------------------------
# Chunk-level helpers (module-level)
# ---------------------------------------------------------------------------

_CHUNK_MAX_SIZE = 500
_CHUNK_OVERLAP = 50


def chunk_memory(content: str, max_chunk_size: int = 500, overlap: int = 50) -> list[dict]:
    """Split content into paragraph-level chunks for multi-vector retrieval."""
    if not content:
        return []
    max_cs = max(100, max_chunk_size)
    ov = max(0, min(overlap, max_cs // 5))
    paras = [p for p in content.split("\n\n") if p.strip()]
    chunks: list[dict] = []
    buf = ""
    b_start = 0
    cidx = 0
    cursor = 0
    for para in paras:
        p_start = cursor
        p_end = cursor + len(para)
        candidate = buf + ("\n\n" if buf else "") + para
        if buf and len(candidate) > max_cs and len(buf) >= max_cs // 4:
            end = b_start + len(buf)
            chunks.append(
                {"content": buf, "chunk_idx": cidx, "start_offset": b_start, "end_offset": end}
            )
            cidx += 1
            if ov > 0 and len(buf) > ov:
                b_start = end - ov
                buf = buf[-ov:] + "\n\n"
            else:
                b_start = p_start
                buf = ""
        buf += ("\n\n" if buf else "") + para
        cursor = p_end + 2
    if buf:
        end = b_start + len(buf)
        chunks.append(
            {"content": buf, "chunk_idx": cidx, "start_offset": b_start, "end_offset": end}
        )
    if not chunks and content:
        chunks.append(
            {"content": content, "chunk_idx": 0, "start_offset": 0, "end_offset": len(content)}
        )
    return chunks


def _chunk_cache_text(content: str) -> str:
    if not content:
        return ""
    return unicodedata.normalize("NFKC", content[:500])


def _chunk_content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Process-wide singleton
# ---------------------------------------------------------------------------
# Process-wide singleton
# ---------------------------------------------------------------------------
# Loading StaticModel takes ~700ms cold, so we lazily cache one instance per
# process and hand it out to every caller. The double-checked locking
# pattern below is safe under concurrent first-callers and cheap on the
# hot path (a single None-check on subsequent calls).
_es_singleton: Optional[EmbeddingSearch] = None
_es_singleton_lock = threading.Lock()
_idle_sweeper_started = False
_idle_sweeper_lock = threading.Lock()
_idle_sweeper_stop = threading.Event()
_idle_sweeper_atexit_registered = False


def _stop_idle_model_sweeper() -> None:
    """Signal the idle model sweeper daemon thread to exit cleanly."""
    _idle_sweeper_stop.set()


def unload_idle_models(
    idle_seconds: float | None = None,
    now: float | None = None,
) -> dict[str, bool | int]:
    """Evict idle cached ML models across all already-imported loader modules.

    Never imports heavy ML modules just to check them; inspects ``sys.modules``
    only. Passing explicit ``idle_seconds`` and ``now`` makes eviction
    deterministically testable without sleeping.
    """
    ttl = _resolve_idle_unload_seconds() if idle_seconds is None else float(idle_seconds)
    current = time.monotonic() if now is None else now
    results: dict[str, bool | int] = {
        "embedding": False,
        "reranker": False,
        "ce_chunk": False,
        "splade": False,
        "colbert": False,
        "spacy": False,
        "onnx_sessions": 0,
    }
    if ttl <= 0:
        return results

    with _es_singleton_lock:
        es = _es_singleton
    if es is not None:
        results["embedding"] = es.unload_if_idle(idle_seconds=ttl, now=current)

    for key, mod_name, fn_name in (
        ("reranker", "infra.reranker", "unload_idle_reranker"),
        ("ce_chunk", "search.rerankers", "unload_idle_ce_chunk_model"),
        ("splade", "infra.splade_encoder", "unload_idle_splade_model"),
        ("colbert", "infra.colbert_encoder", "unload_idle_colbert_model"),
        ("spacy", "knowledge_graph.ner_spacy", "unload_idle_spacy_model"),
        ("onnx_sessions", "skill_extractor", "unload_idle_onnx_sessions"),
    ):
        mod = sys.modules.get(mod_name)
        if mod is None:
            continue
        fn = getattr(mod, fn_name, None)
        if fn is None:
            continue
        try:
            results[key] = fn(idle_seconds=ttl, now=current)
        except Exception as exc:
            logger.debug("unload_idle_models(%s) failed: %s", key, exc)

    return results


def _start_idle_model_sweeper_if_needed() -> None:
    """Start a lightweight daemon thread to evict idle models periodically.

    Disabled under pytest or when ``MEMORY_DISABLE_IDLE_SWEEPER`` is truthy
    so tests stay deterministic and thread-free. Uses a ``threading.Event``
    signaled via ``atexit`` so shutdown exits promptly without sleeping.
    """
    global _idle_sweeper_started, _idle_sweeper_atexit_registered
    if (
        "pytest" in sys.modules
        or "PYTEST_CURRENT_TEST" in os.environ
        or os.environ.get("MEMORY_DISABLE_IDLE_SWEEPER", "").strip().lower()
        in ("1", "true", "yes", "on")
    ):
        return
    ttl = _resolve_idle_unload_seconds()
    if ttl <= 0:
        return
    with _idle_sweeper_lock:
        if _idle_sweeper_started:
            return
        _idle_sweeper_stop.clear()
        _idle_sweeper_started = True
        if not _idle_sweeper_atexit_registered:
            atexit.register(_stop_idle_model_sweeper)
            _idle_sweeper_atexit_registered = True

    def _sweep_loop() -> None:
        cur_ttl = _resolve_idle_unload_seconds()
        sleep_s = 60.0 if cur_ttl <= 0 else max(10.0, min(60.0, cur_ttl / 4.0))
        while not _idle_sweeper_stop.wait(timeout=sleep_s):
            try:
                unload_idle_models()
            except Exception as exc:
                logger.debug("idle model sweeper error: %s", exc)
            cur_ttl = _resolve_idle_unload_seconds()
            sleep_s = 60.0 if cur_ttl <= 0 else max(10.0, min(60.0, cur_ttl / 4.0))

    t = threading.Thread(target=_sweep_loop, name="model-idle-eviction", daemon=True)
    t.start()


def get_embedding_search() -> EmbeddingSearch:
    """Return the process-wide EmbeddingSearch singleton.

    The first call loads the model (~700ms cold, <50ms warm). Every
    subsequent call is a near-free None-check on the module global.

    Thread-safe: concurrent first-callers are serialized by a Lock and
    all observe the same instance.
    """
    global _es_singleton
    if _es_singleton is None:
        with _es_singleton_lock:
            if _es_singleton is None:
                _es_singleton = EmbeddingSearch()
    return _es_singleton


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: embedding_search.py <query> [limit]")
        sys.exit(1)

    query = sys.argv[1]
    limit = int(sys.argv[2]) if len(sys.argv) > 2 else 5

    db_env = os.environ.get("MEMORY_DB_PATH")
    if db_env:
        db_path = Path(db_env)
    else:
        from infra.memory_config import get_memory_paths

        _, local_mem, _ = get_memory_paths()
        db_path = local_mem / "memory.db"

    searcher = EmbeddingSearch()
    results = searcher.search(query, db_path, limit)

    if isinstance(results, str):
        logger.info(results)
    else:
        logger.info("Semantic search results for: '%s' (Top %d)", query, len(results))
        logger.info("=" * 80)
        for i, r in enumerate(results, 1):
            logger.info("[%d] %s  (Score: %.4f)", i, r['id'], r['score'])
            logger.info("    Source: memory/%s", r['source'])
            logger.info("    Tags: %s", ', '.join(r['tags']))
            logger.info("-" * 80)


from infra.memory_common import make_lazy_getattr

__getattr__ = make_lazy_getattr({"_CONTEXTUAL_ENABLED": "contextual_retrieval"})
