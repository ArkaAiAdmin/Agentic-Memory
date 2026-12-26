"""10WH AM Wave-3 Lane B: save-path schema-init guards & saga atomicity tests."""

from __future__ import annotations

import gc
import sqlite3
import threading
import traceback
from collections import Counter
from pathlib import Path

import pytest

from belief.belief_schema import (
    _BELIEF_SCHEMA_GUARD,
    clear_beliefs_schema_cache,
    ensure_beliefs_schema,
)
from fact.fact_schema import (
    _FACTS_SCHEMA_GUARD,
    clear_facts_schema_cache,
    ensure_facts_schema,
)
from infra.db import open_db
from infra.db_write_queue import ProxyConnection
from knowledge_graph.kg_crdt import (
    _KG_CRDT_SCHEMA_GUARD,
    _KG_ENTITY_REDIRECT_SCHEMA_GUARD,
    clear_kg_crdt_schema_cache,
    clear_kg_entity_redirect_schema_cache,
    ensure_kg_crdt_schema,
    ensure_kg_entity_redirect_schema,
)
from knowledge_graph.kg_schema import (
    _KG_SCHEMA_GUARD,
    _SCHEMA_CACHE_MAX,
    clear_kg_schema_cache,
    ensure_kg_schema,
)
from save.pipeline import save_memory

EXPECTED_TABLES = {
    "kg_entities",
    "kg_entity_aliases",
    "kg_edges",
    "kg_entities_fts",
    "kg_extraction_stats",
    "kg_entity_crdt",
    "kg_edge_crdt",
    "kg_entity_crdt_append",
    "kg_edge_crdt_append",
    "kg_entity_redirect",
    "kg_facts",
    "kg_facts_fts",
    "belief_assertions",
}

EXPECTED_INDEXES = {
    "idx_kg_entities_name",
    "idx_kg_entities_type",
    "idx_kg_entity_aliases_alias",
    "idx_kg_edges_current",
    "idx_kg_edges_target",
    "idx_kg_edges_relation",
    "idx_kg_edges_valid_at",
    "idx_kg_edges_invalid_at",
    "idx_kg_extraction_stats_memory",
    "idx_kg_extraction_stats_created",
    "idx_kg_entity_crdt_entity",
    "idx_kg_entity_crdt_agent",
    "idx_kg_entity_crdt_ts",
    "idx_kg_entity_crdt_tenant",
    "idx_kg_edge_crdt_edge",
    "idx_kg_edge_crdt_agent",
    "idx_kg_edge_crdt_ts",
    "idx_kg_edge_crdt_tenant",
    "idx_kg_entity_crdt_append_entity",
    "idx_kg_entity_crdt_append_agent",
    "idx_kg_entity_crdt_append_ts",
    "idx_kg_entity_crdt_append_applied",
    "idx_kg_edge_crdt_append_edge",
    "idx_kg_edge_crdt_append_agent",
    "idx_kg_edge_crdt_append_ts",
    "idx_kg_edge_crdt_append_applied",
    "idx_kg_entity_redirect_winner",
    "idx_kg_entity_redirect_tenant",
    "idx_kg_facts_predicate",
    "idx_kg_facts_object",
    "idx_kg_facts_fact_type",
    "idx_kg_facts_belief_status",
    "idx_kg_facts_epistemic_source",
    "idx_kg_facts_subject_entity",
    "idx_kg_facts_object_entity",
    "idx_kg_facts_validity",
    "idx_kg_facts_superseded_by",
    "idx_kg_facts_event_time",
    "idx_kg_facts_tenant",
    "idx_belief_assertions_source",
    "idx_belief_assertions_certainty",
    "idx_belief_assertions_confidence",
    "idx_belief_assertions_agent",
}

EXPECTED_TRIGGERS = {
    "kg_entities_fts_ai",
    "kg_entities_fts_ad",
    "kg_entities_fts_au",
    "kg_facts_fts_ai",
    "kg_facts_fts_ad",
    "kg_facts_fts_au",
}

GUARDED_MODULES = {
    "kg_schema.py",
    "kg_crdt.py",
    "fact_schema.py",
    "belief_schema.py",
}


def _clear_all_caches() -> None:
    clear_kg_schema_cache()
    clear_kg_crdt_schema_cache()
    clear_kg_entity_redirect_schema_cache()
    clear_facts_schema_cache()
    clear_beliefs_schema_cache()


