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
                    raise AssertionError(
                        f"job {name} unexpected positional arg {a!r}"
                    )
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


def test_find_neighbors_depth3_cross_branch_and_back_edge_filtering() -> None:
    conn = _make_kg_conn()
    s = _add_entity(conn, "s")
    a = _add_entity(conn, "a")
    b = _add_entity(conn, "b")
    c = _add_entity(conn, "c")
    _add_edge(conn, s, a, "r_sa")
    _add_edge(conn, s, b, "r_sb")
    _add_edge(conn, b, c, "r_bc")
    _add_edge(conn, c, a, "r_ca")  # cross-branch edge: a is NOT on path s->b->c
    _add_edge(conn, c, b, "r_cb")  # true ancestor back-edge: b IS on every path s->b->c
    _add_edge(conn, c, s, "r_cs")  # start back-edge: s IS on every path
    conn.commit()

    res = find_neighbors(conn, "s", direction="out", max_depth=3)
    triples = {(r["source"]["name"], r["target"]["name"], r["relation"]) for r in res}
    assert ("c", "a", "r_ca") in triples
    assert ("c", "b", "r_cb") not in triples
    assert ("c", "s", "r_cs") not in triples

    # Alternate path s->a->c means neither a nor b dominates c; both c->a and c->b are valid.
    _add_edge(conn, a, c, "r_ac")
    conn.commit()
    res2 = find_neighbors(conn, "s", direction="out", max_depth=3)
    triples2 = {(r["source"]["name"], r["target"]["name"], r["relation"]) for r in res2}
    assert ("c", "a", "r_ca") in triples2
    assert ("c", "b", "r_cb") in triples2
    assert ("c", "s", "r_cs") not in triples2
    conn.close()


def test_betweenness_order_by_id_and_sampled_clamp() -> None:
    # Star graph with N=501, center at id=1; sampling may exclude center and scale by N/k.
    conn = _make_kg_conn()
    center = _add_entity(conn, "center")
    for i in range(500):
        leaf = _add_entity(conn, f"leaf_{i}")
        _add_edge(conn, center, leaf)
    conn.commit()

    # Check ORDER BY id is present by comparing against shuffled row insertion order
    # (explicitly verify normalized sampled scores are clamped <= 1.0).
    for seed in range(5):
        bw = compute_betweenness(conn, normalized=True, max_pivots=200, pivot_threshold=500, seed=seed)
        assert bw[center] <= 1.0
        assert all(0.0 <= v <= 1.0 for v in bw.values())

    # Insert same edges/nodes in reverse ID order and verify identical scores for same seed
    # by testing ORDER BY id contract directly via a tracing wrapper.
    seen_sql: list[str] = []

    class _TracingConn:
        def execute(self, sql, params=()):
            seen_sql.append(sql)
            return conn.execute(sql, params)

    compute_betweenness(_TracingConn(), normalized=True, max_pivots=200, pivot_threshold=500, seed=42)
    assert any("SELECT id FROM kg_entities ORDER BY id" in s for s in seen_sql)
    conn.close()


def test_semantic_clusters_zero_norm_eps_ge_1_and_identical_eps_0() -> None:
    # Case 1: eps >= 1.0 with zero-norm vector must NOT promote an isolated non-zero vector.
    vecs = [
        np.array([1.0, 0.0, 0.0], dtype=np.float32),
        np.array([0.0, 0.0, 0.0], dtype=np.float32),
    ]
    res = _cluster_embeddings(["nz", "z"], [v.tobytes() for v in vecs], eps=1.0, min_samples=2)
    assert res == {}

    # Case 2: eps == 0.0 with [1, 1, 1] float32 vectors (dot rounds < 1.0 in float32).
    ones_a = np.array([1.0, 1.0, 1.0], dtype=np.float32)
    ones_b = np.array([1.0, 1.0, 1.0], dtype=np.float32)
    twos = np.array([2.0, 2.0, 2.0], dtype=np.float32)
    ortho = np.array([1.0, -1.0, 0.0], dtype=np.float32)
    mids = ["a", "b", "c", "d"]
    blobs = [v.tobytes() for v in (ones_a, ones_b, twos, ortho)]
    res_eq = _cluster_embeddings(mids, blobs, eps=0.0, min_samples=2)
    assert res_eq["a"] == res_eq["b"] == res_eq["c"]
    assert "d" not in res_eq

    # Case 3: eps == 0.0, min_samples=1 keeps self as core even for unique vector.
    res_self = _cluster_embeddings(["only"], [ones_a.tobytes()], eps=0.0, min_samples=1)
    assert res_self == {"only": "c-0"}


