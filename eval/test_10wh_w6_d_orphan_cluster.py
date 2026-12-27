"""Tests for 10WH AM Wave-6 Lane D (W6-D):
1. memory_integrity.find_orphan_files: skip redundant Path.exists() for missing
   normal ASCII POSIX relative paths when recursive os.scandir succeeds cleanly,
   with strict fallback on nested scandir OSError, non-searchable/symlinked dirs,
   case-insensitive matches, non-ASCII paths, and unusual path syntax.
2. consolidation.cluster_related: bucketed inverted index over distinct frozensets
   preserving exact parity with the O(N^2) reference implementation.
"""

from __future__ import annotations

import json
import os
import random
import shutil
import sqlite3
import sys
import tempfile
import unicodedata
import unittest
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


def _ref_find_orphan_files(
    db: sqlite3.Connection, memory_root: Path
) -> list[dict[str, Any]]:
    """Exact reference per-row Path.exists() implementation."""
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
    out: list[dict[str, Any]] = []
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


def _ref_cluster_related(
    conn: sqlite3.Connection, tag_threshold: float = 0.3, limit: int = 50
) -> list[dict[str, Any]]:
    """Exact pre-W6-D O(N^2) reference implementation of cluster_related."""
    rows = conn.execute(
        "SELECT id, tags FROM memories WHERE deleted_at IS NULL AND tags IS NOT NULL"
    ).fetchall()
    if not rows:
        return []
    tag_sets: dict[Any, set[Any]] = {}
    for mid, tags_str in rows:
        try:
            if tags_str:
                tags = json.loads(tags_str) if isinstance(tags_str, str) else tags_str
                tag_sets[mid] = set(tags) if isinstance(tags, list) else set()
            else:
                tag_sets[mid] = set()
        except (json.JSONDecodeError, TypeError):
            tag_sets[mid] = set()

    clusters: list[dict[str, Any]] = []
    assigned: set[Any] = set()
    for mid, tags in sorted(tag_sets.items()):
        if mid in assigned or not tags:
            continue
        members = [mid]
        shared = set(tags)
        for other_mid, other_tags in tag_sets.items():
            if other_mid == mid or other_mid in assigned:
                continue
            overlap = len(tags & other_tags) / max(len(tags | other_tags), 1)
            if overlap >= tag_threshold:
                members.append(other_mid)
                shared &= other_tags
                assigned.add(other_mid)
        if len(members) > 1:
            assigned.update(members)
            clusters.append(
                {
                    "centroid": mid,
                    "members": members,
                    "shared_tags": list(shared),
                    "size": len(members),
                }
            )
    clusters.sort(key=lambda x: x["size"], reverse=True)
    return clusters[:limit]


def _normalize_clusters(clusters: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "centroid": c["centroid"],
            "members": c["members"],
            "shared_tags": frozenset(c["shared_tags"]),
            "size": c["size"],
        }
        for c in clusters
    ]


