"""Unit tests for cron/cron_repair_unindexed.py (BS-005).

Uses unittest only so it can run standalone without invoking pytest.
"""

from __future__ import annotations

import sqlite3
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from cron import cron_repair_unindexed as mod


def _make_db(include_model_id: bool = True) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute(
        """
        CREATE TABLE memories (
            id TEXT PRIMARY KEY,
            content TEXT DEFAULT '',
            deleted_at TEXT,
            created_at TEXT NOT NULL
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
    model_col = ", model_id TEXT DEFAULT ''" if include_model_id else ""
    conn.execute(
        f"""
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
            key_count INTEGER NOT NULL
            {model_col}
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE task_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_type TEXT NOT NULL,
            payload TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'pending',
            priority INTEGER NOT NULL DEFAULT 0,
            attempts INTEGER NOT NULL DEFAULT 0,
            max_attempts INTEGER NOT NULL DEFAULT 3,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now')),
            completed_at TEXT,
            last_error TEXT,
            locked_by TEXT,
            locked_at TEXT,
            idempotency_key TEXT,
            depends_on TEXT,
            next_attempt_at TEXT
        )
        """
    )
    return conn


def _seed_old_memories(conn: sqlite3.Connection, count: int) -> list[str]:
    ids = [f"lessons/note-{i}" for i in range(count)]
    for idx, note_id in enumerate(ids, start=1):
        conn.execute(
            "INSERT INTO memories (id, content, created_at) "
            "VALUES (?, ?, datetime('now', '-2 hours'))",
            (note_id, f"body {idx}"),
        )
        conn.execute(
            "INSERT INTO memory_vec_keys (key, memory_id) VALUES (?, ?)",
            (idx, note_id),
        )
    conn.commit()
    return ids


def _insert_vec_idx(
    conn: sqlite3.Connection,
    *,
    n_vectors: int,
    dim: int,
    key_count: int | None = None,
    model_id: str | None = "BAAI/bge-base-en-v1.5",
    blob: bytes = b"idx-blob",
) -> None:
    kc = n_vectors if key_count is None else key_count
    if model_id is None:
        conn.execute(
            "INSERT INTO memory_vec_idx "
            "(id, n_vectors, dim, metric, quantization, connectivity, "
            "expansion_add, expansion_search, built_at, index_blob, key_count) "
            "VALUES (1, ?, ?, 'cos', 'f16', 16, 128, 64, 1.0, ?, ?)",
            (n_vectors, dim, blob, kc),
        )
    else:
        conn.execute(
            "INSERT INTO memory_vec_idx "
            "(id, n_vectors, dim, metric, quantization, connectivity, "
            "expansion_add, expansion_search, built_at, index_blob, key_count, model_id) "
            "VALUES (1, ?, ?, 'cos', 'f16', 16, 128, 64, 1.0, ?, ?, ?)",
            (n_vectors, dim, blob, kc, model_id),
        )
    conn.commit()


class TestFindUnindexedMemoriesVecHealth(unittest.TestCase):
    def test_dim_mismatch_flags_all_active_memories(self) -> None:
        conn = _make_db()
        ids = _seed_old_memories(conn, 4)
        _insert_vec_idx(conn, n_vectors=4, dim=128, model_id="BAAI/bge-base-en-v1.5")

        result = mod.find_unindexed_memories(
            conn,
            expected_model_id="BAAI/bge-base-en-v1.5",
            expected_dim=768,
        )
        self.assertEqual(sorted(result), sorted(ids))

        health = mod.inspect_vec_index_health(
            conn,
            expected_model_id="BAAI/bge-base-en-v1.5",
            expected_dim=768,
        )
        self.assertFalse(health["healthy"])
        self.assertTrue(any("dim_mismatch" in r for r in health["reasons"]))

    def test_model_id_mismatch_flags_all_active_memories(self) -> None:
        conn = _make_db()
        ids = _seed_old_memories(conn, 3)
        _insert_vec_idx(conn, n_vectors=3, dim=768, model_id="other/wrong-model")

        result = mod.find_unindexed_memories(
            conn,
            expected_model_id="BAAI/bge-base-en-v1.5",
            expected_dim=768,
        )
        self.assertEqual(sorted(result), sorted(ids))

    def test_empty_model_id_counts_as_mismatch(self) -> None:
        conn = _make_db()
        ids = _seed_old_memories(conn, 2)
        _insert_vec_idx(conn, n_vectors=2, dim=768, model_id="")

        result = mod.find_unindexed_memories(
            conn,
            expected_model_id="BAAI/bge-base-en-v1.5",
            expected_dim=768,
        )
        self.assertEqual(sorted(result), sorted(ids))

    def test_missing_model_id_column_counts_as_mismatch(self) -> None:
        conn = _make_db(include_model_id=False)
        ids = _seed_old_memories(conn, 2)
        _insert_vec_idx(conn, n_vectors=2, dim=768, model_id=None)

        result = mod.find_unindexed_memories(
            conn,
            expected_model_id="BAAI/bge-base-en-v1.5",
            expected_dim=768,
        )
        self.assertEqual(sorted(result), sorted(ids))

    def test_count_mismatch_flags_all_active_memories(self) -> None:
        conn = _make_db()
        ids = _seed_old_memories(conn, 5)
        _insert_vec_idx(conn, n_vectors=3, dim=768, key_count=3, model_id="BAAI/bge-base-en-v1.5")

        result = mod.find_unindexed_memories(
            conn,
            expected_model_id="BAAI/bge-base-en-v1.5",
            expected_dim=768,
        )
        self.assertEqual(sorted(result), sorted(ids))

    def test_key_count_mismatch_flags_all_active_memories(self) -> None:
        conn = _make_db()
        ids = _seed_old_memories(conn, 3)
        _insert_vec_idx(conn, n_vectors=3, dim=768, key_count=2, model_id="BAAI/bge-base-en-v1.5")

        result = mod.find_unindexed_memories(
            conn,
            expected_model_id="BAAI/bge-base-en-v1.5",
            expected_dim=768,
        )
        self.assertEqual(sorted(result), sorted(ids))

    def test_missing_vec_idx_row_flags_all_active_memories(self) -> None:
        conn = _make_db()
        ids = _seed_old_memories(conn, 3)

        result = mod.find_unindexed_memories(
            conn,
            expected_model_id="BAAI/bge-base-en-v1.5",
            expected_dim=768,
        )
        self.assertEqual(sorted(result), sorted(ids))

    def test_empty_blob_flags_all_active_memories(self) -> None:
        conn = _make_db()
        ids = _seed_old_memories(conn, 2)
        _insert_vec_idx(conn, n_vectors=2, dim=768, model_id="BAAI/bge-base-en-v1.5", blob=b"")

        result = mod.find_unindexed_memories(
            conn,
            expected_model_id="BAAI/bge-base-en-v1.5",
            expected_dim=768,
        )
        self.assertEqual(sorted(result), sorted(ids))

    def test_clean_match_returns_empty_list(self) -> None:
        conn = _make_db()
        _seed_old_memories(conn, 4)
        _insert_vec_idx(conn, n_vectors=4, dim=768, model_id="BAAI/bge-base-en-v1.5")

        result = mod.find_unindexed_memories(
            conn,
            expected_model_id="BAAI/bge-base-en-v1.5",
            expected_dim=768,
        )
        self.assertEqual(result, [])

    def test_clean_match_respects_one_hour_grace_period(self) -> None:
        conn = _make_db()
        _seed_old_memories(conn, 3)
        conn.execute(
            "INSERT INTO memories (id, content, created_at) "
            "VALUES ('lessons/fresh', 'just saved', datetime('now'))"
        )
        _insert_vec_idx(conn, n_vectors=3, dim=768, model_id="BAAI/bge-base-en-v1.5")

        result = mod.find_unindexed_memories(
            conn,
            expected_model_id="BAAI/bge-base-en-v1.5",
            expected_dim=768,
        )
        self.assertEqual(result, [])

    def test_populated_embeddings_with_corrupt_vec_idx_flags_all(self) -> None:
        conn = _make_db()
        ids = _seed_old_memories(conn, 2)
        for note_id in ids:
            conn.execute(
                "INSERT INTO memory_embeddings (memory_id, content_hash, embedding) "
                "VALUES (?, 'h', X'0102')",
                (note_id,),
            )
        _insert_vec_idx(conn, n_vectors=2, dim=128, model_id="BAAI/bge-base-en-v1.5")

        result = mod.find_unindexed_memories(
            conn,
            expected_model_id="BAAI/bge-base-en-v1.5",
            expected_dim=768,
        )
        self.assertEqual(sorted(result), sorted(ids))

    def test_repair_unindexed_reports_health_and_enqueues_on_dim_mismatch(self) -> None:
        conn = _make_db()
        _seed_old_memories(conn, 2)
        _insert_vec_idx(conn, n_vectors=2, dim=128, model_id="BAAI/bge-base-en-v1.5")

        summary = mod.repair_unindexed(
            conn,
            expected_model_id="BAAI/bge-base-en-v1.5",
            expected_dim=768,
        )
        self.assertEqual(summary["unindexed_found"], 2)
        self.assertEqual(summary["total_repaired"], 2)
        self.assertFalse(summary["vec_index_health"]["healthy"])
        self.assertTrue(
            any("dim_mismatch" in r for r in summary["vec_index_health"]["reasons"])
        )

    def test_missing_vec_keys_table_triggers_repair_instead_of_empty(self) -> None:
        conn = _make_db()
        conn.execute(
            "INSERT INTO memories (id, content, created_at) "
            "VALUES ('lessons/orphan-1', 'body', datetime('now', '-2 hours'))"
        )
        conn.execute("DROP TABLE memory_vec_keys")
        conn.commit()

        result = mod.find_unindexed_memories(conn)
        self.assertEqual(result, ["lessons/orphan-1"])

    def test_missing_embeddings_and_vec_keys_tables_trigger_repair(self) -> None:
        conn = _make_db()
        conn.execute(
            "INSERT INTO memories (id, content, created_at) "
            "VALUES ('lessons/orphan-2', 'body', datetime('now', '-2 hours'))"
        )
        conn.execute("DROP TABLE memory_embeddings")
        conn.execute("DROP TABLE memory_vec_keys")
        conn.commit()

        result = mod.find_unindexed_memories(conn)
        self.assertEqual(result, ["lessons/orphan-2"])

    def test_repair_unindexed_rejects_bool_and_non_int_max_batch(self) -> None:
        conn = _make_db()
        repair_fn = getattr(mod, "repair_unindexed")
        for bad in (True, False, "10", 1.5, None):
            with self.assertRaises(ValueError):
                repair_fn(conn, max_batch=bad)


if __name__ == "__main__":
    unittest.main()
