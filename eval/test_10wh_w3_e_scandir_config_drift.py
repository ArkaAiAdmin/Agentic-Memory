"""Tests for 10WH AM Wave-3 Lane E (W3-E):
1. Bulk os.scandir-based find_orphan_files parity & stat reduction.
2. Thread-safe cached build_drift_report invalidation & mutation safety.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

WORKTREE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(WORKTREE))
sys.path.insert(0, str(WORKTREE / "eval"))

from _fixtures import bootstrap_temp_db_clean
from infra import config_drift
from infra.memory_common import open_db
from memory_integrity import check_index_integrity, find_orphan_files


def _reference_find_orphan_files(
    db: sqlite3.Connection, memory_root: Path
) -> list[dict]:
    """Exact pre-W3-E per-row Path.exists() reference implementation."""
    rows = db.execute(
        """
        SELECT id, source_file, content, tags, created_at, updated_at,
               observed_at, pinned, importance
        FROM memories
        WHERE deleted_at IS NULL
          AND source_file IS NOT NULL
          AND source_file != ''
        """
    ).fetchall()
    out = []
    for (
        mid,
        source_file,
        content,
        tags_json,
        created_at,
        updated_at,
        observed_at,
        pinned,
        importance,
    ) in rows:
        md_path = memory_root / source_file
        if not md_path.exists():
            out.append(
                {
                    "memory_id": mid,
                    "source_file": source_file,
                    "content": content,
                    "tags_json": tags_json,
                    "created_at": created_at,
                    "updated_at": updated_at,
                    "observed_at": observed_at,
                    "pinned": bool(pinned),
                    "importance": importance,
                    "md_path": str(md_path),
                }
            )
    return out


class TestFindOrphanFilesScandir(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="w3e_orphan_"))
        self.root = self.tmp / "vault"
        self.outside = self.tmp / "outside"
        self.root.mkdir()
        self.outside.mkdir()
        self.db_path = self.root / "memory.db"
        bootstrap_temp_db_clean(self.db_path)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _insert(self, rows: list[tuple[str, str, int, int]]) -> None:
        with open_db(self.db_path) as db:
            db.executemany(
                "INSERT INTO memories (id, content, tags, source_file, pinned, importance, "
                "created_at, updated_at, observed_at) "
                "VALUES (?, ?, ?, ?, ?, ?, datetime('now'), datetime('now'), datetime('now'))",
                [
                    (mid, f"body-{mid}", '["t"]', sf, pinned, imp)
                    for mid, sf, pinned, imp in rows
                ],
            )
            db.commit()

    def test_parity_across_all_edge_cases(self) -> None:
        # Present regular files (top-level & nested)
        (self.root / "top.md").write_text("top")
        nested = self.root / "cat" / "sub"
        nested.mkdir(parents=True)
        (nested / "deep.md").write_text("deep")
        (nested / "foo..bar.md").write_text("dots")
        (self.root / "cat" / "a.md").write_text("a")

        # External files for symlinks, .., and absolute path tests
        ext_ok = self.outside / "ext_ok.md"
        ext_ok.write_text("ext ok")
        ext_missing = self.outside / "ext_missing.md"
        ext_dir = self.outside / "ext_dir"
        ext_dir.mkdir()
        (ext_dir / "linked_ok.md").write_text("linked")

        # Symlinks inside root
        os.symlink(ext_ok, self.root / "link_ok.md")
        os.symlink(self.outside / "does_not_exist.md", self.root / "link_broken.md")
        os.symlink(ext_dir, self.root / "link_dir")
        os.symlink(self.outside / "no_such_dir", self.root / "link_dir_broken")
        # Symlink loop back to root (must not hang or recurse infinitely!)
        os.symlink(self.root, self.root / "loop_dir")

        # Directory path as source_file (Path.exists() returns True)
        (self.root / "plain_dir").mkdir()

        cases = [
            ("01_present_top", "top.md", 1, 5),
            ("02_present_nested", "cat/sub/deep.md", 0, 3),
            ("03_missing_top", "missing.md", 0, 2),
            ("04_missing_nested", "cat/sub/missing.md", 1, 4),
            ("05_symlink_ok", "link_ok.md", 0, 3),
            ("06_symlink_broken", "link_broken.md", 1, 1),
            ("07_symlink_dir_entry", "link_dir", 0, 2),
            ("08_symlink_dir_child_ok", "link_dir/linked_ok.md", 0, 3),
            ("09_symlink_dir_child_missing", "link_dir/missing.md", 0, 2),
            ("10_symlink_dir_broken", "link_dir_broken", 0, 1),
            ("11_symlink_dir_broken_child", "link_dir_broken/a.md", 0, 1),
            ("12_symlink_loop_file", "loop_dir/top.md", 0, 1),
            ("13_symlink_loop_deep_missing", "loop_dir/loop_dir/nope.md", 0, 1),
            ("14_plain_dir", "plain_dir", 0, 1),
            ("15_rel_dot_slash", "./cat/a.md", 0, 2),
            ("16_rel_double_slash", "cat//a.md", 0, 2),
            ("17_rel_parent_ok", "cat/sub/../a.md", 0, 2),
            ("18_rel_parent_missing", "cat/nope/../a.md", 0, 2),
            ("19_rel_escape_ok", "../outside/ext_ok.md", 0, 2),
            ("20_rel_escape_missing", "../outside/nope.md", 0, 2),
            ("21_double_dot_filename", "cat/sub/foo..bar.md", 0, 2),
            ("22_trailing_slash_dir", "plain_dir/", 0, 2),
            ("23_trailing_slash_file", "top.md/", 0, 2),
            ("24_abs_ok", str(ext_ok), 0, 3),
            ("25_abs_missing", str(ext_missing), 1, 4),
            ("26_dot", ".", 0, 1),
            ("27_dot_end", "cat/.", 0, 1),
            ("28_file_as_dir_child", "top.md/child.md", 0, 1),
        ]
        self._insert(cases)

        with open_db(self.db_path) as db:
            expected = _reference_find_orphan_files(db, self.root)
            actual = find_orphan_files(db, self.root)

        self.assertEqual(actual, expected)
        actual_ids = [f["memory_id"] for f in actual]
        self.assertIn("03_missing_top", actual_ids)
        self.assertIn("06_symlink_broken", actual_ids)
        self.assertIn("09_symlink_dir_child_missing", actual_ids)
        self.assertIn("10_symlink_dir_broken", actual_ids)
        self.assertIn("18_rel_parent_missing", actual_ids)
        self.assertIn("20_rel_escape_missing", actual_ids)
        # Python Path("/x/top.md/") strips trailing slash, so Path.exists() is True
        self.assertIn("25_abs_missing", actual_ids)
        self.assertIn("28_file_as_dir_child", actual_ids)
        self.assertNotIn("01_present_top", actual_ids)
        self.assertNotIn("05_symlink_ok", actual_ids)
        self.assertNotIn("08_symlink_dir_child_ok", actual_ids)
        self.assertNotIn("12_symlink_loop_file", actual_ids)
        self.assertNotIn("15_rel_dot_slash", actual_ids)
        self.assertNotIn("16_rel_double_slash", actual_ids)
        self.assertNotIn("17_rel_parent_ok", actual_ids)
        self.assertNotIn("19_rel_escape_ok", actual_ids)
        self.assertNotIn("21_double_dot_filename", actual_ids)
        self.assertNotIn("23_trailing_slash_file", actual_ids)
        self.assertNotIn("24_abs_ok", actual_ids)

    def test_nonexistent_memory_root_falls_back(self) -> None:
        ext_ok = self.outside / "ext.md"
        ext_ok.write_text("hi")
        missing_root = self.tmp / "nonexistent_vault"
        self._insert([
            ("rel", "cat/a.md", 0, 1),
            ("abs_ok", str(ext_ok), 0, 1),
            ("abs_missing", str(self.outside / "nope.md"), 0, 1),
        ])
        with open_db(self.db_path) as db:
            expected = _reference_find_orphan_files(db, missing_root)
            actual = find_orphan_files(db, missing_root)
        self.assertEqual(actual, expected)

    def test_empty_memories_returns_empty_without_scandir(self) -> None:
        with open_db(self.db_path) as db:
            with mock.patch("memory_integrity.os.scandir") as mock_scan:
                result = find_orphan_files(db, self.root)
        self.assertEqual(result, [])
        mock_scan.assert_not_called()

    def test_scandir_avoids_per_row_path_exists(self) -> None:
        cat = self.root / "lessons"
        cat.mkdir()
        rows = []
        for i in range(500):
            (cat / f"n{i}.md").write_text(f"note {i}")
            rows.append((f"m{i}", f"lessons/n{i}.md", 0, 1))
        self._insert(rows)

        with open_db(self.db_path) as db:
            with mock.patch.object(Path, "exists", autospec=True) as mock_exists:
                orphans = find_orphan_files(db, self.root)
        self.assertEqual(orphans, [])
        self.assertEqual(mock_exists.call_count, 0)

    def test_check_index_integrity_reports_orphans(self) -> None:
        cat = self.root / "lessons"
        cat.mkdir()
        (cat / "present.md").write_text("ok")
        self._insert([
            ("ok1", "lessons/present.md", 0, 1),
            ("miss1", "lessons/missing.md", 0, 1),
        ])
        res = check_index_integrity(self.db_path)
        self.assertFalse(res["ok"])
        missing_ids = [
            f["id"] for f in res["findings"] if f["check"] == "missing_md_file"
        ]
        self.assertEqual(missing_ids, ["missing-md-miss1"])


class TestConfigDriftCache(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="w3e_drift_"))
        self.toml_path = self.tmp / "memory.toml"
        self._orig_toml_path = config_drift._TOML_PATH
        self._orig_env = {
            k: v for k, v in os.environ.items() if k.startswith("MEMORY_")
        }
        self._orig_tiers = dict(config_drift._FLAG_TIERS)
        for k in list(self._orig_env):
            os.environ.pop(k, None)
        config_drift._TOML_PATH = self.toml_path
        config_drift.clear_drift_report_cache()

    def tearDown(self) -> None:
        config_drift._TOML_PATH = self._orig_toml_path
        for k in list(os.environ):
            if k.startswith("MEMORY_"):
                os.environ.pop(k, None)
        os.environ.update(self._orig_env)
        config_drift._FLAG_TIERS.clear()
        config_drift._FLAG_TIERS.update(self._orig_tiers)
        config_drift.clear_drift_report_cache()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_warm_call_hits_cache_without_recomputing(self) -> None:
        with mock.patch.object(
            config_drift, "_decompose", wraps=config_drift._decompose
        ) as spy:
            r1 = config_drift.build_drift_report()
            first_calls = spy.call_count
            self.assertGreater(first_calls, 30)
            r2 = config_drift.build_drift_report()
            r3 = config_drift.build_drift_report()
            self.assertEqual(spy.call_count, first_calls)
        self.assertEqual(r1.to_dict(), r2.to_dict())
        self.assertEqual(r2.to_dict(), r3.to_dict())

    def test_env_mutation_invalidates_immediately(self) -> None:
        r1 = config_drift.build_drift_report()
        e1 = next(e for e in r1.entries if e.flag == "MEMORY_DB_POOL_SIZE")
        self.assertEqual(e1.sources.env_raw, None)

        os.environ["MEMORY_DB_POOL_SIZE"] = "77"
        r2 = config_drift.build_drift_report()
        e2 = next(e for e in r2.entries if e.flag == "MEMORY_DB_POOL_SIZE")
        self.assertEqual(e2.sources.env_raw, "77")
        self.assertEqual(e2.sources.effective, 77)

        os.environ["MEMORY_DB_POOL_SIZE"] = "88"
        r3 = config_drift.build_drift_report()
        e3 = next(e for e in r3.entries if e.flag == "MEMORY_DB_POOL_SIZE")
        self.assertEqual(e3.sources.effective, 88)

        os.environ.pop("MEMORY_DB_POOL_SIZE")
        r4 = config_drift.build_drift_report()
        e4 = next(e for e in r4.entries if e.flag == "MEMORY_DB_POOL_SIZE")
        self.assertIsNone(e4.sources.env_raw)

    def test_toml_create_modify_and_delete_invalidate(self) -> None:
        r0 = config_drift.build_drift_report()
        e0 = next(e for e in r0.entries if e.flag == "MEMORY_DB_POOL_SIZE")
        self.assertIsNone(e0.sources.toml_value)

        self.toml_path.write_text("[general]\ndb_pool_size = 33\n")
        r1 = config_drift.build_drift_report()
        e1 = next(e for e in r1.entries if e.flag == "MEMORY_DB_POOL_SIZE")
        self.assertEqual(e1.sources.toml_value, 33)

        # Same-size overwrite with distinct mtime
        time.sleep(0.01)
        self.toml_path.write_text("[general]\ndb_pool_size = 44\n")
        r2 = config_drift.build_drift_report()
        e2 = next(e for e in r2.entries if e.flag == "MEMORY_DB_POOL_SIZE")
        self.assertEqual(e2.sources.toml_value, 44)

        self.toml_path.unlink()
        r3 = config_drift.build_drift_report()
        e3 = next(e for e in r3.entries if e.flag == "MEMORY_DB_POOL_SIZE")
        self.assertIsNone(e3.sources.toml_value)

    def test_tier_mutation_invalidates(self) -> None:
        r1 = config_drift.build_drift_report()
        e1 = next(e for e in r1.entries if e.flag == "MEMORY_RERANKER_DISABLED")
        orig_sev = e1.severity

        config_drift.set_flag_tier(
            "MEMORY_RERANKER_DISABLED", config_drift.DriftSeverity.COMPLIANCE
        )
        r2 = config_drift.build_drift_report()
        e2 = next(e for e in r2.entries if e.flag == "MEMORY_RERANKER_DISABLED")
        self.assertEqual(e2.severity, "compliance")

        # Direct dict mutation also changes cache key immediately
        config_drift._FLAG_TIERS["MEMORY_RERANKER_DISABLED"] = (
            config_drift.DriftSeverity.INTEGRITY
        )
        r3 = config_drift.build_drift_report()
        e3 = next(e for e in r3.entries if e.flag == "MEMORY_RERANKER_DISABLED")
        self.assertEqual(e3.severity, "integrity")

        config_drift.reset_flag_tiers()
        r4 = config_drift.build_drift_report()
        e4 = next(e for e in r4.entries if e.flag == "MEMORY_RERANKER_DISABLED")
        self.assertEqual(e4.severity, orig_sev)

    def test_mutation_safety(self) -> None:
        os.environ["MEMORY_SAGA_ENABLED"] = "0"
        r1 = config_drift.build_drift_report()
        orig_total = r1.total_flags
        orig_count = dict(r1.drift_count_by_severity)
        orig_verdicts = list(
            next(e for e in r1.entries if e.flag == "MEMORY_SAGA_ENABLED").drift_verdicts
        )

        # Mutate returned report and its dict representation aggressively
        r1.drift_count_by_severity["integrity"] = 999
        next(
            e for e in r1.entries if e.flag == "MEMORY_SAGA_ENABLED"
        ).drift_verdicts.append("MUTATED")
        r1.entries.clear()
        d = config_drift.build_drift_report().to_dict()
        d["drift_count_by_severity"]["integrity"] = 777
        d["entries"][0]["drift_verdicts"].append("DICT_MUTATED")

        r2 = config_drift.build_drift_report()
        self.assertEqual(len(r2.entries), orig_total)
        self.assertEqual(r2.drift_count_by_severity, orig_count)
        saga_verdicts = next(
            e for e in r2.entries if e.flag == "MEMORY_SAGA_ENABLED"
        ).drift_verdicts
        self.assertEqual(saga_verdicts, orig_verdicts)

    def test_clear_cache_helper_and_realpath_cache(self) -> None:
        self.toml_path.write_text("[general]\ndb_pool_size = 12\n")
        with mock.patch("infra.config_drift.os.path.realpath", wraps=os.path.realpath) as rp:
            config_drift.build_drift_report()
            after_cold = rp.call_count
            self.assertGreaterEqual(after_cold, 1)
            config_drift.build_drift_report()
            self.assertEqual(rp.call_count, after_cold)
            config_drift.clear_drift_report_cache()
            config_drift.build_drift_report()
            self.assertGreater(rp.call_count, after_cold)

        config_drift.clear_drift_report_cache()
        with mock.patch("infra.config_drift.os.path.realpath", wraps=os.path.realpath) as rp:
            target = str(self.toml_path)
            a = config_drift._realpath_cached(target)
            b = config_drift._realpath_cached(target)
            self.assertEqual(a, b)
            self.assertEqual(rp.call_count, 1)
            config_drift.clear_drift_report_cache()
            config_drift._realpath_cached(target)
            self.assertEqual(rp.call_count, 2)

    def test_thread_safety(self) -> None:
        errors: list[BaseException] = []
        results: list[int] = []
        lock = threading.Lock()

        def worker() -> None:
            try:
                for _ in range(25):
                    r = config_drift.build_drift_report()
                    with lock:
                        results.append(r.total_flags)
            except BaseException as exc:  # pragma: no cover
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 200)
        self.assertEqual(len(set(results)), 1)


if __name__ == "__main__":
    unittest.main()
