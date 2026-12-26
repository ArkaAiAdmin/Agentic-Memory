"""Adversarial multi-threaded tenant-isolation regression tests (Wave 1A-1).

Reproduces and guards:
- BS-001: Thread-local include_global isolation + early-return pool cleanup
- BS-002: sqlite_temp_master detection for TEMP VIEW tenant_memories + vector tenant filters
- BS-003: MemoryClient.search(tenant_id=...) propagation & tenant isolation
- BS-004: Same-thread connection_pool tenant view reset on put()/get()
- BS-007: ui_state_inventory tenant isolation in helpers and search_memories
- SEC-013: KG DB/search/traversal helpers fail-closed tenant scoping & redirect ownership
- SEC-014: tenant_query JOIN memories rewrite & fail-closed install_tenant_context
"""

from __future__ import annotations

import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from agent_context import clear_agent, init_agent
from eval._fixtures import bootstrap_temp_db_clean
from infra.db import connection_pool, set_include_global
from infra.embedding_search import EmbeddingSearch, _get_memories_table
from infra.tenant_query import install_tenant_context, tenant_filtered_query
from knowledge_graph.kg_traversal import (
    find_cross_session_graph_walk,
    find_neighbors,
    find_shortest_path,
    traverse_graph,
)
from agentic_memory.client import MemoryClient
from knowledge_graph.kg_db import (
    _upsert_edge,
    get_active_edges_for_entity,
    invalidate_edge,
)
from knowledge_graph.kg_schema import ensure_kg_schema
from knowledge_graph.kg_search import (
    _assemble_1hop,
    _assemble_2hop,
    _match_query_entities,
    clear_graph_cache,
    graph_search,
    graph_stats,
)
from knowledge_graph.ui_state_inventory import (
    build_ui_state_inventory,
    compute_inventory_idf,
    lookup_ui_state,
)
import search.orchestrator as orchestrator
from search.orchestrator import search_memories


def _insert_memory(
    db_path: Path,
    note_id: str,
    content: str,
    *,
    tenant_id: str,
    category: str = "lessons",
    source_file: str | None = None,
) -> None:
    sf = source_file or (
        f"agents/{tenant_id}/{category}/{note_id.split('/')[-1]}"
        if tenant_id != "default"
        else f"{category}/{note_id.split('/')[-1]}"
    )
    now = time.time()
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "INSERT OR REPLACE INTO memories "
            "(id, source_file, content, category, tags, created_at, "
            "updated_at, observed_at, importance, metadata, tenant_id) "
            "VALUES (?, ?, ?, ?, '[]', ?, ?, ?, 3, '{}', ?)",
            (note_id, sf, content, category, now, now, now, tenant_id),
        )
        conn.execute(
            "INSERT OR REPLACE INTO memories_fts (rowid, id, content, tags) "
            "VALUES ((SELECT rowid FROM memories WHERE id = ?), ?, ?, '[]')",
            (note_id, note_id, content),
        )
        conn.commit()
    finally:
        conn.close()


class _FakeModel:
    dim = 4

    def encode(self, texts: list[str]) -> np.ndarray:
        out = []
        for t in texts:
            low = t.lower()
            if "alpha" in low:
                vec = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
            elif "beta" in low:
                vec = np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32)
            else:
                vec = np.array([0.7, 0.7, 0.0, 0.0], dtype=np.float32)
            norm = np.linalg.norm(vec)
            out.append(vec / (norm if norm > 0 else 1.0))
        return np.stack(out)


class _FakeIndex:
    def __init__(self, keys: list[int], distances: list[float]) -> None:
        self._keys = np.array(keys, dtype=np.int64)
        self._distances = np.array(distances, dtype=np.float32)
        self.search_calls: int = 0

    def search(self, query_vec: Any, k: int, threads: int = 1) -> Any:
        assert threads == 1, f"expected threads=1, got {threads!r}"
        self.search_calls += 1
        res = MagicMock()
        res.keys = self._keys[:k]
        res.distances = self._distances[:k]
        return res


@pytest.fixture
def isolated_db(tmp_path: Path):
    db_path = tmp_path / "tenant_p0.db"
    bootstrap_temp_db_clean(db_path)
    conn = sqlite3.connect(str(db_path))
    try:
        ensure_kg_schema(conn)
        conn.commit()
    finally:
        conn.close()
    clear_agent()
    clear_graph_cache()
    orchestrator._UISI_IDF_CACHE.clear()
    set_include_global(False)
    try:
        yield db_path
    finally:
        clear_agent()
        clear_graph_cache()
        orchestrator._UISI_IDF_CACHE.clear()
        set_include_global(False)
        connection_pool.close(str(db_path))


