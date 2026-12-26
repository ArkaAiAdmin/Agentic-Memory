"""Tests for 10WH AM Wave-4 Lane E (W4-E):
1. os.scandir-based find_forward_orphan_files reusing _scan_existing_rel_paths
   with string-level filtering and Path allocation only for actual orphans.
2. search/enrichment.py post-rank cache polish:
   - disk-signature cached _load_jaccard_map_cached & _load_temporal_priors_ro
   - single disk_change_signature call per _apply_post_rank_metadata
   - hoisted get_config() & query word tokenization
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

WORKTREE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(WORKTREE))
sys.path.insert(0, str(WORKTREE / "eval"))

from _fixtures import bootstrap_temp_db_clean
import adaptive_retention
import infra._lazy_imports as li
from infra._lazy_imports import connection_pool
from infra.db_cache_guard import disk_change_signature
from infra.memory_common import open_db
from memory_integrity import find_forward_orphan_files, find_orphan_files
from search import enrichment


def _reference_find_forward_orphan_files(
    db: sqlite3.Connection, memory_root: Path
) -> list[dict]:
    """Exact pre-W4-E rglob('*.md') reference implementation."""
    rows = db.execute("SELECT id FROM memories WHERE deleted_at IS NULL").fetchall()
    live_ids = {r[0] for r in rows}
    if not memory_root.exists():
        return []
    findings = []
    for md_path in memory_root.rglob("*.md"):
        rel = md_path.relative_to(memory_root).as_posix()
        name = md_path.name
        if name == "MEMORY.md" or ".conflict" in name or md_path.suffix == ".lock":
            continue
        parts = rel.split("/")
        if len(parts) != 2:
            continue
        note_id = f"{parts[0]}/{md_path.stem}"
        if note_id not in live_ids:
            findings.append({"note_id": note_id, "md_path": str(md_path)})
    return findings


def _sorted_orphans(items: list[dict]) -> list[tuple[str, str]]:
    return sorted((d["note_id"], d["md_path"]) for d in items)


class TestFindForwardOrphanFilesScandir(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="w4e_fwd_orphan_"))
        self.root = self.tmp / "vault"
        self.outside = self.tmp / "outside"
        self.root.mkdir()
        self.outside.mkdir()
        self.db_path = self.root / "memory.db"
        bootstrap_temp_db_clean(self.db_path)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _insert(self, rows: list[tuple[str, str, str | None]]) -> None:
        with open_db(self.db_path) as db:
            db.executemany(
                "INSERT INTO memories (id, content, tags, source_file, created_at, "
                "updated_at, observed_at, deleted_at) "
                "VALUES (?, ?, '[]', ?, datetime('now'), datetime('now'), datetime('now'), ?)",
                [(mid, f"body-{mid}", sf, deleted_at) for mid, sf, deleted_at in rows],
            )
            db.commit()

    def test_exact_parity_across_all_edge_cases(self) -> None:
        cat = self.root / "lessons"
        cat.mkdir()
        nested = cat / "sub"
        nested.mkdir()
        hidden = self.root / ".hidden"
        hidden.mkdir()

        # Live note and forward orphan
        (cat / "live_note.md").write_text("live")
        (cat / "orphan_note.md").write_text("orphan")
        (cat / "soft_deleted.md").write_text("deleted in db")
        (cat / "a.b.md").write_text("dots in name")
        (cat / ".md").write_text("dot md")
        (cat / "..md").write_text("double dot md")
        (cat / "upper.MD").write_text("upper ext")

        # Excluded sidecars and index files
        (self.root / "MEMORY.md").write_text("root index")
        (self.root / "top_orphan.md").write_text("top level")
        (cat / "MEMORY.md").write_text("cat index")
        (cat / "note.conflict-123.md").write_text("conflict md")
        (cat / "note.conflict.md").write_text("conflict plain")
        (cat / "note.lock").write_text("lock file")
        (cat / "note.md.lock").write_text("md lock")
        (cat / "note.txt").write_text("non md")

        # Nested depth 3+ and hidden dir
        (nested / "deep_orphan.md").write_text("deep")
        (hidden / "hidden_orphan.md").write_text("hidden")

        # Directory whose name ends with .md (parity with rglob("*.md"))
        (cat / "dir_named.md").mkdir()

        # Symlinks (valid file, broken file, symlinked dir, loop back to root)
        ext_ok = self.outside / "ext_ok.md"
        ext_ok.write_text("external ok")
        ext_dir = self.outside / "ext_dir"
        ext_dir.mkdir()
        (ext_dir / "linked_inside.md").write_text("inside linked dir")
        os.symlink(ext_ok, cat / "link_ok.md")
        os.symlink(self.outside / "missing.md", cat / "link_broken.md")
        os.symlink(ext_dir, self.root / "linked_dir")
        os.symlink(self.root, self.root / "loop_dir")
        os.symlink(ext_ok, cat / "link_live.md")

        self._insert(
            [
                ("lessons/live_note", "lessons/live_note.md", None),
                ("lessons/soft_deleted", "lessons/soft_deleted.md", "2026-01-01T00:00:00"),
                ("lessons/link_live", "lessons/link_live.md", None),
                # Backward orphan with broken symlink (for W3-E regression check below)
                ("lessons/link_broken_bw", "lessons/link_broken.md", None),
            ]
        )

        with open_db(self.db_path) as db:
            expected = _reference_find_forward_orphan_files(db, self.root)
            actual = find_forward_orphan_files(db, self.root)
            # W3-E regression guard: find_orphan_files still treats broken symlinks as missing.
            bw_orphans = find_orphan_files(db, self.root)

        self.assertEqual(_sorted_orphans(actual), _sorted_orphans(expected))
        actual_ids = {d["note_id"] for d in actual}
        self.assertIn("lessons/orphan_note", actual_ids)
        self.assertIn("lessons/soft_deleted", actual_ids)
        self.assertIn("lessons/link_ok", actual_ids)
        self.assertIn("lessons/link_broken", actual_ids)
        self.assertIn("lessons/.md", actual_ids)
        self.assertIn("lessons/.", actual_ids)
        self.assertIn("lessons/a.b", actual_ids)
        self.assertIn(".hidden/hidden_orphan", actual_ids)
        self.assertNotIn("lessons/live_note", actual_ids)
        self.assertNotIn("lessons/link_live", actual_ids)
        self.assertNotIn("lessons/MEMORY", actual_ids)
        self.assertNotIn("lessons/note.conflict-123", actual_ids)
        self.assertNotIn("lessons/upper", actual_ids)
        self.assertNotIn("lessons/sub/deep_orphan", actual_ids)
        self.assertNotIn("top_orphan", actual_ids)
        self.assertNotIn("linked_dir/linked_inside", actual_ids)

        bw_ids = {d["memory_id"] for d in bw_orphans}
        self.assertIn("lessons/link_broken_bw", bw_ids)

    def test_allocates_path_only_for_actual_orphans_and_skips_rglob(self) -> None:
        cat = self.root / "concepts"
        cat.mkdir()
        rows = []
        for i in range(200):
            (cat / f"n{i:03d}.md").write_text(f"note {i}")
            if i < 197:
                rows.append((f"concepts/n{i:03d}", f"concepts/n{i:03d}.md", None))
        # Extra excluded files that must not allocate Path objects
        (cat / "MEMORY.md").write_text("idx")
        (cat / "x.conflict-1.md").write_text("c")
        self._insert(rows)

        orig_truediv = Path.__truediv__
        truediv_calls: list[str] = []

        def _counting_truediv(self_p: Path, key: object) -> Path:
            truediv_calls.append(str(key))
            return orig_truediv(self_p, key)

        with open_db(self.db_path) as db:
            with (
                mock.patch.object(Path, "rglob", side_effect=AssertionError("must not call rglob")),
                mock.patch.object(Path, "__truediv__", _counting_truediv),
            ):
                orphans = find_forward_orphan_files(db, self.root)

        self.assertEqual(
            sorted(o["note_id"] for o in orphans),
            ["concepts/n197", "concepts/n198", "concepts/n199"],
        )
        self.assertEqual(len(truediv_calls), 3)

    def test_nonexistent_and_empty_db_edge_cases(self) -> None:
        missing_root = self.tmp / "does_not_exist"
        with open_db(self.db_path) as db:
            self.assertEqual(find_forward_orphan_files(db, missing_root), [])
            self.assertEqual(find_forward_orphan_files(db, self.root), [])

        # Missing memories table
        raw_db = sqlite3.connect(":memory:")
        try:
            self.assertEqual(find_forward_orphan_files(raw_db, self.root), [])
        finally:
            raw_db.close()

    @unittest.skipIf(os.geteuid() == 0, "root ignores chmod 000")
    def test_unreadable_root_falls_back_gracefully(self) -> None:
        locked = self.tmp / "locked_vault"
        locked.mkdir()
        (locked / "cat").mkdir()
        (locked / "cat" / "a.md").write_text("x")
        os.chmod(locked, 0o000)
        try:
            with open_db(self.db_path) as db:
                res = find_forward_orphan_files(db, locked)
            self.assertEqual(res, [])
        finally:
            os.chmod(locked, 0o755)


class TestEnrichmentCachePolish(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="w4e_enrich_"))
        self.vault = self.tmp / "vault"
        self.vault.mkdir()
        self.db_path = self.vault / "memory.db"
        bootstrap_temp_db_clean(self.db_path)
        self._old_get_paths = li.get_memory_paths
        li.get_memory_paths = lambda: (self.vault, self.vault, self.vault)
        connection_pool.clear()
        enrichment.clear_enrichment_caches()

        with open_db(self.db_path) as db:
            db.execute(
                "INSERT INTO memories (id, content, tags, source_file, category, metadata, "
                "created_at, updated_at, observed_at, tenant_id) "
                "VALUES ('concepts/alpha', 'c', '[]', 'concepts/alpha.md', 'concepts', ?, "
                "datetime('now'), datetime('now'), datetime('now'), 'default')",
                (json.dumps({"entities": [1, 2]}),),
            )
            db.execute(
                "INSERT INTO kg_entities (id, name, entity_type, betweenness, tenant_id) "
                "VALUES (1, 'ent_one', 'concept', 0.9, 'default')"
            )
            db.execute(
                "INSERT INTO kg_entities (id, name, entity_type, betweenness, tenant_id) "
                "VALUES (2, 'ent_two', 'concept', 0.3, 'default')"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS memory_temporal_priors ("
                "category TEXT PRIMARY KEY, half_life_days REAL NOT NULL, updated_at REAL NOT NULL)"
            )
            db.execute(
                "INSERT OR REPLACE INTO memory_temporal_priors (category, half_life_days, updated_at) "
                "VALUES ('sessions', 5.0, ?)",
                (time.time(),),
            )
            db.execute(
                "INSERT INTO memory_audit_log (ts, tool, args, top1_id, latency_ms, tenant_id) "
                "VALUES (1000.0, 'memory_search', ?, 'n1', 1.0, 'default')",
                (json.dumps({"query": "alpha beta gamma"}),),
            )
            db.execute(
                "INSERT INTO memory_audit_log (ts, tool, args, top1_id, latency_ms, tenant_id) "
                "VALUES (1001.0, 'memory_search', ?, 'n2', 1.0, 'default')",
                (json.dumps({"query": "totally unrelated topic"}),),
            )
            db.commit()

        self.items = [
            {
                "id": "n1",
                "source_file": "lessons/n1.md",
                "category": "sessions",
                "created": "2026-12-10T00:00:00",
                "last_accessed": None,
                "final_score": 0.9,
                "metadata": {"entities": [1, 2]},
            },
            {
                "id": "n2",
                "source_file": "lessons/n2.md",
                "category": "concepts",
                "created": "2026-12-10T00:00:00",
                "last_accessed": None,
                "final_score": 0.7,
                "metadata": {"entities": [2]},
            },
            {
                "id": "n3",
                "source_file": "lessons/n3.md",
                "category": "facts",
                "created": "2026-12-10T00:00:00",
                "last_accessed": None,
                "final_score": 0.5,
                "metadata": {"entities": []},
            },
        ]

    def tearDown(self) -> None:
        li.get_memory_paths = self._old_get_paths
        enrichment.clear_enrichment_caches()
        connection_pool.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_parity_and_rank_lock(self) -> None:
        as_of = 1798300000.0
        # Cold run
        enrichment.clear_enrichment_caches()
        cold = enrichment._apply_post_rank_metadata(
            self.items, "alpha query", self.db_path, as_of=as_of, tenant_id="default"
        )
        # Warm run
        warm = enrichment._apply_post_rank_metadata(
            self.items, "alpha query", self.db_path, as_of=as_of, tenant_id="default"
        )
        self.assertEqual(cold, warm)
        self.assertEqual([x["id"] for x in warm], ["n1", "n2", "n3"])
        self.assertEqual([x["final_score"] for x in warm], [0.9, 0.7, 0.5])
        # Input dicts must not be mutated
        for orig in self.items:
            self.assertNotIn("display_score", orig)
            self.assertNotIn("jaccard_surprise", orig)
        # Non-trivial jaccard surprise applied for n1 vs n2
        self.assertLess(warm[0]["jaccard_surprise"], 1.0)
        self.assertLess(warm[1]["jaccard_surprise"], 1.0)
        self.assertEqual(warm[2]["jaccard_surprise"], 1.0)

    def test_warm_call_single_disk_sig_and_zero_jaccard_or_priors_queries(self) -> None:
        # Prime caches
        enrichment._apply_post_rank_metadata(
            self.items, "alpha query", self.db_path, as_of=1798300000.0, tenant_id="default"
        )

        with (
            mock.patch(
                "infra.db_cache_guard.disk_change_signature",
                wraps=disk_change_signature,
            ) as mock_sig,
            mock.patch.object(
                adaptive_retention,
                "get_last_access_queries_batch",
                side_effect=AssertionError("warm jaccard must not hit DB"),
            ),
            mock.patch.object(
                connection_pool,
                "get",
                side_effect=AssertionError("warm enrichment must not check out pool conn"),
            ),
        ):
            enrichment._apply_post_rank_metadata(
                self.items, "alpha query", self.db_path, as_of=1798300000.0, tenant_id="default"
            )
        self.assertEqual(mock_sig.call_count, 1)

    def test_partial_jaccard_cache_fetches_only_missing_deduped_ids(self) -> None:
        # Prime with n1, n2
        enrichment._apply_post_rank_metadata(
            self.items[:2], "alpha", self.db_path, tenant_id="default"
        )
        # Request n1 (cached), n4 (missing, duplicated), n2 (cached)
        mixed = [
            {"id": "n1", "final_score": 1.0, "created": "2026-12-10T00:00:00"},
            {"id": "n4", "final_score": 0.9, "created": "2026-12-10T00:00:00"},
            {"id": "n4", "final_score": 0.8, "created": "2026-12-10T00:00:00"},
            {"id": "n2", "final_score": 0.7, "created": "2026-12-10T00:00:00"},
        ]
        seen_ids: list[list[str]] = []
        orig_batch = adaptive_retention.get_last_access_queries_batch

        def _spy(ids: list[str], db_path: str | None = None) -> dict:
            seen_ids.append(list(ids))
            return orig_batch(ids, db_path=db_path)

        with mock.patch.object(adaptive_retention, "get_last_access_queries_batch", _spy):
            enrichment._apply_post_rank_metadata(
                mixed, "alpha", self.db_path, tenant_id="default"
            )
        self.assertEqual(seen_ids, [["n4"]])

    def test_db_change_invalidates_jaccard_and_temporal_priors(self) -> None:
        as_of = 1798300000.0
        before = enrichment._apply_post_rank_metadata(
            self.items, "alpha beta gamma", self.db_path, as_of=as_of, tenant_id="default"
        )
        self.assertAlmostEqual(before[0]["jaccard_surprise"], 1.0)
        decay_before = before[0]["temporal_decay"]

        # External write updates both memory_audit_log and memory_temporal_priors
        w = sqlite3.connect(str(self.db_path))
        try:
            w.execute(
                "INSERT INTO memory_audit_log (ts, tool, args, top1_id, latency_ms, tenant_id) "
                "VALUES (2000.0, 'memory_search', ?, 'n1', 1.0, 'default')",
                (json.dumps({"query": "totally different words"}),),
            )
            w.execute(
                "UPDATE memory_temporal_priors SET half_life_days = 1000.0 WHERE category = 'sessions'"
            )
            w.commit()
        finally:
            w.close()

        after = enrichment._apply_post_rank_metadata(
            self.items, "alpha beta gamma", self.db_path, as_of=as_of, tenant_id="default"
        )
        self.assertLess(after[0]["jaccard_surprise"], 1.0)
        self.assertGreater(after[0]["temporal_decay"], decay_before)

    def test_active_pooled_conn_bypasses_fast_cache_and_sees_uncommitted_writes(self) -> None:
        as_of = 1798300000.0
        # Prime caches first
        enrichment._apply_post_rank_metadata(
            self.items, "alpha beta gamma", self.db_path, as_of=as_of, tenant_id="default"
        )
        tx = connection_pool.get(str(self.db_path), tenant_id="default")
        try:
            tx.execute(
                "UPDATE memory_temporal_priors SET half_life_days = 1000.0 WHERE category = 'sessions'"
            )
            tx.execute(
                "INSERT INTO memory_audit_log (ts, tool, args, top1_id, latency_ms, tenant_id) "
                "VALUES (3000.0, 'memory_search', ?, 'n3', 1.0, 'default')",
                (json.dumps({"query": "unique unmatched query"}),),
            )
            in_tx = enrichment._apply_post_rank_metadata(
                self.items, "alpha beta gamma", self.db_path, as_of=as_of, tenant_id="default"
            )
            # Uncommitted n3 audit row and sessions prior must be visible!
            self.assertLess(in_tx[2]["jaccard_surprise"], 1.0)
            priors_in_tx = enrichment._load_temporal_priors_ro(
                self.db_path, tenant_id="default"
            )
            self.assertEqual(priors_in_tx["sessions"], 1000.0)
            tx.rollback()
        finally:
            connection_pool.put(tx)

    def test_clean_active_pooled_conn_hits_jaccard_cache(self) -> None:
        # Prime cache
        enrichment._apply_post_rank_metadata(
            self.items, "alpha beta gamma", self.db_path, tenant_id="default"
        )
        # Clean read-only pooled checkout (in_transaction=False) must still hit cache.
        conn = connection_pool.get(str(self.db_path), tenant_id="default")
        try:
            self.assertFalse(conn.in_transaction)
            with mock.patch.object(
                adaptive_retention,
                "get_last_access_queries_batch",
                side_effect=AssertionError("clean pooled read conn must hit jaccard cache"),
            ):
                enrichment._apply_post_rank_metadata(
                    self.items, "alpha beta gamma", self.db_path, tenant_id="default"
                )
        finally:
            connection_pool.put(conn)

    def test_hoisted_get_config_called_once_per_apply(self) -> None:
        many_items = [
            {
                "id": f"item_{i}",
                "source_file": f"lessons/item_{i}.md",
                "category": "lessons",
                "created": "2026-12-10T00:00:00",
                "final_score": 0.5,
                "metadata": {"entities": [1, 2]},
            }
            for i in range(20)
        ]
        orig_get_config = li.get_config
        calls = 0

        def _counting_cfg():
            nonlocal calls
            calls += 1
            return orig_get_config()

        # 1 call from _resolve_temporal_decay_config + 1 hoisted call in
        # _apply_post_rank_metadata (previously 1 per item inside _centrality_factor).
        with mock.patch.object(li, "get_config", _counting_cfg):
            enrichment._apply_post_rank_metadata(
                many_items[:1], "alpha", self.db_path, tenant_id="default"
            )
            calls_for_one = calls
            calls = 0
            enrichment._apply_post_rank_metadata(
                many_items, "alpha", self.db_path, tenant_id="default"
            )
        self.assertEqual(calls, calls_for_one)
        self.assertLessEqual(calls, 2)

    def test_monkeypatch_hooks_preserved(self) -> None:
        called = {"jaccard": 0, "priors": 0}

        def _fake_jaccard(items: list, query: str) -> dict:
            called["jaccard"] += 1
            return {}

        def _fake_priors(db_path: object, tenant_id: str | None = None) -> dict:
            called["priors"] += 1
            return {}

        with (
            mock.patch.object(enrichment, "_load_jaccard_map", _fake_jaccard),
            mock.patch.object(enrichment, "_load_temporal_priors", _fake_priors),
        ):
            enrichment._apply_post_rank_metadata(
                self.items, "alpha", self.db_path, tenant_id="default"
            )
        self.assertEqual(called, {"jaccard": 1, "priors": 1})

    def test_empty_query_and_empty_items_short_circuit(self) -> None:
        with mock.patch.object(
            adaptive_retention,
            "get_last_access_queries_batch",
            side_effect=AssertionError("must not query on empty query/items"),
        ):
            self.assertEqual(enrichment._load_jaccard_map([], "alpha"), {})
            self.assertEqual(enrichment._load_jaccard_map(self.items, ""), {})

    def test_clear_enrichment_caches_clears_jaccard_and_priors(self) -> None:
        enrichment._apply_post_rank_metadata(
            self.items, "alpha", self.db_path, tenant_id="default"
        )
        enrichment.clear_enrichment_caches()
        called = {"batch": 0}
        orig_batch = adaptive_retention.get_last_access_queries_batch

        def _spy(ids: list[str], db_path: str | None = None) -> dict:
            called["batch"] += 1
            return orig_batch(ids, db_path=db_path)

        with mock.patch.object(adaptive_retention, "get_last_access_queries_batch", _spy):
            enrichment._apply_post_rank_metadata(
                self.items, "alpha", self.db_path, tenant_id="default"
            )
        self.assertEqual(called["batch"], 1)


if __name__ == "__main__":
    unittest.main()
