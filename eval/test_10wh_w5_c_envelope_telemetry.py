"""Tests for 10WH AM Wave-5 Lane C (W5-C):
1. search/phases/envelope.py:
   - Eliminates redundant SELECT 1 FROM tenant_memories LIMIT 0 probe while
     failing closed on non-missing-view OperationalErrors and never caching
     stale negative results across DB swaps or connection reuse.
   - Fast-paths trivial JSON values (None, "", "[]", "{}") with fresh mutable
     containers per item and 100% output parity.
2. search/phases/telemetry.py:
   - Bounded TTL + LRU + flush/OSError invalidation on _realpath_cache while
     always capturing a fresh st_ino for immediate DB replacement detection.
   - Empty-buffer flush skips Path.resolve(); non-empty flush avoids double stat.
   - _enqueue_batch single-lock batching parity and _record_search_phase_latencies batching.
3. search/scoring.py:
   - Bounded @lru_cache(maxsize=2048) _parse_timestamp_str helper with exact
     parity across valid/invalid/tz-aware/naive/non-string inputs and cache clearing.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

WORKTREE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(WORKTREE))

from infra.db import _setup_tenant_view
from search import scoring
from search.phases import envelope, telemetry


def _reference_build_items(
    db: sqlite3.Connection,
    results_to_display: list,
) -> tuple[list, dict]:
    """Exact pre-W5-C reference logic for _build_result_items."""
    result_items = []
    result_ids = [r[0] for r in results_to_display]
    backlinks_map: dict = {}
    category_map: dict = {}
    if result_ids:
        ph = ",".join("?" * len(result_ids))
        for row in db.execute(
            f"""
            SELECT target_id, source_id FROM backlinks WHERE target_id IN ({ph})
            UNION ALL
            SELECT source_id, target_id FROM backlinks WHERE source_id IN ({ph})
            """,
            result_ids + result_ids,
        ).fetchall():
            backlinks_map.setdefault(row[0], []).append(row[1])
        cat_table = "tenant_memories"
        try:
            db.execute("SELECT 1 FROM tenant_memories LIMIT 0")
        except Exception:
            cat_table = "memories"
        for row in db.execute(
            f"SELECT id, category FROM {cat_table} WHERE id IN ({ph})",
            result_ids,
        ).fetchall():
            category_map[row[0]] = row[1]
    for r in results_to_display:
        (
            note_id,
            content,
            source_file,
            tags_json,
            created,
            rank,
            final_score,
            fitness_score,
            importance_val,
            pinned,
        ) = r[:10]
        last_accessed = r[10] if len(r) > 10 else None
        metadata_json = r[11] if len(r) > 11 else None
        supersedes = r[12] if len(r) > 12 else None
        try:
            tags = json.loads(tags_json) if tags_json else []
        except (json.JSONDecodeError, TypeError):
            tags = []
        backlinks = backlinks_map.get(note_id, [])
        auto_summary = None
        meta = None
        if metadata_json:
            try:
                meta = (
                    json.loads(metadata_json)
                    if isinstance(metadata_json, str)
                    else metadata_json
                )
                if meta and meta.get("auto_summary"):
                    auto_summary = meta["auto_summary"]
            except (json.JSONDecodeError, TypeError, AttributeError):
                pass
        result_items.append(
            {
                "id": note_id,
                "content": content,
                "source_file": source_file,
                "tags": tags,
                "created": created,
                "created_at": created,
                "rank": rank,
                "final_score": final_score,
                "fitness_score": fitness_score,
                "importance": importance_val,
                "pinned": pinned,
                "backlinks": backlinks,
                "last_accessed": last_accessed,
                "metadata": meta if meta is not None else {},
                "summary": auto_summary,
                "category": category_map.get(note_id),
                "supersedes": supersedes,
            }
        )
    return result_items, backlinks_map


def _reference_parse_timestamp(val: object) -> int:
    """Exact pre-W5-C reference logic for _parse_timestamp."""
    if val is None:
        return 0
    if isinstance(val, (int, float)):
        return int(val)
    try:
        return int(val)  # type: ignore[arg-type,call-overload]
    except (ValueError, TypeError):
        try:
            return int(datetime.fromisoformat(str(val)).timestamp())
        except Exception:
            return 0


def _make_memory_db(db_path: Path, *, with_tenant_view: bool = False) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE memories (
            id TEXT PRIMARY KEY,
            content TEXT,
            source_file TEXT,
            tags TEXT,
            created_at TEXT,
            updated_at TEXT,
            observed_at TEXT,
            deleted_at TEXT,
            fitness_score REAL DEFAULT 0.5,
            importance INTEGER DEFAULT 3,
            pinned INTEGER DEFAULT 0,
            last_accessed TEXT,
            metadata TEXT,
            category TEXT,
            access_count INTEGER DEFAULT 0,
            score REAL DEFAULT 0.0,
            tenant_id TEXT DEFAULT 'default',
            agent_id TEXT DEFAULT 'default',
            namespace TEXT DEFAULT 'default',
            supersedes TEXT,
            valid_from TEXT,
            valid_to TEXT,
            confidence REAL DEFAULT 1.0,
            embedding_model TEXT,
            inception_fingerprint TEXT,
            forget_score REAL,
            is_entailed INTEGER DEFAULT 0,
            source TEXT
        )
        """
    )
    conn.execute(
        "CREATE TABLE backlinks (source_id TEXT, target_id TEXT)"
    )
    conn.execute(
        "INSERT INTO memories (id, content, source_file, category, tenant_id) "
        "VALUES ('m1', 'c1', 'a.md', 'lessons', 'default'), "
        "('m2', 'c2', 'b.md', 'decisions', 'default'), "
        "('m3', 'c3', 'c.md', 'secret', 'other_tenant')"
    )
    conn.execute("INSERT INTO backlinks (source_id, target_id) VALUES ('m1', 'm2')")
    conn.commit()
    if with_tenant_view:
        _setup_tenant_view(conn, "default")
    return conn


