"""Versioned SQL migration runner for agentic-memory.

Replaces the inline Python migrations in memory_common.py with
numbered SQL files in the migrations/ directory.

Design:
  - Migrations are numbered 001, 002, 003, ... (lexicographic order)
  - Each .sql file contains one or more SQL statements separated by semicolons
  - Comments (-- ...) and empty lines are ignored
  - The schema_version table tracks which migrations have been applied
  - Idempotent: re-running on a fully-migrated DB is a no-op
  - Backward compatible: existing DBs with schema_version=4 are treated
    as having migrations 001-004 already applied
  - Checksums: each applied migration stores a SHA256 of its file in
    schema_version.checksums so post-apply tampering is detected on
    the next run. DBs that were upgraded before checksums were added
    get backfilled on first post-upgrade access.

Current schema version: see SCHEMA_VERSION in migration_runner.py.

Usage:
    from infra.migration_runner import run_migrations
    run_migrations(conn)
"""

from __future__ import annotations

import logging

import argparse
import contextlib
import contextvars
from collections import OrderedDict
import hashlib
import json
import os
import re
import sqlite3
import sys
import threading
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from infra.db import AnyConnection

logger = logging.getLogger(__name__)

# Directory containing the .sql migration files
MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"


def _get_db_path_from_conn(conn: "AnyConnection") -> Path | str | None:
    """Extract file path from a SQLite connection's database_list PRAGMA."""
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
        for row in rows:
            if row[1] == "main" and row[2]:
                return Path(row[2])
    except Exception:
        pass
    return None


def _is_file_db_path(db_path: Path | str | None) -> bool:
    """Return True when db_path refers to an on-disk SQLite database file."""
    if db_path is None:
        return False
    raw = str(db_path).strip()
    if not raw or raw == ":memory:":
        return False
    lowered = raw.lower()
    if lowered.startswith("file:") and (":memory:" in lowered or "mode=memory" in lowered):
        return False
    return True


def _is_query_only(conn: "AnyConnection") -> bool:
    """Return True if the connection has PRAGMA query_only enabled."""
    try:
        row = conn.execute("PRAGMA query_only").fetchone()
        return bool(row and row[0])
    except Exception:
        return False


def _disable_foreign_keys(conn: "AnyConnection", *, context: str) -> None:
    """Disable PRAGMA foreign_keys outside a transaction and verify it took effect."""
    if getattr(conn, "in_transaction", False):
        raise RuntimeError(
            f"{context}: cannot disable PRAGMA foreign_keys while a transaction is active"
        )
    conn.execute("PRAGMA foreign_keys = OFF")
    row = conn.execute("PRAGMA foreign_keys").fetchone()
    if row is not None and row[0] != 0:
        raise RuntimeError(
            f"{context}: SQLite refused to disable PRAGMA foreign_keys (value={row[0]})"
        )


def _enable_foreign_keys(conn: "AnyConnection", *, context: str) -> None:
    """Re-enable PRAGMA foreign_keys safely and verify it took effect."""
    try:
        if getattr(conn, "in_transaction", False):
            logger.error(
                "%s attempted to re-enable PRAGMA foreign_keys while a transaction is active; "
                "SQLite will ignore the PRAGMA",
                context,
            )
        conn.execute("PRAGMA foreign_keys = ON")
        row = conn.execute("PRAGMA foreign_keys").fetchone()
        if row is not None and row[0] != 1:
            logger.error(
                "%s failed to re-enable PRAGMA foreign_keys (still %s, in_transaction=%s)",
                context,
                row[0],
                getattr(conn, "in_transaction", False),
            )
    except Exception as e:
        logger.warning("%s failed to re-enable PRAGMA foreign_keys: %s", context, e)


def _commit_if_in_transaction(conn: "AnyConnection") -> None:
    """Commit any open transaction before toggling connection-level PRAGMAs."""
    if getattr(conn, "in_transaction", False):
        conn.commit()


@contextlib.contextmanager
def _migration_savepoint(conn: "AnyConnection", name: str):
    """Wrap a migration step in an explicit SQLite SAVEPOINT.

    Python's sqlite3 legacy isolation_level="" mode does not emit BEGIN before
    DDL (CREATE/DROP/ALTER TABLE), so ``with conn:`` alone can leave partial DDL
    committed when a later statement in the same migration fails. A SAVEPOINT
    forces both DDL and DML into a single atomic rollback boundary.
    """
    sp = re.sub(r"[^A-Za-z0-9_]", "_", name)
    was_in_txn = bool(getattr(conn, "in_transaction", False))
    conn.execute(f"SAVEPOINT {sp}")
    try:
        yield
    except BaseException:
        try:
            conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
        except Exception as rb_err:
            logger.debug("ROLLBACK TO SAVEPOINT %s failed: %s", sp, rb_err)
        try:
            conn.execute(f"RELEASE SAVEPOINT {sp}")
        except Exception as rel_err:
            logger.debug("RELEASE SAVEPOINT %s after rollback failed: %s", sp, rel_err)
        if not was_in_txn and getattr(conn, "in_transaction", False):
            try:
                conn.rollback()
            except Exception as rbc_err:
                logger.debug("rollback after SAVEPOINT %s failed: %s", sp, rbc_err)
        raise
    else:
        conn.execute(f"RELEASE SAVEPOINT {sp}")
        _commit_if_in_transaction(conn)


@contextlib.contextmanager
def _migration_lock(conn: "AnyConnection | None" = None):
    """Acquire exclusive migration lock per DB path for single-writer safety.

    Fails closed: TimeoutError, flock contention, and acquisition errors always
    propagate. Only non-file databases (:memory:, empty path, URI mode=memory)
    proceed without a filesystem lock.
    """
    db_path = _get_db_path_from_conn(conn) if conn is not None else None
    if _is_file_db_path(db_path):
        from infra.db_path_flock import db_path_flock

        with db_path_flock(Path(db_path)):  # type: ignore[arg-type]
            yield
        return
    yield

