"""QW5 chunking primitives for the search pipeline.

Extracted from search_pipeline.py (2026-06-20) as part of the
god-module decomposition. Contains:

- _qw5_extract_keywords: keyword extraction for topic comparison
- _qw5_keyword_similarity: Jaccard similarity between keyword sets
- _qw5_is_topic_boundary: topic boundary detection
- _qw5_chunk_content: topic-aware chunk splitting
- _qw5_ensure_schema: idempotent chunks schema setup
- _qw5_index_chunks_for: replace chunks for a parent

The QW5 chunking system splits long memories into overlapping chunks
with topic-aware boundaries, then indexes them in a separate FTS5
table for chunk-level search.

Behavior is identical to the inline versions. Re-exported from
search_pipeline for backward compat.
"""

from __future__ import annotations

import collections
import contextlib
import logging
import os
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_QW5_CHUNK_THRESHOLD = 2000
_QW5_CHUNK_TARGET_SIZE = 600
_QW5_CHUNK_OVERLAP = 81
_QW5_CHUNK_MAX_SIZE = 1200
_QW5_TOPIC_SIMILARITY_THRESHOLD = 0.15


def _get_topic_similarity_threshold() -> float:
    try:
        from infra._lazy_imports import get_config

        return float(get_config().topic_similarity_threshold)
    except Exception as e:
        logger.warning("_get_topic_similarity_threshold failed: %s", e)
        return _QW5_TOPIC_SIMILARITY_THRESHOLD


_QW5_SENT_BOUNDARY = re.compile("(?<=[.!?])\\s+|\\n+")
_QW5_STOPWORDS = frozenset(
    {
        "the",
        "a",
        "an",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "being",
        "have",
        "has",
        "had",
        "do",
        "does",
        "did",
        "will",
        "would",
        "could",
        "should",
        "may",
        "might",
        "can",
        "shall",
        "to",
        "of",
        "in",
        "for",
        "on",
        "with",
        "at",
        "by",
        "from",
        "as",
        "into",
        "through",
        "during",
        "before",
        "after",
        "above",
        "below",
        "between",
        "out",
        "off",
        "over",
        "under",
        "again",
        "further",
        "then",
        "once",
        "here",
        "there",
        "when",
        "where",
        "why",
        "how",
        "all",
        "each",
        "every",
        "both",
        "few",
        "more",
        "most",
        "other",
        "some",
        "such",
        "no",
        "nor",
        "not",
        "only",
        "own",
        "same",
        "so",
        "than",
        "too",
        "very",
        "s",
        "t",
        "just",
        "don",
        "now",
    }
)

_QW5_CHUNKS_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS memory_chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    parent_id TEXT NOT NULL,
    chunk_idx INTEGER NOT NULL,
    start_offset INTEGER NOT NULL,
    end_offset INTEGER NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(parent_id, chunk_idx)
)""",
    "CREATE INDEX IF NOT EXISTS idx_memory_chunks_parent ON memory_chunks(parent_id, chunk_idx)",
    """CREATE VIRTUAL TABLE IF NOT EXISTS memory_chunks_fts USING fts5(
    content, parent_id, chunk_idx,
    content=memory_chunks,
    content_rowid=id,
    tokenize='porter unicode61'
)""",
)
_QW5_CHUNKS_TRIGGER_STATEMENTS: tuple[str, ...] = (
    """CREATE TRIGGER IF NOT EXISTS memory_chunks_ai AFTER INSERT ON memory_chunks BEGIN
    INSERT INTO memory_chunks_fts(rowid, content, parent_id, chunk_idx)
    VALUES (new.id, new.content, new.parent_id, new.chunk_idx);
END""",
    """CREATE TRIGGER IF NOT EXISTS memory_chunks_ad AFTER DELETE ON memory_chunks BEGIN
    INSERT INTO memory_chunks_fts(memory_chunks_fts, rowid, content, parent_id, chunk_idx)
    VALUES ('delete', old.id, old.content, old.parent_id, old.chunk_idx);
END""",
    """CREATE TRIGGER IF NOT EXISTS memory_chunks_au AFTER UPDATE ON memory_chunks BEGIN
    INSERT INTO memory_chunks_fts(memory_chunks_fts, rowid, content, parent_id, chunk_idx)
    VALUES ('delete', old.id, old.content, old.parent_id, old.chunk_idx);
    INSERT INTO memory_chunks_fts(rowid, content, parent_id, chunk_idx)
    VALUES (new.id, new.content, new.parent_id, new.chunk_idx);