class TestEnvelopeBuildResultItems:
    def test_exact_parity_across_json_and_row_edge_cases(self, tmp_path: Path) -> None:
        conn = _make_memory_db(tmp_path / "env.db", with_tenant_view=True)
        try:
            rows: list[tuple[object, ...]] = [
                # Row length 10 (no last_accessed/metadata/supersedes)
                ("m1", "c1", "a.md", None, "2026-01-01T00:00:00", -1.0, 0.9, 0.7, 4, 1),
                # Empty strings
                ("m2", "c2", "b.md", "", "2026-01-02T00:00:00", -2.0, 0.8, 0.6, 3, 0, "la2", "", "sup1"),
                # Trivial JSON strings "[]" / "{}"
                ("m3", "c3", "c.md", "[]", "2026-01-03T00:00:00", -3.0, 0.7, 0.5, 2, 0, None, "{}", None),
                # Swapped trivial JSON "{}" / "[]"
                ("m4", "c4", "d.md", "{}", "2026-01-04T00:00:00", -4.0, 0.6, 0.4, 1, 0, None, "[]"),
                # Bytes trivial and non-trivial tags
                ("m5", "c5", "e.md", b"[]", "2026-01-05T00:00:00", -5.0, 0.5, 0.3, 3, 0, None, b'{"auto_summary":"ignored"}', None),
                ("m6", "c6", "f.md", b"{}", "2026-01-06T00:00:00", -6.0, 0.4, 0.2, 3, 0, None, b"[]", None),
                ("m7", "c7", "g.md", b'["Redis","Cache"]', "2026-01-07T00:00:00", -7.0, 0.3, 0.1, 3, 0, None, "null", None),
                # Non-trivial valid JSON with auto_summary
                ("m8", "c8", "h.md", '["perf","db"]', "2026-01-08T00:00:00", -8.0, 0.2, 0.8, 5, 1, "la8", '{"auto_summary":"sum","x":1}', "s8"),
                # Falsy auto_summary
                ("m9", "c9", "i.md", '["tag"]', "2026-01-09T00:00:00", -9.0, 0.1, 0.8, 3, 0, None, '{"auto_summary":""}', None),
                # List metadata string
                ("m10", "c10", "j.md", "not-json", "2026-01-10T00:00:00", -1.5, 0.5, 0.5, 3, 0, None, "[1, 2]", None),
                # Dict metadata already parsed
                ("m11", "c11", "k.md", 12345, "2026-01-11T00:00:00", -1.2, 0.5, 0.5, 3, 0, None, {"auto_summary": "dict-sum"}, None),
                # Invalid JSON metadata
                ("m12", "c12", "l.md", '["ok"]', "2026-01-12T00:00:00", -1.1, 0.5, 0.5, 3, 0, None, "{bad", None),
                # Row length 11
                ("m13", "c13", "m.md", " [] ", "2026-01-13T00:00:00", -1.0, 0.5, 0.5, 3, 0, "la13"),
                # Empty containers already passed as Python objects
                ("m14", "c14", "n.md", {}, "2026-01-14T00:00:00", -1.0, 0.5, 0.5, 3, 0, None, [], None),
                # Exotic non-SQLite types: memoryview tags + metadata whose .get raises TypeError
                ("m15", "c15", "o.md", memoryview(b"{}"), "2026-01-15T00:00:00", -1.0, 0.5, 0.5, 3, 0, None, type("_BadMeta", (), {"get": staticmethod(lambda _k: (_ for _ in ()).throw(TypeError("bad get")))})(), None),
            ]
            expected_items, expected_bl = _reference_build_items(conn, rows)
            got_items, got_out, got_bl = envelope._build_result_items(
                db=conn,
                results_to_display=rows,
                query="test",
                rerank=True,
                db_path=None,
                _format_output=False,
                _enrich=False,
            )
            assert got_out == []
            assert got_bl == expected_bl
            assert got_items == expected_items
            # Note: m3 belongs to other_tenant, so tenant_memories hides its category
            by_id = {it["id"]: it for it in got_items}
            assert by_id["m1"]["category"] == "lessons"
            assert by_id["m2"]["category"] == "decisions"
            assert by_id["m3"]["category"] is None
        finally:
            conn.close()

    def test_fast_path_skips_json_loads_and_returns_fresh_mutable_containers(
        self, tmp_path: Path
    ) -> None:
        conn = _make_memory_db(tmp_path / "mut.db", with_tenant_view=True)
        try:
            rows: list[tuple[object, ...]] = [
                ("m1", "c1", "a.md", "[]", "t", -1.0, 0.9, 0.5, 3, 0, None, "{}", None),
                ("m2", "c2", "b.md", "[]", "t", -1.0, 0.8, 0.5, 3, 0, None, "{}", None),
                ("m_none_1", "c3", "c.md", None, "t", -1.0, 0.7, 0.5, 3, 0, None, None, None),
                ("m_none_2", "c4", "d.md", "", "t", -1.0, 0.6, 0.5, 3, 0, None, "", None),
                ("m_swap_1", "c5", "e.md", "{}", "t", -1.0, 0.5, 0.5, 3, 0, None, "[]", None),
                ("m_swap_2", "c6", "f.md", "{}", "t", -1.0, 0.4, 0.5, 3, 0, None, "[]", None),
            ]
            with patch("search.phases.envelope.json.loads", wraps=json.loads) as mock_loads:
                items, _, _ = envelope._build_result_items(
                    db=conn,
                    results_to_display=rows,
                    query="q",
                    rerank=True,
                    _format_output=False,
                    _enrich=False,
                )
            assert mock_loads.call_count == 0

            # Mutate first items and verify siblings are completely isolated
            items[0]["tags"].append("mutated")
            items[0]["metadata"]["mutated"] = True
            items[2]["backlinks"].append("ghost")
            items[4]["tags"]["k"] = "v"
            items[4]["metadata"].append("x")

            assert items[1]["tags"] == []
            assert items[1]["metadata"] == {}
            assert items[3]["tags"] == []
            assert items[3]["metadata"] == {}
            assert items[3]["backlinks"] == []
            assert items[5]["tags"] == {}
            assert items[5]["metadata"] == []
            assert items[0]["tags"] is not items[1]["tags"]
            assert items[0]["metadata"] is not items[1]["metadata"]
        finally:
            conn.close()

    def test_no_limit0_probe_and_operational_error_fallback_or_fail_closed(
        self, tmp_path: Path
    ) -> None:
        executed_sql: list[str] = []

        class _RecordingConn:
            def __init__(self, real: sqlite3.Connection, override_error: Exception | None = None) -> None:
                self._real = real
                self._override_error = override_error

            def execute(self, sql: str, params=()):
                executed_sql.append(sql)
                if self._override_error is not None and "tenant_memories" in sql:
                    raise self._override_error
                return self._real.execute(sql, params)

        rows = [("m1", "c1", "a.md", "[]", "t", -1.0, 0.9, 0.5, 3, 0)]

        # 1. With tenant_memories view: ZERO LIMIT 0 probe queries
        conn_with = _make_memory_db(tmp_path / "with_view.db", with_tenant_view=True)
        try:
            executed_sql.clear()
            items, _, _ = envelope._build_result_items(
                db=_RecordingConn(conn_with),  # type: ignore[arg-type]
                results_to_display=rows,
                query="q",
                rerank=True,
                _format_output=False,
                _enrich=False,
            )
            assert items[0]["category"] == "lessons"
            assert not any("LIMIT 0" in s for s in executed_sql)
            assert sum("FROM tenant_memories" in s for s in executed_sql) == 1
            assert not any("FROM memories" in s for s in executed_sql)
        finally:
            conn_with.close()

        # 2. Without tenant_memories view: falls back cleanly to memories
        conn_no = _make_memory_db(tmp_path / "no_view.db", with_tenant_view=False)
        try:
            executed_sql.clear()
            items, _, _ = envelope._build_result_items(
                db=_RecordingConn(conn_no),  # type: ignore[arg-type]
                results_to_display=rows,
                query="q",
                rerank=True,
                _format_output=False,
                _enrich=False,
            )
            assert items[0]["category"] == "lessons"
            assert not any("LIMIT 0" in s for s in executed_sql)
            assert any("FROM memories" in s for s in executed_sql)
        finally:
            conn_no.close()

        # 3. Close + recreate DB WITH tenant_memories at same path: no stale negative entry
        reused_path = tmp_path / "no_view.db"
        conn_reopen = sqlite3.connect(str(reused_path))
        try:
            _setup_tenant_view(conn_reopen, "default")
            executed_sql.clear()
            items, _, _ = envelope._build_result_items(
                db=_RecordingConn(conn_reopen),  # type: ignore[arg-type]
                results_to_display=[
                    ("m1", "c1", "a.md", "[]", "t", -1.0, 0.9, 0.5, 3, 0),
                    ("m3", "c3", "c.md", "[]", "t", -1.0, 0.8, 0.5, 3, 0),
                ],
                query="q",
                rerank=True,
                _format_output=False,
                _enrich=False,
            )
            by_id = {it["id"]: it for it in items}
            assert by_id["m1"]["category"] == "lessons"
            assert by_id["m3"]["category"] is None
            assert not any("FROM memories" in s for s in executed_sql)
        finally:
            conn_reopen.close()

        # 4. Non-missing-view OperationalError MUST fail closed (never fall back to unfiltered memories)
        conn_err = _make_memory_db(tmp_path / "err_view.db", with_tenant_view=True)
        try:
            for err in (
                sqlite3.OperationalError("database is locked"),
                sqlite3.OperationalError("no such column: category"),
                sqlite3.OperationalError("no such table: main.other"),
            ):
                executed_sql.clear()
                items, _, _ = envelope._build_result_items(
                    db=_RecordingConn(conn_err, override_error=err),  # type: ignore[arg-type]
                    results_to_display=rows,
                    query="q",
                    rerank=True,
                    _format_output=False,
                    _enrich=False,
                )
                assert items[0]["category"] is None
                assert not any("FROM memories" in s for s in executed_sql)
        finally:
            conn_err.close()


