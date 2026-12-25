#!/usr/bin/env python3
"""Unit tests for Wave 7 safety wiring in memory_mcp.

These tests verify that the ``safety_wiring`` kwarg on
``search_memories`` and ``save_memory`` works as designed after the
2026-06-07 BLK-1 fix that flipped the default to ``True``:

* Default behavior is ``safety_wiring=True`` for both functions. The
  search path runs ``memory_injection.demote_results_by_injection`` and
  the save path runs ``memory_contradiction_save.check_contradictions_on_save``
  on every call (including MCP tool calls — the MCP wrappers do not
  expose the kwarg, so they always inherit the default).
* When the save path finds contradictions, it logs a structured row to
  the audit table via ``audit.enqueue_audit`` (with
  ``tool="memory_save_contradiction_check"``) and surfaces a
  ``logger.warning``. The save still returns the canonical
  ``note_id`` string so the MCP tool surface is unchanged bit-for-bit.
* Python callers can opt out at the ``search_memories`` / ``save_memory``
  layer by passing ``safety_wiring=False``. The opt-out is not exposed
  to MCP clients.

Run with:
    ~/.config/agentic-memory/venv/bin/python -m unittest eval.test_safety_wiring -v
"""

import hashlib
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

# Make the agentic-memory package importable.
# Prefer the active worktree (Sprint 0+) over the main install so
# test-process path contamination picks up the worktree's save_pipeline.
_WORKTREE = Path(__file__).resolve().parent.parent
_MAIN_INSTALL = Path.home() / ".config" / "agentic-memory"
INSTALL_DIR = _WORKTREE if _WORKTREE.joinpath("save_pipeline.py").exists() else _MAIN_INSTALL
sys.path.insert(0, str(INSTALL_DIR))

import save_pipeline  # noqa: E402

# Path to the test DB. The conftest.py session fixture sets MEMORY_DB_PATH
# to a temp copy of the clean snapshot, so tests never touch prod. When
# running outside pytest (e.g. python -m unittest), MEMORY_DB_PATH must be
# set or the mixin below will refuse to run.
_prod_db_str = os.environ.get("MEMORY_DB_PATH")
PROD_DB = Path(_prod_db_str) if _prod_db_str else None


def _get_prod_db():
    """Return PROD_DB, re-reading env var if it was None at import time."""
    global PROD_DB
    if PROD_DB is None:
        _prod_db_str = os.environ.get("MEMORY_DB_PATH")
        if _prod_db_str:
            PROD_DB = Path(_prod_db_str)
    return PROD_DB


class _ProdDBGuarded(unittest.TestCase):
    """Mixin: snapshot test DB (+WAL/-SHM) on setUp, detect drift BEFORE restore.

    Strong-isolation contract:
    - Snapshots ``prod_db`` plus ``-wal`` and ``-shm`` sidecars in ``setUp``.
    - In ``tearDown``, hashes main + ``-wal`` + ``-shm`` **BEFORE** restoring
      the snapshot, then restores all three files (removing any sidecar that
      did not exist pre-test).
    - Raises ``AssertionError`` if any byte drifted (unless a subclass
      explicitly sets ``_guard_restore_only = True`` because it intentionally
      writes to an isolated temp copy).

    Requires ``MEMORY_DB_PATH`` env var. If unset, raises ``RuntimeError`` to
    avoid accidentally touching production.
    """

    _guard_restore_only: bool = False

    @staticmethod
    def _sidecar_paths(db_path: Path) -> tuple[Path, Path, Path]:
        return (
            db_path,
            Path(f"{db_path}-wal"),
            Path(f"{db_path}-shm"),
        )

    @classmethod
    def _hash_db_bundle(cls, db_path: Path) -> dict[str, str | None]:
        hashes: dict[str, str | None] = {}
        for p in cls._sidecar_paths(db_path):
            if p.exists():
                hashes[p.name] = hashlib.md5(p.read_bytes()).hexdigest()
            else:
                hashes[p.name] = None
        return hashes

    def _snapshot_bundle(self, db_path: Path) -> None:
        self._guard_backup_dir = Path(tempfile.mkdtemp(prefix="ami_db_guard_"))
        self._guard_existed: dict[str, bool] = {}
        for p in self._sidecar_paths(db_path):
            if p.exists():
                shutil.copy2(str(p), str(self._guard_backup_dir / p.name))
                self._guard_existed[p.name] = True
            else:
                self._guard_existed[p.name] = False
        self._db_snapshot_hashes = self._hash_db_bundle(db_path)

    def _restore_bundle(self, db_path: Path) -> None:
        backup_dir = getattr(self, "_guard_backup_dir", None)
        if not backup_dir:
            return
        try:
            for p in self._sidecar_paths(db_path):
                if self._guard_existed.get(p.name):
                    src = backup_dir / p.name
                    if src.exists():
                        shutil.copy2(str(src), str(p))
                elif p.exists():
                    p.unlink(missing_ok=True)
        finally:
            shutil.rmtree(str(backup_dir), ignore_errors=True)
            self._guard_backup_dir = None

    def setUp(self):
        prod_db = _get_prod_db()
        if not prod_db:
            raise RuntimeError(
                "_ProdDBGuarded requires MEMORY_DB_PATH env var. "
                "Run under pytest or set MEMORY_DB_PATH to an isolated DB."
            )
        self._guarded_db_path = Path(prod_db)
        self._snapshot_bundle(self._guarded_db_path)
        super().setUp()

    def tearDown(self):
        prod_db = getattr(self, "_guarded_db_path", None) or _get_prod_db()
        pre_restore_hashes = (
            self._hash_db_bundle(Path(prod_db)) if prod_db else None
        )
        expected_hashes = getattr(self, "_db_snapshot_hashes", None)
        if prod_db:
            self._restore_bundle(Path(prod_db))
        if (
            not self._guard_restore_only
            and expected_hashes is not None
            and pre_restore_hashes != expected_hashes
        ):
            self.fail(
                f"_ProdDBGuarded: DB drift detected BEFORE restore on {prod_db}! "
                f"Expected {expected_hashes}, got {pre_restore_hashes}."
            )
        super().tearDown()


