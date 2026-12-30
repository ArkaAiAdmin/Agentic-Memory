"""Tests for CW-R3-K1: _temporal_kg_alert read-only URI, invalid_at fix, and TTL cache."""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import sqlite3
import sys
import time
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK_PATH = REPO_ROOT / "hooks" / "memory-proactive-context.py"


def _load_hook_module():
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    spec = importlib.util.spec_from_file_location("memory_proactive_context_r3", HOOK_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert Path(mod.__file__).resolve() == HOOK_PATH.resolve()
    return mod


def _create_real_kg_facts_db(db_path: Path, total: int = 60, invalid_count: int = 35, superseded_count: int = 5) -> None:
    """Create a DB with real kg_facts schema (invalid_at, superseded_by; NO valid_to)."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE kg_facts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                subject TEXT NOT NULL,
                predicate TEXT NOT NULL,
                object TEXT NOT NULL,
                invalid_at REAL,
                superseded_by INTEGER
            )
            """
        )
        for i in range(total):
            inv = 1700000000.0 + i if i < invalid_count else None
            sup = (i + 1) if invalid_count <= i < (invalid_count + superseded_count) else None
            conn.execute(
                "INSERT INTO kg_facts (subject, predicate, object, invalid_at, superseded_by) VALUES (?, ?, ?, ?, ?)",
                (f"subj_{i}", "rel", f"obj_{i}", inv, sup),
            )
        conn.commit()
    finally:
        conn.close()


def test_real_schema_prints_alert_without_warnings(tmp_path: Path, monkeypatch, capsys, caplog):
    hook = _load_hook_module()
    local_mem = tmp_path / "local_mem"
    data_dir = tmp_path / "data"
    db_path = local_mem / "memory.db"
    _create_real_kg_facts_db(db_path, total=60, invalid_count=30, superseded_count=6)

    monkeypatch.setenv("MEMORY_DATA_DIR", str(data_dir))
    monkeypatch.setenv("MEMORY_TEMPORAL_KG", "1")
    monkeypatch.setattr(hook, "get_memory_paths", lambda: (tmp_path, local_mem, data_dir))

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        hook._temporal_kg_alert()

    out = capsys.readouterr().out
    assert "TEMPORAL-KG WARNING" in out
    assert "36/60 kg_facts (60%)" in out
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert warnings == []
    # Cache file written strictly inside MEMORY_DATA_DIR
    cache_file = data_dir / ".temporal_kg_alert_cache.json"
    assert cache_file.exists()


def test_sqlite_connect_spy_ttl_and_mtime_invalidation(tmp_path: Path, monkeypatch, capsys):
    hook = _load_hook_module()
    local_mem = tmp_path / "local_mem"
    data_dir = tmp_path / "data"
    db_path = local_mem / "memory.db"
    _create_real_kg_facts_db(db_path, total=60, invalid_count=40, superseded_count=0)

    monkeypatch.setenv("MEMORY_DATA_DIR", str(data_dir))
    monkeypatch.setenv("MEMORY_TEMPORAL_KG", "1")
    monkeypatch.setattr(hook, "get_memory_paths", lambda: (tmp_path, local_mem, data_dir))

    real_connect = sqlite3.connect
    calls: list[tuple[tuple, dict]] = []

    def spy_connect(*args, **kwargs):
        calls.append((args, kwargs))
        return real_connect(*args, **kwargs)

    with patch.object(sqlite3, "connect", side_effect=spy_connect):
        # 1. Cold call -> opens SQLite once with ?mode=ro and uri=True
        hook._temporal_kg_alert()
        assert len(calls) == 1
        assert calls[0][0][0].endswith("?mode=ro")
        assert calls[0][1].get("uri") is True
        assert calls[0][1].get("timeout") == 1.0
        assert "TEMPORAL-KG WARNING" in capsys.readouterr().out

        # 2. Warm call inside TTL with unchanged mtime/size -> 0 extra opens
        hook._temporal_kg_alert()
        assert len(calls) == 1
        assert "TEMPORAL-KG WARNING" in capsys.readouterr().out

        # 3. Change DB mtime -> triggers re-query (total == 2)
        st = db_path.stat()
        os.utime(db_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        hook._temporal_kg_alert()
        assert len(calls) == 2

        # 4. Expire TTL in cache file -> triggers re-query (total == 3)
        cache_file = data_dir / ".temporal_kg_alert_cache.json"
        cache_data = json.loads(cache_file.read_text())
        for entry in cache_data.values():
            entry["ts"] = time.time() - hook._TEMPORAL_KG_CACHE_TTL_S - 5.0
        cache_file.write_text(json.dumps(cache_data))
        hook._temporal_kg_alert()
        assert len(calls) == 3


def test_db_path_with_spaces_and_hash_opens_read_only(tmp_path: Path, monkeypatch, capsys):
    hook = _load_hook_module()
    local_mem = tmp_path / "dir with space #1"
    data_dir = tmp_path / "cache dir #2"
    db_path = local_mem / "memory.db"
    _create_real_kg_facts_db(db_path, total=55, invalid_count=35, superseded_count=0)

    before_bytes = db_path.read_bytes()
    before_files = sorted(p.name for p in local_mem.iterdir())

    monkeypatch.setenv("MEMORY_DATA_DIR", str(data_dir))
    monkeypatch.setenv("MEMORY_TEMPORAL_KG", "1")
    monkeypatch.setattr(hook, "get_memory_paths", lambda: (tmp_path, local_mem, data_dir))

    hook._temporal_kg_alert()
    out = capsys.readouterr().out
    assert "TEMPORAL-KG WARNING" in out
    assert "35/55" in out
    assert db_path.read_bytes() == before_bytes
    assert sorted(p.name for p in local_mem.iterdir()) == before_files


def test_missing_kg_facts_table_fails_open(tmp_path: Path, monkeypatch, capsys, caplog):
    hook = _load_hook_module()
    local_mem = tmp_path / "local_mem"
    data_dir = tmp_path / "data"
    local_mem.mkdir(parents=True, exist_ok=True)
    db_path = local_mem / "memory.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE other_table (id INTEGER PRIMARY KEY)")
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setenv("MEMORY_DATA_DIR", str(data_dir))
    monkeypatch.setenv("MEMORY_TEMPORAL_KG", "1")
    monkeypatch.setattr(hook, "get_memory_paths", lambda: (tmp_path, local_mem, data_dir))

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        hook._temporal_kg_alert()

    assert capsys.readouterr().out == ""
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