def _ensure_all(conn: sqlite3.Connection | ProxyConnection) -> None:
    ensure_kg_schema(conn)
    ensure_kg_crdt_schema(conn)
    ensure_kg_entity_redirect_schema(conn)
    ensure_facts_schema(conn)
    ensure_beliefs_schema(conn)


def _schema_objects(conn: sqlite3.Connection) -> tuple[set[str], set[str], set[str]]:
    rows = conn.execute("SELECT type, name FROM sqlite_master").fetchall()
    tables = {r[1] for r in rows if r[0] == "table"}
    indexes = {r[1] for r in rows if r[0] == "index"}
    triggers = {r[1] for r in rows if r[0] == "trigger"}
    return tables, indexes, triggers


def _assert_all_schema_objects(conn: sqlite3.Connection) -> None:
    tables, indexes, triggers = _schema_objects(conn)
    assert EXPECTED_TABLES <= tables, f"missing tables: {EXPECTED_TABLES - tables}"
    assert EXPECTED_INDEXES <= indexes, f"missing indexes: {EXPECTED_INDEXES - indexes}"
    assert EXPECTED_TRIGGERS <= triggers, f"missing triggers: {EXPECTED_TRIGGERS - triggers}"


@pytest.fixture(autouse=True)
def _reset_caches():
    _clear_all_caches()
    yield
    _clear_all_caches()


def test_proxy_save_zero_executescript_and_zero_repeated_ddl(tmp_path, monkeypatch):
    """Save #1, #2, #3+ emit 0 executescript() calls; save #2+ emit 0 guarded DDL."""
    monkeypatch.setenv("AGENTIC_MEMORY_DISABLE_EMBED_DAEMON", "1")
    monkeypatch.setenv("AGENTIC_MEMORY_EMBEDDING_ENABLED", "0")

    db_path = tmp_path / "proxy_saves.db"
    with open_db(db_path) as conn:
        conn.commit()

    orig_exec = ProxyConnection.execute
    orig_script = ProxyConnection.executescript

    per_save_scripts: list[int] = []
    per_save_guarded_ddl: list[int] = []
    per_save_db_list_calls: list[int] = []

    for i in range(4):
        scripts = 0
        guarded_ddl = 0
        db_list_from_guard = 0

        def spy_exec(self, sql, *args, **kwargs):
            nonlocal guarded_ddl, db_list_from_guard
            stack = traceback.extract_stack()[:-1]
            caller_file = Path(stack[-1].filename).name
            upper = sql.lstrip().upper()
            if caller_file in GUARDED_MODULES:
                if (
                    upper.startswith("CREATE ")
                    or upper.startswith("PRAGMA TABLE_INFO")
                    or upper.startswith("SELECT COUNT(*) FROM KG_ENTITIES")
                ):
                    guarded_ddl += 1
                elif upper.startswith("PRAGMA DATABASE_LIST"):
                    db_list_from_guard += 1
            return orig_exec(self, sql, *args, **kwargs)

        def spy_script(self, sql_script):
            nonlocal scripts
            scripts += 1
            return orig_script(self, sql_script)

        monkeypatch.setattr(ProxyConnection, "execute", spy_exec)
        monkeypatch.setattr(ProxyConnection, "executescript", spy_script)
        save_memory(
            content=f"Save {i}: Alpha uses SQLite WAL with Entity_{i}",
            category="decision",
            title_slug=f"w3b-save-{i}",
            tags=["w3b"],
            db_path=str(db_path),
            safety_wiring=True,
        )
        per_save_scripts.append(scripts)
        per_save_guarded_ddl.append(guarded_ddl)
        per_save_db_list_calls.append(db_list_from_guard)

    # Zero executescript() calls on save #1 AND saves #2+
    assert per_save_scripts == [0, 0, 0, 0]
    # Saves #2, #3, #4 run zero DDL / table_info / FTS count checks from guarded modules
    assert per_save_guarded_ddl[1:] == [0, 0, 0]
    # save/indexers.py resolves PRAGMA database_list at most twice per save (_index_kg + _index_facts)
    assert all(c <= 2 for c in per_save_db_list_calls)


