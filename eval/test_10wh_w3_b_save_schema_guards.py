"""10WH AM Wave-3 Lane B: save-path schema-init guards & saga atomicity tests."""

from __future__ import annotations

import gc
import os
import sqlite3
import threading
import traceback
from collections import Counter
from pathlib import Path

import pytest

from belief import belief_schema
from belief.belief_schema import (
    _BELIEF_SCHEMA_GUARD,
    clear_beliefs_schema_cache,
    ensure_beliefs_schema,
)
from fact import fact_schema
from fact.fact_schema import (
    _FACTS_SCHEMA_GUARD,
    clear_facts_schema_cache,
    ensure_facts_schema,
)
from infra.db import open_db
from infra.db_write_queue import ProxyConnection
from knowledge_graph import kg_schema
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
    _KG_SCHEMA_STATEMENTS,
    _SCHEMA_CACHE_MAX,
    _resolve_db_key,
    _SchemaInitGuard,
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
    from infra.db_write_queue import sqlite_write_queue

    monkeypatch.setenv("AGENTIC_MEMORY_DISABLE_EMBED_DAEMON", "1")
    monkeypatch.setenv("AGENTIC_MEMORY_EMBEDDING_ENABLED", "0")
    _clear_all_caches()

    db_path = tmp_path / "proxy_saves.db"
    target_db = os.path.realpath(str(db_path))
    test_tid = threading.get_ident()
    target_sessions: set[int] = set()
    target_sessions_lock = threading.Lock()

    orig_start_session = sqlite_write_queue.start_session

    def _tracking_start_session(session_db_path, timeout=None):
        conn = orig_start_session(session_db_path, timeout=timeout)
        if os.path.realpath(str(session_db_path)) == target_db and conn._session_id is not None:
            with target_sessions_lock:
                target_sessions.add(conn._session_id)
        return conn

    monkeypatch.setattr(sqlite_write_queue, "start_session", _tracking_start_session)

    with open_db(db_path) as conn:
        conn.commit()

    orig_exec = ProxyConnection.execute
    orig_script = ProxyConnection.executescript

    per_save_scripts: list[int] = []
    per_save_guarded_ddl: list[int] = []
    per_save_db_list_calls: list[int] = []

    def _is_target_call(conn: ProxyConnection) -> bool:
        if threading.get_ident() != test_tid:
            return False
        if conn._session_id is None:
            return False
        with target_sessions_lock:
            return conn._session_id in target_sessions

    for i in range(4):
        scripts = 0
        guarded_ddl = 0
        db_list_from_guard = 0

        def spy_exec(self, sql, *args, **kwargs):
            nonlocal guarded_ddl, db_list_from_guard
            if _is_target_call(self):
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
            if _is_target_call(self):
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


def test_same_inode_empty_recreate_reruns_ddl(tmp_path, monkeypatch):
    """Even when POSIX reuses the exact same (st_dev, st_ino) for a 0-byte DB, DDL runs."""
    db_path = tmp_path / "same_ino.db"
    conn1 = sqlite3.connect(str(db_path))
    try:
        _ensure_all(conn1)
        _assert_all_schema_objects(conn1)
        st1 = os.stat(os.path.realpath(str(db_path)))
    finally:
        conn1.close()

    # Simulate immediate inode reuse: unlink + recreate empty DB, and pin st_ino/st_dev.
    db_path.unlink()
    conn2 = sqlite3.connect(str(db_path))
    try:
        orig_stat = os.stat

        def _fake_stat(path, *args, **kwargs):
            st = orig_stat(path, *args, **kwargs)
            if os.path.realpath(str(path)) == os.path.realpath(str(db_path)):
                return os.stat_result(
                    (st.st_mode, st1.st_ino, st1.st_dev, st.st_nlink, st.st_uid, st.st_gid, st.st_size, st.st_atime, st.st_mtime, st.st_ctime)
                )
            return st

        monkeypatch.setattr(kg_schema.os, "stat", _fake_stat)
        _ensure_all(conn2)
        _assert_all_schema_objects(conn2)
    finally:
        conn2.close()


