"""Tests & shrinkage oracle for Phase 2 Wave 2D (P-11 + W-09).

Covers:
  1. P-11 telemetry TTL retention + daily rollup across all 9 unbounded tables.
  2. P-11 external-content FTS5 migration, scoped ``memories_au`` trigger
     (0 FTS5 writes on non-text updates), search parity, soft-delete handling,
     and safe ``cron_rebuild_fts`` rebuild.
  3. DB shrinkage oracle (>= 50%) on a seeded representative temporary DB
     (never touches live ``~/.config/agentic-memory/memory.db``).
  4. W-09 native ``amiSync`` & typed REST routing via real ``APIServer``.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from unittest import TestCase

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


_MEMORIES_DDL = """
CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY,
    content TEXT NOT NULL DEFAULT '',
    source_file TEXT NOT NULL DEFAULT '',
    tags TEXT DEFAULT '[]',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    observed_at TEXT NOT NULL DEFAULT (datetime('now')),
    pinned INTEGER DEFAULT 0,
    importance INTEGER DEFAULT 3,
    decay TEXT DEFAULT 'none',
    score REAL DEFAULT 1.0,
    access_count INTEGER DEFAULT 1,
    fitness_score REAL DEFAULT 1.0,
    tenant_id TEXT NOT NULL DEFAULT 'default' CHECK (tenant_id != ''),
    last_accessed TEXT,
    deleted_at TEXT,
    deleted_by TEXT,
    context_prefix TEXT,
    category TEXT,
    tier TEXT,
    importance_score REAL,
    metadata TEXT
);
"""

_TELEMETRY_DDL = """
CREATE TABLE IF NOT EXISTS cron_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_name TEXT NOT NULL,
    started_at TEXT NOT NULL DEFAULT (datetime('now')),
    completed_at TEXT,
    status TEXT NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'completed', 'failed', 'skipped')),
    duration_ms INTEGER,
    error TEXT,
    output TEXT,
    tenant_id TEXT NOT NULL DEFAULT 'default'
);
CREATE TABLE IF NOT EXISTS memory_ctr_feedback (
    query_id TEXT NOT NULL,
    id TEXT NOT NULL,
    returned_at REAL NOT NULL,
    clicked_at REAL,
    dismissed_at REAL,
    source TEXT,
    ranking_params TEXT,
    PRIMARY KEY (query_id, id)
);
CREATE TABLE IF NOT EXISTS memory_search_interaction (
    id INTEGER PRIMARY KEY,
    query_id TEXT NOT NULL,
    memory_id TEXT NOT NULL,
    action TEXT NOT NULL,
    tenant_id TEXT NOT NULL DEFAULT 'default',
    rank INTEGER,
    ts REAL NOT NULL DEFAULT (unixepoch()),
    query_type TEXT,
    UNIQUE (query_id, memory_id, action)
);
CREATE TABLE IF NOT EXISTS search_phase_stats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    query_id TEXT NOT NULL,
    phase_name TEXT NOT NULL,
    latency_ms REAL NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS user_access_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    note_id TEXT NOT NULL,
    access_ts REAL NOT NULL,
    source TEXT NOT NULL DEFAULT 'unknown',
    tenant_id TEXT NOT NULL DEFAULT 'default',
    FOREIGN KEY (note_id) REFERENCES memories(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS task_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_type TEXT NOT NULL,
    payload TEXT,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'processing', 'completed', 'failed')),
    priority INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    started_at TEXT,
    completed_at TEXT,
    error TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    source_note_id TEXT,
    extra_retry_count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS memory_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    note_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS memory_audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    tool TEXT NOT NULL,
    args TEXT,
    results_count INTEGER,
    top1_id TEXT,
    latency_ms REAL NOT NULL,
    error TEXT,
    request_id TEXT,
    tenant_id TEXT DEFAULT 'default',
    principal_id TEXT
);
CREATE TABLE IF NOT EXISTS memory_revision_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id TEXT NOT NULL,
    revision_type TEXT NOT NULL,
    old_content TEXT,
    new_content TEXT,
    rationale TEXT,
    metadata TEXT,
    agent_id TEXT,
    created_at REAL
);
"""


def _seed_telemetry(conn: sqlite3.Connection, *, old_count: int = 120, fresh_count: int = 10) -> None:
    now = time.time()
    old_epoch_45d = now - 45 * 86400
    old_epoch_120d = now - 120 * 86400
    fresh_epoch = now - 2 * 86400

    # Ensure backing memory for user_access_log FK
    conn.execute(
        "INSERT OR IGNORE INTO memories(id, content, category) VALUES ('m/fk', 'fk anchor', 'test')"
    )

    for i in range(old_count):
        conn.execute(
            "INSERT INTO cron_runs(job_name, started_at, completed_at, status, duration_ms, error, output) "
            "VALUES (?, datetime('now', '-45 days'), datetime('now', '-45 days'), ?, ?, ?, ?)",
            ("cron_sync", "failed" if i % 5 == 0 else "completed", 120 + (i % 40), "boom" if i % 5 == 0 else None, "x" * 256),
        )
        conn.execute(
            "INSERT INTO memory_ctr_feedback(query_id, id, returned_at, clicked_at, dismissed_at, source, ranking_params) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (f"old_q_{i}", f"m/{i}", old_epoch_45d, old_epoch_45d if i % 3 == 0 else None, old_epoch_45d if i % 7 == 0 else None, "hybrid", "{}" * 40),
        )
        conn.execute(
            "INSERT INTO memory_search_interaction(query_id, memory_id, action, rank, ts, query_type) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (f"old_si_{i}", f"m/{i}", "click" if i % 2 == 0 else "view", i % 10, old_epoch_45d, "semantic"),
        )
        conn.execute(
            "INSERT INTO search_phase_stats(query_id, phase_name, latency_ms, created_at) "
            "VALUES (?, ?, ?, ?)",
            (f"old_sp_{i}", "fts5" if i % 2 == 0 else "rerank", 12.5 + (i % 20), old_epoch_45d),
        )
        conn.execute(
            "INSERT INTO user_access_log(note_id, access_ts, source) VALUES ('m/fk', ?, 'mcp')",
            (old_epoch_45d,),
        )
        conn.execute(
            "INSERT INTO task_queue(task_type, payload, status, created_at, completed_at) "
            "VALUES (?, ?, ?, datetime('now', '-30 days'), datetime('now', '-30 days'))",
            ("cron_embed", "p" * 256, "failed" if i % 6 == 0 else "completed"),
        )
        conn.execute(
            "INSERT INTO memory_events(event_type, note_id, payload, created_at) "
            "VALUES (?, ?, ?, datetime('now', '-30 days'))",
            ("memory_updated", f"m/{i}", json.dumps({"pad": "e" * 256})),
        )
        conn.execute(
            "INSERT INTO memory_audit_log(ts, tool, args, results_count, latency_ms, error) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (old_epoch_120d, "memory_search", "a" * 256, 5, 18.0 + (i % 15), "err" if i % 10 == 0 else None),
        )
        conn.execute(
            "INSERT INTO memory_revision_log(memory_id, revision_type, old_content, new_content, rationale, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (f"m/{i}", "update", "o" * 256, "n" * 256, "r" * 64, old_epoch_120d),
        )

    # Active/pending task_queue rows older than TTL MUST NOT be deleted
    conn.execute(
        "INSERT INTO task_queue(task_type, payload, status, created_at) "
        "VALUES ('keep_pending', '{}', 'pending', datetime('now', '-60 days'))"
    )
    conn.execute(
        "INSERT INTO task_queue(task_type, payload, status, created_at) "
        "VALUES ('keep_processing', '{}', 'processing', datetime('now', '-60 days'))"
    )

    for i in range(fresh_count):
        conn.execute(
            "INSERT INTO cron_runs(job_name, started_at, status, duration_ms) "
            "VALUES ('cron_sync', datetime('now', '-2 days'), 'completed', 50)"
        )
        conn.execute(
            "INSERT INTO memory_ctr_feedback(query_id, id, returned_at, source) VALUES (?, ?, ?, 'hybrid')",
            (f"fresh_q_{i}", f"m/{i}", fresh_epoch),
        )
        conn.execute(
            "INSERT INTO memory_search_interaction(query_id, memory_id, action, rank, ts) VALUES (?, ?, 'view', 1, ?)",
            (f"fresh_si_{i}", f"m/{i}", fresh_epoch),
        )
        conn.execute(
            "INSERT INTO search_phase_stats(query_id, phase_name, latency_ms, created_at) VALUES (?, 'fts5', 5.0, ?)",
            (f"fresh_sp_{i}", fresh_epoch),
        )
        conn.execute(
            "INSERT INTO user_access_log(note_id, access_ts, source) VALUES ('m/fk', ?, 'mcp')",
            (fresh_epoch,),
        )
        conn.execute(
            "INSERT INTO task_queue(task_type, payload, status, created_at, completed_at) "
            "VALUES ('cron_embed', '{}', 'completed', datetime('now', '-2 days'), datetime('now', '-2 days'))"
        )
        conn.execute(
            "INSERT INTO memory_events(event_type, note_id, payload, created_at) "
            "VALUES ('memory_added', ?, '{}', datetime('now', '-2 days'))",
            (f"m/fresh/{i}",),
        )
        conn.execute(
            "INSERT INTO memory_audit_log(ts, tool, args, results_count, latency_ms) VALUES (?, 'memory_search', '{}', 2, 7.0)",
            (fresh_epoch,),
        )
        conn.execute(
            "INSERT INTO memory_revision_log(memory_id, revision_type, old_content, new_content, created_at) "
            "VALUES (?, 'update', 'a', 'b', ?)",
            (f"m/fresh/{i}", fresh_epoch),
        )
    conn.commit()


class TestTelemetryRetention(TestCase):
    def test_dry_run_and_batched_retention_with_rollup(self):
        from infra.telemetry_retention import DEFAULT_TTLS, run_telemetry_retention

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "telemetry.db"
            conn = sqlite3.connect(str(db_path))
            conn.executescript(_MEMORIES_DDL + _TELEMETRY_DDL)
            _seed_telemetry(conn, old_count=120, fresh_count=10)
            conn.close()

            # Dry run reports exact counts and makes zero mutations.
            dry = run_telemetry_retention(db_path, dry_run=True, batch_size=50)
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["total_eligible"], 9 * 120)
            self.assertEqual(dry["total_deleted"], 0)
            for table in DEFAULT_TTLS:
                self.assertEqual(dry["tables"][table]["eligible"], 120, table)

            conn = sqlite3.connect(str(db_path))
            has_rollup = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='telemetry_daily_rollup'"
            ).fetchone()
            conn.close()
            self.assertIsNone(has_rollup)

            # Live run deletes in batches of 50 (3 batches per 120 rows), preserves fresh & pending/processing.
            res = run_telemetry_retention(db_path, dry_run=False, batch_size=50, optimize=True)
            self.assertEqual(res["total_deleted"], 9 * 120)
            self.assertTrue(res["optimized"])
            self.assertGreater(res["rollup_rows_upserted"], 0)
            for table in DEFAULT_TTLS:
                self.assertEqual(res["tables"][table]["deleted"], 120, table)
                self.assertEqual(res["tables"][table]["batches"], 3, table)

            conn = sqlite3.connect(str(db_path))
            for table in DEFAULT_TTLS:
                remaining = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                expected = 12 if table == "task_queue" else 10
                self.assertEqual(remaining, expected, f"{table} remaining mismatch")

            rollup_total = conn.execute("SELECT SUM(total_count) FROM telemetry_daily_rollup").fetchone()[0]
            self.assertEqual(rollup_total, 9 * 120)
            cron_errors = conn.execute(
                "SELECT SUM(error_count) FROM telemetry_daily_rollup WHERE source_table='cron_runs'"
            ).fetchone()[0]
            self.assertEqual(cron_errors, 24)
            conn.close()

            # Second run is a clean no-op.
            again = run_telemetry_retention(db_path, dry_run=False, batch_size=50)
            self.assertEqual(again["total_deleted"], 0)

    def test_incremental_vacuum_when_enabled(self):
        from infra.telemetry_retention import run_telemetry_retention

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "inc.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
            conn.executescript(_MEMORIES_DDL + _TELEMETRY_DDL)
            _seed_telemetry(conn, old_count=200, fresh_count=5)
            conn.close()
            res = run_telemetry_retention(db_path, incremental_vacuum_pages=500, optimize=True)
            self.assertTrue(res["incremental_vacuum"])
            self.assertEqual(res["total_deleted"], 9 * 200)


class TestExternalContentFTS5(TestCase):
    def test_migration_parity_and_zero_writes_on_non_text_update(self):
        from infra.fts import (
            _is_external_content_fts,
            _is_scoped_memories_au,
            cleanup_fts5_orphans,
            migrate_fts5_external_content,
        )
        from cron.cron_rebuild_fts import rebuild_all_fts

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "fts.db"
            conn = sqlite3.connect(str(db_path))
            conn.executescript(_MEMORIES_DDL)
            # Legacy content-bearing porter FTS5 with unscoped triggers.
            conn.execute(
                "CREATE VIRTUAL TABLE memories_fts USING fts5("
                "id UNINDEXED, content, tags, category, tokenize='porter unicode61')"
            )
            conn.execute(
                "CREATE TRIGGER memories_ai AFTER INSERT ON memories WHEN new.deleted_at IS NULL "
                "BEGIN INSERT INTO memories_fts(rowid, id, content, tags, category) "
                "VALUES (new.rowid, new.id, new.content, new.tags, new.category); END"
            )
            conn.execute(
                "CREATE TRIGGER memories_ad AFTER DELETE ON memories "
                "BEGIN DELETE FROM memories_fts WHERE rowid = old.rowid; END"
            )
            conn.execute(
                "CREATE TRIGGER memories_au AFTER UPDATE ON memories "
                "BEGIN DELETE FROM memories_fts WHERE rowid = old.rowid; "
                "INSERT INTO memories_fts(rowid, id, content, tags, category) "
                "SELECT new.rowid, new.id, new.content, new.tags, new.category "
                "WHERE new.deleted_at IS NULL; END"
            )
            conn.execute(
                "INSERT INTO memories(id, content, tags, category, deleted_at) "
                "VALUES ('n1', 'external content sqlite optimization', '[\"perf\"]', 'arch', NULL)"
            )
            conn.execute(
                "INSERT INTO memories(id, content, tags, category, deleted_at) "
                "VALUES ('n2', 'deleted secret optimization token', '[]', 'arch', '2026-01-01')"
            )
            conn.execute(
                "INSERT INTO memories(id, content, tags, category, deleted_at) "
                "VALUES ('n3', 'semantic vector ranking notes', '[\"search\"]', 'ml', NULL)"
            )
            conn.commit()

            # Migrate to external-content + scoped memories_au.
            mig1 = migrate_fts5_external_content(conn)
            self.assertTrue(mig1["migrated"])
            self.assertTrue(mig1["optimized"])
            self.assertEqual(mig1["indexed_rows"], 2)
            self.assertTrue(_is_external_content_fts(conn))
            self.assertTrue(_is_scoped_memories_au(conn))
            conn.commit()

            # Idempotent re-run.
            mig2 = migrate_fts5_external_content(conn)
            self.assertFalse(mig2["migrated"])
            self.assertFalse(mig2["triggers_updated"])

            # Search parity: MATCH, bm25, snippet, highlight, soft-delete filter.
            hits = conn.execute(
                "SELECT id, bm25(memories_fts), snippet(memories_fts, 1, '[', ']', '...', 5), "
                "highlight(memories_fts, 1, '<b>', '</b>') "
                "FROM memories_fts WHERE memories_fts MATCH 'optimization' ORDER BY bm25(memories_fts)"
            ).fetchall()
            self.assertEqual([h[0] for h in hits], ["n1"])
            self.assertIn("[optimization]", hits[0][2])
            self.assertIn("<b>optimization</b>", hits[0][3])

            # Verify 0 FTS5 writes on non-text UPDATEs:
            # (a) set_authorizer proves memories_au isn't even compiled for non-text cols.
            # (b) total_changes delta == 1 proves 0 runtime FTS5 writes (including same-value text update).
            fts_writes: list[tuple] = []

            def _auth(action, arg1, arg2, db_name, trigger_name):
                if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
                    if arg1 and str(arg1).startswith("memories_fts"):
                        fts_writes.append((action, arg1, trigger_name))
                return sqlite3.SQLITE_OK

            conn.commit()
            tc_before = conn.total_changes
            conn.set_authorizer(_auth)
            conn.execute("UPDATE memories SET pinned = 1 WHERE id = 'n1'")
            conn.execute("UPDATE memories SET access_count = access_count + 1 WHERE id = 'n1'")
            conn.execute("UPDATE memories SET score = 0.42, fitness_score = 0.88 WHERE id = 'n1'")
            conn.execute("UPDATE memories SET metadata = '{\"k\": \"v\"}' WHERE id = 'n1'")
            conn.execute("UPDATE memories SET decay = 'slow', last_accessed = datetime('now') WHERE id = 'n1'")
            conn.commit()
            conn.set_authorizer(None)
            self.assertEqual(fts_writes, [], f"Expected 0 FTS5 trigger touches on non-text updates, got {fts_writes}")
            self.assertEqual(
                conn.total_changes - tc_before, 5,
                "Expected exactly 5 row changes (memories only, 0 FTS5 writes)",
            )

            # Same-value text update compiles trigger, but WHEN guard prevents any FTS5 write.
            tc_same = conn.total_changes
            conn.execute(
                "UPDATE memories SET content = 'external content sqlite optimization' WHERE id = 'n1'"
            )
            conn.commit()
            self.assertEqual(
                conn.total_changes - tc_same, 1,
                "Expected 0 FTS5 writes on same-value text update",
            )

            # Verify real text update DOES update FTS5 cleanly.
            tc_real = conn.total_changes
            conn.execute(
                "UPDATE memories SET content = 'blazing fast external fts5 index' WHERE id = 'n1'"
            )
            conn.commit()
            self.assertGreater(conn.total_changes - tc_real, 1)
            self.assertEqual(
                conn.execute("SELECT id FROM memories_fts WHERE memories_fts MATCH 'blazing'").fetchall(),
                [("n1",)],
            )
            self.assertEqual(
                conn.execute("SELECT id FROM memories_fts WHERE memories_fts MATCH 'optimization'").fetchall(),
                [],
            )

            # Soft-delete removes from FTS5; restore puts it back.
            conn.execute("UPDATE memories SET deleted_at = '2026-12-01' WHERE id = 'n1'")
            conn.commit()
            self.assertEqual(
                conn.execute("SELECT id FROM memories_fts WHERE memories_fts MATCH 'blazing'").fetchall(),
                [],
            )
            # Hard-deleting an already soft-deleted row must NOT corrupt FTS5.
            conn.execute("DELETE FROM memories WHERE id = 'n2'")
            conn.commit()
            conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('integrity-check')")

            # Restore n1 -> searchable again.
            conn.execute("UPDATE memories SET deleted_at = NULL WHERE id = 'n1'")
            conn.commit()
            self.assertEqual(
                conn.execute("SELECT id FROM memories_fts WHERE memories_fts MATCH 'blazing'").fetchall(),
                [("n1",)],
            )

            # Re-add a soft-deleted row and verify cron_rebuild_fts excludes it.
            conn.execute(
                "INSERT INTO memories(id, content, tags, category, deleted_at) "
                "VALUES ('n4', 'zombie deleted phrase', '[]', 'arch', '2026-02-01')"
            )
            conn.commit()
            conn.close()

            rebuilt = rebuild_all_fts(db_path)
            self.assertEqual(rebuilt["memories_fts"], "ok")

            conn = sqlite3.connect(str(db_path))
            self.assertEqual(
                conn.execute("SELECT id FROM memories_fts WHERE memories_fts MATCH 'zombie'").fetchall(),
                [],
            )
            self.assertEqual(
                conn.execute("SELECT id FROM memories_fts WHERE memories_fts MATCH 'blazing'").fetchall(),
                [("n1",)],
            )
            conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('integrity-check')")

            # Orphan cleanup detects and removes manual orphan rowid.
            conn.execute(
                "INSERT INTO memories_fts(rowid, id, content, tags, category) "
                "VALUES (99999, 'ghost/1', 'ghost token', '[]', 'arch')"
            )
            conn.commit()
            self.assertEqual(cleanup_fts5_orphans(conn), 1)
            conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('integrity-check')")
            conn.close()


class TestShrinkageOracle(TestCase):
    def test_representative_db_shrinks_at_least_50_percent(self):
        from infra.fts import migrate_fts5_external_content
        from infra.telemetry_retention import run_telemetry_retention

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "oracle.db"
            conn = sqlite3.connect(str(db_path))
            conn.executescript(_MEMORIES_DDL + _TELEMETRY_DDL)
            conn.execute(
                "CREATE VIRTUAL TABLE memories_fts USING fts5("
                "id UNINDEXED, content, tags, category, tokenize='unicode61')"
            )
            conn.execute(
                "CREATE TRIGGER memories_ai AFTER INSERT ON memories WHEN new.deleted_at IS NULL "
                "BEGIN INSERT INTO memories_fts(rowid, id, content, tags, category) "
                "VALUES (new.rowid, new.id, new.content, new.tags, new.category); END"
            )
            # Seed 1,000 rich notes so legacy FTS5 duplicates substantial content.
            vocab = " ".join(f"token{k} concept{k} module{k}" for k in range(30))
            for i in range(1000):
                content = f"Note {i}: {vocab} detail_{i} narrative " + ("sqlite architecture " * 12)
                conn.execute(
                    "INSERT INTO memories(id, content, tags, category) VALUES (?, ?, ?, ?)",
                    (f"mem/{i}", content, '["arch","perf"]', "notes"),
                )
            _seed_telemetry(conn, old_count=1500, fresh_count=20)
            conn.commit()
            conn.close()

            before_bytes = db_path.stat().st_size

            conn = sqlite3.connect(str(db_path))
            mig = migrate_fts5_external_content(conn)
            conn.commit()
            conn.close()

            ret = run_telemetry_retention(
                db_path,
                batch_size=500,
                rollup=True,
                optimize=True,
                vacuum=True,
            )
            after_bytes = db_path.stat().st_size
            shrink_pct = (1.0 - (after_bytes / before_bytes)) * 100.0

            print(
                f"ORACLE_METRICS before_bytes={before_bytes} after_bytes={after_bytes} "
                f"shrink_pct={shrink_pct:.2f}% deleted={ret['total_deleted']} "
                f"rollup_rows={ret['rollup_rows_upserted']} fts_indexed={mig['indexed_rows']}"
            )
            self.assertGreaterEqual(
                shrink_pct, 50.0,
                f"Expected >=50% shrinkage, got {shrink_pct:.2f}% ({before_bytes} -> {after_bytes})",
            )


class TestAmiSyncNativeRouting(TestCase):
    def _post_json(self, port: int, path: str, body: dict, token: str) -> tuple[int, dict]:
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}",
            data=data,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def test_amisync_and_typed_endpoints_route_to_native_tables(self):
        from infra.api_server import APIServer
        from infra.fts import _create_fts5_table

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "api.db"
            conn = sqlite3.connect(str(db_path))
            conn.executescript(_MEMORIES_DDL)
            _create_fts5_table(conn)
            conn.commit()
            conn.close()

            token = "test-wave2d-token"
            prev_token = os.environ.get("MEMORY_API_TOKEN")
            os.environ["MEMORY_API_TOKEN"] = token
            server = APIServer(
                db_path=str(db_path),
                agent_id="wave2d-test",
                host="127.0.0.1",
                port=0,
                token=token,
            )
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                # 1. All 5 amiSync payloads via POST /api/v1/memories (matching handoff_outbox_payload.rs).
                payloads = [
                    {
                        "content": "[Belief] SQLite uses B-trees (status=active, confidence=0.95)",
                        "category": "beliefs",
                        "tags": ["ami-local-sync", "belief"],
                        "metadata": {
                            "amiSync": True,
                            "entityKind": "belief",
                            "op": "upsert",
                            "entityId": "b-1",
                            "payload": {
                                "subject": "SQLite",
                                "predicate": "uses",
                                "object": "B-trees",
                                "belief_status": "active",
                                "confidence": 0.95,
                                "rationale": "core storage engine",
                            },
                        },
                    },
                    {
                        "content": "[Skill] deploy-check (topic=ops): Verify health endpoint",
                        "category": "skills",
                        "tags": ["ami-local-sync", "skill"],
                        "metadata": {
                            "amiSync": True,
                            "entityKind": "skill",
                            "op": "upsert",
                            "entityId": "s-1",
                            "payload": {
                                "name": "deploy-check",
                                "topic": "ops",
                                "description": "Verify health endpoint after release",
                                "triggers": ["deploy", "health"],
                                "steps": ["curl /health", "assert 200"],
                            },
                        },
                    },
                    {
                        "content": "[KG Entity] Rust (type=language, mentions=3)",
                        "category": "knowledge_graph",
                        "tags": ["ami-local-sync", "kg_entity"],
                        "metadata": {
                            "amiSync": True,
                            "entityKind": "kg_entity",
                            "op": "upsert",
                            "entityId": "e-1",
                            "payload": {"name": "Rust", "entity_type": "language", "mentions": 3},
                        },
                    },
                    {
                        "content": "[KG Edge] Rust -[compiles_with]-> LLVM (weight=1.50)",
                        "category": "knowledge_graph",
                        "tags": ["ami-local-sync", "kg_edge"],
                        "metadata": {
                            "amiSync": True,
                            "entityKind": "kg_edge",
                            "op": "upsert",
                            "entityId": "ed-1",
                            "payload": {
                                "source_name": "Rust",
                                "target_name": "LLVM",
                                "relation": "compiles_with",
                                "weight": 1.5,
                            },
                        },
                    },
                    {
                        "content": "[KG Fact] Tauri wraps WebView (confidence=0.90)",
                        "category": "knowledge_graph",
                        "tags": ["ami-local-sync", "kg_fact"],
                        "metadata": {
                            "amiSync": True,
                            "entityKind": "kg_fact",
                            "op": "upsert",
                            "entityId": "f-1",
                            "payload": {
                                "subject": "Tauri",
                                "predicate": "wraps",
                                "object": "WebView",
                                "confidence": 0.9,
                            },
                        },
                    },
                ]
                for p in payloads:
                    code, resp = self._post_json(port, "/api/v1/memories", p, token)
                    self.assertEqual(code, 201, f"{p['metadata']['entityKind']} -> {code}: {resp}")
                    self.assertTrue(resp.get("routed"))

                # 2. Batch endpoint also routes amiSync natively.
                code, batch_resp = self._post_json(
                    port,
                    "/api/v1/memories/batch",
                    {
                        "operations": [
                            {
                                "op": "create",
                                "idempotency_key": "batch-skill-1",
                                "body": {
                                    "content": "[Skill] batch-skill (topic=ci): run tests",
                                    "metadata": {
                                        "amiSync": True,
                                        "entityKind": "skill",
                                        "op": "upsert",
                                        "entityId": "s-2",
                                        "payload": {"name": "batch-skill", "topic": "ci", "description": "run tests"},
                                    },
                                },
                            }
                        ]
                    },
                    token,
                )
                self.assertEqual(code, 200, batch_resp)
                self.assertEqual(batch_resp["applied"], 1)

                # 3. Direct typed REST endpoints.
                for ep, body in [
                    ("/api/v1/beliefs", {"subject": "FTS5", "predicate": "supports", "object": "external-content"}),
                    ("/api/v1/skills", {"name": "direct-skill", "topic": "db", "description": "vacuum DB"}),
                    ("/api/v1/kg/entities", {"name": "SQLite", "entity_type": "database", "mentions": 5}),
                    ("/api/v1/kg/facts", {"subject": "SQLite", "predicate": "mode", "object": "WAL"}),
                ]:
                    code, resp = self._post_json(port, ep, body, token)
                    self.assertEqual(code, 201, f"{ep} -> {code}: {resp}")
                    self.assertTrue(resp.get("routed"))

                # 4. Unknown entityKind rejected with 400 (never falls back into memories).
                code, _ = self._post_json(
                    port,
                    "/api/v1/memories",
                    {
                        "content": "[Unknown] bad",
                        "metadata": {"amiSync": True, "entityKind": "mystery", "payload": {}},
                    },
                    token,
                )
                self.assertEqual(code, 400)

                # Verify native tables populated and memories + memories_fts are COMPLETELY EMPTY.
                conn = sqlite3.connect(str(db_path))
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0], 0)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM memories_fts_docsize").fetchone()[0], 0)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM belief_assertions").fetchone()[0], 2)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM memory_skills").fetchone()[0], 3)
                self.assertGreaterEqual(conn.execute("SELECT COUNT(*) FROM kg_entities").fetchone()[0], 3)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM kg_edges").fetchone()[0], 1)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM kg_facts").fetchone()[0], 4)
                conn.close()
            finally:
                server.shutdown()
                server.server_close()
                t.join(timeout=5)
                if prev_token is None:
                    os.environ.pop("MEMORY_API_TOKEN", None)
                else:
                    os.environ["MEMORY_API_TOKEN"] = prev_token
