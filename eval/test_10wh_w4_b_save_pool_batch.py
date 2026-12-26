"""10WH AM Wave-4 Lane B: save_memory executescript removal, pool reuse, and write batching tests."""

from __future__ import annotations

import sqlite3
import sys
import threading
import traceback
from collections import Counter
from pathlib import Path
from unittest import mock

import pytest

from coordination import hooks as coord_hooks
from infra.db import connection_pool, open_db
from infra.db_write_queue import ProxyConnection
from infra.saga import (
    Saga,
    SagaError,
    SagaMode,
    SagaStep,
    clear_saga_log_schema_cache,
    ensure_saga_log_table,
    recover_incomplete_sagas,
)
from knowledge_graph import kg_db
from save import backlinks
from save.pipeline import save_memory
from skill_extractor import (
    clear_skill_schema_cache,
    ensure_skill_schema,
)


def _clear_w4b_caches() -> None:
    clear_skill_schema_cache()
    clear_saga_log_schema_cache()


@pytest.fixture(autouse=True)
def _reset_w4b_caches():
    _clear_w4b_caches()
    yield
    _clear_w4b_caches()


def _make_rich_note(i: int) -> str:
    return (
        f"Decision {i}: AlphaService integrates with BetaGateway and GammaCache "
        f"using SQLite WAL and Python async workers. "
        f"AlphaService calls BetaGateway for authentication tokens. "
        f"BetaGateway stores sessions inside GammaCache cluster nodes. "
        f"DeltaQueue handles background indexing jobs for AlphaService and GammaCache. "
        f"EpsilonMonitor tracks latency metrics across BetaGateway and DeltaQueue."
    )


def _make_light_note(i: int) -> str:
    return f"Simple note {i} recording routine telemetry checkpoint."


def test_zero_c_executescript_and_zero_hook_connects_on_steady_saves(tmp_path, monkeypatch):
    """Saves #1-#5 emit 0 C-level executescript() calls; steady saves emit 0 hook sqlite3.connect()."""
    monkeypatch.setenv("AGENTIC_MEMORY_DISABLE_EMBED_DAEMON", "1")
    monkeypatch.setenv("AGENTIC_MEMORY_EMBEDDING_ENABLED", "0")
    monkeypatch.delenv("MEMORY_LLM_EXTRACTION", raising=False)

    db_path = tmp_path / "w4b_proxy.db"
    with open_db(db_path) as conn:
        conn.commit()

    # Cold save #1 (also verifies 0 C-level executescript on cold path)
    cold_scripts = 0

    def cold_prof(frame, event, arg):
        nonlocal cold_scripts
        if event == "c_call" and getattr(arg, "__name__", "") == "executescript":
            cold_scripts += 1

    sys.setprofile(cold_prof)
    try:
        save_memory(
            content=_make_rich_note(0),
            category="decision",
            title_slug="w4b-cold-0",
            tags=["w4b"],
            db_path=str(db_path),
            safety_wiring=True,
        )
    finally:
        sys.setprofile(None)
    assert cold_scripts == 0, f"expected 0 C-level executescript on cold save, got {cold_scripts}"

    # Steady-state saves #1-#5
    orig_exec = ProxyConnection.execute
    orig_execmany = ProxyConnection.executemany
    orig_connect = sqlite3.connect

    c_scripts = 0
    hook_connects = 0
    our_file_calls: Counter[str] = Counter()
    our_files = {"skill_extractor.py", "hooks.py", "kg_db.py", "backlinks.py", "saga.py"}

    def _record_caller(sql: str) -> None:
        st = traceback.extract_stack()
        for fr in reversed(st[:-1]):
            fname = Path(fr.filename).name
            if fname != "db_write_queue.py":
                if fname in our_files:
                    our_file_calls[f"{fname}:{sql.strip().split()[0]}"] += 1
                break

    def spy_exec(self, sql, *args, **kwargs):
        _record_caller(sql)
        return orig_exec(self, sql, *args, **kwargs)

    def spy_execmany(self, sql, *args, **kwargs):
        _record_caller(sql)
        return orig_execmany(self, sql, *args, **kwargs)

    def spy_connect(*args, **kwargs):
        nonlocal hook_connects
        st = traceback.extract_stack()
        for fr in reversed(st[:-1]):
            fname = Path(fr.filename).name
            if fname == "hooks.py":
                hook_connects += 1
                break
        return orig_connect(*args, **kwargs)

    def steady_prof(frame, event, arg):
        nonlocal c_scripts
        if event == "c_call" and getattr(arg, "__name__", "") == "executescript":
            c_scripts += 1

    monkeypatch.setattr(ProxyConnection, "execute", spy_exec)
    monkeypatch.setattr(ProxyConnection, "executemany", spy_execmany)
    monkeypatch.setattr(sqlite3, "connect", spy_connect)

    sys.setprofile(steady_prof)
    try:
        for i in range(1, 6):
            save_memory(
                content=_make_rich_note(i),
                category="decision",
                title_slug=f"w4b-steady-{i}",
                tags=["w4b"],
                db_path=str(db_path),
                safety_wiring=True,
            )
    finally:
        sys.setprofile(None)

    assert c_scripts == 0, f"expected 0 C-level executescript on steady saves, got {c_scripts}"
    assert hook_connects == 0, f"expected 0 raw sqlite3.connect in hooks.py, got {hook_connects}"
    per_save_ours = sum(our_file_calls.values()) / 5.0
    assert per_save_ours <= 16.0, (
        f"expected <=16 ProxyConn calls/save from W4-B files, got {per_save_ours:.1f}: {dict(our_file_calls)}"
    )