class TestFindOrphanFilesSkipRedundantExists(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="w6d_orphan_"))
        self.root = self.tmp / "vault"
        self.outside = self.tmp / "outside"
        self.root.mkdir()
        self.outside.mkdir()
        self.db_path = self.root / "memory.db"
        bootstrap_temp_db_clean(self.db_path)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _insert(self, rows: list[tuple[str, str]]) -> None:
        with open_db(self.db_path) as db:
            db.executemany(
                "INSERT INTO memories (id, content, tags, source_file, "
                "created_at, updated_at, observed_at) "
                "VALUES (?, 'body', '[]', ?, datetime('now'), datetime('now'), datetime('now'))",
                rows,
            )
            db.commit()

    def test_zero_exists_calls_for_missing_and_live_normal_paths(self) -> None:
        cat = self.root / "lessons"
        nested = cat / "sub"
        nested.mkdir(parents=True)
        rows: list[tuple[str, str]] = []
        for i in range(150):
            sf = f"lessons/live_{i:03d}.md"
            (self.root / sf).write_text("ok")
            rows.append((f"live_{i:03d}", sf))
        for i in range(150):
            sf = f"lessons/miss_{i:03d}.md"
            rows.append((f"miss_{i:03d}", sf))
        for i in range(50):
            sf = f"lessons/sub/deep_miss_{i:03d}.md"
            rows.append((f"deep_miss_{i:03d}", sf))
        self._insert(rows)

        with open_db(self.db_path) as db:
            expected = _ref_find_orphan_files(db, self.root)
            with mock.patch.object(
                Path, "exists", autospec=True, side_effect=AssertionError("must not call Path.exists")
            ) as mock_exists:
                actual = memory_integrity.find_orphan_files(db, self.root)

        self.assertEqual(mock_exists.call_count, 0)
        self.assertEqual(len(actual), 200)
        self.assertEqual(actual, expected)

    def test_fallback_scoped_to_symlink_dir_and_unusual_paths(self) -> None:
        cat = self.root / "lessons"
        cat.mkdir()
        ext_ok = self.outside / "ext_ok.md"
        ext_ok.write_text("ext")
        ext_dir = self.outside / "ext_dir"
        ext_dir.mkdir()
        (ext_dir / "linked.md").write_text("linked")
        os.symlink(ext_dir, self.root / "link_dir")
        os.symlink(self.outside / "nope.md", self.root / "link_broken.md")
        os.symlink(ext_ok, self.root / "link_ok.md")
        os.symlink(self.root, self.root / "loop_dir")
        (cat / "live.md").write_text("live")
        nfd = unicodedata.normalize("NFD", "caf\u00e9.md")
        nfc = unicodedata.normalize("NFC", "caf\u00e9.md")
        (self.root / nfd).write_text("cafe")
        (self.root / "MixedDir").mkdir()
        (self.root / "MixedDir" / "Cap.md").write_text("cap")

        rows = [
            ("live", "lessons/live.md"),
            ("miss_normal_1", "lessons/missing1.md"),
            ("miss_normal_2", "lessons/missing2.md"),
            ("link_broken", "link_broken.md"),
            ("link_ok", "link_ok.md"),
            ("link_dir_ok", "link_dir/linked.md"),
            ("link_dir_miss", "link_dir/missing.md"),
            ("loop_ok", "loop_dir/lessons/live.md"),
            ("loop_miss", "loop_dir/nope.md"),
            ("abs_ok", str(ext_ok)),
            ("abs_miss", str(self.outside / "absent.md")),
            ("dot_slash", "./lessons/live.md"),
            ("double_slash", "lessons//live.md"),
            ("parent_dotdot", "lessons/../link_ok.md"),
            ("win_sep", "lessons\\live.md"),
            ("trailing_slash", "lessons/live.md/"),
            ("nfc_path", nfc),
            ("case_mismatch", "mixeddir/cap.md"),
            ("dot_self", "."),
            ("dot_end", "lessons/."),
            ("drive_colon", "C:foo.md"),
        ]
        self._insert(rows)

        orig_exists = Path.exists
        exists_calls: list[str] = []

        def _spy_exists(self_p: Path, *args: Any, **kwargs: Any) -> bool:
            exists_calls.append(str(self_p))
            return orig_exists(self_p, *args, **kwargs)

        with open_db(self.db_path) as db:
            expected = _ref_find_orphan_files(db, self.root)
            with mock.patch.object(Path, "exists", _spy_exists):
                actual = memory_integrity.find_orphan_files(db, self.root)

        self.assertEqual(actual, expected)
        # Normal missing files and broken symlinks must skip Path.exists().
        self.assertFalse(any(p.endswith("lessons/missing1.md") for p in exists_calls))
        self.assertFalse(any(p.endswith("lessons/missing2.md") for p in exists_calls))
        self.assertFalse(any(p.endswith("link_broken.md") for p in exists_calls))
        # Symlink dir children MUST still fall back to Path.exists().
        self.assertTrue(any(p.endswith("link_dir/linked.md") for p in exists_calls))

    def test_nested_scandir_oserror_sets_scan_ok_false_and_falls_back(self) -> None:
        secret = self.root / "secret"
        secret.mkdir()
        (secret / "exists_inside.md").write_text("do not flag me")
        (self.root / "lessons").mkdir()
        self._insert(
            [
                ("secret_live", "secret/exists_inside.md"),
                ("secret_miss", "secret/missing_inside.md"),
                ("lessons_miss", "lessons/missing.md"),
            ]
        )

        orig_scandir = os.scandir

        def _fail_nested_scandir(path: os.PathLike[str] | str = "."):
            if os.fspath(path) == os.fspath(secret):
                raise PermissionError("simulated unreadable subdir")
            return orig_scandir(path)

        with mock.patch("memory_integrity.os.scandir", _fail_nested_scandir):
            scan_ok, existing, fallback_dirs = memory_integrity._scan_existing_rel_paths_detail(
                self.root, strict_errors=True
            )
            self.assertFalse(scan_ok)
            self.assertEqual(existing, set())
            self.assertEqual(fallback_dirs, set())

            with open_db(self.db_path) as db:
                expected = _ref_find_orphan_files(db, self.root)
                actual = memory_integrity.find_orphan_files(db, self.root)

        self.assertEqual(actual, expected)
        actual_ids = {f["memory_id"] for f in actual}
        self.assertNotIn("secret_live", actual_ids)
        self.assertIn("secret_miss", actual_ids)
        self.assertIn("lessons_miss", actual_ids)

    @unittest.skipIf(os.geteuid() == 0, "root ignores chmod 0o111")
    def test_execute_only_subdir_real_chmod_falls_back(self) -> None:
        exec_only = self.root / "exec_only"
        exec_only.mkdir()
        (exec_only / "real.md").write_text("hidden from scandir, reachable by stat")
        self._insert(
            [
                ("exec_live", "exec_only/real.md"),
                ("exec_miss", "exec_only/absent.md"),
            ]
        )
        os.chmod(exec_only, 0o111)
        try:
            with open_db(self.db_path) as db:
                expected = _ref_find_orphan_files(db, self.root)
                actual = memory_integrity.find_orphan_files(db, self.root)
            self.assertEqual(actual, expected)
            actual_ids = {f["memory_id"] for f in actual}
            self.assertNotIn("exec_live", actual_ids)
            self.assertIn("exec_miss", actual_ids)
        finally:
            os.chmod(exec_only, 0o755)

    def test_md_path_format_parity_for_root_variants(self) -> None:
        self._insert([("m1", "lessons/missing.md"), ("m2", "top.md")])
        orig_cwd = os.getcwd()
        try:
            os.chdir(self.root)
            with open_db(self.db_path) as db:
                for variant in (self.root, Path("."), Path("sub_rel"), Path("/")):
                    with self.subTest(variant=str(variant)):
                        if variant == Path("/"):
                            # Avoid scanning real filesystem root; force fake empty scan.
                            with mock.patch.object(
                                memory_integrity,
                                "_scan_existing_rel_paths_detail",
                                return_value=(True, set(), set()),
                            ):
                                expected = _ref_find_orphan_files(db, variant)
                                actual = memory_integrity.find_orphan_files(db, variant)
                        else:
                            expected = _ref_find_orphan_files(db, variant)
                            actual = memory_integrity.find_orphan_files(db, variant)
                        self.assertEqual(actual, expected)
        finally:
            os.chdir(orig_cwd)

    def test_md_path_normalizes_posix_sep_on_non_posix_os(self) -> None:
        self._insert([("m1", "lessons/missing.md"), ("m2", "top.md")])

        class _FakeRoot:
            def __init__(self, raw: str) -> None:
                self._raw = raw

            def __fspath__(self) -> str:
                return self._raw

        with open_db(self.db_path) as db:
            with (
                mock.patch.object(
                    memory_integrity,
                    "_scan_existing_rel_paths_detail",
                    return_value=(True, set(), set()),
                ),
                mock.patch.object(memory_integrity.os, "sep", "\\"),
            ):
                for root_raw, expected_sub, expected_top in (
                    (r"C:\vault", r"C:\vault\lessons\missing.md", r"C:\vault\top.md"),
                    ("C:\\", "C:\\lessons\\missing.md", "C:\\top.md"),
                    ("C:\\vault\\", "C:\\vault\\lessons\\missing.md", "C:\\vault\\top.md"),
                    ("", r"lessons\missing.md", "top.md"),
                ):
                    with self.subTest(root_raw=root_raw):
                        fake_root: Any = _FakeRoot(root_raw)
                        rows = memory_integrity.find_orphan_files(db, fake_root)
                        by_id = {r["memory_id"]: r["md_path"] for r in rows}
                        self.assertEqual(by_id["m1"], expected_sub)
                        self.assertEqual(by_id["m2"], expected_top)


