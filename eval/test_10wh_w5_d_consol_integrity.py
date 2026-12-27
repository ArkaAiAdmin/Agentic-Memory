"""Tests for 10WH AM Wave-5 Lane D (W5-D):
1. consolidation.merge_suggestions batch metadata lookup (N+1 -> chunked IN query)
   and consolidation_stats single-scan collapse.
2. memory_integrity table-list memoization (tables=None backward-compatible param
   threaded through check_index_integrity so _get_table_names runs 1x instead of 6x).
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest import mock

WORKTREE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(WORKTREE))
sys.path.insert(0, str(WORKTREE / "eval"))

from _fixtures import bootstrap_temp_db_clean
import consolidation
import memory_integrity
from infra.memory_common import open_db

# Ensure import isolation inside this worktree
assert str(WORKTREE) in str(Path(consolidation.__file__).resolve()), consolidation.__file__
assert str(WORKTREE) in str(Path(memory_integrity.__file__).resolve()), memory_integrity.__file__


def _ref_merge_suggestions(
    conn: sqlite3.Connection, duplicate_threshold: float = 0.90, limit: int = 20
) -> list[dict[str, Any]]:
    """Exact pre-W5-D N+1 reference implementation of merge_suggestions."""
    dupes = consolidation.detect_duplicates(
        conn, threshold=duplicate_threshold, limit=limit
    )
    suggestions: list[dict[str, Any]] = []
    for d in dupes:
        row_a = conn.execute(
            "SELECT access_count, pinned, tier FROM memories WHERE id = ?",
            (d["id_a"],),
        ).fetchone()
        row_b = conn.execute(
            "SELECT access_count, pinned, tier FROM memories WHERE id = ?",
            (d["id_b"],),
        ).fetchone()
        if not row_a or not row_b:
            continue
        acc_a, pinned_a, _tier_a = row_a
        acc_b, pinned_b, _tier_b = row_b
        if pinned_a and not pinned_b:
            keep, merge = d["id_a"], d["id_b"]
        elif pinned_b and not pinned_a:
            keep, merge = d["id_b"], d["id_a"]
        elif (acc_a or 0) >= (acc_b or 0):
            keep, merge = d["id_a"], d["id_b"]
        else:
            keep, merge = d["id_b"], d["id_a"]
        suggestions.append(
            {
                "keep": keep,
                "merge": merge,
                "similarity": d["similarity"],
                "type": d["type"],
            }
        )
    return suggestions


def _make_consol_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute(
        """
        CREATE TABLE memories (
            id TEXT PRIMARY KEY,
            content TEXT,
            tags TEXT DEFAULT '[]',
            access_count INTEGER DEFAULT 0,
            pinned INTEGER DEFAULT 0,
            tier TEXT DEFAULT 'warm',
            deleted_at REAL
        )
        """
    )
    return conn


class TestConsolidationBatchAndStats(unittest.TestCase):
    def test_merge_suggestions_empty_single_query(self) -> None:
        conn = _make_consol_db()
        try:
            conn.executemany(
                "INSERT INTO memories (id, content) VALUES (?, ?)",
                [("m1", "alpha unique note"), ("m2", "beta completely distinct")],
            )
            queries: list[str] = []
            conn.set_trace_callback(queries.append)
            res = consolidation.merge_suggestions(conn, duplicate_threshold=0.90, limit=20)
            self.assertEqual(res, [])
            self.assertEqual(len(queries), 1)
        finally:
            conn.close()

    def test_merge_suggestions_parity_and_sql_count_25_pairs(self) -> None:
        conn = _make_consol_db()
        try:
            rows: list[tuple[Any, ...]] = []
            for i in range(25):
                # Cover pinned_a, pinned_b, both pinned, equal access, None access, asymmetric access
                mode = i % 6
                if mode == 0:
                    acc_a, pin_a, acc_b, pin_b = 1, 1, 99, 0
                elif mode == 1:
                    acc_a, pin_a, acc_b, pin_b = 99, 0, 1, 1
                elif mode == 2:
                    acc_a, pin_a, acc_b, pin_b = 3, 1, 7, 1
                elif mode == 3:
                    acc_a, pin_a, acc_b, pin_b = 5, 0, 5, 0
                elif mode == 4:
                    acc_a, pin_a, acc_b, pin_b = None, 0, None, 0
                else:
                    acc_a, pin_a, acc_b, pin_b = 2, 0, 8, 0
                body = f"shared consolidation corpus entry number {i:03d} with unique token_{i:03d}"
                rows.append((f"m{i:03d}_a", body, acc_a, pin_a, "warm", None))
                rows.append((f"m{i:03d}_b", body, acc_b, pin_b, "cold", None))
            conn.executemany(
                "INSERT INTO memories (id, content, access_count, pinned, tier, deleted_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                rows,
            )
            conn.commit()

            expected = _ref_merge_suggestions(conn, duplicate_threshold=0.90, limit=25)
            queries: list[str] = []
            conn.set_trace_callback(queries.append)
            actual = consolidation.merge_suggestions(
                conn, duplicate_threshold=0.90, limit=25
            )
            conn.set_trace_callback(None)

            self.assertEqual(len(actual), 25)
            self.assertEqual(actual, expected)
            self.assertLessEqual(len(queries), 2, f"unexpected queries: {queries}")
            for item in actual:
                self.assertEqual(set(item.keys()), {"keep", "merge", "similarity", "type"})
        finally:
            conn.close()

    def test_merge_suggestions_missing_id_skipped(self) -> None:
        conn = _make_consol_db()
        try:
            conn.executemany(
                "INSERT INTO memories (id, content, access_count, pinned) VALUES (?, ?, ?, ?)",
                [
                    ("m1", "same body", 1, 0),
                    ("m2", "same body", 5, 0),
                    ("m3", "other same body", 2, 0),
                    ("m4", "other same body", 4, 0),
                ],
            )
            conn.commit()

            # Simulate a duplicate entry pointing to a row absent on metadata lookup
            fake_dupes = [
                {"id_a": "m1", "id_b": "m2", "similarity": 1.0, "type": "exact"},
                {"id_a": "m3", "id_b": "missing_id", "similarity": 1.0, "type": "exact"},
                {"id_a": "missing_a", "id_b": "m4", "similarity": 1.0, "type": "exact"},
            ]
            with mock.patch.object(consolidation, "detect_duplicates", return_value=fake_dupes):
                expected = _ref_merge_suggestions(conn, duplicate_threshold=0.90, limit=10)
                actual = consolidation.merge_suggestions(conn, duplicate_threshold=0.90, limit=10)
            self.assertEqual(actual, expected)
            self.assertEqual(len(actual), 1)
            self.assertEqual(actual[0]["keep"], "m2")
        finally:
            conn.close()

    def test_merge_suggestions_chunks_over_500_ids(self) -> None:
        conn = _make_consol_db()
        try:
            # 260 exact duplicate pairs = 520 unique IDs (> 500 chunk size)
            rows = []
            for i in range(260):
                body = f"chunk test duplicate pair {i:04d} unique_marker_{i:04d}"
                rows.append((f"p{i:04d}_a", body, i % 7, 1 if i % 11 == 0 else 0, "warm", None))
                rows.append((f"p{i:04d}_b", body, (i + 3) % 7, 1 if i % 13 == 0 else 0, "cold", None))
            conn.executemany(
                "INSERT INTO memories (id, content, access_count, pinned, tier, deleted_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                rows,
            )
            conn.commit()

            expected = _ref_merge_suggestions(conn, duplicate_threshold=0.90, limit=260)
            queries: list[str] = []
            conn.set_trace_callback(queries.append)
            actual = consolidation.merge_suggestions(
                conn, duplicate_threshold=0.90, limit=260
            )
            conn.set_trace_callback(None)

            self.assertEqual(len(actual), 260)
            self.assertEqual(actual, expected)
            # 1 detect_duplicates query + 2 chunked IN queries (500 + 20)
            self.assertEqual(len(queries), 3, f"expected 3 queries, got {len(queries)}")
        finally:
            conn.close()

    def test_consolidation_stats_single_scan_parity(self) -> None:
        conn = _make_consol_db()
        try:
            conn.executemany(
                "INSERT INTO memories (id, content, tags, deleted_at) VALUES (?, ?, ?, ?)",
                [
                    ("m1", "Alpha Beta!", json.dumps(["a", "b"]), None),
                    ("m2", "alpha beta", json.dumps(["a", "b"]), None),
                    ("m3", "Unique note", None, None),
                    ("m4", "Bad tags", "not-json", None),
                    ("m5", "Deleted note", json.dumps(["z"]), 100.0),
                ],
            )
            conn.commit()

            queries: list[str] = []
            conn.set_trace_callback(queries.append)
            with mock.patch.dict(os.environ, {"MEMORY_CONSOLIDATION": "1"}):
                stats = consolidation.consolidation_stats(conn)
            conn.set_trace_callback(None)

            self.assertEqual(len(queries), 1, f"expected 1 scan query, got {queries}")
            self.assertEqual(
                stats,
                {
                    "enabled": True,
                    "total_notes": 4,
                    "exact_duplicate_groups": 1,
                    "exact_duplicate_count": 1,
                    "unique_tags": 2,
                },
            )
        finally:
            conn.close()


class TestMemoryIntegrityTableListMemo(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="w5d_integrity_"))
        self.root = self.tmp / "vault"
        self.root.mkdir()
        self.db_path = self.root / "memory.db"
        bootstrap_temp_db_clean(self.db_path)

        cat = self.root / "lessons"
        cat.mkdir()
        (cat / "live.md").write_text("live content")
        (cat / "fwd_orphan.md").write_text("forward orphan")

        with open_db(self.db_path) as db:
            db.execute(
                "INSERT INTO memories (id, content, tags, source_file, created_at, "
                "updated_at, observed_at, tenant_id) "
                "VALUES ('lessons/live', 'live content', '[]', 'lessons/live.md', "
                "datetime('now'), datetime('now'), datetime('now'), 'default')"
            )
            db.execute(
                "INSERT INTO memories (id, content, tags, source_file, created_at, "
                "updated_at, observed_at, tenant_id) "
                "VALUES ('lessons/missing_md', 'missing md', '[]', 'lessons/missing_md.md', "
                "datetime('now'), datetime('now'), datetime('now'), 'default')"
            )
            db.execute(
                "INSERT INTO kg_entities (id, name, entity_type, tenant_id) "
                "VALUES (1, 'orphan_ent', 'concept', 'default')"
            )
            db.execute(
                "INSERT INTO kg_entities (id, name, entity_type, tenant_id) "
                "VALUES (2, 'fact_ent', 'concept', 'default')"
            )
            db.execute(
                "INSERT INTO kg_facts (subject, predicate, object, source_memory, tenant_id) "
                "VALUES ('fact_ent', 'is', 'alive', 'lessons/live', 'default')"
            )
            db.commit()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_check_index_integrity_runs_get_table_names_once(self) -> None:
        orig_get_table_names = memory_integrity._get_table_names
        orig_open_db = memory_integrity.open_db
        orig_connect = sqlite3.connect
        table_list_queries: list[str] = []
        get_table_names_calls = 0

        def counting_get_table_names(db: Any) -> set[str]:
            nonlocal get_table_names_calls
            get_table_names_calls += 1
            return orig_get_table_names(db)

        def record_sql(sql: str) -> None:
            low = " ".join(sql.lower().split())
            if (
                "from sqlite_master" in low
                and "type in ('table', 'view')" in low
            ):
                table_list_queries.append(sql)

        class _TracingConn(sqlite3.Connection):
            pass

        def trace_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            kwargs.setdefault("factory", _TracingConn)
            cn = orig_connect(*args, **kwargs)
            cn.set_trace_callback(record_sql)
            return cn

        @contextmanager
        def traced_open_db(*args: Any, **kwargs: Any):
            with orig_open_db(*args, **kwargs) as db:
                raw = getattr(db, "_conn", db)
                raw.set_trace_callback(record_sql)
                yield db

        with (
            mock.patch.object(
                memory_integrity, "_get_table_names", counting_get_table_names
            ),
            mock.patch.object(memory_integrity, "open_db", traced_open_db),
            mock.patch.object(sqlite3, "connect", trace_connect),
        ):
            result = memory_integrity.check_index_integrity(self.db_path, deep=False)

        self.assertEqual(get_table_names_calls, 1)
        self.assertEqual(
            len(table_list_queries),
            1,
            f"expected exactly 1 sqlite_master table-list query, got {len(table_list_queries)}: {table_list_queries}",
        )
        finding_ids = {f["id"] for f in result["findings"]}
        self.assertIn("kg-orphan-entities", finding_ids)
        self.assertIn("missing-md-lessons/missing_md", finding_ids)
        self.assertIn("supersession-none", finding_ids)

    def test_backward_compat_tables_none_and_explicit_parity(self) -> None:
        with open_db(self.db_path, write=False) as db:
            tables = memory_integrity._get_table_names(db)

            self.assertEqual(
                memory_integrity.find_kg_orphans(db),
                memory_integrity.find_kg_orphans(db, tables=tables),
            )
            self.assertEqual(
                memory_integrity.find_orphan_files(db, self.root),
                memory_integrity.find_orphan_files(db, self.root, tables=tables),
            )
            self.assertEqual(
                memory_integrity.find_orphan_vec_keys(db),
                memory_integrity.find_orphan_vec_keys(db, tables=tables),
            )
            self.assertEqual(
                memory_integrity.find_forward_orphan_files(db, self.root),
                memory_integrity.find_forward_orphan_files(db, self.root, tables=tables),
            )

        self.assertEqual(
            memory_integrity._check_supersession_health(self.db_path),
            memory_integrity._check_supersession_health(self.db_path, tables=tables),
        )

    def test_find_orphan_vec_keys_standalone_calls_get_table_names_once(self) -> None:
        orig_get_table_names = memory_integrity._get_table_names
        calls = 0

        def counting(db: Any) -> set[str]:
            nonlocal calls
            calls += 1
            return orig_get_table_names(db)

        with (
            open_db(self.db_path, write=False) as db,
            mock.patch.object(memory_integrity, "_get_table_names", counting),
        ):
            res = memory_integrity.find_orphan_vec_keys(db)
        self.assertEqual(res, [])
        self.assertEqual(calls, 1)

    def test_empty_tables_short_circuits_without_opening_or_querying(self) -> None:
        raw_db = sqlite3.connect(":memory:")
        try:
            self.assertEqual(
                memory_integrity.find_orphan_files(raw_db, self.root, tables=set()),
                [],
            )
            self.assertEqual(
                memory_integrity.find_orphan_vec_keys(raw_db, tables=set()),
                [],
            )
            self.assertEqual(
                memory_integrity.find_forward_orphan_files(raw_db, self.root, tables=set()),
                [],
            )
            self.assertEqual(
                memory_integrity.find_kg_orphans(raw_db, tables=set()),
                {
                    "kg_edges": [],
                    "kg_entities": [],
                    "kg_facts_null_source": [],
                    "backlinks": [],
                },
            )
        finally:
            raw_db.close()

        with mock.patch.object(
            sqlite3, "connect", side_effect=AssertionError("must not open RO conn")
        ):
            self.assertEqual(
                memory_integrity._check_supersession_health(self.db_path, tables=set()),
                [],
            )

    def test_find_forward_orphan_files_preserves_scandir_fast_path(self) -> None:
        with (
            open_db(self.db_path, write=False) as db,
            mock.patch.object(
                Path, "rglob", side_effect=AssertionError("must not regress to rglob")
            ),
        ):
            orphans = memory_integrity.find_forward_orphan_files(
                db, self.root, tables={"memories"}
            )
        self.assertEqual(
            [o["note_id"] for o in orphans],
            ["lessons/fwd_orphan"],
        )


if __name__ == "__main__":
    unittest.main()
