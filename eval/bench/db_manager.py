"""Database manager for benchmark test instances with SHA-256 content-addressed caching.

Supports two explicit ingestion modes:
  - ``fast_fixture``: direct batch SQL + ``populate_eval_memory_indexes_batch`` (no
    ``max_kg_facts`` silent truncation). Clearly labeled in receipts.
  - ``save_memory``: routes every write through ``save.pipeline.save_memory`` so
    benchmarks exercise the real production write path, saga, and index hooks.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import logging
import shutil
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Sequence

from .protocol import BenchmarkSession

logger = logging.getLogger(__name__)

BENCH_ROOT = Path(__file__).resolve().parent.parent
REPO_ROOT = BENCH_ROOT.parent
CACHE_DIR = BENCH_ROOT / ".cache" / "dbs"
VALID_INGESTION_MODES = ("fast_fixture", "save_memory")
_INGEST_CODE_FILES = (
    "eval/_fixtures.py",
    "eval/bench/db_manager.py",
    "search/chunk_index.py",
    "search/colbert_index.py",
    "search/splade_index.py",
    "infra/embedding_search.py",
    "infra/db_migrations.py",
    "save/pipeline.py",
    "rebuild_vec_index.py",
    "fact/fact_extract.py",
    "knowledge_graph/kg_extract.py",
)


def _get_ingest_code_hash() -> str:
    """Return SHA-256 digest of ingestion/indexer source files (ignores unrelated commits)."""
    hasher = hashlib.sha256()
    for rel in _INGEST_CODE_FILES:
        path = REPO_ROOT / rel
        hasher.update(rel.encode("utf-8"))
        hasher.update(b"\0")
        if path.is_file():
            hasher.update(path.read_bytes())
        hasher.update(b"\0")
    return hasher.hexdigest()


def _get_schema_version() -> int:
    """Return authoritative SCHEMA_VERSION from infra.migration_runner (fail closed)."""
    from infra.migration_runner import SCHEMA_VERSION

    return int(SCHEMA_VERSION)


def _get_git_sha() -> str:
    """Return current HEAD commit SHA (or 'unknown' if git is unavailable)."""
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=str(REPO_ROOT),
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        )
        return out.strip()
    except Exception as exc:
        logger.debug("Unable to read git SHA for benchmark cache key: %s", exc)
        return "unknown"


def _get_default_model_id() -> str:
    """Return configured embedding model identifier for cache keying."""
    import os

    env_model = os.environ.get("MEMORY_EMBEDDING_MODEL_ID")
    if env_model:
        return env_model
    try:
        from config import get_config

        cfg = get_config()
        model = getattr(cfg, "embedding_model_id", None)
        if model:
            return str(model)
    except Exception as exc:
        logger.warning("Failed to read embedding_model_id from config.get_config(): %s", exc)
        raise RuntimeError(
            "Unable to determine embedding_model_id for benchmark cache key"
        ) from exc
    return "default"


def _get_default_chunker_cfg() -> str:
    """Return canonical chunker config fingerprint for cache keying."""
    try:
        import search.chunk_index as chunk_mod

        chunk_size = getattr(chunk_mod, "CHUNK_SIZE", None)
        chunk_overlap = getattr(chunk_mod, "CHUNK_OVERLAP", None)
        if chunk_size is not None or chunk_overlap is not None:
            return f"size={chunk_size}:overlap={chunk_overlap}"
    except Exception as exc:
        logger.debug("Unable to read chunker config for cache key: %s", exc)
    return "default"


def _get_default_splade_enabled() -> bool:
    """Return configured search.splade_enabled flag for benchmark cache keying."""
    try:
        from infra.config import get_config

        return bool(getattr(getattr(get_config(), "search", None), "splade_enabled", False))
    except Exception as exc:
        logger.debug("Unable to read splade_enabled for cache key: %s", exc)
        return False


def _load_fixture_helpers() -> tuple[Callable[..., Any], Callable[..., Any]]:
    """Import fixture bootstrap and batch-indexing helpers from either import root."""
    try:
        fixtures_mod = importlib.import_module("eval._fixtures")
    except ImportError:
        fixtures_mod = importlib.import_module("_fixtures")
    return fixtures_mod.bootstrap_temp_db_clean, fixtures_mod.populate_eval_memory_indexes_batch


def compute_content_hash(sessions: Sequence[BenchmarkSession]) -> str:
    """Compute canonical SHA-256 hash over sorted session records."""
    hasher = hashlib.sha256()
    canonical = sorted(
        (
            s.tenant_id or "",
            s.session_id,
            s.category,
            tuple(sorted(str(t) for t in s.tags)),
            s.timestamp,
            s.content,
        )
        for s in sessions
    )
    for row in canonical:
        hasher.update(json.dumps(row, ensure_ascii=False).encode("utf-8"))
        hasher.update(b"\n")
    return hasher.hexdigest()


def compute_cache_key(
    sessions: Sequence[BenchmarkSession],
    tenant_id: str = "",
    *,
    git_sha: str | None = None,
    ingest_code_hash: str | None = None,
    schema_version: int | None = None,
    model_id: str | None = None,
    chunker_cfg: str | None = None,
    ingestion_mode: str = "fast_fixture",
    splade_enabled: bool | None = None,
) -> str:
    """Compute full SHA-256 cache key over ingestion code, schema, model, chunker, and content.

    When callers explicitly pass ``git_sha`` it is included in the key for
    backward compatibility; default callers key on ``ingest_code_hash`` so
    unrelated commits do not invalidate cached benchmark DBs.
    """
    sv = schema_version if schema_version is not None else _get_schema_version()
    mid = model_id if model_id is not None else _get_default_model_id()
    ccfg = chunker_cfg if chunker_cfg is not None else _get_default_chunker_cfg()
    splade_on = (
        _get_default_splade_enabled() if splade_enabled is None else bool(splade_enabled)
    )
    chash = compute_content_hash(sessions)

    payload: dict[str, Any] = {
        "schema_version": int(sv),
        "model_id": str(mid),
        "chunker_cfg": str(ccfg),
        "splade_enabled": splade_on,
        "ingestion_mode": str(ingestion_mode),
        "tenant_id": str(tenant_id),
        "content_hash": chash,
    }
    if git_sha is not None:
        payload["git_sha"] = git_sha
    else:
        payload["ingest_code_hash"] = (
            ingest_code_hash if ingest_code_hash is not None else _get_ingest_code_hash()
        )
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def validate_no_session_collisions(
    sessions: Sequence[BenchmarkSession],
    default_tenant_id: str,
) -> int:
    """Raise ValueError if duplicate (tenant_id, session_id) or global session_id keys occur.

    Returns the exact expected unique row count.
    """
    seen_keys: set[tuple[str, str]] = set()
    seen_ids: dict[str, str] = {}
    for s in sessions:
        tid = s.tenant_id or default_tenant_id
        key = (tid, s.session_id)
        if key in seen_keys:
            raise ValueError(
                f"Session key collision detected for (tenant_id={tid!r}, session_id={s.session_id!r})"
            )
        if s.session_id in seen_ids:
            raise ValueError(
                f"Global session_id collision detected for {s.session_id!r}: "
                f"tenant {seen_ids[s.session_id]!r} vs {tid!r}. "
                "Namespace session_id by (tenant_id, question_id, session_id)."
            )
        seen_keys.add(key)
        seen_ids[s.session_id] = tid
    return len(seen_keys)


class BenchmarkDBManager:
    """Manages creation, population, and caching of SQLite databases for benchmarks."""

    def __init__(self, cache_dir: Path | None = None) -> None:
        self.cache_dir = cache_dir or CACHE_DIR
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._temp_dirs: list[Path] = []
        self.last_cache_key: str = ""
        self.last_ingestion_mode: str = "fast_fixture"
        self.last_git_sha: str = ""
        self.last_schema_version: int = 0

    def __del__(self) -> None:
        self.cleanup_temp_dirs()

    def cleanup_temp_dirs(self) -> None:
        """Remove any temporary directories created during non-cached runs."""
        for d in self._temp_dirs:
            if d.exists():
                try:
                    shutil.rmtree(d, ignore_errors=True)
                except OSError:
                    pass
        self._temp_dirs.clear()

    def get_dataset_hash(
        self,
        sessions: Sequence[BenchmarkSession],
        tenant_id: str = "",
        *,
        ingestion_mode: str = "fast_fixture",
    ) -> str:
        """Compute full SHA-256 cache key for the dataset and environment."""
        return compute_cache_key(
            sessions=sessions,
            tenant_id=tenant_id,
            ingestion_mode=ingestion_mode,
        )

    def _assert_exact_row_count(
        self,
        db_path: Path,
        expected_count: int,
    ) -> None:
        conn = sqlite3.connect(str(db_path), timeout=30.0)
        try:
            actual_count = conn.execute(
                "SELECT COUNT(*) FROM memories WHERE deleted_at IS NULL"
            ).fetchone()[0]
        finally:
            conn.close()
        if actual_count != expected_count:
            raise RuntimeError(
                f"Ingestion row-count mismatch in {db_path}: "
                f"expected {expected_count} unique rows, found {actual_count}"
            )

    def get_or_create_db(
        self,
        suite_name: str,
        sessions: Sequence[BenchmarkSession],
        tenant_id: str = "benchmark",
        use_cache: bool = True,
        force_rebuild: bool = False,
        ingestion_mode: str = "fast_fixture",
    ) -> tuple[Path, float, bool]:
        """Get cached DB or populate a fresh one.

        Returns: (db_path, ingest_time_seconds, was_cached)
        """
        if ingestion_mode not in VALID_INGESTION_MODES:
            raise ValueError(
                f"Unsupported ingestion_mode {ingestion_mode!r}; "
                f"expected one of {VALID_INGESTION_MODES}"
            )

        expected_count = validate_no_session_collisions(sessions, tenant_id)

        bootstrap_temp_db_clean, populate_eval_memory_indexes_batch = _load_fixture_helpers()

        git_sha = _get_git_sha()
        schema_version = _get_schema_version()
        d_hash = compute_cache_key(
            sessions=sessions,
            tenant_id=tenant_id,
            schema_version=schema_version,
            ingestion_mode=ingestion_mode,
        )
        self.last_cache_key = d_hash
        self.last_ingestion_mode = ingestion_mode
        self.last_git_sha = git_sha
        self.last_schema_version = schema_version

        if ingestion_mode == "save_memory":
            cached_db_dir = self.cache_dir / f"{suite_name}_{d_hash[:24]}"
            cached_db_path = cached_db_dir / "memory.db"
        else:
            cached_db_dir = None
            cached_db_path = self.cache_dir / f"{suite_name}_{d_hash[:24]}.db"

        if use_cache and cached_db_path.exists() and not force_rebuild:
            conn: sqlite3.Connection | None = None
            try:
                conn = sqlite3.connect(str(cached_db_path), timeout=30.0)
                count = conn.execute(
                    "SELECT COUNT(*) FROM memories WHERE deleted_at IS NULL"
                ).fetchone()[0]
                if expected_count > 0 and count == expected_count:
                    return cached_db_path, 0.0, True
                logger.warning(
                    "Cached DB row count mismatch (%d != %d), rebuilding...",
                    count,
                    expected_count,
                )
            except Exception as exc:
                logger.warning("Cached DB invalid (%s), rebuilding...", exc)
            finally:
                if conn is not None:
                    conn.close()
            try:
                cached_db_path.unlink(missing_ok=True)
            except OSError:
                pass

        if use_cache:
            if cached_db_dir is not None:
                cached_db_dir.mkdir(parents=True, exist_ok=True)
            target_path = cached_db_path
        else:
            tmp_d = Path(tempfile.mkdtemp(prefix=f"{suite_name}_"))
            self._temp_dirs.append(tmp_d)
            target_path = tmp_d / "memory.db"

        if target_path.exists():
            try:
                target_path.unlink(missing_ok=True)
            except OSError:
                pass

        bootstrap_temp_db_clean(target_path)

        t0 = time.time()
        if ingestion_mode == "save_memory":
            self._ingest_via_save_memory(target_path, sessions, tenant_id)
        else:
            self._ingest_fast_fixture(
                target_path,
                sessions,
                tenant_id,
                populate_eval_memory_indexes_batch,
            )

        self._assert_exact_row_count(target_path, expected_count)

        if sessions:
            try:
                from rebuild_vec_index import rebuild_vec_index

                stats = rebuild_vec_index(str(target_path))
                print(
                    f"Vector index built: {stats.get('n_indexed')} items "
                    f"({stats.get('serialized_bytes')} bytes) in {stats.get('elapsed_s', 0.0):.2f}s",
                    flush=True,
                )
            except Exception as exc:
                logger.warning("vec index build failed (non-fatal): %s", exc)

        ingest_time = time.time() - t0
        return target_path, round(ingest_time, 2), False

    def _ingest_via_save_memory(
        self,
        target_path: Path,
        sessions: Sequence[BenchmarkSession],
        default_tenant_id: str,
    ) -> None:
        """Ingest sessions through the real production save_memory pipeline."""
        import re

        from save.pipeline import save_memory

        for s in sessions:
            eff_tenant = s.tenant_id or default_tenant_id
            slug_base = re.sub(r"[^a-zA-Z0-9._-]+", "-", s.session_id).strip("-")
            if not slug_base:
                slug_base = hashlib.sha256(s.session_id.encode("utf-8")).hexdigest()[:16]
            if len(slug_base) > 128:
                digest = hashlib.sha256(s.session_id.encode("utf-8")).hexdigest()[:12]
                slug_base = f"{slug_base[:115]}-{digest}"
            result = save_memory(
                content=s.content,
                category=s.category,
                title_slug=slug_base,
                tags=list(s.tags),
                note_id=s.session_id,
                tenant_id=eff_tenant,
                db_path=str(target_path),
                _now_iso=s.timestamp,
                safety_wiring=True,
                defer_expensive=False,
            )
            if isinstance(result, str) and result.startswith("{") and '"error"' in result:
                raise RuntimeError(
                    f"save_memory ingestion failed for {s.session_id}: {result}"
                )

    def _ingest_fast_fixture(
        self,
        target_path: Path,
        sessions: Sequence[BenchmarkSession],
        default_tenant_id: str,
        populate_batch_fn,
    ) -> None:
        """Fast synthetic fixture ingestion with full (uncapped) KG/index building."""
        conn = sqlite3.connect(str(target_path), timeout=60.0)
        batch_items_by_tenant: dict[str, list[tuple[str, str, str, list[str]]]] = {}
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")

            for s in sessions:
                eff_tenant = s.tenant_id or default_tenant_id
                tags_json = json.dumps(s.tags)
                source_file = f"{eff_tenant}/{s.session_id}"
                conn.execute(
                    """INSERT INTO memories
                       (id, content, source_file, tags, created_at, updated_at,
                        observed_at, pinned, importance, category, tenant_id)
                       VALUES (?, ?, ?, ?, ?, ?, ?, 0, 3, ?, ?)""",
                    (
                        s.session_id,
                        s.content,
                        source_file,
                        tags_json,
                        s.timestamp,
                        s.timestamp,
                        s.timestamp,
                        s.category,
                        eff_tenant,
                    ),
                )
                try:
                    conn.execute(
                        "INSERT INTO memories_fts (id, content) VALUES (?, ?)",
                        (s.session_id, s.content),
                    )
                except Exception as exc:
                    logger.debug(
                        "FTS insert failed for %s (non-fatal): %s", s.session_id, exc
                    )
                batch_items_by_tenant.setdefault(eff_tenant, []).append(
                    (s.session_id, s.content, s.category, s.tags)
                )

            conn.commit()
            # Full indexing grouped by per-session tenant_id with NO silent truncation.
            for eff_tenant, tenant_items in batch_items_by_tenant.items():
                populate_batch_fn(
                    conn,
                    tenant_items,
                    tenant_id=eff_tenant,
                    max_kg_facts=None,
                )
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.commit()
        finally:
            conn.close()
