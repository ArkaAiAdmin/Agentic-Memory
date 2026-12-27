"""
H21 fixture helpers — extracted from conftest.py so they can be
imported directly by test files.

The conftest.py version still exists (for pytest auto-discovery),
but tests that need to call the helper directly should import from
here.
"""

import hashlib
import logging
import os
import shutil
import sqlite3
import tempfile
import threading as _threading
import time
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_REPO_ROOT = Path(__file__).resolve().parent.parent
_MIGRATIONS_DIR = _REPO_ROOT / "migrations"
_TEMPLATE_PREFIX = "ami_schema_template_"
_TEMPLATE_DB_PATH: Path | None = None
_TEMPLATE_DB_HASH: str | None = None
_TEMPLATE_DB_LOCK = _threading.Lock()


def _compute_migrations_hash(migrations_dir: Path | None = None) -> str:
    """Return a deterministic SHA-256 hex digest covering migrations/*.sql and fact schema."""
    mig_dir = migrations_dir or _MIGRATIONS_DIR
    hasher = hashlib.sha256()
    sql_files = sorted(mig_dir.glob("*.sql")) if mig_dir.is_dir() else []
    for sql_file in sql_files:
        hasher.update(sql_file.name.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(sql_file.read_bytes())
        hasher.update(b"\0")
    if migrations_dir is None:
        fact_schema = _REPO_ROOT / "fact" / "fact_schema.py"
        if not fact_schema.is_file():
            fact_schema = _REPO_ROOT / "fact" / "__init__.py"
        if fact_schema.is_file():
            hasher.update(fact_schema.name.encode("utf-8"))
            hasher.update(b"\0")
            hasher.update(fact_schema.read_bytes())
            hasher.update(b"\0")
        db_migrations = _REPO_ROOT / "infra" / "db_migrations.py"
        if db_migrations.is_file():
            hasher.update(b"infra/db_migrations.py")
            hasher.update(b"\0")
            hasher.update(db_migrations.read_bytes())
            hasher.update(b"\0")
    return hasher.hexdigest()


def _cleanup_stale_templates(cache_dir: Path, keep_name: str, min_age_s: float = 3600.0) -> None:
    """Best-effort removal of template DBs from older migration hashes."""
    cutoff = time.time() - min_age_s
    for candidate in cache_dir.glob(f"{_TEMPLATE_PREFIX}*.db*"):
        if candidate.name == keep_name:
            continue
        if candidate.name.endswith(".tmp"):
            continue
        try:
            if candidate.stat().st_mtime > cutoff:
                continue
        except OSError:
            continue
        try:
            os.chmod(candidate, 0o644)
        except OSError as err:
            logger.debug("chmod failed for stale template %s: %s", candidate, err)
        try:
            candidate.unlink(missing_ok=True)
        except OSError as err:
            logger.debug("Failed to remove stale template %s: %s", candidate, err)


def _get_or_create_template_db() -> Path:
    """Return a cached, immutable, freshly-migrated SQLite template DB path.

    Keyed by the SHA-256 digest of all ``migrations/*.sql`` files so schema
    changes automatically invalidate the cache, while unchanged migrations are
    reused across processes and test runs in <1ms via file copy.
    """
    global _TEMPLATE_DB_PATH, _TEMPLATE_DB_HASH
    mig_hash = _compute_migrations_hash()
    cache_dir = Path(tempfile.gettempdir())
    cache_path = cache_dir / f"{_TEMPLATE_PREFIX}{mig_hash[:16]}.db"

    if (
        _TEMPLATE_DB_PATH == cache_path
        and _TEMPLATE_DB_HASH == mig_hash
        and cache_path.exists()
    ):
        return cache_path

    with _TEMPLATE_DB_LOCK:
        if cache_path.exists() and cache_path.stat().st_size > 0:
            _TEMPLATE_DB_PATH = cache_path
            _TEMPLATE_DB_HASH = mig_hash
            return cache_path

        cache_dir.mkdir(parents=True, exist_ok=True)
        tmp_build = cache_dir / f"{_TEMPLATE_PREFIX}{mig_hash[:16]}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        conn = sqlite3.connect(str(tmp_build), timeout=30.0)
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 30000")
            from infra.db_migrations import run_schema_setup

            run_schema_setup(conn)
            from fact import ensure_facts_schema

            ensure_facts_schema(conn)
            conn.commit()
            # Checkpoint and switch to rollback journal so the template is a
            # single self-contained immutable file requiring no -wal/-shm copy.
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.execute("PRAGMA journal_mode = DELETE")
            conn.commit()
        finally:
            conn.close()

        for suffix in ("-wal", "-shm"):
            Path(f"{tmp_build}{suffix}").unlink(missing_ok=True)

        os.chmod(tmp_build, 0o444)
        try:
            os.replace(tmp_build, cache_path)
        except OSError:
            if not cache_path.exists():
                raise
            try:
                os.chmod(tmp_build, 0o644)
            except OSError as err:
                logger.debug("chmod cleanup failed for %s: %s", tmp_build, err)
            tmp_build.unlink(missing_ok=True)

        _cleanup_stale_templates(cache_dir, cache_path.name)
        _TEMPLATE_DB_PATH = cache_path
        _TEMPLATE_DB_HASH = mig_hash
        return cache_path


def _clone_template_db(db_path: Path | str) -> Path:
    """Clone the immutable cached schema template into *db_path* (writable)."""
    global _TEMPLATE_DB_PATH, _TEMPLATE_DB_HASH
    target = Path(db_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{target}{suffix}")
        if sidecar.exists():
            try:
                sidecar.unlink(missing_ok=True)
            except OSError as err:
                logger.debug("Failed to remove sidecar file %s: %s", sidecar, err)
    if target.exists():
        try:
            os.chmod(target, 0o644)
        except OSError as err:
            logger.debug("chmod failed for existing target %s: %s", target, err)
    # copyfile does not copy 0o444 mode bits, leaving the cloned DB writable.
    # Retry once if another process sharing $TMPDIR unlinked the template.
    for attempt in range(2):
        template = _get_or_create_template_db()
        try:
            shutil.copyfile(template, target)
            return target
        except FileNotFoundError:
            if attempt == 1:
                raise
            with _TEMPLATE_DB_LOCK:
                if _TEMPLATE_DB_PATH == template:
                    _TEMPLATE_DB_PATH = None
                    _TEMPLATE_DB_HASH = None
    return target


def bootstrap_temp_db(db_path: Path | str) -> None:
    """Clone a freshly migrated immutable template DB into *db_path*.

    Never copies live production ``memory/memory.db`` data into test sandboxes;
    always clones the migration-hash-keyed template cache built from
    ``migrations/*.sql`` via ``run_schema_setup``.
    """
    _clone_template_db(db_path)


def bootstrap_temp_db_clean(db_path: Path | str) -> None:
    """Create a fresh DB with the full schema by cloning the cached template in <1ms."""
    _clone_template_db(db_path)


def seed_memory_rows(
    conn: sqlite3.Connection,
    rows: Sequence[Mapping[str, Any]],
) -> None:
    """Insert mapping rows into ``memories`` using explicit validated column names."""
    if not rows:
        return
    valid_cols = {row[1] for row in conn.execute("PRAGMA table_info(memories)").fetchall()}
    for row in rows:
        cols = list(row.keys())
        if not cols:
            continue
        unknown = [col for col in cols if col not in valid_cols]
        if unknown:
            raise ValueError(f"Unknown memories columns: {unknown}")
        placeholders = ", ".join("?" for _ in cols)
        col_list = ", ".join(cols)
        conn.execute(
            f"INSERT INTO memories ({col_list}) VALUES ({placeholders})",
            tuple(row[col] for col in cols),
        )


def make_temp_memory_db(
    tmp_path: Path | str,
    seed_rows: Sequence[Mapping[str, Any]] | None = None,
    *,
    name: str = "memory.db",
    wal: bool = False,
) -> Path:
    """Clone a pre-migrated temp DB under *tmp_path*, optionally enabling WAL and seeding rows."""
    db_path = Path(tmp_path) / name
    bootstrap_temp_db_clean(db_path)
    if wal or seed_rows:
        conn = sqlite3.connect(str(db_path))
        try:
            if wal:
                conn.execute("PRAGMA journal_mode=WAL")
            if seed_rows:
                seed_memory_rows(conn, seed_rows)
            conn.commit()
        finally:
            conn.close()
    return db_path


def make_temp_rbac_db(
    tmp_path: Path | str,
    *,
    name: str = "rbac.db",
) -> Path:
    """Clone a pre-migrated temp DB (including RBAC tables) under *tmp_path*."""
    db_path = Path(tmp_path) / name
    bootstrap_temp_db_clean(db_path)
    return db_path


def set_benchmark_env() -> None:
    """Set optimal environment variables for benchmark execution on CPU / macOS."""
    import os

    os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")
    os.environ.setdefault("OMP_NUM_THREADS", "1")
    os.environ.setdefault("RAYON_NUM_THREADS", "1")
    os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
    os.environ.setdefault("MKL_NUM_THREADS", "1")
    os.environ.setdefault("VECLIB_MAXIMUM_THREADS", "1")
    os.environ.setdefault("NUMEXPR_NUM_THREADS", "1")
    os.environ.setdefault("OBJC_DISABLE_INITIALIZE_FORK_SAFETY", "YES")
    os.environ.setdefault("MEMORY_FAIL_ON_INTEGRITY_DRIFT", "0")
    os.environ.setdefault("MEMORY_DB_FLOCK", "0")
    os.environ.setdefault("MEMORY_AUTO_SAVE_DISABLED", "1")
    os.environ.setdefault("MEMORY_AGENT_ID", "default")
    os.environ.setdefault("PYTORCH_MPS_HIGH_WATERMARK_RATIO", "0.0")
    os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")



def _is_splade_enabled(enable_splade: bool | None = None) -> bool:
    """Return explicit override or configured ``search.splade_enabled`` flag."""
    if enable_splade is not None:
        return bool(enable_splade)
    try:
        from infra.config import get_config

        return bool(getattr(getattr(get_config(), "search", None), "splade_enabled", False))
    except Exception:
        return False


def populate_eval_memory_indexes(
    conn: sqlite3.Connection,
    memory_id: str,
    content: str,
    category: str = "sessions",
    tags: list[str] | None = None,
    tenant_id: str = "default",
    enable_splade: bool | None = None,
) -> None:
    """Populate multi-indexes (chunk FTS5, embeddings, colbert, splade, KG, facts) for an evaluation memory."""
    if not content or not content.strip():
        return

    tags_list = tags or []

    # 1. Chunk FTS indexing
    try:
        from search.chunk_index import _qw5_ensure_schema, _qw5_index_chunks_for

        _qw5_ensure_schema(conn)
        _qw5_index_chunks_for(conn, memory_id, content, tenant_id=tenant_id)
    except Exception as err:
        logger.warning("Failed chunk FTS indexing for %s: %s", memory_id, err, exc_info=True)

    # 2. Vector Embedding indexing
    try:
        from save.indexers import _index_embedding

        _index_embedding(
            conn,
            memory_id,
            content,
            category=category,
            tags=tags_list,
            source_file=memory_id,
        )
    except Exception as err:
        logger.warning("Failed vector embedding indexing for %s: %s", memory_id, err, exc_info=True)

    # 3. ColBERT indexing
    try:
        from search.colbert_index import _ensure_colbert_schema, index_memory_colbert_batch

        _ensure_colbert_schema(conn)
        index_memory_colbert_batch(conn, [(memory_id, content)])
    except Exception as err:
        logger.warning("Failed ColBERT indexing for %s: %s", memory_id, err, exc_info=True)

    # 4. SPLADE indexing (gated on splade_enabled config unless explicitly overridden)
    if _is_splade_enabled(enable_splade):
        try:
            from search.splade_index import _ensure_splade_schema, index_memory_splade_batch

            _ensure_splade_schema(conn)
            index_memory_splade_batch(conn, [(memory_id, content)])
        except Exception as err:
            logger.warning("Failed SPLADE indexing for %s: %s", memory_id, err, exc_info=True)

    # 5. KG indexing
    try:
        from knowledge_graph import ensure_kg_schema, index_kg_for_memory

        ensure_kg_schema(conn)
        index_kg_for_memory(conn, memory_id, content)
    except Exception as err:
        logger.warning("Failed KG indexing for %s: %s", memory_id, err, exc_info=True)

    # 6. Facts indexing
    try:
        from fact import ensure_facts_schema, index_facts_for_memory

        ensure_facts_schema(conn)
        index_facts_for_memory(conn, memory_id, content)
    except Exception as err:
        logger.warning("Failed facts indexing for %s: %s", memory_id, err, exc_info=True)


def populate_eval_memory_indexes_batch(
    conn: sqlite3.Connection,
    items: list[tuple[str, str, str, list[str] | None]],
    use_llm_facts: bool = False,
    max_kg_facts: int | None = 2000,
    tenant_id: str = "default",
    enable_splade: bool | None = None,
) -> None:
    """Batch-index multiple memories across all multi-indexes in parallel/batched passes.

    Drastically accelerates benchmark dataset ingestion (e.g. 10,000 chunks in ~30s instead of ~1.6 hours).
    """
    if not items:
        return

    try:
        from tqdm import tqdm
    except ImportError:
        def tqdm(iterable, *args, **kwargs):
            return iterable

    # 1. Chunk FTS
    try:
        from search.chunk_index import _qw5_ensure_schema, _qw5_index_chunks_for

        _qw5_ensure_schema(conn)
        print("\n[1/6] Indexing Chunk FTS5...", flush=True)
        for memory_id, content, _, _ in tqdm(items, desc="Chunk FTS5", disable=len(items) < 50):
            if content and content.strip():
                _qw5_index_chunks_for(conn, memory_id, content, tenant_id=tenant_id)
    except Exception as err:
        logger.warning("Batch chunk FTS indexing error: %s", err, exc_info=True)

    # 2. Vector Embeddings (Batched)
    try:
        from infra.embedding_search import get_embedding_search

        embed_inputs = [(mid, cnt) for mid, cnt, _, _ in items if cnt and cnt.strip()]
        if embed_inputs:
            print("\n[2/6] Generating Dense Vector Embeddings (bge-base)...", flush=True)
            get_embedding_search().index_embeddings_batch(conn, embed_inputs)
    except Exception as err:
        logger.warning("Batch vector embeddings error: %s", err, exc_info=True)

    # 3. ColBERT (Batched)
    try:
        from search.colbert_index import _ensure_colbert_schema, index_memory_colbert_batch

        _ensure_colbert_schema(conn)
        colbert_inputs = [(mid, cnt) for mid, cnt, _, _ in items if cnt and cnt.strip()]
        if colbert_inputs:
            print("\n[3/6] Indexing ColBERT Multi-Vector Tokens...", flush=True)
            index_memory_colbert_batch(conn, colbert_inputs)
    except Exception as err:
        logger.warning("Batch ColBERT indexing error: %s", err, exc_info=True)

    # 4. SPLADE (Batched — gated on splade_enabled config unless explicitly overridden)
    if _is_splade_enabled(enable_splade):
        try:
            from search.splade_index import _ensure_splade_schema, index_memory_splade_batch

            _ensure_splade_schema(conn)
            splade_inputs = [(mid, cnt) for mid, cnt, _, _ in items if cnt and cnt.strip()]
            if splade_inputs:
                print("\n[4/6] Indexing SPLADE Neural Sparse Vectors...", flush=True)
                index_memory_splade_batch(conn, splade_inputs)
        except Exception as err:
            logger.warning("Batch SPLADE indexing error: %s", err, exc_info=True)

    kg_items = items[:max_kg_facts] if max_kg_facts is not None else items

    # 5. Knowledge Graph (Batched)
    try:
        from knowledge_graph import ensure_kg_schema, index_kg_for_memory_batch

        ensure_kg_schema(conn)
        kg_inputs = [(mid, cnt) for mid, cnt, _, _ in kg_items if cnt and cnt.strip()]
        if kg_inputs:
            print(f"\n[5/6] Extracting Knowledge Graph Entities ({len(kg_inputs)} items)...", flush=True)
            index_kg_for_memory_batch(conn, kg_inputs)
    except Exception as err:
        logger.warning("Batch KG indexing error: %s", err, exc_info=True)

    # 6. Facts (Fast Mode by default for bulk benchmark ingestion)
    try:
        from fact import ensure_facts_schema, index_facts_for_memory

        ensure_facts_schema(conn)
        _old_llm_extraction = os.environ.get("MEMORY_LLM_EXTRACTION")
        _llm_changed = False
        if not use_llm_facts:
            os.environ["MEMORY_LLM_EXTRACTION"] = "0"
            _llm_changed = True
        try:
            print(f"\n[6/6] Extracting Temporal Facts ({len(kg_items)} items)...", flush=True)
            for memory_id, content, _, _ in tqdm(kg_items, desc="Temporal Facts", disable=len(kg_items) < 50):
                if content and content.strip():
                    index_facts_for_memory(conn, memory_id, content)
        finally:
            if _llm_changed:
                if _old_llm_extraction is not None:
                    os.environ["MEMORY_LLM_EXTRACTION"] = _old_llm_extraction
                else:
                    os.environ.pop("MEMORY_LLM_EXTRACTION", None)
    except Exception as err:
        logger.warning("Batch facts indexing error: %s", err, exc_info=True)

    # 7. Synchronize tenant_id from memories to all multi-index tables
    try:
        conn.execute(
            """UPDATE memory_chunks SET tenant_id = (
                   SELECT m.tenant_id FROM memories m WHERE m.id = memory_chunks.parent_id
               ) WHERE EXISTS (
                   SELECT 1 FROM memories m WHERE m.id = memory_chunks.parent_id AND m.tenant_id != memory_chunks.tenant_id
               )"""
        )
        conn.execute(
            """UPDATE memory_embeddings SET tenant_id = (
                   SELECT m.tenant_id FROM memories m WHERE m.id = memory_embeddings.memory_id
               ) WHERE EXISTS (
                   SELECT 1 FROM memories m WHERE m.id = memory_embeddings.memory_id AND m.tenant_id != memory_embeddings.tenant_id
               )"""
        )
        conn.execute(
            """UPDATE splade_tokens SET tenant_id = (
                   SELECT m.tenant_id FROM memories m WHERE m.id = splade_tokens.memory_id
               ) WHERE EXISTS (
                   SELECT 1 FROM memories m WHERE m.id = splade_tokens.memory_id AND m.tenant_id != splade_tokens.tenant_id
               )"""
        )
        conn.execute(
            """UPDATE colbert_tokens SET tenant_id = (
                   SELECT m.tenant_id FROM memories m WHERE m.id = colbert_tokens.memory_id
               ) WHERE EXISTS (
                   SELECT 1 FROM memories m WHERE m.id = colbert_tokens.memory_id AND m.tenant_id != colbert_tokens.tenant_id
               )"""
        )
        conn.execute(
            """UPDATE kg_facts SET tenant_id = (
                   SELECT m.tenant_id FROM memories m WHERE m.id = kg_facts.source_memory
               ) WHERE EXISTS (
                   SELECT 1 FROM memories m WHERE m.id = kg_facts.source_memory AND m.tenant_id != kg_facts.tenant_id
               )"""
        )
        conn.commit()
    except Exception as err:
        logger.warning("Tenant sync error in batch indexer: %s", err, exc_info=True)


from eval.bench.observability import (
    format_query_progress,
    init_benchmark_stdout,
    print_stage_banner,
    print_summary_report,
    write_live_progress,
)

__all__ = [
    "bootstrap_temp_db",
    "bootstrap_temp_db_clean",
    "format_query_progress",
    "init_benchmark_stdout",
    "make_temp_memory_db",
    "make_temp_rbac_db",
    "populate_eval_memory_indexes",
    "populate_eval_memory_indexes_batch",
    "print_stage_banner",
    "print_summary_report",
    "seed_memory_rows",
    "set_benchmark_env",
    "write_live_progress",
]





