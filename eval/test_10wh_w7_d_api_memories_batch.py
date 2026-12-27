"""Wave-7 Lane W7-D tests for infra/api_memories.py.

Covers:
1. Bounded thread-safe tenant schema probe cache in ``_handle_query``:
   - cache hit returns immutable ``frozenset[str]`` without re-probing
   - invalidation on DDL (``PRAGMA schema_version`` change)
   - invalidation on unlink + recreate (``st_ino`` change)
   - bypass on empty / None / ``:memory:`` / ``mode=memory`` / un-stat-able DBs
   - bypass when ``conn`` is in-memory even if a file path hint is passed
   - no cache read or poison when ``conn.in_transaction`` is True (rolled-back DDL)
   - bounded LRU eviction at ``maxsize=128``
   - thread-safe concurrent access
   - end-to-end ``_handle_query`` fail-closed tenant isolation across hits and DDL
2. N+1 elimination in ``_handle_archive_stale``:
   - exact column/metadata parity in ``memory_archive``
   - ``cleanup_memory_relations`` removes dependent rows (backlinks/KG)
   - multi-tenant isolation & freshness/fitness filtering
   - 0 stale rows edge case
   - >500 stale rows (550 rows)
   - verifies zero per-row ``SELECT * FROM memories WHERE id=?`` queries
   - transaction rollback on mid-archive error
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

INSTALL_DIR = Path(__file__).resolve().parent.parent
if str(INSTALL_DIR) not in sys.path:
    sys.path.insert(0, str(INSTALL_DIR))

from eval._fixtures import bootstrap_temp_db_clean
from infra import api_memories
from infra.db import open_db
from infra.memory_common import connection_pool


def _clear_cache() -> None:
    with api_memories._TENANT_SCHEMA_CACHE_LOCK:
        api_memories._TENANT_SCHEMA_CACHE.clear()


class _FakeHandler(api_memories.MemoriesMixin):
    """Minimal mixin host to invoke ``_handle_query`` and ``_handle_archive_stale``."""

    def __init__(
        self,
        db_path: Path,
        *,
        body: dict | None = None,
        tenant_id: str = "tenant-a",
        principal_id: str | None = "p-reader",
        is_admin: bool = False,
        authorized: bool = True,
    ) -> None:
        self.server = SimpleNamespace(
            db_path=db_path,
            _write_epoch=0,
            bump_write_epoch=self._bump,
        )
        self._body = body or {}
        self._tenant_id = tenant_id
        self._principal_id = principal_id
        self._is_admin_flag = is_admin
        self._authorized = authorized
        self.responses: list[tuple[int, dict]] = []
        self.write_epochs = 0

    def _bump(self) -> None:
        self.write_epochs += 1
        self.server._write_epoch += 1

    def _read_json_body(self) -> dict:
        return dict(self._body)

    def _resolve_tenant_id(self) -> str:
        return self._tenant_id

    def _is_global_rbac_admin(self, conn, principal_id) -> bool:
        return self._is_admin_flag

    def _authorize(self, principal_id, action, resource, db_path, tenant_id=None) -> bool:
        return self._authorized

    def _write_json(self, payload: dict, status: int = 200) -> None:
        self.responses.append((status, payload))

    def _error(self, message: str, status: int = 400) -> None:
        self.responses.append((status, {"error": message}))


class TestTenantSchemaProbeCache(unittest.TestCase):
    def setUp(self) -> None:
        _clear_cache()
        connection_pool.clear()
        self.tmp_dir = tempfile.TemporaryDirectory(prefix="w7d_cache_")
        self.addCleanup(self.tmp_dir.cleanup)
        self.addCleanup(connection_pool.clear)
        self.addCleanup(_clear_cache)

    def _make_db(self, name: str = "test.db", *, with_memories: bool = True) -> Path:
        p = Path(self.tmp_dir.name) / name
        conn = sqlite3.connect(str(p))
        if with_memories:
            conn.execute(
                "CREATE TABLE memories (id TEXT PRIMARY KEY, tenant_id TEXT, content TEXT)"
            )
            conn.execute(
                "CREATE TABLE facts (id TEXT PRIMARY KEY, body TEXT)"  # no tenant_id
            )
        else:
            conn.execute("CREATE TABLE facts (id TEXT PRIMARY KEY, body TEXT)")
        conn.commit()
        conn.close()
        return p

    def test_cache_hit_and_immutable_frozenset(self) -> None:
        db_path = self._make_db()
        conn = sqlite3.connect(str(db_path))
        self.addCleanup(conn.close)

        with patch.object(
            api_memories,
            "_probe_tenant_scoped_tables",
            wraps=api_memories._probe_tenant_scoped_tables,
        ) as probe_spy:
            first = api_memories._get_tenant_scoped_tables(conn, str(db_path))
            second = api_memories._get_tenant_scoped_tables(conn, str(db_path))
            third = api_memories._get_tenant_scoped_tables(conn, str(db_path))

        self.assertIsInstance(first, frozenset)
        self.assertEqual(first, frozenset({"memories"}))
        self.assertIs(first, second)
        self.assertIs(first, third)
        self.assertEqual(probe_spy.call_count, 1)

    def test_invalidation_on_ddl_schema_version(self) -> None:
        db_path = self._make_db()
        conn = sqlite3.connect(str(db_path))
        self.addCleanup(conn.close)

        r1 = api_memories._get_tenant_scoped_tables(conn, str(db_path))
        self.assertEqual(r1, frozenset({"memories"}))

        # Add tenant_id column to an existing table in _TENANT_TABLES
        conn.execute("ALTER TABLE facts ADD COLUMN tenant_id TEXT")
        conn.commit()

        r2 = api_memories._get_tenant_scoped_tables(conn, str(db_path))
        self.assertEqual(r2, frozenset({"memories", "facts"}))

        # Add a new table from _TENANT_TABLES with tenant_id
        conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, tenant_id TEXT)")
        conn.commit()

        r3 = api_memories._get_tenant_scoped_tables(conn, str(db_path))
        self.assertEqual(r3, frozenset({"memories", "facts", "sessions"}))

        # Drop a table
        conn.execute("DROP TABLE facts")
        conn.commit()

        r4 = api_memories._get_tenant_scoped_tables(conn, str(db_path))
        self.assertEqual(r4, frozenset({"memories", "sessions"}))

    def test_invalidation_on_unlink_and_recreate(self) -> None:
        db_path = self._make_db("recreate.db", with_memories=True)
        c1 = sqlite3.connect(str(db_path))
        r1 = api_memories._get_tenant_scoped_tables(c1, str(db_path))
        self.assertEqual(r1, frozenset({"memories"}))
        c1.close()

        old_ino = os.stat(db_path).st_ino
        os.unlink(db_path)

        # Recreate DB at the exact same path with a different schema (sessions only)
        c2 = sqlite3.connect(str(db_path))
        self.addCleanup(c2.close)
        c2.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, tenant_id TEXT)")
        c2.commit()
        new_ino = os.stat(db_path).st_ino

        # Sanity: if OS happens to reuse inode immediately, create a temp decoy first
        if new_ino == old_ino:
            decoy = Path(self.tmp_dir.name) / "decoy.db"
            decoy.write_bytes(b"x")
            c2.close()
            os.unlink(db_path)
            c2 = sqlite3.connect(str(db_path))
            self.addCleanup(c2.close)
            c2.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, tenant_id TEXT)")
            c2.commit()
            new_ino = os.stat(db_path).st_ino
        self.assertNotEqual(old_ino, new_ino)

        r2 = api_memories._get_tenant_scoped_tables(c2, str(db_path))
        self.assertEqual(r2, frozenset({"sessions"}))

    def test_bypass_for_memory_empty_and_unstatable_dbs(self) -> None:
        mem_conn = sqlite3.connect(":memory:")
        self.addCleanup(mem_conn.close)
        mem_conn.execute("CREATE TABLE memories (id TEXT PRIMARY KEY, tenant_id TEXT)")
        mem_conn.commit()

        uri_conn = sqlite3.connect("file:w7d_mem_bypass?mode=memory&cache=shared", uri=True)
        self.addCleanup(uri_conn.close)
        uri_conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, tenant_id TEXT)")
        uri_conn.commit()

        with patch.object(
            api_memories,
            "_probe_tenant_scoped_tables",
            wraps=api_memories._probe_tenant_scoped_tables,
        ) as probe_spy:
            self.assertEqual(
                api_memories._get_tenant_scoped_tables(mem_conn, ":memory:"),
                frozenset({"memories"}),
            )
            self.assertEqual(
                api_memories._get_tenant_scoped_tables(mem_conn, ""),
                frozenset({"memories"}),
            )
            self.assertEqual(
                api_memories._get_tenant_scoped_tables(mem_conn, None),
                frozenset({"memories"}),
            )
            # Even when caller passes a file-like path hint, actual :memory: conn bypasses
            self.assertEqual(
                api_memories._get_tenant_scoped_tables(
                    mem_conn, str(Path(self.tmp_dir.name) / "nonexistent.db")
                ),
                frozenset({"memories"}),
            )
            self.assertEqual(
                api_memories._get_tenant_scoped_tables(
                    uri_conn, "file:w7d_mem_bypass?mode=memory&cache=shared"
                ),
                frozenset({"sessions"}),
            )
            self.assertEqual(
                api_memories._get_tenant_scoped_tables(mem_conn, ":memory:"),
                frozenset({"memories"}),
            )

        self.assertTrue(api_memories._is_memory_db_hint("file::memory:"))
        self.assertTrue(api_memories._is_memory_db_hint("file::memory:?cache=shared"))
        self.assertEqual(probe_spy.call_count, 6)
        with api_memories._TENANT_SCHEMA_CACHE_LOCK:
            self.assertEqual(len(api_memories._TENANT_SCHEMA_CACHE), 0)

        # Un-stat-able file path (deleted after opening) bypasses cache
        gone_path = self._make_db("gone.db", with_memories=True)
        gone_conn = sqlite3.connect(str(gone_path))
        self.addCleanup(gone_conn.close)
        os.unlink(gone_path)
        self.assertEqual(
            api_memories._get_tenant_scoped_tables(gone_conn, str(gone_path)),
            frozenset({"memories"}),
        )
        with api_memories._TENANT_SCHEMA_CACHE_LOCK:
            self.assertEqual(len(api_memories._TENANT_SCHEMA_CACHE), 0)

    def test_rolled_back_ddl_does_not_poison_cache(self) -> None:
        db_path = self._make_db("rollback.db", with_memories=True)
        conn = sqlite3.connect(str(db_path), isolation_level=None)
        self.addCleanup(conn.close)
        other_conn = sqlite3.connect(str(db_path))
        self.addCleanup(other_conn.close)

        # Prime cache with committed schema
        base = api_memories._get_tenant_scoped_tables(conn, str(db_path))
        self.assertEqual(base, frozenset({"memories"}))
        with api_memories._TENANT_SCHEMA_CACHE_LOCK:
            initial_size = len(api_memories._TENANT_SCHEMA_CACHE)

        # Start explicit transaction and run uncommitted DDL
        conn.execute("BEGIN")
        conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, tenant_id TEXT)")
        self.assertTrue(conn.in_transaction)

        # Inside txn: reflects uncommitted schema, does NOT populate cache
        in_txn_res = api_memories._get_tenant_scoped_tables(conn, str(db_path))
        self.assertEqual(in_txn_res, frozenset({"memories", "sessions"}))
        with api_memories._TENANT_SCHEMA_CACHE_LOCK:
            self.assertEqual(len(api_memories._TENANT_SCHEMA_CACHE), initial_size)

        # Roll back the DDL
        conn.execute("ROLLBACK")
        self.assertFalse(conn.in_transaction)

        # Both connections still see only committed schema
        self.assertEqual(
            api_memories._get_tenant_scoped_tables(conn, str(db_path)),
            frozenset({"memories"}),
        )
        self.assertEqual(
            api_memories._get_tenant_scoped_tables(other_conn, str(db_path)),
            frozenset({"memories"}),
        )
        with api_memories._TENANT_SCHEMA_CACHE_LOCK:
            for val in api_memories._TENANT_SCHEMA_CACHE.values():
                self.assertNotIn("sessions", val)

    def test_bounded_lru_eviction_maxsize_128(self) -> None:
        conns: list[sqlite3.Connection] = []
        paths: list[Path] = []
        for i in range(128):
            p = self._make_db(f"lru_{i}.db", with_memories=True)
            c = sqlite3.connect(str(p))
            conns.append(c)
            paths.append(p)
            self.addCleanup(c.close)
            api_memories._get_tenant_scoped_tables(c, str(p))

        # Touch paths[0] so move_to_end promotes it to most-recently-used
        api_memories._get_tenant_scoped_tables(conns[0], str(paths[0]))

        for i in range(128, 135):
            p = self._make_db(f"lru_{i}.db", with_memories=True)
            c = sqlite3.connect(str(p))
            conns.append(c)
            paths.append(p)
            self.addCleanup(c.close)
            api_memories._get_tenant_scoped_tables(c, str(p))

        with api_memories._TENANT_SCHEMA_CACHE_LOCK:
            self.assertEqual(
                len(api_memories._TENANT_SCHEMA_CACHE),
                api_memories._TENANT_SCHEMA_CACHE_MAXSIZE,
            )
            self.assertEqual(api_memories._TENANT_SCHEMA_CACHE_MAXSIZE, 128)
            cached_paths = {k[2] for k in api_memories._TENANT_SCHEMA_CACHE}

        # paths[0] stayed cached due to LRU refresh; oldest untouched (paths[1]) evicted
        resolved_0 = str(paths[0].resolve())
        resolved_1 = str(paths[1].resolve())
        resolved_134 = str(paths[134].resolve())
        self.assertIn(resolved_0, cached_paths)
        self.assertNotIn(resolved_1, cached_paths)
        self.assertIn(resolved_134, cached_paths)

    def test_thread_safe_concurrent_access(self) -> None:
        db_path = self._make_db("concurrent.db", with_memories=True)

        def worker(idx: int) -> frozenset[str]:
            c = sqlite3.connect(str(db_path))
            try:
                return api_memories._get_tenant_scoped_tables(c, str(db_path))
            finally:
                c.close()

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(worker, range(64)))

        for res in results:
            self.assertEqual(res, frozenset({"memories"}))

    def test_handle_query_fail_closed_tenant_isolation_and_ddl(self) -> None:
        db_path = Path(self.tmp_dir.name) / "e2e_query.db"
        bootstrap_temp_db_clean(db_path)

        with open_db(db_path, write=True) as conn:
            conn.execute(
                "INSERT INTO memories (id, tenant_id, category, content, created_at) "
                "VALUES ('m-a', 'tenant-a', 'lessons', 'secret-a', datetime('now'))"
            )
            conn.execute(
                "INSERT INTO memories (id, tenant_id, category, content, created_at) "
                "VALUES ('m-b', 'tenant-b', 'lessons', 'secret-b', datetime('now'))"
            )
            conn.commit()

        # Run twice for tenant-a (miss then hit)
        for _ in range(2):
            h = _FakeHandler(
                db_path,
                body={"sql": "SELECT id, content FROM memories ORDER BY id"},
                tenant_id="tenant-a",
            )
            h._handle_query()
            self.assertEqual(len(h.responses), 1)
            status, payload = h.responses[0]
            self.assertEqual(status, 200)
            self.assertEqual(payload["count"], 1)
            self.assertEqual(payload["results"][0]["id"], "m-a")

        # Run for tenant-b on the cached schema entry
        h_b = _FakeHandler(
            db_path,
            body={"sql": "SELECT id, content FROM memories ORDER BY id"},
            tenant_id="tenant-b",
        )
        h_b._handle_query()
        self.assertEqual(h_b.responses[0][0], 200)
        self.assertEqual(h_b.responses[0][1]["count"], 1)
        self.assertEqual(h_b.responses[0][1]["results"][0]["id"], "m-b")

        # Attempting to bypass temp view via main.memories must be denied (403)
        h_bypass = _FakeHandler(
            db_path,
            body={"sql": "SELECT id FROM main.memories"},
            tenant_id="tenant-a",
        )
        h_bypass._handle_query()
        self.assertEqual(h_bypass.responses[0][0], 403)

        # Create a brand new tenant table from _TENANT_TABLES and verify isolation immediately
        with open_db(db_path, write=True) as conn:
            conn.execute(
                "CREATE TABLE facts ("
                "id TEXT PRIMARY KEY, tenant_id TEXT, body TEXT)"
            )
            conn.execute(
                "INSERT INTO facts VALUES ('f-a', 'tenant-a', 'fa'), ('f-b', 'tenant-b', 'fb')"
            )
            conn.commit()

        h_new = _FakeHandler(
            db_path,
            body={"sql": "SELECT id FROM facts"},
            tenant_id="tenant-a",
        )
        h_new._handle_query()
        self.assertEqual(h_new.responses[0][0], 200)
        self.assertEqual([r["id"] for r in h_new.responses[0][1]["results"]], ["f-a"])


class TestArchiveStaleBatch(unittest.TestCase):
    def setUp(self) -> None:
        connection_pool.clear()
        self.tmp_dir = tempfile.TemporaryDirectory(prefix="w7d_archive_")
        self.addCleanup(self.tmp_dir.cleanup)
        self.addCleanup(connection_pool.clear)
        self.db_path = Path(self.tmp_dir.name) / "archive.db"
        bootstrap_temp_db_clean(self.db_path)

    def _insert_memory(
        self,
        conn: sqlite3.Connection,
        mid: str,
        *,
        tenant_id: str = "tenant-a",
        fitness: float = 0.1,
        days_old: int = 120,
        content: str | None = None,
        metadata: str | None = None,
    ) -> None:
        conn.execute(
            "INSERT INTO memories ("
            "id, tenant_id, category, content, fitness_score, created_at, metadata"
            ") VALUES (?, ?, 'lessons', ?, ?, datetime('now', ?), ?)",
            (
                mid,
                tenant_id,
                content if content is not None else f"content-{mid}",
                fitness,
                f"-{days_old} days",
                metadata if metadata is not None else json.dumps({"idx": mid}),
            ),
        )

    def test_archive_stale_zero_rows(self) -> None:
        with open_db(self.db_path, write=True) as conn:
            self._insert_memory(conn, "fresh-1", fitness=0.9, days_old=5)
            conn.commit()

        h = _FakeHandler(
            self.db_path,
            body={"min_fitness": 0.3, "min_age_days": 90},
            tenant_id="tenant-a",
        )
        h._handle_archive_stale()
        self.assertEqual(h.responses, [(200, {"archived": 0, "status": "ok"})])
        self.assertEqual(h.write_epochs, 1)

        with open_db(self.db_path) as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM memory_archive").fetchone()[0], 0
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0], 1
            )

    def test_archive_stale_parity_relations_and_tenant_isolation(self) -> None:
        with open_db(self.db_path, write=True) as conn:
            self._insert_memory(
                conn,
                "lessons/stale-a1",
                tenant_id="tenant-a",
                fitness=0.1,
                days_old=120,
                content="full-body-a1",
                metadata='{"k":"v1","nested":[1,2]}',
            )
            self._insert_memory(
                conn,
                "lessons/stale-a2",
                tenant_id="tenant-a",
                fitness=0.2,
                days_old=200,
                content="full-body-a2",
                metadata='{"k":"v2"}',
            )
            # Keep: high fitness
            self._insert_memory(
                conn, "lessons/keep-fit", tenant_id="tenant-a", fitness=0.8, days_old=150
            )
            # Keep: recent
            self._insert_memory(
                conn, "lessons/keep-new", tenant_id="tenant-a", fitness=0.05, days_old=10
            )
            # Keep: different tenant
            self._insert_memory(
                conn, "lessons/stale-b1", tenant_id="tenant-b", fitness=0.1, days_old=150
            )
            # Slug collision across tenants: tenant-a archives lessons/shared-slug
            # while tenant-b holds a live root note id='shared-slug' with a backlink
            self._insert_memory(
                conn, "lessons/shared-slug", tenant_id="tenant-a", fitness=0.1, days_old=150
            )
            self._insert_memory(
                conn, "shared-slug", tenant_id="tenant-b", fitness=0.9, days_old=10
            )
            # Dependent backlinks to verify cleanup_memory_relations runs with tenant_id
            conn.execute(
                "INSERT INTO backlinks (source_id, target_id, tenant_id) "
                "VALUES ('lessons/stale-a1', 'lessons/keep-fit', 'tenant-a')"
            )
            conn.execute(
                "INSERT INTO backlinks (source_id, target_id, tenant_id) "
                "VALUES ('lessons/stale-b1', 'lessons/keep-fit', 'tenant-b')"
            )
            conn.execute(
                "INSERT INTO backlinks (source_id, target_id, tenant_id) "
                "VALUES ('lessons/shared-slug', 'lessons/keep-fit', 'tenant-a')"
            )
            conn.execute(
                "INSERT INTO backlinks (source_id, target_id, tenant_id) "
                "VALUES ('shared-slug', 'lessons/keep-fit', 'tenant-b')"
            )
            conn.commit()
            expected_a1 = dict(
                zip(
                    [c[1] for c in conn.execute("PRAGMA table_info(memories)").fetchall()],
                    conn.execute(
                        "SELECT * FROM memories WHERE id = 'lessons/stale-a1'"
                    ).fetchone(),
                )
            )

        h = _FakeHandler(
            self.db_path,
            body={"min_fitness": 0.3, "min_age_days": 90},
            tenant_id="tenant-a",
        )
        h._handle_archive_stale()
        self.assertEqual(h.responses, [(200, {"archived": 3, "status": "ok"})])

        with open_db(self.db_path) as conn:
            col_names = [c[1] for c in conn.execute("PRAGMA table_info(memory_archive)").fetchall()]
            archived_ids = {
                r[0] for r in conn.execute("SELECT id FROM memory_archive").fetchall()
            }
            self.assertEqual(
                archived_ids,
                {"lessons/stale-a1", "lessons/stale-a2", "lessons/shared-slug"},
            )

            # Full column/metadata fidelity
            a1_row = dict(
                zip(
                    col_names,
                    conn.execute(
                        "SELECT * FROM memory_archive WHERE id = 'lessons/stale-a1'"
                    ).fetchone(),
                )
            )
            self.assertEqual(a1_row, expected_a1)

            # Remaining memories strictly match non-stale + tenant-b (incl. shared-slug)
            remaining_ids = {
                r[0] for r in conn.execute("SELECT id FROM memories").fetchall()
            }
            self.assertEqual(
                remaining_ids,
                {"lessons/keep-fit", "lessons/keep-new", "lessons/stale-b1", "shared-slug"},
            )

            # Dependent backlinks cleaned for tenant-a archived notes; tenant-b untouched
            remaining_bl = {
                r[0] for r in conn.execute("SELECT source_id FROM backlinks").fetchall()
            }
            self.assertEqual(remaining_bl, {"lessons/stale-b1", "shared-slug"})

    def test_archive_stale_over_500_rows_and_no_n_plus_one(self) -> None:
        total = 550
        with open_db(self.db_path, write=True) as conn:
            for i in range(total):
                self._insert_memory(conn, f"lessons/bulk-{i:04d}", fitness=0.1, days_old=120)
            self._insert_memory(conn, "lessons/keep-other", tenant_id="tenant-b", fitness=0.1, days_old=120)
            conn.commit()

        traced_selects: list[str] = []
        orig_open_db = open_db

        from contextlib import contextmanager

        @contextmanager
        def tracing_open_db(path, write=False, **kwargs):
            with orig_open_db(path, write=write, **kwargs) as conn:
                def _trace(sql: str) -> None:
                    s = " ".join(sql.split()).upper()
                    if s.startswith("SELECT ") and "FROM MEMORIES" in s:
                        traced_selects.append(s)

                conn.set_trace_callback(_trace)
                try:
                    yield conn
                finally:
                    conn.set_trace_callback(None)

        import save.cleanup as save_cleanup

        cleanup_tenants: list[str | None] = []
        real_cleanup = save_cleanup.cleanup_memory_relations

        def spy_cleanup(conn, mid, tenant_id=None):
            cleanup_tenants.append(tenant_id)
            return real_cleanup(conn, mid, tenant_id=tenant_id)

        h = _FakeHandler(
            self.db_path,
            body={"min_fitness": 0.3, "min_age_days": 90},
            tenant_id="tenant-a",
        )
        with (
            patch("infra.db.open_db", side_effect=tracing_open_db),
            patch("save.cleanup.cleanup_memory_relations", side_effect=spy_cleanup),
        ):
            h._handle_archive_stale()

        self.assertEqual(h.responses, [(200, {"archived": total, "status": "ok"})])
        # Strictly 1 SELECT from memories (zero N+1 per-row SELECT *)
        self.assertEqual(len(traced_selects), 1, f"Unexpected SELECTs: {traced_selects[:5]}")
        # Strictly 1 cleanup_memory_relations call per row, always scoped to tenant-a
        self.assertEqual(len(cleanup_tenants), total)
        self.assertTrue(all(t == "tenant-a" for t in cleanup_tenants))

        with open_db(self.db_path) as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM memory_archive").fetchone()[0], total
            )
            remaining = [r[0] for r in conn.execute("SELECT id FROM memories").fetchall()]
            self.assertEqual(remaining, ["lessons/keep-other"])

    def test_archive_stale_rolls_back_on_error(self) -> None:
        import save.cleanup as save_cleanup

        with open_db(self.db_path, write=True) as conn:
            self._insert_memory(conn, "lessons/rb-1", fitness=0.1, days_old=120)
            self._insert_memory(conn, "lessons/rb-2", fitness=0.1, days_old=120)
            conn.commit()

        real_cleanup = save_cleanup.cleanup_memory_relations
        call_count = 0
        raised_runtime = False
        row1_deleted_before_fail = False
        seen_tenants: list[str | None] = []

        def boom(conn, mid, tenant_id=None):
            nonlocal call_count, raised_runtime, row1_deleted_before_fail
            call_count += 1
            seen_tenants.append(tenant_id)
            if call_count == 1:
                return real_cleanup(conn, mid, tenant_id=tenant_id)
            row1_deleted_before_fail = (
                conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 1
            )
            raised_runtime = True
            raise RuntimeError("injected mid-archive failure")

        h = _FakeHandler(
            self.db_path,
            body={"min_fitness": 0.3, "min_age_days": 90},
            tenant_id="tenant-a",
        )
        with patch("save.cleanup.cleanup_memory_relations", side_effect=boom):
            h._handle_archive_stale()

        self.assertEqual(h.responses[0][0], 500)
        self.assertEqual(call_count, 2)
        self.assertTrue(raised_runtime)
        self.assertTrue(
            row1_deleted_before_fail,
            "Row 1 was not actually deleted from memories before row 2 raised",
        )
        self.assertEqual(seen_tenants, ["tenant-a", "tenant-a"])
        with open_db(self.db_path) as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0], 2
            )
            # memory_archive should contain 0 committed rows after rollback
            has_arch = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_archive'"
            ).fetchone()
            if has_arch:
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM memory_archive").fetchone()[0], 0
                )


if __name__ == "__main__":
    unittest.main()
