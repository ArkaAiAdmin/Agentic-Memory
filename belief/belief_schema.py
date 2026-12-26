"""Belief assertions schema for agentic-memory.

The ``belief_assertions`` table stores the agent's model of its own
knowledge state — distinguishing "what is true" (kg_facts) from
"what I believe" (belief_assertions) and the evidence that connects them.

Every kg_facts row MAY have a corresponding belief_assertions row
(the belief layer is additive — does not change kg_facts semantics).
"""

from __future__ import annotations

import contextlib
import logging
import os
import sqlite3
import threading
import weakref
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from infra.db import AnyConnection

logger = logging.getLogger(__name__)

_SCHEMA_CACHE_MAX = 256


def _current_schema_version() -> int:
    try:
        from infra.migration_runner import SCHEMA_VERSION

        return int(SCHEMA_VERSION)
    except Exception:
        return 0


def _resolve_db_key(conn: AnyConnection) -> tuple[str, int, int] | None:
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
    except Exception:
        return None
    db_file = ""
    for row in rows:
        if len(row) >= 3 and row[1] == "main":
            db_file = str(row[2] or "")
            break
    if not db_file and rows and len(rows[0]) >= 3:
        db_file = str(rows[0][2] or "")
    if not db_file or db_file == ":memory:":
        return None
    try:
        resolved = os.path.realpath(db_file)
        st_ino = os.stat(resolved).st_ino
    except OSError:
        return None
    return (resolved, int(st_ino), _current_schema_version())


class _SchemaInitGuard:
    """Thread-safe bounded cache preventing redundant DDL per ``(path, st_ino, schema_version)``."""

    def __init__(
        self,
        required_objects: tuple[str, ...],
        max_size: int = _SCHEMA_CACHE_MAX,
    ) -> None:
        self._required_objects = required_objects
        self._max_size = max_size
        self._lock = threading.Lock()
        self._initialized: set[tuple[str, int, int]] = set()
        self._pending: set[tuple[str, int, int]] = set()
        self._mem_initialized: weakref.WeakKeyDictionary[Any, set[int]] = (
            weakref.WeakKeyDictionary()
        )

    def clear(self) -> None:
        with self._lock:
            self._initialized.clear()
            self._pending.clear()
            self._mem_initialized.clear()

    def _committed_objects_present(self, resolved_path: str) -> bool:
        if not self._required_objects:
            return False
        uri = f"{Path(resolved_path).as_uri()}?mode=ro"
        placeholders = ",".join("?" for _ in self._required_objects)
        try:
            with contextlib.closing(
                sqlite3.connect(uri, uri=True, timeout=0.1)
            ) as ro_conn:
                rows = ro_conn.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type IN ('table', 'index', 'trigger') "
                    f"AND name IN ({placeholders})",
                    self._required_objects,
                ).fetchall()
            present = {str(r[0]) for r in rows}
            return all(name in present for name in self._required_objects)
        except Exception:
            return False

    def run(
        self,
        conn: AnyConnection,
        init_fn: Callable[[AnyConnection], None],
        *,
        db_key: tuple[str, int, int] | None = None,
    ) -> None:
        key = db_key if db_key is not None else _resolve_db_key(conn)
        if key is not None:
            with self._lock:
                if key in self._initialized:
                    return
                is_pending = key in self._pending
            if is_pending and self._committed_objects_present(key[0]):
                with self._lock:
                    self._pending.discard(key)
                    if len(self._initialized) >= self._max_size:
                        self._initialized.clear()
                    self._initialized.add(key)
                return
            if is_pending:
                with self._lock:
                    self._pending.discard(key)
            init_fn(conn)
            still_in_txn = bool(getattr(conn, "in_transaction", False))
            with self._lock:
                if still_in_txn:
                    if len(self._pending) >= self._max_size:
                        self._pending.clear()
                    self._pending.add(key)
                else:
                    self._pending.discard(key)
                    if len(self._initialized) >= self._max_size:
                        self._initialized.clear()
                    self._initialized.add(key)
            return

        # :memory: or unstat-able connection — never alias via id(conn).
        in_txn = bool(getattr(conn, "in_transaction", False))
        schema_ver = _current_schema_version()
        if not in_txn:
            with self._lock:
                try:
                    versions = self._mem_initialized.get(conn)
                except TypeError:
                    versions = None
                if versions is not None and schema_ver in versions:
                    return
        init_fn(conn)
        if not bool(getattr(conn, "in_transaction", False)):
            with self._lock:
                try:
                    versions = self._mem_initialized.get(conn)
                    if versions is None:
                        if len(self._mem_initialized) >= self._max_size:
                            self._mem_initialized.clear()
                        versions = set()
                        self._mem_initialized[conn] = versions
                    versions.add(schema_ver)
                except TypeError:
                    pass