# Current schema version. Bump when adding new migrations.
# Must match the highest-numbered migration file.
# 2026-06-20: bumped to 13 for memory_field_crdt (v13 per-field
# LWWES CRDT). See migrations/013_field_level_crdt.sql.
# 2026-06-22: bumped to 14 for arc_ghosts + arc_stats tables
# (P0 fix #4 — wire ARCCache into the live eviction path).
# 2026-06-22: bumped to 15 for drift_alarms (per-memory,
# severity-tiered concept-drift alarm tracking — AGENTS.md
# listed "drift alarms" as one of the 25 user-visible tables
# but it did not exist). See migrations/015_drift_alarms.sql.
# 2026-06-22: bumped to 16 for concept_drift (D1 fix — the table
# was previously created in Python via db_migrations._migrate_concept_drift
# which violated the "schema changes go in numbered .sql files" rule).
# See migrations/016_concept_drift.sql. The Python helper stays as a
# safety net.
# 2026-06-22 (follow-up): bumped to 17 for kg_cascade (B-3 fix).  Adds
# ON DELETE CASCADE to kg_edges (with ON DELETE SET NULL on the FK to
# kg_entities — entities are shared) and backlinks.  Closes the audit
# gap where the saga rollback path and any direct DELETE FROM memories
# statements left orphan rows.  See migrations/017_kg_cascade.sql.
# 2026-06-23 (follow-up): bumped to 18 for fact_temporal (T1 of the
# temporal-kg plan).  Adds fact-level bi-temporal validity columns
# (event_time, transaction_time, valid_at, invalid_at, superseded_by,
# supersedes, contradiction_score, invalidation_reason) to kg_facts —
# the missing piece for time-travel queries ("what did we know on
# date X?") and automatic supersession when a new fact contradicts
# an old one.  See migrations/018_fact_temporal.sql.
# 2026-06-23 (follow-up): bumped to 19 for kg_facts entity FKs.
# kg_facts.subject_entity_id and object_entity_id were FKs to
# kg_entities(id) with no ON DELETE clause. kg_dedup.merge_entities()
# deletes the merged entity, which violated the FK. The background
# worker was failing every 5 minutes with "FOREIGN KEY constraint
# failed" (24 occurrences in worker.log).  Fix: add ON DELETE SET
# NULL to both FKs.  See migrations/019_kg_facts_entity_fk.sql.
# 2026-06-23 (follow-up): bumped to 20 for kg_facts FTS5 index.
# kg_facts was the only text-searchable table without an FTS5 virtual
# table (memories, memory_chunks, kg_entities all have one).  Without
# FTS, facts_search() in fact_extraction.py uses LIKE %query% which
# is O(n) on the table.  This migration adds kg_facts_fts (FTS5,
# content='kg_facts', content_rowid='id') + 3 sync triggers (ai, ad,
# au) that keep the FTS table in lockstep with kg_facts, plus a
# backfill of existing facts.  See migrations/020_kg_facts_fts.sql.
# 2026-06-23 (follow-up): bumped to 21 for Graph CRDTs (kg_crdt).
# 2026-06-26: bumped to 22 for Session Memory System (sessions,
# decision_threads, thread_events, session_compaction_log).
# 2026-07-02: bumped to 24 for chunk-level multi-vector search (memory_chunk_embeddings,
# memory_chunk_vec_idx, memory_chunk_vec_keys).
# 2026-07-03: bumped to 26 for belief_assertions table + kg_facts.fact_type
# (Sprint 1 fact/belief separation).
# 2026-07-03: bumped to 28 for entailment_chains + memory_revision_log (Sprint 3).
# 2026-07-03: bumped to 29 for graph_snapshots table (Sprint 4 graph analytics).
# 2026-07-03: bumped to 30 for community_id + betweenness on kg_entities (Sprint 4).
# 2026-07-05: bumped to 31 for outbox memory_events table and triggers (REST/WS API).
# 2026-07-05: bumped to 32 for scoped outbox update trigger (semantic columns only).
# 2026-07-08: bumped to 35 for shared_memories target_agent_id + shared_with columns (B3.1).
# 2026-07-08: bumped to 36 for embedding model tracking in memory_vec_idx (C4.3).
# 2026-07-10: bumped to 37 for cron_runs execution tracking table.
# 2026-07-11: bumped to 38 for inception-fingerprint identity on kg_entities.
# 2026-07-11: bumped to 41 — UNIQUE(fingerprint) replaces UNIQUE(name, entity_type).
# 2026-07-11: bumped to 44 — tenant_id NOT NULL + principals + audit tenant_id.
# 2026-07-11: bumped to 46 — RBAC schema (roles, bindings, policies, acl, audit) + seed.
# 2026-07-11: bumped to 47 — SSO addressable signing keys (idem_token_key) + IdP metadata cache.
# 2026-07-11: bumped to 48 — principal_identities multi-tenant (UNIQUE includes tenant_id).
# 2026-07-11: bumped to 49 — GDPR right-to-be-forgotten request tracking.
# 2026-07-11: bumped to 50 — tenant_id on kg_entities/kg_facts.
# 2026-07-11: bumped to 52 — backfill kg tenant_id from parent memory (052).
# 2026-07-11: bumped to 53 — tenant_id column on memory_field_crdt (051).
# 2026-07-13: bumped to 57 — search-reranker foundation (057):
#   memory_search_interaction, memory_query_type_stats, memory_temporal_priors
#   (+ seed 7 rows into memory_temporal_priors).
# 2026-07-15: bumped to 62 for data_subject_sub on memories (GDPR subject-scoped erase).
# 2026-07-15: bumped to 61 for composite (query_id, id) PK on
#   memory_ctr_feedback (FIX 2 — real CTR click/dismiss correlation).
# 2026-07-16: bumped to 67 — migrations 065 (append-only KG CRDT op-log),
#   066 (kg_*_crdt applied + entity fingerprint), and 067 (durable
#   kg_entity_redirect map) were added by the audit-fix branch but the
#   version was left at 64, so run_migrations refused to apply them under
#   SCHEMA_STABLE=True and every freshly-bootstrapped test DB lacked those
#   tables.  Bumping to 67 makes the three additive migrations apply.
# 2026-07-20: bumped to 73 — migration 073 re-checksums apply under
#   SCHEMA_STABLE=True; migration 073 is the no-data-loss
#   bookkeeping entry that pairs with the knowledge_graph/kg_crdt.py write-target
#   redirect (kg_entity_crdt / kg_edge_crdt → kg_*_crdt_append) so the
#   pre-existing UNIQUE(entity_id) collision on re-projection stops
#   rolling back materializations.
# 2026-07-25: bumped to 74 — recreate two indexes silently destroyed by
# table-recreation migrations (017 destroyed idx_backlinks_source_id,
# 042 destroyed idx_memories_active partial index).
# 2026-12-25: bumped to 82 — align belief_assertions and memory_skills with
# Rust ami-memory-local v5 schema (Gate 4 = A).
# 2026-12-25: bumped to 83 — drop redundant/duplicate indexes and add
# covering/partial/expression indexes for hot queries (F-027 / P-009 / P-012 / P-019).
# 2026-12-25: bumped to 84 — repair backlinks recovery/FK/tenant_id, restore
# kg_entities.centrality + 6 indexes + FTS triggers, and guard idx_memories_project
# with json_valid(metadata) (Wave 1 P0-M1/M2/M3).
# 2026-12-26: bumped to 85 — add kg_fact_extraction_state watermark table with
# ON DELETE CASCADE FK to memories(id) (PR-7 incremental KG backfill).
# 2026-12-26: bumped to 86 — add 7 covering/partial/expression indexes,
# normalize legacy kg_facts.invalid_at='' to NULL, and scope
# kg_entities_fts_au trigger to OF id, name, entity_type (10WH PR AM-D).
# 2026-12-27: bumped to 87 — add 3 Wave-2 partial/covering indexes and scope
# kg_facts_fts_au trigger to OF id, subject, predicate, object, context
# (10WH AM W2-D).
# 2026-12-27: bumped to 88 — add 5 Wave-4 tenant-scoped covering/partial
# indexes eliminating TEMP B-TREE sorts on 50k memories/audit/kg_facts
# (10WH AM W4-D).
# 2026-12-27: bumped to 89 — add 6 Wave-5 covering/partial/expression
# indexes across kg_entities, file_locks, memory_skills, review_schedule,
# and sessions (10WH AM W5-E).
# 2026-12-27: bumped to 90 — add 11 non-partial indexes for all remaining
# unindexed FOREIGN KEY columns (10WH AM W7-A).
# 2026-12-27: bumped to 91 — add non-partial FK index on
# shared_memories(source_note_id) without mutating merged migration 090.
# 2026-12-31: bumped to 92 — auth/RBAC hardening: rebuild policies (+effect,
# +'compliance'), acl_overrides (+'compliance'), principal_roles_audit
# (+tenant_id, resource_id, effect), re-point role_gdpr_erase to
# ('gdpr','compliance'), formalize memory_archive/sso_idp_cache, ensure
# scoped kg_entities_fts triggers (Wave 0 P1-22).
# 2026-12-31: bumped to 93 — GDPR lifecycle columns on gdpr_requests,
# gdpr_legal_holds, gdpr_erasure_tombstones, and redacted
# after_delete_memories_events trigger (Wave 1 P0-06/P3-01).
# 2026-12-31: bumped to 94 — per-tenant audit integrity hash chain,
# audit_chain_checkpoints, audit_retention_control, and append-only triggers
# on memory_audit_log (Wave 2 DP-4(A)).
SCHEMA_VERSION = 94