# ---------------------------------------------------------------------------
# BS-001: _include_global thread-locality & early-return leak / pool leak
# ---------------------------------------------------------------------------


@pytest.mark.tenant_isolation
class TestIncludeGlobalIsolationBS001:
    def test_include_global_is_thread_local(self):
        from infra import db as infra_db

        barrier = threading.Barrier(2)
        seen: dict[str, int] = {}

        def worker_true() -> None:
            infra_db.set_include_global(True)
            barrier.wait(timeout=5)
            conn = sqlite3.connect(":memory:")
            try:
                infra_db._setup_tenant_view(conn, "tenant-a")
                seen["true_thread"] = conn.execute("SELECT is_global()").fetchone()[0]
            finally:
                conn.close()
                infra_db.set_include_global(False)

        def worker_false() -> None:
            infra_db.set_include_global(False)
            barrier.wait(timeout=5)
            conn = sqlite3.connect(":memory:")
            try:
                infra_db._setup_tenant_view(conn, "tenant-b")
                seen["false_thread"] = conn.execute("SELECT is_global()").fetchone()[0]
            finally:
                conn.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(worker_true)
            f2 = pool.submit(worker_false)
            f1.result()
            f2.result()

        assert seen["true_thread"] == 1
        assert seen["false_thread"] == 0

    def test_cache_hit_and_empty_search_do_not_latch_include_global_or_leak_conn(
        self, isolated_db: Path
    ):
        _insert_memory(
            isolated_db, "lessons/pub-default", "sharedglobal token", tenant_id="default"
        )
        _insert_memory(
            isolated_db, "lessons/priv-a", "sharedglobal tenantA secret", tenant_id="tenant-a"
        )
        _insert_memory(
            isolated_db, "lessons/priv-b", "sharedglobal tenantB note", tenant_id="tenant-b"
        )

        # Warm cache with include_global=True, then hit cache again.
        r1 = search_memories(
            db_path=isolated_db,
            query="sharedglobal",
            limit=10,
            include_global=True,
            tenant_id="tenant-a",
            mode="fts",
            light=True,
        )
        assert r1["count"] >= 1
        r_hit = search_memories(
            db_path=isolated_db,
            query="sharedglobal",
            limit=10,
            include_global=True,
            tenant_id="tenant-a",
            mode="fts",
            light=True,
        )
        assert r_hit["count"] >= 1
        assert connection_pool.get_state()["active"] == 0

        # Early return: not terms (punctuation only)
        r_empty = search_memories(
            db_path=isolated_db,
            query="!!!",
            limit=10,
            include_global=True,
            tenant_id="tenant-a",
            mode="fts",
            light=True,
        )
        assert r_empty["count"] == 0
        assert connection_pool.get_state()["active"] == 0

        # Early return: skill_first lookup hit
        with patch.object(
            orchestrator,
            "_skill_first_lookup",
            return_value={"results": [], "count": 0, "output": "skill hit"},
        ):
            r_skill = search_memories(
                db_path=isolated_db,
                query="sharedglobal",
                limit=10,
                include_global=True,
                skill_first=True,
                tenant_id="tenant-a",
                mode="fts",
                light=True,
            )
        assert r_skill["output"] == "skill hit"
        assert connection_pool.get_state()["active"] == 0

        # Subsequent include_global=False for tenant-b must NOT see default or tenant-a
        r_b = search_memories(
            db_path=isolated_db,
            query="sharedglobal",
            limit=10,
            include_global=False,
            tenant_id="tenant-b",
            mode="fts",
            light=True,
        )
        ids_b = {item["id"] for item in r_b["results"]}
        assert "lessons/priv-b" in ids_b
        assert "lessons/priv-a" not in ids_b
        assert "lessons/pub-default" not in ids_b

        # Default tenant even with include_global=True must NOT see tenant-a or tenant-b
        r_def = search_memories(
            db_path=isolated_db,
            query="sharedglobal",
            limit=10,
            include_global=True,
            tenant_id="default",
            mode="fts",
            light=True,
        )
        ids_def = {item["id"] for item in r_def["results"]}
        assert "lessons/pub-default" in ids_def
        assert "lessons/priv-a" not in ids_def
        assert "lessons/priv-b" not in ids_def

    def test_concurrent_include_global_toggling_zero_leaks(self, isolated_db: Path):
        _insert_memory(
            isolated_db, "lessons/g-def", "concurrentbeacon default", tenant_id="default"
        )
        _insert_memory(
            isolated_db, "lessons/g-a", "concurrentbeacon alphaonly", tenant_id="tenant-a"
        )
        _insert_memory(
            isolated_db, "lessons/g-b", "concurrentbeacon betaonly", tenant_id="tenant-b"
        )

        def run_query(i: int) -> None:
            tid = ("tenant-a", "tenant-b", "default")[i % 3]
            inc = (i % 2) == 0
            res = search_memories(
                db_path=isolated_db,
                query="concurrentbeacon",
                limit=10,
                include_global=inc,
                tenant_id=tid,
                mode="fts",
                light=True,
            )
            ids = {item["id"] for item in res["results"]}
            if tid == "tenant-a":
                assert "lessons/g-b" not in ids, f"Leak for tid={tid} inc={inc}: {ids}"
                if not inc:
                    assert "lessons/g-def" not in ids
            elif tid == "tenant-b":
                assert "lessons/g-a" not in ids, f"Leak for tid={tid} inc={inc}: {ids}"
                if not inc:
                    assert "lessons/g-def" not in ids
            else:
                assert "lessons/g-a" not in ids, f"Default leak inc={inc}: {ids}"
                assert "lessons/g-b" not in ids, f"Default leak inc={inc}: {ids}"

        with ThreadPoolExecutor(max_workers=6) as pool:
            futs = [pool.submit(run_query, i) for i in range(30)]
            for f in futs:
                f.result()

        assert connection_pool.get_state()["active"] == 0