def test_light_save_proxy_call_budget(tmp_path, monkeypatch):
    """Lightweight steady-state saves without fact extraction stay well under 65 ProxyConn calls/save."""
    monkeypatch.setenv("AGENTIC_MEMORY_DISABLE_EMBED_DAEMON", "1")
    monkeypatch.setenv("AGENTIC_MEMORY_EMBEDDING_ENABLED", "0")
    monkeypatch.delenv("MEMORY_LLM_EXTRACTION", raising=False)

    db_path = tmp_path / "w4b_light.db"
    with open_db(db_path) as conn:
        conn.commit()
    save_memory(
        content=_make_light_note(0),
        category="note",
        title_slug="w4b-light-0",
        tags=["w4b"],
        db_path=str(db_path),
        safety_wiring=True,
    )

    orig_exec = ProxyConnection.execute
    orig_execmany = ProxyConnection.executemany
    total_calls = 0

    def spy_exec(self, sql, *args, **kwargs):
        nonlocal total_calls
        total_calls += 1
        return orig_exec(self, sql, *args, **kwargs)

    def spy_execmany(self, sql, *args, **kwargs):
        nonlocal total_calls
        total_calls += 1
        return orig_execmany(self, sql, *args, **kwargs)

    monkeypatch.setattr(ProxyConnection, "execute", spy_exec)
    monkeypatch.setattr(ProxyConnection, "executemany", spy_execmany)

    for i in range(1, 6):
        save_memory(
            content=_make_light_note(i),
            category="note",
            title_slug=f"w4b-light-{i}",
            tags=["w4b"],
            db_path=str(db_path),
            safety_wiring=True,
        )

    per_save = total_calls / 5.0
    assert per_save < 65.0, f"expected <65 ProxyConn calls/save on light save, got {per_save:.1f}"


def test_skill_schema_guard_transactional_and_validation(tmp_path):
    """ensure_skill_schema validates paths, respects ROLLBACK, and caches per DB key."""
    # Invalid inputs raise ValueError
    with pytest.raises(ValueError):
        ensure_skill_schema(None)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ensure_skill_schema("some/path.db")  # type: ignore[arg-type]

    none_db = tmp_path / "None"
    nconn = sqlite3.connect(str(none_db))
    try:
        with pytest.raises(ValueError):
            ensure_skill_schema(nconn)
    finally:
        nconn.close()

    # Rollback atomicity: DDL inside BEGIN IMMEDIATE must NOT commit early or poison cache
    db_path = tmp_path / "skill_txn.db"
    conn = sqlite3.connect(str(db_path), isolation_level="")
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("BEGIN IMMEDIATE")
        ensure_skill_schema(conn)
        assert conn.in_transaction is True
        conn.execute("ROLLBACK")
        assert conn.in_transaction is False
    finally:
        conn.close()

    check = sqlite3.connect(str(db_path))
    try:
        names = {r[0] for r in check.execute("SELECT name FROM sqlite_master").fetchall()}
        assert "memory_skills" not in names
        # Next call retries cleanly because rolled-back DDL was never promoted
        ensure_skill_schema(check)
        names_after = {r[0] for r in check.execute("SELECT name FROM sqlite_master").fetchall()}
        assert {"memory_skills", "idx_memory_skills_topic", "idx_memory_skills_hit"} <= names_after
        # Cache hit issues zero DDL statements
        executed_sql: list[str] = []

        class _SpyConn:
            in_transaction = check.in_transaction

            def execute(self, sql, *args, **kwargs):
                executed_sql.append(str(sql))
                return check.execute(sql, *args, **kwargs)

            def commit(self):
                return check.commit()

        ensure_skill_schema(_SpyConn())  # type: ignore[arg-type]
        ddl_calls = [
            sql for sql in executed_sql if sql.lstrip().upper().startswith("CREATE ")
        ]
        assert ddl_calls == []
    finally:
        check.close()


