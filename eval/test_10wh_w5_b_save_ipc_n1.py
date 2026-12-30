"""10WH AM Wave-5 Lane B tests: write-queue IPC batching, caching, and contradiction N+1."""

from __future__ import annotations

import sqlite3
import types
from pathlib import Path

import pytest

import infra.db_write_queue as dwq
import memory_contradiction_save as mcs
from infra.db import get_include_global, open_db, set_include_global
from infra.db_write_queue import ProxyConnection, sqlite_write_queue
from save import pipeline as sp


@pytest.fixture(autouse=True)
def _reset_caches():
    sp.clear_pragma_cache()
    with dwq._COL_MAP_LOCK:
        dwq._COL_MAP_CACHE.clear()
    yield
    sp.clear_pragma_cache()
    with dwq._COL_MAP_LOCK:
        dwq._COL_MAP_CACHE.clear()


def _init_items_db(db_path: Path) -> None:
    with open_db(db_path, write=True) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS items (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE NOT NULL)"
        )
        conn.commit()


def test_execute_batch_success_single_ipc_roundtrip(tmp_path: Path, monkeypatch):
    """execute_batch runs multiple statements in exactly 1 _recv_resp round-trip."""
    db_path = tmp_path / "batch_ok.db"
    _init_items_db(db_path)

    recv_count = 0
    orig_recv = ProxyConnection._recv_resp

    def spy_recv(self, timeout):
        nonlocal recv_count
        recv_count += 1
        return orig_recv(self, timeout)

    monkeypatch.setattr(ProxyConnection, "_recv_resp", spy_recv)

    sess = sqlite_write_queue.start_session(db_path)
    try:
        sess.row_factory = sqlite3.Row
        assert sess.execute_batch([]) == []
        assert recv_count == 0

        recv_count = 0
        cursors = sess.execute_batch(
            [
                ("INSERT INTO items (name) VALUES (?)", ("alpha",)),
                ("INSERT INTO items (name) VALUES (?)", ("beta",)),
                ("INSERT INTO items (name) VALUES (?)", ("gamma",)),
                ("UPDATE items SET name = ? WHERE name = ?", ("beta2", "beta")),
                "SELECT id, name FROM items ORDER BY id",
            ]
        )
        assert recv_count == 1, f"expected 1 IPC round-trip, got {recv_count}"
        assert len(cursors) == 5
        assert cursors[0].rowcount == 1
        assert cursors[1].rowcount == 1
        assert cursors[2].rowcount == 1
        assert cursors[3].rowcount == 1
        assert cursors[0].lastrowid is not None
        assert cursors[2].lastrowid == cursors[0].lastrowid + 2
        rows = cursors[4].fetchall()
        assert [r["name"] for r in rows] == ["alpha", "beta2", "gamma"]
        assert sess.in_transaction is True
        sess.commit()
        assert sess.in_transaction is False
    finally:
        sess.close()

    with open_db(db_path, write=False) as conn:
        got = [r[0] for r in conn.execute("SELECT name FROM items ORDER BY id").fetchall()]
    assert got == ["alpha", "beta2", "gamma"]


def test_execute_batch_mid_batch_error_rolls_back_auto_txn(tmp_path: Path):
    """Outside a txn, a mid-batch failure stops execution and rolls back partial writes."""
    db_path = tmp_path / "batch_err.db"
    _init_items_db(db_path)

    sess = sqlite_write_queue.start_session(db_path)
    try:
        assert sess.in_transaction is False
        with pytest.raises(sqlite3.IntegrityError):
            sess.execute_batch(
                [
                    ("INSERT INTO items (name) VALUES (?)", ("first",)),
                    ("INSERT INTO items (name) VALUES (?)", ("first",)),  # UNIQUE violation
                    ("INSERT INTO items (name) VALUES (?)", ("third",)),  # must NOT run
                ]
            )
        assert sess.in_transaction is False
    finally:
        sess.close()

    with open_db(db_path, write=False) as conn:
        assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 0


