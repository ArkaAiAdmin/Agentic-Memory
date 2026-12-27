"""Tests for the refactored dashboard/ package — imports and shared helpers.

Uses ``unittest.mock.patch`` to mock ``get_conn``, ``Path``, and
Streamlit internals so that helper functions can be exercised without
a real database or Streamlit runtime.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import typing as _t
import unittest as _ut

import pytest

# Optional dependency (not installed in CI .[dev,auth]): skip cleanly before
# installing any module-level sys.modules mocks or touching /tmp.
pytest.importorskip("pandas")

# ── Module-level mocks (must be applied before dashboard module is imported) ──

_stub_cache_passthrough: Any = (
    lambda f=None, **kw: f if callable(f) else (lambda g: g)
)

_mock_st = MagicMock()
_mock_st.cache_data = _stub_cache_passthrough
_mock_st.cache_resource = _stub_cache_passthrough
_mock_st.set_page_config = MagicMock()
_mock_st.html = MagicMock()
_mock_st.error = MagicMock()
_mock_st.stop = MagicMock()

_cm = MagicMock()
_cm.__enter__ = MagicMock(return_value=_cm)
_cm.__exit__ = MagicMock(return_value=None)
_mock_st.spinner = lambda _=None: _cm
_mock_st.expander = MagicMock(return_value=_cm)
_mock_st.info = MagicMock()
_mock_st.warning = MagicMock()
_mock_st.success = MagicMock()
_mock_st.markdown = MagicMock()
_mock_st.caption = MagicMock()
_mock_st.divider = MagicMock()
_mock_st.subheader = MagicMock()
_mock_st.metric = MagicMock()
_mock_st.rerun = MagicMock()
_mock_st.sidebar = MagicMock()
_mock_st.sidebar.__enter__ = MagicMock(return_value=_mock_st.sidebar)
_mock_st.sidebar.__exit__ = MagicMock(return_value=None)
_mock_st.sidebar.html = MagicMock()
_mock_st.sidebar.caption = MagicMock()
_mock_st.sidebar.markdown = MagicMock()
_mock_st.sidebar.button = MagicMock(return_value=False)
_mock_st.sidebar.metric = MagicMock()
_mock_st.dataframe = MagicMock()
_mock_st.plotly_chart = MagicMock()
_mock_st.selectbox = MagicMock(return_value="all")
_mock_st.text_input = MagicMock(return_value="")
_mock_st.button = MagicMock(return_value=False)
_mock_st.slider = MagicMock(return_value=0.0)
_mock_st.checkbox = MagicMock(return_value=False)
_mock_st.multiselect = MagicMock(return_value=[])
_mock_st.text = MagicMock()
_mock_st.code = MagicMock()
_mock_st.toast = MagicMock()
_mock_st.container = MagicMock(return_value=_cm)
_mock_st.popover = MagicMock(return_value=_cm)
_mock_st.columns = lambda n=2, **kw: [MagicMock() for _ in range(n if isinstance(n, int) else len(n))]
_mock_st.tabs = MagicMock(return_value=[MagicMock() for _ in range(14)])

# Save the real modules so we can restore them after importing the
# dashboard package. Leaving the mocks in sys.modules permanently leaks
# into other test modules run later in the same pytest process.
_real_streamlit = sys.modules.get("streamlit")
_real_infra_infra = sys.modules.get("infra.infrastructure")
sys.modules["streamlit"] = _mock_st

# Mock infra.infrastructure
_mock_infra = MagicMock()
_mock_infra.resolve_active_memory_dir = MagicMock(return_value=Path("/tmp/test_mem_dir"))
sys.modules["infra.infrastructure"] = _mock_infra

# Bootstrap a minimal test database
_TMP_MEM_DIR = Path("/tmp/test_mem_dir")
_TMP_MEM_DIR.mkdir(parents=True, exist_ok=True)
_TMP_DB_PATH = _TMP_MEM_DIR / "memory.db"
_schema_conn = sqlite3.connect(str(_TMP_DB_PATH))
_schema_conn.executescript("""
    CREATE TABLE IF NOT EXISTS config (key TEXT PRIMARY KEY, value TEXT);
    INSERT OR IGNORE INTO config (key, value) VALUES ('schema_version', '68');
    CREATE TABLE IF NOT EXISTS schema_version (id INTEGER PRIMARY KEY, version INTEGER);
    INSERT OR IGNORE INTO schema_version (id, version) VALUES (1, 68);
    CREATE TABLE IF NOT EXISTS memories (id TEXT PRIMARY KEY, content TEXT, category TEXT, created_at TEXT, pinned INTEGER DEFAULT 0, fitness_score REAL DEFAULT 0.5, tier TEXT DEFAULT 'unassigned', importance INTEGER DEFAULT 3, tenant_id TEXT DEFAULT 'default');
    CREATE TABLE IF NOT EXISTS kg_entities (id TEXT PRIMARY KEY, name TEXT, entity_type TEXT, mentions INTEGER DEFAULT 0, tenant_id TEXT DEFAULT 'default');
    CREATE TABLE IF NOT EXISTS kg_facts (id TEXT PRIMARY KEY, subject_id TEXT, predicate TEXT, object_id TEXT, confidence REAL, tenant_id TEXT DEFAULT 'default');
    CREATE TABLE IF NOT EXISTS memory_chunks (id TEXT PRIMARY KEY, parent_id TEXT, content TEXT, tenant_id TEXT DEFAULT 'default');
    CREATE TABLE IF NOT EXISTS memory_embeddings (id TEXT PRIMARY KEY, memory_id TEXT, vector BLOB, tenant_id TEXT DEFAULT 'default');
    CREATE TABLE IF NOT EXISTS memory_audit_log (ts REAL, tool TEXT, latency_ms REAL, results_count INTEGER, error TEXT, args TEXT, tenant_id TEXT DEFAULT 'default');
    CREATE TABLE IF NOT EXISTS backlinks (id TEXT PRIMARY KEY, source_id TEXT, target_id TEXT, tenant_id TEXT DEFAULT 'default');
    CREATE TABLE IF NOT EXISTS kg_edges (id TEXT PRIMARY KEY, source_id TEXT, target_id TEXT, edge_type TEXT, tenant_id TEXT DEFAULT 'default');
    CREATE TABLE IF NOT EXISTS concept_drift (id TEXT PRIMARY KEY, concept TEXT, score REAL, tenant_id TEXT DEFAULT 'default');
    CREATE TABLE IF NOT EXISTS drift_alarms (id TEXT PRIMARY KEY, acknowledged_at TEXT, tenant_id TEXT DEFAULT 'default');
    CREATE TABLE IF NOT EXISTS sync_log (id TEXT PRIMARY KEY, ts TEXT, tenant_id TEXT DEFAULT 'default');
    INSERT OR IGNORE INTO memories (id, content, category, created_at, pinned, fitness_score, tier, importance) VALUES ('m1', 'test memory', 'lessons', '2026-01-01', 1, 0.8, 'hot', 4);
    INSERT OR IGNORE INTO memories (id, content, category, created_at, pinned, fitness_score, tier, importance) VALUES ('m2', 'another memory', 'decisions', '2026-01-02', 0, 0.6, 'warm', 3);
    INSERT OR IGNORE INTO kg_entities (id, name, entity_type, mentions) VALUES ('e1', 'test', 'concept', 5);
    INSERT OR IGNORE INTO kg_facts (id, subject_id, predicate, object_id, confidence) VALUES ('f1', 'e1', 'is_a', 'e1', 0.9);