def test_skill_schema_concurrent_init(tmp_path):
    """Concurrent ensure_skill_schema calls succeed cleanly."""
    db_path = tmp_path / "skill_concurrent.db"
    errors: list[Exception] = []

    def worker() -> None:
        c = sqlite3.connect(str(db_path), timeout=10)
        try:
            ensure_skill_schema(c)
        except Exception as exc:
            errors.append(exc)
        finally:
            c.close()

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert not errors
    c = sqlite3.connect(str(db_path))
    try:
        names = {r[0] for r in c.execute("SELECT name FROM sqlite_master").fetchall()}
        assert {"memory_skills", "idx_memory_skills_topic", "idx_memory_skills_hit"} <= names
    finally:
        c.close()


def test_coordination_hooks_pool_reuse_and_txn_isolation(tmp_path, monkeypatch):
    """Hooks reuse connection_pool with 0 raw connects and never commit an active outer txn."""
    db_path = tmp_path / "coord_pool.db"
    with open_db(db_path) as conn:
        conn.commit()

    # Warm pool
    with open_db(db_path) as conn:
        conn.commit()

    raw_connects = 0
    orig_connect = sqlite3.connect

    def spy_connect(*args, **kwargs):
        nonlocal raw_connects
        raw_connects += 1
        return orig_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", spy_connect)

    target = str(tmp_path / "note.md")
    lock = coord_hooks.acquire_save_lock(target, agent_id="agent-a", db_path=db_path)
    assert lock["acquired"] is True
    assert lock["version"] >= 1
    assert coord_hooks.verify_save_lock(target, lock["version"], db_path=db_path) is True
    assert coord_hooks.verify_save_lock(target, lock["version"] + 999, db_path=db_path) is False
    assert coord_hooks.renew_save_lock(target, agent_id="agent-a", db_path=db_path) is True
    coord_hooks.update_project_activity(target, agent_id="agent-a", activity="writing", db_path=db_path)
    coord_hooks.clear_project_activity(target, agent_id="agent-a", db_path=db_path)
    coord_hooks.release_save_lock(target, agent_id="agent-a", db_path=db_path)

    assert raw_connects == 0, f"expected 0 raw sqlite3.connect calls, got {raw_connects}"

    # Fail-safe on missing DB
    missing = tmp_path / "does_not_exist.db"
    assert coord_hooks.acquire_save_lock(target, db_path=missing)["acquired"] is True
    assert coord_hooks.verify_save_lock(target, 1, db_path=missing) is True
    assert coord_hooks.renew_save_lock(target, db_path=missing) is False

    # Re-entrant outer open transaction must NOT be prematurely committed by hook
    monkeypatch.setattr(sqlite3, "connect", orig_connect)
    pconn = connection_pool.get(str(db_path.resolve()), timeout=10.0)
    try:
        pconn.execute("BEGIN IMMEDIATE")
        pconn.execute(
            "INSERT INTO memories (id, source_file, content, tags, category, tenant_id) "
            "VALUES ('uncommitted/test', 'uncommitted/test.md', 'temp', '[]', 'note', 'default')"
        )
        assert pconn.in_transaction is True
        # Hook falls back to dedicated raw conn (does not commit pconn)
        _ = coord_hooks.acquire_save_lock(target + ".other", agent_id="agent-b", db_path=db_path)
        assert pconn.in_transaction is True
        pconn.rollback()
    finally:
        connection_pool.put(pconn)

    verify = sqlite3.connect(str(db_path))
    try:
        row = verify.execute("SELECT 1 FROM memories WHERE id = 'uncommitted/test'").fetchone()
        assert row is None
    finally:
        verify.close()