def test_execute_batch_savepoint_and_outer_txn_preserved(tmp_path: Path):
    """Inside an outer transaction/savepoint, mid-batch failure preserves outer txn for rollback."""
    db_path = tmp_path / "batch_sp.db"
    _init_items_db(db_path)

    sess = sqlite_write_queue.start_session(db_path)
    try:
        sess.execute("INSERT INTO items (name) VALUES (?)", ("outer",))
        assert sess.in_transaction is True
        sess.execute("SAVEPOINT sp1")
        with pytest.raises(sqlite3.IntegrityError):
            sess.execute_batch(
                [
                    ("INSERT INTO items (name) VALUES (?)", ("inner",)),
                    ("INSERT INTO items (name) VALUES (?)", ("outer",)),  # UNIQUE violation
                ]
            )
        assert sess.in_transaction is True
        sess.execute("ROLLBACK TO SAVEPOINT sp1")
        assert sess.in_transaction is True
        sess.execute("RELEASE SAVEPOINT sp1")
        sess.commit()
    finally:
        sess.close()

    with open_db(db_path, write=False) as conn:
        got = [r[0] for r in conn.execute("SELECT name FROM items ORDER BY id").fetchall()]
    assert got == ["outer"]


def test_execute_batch_dead_and_closed_session_checks(tmp_path: Path):
    """execute_batch rejects closed and dead sessions before enqueuing IPC."""
    db_path = tmp_path / "batch_dead.db"
    _init_items_db(db_path)

    sess = sqlite_write_queue.start_session(db_path)
    sid = sess._session_id
    assert sid is not None
    sqlite_write_queue._dead_sessions.add(sid)
    try:
        with pytest.raises(sqlite3.OperationalError, match="timed out"):
            sess.execute_batch([])
    finally:
        sqlite_write_queue._dead_sessions.discard(sid)
        sess.close()

    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        sess.execute_batch([("INSERT INTO items (name) VALUES (?)", ("nope",))])


def test_col_map_cache_reuse_and_bounded_lru(tmp_path: Path):
    """_FastRow col_map is reused across identical schemas and capped at _COL_MAP_CACHE_MAX."""
    db_path = tmp_path / "colmap.db"
    _init_items_db(db_path)
    with open_db(db_path, write=True) as conn:
        conn.execute("INSERT INTO items (name) VALUES ('one')")
        conn.commit()

    sess = sqlite_write_queue.start_session(db_path)
    try:
        sess.row_factory = sqlite3.Row
        r1 = sess.execute("SELECT id, name FROM items").fetchone()
        r2 = sess.execute("SELECT id, name FROM items").fetchone()
        assert r1 is not None and r2 is not None
        assert r1["name"] == "one" and r2["NAME"] == "one"
        assert r1._col_map is r2._col_map
    finally:
        sess.close()

    # Verify LRU bound
    with dwq._COL_MAP_LOCK:
        dwq._COL_MAP_CACHE.clear()
    for i in range(dwq._COL_MAP_CACHE_MAX + 50):
        dwq._get_col_map((f"c{i}", "v"))
    assert len(dwq._COL_MAP_CACHE) == dwq._COL_MAP_CACHE_MAX
    assert ("c0", "v") not in dwq._COL_MAP_CACHE
    assert (f"c{dwq._COL_MAP_CACHE_MAX + 49}", "v") in dwq._COL_MAP_CACHE


