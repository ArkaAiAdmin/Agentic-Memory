#!/usr/bin/env python3
"""CW-R1-K7 unit tests: gate self-loopback sync_server_daemon spawn."""

from __future__ import annotations

import importlib.util
import os
import socket
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
CRON_DIR = REPO_ROOT / "cron"


def _load_cron_crdt_sync() -> ModuleType:
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    if str(CRON_DIR) not in sys.path:
        sys.path.insert(0, str(CRON_DIR))
    prev_cwd = os.getcwd()
    try:
        spec = importlib.util.spec_from_file_location(
            "cron_crdt_sync_k7",
            CRON_DIR / "cron_crdt_sync.py",
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        os.chdir(prev_cwd)


cron_crdt_sync = _load_cron_crdt_sync()


def _make_sqlite_db(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE IF NOT EXISTS memories (id TEXT PRIMARY KEY)")
    conn.commit()
    conn.close()
    return path


def _make_cfg(
    db_path: Path,
    peers: tuple,
    *,
    listen_host: str = "127.0.0.1",
    listen_port: int = 9877,
    enable_server: bool = True,
) -> SimpleNamespace:
    return SimpleNamespace(
        db_path=str(db_path),
        sync_peers=peers,
        sync_listen_host=listen_host,
        sync_listen_port=listen_port,
        sync_enable_server=enable_server,
    )


def _mock_proc() -> MagicMock:
    proc = MagicMock()
    proc.terminate.return_value = None
    proc.wait.return_value = 0
    return proc


class TestCronCrdtSyncSelfLoopbackGate(unittest.TestCase):
    """Verify CW-R1-K7 red-team spec guarantees."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="cw_r1_k7_")
        self.tmpdir = Path(self._tmp.name)
        self.db_a = _make_sqlite_db(self.tmpdir / "a" / "memory.db")
        self.db_b = _make_sqlite_db(self.tmpdir / "b" / "memory.db")
        self._saved_env = os.environ.get("MEMORY_DB_PATH")
        self._saved_argv = sys.argv[:]
        sys.argv = ["cron_crdt_sync.py"]

    def tearDown(self):
        sys.argv = self._saved_argv
        if self._saved_env is None:
            os.environ.pop("MEMORY_DB_PATH", None)
        else:
            os.environ["MEMORY_DB_PATH"] = self._saved_env
        self._tmp.cleanup()

    def _run_main_with_mocks(
        self,
        cfg: SimpleNamespace,
        *,
        local_agent_id: str = "agent-local",
        initially_listening: bool = False,
        env_db_path: Path | None = None,
        sync_result: dict | None = None,
    ) -> tuple[int, MagicMock, MagicMock]:
        state = {"listening": initially_listening}

        def _fake_listen(_host, _port):
            return state["listening"]

        def _fake_popen(*_args, **_kwargs):
            state["listening"] = True
            return _mock_proc()

        popen_mock = MagicMock(side_effect=_fake_popen)
        sync_mock = MagicMock(
            return_value=sync_result
            or {"success": True, "push": {"total": 0}, "pull": {"total": 0}, "duration_ms": 1}
        )

        os.environ["MEMORY_DB_PATH"] = str(env_db_path or cfg.db_path)
        with (
            patch.object(cron_crdt_sync, "acquire_lock_or_exit"),
            patch.object(cron_crdt_sync, "get_config", return_value=cfg),
            patch.object(cron_crdt_sync, "_server_is_listening", side_effect=_fake_listen),
            patch.object(cron_crdt_sync.subprocess, "Popen", popen_mock),
            patch.object(cron_crdt_sync.time, "sleep"),
            patch("save.crdt_helpers._crdt_agent_id", return_value=local_agent_id),
            patch("infra.sync_client.sync_with_peer", sync_mock),
            patch("infra.sync_client.sync_kg_with_peer", return_value={"pulled": 0, "pushed": 0}),
            patch("infra.sync_client.sync_agents_with_peer", return_value={"pulled": 0, "pushed": 0}),
        ):
            rc = cron_crdt_sync.main()
        return rc, popen_mock, sync_mock

    def test_self_loopback_skips_spawn_for_all_loopback_literals(self):
        """127.0.0.1, localhost, and ::1 targeting local DB skip daemon spawn."""
        for host, url in (
            ("127.0.0.1", "http://127.0.0.1:9877"),
            ("localhost", "http://localhost:9877"),
            ("::1", "http://[::1]:9877"),
        ):
            with self.subTest(host=host):
                peers = ({"name": "self", "url": url, "agent_id": "agent-other"},)
                cfg = _make_cfg(self.db_a, peers, listen_host=host, listen_port=9877)
                self.assertTrue(cfg.sync_peers)
                self.assertEqual(os.path.realpath(cfg.db_path), os.path.realpath(self.db_a))

                rc, popen_mock, sync_mock = self._run_main_with_mocks(cfg)
                self.assertEqual(rc, 0)
                self.assertEqual(popen_mock.call_count, 0)
                self.assertEqual(sync_mock.call_count, 0)

    def test_symlink_same_db_skips_spawn(self):
        """Symlinked DB path resolving via realpath to cfg.db_path skips spawn."""
        link_db = self.tmpdir / "alias_memory.db"
        os.symlink(self.db_a, link_db)
        self.assertNotEqual(str(link_db), str(self.db_a))
        self.assertEqual(os.path.realpath(link_db), os.path.realpath(self.db_a))

        peers = (
            {
                "name": "self-symlink",
                "url": "http://127.0.0.1:9877",
                "agent_id": "agent-other",
                "db_path": str(link_db),
            },
        )
        cfg = _make_cfg(self.db_a, peers, listen_port=9877)
        self.assertTrue(cfg.sync_peers)
        rc, popen_mock, sync_mock = self._run_main_with_mocks(cfg)
        self.assertEqual(rc, 0)
        self.assertEqual(popen_mock.call_count, 0)
        self.assertEqual(sync_mock.call_count, 0)

    def test_direct_start_local_sync_server_skips_self_loopback(self):
        """Calling _start_local_sync_server directly also skips self-loopback."""
        peers = (
            {
                "name": "self",
                "url": "http://127.0.0.1:9877",
                "agent_id": "agent-other",
            },
        )
        cfg = _make_cfg(self.db_a, peers, listen_port=9877)
        self.assertTrue(cfg.sync_peers)
        popen_mock = MagicMock(return_value=_mock_proc())
        with (
            patch.object(cron_crdt_sync, "_server_is_listening", return_value=False),
            patch.object(cron_crdt_sync.subprocess, "Popen", popen_mock),
        ):
            proc = cron_crdt_sync._start_local_sync_server(cfg)
        self.assertIsNone(proc)
        self.assertEqual(popen_mock.call_count, 0)

    def test_distinct_db_peer_spawns_and_syncs(self):
        """Loopback peer declaring a distinct DB MUST spawn and run sync."""
        self.assertNotEqual(os.path.realpath(self.db_a), os.path.realpath(self.db_b))
        peers = (
            {
                "name": "peer-b",
                "url": "http://127.0.0.1:9878",
                "agent_id": "agent-B",
                "db_path": str(self.db_b),
            },
        )
        cfg = _make_cfg(self.db_a, peers, listen_port=9877)
        rc, popen_mock, sync_mock = self._run_main_with_mocks(cfg)
        self.assertEqual(rc, 0)
        self.assertEqual(popen_mock.call_count, 1)
        self.assertEqual(sync_mock.call_count, 1)

    def test_remote_peer_spawns_and_syncs(self):
        """Non-loopback peer MUST spawn local sync server and run sync."""
        peers = (
            {
                "name": "remote",
                "url": "http://10.0.0.5:9877",
                "agent_id": "agent-R",
            },
        )
        cfg = _make_cfg(self.db_a, peers, listen_port=9877)
        rc, popen_mock, sync_mock = self._run_main_with_mocks(cfg)
        self.assertEqual(rc, 0)
        self.assertEqual(popen_mock.call_count, 1)
        self.assertEqual(sync_mock.call_count, 1)

    def test_mixed_peers_skip_self_but_sync_remote(self):
        """One self-loopback + one remote peer: spawn once, sync only remote."""
        peers = (
            {"name": "self", "url": "http://127.0.0.1:9877", "agent_id": "agent-other"},
            {"name": "remote", "url": "http://10.0.0.5:9877", "agent_id": "agent-R"},
        )
        cfg = _make_cfg(self.db_a, peers, listen_port=9877)
        rc, popen_mock, sync_mock = self._run_main_with_mocks(cfg)
        self.assertEqual(rc, 0)
        self.assertEqual(popen_mock.call_count, 1)
        self.assertEqual(sync_mock.call_count, 1)
        self.assertEqual(sync_mock.call_args.kwargs["peer_name"], "remote")

    def test_fail_closed_on_malformed_url_and_bad_port(self):
        """Malformed peer URL or invalid port must fall through to normal sync."""
        for bad_url in (
            "http://127.0.0.1:notaport",
            "ftp://127.0.0.1:9877",
            "http://user@127.0.0.1:9877",
            "http://127.0.0.1:9877\x00",
        ):
            with self.subTest(bad_url=bad_url):
                peers = ({"name": "bad", "url": bad_url, "agent_id": "agent-B"},)
                cfg = _make_cfg(self.db_a, peers, listen_port=9877)
                rc, popen_mock, sync_mock = self._run_main_with_mocks(cfg)
                self.assertEqual(rc, 0)
                self.assertEqual(popen_mock.call_count, 1)
                self.assertEqual(sync_mock.call_count, 1)

    def test_fail_closed_on_dns_error_and_non_loopback_resolution(self):
        """DNS errors or non-loopback localhost resolution must fall through."""
        peers = ({"name": "lh", "url": "http://localhost:9877", "agent_id": "agent-B"},)
        cfg = _make_cfg(self.db_a, peers, listen_host="localhost", listen_port=9877)

        with patch.object(cron_crdt_sync.socket, "getaddrinfo", side_effect=socket.gaierror("boom")):
            rc, popen_mock, sync_mock = self._run_main_with_mocks(cfg)
        self.assertEqual(rc, 0)
        self.assertEqual(popen_mock.call_count, 1)
        self.assertEqual(sync_mock.call_count, 1)

        non_loopback = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.10", 9877))]
        with patch.object(cron_crdt_sync.socket, "getaddrinfo", return_value=non_loopback):
            rc, popen_mock, sync_mock = self._run_main_with_mocks(cfg)
        self.assertEqual(rc, 0)
        self.assertEqual(popen_mock.call_count, 1)
        self.assertEqual(sync_mock.call_count, 1)

    def test_fail_closed_on_realpath_error(self):
        """OSError from os.path.realpath must fall through to normal sync."""
        peers = ({"name": "self", "url": "http://127.0.0.1:9877", "agent_id": "agent-B"},)
        cfg = _make_cfg(self.db_a, peers, listen_port=9877)
        with patch.object(cron_crdt_sync.os.path, "realpath", side_effect=OSError("perm")):
            rc, popen_mock, sync_mock = self._run_main_with_mocks(cfg)
        self.assertEqual(rc, 0)
        self.assertEqual(popen_mock.call_count, 1)
        self.assertEqual(sync_mock.call_count, 1)

    def test_fail_closed_on_corrupt_unreadable_sqlite_db(self):
        """Corrupt DB failing read-only SQLite open must fall through."""
        corrupt_db = self.tmpdir / "corrupt.db"
        corrupt_db.write_bytes(b"not a valid sqlite database header")
        peers = ({"name": "self", "url": "http://127.0.0.1:9877", "agent_id": "agent-B"},)
        cfg = _make_cfg(corrupt_db, peers, listen_port=9877)
        self.assertTrue(corrupt_db.exists())
        rc, popen_mock, sync_mock = self._run_main_with_mocks(cfg)
        self.assertEqual(rc, 0)
        self.assertEqual(popen_mock.call_count, 1)
        self.assertEqual(sync_mock.call_count, 1)

    def test_distinct_env_db_path_spawns_and_syncs(self):
        """MEMORY_DB_PATH differing from cfg.db_path MUST spawn and sync."""
        self.assertNotEqual(os.path.realpath(self.db_a), os.path.realpath(self.db_b))
        peers = (
            {
                "name": "cfg-db-peer",
                "url": "http://127.0.0.1:9877",
                "agent_id": "agent-B",
            },
        )
        cfg = _make_cfg(self.db_a, peers, listen_port=9877)
        rc, popen_mock, sync_mock = self._run_main_with_mocks(
            cfg, env_db_path=self.db_b
        )
        self.assertEqual(rc, 0)
        self.assertEqual(popen_mock.call_count, 1)
        self.assertEqual(sync_mock.call_count, 1)

    def test_external_listener_on_same_port_still_syncs_without_spawning(self):
        """Already-listening external server with unknown DB: 0 spawns, 1 sync."""
        peers = ({"name": "ext", "url": "http://127.0.0.1:9877", "agent_id": "agent-ext"},)
        cfg = _make_cfg(self.db_a, peers, listen_port=9877)
        rc, popen_mock, sync_mock = self._run_main_with_mocks(
            cfg, initially_listening=True
        )
        self.assertEqual(rc, 0)
        self.assertEqual(popen_mock.call_count, 0)
        self.assertEqual(sync_mock.call_count, 1)

    def test_same_agent_id_loopback_skips_spawn(self):
        """Peer matching local_agent_id on loopback skips spawn cleanly."""
        peers = ({"name": "me", "url": "http://127.0.0.1:9877", "agent_id": "agent-local"},)
        cfg = _make_cfg(self.db_a, peers, listen_port=9877)
        rc, popen_mock, sync_mock = self._run_main_with_mocks(
            cfg, local_agent_id="agent-local", initially_listening=False
        )
        self.assertEqual(rc, 0)
        self.assertEqual(popen_mock.call_count, 0)
        self.assertEqual(sync_mock.call_count, 0)


if __name__ == "__main__":
    unittest.main()
