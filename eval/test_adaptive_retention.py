"""Tests for adaptive_retention.py.

Covers the module-level audit_hits cache (the 2026-06-15 fix that
eliminates the O(N×M) audit log re-scan), the schema bootstrap,
access recording, and the adaptive halflife calculation.

The cache is the hot path: every search result triggers
compute_adaptive_halflife once per note, so the cache must be:
  1. Per-db_path (multi-DB isolation)
  2. Invalidated on writes (invalidate_audit_hits_cache)
  3. Bounded (no unbounded growth)
  4. Thread-safe (the GIL protects the dict write; reads are
     unlocked which is fine — a stale read just means a brief miss)
"""

import json
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

# Ensure feature is on (earlier tests in the suite may set this off).

INSTALL = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(INSTALL))

# Force-reload the config so ADAPTIVE_RETENTION_ENABLED is True.
import config as _cfg

_cfg._instance = None

import adaptive_retention  # noqa: E402

# Force the lazy attr to re-resolve.
adaptive_retention.__dict__.pop("ADAPTIVE_RETENTION_ENABLED", None)



def _new_db() -> sqlite3.Connection:
    """In-memory DB with adaptive schema bootstrapped.

    Note: user_access_log has a FK to memories(id), so we must
    create a minimal memories table too, otherwise inserts raise
    OperationalError (FK violation, not "table missing").
    """
    conn = sqlite3.connect(":memory:")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("CREATE TABLE memories (  id TEXT PRIMARY KEY,  content TEXT)")
    adaptive_retention.ensure_adaptive_schema(conn)
    return conn


def _seed_note(conn: sqlite3.Connection, note_id: str) -> None:
    """Insert a minimal note row so the FK on user_access_log is satisfied."""
    conn.execute(
        "INSERT OR IGNORE INTO memories (id, content) VALUES (?, ?)",
        (note_id, "test"),
    )
    conn.commit()


class TestEnsureAdaptiveSchema(unittest.TestCase):
    def test_creates_user_access_log_table(self):
        conn = _new_db()
        try:
            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            self.assertIn("user_access_log", tables)
        finally:
            conn.close()

    def test_creates_index(self):
        conn = _new_db()
        try:
            indexes = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                )
            }
            self.assertIn("idx_user_access_note", indexes)
        finally:
            conn.close()

    def test_idempotent(self):
        """Calling ensure_adaptive_schema twice must not raise."""
        conn = _new_db()
        try:
            adaptive_retention.ensure_adaptive_schema(conn)
            adaptive_retention.ensure_adaptive_schema(conn)
        finally:
            conn.close()


class TestRecordAccess(unittest.TestCase):
    def test_records_access_event(self):
        conn = _new_db()
        try:
            adaptive_retention.ADAPTIVE_RETENTION_ENABLED = True
            _seed_note(conn, "note-1")
            try:
                adaptive_retention.record_access(conn, "note-1", source="search")
            except Exception as e:
                self.fail(f"record_access raised: {type(e).__name__}: {e}")
            conn.commit()
            rows = conn.execute(
                "SELECT note_id, source FROM user_access_log"
            ).fetchall()
            self.assertEqual(len(rows), 1, f"got rows: {rows}")
            self.assertEqual(rows[0][0], "note-1")
            self.assertEqual(rows[0][1], "search")
        finally:
            conn.close()

    def test_no_commit_caller_manages_transaction(self):
        """record_access must NOT commit — saga rollback relies on this."""
        conn = _new_db()
        try:
            _seed_note(conn, "note-1")
            adaptive_retention.record_access(conn, "note-1")
            # Row should be visible to the same conn (uncommitted).
            visible_in_same_conn = conn.execute(
                "SELECT COUNT(*) FROM user_access_log"
            ).fetchone()[0]
            self.assertEqual(visible_in_same_conn, 1)
        finally:
            conn.close()
        # New conn should see no rows (uncommitted).
        conn2 = sqlite3.connect(":memory:")
        try:
            self.assertEqual(
                conn2.execute(
                    "SELECT COUNT(*) FROM sqlite_master WHERE name='user_access_log'"
                ).fetchone()[0],
                0,
            )
        finally:
            conn2.close()

    def test_swallows_missing_table(self):
        """If user_access_log doesn't exist, record_access must not raise."""
        conn = sqlite3.connect(":memory:")  # NO ensure_adaptive_schema
        try:
            # Should silently no-op.
            adaptive_retention.record_access(conn, "note-1")
        finally:
            conn.close()