def test_resp_timeout_env_reactivity_and_parse_caching(monkeypatch):
    """Cached MEMORY_WRITE_QUEUE_RESP_TIMEOUT_S reacts immediately to monkeypatch.setenv."""
    monkeypatch.delenv("MEMORY_WRITE_QUEUE_RESP_TIMEOUT_S", raising=False)
    assert dwq._get_resp_timeout(30.0) == 30.0
    assert dwq._get_resp_timeout(10.0) == 10.0

    monkeypatch.setenv("MEMORY_WRITE_QUEUE_RESP_TIMEOUT_S", "4.5")
    assert dwq._get_resp_timeout(30.0) == 4.5
    assert dwq._get_resp_timeout(10.0) == 4.5

    monkeypatch.setenv("MEMORY_WRITE_QUEUE_RESP_TIMEOUT_S", "1.25")
    assert dwq._get_resp_timeout(30.0) == 1.25

    monkeypatch.setenv("MEMORY_WRITE_QUEUE_RESP_TIMEOUT_S", "not-a-float")
    with pytest.raises(ValueError):
        dwq._get_resp_timeout(30.0)

    # Prior valid cache must remain uncorrupted after ValueError
    monkeypatch.setenv("MEMORY_WRITE_QUEUE_RESP_TIMEOUT_S", "2.0")
    assert dwq._get_resp_timeout(30.0) == 2.0

    monkeypatch.delenv("MEMORY_WRITE_QUEUE_RESP_TIMEOUT_S", raising=False)
    assert dwq._get_resp_timeout(30.0) == 30.0


def test_include_global_propagation_with_hoisted_helpers(tmp_path: Path, monkeypatch):
    """Hoisted include_global helpers still propagate caller context on execute_batch."""
    db_path = tmp_path / "ig_batch.db"
    with open_db(db_path, write=True, tenant_id="default") as conn:
        conn.execute(
            "INSERT INTO memories (id, content, category, tenant_id, tags, metadata, created_at, updated_at) "
            "VALUES ('m-def', 'global row', 'lessons', 'default', '[]', '{}', datetime('now'), datetime('now'))"
        )
        conn.execute(
            "INSERT INTO memories (id, content, category, tenant_id, tags, metadata, created_at, updated_at) "
            "VALUES ('m-a', 'tenant a row', 'lessons', 'tenant-a', '[]', '{}', datetime('now'), datetime('now'))"
        )
        conn.commit()

    monkeypatch.setenv("MEMORY_TENANT_ID", "tenant-a")
    prev = get_include_global()
    conn = sqlite_write_queue.start_session(db_path)
    try:
        set_include_global(False)
        c_false = conn.execute_batch(["SELECT id FROM tenant_memories ORDER BY id"])
        assert [r[0] for r in c_false[0].fetchall()] == ["m-a"]
        set_include_global(True)
        c_true = conn.execute_batch(["SELECT id FROM tenant_memories ORDER BY id"])
        assert [r[0] for r in c_true[0].fetchall()] == ["m-a", "m-def"]
    finally:
        set_include_global(prev)
        conn.close()


def _seed_contradiction_db(db_path: Path, count: int) -> None:
    with open_db(db_path, write=True) as conn:
        for i in range(count):
            mid = f"cand-{i:04d}"
            conn.execute(
                "INSERT INTO memories (id, content, category, tenant_id, tags, metadata, created_at, updated_at, deleted_at) "
                "VALUES (?, ?, 'lessons', 'default', '[]', '{}', ?, ?, ?)",
                (
                    mid,
                    f"We always enable feature_{i} in production.",
                    f"2026-01-01T00:{i // 60:02d}:{i % 60:02d}+00:00",
                    f"2026-01-01T00:{i // 60:02d}:{i % 60:02d}+00:00",
                    None,
                ),
            )
        # Add a soft-deleted row that must be ignored
        conn.execute(
            "INSERT INTO memories (id, content, category, tenant_id, tags, metadata, created_at, updated_at, deleted_at) "
            "VALUES ('deleted-1', 'We always enable secret in production.', 'lessons', 'default', '[]', '{}', "
            "'2026-01-02T00:00:00+00:00', '2026-01-02T00:00:00+00:00', '2026-01-03T00:00:00+00:00')"
        )
        conn.commit()