# ---------------------------------------------------------------------------
# BS-004: connection_pool same-thread sticky tenant view
# ---------------------------------------------------------------------------


@pytest.mark.tenant_isolation
class TestPoolTenantResetBS004:
    def test_same_thread_pool_reuse_resets_tenant_view(self, isolated_db: Path):
        _insert_memory(isolated_db, "lessons/t-a", "tenant A private", tenant_id="tenant-a")
        _insert_memory(isolated_db, "lessons/t-b", "tenant B private", tenant_id="tenant-b")
        _insert_memory(isolated_db, "lessons/t-def", "default note", tenant_id="default")

        conn1 = connection_pool.get(str(isolated_db), tenant_id="tenant-a")
        assert conn1.execute("SELECT tenant_id()").fetchone()[0] == "tenant-a"
        ids1 = {r[0] for r in conn1.execute("SELECT id FROM tenant_memories").fetchall()}
        assert ids1 == {"lessons/t-a"}
        connection_pool.put(conn1)

        # Same thread, tenant_id=None MUST reset to 'default', NEVER retain 'tenant-a'
        conn2 = connection_pool.get(str(isolated_db), tenant_id=None)
        try:
            assert conn2.execute("SELECT tenant_id()").fetchone()[0] == "default"
            ids2 = {r[0] for r in conn2.execute("SELECT id FROM tenant_memories").fetchall()}
            assert "lessons/t-a" not in ids2
            assert "lessons/t-b" not in ids2
            assert "lessons/t-def" in ids2
        finally:
            connection_pool.put(conn2)

        # Nested checkout restores outer tenant and resets to default when depth hits 0
        outer = connection_pool.get(str(isolated_db), tenant_id="tenant-a")
        inner = connection_pool.get(str(isolated_db), tenant_id="tenant-b")
        assert inner.execute("SELECT tenant_id()").fetchone()[0] == "tenant-b"
        connection_pool.put(inner)
        assert outer.execute("SELECT tenant_id()").fetchone()[0] == "tenant-a"
        connection_pool.put(outer)

        after = connection_pool.get(str(isolated_db))
        try:
            assert after.execute("SELECT tenant_id()").fetchone()[0] == "default"
        finally:
            connection_pool.put(after)


# ---------------------------------------------------------------------------
# BS-002: sqlite_temp_master & EmbeddingSearch tenant isolation
# ---------------------------------------------------------------------------