def test_same_inode_non_empty_recreate_reruns_ddl(tmp_path, monkeypatch):
    """Non-empty same-inode DB recreation (e.g. after open_db writes WAL/memories) reruns DDL."""
    db_path = tmp_path / "same_ino_nonempty.db"
    conn1 = sqlite3.connect(str(db_path))
    try:
        _ensure_all(conn1)
        _assert_all_schema_objects(conn1)
        st1 = os.stat(os.path.realpath(str(db_path)))
    finally:
        conn1.close()

    # Recreate via open_db() so the new file is non-empty (>= 4096 bytes) before _ensure_all.
    db_path.unlink()
    with open_db(db_path) as conn2:
        conn2.commit()
    assert db_path.stat().st_size > 0

    orig_stat = os.stat

    def _fake_stat(path, *args, **kwargs):
        st = orig_stat(path, *args, **kwargs)
        if os.path.realpath(str(path)) == os.path.realpath(str(db_path)):
            return os.stat_result(
                (st.st_mode, st1.st_ino, st1.st_dev, st.st_nlink, st.st_uid, st.st_gid, st.st_size, st.st_atime, st.st_mtime, st.st_ctime)
            )
        return st

    monkeypatch.setattr(kg_schema.os, "stat", _fake_stat)
    conn3 = sqlite3.connect(str(db_path))
    try:
        _ensure_all(conn3)
        _assert_all_schema_objects(conn3)
    finally:
        conn3.close()


def test_hoisted_db_size_avoids_redundant_stat_and_checks_inode(tmp_path, monkeypatch):
    """Passing _db_size skips redundant os.stat calls; mismatched inode ignores st_size==0."""
    db_path = tmp_path / "hoist_stat.db"
    conn = sqlite3.connect(str(db_path))
    try:
        pair = kg_schema._resolve_db_key_and_size(conn)
        assert pair is not None
        db_key, db_size = pair

        stat_calls = 0
        orig_stat = os.stat

        def _counting_stat(path, *args, **kwargs):
            nonlocal stat_calls
            stat_calls += 1
            return orig_stat(path, *args, **kwargs)

        monkeypatch.setattr(kg_schema.os, "stat", _counting_stat)
        next_size = None if db_size == 0 else db_size
        ensure_kg_schema(conn, _db_key=db_key, _db_size=db_size)
        ensure_kg_crdt_schema(conn, _db_key=db_key, _db_size=next_size)
        ensure_facts_schema(conn, _db_key=db_key, _db_size=next_size)
        ensure_beliefs_schema(conn, _db_key=db_key, _db_size=next_size)
        assert stat_calls == 0
        assert db_key in _KG_SCHEMA_GUARD._initialized
        assert db_key in _KG_CRDT_SCHEMA_GUARD._initialized
        assert db_key in _KG_ENTITY_REDIRECT_SCHEMA_GUARD._initialized
        assert db_key in _FACTS_SCHEMA_GUARD._initialized
        assert db_key in _BELIEF_SCHEMA_GUARD._initialized

        # Standalone ensure_kg_crdt_schema on a fresh 0-byte DB must not evict
        # _KG_CRDT_SCHEMA_GUARD when forwarding to ensure_kg_entity_redirect_schema.
        zero_crdt_path = tmp_path / "zero_crdt.db"
        crdt_conn = sqlite3.connect(str(zero_crdt_path))
        try:
            crdt_pair = kg_schema._resolve_db_key_and_size(crdt_conn)
            assert crdt_pair is not None and crdt_pair[1] == 0
            crdt_key = crdt_pair[0]
            ensure_kg_crdt_schema(crdt_conn)
            assert crdt_key in _KG_CRDT_SCHEMA_GUARD._initialized
            assert crdt_key in _KG_ENTITY_REDIRECT_SCHEMA_GUARD._initialized
        finally:
            crdt_conn.close()

        # When _db_size is omitted and key[0] now points to a different 0-byte inode,
        # the guard must NOT evict the original inode's cache entry.
        fake_key = (str(db_path), db_key[1], db_key[2] + 999999, db_key[3])
        guard = _SchemaInitGuard(("kg_entities",))
        guard._initialized.add(fake_key)
        gen_before = guard._generation

        def _zero_size_other_inode(path, *args, **kwargs):
            st = orig_stat(path, *args, **kwargs)
            return os.stat_result(
                (st.st_mode, db_key[2], db_key[1], st.st_nlink, st.st_uid, st.st_gid, 0, st.st_atime, st.st_mtime, st.st_ctime)
            )

        monkeypatch.setattr(kg_schema.os, "stat", _zero_size_other_inode)
        guard.run(conn, lambda _: True, db_key=fake_key)
        assert fake_key in guard._initialized
        assert guard._generation == gen_before
    finally:
        conn.close()


