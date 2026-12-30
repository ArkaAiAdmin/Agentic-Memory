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
        for k in (
            "total_peers",
            "aligned",
            "divergent",
            "unreachable",
            "pending",
            "auth_failed",
            "bad_response",
        ):
            self.assertIn(k, out["summary"])

    def test_multi_peer_statuses_and_delta_keys(self):
        from infra.config_drift_policy import resolve_policy, reset_policy_cache

        with patch.dict(os.environ, _clean_memory_env(), clear=False):
            reset_policy_cache()
            local_policy = resolve_policy()
            local_hash = local_policy.policy_hash()
            local_dict = local_policy.to_dict()

        divergent_full = dict(local_dict)
        divergent_full["scope"] = "divergent-scope-test"
        divergent_full["escape_hatch_max_secs"] = local_dict.get("escape_hatch_max_secs", 0) + 600

        peers = [
            {"name": "peer-aligned", "url": "http://10.0.0.1:9879", "agent_id": "a1"},
            {"name": "peer-divergent", "url": "http://10.0.0.2:9879", "agent_id": "a2"},
            {"name": "peer-unreachable", "url": "http://10.0.0.3:9879", "agent_id": "a3"},
            {"name": "peer-auth-fail", "url": "http://10.0.0.4:9879", "agent_id": "a4"},
            {"name": "peer-bad-resp", "url": "http://10.0.0.5:9879", "agent_id": "a5"},
        ]

        class _SeededSyncManager:
            def status(self):
                return {"peers": peers}

        fake_results = {
            "peer-aligned": ("ok", 0.012, {"policy_hash": local_hash, "scope": local_policy.scope}),
            "peer-divergent": (
                "ok",
                0.025,
                {
                    "policy_hash": "deadbeefcafebabe",
                    "scope": "divergent-scope-test",
                    "full_policy": divergent_full,
                },
            ),
            "peer-unreachable": ("unreachable", 5.0, {}),
            "peer-auth-fail": ("auth_failed", 0.008, {}),
            "peer-bad-resp": ("bad_response", 0.011, {"code": 502}),
        }

        fake_sync = type("sync", (), {"SyncManager": _SeededSyncManager})()
        with patch.dict(os.environ, _clean_memory_env(), clear=False), patch.dict(
            sys.modules, {"sync": fake_sync}
        ), patch(
            "mcp_surface.mcp_maintenance_policy_hash.fetch_all_peer_hashes",
            return_value=fake_results,
        ) as mock_fetch:
            out = json.loads(self._call(force_refresh=True, include_full_policy=False))

        self.assertTrue(mock_fetch.called)
        summary = out["summary"]
        self.assertEqual(summary["total_peers"], 5)
        self.assertEqual(summary["aligned"], 1)
        self.assertEqual(summary["divergent"], 1)
        self.assertEqual(summary["unreachable"], 1)
        self.assertEqual(summary["auth_failed"], 1)
        self.assertEqual(summary["bad_response"], 1)
        self.assertEqual(summary["pending"], 0)

        self.assertEqual(len(out["divergent_peers"]), 1)
        div = out["divergent_peers"][0]
        self.assertEqual(div["name"], "peer-divergent")
        self.assertEqual(div["peer_policy_hash"], "deadbeefcafebabe")
        self.assertEqual(div["local_policy_hash"], local_hash)
        self.assertIn("scope", div["delta_keys"])
        self.assertIn("escape_hatch_max_secs", div["delta_keys"])

        by_agent = {p["agent_id"]: p for p in out["peers"]}
        self.assertEqual(by_agent["a1"]["status"], "ok")
        self.assertEqual(by_agent["a1"]["fetched_via"], "live")
        self.assertNotIn("full_policy", by_agent["a2"])
        self.assertNotIn("_peer_full_policy", by_agent["a2"])
        self.assertEqual(by_agent["a3"]["status"], "unreachable")
        self.assertEqual(by_agent["a4"]["status"], "auth_failed")
        self.assertEqual(by_agent["a5"]["status"], "bad_response")

    def test_divergent_peer_without_full_policy_reports_policy_hash_delta(self):
        peers = [{"name": "peer-min", "url": "http://10.0.0.9:9879", "agent_id": "a9"}]

        class _MinSyncManager:
            def status(self):
                return {"peers": peers}

        fake_results = {
            "peer-min": ("ok", 0.01, {"policy_hash": "0000000000000000"}),
        }
        fake_sync = type("sync", (), {"SyncManager": _MinSyncManager})()
        with patch.dict(os.environ, _clean_memory_env(), clear=False), patch.dict(
            sys.modules, {"sync": fake_sync}
        ), patch(
            "mcp_surface.mcp_maintenance_policy_hash.fetch_all_peer_hashes",
            return_value=fake_results,
        ):
            out = json.loads(self._call(force_refresh=True))

        self.assertEqual(out["summary"]["total_peers"], 1)
        self.assertEqual(out["summary"]["divergent"], 1)
        self.assertEqual(out["divergent_peers"][0]["delta_keys"], ["policy_hash"])


if __name__ == "__main__":
    unittest.main()
