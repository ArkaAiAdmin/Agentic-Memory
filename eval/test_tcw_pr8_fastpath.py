"""Unit and integration tests for Tool Call Wins PR-8.

Covers:
  1. Shared embedding daemon installer (cross-OS macOS guard, env wiring, fallback)
     and clean sync_server startup when no sync token is configured.
  2. Reranker precompiled _TOKEN_RE, bounded LRU doc-feature cache, and
     bit-identical _cross_encoder_score / RRF parity vs uncached baseline.
  3. Optional ML dependency memoization (one-shot fail-fast sentinel) and
     OpenAICompatibleProvider 250ms connect timeout + 60s circuit breaker.
  4. Non-blocking startup WAL checkpoint daemon thread + post-initialize hook.
"""

from __future__ import annotations

import asyncio
import http.server
import json
import logging
import os
import plistlib
import re
import socket
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from infra.http_server import NoFQDNThreadingHTTPServer


class TestEmbeddingDaemonInstallerAndSyncNoise(unittest.TestCase):
    """PR-8 Area 1: daemon env wiring, cross-OS LaunchAgent guard, sync noise."""

    def test_build_mcp_daemon_env_valid_and_disabled(self) -> None:
        from infra.embedding_daemon_installer import build_mcp_daemon_env

        env = build_mcp_daemon_env(socket_path="/tmp/test-kernel.sock", enabled=True)
        self.assertEqual(env.get("MEMORY_SHARED_EMBEDDING_DAEMON"), "1")
        self.assertEqual(env.get("MEMORY_KERNEL_SOCKET"), "/tmp/test-kernel.sock")

        self.assertEqual(build_mcp_daemon_env(enabled=False), {})

    def test_build_mcp_daemon_env_omits_oversized_socket_path(self) -> None:
        from infra.embedding_daemon_installer import build_mcp_daemon_env

        too_long = "/tmp/" + ("a" * 120) + "/kernel.sock"
        env = build_mcp_daemon_env(socket_path=too_long, enabled=True)
        self.assertEqual(env.get("MEMORY_SHARED_EMBEDDING_DAEMON"), "1")
        self.assertNotIn("MEMORY_KERNEL_SOCKET", env)

    def test_merge_mcp_entry_env_preserves_existing_overrides(self) -> None:
        from infra.embedding_daemon_installer import merge_mcp_entry_env

        existing = {"command": "python", "args": ["-m", "memory_mcp"], "env": {"MEMORY_SHARED_EMBEDDING_DAEMON": "0", "CUSTOM": "yes"}}
        merged, changed = merge_mcp_entry_env(
            existing,
            {"MEMORY_SHARED_EMBEDDING_DAEMON": "1", "MEMORY_KERNEL_SOCKET": "/tmp/k.sock"},
        )
        self.assertTrue(changed)
        self.assertEqual(merged["env"]["MEMORY_SHARED_EMBEDDING_DAEMON"], "0")
        self.assertEqual(merged["env"]["MEMORY_KERNEL_SOCKET"], "/tmp/k.sock")
        self.assertEqual(merged["env"]["CUSTOM"], "yes")

        merged2, changed2 = merge_mcp_entry_env(
            merged,
            {"MEMORY_SHARED_EMBEDDING_DAEMON": "1", "MEMORY_KERNEL_SOCKET": "/tmp/k.sock"},
        )
        self.assertFalse(changed2)
        self.assertEqual(merged2, merged)

    def test_install_launchagent_skips_on_non_macos(self) -> None:
        from infra.embedding_daemon_installer import install_kernel_launchagent

        mock_runner = MagicMock()
        with patch("sys.platform", "linux"):
            res = install_kernel_launchagent(runner=mock_runner)
        self.assertEqual(res["status"], "skipped")
        self.assertEqual(res["reason"], "non_macos")
        self.assertFalse(res["installed"])
        mock_runner.assert_not_called()

    def test_install_launchagent_macos_loads_and_handles_failure(self) -> None:
        from infra.embedding_daemon_installer import KERNEL_PLIST_NAME, install_kernel_launchagent

        with tempfile.TemporaryDirectory() as td:
            repo_dir = Path(td) / "repo"
            plist_dir = repo_dir / "scripts" / "launchd"
            plist_dir.mkdir(parents=True)
            template = plistlib.dumps(
                {
                    "Label": "com.agentic-memory.kernel-api",
                    "ProgramArguments": ["/Users/arka/.config/agentic-memory/scripts/kernel_api_server.sh"],
                    "WorkingDirectory": "/Users/arka/.config/agentic-memory",
                    "StandardOutPath": "/Users/arka/.config/agentic-memory/memory/kernel_api.launchd.log",
                    "StandardErrorPath": "/Users/arka/.config/agentic-memory/memory/kernel_api.launchd.log",
                    "EnvironmentVariables": {"MEMORY_KERNEL_SOCKET": "/Users/arka/.config/agentic-memory/memory/run/kernel.sock"},
                },
                fmt=plistlib.FMT_XML,
            )
            (plist_dir / KERNEL_PLIST_NAME).write_bytes(template)
            agents_dir = Path(td) / "LaunchAgents"
            custom_sock = Path(td) / "custom.sock"

            ok_res = MagicMock(returncode=0, stderr="")
            with patch("sys.platform", "darwin"):
                res = install_kernel_launchagent(
                    repo_dir=repo_dir,
                    launch_agents_dir=agents_dir,
                    socket_path=custom_sock,
                    runner=MagicMock(return_value=ok_res),
                )
            self.assertEqual(res["status"], "loaded")
            self.assertTrue(res["installed"])
            installed_path = agents_dir / KERNEL_PLIST_NAME
            self.assertTrue(installed_path.is_file())
            parsed = plistlib.loads(installed_path.read_bytes())
            resolved_repo = repo_dir.resolve()
            self.assertEqual(parsed["ProgramArguments"], [str(resolved_repo / "scripts" / "kernel_api_server.sh")])
            self.assertEqual(parsed["WorkingDirectory"], str(resolved_repo))
            self.assertEqual(parsed["StandardOutPath"], str(resolved_repo / "memory" / "kernel_api.launchd.log"))
            self.assertEqual(parsed["StandardErrorPath"], str(resolved_repo / "memory" / "kernel_api.launchd.log"))
            self.assertEqual(parsed["EnvironmentVariables"]["MEMORY_KERNEL_SOCKET"], str(custom_sock))

            fail_res = MagicMock(returncode=1, stderr="boom")
            with patch("sys.platform", "darwin"):
                res_warn = install_kernel_launchagent(
                    repo_dir=repo_dir,
                    launch_agents_dir=agents_dir,
                    socket_path=custom_sock,
                    runner=MagicMock(return_value=fail_res),
                )
            self.assertEqual(res_warn["status"], "warning")
            self.assertTrue(res_warn["installed"])

    def test_install_launchagent_rejects_dangling_symlink_and_control_chars(self) -> None:
        from infra.embedding_daemon_installer import (
            KERNEL_PLIST_NAME,
            ensure_embedding_daemon,
            install_kernel_launchagent,
        )

        with tempfile.TemporaryDirectory() as td:
            repo_dir = Path(td) / "repo"
            plist_dir = repo_dir / "scripts" / "launchd"
            plist_dir.mkdir(parents=True)
            template = plistlib.dumps(
                {
                    "Label": "com.agentic-memory.kernel-api",
                    "ProgramArguments": ["/orig/scripts/kernel_api_server.sh"],
                    "WorkingDirectory": "/orig",
                    "EnvironmentVariables": {"MEMORY_KERNEL_SOCKET": "/orig/k.sock"},
                },
                fmt=plistlib.FMT_XML,
            )
            (plist_dir / KERNEL_PLIST_NAME).write_bytes(template)
            agents_dir = Path(td) / "LaunchAgents"
            agents_dir.mkdir()
            victim = Path(td) / "victim.plist"
            dest_plist = agents_dir / KERNEL_PLIST_NAME
            dest_plist.symlink_to(victim)

            with patch("sys.platform", "darwin"):
                res = install_kernel_launchagent(
                    repo_dir=repo_dir,
                    launch_agents_dir=agents_dir,
                    socket_path=Path(td) / "ok.sock",
                    runner=MagicMock(),
                )
            self.assertEqual(res["status"], "skipped")
            self.assertEqual(res["reason"], "unsafe_plist_destination")
            self.assertFalse(res["installed"])
            self.assertFalse(victim.exists())

            # Dangling symlink for LaunchAgents directory itself must also be rejected.
            symlink_agents = Path(td) / "LaunchAgentsLink"
            symlink_agents.symlink_to(Path(td) / "nonexistent-dir")
            with patch("sys.platform", "darwin"):
                res_dir = install_kernel_launchagent(
                    repo_dir=repo_dir,
                    launch_agents_dir=symlink_agents,
                    socket_path=Path(td) / "ok.sock",
                    runner=MagicMock(),
                )
            self.assertEqual(res_dir["status"], "skipped")
            self.assertEqual(res_dir["reason"], "unsafe_launch_agents_dir")

            # Control chars / NUL in socket_path must be rejected before writing.
            clean_agents = Path(td) / "CleanLaunchAgents"
            for bad_sock in (f"{td}/bad\x00.sock", f"{td}/bad\n.sock"):
                with patch("sys.platform", "darwin"):
                    res_bad = install_kernel_launchagent(
                        repo_dir=repo_dir,
                        launch_agents_dir=clean_agents,
                        socket_path=bad_sock,
                        runner=MagicMock(),
                    )
                self.assertEqual(res_bad["status"], "error")
                self.assertFalse(res_bad["installed"])
                self.assertFalse((clean_agents / KERNEL_PLIST_NAME).exists())

            # ensure_embedding_daemon forwards socket_path into install_kernel_launchagent.
            fwd_sock = Path(td) / "forwarded.sock"
            with patch("sys.platform", "darwin"):
                res_ens = ensure_embedding_daemon(
                    socket_path=fwd_sock,
                    install_launchagent=True,
                    repo_dir=repo_dir,
                    launch_agents_dir=clean_agents,
                    runner=MagicMock(return_value=MagicMock(returncode=0, stderr="")),
                    health_fn=lambda **_kw: False,
                )
            self.assertTrue(res_ens["installed"])
            parsed = plistlib.loads((clean_agents / KERNEL_PLIST_NAME).read_bytes())
            self.assertEqual(parsed["EnvironmentVariables"]["MEMORY_KERNEL_SOCKET"], str(fwd_sock))

    def test_ensure_embedding_daemon_fallback_and_running(self) -> None:
        from infra.embedding_daemon_installer import ensure_embedding_daemon

        res_ok = ensure_embedding_daemon(
            socket_path="/tmp/fake.sock",
            install_launchagent=False,
            health_fn=lambda **_kw: True,
        )
        self.assertEqual(res_ok["status"], "running")
        self.assertTrue(res_ok["daemon_healthy"])
        self.assertFalse(res_ok["fallback"])

        res_fb = ensure_embedding_daemon(
            socket_path="/tmp/fake.sock",
            install_launchagent=False,
            health_fn=lambda **_kw: False,
        )
        self.assertEqual(res_fb["status"], "fallback")
        self.assertFalse(res_fb["daemon_healthy"])
        self.assertTrue(res_fb["fallback"])

    def test_install_mcp_main_wires_daemon_env(self) -> None:
        import cli

        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td)
            oc_cfg = fake_home / ".opencode" / "mcp-configs" / "mcp-servers.json"
            oc_cfg.parent.mkdir(parents=True)
            oc_cfg.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")

            with patch("pathlib.Path.home", return_value=fake_home), \
                 patch.object(sys, "argv", ["cli.py", "install-mcp"]), \
                 patch(
                     "infra.embedding_daemon_installer.ensure_embedding_daemon",
                     return_value={"status": "fallback", "reason": "test", "daemon_healthy": False, "installed": False, "fallback": True},
                 ) as mock_ensure:
                cli.install_mcp_main()

            data = json.loads(oc_cfg.read_text(encoding="utf-8"))
            entry = data["mcpServers"]["agentic-memory"]
            self.assertEqual(entry["env"]["MEMORY_SHARED_EMBEDDING_DAEMON"], "1")
            mock_ensure.assert_called_once()

    def test_install_mcp_main_honors_no_daemon_at_argv1(self) -> None:
        import cli

        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td)
            oc_cfg = fake_home / ".opencode" / "mcp-configs" / "mcp-servers.json"
            oc_cfg.parent.mkdir(parents=True)
            oc_cfg.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")

            with patch("pathlib.Path.home", return_value=fake_home), \
                 patch.object(sys, "argv", ["agentic-memory-install-mcp", "--no-daemon"]), \
                 patch.dict(os.environ, {"MEMORY_NO_DAEMON_INSTALL": ""}, clear=False), \
                 patch(
                     "infra.embedding_daemon_installer.ensure_embedding_daemon",
                 ) as mock_ensure:
                cli.install_mcp_main()

            data = json.loads(oc_cfg.read_text(encoding="utf-8"))
            entry = data["mcpServers"]["agentic-memory"]
            self.assertNotIn("env", entry)
            mock_ensure.assert_not_called()

    def test_sync_server_no_error_log_on_loopback_without_token(self) -> None:
        from infra.sync_server import SyncServer, start_server_from_config

        class _Cfg:
            sync_enable_server = True
            sync_listen_host = "127.0.0.1"
            sync_listen_port = 9877
            sync_peers = ()

        captured: list[logging.LogRecord] = []

        class _Handler(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                captured.append(record)

        sync_logger = logging.getLogger("infra.sync_server")
        handler = _Handler()
        sync_logger.addHandler(handler)
        try:
            env_patch = {
                "MEMORY_SYNC_TOKEN": "",
                "MEMORY_API_TOKEN": "",
                "MEMORY_SYNC_ALLOW_UNAUTHENTICATED_LOOPBACK": "0",
                "MEMORY_SYNC_TOKEN_REQUIRED": "1",
            }
            with patch.dict(os.environ, env_patch, clear=False), \
                 patch("infra._lazy_imports.get_config", return_value=_Cfg()), \
                 patch("save_pipeline._crdt_agent_id", return_value="test-agent"):
                res = start_server_from_config("/tmp/nonexistent-tcw-pr8.db")

            self.assertIsNone(res)
            bad = [r for r in captured if r.levelno >= logging.WARNING]
            self.assertEqual(bad, [], f"unexpected sync_server warnings/errors: {[r.getMessage() for r in bad]}")

            # Direct SyncServer.start() still fails closed and returns False.
            with patch.dict(os.environ, env_patch, clear=False):
                srv = SyncServer(db_path="/tmp/nonexistent-tcw-pr8.db", agent_id="test", host="127.0.0.1", port=0)
                self.assertFalse(srv.start())
        finally:
            sync_logger.removeHandler(handler)

    def test_sync_server_non_loopback_without_token_still_refuses(self) -> None:
        from infra.sync_server import start_server_from_config

        class _Cfg:
            sync_enable_server = True
            sync_listen_host = "0.0.0.0"
            sync_listen_port = 9877
            sync_peers = ()

        env_patch = {
            "MEMORY_SYNC_TOKEN": "",
            "MEMORY_API_TOKEN": "",
            "MEMORY_SYNC_ALLOW_UNAUTHENTICATED_LOOPBACK": "1",
            "MEMORY_SYNC_TOKEN_REQUIRED": "0",
        }
        with patch.dict(os.environ, env_patch, clear=False), \
             patch("infra._lazy_imports.get_config", return_value=_Cfg()), \
             patch("save_pipeline._crdt_agent_id", return_value="test-agent"):
            self.assertIsNone(start_server_from_config("/tmp/nonexistent-tcw-pr8.db"))


class TestRerankerCacheParity(unittest.TestCase):
    """PR-8 Area 2: precompiled _TOKEN_RE, bounded cache, bit-identical outputs."""

    def setUp(self) -> None:
        from search.rerankers import clear_reranker_caches

        clear_reranker_caches()

    def tearDown(self) -> None:
        from search.rerankers import clear_reranker_caches

        clear_reranker_caches()

    @staticmethod
    def _baseline_ce_score(query: str, content: str, stopwords: frozenset[str]) -> float:
        def tok(text: str | None) -> list[str]:
            if not text:
                return []
            return [t for t in re.findall(r"[\w@#\.\+\-]+", text.lower(), flags=re.UNICODE) if t]

        if not query or not content:
            return 0.0
        q_tokens = tok(query)
        c_tokens = tok(content)
        if not q_tokens or not c_tokens:
            return 0.0
        q_freq: dict[str, int] = {}
        for t in q_tokens:
            q_freq[t] = q_freq.get(t, 0) + 1
        c_set = set(c_tokens)
        weighted_total = 0.0
        weighted_matched = 0.0
        for t, freq in q_freq.items():
            w = 1.0 / (1.0 + (freq - 1) * 0.5)
            if t in stopwords and len(t) <= 3:
                w *= 0.1
            weighted_total += w
            if t in c_set:
                weighted_matched += w
        if weighted_total <= 0:
            return 0.0
        coverage = weighted_matched / weighted_total
        bonus = 0.0
        if len(q_tokens) >= 2 and len(c_tokens) >= 2:
            q_bigrams = [(q_tokens[i], q_tokens[i + 1]) for i in range(len(q_tokens) - 1)]
            c_bigrams = {(c_tokens[i], c_tokens[i + 1]) for i in range(len(c_tokens) - 1)}
            matched = sum(1 for bg in q_bigrams if bg in c_bigrams)
            if q_bigrams:
                bonus = min(0.2, 0.2 * matched / len(q_bigrams))
        return min(1.0, coverage + bonus)

    def test_token_re_is_precompiled_and_matches_baseline(self) -> None:
        from search import rerankers

        self.assertIsInstance(rerankers._TOKEN_RE, re.Pattern)
        samples = [
            "Hello, world! c++ node.js @scope/pkg #tag foo-bar",
            "café naïve über 日本語 123.45",
            "   !!! ??? ...",
            "",
        ]
        for s in samples:
            expected = [t for t in re.findall(r"[\w@#\.\+\-]+", s.lower(), flags=re.UNICODE) if t]
            self.assertEqual(rerankers._tokenize_for_ce(s), expected)

    def test_cross_encoder_score_bit_identical_cached_vs_uncached(self) -> None:
        from search import rerankers

        queries = [
            "",
            "sqlite wal checkpoint",
            "the to of in sqlite",
            "c++ @scope #perf foo-bar foo-bar",
            "café naïve query",
            "x",
            "unmatched token zzz999",
        ]
        docs = [
            ("d0", ""),
            ("d1", "!!! ???"),
            ("d2", "sqlite"),
            ("d3", "SQLite WAL checkpoint PASSIVE mode reduces startup lock contention"),
            ("d4", "c++ @scope #perf foo-bar foo-bar and more tokens in sequence"),
            ("d5", "café naïve über query matching bigram"),
            ("d6", "completely unrelated document about gardening and recipes"),
        ]
        for q in queries:
            for mid, content in docs:
                baseline = self._baseline_ce_score(q, content, rerankers._CE_STOPWORDS)
                uncached = rerankers._cross_encoder_score(q, content)
                cached_cold = rerankers._cross_encoder_score(q, content, _doc_key=(mid, hash(content)))
                cached_warm = rerankers._cross_encoder_score(q, content, _doc_key=(mid, hash(content)))
                base_bits = struct.pack("d", baseline)
                self.assertEqual(struct.pack("d", uncached), base_bits, f"uncached mismatch q={q!r} d={mid}")
                self.assertEqual(struct.pack("d", cached_cold), base_bits, f"cold cache mismatch q={q!r} d={mid}")
                self.assertEqual(struct.pack("d", cached_warm), base_bits, f"warm cache mismatch q={q!r} d={mid}")

    def test_apply_ce_and_rrf_bit_identical_across_repeated_runs(self) -> None:
        from search import rerankers
        from search.scoring import _reciprocal_rank_fusion

        docs = [
            (f"m{i}", f"Doc {i} sqlite wal checkpoint reranker cache token {i % 3}", "a.md", "t", "2026-01-01", i, 0.3 + i * 0.05, 1.0, 3, 0, "2026-01-01", None)
            for i in range(12)
        ]
        query = "sqlite wal checkpoint reranker"
        with patch("infra._lazy_imports.get_config", return_value=MagicMock(reranker_disabled=False)):
            first = rerankers._apply_cross_encoder_rerank(query, docs, top_k=12, deep_rerank=False)
            second = rerankers._apply_cross_encoder_rerank(query, docs, top_k=12, deep_rerank=False)
        for r1, r2 in zip(first, second):
            self.assertEqual(r1[0], r2[0])
            self.assertEqual(struct.pack("d", r1[6]), struct.pack("d", r2[6]))

        # RRF determinism check
        list_a = [r[0] for r in first]
        list_b = [r[0] for r in second]
        self.assertEqual(_reciprocal_rank_fusion([list_a, list_b]), _reciprocal_rank_fusion([list_b, list_a]))

    def test_doc_cache_lru_bound_and_content_change_invalidation(self) -> None:
        from search import rerankers

        # Content change for same memory_id must produce fresh score.
        s1 = rerankers._cross_encoder_score("alpha beta", "alpha beta gamma", _doc_key=("same-id", hash("alpha beta gamma")))
        s2 = rerankers._cross_encoder_score("alpha beta", "unrelated words", _doc_key=("same-id", hash("unrelated words")))
        self.assertGreater(s1, 0.5)
        self.assertEqual(s2, 0.0)

        # LRU eviction strictly bounds cache size.
        rerankers.clear_reranker_caches()
        total = rerankers._CE_DOC_CACHE_MAX + 50
        for i in range(total):
            content = f"unique content number {i}"
            rerankers._get_ce_doc_features(f"id-{i}", content)
        self.assertLessEqual(len(rerankers._ce_doc_cache), rerankers._CE_DOC_CACHE_MAX)
        first_key = ("id-0", hash("unique content number 0"))
        self.assertNotIn(first_key, rerankers._ce_doc_cache)

        rerankers.clear_reranker_caches()
        self.assertEqual(len(rerankers._ce_doc_cache), 0)

    def test_doc_cache_skips_oversized_content_and_enforces_feature_budget(self) -> None:
        from search import rerankers

        rerankers.clear_reranker_caches()
        huge = "word " * (rerankers._CE_DOC_CACHE_MAX_CONTENT_CHARS // 4 + 10)
        self.assertGreater(len(huge), rerankers._CE_DOC_CACHE_MAX_CONTENT_CHARS)
        c_set, c_bigrams = rerankers._get_ce_doc_features("huge-id", huge)
        self.assertIn("word", c_set)
        self.assertEqual(c_bigrams, frozenset({("word", "word")}))
        self.assertEqual(len(rerankers._ce_doc_cache), 0)
        self.assertEqual(rerankers._ce_doc_cache_feature_count, 0)

        # Insert entries whose combined token+bigram feature count exceeds budget.
        budget = rerankers._CE_DOC_CACHE_MAX_FEATURES
        with patch.object(rerankers, "_CE_DOC_CACHE_MAX_FEATURES", 200):
            for i in range(40):
                doc = " ".join(f"tok{i}_{j}" for j in range(15))
                rerankers._get_ce_doc_features(f"b-{i}", doc)
            self.assertLessEqual(rerankers._ce_doc_cache_feature_count, 200)
            self.assertLess(len(rerankers._ce_doc_cache), 40)
        self.assertGreater(budget, 0)


class TestOptionalMLAndCircuitBreaker(unittest.TestCase):
    """PR-8 Area 3: optional ML memoization + openai_compatible circuit breaker."""

    def test_optional_ml_memoizes_missing_import_once(self) -> None:
        from infra import optional_ml

        name = "_tcw_pr8_fake_optional_ml_pkg"
        optional_ml.reset_optional_ml_cache(name)
        calls = 0

        def fake_import(mod_name: str):
            nonlocal calls
            calls += 1
            raise ImportError(f"no module named {mod_name}")

        with patch("infra.optional_ml.importlib.import_module", side_effect=fake_import):
            self.assertIsNone(optional_ml.try_import_optional(name))
            self.assertTrue(optional_ml.is_memoized_missing(name))
            self.assertIsNone(optional_ml.try_import_optional(name))
            self.assertIsNone(optional_ml.try_import_optional(name))
        self.assertEqual(calls, 1)

        optional_ml.reset_optional_ml_cache(name)
        self.assertFalse(optional_ml.is_memoized_missing(name))

    def test_optional_ml_honors_sys_modules_override_and_none(self) -> None:
        from infra import optional_ml

        name = "_tcw_pr8_patched_optional_ml"
        optional_ml.reset_optional_ml_cache(name)
        calls = 0

        def fake_import(mod_name: str):
            nonlocal calls
            calls += 1
            raise ImportError(f"missing {mod_name}")

        # First memoize a miss.
        with patch("infra.optional_ml.importlib.import_module", side_effect=fake_import):
            self.assertIsNone(optional_ml.try_import_optional(name))
        self.assertTrue(optional_ml.is_memoized_missing(name))
        self.assertEqual(calls, 1)

        # Live sys.modules injection must override the memoized miss.
        fake_mod = object()
        with patch.dict(sys.modules, {name: fake_mod}):
            self.assertIs(optional_ml.try_import_optional(name), fake_mod)

        # Explicit None in sys.modules must return None immediately without importing.
        with patch.dict(sys.modules, {name: None}), \
             patch("infra.optional_ml.importlib.import_module", side_effect=AssertionError("must not import")):
            self.assertIsNone(optional_ml.try_import_optional(name))

        # After teardown, patched module must not leak into private cache.
        self.assertNotIn(name, sys.modules)
        with patch("infra.optional_ml.importlib.import_module", side_effect=AssertionError("miss still memoized")):
            self.assertIsNone(optional_ml.try_import_optional(name))

        optional_ml.reset_optional_ml_cache(name)

    def test_openai_compatible_defaults_and_circuit_breaker_lifecycle(self) -> None:
        from fact.llm_providers import OpenAICompatibleProvider

        fake_now = [0.0]  # Verifies Optional[float] sentinel handles <= 0.0 clocks.

        def clock() -> float:
            return fake_now[0]

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"data": []}')

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                time.sleep(0.32)  # > 0.25s connect timeout, < 5.0s read timeout
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"choices": [{"message": {"content": "ok"}}]}')

            def log_message(self, format, *args):  # noqa: A002
                return

        srv = NoFQDNThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        srv_port = srv.server_address[1]
        endpoint = f"http://127.0.0.1:{srv_port}"
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            prov = OpenAICompatibleProvider(
                host=endpoint,
                model="test-model",
                timeout_s=5.0,
                clock=clock,
            )
            self.assertEqual(prov.connect_timeout_s, 0.25)
            self.assertEqual(prov.circuit_breaker_cooldown_s, 60.0)
            self.assertEqual(prov.circuit_breaker_state, "closed")

            # First call fails on this endpoint and opens circuit breaker for 60s.
            with patch.object(prov, "_request", side_effect=OSError("connection refused")):
                self.assertFalse(prov.is_available())
            self.assertEqual(prov.circuit_breaker_state, "open")

            # While open, generate() and is_available() skip network completely.
            with patch.object(prov, "_request", side_effect=AssertionError("should not hit network")):
                self.assertFalse(prov.is_available())
                self.assertEqual(prov.generate("hi"), "")

            # Advance 59s: still open.
            fake_now[0] += 59.0
            self.assertEqual(prov.circuit_breaker_state, "open")

            # Advance past 60s: half-open probe recovers against the SAME endpoint.
            fake_now[0] += 2.0
            self.assertEqual(prov.circuit_breaker_state, "half_open")
            self.assertTrue(prov.is_available())
            self.assertEqual(prov.circuit_breaker_state, "closed")
            # Read timeout (5.0s) is preserved independently of 0.25s connect timeout.
            self.assertEqual(prov.generate("hello"), "ok")

            # Explicit reset clears circuit state.
            prov._record_failure()
            self.assertEqual(prov.circuit_breaker_state, "open")
            prov.reset_circuit_breaker()
            self.assertEqual(prov.circuit_breaker_state, "closed")
        finally:
            srv.shutdown()
            srv.server_close()

        # Verify dead-port fast-fail timing against an unbound loopback port.
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        dead_port = sock.getsockname()[1]
        sock.close()
        dead_prov = OpenAICompatibleProvider(
            host=f"http://127.0.0.1:{dead_port}",
            model="test-model",
            timeout_s=5.0,
            clock=clock,
        )
        t0 = time.perf_counter()
        self.assertFalse(dead_prov.is_available())
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(elapsed_ms, 500.0)
        self.assertEqual(dead_prov.circuit_breaker_state, "open")

    def test_get_provider_shares_cb_registry_without_cross_host_leak(self) -> None:
        from fact import llm_providers

        llm_providers.reset_provider_cache()
        try:
            sock = socket.socket()
            sock.bind(("127.0.0.1", 0))
            dead_port = sock.getsockname()[1]
            sock.close()
            dead_host = f"http://127.0.0.1:{dead_port}"
            other_host = "http://127.0.0.1:65530"

            request_calls = 0
            orig_request = llm_providers.OpenAICompatibleProvider._request

            def counting_request(self_prov, *args, **kwargs):
                nonlocal request_calls
                request_calls += 1
                return orig_request(self_prov, *args, **kwargs)

            with patch.dict(
                os.environ,
                {
                    "MEMORY_LLM_PROVIDER": "openai_compatible",
                    "MEMORY_OPENAI_COMPATIBLE_HOST": dead_host,
                },
                clear=False,
            ), patch.object(llm_providers, "_FALLBACK_CHAIN", ["openai_compatible"]), \
                 patch.object(llm_providers.OpenAICompatibleProvider, "_request", new=counting_request):
                self.assertIsNone(llm_providers.get_provider())
                self.assertEqual(request_calls, 1)
                # Second get_provider() instantiates a fresh provider, but registry suppresses connect.
                self.assertIsNone(llm_providers.get_provider())
                self.assertEqual(request_calls, 1)

            # Different host must NOT inherit the dead endpoint's open circuit.
            other = llm_providers.OpenAICompatibleProvider(host=other_host, model="m")
            self.assertEqual(other.circuit_breaker_state, "closed")

            # Reassigning host must also isolate endpoint state.
            other.host = dead_host
            self.assertEqual(other.circuit_breaker_state, "open")
            other.host = other_host
            self.assertEqual(other.circuit_breaker_state, "closed")

            llm_providers.reset_circuit_breaker(host=dead_host)
            dead = llm_providers.OpenAICompatibleProvider(host=dead_host, model="m")
            self.assertEqual(dead.circuit_breaker_state, "closed")
        finally:
            llm_providers.reset_provider_cache()

    def test_openai_compatible_half_open_cancel_4xx_and_https_timeout(self) -> None:
        import http.client

        from fact.llm_providers import OpenAICompatibleProvider

        fake_now = [50.0]

        def clock() -> float:
            return fake_now[0]

        prov = OpenAICompatibleProvider(
            host="http://127.0.0.1:19999",
            model="m",
            timeout_s=5.0,
            clock=clock,
        )
        # Open breaker then advance to half-open.
        prov._record_failure()
        fake_now[0] += 61.0
        self.assertEqual(prov.circuit_breaker_state, "half_open")

        # CancelledError (BaseException) during half-open probe must not wedge breaker.
        with patch.object(prov, "_request", side_effect=asyncio.CancelledError()):
            with self.assertRaises(asyncio.CancelledError):
                prov.is_available()
        entry = prov._cb_entry()
        self.assertFalse(entry.half_open_in_flight)

        with patch.object(prov, "_request", side_effect=asyncio.CancelledError()):
            with self.assertRaises(asyncio.CancelledError):
                prov.generate("hi")
        self.assertFalse(entry.half_open_in_flight)

        # Subsequent probe succeeds and closes breaker.
        with patch.object(prov, "_request", return_value=(200, b'{"data": []}')):
            self.assertTrue(prov.is_available())
        self.assertEqual(prov.circuit_breaker_state, "closed")

        # HTTP 4xx in generate() must NOT open the breaker; HTTP 5xx MUST open it.
        with patch.object(prov, "_request", return_value=(400, b'{"error": "too long"}')):
            self.assertEqual(prov.generate("too long"), "")
        self.assertEqual(prov.circuit_breaker_state, "closed")
        self.assertFalse(entry.half_open_in_flight)

        with patch.object(prov, "_request", return_value=(503, b'{"error": "down"}')):
            self.assertEqual(prov.generate("hi"), "")
        self.assertEqual(prov.circuit_breaker_state, "open")

        # Half-open 4xx clears half_open_in_flight without extending/re-opening with new cooldown.
        fake_now[0] += 61.0
        with patch.object(prov, "_request", return_value=(422, b'{"error": "bad"}')):
            self.assertEqual(prov.generate("bad"), "")
        self.assertFalse(entry.half_open_in_flight)

        # HTTPS endpoint widens default connect timeout for TLS handshakes while HTTP stays 0.25s.
        seen_timeouts: list[tuple[str, float]] = []

        class _FakeConn:
            def __init__(self, kind: str, _host: str, _port: int, timeout: float):
                seen_timeouts.append((kind, timeout))
                self.sock = None

            def connect(self):
                raise OSError("stop")

            def close(self):
                return None

        with patch.dict(os.environ, {"MEMORY_OPENAI_COMPATIBLE_CONNECT_TIMEOUT_S": ""}, clear=False), \
             patch.object(http.client, "HTTPSConnection", side_effect=lambda h, p, timeout: _FakeConn("https", h, p, timeout)), \
             patch.object(http.client, "HTTPConnection", side_effect=lambda h, p, timeout: _FakeConn("http", h, p, timeout)):
            p_https = OpenAICompatibleProvider(host="https://example.invalid:8443", model="m", clock=clock)
            p_http = OpenAICompatibleProvider(host="http://127.0.0.1:8443", model="m", clock=clock)
            p_https.is_available()
            p_http.is_available()

        self.assertEqual(seen_timeouts[0], ("https", OpenAICompatibleProvider.DEFAULT_HTTPS_CONNECT_TIMEOUT_S))
        self.assertEqual(seen_timeouts[1], ("http", OpenAICompatibleProvider.DEFAULT_CONNECT_TIMEOUT_S))