def _instrument_open_db(monkeypatch):
    import infra._lazy_imports as lazy_mod

    orig_open_db = lazy_mod.open_db
    recorded_sqls: list[str] = []

    class _CountingConn:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, sql, params=()):
            recorded_sqls.append(" ".join(sql.strip().split()))
            return self._inner.execute(sql, params)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    class _Ctx:
        def __init__(self, ctx):
            self._ctx = ctx

        def __enter__(self):
            return _CountingConn(self._ctx.__enter__())

        def __exit__(self, *args):
            return self._ctx.__exit__(*args)

    monkeypatch.setattr(lazy_mod, "open_db", lambda *a, **kw: _Ctx(orig_open_db(*a, **kw)))
    return recorded_sqls


def test_contradiction_augmentation_batches_20_candidates_in_one_select(tmp_path: Path, monkeypatch):
    """20 semantic candidates emit <=1 WHERE id IN (...) SELECT, preserving order & filtering."""
    db_path = tmp_path / "contra20.db"
    _seed_contradiction_db(db_path, 25)

    sim_order = [f"cand-{i:04d}" for i in range(19, -1, -1)]
    sim_results = (
        [{"id": sim_order[0]}]
        + [{"id": ""}]
        + [{"id": "missing-id"}]
        + [{"id": "deleted-1"}]
        + [{"id": "new-note"}]
        + [{"id": mid} for mid in sim_order]  # includes duplicate of sim_order[0]
    )
    fake_es = types.SimpleNamespace(model=object(), search=lambda *a, **kw: sim_results)

    import infra._lazy_imports as lazy_mod

    monkeypatch.setattr(lazy_mod, "get_embedding_search", lambda: fake_es)
    recorded_sqls = _instrument_open_db(monkeypatch)

    seen_pair_order: list[str] = []
    monkeypatch.setattr(mcs, "_import_detector_helpers", lambda: (object(),))

    # use top_n=4 with recency_budget=2 so all 20 sim candidates trigger augmentation!
    monkeypatch.setattr(
        mcs,
        "_phrase_check_pair",
        lambda eid, ec, nid, nc, h: (seen_pair_order.append(eid) or []),
    )
    res = mcs.check_contradictions_on_save(
        str(db_path),
        "We never enable features in production.",
        new_id="new-note",
        top_n=4,
    )
    assert res == []
    in_selects = [s for s in recorded_sqls if "WHERE id IN (" in s]
    assert len(in_selects) == 1, f"expected 1 IN-clause SELECT, got {len(in_selects)}: {in_selects}"
    assert "WHERE id = ? AND deleted_at IS NULL" not in " ".join(recorded_sqls)

    # First 2 are recency (cand-0024, cand-0023); remaining 20 must match sim_order exactly
    assert seen_pair_order[:2] == ["cand-0024", "cand-0023"]
    assert seen_pair_order[2:] == sim_order


def test_contradiction_augmentation_chunks_over_500_ids(tmp_path: Path, monkeypatch):
    """ >500 semantic candidates are chunked at 500 IDs per SELECT without hitting SQLite var limits."""
    db_path = tmp_path / "contra600.db"
    _seed_contradiction_db(db_path, 520)

    sim_results = [{"id": f"cand-{i:04d}"} for i in range(520)]
    fake_es = types.SimpleNamespace(model=object(), search=lambda *a, **kw: sim_results)

    import infra._lazy_imports as lazy_mod

    monkeypatch.setattr(lazy_mod, "get_embedding_search", lambda: fake_es)
    recorded_sqls = _instrument_open_db(monkeypatch)
    seen_ids: list[str] = []
    monkeypatch.setattr(mcs, "_phrase_check_pair", lambda eid, ec, nid, nc, h: (seen_ids.append(eid) or []))
    monkeypatch.setattr(mcs, "_import_detector_helpers", lambda: (object(),))

    mcs.check_contradictions_on_save(
        str(db_path),
        "We never enable features in production.",
        new_id="new-note",
        top_n=2,  # recency_budget=1 -> 519 semantic candidates -> 2 chunks (500 + 19)
    )
    in_selects = [s for s in recorded_sqls if "WHERE id IN (" in s]
    assert len(in_selects) == 2, f"expected 2 chunked IN-clause SELECTs, got {len(in_selects)}"
    assert len(seen_ids) == 520
    # Recency picks cand-0519; remaining 519 come in exact sim_results order cand-0000..cand-0518
    assert seen_ids[0] == "cand-0519"
    assert seen_ids[1:] == [f"cand-{i:04d}" for i in range(519)]