@pytest.mark.tenant_isolation
class TestVectorSearchIsolationBS002:
    def test_get_memories_table_detects_temp_view(self, isolated_db: Path):
        conn = connection_pool.get(str(isolated_db), tenant_id="tenant-a")
        try:
            assert _get_memories_table(conn) == "tenant_memories"
        finally:
            connection_pool.put(conn)

    def test_embedding_search_paths_never_leak_across_tenants(self, isolated_db: Path):
        _insert_memory(isolated_db, "lessons/va", "alpha secret payload", tenant_id="tenant-a")
        _insert_memory(isolated_db, "lessons/vb", "beta secret payload", tenant_id="tenant-b")
        _insert_memory(isolated_db, "lessons/vd", "default shared payload", tenant_id="default")

        conn = sqlite3.connect(str(isolated_db))
        try:
            conn.execute(
                "INSERT OR REPLACE INTO memory_vec_keys (key, memory_id) VALUES (1, 'lessons/va')"
            )
            conn.execute(
                "INSERT OR REPLACE INTO memory_vec_keys (key, memory_id) VALUES (2, 'lessons/vb')"
            )
            conn.execute(
                "INSERT OR REPLACE INTO memory_vec_keys (key, memory_id) VALUES (3, 'lessons/vd')"
            )
            for mid, vec in (
                ("lessons/va", np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)),
                ("lessons/vb", np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32)),
                ("lessons/vd", np.array([0.7, 0.7, 0.0, 0.0], dtype=np.float32)),
            ):
                conn.execute(
                    "INSERT OR REPLACE INTO memory_embeddings "
                    "(memory_id, content_hash, embedding, model_revision, dim, updated_at) "
                    "VALUES (?, 'h', ?, 'fake', 4, ?)",
                    (mid, vec.tobytes(), time.time()),
                )
            conn.commit()
        finally:
            conn.close()

        es = EmbeddingSearch()
        es.model = _FakeModel()
        es.np = np
        es._model_loaded = True
        es._model_revision = "fake"
        fake_idx = _FakeIndex([1, 2, 3], [0.0, 0.01, 0.02])
        fake_meta = {"n_vectors": 3, "dim": 4}

        with patch.object(es, "_load_vec_index", return_value=(fake_idx, fake_meta)):
            # tenant-b indexed search must not see tenant-a or default
            res_b = es.search("alpha", isolated_db, limit=10, tenant_id="tenant-b")
            assert isinstance(res_b, list)
            ids_b = {r["id"] for r in res_b}
            assert "lessons/va" not in ids_b
            assert "lessons/vd" not in ids_b

            # tenant_id=None must fail closed to 'default' (never leak tenant-a or tenant-b)
            res_none = es.search("alpha", isolated_db, limit=10, tenant_id=None)
            assert isinstance(res_none, list)
            ids_none = {r["id"] for r in res_none}
            assert "lessons/va" not in ids_none
            assert "lessons/vb" not in ids_none

            # search_by_vector with tenant_id=None must fail closed
            qvec = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
            sbv_none = es.search_by_vector(qvec, isolated_db, limit=10)
            assert isinstance(sbv_none, list)
            assert "lessons/va" not in {r["id"] for r in sbv_none}
            assert "lessons/vb" not in {r["id"] for r in sbv_none}

            # search_by_vector with explicit tenant_id='tenant-b'
            sbv_b = es.search_by_vector(qvec, isolated_db, limit=10, tenant_id="tenant-b")
            assert isinstance(sbv_b, list)
            assert "lessons/va" not in {r["id"] for r in sbv_b}
            assert "lessons/vd" not in {r["id"] for r in sbv_b}

            assert fake_idx.search_calls == 4, (
                f"expected indexed _FakeIndex.search to run 4 times (no silent fallback), "
                f"got {fake_idx.search_calls}"
            )

        # Full scan with tenant_id=None must fail closed to 'default'
        pconn = connection_pool.get(str(isolated_db), tenant_id="default")
        try:
            fs_none = es._search_full_scan(pconn, "alpha", limit=10, tenant_id=None)
            assert isinstance(fs_none, list)
            assert "lessons/va" not in {r["id"] for r in fs_none}
            assert "lessons/vb" not in {r["id"] for r in fs_none}
            fsm_none = es._search_full_scan_memories(
                pconn, np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32), limit=10
            )
            assert "lessons/va" not in {r["id"] for r in fsm_none}
            assert "lessons/vb" not in {r["id"] for r in fsm_none}
        finally:
            connection_pool.put(pconn)


# ---------------------------------------------------------------------------
# BS-003: MemoryClient.search(tenant_id=...)
# ---------------------------------------------------------------------------