def test_invalidate_absent_key_does_not_bump_generation():
    """NIT-3: invalidate_key() is a no-op when key is absent from guard caches."""
    guard = _SchemaInitGuard(("t",))
    present_key = ("/fake/present.db", 1, 10, 91)
    absent_key = ("/fake/absent.db", 1, 20, 91)
    guard._initialized.add(present_key)
    gen_before = guard._generation

    guard.invalidate_key(absent_key)
    assert guard._generation == gen_before
    assert present_key in guard._initialized

    guard.invalidate_key(present_key)
    assert guard._generation == gen_before + 1
    assert present_key not in guard._initialized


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


class _DummyTxnConn:
    """Weakref-able dummy connection for exercising _SchemaInitGuard bounds."""

    def __init__(self, in_transaction: bool) -> None:
        self.in_transaction = in_transaction
        self.db_list_calls = 0

    def execute(self, sql: str, *args, **kwargs):
        if "database_list" in sql.lower():
            self.db_list_calls += 1
        raise AssertionError(f"unexpected execute: {sql}")


def test_cache_bound_enforced():
    """Guard caches clear via run() when reaching _SCHEMA_CACHE_MAX."""
    guard = _SchemaInitGuard(("t",), max_size=_SCHEMA_CACHE_MAX)

    # _initialized bound
    non_txn = _DummyTxnConn(in_transaction=False)
    for i in range(_SCHEMA_CACHE_MAX + 10):
        guard.run(non_txn, lambda _: True, db_key=(f"/fake/{i}.db", 1, i, 87))
    assert len(guard._initialized) == 10
    assert len(guard._initialized) <= _SCHEMA_CACHE_MAX

    # _pending bound
    in_txn = _DummyTxnConn(in_transaction=True)
    for i in range(_SCHEMA_CACHE_MAX + 10):
        guard.run(in_txn, lambda _: True, db_key=(f"/fake/p/{i}.db", 1, i, 87))
    assert len(guard._pending) == 10
    assert len(guard._pending) <= _SCHEMA_CACHE_MAX

    # _mem_initialized bound (keep wrappers alive so WeakKeyDictionary does not drop them)
    wrappers = [_DummyTxnConn(in_transaction=False) for _ in range(_SCHEMA_CACHE_MAX + 10)]
    for w in wrappers:
        guard.run(w, lambda _: True, db_key=None)
    assert len(guard._mem_initialized) == 10
    assert len(guard._mem_initialized) <= _SCHEMA_CACHE_MAX
    assert all(w.db_list_calls == 0 for w in wrappers)

    assert _KG_SCHEMA_GUARD._max_size == _SCHEMA_CACHE_MAX
    assert _KG_CRDT_SCHEMA_GUARD._max_size == _SCHEMA_CACHE_MAX
    assert _KG_ENTITY_REDIRECT_SCHEMA_GUARD._max_size == _SCHEMA_CACHE_MAX
    assert _FACTS_SCHEMA_GUARD._max_size == _SCHEMA_CACHE_MAX
    assert _BELIEF_SCHEMA_GUARD._max_size == _SCHEMA_CACHE_MAX


def test_shared_guard_ssot_and_db_key_shape(tmp_path):
    """fact_schema and belief_schema share the single _SchemaInitGuard implementation."""
    assert fact_schema._SchemaInitGuard is kg_schema._SchemaInitGuard
    assert belief_schema._SchemaInitGuard is kg_schema._SchemaInitGuard
    assert fact_schema._UNSET is kg_schema._UNSET
    assert belief_schema._UNSET is kg_schema._UNSET

    db_path = tmp_path / "key_shape.db"
    conn = sqlite3.connect(str(db_path))
    try:
        key = _resolve_db_key(conn)
        assert key is not None
        assert len(key) == 4
        st = os.stat(os.path.realpath(str(db_path)))
        assert key[0] == os.path.realpath(str(db_path))
        assert key[1] == int(st.st_dev)
        assert key[2] == int(st.st_ino)
    finally:
        conn.close()


