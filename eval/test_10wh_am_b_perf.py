"""Regression and parity tests for 10WH PR AM-B (KG traversal, Louvain, Brandes, graph_search, cron)."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "cron") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "cron"))

from background.background_queue import init_task_queue
from background.background_worker import (
    CRON_SCRIPT_MAP,
    _ALLOWED_SCRIPT_FLAGS,
    _DEFAULT_ALLOWED_SCRIPT_FLAGS,
    _FLAGS_WITH_VALUE,
)
from cron.cron_consolidate import _find_exact_dups
from cron.cron_promote_drafts import _has_kg_or_backlinks
from cron.cron_semantic_clusters import _cluster_embeddings
from cron.jobs import JOBS
from cron import scheduler
from infra.migration_runner import run_migrations
from knowledge_graph.graph_analytics import compute_betweenness, update_betweenness, update_graph_analytics
from knowledge_graph.graph_communities import connected_components, louvain_communities, write_community_ids
from knowledge_graph.kg_schema import ensure_kg_schema
from knowledge_graph.kg_search import _assemble_1hop, _assemble_2hop, _match_query_entities, clear_graph_cache
from knowledge_graph.kg_traversal import find_neighbors, find_shortest_path


def _make_kg_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    ensure_kg_schema(conn)
    return conn


def _add_entity(conn: sqlite3.Connection, name: str, etype: str = "concept", tenant: str = "default") -> int:
    cur = conn.execute(
        "INSERT INTO kg_entities (name, entity_type, mentions, created_at, updated_at, tenant_id) "
        "VALUES (?, ?, 1, '2025-01-01', '2025-01-01', ?)",
        (name, etype, tenant),
    )
    return int(cur.lastrowid)


def _add_edge(
    conn: sqlite3.Connection,
    src: int,
    tgt: int,
    rel: str = "uses",
    weight: float = 1.0,
    valid_at: str = "2025-01-01 00:00:00",
    invalid_at: str | None = None,
    tenant: str = "default",
) -> None:
    conn.execute(
        "INSERT INTO kg_edges (source_id, target_id, relation, weight, created_at, valid_at, invalid_at, tenant_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (src, tgt, rel, weight, valid_at, valid_at, invalid_at, tenant),
    )


def test_find_neighbors_includes_same_depth_cross_edges_and_filters_relations() -> None:
    conn = _make_kg_conn()
    s = _add_entity(conn, "start")
    a = _add_entity(conn, "a")
    b = _add_entity(conn, "b")
    c = _add_entity(conn, "c")
    _add_edge(conn, s, a, "uses")
    _add_edge(conn, s, b, "imports")
    _add_edge(conn, a, b, "depends_on")  # cross-edge between two depth-1 nodes
    _add_edge(conn, b, c, "uses")
    _add_edge(conn, a, s, "stale_back")  # back-edge to start (depth 0)
    conn.commit()

    res = find_neighbors(conn, "start", direction="both", max_depth=2)
    triples = {(r["source"]["name"], r["target"]["name"], r["relation"]) for r in res}
    assert ("start", "a", "uses") in triples
    assert ("start", "b", "imports") in triples
    assert ("a", "b", "depends_on") in triples
    assert ("b", "c", "uses") in triples
    # Inbound edge to start IS returned at depth=1 under direction="both",
    # and is NOT returned under direction="out".
    assert ("a", "start", "stale_back") in triples
    out_only = find_neighbors(conn, "start", direction="out", max_depth=2)
    out_triples = {(r["source"]["name"], r["target"]["name"], r["relation"]) for r in out_only}
    assert ("a", "start", "stale_back") not in out_triples
    assert ("a", "b", "depends_on") in out_triples

    filtered = find_neighbors(conn, "start", direction="both", relation_types=["USES"], max_depth=2)
    assert all(r["relation"].lower() == "uses" for r in filtered)
    assert {r["target"]["name"] for r in filtered} == {"a", "c"}
    conn.close()


def test_find_neighbors_chunks_over_400_entities() -> None:
    conn = _make_kg_conn()
    hub = _add_entity(conn, "hub")
    for i in range(450):
        leaf = _add_entity(conn, f"leaf_{i}")
        _add_edge(conn, hub, leaf, "links")
    conn.commit()

    res = find_neighbors(conn, "hub", direction="out", max_depth=1)
    assert len(res) == 450
    conn.close()


def test_find_shortest_path_depth_and_multi_hop() -> None:
    conn = _make_kg_conn()
    ids = [_add_entity(conn, f"n{i}") for i in range(6)]
    for i in range(5):
        _add_edge(conn, ids[i], ids[i + 1], f"r{i}")
    _add_edge(conn, ids[0], ids[5], "expired", invalid_at="2025-02-01 00:00:00")
    conn.commit()

    assert find_shortest_path(conn, "n0", "n5", max_depth=4) is None
    path = find_shortest_path(conn, "n0", "n5", max_depth=5)
    assert path is not None
    assert len(path) == 11
    assert [path[i]["name"] for i in range(0, len(path), 2)] == [f"n{i}" for i in range(6)]
    assert [path[i]["relation"] for i in range(1, len(path), 2)] == [f"r{i}" for i in range(5)]
    conn.close()


def test_betweenness_exact_and_deterministic_pivot_sampling() -> None:
    conn = _make_kg_conn()
    # Path graph n0 - n1 - n2 - n3 - n4
    ids = [_add_entity(conn, f"p{i}") for i in range(5)]
    for i in range(4):
        _add_edge(conn, ids[i], ids[i + 1])
    conn.commit()

    bw = compute_betweenness(conn, normalized=False, max_pivots=None)
    # Undirected Brandes accumulates twice per pair (s->t and t->s)
    assert bw[ids[0]] == pytest.approx(0.0)
    assert bw[ids[4]] == pytest.approx(0.0)
    assert bw[ids[1]] == pytest.approx(6.0)
    assert bw[ids[2]] == pytest.approx(8.0)
    assert bw[ids[3]] == pytest.approx(6.0)

    # Verify update_betweenness and update_graph_analytics batch-update cleanly
    assert update_graph_analytics(conn)["entities_updated"] == 5
    assert update_betweenness(conn)["entities_updated"] == 5
    conn.close()

    # Large graph (> 500 nodes): deterministic pivot sampling
    big = _make_kg_conn()
    big_ids = [_add_entity(big, f"g{i}") for i in range(520)]
    for i in range(519):
        _add_edge(big, big_ids[i], big_ids[i + 1])
    big.commit()
    s1 = compute_betweenness(big, max_pivots=25, pivot_threshold=500, seed=7)
    s2 = compute_betweenness(big, max_pivots=25, pivot_threshold=500, seed=7)
    assert s1 == s2
    assert len(s1) == 520
    assert s1[big_ids[260]] > s1[big_ids[0]]
    big.close()


def test_louvain_and_write_community_ids_batched() -> None:
    conn = _make_kg_conn()
    a, b, c = (_add_entity(conn, x) for x in ("a", "b", "c"))
    d, e, f = (_add_entity(conn, x) for x in ("d", "e", "f"))
    for u, v in ((a, b), (b, c), (c, a), (d, e), (e, f), (f, d)):
        _add_edge(conn, u, v)
    conn.commit()

    cc = connected_components(conn)
    assert len(set(cc.values())) == 2
    comm = louvain_communities(conn, resolution=1.0, seed_components=False)
    assert comm[a] == comm[b] == comm[c]
    assert comm[d] == comm[e] == comm[f]
    assert comm[a] != comm[d]

    updated = write_community_ids(conn, comm)
    assert updated == 6
    rows = dict(conn.execute("SELECT id, community_id FROM kg_entities").fetchall())
    assert rows == comm
    conn.close()


def test_graph_search_union_matches_temporal_and_current_edges() -> None:
    conn = _make_kg_conn()
    clear_graph_cache()
    a = _add_entity(conn, "alpha")
    b = _add_entity(conn, "beta")
    c = _add_entity(conn, "gamma")
    _add_edge(conn, a, b, "r1", weight=2.0, valid_at="2025-01-01 00:00:00", invalid_at="2025-06-01 00:00:00")
    _add_edge(conn, b, a, "r2", weight=3.0, valid_at="2025-01-01 00:00:00", invalid_at=None)
    _add_edge(conn, b, c, "r3", weight=1.5, valid_at="2025-01-01 00:00:00", invalid_at=None)
    conn.commit()

    ents = _match_query_entities(conn, "alpha", 10, tenant_id="default")
    eids = [e[0] for e in ents]

    # Current edges: only r2 (r1 invalidated)
    el_cur, ep_cur, h1_cur, _ = _assemble_1hop(conn, ents, eids, 10, as_of=None, tenant_id="default")
    assert {e["relation"] for e in el_cur} == {"r2"}
    emap = {e[0]: {"id": e[0], "name": e[1], "entity_type": e[2], "mentions": e[3]} for e in ents}
    for ep in ep_cur:
        emap.setdefault(ep[0], {"id": ep[0], "name": ep[1], "entity_type": ep[2], "mentions": ep[3]})
    el2 = _assemble_2hop(conn, h1_cur, emap, 10, as_of=None, tenant_id="default")
    assert "r3" in {e["relation"] for e in el2}

    # Historical as_of: both r1 and r2 valid at 2025-03-01
    el_hist, _, _, _ = _assemble_1hop(conn, ents, eids, 10, as_of="2025-03-01 00:00:00", tenant_id="default")
    assert {e["relation"] for e in el_hist} == {"r1", "r2"}
    conn.close()


def test_find_exact_dups_preserves_order_and_groups() -> None:
    rows = [
        ("a", "# T1\n\nSame body", "[]", "lessons", 1, "2025-01-01"),
        ("b", "# T2\n\nOther body", "[]", "lessons", 1, "2025-01-02"),
        ("c", "# T3\n\nSame body", "[]", "lessons", 1, "2025-01-03"),
        ("d", "# T4\n\nSame body", "[]", "lessons", 1, "2025-01-04"),
        ("e", "# T5\n\nOther body", "[]", "lessons", 1, "2025-01-05"),
    ]
    assert _find_exact_dups(rows) == [("a", ["c", "d"]), ("b", ["e"])]


def test_scheduler_in_process_enqueue_and_opt_out(tmp_path: Path) -> None:
    db_path = tmp_path / "memory.db"
    conn = sqlite3.connect(str(db_path))
    run_migrations(conn)
    init_task_queue(conn)
    conn.commit()
    conn.close()

    job = {
        "script": "cron/enqueue_task.py",
        "args": ["--task-type", "cron_health_check", "--payload", '{"k": 1}', "--max-queue-size", "0"],
        "timeout": 30,
    }
    with patch.dict(os.environ, {"MEMORY_DB_PATH": str(db_path), "MEMORY_CRON_IN_PROCESS_ENQUEUE": "1"}):
        with patch("subprocess.run", side_effect=AssertionError("should not spawn subprocess")):
            res = scheduler._run_job("health_check", job, dry_run=False)
    assert res["status"] == "completed"
    assert "enqueued task_id=" in res["output"]

    conn = sqlite3.connect(str(db_path))
    row = conn.execute("SELECT task_type, status, payload FROM task_queue").fetchone()
    conn.close()
    assert row is not None
    assert row[0] == "cron_health_check"
    assert row[1] == "pending"
    assert json.loads(row[2]) == {"k": 1}

    # Verify opt-out env flag falls back to subprocess
    with patch.dict(os.environ, {"MEMORY_DB_PATH": str(db_path), "MEMORY_CRON_IN_PROCESS_ENQUEUE": "0"}):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value.returncode = 0
            mock_run.return_value.stdout = "ok"
            mock_run.return_value.stderr = ""
            res2 = scheduler._run_job("health_check", job, dry_run=False)
    assert res2["status"] == "completed"
    assert mock_run.called


def test_semantic_clusters_numpy_chunked_no_sklearn() -> None:
    base1 = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
    base2 = np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32)
    vecs = [
        base1,
        base1 + np.array([0.05, 0.0, 0.0, 0.0], dtype=np.float32),
        base2,
        base2 + np.array([0.0, 0.05, 0.0, 0.0], dtype=np.float32),
        np.array([0.0, 0.0, 1.0, 0.0], dtype=np.float32),  # noise
        np.zeros(4, dtype=np.float32),  # zero-norm noise
    ]
    mids = [f"m{i}" for i in range(len(vecs))]
    blobs = [v.tobytes() for v in vecs]

    res = _cluster_embeddings(mids, blobs, eps=0.3, min_samples=2)
    assert res["m0"] == res["m1"]
    assert res["m2"] == res["m3"]
    assert res["m0"] != res["m2"]
    assert "m4" not in res
    assert "m5" not in res


def test_all_scheduled_cron_jobs_allowlisted_and_flags_valid() -> None:
    for name, job in JOBS.items():
        if job.get("script") != "cron/enqueue_task.py":
            continue
        args = job.get("args", [])
        assert "--task-type" in args, f"job {name} missing --task-type"
        ttype = args[args.index("--task-type") + 1]
        assert ttype in CRON_SCRIPT_MAP, f"job {name} ({ttype}) missing from CRON_SCRIPT_MAP"
        script_rel = Path(CRON_SCRIPT_MAP[ttype]).as_posix()
        assert (REPO_ROOT / script_rel).is_file(), f"missing script file for {name}: {script_rel}"
        if "--payload" in args:
            payload = json.loads(args[args.index("--payload") + 1])
            script_args = payload.get("args", [])
            allowed = _ALLOWED_SCRIPT_FLAGS.get(script_rel, _DEFAULT_ALLOWED_SCRIPT_FLAGS)
            skip_next = False
            for a in script_args:
                if skip_next:
                    skip_next = False
                    continue
                if not a.startswith("-"):
                    # daily_digest passes positional subcommand 'daily-digest' (pre-existing)
                    assert name == "daily_digest" and a == "daily-digest", (
                        f"job {name} unexpected positional arg {a!r}"
                    )
                    continue
                flag = a.split("=", 1)[0]
                assert flag in allowed, f"job {name} flag {flag!r} disallowed for {script_rel}"
                if "=" not in a and flag in _FLAGS_WITH_VALUE:
                    skip_next = True


def test_promote_drafts_has_kg_or_backlinks_uses_parent_id() -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE kg_facts (id INTEGER PRIMARY KEY, source_memory TEXT)")
    conn.execute("CREATE TABLE memory_chunks (id INTEGER PRIMARY KEY, parent_id TEXT)")
    conn.execute("INSERT INTO memory_chunks (parent_id) VALUES ('note-1')")
    conn.commit()
    assert _has_kg_or_backlinks(conn, "note-1") is True
    assert _has_kg_or_backlinks(conn, "note-missing") is False
    conn.close()