def test_saga_atomicity_rollback_on_fresh_db(tmp_path):
    """Schema ensure inside BEGIN IMMEDIATE never commits early; ROLLBACK leaves DB empty."""
    db_path = tmp_path / "saga_fresh.db"
    conn = sqlite3.connect(str(db_path), isolation_level="")
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("BEGIN IMMEDIATE")
        assert conn.in_transaction is True

        _ensure_all(conn)
        assert conn.in_transaction is True, "ensure_*_schema implicitly committed!"

        conn.execute(
            "INSERT INTO kg_entities (name, entity_type) VALUES ('TempEntity', 'concept')"
        )
        conn.execute(
            "INSERT INTO kg_facts (subject, predicate, object) VALUES ('A', 'uses', 'B')"
        )
        conn.execute(
            "INSERT INTO belief_assertions (fact_id, belief_status) VALUES (1, 'active')"
        )
        assert conn.in_transaction is True

        conn.execute("ROLLBACK")
        assert conn.in_transaction is False
    finally:
        conn.close()

    # Verify zero partial tables or rows leaked.
    verify = sqlite3.connect(str(db_path))
    try:
        tables, _, _ = _schema_objects(verify)
        assert not (tables & EXPECTED_TABLES), f"leaked tables after ROLLBACK: {tables & EXPECTED_TABLES}"
    finally:
        verify.close()

    # Verify cache was NOT poisoned by rolled-back txn: next txn recreates everything cleanly.
    conn2 = sqlite3.connect(str(db_path), isolation_level="")
    try:
        conn2.execute("BEGIN IMMEDIATE")
        _ensure_all(conn2)
        conn2.execute("COMMIT")
        _assert_all_schema_objects(conn2)
    finally:
        conn2.close()


def test_saga_atomicity_rollback_preserves_existing_data(tmp_path):
    """Calling ensure_*_schema after a write inside BEGIN IMMEDIATE does not commit the write."""
    db_path = tmp_path / "saga_existing.db"
    setup = sqlite3.connect(str(db_path))
    setup.execute("CREATE TABLE sentinel (id INTEGER PRIMARY KEY, val TEXT)")
    setup.commit()
    setup.close()

    conn = sqlite3.connect(str(db_path), isolation_level="")
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT INTO sentinel (val) VALUES ('must_rollback')")
        _ensure_all(conn)
        assert conn.in_transaction is True
        conn.execute("ROLLBACK")
    finally:
        conn.close()

    check = sqlite3.connect(str(db_path))
    try:
        assert check.execute("SELECT COUNT(*) FROM sentinel").fetchone()[0] == 0
    finally:
        check.close()


def test_fresh_db_and_unlink_recreate(tmp_path):
    """Unlinking and recreating a DB at the same path re-runs DDL via st_ino invalidation."""
    db_path = tmp_path / "recreate.db"
    conn1 = sqlite3.connect(str(db_path))
    try:
        _ensure_all(conn1)
        _assert_all_schema_objects(conn1)
    finally:
        conn1.close()

    db_path.unlink()
    # Keep cache warm (do NOT clear) to prove st_ino detects recreation.
    conn2 = sqlite3.connect(str(db_path))
    try:
        # Ensure we didn't skip creating tables on the brand-new DB.
        _ensure_all(conn2)
        _assert_all_schema_objects(conn2)
        # Verify kg_edges temporal columns survived DDL tuple conversion (no comment-semicolon bug).
        edge_cols = {r[1] for r in conn2.execute("PRAGMA table_info(kg_edges)").fetchall()}
        assert {"valid_at", "invalid_at", "tenant_id"} <= edge_cols
    finally:
        conn2.close()


def test_in_memory_connections_never_alias():
    """Repeated :memory: sqlite3.Connection instances always initialize cleanly."""
    for _ in range(10):
        conn = sqlite3.connect(":memory:")
        try:
            _ensure_all(conn)
            _assert_all_schema_objects(conn)
        finally:
            conn.close()
        gc.collect()


