"""Tests for P3 — Maintenance, AgentMemory, SyncManager."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

INSTALL_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(INSTALL_DIR))

from infra.memory_common import connection_pool


def _fresh_db() -> Path:
    p = Path(tempfile.mkdtemp(prefix="sdk_p3_")) / "memory.db"
    os.environ["MEMORY_DB_PATH"] = str(p)
    connection_pool.clear()
    return p


# ── P3a: Maintenance ──────────────────────────────────────────────


class TestMaintenanceRebuild(unittest.TestCase):
    def setUp(self):
        self.db = _fresh_db()

    @patch("config.GLOBAL_SCRIPTS_DIR", new_callable=MagicMock)
    def test_rebuild_script_missing(self, mock_scripts):
        from agentic_memory import Maintenance, MaintenanceResult

        mock_scripts.__truediv__.return_value.exists.return_value = False
        m = Maintenance(db_path=str(self.db))
        result = m.rebuild()
        self.assertIsInstance(result, MaintenanceResult)
        self.assertFalse(result.success)
        self.assertIn("not found", result.message)

    @patch("config.GLOBAL_SCRIPTS_DIR", new_callable=MagicMock)
    @patch("subprocess.run")
    def test_rebuild_failure(self, mock_run, mock_scripts):
        from agentic_memory import Maintenance, MaintenanceResult

        mock_scripts.__truediv__.return_value.exists.return_value = True
        mock_run.side_effect = Exception("subprocess crashed")
        m = Maintenance(db_path=str(self.db))
        result = m.rebuild()
        self.assertIsInstance(result, MaintenanceResult)
        self.assertFalse(result.success)


class TestMaintenanceCheckIntegrity(unittest.TestCase):
    def setUp(self):
        self.db = _fresh_db()

    @patch("memory_integrity.check_index_integrity")
    def test_integrity_fail(self, mock_check):
        from agentic_memory import Maintenance, IntegrityReport

        mock_check.return_value = {
            "ok": False,
            "findings": [{"severity": "error", "message": "FK violation detected"}],
        }
        m = Maintenance(db_path=str(self.db))
        report = m.check_integrity(deep=True)
        self.assertIsInstance(report, IntegrityReport)
        self.assertFalse(report.passed)
        self.assertGreaterEqual(len(report.errors), 1)

    @patch("memory_integrity.check_index_integrity")
    def test_integrity_exception(self, mock_check):
        from agentic_memory import Maintenance, IntegrityReport

        mock_check.side_effect = ValueError("DB locked")
        m = Maintenance(db_path=str(self.db))
        report = m.check_integrity()
        self.assertIsInstance(report, IntegrityReport)
        self.assertFalse(report.passed)


class TestMaintenanceAudit(unittest.TestCase):
    def setUp(self):
        self.db = _fresh_db()

    def test_audit_empty(self):
        from agentic_memory import Maintenance

        m = Maintenance(db_path=str(self.db))
        result = m.audit()
        self.assertIn("total_memories", result)
        self.assertEqual(result["total_memories"], 0)


class TestMaintenanceRun(unittest.TestCase):
    def setUp(self):
        self.db = _fresh_db()

    @patch("mcp_surface.mcp_maintenance.memory_maintenance")
    def test_run_raises_on_failure(self, mock_maint):
        from agentic_memory import Maintenance
        from agentic_memory.exceptions import MaintenanceError

        mock_maint.side_effect = ValueError("bad op")
        m = Maintenance(db_path=str(self.db))
        with self.assertRaises(MaintenanceError):
            m.run("nonexistent_op")


# ── P3b: AgentMemory ──────────────────────────────────────────────


class TestAgentMemoryListClear(unittest.TestCase):
    def setUp(self):
        self.db = _fresh_db()
        self._patcher = patch("agent_context.init_agent")
        mock_init = self._patcher.start()
        mock_init.return_value.agent_id = "test-agent"
        mock_init.return_value.display_name = "test-agent"
        mock_init.return_value.namespace = "agents/test-agent"
        self.addCleanup(self._patcher.stop)

    def test_list_default_namespace(self):
        from agentic_memory import AgentMemory

        am = AgentMemory(agent_id="test-agent", db_path=str(self.db))

        with patch("agent_context.get_agent") as mock_get:
            mock_get.return_value.namespace = "default"
            results = am.list(limit=10)
            self.assertIsInstance(results, list)

    def test_clear_default_namespace_returns_zero(self):
        from agentic_memory import AgentMemory

        am = AgentMemory(agent_id="test-agent", db_path=str(self.db))

        with patch("agent_context.get_agent") as mock_get:
            mock_get.return_value.namespace = "default"
            n = am.clear()
            self.assertEqual(n, 0)


# ── P3c: SyncManager ──────────────────────────────────────────────


class TestSyncManagerSync(unittest.TestCase):
    @patch("crdt.crdt_merge.crdt_sync_all")
    @patch("save.crdt_helpers._crdt_agent_id")
    def test_sync_invalid_data_raises(self, mock_crdt_id, mock_sync):
        from agentic_memory import SyncManager
        from agentic_memory.exceptions import SyncError

        mock_crdt_id.return_value = "local-agent"

        sm = SyncManager(db_path="/tmp/test_sync.db")
        with self.assertRaises(SyncError):
            sm.sync("remote-agent", {"bad-note": "not-a-list"})

    @patch("crdt.crdt_merge.crdt_sync_all")
    @patch("save.crdt_helpers._crdt_agent_id")
    def test_sync_string_result(self, mock_crdt_id, mock_sync):
        from agentic_memory import SyncManager

        mock_crdt_id.return_value = "local-agent"
        mock_sync.return_value = '{"applied": 1, "total": 1}'

        sm = SyncManager(db_path="/tmp/test_sync.db")
        result = sm.sync("remote-agent", {"n1": ["c", "f", 0, "{}", 0]})
        self.assertEqual(result["applied"], 1)


class TestSyncManagerShare(unittest.TestCase):
    @patch("memory_sharing.MULTI_AGENT_ENABLED", False)
    @patch("memory_sharing.share_memory")
    def test_share_disabled(self, mock_share):
        from agentic_memory import SyncManager

        sm = SyncManager(db_path="/tmp/test_sync.db")
        result = sm.share("note-1", "agent-b")
        self.assertFalse(result)

    @patch("memory_sharing.MULTI_AGENT_ENABLED", True)
    @patch("memory_sharing.share_memory")
    def test_share_failure_raises(self, mock_share):
        from agentic_memory import SyncManager
        from agentic_memory.exceptions import SyncError

        mock_share.side_effect = RuntimeError("network error")

        sm = SyncManager(db_path="/tmp/test_sync.db")
        with self.assertRaises(SyncError):
            sm.share("note-1", "agent-b")


class TestSyncManagerListShared(unittest.TestCase):
    @patch("memory_sharing.MULTI_AGENT_ENABLED", False)
    def test_list_shared_disabled(self):
        from agentic_memory import SyncManager

        sm = SyncManager(db_path="/tmp/test_sync.db")
        results = sm.list_shared()
        self.assertEqual(results, [])


class TestSyncManagerImportShared(unittest.TestCase):
    @patch("memory_sharing.MULTI_AGENT_ENABLED", False)
    def test_import_shared_disabled(self):
        from agentic_memory import SyncManager

        sm = SyncManager(db_path="/tmp/test_sync.db")
        result = sm.import_shared("s1", "agent-c")
        self.assertFalse(result)


class TestSyncManagerAutoShare(unittest.TestCase):
    @patch("memory_sharing.MULTI_AGENT_ENABLED", True)
    @patch("memory_sharing.list_share_candidates")
    def test_auto_share_dry_run(self, mock_candidates):
        from agentic_memory import SyncManager

        mock_candidates.return_value = [{"id": "n1"}]

        sm = SyncManager(db_path="/tmp/test_sync.db")
        result = sm.auto_share(dry_run=True)
        self.assertTrue(result["dry_run"])

    @patch("memory_sharing.MULTI_AGENT_ENABLED", False)
    def test_auto_share_disabled(self):
        from agentic_memory import SyncManager

        sm = SyncManager(db_path="/tmp/test_sync.db")
        result = sm.auto_share()
        self.assertFalse(result["enabled"])


if __name__ == "__main__":
    unittest.main()