class TestNonBlockingWalCheckpointStartup(unittest.TestCase):
    """PR-8 Area 4: non-blocking background WAL checkpoint + post-initialize hook."""

    def test_schedule_startup_wal_checkpoint_is_non_blocking_daemon(self) -> None:
        from infra import db as db_mod

        old_done = db_mod._STARTUP_CHECKPOINT_DONE
        old_shutdown = db_mod._startup_checkpoint_shutdown
        db_mod._STARTUP_CHECKPOINT_DONE = False
        db_mod._startup_checkpoint_shutdown = False
        started = threading.Event()
        release = threading.Event()

        def slow_checkpoint(_path: Path, wal_size_threshold_mb: float = 10.0) -> dict:
            started.set()
            release.wait(timeout=2.0)
            return {"status": "done", "ok": True}

        try:
            with tempfile.TemporaryDirectory() as td:
                db_path = Path(td) / "memory.db"
                conn = sqlite3.connect(str(db_path))
                try:
                    conn.execute("PRAGMA journal_mode=WAL")
                    conn.execute("CREATE TABLE t (x TEXT)")
                    conn.commit()
                    wal_path = Path(td) / "memory.db-wal"
                    wal_path.write_bytes(b"0" * (11 * 1024 * 1024))

                    with patch("infra._lazy_imports.get_config", return_value=MagicMock(wal_checkpoint_startup=True)), \
                         patch.object(db_mod, "wal_checkpoint_idle", side_effect=slow_checkpoint):
                        t0 = time.perf_counter()
                        thread = db_mod.schedule_startup_wal_checkpoint(db_path, wal_size_threshold_mb=10.0)
                        elapsed_ms = (time.perf_counter() - t0) * 1000.0
                        self.assertIsNotNone(thread)
                        assert thread is not None
                        self.assertTrue(thread.daemon)
                        self.assertLess(elapsed_ms, 100.0)
                        self.assertTrue(started.wait(timeout=1.0))
                        release.set()
                        thread.join(timeout=1.0)
                finally:
                    conn.close()
        finally:
            release.set()
            db_mod.stop_startup_wal_checkpoint(timeout_s=0.5)
            db_mod._STARTUP_CHECKPOINT_DONE = old_done
            db_mod._startup_checkpoint_shutdown = old_shutdown

    def test_stop_during_wal_check_prevents_thread_spawn_and_missing_db_not_created(self) -> None:
        from infra import db as db_mod

        old_done = db_mod._STARTUP_CHECKPOINT_DONE
        old_shutdown = db_mod._startup_checkpoint_shutdown
        db_mod._STARTUP_CHECKPOINT_DONE = False
        db_mod._startup_checkpoint_shutdown = False
        try:
            with tempfile.TemporaryDirectory() as td:
                missing_db = Path(td) / "deleted.db"
                (Path(td) / "deleted.db-wal").write_bytes(b"0" * (11 * 1024 * 1024))

                # wal_checkpoint_idle must NOT recreate a deleted DB file via default rwc mode.
                res = db_mod.wal_checkpoint_idle(missing_db, wal_size_threshold_mb=10.0)
                self.assertEqual(res["status"], "skipped")
                self.assertEqual(res["reason"], "db_missing")
                self.assertFalse(res["ok"])
                self.assertFalse(missing_db.exists())

                # Calling stop during _wal_exceeds_threshold must prevent spawning a thread.
                def stop_mid_check(_path: Path, _thresh: float) -> bool:
                    db_mod.stop_startup_wal_checkpoint(timeout_s=0.1)
                    return True

                with patch("infra._lazy_imports.get_config", return_value=MagicMock(wal_checkpoint_startup=True)), \
                     patch.object(db_mod, "_wal_exceeds_threshold", side_effect=stop_mid_check):
                    thread = db_mod.schedule_startup_wal_checkpoint(missing_db, wal_size_threshold_mb=10.0)
                self.assertIsNone(thread)
        finally:
            db_mod._STARTUP_CHECKPOINT_DONE = old_done
            db_mod._startup_checkpoint_shutdown = old_shutdown

    def test_schedule_respects_disabled_config_flag(self) -> None:
        from infra import db as db_mod

        old_done = db_mod._STARTUP_CHECKPOINT_DONE
        old_shutdown = db_mod._startup_checkpoint_shutdown
        db_mod._STARTUP_CHECKPOINT_DONE = False
        db_mod._startup_checkpoint_shutdown = False
        try:
            with patch("infra._lazy_imports.get_config", return_value=MagicMock(wal_checkpoint_startup=False)):
                res = db_mod.schedule_startup_wal_checkpoint(Path("/tmp/unused.db"))
            self.assertIsNone(res)
            self.assertFalse(db_mod._STARTUP_CHECKPOINT_DONE)
        finally:
            db_mod._STARTUP_CHECKPOINT_DONE = old_done
            db_mod._startup_checkpoint_shutdown = old_shutdown

    def test_post_initialize_hook_fires_after_first_send_once(self) -> None:
        import memory_mcp

        events: list[str] = []

        class _FakeSendStream:
            async def send(self, item):
                events.append(f"send:{item}")

            async def aclose(self):
                events.append("aclose")

            def clone(self):
                return self

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

        class _FakeLowLevel:
            async def run(self, _read, write_stream, *_args, **_kwargs):
                cloned = write_stream.clone()
                await write_stream.send("initialize_result")
                await cloned.send("second_msg")

        class _FakeMCP:
            def __init__(self):
                self._mcp_server = _FakeLowLevel()

        fake_mcp = _FakeMCP()
        self.assertTrue(memory_mcp._install_post_initialize_wal_checkpoint(fake_mcp, "/tmp/hook.db"))

        def fake_schedule(path: Path):
            events.append(f"ckpt:{path.name}")
            return None

        with patch("infra.db.schedule_startup_wal_checkpoint", side_effect=fake_schedule), \
             patch("infra.db.stop_startup_wal_checkpoint") as mock_stop:
            asyncio.run(fake_mcp._mcp_server.run(None, _FakeSendStream()))

        self.assertEqual(events, ["send:initialize_result", "ckpt:hook.db", "send:second_msg"])
        mock_stop.assert_called_once()


if __name__ == "__main__":
    unittest.main()
