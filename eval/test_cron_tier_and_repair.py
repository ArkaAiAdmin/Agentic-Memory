"""Tests for Wave 2 Lane 2B: tier migration, consolidation state, and repair cron.

Uses isolated tmp_path and in-memory SQLite databases exclusively (Rule 8).
"""

from __future__ import annotations

import datetime
import json
import sqlite3
import sys
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import consolidation as co
import tier_migration as tm
from cron import cron_consolidate, cron_repair_unindexed, cron_tier_migration


def _create_tier_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE memories (
            id TEXT PRIMARY KEY,
            content TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'lessons',
            tags TEXT DEFAULT '[]',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            pinned INTEGER DEFAULT 0,
            importance INTEGER DEFAULT 1,
            access_count INTEGER DEFAULT 0,
            success_score REAL DEFAULT 0.0,
            tier TEXT,
            importance_score REAL DEFAULT 0.0,
            deleted_at TEXT,
            deleted_by TEXT,
            superseded_by TEXT,
            consolidation_state TEXT DEFAULT 'working',
            tenant_id TEXT DEFAULT 'default',
            metadata TEXT DEFAULT '{}'
        )
        """
    )
    conn.commit()
    return conn


def _create_repair_db(include_tenant_id: bool = True) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    tenant_col = ", tenant_id TEXT DEFAULT 'default'" if include_tenant_id else ""
    conn.execute(
        f"""
        CREATE TABLE memories (
            id TEXT PRIMARY KEY,
            content TEXT DEFAULT '',
            deleted_at TEXT,
            created_at TEXT NOT NULL
            {tenant_col}
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE memory_embeddings (
            memory_id TEXT PRIMARY KEY,
            content_hash TEXT DEFAULT '',
            embedding BLOB
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE memory_vec_keys (
            key INTEGER PRIMARY KEY,
            memory_id TEXT NOT NULL UNIQUE
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE memory_vec_idx (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            n_vectors INTEGER NOT NULL,
            dim INTEGER NOT NULL,
            metric TEXT NOT NULL,
            quantization TEXT NOT NULL,
            connectivity INTEGER NOT NULL,
            expansion_add INTEGER NOT NULL,
            expansion_search INTEGER NOT NULL,
            built_at REAL NOT NULL,
            index_blob BLOB NOT NULL,
            key_count INTEGER NOT NULL,
            model_id TEXT DEFAULT ''
        )
        """
    )
    return conn


# ---------------------------------------------------------------------------
# 1. cron/cron_tier_migration.py & tier_migration.py
# ---------------------------------------------------------------------------


def test_cron_tier_migration_imports_and_runs_with_db_sync(tmp_path: Path, monkeypatch):
    mem_dir = tmp_path / "memory"
    mem_dir.mkdir()
    db_path = mem_dir / "memory.db"

    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    old_iso = (
        datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=500)
    ).isoformat()

    conn = _create_tier_db(db_path)
    conn.executemany(
        """
        INSERT INTO memories (id, content, created_at, updated_at, pinned, access_count, success_score, tier)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            ("lessons/hot", "high value", now_iso, now_iso, 1, 20, 1.0, None),
            ("lessons/warm", "pinned old", old_iso, old_iso, 1, 5, 0.5, None),
            ("lessons/cold", "stale low", old_iso, old_iso, 0, 0, 0.0, None),
        ],
    )
    conn.commit()
    conn.close()

    # Check source uses consolidated name rather than removed/renamed warm name,
    # and passes db_path through to consolidate_consolidated_sessions.
    cron_src = (REPO_ROOT / "cron" / "cron_tier_migration.py").read_text(encoding="utf-8")
    assert "consolidate_warm_sessions" not in cron_src
    assert "consolidate_consolidated_sessions" in cron_src
    assert "db_path=db_path" in cron_src

    monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
    monkeypatch.setattr(cron_tier_migration, "acquire_lock_or_exit", lambda *_a, **_kw: None)

    # Dry-run must leave DB untouched and not create lessons/ or archive/.
    rc_dry = cron_tier_migration.main(["--once", "--dry-run", "--memory-dir", str(mem_dir)])
    assert rc_dry == 0
    assert not (mem_dir / "lessons").exists()
    assert not (mem_dir / "archive").exists()

    conn = sqlite3.connect(str(db_path))
    tiers_dry = dict(conn.execute("SELECT id, tier FROM memories").fetchall())
    conn.close()
    assert tiers_dry == {
        "lessons/hot": None,
        "lessons/warm": None,
        "lessons/cold": None,
    }

    # Live run classifies NULL -> hot/warm/cold without deleting rows.
    rc_apply = cron_tier_migration.main(["--once", "--memory-dir", str(mem_dir)])
    assert rc_apply == 0

    conn = sqlite3.connect(str(db_path))
    rows_after = conn.execute(
        "SELECT id, tier, deleted_at FROM memories ORDER BY id"
    ).fetchall()
    conn.close()
    assert len(rows_after) == 3
    by_id = {r[0]: (r[1], r[2]) for r in rows_after}
    assert by_id["lessons/hot"] == ("hot", None)
    assert by_id["lessons/warm"][0] in ("warm", "hot")
    assert by_id["lessons/warm"][1] is None
    assert by_id["lessons/cold"] == ("cold", None)

    # Second run is idempotent.
    rerun = tm.sync_db_tiers(mem_dir, dry_run=False, db_path=db_path)
    assert rerun["evaluated"] == 3
    assert rerun["changed"] == 0
    assert rerun["updated"] == 0
    assert rerun["null_classified"] == 0


def test_sync_db_tiers_handles_missing_db_and_missing_column(tmp_path: Path):
    empty_dir = tmp_path / "empty_mem"
    empty_dir.mkdir()
    res_missing = tm.sync_db_tiers(empty_dir, dry_run=False)
    assert res_missing["skipped_reason"] == "db_not_found"
    assert res_missing["evaluated"] == 0

    no_tier_db = tmp_path / "no_tier.db"
    conn = sqlite3.connect(str(no_tier_db))
    conn.execute("CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT)")
    conn.commit()
    conn.close()
    res_no_col = tm.sync_db_tiers(empty_dir, dry_run=False, db_path=no_tier_db)
    assert res_no_col["skipped_reason"] == "missing_tier_column"
    assert res_no_col["evaluated"] == 0


def test_sync_db_tiers_matches_self_directed_thresholds(tmp_path: Path):
    db_path = tmp_path / "parity.db"
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    old_iso = (
        datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=600)
    ).isoformat()
    conn = _create_tier_db(db_path)
    conn.executemany(
        """
        INSERT INTO memories (id, content, created_at, updated_at, pinned, access_count, success_score, tier)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            ("m/hot", "c", now_iso, now_iso, 1, 10, 1.0, "cold"),
            ("m/warm_pin", "c", old_iso, old_iso, 1, 0, 0.0, None),
            ("m/warm_mid", "c", now_iso, now_iso, 0, 5, 0.4, "hot"),
            ("m/cold", "c", old_iso, old_iso, 0, 0, 0.0, "hot"),
        ],
    )
    conn.commit()
    conn.close()

    stats = tm.sync_db_tiers(tmp_path, dry_run=False, db_path=db_path, batch_size=2)
    assert stats["changed"] == 4
    assert stats["updated"] == 4
    assert stats["null_classified"] == 1

    conn = sqlite3.connect(str(db_path))
    tiers = dict(conn.execute("SELECT id, tier FROM memories").fetchall())
    conn.close()
    # Pinned memories are never cold (self_directed.py rule).
    assert tiers["m/hot"] == "hot"
    assert tiers["m/warm_pin"] == "warm"
    assert tiers["m/warm_mid"] == "warm"
    assert tiers["m/cold"] == "cold"


# ---------------------------------------------------------------------------
# 2. consolidation.py & cron/cron_consolidate.py
# ---------------------------------------------------------------------------


def test_transition_consolidation_state_dry_run_and_bounds(tmp_path: Path):
    db_path = tmp_path / "cons.db"
    conn = _create_tier_db(db_path)
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    conn.executemany(
        """
        INSERT INTO memories (id, content, created_at, updated_at, consolidation_state)
        VALUES (?, ?, ?, ?, ?)
        """,
        [
            ("n/1", "one", now_iso, now_iso, "working"),
            ("n/2", "two", now_iso, now_iso, "working"),
            ("n/3", "three", now_iso, now_iso, "working"),
            ("n/already", "four", now_iso, now_iso, "consolidated"),
            ("n/archived", "five", now_iso, now_iso, "archived"),
        ],
    )
    conn.commit()

    dry = co.transition_consolidation_state(
        conn,
        ["n/1", "n/2", "n/3", "n/already", "n/archived", "n/1"],
        "consolidated",
        dry_run=True,
        max_batch=2,
    )
    assert dry["requested"] == 5
    assert dry["eligible"] == 3
    assert dry["would_transition"] == 2
    assert dry["capped"] is True
    assert dry["updated"] == 0

    # Archiving considers both 'working' and 'consolidated', never 'archived'.
    arch_dry = co.archive_memories_via_consolidation(
        conn,
        ["n/1", "n/already", "n/archived"],
        dry_run=True,
    )
    assert arch_dry["eligible"] == 2
    assert arch_dry["would_transition"] == 2
    assert arch_dry["updated"] == 0

    # Confirm zero mutations during dry-run.
    states = dict(conn.execute("SELECT id, consolidation_state FROM memories").fetchall())
    assert states["n/1"] == "working"
    assert states["n/already"] == "consolidated"
    assert states["n/archived"] == "archived"

    with pytest.raises(ValueError):
        co.transition_consolidation_state(conn, ["n/1"], "working", dry_run=True)

    conn.close()


def test_transition_consolidation_state_updates_when_allowlisted(tmp_path: Path):
    from save import pipeline

    assert "consolidation_state" in pipeline._UPDATABLE_MEMORY_COLUMNS
    db_path = tmp_path / "cons_apply.db"
    conn = _create_tier_db(db_path)
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    conn.execute(
        "INSERT INTO memories (id, content, created_at, updated_at, consolidation_state) "
        "VALUES ('n/1', 'keep me intact', ?, ?, 'working')",
        (now_iso, now_iso),
    )
    conn.commit()

    result = co.transition_consolidation_state(
        conn, ["n/1"], "consolidated", dry_run=False
    )
    assert result["updated"] == 1
    row = conn.execute(
        "SELECT content, consolidation_state, deleted_at FROM memories WHERE id='n/1'"
    ).fetchone()
    assert row == ("keep me intact", "consolidated", None)
    conn.close()


def test_transition_consolidation_state_refuses_when_not_allowlisted(
    tmp_path: Path, monkeypatch
):
    from save import pipeline

    reduced = frozenset(c for c in pipeline._UPDATABLE_MEMORY_COLUMNS if c != "consolidation_state")
    monkeypatch.setattr(pipeline, "_UPDATABLE_MEMORY_COLUMNS", reduced)

    db_path = tmp_path / "cons_refuse.db"
    conn = _create_tier_db(db_path)
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    conn.execute(
        "INSERT INTO memories (id, content, created_at, updated_at, consolidation_state) "
        "VALUES ('n/1', 'keep me intact', ?, ?, 'working')",
        (now_iso, now_iso),
    )
    conn.commit()

    result = co.transition_consolidation_state(
        conn, ["n/1"], "consolidated", dry_run=False
    )
    assert result["updated"] == 0
    assert "blocked_reason" in result
    assert "update" in result["blocked_reason"].lower() or "allowlist" in result["blocked_reason"].lower()
    row = conn.execute(
        "SELECT content, consolidation_state, deleted_at FROM memories WHERE id='n/1'"
    ).fetchone()
    assert row == ("keep me intact", "working", None)
    conn.close()


def test_transition_consolidation_state_missing_column_is_safe():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT)")
    conn.execute("INSERT INTO memories VALUES ('m/1', 'text')")
    conn.commit()

    res = co.transition_consolidation_state(conn, ["m/1"], "consolidated", dry_run=False)
    assert res["skipped_reason"] == "missing_consolidation_state_column"
    assert res["updated"] == 0
    conn.close()


def test_cron_consolidate_dry_run_is_read_only_and_reports_state(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "cron_cons.db"
    conn = _create_tier_db(db_path)
    conn.execute("CREATE TABLE memory_chunks (id INTEGER PRIMARY KEY, parent_id TEXT, content TEXT)")
    conn.execute("CREATE TABLE memory_chunk_embeddings (chunk_id INTEGER PRIMARY KEY, parent_id TEXT)")
    conn.execute("CREATE TABLE memory_embeddings (memory_id TEXT PRIMARY KEY)")
    conn.execute("CREATE TABLE memory_vec_keys (key INTEGER PRIMARY KEY, memory_id TEXT)")

    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    body = "---\ncreated: 2026-08-01\n---\n\n# Note\n\nDuplicate body content for test."
    conn.execute(
        "INSERT INTO memories (id, content, category, updated_at, created_at, consolidation_state) "
        "VALUES ('lessons/a', ?, 'lessons', ?, ?, 'working')",
        (body, now_iso, now_iso),
    )
    conn.execute(
        "INSERT INTO memories (id, content, category, updated_at, created_at, consolidation_state) "
        "VALUES ('lessons/b', ?, 'lessons', ?, ?, 'working')",
        (body, now_iso, now_iso),
    )
    conn.commit()
    conn.close()

    monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
    monkeypatch.setattr(cron_consolidate, "acquire_lock_or_exit", lambda *_a, **_kw: None)

    fts_called = False

    def _fail_if_fts_called(_db):
        nonlocal fts_called
        fts_called = True
        return 0

    monkeypatch.setattr(cron_consolidate, "cleanup_fts5_orphans", _fail_if_fts_called)

    summary = cron_consolidate.consolidate(dry_run=True)
    assert not fts_called
    assert summary["exact_groups"] == 1
    assert summary["consolidation_state"]["would_transition"] == 1
    assert summary["consolidation_state"]["updated"] == 0

    conn = sqlite3.connect(str(db_path))
    active = conn.execute("SELECT COUNT(*) FROM memories WHERE deleted_at IS NULL").fetchone()[0]
    conn.close()
    assert active == 2


# ---------------------------------------------------------------------------
# 3. cron/cron_repair_unindexed.py
# ---------------------------------------------------------------------------


def _seed_repair_memories(conn: sqlite3.Connection, count: int, tenant_id: str = "acme") -> None:
    has_tenant = any(
        row[1] == "tenant_id" for row in conn.execute("PRAGMA table_info(memories)").fetchall()
    )
    for i in range(count):
        mid = f"lessons/item-{i:03d}"
        if has_tenant:
            conn.execute(
                "INSERT INTO memories (id, content, created_at, tenant_id) "
                "VALUES (?, ?, datetime('now', '-2 hours'), ?)",
                (mid, f"memory content {i}", tenant_id),
            )
        else:
            conn.execute(
                "INSERT INTO memories (id, content, created_at) "
                "VALUES (?, ?, datetime('now', '-2 hours'))",
                (mid, f"memory content {i}"),
            )
    conn.commit()


def test_repair_unindexed_payload_contract_and_batch_cap():
    conn = _create_repair_db(include_tenant_id=True)
    _seed_repair_memories(conn, 10, tenant_id="tenant-x")

    summary = cron_repair_unindexed.repair_unindexed(
        conn,
        expected_model_id="BAAI/bge-base-en-v1.5",
        expected_dim=768,
        max_batch=3,
    )
    assert summary["unindexed_found"] == 10
    assert summary["total_repaired"] == 3
    assert summary["max_batch"] == 3
    assert summary["capped"] is True
    assert summary["vec_index_rebuild_enqueued"] is True

    rows = conn.execute(
        "SELECT task_type, payload, status FROM task_queue ORDER BY task_type, id"
    ).fetchall()
    rebuilds = [r for r in rows if r[0] == "vec_index_rebuild"]
    embeddings = [r for r in rows if r[0] == "embedding_index"]
    others = [r for r in rows if r[0] not in ("vec_index_rebuild", "embedding_index")]

    assert len(rebuilds) == 1
    assert len(embeddings) == 3
    assert len(others) == 0

    for _, raw_payload, status in embeddings:
        payload = json.loads(raw_payload)
        assert status == "pending"
        assert set(payload.keys()) == {"memory_id", "content", "tenant_id"}
        assert "note_id" not in payload
        assert payload["memory_id"].startswith("lessons/item-")
        assert payload["content"].startswith("memory content ")
        assert payload["tenant_id"] == "tenant-x"

    # Re-running deduplicates both the vec_index_rebuild and pending embedding_index tasks.
    rerun = cron_repair_unindexed.repair_unindexed(
        conn,
        expected_model_id="BAAI/bge-base-en-v1.5",
        expected_dim=768,
        max_batch=3,
    )
    assert rerun["vec_index_rebuild_enqueued"] is False
    assert rerun["tasks_enqueued"] == 0
    total_rebuilds = conn.execute(
        "SELECT COUNT(*) FROM task_queue WHERE task_type = 'vec_index_rebuild'"
    ).fetchone()[0]
    assert total_rebuilds == 1
    conn.close()


def test_repair_unindexed_unhealthy_dim_mismatch_dedups_processing_rebuild():
    conn = _create_repair_db(include_tenant_id=True)
    _seed_repair_memories(conn, 5, tenant_id="default")
    for i in range(5):
        conn.execute(
            "INSERT INTO memory_vec_keys (key, memory_id) VALUES (?, ?)",
            (i + 1, f"lessons/item-{i:03d}"),
        )
    conn.execute(
        "INSERT INTO memory_vec_idx "
        "(id, n_vectors, dim, metric, quantization, connectivity, "
        "expansion_add, expansion_search, built_at, index_blob, key_count, model_id) "
        "VALUES (1, 5, 128, 'cos', 'f16', 16, 128, 64, 1.0, X'01', 5, 'BAAI/bge-base-en-v1.5')"
    )
    from background.background_queue import init_task_queue

    init_task_queue(conn)
    conn.execute(
        "INSERT INTO task_queue (task_type, payload, status) "
        "VALUES ('vec_index_rebuild', '{\"force\": true}', 'processing')"
    )
    conn.commit()

    summary = cron_repair_unindexed.repair_unindexed(
        conn,
        expected_model_id="BAAI/bge-base-en-v1.5",
        expected_dim=768,
        max_batch=2,
    )
    assert summary["vec_index_health"]["healthy"] is False
    assert summary["vec_index_rebuild_enqueued"] is False
    assert summary["total_repaired"] == 2
    assert summary["tasks_enqueued"] == 2

    rebuild_count = conn.execute(
        "SELECT COUNT(*) FROM task_queue WHERE task_type = 'vec_index_rebuild'"
    ).fetchone()[0]
    assert rebuild_count == 1
    conn.close()


def test_repair_unindexed_healthy_index_enqueues_valid_payloads_and_defaults_tenant():
    conn = _create_repair_db(include_tenant_id=False)
    _seed_repair_memories(conn, 3)
    # Mark all 3 in vec_keys and vec_idx so index is healthy, but skip memory_embeddings for item-000.
    for i in range(3):
        mid = f"lessons/item-{i:03d}"
        conn.execute("INSERT INTO memory_vec_keys (key, memory_id) VALUES (?, ?)", (i + 1, mid))
        if i > 0:
            conn.execute(
                "INSERT INTO memory_embeddings (memory_id, content_hash, embedding) "
                "VALUES (?, 'h', X'01')",
                (mid,),
            )
    conn.execute(
        "INSERT INTO memory_vec_idx "
        "(id, n_vectors, dim, metric, quantization, connectivity, "
        "expansion_add, expansion_search, built_at, index_blob, key_count, model_id) "
        "VALUES (1, 3, 768, 'cos', 'f16', 16, 128, 64, 1.0, X'01', 3, 'BAAI/bge-base-en-v1.5')"
    )
    # Empty content row should be skipped cleanly.
    conn.execute(
        "INSERT INTO memories (id, content, created_at) "
        "VALUES ('lessons/empty', '', datetime('now', '-2 hours'))"
    )
    conn.commit()

    # Manually insert vec_key for empty so vec_keys_count matches active_count=4.
    conn.execute(
        "INSERT INTO memory_vec_keys (key, memory_id) VALUES (4, 'lessons/empty')"
    )
    conn.execute("UPDATE memory_vec_idx SET n_vectors = 4, key_count = 4 WHERE id = 1")
    conn.commit()

    summary = cron_repair_unindexed.repair_unindexed(
        conn,
        expected_model_id="BAAI/bge-base-en-v1.5",
        expected_dim=768,
        max_batch=10,
    )
    assert summary["vec_index_health"]["healthy"] is True
    assert summary["vec_index_rebuild_enqueued"] is False
    assert summary["skipped_empty_content"] == 0
    enqueued_ids = {
        json.loads(r[0])["memory_id"]
        for r in conn.execute("SELECT payload FROM task_queue").fetchall()
    }
    assert "lessons/empty" not in enqueued_ids
    assert summary["total_repaired"] == 1
    assert summary["tasks_enqueued"] == 3

    rows = conn.execute("SELECT task_type, payload FROM task_queue ORDER BY task_type").fetchall()
    assert [r[0] for r in rows] == ["embedding_index", "kg_and_fact_index", "semantic_backlinks"]
    for _, raw in rows:
        payload = json.loads(raw)
        assert payload == {
            "memory_id": "lessons/item-000",
            "content": "memory content 0",
            "tenant_id": "default",
        }
    conn.close()


def test_repair_unindexed_main_parses_max_batch(tmp_path: Path, monkeypatch):
    from infra.db_migrations import run_schema_setup

    db_path = tmp_path / "repair_cli.db"
    conn = sqlite3.connect(str(db_path))
    run_schema_setup(conn)
    for i in range(5):
        conn.execute(
            "INSERT INTO memories (id, content, source_file, category, created_at, updated_at, observed_at, tenant_id) "
            "VALUES (?, ?, ?, 'lessons', datetime('now', '-2 hours'), datetime('now', '-2 hours'), datetime('now', '-2 hours'), 'default')",
            (f"lessons/item-{i:03d}", f"memory content {i}", f"lessons/item-{i:03d}.md"),
        )
    conn.commit()
    conn.close()

    monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
    with mock.patch("_flock.acquire_lock_or_exit", return_value=None):
        cron_repair_unindexed.main(["--max-batch", "2"])

    conn = sqlite3.connect(str(db_path))
    emb_count = conn.execute(
        "SELECT COUNT(*) FROM task_queue WHERE task_type = 'embedding_index'"
    ).fetchone()[0]
    conn.close()
    assert emb_count == 2

    with pytest.raises(SystemExit):
        cron_repair_unindexed.main(["--max-batch", "-1"])


def test_repair_unindexed_empty_content_does_not_starve_batch(tmp_path: Path):
    from infra.db_migrations import run_schema_setup

    db_path = tmp_path / "repair_starve.db"
    conn = sqlite3.connect(str(db_path))
    run_schema_setup(conn)
    for i in range(5):
        conn.execute(
            "INSERT INTO memories (id, content, source_file, category, created_at, updated_at, observed_at, tenant_id) "
            "VALUES (?, '', ?, 'lessons', datetime('now', '-2 hours'), datetime('now', '-2 hours'), datetime('now', '-2 hours'), 'default')",
            (f"aaa/empty-{i:02d}", f"aaa/empty-{i:02d}.md"),
        )
    for i in range(2):
        conn.execute(
            "INSERT INTO memories (id, content, source_file, category, created_at, updated_at, observed_at, tenant_id) "
            "VALUES (?, ?, ?, 'lessons', datetime('now', '-2 hours'), datetime('now', '-2 hours'), datetime('now', '-2 hours'), 'default')",
            (f"zzz/real-{i:02d}", f"real body {i}", f"zzz/real-{i:02d}.md"),
        )
    conn.commit()

    summary = cron_repair_unindexed.repair_unindexed(
        conn,
        expected_model_id="test/model",
        expected_dim=8,
        max_batch=2,
    )
    assert summary["total_repaired"] == 2
    assert summary["unindexed_found"] == 2
    enqueued_ids = sorted(
        json.loads(r[0])["memory_id"]
        for r in conn.execute(
            "SELECT payload FROM task_queue WHERE task_type = 'embedding_index'"
        ).fetchall()
    )
    assert enqueued_ids == ["zzz/real-00", "zzz/real-01"]
    conn.close()


def test_repair_unindexed_dedups_processing_unsorted_json_and_preserves_outer_tx(tmp_path: Path):
    from infra.db_migrations import run_schema_setup

    db_path = tmp_path / "repair_dedup.db"
    conn = sqlite3.connect(str(db_path))
    run_schema_setup(conn)
    conn.execute(
        "INSERT INTO memories (id, content, source_file, category, created_at, updated_at, observed_at, tenant_id) "
        "VALUES ('m/1', 'body one', 'm/1.md', 'lessons', datetime('now', '-2 hours'), datetime('now', '-2 hours'), datetime('now', '-2 hours'), 'default')"
    )
    # Seed processing tasks with unsorted JSON key order
    unsorted_payload = json.dumps(
        {"tenant_id": "default", "content": "body one", "memory_id": "m/1"},
        sort_keys=False,
    )
    conn.execute(
        "INSERT INTO task_queue (task_type, payload, status, priority) VALUES ('embedding_index', ?, 'processing', 0)",
        (unsorted_payload,),
    )
    conn.execute(
        "INSERT INTO task_queue (task_type, payload, status, priority) VALUES ('vec_index_rebuild', '{\"force\": true}', 'processing', 10)"
    )
    # Seed an old permanently failed task inside an uncommitted outer transaction
    conn.execute(
        "INSERT INTO task_queue (task_type, payload, status, attempts, max_attempts, created_at) "
        "VALUES ('old_fail', '{}', 'failed', 5, 5, datetime('now', '-30 days'))"
    )
    conn.commit()

    # Open an outer transaction and ensure cleanup + repair do not commit it
    conn.execute("INSERT INTO task_queue (task_type, payload, status) VALUES ('outer_marker', '{}', 'pending')")
    assert conn.in_transaction is True

    summary = cron_repair_unindexed.repair_unindexed(
        conn,
        expected_model_id="test/model",
        expected_dim=8,
        max_batch=10,
    )
    assert conn.in_transaction is True
    assert summary["total_repaired"] == 0
    assert summary["tasks_enqueued"] == 0
    assert summary["vec_index_rebuild_enqueued"] is False
    assert summary["stale_tasks_cleaned"] == 1
    conn.rollback()
    # After rollback, outer_marker must be gone
    assert conn.execute("SELECT COUNT(*) FROM task_queue WHERE task_type = 'outer_marker'").fetchone()[0] == 0
    conn.close()


def test_cron_consolidate_cleans_chunk_vec_keys_and_matches_dry_run(tmp_path: Path, monkeypatch):
    from cron import cron_consolidate

    db_path = tmp_path / "cons_hygiene.db"
    conn = _create_tier_db(db_path)
    conn.executescript(
        """
        CREATE TABLE memory_chunks (id INTEGER PRIMARY KEY, parent_id TEXT, content TEXT);
        CREATE TABLE memory_chunk_embeddings (chunk_id INTEGER PRIMARY KEY, parent_id TEXT);
        CREATE TABLE memory_chunk_vec_keys (key INTEGER PRIMARY KEY, chunk_id INTEGER, parent_id TEXT);
        CREATE TABLE memory_embeddings (memory_id TEXT PRIMARY KEY);
        CREATE TABLE memory_vec_keys (key INTEGER PRIMARY KEY, memory_id TEXT);
        """
    )
    old_iso = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=45)).isoformat()
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    conn.execute(
        "INSERT INTO memories (id, content, category, created_at, updated_at, importance, consolidation_state) "
        "VALUES ('sessions/dup_keep', 'same body', 'sessions', ?, ?, 5, 'working'), "
        "('sessions/dup_lose', 'same body', 'sessions', ?, ?, 1, 'working')",
        (old_iso, old_iso, now_iso, now_iso),
    )
    conn.execute("INSERT INTO memory_chunks VALUES (1, 'sessions/dup_lose', 'same body')")
    conn.execute("INSERT INTO memory_chunk_embeddings VALUES (1, 'sessions/dup_lose')")
    conn.execute("INSERT INTO memory_chunk_vec_keys VALUES (10, 1, 'sessions/dup_lose')")
    conn.commit()
    conn.close()

    monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
    monkeypatch.setenv("MEMORY_CRON_TENANT_ID", "")
    with mock.patch("cron.cron_consolidate.acquire_lock_or_exit", return_value=None):
        cron_consolidate.consolidate(dry_run=True)
        cron_consolidate.consolidate(dry_run=False)

    conn = sqlite3.connect(str(db_path))
    assert conn.execute("SELECT COUNT(*) FROM memory_chunk_vec_keys").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM memory_chunk_embeddings").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM memory_chunks").fetchone()[0] == 0
    # dup_keep is also a stale session (>30d), so it must remain soft-deleted and NOT transitioned
    assert conn.execute("SELECT deleted_at, consolidation_state FROM memories WHERE id = 'sessions/dup_keep'").fetchone()[0] is not None
    assert conn.execute("SELECT consolidation_state FROM memories WHERE id = 'sessions/dup_keep'").fetchone()[0] == "working"
    conn.close()


def test_sync_db_tiers_handles_non_dict_metadata_json(tmp_path: Path):
    db_path = tmp_path / "tiers_nondict.db"
    conn = _create_tier_db(db_path)
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    conn.executemany(
        "INSERT INTO memories (id, content, created_at, updated_at, metadata, tier) "
        "VALUES (?, 'body', ?, ?, ?, 'warm')",
        [
            ("m/null", now_iso, now_iso, "null"),
            ("m/list", now_iso, now_iso, "[1, 2, 3]"),
            ("m/scalar", now_iso, now_iso, "42"),
        ],
    )
    conn.commit()
    conn.close()

    stats = tm.sync_db_tiers(tmp_path, db_path=db_path, dry_run=False)
    assert stats["evaluated"] == 3


def test_compact_episodic_traces_passes_large_max_batch(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "compact_batch.db"
    conn = _create_tier_db(db_path)
    conn.execute("ALTER TABLE memories ADD COLUMN source_file TEXT")
    old_iso = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=2)).isoformat()
    rows = [
        (f"e/{i}", f"[Session big] Step {i} Observation: trace {i}", old_iso, old_iso, "sessions", "[]", "working", f"sessions/step_session_big_{i}.md")
        for i in range(520)
    ]
    conn.executemany(
        "INSERT INTO memories (id, content, created_at, updated_at, category, tags, consolidation_state, source_file) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()

    captured: dict = {}

    def _fake_transition(c, ids, target, *, dry_run=False, max_batch=500, tenant_id=None):
        captured["count"] = len(ids)
        captured["max_batch"] = max_batch
        return {"updated": len(ids)}

    monkeypatch.setattr(co, "transition_consolidation_state", _fake_transition)
    monkeypatch.setattr(
        "save.pipeline.save_memory",
        lambda **kwargs: "sessions/consolidated_big",
    )
    co.compact_episodic_traces(conn, min_steps=4, db_path=str(db_path), save_to_db=True)

    assert captured.get("count") == 520
    assert captured.get("max_batch", 0) >= 520
    conn.close()