def _init_telemetry_tables(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE IF NOT EXISTS memory_ctr_feedback ("
        "query_id TEXT, id TEXT, returned_at REAL, source TEXT, ranking_params TEXT, "
        "PRIMARY KEY(query_id, id))"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS memory_search_interaction ("
        "query_id TEXT, memory_id TEXT, action TEXT, tenant_id TEXT, rank INTEGER, query_type TEXT, "
        "ts REAL DEFAULT 0, PRIMARY KEY(query_id, memory_id, action))"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS search_phase_stats ("
        "query_id TEXT, phase_name TEXT, latency_ms REAL, created_at REAL)"
    )
    conn.commit()
    conn.close()


class TestTelemetryPathCacheAndBatching:
    def test_realpath_ttl_expiry_and_size_cap(self, tmp_path: Path) -> None:
        telemetry.clear_path_inode_cache()
        db_path = tmp_path / "a.db"
        db_path.write_bytes(b"")

        clock = [100.0]
        orig_resolve = Path.resolve
        resolve_calls = 0

        def _counting_resolve(self: Path, *args: object, **kwargs: object) -> Path:
            nonlocal resolve_calls
            resolve_calls += 1
            return orig_resolve(self, *args, **kwargs)  # type: ignore[arg-type]

        with patch.object(telemetry.time, "monotonic", side_effect=lambda: clock[0]):
            with patch.object(telemetry.Path, "resolve", _counting_resolve):
                # Hit within TTL
                r1 = telemetry._resolve_path_and_inode(db_path)
                clock[0] = 102.0
                r2 = telemetry._resolve_path_and_inode(db_path)
                assert r1 == r2
                assert resolve_calls == 1

                # Expiry triggers re-resolve
                clock[0] = 100.0 + telemetry._REALPATH_CACHE_TTL_SEC + 0.1
                r3 = telemetry._resolve_path_and_inode(db_path)
                assert r3 == r1
                assert resolve_calls == 2

        # Size cap enforcement
        telemetry.clear_path_inode_cache()
        with patch.object(telemetry, "_REALPATH_CACHE_MAX", 4):
            for i in range(10):
                p = tmp_path / f"db_{i}.db"
                p.write_bytes(b"")
                telemetry._resolve_path_and_inode(p)
            with telemetry._path_inode_lock:
                assert len(telemetry._realpath_cache) == 4
                assert os.path.abspath(str(tmp_path / "db_0.db")) not in telemetry._realpath_cache
                assert os.path.abspath(str(tmp_path / "db_9.db")) in telemetry._realpath_cache

    def test_symlink_replacement_and_deletion_invalidation(self, tmp_path: Path) -> None:
        telemetry.clear_path_inode_cache()
        db1 = tmp_path / "target1.db"
        db2 = tmp_path / "target2.db"
        _init_telemetry_tables(db1)
        _init_telemetry_tables(db2)
        link = tmp_path / "active.db"
        link.symlink_to(db1)

        r1, ino1 = telemetry._resolve_path_and_inode(link)
        assert r1 == str(db1.resolve())
        assert ino1 == os.stat(db1).st_ino

        # Case A: symlink swapped while old target is deleted -> immediate re-resolve
        link.unlink()
        link.symlink_to(db2)
        db1.unlink()
        r2, ino2 = telemetry._resolve_path_and_inode(link)
        assert r2 == str(db2.resolve())
        assert ino2 == os.stat(db2).st_ino

        # Case B: symlink swapped while old target stays live -> detected IMMEDIATELY
        # without requiring flush_telemetry_buffer() (prevents cross-DB misrouting).
        db3 = tmp_path / "target3.db"
        _init_telemetry_tables(db3)
        link.unlink()
        link.symlink_to(db3)
        r3, ino3 = telemetry._resolve_path_and_inode(link)
        assert r3 == str(db3.resolve())
        assert ino3 == os.stat(db3).st_ino

        # Case B2: flush_telemetry_buffer(real_path) invalidates cached symlink alias,
        # and flush_telemetry_buffer("") clears the entire cache.
        telemetry.flush_telemetry_buffer(db3)
        with telemetry._path_inode_lock:
            assert os.path.abspath(str(link)) not in telemetry._realpath_cache
        telemetry._resolve_path_and_inode(link)
        telemetry.flush_telemetry_buffer("")
        with telemetry._path_inode_lock:
            assert len(telemetry._realpath_cache) == 0

        # Case C: deleted DB returns None and is NOT cached negatively
        db3.unlink()
        link.unlink()
        _, ino_gone = telemetry._resolve_path_and_inode(link)
        assert ino_gone is None
        with telemetry._path_inode_lock:
            assert os.path.abspath(str(link)) not in telemetry._realpath_cache

    def test_realpath_cache_generation_toctou_and_no_fallback_cache(self, tmp_path: Path) -> None:
        telemetry.clear_path_inode_cache()
        db_path = tmp_path / "gen.db"
        _init_telemetry_tables(db_path)

        # 1. Failed Path.resolve() (OSError) must NOT cache the fallback abs_key
        with patch.object(telemetry.Path, "resolve", side_effect=OSError("eloop")):
            resolved, ino = telemetry._resolve_path_and_inode(db_path)
        assert resolved == os.path.abspath(str(db_path))
        assert ino == os.stat(db_path).st_ino
        with telemetry._path_inode_lock:
            assert os.path.abspath(str(db_path)) not in telemetry._realpath_cache

        # 2. Concurrent invalidation during Path.resolve() blocks stale cache write-back
        orig_resolve = Path.resolve

        def _racy_resolve(self: Path, *args: object, **kwargs: object) -> Path:
            telemetry.clear_path_inode_cache()
            return orig_resolve(self, *args, **kwargs)  # type: ignore[arg-type]

        with patch.object(telemetry.Path, "resolve", _racy_resolve):
            telemetry._resolve_path_and_inode(db_path)
        with telemetry._path_inode_lock:
            assert os.path.abspath(str(db_path)) not in telemetry._realpath_cache

        # 3. Cross-device (st_dev) change with identical st_ino invalidates immediately
        r_first, ino_first = telemetry._resolve_path_and_inode(db_path)
        assert ino_first is not None
        orig_stat = os.stat
        fake_st = os.stat_result((0o100644, ino_first, 999999, 1, 0, 0, 0, 0, 0, 0))
        res_calls = 0
        stat_injected = False
        target_paths = {os.path.abspath(str(db_path)), r_first}

        def _fake_stat(p, *a, **kw):
            nonlocal stat_injected
            if not stat_injected and str(p) in target_paths:
                stat_injected = True
                return fake_st
            return orig_stat(p, *a, **kw)

        def _counting_resolve_dev(self: Path, strict: bool = False) -> Path:
            nonlocal res_calls
            res_calls += 1
            return orig_resolve(self, strict=strict)

        with patch.object(telemetry.os, "stat", side_effect=_fake_stat):
            with patch.object(telemetry.Path, "resolve", _counting_resolve_dev):
                r_second, ino_second = telemetry._resolve_path_and_inode(db_path)
        assert stat_injected
        assert res_calls == 1
        assert r_second == r_first
        assert ino_second == ino_first

        # 4. OSError in Path.resolve() during flush_telemetry_buffer falls back safely
        telemetry._enqueue_batch(
            [("phase_stats", ("q-err", "fts", 1.0, 100.0))],
            str(db_path),
            "default",
        )
        with patch.object(telemetry.Path, "resolve", side_effect=OSError("bad link")):
            assert telemetry.flush_telemetry_buffer(db_path) == 1

    def test_nonexistent_paths_do_not_evict_valid_cache_entries(self, tmp_path: Path) -> None:
        telemetry.clear_path_inode_cache()
        with patch.object(telemetry, "_REALPATH_CACHE_MAX", 2):
            live_a = tmp_path / "live_a.db"
            live_b = tmp_path / "live_b.db"
            _init_telemetry_tables(live_a)
            _init_telemetry_tables(live_b)
            telemetry._resolve_path_and_inode(live_a)
            telemetry._resolve_path_and_inode(live_b)

            # Probing nonexistent paths must return inode=None and NOT evict live entries
            for i in range(5):
                missing = tmp_path / f"missing_{i}.db"
                _, ino = telemetry._resolve_path_and_inode(missing)
                assert ino is None

            with telemetry._path_inode_lock:
                assert os.path.abspath(str(live_a)) in telemetry._realpath_cache
                assert os.path.abspath(str(live_b)) in telemetry._realpath_cache
                assert len(telemetry._realpath_cache) == 2

    def test_empty_flush_skips_resolve_and_nonempty_stats_once(self, tmp_path: Path) -> None:
        telemetry.flush_telemetry_buffer()
        db_path = tmp_path / "flush.db"
        _init_telemetry_tables(db_path)

        orig_resolve = Path.resolve
        empty_resolve_calls = 0

        def _counting_resolve(self: Path, *args: object, **kwargs: object) -> Path:
            nonlocal empty_resolve_calls
            empty_resolve_calls += 1
            return orig_resolve(self, *args, **kwargs)  # type: ignore[arg-type]

        with patch.object(telemetry.Path, "resolve", _counting_resolve):
            assert telemetry.flush_telemetry_buffer(db_path) == 0
            assert empty_resolve_calls == 0

        telemetry._enqueue_batch(
            [("phase_stats", ("qf", "fts", 1.5, 123.0))],
            str(db_path),
            "default",
        )
        orig_stat = os.stat
        target_resolved = str(db_path.resolve())
        stat_count = 0

        def count_stat(p, *a, **kw):
            nonlocal stat_count
            if str(p) == target_resolved:
                stat_count += 1
            return orig_stat(p, *a, **kw)

        with patch.object(telemetry.os, "stat", side_effect=count_stat):
            flushed = telemetry.flush_telemetry_buffer(db_path)
        assert flushed == 1
        assert stat_count == 1

    def test_flush_cold_cache_missing_deleted_and_broken_symlink_under_symlinked_dir(
        self, tmp_path: Path
    ) -> None:
        """Cold-cache flush matches symlinked-parent keys for deleted, missing, and broken-symlink DBs."""
        real_dir = tmp_path / "real_dir"
        real_dir.mkdir()
        link_dir = tmp_path / "link_dir"
        link_dir.symlink_to(real_dir)

        # 1. Deleted DB under symlinked parent dir after cache clear
        deleted_db = link_dir / "deleted.db"
        _init_telemetry_tables(deleted_db)
        telemetry.flush_telemetry_buffer()
        telemetry.clear_path_inode_cache()
        telemetry._enqueue_batch(
            [("phase_stats", ("qd", "fts", 1.0, 100.0))],
            str(deleted_db),
            "default",
        )
        assert telemetry.get_buffered_count() == 1
        deleted_db.unlink()
        telemetry.clear_path_inode_cache()
        assert telemetry.flush_telemetry_buffer(deleted_db) == 0
        assert telemetry.get_buffered_count() == 0

        # 2. Never-existed DB under symlinked parent dir (never cached by _resolve_path_and_inode)
        missing_db = link_dir / "never_existed.db"
        telemetry._enqueue_batch(
            [("phase_stats", ("qm", "fts", 1.0, 100.0))],
            str(missing_db),
            "default",
        )
        assert telemetry.get_buffered_count() == 1
        telemetry.clear_path_inode_cache()
        assert telemetry.flush_telemetry_buffer(missing_db) == 0
        assert telemetry.get_buffered_count() == 0

        # 3. Broken symlink (target unlinked) under symlinked parent dir after cache clear
        target_db = real_dir / "gone_target.db"
        _init_telemetry_tables(target_db)
        broken_link = link_dir / "broken.db"
        broken_link.symlink_to(target_db)
        telemetry._enqueue_batch(
            [("phase_stats", ("qb", "fts", 1.0, 100.0))],
            str(broken_link),
            "default",
        )
        assert telemetry.get_buffered_count() == 1
        target_db.unlink()
        telemetry.clear_path_inode_cache()
        assert telemetry.flush_telemetry_buffer(broken_link) == 0
        assert telemetry.get_buffered_count() == 0

    def test_enqueue_batch_parity_and_phase_latency_batching(self, tmp_path: Path) -> None:
        telemetry.flush_telemetry_buffer()
        telemetry.clear_path_inode_cache()
        db_path = tmp_path / "batch.db"
        _init_telemetry_tables(db_path)

        # Empty batch is a no-op
        telemetry._enqueue_batch([], str(db_path), "default")
        assert telemetry.get_buffered_count() == 0

        # Parity with individual _enqueue + flush round-trip
        records = [
            ("phase_stats", ("q1", "p1", 1.1, 100.0)),
            ("phase_stats", ("q1", "p2", 2.2, 100.0)),
            ("phase_stats", ("q1", "p3", 3.3, 100.0)),
        ]
        with patch.object(
            telemetry, "_resolve_path_and_inode", wraps=telemetry._resolve_path_and_inode
        ) as mock_res:
            telemetry._enqueue_batch(records, str(db_path), "default")
            assert mock_res.call_count == 1
        assert telemetry.get_buffered_count() == 3
        assert telemetry.flush_telemetry_buffer(db_path) == 3

        conn = sqlite3.connect(str(db_path))
        try:
            got = conn.execute(
                "SELECT query_id, phase_name, latency_ms FROM search_phase_stats ORDER BY phase_name"
            ).fetchall()
            assert got == [("q1", "p1", 1.1), ("q1", "p2", 2.2), ("q1", "p3", 3.3)]
        finally:
            conn.close()

        # _record_search_phase_latencies uses _enqueue_batch once per search
        with patch.object(
            telemetry, "_enqueue_batch", wraps=telemetry._enqueue_batch
        ) as mock_batch:
            telemetry._record_search_phase_latencies(
                db=None,
                query_id="q2",
                phase_latencies={"a": 1.0, "b": 2.0, "c": 3.0, "d": 4.0},
                db_path=db_path,
                tenant_id="default",
            )
            assert mock_batch.call_count == 1
        assert telemetry.flush_telemetry_buffer(db_path) == 4

    def test_enqueue_batch_overflow_fifo_and_concurrency(self, tmp_path: Path) -> None:
        telemetry.flush_telemetry_buffer()
        db_path = tmp_path / "overflow.db"
        _init_telemetry_tables(db_path)

        max_cap = telemetry._MAX_BUFFER_SIZE
        # Batch larger than ring maxlen drops oldest entries, keeping newest max_cap in FIFO order
        overflow_records = [
            ("phase_stats", (f"ov-{i}", "fts", float(i), 100.0))
            for i in range(max_cap + 25)
        ]
        telemetry._enqueue_batch(overflow_records, str(db_path), "default")
        assert telemetry.get_buffered_count() == max_cap
        assert telemetry.flush_telemetry_buffer(db_path) == max_cap

        conn = sqlite3.connect(str(db_path))
        try:
            qids = [
                row[0]
                for row in conn.execute(
                    "SELECT query_id FROM search_phase_stats ORDER BY rowid"
                ).fetchall()
            ]
            assert qids == [f"ov-{i}" for i in range(25, max_cap + 25)]
        finally:
            conn.close()

        # Concurrent multi-thread _enqueue_batch stays consistent and loses no events under cap
        threads_n = 8
        per_thread = 25
        errors: list[BaseException] = []
        barrier = threading.Barrier(threads_n)

        def _worker(tid: int) -> None:
            try:
                recs = [
                    ("phase_stats", (f"t{tid}-{j}", "vec", float(j), 200.0))
                    for j in range(per_thread)
                ]
                barrier.wait()
                telemetry._enqueue_batch(recs, str(db_path), "default")
            except BaseException as exc:
                errors.append(exc)

        workers = [threading.Thread(target=_worker, args=(i,)) for i in range(threads_n)]
        for w in workers:
            w.start()
        for w in workers:
            w.join()

        assert not errors
        assert telemetry.get_buffered_count() == threads_n * per_thread
        assert telemetry.flush_telemetry_buffer(db_path) == threads_n * per_thread


class TestTimestampParseCache:
    @pytest.mark.parametrize(
        "val",
        [
            None,
            0,
            1700000000,
            1700000000.9,
            True,
            False,
            "1700000000",
            "-42",
            "2026-06-15T12:30:45",
            "2026-06-15T12:30:45+00:00",
            "2026-06-15T12:30:45-05:30",
            "2026-06-15T12:30:45Z",
            "2026-06-15",
            "",
            "not-a-timestamp",
            "2026-13-45T99:99:99",
            datetime(2026, 6, 15, 12, 30, 45),
            datetime(2026, 6, 15, 12, 30, 45, tzinfo=timezone.utc),
            b"1700000000",
            b"bad",
            object(),
        ],
    )
    def test_exact_parity(self, val: object) -> None:
        got = scoring._parse_timestamp(val)
        expected = _reference_parse_timestamp(val)
        assert got == expected
        assert type(got) is int

    def test_lru_cache_hits_and_clear_scoring_caches(self) -> None:
        scoring.clear_scoring_caches()
        info0 = scoring._parse_timestamp_str.cache_info()
        assert info0.maxsize == 2048
        assert info0.currsize == 0

        ts = "2026-05-10T08:15:30+00:00"
        first = scoring._parse_timestamp(ts)
        second = scoring._parse_timestamp(ts)
        third = scoring._parse_timestamp(ts)
        assert first == second == third
        info1 = scoring._parse_timestamp_str.cache_info()
        assert info1.misses == 1
        assert info1.hits == 2

        scoring.clear_scoring_caches()
        info2 = scoring._parse_timestamp_str.cache_info()
        assert info2.currsize == 0