def _drop_crdt_and_redirect_tables(db_path: Path) -> None:
    """Drop CRDT & redirect tables on an already-migrated DB to exercise fresh DDL."""
    raw = sqlite3.connect(str(db_path))
    try:
        for table in (
            "kg_entity_crdt",
            "kg_edge_crdt",
            "kg_entity_crdt_append",
            "kg_edge_crdt_append",
            "kg_entity_redirect",
        ):
            raw.execute(f"DROP TABLE IF EXISTS {table}")
        raw.commit()
    finally:
        raw.close()


def test_proxy_crdt_begin_immediate_rollback_atomicity(tmp_path):
    """P1 #1: ensure_kg_crdt_schema inside ProxyConnection BEGIN IMMEDIATE never commits early."""
    db_path = tmp_path / "proxy_crdt_saga.db"
    with open_db(db_path) as conn:
        conn.commit()
    _drop_crdt_and_redirect_tables(db_path)
    _clear_all_caches()

    with open_db(db_path) as p:
        p.execute("BEGIN IMMEDIATE")
        assert p.in_transaction is True
        ensure_kg_crdt_schema(p)
        assert p.in_transaction is True, "ensure_kg_crdt_schema committed inside active txn"
        p.rollback()
        assert p.in_transaction is False

    verify = sqlite3.connect(str(db_path))
    try:
        tables, _, _ = _schema_objects(verify)
        assert "kg_entity_crdt" not in tables
        assert "kg_edge_crdt" not in tables
        assert "kg_entity_redirect" not in tables
    finally:
        verify.close()

    # Subsequent non-txn call succeeds and commits both CRDT and redirect schemas.
    with open_db(db_path) as p:
        ensure_kg_crdt_schema(p)
        assert p.in_transaction is False

    verify2 = sqlite3.connect(str(db_path))
    try:
        tables, _, _ = _schema_objects(verify2)
        assert {
            "kg_entity_crdt",
            "kg_edge_crdt",
            "kg_entity_crdt_append",
            "kg_edge_crdt_append",
            "kg_entity_redirect",
        } <= tables
    finally:
        verify2.close()


def test_proxy_crdt_and_redirect_outside_txn_commit_cleanly(tmp_path):
    """P1 #2: outside a txn, ProxyConnection schema helpers commit all DDL and leave no live txn."""
    db_path = tmp_path / "proxy_crdt_autocommit.db"
    with open_db(db_path) as conn:
        conn.commit()
    _drop_crdt_and_redirect_tables(db_path)
    _clear_all_caches()

    with open_db(db_path) as p:
        assert p.in_transaction is False
        ensure_kg_crdt_schema(p)
        assert p.in_transaction is False
        assert len(_KG_CRDT_SCHEMA_GUARD._initialized) == 1
        assert len(_KG_CRDT_SCHEMA_GUARD._pending) == 0
        assert len(_KG_ENTITY_REDIRECT_SCHEMA_GUARD._initialized) == 1
        assert len(_KG_ENTITY_REDIRECT_SCHEMA_GUARD._pending) == 0

        ext = sqlite3.connect(str(db_path))
        try:
            tables, _, _ = _schema_objects(ext)
            assert "kg_entity_crdt" in tables
            assert "kg_entity_redirect" in tables
        finally:
            ext.close()

    # Standalone ensure_kg_entity_redirect_schema outside a txn on DB missing redirect table.
    db_path2 = tmp_path / "proxy_redirect_standalone.db"
    with open_db(db_path2) as conn:
        conn.commit()
    _drop_crdt_and_redirect_tables(db_path2)
    _clear_all_caches()

    with open_db(db_path2) as p2:
        assert p2.in_transaction is False
        ensure_kg_entity_redirect_schema(p2)
        assert p2.in_transaction is False
        assert len(_KG_ENTITY_REDIRECT_SCHEMA_GUARD._initialized) == 1
        assert len(_KG_ENTITY_REDIRECT_SCHEMA_GUARD._pending) == 0

        ext2 = sqlite3.connect(str(db_path2))
        try:
            tables2, _, _ = _schema_objects(ext2)
            assert "kg_entity_redirect" in tables2
        finally:
            ext2.close()