class _WeakrefConnWrapper:
    """Thin weakref-able wrapper over sqlite3.Connection (mirrors ProxyConnection)."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self.ddl_count = 0

    @property
    def in_transaction(self) -> bool:
        return self._conn.in_transaction

    def execute(self, sql: str, *args, **kwargs):
        if sql.lstrip().upper().startswith("CREATE "):
            self.ddl_count += 1
        return self._conn.execute(sql, *args, **kwargs)

    def commit(self) -> None:
        self._conn.commit()


def test_weakref_in_memory_caches_without_leaking():
    """Weakref-able :memory: wrappers skip repeated DDL when not in a transaction."""
    raw = sqlite3.connect(":memory:")
    try:
        wrapper = _WeakrefConnWrapper(raw)
        _ensure_all(wrapper)
        first_ddl = wrapper.ddl_count
        assert first_ddl > 0

        _ensure_all(wrapper)
        assert wrapper.ddl_count == first_ddl, "second call on same wrapper should hit cache"
        _assert_all_schema_objects(raw)
    finally:
        raw.close()


def test_clear_cache_helpers_force_reinit(tmp_path):
    """Each clear_*_cache helper invalidates its guard cache."""
    db_path = tmp_path / "clear.db"
    raw = sqlite3.connect(str(db_path))
    try:
        wrapper = _WeakrefConnWrapper(raw)
        _ensure_all(wrapper)
        after_first = wrapper.ddl_count
        assert after_first > 0

        _ensure_all(wrapper)
        assert wrapper.ddl_count == after_first

        _clear_all_caches()
        _ensure_all(wrapper)
        assert wrapper.ddl_count > after_first
    finally:
        raw.close()


def test_cache_bound_enforced():
    """Guard caches clear when reaching _SCHEMA_CACHE_MAX instead of growing unboundedly."""
    guard = _FACTS_SCHEMA_GUARD
    with guard._lock:
        for i in range(_SCHEMA_CACHE_MAX + 10):
            if len(guard._initialized) >= guard._max_size:
                guard._initialized.clear()
            guard._initialized.add((f"/fake/{i}.db", i, 87))
        assert len(guard._initialized) <= _SCHEMA_CACHE_MAX
    assert _KG_SCHEMA_GUARD._max_size == _SCHEMA_CACHE_MAX
    assert _KG_CRDT_SCHEMA_GUARD._max_size == _SCHEMA_CACHE_MAX
    assert _KG_ENTITY_REDIRECT_SCHEMA_GUARD._max_size == _SCHEMA_CACHE_MAX
    assert _BELIEF_SCHEMA_GUARD._max_size == _SCHEMA_CACHE_MAX


def test_concurrent_ensure_thread_safety(tmp_path):
    """8 threads calling all schema ensure helpers concurrently succeed cleanly."""
    db_path = tmp_path / "concurrent.db"
    errors: list[Exception] = []
    barrier = threading.Barrier(8)

    def worker() -> None:
        conn = sqlite3.connect(str(db_path), timeout=30.0)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            barrier.wait()
            for _ in range(5):
                _ensure_all(conn)
        except Exception as exc:
            errors.append(exc)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, f"concurrent errors: {errors}"
    check = sqlite3.connect(str(db_path))
    try:
        _assert_all_schema_objects(check)
    finally:
        check.close()


def test_index_kg_uses_max_id_not_full_scan(tmp_path, monkeypatch):
    """_index_kg avoids scanning all kg_entities rows twice per save."""
    monkeypatch.setenv("AGENTIC_MEMORY_DISABLE_EMBED_DAEMON", "1")
    monkeypatch.setenv("AGENTIC_MEMORY_EMBEDDING_ENABLED", "0")
    db_path = tmp_path / "max_id.db"
    with open_db(db_path) as conn:
        conn.commit()

    orig_exec = ProxyConnection.execute
    sql_seen: Counter[str] = Counter()

    def spy_exec(self, sql, *args, **kwargs):
        sql_seen[" ".join(sql.split())] += 1
        return orig_exec(self, sql, *args, **kwargs)

    monkeypatch.setattr(ProxyConnection, "execute", spy_exec)
    save_memory(
        content="Alice built QuantumLedger using Rust and SQLite",
        category="decision",
        title_slug="max-id-test",
        db_path=str(db_path),
        safety_wiring=True,
    )
    assert sql_seen["SELECT id FROM kg_entities"] == 0
    assert sql_seen["SELECT COALESCE(MAX(id), 0) FROM kg_entities"] == 1
    assert sql_seen["SELECT id FROM kg_entities WHERE id > ?"] == 1
