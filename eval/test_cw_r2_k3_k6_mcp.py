"""Negative fixtures & contract tests for CW-R2 R2-K3 and R2-K6.

R2-K3 (mcp_surface/mcp_verbs.py::memory_note(action="read")):
  - Auth & tenant resolved fail-closed BEFORE open_db is called.
  - Hostile note_id (non-str, blank/whitespace, NUL) rejected with
    INVALID_PARAMS BEFORE open_db is called; NUL bytes stripped on return.
  - Exact PK + tenant + soft-delete lookup via tenant_memories; never imports
    or falls back to search_memories; wrong-note fuzzy matches never win.
  - bool-as-int / non-positive max_content_chars and non-bool full_content
    rejected with INVALID_PARAMS BEFORE open_db is called.
  - CORE_TOOLS inputSchema stays unchanged (verified separately by
    eval/test_core_tools_schema_contract.py).

R2-K6 (mcp_surface/mcp_audit.py::memory_audit & memory_circuit_breaker_status):
  - memory_audit() projects LENGTH/SUBSTR(COALESCE(content, '')) in SQL (never
    selects full content), handles NULL content safely, and caps printed
    never_accessed rows at <=25 with omitted count while preserving total count
    in the header.
  - memory_circuit_breaker_status() rejects bool/out-of-range limit and
    bool/non-finite since_ts locally BEFORE open_db is called.
  - memory_circuit_breaker_status() uses IN ('auto_save_circuit_open',
    'auto_save_circuit_close') with EXPLAIN QUERY PLAN confirming SEARCH (no
    SCAN) and exact {ok, events, summary} JSON keys.
"""

from __future__ import annotations

import ast
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from infra.config import reset_config
from infra.db import open_db
from infra.infrastructure import ErrorCode


def _create_note_db(db_path: Path) -> None:
    """Create a minimal memories + audit table for tests."""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS memories (
                id TEXT PRIMARY KEY,
                content TEXT,
                source_file TEXT DEFAULT '',
                tags TEXT DEFAULT '[]',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                observed_at TEXT NOT NULL DEFAULT '2026-01-01T00:00:00+00:00',
                pinned INTEGER DEFAULT 0,
                importance INTEGER DEFAULT 3,
                tenant_id TEXT DEFAULT 'default',
                deleted_at TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS memory_audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                tool TEXT NOT NULL,
                args TEXT,
                results_count INTEGER DEFAULT 0,
                top1_id TEXT,
                latency_ms REAL DEFAULT 0.0,
                error TEXT,
                request_id TEXT
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_audit_log_tool_ts "
            "ON memory_audit_log(tool, ts)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_audit_log_ts "
            "ON memory_audit_log(ts)"
        )
        conn.commit()
    finally:
        conn.close()


def _insert_note(
    db_path: Path,
    note_id: str,
    content: str | None,
    *,
    tenant_id: str = "default",
    deleted_at: str | None = None,
) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "INSERT INTO memories "
            "(id, content, source_file, tags, created_at, updated_at, "
            " importance, pinned, tenant_id, deleted_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                note_id,
                content,
                f"{note_id}.md",
                '["t1"]',
                "2026-01-01T00:00:00+00:00",
                "2026-01-02T00:00:00+00:00",
                4,
                0,
                tenant_id,
                deleted_at,
            ),
        )
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# R2-K3: memory_note(action="read")
# ---------------------------------------------------------------------------


def test_memory_note_read_never_imports_search_memories() -> None:
    src_path = Path(__file__).resolve().parent.parent / "mcp_surface" / "mcp_verbs.py"
    src_text = src_path.read_text(encoding="utf-8")
    tree = ast.parse(src_text)
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "memory_note":
            body_src = ast.get_source_segment(src_text, node) or ""
            assert "search_memories" not in body_src
            return
    raise AssertionError("memory_note function not found")


def test_memory_note_read_denied_auth_skips_open_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "memory.db"
    _create_note_db(db_path)
    monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
    reset_config()

    from mcp_surface import mcp_verbs

    with (
        mock.patch.object(
            mcp_verbs,
            "_check_authorization",
            return_value="ERROR [AUTHORIZATION_DENIED]: denied",
        ) as auth_mock,
        mock.patch("infra.db.open_db") as open_mock,
    ):
        res = mcp_verbs.memory_note(note_id="lessons/a", action="read")

    auth_mock.assert_called_once_with("search", "memory")
    open_mock.assert_not_called()
    assert ErrorCode.AUTHORIZATION_DENIED.value in res