def test_save_memory_burst_skips_redundant_setup_and_batches_upsert(tmp_path: Path, monkeypatch):
    """Steady-state save_memory burst skips redundant schema setup/PRAGMAs and batches upsert+file_mtimes."""
    monkeypatch.setenv("AGENTIC_MEMORY_DISABLE_EMBED_DAEMON", "1")
    monkeypatch.setenv("AGENTIC_MEMORY_EMBEDDING_ENABLED", "0")
    monkeypatch.setenv("MEMORY_AUTH_FAIL_OPEN", "1")
    monkeypatch.delenv("MEMORY_LLM_EXTRACTION", raising=False)

    mem_dir = tmp_path / "memory"
    mem_dir.mkdir()
    db_path = mem_dir / "memory.db"
    with open_db(db_path, write=True) as conn:
        conn.commit()

    # Two warm-up saves settle one-time DDL (e.g. user_access_log) and populate caches
    sp.save_memory("Warm note content for AlphaService.", "lessons", "warm-0", tags=["w5b"], db_path=str(db_path), tenant_id="default")
    sp.save_memory("Warm note content 1 for AlphaService.", "lessons", "warm-1", tags=["w5b"], db_path=str(db_path), tenant_id="default")

    exec_sqls: list[str] = []
    batch_calls = 0
    orig_exec = ProxyConnection.execute
    orig_batch = ProxyConnection.execute_batch

    def spy_exec(self, sql, params=()):
        exec_sqls.append(" ".join(sql.strip().split()))
        return orig_exec(self, sql, params)

    def spy_batch(self, statements):
        nonlocal batch_calls
        batch_calls += 1
        return orig_batch(self, statements)

    monkeypatch.setattr(ProxyConnection, "execute", spy_exec)
    monkeypatch.setattr(ProxyConnection, "execute_batch", spy_batch)

    for i in range(5):
        out = sp.save_memory(
            f"Routine note {i} recording simple telemetry checkpoint.",
            "lessons",
            f"burst-{i}",
            tags=["w5b"],
            db_path=str(db_path),
            tenant_id="default",
        )
        assert out == f"lessons/burst-{i}"

    assert batch_calls >= 5, f"expected >=5 execute_batch calls (1 per save), got {batch_calls}"
    assert not any(s.startswith("PRAGMA table_info(file_mtimes)") for s in exec_sqls)
    assert not any(s == "PRAGMA schema_version" for s in exec_sqls)
    assert not any(s.startswith("SELECT version, checksums FROM schema_version") for s in exec_sqls)
    assert not any(s == "PRAGMA foreign_keys = ON" for s in exec_sqls)