# ---------------------------------------------------------------------------
# 1. Signature & real behavioral tests for safety_wiring kwarg
# ---------------------------------------------------------------------------


def test_safety_wiring_module_loads():
    """Verifies the safety wiring mixin and entrypoints expose safety_wiring."""
    import inspect
    import search.orchestrator as search_mod

    assert _ProdDBGuarded is not None
    save_sig = inspect.signature(save_pipeline.save_memory)
    search_sig = inspect.signature(search_mod.search_memories)
    assert save_sig.parameters["safety_wiring"].default is True
    assert search_sig.parameters["safety_wiring"].default is True


def test_save_memory_safety_wiring_toggles_real_checks(tmp_path: Path, monkeypatch):
    """safety_wiring=True runs injection + contradiction checks; False skips both."""
    from eval._fixtures import bootstrap_temp_db_clean
    import save.pipeline as sp_mod
    import save.post_save_hooks as psh_mod

    db = tmp_path / "memory.db"
    bootstrap_temp_db_clean(db)
    monkeypatch.setenv("MEMORY_DB_PATH", str(db))
    monkeypatch.setenv("AGENTIC_MEMORY_DIR", str(tmp_path))
    monkeypatch.setenv("MEMORY_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("MEMORY_WRITE_JOURNAL_ENABLED", "0")

    calls: list[str] = []

    monkeypatch.setattr(
        sp_mod,
        "_scan_for_injection_or_skip",
        lambda *a, **kw: calls.append("injection"),
    )
    monkeypatch.setattr(
        psh_mod,
        "_hook_run_contradiction_check",
        lambda *a, **kw: (calls.append("contradiction"), [])[1],
    )

    save_pipeline.save_memory(
        content="safety wiring enabled note",
        category="lessons",
        title_slug="sw-on",
        db_path=str(db),
        safety_wiring=True,
    )
    assert "injection" in calls, "save_memory(safety_wiring=True) skipped injection scan"
    assert "contradiction" in calls, "save_memory(safety_wiring=True) skipped contradiction check"

    calls.clear()
    save_pipeline.save_memory(
        content="safety wiring disabled note",
        category="lessons",
        title_slug="sw-off",
        db_path=str(db),
        safety_wiring=False,
    )
    assert calls == [], f"save_memory(safety_wiring=False) still ran checks: {calls}"


def test_search_memories_safety_wiring_toggles_demoting(tmp_path: Path, monkeypatch):
    """safety_wiring=True runs safety demoting on non-empty results; False skips it."""
    from eval._fixtures import bootstrap_temp_db_clean
    import search.orchestrator as search_mod

    db = tmp_path / "memory.db"
    bootstrap_temp_db_clean(db)
    monkeypatch.setenv("MEMORY_DB_PATH", str(db))
    monkeypatch.setenv("AGENTIC_MEMORY_DIR", str(tmp_path))
    monkeypatch.setenv("MEMORY_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("MEMORY_WRITE_JOURNAL_ENABLED", "0")

    save_pipeline.save_memory(
        content="unique safewiringtoken search fixture",
        category="lessons",
        title_slug="sw-search",
        db_path=str(db),
        safety_wiring=False,
    )

    calls: list[str] = []
    monkeypatch.setattr(
        search_mod,
        "_apply_safety_demoting",
        lambda state: calls.append("demote"),
    )

    res_on = search_mod.search_memories(
        db_path=db,
        query="safewiringtoken",
        limit=5,
        rerank=False,
        safety_wiring=True,
        use_history=False,
    )
    assert res_on.get("results"), "expected at least one result for safety_wiring test"
    assert "demote" in calls, "search_memories(safety_wiring=True) skipped _apply_safety_demoting"

    calls.clear()
    res_off = search_mod.search_memories(
        db_path=db,
        query="safewiringtoken",
        limit=5,
        rerank=False,
        safety_wiring=False,
        use_history=False,
    )
    assert res_off.get("results"), "expected at least one result when safety_wiring=False"
    assert calls == [], f"search_memories(safety_wiring=False) still ran demoting: {calls}"


# ---------------------------------------------------------------------------
# 2. _ProdDBGuarded functional tests — active under pytest, zero skips
# ---------------------------------------------------------------------------


class TestProdDBGuardedMixin(unittest.TestCase):
    """Functional tests proving _ProdDBGuarded detects drift BEFORE restore."""

    def _make_isolated_db(self) -> tuple[tempfile.TemporaryDirectory[str], Path]:
        import sqlite3

        td = tempfile.TemporaryDirectory(prefix="ami_sw_test_")
        db = Path(td.name) / "memory.db"
        with sqlite3.connect(str(db)) as conn:
            conn.execute("CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT)")
            conn.execute("INSERT INTO memories (id, content) VALUES ('seed', 'ok')")
            conn.commit()
        return td, db

    def test_requires_memory_db_path_env(self):
        global PROD_DB
        prev_db = PROD_DB
        prev_env = os.environ.pop("MEMORY_DB_PATH", None)
        PROD_DB = None
        try:
            guard = _ProdDBGuarded(methodName="runTest")
            with self.assertRaises(RuntimeError):
                guard.setUp()
        finally:
            PROD_DB = prev_db
            if prev_env is not None:
                os.environ["MEMORY_DB_PATH"] = prev_env

    def test_detects_main_db_drift_before_restore_and_restores(self):
        import sqlite3

        global PROD_DB
        td, db = self._make_isolated_db()
        prev_db = PROD_DB
        prev_env = os.environ.get("MEMORY_DB_PATH")
        PROD_DB = db
        os.environ["MEMORY_DB_PATH"] = str(db)
        try:
            guard = _ProdDBGuarded(methodName="runTest")
            guard.setUp()
            with sqlite3.connect(str(db)) as conn:
                conn.execute("INSERT INTO memories (id, content) VALUES ('leak', 'bad')")
                conn.commit()
            with self.assertRaises(AssertionError) as ctx:
                guard.tearDown()
            self.assertIn("BEFORE restore", str(ctx.exception))
            with sqlite3.connect(str(db)) as conn:
                count = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
            self.assertEqual(count, 1)
        finally:
            PROD_DB = prev_db
            if prev_env is None:
                os.environ.pop("MEMORY_DB_PATH", None)
            else:
                os.environ["MEMORY_DB_PATH"] = prev_env
            td.cleanup()

    def test_detects_wal_and_shm_sidecar_drift_before_restore(self):
        global PROD_DB
        td, db = self._make_isolated_db()
        wal = Path(f"{db}-wal")
        shm = Path(f"{db}-shm")
        wal.write_bytes(b"wal-v1")
        shm.write_bytes(b"shm-v1")
        prev_db = PROD_DB
        prev_env = os.environ.get("MEMORY_DB_PATH")
        PROD_DB = db
        os.environ["MEMORY_DB_PATH"] = str(db)
        try:
            guard = _ProdDBGuarded(methodName="runTest")
            guard.setUp()
            wal.write_bytes(b"wal-mutated")
            shm.write_bytes(b"shm-mutated")
            with self.assertRaises(AssertionError) as ctx:
                guard.tearDown()
            self.assertIn("BEFORE restore", str(ctx.exception))
            self.assertEqual(wal.read_bytes(), b"wal-v1")
            self.assertEqual(shm.read_bytes(), b"shm-v1")
        finally:
            PROD_DB = prev_db
            if prev_env is None:
                os.environ.pop("MEMORY_DB_PATH", None)
            else:
                os.environ["MEMORY_DB_PATH"] = prev_env
            td.cleanup()

    def test_removes_newly_created_wal_sidecar_on_restore(self):
        global PROD_DB
        td, db = self._make_isolated_db()
        wal = Path(f"{db}-wal")
        self.assertFalse(wal.exists())
        prev_db = PROD_DB
        prev_env = os.environ.get("MEMORY_DB_PATH")
        PROD_DB = db
        os.environ["MEMORY_DB_PATH"] = str(db)
        try:
            guard = _ProdDBGuarded(methodName="runTest")
            guard.setUp()
            wal.write_bytes(b"new-wal-data")
            with self.assertRaises(AssertionError):
                guard.tearDown()
            self.assertFalse(wal.exists())
        finally:
            PROD_DB = prev_db
            if prev_env is None:
                os.environ.pop("MEMORY_DB_PATH", None)
            else:
                os.environ["MEMORY_DB_PATH"] = prev_env
            td.cleanup()

    def test_clean_test_passes_and_restore_only_allows_temp_writes(self):
        import sqlite3

        global PROD_DB
        td, db = self._make_isolated_db()
        prev_db = PROD_DB
        prev_env = os.environ.get("MEMORY_DB_PATH")
        PROD_DB = db
        os.environ["MEMORY_DB_PATH"] = str(db)
        try:
            guard = _ProdDBGuarded(methodName="runTest")
            guard.setUp()
            with sqlite3.connect(str(db)) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0], 1)
            guard.tearDown()

            class _RestoreOnly(_ProdDBGuarded):
                _guard_restore_only = True

            ro_guard = _RestoreOnly(methodName="runTest")
            ro_guard.setUp()
            with sqlite3.connect(str(db)) as conn:
                conn.execute("INSERT INTO memories (id, content) VALUES ('tmp', 'ok')")
                conn.commit()
            ro_guard.tearDown()
            with sqlite3.connect(str(db)) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0], 1)
        finally:
            PROD_DB = prev_db
            if prev_env is None:
                os.environ.pop("MEMORY_DB_PATH", None)
            else:
                os.environ["MEMORY_DB_PATH"] = prev_env
            td.cleanup()