# Schema is locked at the version above. Set to False when a new
# migration is intentionally added, then back to True once the
# new migration is committed.
SCHEMA_STABLE = True  # Set to False when adding new migrations

# Thread/async-local bypass used by run_schema_setup() instead of mutating
# the process-global SCHEMA_STABLE flag.
_ALLOW_UNSTABLE_CTX: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_ALLOW_UNSTABLE_CTX", default=False
)


@contextlib.contextmanager
def _bypass_schema_stable():
    """Temporarily allow migrations > SCHEMA_VERSION for the current context only."""
    token = _ALLOW_UNSTABLE_CTX.set(True)
    try:
        yield
    finally:
        _ALLOW_UNSTABLE_CTX.reset(token)


# In-memory cache of on-disk migration SHA256 hashes keyed by
# (resolved_path_str, st_ino, mtime_ns, ctime_ns, size). Never skips comparing
# against the DB's stored schema_version.checksums, so tampering is always detected.
_FILE_HASH_CACHE: dict[tuple[str, int, int, int, int], str] = {}


def _hash_migration_file(path: Path) -> str:
    """Return SHA256 hex digest of a migration file, cached by (path, ino, mtime_ns, ctime_ns, size)."""
    st = path.stat()
    cache_key = (str(path.resolve()), st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)
    cached = _FILE_HASH_CACHE.get(cache_key)
    if cached is not None:
        return cached
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    # Keep cache bounded if many temp files are hashed during tests.
    if len(_FILE_HASH_CACHE) > 512:
        _FILE_HASH_CACHE.clear()
    _FILE_HASH_CACHE[cache_key] = digest
    return digest



# Regex to detect ALTER TABLE ... ADD COLUMN statements for pre-flight skip.
_ADD_COLUMN_RE = re.compile(
    r"^\s*ALTER\s+TABLE\s+(\w+)\s+ADD\s+COLUMN\s+(\w+)",
    re.IGNORECASE,
)


def _column_exists(conn: "AnyConnection", table: str, column: str) -> bool:
    """Check if a column already exists on a table (pre-flight for ADD COLUMN).

    Returns True if the column exists, False if the table or column is absent.
    Used to skip ALTER TABLE ADD COLUMN statements silently instead of
    triggering and catching the 'duplicate column' OperationalError.
    """
    try:
        cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        return column in cols
    except sqlite3.OperationalError:
        return False


_PARSED_SQL_CACHE_MAX = 512
_PARSED_SQL_CACHE: OrderedDict[tuple[str, int, int, int, int, int], tuple[str, ...]] = (
    OrderedDict()
)
_PARSED_SQL_CACHE_LOCK = threading.Lock()

# Single-pass SQLite lexer:
#   1: quoted literal/identifier (preserved verbatim, incl. escaped quotes)
#   2: fused line/block comments and ASCII SQL whitespace (collapsed to " ")
#   3: semicolon statement terminator (split only when block_stack is empty)
#   4: ASCII identifier/keyword (tracks CREATE [TEMP|TEMPORARY] TRIGGER, BEGIN/CASE/END)
_SQL_TOKEN_RE = re.compile(
    r"('(?:[^']|'')*'?|\"(?:[^\"]|\"\")*\"?|`(?:[^`]|``)*`?|\[[^\]]*\]?)"
    r"|((?:--[^\n]*+\n?+|/\*[\s\S]*?(?:\*/|\Z)|[ \t\r\n]++)++)"
    r"|(;)"
    r"|([A-Za-z_][A-Za-z0-9_]*)"
)