def test_save_memory_survives_broken_file_mtimes_cold_and_warm(tmp_path: Path, monkeypatch):
    """Incompatible or dropped file_mtimes never poisons _fm_path_col_cache or rolls back saves."""
    monkeypatch.setenv("AGENTIC_MEMORY_DISABLE_EMBED_DAEMON", "1")
    monkeypatch.setenv("AGENTIC_MEMORY_EMBEDDING_ENABLED", "0")
    monkeypatch.setenv("MEMORY_AUTH_FAIL_OPEN", "1")
    monkeypatch.delenv("MEMORY_LLM_EXTRACTION", raising=False)

    # Case 1: cold path with incompatible file_mtimes (missing content_hash & UNIQUE index)
    mem_dir_cold = tmp_path / "cold"
    mem_dir_cold.mkdir()
    db_cold = mem_dir_cold / "memory.db"
    with open_db(db_cold, write=True) as conn:
        conn.execute("DROP TABLE IF EXISTS file_mtimes")
        conn.execute("CREATE TABLE file_mtimes (path TEXT, mtime REAL)")
        conn.commit()

    for idx in range(3):
        out = sp.save_memory(
            f"Cold incompatible file_mtimes note {idx}.",
            "lessons",
            f"cold-{idx}",
            tags=["w5b"],
            db_path=str(db_cold),
            tenant_id="default",
        )
        assert out == f"lessons/cold-{idx}"

    with sp._pragma_cache_lock:
        assert sp._fm_path_col_cache.get(str(db_cold)) is None
    with open_db(db_cold, write=False) as conn:
        ids = {r[0] for r in conn.execute("SELECT id FROM memories").fetchall()}
    assert {"lessons/cold-0", "lessons/cold-1", "lessons/cold-2"}.issubset(ids)

    # Case 2: warm path cached "path", then file_mtimes dropped in-place; consecutive saves succeed
    mem_dir_warm = tmp_path / "warm"
    mem_dir_warm.mkdir()
    db_warm = mem_dir_warm / "memory.db"
    with open_db(db_warm, write=True) as conn:
        conn.commit()

    assert sp.save_memory("Warm seed note.", "lessons", "warm-seed", tags=["w5b"], db_path=str(db_warm), tenant_id="default") == "lessons/warm-seed"
    with sp._pragma_cache_lock:
        assert sp._fm_path_col_cache.get(str(db_warm)) in ("path", "file_path")

    # Drop file_mtimes directly while bypassing _invalidate_pragma_cache_if_replaced on upsert_row
    with open_db(db_warm, write=True) as conn:
        conn.execute("DROP TABLE file_mtimes")
        conn.commit()

    sess = sqlite_write_queue.start_session(db_warm)
    try:
        # Force stale cache entry with in_transaction=False to exercise batch fallback & eviction
        with sp._pragma_cache_lock:
            sp._fm_path_col_cache[str(db_warm)] = "path"
        sp.upsert_row(sess, "warm-after-drop-1", "After drop 1", "lessons/warm-after-drop-1.md", ["w5b"], "lessons", db_path=db_warm)
        sess.commit()
        with sp._pragma_cache_lock:
            assert sp._fm_path_col_cache.get(str(db_warm)) is None

        # Outer-txn path with stale cache entry rolls back SAVEPOINT, evicts cache, keeps outer row
        with sp._pragma_cache_lock:
            sp._fm_path_col_cache[str(db_warm)] = "path"
        sess.execute("INSERT INTO memories (id, content, category, tenant_id, tags, metadata, created_at, updated_at) VALUES ('outer-seed', 'seed', 'lessons', 'default', '[]', '{}', datetime('now'), datetime('now'))")
        assert sess.in_transaction is True
        sp.upsert_row(sess, "warm-after-drop-2", "After drop 2", "lessons/warm-after-drop-2.md", ["w5b"], "lessons", db_path=db_warm)
        sess.commit()
        with sp._pragma_cache_lock:
            assert sp._fm_path_col_cache.get(str(db_warm)) is None
    finally:
        sess.close()

    # Consecutive save_memory() calls after drop also succeed without rolling back
    assert sp.save_memory("Warm after drop save 1.", "lessons", "warm-sm-1", tags=["w5b"], db_path=str(db_warm), tenant_id="default") == "lessons/warm-sm-1"
    assert sp.save_memory("Warm after drop save 2.", "lessons", "warm-sm-2", tags=["w5b"], db_path=str(db_warm), tenant_id="default") == "lessons/warm-sm-2"

    with open_db(db_warm, write=False) as conn:
        ids = {r[0] for r in conn.execute("SELECT id FROM memories").fetchall()}
    assert {
        "lessons/warm-seed",
        "warm-after-drop-1",
        "outer-seed",
        "warm-after-drop-2",
        "lessons/warm-sm-1",
        "lessons/warm-sm-2",
    }.issubset(ids)