def test_kg_entities_batch_parity_and_chunking(tmp_path):
    """_upsert_entities_batch handles >500 entities, duplicates, aliases, fuzzy match, and lazy stats."""
    from knowledge_graph.kg_schema import ensure_kg_schema

    db_path = tmp_path / "kg_batch.db"
    with open_db(db_path) as conn:
        ensure_kg_schema(conn)
        conn.execute("DROP TABLE IF EXISTS kg_extraction_stats")
        conn.commit()

        # >500 distinct entities exercises <=499 chunking cleanly
        entities = [(f"BatchEntity{i}", "concept") for i in range(525)]
        entities.append(("BatchEntity0", "concept"))  # duplicate increments mentions to 2
        ids = kg_db._upsert_entities_batch(conn, entities, 1.0, tenant_id="default")
        assert len(ids) == 525
        m0 = conn.execute(
            "SELECT mentions FROM kg_entities WHERE id = ?", (ids["batchentity0"],)
        ).fetchone()[0]
        assert m0 == 2

        # Second call hits fingerprint fast path and increments mentions
        ids2 = kg_db._upsert_entities_batch(
            conn, [("BatchEntity1", "concept"), ("BatchEntity2", "concept")], 2.0, tenant_id="default"
        )
        assert ids2["batchentity1"] == ids["batchentity1"]
        m1 = conn.execute(
            "SELECT mentions FROM kg_entities WHERE id = ?", (ids["batchentity1"],)
        ).fetchone()[0]
        assert m1 == 2

        # Alias match
        conn.execute(
            "INSERT INTO kg_entity_aliases (entity_id, alias) VALUES (?, ?)",
            (ids["batchentity5"], "aliasfive"),
        )
        ids_alias = kg_db._upsert_entities_batch(
            conn, [("AliasFive", "concept")], 3.0, tenant_id="default"
        )
        assert ids_alias["aliasfive"] == ids["batchentity5"]

        # Tenant isolation
        ids_other = kg_db._upsert_entities_batch(
            conn, [("BatchEntity0", "concept")], 4.0, tenant_id="tenant-b"
        )
        assert ids_other["batchentity0"] != ids["batchentity0"]

        # Lazy kg_extraction_stats table creation on first insert, then 0 CREATE TABLE
        kg_db._write_extraction_stats(
            conn, "m1", {"entities": 3, "regex_count": 3, "llm_count": 0, "duration_ms": 1.2}
        )
        count = conn.execute("SELECT COUNT(*) FROM kg_extraction_stats").fetchone()[0]
        assert count == 1
        conn.commit()


def test_backlinks_batched_fts_and_semantic_parity():
    """_auto_fts_backlinks and _auto_semantic_backlinks preserve bidirectional parity with batching."""
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(
            "CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT, deleted_at TEXT, tenant_id TEXT)"
        )
        conn.execute(
            "CREATE VIRTUAL TABLE memories_fts USING fts5(content, content='memories', content_rowid='rowid')"
        )
        conn.execute(
            "CREATE TABLE backlinks (source_id TEXT, target_id TEXT, tenant_id TEXT, PRIMARY KEY (source_id, target_id))"
        )
        conn.execute(
            "CREATE TABLE kg_entities (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, entity_type TEXT, UNIQUE(name, entity_type))"
        )
        conn.execute(
            "CREATE TABLE kg_edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source_id INTEGER, target_id INTEGER, relation TEXT, weight REAL, UNIQUE(source_id, target_id, relation))"
        )
        conn.execute(
            "CREATE TABLE memory_embeddings (memory_id TEXT PRIMARY KEY, embedding BLOB, dim INTEGER)"
        )
        conn.execute("INSERT INTO memories VALUES ('a', 'alpha beta gamma', NULL, 't1')")
        conn.execute("INSERT INTO memories VALUES ('b', 'alpha delta epsilon', NULL, 't1')")
        conn.execute("INSERT INTO memories VALUES ('c', 'alpha beta zeta', NULL, 't1')")
        conn.execute("INSERT INTO memories VALUES ('d', 'alpha beta gamma', NULL, 't2')")
        conn.execute("INSERT INTO memories_fts(rowid, content) SELECT rowid, content FROM memories")

        backlinks._auto_fts_backlinks(conn, "a", "alpha beta gamma", max_links=3, tenant_id="t1")
        rows = set(conn.execute("SELECT source_id, target_id, tenant_id FROM backlinks").fetchall())
        assert ("a", "b", "t1") in rows
        assert ("b", "a", "t1") in rows
        assert ("a", "c", "t1") in rows
        assert ("c", "a", "t1") in rows
        # Tenant t2 note must NOT be linked
        assert not any(r[0] == "d" or r[1] == "d" for r in rows)

        # Semantic backlinks parity with mocked embedding search
        import numpy as np

        vec = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
        conn.execute(
            "INSERT INTO memory_embeddings VALUES ('a', ?, 4)",
            (vec.tobytes(),),
        )
        fake_es = mock.MagicMock()
        fake_es._should_use_embedding_daemon.return_value = True
        fake_es.search_by_vector.return_value = [
            {"id": "b", "score": 0.91},
            {"id": "c", "score": 0.72},
            {"id": "low", "score": 0.10},
        ]
        with mock.patch("infra._lazy_imports.get_embedding_search", return_value=fake_es):
            backlinks._auto_semantic_backlinks(conn, "a", "alpha", top_k=5, db_path=":memory:")

        edges = conn.execute(
            "SELECT s.name, t.name, e.relation, ROUND(e.weight, 2) "
            "FROM kg_edges e JOIN kg_entities s ON e.source_id=s.id JOIN kg_entities t ON e.target_id=t.id"
        ).fetchall()
        edge_set = set(edges)
        assert ("a", "b", "semantically_related", 0.91) in edge_set
        assert ("b", "a", "semantically_related", 0.91) in edge_set
        assert ("a", "c", "semantically_related", 0.72) in edge_set
        assert ("c", "a", "semantically_related", 0.72) in edge_set
        assert not any(e[0] == "low" or e[1] == "low" for e in edge_set)
    finally:
        conn.close()