def _parse_sql_text_unicode(content: str) -> list[str]:
    """Legacy Unicode-aware char-by-char fallback when non-ASCII alnum appears outside quotes/comments."""
    statements: list[str] = []
    buf: list[str] = []
    block_stack: list[str] = []
    stmt_keywords: list[str] = []
    pending_space = False
    i = 0
    n = len(content)
    in_single = False
    in_double = False
    in_backtick = False
    in_bracket = False

    def _flush_space() -> None:
        nonlocal pending_space
        if pending_space and buf:
            buf.append(" ")
        pending_space = False

    def _is_create_trigger() -> bool:
        if len(stmt_keywords) < 2 or stmt_keywords[0] != "CREATE":
            return False
        if stmt_keywords[1] == "TRIGGER":
            return True
        return (
            len(stmt_keywords) >= 3
            and stmt_keywords[1] in ("TEMP", "TEMPORARY")
            and stmt_keywords[2] == "TRIGGER"
        )

    while i < n:
        ch = content[i]

        if in_single:
            buf.append(ch)
            if ch == "'":
                if i + 1 < n and content[i + 1] == "'":
                    buf.append("'")
                    i += 2
                    continue
                in_single = False
            i += 1
            continue

        if in_double:
            buf.append(ch)
            if ch == '"':
                if i + 1 < n and content[i + 1] == '"':
                    buf.append('"')
                    i += 2
                    continue
                in_double = False
            i += 1
            continue

        if in_backtick:
            buf.append(ch)
            if ch == "`":
                if i + 1 < n and content[i + 1] == "`":
                    buf.append("`")
                    i += 2
                    continue
                in_backtick = False
            i += 1
            continue

        if in_bracket:
            buf.append(ch)
            if ch == "]":
                in_bracket = False
            i += 1
            continue

        if ch == "-" and i + 1 < n and content[i + 1] == "-":
            nl = content.find("\n", i + 2)
            if nl == -1:
                break
            if buf:
                pending_space = True
            i = nl + 1
            continue

        if ch == "/" and i + 1 < n and content[i + 1] == "*":
            end_comment = content.find("*/", i + 2)
            if end_comment == -1:
                break
            if buf:
                pending_space = True
            i = end_comment + 2
            continue

        if ch in (" ", "\t", "\r", "\n"):
            if buf:
                pending_space = True
            i += 1
            continue

        if ch == "'":
            _flush_space()
            in_single = True
            buf.append(ch)
            i += 1
            continue

        if ch == '"':
            _flush_space()
            in_double = True
            buf.append(ch)
            i += 1
            continue

        if ch == "`":
            _flush_space()
            in_backtick = True
            buf.append(ch)
            i += 1
            continue

        if ch == "[":
            _flush_space()
            in_bracket = True
            buf.append(ch)
            i += 1
            continue

        if ch.isalpha() or ch == "_":
            _flush_space()
            j = i
            while j < n and (content[j].isalnum() or content[j] == "_"):
                j += 1
            word = content[i:j].upper()
            if len(stmt_keywords) < 3:
                stmt_keywords.append(word)
            if word == "BEGIN" and _is_create_trigger():
                block_stack.append("BEGIN")
            elif word == "CASE":
                block_stack.append("CASE")
            elif word == "END" and block_stack:
                block_stack.pop()
            buf.append(content[i:j])
            i = j
            continue

        if ch == ";" and not block_stack:
            stmt = "".join(buf).strip()
            if stmt:
                statements.append(stmt)
            buf = []
            stmt_keywords = []
            pending_space = False
            i += 1
            continue

        _flush_space()
        buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        statements.append(tail)
    return statements


def _parse_sql_text(content: str) -> list[str]:
    """Parse raw SQL text into a list of executable statements.

    Quote- and comment-aware SQLite statement splitter:
      - Preserves ``--``, ``/* ... */``, and exact whitespace/newlines inside
        single-quoted string literals (handling escaped ``''``) and quoted
        identifiers (``"..."``, `` `...` ``, and ``[...]``).
      - Strips line comments (``-- ...``) and block comments (``/* ... */``)
        and collapses ASCII whitespace (space, tab, CR, LF) only outside quotes.
      - Tracks ``BEGIN ... END`` only inside ``CREATE [TEMP|TEMPORARY] TRIGGER``
        statements (never standalone transaction ``BEGIN;``), plus
        ``CASE ... END`` nesting.
    """
    statements: list[str] = []
    parts: list[str] = []
    append = parts.append
    block_stack: list[str] = []
    kw_count = 0
    kw0 = kw1 = ""
    is_trigger = False
    pos = 0

    for m in _SQL_TOKEN_RE.finditer(content):
        start = m.start()
        if start > pos:
            gap = content[pos:start]
            if not gap.isascii() and any(ch.isalnum() for ch in gap):
                return _parse_sql_text_unicode(content)
            append(gap)
        kind = m.lastindex
        if kind == 2:
            if parts:
                append(" ")
        elif kind == 3:
            if not block_stack:
                if parts:
                    stmt = "".join(parts).strip()
                    if stmt:
                        statements.append(stmt)
                    parts.clear()
                kw_count = 0
                kw0 = kw1 = ""
                is_trigger = False
            else:
                append(";")
        elif kind == 4:
            tok = m.group(4)
            append(tok)
            if kw_count < 3 or len(tok) in (3, 4, 5):
                word = tok.upper()
                if kw_count == 0:
                    kw0 = word
                    kw_count = 1
                elif kw_count == 1:
                    kw1 = word
                    kw_count = 2
                    if kw0 == "CREATE" and kw1 == "TRIGGER":
                        is_trigger = True
                elif kw_count == 2:
                    kw_count = 3
                    if (
                        kw0 == "CREATE"
                        and kw1 in ("TEMP", "TEMPORARY")
                        and word == "TRIGGER"
                    ):
                        is_trigger = True
                if word == "BEGIN" and is_trigger:
                    block_stack.append("BEGIN")
                elif word == "CASE":
                    block_stack.append("CASE")
                elif word == "END" and block_stack:
                    block_stack.pop()
        else:
            append(m.group(1))
        pos = m.end()

    if pos < len(content):
        gap = content[pos:]
        if not gap.isascii() and any(ch.isalnum() for ch in gap):
            return _parse_sql_text_unicode(content)
        append(gap)

    if parts:
        tail = "".join(parts).strip()
        if tail:
            statements.append(tail)
    return statements