""")
_schema_conn.commit()
_schema_conn.close()

# Import the dashboard package cleanly even if a prior shard test installed a
# single-file spec_from_file_location module lacking package attributes/CSS.
_real_dashboard = sys.modules.get("dashboard")
if _real_dashboard is not None and (
    not hasattr(_real_dashboard, "__path__") or not hasattr(_real_dashboard, "CSS")
):
    sys.modules.pop("dashboard", None)
    for _mod_name in [k for k in sys.modules if k.startswith("dashboard.")]:
        sys.modules.pop(_mod_name, None)

import dashboard as _dk

# Override module-level globals for testing
_dk.DB = _TMP_DB_PATH
_dk.MEM_DIR = _TMP_MEM_DIR

# Now import shared dashboard helpers
from dashboard import DARK, TABS, get_conn, query, table, try_count

# Restore the real streamlit / infra.infrastructure modules now that the
# dashboard package has finished importing. The dashboard's own st reference
# was captured at import time, so removing the mock from sys.modules does not
# affect this test's behaviour but prevents the mock from leaking into other
# test modules (e.g. mcp_audit's @with_audit decorator) in the same process.
if _real_streamlit is not None:
    sys.modules["streamlit"] = _real_streamlit
else:
    sys.modules.pop("streamlit", None)
if _real_infra_infra is not None:
    sys.modules["infra.infrastructure"] = _real_infra_infra
else:
    sys.modules.pop("infra.infrastructure", None)


def tearDownModule() -> None:
    """Restore sys.modules['dashboard'] after module tests complete."""
    if _real_dashboard is not None and hasattr(_real_dashboard, "__path__") and hasattr(_real_dashboard, "CSS"):
        sys.modules["dashboard"] = _real_dashboard
    elif _real_dashboard is None:
        sys.modules.pop("dashboard", None)
        for _mod_name in [k for k in sys.modules if k.startswith("dashboard.")]:
            sys.modules.pop(_mod_name, None)


def _mock_conn(fetchone_return: tuple | None = (42,)) -> MagicMock:
    conn = MagicMock(spec=sqlite3.Connection)
    cursor = MagicMock()
    cursor.fetchone.return_value = fetchone_return
    conn.execute.return_value = cursor
    return conn


# =========================================================================
# 1. Package imports
# =========================================================================


class TestPackageImports(_ut.TestCase):
    """Verify dashboard package tab configuration and styling constants."""

    def test_tabs_list_matches_render_functions(self) -> None:
        expected = [
            "Dashboard",
            "Memories",
            "Knowledge",
            "Quality",
            "Operations",
            "Compliance",
            "Coordination",
            "Audit",
            "Settings",
        ]
        self.assertEqual(TABS, expected)
        # 9 purpose-driven tabs
        self.assertEqual(len(TABS), 9)

    def test_dark_config_has_expected_keys(self) -> None:
        self.assertIn("paper_bgcolor", DARK)
        self.assertIn("plot_bgcolor", DARK)
        self.assertIn("font_color", DARK)
        self.assertIn("title_font_color", DARK)


# =========================================================================
# 2. get_conn() tests
# =========================================================================


class TestGetConn(_ut.TestCase):
    """get_conn() returns a sqlite3.Connection."""

    def test_returns_connection(self) -> None:
        conn = get_conn()
        self.assertIsNotNone(conn)
        cur = conn.execute("SELECT 1")
        self.assertEqual(cur.fetchone()[0], 1)
        conn.close()


# =========================================================================
# 3. query() tests
# =========================================================================


class TestQuery(_ut.TestCase):
    """query(sql, params) returns a DataFrame or None."""

    def test_returns_dataframe_on_success(self) -> None:
        import pandas as pd

        conn = MagicMock(spec=sqlite3.Connection)
        with (
            patch.object(_dk, "get_conn", return_value=conn),
            patch("pandas.read_sql_query") as mock_read,
        ):
            mock_df = pd.DataFrame({"col": [1, 2]})
            mock_read.return_value = mock_df
            result = query("SELECT 1")
        self.assertIsNotNone(result)
        self.assertEqual(len(_t.cast(pd.DataFrame, result)), 2)

    def test_returns_none_on_exception(self) -> None:
        conn = MagicMock(spec=sqlite3.Connection)
        with (
            patch.object(_dk, "get_conn", return_value=conn),
            patch("pandas.read_sql_query", side_effect=ValueError("bad SQL")),
        ):
            result = query("BAD SQL")
        self.assertIsNone(result)

    def test_integration_with_test_db(self) -> None:
        result = query("SELECT COUNT(*) as n FROM memories")
        self.assertIsNotNone(result)
        import pandas as pd

        df = _t.cast(pd.DataFrame, result)
        self.assertGreaterEqual(df.iloc[0]["n"], 1)


# =========================================================================
# 4. try_count() tests
# =========================================================================


class TestTryCount(_ut.TestCase):
    """try_count(table_name, where=None) returns row count or 0."""

    def test_returns_correct_count(self) -> None:
        with patch.object(_dk, "get_conn", return_value=_mock_conn((42,))):
            self.assertEqual(try_count("memories"), 42)

    def test_returns_zero_on_exception(self) -> None:
        conn = MagicMock(spec=sqlite3.Connection)
        conn.execute.side_effect = sqlite3.OperationalError("no such table")
        with patch.object(_dk, "get_conn", return_value=conn):
            self.assertEqual(try_count("ghost"), 0)

    def test_returns_zero_when_fetchone_returns_none(self) -> None:
        with patch.object(_dk, "get_conn", return_value=_mock_conn(None)):
            self.assertEqual(try_count("memories"), 0)

    def test_appends_where_clause(self) -> None:
        conn = MagicMock(spec=sqlite3.Connection)
        conn.execute.return_value.fetchone.return_value = (3,)
        with patch.object(_dk, "get_conn", return_value=conn):
            try_count("memories", "pinned=1")
        sql = conn.execute.call_args[0][0]
        self.assertIn("WHERE pinned=1", sql)

    def test_integration_with_test_db(self) -> None:
        self.assertGreaterEqual(try_count("memories"), 2)
        self.assertEqual(try_count("sync_log"), 0)


# =========================================================================
# 5. table() tests
# =========================================================================


class TestTable(_ut.TestCase):
    """table(name) returns True when table exists in sqlite_master."""

    def test_returns_true_when_exists(self) -> None:
        with patch.object(_dk, "get_conn", return_value=_mock_conn(("memories",))):
            self.assertTrue(table("memories"))

    def test_returns_false_when_not_exists(self) -> None:
        with patch.object(_dk, "get_conn", return_value=_mock_conn(None)):
            self.assertFalse(table("ghost_table"))

    def test_returns_false_on_exception(self) -> None:
        conn = MagicMock(spec=sqlite3.Connection)
        conn.execute.side_effect = sqlite3.OperationalError("locked")
        with patch.object(_dk, "get_conn", return_value=conn):
            self.assertFalse(table("memories"))

    def test_integration_with_test_db(self) -> None:
        self.assertTrue(table("memories"))
        self.assertTrue(table("config"))
        self.assertFalse(table("nonexistent_table_xyz"))


# =========================================================================
# 6. Shared helpers smoke tests with real DB
# =========================================================================


class TestSharedHelpersIntegration(_ut.TestCase):
    """Integration smoke tests against the test database."""

    def test_get_conn_returns_live_connection(self) -> None:
        conn = get_conn()
        self.assertIsNotNone(conn)
        cur = conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = {row[0] for row in cur.fetchall()}
        self.assertIn("memories", tables)
        conn.close()

    def test_schema_version_reads_from_config(self) -> None:
        version = _dk._get_schema_version()
        self.assertEqual(version, "v68")

    def test_table_status_for_populated_table(self) -> None:
        sev, detail = _dk._table_status("memories")
        self.assertEqual(sev, "ok")
        self.assertRegex(detail, r"\d+ rows")

    def test_table_status_for_expected_empty_table(self) -> None:
        sev, detail = _dk._table_status("sync_log")
        self.assertEqual(sev, "info")
        self.assertIn("expected", detail)

    def test_run_health_checks_returns_list(self) -> None:
        result = _dk._run_health_checks()
        self.assertIsInstance(result, list)
        self.assertGreater(len(result), 0)
        for check in result:
            self.assertIsInstance(check, dict)
            self.assertIn("name", check)
            self.assertIn("status", check)
            self.assertIn("detail", check)

    def test_run_health_checks_includes_core_tables(self) -> None:
        result = _dk._run_health_checks()
        names = [c["name"] for c in result]
        # New subsystem checks (replaces old per-table checks)
        self.assertIn("Database", names)
        self.assertIn("Knowledge Graph", names)


# =========================================================================
# Cleanup
# =========================================================================
import atexit as _atexit


@_atexit.register
def _cleanup_temp_db() -> None:
    db = _TMP_DB_PATH
    if db.exists():
        db.unlink()
    parent = _TMP_MEM_DIR
    if parent.exists():
        try:
            parent.rmdir()
        except OSError:
            pass


if __name__ == "__main__":
    _ut.main()
