"""Integration tests for audit logging — all MCP operations.

Verifies that the with_audit decorator correctly logs tool calls
to the memory_audit_log table with proper fields.
"""

import os
import sqlite3
import sys
import time
from pathlib import Path


_project_root = str(Path(__file__).resolve().parent.parent)
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)
sys.path.insert(0, str(Path(__file__).resolve().parent))

_eval_lme = os.path.join(_project_root, "eval", "longmemeval_s")
if _eval_lme in sys.path:
    sys.path.remove(_eval_lme)
_wrong_modules = [k for k in sys.modules if k in ("metrics", "longmemeval_s.metrics")]
for k in _wrong_modules:
    del sys.modules[k]

from infra.memory_common import (
    run_db_migrations,
    _migrate_kg_tables,
    _migrate_memory_audit_log,
)
from fact import ensure_facts_schema
from adaptive_retention import ensure_adaptive_schema

sys.path.insert(0, _project_root)
from eval._fixtures import bootstrap_temp_db_clean
import infra.audit as audit

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _create_test_db(tmp_path: Path) -> Path:
    """Create a test database with full schema including audit log."""
    db_path = tmp_path / "memory.db"
    bootstrap_temp_db_clean(db_path)
    return db_path


# ---------------------------------------------------------------------------
# Tests: audit context manager
# ---------------------------------------------------------------------------


class TestAuditContext:
    """Test the audit.audit() context manager."""

    def test_audit_writes_log_entry(self, tmp_path):
        """Audit context manager writes to memory_audit_log."""
        db_path = _create_test_db(tmp_path)

        with audit.audit(
            "test_tool", args={"key": "value"}, db_path=str(db_path)
        ) as ctx:
            ctx["results_count"] = 1
            ctx["top1_id"] = "test-note"

        # Flush audit queue
        audit.flush_audit(timeout=5)

        # Verify log entry
        conn = sqlite3.connect(str(db_path))
        rows = conn.execute(
            "SELECT tool, args, results_count, top1_id FROM memory_audit_log"
        ).fetchall()
        conn.close()

        assert len(rows) >= 1
        tool_name = rows[-1][0]
        assert tool_name == "test_tool"

    def test_audit_records_latency(self, tmp_path):
        """Audit entry includes non-zero latency."""
        db_path = _create_test_db(tmp_path)

        with audit.audit("slow_tool", db_path=str(db_path)) as ctx:
            # Anti-thundering-herd: ensure the recorded latency is
            # measurably non-zero. 10ms is the smallest interval the
            # audit module rounds to; any less and the test is flaky.
            time.sleep(0.01)
            ctx["results_count"] = 0

        audit.flush_audit(timeout=5)

        conn = sqlite3.connect(str(db_path))
        row = conn.execute(
            "SELECT latency_ms FROM memory_audit_log WHERE tool = 'slow_tool'"
        ).fetchone()
        conn.close()

        assert row is not None
        assert row[0] > 0

    def test_audit_records_error(self, tmp_path):
        """Audit entry captures errors."""
        db_path = _create_test_db(tmp_path)

        try:
            with audit.audit("failing_tool", db_path=str(db_path)):
                raise ValueError("test error")
        except ValueError:
            pass

        audit.flush_audit(timeout=5)

        conn = sqlite3.connect(str(db_path))
        row = conn.execute(
            "SELECT error FROM memory_audit_log WHERE tool = 'failing_tool'"
        ).fetchone()
        conn.close()

        assert row is not None
        assert "test error" in row[0]

    def test_audit_flush_blocks_until_complete(self, tmp_path):
        """flush_audit blocks until queue is drained."""
        db_path = _create_test_db(tmp_path)

        for i in range(10):
            with audit.audit(f"batch_tool_{i}", db_path=str(db_path)) as ctx:
                ctx["results_count"] = i

        audit.flush_audit(timeout=10)

        conn = sqlite3.connect(str(db_path))
        count = conn.execute("SELECT COUNT(*) FROM memory_audit_log").fetchone()[0]
        conn.close()

        assert count >= 10


# ---------------------------------------------------------------------------
# Tests: MCP tool audit integration
# ---------------------------------------------------------------------------


class TestMCPToolAudit:
    """Test that MCP tools produce audit entries."""

    def test_memory_save_creates_audit(self, tmp_path, monkeypatch):
        """memory_save triggers audit logging."""
        from infra.memory_common import reset_rate_limiter
        reset_rate_limiter()
        db_path = _create_test_db(tmp_path)

        # Force all modules (no matter when they were imported) to resolve
        # to the test database.
        monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))

        from mcp_surface.mcp_tools import memory_save

        memory_save(
            content="Audit test note",
            category="lessons",
            title_slug="audit-test",
        )

        audit.flush_audit(timeout=5)

        conn = sqlite3.connect(str(db_path))
        rows = conn.execute(
            "SELECT tool FROM memory_audit_log WHERE tool = 'memory_save'"
        ).fetchall()
        conn.close()

        assert len(rows) >= 1

    def test_memory_search_creates_audit(self, tmp_path, monkeypatch):
        """memory_search triggers audit logging."""
        from infra.memory_common import reset_rate_limiter
        reset_rate_limiter()
        db_path = _create_test_db(tmp_path)

        # Force all modules (no matter when they were imported) to resolve
        # to the test database.
        monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))

        from mcp_surface.mcp_tools import memory_search

        # Drain the audit queue (which may hold rows from prior tests in
        # the same session) before running the action we want to verify.
        audit.flush_audit(timeout=30)
        memory_search(query="test query")

        audit.flush_audit(timeout=30)

        conn = sqlite3.connect(str(db_path))
        rows = conn.execute(
            "SELECT tool FROM memory_audit_log WHERE tool = 'memory_search'"
        ).fetchall()
        conn.close()

        assert len(rows) >= 1