def _parse_sql_file(path: Path) -> list[str]:
    """Parse a .sql file into a list of executable statements with stat-keyed caching.

    Uses ``(os.fspath(path), st_dev, st_ino, st_mtime_ns, st_ctime_ns, st_size)``
    as the cache key (avoiding ``path.resolve()`` lstat chains while invalidating
    on content edits, mtime/size changes, and atomic rename replacements).
    Returns a fresh ``list[str]`` copied from an immutable cached ``tuple[str, ...]``.
    Missing or unreadable files propagate ``OSError`` unchanged.
    """
    st = os.stat(path)
    cache_key = (
        os.fspath(path),
        st.st_dev,
        st.st_ino,
        st.st_mtime_ns,
        st.st_ctime_ns,
        st.st_size,
    )
    with _PARSED_SQL_CACHE_LOCK:
        cached = _PARSED_SQL_CACHE.get(cache_key)
        if cached is not None:
            _PARSED_SQL_CACHE.move_to_end(cache_key)
            return list(cached)

    with open(path, "r", encoding="utf-8") as fh:
        st_read = os.fstat(fh.fileno())
        content = fh.read()
    parsed = tuple(_parse_sql_text(content))
    read_key = (
        os.fspath(path),
        st_read.st_dev,
        st_read.st_ino,
        st_read.st_mtime_ns,
        st_read.st_ctime_ns,
        st_read.st_size,
    )
    with _PARSED_SQL_CACHE_LOCK:
        _PARSED_SQL_CACHE[read_key] = parsed
        _PARSED_SQL_CACHE.move_to_end(read_key)
        while len(_PARSED_SQL_CACHE) > _PARSED_SQL_CACHE_MAX:
            _PARSED_SQL_CACHE.popitem(last=False)
    return list(parsed)


def _get_applied_migrations(conn: AnyConnection) -> set[int]:
    """Read the set of already-applied migration numbers.

    Uses the schema_version table. For backward compatibility with
    DBs that have schema_version <= 4 (the old inline system),
    returns {1, 2, 3, 4} as baseline.

    2026-06-22 (D7 fix): the previous implementation trusted
    ``schema_version.version`` to be the literal set of applied
    migrations, which meant a fresh DB that ran ``run_migrations``
    would claim versions 1..N were all applied even if the .sql
    files for some of them did not exist on disk.  We now intersect
    the recorded version with the actual files present, so:
      - a DB that says ``version=15`` but is missing
        ``migrations/009_kg_facts_entity_fks.sql`` will correctly
        re-run 009 the next time the runner starts.
      - a fresh DB that has no ``schema_version`` row is still
        treated as "nothing applied" (so the runner applies 1..N).
    """
    try:
        row = conn.execute("SELECT version FROM schema_version WHERE id=1").fetchone()
        if row is None:
            return set()
        version = row[0]
        # A version of 0 means "no migrations applied" (fresh DB or
        # fully rolled back via migrate_down).  Return empty so all
        # available migrations are re-applied.
        if version <= 0:
            return set()
        checksums = _get_checksums(conn)
        if checksums:
            return {int(k) for k in checksums.keys() if k.isdigit()}
        # Backward compat: old schema_version=4 means the old Python
        # inline helpers ran.  Previously we returned {1,2,3,4} to skip
        # those migrations, but that caused problems when the tables
        # they create were somehow missing (e.g. partial installs).
        # Since ALL migrations 000-004 are idempotent (IF NOT EXISTS /
        # ADD COLUMN with pre-flight skip), it is safe to re-run them.
        # Return empty set so every migration is attempted; existing
        # objects will be gracefully skipped.
        if version <= 4:
            return set()
        # For version >= 5, the version itself IS the highest applied
        # migration number, but only the migrations that actually
        # exist on disk are considered applied.  This protects
        # against drift between the recorded version and the file
        # set (e.g., a partial checkout, a manual file move, or a
        # downgrade where a new migration was rolled back via
        # ``migrate_down`` but the version row was bumped past it
        # by accident).
        available_nums = {num for num, _ in _get_available_migrations()}
        return {n for n in range(0, version + 1) if n in available_nums}
    except sqlite3.OperationalError:
        return set()


def _get_available_migrations() -> list[tuple[int, Path]]:
    """Discover numbered .sql files in the migrations/ directory.

    Returns sorted list of (number, path) tuples. Excludes `.down.sql`
    rollback files — those are only discovered by `_get_down_migrations`.
    """
    if not MIGRATIONS_DIR.exists():
        return []
    migrations = []
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if path.name.endswith(".down.sql"):
            continue
        try:
            num = int(path.stem.split("_")[0])
            migrations.append((num, path))
        except (ValueError, IndexError):
            logger.warning("Skipping non-numbered migration file: %s", path.name)
    return sorted(migrations)


def _get_down_migrations() -> list[tuple[int, Path]]:
    """Discover numbered .down.sql files in the migrations/ directory.

    Returns sorted list of (number, path) tuples.
    """
    if not MIGRATIONS_DIR.exists():
        return []
    migrations = []
    for path in sorted(MIGRATIONS_DIR.glob("*.down.sql")):
        try:
            num = int(path.stem.split("_")[0])
            migrations.append((num, path))
        except (ValueError, IndexError):
            logger.warning("Skipping non-numbered down migration file: %s", path.name)
    return sorted(migrations)


def _ensure_checksums_column(conn: AnyConnection) -> None:
    """Add checksums column to schema_version if it doesn't exist."""
    try:
        conn.execute(
            "ALTER TABLE schema_version ADD COLUMN checksums TEXT DEFAULT '{}'"
        )
    except sqlite3.OperationalError:
        pass


def _get_checksums(conn: AnyConnection) -> dict[str, str]:
    """Read stored migration file checksums from schema_version.

    Returns {migration_number_str: sha256_hex}. Returns empty dict if
    the column or row is missing.
    """
    try:
        row = conn.execute(
            "SELECT checksums FROM schema_version WHERE id=1"
        ).fetchone()
        if row and row[0]:
            parsed = json.loads(row[0])
            if isinstance(parsed, dict):
                return parsed
    except (sqlite3.OperationalError, json.JSONDecodeError, TypeError):
        pass
    return {}