def test_save_file_cache_atomic_replace_and_cleanup_on_error(tmp_path: Path, monkeypatch):
    hook = _load_hook_module()
    cache_file = tmp_path / ".temporal_kg_alert_cache.json"
    hook._save_file_cache(cache_file, {"k": {"ts": 1.0}})
    assert json.loads(cache_file.read_text()) == {"k": {"ts": 1.0}}
    assert list(tmp_path.glob("*.tmp")) == []

    def _boom(_src, _dst):
        raise OSError("replace failed")

    monkeypatch.setattr(hook.os, "replace", _boom)
    hook._save_file_cache(cache_file, {"k": {"ts": 2.0}})
    assert json.loads(cache_file.read_text()) == {"k": {"ts": 1.0}}
    assert list(tmp_path.glob("*.tmp")) == []


def test_transient_database_locked_does_not_negative_cache(tmp_path: Path, monkeypatch):
    hook = _load_hook_module()
    local_mem = tmp_path / "local_mem"
    data_dir = tmp_path / "data"
    db_path = local_mem / "memory.db"
    _create_real_kg_facts_db(db_path, total=60, invalid_count=40, superseded_count=0)

    monkeypatch.setenv("MEMORY_DATA_DIR", str(data_dir))
    monkeypatch.setenv("MEMORY_TEMPORAL_KG", "1")
    monkeypatch.setattr(hook, "get_memory_paths", lambda: (tmp_path, local_mem, data_dir))

    class _LockedConn:
        def execute(self, *_a, **_kw):
            raise sqlite3.OperationalError("database is locked")

        def close(self):
            pass

    with patch.object(sqlite3, "connect", return_value=_LockedConn()):
        hook._temporal_kg_alert()

    cache_file = data_dir / ".temporal_kg_alert_cache.json"
    assert not cache_file.exists()


def test_corrupted_ts_entries_evict_cleanly_without_type_error(tmp_path: Path, monkeypatch):
    hook = _load_hook_module()
    local_mem = tmp_path / "local_mem"
    data_dir = tmp_path / "data"
    db_path = local_mem / "memory.db"
    _create_real_kg_facts_db(db_path, total=10, invalid_count=1, superseded_count=0)
    data_dir.mkdir(parents=True, exist_ok=True)
    cache_file = data_dir / ".temporal_kg_alert_cache.json"

    corrupted = {f"db_{i}": {"ts": 1000.0 + i} for i in range(16)}
    corrupted["bad_none"] = {"ts": None}
    corrupted["bad_str"] = {"ts": "bad"}
    corrupted["bad_bool"] = {"ts": True}
    corrupted["bad_inf"] = {"ts": float("inf")}
    cache_file.write_text(json.dumps(corrupted))

    monkeypatch.setenv("MEMORY_DATA_DIR", str(data_dir))
    monkeypatch.setenv("MEMORY_TEMPORAL_KG", "1")
    monkeypatch.setattr(hook, "get_memory_paths", lambda: (tmp_path, local_mem, data_dir))

    hook._temporal_kg_alert()
    saved = json.loads(cache_file.read_text())
    assert len(saved) <= hook._TEMPORAL_KG_CACHE_MAX_ENTRIES
    assert str(db_path.resolve()) in saved
