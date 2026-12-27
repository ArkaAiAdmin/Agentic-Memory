"""Tests for memory_maintenance(operation='policy_hash_status')."""
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

INSTALL_DIR = Path.home() / ".config" / "agentic-memory"
sys.path.insert(0, str(INSTALL_DIR))


def _clean_memory_env() -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("MEMORY_")}
    return env


class TestPolicyHashStatus(unittest.TestCase):
    def setUp(self):
        from infra.rate_limiter import configure_rate_limits
        configure_rate_limits()
        self._rl_patcher = patch("infra.infrastructure.rate_limit_check", return_value=True)
        self._rl_patcher.start()
        self._cache_load_patcher = patch(
            "mcp_surface.mcp_maintenance_policy_hash.load_peer_cache", return_value={}
        )
        self._cache_load_patcher.start()
        self._cache_persist_patcher = patch(
            "mcp_surface.mcp_maintenance_policy_hash.persist_peer_cache"
        )
        self._cache_persist_patcher.start()

        class _NoPeerSyncManager:
            def status(self):
                return {"peers": []}

        fake_sync = type("sync", (), {"SyncManager": _NoPeerSyncManager})()
        self._sync_module_patcher = patch.dict(sys.modules, {"sync": fake_sync})
        self._sync_module_patcher.start()

    def tearDown(self):
        self._sync_module_patcher.stop()
        self._cache_persist_patcher.stop()
        self._cache_load_patcher.stop()
        self._rl_patcher.stop()

    def _call(self, **kwargs):
        from mcp_surface.mcp_maintenance import memory_maintenance
        from infra.config_drift_policy import reset_policy_cache
        reset_policy_cache()
        return memory_maintenance("policy_hash_status", **kwargs)

    def test_no_peers_returns_empty_summary(self):
        with patch.dict(os.environ, _clean_memory_env(), clear=False):
            out = json.loads(self._call())
        self.assertEqual(out["summary"]["total_peers"], 0)

    def test_local_policy_hash_present(self):
        with patch.dict(os.environ, _clean_memory_env(), clear=False):
            out = json.loads(self._call())
        self.assertIn("policy_hash", out["local"])
        self.assertEqual(len(out["local"]["policy_hash"]), 16)

    def test_schema_version_present(self):
        with patch.dict(os.environ, _clean_memory_env(), clear=False):
            out = json.loads(self._call())
        self.assertEqual(out["schema_version"], 1)

    def test_summary_keys_present(self):
        with patch.dict(os.environ, _clean_memory_env(), clear=False):
            out = json.loads(self._call())
        for k in ("total_peers", "aligned", "divergent", "unreachable", "pending"):
            self.assertIn(k, out["summary"])


if __name__ == "__main__":
    unittest.main()