def test_r1_nit_regressions(tmp_path: Path, monkeypatch):
    """Verify one-shot _initial_schema_version, mid-batch COMMIT rollback, and generic timeout cache."""
    # Nit #1: _initial_schema_version is cleared on consume
    db_path = tmp_path / "nits.db"
    _init_items_db(db_path)
    sess = sqlite_write_queue.start_session(db_path)
    try:
        sess._initial_schema_version = 123
        sp._invalidate_pragma_cache_if_replaced(db_path, conn=sess)
        assert sess._initial_schema_version is None
    finally:
        sess.close()

    # Nit #2: mid-batch COMMIT ending outer txn resets started_in_txn so later failure rolls back new txn
    sess = sqlite_write_queue.start_session(db_path)
    try:
        sess.execute("INSERT INTO items (name) VALUES (?)", ("committed-outer",))
        assert sess.in_transaction is True
        with pytest.raises(sqlite3.IntegrityError):
            sess.execute_batch(
                [
                    "COMMIT",
                    ("INSERT INTO items (name) VALUES (?)", ("new-txn-row",)),
                    ("INSERT INTO items (name) VALUES (?)", ("committed-outer",)),  # UNIQUE violation
                ]
            )
        assert sess.in_transaction is False
    finally:
        sess.close()

    with open_db(db_path, write=False) as conn:
        got = [r[0] for r in conn.execute("SELECT name FROM items ORDER BY id").fetchall()]
    assert got == ["committed-outer"]

    # Nit #3: _get_resp_timeout caches (raw, parsed) for arbitrary defaults
    monkeypatch.setenv("MEMORY_WRITE_QUEUE_RESP_TIMEOUT_S", "7.5")
    assert dwq._get_resp_timeout(42.0) == 7.5
    assert dwq._resp_timeout_cache == ("7.5", 7.5)
    monkeypatch.delenv("MEMORY_WRITE_QUEUE_RESP_TIMEOUT_S", raising=False)
    assert dwq._get_resp_timeout(42.0) == 42.0
    assert dwq._resp_timeout_cache == (None, None)


def test_executescript_mid_script_error_refreshes_txn_sv_and_recreates_dropped_table(
    tmp_path: Path,
):
    """P1-1: Failed executescript() refreshes/invalidates _txn_schema_version_cell even when in_transaction=True."""
    from knowledge_graph.kg_schema import (
        _read_sqlite_schema_version,
        _resolve_db_key,
        clear_kg_schema_cache,
        ensure_kg_schema,
    )

    db_path = tmp_path / "execscript_err.db"
    _init_items_db(db_path)
    clear_kg_schema_cache()

    sess = sqlite_write_queue.start_session(db_path)
    try:
        ensure_kg_schema(sess)
        sess.commit()
        key = _resolve_db_key(sess)
        assert key is not None

        # Warm _KG_SCHEMA_GUARD._initialized and enter an active transaction.
        ensure_kg_schema(sess, _db_key=key)
        sess.execute("SELECT 1")
        assert sess.in_transaction is True
        sv0 = _read_sqlite_schema_version(sess)
        assert isinstance(sv0, int)

        # Mid-script failure after DROP TABLE + BEGIN leaves in_transaction=True.
        with pytest.raises(sqlite3.OperationalError, match="no_such_table_xyz"):
            sess.executescript(
                "DROP TABLE kg_entities; BEGIN; SELECT * FROM no_such_table_xyz;"
            )
        assert sess.in_transaction is True

        # Capture cached cell BEFORE querying live PRAGMA schema_version.
        cached_after = _read_sqlite_schema_version(sess)
        live_sv = sess.execute("PRAGMA schema_version").fetchone()[0]
        assert live_sv != sv0
        assert cached_after == live_sv

        # ensure_kg_schema with pre-resolved _db_key must recreate the dropped table.
        ensure_kg_schema(sess, _db_key=key)
        row = sess.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='kg_entities'"
        ).fetchone()
        assert row is not None and row[0] == "kg_entities"
        sess.commit()

        # Non-transactional executescript failure clears the cell to None.
        sess.execute("SELECT 1")
        assert sess._txn_schema_version_cell[0] is not None
        with pytest.raises(sqlite3.OperationalError, match="no_such_table_abc"):
            sess.executescript(
                "DROP TABLE kg_entity_aliases; SELECT * FROM no_such_table_abc;"
            )
        assert sess.in_transaction is False
        assert sess._txn_schema_version_cell[0] is None
    finally:
        sess.close()
        clear_kg_schema_cache()


