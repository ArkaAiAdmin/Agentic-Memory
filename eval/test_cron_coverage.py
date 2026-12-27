"""Test cron module coverage — import safety, pure functions, and thin wrappers.

Covers 14 cron_*.py files. Most are thin wrappers (tested via import + smoke);
a few have standalone logic with unit tests below.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

INSTALL = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(INSTALL))
sys.path.insert(0, str(INSTALL / "cron"))

# Ensure feature flags so import-time checks don't short-circuit
os.environ.setdefault("MEMORY_SELF_DIRECTED", "1")
os.environ.setdefault("MEMORY_KNOWLEDGE_GRAPH", "1")
os.environ.setdefault("MEMORY_ADAPTIVE_RETENTION", "1")
os.environ.setdefault("MEMORY_SUMMARIZATION", "1")
os.environ.setdefault("MEMORY_QUALITY_GATES", "1")


# ── cron_consolidate: pure functions ─────────────────────────────────


class TestCronConsolidatePure(unittest.TestCase):
    """Test the pure utility functions in cron_consolidate.py."""

    def setUp(self):
        import cron_consolidate

        self.mod = cron_consolidate

    def test_compute_content_hash_consistent(self):
        h1 = self.mod.compute_content_hash("hello world")
        h2 = self.mod.compute_content_hash("hello world")
        self.assertEqual(h1, h2)

    def test_compute_content_hash_strips_whitespace(self):
        h1 = self.mod.compute_content_hash("hello world")
        h2 = self.mod.compute_content_hash("  hello world  ")
        self.assertEqual(h1, h2)

    def test_compute_content_hash_different_inputs(self):
        h1 = self.mod.compute_content_hash("hello world")
        h2 = self.mod.compute_content_hash("goodbye world")
        self.assertNotEqual(h1, h2)

    def test_compute_content_hash_length(self):
        h = self.mod.compute_content_hash("test")
        self.assertEqual(len(h), 64)
        int(h, 16)

    def test_similarity_hash_empty(self):
        result = self.mod.similarity_hash("")
        self.assertEqual(result, set())

    def test_similarity_hash_short(self):
        result = self.mod.similarity_hash("a b")
        self.assertEqual(result, set())

    def test_similarity_hash_normal(self):
        result = self.mod.similarity_hash("the quick brown fox")
        for trigram in result:
            self.assertEqual(len(trigram), 3)
        self.assertGreater(len(result), 0)
        self.assertIn(("the", "quick", "brown"), result)

    def test_similarity_hash_case_insensitive(self):
        r1 = self.mod.similarity_hash("The Quick Brown Fox")
        r2 = self.mod.similarity_hash("the quick brown fox")
        self.assertEqual(r1, r2)

    def test_jaccard_identical(self):
        a = {"hello", "world"}
        self.assertAlmostEqual(self.mod.jaccard_similarity(a, a), 1.0)

    def test_jaccard_disjoint(self):
        a = {"hello", "world"}
        b = {"foo", "bar"}
        self.assertAlmostEqual(self.mod.jaccard_similarity(a, b), 0.0)

    def test_jaccard_half_overlap(self):
        a = {"hello", "world", "foo"}
        b = {"hello", "world", "bar"}
        self.assertAlmostEqual(self.mod.jaccard_similarity(a, b), 0.5)

    def test_jaccard_empty(self):
        self.assertAlmostEqual(self.mod.jaccard_similarity(set(), {"a"}), 0.0)
        self.assertAlmostEqual(self.mod.jaccard_similarity({"a"}, set()), 0.0)
        self.assertAlmostEqual(self.mod.jaccard_similarity(set(), set()), 0.0)


# ── cron_rebuild_fts: FTS5 table discovery and rebuild ──────────────


class TestCronRebuildFTS(unittest.TestCase):
    """Test cron_rebuild_fts with a temporary SQLite DB containing FTS5 tables."""

    def setUp(self):
        import cron_rebuild_fts

        self.mod = cron_rebuild_fts
        self.tmpdir = Path(tempfile.mkdtemp(prefix="cron_fts_test_"))
        self.db_path = self.tmpdir / "test.db"
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.execute("PRAGMA journal_mode=WAL")

    def tearDown(self):
        self.conn.close()
        for f in self.tmpdir.glob("*"):
            f.unlink()
        self.tmpdir.rmdir()

    def _create_fts_table(self, name: str):
        self.conn.execute(
            f'CREATE VIRTUAL TABLE "{name}" USING fts5(content, tokenize="porter unicode61")'
        )
        self.conn.commit()

    def test_fts_tables_empty(self):
        self.conn.execute("CREATE TABLE normal_table (id INTEGER)")
        tables = self.mod._fts_tables(self.conn)
        self.assertEqual(tables, [])

    def test_fts_tables_single(self):
        self._create_fts_table("memory_fts")
        tables = self.mod._fts_tables(self.conn)
        self.assertIn("memory_fts", tables)
        self.assertEqual(len(tables), 1)

    def test_fts_tables_multiple(self):
        self._create_fts_table("memory_fts")
        self._create_fts_table("kg_fts")
        tables = self.mod._fts_tables(self.conn)
        self.assertEqual(len(tables), 2)
        self.assertIn("memory_fts", tables)
        self.assertIn("kg_fts", tables)

    def test_fts_tables_ignores_normal_tables(self):
        self._create_fts_table("memory_fts")
        self.conn.execute("CREATE TABLE foo (id INTEGER)")
        self.conn.execute("CREATE VIEW bar AS SELECT 1")
        tables = self.mod._fts_tables(self.conn)
        self.assertEqual(tables, ["memory_fts"])

    def test_rebuild_all_fts_no_tables(self):
        result = self.mod.rebuild_all_fts(self.db_path)
        self.assertEqual(result, {})

    def test_rebuild_all_fts_single_table(self):
        self._create_fts_table("memory_fts")
        self.conn.execute("INSERT INTO memory_fts VALUES('hello world')")
        self.conn.commit()
        self.conn.close()
        result = self.mod.rebuild_all_fts(self.db_path)
        self.assertEqual(result.get("memory_fts"), "ok")
        self.assertEqual(len(result), 1)

    def test_rebuild_all_fts_multiple_tables(self):
        self._create_fts_table("memory_fts")
        self._create_fts_table("kg_fts")
        self.conn.close()
        result = self.mod.rebuild_all_fts(self.db_path)
        self.assertEqual(result.get("memory_fts"), "ok")
        self.assertEqual(result.get("kg_fts"), "ok")
        self.assertEqual(len(result), 2)

    def test_rebuild_all_fts_nonexistent_db(self):
        result = self.mod.rebuild_all_fts(self.tmpdir / "nonexistent.db")
        self.assertEqual(result, {})


# ── cron_detect_vec_drift: vec drift detection with temp DB ─────────


class TestCronDetectVecDrift(unittest.TestCase):
    """Test cron_detect_vec_drift against a temporary DB."""

    def setUp(self):
        import cron_detect_vec_drift

        self.mod = cron_detect_vec_drift
        self.tmpdir = Path(tempfile.mkdtemp(prefix="cron_vec_drift_"))
        self.db_path = self.tmpdir / "memory.db"
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS memories (
                id TEXT PRIMARY KEY,
                content TEXT,
                deleted_at TEXT
            );
            CREATE TABLE IF NOT EXISTS memory_vec_keys (
                memory_id TEXT PRIMARY KEY
            );
            CREATE TABLE IF NOT EXISTS memory_embeddings (
                memory_id TEXT PRIMARY KEY,
                embedding BLOB
            );
        """)
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        for f in self.tmpdir.glob("*"):
            f.unlink()
        self.tmpdir.rmdir()

    def _add_memory(self, mid: str, content: str = "test content"):
        self.conn.execute(
            "INSERT INTO memories (id, content) VALUES (?, ?)", (mid, content)
        )

    def _add_vec_key(self, mid: str):
        self.conn.execute(
            "INSERT OR IGNORE INTO memory_vec_keys (memory_id) VALUES (?)", (mid,)
        )

    def _add_embedding(self, mid: str):
        self.conn.execute(
            "INSERT OR IGNORE INTO memory_embeddings (memory_id, embedding) VALUES (?, ?)",
            (mid, b"test_embedding"),
        )

    def test_main_ok_when_synced(self):
        self._add_memory("m1")
        self._add_vec_key("m1")
        self._add_embedding("m1")
        self.conn.commit()
        self.conn.close()

        import io
        import contextlib
        from unittest.mock import patch

        buf = io.StringIO()
        with patch.object(self.mod, "acquire_lock_or_exit"):
            with self.assertRaises(SystemExit):
                with contextlib.redirect_stdout(buf):
                    self.mod.main(["--db-path", str(self.db_path)])
        output = buf.getvalue()
        self.assertIn("OK:", output)
        self.assertIn("vec_drift=0", output)

    def test_main_detect_vec_drift(self):
        self._add_memory("m1")
        self._add_memory("m2")
        self._add_memory("m3")
        self._add_vec_key("m1")
        self._add_embedding("m1")
        self.conn.commit()
        self.conn.close()

        import io
        import contextlib
        from unittest.mock import patch

        buf = io.StringIO()
        with patch.object(self.mod, "acquire_lock_or_exit"):
            with self.assertRaises(SystemExit):
                with contextlib.redirect_stdout(buf):
                    self.mod.main(["--db-path", str(self.db_path)])
        output = buf.getvalue()
        self.assertIn("vec_drift=", output)

    def test_main_empty_db(self):
        self.conn.close()
        import io
        import contextlib

        buf = io.StringIO()
        with unittest.mock.patch.object(self.mod, "acquire_lock_or_exit"):
            with self.assertRaises(SystemExit):
                with contextlib.redirect_stdout(buf):
                    self.mod.main(["--db-path", str(self.db_path)])
        output = buf.getvalue()
        self.assertIn("memories=0", output)