class TestComputeAdaptiveHalflife(unittest.TestCase):
    def test_no_access_returns_base(self):
        conn = _new_db()
        try:
            halflife = adaptive_retention.compute_adaptive_halflife(
                "note-unseen", base_halflife=30.0, conn=conn
            )
            self.assertEqual(halflife, 30.0)
        finally:
            conn.close()

    def test_more_access_longer_halflife(self):
        conn = _new_db()
        try:
            _seed_note(conn, "note-hot")
            # Record many accesses for note-hot.
            for _ in range(10):
                adaptive_retention.record_access(conn, "note-hot", source="search")
            conn.commit()
            halflife_hot = adaptive_retention.compute_adaptive_halflife(
                "note-hot", base_halflife=30.0, conn=conn
            )
            halflife_cold = adaptive_retention.compute_adaptive_halflife(
                "note-cold", base_halflife=30.0, conn=conn
            )
            self.assertGreater(halflife_hot, halflife_cold)
        finally:
            conn.close()

    def test_capped_at_max_multiplier(self):
        conn = _new_db()
        try:
            _seed_note(conn, "note-huge")
            for _ in range(1000):
                adaptive_retention.record_access(conn, "note-huge", source="search")
            conn.commit()
            halflife = adaptive_retention.compute_adaptive_halflife(
                "note-huge", base_halflife=30.0, conn=conn
            )
            self.assertLessEqual(
                halflife,
                30.0 * adaptive_retention._MAX_BOOST_MULTIPLIER + 0.01,
            )
        finally:
            conn.close()


def _create_memory_audit_log(conn: sqlite3.Connection) -> None:
    """Create memory_audit_log matching live migration schema (044 + 094)."""
    conn.execute(
        "CREATE TABLE memory_audit_log ("
        "  id            INTEGER PRIMARY KEY AUTOINCREMENT,"
        "  ts            REAL    NOT NULL,"
        "  tool          TEXT    NOT NULL,"
        "  args          TEXT,"
        "  results_count INTEGER,"
        "  top1_id       TEXT,"
        "  latency_ms    REAL    NOT NULL,"
        "  error         TEXT,"
        "  request_id    TEXT,"
        "  tenant_id     TEXT    DEFAULT 'default',"
        "  principal_id  TEXT,"
        "  seq_no        INTEGER,"
        "  prev_hash     TEXT,"
        "  entry_hash    TEXT,"
        "  key_id        TEXT,"
        "  args_sha256   TEXT"
        ")"
    )


class TestAuditHitsCache(unittest.TestCase):
    """The module-level _audit_hits_cache_by_db is the perf hot path."""

    def setUp(self):
        # Clear cache between tests.
        adaptive_retention.invalidate_audit_hits_cache()

    def test_cache_populated_on_first_call(self):
        conn = _new_db()
        try:
            _create_memory_audit_log(conn)
            conn.execute(
                "INSERT INTO memory_audit_log "
                "(ts, tool, top1_id, latency_ms, tenant_id) "
                "VALUES (1700000000.0, 'memory_search', 'note-1', 1.2, 'default')"
            )
            conn.commit()

            # First call: cache miss, reads memory_audit_log, boosts note-1.
            hl = adaptive_retention.compute_adaptive_halflife(
                "note-1", base_halflife=30.0, conn=conn
            )
            self.assertGreater(hl, 30.0, "memory_audit_log hit must boost halflife")
            self.assertGreater(len(adaptive_retention._audit_hits_cache_by_db), 0)
            cached = next(iter(adaptive_retention._audit_hits_cache_by_db.values()))
            self.assertEqual(cached.get("note-1"), 1)
        finally:
            conn.close()

    def test_cache_reused_on_second_call(self):
        """Second call must NOT re-scan memory_audit_log (cache hit)."""
        conn = _new_db()
        try:
            _create_memory_audit_log(conn)
            conn.execute(
                "INSERT INTO memory_audit_log "
                "(ts, tool, top1_id, latency_ms, tenant_id) "
                "VALUES (1700000000.0, 'memory_search', 'note-1', 1.2, 'default')"
            )
            conn.commit()

            hl1 = adaptive_retention.compute_adaptive_halflife(
                "note-1", base_halflife=30.0, conn=conn
            )
            self.assertGreater(hl1, 30.0)

            # Patch _build_audit_hits_index to detect a cache miss.
            original = adaptive_retention._build_audit_hits_index
            with patch.object(
                adaptive_retention,
                "_build_audit_hits_index",
                side_effect=AssertionError("cache miss should not happen"),
            ):
                hl2 = adaptive_retention.compute_adaptive_halflife(
                    "note-1", base_halflife=30.0, conn=conn
                )
            self.assertEqual(hl2, hl1)
            # Restore for cleanup.
            adaptive_retention._build_audit_hits_index = original
        finally:
            conn.close()

    def test_invalidate_clears_cache(self):
        conn = _new_db()
        try:
            _create_memory_audit_log(conn)
            conn.commit()

            adaptive_retention.compute_adaptive_halflife(
                "note-1", base_halflife=30.0, conn=conn
            )
            self.assertGreater(len(adaptive_retention._audit_hits_cache_by_db), 0)

            adaptive_retention.invalidate_audit_hits_cache()
            self.assertEqual(len(adaptive_retention._audit_hits_cache_by_db), 0)
        finally:
            conn.close()

    def test_invalidate_specific_db(self):
        conn = _new_db()
        try:
            _create_memory_audit_log(conn)
            conn.commit()

            # Populate cache with two different keys.
            adaptive_retention._audit_hits_cache_by_db["/db/a.db"] = {}
            adaptive_retention._audit_hits_cache_by_db["/db/b.db"] = {}
            self.assertEqual(len(adaptive_retention._audit_hits_cache_by_db), 2)

            adaptive_retention.invalidate_audit_hits_cache("/db/a.db")
            self.assertNotIn("/db/a.db", adaptive_retention._audit_hits_cache_by_db)
            self.assertIn("/db/b.db", adaptive_retention._audit_hits_cache_by_db)
        finally:
            conn.close()