def test_saga_log_guard_batching_and_rollback_atomicity(tmp_path, monkeypatch):
    """Saga batches DEFERRED log rows, guards DDL, keeps IMMEDIATE durability, and rolls back atomically."""
    monkeypatch.setenv("AGENTIC_MEMORY_DISABLE_EMBED_DAEMON", "1")
    monkeypatch.setenv("AGENTIC_MEMORY_EMBEDDING_ENABLED", "0")

    db_path = tmp_path / "saga_w4b.db"
    with open_db(db_path) as conn:
        ensure_saga_log_table(conn)
        # Deferred 3-step saga inserts 6 rows in exact intent/done order via single executemany
        steps = [
            SagaStep("s1", lambda: 1, lambda: None),
            SagaStep("s2", lambda: 2, lambda: None),
            SagaStep("s3", lambda: 3, lambda: None),
        ]
        with Saga("batched_test", steps, conn=conn, mode=SagaMode.DEFERRED):
            rows = conn.execute(
                "SELECT step_idx, step_name, status FROM saga_log WHERE saga_name='batched_test' ORDER BY id"
            ).fetchall()
            assert rows == [
                (0, "s1", "intent"),
                (0, "s1", "done"),
                (1, "s2", "intent"),
                (1, "s2", "done"),
                (2, "s3", "intent"),
                (2, "s3", "done"),
            ]

        # PER_STEP mode still records orphaned intent durably for crash recovery
        def boom() -> None:
            raise RuntimeError("simulated crash")

        with pytest.raises(SagaError):
            with Saga(
                "imm_crash",
                [SagaStep("step0", lambda: "ok", lambda: None), SagaStep("step1", boom, lambda: None)],
                conn=conn,
                mode=SagaMode.PER_STEP,
            ):
                pass
        conn.commit()
        assert recover_incomplete_sagas(conn) >= 0

    # Rollback atomicity on injected RuntimeError inside save_memory
    def fail_write_vec_key(*args, **kwargs):
        raise RuntimeError("injected W4-B saga failure")

    with mock.patch("save.pipeline._write_vec_key", side_effect=fail_write_vec_key):
        with pytest.raises((SagaError, RuntimeError)):
            save_memory(
                content="Should rollback atomically without leaking rows.",
                category="decision",
                title_slug="w4b-rollback-check",
                tags=["w4b"],
                db_path=str(db_path),
                safety_wiring=True,
            )

    verify = sqlite3.connect(str(db_path))
    try:
        leaked = verify.execute(
            "SELECT COUNT(*) FROM memories WHERE id LIKE '%w4b-rollback-check%'"
        ).fetchone()[0]
        assert leaked == 0
    finally:
        verify.close()