@pytest.mark.tenant_isolation
class TestMemoryClientSearchTenantBS003:
    def test_memory_client_search_scopes_by_tenant_id(self, isolated_db: Path):
        _insert_memory(
            isolated_db, "lessons/ca", "clientprobe secret tenantA", tenant_id="tenant-a"
        )
        _insert_memory(
            isolated_db, "lessons/cb", "clientprobe secret tenantB", tenant_id="tenant-b"
        )
        _insert_memory(
            isolated_db, "lessons/cd", "clientprobe shared default", tenant_id="default"
        )

        mc = MemoryClient(db_path=isolated_db)
        res_b = mc.search(
            "clientprobe",
            limit=10,
            mode="fts",
            light=True,
            include_global=False,
            tenant_id="tenant-b",
        )
        ids_b = {r.id for r in res_b}
        assert ids_b == {"lessons/cb"}

        res_b_global = mc.search(
            "clientprobe",
            limit=10,
            mode="fts",
            light=True,
            include_global=True,
            tenant_id="tenant-b",
        )
        ids_bg = {r.id for r in res_b_global}
        assert "lessons/cb" in ids_bg
        assert "lessons/cd" in ids_bg
        assert "lessons/ca" not in ids_bg

        # Default via agent context when tenant_id omitted
        init_agent("tenant-a", tenant_id="tenant-a")
        try:
            res_ctx = mc.search(
                "clientprobe",
                limit=10,
                mode="fts",
                light=True,
                include_global=False,
            )
            assert {r.id for r in res_ctx} == {"lessons/ca"}
        finally:
            clear_agent()


# ---------------------------------------------------------------------------
# BS-007: ui_state_inventory tenant isolation
# ---------------------------------------------------------------------------


@pytest.mark.tenant_isolation
class TestUIStateInventoryIsolationBS007:
    def test_ui_state_inventory_helpers_and_idf_cache_are_tenant_scoped(
        self, isolated_db: Path
    ):
        _insert_memory(
            isolated_db,
            "sessions/ui-a",
            "[trajA] Step 1 Dropdown / Menu / Values: AlphaSecretOption, Export",
            tenant_id="tenant-a",
            category="sessions",
        )
        _insert_memory(
            isolated_db,
            "sessions/ui-b",
            "[trajB] Step 1 Dropdown / Menu / Values: BetaPublicOption, Import",
            tenant_id="tenant-b",
            category="sessions",
        )

        conn = sqlite3.connect(str(isolated_db))
        try:
            n_a = build_ui_state_inventory(conn, tenant_id="tenant-a")
            n_b = build_ui_state_inventory(conn, tenant_id="tenant-b")
            assert n_a == 1
            assert n_b == 1

            # Building tenant-b must NOT have wiped tenant-a's rows
            hits_a = lookup_ui_state(conn, ["alphasecretoption"], tenant_id="tenant-a")
            assert len(hits_a) == 1
            assert hits_a[0]["traj_id"] == "trajA"

            # tenant-b must NEVER see tenant-a's UI state
            hits_b = lookup_ui_state(conn, ["alphasecretoption"], tenant_id="tenant-b")
            assert hits_b == []

            # tenant_id=None must fail closed to 'default' (empty here)
            hits_none = lookup_ui_state(conn, ["alphasecretoption"], tenant_id=None)
            assert hits_none == []

            idf_a = compute_inventory_idf(conn, tenant_id="tenant-a")
            idf_b = compute_inventory_idf(conn, tenant_id="tenant-b")
            assert "alphasecretoption" in idf_a
            assert "alphasecretoption" not in idf_b

            # orchestrator _get_uisi_idf cache key must include tenant_id
            cached_a = orchestrator._get_uisi_idf(conn, isolated_db, tenant_id="tenant-a")
            cached_b = orchestrator._get_uisi_idf(conn, isolated_db, tenant_id="tenant-b")
            assert "alphasecretoption" in cached_a
            assert "alphasecretoption" not in cached_b
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# SEC-013: KG DB / Search / Traversal fail-closed tenant isolation
# ---------------------------------------------------------------------------