class TestClusterRelatedBucketedIndex(unittest.TestCase):
    def _make_conn(self, *, pk: bool = True) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        id_col = "id TEXT PRIMARY KEY" if pk else "id TEXT"
        conn.execute(f"CREATE TABLE memories ({id_col}, tags TEXT, deleted_at REAL)")
        return conn

    def test_empty_and_malformed_tags(self) -> None:
        conn = self._make_conn()
        try:
            self.assertEqual(consolidation.cluster_related(conn), [])
            conn.executemany(
                "INSERT INTO memories (id, tags, deleted_at) VALUES (?, ?, ?)",
                [
                    ("m1", None, None),
                    ("m2", "", None),
                    ("m3", "[]", None),
                    ("m4", "not-json", None),
                    ("m5", '{"a": 1}', None),
                    ("m6", '[{"nested": 1}]', None),
                    ("m7", '["a", "b"]', 1.0),  # deleted
                ],
            )
            conn.commit()
            self.assertEqual(
                _normalize_clusters(consolidation.cluster_related(conn)),
                _normalize_clusters(_ref_cluster_related(conn)),
            )
            self.assertEqual(consolidation.cluster_related(conn), [])
        finally:
            conn.close()

    def test_threshold_and_limit_boundaries(self) -> None:
        conn = self._make_conn()
        try:
            rows = [
                ("z1", json.dumps(["a", "b"])),
                ("a1", json.dumps(["a", "b"])),
                ("m1", json.dumps(["a", "b", "c"])),
                ("b1", json.dumps(["a", "b", "c", "d"])),
                ("c1", json.dumps(["a", "x", "y"])),
                ("d1", json.dumps(["x", "y", "z"])),
                ("e1", json.dumps(["solo"])),
                ("f1", json.dumps([])),
                ("g1", json.dumps(["p", "q"])),
                ("h1", json.dumps(["p", "q"])),
            ]
            conn.executemany(
                "INSERT INTO memories (id, tags, deleted_at) VALUES (?, ?, NULL)",
                rows,
            )
            conn.commit()
            for thresh in (-0.1, 0.0, 1e-6, 0.25, 1 / 3, 0.5, 2 / 3, 0.75, 1.0, 1.01):
                for lim in (0, 1, 2, 50):
                    with self.subTest(threshold=thresh, limit=lim):
                        actual = consolidation.cluster_related(
                            conn, tag_threshold=thresh, limit=lim
                        )
                        expected = _ref_cluster_related(
                            conn, tag_threshold=thresh, limit=lim
                        )
                        self.assertEqual(
                            _normalize_clusters(actual),
                            _normalize_clusters(expected),
                        )
        finally:
            conn.close()

    def test_diverse_random_distributions_exact_parity(self) -> None:
        rng = random.Random(20261227)
        vocab = [f"t{i}" for i in range(45)]
        for dist_idx, (n_notes, n_tags_max, hot_pool) in enumerate(
            [
                (120, 4, 8),
                (200, 6, 20),
                (250, 3, 45),
                (180, 5, 12),
            ]
        ):
            conn = self._make_conn()
            try:
                rows = []
                for i in range(n_notes):
                    k = rng.randint(0, n_tags_max)
                    if k == 0:
                        tags: list[str] = []
                    elif rng.random() < 0.6:
                        tags = rng.sample(vocab[:hot_pool], min(k, hot_pool))
                    else:
                        tags = rng.sample(vocab, k)
                    # Deliberately mix ID order vs insertion order
                    mid = f"n_{rng.randint(0, 9999):04d}_{i:03d}"
                    rows.append((mid, json.dumps(tags), None))
                conn.executemany(
                    "INSERT INTO memories (id, tags, deleted_at) VALUES (?, ?, ?)",
                    rows,
                )
                conn.commit()
                for thresh in (0.15, 0.3, 0.5, 0.75, 1.0):
                    with self.subTest(dist=dist_idx, threshold=thresh):
                        actual = consolidation.cluster_related(
                            conn, tag_threshold=thresh, limit=50
                        )
                        expected = _ref_cluster_related(
                            conn, tag_threshold=thresh, limit=50
                        )
                        self.assertEqual(
                            _normalize_clusters(actual),
                            _normalize_clusters(expected),
                        )
            finally:
                conn.close()

    def test_duplicate_ids_without_pk_preserves_last_tags_first_pos(self) -> None:
        conn = self._make_conn(pk=False)
        try:
            conn.executemany(
                "INSERT INTO memories (id, tags, deleted_at) VALUES (?, ?, NULL)",
                [
                    ("dup", json.dumps(["old"])),
                    ("b", json.dumps(["x", "y"])),
                    ("dup", json.dumps(["x", "y"])),
                    ("a", json.dumps(["x", "y"])),
                ],
            )
            conn.commit()
            self.assertEqual(
                _normalize_clusters(consolidation.cluster_related(conn, tag_threshold=0.5)),
                _normalize_clusters(_ref_cluster_related(conn, tag_threshold=0.5)),
            )
        finally:
            conn.close()

    def test_nan_threshold_returns_empty_list(self) -> None:
        conn = self._make_conn()
        try:
            conn.executemany(
                "INSERT INTO memories (id, tags, deleted_at) VALUES (?, ?, NULL)",
                [
                    ("m1", json.dumps(["a", "b"])),
                    ("m2", json.dumps(["a", "b"])),
                    ("m3", json.dumps(["a", "b", "c"])),
                ],
            )
            conn.commit()
            self.assertEqual(
                consolidation.cluster_related(conn, tag_threshold=float("nan")),
                [],
            )
            self.assertEqual(
                _ref_cluster_related(conn, tag_threshold=float("nan")),
                [],
            )
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