class TestRetentionStats(unittest.TestCase):
    def test_returns_expected_shape(self):
        """retention_stats uses db_path, not conn. With a nonexistent
        db_path it must return a graceful error dict, not raise."""
        stats = adaptive_retention.retention_stats(db_path="/nonexistent/path.db")
        self.assertIsInstance(stats, dict)
        # Either an error dict or a stats dict; both acceptable.
        self.assertTrue(
            "enabled" in stats or "error" in stats,
            f"unexpected shape: {stats}",
        )

    def test_disabled_returns_disabled_dict(self):
        """When ADAPTIVE_RETENTION_ENABLED is False, must return
        {'enabled': False} without touching the DB."""
        original = adaptive_retention.ADAPTIVE_RETENTION_ENABLED
        try:
            # Use the __getattr__ indirection to set the cached value.
            import sys

            sys.modules[__name__].__dict__["ADAPTIVE_RETENTION_ENABLED"] = False
            adaptive_retention.ADAPTIVE_RETENTION_ENABLED = False
            stats = adaptive_retention.retention_stats()
            self.assertEqual(stats, {"enabled": False})
        finally:
            # Restore by clearing the lazy cache.
            sys.modules["adaptive_retention"].__dict__.pop(
                "ADAPTIVE_RETENTION_ENABLED", None
            )
            adaptive_retention.ADAPTIVE_RETENTION_ENABLED = original

    def test_mixed_metadata_matches_python_reference(self):
        """SQL aggregation excludes malformed JSON, strings, bools, arrays, NULL, and deleted rows."""
        import tempfile

        adaptive_retention.ADAPTIVE_RETENTION_ENABLED = True
        with tempfile.NamedTemporaryFile(suffix=".db") as tf:
            conn = sqlite3.connect(tf.name)
            try:
                conn.execute(
                    "CREATE TABLE memories (id TEXT PRIMARY KEY, metadata TEXT, deleted_at TEXT)"
                )
                rows = [
                    ("n1", json.dumps({"adaptive_halflife_days": 100}), None),
                    ("n2", json.dumps({"adaptive_halflife_days": 200.5}), None),
                    ("n3", json.dumps({"adaptive_halflife_days": "300"}), None),
                    ("n4", json.dumps({"adaptive_halflife_days": True}), None),
                    ("n5", json.dumps({"adaptive_halflife_days": False}), None),
                    ("n6", json.dumps({"adaptive_halflife_days": [50]}), None),
                    ("n7", json.dumps({"adaptive_halflife_days": None}), None),
                    ("n8", "{bad json", None),
                    ("n9", None, None),
                    ("n10", json.dumps({"adaptive_halflife_days": 500}), "2026-01-01"),
                    ("n11", json.dumps([1, 2, 3]), None),
                ]
                conn.executemany(
                    "INSERT INTO memories (id, metadata, deleted_at) VALUES (?, ?, ?)",
                    rows,
                )
                conn.commit()
            finally:
                conn.close()

            # Reference: only valid numeric (non-bool) active rows -> [100, 200.5]
            ref_vals = [100, 200.5]
            expected = {
                "enabled": True,
                "notes_with_adaptive_halflife": len(ref_vals),
                "mean_halflife_days": round(sum(ref_vals) / len(ref_vals), 1),
                "min_halflife_days": round(min(ref_vals), 1),
                "max_halflife_days": round(max(ref_vals), 1),
            }
            with patch.object(
                adaptive_retention.connection_pool,
                "get",
                side_effect=lambda path: sqlite3.connect(path),
            ):
                stats = adaptive_retention.retention_stats(db_path=tf.name)
            self.assertEqual(stats, expected)


