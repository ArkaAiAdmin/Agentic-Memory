"""Tests for W7-C bounded file-identity + schema_version tenant schema cache.

Covers cache hit fast path, schema DDL invalidation, file unlink/recreate
inode invalidation, in-memory DB bypass, rolled-back DDL non-poisoning,
in-flight probe race guard, LRU bound, immutability, thread safety,
temp-table shadowing isolation, fail-closed PRAGMA errors, and end-to-end
/api/v1/query multi-tenant isolation.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

INSTALL_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(INSTALL_DIR))

from infra import sync_server  # noqa: E402
from infra.sync_server import (  # noqa: E402
    SyncServer,
    _MAX_QUERY_SCHEMA_CACHE_ENTRIES,
    _QUERY_SCHEMA_CACHE,
    _clear_query_tenant_schema_cache,
    _get_main_db_identity,
    _resolve_query_tenant_tables,
)


def _init_db(db_path: Path, *, with_tenant_id: bool = True, extra_tables: tuple[str, ...] = ()) -> None:
    conn = sqlite3.connect(str(db_path), timeout=10)
    if with_tenant_id:
        conn.execute(
            "CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT, tenant_id TEXT NOT NULL)"
        )
    else:
        conn.execute("CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT)")
    for tbl in extra_tables:
        conn.execute(f"CREATE TABLE {tbl} (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL)")
    conn.commit()
    conn.close()


def _open_ro(db_path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True, timeout=10.0)


def _wait_for_server(host: str, port: int, timeout: float = 5.0) -> None:
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.02)
    raise RuntimeError(f"Server {host}:{port} did not start within {timeout}s")


class TestSyncSchemaProbeCache(unittest.TestCase):
    def setUp(self) -> None:
        _clear_query_tenant_schema_cache()
        self._tmp = tempfile.TemporaryDirectory(prefix="w7c_schema_cache_")
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        _clear_query_tenant_schema_cache()
        self._tmp.cleanup()

    def test_cache_hit_skips_probe_and_returns_immutable_sets(self) -> None:
        db = self.tmp_dir / "mem.db"
        _init_db(db, with_tenant_id=True, extra_tables=("sessions",))

        orig_probe = sync_server._probe_query_tenant_tables
        calls = 0

        def counting_probe(conn: sqlite3.Connection):
            nonlocal calls
            calls += 1
            return orig_probe(conn)

        with mock.patch.object(sync_server, "_probe_query_tenant_tables", side_effect=counting_probe):
            for _ in range(5):
                conn = _open_ro(db)
                try:
                    scoped, unmapped = _resolve_query_tenant_tables(conn)
                finally:
                    conn.close()
                self.assertIsInstance(scoped, frozenset)
                self.assertIsInstance(unmapped, frozenset)
                self.assertEqual(scoped, frozenset({"memories", "sessions"}))
                self.assertEqual(unmapped, frozenset())

        self.assertEqual(calls, 1)
        self.assertEqual(len(_QUERY_SCHEMA_CACHE), 1)

    def test_schema_ddl_invalidates_cache_via_schema_version(self) -> None:
        db = self.tmp_dir / "ddl.db"
        _init_db(db, with_tenant_id=False)

        conn = _open_ro(db)
        try:
            scoped, unmapped = _resolve_query_tenant_tables(conn)
            self.assertEqual(scoped, frozenset())
            self.assertEqual(unmapped, frozenset({"memories"}))
        finally:
            conn.close()

        # ALTER TABLE bumps main.schema_version
        wconn = sqlite3.connect(str(db))
        wconn.execute("ALTER TABLE memories ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default'")
        wconn.commit()
        wconn.close()

        conn = _open_ro(db)
        try:
            scoped, unmapped = _resolve_query_tenant_tables(conn)
            self.assertEqual(scoped, frozenset({"memories"}))
            self.assertEqual(unmapped, frozenset())
        finally:
            conn.close()

        # CREATE TABLE bumps main.schema_version again
        wconn = sqlite3.connect(str(db))
        wconn.execute("CREATE TABLE facts (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL)")
        wconn.commit()
        wconn.close()

        conn = _open_ro(db)
        try:
            scoped, unmapped = _resolve_query_tenant_tables(conn)
            self.assertEqual(scoped, frozenset({"facts", "memories"}))
            self.assertEqual(unmapped, frozenset())
        finally:
            conn.close()

    def test_unlink_and_recreate_same_path_invalidates_by_inode(self) -> None:
        db = self.tmp_dir / "replace.db"
        _init_db(db, with_tenant_id=True)
        old_ino = os.stat(db).st_ino

        conn = _open_ro(db)
        try:
            scoped, unmapped = _resolve_query_tenant_tables(conn)
            self.assertEqual(scoped, frozenset({"memories"}))
            self.assertEqual(unmapped, frozenset())
        finally:
            conn.close()

        # Keep an open handle to the unlinked file on POSIX to guarantee a fresh inode.
        stale_fd = os.open(str(db), os.O_RDONLY)
        try:
            db.unlink()
            _init_db(db, with_tenant_id=False)
            new_ino = os.stat(db).st_ino
            self.assertNotEqual(old_ino, new_ino)

            conn = _open_ro(db)
            try:
                scoped, unmapped = _resolve_query_tenant_tables(conn)
                self.assertEqual(scoped, frozenset())
                self.assertEqual(unmapped, frozenset({"memories"}))
            finally:
                conn.close()
        finally:
            os.close(stale_fd)

    def test_in_memory_and_unstatable_dbs_bypass_cache(self) -> None:
        uris = [
            (":memory:", False),
            ("file::memory:?cache=shared", True),
            ("file:w7c_mem_bypass?mode=memory&cache=shared", True),
        ]
        for target, use_uri in uris:
            conn = sqlite3.connect(target, uri=use_uri)
            try:
                conn.execute("CREATE TABLE IF NOT EXISTS memories (id TEXT, tenant_id TEXT)")
                self.assertIsNone(_get_main_db_identity(conn))
                scoped, unmapped = _resolve_query_tenant_tables(conn)
                self.assertEqual(scoped, frozenset({"memories"}))
                self.assertEqual(unmapped, frozenset())
            finally:
                conn.close()

        # Ensure fake/un-stat-able/mode=memory database_list strings return None
        class _FakeConn:
            def __init__(self, path: str) -> None:
                self._path = path

            def execute(self, sql: str):
                class _Cur:
                    def __init__(self, p: str) -> None:
                        self._p = p

                    def fetchall(self):
                        return [(0, "main", self._p)]

                return _Cur(self._path)

        for bad in ("", ":memory:", "file::memory:", "file:/tmp/x.db?mode=memory", str(self.tmp_dir / "missing.db")):
            self.assertIsNone(_get_main_db_identity(_FakeConn(bad)))  # type: ignore[arg-type]

        self.assertEqual(len(_QUERY_SCHEMA_CACHE), 0)

    def test_rolled_back_ddl_does_not_poison_cache(self) -> None:
        db = self.tmp_dir / "rollback.db"
        _init_db(db, with_tenant_id=False)

        # Warm cache with committed schema (no tenant_id)
        rconn = _open_ro(db)
        try:
            scoped, unmapped = _resolve_query_tenant_tables(rconn)
            self.assertEqual(scoped, frozenset())
            self.assertEqual(unmapped, frozenset({"memories"}))
        finally:
            rconn.close()

        # Perform uncommitted DDL and probe inside the open transaction
        wconn = sqlite3.connect(str(db), isolation_level=None)
        try:
            wconn.execute("BEGIN IMMEDIATE")
            wconn.execute("ALTER TABLE memories ADD COLUMN tenant_id TEXT DEFAULT 'x'")
            self.assertTrue(wconn.in_transaction)
            scoped_tx, unmapped_tx = _resolve_query_tenant_tables(wconn)
            self.assertEqual(scoped_tx, frozenset({"memories"}))
            self.assertEqual(unmapped_tx, frozenset())
            # Roll back before commit
            wconn.execute("ROLLBACK")
        finally:
            wconn.close()

        # Fresh read must still observe the real committed schema (no tenant_id)
        rconn = _open_ro(db)
        try:
            scoped_after, unmapped_after = _resolve_query_tenant_tables(rconn)
            self.assertEqual(scoped_after, frozenset())
            self.assertEqual(unmapped_after, frozenset({"memories"}))
        finally:
            rconn.close()

        # Now commit a *different* DDL that reaches the same next schema_version integer
        wconn = sqlite3.connect(str(db))
        wconn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL)")
        wconn.commit()
        wconn.close()

        rconn = _open_ro(db)
        try:
            scoped_final, unmapped_final = _resolve_query_tenant_tables(rconn)
            self.assertEqual(scoped_final, frozenset({"sessions"}))
            self.assertEqual(unmapped_final, frozenset({"memories"}))
        finally:
            rconn.close()

    def test_in_flight_schema_change_during_probe_is_not_cached(self) -> None:
        db = self.tmp_dir / "race.db"
        _init_db(db, with_tenant_id=True)

        conn = _open_ro(db)
        try:
            with mock.patch.object(sync_server, "_read_main_schema_version", side_effect=[1, 2]):
                scoped, unmapped = _resolve_query_tenant_tables(conn)
                self.assertEqual(scoped, frozenset({"memories"}))
                self.assertEqual(unmapped, frozenset())
        finally:
            conn.close()

        self.assertEqual(len(_QUERY_SCHEMA_CACHE), 0)

    def test_cache_is_bounded_with_lru_eviction(self) -> None:
        total = _MAX_QUERY_SCHEMA_CACHE_ENTRIES + 12
        dbs = []
        for idx in range(total):
            db = self.tmp_dir / f"db_{idx}.db"
            _init_db(db, with_tenant_id=True)
            dbs.append(db)
            conn = _open_ro(db)
            try:
                _resolve_query_tenant_tables(conn)
            finally:
                conn.close()

        self.assertEqual(len(_QUERY_SCHEMA_CACHE), _MAX_QUERY_SCHEMA_CACHE_ENTRIES)
        cached_paths = {k[2] for k in _QUERY_SCHEMA_CACHE}
        self.assertNotIn(str(dbs[0].resolve()), cached_paths)
        self.assertIn(str(dbs[-1].resolve()), cached_paths)

    def test_lru_promotion_prevents_eviction_of_recently_used_entry(self) -> None:
        dbs: list[Path] = []
        for idx in range(_MAX_QUERY_SCHEMA_CACHE_ENTRIES):
            db = self.tmp_dir / f"lru_{idx}.db"
            _init_db(db, with_tenant_id=True)
            dbs.append(db)
            conn = _open_ro(db)
            try:
                _resolve_query_tenant_tables(conn)
            finally:
                conn.close()

        # Re-access dbs[0] so move_to_end() promotes it ahead of dbs[1].
        conn = _open_ro(dbs[0])
        try:
            _resolve_query_tenant_tables(conn)
        finally:
            conn.close()

        newest = self.tmp_dir / f"lru_{_MAX_QUERY_SCHEMA_CACHE_ENTRIES}.db"
        _init_db(newest, with_tenant_id=True)
        conn = _open_ro(newest)
        try:
            _resolve_query_tenant_tables(conn)
        finally:
            conn.close()

        self.assertEqual(len(_QUERY_SCHEMA_CACHE), _MAX_QUERY_SCHEMA_CACHE_ENTRIES)
        cached_paths = {k[2] for k in _QUERY_SCHEMA_CACHE}
        self.assertIn(str(dbs[0].resolve()), cached_paths)
        self.assertNotIn(str(dbs[1].resolve()), cached_paths)
        self.assertIn(str(newest.resolve()), cached_paths)

    def test_in_place_overwrite_copyfile_and_backup_with_equal_schema_version(self) -> None:
        for mode in ("copyfile", "backup"):
            with self.subTest(mode=mode):
                _clear_query_tenant_schema_cache()
                db = self.tmp_dir / f"inplace_{mode}.db"
                alt = self.tmp_dir / f"inplace_alt_{mode}.db"
                _init_db(db, with_tenant_id=True)
                _init_db(alt, with_tenant_id=False)

                rconn = _open_ro(db)
                try:
                    sv_old = sync_server._read_main_schema_version(rconn)
                    old_id = _get_main_db_identity(rconn)
                    self.assertIsNotNone(old_id)
                    scoped, unmapped = _resolve_query_tenant_tables(rconn)
                    self.assertEqual(scoped, frozenset({"memories"}))
                    self.assertEqual(unmapped, frozenset())
                finally:
                    rconn.close()

                aconn = _open_ro(alt)
                try:
                    sv_alt = sync_server._read_main_schema_version(aconn)
                finally:
                    aconn.close()
                self.assertEqual(sv_old, sv_alt)

                if mode == "copyfile":
                    shutil.copyfile(alt, db)
                else:
                    src = sqlite3.connect(str(alt), timeout=10)
                    dst = sqlite3.connect(str(db), timeout=10)
                    try:
                        src.backup(dst)
                    finally:
                        dst.close()
                        src.close()

                rconn = _open_ro(db)
                try:
                    sv_new = sync_server._read_main_schema_version(rconn)
                    new_id = _get_main_db_identity(rconn)
                    self.assertIsNotNone(new_id)
                    assert old_id is not None and new_id is not None
                    # Same inode confirms true in-place overwrite.
                    self.assertEqual(old_id[1], new_id[1])
                    if mode == "copyfile":
                        # Copyfile preserves alt's identical schema_version; stat fingerprint busts cache.
                        self.assertEqual(sv_new, sv_old)
                    else:
                        # SQLite backup() writes in place (and may bump schema_version); verify both bust.
                        self.assertIsNotNone(sv_new)
                    self.assertNotEqual(new_id, old_id)
                    scoped_after, unmapped_after = _resolve_query_tenant_tables(rconn)
                    self.assertEqual(scoped_after, frozenset())
                    self.assertEqual(unmapped_after, frozenset({"memories"}))
                finally:
                    rconn.close()

    def test_wal_mode_uncheckpointed_ddl_invalidates_and_dml_hits_cache(self) -> None:
        db = self.tmp_dir / "wal_ddl.db"
        wconn = sqlite3.connect(str(db), timeout=10)
        wconn.execute("PRAGMA journal_mode=WAL")
        wconn.execute(
            "CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT, tenant_id TEXT NOT NULL)"
        )
        wconn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL)")
        wconn.commit()

        orig_probe = sync_server._probe_query_tenant_tables
        calls = 0

        def counting_probe(conn: sqlite3.Connection):
            nonlocal calls
            calls += 1
            return orig_probe(conn)

        try:
            with mock.patch.object(
                sync_server, "_probe_query_tenant_tables", side_effect=counting_probe
            ):
                for _ in range(2):
                    rconn = _open_ro(db)
                    try:
                        scoped, unmapped = _resolve_query_tenant_tables(rconn)
                        self.assertEqual(scoped, frozenset({"memories", "sessions"}))
                        self.assertEqual(unmapped, frozenset())
                    finally:
                        rconn.close()
                self.assertEqual(calls, 1)

                # Keep wconn open so SQLite does not auto-checkpoint WAL on close.
                wconn.execute(
                    "INSERT INTO memories (id, content, tenant_id) VALUES ('m1', 'hi', 't1')"
                )
                wconn.commit()

                rconn = _open_ro(db)
                try:
                    scoped, unmapped = _resolve_query_tenant_tables(rconn)
                    self.assertEqual(scoped, frozenset({"memories", "sessions"}))
                    self.assertEqual(unmapped, frozenset())
                finally:
                    rconn.close()
                self.assertEqual(calls, 1)

                # Uncheckpointed DDL in WAL mode: drop sessions and downgrade memories.
                wconn.execute("DROP TABLE sessions")
                wconn.execute("DROP TABLE memories")
                wconn.execute("CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT)")
                wconn.commit()

                rconn = _open_ro(db)
                try:
                    scoped_after, unmapped_after = _resolve_query_tenant_tables(rconn)
                    self.assertEqual(scoped_after, frozenset())
                    self.assertEqual(unmapped_after, frozenset({"memories"}))
                finally:
                    rconn.close()
                self.assertEqual(calls, 2)
        finally:
            wconn.close()

    def test_expected_identity_mismatch_bypasses_cache_and_prevents_poisoning(self) -> None:
        db = self.tmp_dir / "toctou.db"
        replacement = self.tmp_dir / "toctou_new.db"
        _init_db(db, with_tenant_id=True)
        _init_db(replacement, with_tenant_id=False)

        old_id = sync_server._stat_db_identity(str(db))
        self.assertIsNotNone(old_id)
        stale_conn = _open_ro(db)
        try:
            os.replace(replacement, db)

            # Mismatch between pre-connect old_id and post-replace path identity must not insert.
            scoped, unmapped = _resolve_query_tenant_tables(
                stale_conn, expected_identity=old_id
            )
            self.assertEqual(scoped, frozenset({"memories"}))
            self.assertEqual(unmapped, frozenset())
            self.assertEqual(len(_QUERY_SCHEMA_CACHE), 0)

            # Populate cache with the true new DB schema; stale_conn with old_id must bypass lookup.
            new_id = sync_server._stat_db_identity(str(db))
            self.assertIsNotNone(new_id)
            fresh_conn = _open_ro(db)
            try:
                new_scoped, new_unmapped = _resolve_query_tenant_tables(
                    fresh_conn, expected_identity=new_id
                )
                self.assertEqual(new_scoped, frozenset())
                self.assertEqual(new_unmapped, frozenset({"memories"}))
            finally:
                fresh_conn.close()
            self.assertEqual(len(_QUERY_SCHEMA_CACHE), 1)

            scoped_again, unmapped_again = _resolve_query_tenant_tables(
                stale_conn, expected_identity=old_id
            )
            self.assertEqual(scoped_again, frozenset({"memories"}))
            self.assertEqual(unmapped_again, frozenset())
        finally:
            stale_conn.close()

    def test_http_handle_query_toctou_replace_does_not_poison_new_inode(self) -> None:
        db = self.tmp_dir / "http_toctou.db"
        replacement = self.tmp_dir / "http_toctou_new.db"
        _init_db(db, with_tenant_id=True)
        _init_db(replacement, with_tenant_id=False)

        token = "w7c-toctou-token"
        orig_token = os.environ.get("MEMORY_SYNC_TOKEN")
        orig_unauth = os.environ.get("MEMORY_SYNC_ALLOW_UNAUTHENTICATED_LOOPBACK")
        os.environ["MEMORY_SYNC_TOKEN"] = token
        os.environ["MEMORY_SYNC_ALLOW_UNAUTHENTICATED_LOOPBACK"] = "0"

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()

        server = SyncServer(
            db_path=str(db),
            agent_id="agent-a",
            host="127.0.0.1",
            port=port,
            tenant_id="tenant-a",
        )
        server.start()
        try:
            _wait_for_server("127.0.0.1", port)
            base_url = f"http://127.0.0.1:{port}"

            def post_query(sql: str) -> int:
                req = urllib.request.Request(
                    f"{base_url}/api/v1/query",
                    data=json.dumps({"sql": sql}).encode("utf-8"),
                    method="POST",
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/json",
                        "X-Sync-Timestamp": str(int(__import__("time").time())),
                    },
                )
                try:
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return resp.status
                except urllib.error.HTTPError as err:
                    return err.code

            orig_connect = sync_server.sqlite3.connect
            replaced = False

            def racy_connect(*args, **kwargs):
                nonlocal replaced
                conn = orig_connect(*args, **kwargs)
                if not replaced and kwargs.get("uri") and "http_toctou.db" in str(args[0]):
                    replaced = True
                    os.replace(replacement, db)
                return conn

            with mock.patch.object(sync_server.sqlite3, "connect", side_effect=racy_connect):
                # First request opens old inode (has tenant_id), then path is replaced
                # with new inode (missing tenant_id) before _resolve_query_tenant_tables.
                self.assertEqual(post_query("SELECT id FROM memories"), 200)
                self.assertTrue(replaced)
                # Cache must NOT have poisoned the new inode with the old inode's schema.
                self.assertEqual(len(_QUERY_SCHEMA_CACHE), 0)

                # Subsequent request opens the new inode and must fail closed with 403.
                self.assertEqual(post_query("SELECT id FROM memories"), 403)
        finally:
            server.stop()
            if orig_token is None:
                os.environ.pop("MEMORY_SYNC_TOKEN", None)
            else:
                os.environ["MEMORY_SYNC_TOKEN"] = orig_token
            if orig_unauth is None:
                os.environ.pop("MEMORY_SYNC_ALLOW_UNAUTHENTICATED_LOOPBACK", None)
            else:
                os.environ["MEMORY_SYNC_ALLOW_UNAUTHENTICATED_LOOPBACK"] = orig_unauth

    def test_clear_during_inflight_probe_prevents_repopulation(self) -> None:
        db = self.tmp_dir / "gen_race.db"
        _init_db(db, with_tenant_id=True)
        orig_probe = sync_server._probe_query_tenant_tables

        def clearing_probe(conn: sqlite3.Connection):
            _clear_query_tenant_schema_cache()
            return orig_probe(conn)

        conn = _open_ro(db)
        try:
            with mock.patch.object(
                sync_server, "_probe_query_tenant_tables", side_effect=clearing_probe
            ):
                scoped, unmapped = _resolve_query_tenant_tables(conn)
                self.assertEqual(scoped, frozenset({"memories"}))
                self.assertEqual(unmapped, frozenset())
        finally:
            conn.close()

        self.assertEqual(len(_QUERY_SCHEMA_CACHE), 0)

    def test_missing_in_transaction_attr_fails_closed_bypass(self) -> None:
        db = self.tmp_dir / "proxy_no_tx.db"
        _init_db(db, with_tenant_id=True)

        class _NoTxProxy:
            def __init__(self, real: sqlite3.Connection) -> None:
                self._real = real

            def execute(self, sql: str, *args):
                return self._real.execute(sql, *args)

        real = _open_ro(db)
        try:
            scoped, unmapped = _resolve_query_tenant_tables(_NoTxProxy(real))  # type: ignore[arg-type]
            self.assertEqual(scoped, frozenset({"memories"}))
            self.assertEqual(unmapped, frozenset())
        finally:
            real.close()

        self.assertEqual(len(_QUERY_SCHEMA_CACHE), 0)

    def test_symlink_path_canonicalizes_to_single_cache_entry(self) -> None:
        real_db = self.tmp_dir / "real.db"
        link_db = self.tmp_dir / "link.db"
        _init_db(real_db, with_tenant_id=True)
        os.symlink(real_db, link_db)

        r1 = _open_ro(real_db)
        r2 = sqlite3.connect(f"file:{os.path.abspath(link_db)}?mode=ro", uri=True, timeout=10.0)
        try:
            id1 = _get_main_db_identity(r1)
            id2 = _get_main_db_identity(r2)
            self.assertIsNotNone(id1)
            self.assertEqual(id1, id2)
            assert id1 is not None
            self.assertEqual(id1[2], os.path.realpath(str(real_db)))
            _resolve_query_tenant_tables(r1)
            _resolve_query_tenant_tables(r2)
            self.assertEqual(len(_QUERY_SCHEMA_CACHE), 1)
        finally:
            r1.close()
            r2.close()

    def test_thread_safety_under_concurrent_access(self) -> None:
        db = self.tmp_dir / "concurrent.db"
        _init_db(db, with_tenant_id=True, extra_tables=("chunks", "facts"))
        errors: list[BaseException] = []

        def worker() -> None:
            try:
                for _ in range(25):
                    conn = _open_ro(db)
                    try:
                        scoped, unmapped = _resolve_query_tenant_tables(conn)
                        if scoped != frozenset({"chunks", "facts", "memories"}) or unmapped:
                            raise AssertionError(f"unexpected result: {scoped}, {unmapped}")
                    finally:
                        conn.close()
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
            self.assertFalse(t.is_alive())
        self.assertEqual(errors, [])
        self.assertLessEqual(len(_QUERY_SCHEMA_CACHE), _MAX_QUERY_SCHEMA_CACHE_ENTRIES)

    def test_temp_table_shadowing_does_not_poison_main_cache(self) -> None:
        db = self.tmp_dir / "shadow.db"
        _init_db(db, with_tenant_id=False)

        conn = _open_ro(db)
        try:
            # Create a temp table named memories WITH tenant_id; main.memories lacks it.
            conn.execute("CREATE TEMP TABLE memories (id TEXT, tenant_id TEXT)")
            scoped, unmapped = _resolve_query_tenant_tables(conn)
            self.assertEqual(scoped, frozenset())
            self.assertEqual(unmapped, frozenset({"memories"}))
        finally:
            conn.close()

    def test_pragma_error_fails_closed_without_caching(self) -> None:
        db = self.tmp_dir / "err.db"
        _init_db(db, with_tenant_id=True)

        class _ErrConn:
            in_transaction = False

            def __init__(self, real: sqlite3.Connection) -> None:
                self._real = real

            def execute(self, sql: str, *args):
                if "table_info" in sql:
                    raise sqlite3.OperationalError("simulated pragma failure")
                return self._real.execute(sql, *args)

        real = _open_ro(db)
        try:
            with self.assertRaises(sqlite3.OperationalError):
                _resolve_query_tenant_tables(_ErrConn(real))  # type: ignore[arg-type]
        finally:
            real.close()

        self.assertEqual(len(_QUERY_SCHEMA_CACHE), 0)

    def test_http_query_multi_tenant_isolation_and_fail_closed_across_cache_hits(self) -> None:
        db = self.tmp_dir / "server.db"
        conn = sqlite3.connect(str(db))
        conn.execute(
            "CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT, tenant_id TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE sessions (id TEXT PRIMARY KEY, label TEXT)"  # intentionally missing tenant_id
        )
        conn.execute(
            "INSERT INTO memories (id, content, tenant_id) VALUES ('a1', 'alpha', 'tenant-a')"
        )
        conn.execute(
            "INSERT INTO memories (id, content, tenant_id) VALUES ('b1', 'beta', 'tenant-b')"
        )
        conn.execute("INSERT INTO sessions (id, label) VALUES ('s1', 'secret')")
        conn.commit()
        conn.close()

        token = "w7c-test-token-123"
        orig_token = os.environ.get("MEMORY_SYNC_TOKEN")
        orig_unauth = os.environ.get("MEMORY_SYNC_ALLOW_UNAUTHENTICATED_LOOPBACK")
        os.environ["MEMORY_SYNC_TOKEN"] = token
        os.environ["MEMORY_SYNC_ALLOW_UNAUTHENTICATED_LOOPBACK"] = "0"

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()

        server = SyncServer(
            db_path=str(db),
            agent_id="agent-a",
            host="127.0.0.1",
            port=port,
            tenant_id="tenant-a",
        )
        server.start()
        try:
            _wait_for_server("127.0.0.1", port)
            base_url = f"http://127.0.0.1:{port}"

            def post_query(sql: str) -> tuple[int, dict]:
                req = urllib.request.Request(
                    f"{base_url}/api/v1/query",
                    data=json.dumps({"sql": sql}).encode("utf-8"),
                    method="POST",
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/json",
                        "X-Sync-Timestamp": str(int(__import__("time").time())),
                    },
                )
                try:
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as err:
                    return err.code, json.loads(err.read().decode("utf-8"))

            orig_probe = sync_server._probe_query_tenant_tables
            calls = 0

            def counting_probe(probe_conn: sqlite3.Connection):
                nonlocal calls
                calls += 1
                return orig_probe(probe_conn)

            with mock.patch.object(
                sync_server, "_probe_query_tenant_tables", side_effect=counting_probe
            ):
                # Repeated calls (miss then cache hits) isolate tenant-a and create fresh temp views.
                for _ in range(3):
                    status, data = post_query("SELECT id, content FROM memories")
                    self.assertEqual(status, 200)
                    self.assertEqual(data["results"], [{"id": "a1", "content": "alpha"}])

                # Table without tenant_id stays fail-closed (403).
                status, _ = post_query("SELECT id FROM sessions")
                self.assertEqual(status, 403)
                self.assertEqual(calls, 1)
                self.assertEqual(len(_QUERY_SCHEMA_CACHE), 1)

                # Adding tenant_id via ALTER TABLE immediately invalidates cache.
                wconn = sqlite3.connect(str(db))
                wconn.execute(
                    "ALTER TABLE sessions ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'tenant-b'"
                )
                wconn.execute("INSERT INTO sessions (id, label, tenant_id) VALUES ('s2', 'mine', 'tenant-a')")
                wconn.commit()
                wconn.close()

                status, data = post_query("SELECT id, label FROM sessions")
                self.assertEqual(status, 200)
                self.assertEqual(data["results"], [{"id": "s2", "label": "mine"}])
                self.assertEqual(calls, 2)
        finally:
            server.stop()
            if orig_token is None:
                os.environ.pop("MEMORY_SYNC_TOKEN", None)
            else:
                os.environ["MEMORY_SYNC_TOKEN"] = orig_token
            if orig_unauth is None:
                os.environ.pop("MEMORY_SYNC_ALLOW_UNAUTHENTICATED_LOOPBACK", None)
            else:
                os.environ["MEMORY_SYNC_ALLOW_UNAUTHENTICATED_LOOPBACK"] = orig_unauth


if __name__ == "__main__":
    unittest.main()