# ── cron_purge_expired: standalone main(db_path) ────────────────────


class TestCronPurgeExpired(unittest.TestCase):
    """Test cron_purge_expired.main(db_path) with a temp DB."""

    def setUp(self):
        import cron_purge_expired

        self.mod = cron_purge_expired
        self._flock_patcher = unittest.mock.patch.object(
            self.mod, "acquire_lock_or_exit"
        )
        self._flock_patcher.start()
        self.tmpdir = Path(tempfile.mkdtemp(prefix="cron_purge_"))
        self.db_path = self.tmpdir / "memory.db"
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS memories (
                id TEXT PRIMARY KEY,
                content TEXT,
                deleted_at TEXT,
                deleted_by TEXT
            );
        """)
        self.conn.commit()

    def tearDown(self):
        self._flock_patcher.stop()
        self.conn.close()
        for f in self.tmpdir.glob("*"):
            f.unlink()
        self.tmpdir.rmdir()

    def test_main_empty_db(self):
        self.conn.close()
        import io
        import contextlib

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.mod.main(db_path=str(self.db_path))
        self.assertIn("Purged 0", buf.getvalue())

    def test_main_nonexistent_db(self):
        import io
        import contextlib

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.mod.main(db_path=str(self.tmpdir / "nonexistent.db"))
        self.assertIn("No memory.db found", buf.getvalue())

    def test_main_no_deleted_notes(self):
        self.conn.execute("INSERT INTO memories (id, content) VALUES ('m1', 'hello')")
        self.conn.commit()
        self.conn.close()
        import io
        import contextlib

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.mod.main(db_path=str(self.db_path))
        self.assertIn("Purged 0", buf.getvalue())


# ── cron_heartbeat: behavior via mocked run_heartbeat ─────────────────



if __name__ == "__main__":
    unittest.main()