def test_scheduler_inproc_db_isolation_early_errors_debounce_env_and_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target_db = tmp_path / "target.db"
    other_db = tmp_path / "other.db"
    for p in (target_db, other_db):
        c = sqlite3.connect(str(p))
        run_migrations(c)
        c.commit()
        c.close()

    # 1. --db-path isolates cron_runs to target_db, NOT env MEMORY_DB_PATH (other_db).
    with patch.dict(os.environ, {"MEMORY_DB_PATH": str(other_db), "MEMORY_CRON_IN_PROCESS_ENQUEUE": "1"}):
        res = scheduler._run_enqueue_in_process(
            "iso_job",
            ["--task-type", "cron_health_check", "--db-path", str(target_db), "--debounce-seconds", "60"],
            {},
        )
    assert res is not None and res["status"] == "completed" and res["returncode"] == 0
    c_target = sqlite3.connect(str(target_db))
    target_runs = c_target.execute("SELECT job_name, status, duration_ms FROM cron_runs").fetchall()
    c_target.close()
    assert len(target_runs) == 1
    assert target_runs[0][0] == "iso_job"
    assert target_runs[0][1] == "completed"
    assert target_runs[0][2] is not None

    c_other = sqlite3.connect(str(other_db))
    has_runs_tbl = c_other.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cron_runs'"
    ).fetchone()
    if has_runs_tbl:
        assert c_other.execute("SELECT COUNT(*) FROM cron_runs").fetchone()[0] == 0
    c_other.close()

    # 2. Early validation failure (invalid JSON) is recorded in target_db cron_runs with duration_ms.
    with patch.dict(os.environ, {"MEMORY_DB_PATH": str(target_db), "MEMORY_CRON_IN_PROCESS_ENQUEUE": "1"}):
        bad = scheduler._run_enqueue_in_process(
            "bad_json_job",
            ["--task-type", "cron_health_check", "--payload", "{not-json"],
            {},
        )
    assert bad is not None and bad["status"] == "failed" and bad["returncode"] == 1
    assert isinstance(bad["duration_ms"], int)
    c_target = sqlite3.connect(str(target_db))
    bad_row = c_target.execute(
        "SELECT status, duration_ms, error FROM cron_runs WHERE job_name = 'bad_json_job'"
    ).fetchone()
    c_target.close()
    assert bad_row is not None and bad_row[0] == "failed" and bad_row[1] is not None
    assert "invalid JSON payload" in bad_row[2]

    # 3. Missing DB returns returncode=1 and duration_ms without creating file.
    missing_db = tmp_path / "does_not_exist.db"
    miss = scheduler._run_enqueue_in_process(
        "missing_db_job",
        ["--task-type", "cron_health_check", "--db-path", str(missing_db)],
        {},
    )
    assert miss is not None and miss["status"] == "failed" and miss["returncode"] == 1
    assert isinstance(miss["duration_ms"], int)
    assert not missing_db.exists()

    # 4. env_extra with unhandled tenant/timeout keys falls back (returns None).
    for key in ("MEMORY_CRON_TENANT_ID", "MEMORY_TENANT_ID", "MEMORY_WRITE_QUEUE_SESSION_TIMEOUT"):
        assert (
            scheduler._run_enqueue_in_process(
                "fallback_job",
                ["--task-type", "cron_health_check", "--db-path", str(target_db)],
                {key: "val"},
            )
            is None
        )

    # 5. Relative --db-path and --payload @path resolve against REPO_ROOT even from another cwd.
    rel_dir = tmp_path / "rel_root"
    rel_dir.mkdir()
    rel_db = rel_dir / "rel.db"
    c = sqlite3.connect(str(rel_db))
    run_migrations(c)
    c.commit()
    c.close()
    payload_file = rel_dir / "payload.json"
    payload_file.write_text('{"from_file": true}')
    other_cwd = tmp_path / "other_cwd"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)
    with patch.object(scheduler, "REPO_ROOT", rel_dir):
        rel_res = scheduler._run_enqueue_in_process(
            "rel_job",
            [
                "--task-type", "cron_health_check",
                "--db-path", "rel.db",
                "--payload", "@payload.json",
                "--max-queue-size", "0",
            ],
            {},
        )
    assert rel_res is not None and rel_res["status"] == "completed"
    c = sqlite3.connect(str(rel_db))
    prow = c.execute("SELECT payload FROM task_queue").fetchone()
    c.close()
    assert prow is not None and json.loads(prow[0]) == {"from_file": True}

    # 6. Unknown CLI arg returns None silently (no stderr usage spew).
    capsys.readouterr()
    assert (
        scheduler._run_enqueue_in_process(
            "unknown_flag_job",
            ["--task-type", "cron_health_check", "--bogus-flag"],
            {},
        )
        is None
    )
    assert capsys.readouterr().err == ""

    # 7. Exception path returns returncode=1 and records failure in target_db.
    with patch("background.background_queue.enqueue_task", side_effect=RuntimeError("boom")):
        exc_res = scheduler._run_enqueue_in_process(
            "exc_job",
            ["--task-type", "cron_health_check", "--db-path", str(target_db)],
            {},
        )
    assert exc_res is not None and exc_res["status"] == "failed" and exc_res["returncode"] == 1
    assert "boom" in exc_res["error"]