_BELIEF_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS belief_assertions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fact_id INTEGER REFERENCES kg_facts(id) ON DELETE CASCADE,
    memory_id TEXT REFERENCES memories(id) ON DELETE SET NULL,
    belief_status TEXT NOT NULL DEFAULT 'active',
    confidence REAL DEFAULT 1.0,
    epistemic_source TEXT NOT NULL DEFAULT 'agent',
    asserting_agent_id TEXT,
    evidence_chain TEXT,
    rationale TEXT,
    certainty_tier TEXT DEFAULT 'likely',
    last_reviewed_at REAL,
    review_count INTEGER DEFAULT 0,
    created_at REAL,
    updated_at REAL,
    tenant_id TEXT NOT NULL DEFAULT 'default',
    UNIQUE(fact_id)
);

CREATE INDEX IF NOT EXISTS idx_belief_assertions_source ON belief_assertions(epistemic_source);
CREATE INDEX IF NOT EXISTS idx_belief_assertions_certainty ON belief_assertions(certainty_tier);
CREATE INDEX IF NOT EXISTS idx_belief_assertions_confidence ON belief_assertions(confidence);
CREATE INDEX IF NOT EXISTS idx_belief_assertions_agent ON belief_assertions(asserting_agent_id);
"""


_BELIEF_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS belief_assertions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        fact_id INTEGER REFERENCES kg_facts(id) ON DELETE CASCADE,
        memory_id TEXT REFERENCES memories(id) ON DELETE SET NULL,
        belief_status TEXT NOT NULL DEFAULT 'active',
        confidence REAL DEFAULT 1.0,
        epistemic_source TEXT NOT NULL DEFAULT 'agent',
        asserting_agent_id TEXT,
        evidence_chain TEXT,
        rationale TEXT,
        certainty_tier TEXT DEFAULT 'likely',
        last_reviewed_at REAL,
        review_count INTEGER DEFAULT 0,
        created_at REAL,
        updated_at REAL,
        tenant_id TEXT NOT NULL DEFAULT 'default',
        UNIQUE(fact_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_belief_assertions_source ON belief_assertions(epistemic_source)",
    "CREATE INDEX IF NOT EXISTS idx_belief_assertions_certainty ON belief_assertions(certainty_tier)",
    "CREATE INDEX IF NOT EXISTS idx_belief_assertions_confidence ON belief_assertions(confidence)",
    "CREATE INDEX IF NOT EXISTS idx_belief_assertions_agent ON belief_assertions(asserting_agent_id)",
)

_BELIEF_SCHEMA_GUARD = _SchemaInitGuard(
    (
        "belief_assertions",
        "idx_belief_assertions_source",
        "idx_belief_assertions_certainty",
        "idx_belief_assertions_confidence",
        "idx_belief_assertions_agent",
    )
)


def clear_beliefs_schema_cache() -> None:
    """Clear the initialized-DB guard cache for ``ensure_beliefs_schema``."""
    _BELIEF_SCHEMA_GUARD.clear()


def _init_beliefs_schema_unlocked(conn: AnyConnection) -> None:
    for stmt in _BELIEF_SCHEMA_STATEMENTS:
        conn.execute(stmt)


def ensure_beliefs_schema(
    conn: AnyConnection,
    *,
    _db_key: tuple[str, int, int] | None = None,
) -> None:
    """Create the ``belief_assertions`` table and indexes if they don't exist.

    Idempotent and guarded per ``(resolved_db_path, st_ino, schema_version)``.
    Executes individual statements instead of ``executescript()`` so active
    transactions and sagas are never implicitly committed.
    """
    _BELIEF_SCHEMA_GUARD.run(conn, _init_beliefs_schema_unlocked, db_key=_db_key)