def test_analyze_and_inline_comment_rollback_to_savepoint_refresh_txn_sv(tmp_path: Path):
    """P2-2 & NIT-2: ANALYZE, inline-comment ROLLBACK TO SAVEPOINT, and execute_batch keep txn sv fresh."""
    assert dwq._is_rollback_to_savepoint("ROLLBACK /* c */ TO SAVEPOINT sp1") is True
    assert dwq._is_rollback_to_savepoint("ROLLBACK -- c\n TO sp1") is True
    assert dwq._is_rollback_to_savepoint("ROLLBACK/*c*/TRANSACTION/*c*/TO/*c*/sp1") is True
    assert dwq._is_rollback_to_savepoint("ROLLBACK; TO SAVEPOINT sp1") is False
    assert dwq._is_rollback_to_savepoint("ROLLBACK") is False
    assert dwq._leading_sql_keyword("ROLLBACK/*c*/TO sp1") == "ROLLBACK"

    db_path = tmp_path / "ddl_sv.db"
    _init_items_db(db_path)

    sess = sqlite_write_queue.start_session(db_path)
    try:
        # ANALYZE creates sqlite_stat1 and bumps schema_version inside the transaction.
        sess.execute("INSERT INTO items (name) VALUES ('seed')")
        sv0 = sess._txn_schema_version_cell[0]
        assert isinstance(sv0, int)
        sess.execute("ANALYZE")
        cell_after_analyze = sess._txn_schema_version_cell[0]
        live_after_analyze = sess.execute("PRAGMA schema_version").fetchone()[0]
        assert live_after_analyze > sv0
        assert cell_after_analyze == live_after_analyze
        sess.commit()

        # Inline-comment ROLLBACK /* c */ TO SAVEPOINT refreshes txn sv back to pre-DDL cookie.
        sess.execute("SELECT 1")
        sv_before = sess._txn_schema_version_cell[0]
        assert isinstance(sv_before, int)
        sess.execute("SAVEPOINT sp1")
        sess.execute("CREATE TABLE tmp_sp (id INTEGER)")
        sv_during = sess._txn_schema_version_cell[0]
        assert isinstance(sv_during, int) and sv_during > sv_before
        sess.execute("ROLLBACK /* c */ TO SAVEPOINT sp1")
        assert sess.in_transaction is True
        cell_after_rb = sess._txn_schema_version_cell[0]
        live_after_rb = sess.execute("PRAGMA schema_version").fetchone()[0]
        assert cell_after_rb == live_after_rb == sv_before
        sess.execute("RELEASE SAVEPOINT sp1")
        sess.commit()

        # Multi-DDL execute_batch refreshes txn sv once after the loop and clears on mid-batch error.
        sess.execute_batch(
            [
                "CREATE TABLE b1 (id INTEGER)",
                "CREATE TABLE b2 (id INTEGER)",
                "CREATE TABLE b3 (id INTEGER)",
            ]
        )
        cell_after_batch = sess._txn_schema_version_cell[0]
        live_after_batch = sess.execute("PRAGMA schema_version").fetchone()[0]
        assert cell_after_batch == live_after_batch

        with pytest.raises(sqlite3.OperationalError):
            sess.execute_batch(
                [
                    "CREATE TABLE b4 (id INTEGER)",
                    "SELECT * FROM no_such_batch_table_xyz",
                ]
            )
        assert sess.in_transaction is True
        assert sess._txn_schema_version_cell[0] is None
        sess.rollback()
    finally:
        sess.close()