def _backfill_empty_checksums(conn: AnyConnection) -> None:
    """Backfill empty checksums on upgraded DBs (M5).

    DBs that were migrated before the checksums column existed will
    have schema_version.version >= current applied set but an empty
    checksums dict (the column's DEFAULT '{}' kicked in). We
    backfill only when the column already exists AND the stored
    dict is empty/None — once a DB has any checksum written, the
    fail-closed integrity gate kicks in for all future runs.
    """
    try:
        col_check = conn.execute(
            "PRAGMA table_info(schema_version)"
        ).fetchall()
        has_checksums_col = any(r[1] == "checksums" for r in col_check)
    except sqlite3.OperationalError:
        return
    if not has_checksums_col:
        return
    existing = _get_checksums(conn)
    if existing:
        return  # fail-closed: once checksums are present, never overwrite
    # Read the recorded version so we only backfill checksums for
    # migrations that are actually considered applied.  Without this
    # cap, a legacy DB with version=4 would get checksums for ALL
    # available migrations (e.g. 1-73), causing _get_applied_migrations
    # to think every migration is already applied and skip the upgrade.
    try:
        row = conn.execute(
            "SELECT version FROM schema_version WHERE id=1"
        ).fetchone()
        recorded_version = row[0] if row else 0
    except sqlite3.OperationalError:
        recorded_version = 0
    # Legacy DBs (version <= 4): do NOT backfill checksums at all.
    # The old Python migration system used version numbers 1-4 for inline
    # helpers that created tables directly.  Checksumming the NEW SQL files
    # (001-004) would mark them as applied even when their tables may not
    # exist on a partially-migrated legacy DB.  Let _get_applied_migrations'
    # legacy path ({1,2,3,4}) handle these — migration 000 and 001-004 are
    # all IF NOT EXISTS and will gracefully no-op on tables that DO exist.
    if recorded_version <= 4:
        return
    available = {num: path for num, path in _get_available_migrations()}
    new_checksums: dict[str, str] = {}
    for num, path in available.items():
        if num <= recorded_version:
            new_checksums[str(num)] = hashlib.sha256(path.read_bytes()).hexdigest()
    if new_checksums:
        conn.execute(
            "UPDATE schema_version SET checksums = ? WHERE id = 1",
            (json.dumps(new_checksums),),
        )


def verify_checksums(conn: AnyConnection) -> list[tuple[int, str, str, str]]:
    """Verify on-disk migration file checksums against stored hashes.

    Returns a list of (migration_number, filename, stored_hash, actual_hash)
    tuples for every file whose hash does not match. An empty list means
    all applied migrations pass integrity check. Unapplied migrations and
    migration files without a stored checksum are not reported.
    """
    stored = _get_checksums(conn)
    if not stored:
        return []
    available = {num: path for num, path in _get_available_migrations()}
    mismatches: list[tuple[int, str, str, str]] = []
    for num_str, stored_hash in stored.items():
        num = int(num_str)
        path = available.get(num)
        if path is None:
            continue
        actual_hash = _hash_migration_file(path)
        if actual_hash != stored_hash:
            mismatches.append((num, path.name, stored_hash, actual_hash))
    return mismatches


def _enforce_checksum_integrity(conn: AnyConnection) -> None:
    """Verify stored checksums of applied migrations against current files.

    On subsequent runs, every already-applied migration file is hashed and
    compared to the SHA256 recorded when it was applied. If any file has
    been modified (tampered, edited, or rolled back incompletely), this
    raises a ``RuntimeError`` and refuses to apply further migrations until
    the schema integrity is restored. This is the OWASP A08-002 control.
    """
    mismatches = verify_checksums(conn)
    if mismatches:
        lines = [
            f"  {num:03d} {fname}: stored={stored} current={actual}"
            for num, fname, stored, actual in mismatches
        ]
        raise RuntimeError(
            "Migration checksum verification FAILED. The following applied "
            "migration file(s) no longer match the SHA256 recorded when they "
            "were applied:\n"
            + "\n".join(lines)
            + "\nRefusing to apply further migrations. Restore the original "
            "migration file(s), or roll back and re-apply them cleanly."
        )