def test_memory_note_read_denied_tenant_skips_open_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "memory.db"
    _create_note_db(db_path)
    monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
    monkeypatch.setenv("MEMORY_AUTH_MODE", "closed")
    monkeypatch.delenv("MEMORY_TENANT_ID", raising=False)
    monkeypatch.delenv("MEMORY_CRON_TENANT_ID", raising=False)
    reset_config()

    from agent_context import clear_agent
    from mcp_surface import mcp_verbs

    clear_agent()
    try:
        with (
            mock.patch.object(mcp_verbs, "_check_authorization", return_value=None),
            mock.patch("infra.db.open_db") as open_mock,
        ):
            res = mcp_verbs.memory_note(
                note_id="lessons/a", action="read", tenant_id=""
            )
    finally:
        reset_config()

    open_mock.assert_not_called()
    assert ErrorCode.AUTHORIZATION_DENIED.value in res


@pytest.mark.parametrize(
    "bad_note_id",
    [None, 123, True, "", "   ", "\t\n", "lessons/a\x00b"],
)
def test_memory_note_read_rejects_hostile_note_id_before_open_db(
    bad_note_id: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "memory.db"
    _create_note_db(db_path)
    monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
    reset_config()

    from mcp_surface import mcp_verbs

    call_fn: Any = mcp_verbs.memory_note
    with (
        mock.patch.object(mcp_verbs, "_check_authorization", return_value=None),
        mock.patch("infra.db.open_db") as open_mock,
    ):
        res = call_fn(note_id=bad_note_id, action="read")

    open_mock.assert_not_called()
    assert ErrorCode.INVALID_PARAMS.value in res


@pytest.mark.parametrize(
    "extra_kwargs",
    [
        {"max_content_chars": True},
        {"max_content_chars": False},
        {"max_content_chars": 0},
        {"max_content_chars": -10},
        {"max_content_chars": 12.5},
        {"max_content_chars": "100"},
        {"full_content": 1},
        {"full_content": "true"},
        {"full_content": None},
    ],
)
def test_memory_note_read_rejects_invalid_kwargs_before_open_db(
    extra_kwargs: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "memory.db"
    _create_note_db(db_path)
    monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
    reset_config()

    from mcp_surface import mcp_verbs

    with (
        mock.patch.object(mcp_verbs, "_check_authorization", return_value=None),
        mock.patch("infra.db.open_db") as open_mock,
    ):
        res = mcp_verbs.memory_note(
            note_id="lessons/a", action="read", **extra_kwargs
        )

    open_mock.assert_not_called()
    assert ErrorCode.INVALID_PARAMS.value in res


@pytest.mark.parametrize(
    "nested_kwargs",
    [
        {"max_content_chars": True},
        {"max_content_chars": False},
        {"max_content_chars": 0},
        {"max_content_chars": -10},
        {"max_content_chars": 12.5},
        {"max_content_chars": "100"},
        {"full_content": 1},
        {"full_content": "true"},
        {"full_content": None},
        json.dumps({"max_content_chars": True}),
        json.dumps({"max_content_chars": -5}),
        json.dumps({"full_content": 1}),
        "{not valid json",
        "   ",
        "[1, 2, 3]",
        "42",
        '"hello"',
        "true",
        "null",
        123,
        True,
        ["max_content_chars"],
    ],
)
def test_memory_note_read_rejects_invalid_nested_kwargs_before_open_db(
    nested_kwargs: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "memory.db"
    _create_note_db(db_path)
    monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
    reset_config()

    from mcp_surface import mcp_verbs

    with (
        mock.patch.object(mcp_verbs, "_check_authorization", return_value=None),
        mock.patch("infra.db.open_db") as open_mock,
    ):
        res = mcp_verbs.memory_note(
            note_id="lessons/a", action="read", kwargs=nested_kwargs
        )

    open_mock.assert_not_called()
    assert ErrorCode.INVALID_PARAMS.value in res


def test_memory_note_read_unwraps_nested_mcp_kwargs_envelope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "memory.db"
    _create_note_db(db_path)
    body = "alpha\x00beta\x00gamma-exact-payload"
    _insert_note(db_path, "lessons/target", body, tenant_id="tenant-a")
    monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
    monkeypatch.setenv("MEMORY_TENANT_ID", "tenant-a")
    reset_config()

    from mcp_surface import mcp_verbs

    try:
        with mock.patch.object(mcp_verbs, "_check_authorization", return_value=None):
            # Nested dict kwargs (MCP wire envelope) truncates content.
            raw_dict = mcp_verbs.memory_note(
                note_id="lessons/target",
                action="read",
                tenant_id="tenant-a",
                kwargs={"max_content_chars": 5},
            )
            parsed_dict = json.loads(raw_dict)
            assert parsed_dict["content"] == "alpha"
            assert parsed_dict["truncated"] is True
            assert parsed_dict["content_length"] == len("alphabetagamma-exact-payload")

            # Nested JSON-string kwargs truncates content.
            raw_json = mcp_verbs.memory_note(
                note_id="lessons/target",
                action="read",
                tenant_id="tenant-a",
                kwargs=json.dumps({"max_content_chars": 7}),
            )
            parsed_json = json.loads(raw_json)
            assert parsed_json["content"] == "alphabe"
            assert parsed_json["truncated"] is True

            # Nested full_content=True overrides truncation.
            raw_full = mcp_verbs.memory_note(
                note_id="lessons/target",
                action="read",
                tenant_id="tenant-a",
                kwargs=json.dumps({"max_content_chars": 5, "full_content": True}),
            )
            parsed_full = json.loads(raw_full)
            assert parsed_full["content"] == "alphabetagamma-exact-payload"
            assert parsed_full["truncated"] is False

            # Explicit top-level kwarg takes precedence over nested default.
            raw_precedence = mcp_verbs.memory_note(
                note_id="lessons/target",
                action="read",
                tenant_id="tenant-a",
                max_content_chars=3,
                kwargs={"max_content_chars": 9},
            )
            parsed_precedence = json.loads(raw_precedence)
            assert parsed_precedence["content"] == "alp"
            assert parsed_precedence["truncated"] is True
    finally:
        reset_config()


def test_memory_note_read_exact_pk_isolation_and_nul_strip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "memory.db"
    _create_note_db(db_path)
    _insert_note(
        db_path,
        "lessons/target",
        "alpha\x00beta\x00gamma-exact-payload",
        tenant_id="tenant-a",
    )
    # Decoy note repeating target id (would outrank target in fuzzy/FTS search).
    _insert_note(
        db_path,
        "lessons/decoy",
        "lessons/target lessons/target lessons/target decoy body",
        tenant_id="tenant-a",
    )
    _insert_note(
        db_path,
        "lessons/other-tenant",
        "secret-from-tenant-b",
        tenant_id="tenant-b",
    )
    _insert_note(
        db_path,
        "lessons/deleted",
        "should-never-be-read",
        tenant_id="tenant-a",
        deleted_at="2026-01-03T00:00:00+00:00",
    )
    _insert_note(
        db_path,
        "lessons/default-only",
        "default-tenant-body",
        tenant_id="default",
    )

    monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
    monkeypatch.setenv("MEMORY_TENANT_ID", "tenant-a")
    reset_config()

    from infra.db import set_include_global
    from mcp_surface import mcp_verbs

    set_include_global(True)
    try:
        with (
            mock.patch.object(mcp_verbs, "_check_authorization", return_value=None),
            mock.patch(
                "search.orchestrator.search_memories",
                side_effect=AssertionError("search_memories must not be called"),
            ),
        ):
            raw_hit = mcp_verbs.memory_note(
                note_id="lessons/target", action="read", tenant_id="tenant-a"
            )
            parsed = json.loads(raw_hit)
            assert parsed["ok"] is True
            assert parsed["note_id"] == "lessons/target"
            assert "\x00" not in parsed["content"]
            assert parsed["content"] == "alphabetagamma-exact-payload"
            assert parsed["truncated"] is False

            raw_trunc = mcp_verbs.memory_note(
                note_id="lessons/target",
                action="read",
                tenant_id="tenant-a",
                max_content_chars=5,
            )
            parsed_trunc = json.loads(raw_trunc)
            assert parsed_trunc["content"] == "alpha"
            assert parsed_trunc["truncated"] is True
            assert parsed_trunc["content_length"] == len("alphabetagamma-exact-payload")

            raw_full = mcp_verbs.memory_note(
                note_id="lessons/target",
                action="read",
                tenant_id="tenant-a",
                max_content_chars=5,
                full_content=True,
            )
            parsed_full = json.loads(raw_full)
            assert parsed_full["content"] == "alphabetagamma-exact-payload"
            assert parsed_full["truncated"] is False

            for missing_id in (
                "lessons/other-tenant",
                "lessons/deleted",
                "lessons/default-only",
                "lessons/missing",
            ):
                miss = mcp_verbs.memory_note(
                    note_id=missing_id, action="read", tenant_id="tenant-a"
                )
                assert ErrorCode.NOT_FOUND.value in miss
    finally:
        set_include_global(False)
        reset_config()


# ---------------------------------------------------------------------------
# R2-K6: memory_audit() & memory_circuit_breaker_status()
# ---------------------------------------------------------------------------


def test_memory_audit_handles_null_content_caps_never_accessed_and_avoids_full_select(
    tmp_path: Path,
) -> None:
    mem_dir = tmp_path / "memory"
    mem_dir.mkdir()
    db_path = mem_dir / "memory.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE memories (
                id TEXT PRIMARY KEY,
                content TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                access_count INTEGER DEFAULT 0,
                pinned INTEGER DEFAULT 0,
                tenant_id TEXT DEFAULT 'default',
                deleted_at TEXT
            )
            """
        )
        conn.execute(
            "INSERT INTO memories (id, content, created_at, updated_at, access_count, pinned) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                "null-note",
                None,
                "2026-01-01T00:00:00+00:00",
                "2026-01-01T00:00:00+00:00",
                0,
                0,
            ),
        )
        for i in range(199):
            conn.execute(
                "INSERT INTO memories (id, content, created_at, updated_at, access_count, pinned) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    f"n-{i:03d}",
                    "x" * 2000,
                    "2026-01-01T00:00:00+00:00",
                    "2026-01-01T00:00:00+00:00",
                    0,
                    0,
                ),
            )
        conn.commit()
    finally:
        conn.close()

    from mcp_surface import mcp_audit

    seen_sql: list[str] = []
    real_open_db = open_db

    class _SpyConn:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner

        def execute(self, sql: str, *args: Any, **kwargs: Any):
            seen_sql.append(sql)
            return self._inner.execute(sql, *args, **kwargs)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    @contextmanager
    def _spy_open_db(*args: Any, **kwargs: Any):
        with real_open_db(*args, **kwargs) as c:
            yield _SpyConn(c)

    with (
        mock.patch.object(mcp_audit, "_resolve_memory_dir", return_value=mem_dir),
        mock.patch("infra.db.open_db", side_effect=_spy_open_db),
    ):
        report = mcp_audit.memory_audit()

    assert "Never Accessed (200 memories" in report
    section = report.split(
        "--- Never Accessed (200 memories, candidates for deletion) ---"
    )[1]
    entry_lines = [ln for ln in section.splitlines() if ln.strip().startswith("[")]
    assert len(entry_lines) == 25
    assert "... (175 more omitted)" in section
    mem_queries = [q for q in seen_sql if "FROM memories" in q]
    assert mem_queries, "Expected query against memories"
    for q in mem_queries:
        assert "LENGTH(COALESCE(content, ''))" in q
        assert "SUBSTR(COALESCE(content, ''), 1, 80)" in q
        assert "SELECT id, content," not in q


@pytest.mark.parametrize(
    "bad_kwargs",
    [
        {"limit": True},
        {"limit": False},
        {"limit": 0},
        {"limit": -1},
        {"limit": 201},
        {"limit": 1.5},
        {"limit": "10"},
        {"since_ts": True},
        {"since_ts": False},
        {"since_ts": float("nan")},
        {"since_ts": float("inf")},
        {"since_ts": float("-inf")},
        {"since_ts": 10**400},
        {"since_ts": -(10**400)},
        {"since_ts": "2026-01-01"},
    ],
)
def test_circuit_breaker_status_rejects_bad_params_before_open_db(
    bad_kwargs: dict[str, Any], tmp_path: Path
) -> None:
    mem_dir = tmp_path / "memory"
    mem_dir.mkdir()
    _create_note_db(mem_dir / "memory.db")

    from mcp_surface import mcp_audit

    call_fn: Any = mcp_audit.memory_circuit_breaker_status
    with (
        mock.patch.object(mcp_audit, "_resolve_memory_dir", return_value=mem_dir),
        mock.patch("infra._lazy_imports.open_db") as open_mock,
    ):
        res = call_fn(**bad_kwargs)

    open_mock.assert_not_called()
    assert ErrorCode.INVALID_PARAMS.value in res


def test_circuit_breaker_status_uses_indexed_in_search_and_exact_keys(
    tmp_path: Path,
) -> None:
    mem_dir = tmp_path / "memory"
    mem_dir.mkdir()
    db_path = mem_dir / "memory.db"
    # Bootstrap via real migrations so EQP validates production schema/indexes.
    with open_db(db_path, write=True) as conn:
        conn.executemany(
            "INSERT INTO memory_audit_log "
            "(ts, tool, args, results_count, latency_ms) VALUES (?, ?, ?, ?, ?)",
            [
                (100.0, "auto_save_circuit_open", json.dumps({"n": 1}), 0, 0.0),
                (150.0, "auto_save_circuit_close", json.dumps({"n": 2}), 0, 0.0),
                (200.0, "auto_save_circuit_open", json.dumps({"n": 3}), 0, 0.0),
                (250.0, "auto_save_circuit_skip", json.dumps({"skip": True}), 0, 0.0),
                (300.0, "memory_search", json.dumps({"q": "hi"}), 0, 0.0),
            ],
        )

    from mcp_surface import mcp_audit

    real_open_db = open_db
    plans: list[tuple[str, list[str]]] = []

    class _PlanSpyConn:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner

        def execute(self, sql: str, params: Any = ()):
            if "FROM memory_audit_log" in sql:
                plan_rows = self._inner.execute(
                    "EXPLAIN QUERY PLAN " + sql, params
                ).fetchall()
                plans.append((sql, [str(r[-1]) for r in plan_rows]))
            return self._inner.execute(sql, params)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    @contextmanager
    def _spy_open_db(*args: Any, **kwargs: Any):
        with real_open_db(*args, **kwargs) as c:
            yield _PlanSpyConn(c)

    for since_ts, exp_summary, exp_tools in (
        (
            None,
            {
                "total_events": 3,
                "open_count": 2,
                "close_count": 1,
                "ts_min": 100.0,
                "ts_max": 200.0,
                "limit": 10,
            },
            [
                "auto_save_circuit_open",
                "auto_save_circuit_close",
                "auto_save_circuit_open",
            ],
        ),
        (
            120.0,
            {
                "total_events": 2,
                "open_count": 1,
                "close_count": 1,
                "ts_min": 150.0,
                "ts_max": 200.0,
                "limit": 10,
            },
            [
                "auto_save_circuit_open",
                "auto_save_circuit_close",
            ],
        ),
    ):
        plans.clear()
        with (
            mock.patch.object(mcp_audit, "_resolve_memory_dir", return_value=mem_dir),
            mock.patch("infra._lazy_imports.open_db", side_effect=_spy_open_db),
        ):
            raw = mcp_audit.memory_circuit_breaker_status(
                limit=10, since_ts=since_ts
            )

        payload = json.loads(raw)
        assert set(payload.keys()) == {"ok", "events", "summary"}
        assert set(payload["summary"].keys()) == {
            "total_events",
            "open_count",
            "close_count",
            "ts_min",
            "ts_max",
            "limit",
        }
        assert payload["ok"] is True
        assert payload["summary"] == exp_summary
        assert [e["tool"] for e in payload["events"]] == exp_tools
        # 1 folded aggregate query + 1 bounded LIMIT query.
        assert len(plans) == 2
        for sql, details in plans:
            assert "LIKE" not in sql.upper()
            assert "IN ('auto_save_circuit_open', 'auto_save_circuit_close')" in sql
            joined = " | ".join(details)
            assert "SEARCH" in joined, f"Expected SEARCH in query plan: {joined}"
            assert "SCAN" not in joined, f"Unexpected SCAN in query plan: {joined}"