class TestIsProdDbTarget(unittest.TestCase):
    """Ensure _is_prod_db_target blocks SQLite file: URIs and App Support DBs."""

    @staticmethod
    def _load_predicate():
        from importlib import import_module

        conftest_path = Path(__file__).resolve().parent / "conftest.py"
        loaded = sys.modules.get("conftest")
        if loaded is not None and Path(getattr(loaded, "__file__", "")).resolve() == conftest_path:
            return loaded._is_prod_db_target
        return import_module("eval.conftest")._is_prod_db_target

    def test_blocks_file_uris_and_app_support_paths(self):
        from urllib.parse import quote

        is_prod = self._load_predicate()
        home = Path.home()
        config_mem_db = home / ".config" / "agentic-memory" / "memory" / "memory.db"
        app_support_db = (
            home / "Library" / "Application Support" / "AgenticMemory" / "data" / "memory.db"
        )
        repo_mem_db = _WORKTREE / "memory" / "memory.db"

        self.assertTrue(is_prod(f"file:{quote(str(config_mem_db), safe='/')}?mode=ro"))
        self.assertTrue(is_prod(str(app_support_db)))
        self.assertTrue(is_prod(f"file:{quote(str(app_support_db), safe='/')}?mode=ro"))
        self.assertTrue(is_prod(f"file://localhost{quote(str(repo_mem_db), safe='/')}?mode=ro"))

    def test_allows_in_memory_and_temp_targets(self):
        is_prod = self._load_predicate()
        with tempfile.TemporaryDirectory(prefix="ami_non_prod_") as td:
            temp_db = Path(td) / "test.db"
            self.assertFalse(is_prod(":memory:"))
            self.assertFalse(is_prod("file::memory:?cache=shared"))
            self.assertFalse(is_prod("file:memdb1?mode=memory&cache=shared"))
            self.assertFalse(is_prod(str(temp_db)))
            self.assertFalse(is_prod(f"file:{temp_db}?mode=ro"))


if __name__ == "__main__":
    unittest.main()