def test_swallowed_ddl_failure_does_not_poison_cache(tmp_path, monkeypatch):
    """P1 #3: read-only / swallowed DDL failures must not poison _initialized."""
    db_path = tmp_path / "ro_poison.db"
    setup = sqlite3.connect(str(db_path))
    try:
        for stmt in _KG_SCHEMA_STATEMENTS:
            setup.execute(stmt)
        setup.commit()
    finally:
        setup.close()

    # Read-only call sees core tables but fails on FTS5 + kg_extraction_stats.
    ro_conn = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)
    try:
        ensure_kg_schema(ro_conn)
    finally:
        ro_conn.close()
    assert len(_KG_SCHEMA_GUARD._initialized) == 0

    # Writable follow-up must create FTS5 virtual table, triggers, and extraction stats.
    rw_conn = sqlite3.connect(str(db_path))
    try:
        ensure_kg_schema(rw_conn)
        rw_conn.commit()
        tables, _, triggers = _schema_objects(rw_conn)
        assert "kg_entities_fts" in tables
        assert "kg_extraction_stats" in tables
        assert {"kg_entities_fts_ai", "kg_entities_fts_ad", "kg_entities_fts_au"} <= triggers
    finally:
        rw_conn.close()
    assert len(_KG_SCHEMA_GUARD._initialized) == 1

    # Also verify CRDT swallowed tenant-column error skips caching.
    crdt_db = tmp_path / "crdt_poison.db"
    import knowledge_graph.kg_crdt as kg_crdt_mod

    monkeypatch.setattr(kg_crdt_mod, "_ensure_kg_crdt_tenant_columns", lambda _c: False)
    c1 = sqlite3.connect(str(crdt_db))
    try:
        ensure_kg_crdt_schema(c1)
    finally:
        c1.close()
    assert len(_KG_CRDT_SCHEMA_GUARD._initialized) == 0
    assert len(_KG_CRDT_SCHEMA_GUARD._pending) == 0

    # Direct guard contract: init_fn returning False never caches in _mem_initialized either.
    guard = _SchemaInitGuard(("t",))
    w = _DummyTxnConn(in_transaction=False)
    guard.run(w, lambda _: False, db_key=None)
    assert len(guard._mem_initialized) == 0


def test_clear_generation_prevents_stale_reinsert():
    """NIT #6: clear() during in-flight init_fn prevents re-inserting the key."""
    guard = _SchemaInitGuard(("t",))
    key = ("/fake/gen.db", 1, 42, 87)

    def init_and_clear(_conn):
        guard.clear()
        return True

    non_txn = _DummyTxnConn(in_transaction=False)
    guard.run(non_txn, init_and_clear, db_key=key)
    assert key not in guard._initialized
    assert key not in guard._pending

    mem_conn = _DummyTxnConn(in_transaction=False)
    guard.run(mem_conn, init_and_clear, db_key=None)
    assert mem_conn not in guard._mem_initialized


def test_concurrent_ensure_thread_safety(tmp_path):
    """8 threads calling all schema ensure helpers concurrently succeed cleanly."""
    db_path = tmp_path / "concurrent.db"
    # Enable WAL once before spawning workers so concurrent PRAGMA journal_mode=WAL
    # cannot fail on one thread before barrier.wait() and deadlock the rest.
    init_conn = sqlite3.connect(str(db_path), timeout=30.0)
    try:
        init_conn.execute("PRAGMA journal_mode=WAL")
    finally:
        init_conn.close()

    errors: list[Exception] = []
    barrier = threading.Barrier(8, timeout=10.0)

    def worker() -> None:
        conn = sqlite3.connect(str(db_path), timeout=30.0)
        try:
            barrier.wait()
            for _ in range(5):
                _ensure_all(conn)
        except Exception as exc:
            barrier.abort()
            errors.append(exc)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30.0)
        assert not t.is_alive(), "concurrent ensure worker thread hung"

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