@pytest.mark.tenant_isolation
class TestKGHelpersIsolationSEC013:
    def test_kg_db_search_and_traversal_fail_closed(self, isolated_db: Path):
        conn = sqlite3.connect(str(isolated_db))
        try:
            conn.execute(
                "INSERT INTO kg_entities (name, entity_type, mentions, tenant_id) "
                "VALUES ('secret_alpha', 'concept', 2, 'tenant-a')"
            )
            e_a1 = conn.execute(
                "SELECT id FROM kg_entities WHERE name='secret_alpha' AND tenant_id='tenant-a'"
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO kg_entities (name, entity_type, mentions, tenant_id) "
                "VALUES ('target_alpha', 'concept', 2, 'tenant-a')"
            )
            e_a2 = conn.execute(
                "SELECT id FROM kg_entities WHERE name='target_alpha' AND tenant_id='tenant-a'"
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO kg_edges (source_id, target_id, relation, weight, tenant_id) "
                "VALUES (?, ?, 'uses', 1.0, 'tenant-a')",
                (e_a1, e_a2),
            )
            edge_a = conn.execute(
                "SELECT id FROM kg_edges WHERE tenant_id='tenant-a'"
            ).fetchone()[0]

            # Tenant B tries to invalidate Tenant A's edge -> denied
            assert invalidate_edge(conn, edge_a, tenant_id="tenant-b") is False
            # Default (omitted tenant_id) cannot invalidate Tenant A's edge -> denied
            assert invalidate_edge(conn, edge_a) is False
            # Tenant B / omitted cannot read Tenant A's active edges
            assert get_active_edges_for_entity(conn, e_a1, tenant_id="tenant-b") == []
            assert get_active_edges_for_entity(conn, e_a1) == []

            # Cross-tenant redirect check in _upsert_edge
            conn.execute(
                "INSERT INTO kg_entities (name, entity_type, mentions, tenant_id) "
                "VALUES ('node_b', 'concept', 1, 'tenant-b')"
            )
            e_b = conn.execute(
                "SELECT id FROM kg_entities WHERE name='node_b' AND tenant_id='tenant-b'"
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO kg_entity_redirect (loser_id, winner_id) VALUES (?, ?)",
                (e_b, e_a2),
            )
            with pytest.raises(ValueError, match="Cross-tenant"):
                _upsert_edge(conn, e_b, e_b, "links", time.time(), tenant_id="tenant-b")

            # kg_search helpers fail closed when tenant_id is None
            assert _match_query_entities(conn, "secret_alpha", limit=5, tenant_id=None) == []
            edges_1, _eps, _h1, _nm = _assemble_1hop(
                conn, [(e_a1, "secret_alpha", "concept", 2)], [e_a1], 5, None, tenant_id=None
            )
            assert edges_1 == []
            assert _assemble_2hop(conn, {e_a1}, {e_a1: {"id": e_a1}}, 5, None, tenant_id=None) == []
            assert graph_stats(conn, tenant_id=None)["entities"] == 0
            assert graph_search(conn, "secret_alpha", tenant_id="tenant-b")["entities"] == []

            # kg_traversal helpers fail closed when tenant_id is None
            assert find_shortest_path(conn, "secret_alpha", "target_alpha") is None
            assert find_neighbors(conn, "secret_alpha") == []
            assert traverse_graph(conn, "secret_alpha", ["uses"]) == []
            assert find_cross_session_graph_walk(conn, ["secret_alpha"]) == []
            assert (
                find_cross_session_graph_walk(conn, ["secret_alpha"], tenant_id="tenant-b")
                == []
            )
            hits_a = find_cross_session_graph_walk(
                conn, ["secret_alpha"], tenant_id="tenant-a"
            )
            assert len(hits_a) == 1
            assert hits_a[0]["entity"]["name"] == "target_alpha"
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# SEC-014: tenant_query JOIN memories rewrite & fail-closed install
# ---------------------------------------------------------------------------


@pytest.mark.tenant_isolation
class TestTenantQuerySEC014:
    def test_rewrites_from_and_join_memories_but_not_memories_fts(self):
        sql = (
            "SELECT m.id FROM memories_fts fts "
            "JOIN memories m ON m.rowid = fts.rowid "
            "LEFT JOIN memories p ON p.id = m.supersedes"
        )
        rewritten, _ = tenant_filtered_query(None, sql, ())
        assert "FROM memories_fts" in rewritten
        assert "JOIN tenant_memories m" in rewritten
        assert "LEFT JOIN tenant_memories p" in rewritten
        assert "JOIN memories " not in rewritten

    def test_install_tenant_context_raises_when_closed_mode(self, monkeypatch):
        monkeypatch.setenv("MEMORY_AUTH_MODE", "closed")
        bad_conn = MagicMock()
        bad_conn.create_function.side_effect = RuntimeError("udf disabled")
        with pytest.raises(RuntimeError, match="udf disabled"):
            install_tenant_context(bad_conn, tenant_id="tenant-a")