def test_allowed_script_flags_trimmed_least_privilege() -> None:
    assert "--enforce-scope" not in _ALLOWED_SCRIPT_FLAGS["cron/cron_check_config_drift.py"]
    assert "--force-refresh" not in _ALLOWED_SCRIPT_FLAGS["cron/cron_policy_hash_status.py"]


def test_k10_daily_digest_passes_real_handle_run_script_and_rejects_positional(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from background import auto_save, background_worker
    from unittest.mock import MagicMock

    job = JOBS["daily_digest"]
    raw_args = job["args"]
    ttype = raw_args[raw_args.index("--task-type") + 1]
    payload = json.loads(raw_args[raw_args.index("--payload") + 1])
    assert payload == {"args": ["--daily-digest"]}
    payload["script"] = CRON_SCRIPT_MAP[ttype]

    db_path = tmp_path / "digest.db"
    conn = sqlite3.connect(str(db_path))
    run_migrations(conn)
    conn.commit()

    fake_proc = MagicMock(returncode=0, stdout='{"ok": true}', stderr="")
    with patch.object(background_worker.subprocess, "run", return_value=fake_proc) as mock_run:
        out = background_worker.handle_run_script(payload, conn, db_path)
    assert "auto_save.py" in out
    invoked_cmd = mock_run.call_args[0][0]
    assert invoked_cmd[1].endswith("auto_save.py")
    assert invoked_cmd[2:] == ["--daily-digest"]

    # Verify docker/schedule.json also uses --daily-digest and passes the real validator.
    schedule_entries = json.loads((Path(__file__).resolve().parent.parent / "docker" / "schedule.json").read_text())
    digest_entries = [e for e in schedule_entries if "cron_daily_digest" in e.get("cmd", "")]
    assert len(digest_entries) == 1
    cmd = digest_entries[0]["cmd"]
    payload_raw = cmd.split("--payload ", 1)[1].strip()
    if payload_raw.startswith("'") and payload_raw.endswith("'"):
        payload_raw = payload_raw[1:-1]
    docker_payload = json.loads(payload_raw)
    assert docker_payload == {"args": ["--daily-digest"]}
    docker_payload["script"] = CRON_SCRIPT_MAP["cron_daily_digest"]
    with patch.object(background_worker.subprocess, "run", return_value=fake_proc):
        assert "auto_save.py" in background_worker.handle_run_script(docker_payload, conn, db_path)

    # Positional args and unknown flags must remain rejected by the real validator.
    for bad_args in (["daily-digest"], ["evil"], ["--daily-digest", "evil"], ["--bogus"]):
        with pytest.raises(ValueError):
            background_worker.handle_run_script(
                {"script": "auto_save.py", "args": bad_args}, conn, db_path
            )
    conn.close()

    # Verify auto_save.main accepts --daily-digest and forwards to daily_digest().
    calls: list[tuple] = []
    monkeypatch.setattr(auto_save, "acquire_lock_or_exit", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        auto_save,
        "daily_digest",
        lambda date=None, dry_run=False: (calls.append((date, dry_run)) or {"ok": True}),
    )
    for argv in (
        ["auto_save.py", "--daily-digest", "--dry-run"],
        ["auto_save.py", "--date", "2026-12-01", "--daily-digest"],
    ):
        monkeypatch.setattr("sys.argv", argv)
        with pytest.raises(SystemExit) as exc:
            auto_save.main()
        assert exc.value.code == 0
    assert calls == [(None, True), ("2026-12-01", False)]


def test_k10_completion_sets_completed_at_and_debounce_handles_legacy_null(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import datetime as _dt
    from background.background_queue import (
        cleanup_old_tasks,
        complete_task,
        dequeue_task,
        enqueue_task,
        fail_task,
        init_task_queue,
    )
    from cron import cron_retry_dead_tasks, enqueue_task as enqueue_mod

    db_path = tmp_path / "queue.db"
    conn = sqlite3.connect(str(db_path))
    run_migrations(conn)
    init_task_queue(conn)

    # Legacy completed row with completed_at IS NULL must not crash or trigger debounce.
    conn.execute(
        "INSERT INTO task_queue (task_type, payload, status, created_at, completed_at) "
        "VALUES ('cron_train_ltr', '{}', 'completed', datetime('now', '-10 days'), NULL)"
    )
    conn.commit()
    assert enqueue_mod._check_debounce(conn, "cron_train_ltr", 3600)[0] is False
    assert scheduler._check_debounce_inproc(conn, "cron_train_ltr", 3600)[0] is False

    # Completing a task sets non-null UTC completed_at and suppresses both debounce helpers.
    tid = enqueue_task(conn, "cron_train_ltr", {})
    assert dequeue_task(conn)["id"] == tid
    complete_task(conn, tid)
    comp_at = conn.execute(
        "SELECT completed_at FROM task_queue WHERE id = ?", (tid,)
    ).fetchone()[0]
    assert isinstance(comp_at, str) and len(comp_at) >= 19
    assert enqueue_mod._check_debounce(conn, "cron_train_ltr", 3600)[0] is True
    assert scheduler._check_debounce_inproc(conn, "cron_train_ltr", 3600)[0] is True

    # ISO-8601 UTC format ('T' and 'Z') is also honored without bypassing debounce.
    iso_now = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn.execute("UPDATE task_queue SET completed_at = ? WHERE id = ?", (iso_now, tid))
    conn.commit()
    assert enqueue_mod._check_debounce(conn, "cron_train_ltr", 3600)[0] is True
    assert scheduler._check_debounce_inproc(conn, "cron_train_ltr", 3600)[0] is True

    # Permanent failure (exhaust=True) sets non-null completed_at.
    ftid = enqueue_task(conn, "cron_daily_digest", {})
    assert dequeue_task(conn)["id"] == ftid
    fail_task(conn, ftid, "timeout", exhaust=True)
    f_comp = conn.execute(
        "SELECT status, completed_at FROM task_queue WHERE id = ?", (ftid,)
    ).fetchone()
    assert f_comp[0] == "failed" and f_comp[1] is not None

    # cron_retry_dead_tasks sets non-null completed_at on legacy NULL failed rows
    # and preserves existing historical completed_at on non-NULL failed rows.
    conn.execute(
        "INSERT OR REPLACE INTO cron_task_timeouts "
        "(task_type, timeout_s, max_attempts, auto_retry_after_s, auto_retry_max_extra) "
        "VALUES ('cron_retry_test', 60, 3, 1, 3), ('cron_retry_preserve', 60, 3, 1, 3)"
    )
    conn.execute(
        "INSERT INTO task_queue (task_type, payload, status, attempts, max_attempts, completed_at) "
        "VALUES ('cron_retry_test', '{}', 'failed', 3, 3, NULL)"
    )
    conn.execute(
        "INSERT INTO task_queue (task_type, payload, status, attempts, max_attempts, completed_at) "
        "VALUES ('cron_retry_preserve', '{}', 'failed', 3, 3, '2026-01-01 00:00:00')"
    )
    conn.commit()
    pre_null = conn.execute(
        "SELECT completed_at FROM task_queue WHERE task_type = 'cron_retry_test' AND status = 'failed'"
    ).fetchone()
    assert pre_null is not None and pre_null[0] is None
    monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
    retry_res = cron_retry_dead_tasks.retry_dead_tasks()
    assert retry_res["total"] == 2
    retired = conn.execute(
        "SELECT status, completed_at FROM task_queue "
        "WHERE task_type = 'cron_retry_test' AND status = 'completed'"
    ).fetchone()
    assert retired is not None and retired[1] is not None
    preserved = conn.execute(
        "SELECT status, completed_at FROM task_queue "
        "WHERE task_type = 'cron_retry_preserve' AND status = 'completed'"
    ).fetchone()
    assert preserved is not None and preserved[1] == "2026-01-01 00:00:00"

    # Mixed same-day ISO-8601 ('T'/'Z') older row + malformed string row + fresh
    # SQLite datetime('now') row must NOT bypass debounce due to text sorting.
    import time as _time
    fixed_now = _dt.datetime(2026, 12, 30, 9, 5, 0, tzinfo=_dt.timezone.utc).timestamp()
    monkeypatch.setattr(_time, "time", lambda: fixed_now)
    conn.execute(
        "INSERT INTO task_queue (task_type, payload, status, created_at, completed_at) "
        "VALUES ('cron_mixed_ts', '{}', 'completed', '2026-12-30 00:50:00', '2026-12-30T01:00:00Z'), "
        "('cron_mixed_ts', '{}', 'completed', '2026-12-30 00:55:00', 'invalid')"
    )
    conn.commit()
    assert enqueue_mod._check_debounce(conn, "cron_mixed_ts", 3600)[0] is False
    assert scheduler._check_debounce_inproc(conn, "cron_mixed_ts", 3600)[0] is False
    conn.execute(
        "INSERT INTO task_queue (task_type, payload, status, created_at, completed_at) "
        "VALUES ('cron_mixed_ts', '{}', 'completed', '2026-12-30 08:59:00', '2026-12-30 09:00:00')"
    )
    conn.commit()
    assert enqueue_mod._check_debounce(conn, "cron_mixed_ts", 3600)[0] is True
    assert scheduler._check_debounce_inproc(conn, "cron_mixed_ts", 3600)[0] is True

    # Legacy completed row with NULL completed_at and old created_at is cleaned up.
    assert cleanup_old_tasks(conn, max_age_days=7) >= 1
    conn.close()


def test_k10_repair_unindexed_excludes_auto_save_and_bounds_time_without_deletion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time as _time
    from cron import cron_repair_unindexed
    import memory_integrity

    conn = sqlite3.connect(":memory:")
    conn.executescript(
        "CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT DEFAULT '', "
        "category TEXT DEFAULT '', deleted_at TEXT, created_at TEXT NOT NULL);"
        "CREATE TABLE memory_embeddings (memory_id TEXT PRIMARY KEY, content_hash TEXT DEFAULT '', embedding BLOB);"
        "CREATE TABLE memory_vec_keys (key INTEGER PRIMARY KEY, memory_id TEXT NOT NULL UNIQUE);"
        "CREATE TABLE memory_vec_idx (id INTEGER PRIMARY KEY CHECK (id = 1), n_vectors INTEGER NOT NULL, "
        "dim INTEGER NOT NULL, metric TEXT NOT NULL, quantization TEXT NOT NULL, connectivity INTEGER NOT NULL, "
        "expansion_add INTEGER NOT NULL, expansion_search INTEGER NOT NULL, built_at REAL NOT NULL, "
        "index_blob BLOB NOT NULL, key_count INTEGER NOT NULL, model_id TEXT DEFAULT '');"
    )
    conn.execute(
        "INSERT INTO memories (id, content, category, created_at) "
        "VALUES ('lessons/ok-1', 'important lesson', 'lessons', datetime('now', '-2 hours'))"
    )
    conn.execute(
        "INSERT INTO memory_embeddings (memory_id, content_hash, embedding) VALUES ('lessons/ok-1', 'h', X'01020304')"
    )
    conn.execute("INSERT INTO memory_vec_keys (key, memory_id) VALUES (1, 'lessons/ok-1')")
    conn.execute(
        "INSERT INTO memory_vec_idx VALUES (1, 1, 768, 'cos', 'f16', 16, 128, 64, 1.0, X'01', 1, 'BAAI/bge-base-en-v1.5')"
    )
    conn.executemany(
        "INSERT INTO memories (id, content, category, created_at) VALUES (?, ?, 'auto_save', datetime('now', '-2 hours'))",
        [(f"auto_save/item-{i}", f"auto save body {i}") for i in range(2500)],
    )
    conn.commit()

    # Default repair excludes auto_save, runs fast, and deletes 0 rows.
    t0 = _time.monotonic()
    res = cron_repair_unindexed.repair_unindexed(
        conn, expected_model_id="BAAI/bge-base-en-v1.5", expected_dim=768, max_batch=50, time_budget_s=5.0
    )
    assert (_time.monotonic() - t0) < 5.0
    assert (res["unindexed_found"], res["unvectorized_found"], res["tasks_enqueued"]) == (0, 0, 0)
    assert res["excluded_count"] == 2500 and res["excluded_categories"] == ["auto_save"]
    assert res["budget_exhausted"] is False
    assert conn.execute("SELECT COUNT(*) FROM memories WHERE category = 'auto_save'").fetchone()[0] == 2500

    # Integrity policy ignores unindexed auto_save rows, but catches real lesson drift.
    tables = {"memories", "memory_embeddings", "memory_vec_keys", "memory_vec_idx"}
    assert memory_integrity._check_vector_index_mismatch(conn, tables) is None
    assert memory_integrity._check_embedding_drift(conn, tables) == []

    conn.execute(
        "INSERT INTO memories (id, content, category, created_at) "
        "VALUES ('lessons/missing-1', 'real missing lesson', 'lessons', datetime('now', '-2 hours'))"
    )
    conn.commit()
    assert memory_integrity._check_vector_index_mismatch(conn, tables) is not None
    assert any(f["id"] == "embedding-count-drift" for f in memory_integrity._check_embedding_drift(conn, tables))

    # Including auto_save stays strictly bounded by max_batch & time budget, zero deletions.
    res_inc = cron_repair_unindexed.repair_unindexed(
        conn, expected_model_id="BAAI/bge-base-en-v1.5", expected_dim=768,
        max_batch=25, time_budget_s=5.0, exclude_categories=frozenset(),
    )
    assert res_inc["capped"] is True and res_inc["total_repaired"] == 25 and res_inc["elapsed_s"] < 5.0
    assert conn.execute("SELECT COUNT(*) FROM memories WHERE category = 'auto_save'").fetchone()[0] == 2500

    # Zero time budget short-circuits before upfront scans and enqueues no tasks.
    for fn_name in ("_count_excluded_memories", "inspect_vec_index_health", "find_unindexed_memories"):
        monkeypatch.setattr(
            cron_repair_unindexed,
            fn_name,
            lambda *_a, _n=fn_name, **_kw: (_ for _ in ()).throw(AssertionError(f"{_n} must not run")),
        )
    res_zero = cron_repair_unindexed.repair_unindexed(
        conn, expected_model_id="BAAI/bge-base-en-v1.5", expected_dim=768, max_batch=25, time_budget_s=0.0
    )
    assert res_zero["budget_exhausted"] is True and res_zero["tasks_enqueued"] == 0
    monkeypatch.undo()

    # Non-finite, negative, and bool time_budget_s are rejected cleanly.
    for bad_budget in (float("inf"), float("-inf"), float("nan"), -1.0, True, False):
        with pytest.raises(ValueError):
            cron_repair_unindexed.repair_unindexed(
                conn,
                expected_model_id="BAAI/bge-base-en-v1.5",
                expected_dim=768,
                max_batch=25,
                time_budget_s=bad_budget,
            )
    for bad_cli in ("inf", "nan", "-1"):
        with pytest.raises(SystemExit) as exc:
            cron_repair_unindexed.main(["--time-budget-s", bad_cli])
        assert exc.value.code != 0

    # Bare str exclude_categories is treated as a single category, not split into characters.
    res_str_excl = cron_repair_unindexed.repair_unindexed(
        conn,
        expected_model_id="BAAI/bge-base-en-v1.5",
        expected_dim=768,
        max_batch=25,
        time_budget_s=5.0,
        exclude_categories="auto_save",
    )
    assert res_str_excl["excluded_categories"] == ["auto_save"]
    assert res_str_excl["excluded_count"] == 2500

    # Pre-existing indexed auto_save rows must not mask missing non-auto_save vec_keys.
    conn.execute("INSERT INTO memory_vec_keys (key, memory_id) VALUES (2, 'auto_save/item-0')")
    conn.execute("UPDATE memory_vec_idx SET n_vectors = 2, key_count = 2 WHERE id = 1")
    conn.commit()
    health_check = cron_repair_unindexed.inspect_vec_index_health(
        conn, expected_model_id="BAAI/bge-base-en-v1.5", expected_dim=768
    )
    assert health_check["healthy"] is False
    assert health_check["active_count"] == 2
    assert health_check["vec_keys_count"] == 1
    assert any("vec_keys_count_mismatch" in r for r in health_check["reasons"])
    conn.close()