def run_migrations(conn: AnyConnection, dry_run: bool = False) -> None:
    """Apply all pending migrations.

    This is the forward-only entry point for schema evolution. It
    replaces the inline Python migrations in memory_common.py.

    For reverse / rollback migrations, use migrate_down().

    Steps:
       1. Ensure schema_version table exists
       2. Ensure base schema (memories table + KG tables) via migration 000
       3. Read applied migrations
       4. Discover available .sql files
       5. Apply pending ones in order
       6. Update schema_version to current SCHEMA_VERSION
    """
    if dry_run:
        applied = _get_applied_migrations(conn)
        _enforce_checksum_integrity(conn)
        available = _get_available_migrations()
        pending = [(num, path) for num, path in available if num not in applied]
        if not pending:
            return
        if SCHEMA_STABLE and not _ALLOW_UNSTABLE_CTX.get() and any(num > SCHEMA_VERSION for num, _ in pending):
            offending = sorted({num for num, _ in pending if num > SCHEMA_VERSION})
            raise RuntimeError(
                f"Schema is locked at v{SCHEMA_VERSION} (SCHEMA_STABLE=True). "
                f"Cannot apply migration(s) > {SCHEMA_VERSION}: {offending}. "
                "Set SCHEMA_STABLE = False in migration_runner.py to add new migrations."
            )
        logger.info("[DRY RUN] Would apply %d migration(s):", len(pending))
        for num, path in pending:
            stmts = _parse_sql_file(path)
            logger.info("  %03d: %s (%d statement(s))", num, path.name, len(stmts))
            for stmt in stmts:
                for line in stmt.split("\n"):
                    logger.info("    %s", line)
        logger.info("  schema_version would advance to %d", SCHEMA_VERSION)
        return

    # Step 1-6: Acquire exclusive lock before any schema_version write,
    # checksum backfill, integrity check, or pending calculation so concurrent
    # startups cannot compute stale pending lists (P1-1).
    with _migration_lock(conn):
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_version ("
            "  id      INTEGER PRIMARY KEY CHECK (id = 1),"
            "  version INTEGER NOT NULL"
            "  )"
        )
        _ensure_checksums_column(conn)
        _backfill_empty_checksums(conn)

        # Read applied migrations and enforce SHA256 integrity gate (OWASP A08-002).
        _enforce_checksum_integrity(conn)
        applied = _get_applied_migrations(conn)

        available = _get_available_migrations()
        pending = [(num, path) for num, path in available if num not in applied]

        if not pending:
            _commit_if_in_transaction(conn)
            return

        if SCHEMA_STABLE and not _ALLOW_UNSTABLE_CTX.get() and any(num > SCHEMA_VERSION for num, _ in pending):
            offending = sorted({num for num, _ in pending if num > SCHEMA_VERSION})
            raise RuntimeError(
                f"Schema is locked at v{SCHEMA_VERSION} (SCHEMA_STABLE=True). "
                f"Cannot apply migration(s) > {SCHEMA_VERSION}: {offending}. "
                "Set SCHEMA_STABLE = False in migration_runner.py to add new migrations."
            )

        # Commit any pending setup/backfill transaction (e.g. _backfill_empty_checksums)
        # so SQLite honors PRAGMA foreign_keys = OFF.
        _commit_if_in_transaction(conn)
        try:
            _disable_foreign_keys(conn, context="run_migrations")
            deferred: set[int] = set()  # migrations with forward-ref failures
            allow_deferred = os.getenv("MEMORY_ALLOW_DEFERRED_MIGRATIONS") == "1"
            checksums = _get_checksums(conn)
            ver_row = conn.execute(
                "SELECT version FROM schema_version WHERE id=1"
            ).fetchone()
            current_version = int(ver_row[0]) if ver_row and ver_row[0] is not None else 0
            any_applied = False
            for num, path in pending:
                logger.info("Applying migration %03d: %s", num, path.name)
                statements = _parse_sql_file(path)
                file_checksum = hashlib.sha256(path.read_bytes()).hexdigest()
                was_deferred = False
                next_checksums = dict(checksums)
                next_version = max(current_version, min(SCHEMA_VERSION, num))
                with _migration_savepoint(conn, f"ami_mig_up_{num}"):
                    max_passes = max(len(statements), 1)
                    remaining_statements = list(statements)
                    for pass_idx in range(max_passes):
                        next_remaining = []
                        executed_in_pass = 0
                        for stmt in remaining_statements:
                            # Pre-flight: skip ALTER TABLE ADD COLUMN when the
                            # column already exists.
                            add_col_match = _ADD_COLUMN_RE.match(stmt)
                            if add_col_match:
                                tbl, col = add_col_match.group(1), add_col_match.group(2)
                                if _column_exists(conn, tbl, col):
                                    executed_in_pass += 1
                                    continue
                            try:
                                conn.execute(stmt)
                                executed_in_pass += 1
                            except sqlite3.OperationalError as e:
                                msg = str(e).lower()
                                if any(
                                    re.search(rf"\b{re.escape(kw)}\b", msg)
                                    for kw in (
                                        "already exists",
                                        "duplicate column",
                                        "duplicate index",
                                        "table already exists",
                                        "index already exists",
                                        "trigger already exists",
                                    )
                                ):
                                    logger.warning(
                                        "Migration %03d statement failed (idempotent, "
                                        "object already exists): %s",
                                        num,
                                        e,
                                    )
                                    executed_in_pass += 1
                                elif any(
                                    re.search(rf"\b{re.escape(kw)}\b", msg)
                                    for kw in ("no such table", "no such column")
                                ):
                                    next_remaining.append(stmt)
                                else:
                                    logger.error(
                                        "Migration %03d statement failed (non-idempotent): %s",
                                        num,
                                        e,
                                    )
                                    raise
                        remaining_statements = next_remaining
                        if not remaining_statements:
                            break
                        if executed_in_pass == 0:
                            # Made no progress in this pass; further passes won't help
                            break

                    if remaining_statements:
                        if allow_deferred:
                            was_deferred = True
                            deferred.add(num)
                            logger.warning(
                                "Migration %03d statement deferred (forward-ref: %d statement(s) unresolved)",
                                num,
                                len(remaining_statements),
                            )
                        else:
                            raise RuntimeError(
                                f"Migration {num:03d} ({path.name}) FAILED with {len(remaining_statements)} "
                                f"unresolved forward-reference statement(s):\n"
                                + "\n".join(f"  - {s}" for s in remaining_statements)
                                + "\nEnsure all referenced tables and columns exist in prior migrations or 000_base_schema.sql."
                            )
                    else:
                        # Persist version and checksum atomically with this migration's DDL.
                        next_checksums[str(num)] = file_checksum
                        conn.execute(
                            "CREATE TABLE IF NOT EXISTS schema_version ("
                            "  id INTEGER PRIMARY KEY CHECK (id = 1),"
                            "  version INTEGER NOT NULL"
                            ")"
                        )
                        _ensure_checksums_column(conn)
                        conn.execute(
                            "INSERT OR REPLACE INTO schema_version (id, version, checksums) VALUES (1, ?, ?)",
                            (next_version, json.dumps(next_checksums)),
                        )

                if not was_deferred:
                    checksums = next_checksums
                    current_version = next_version
                    any_applied = True

            if deferred and not allow_deferred:
                raise RuntimeError(
                    f"Migration execution finished with {len(deferred)} unresolved deferred migration(s): {sorted(deferred)}. "
                    "Refusing to update schema_version. Set MEMORY_ALLOW_DEFERRED_MIGRATIONS=1 to override."
                )

            if any_applied:
                try:
                    from save.pipeline import clear_pragma_cache

                    clear_pragma_cache()
                except Exception as exc:
                    logger.debug("clear_pragma_cache after run_migrations skipped: %s", exc)

            # Post-migration integrity audit: verify foreign key integrity
            try:
                fk_errors = conn.execute("PRAGMA foreign_key_check").fetchall()
                if fk_errors:
                    logger.error("Post-migration foreign_key_check detected %d violation(s): %s", len(fk_errors), fk_errors)
                    raise RuntimeError(
                        f"Post-migration integrity check FAILED: {len(fk_errors)} foreign key violation(s) detected: {fk_errors[:5]}"
                    )
            except sqlite3.OperationalError:
                pass

            # Post-migration hooks. Run AFTER the transaction commits so
            # the backfill can be retried independently if it fails.
            if any(num == 13 for num, _ in pending):
                try:
                    from crdt.crdt_field import backfill_from_memories

                    count = backfill_from_memories(conn)
                    logger.info(
                        "Migration 013: backfilled %d memory rows into memory_field_crdt",
                        count,
                    )
                except Exception as e:
                    logger.warning(
                        "Migration 013: backfill failed (non-fatal; will "
                        "retry on next save via _seed_note_into_field_crdt): %s",
                        e,
                    )
        except Exception as e:
            logger.error("Migration failed: %s", e)
            raise
        finally:
            _enable_foreign_keys(conn, context="run_migrations")


