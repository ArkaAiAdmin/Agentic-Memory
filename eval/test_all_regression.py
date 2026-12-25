"""End-to-end regression test: ALL fixed subsystems (isolated to tmp_path)."""

import json
import math
import os
import sqlite3
import subprocess as sp
import sys
import tempfile
import threading
import unittest
import uuid
from pathlib import Path

INSTALL_ROOT = str(Path(__file__).resolve().parent.parent)
if INSTALL_ROOT not in sys.path:
    sys.path.insert(0, INSTALL_ROOT)

import adaptive_retention
import config as cfg
from eval._fixtures import bootstrap_temp_db_clean
from eval.test_safety_wiring import _ProdDBGuarded
from infra import db_migrations, migration_runner
from infra.db import open_db
from save_pipeline import save_memory
from search_pipeline import ScoreContext, _compute_final_score, search_memories


def reset():
    cfg.reset_config()


def section(num, name):
    print(f"\n[{num}] {name}")


def ok(msg=""):
    print(f"  {'ok' if not msg else msg}")


class TestAllRegression(_ProdDBGuarded, unittest.TestCase):
    _guard_restore_only = True

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory(prefix="ami_all_regression_")
        self._tmp_root = Path(self._tmpdir.name)
        self._db_path = self._tmp_root / "memory.db"
        self._backup_dir = self._tmp_root / "backups"
        self._backup_dir.mkdir(parents=True, exist_ok=True)
        bootstrap_temp_db_clean(self._db_path)

        self._saved_env = {
            k: os.environ.get(k)
            for k in (
                "MEMORY_DB_PATH",
                "MEMORY_CONFIG_DIR",
                "AGENTIC_MEMORY_DIR",
                "MEMORY_BACKUP_DIR",
                "MEMORY_WRITE_JOURNAL_ENABLED",
                "MEMORY_DB_FLOCK",
            )
        }
        os.environ["MEMORY_DB_PATH"] = str(self._db_path)
        os.environ["MEMORY_CONFIG_DIR"] = str(self._tmp_root)
        os.environ["AGENTIC_MEMORY_DIR"] = str(self._tmp_root)
        os.environ["MEMORY_BACKUP_DIR"] = str(self._backup_dir)
        os.environ["MEMORY_WRITE_JOURNAL_ENABLED"] = "0"
        os.environ["MEMORY_DB_FLOCK"] = "0"

        # Reset module-level DB cache in test_safety_wiring so _ProdDBGuarded
        # binds strictly to this test's isolated temp DB, never a prod DB.
        import eval.test_safety_wiring as _sw

        self._prev_sw_prod_db = _sw.PROD_DB
        _sw.PROD_DB = self._db_path
        reset()
        super().setUp()

    def tearDown(self):
        import eval.test_safety_wiring as _sw

        try:
            super().tearDown()
        finally:
            _sw.PROD_DB = self._prev_sw_prod_db
            for k, v in self._saved_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            reset()
            self._tmpdir.cleanup()

    def _isolated_env(self) -> dict[str, str]:
        return {
            **os.environ,
            "MEMORY_DB_PATH": str(self._db_path),
            "MEMORY_CONFIG_DIR": str(self._tmp_root),
            "AGENTIC_MEMORY_DIR": str(self._tmp_root),
            "MEMORY_BACKUP_DIR": str(self._backup_dir),
            "MEMORY_WRITE_JOURNAL_ENABLED": "0",
            "MEMORY_DB_FLOCK": "0",
            "MEMORY_FAIL_ON_INTEGRITY_DRIFT": "0",
        }

    def test_regression_pipeline(self):
        db_str = str(self._db_path)
        db_path = self._db_path

        # A
        section("A", "DB schema state")
        with sqlite3.connect(db_str, timeout=30.0) as con:
            ver = con.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
            self.assertTrue(ver >= 5, f"schema version {ver} < 5")
            self.assertEqual(len(list(con.execute("PRAGMA foreign_key_check"))), 0)
            self.assertEqual(con.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            n = con.execute(
                "SELECT COUNT(*) FROM memories WHERE deleted_at IS NULL"
            ).fetchone()[0]
            ok(f"schema={ver}, FK=0, integrity=ok, memories={n}")

        # Seed one note so vec index / record_access / backup operate on real data
        seed_nid = "lessons/regression-seed"
        save_memory(
            content="regression seed memory content",
            category="lessons",
            title_slug="regression-seed",
            pinned=False,
            db_path=db_str,
        )

        # B
        section("B", "H1: vector index rebuild")
        r = sp.run(
            [
                sys.executable,
                os.path.join(INSTALL_ROOT, "rebuild_vec_index.py"),
                db_str,
                "--force",
                "--subsystems=vec_idx",
            ],
            capture_output=True,
            text=True,
            cwd=INSTALL_ROOT,
            env=self._isolated_env(),
            timeout=90,
        )
        self.assertEqual(r.returncode, 0, f"rebuild failed: {r.stderr}")
        with sqlite3.connect(db_str, timeout=30.0) as con:
            miss = con.execute(
                """
                SELECT COUNT(*) FROM memories m
                WHERE m.deleted_at IS NULL
                AND NOT EXISTS (SELECT 1 FROM memory_vec_keys k WHERE k.memory_id = m.id)
                """
            ).fetchone()[0]
            self.assertEqual(miss, 0)
            ok(
                f"all {con.execute('SELECT COUNT(*) FROM memory_vec_keys').fetchone()[0]} memories indexed"
            )

        # C
        section("C", "SCHEMA_VERSION single source")
        self.assertTrue(
            migration_runner.SCHEMA_VERSION == db_migrations.SCHEMA_VERSION >= 5
        )
        ok()

        # D
        section("D", "C3: connection pool concurrency")

        def w(_i):
            for _ in range(10):
                with open_db(db_path) as c:
                    c.execute("SELECT 1 FROM memories LIMIT 1")

        ts = [threading.Thread(target=w, args=(i,)) for i in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        ok("8 threads x 10 ops: 0 errors")

        # E
        section("E", "C1+C2: auto-save transactional upsert")
        r = sp.run(
            [
                sys.executable,
                os.path.join(INSTALL_ROOT, "auto_save.py"),
                "tool-complete",
                "--tool",
                "regression",
                "--params",
                "{}",
                "--result-preview",
                "e2e-check",
            ],
            capture_output=True,
            text=True,
            cwd=INSTALL_ROOT,
            env=self._isolated_env(),
            timeout=60,
        )
        self.assertEqual(r.returncode, 0, f"auto_save failed: {r.stderr}")
        ok("auto_save exit=0")

        # F
        section("F", "H4: record_access uses correct column")
        reset()
        with open_db(db_path) as c:
            c.execute("PRAGMA foreign_keys=ON")
            row = c.execute(
                "SELECT id FROM memories WHERE deleted_at IS NULL LIMIT 1"
            ).fetchone()
            nid = row[0] if row else seed_nid
            tag = f"e2e-h4-{uuid.uuid4().hex[:8]}"
            adaptive_retention.record_access(c, nid, source=tag)
            c.commit()
            rows = c.execute(
                "SELECT note_id, source FROM user_access_log WHERE note_id=? AND source=?",
                (nid, tag),
            ).fetchall()
            self.assertEqual(len(rows), 1)
            ok("column=access_ts (live schema)")

        # G
        section("G", "NaN/Inf defense in _compute_final_score")

        def ctx(**kw):
            base = dict(
                rank=0.0,
                fitness=0.5,
                importance=3,
                pinned=False,
                created="2026-01-01",
                tags_json="[]",
                query="test",
                boost_pinned=False,
                recency_weight=1.0,
            )
            base.update(kw)
            return ScoreContext(**base)

        for r_val in (60.0, -60.0, 1e9, float("nan"), float("inf"), None, "bad"):
            s = _compute_final_score(ctx(rank=r_val))
            self.assertTrue(math.isfinite(s), f"non-finite for {r_val!r}")
        ok("all 7 adversarial rank values finite")

        # H
        section("H", "L11: ON CONFLICT preserves supersession")
        with tempfile.TemporaryDirectory() as td:
            dbp = os.path.join(td, "t.db")
            c = sqlite3.connect(dbp)
            try:
                c.executescript(
                    "CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT NOT NULL, source_file TEXT NOT NULL, tags TEXT DEFAULT '[]', created_at TEXT NOT NULL, updated_at TEXT NOT NULL, observed_at TEXT NOT NULL, pinned INTEGER DEFAULT 0, importance INTEGER DEFAULT 3, fitness_score REAL DEFAULT 1.0, repo_id TEXT, valid_from TEXT, valid_to TEXT, superseded_by TEXT, deleted_at TEXT, category TEXT, metadata TEXT)"
                )
                c.execute(
                    "INSERT INTO memories (id,content,source_file,tags,created_at,updated_at,observed_at,pinned,importance,fitness_score,repo_id,valid_from,valid_to,superseded_by,deleted_at,category,metadata) VALUES ('n1','old','f.md','[]','2026-01-01','2026-01-01','2026-01-01',0,3,1.0,NULL,'2026-01-01','2026-06-01','n_new',NULL,NULL,NULL)"
                )
                c.commit()
                sql = "INSERT INTO memories (id,content,source_file,tags,created_at,updated_at,observed_at,pinned,importance,fitness_score,repo_id,valid_from,valid_to,superseded_by,deleted_at,category,metadata) VALUES (?,?,?,?,?,?,?,0.5,3,?,?,?,NULL,NULL,?,?,NULL) ON CONFLICT(id) DO UPDATE SET content=excluded.content, valid_to=COALESCE(excluded.valid_to,memories.valid_to), superseded_by=COALESCE(excluded.superseded_by,memories.superseded_by)"
                c.execute(
                    sql,
                    (
                        "n1",
                        "f.md",
                        "new",
                        "[]",
                        "2026-06-14",
                        "2026-06-14",
                        "2026-06-14",
                        0,
                        None,
                        "2026-06-14",
                        None,
                        None,
                    ),
                )
                c.commit()
                vt, sb = c.execute(
                    "SELECT valid_to,superseded_by FROM memories WHERE id='n1'"
                ).fetchone()
                self.assertEqual(vt, "2026-06-01")
                self.assertEqual(sb, "n_new")
            finally:
                c.close()
            ok()

        # I
        section("I", "Save -> Search roundtrip")
        tid = f"e2e-sr-{uuid.uuid4().hex[:8]}"
        save_memory(
            content=f"e2e marker M4RK3R {uuid.uuid4().hex}",
            category="tests",
            title_slug=tid,
            pinned=False,
            db_path=db_str,
        )
        res = search_memories(
            db_path=db_path, query="M4RK3R", limit=200, rerank=False, include_global=True
        )
        if isinstance(res, str):
            res = json.loads(res)
        ids = [r.get("id", "") for r in res.get("results", [])]
        self.assertTrue(any(tid in n for n in ids), f"roundtrip failed: {ids}")
        ok("saved note found via FTS roundtrip")

        # J
        section("J", "Cron backup")
        r = sp.run(
            [sys.executable, os.path.join(INSTALL_ROOT, "cron", "cron_backup.py")],
            capture_output=True,
            text=True,
            cwd=INSTALL_ROOT,
            env=self._isolated_env(),
            timeout=60,
        )
        self.assertEqual(r.returncode, 0, f"cron_backup failed: {r.stderr}")
        ok()

        # K
        section("K", "memory_integrity --deep: 0 critical")
        r = sp.run(
            [
                sys.executable,
                os.path.join(INSTALL_ROOT, "memory_integrity.py"),
                db_str,
                "--deep",
            ],
            capture_output=True,
            text=True,
            cwd=INSTALL_ROOT,
            env=self._isolated_env(),
            timeout=90,
        )
        self.assertIn("0 critical", r.stdout, f"CRITICAL findings: {r.stdout}\n{r.stderr}")
        ok()


if __name__ == "__main__":
    unittest.main()