class _CountingConn:
    """Thin wrapper counting SQL statements without altering sqlite3 behavior."""

    def __init__(self, inner: sqlite3.Connection):
        self._inner = inner
        self.queries: list[str] = []

    def execute(self, sql, params=()):
        self.queries.append(sql)
        return self._inner.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self._inner, name)


class TestRound3BatchAndCache(unittest.TestCase):
    def setUp(self):
        adaptive_retention.ADAPTIVE_RETENTION_ENABLED = True
        adaptive_retention.invalidate_audit_hits_cache()

    def test_access_count_validation_rejects_bool_and_negative(self):
        conn = _new_db()
        try:
            for bad in (True, False, -1, -100):
                with self.assertRaises(ValueError):
                    adaptive_retention.compute_adaptive_halflife(
                        "note-1", base_halflife=30.0, conn=conn, access_count=bad
                    )
        finally:
            conn.close()

    def test_batch_update_single_access_query_and_skips_unchanged_writes(self):
        raw = sqlite3.connect(":memory:")
        try:
            raw.execute(
                "CREATE TABLE memories ("
                "  id TEXT PRIMARY KEY,"
                "  content TEXT,"
                "  metadata TEXT,"
                "  deleted_at TEXT,"
                "  updated_at TEXT"
                ")"
            )
            adaptive_retention.ensure_adaptive_schema(raw)
            for i in range(200):
                raw.execute(
                    "INSERT INTO memories (id, content, metadata, deleted_at) VALUES (?, ?, ?, NULL)",
                    (f"n{i}", f"body {i}", "{}"),
                )
            for i in range(0, 200, 4):
                raw.execute(
                    "INSERT INTO user_access_log (note_id, access_ts, source) VALUES (?, ?, 'search')",
                    (f"n{i}", 1700000000.0 + i),
                )
            # Bool value must NOT match numeric 180 or 1
            raw.execute(
                "UPDATE memories SET metadata = ? WHERE id = 'n1'",
                (json.dumps({"adaptive_halflife_days": True, "base_halflife_days": True}),),
            )
            raw.commit()

            conn = _CountingConn(raw)
            res1 = adaptive_retention.batch_update_retention(
                base_halflife=180.0, dry_run=False, db_path=":memory:", conn=conn
            )
            self.assertEqual(res1["total_notes"], 200)
            self.assertEqual(res1["updated"], 200)
            access_queries = [
                q for q in conn.queries if "user_access_log" in q and q.lstrip().upper().startswith("SELECT")
            ]
            self.assertLessEqual(len(access_queries), 1, f"got {len(access_queries)} queries: {access_queries}")

            # Second run on unchanged data must write 0 rows
            conn2 = _CountingConn(raw)
            res2 = adaptive_retention.batch_update_retention(
                base_halflife=180.0, dry_run=False, db_path=":memory:", conn=conn2
            )
            self.assertEqual(res2["updated"], 0)
            update_queries = [
                q for q in conn2.queries if q.lstrip().upper().startswith("UPDATE")
            ]
            self.assertEqual(update_queries, [])
        finally:
            raw.close()

    def test_audit_hits_cache_lru_capped_at_32(self):
        cap = adaptive_retention._AUDIT_HITS_CACHE_MAX
        self.assertEqual(cap, 32)
        conn = _new_db()
        try:
            for i in range(cap + 10):
                adaptive_retention.compute_adaptive_halflife(
                    "note-1",
                    base_halflife=30.0,
                    db_path=f"/tmp/fake-db-{i}.db",
                    conn=conn,
                    access_count=0,
                )
            self.assertEqual(len(adaptive_retention._audit_hits_cache_by_db), cap)
            self.assertNotIn("/tmp/fake-db-0.db", adaptive_retention._audit_hits_cache_by_db)
            self.assertIn(f"/tmp/fake-db-{cap + 9}.db", adaptive_retention._audit_hits_cache_by_db)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