END""",
)

_QW5_CHUNKS_SCHEMA_SQL = ";\n".join(_QW5_CHUNKS_SCHEMA_STATEMENTS) + ";\n"
_QW5_CHUNKS_TRIGGERS_SQL = ";\n".join(_QW5_CHUNKS_TRIGGER_STATEMENTS) + ";\n"

_CHUNK_TABLES_PROBED: tuple[str, ...] = (
    "memory_chunks",
    "memory_chunk_vec_keys",
    "memory_chunk_embeddings",
)
_CHUNK_SCHEMA_CACHE_MAX = 256
_ChunkCacheKey = tuple[str, int, int, int]  # (resolved_path, st_dev, st_ino, main_schema_version)


class _UnsetType:
    pass


_UNSET = _UnsetType()
_LOCKED = object()


class _ChunkSchemaMeta:
    """Cached committed metadata for QW5 chunk tables at a fixed (path, st_ino, schema_version)."""

    __slots__ = ("ensured", "tables", "columns")

    def __init__(self) -> None:
        self.ensured: bool = False
        self.tables: dict[str, bool] = {}
        self.columns: dict[str, frozenset[str]] = {}


_chunk_schema_lock = threading.Lock()
_chunk_schema_gen = 0
_chunk_schema_cache: collections.OrderedDict[_ChunkCacheKey, _ChunkSchemaMeta] = (
    collections.OrderedDict()
)
_chunk_schema_pending: collections.OrderedDict[_ChunkCacheKey, None] = (
    collections.OrderedDict()
)


def clear_chunk_schema_cache() -> None:
    """Clear cached QW5 chunk schema/metadata entries."""
    global _chunk_schema_gen
    with _chunk_schema_lock:
        _chunk_schema_gen += 1
        _chunk_schema_cache.clear()
        _chunk_schema_pending.clear()


def _read_schema_version(db: Any) -> int | None:
    """Return ``PRAGMA main.schema_version`` as an ``int``, or ``None`` on error."""
    try:
        sv_row = db.execute("PRAGMA main.schema_version").fetchone()
        if sv_row is None or sv_row[0] is None:
            return None
        return int(sv_row[0])
    except Exception:
        return None


def _resolve_chunk_cache_key(db: Any) -> _ChunkCacheKey | None:
    """Return ``(resolved_path, st_dev, st_ino, main_schema_version)`` or ``None`` (fail-closed)."""
    try:
        raw_path = getattr(db, "db_path", None) or getattr(db, "_db_path", None)
        if not raw_path:
            rows = db.execute("PRAGMA database_list").fetchall()
            db_file = ""
            for row in rows:
                if len(row) >= 3 and row[1] == "main":
                    db_file = str(row[2] or "").strip()
                    break
            if not db_file:
                return None
            raw_path = db_file
        raw_str = str(raw_path).strip() if raw_path else ""
        raw_low = raw_str.lower()
        if (
            not raw_str
            or raw_low == ":memory:"
            or raw_low.startswith("file:")
        ):
            return None
        resolved = os.path.realpath(raw_str)
        st = os.stat(resolved)
        sv = _read_schema_version(db)
        if sv is None:
            return None
        return (resolved, int(st.st_dev), int(st.st_ino), sv)
    except Exception:
        return None


def _get_or_create_meta_unlocked(key: _ChunkCacheKey) -> _ChunkSchemaMeta:
    meta = _chunk_schema_cache.get(key)
    if meta is None:
        meta = _ChunkSchemaMeta()
        _chunk_schema_cache[key] = meta
    _chunk_schema_cache.move_to_end(key)
    while len(_chunk_schema_cache) > _CHUNK_SCHEMA_CACHE_MAX:
        _chunk_schema_cache.popitem(last=False)
    return meta


def _inspect_committed_meta_on_conn(
    conn: Any,
    expected_sv: int,
    *,
    require_not_in_txn: bool = False,
) -> _ChunkSchemaMeta | None:
    """Inspect chunk schema metadata on *conn*, verifying ``schema_version`` stability."""
    if require_not_in_txn and bool(getattr(conn, "in_transaction", False)):
        return None
    sv_row = conn.execute("PRAGMA main.schema_version").fetchone()
    if sv_row is None or sv_row[0] is None or int(sv_row[0]) != expected_sv:
        return None
    placeholders = ",".join("?" for _ in _CHUNK_TABLES_PROBED)
    present = {
        str(r[0])
        for r in conn.execute(
            "SELECT name FROM sqlite_master "
            f"WHERE type='table' AND name IN ({placeholders})",
            _CHUNK_TABLES_PROBED,
        ).fetchall()
    }
    meta = _ChunkSchemaMeta()
    meta.ensured = "memory_chunks" in present
    for tbl in _CHUNK_TABLES_PROBED:
        exists = tbl in present
        meta.tables[tbl] = exists
        if exists:
            cols = frozenset(
                str(r[1])
                for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()
            )
            meta.columns[tbl] = cols
    # Verify schema_version (and txn state) did not change mid-inspection.
    sv_after = conn.execute("PRAGMA main.schema_version").fetchone()
    if sv_after is None or sv_after[0] is None or int(sv_after[0]) != expected_sv:
        return None
    if require_not_in_txn and bool(getattr(conn, "in_transaction", False)):
        return None
    return meta


def _read_committed_chunk_meta(key: _ChunkCacheKey) -> _ChunkSchemaMeta | object | None:
    """Read committed chunk table metadata via a short-lived read-only connection.

    Never reads uncommitted transaction state, avoiding ABA schema_version reuse.
    Uses ``timeout=0.0`` to avoid stalling on exclusive write locks in DELETE mode;
    returns ``_LOCKED`` on lock contention so callers can leave the key pending.
    """
    resolved_path, expected_dev, expected_ino, expected_sv = key
    try:
        st = os.stat(resolved_path)
        if int(st.st_dev) != expected_dev or int(st.st_ino) != expected_ino:
            return None
    except OSError:
        return None
    uri = f"{Path(resolved_path).as_uri()}?mode=ro"
    try:
        with contextlib.closing(
            sqlite3.connect(uri, uri=True, timeout=0.0)
        ) as ro_conn:
            meta = _inspect_committed_meta_on_conn(ro_conn, expected_sv)
            if meta is None:
                return None
            # Re-verify file identity post-inspection against replacement races.
            st_after = os.stat(resolved_path)
            if int(st_after.st_dev) != expected_dev or int(st_after.st_ino) != expected_ino:
                return None
            return meta
    except sqlite3.OperationalError as exc:
        msg = str(exc).lower()
        if "locked" in msg or "busy" in msg:
            return _LOCKED
        return None
    except Exception:
        return None


def _get_or_promote_meta(
    db: Any,
    key: _ChunkCacheKey | None,
) -> _ChunkSchemaMeta | None:
    """Return cached committed metadata for *key*, promoting pending keys safely."""
    if key is None:
        return None
    with _chunk_schema_lock:
        gen = _chunk_schema_gen
        meta = _chunk_schema_cache.get(key)
        is_pending = key in _chunk_schema_pending
        if meta is not None and not is_pending:
            _chunk_schema_cache.move_to_end(key)
            return meta
    if is_pending:
        in_txn = bool(getattr(db, "in_transaction", False))
        ro_meta: _ChunkSchemaMeta | object | None
        if not in_txn:
            # Outside a transaction, inspect directly on the primary connection
            # to avoid URI lock contention while still seeing only committed state.
            try:
                resolved_path, expected_dev, expected_ino, expected_sv = key
                st = os.stat(resolved_path)
                if int(st.st_dev) != expected_dev or int(st.st_ino) != expected_ino:
                    ro_meta = None
                else:
                    ro_meta = _inspect_committed_meta_on_conn(db, expected_sv)
                    if ro_meta is not None:
                        st_after = os.stat(resolved_path)
                        if (
                            int(st_after.st_dev) != expected_dev
                            or int(st_after.st_ino) != expected_ino
                        ):
                            ro_meta = None
            except Exception:
                ro_meta = None
            finally:
                # Release any spurious BEGIN IMMEDIATE opened by ProxyConnection SELECT.
                if bool(getattr(db, "in_transaction", False)):
                    try:
                        db.rollback()
                    except Exception:
                        pass
        else:
            ro_meta = _read_committed_chunk_meta(key)
        if isinstance(ro_meta, _ChunkSchemaMeta):
            with _chunk_schema_lock:
                if _chunk_schema_gen != gen:
                    return None
                _chunk_schema_pending.pop(key, None)
                _chunk_schema_cache[key] = ro_meta
                _chunk_schema_cache.move_to_end(key)
                while len(_chunk_schema_cache) > _CHUNK_SCHEMA_CACHE_MAX:
                    _chunk_schema_cache.popitem(last=False)
                return ro_meta
        if ro_meta is not _LOCKED:
            with _chunk_schema_lock:
                if _chunk_schema_gen == gen:
                    _chunk_schema_pending.pop(key, None)
        return meta
    return None


def _stage_pending_key(key: _ChunkCacheKey, gen: int) -> None:
    with _chunk_schema_lock:
        if _chunk_schema_gen != gen:
            return
        _chunk_schema_pending[key] = None
        _chunk_schema_pending.move_to_end(key)
        while len(_chunk_schema_pending) > _CHUNK_SCHEMA_CACHE_MAX:
            _chunk_schema_pending.popitem(last=False)


def _qw5_extract_keywords(text: str | None) -> set[str]:
    """Extract keywords from text for topic similarity comparison.

    Returns a set of lowercase words (3+ chars, excluding stopwords).
    """
    if not text:
        return set()
    words = re.findall("[a-z][a-z0-9]{2,}", text.lower())
    return {w for w in words if w not in _QW5_STOPWORDS}


def _qw5_keyword_similarity(text1: str, text2: str) -> float:
    """Compute Jaccard similarity between keyword sets of two texts.

    Returns a value in [0, 1] where 1 = identical keywords, 0 = no overlap.
    """
    kw1 = _qw5_extract_keywords(text1)
    kw2 = _qw5_extract_keywords(text2)
    if not kw1 or not kw2:
        return 0.0
    intersection = len(kw1 & kw2)
    union = len(kw1 | kw2)
    return intersection / union if union > 0 else 0.0


def _qw5_is_topic_boundary(prev_sentence: str, next_sentence: str) -> bool:
    """Detect if there's a topic boundary between two sentences.

    Uses keyword Jaccard similarity: if similarity drops below threshold,
    it's likely a topic change.
    """
    similarity = _qw5_keyword_similarity(prev_sentence, next_sentence)
    return similarity < _get_topic_similarity_threshold()


def _qw5_chunk_content(content: str) -> list:
    """QW5: split `content` into overlapping chunks with topic-aware boundaries.

    Returns a list of (start_offset, end_offset, chunk_text) tuples.
    A note below `_QW5_CHUNK_THRESHOLD` returns a single chunk equal to
    the full content (start=0, end=len).  Chunks are aligned to
    sentence boundaries where possible; if a single sentence is longer
    than `_QW5_CHUNK_MAX_SIZE` we fall back to a hard split.

    Topic detection: when the keyword similarity between adjacent sentences
    drops below `_QW5_TOPIC_SIMILARITY_THRESHOLD`, a topic boundary is
    detected and a new chunk is started regardless of size.

    Overlap is taken from the tail of the previous chunk so a query
    that lands near a boundary still matches the next chunk too.
    """
    if not content:
        return [(0, 0, "")]
    if len(content) <= _QW5_CHUNK_THRESHOLD:
        return [(0, len(content), content)]
    chunks = []
    spans = []
    pos = 0
    for m in _QW5_SENT_BOUNDARY.finditer(content):
        s_end = m.start()
        if s_end > pos:
            spans.append((pos, s_end))
        pos = m.end()
    if pos < len(content):
        spans.append((pos, len(content)))
    # M28 fix: removed dead fallback — for non-empty content, at least one
    # span is always appended (pos=0, len(content)>0 → condition is true).
    cursor = 0
    while cursor < len(spans):
        cur_start, cur_end = spans[cursor]
        if cur_end - cur_start > _QW5_CHUNK_MAX_SIZE:
            i = cur_start
            while i < cur_end:
                end = min(i + _QW5_CHUNK_MAX_SIZE, cur_end)
                chunks.append((i, end, content[i:end]))
                i = end
            cursor += 1
            continue
        chunk_start = cur_start
        chunk_end = cur_end
        i = cursor + 1
        while i < len(spans):
            s, e = spans[i]
            if e - chunk_start > _QW5_CHUNK_MAX_SIZE:
                break
            last_sentence_text = (
                content[chunk_end - 100 : chunk_end]
                if chunk_end > 100
                else content[chunk_start:chunk_end]
            )
            next_sentence_text = content[s:e]
            if _qw5_is_topic_boundary(last_sentence_text, next_sentence_text):
                break
            if e - chunk_start <= _QW5_CHUNK_TARGET_SIZE:
                chunk_end = e
                i += 1
            else:
                break
        chunks.append((chunk_start, chunk_end, content[chunk_start:chunk_end]))
        consumed = chunk_end - chunk_start
        if consumed <= _QW5_CHUNK_OVERLAP:
            cursor = i
        else:
            backtrack_chars = min(_QW5_CHUNK_OVERLAP, consumed - 1)
            target = chunk_end - backtrack_chars
            j = cursor
            while j < i and spans[j][0] < target:
                j += 1
            cursor = max(j, cursor + 1)
    return chunks


def _qw5_ensure_schema_impl(
    db: Any,
    cache_key: _ChunkCacheKey | None,
    meta: _ChunkSchemaMeta | None,
) -> tuple[_ChunkCacheKey | None, _ChunkSchemaMeta | None]:
    """Internal helper returning post-DDL ``(cache_key, meta)``."""
    out: list[tuple[_ChunkCacheKey | None, _ChunkSchemaMeta | None]] = []
    _qw5_ensure_schema(db, _cache_key=cache_key, _meta=meta, _out=out)
    return out[0] if out else (cache_key, meta)


def _qw5_ensure_schema(
    db: Any,
    *,
    _cache_key: _ChunkCacheKey | None | _UnsetType = _UNSET,
    _meta: _ChunkSchemaMeta | None = None,
    _out: list[tuple[_ChunkCacheKey | None, _ChunkSchemaMeta | None]] | None = None,
) -> None:
    """QW5: create the chunks schema if it doesn't exist. Idempotent.

    Uses ordered ``execute()`` statements instead of ``executescript()`` so
    active transactions/savepoints are never implicitly committed. Metadata
    checks are cached per ``(resolved_db_path, st_dev, st_ino, main_schema_version)``
    with fail-closed behavior for ``:memory:``, empty/URI/unresolved paths,
    and active transactions.
    """
    key: _ChunkCacheKey | None = (
        _resolve_chunk_cache_key(db) if isinstance(_cache_key, _UnsetType) else _cache_key
    )
    meta = _meta if _meta is not None else _get_or_promote_meta(db, key)
    in_outer = bool(getattr(db, "in_transaction", False))
    if meta is not None:
        with _chunk_schema_lock:
            already_ensured = meta.ensured
        if already_ensured:
            if _out is not None:
                _out.append((key, meta))
            return
    with _chunk_schema_lock:
        gen = _chunk_schema_gen
    ran_ddl = False
    sp_open = False
    try:
        exists = (
            db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_chunks'"
            ).fetchone()
            is not None
        )
        if not exists:
            # Always wrap DDL in a savepoint so partial failures roll back
            # atomically on both plain sqlite3.Connection and ProxyConnection.
            db.execute("SAVEPOINT qw5_chunk_ddl")
            sp_open = True
            for stmt in _QW5_CHUNKS_SCHEMA_STATEMENTS:
                db.execute(stmt)
            for stmt in _QW5_CHUNKS_TRIGGER_STATEMENTS:
                db.execute(stmt)
            ran_ddl = True
            db.execute("RELEASE SAVEPOINT qw5_chunk_ddl")
            sp_open = False
            if not in_outer:
                db.commit()
    except Exception as e:
        logger.warning("Failed to create memory_chunks schema: %s", e)
        if sp_open:
            try:
                db.execute("ROLLBACK TO SAVEPOINT qw5_chunk_ddl")
                db.execute("RELEASE SAVEPOINT qw5_chunk_ddl")
            except Exception:
                pass
        if not in_outer and bool(getattr(db, "in_transaction", False)):
            try:
                db.rollback()
            except Exception:
                pass
        if _out is not None:
            _out.append((key, meta))
        return

    if not ran_ddl and not in_outer and bool(getattr(db, "in_transaction", False)):
        # Release any read-triggered BEGIN IMMEDIATE opened by ProxyConnection.
        try:
            db.rollback()
        except Exception:
            pass

    if key is None:
        if _out is not None:
            _out.append((None, None))
        return
    if in_outer or bool(getattr(db, "in_transaction", False)):
        if not ran_ddl:
            _stage_pending_key(key, gen)
        if _out is not None:
            _out.append(((_resolve_chunk_cache_key(db) if ran_ddl else key), None))
        return

    post_key = _resolve_chunk_cache_key(db) if ran_ddl else key
    if post_key is None:
        if _out is not None:
            _out.append((None, None))
        return
    if not ran_ddl:
        # Re-validate schema_version post-probe to prevent non-txn TOCTOU poisoning.
        sv_after = _read_schema_version(db)
        if (
            sv_after is None
            or sv_after != post_key[3]
            or bool(getattr(db, "in_transaction", False))
        ):
            if _out is not None:
                _out.append((post_key, None))
            return
    with _chunk_schema_lock:
        if _chunk_schema_gen != gen:
            if _out is not None:
                _out.append((post_key, None))
            return
        post_meta = _get_or_create_meta_unlocked(post_key)
        post_meta.ensured = True
        post_meta.tables["memory_chunks"] = True
        if _out is not None:
            _out.append((post_key, (None if ran_ddl else post_meta)))


def _table_exists(
    db: Any,
    table_name: str,
    *,
    _cache_key: _ChunkCacheKey | None | _UnsetType = _UNSET,
    _meta: _ChunkSchemaMeta | None = None,
) -> bool:
    """Return True if *table_name* exists in *db* (cached per schema version)."""
    in_outer = bool(getattr(db, "in_transaction", False))
    key: _ChunkCacheKey | None = (
        _resolve_chunk_cache_key(db) if isinstance(_cache_key, _UnsetType) else _cache_key
    )
    meta = _meta if _meta is not None else _get_or_promote_meta(db, key)
    if meta is not None:
        with _chunk_schema_lock:
            if table_name in meta.tables:
                return meta.tables[table_name]
    with _chunk_schema_lock:
        gen = _chunk_schema_gen
    try:
        exists = (
            db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table_name,),
            ).fetchone()
            is not None
        )
    except sqlite3.OperationalError:
        return False
    if key is not None:
        if in_outer or bool(getattr(db, "in_transaction", False)):
            if table_name in _CHUNK_TABLES_PROBED:
                _stage_pending_key(key, gen)
        else:
            # Re-validate schema_version post-inspection to prevent non-txn TOCTOU.
            sv_after = _read_schema_version(db)
            if (
                sv_after is not None
                and sv_after == key[3]
                and not bool(getattr(db, "in_transaction", False))
            ):
                with _chunk_schema_lock:
                    if _chunk_schema_gen == gen:
                        target = _get_or_create_meta_unlocked(key)
                        target.tables[table_name] = exists
    return exists


def _table_has_column(
    db: Any,
    table_name: str,
    column_name: str,
    *,
    _cache_key: _ChunkCacheKey | None | _UnsetType = _UNSET,
    _meta: _ChunkSchemaMeta | None = None,
) -> bool:
    """Return True if *column_name* exists on *table_name* (cached per schema version)."""
    in_outer = bool(getattr(db, "in_transaction", False))
    key: _ChunkCacheKey | None = (
        _resolve_chunk_cache_key(db) if isinstance(_cache_key, _UnsetType) else _cache_key
    )
    meta = _meta if _meta is not None else _get_or_promote_meta(db, key)
    if meta is not None:
        with _chunk_schema_lock:
            cached_cols = meta.columns.get(table_name)
        if cached_cols is not None:
            return column_name in cached_cols
    with _chunk_schema_lock:
        gen = _chunk_schema_gen
    try:
        cols = frozenset(
            str(r[1]) for r in db.execute(f"PRAGMA table_info({table_name})").fetchall()
        )
    except sqlite3.OperationalError:
        return False
    if key is not None:
        if in_outer or bool(getattr(db, "in_transaction", False)):
            if table_name in _CHUNK_TABLES_PROBED:
                _stage_pending_key(key, gen)
        else:
            # Re-validate schema_version post-inspection to prevent non-txn TOCTOU.
            sv_after = _read_schema_version(db)
            if (
                sv_after is not None
                and sv_after == key[3]
                and not bool(getattr(db, "in_transaction", False))
            ):
                with _chunk_schema_lock:
                    if _chunk_schema_gen == gen:
                        target = _get_or_create_meta_unlocked(key)
                        target.columns[table_name] = cols
    return column_name in cols


def _qw5_index_chunks_for(db, parent_id: str, content: str, tenant_id: str = "default") -> int:
    """QW5: replace the chunks for a parent with fresh ones derived
    from the given content. Returns the number of chunks written.
    """
    cache_key = _resolve_chunk_cache_key(db)
    meta = _get_or_promote_meta(db, cache_key)
    cache_key, meta = _qw5_ensure_schema_impl(db, cache_key, meta)
    eff_tenant = tenant_id or "default"
    chunks_has_tenant = _table_has_column(
        db, "memory_chunks", "tenant_id", _cache_key=cache_key, _meta=meta
    )
    other_tenant_chunks = False
    old_chunk_ids: list[int] = []
    try:
        if chunks_has_tenant:
            old_chunk_ids = [
                int(r[0])
                for r in db.execute(
                    "SELECT id FROM memory_chunks "
                    "WHERE parent_id = ? AND COALESCE(tenant_id, 'default') = ?",
                    (parent_id, eff_tenant),
                ).fetchall()
            ]
            other_tenant_chunks = (
                db.execute(
                    "SELECT 1 FROM memory_chunks "
                    "WHERE parent_id = ? AND COALESCE(tenant_id, 'default') != ? LIMIT 1",
                    (parent_id, eff_tenant),
                ).fetchone()
                is not None
            )
        else:
            old_chunk_ids = [
                int(r[0])
                for r in db.execute(
                    "SELECT id FROM memory_chunks WHERE parent_id = ?", (parent_id,)
                ).fetchall()
            ]
    except sqlite3.OperationalError as e:
        logger.debug("_qw5_index_chunks_for(%s) fetch old chunk ids: %s", parent_id, e)

    # Delete dependent chunk vector keys before chunk embeddings (FK order)
    # so replacing chunks leaves zero orphan rows in either table while
    # preserving other-tenant rows when tenant_id columns are present.
    for tbl in ("memory_chunk_vec_keys", "memory_chunk_embeddings"):
        if not _table_exists(db, tbl, _cache_key=cache_key, _meta=meta):
            continue
        tbl_has_tenant = _table_has_column(
            db, tbl, "tenant_id", _cache_key=cache_key, _meta=meta
        )
        if old_chunk_ids:
            for i in range(0, len(old_chunk_ids), 900):
                batch = old_chunk_ids[i : i + 900]
                ph = ",".join("?" for _ in batch)
                sql = f"DELETE FROM {tbl} WHERE chunk_id IN ({ph})"
                params: list = list(batch)
                if tbl_has_tenant:
                    sql += " AND COALESCE(tenant_id, 'default') = ?"
                    params.append(eff_tenant)
                try:
                    db.execute(sql, params)
                except sqlite3.OperationalError as e:
                    logger.debug("_qw5_index_chunks_for(%s) clean %s by chunk_id: %s", parent_id, tbl, e)
        if tbl_has_tenant or not other_tenant_chunks:
            sql = f"DELETE FROM {tbl} WHERE parent_id = ?"
            params = [parent_id]
            if tbl_has_tenant:
                sql += " AND COALESCE(tenant_id, 'default') = ?"
                params.append(eff_tenant)
            try:
                db.execute(sql, params)
            except sqlite3.OperationalError as e:
                logger.debug("_qw5_index_chunks_for(%s) clean %s by parent_id: %s", parent_id, tbl, e)

    if chunks_has_tenant:
        db.execute(
            "DELETE FROM memory_chunks "
            "WHERE parent_id = ? AND COALESCE(tenant_id, 'default') = ?",
            (parent_id, eff_tenant),
        )
    else:
        db.execute("DELETE FROM memory_chunks WHERE parent_id = ?", (parent_id,))

    chunks = _qw5_chunk_content(content)
    for idx, (s, end, text) in enumerate(chunks):
        if chunks_has_tenant:
            db.execute(
                "INSERT INTO memory_chunks "
                "(parent_id, chunk_idx, start_offset, end_offset, content, tenant_id) "
                "VALUES (?,?,?,?,?,?)",
                (parent_id, idx, s, end, text, eff_tenant),
            )
        else:
            db.execute(
                "INSERT INTO memory_chunks "
                "(parent_id, chunk_idx, start_offset, end_offset, content) "
                "VALUES (?,?,?,?,?)",
                (parent_id, idx, s, end, text),
            )
    return len(chunks)