def migrate_down(conn: AnyConnection, target_version: int, dry_run: bool = False) -> None:
    """Rollback migrations to target_version.

    Applies down-migrations in reverse order (highest to lowest) for
    all migrations that are > target_version and have a corresponding
    .down.sql file. Acquires ``_migration_lock(conn)``, commits each
    down-migration together with its updated ``schema_version`` and
    checksums atomically, and runs post-rollback ``PRAGMA foreign_key_check``.
    """
    # Ensure schema_version table exists
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_version ("
        "  id      INTEGER PRIMARY KEY CHECK (id = 1),"
        "  version INTEGER NOT NULL"
        "  )"
    )
    _ensure_checksums_column(conn)

    applied = _get_applied_migrations(conn)
    down_migrations = _get_down_migrations()
    down_map = {num: path for num, path in down_migrations}

    to_rollback = sorted(
        [
            num
            for num in applied
            if (num > target_version or (target_version == 0 and num == 0))
            and num in down_map
        ],
        reverse=True,
    )

    if not to_rollback:
        logger.info(
            "No down-migrations needed to reach target version %d", target_version
        )
        return

    if dry_run:
        logger.info("[DRY RUN] Would roll back %d migration(s):", len(to_rollback))
        for num in to_rollback:
            path = down_map[num]
            stmts = _parse_sql_file(path)
            logger.info("  %03d: %s (%d statement(s))", num, path.name, len(stmts))
            for stmt in stmts:
                for line in stmt.split("\n"):
                    logger.info("    %s", line)
        logger.info("  schema_version would regress to %d", target_version)
        return

    with _migration_lock(conn):
        # Commit any pending setup transaction so SQLite honors PRAGMA foreign_keys = OFF.
        _commit_if_in_transaction(conn)
        try:
            _disable_foreign_keys(conn, context="migrate_down")
            # Re-read applied/checksums under lock to avoid stale snapshots.
            applied = _get_applied_migrations(conn)
            to_rollback = sorted(
                [
                    num
                    for num in applied
                    if (num > target_version or (target_version == 0 and num == 0))
                    and num in down_map
                ],
                reverse=True,
            )
            if not to_rollback:
                return

            checksums = _get_checksums(conn)
            for idx, num in enumerate(to_rollback):
                path = down_map[num]
                logger.info("Applying down-migration %03d: %s", num, path.name)
                statements = _parse_sql_file(path)
                next_checksums = dict(checksums)
                next_checksums.pop(str(num), None)
                if idx == len(to_rollback) - 1:
                    step_version = target_version
                else:
                    step_version = max(target_version, max(0, num - 1))
                with _migration_savepoint(conn, f"ami_mig_down_{num}"):
                    for stmt in statements:
                        conn.execute(stmt)

                    # Recreate schema_version if a down-migration (e.g. 001) dropped it.
                    conn.execute(
                        "CREATE TABLE IF NOT EXISTS schema_version ("
                        "  id INTEGER PRIMARY KEY CHECK (id = 1),"
                        "  version INTEGER NOT NULL"
                        ")"
                    )
                    _ensure_checksums_column(conn)
                    conn.execute(
                        "INSERT OR REPLACE INTO schema_version (id, version, checksums) VALUES (1, ?, ?)",
                        (step_version, json.dumps(next_checksums)),
                    )
                checksums = next_checksums

            try:
                from save.pipeline import clear_pragma_cache

                clear_pragma_cache()
            except Exception as exc:
                logger.debug("clear_pragma_cache after migrate_down skipped: %s", exc)

            # Post-rollback integrity audit: verify foreign key integrity.
            try:
                fk_errors = conn.execute("PRAGMA foreign_key_check").fetchall()
                if fk_errors:
                    logger.error(
                        "Post-rollback foreign_key_check detected %d violation(s): %s",
                        len(fk_errors),
                        fk_errors,
                    )
                    raise RuntimeError(
                        f"Post-rollback integrity check FAILED: {len(fk_errors)} foreign key violation(s) detected: {fk_errors[:5]}"
                    )
            except sqlite3.OperationalError:
                pass
        except Exception as e:
            logger.error("Down-migration failed: %s", e)
            raise
        finally:
            _enable_foreign_keys(conn, context="migrate_down")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run agentic-memory migrations")
    parser.add_argument(
        "--target-version",
        type=int,
        default=None,
        help="Target schema version to roll back to (triggers down-migrations)",
    )
    parser.add_argument(
        "--db",
        type=str,
        default=None,
        help="Path to the SQLite database file",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show pending migrations and SQL without executing",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help="Verify migration file checksums against stored hashes",
    )
    parser.add_argument(
        "--repair-checksum",
        type=int,
        default=None,
        help="Repair stored SHA256 checksum for a specific migration number",
    )
    args = parser.parse_args()

    if args.db is None:
        print("Usage: python migration_runner.py --db <path> [--target-version <N>] [--dry-run] [--verify] [--repair-checksum <N>]")
        sys.exit(1)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

    conn = sqlite3.connect(args.db)
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        if args.repair_checksum is not None:
            available = {num: path for num, path in _get_available_migrations()}
            if args.repair_checksum not in available:
                print(f"Error: Migration {args.repair_checksum:03d} not found in {MIGRATIONS_DIR}")
                sys.exit(1)
            path = available[args.repair_checksum]
            new_hash = hashlib.sha256(path.read_bytes()).hexdigest()
            checksums = _get_checksums(conn)
            checksums[str(args.repair_checksum)] = new_hash
            conn.execute(
                "UPDATE schema_version SET checksums = ? WHERE id = 1",
                (json.dumps(checksums),),
            )
            conn.commit()
            print(f"Repaired stored checksum for Migration {args.repair_checksum:03d} ({path.name}): {new_hash}")
        elif args.verify:
            mismatches = verify_checksums(conn)
            if not mismatches:
                print("All migration checksums match.")
            else:
                print(f"Checksum mismatch(es) detected ({len(mismatches)}):")
                for num, fname, stored, actual in mismatches:
                    print(f"  {num:03d} {fname}")
                    print(f"    stored: {stored}")
                    print(f"    actual: {actual}")
                sys.exit(1)
        elif args.target_version is not None:
            migrate_down(conn, args.target_version, dry_run=args.dry_run)
        else:
            run_migrations(conn, dry_run=args.dry_run)
    finally:
        conn.close()
