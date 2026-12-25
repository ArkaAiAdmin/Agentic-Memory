#!/usr/bin/env python3
"""Reproducible 6-probe performance harness for agentic-memory.

Implements the baseline contract defined in docs/PERF_LEDGER.md.
All mutating or interactive probes (2, 3, 4) run strictly against an isolated
snapshot copy inside /tmp/perf-bench/<run-id>/. Live databases are opened
exclusively with SQLite URI ?mode=ro and verified unchanged afterward.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hashlib
import importlib.util
import io
import json
import os
import platform
import resource
import shutil
import sqlite3
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

DATA_DIR = Path.home() / "Library" / "Application Support" / "AgenticMemory" / "data"
DEFAULT_LIVE_DB = DATA_DIR / "memory.db"
PERF_TMP_ROOT = Path("/tmp/perf-bench")

PROBE1_TARGETS = [
    "cli",
    "infra.db",
    "infra.config",
    "infra.api_server",
    "save.pipeline",
    "search.orchestrator",
    "memory_mcp_import_stub",
    "memory_mcp_server_boot",
]

PROBE2_QUERIES = [
    "sqlite lock order",
    "migration rollback",
    "tenant isolation",
    "vector index dim",
    "session handoff",
    "hybrid search fusion",
    "background worker drain",
    "knowledge graph edges",
    "belief lifecycle superseded",
    "write journal compaction",
]

PROBE5_TARGETS = [
    DATA_DIR / "memory.db",
    DATA_DIR / "journal.db",
    DATA_DIR / "ami_memory_local.db",
    DATA_DIR / "ami_state.db",
    REPO_ROOT / "memory" / "memory.db",
]


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 3)
    idx = (len(sorted_vals) - 1) * (pct / 100.0)
    lo = int(idx)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = idx - lo
    val = sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac
    return round(val, 3)


def _stats(samples: list[float]) -> dict[str, float]:
    if not samples:
        return {
            "p50_ms": 0.0,
            "p95_ms": 0.0,
            "p99_ms": 0.0,
            "mean_ms": 0.0,
            "stddev_ms": 0.0,
        }
    s = sorted(samples)
    return {
        "p50_ms": _percentile(s, 50),
        "p95_ms": _percentile(s, 95),
        "p99_ms": _percentile(s, 99),
        "mean_ms": round(statistics.mean(s), 3),
        "stddev_ms": round(statistics.stdev(s), 3) if len(s) >= 2 else 0.0,
    }


def _rss_mb() -> float:
    raw = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    divisor = 1048576.0 if sys.platform == "darwin" else 1024.0
    return round(raw / divisor, 2)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _file_fingerprint(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    st = path.stat()
    wal = path.with_name(path.name + "-wal")
    return {
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "wal_size": wal.stat().st_size if wal.exists() else 0,
    }


def _git_info() -> tuple[str, bool]:
    try:
        sha = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=REPO_ROOT,
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        status = subprocess.check_output(
            ["git", "status", "--short"],
            cwd=REPO_ROOT,
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        return sha, bool(status)
    except Exception:
        return "unknown", False


def _snapshot_or_synthetic_db(source_db: Path | None, run_dir: Path) -> tuple[Path, str, str]:
    """Create an isolated snapshot via SQLite online backup API, or synthetic fixture."""
    run_dir.mkdir(parents=True, exist_ok=True)
    snap_path = run_dir / "memory.db"
    if source_db is not None and source_db.exists():
        src = sqlite3.connect(f"file:{source_db}?mode=ro", uri=True, timeout=30.0)
        dst = sqlite3.connect(str(snap_path))
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        return snap_path, _sha256_file(snap_path), f"snapshot:{source_db}"

    # Fallback: synthetic fixture with real schema when live DB is absent.
    from fact import ensure_facts_schema
    from infra.db_migrations import run_schema_setup

    conn = sqlite3.connect(str(snap_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        run_schema_setup(conn)
        ensure_facts_schema(conn)
        for idx in range(100):
            q = PROBE2_QUERIES[idx % len(PROBE2_QUERIES)]
            nid = f"lessons/synth-{idx:03d}"
            content = f"Synthetic note {idx} about {q} token_{idx:03d}_anchor"
            conn.execute(
                "INSERT INTO memories "
                "(id, content, source_file, tags, created_at, updated_at, observed_at, tenant_id) "
                "VALUES (?, ?, ?, '[]', datetime('now', '-2 hours'), datetime('now', '-2 hours'), datetime('now', '-2 hours'), 'default')",
                (nid, content, f"{nid}.md"),
            )
            try:
                conn.execute(
                    "INSERT INTO memories_fts (id, content) VALUES (?, ?)",
                    (nid, content),
                )
            except sqlite3.OperationalError:
                pass
        conn.commit()
    finally:
        conn.close()
    return snap_path, _sha256_file(snap_path), "synthetic:100"


def _run_probe_1(n_runs: int = 10, warmup: int = 1) -> dict[str, Any]:
    """Cold-start import latency, peak RSS, and sys.modules count."""
    scenarios: list[dict[str, Any]] = []
    details: dict[str, Any] = {}
    env = os.environ.copy()
    env.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")
    env.setdefault("OMP_NUM_THREADS", "1")
    env.setdefault("OBJC_DISABLE_INITIALIZE_FORK_SAFETY", "YES")
    env.setdefault("HF_HUB_OFFLINE", "1")
    env["PYTHONPATH"] = str(REPO_ROOT)

    code = (
        "import importlib, json, resource, sys, time\n"
        "target = sys.argv[1]\n"
        "t0 = time.perf_counter()\n"
        "if target == 'memory_mcp_import_stub':\n"
        "    import memory_mcp\n"
        "elif target == 'memory_mcp_server_boot':\n"
        "    import memory_mcp\n"
        "    _ = memory_mcp.mcp\n"
        "else:\n"
        "    importlib.import_module(target)\n"
        "dt = (time.perf_counter() - t0) * 1000.0\n"
        "div = 1048576.0 if sys.platform == 'darwin' else 1024.0\n"
        "rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / div\n"
        "print(json.dumps({'ms': dt, 'rss_mb': rss, 'mods': len(sys.modules)}))\n"
    )
    for mod_name in PROBE1_TARGETS:
        times: list[float] = []
        rss_vals: list[float] = []
        mod_counts: list[int] = []
        for idx in range(warmup + n_runs):
            proc = subprocess.run(
                [sys.executable, "-c", code, mod_name],
                cwd=REPO_ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
                check=True,
            )
            payload = json.loads(proc.stdout.strip().splitlines()[-1])
            if idx >= warmup:
                times.append(float(payload["ms"]))
                rss_vals.append(float(payload["rss_mb"]))
                mod_counts.append(int(payload["mods"]))
        st = _stats(times)
        med_rss = round(statistics.median(rss_vals), 2)
        med_mods = int(statistics.median(mod_counts))
        details[mod_name] = {**st, "rss_mb": med_rss, "modules": med_mods}
        scenario_name = (
            mod_name if mod_name.startswith("memory_mcp_") else f"import_{mod_name}"
        )
        scenarios.append(
            {
                "probe": 1,
                "name": scenario_name,
                "n": n_runs,
                "warmup": warmup,
                **st,
                "rss_mb": med_rss,
                "modules": med_mods,
                "sql_writes": 0,
                "db_bytes": 0,
                "wal_bytes": 0,
                "recall_at_10": None,
                "eqp_regressions": [],
            }
        )
    return {"scenarios": scenarios, "details": details}


def _row_counts(conn: sqlite3.Connection, tables: list[str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    existing = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    for tbl in tables:
        if tbl in existing:
            counts[tbl] = int(conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])
    return counts


def _run_probe_2(snap_db: Path, n_runs: int = 30, warmup: int = 3) -> dict[str, Any]:
    """search_memories latency, user_profile latency, sync writes, and EQP guard."""
    from search.orchestrator import search_memories
    from user_profile import get_user_profile

    scenarios: list[dict[str, Any]] = []
    db_bytes = snap_db.stat().st_size
    wal_file = snap_db.with_name(snap_db.name + "-wal")

    # Measure synchronous read-path write amplification on the isolated copy.
    tracked_tables = [
        "memories",
        "search_phase_stats",
        "search_history",
        "memory_ctr_feedback",
        "user_profile_access_log",
        "agent_sessions",
    ]
    con_ro = sqlite3.connect(f"file:{snap_db}?mode=ro", uri=True)
    before_counts = _row_counts(con_ro, tracked_tables)
    con_ro.close()

    with contextlib.redirect_stdout(io.StringIO()):
        search_memories(
            db_path=snap_db,
            query=PROBE2_QUERIES[0],
            limit=5,
            mode="fts",
            light=False,
            safety_wiring=True,
        )

    con_ro = sqlite3.connect(f"file:{snap_db}?mode=ro", uri=True)
    after_counts = _row_counts(con_ro, tracked_tables)
    con_ro.close()
    write_deltas = {
        t: after_counts.get(t, 0) - before_counts.get(t, 0)
        for t in tracked_tables
        if after_counts.get(t, 0) != before_counts.get(t, 0)
    }
    total_sync_row_writes = sum(max(0, v) for v in write_deltas.values())

    # Disable search cache explicitly for cold scenarios.
    prev_cache = os.environ.get("MEMORY_CACHE")
    os.environ["MEMORY_CACHE"] = "0"
    try:
        modes = [
            ("search_fts_light_cold", "fts", True),
            ("search_fts_full_cold", "fts", False),
            ("search_hybrid_light_cold", "hybrid", True),
        ]
        for name, mode, light in modes:
            for _ in range(warmup):
                with contextlib.redirect_stdout(io.StringIO()):
                    search_memories(
                        db_path=snap_db,
                        query=PROBE2_QUERIES[0],
                        limit=5,
                        mode=mode,
                        light=light,
                    )
            latencies: list[float] = []
            for idx in range(n_runs):
                q = PROBE2_QUERIES[idx % len(PROBE2_QUERIES)]
                t0 = time.perf_counter()
                with contextlib.redirect_stdout(io.StringIO()):
                    search_memories(
                        db_path=snap_db,
                        query=q,
                        limit=5,
                        mode=mode,
                        light=light,
                    )
                latencies.append((time.perf_counter() - t0) * 1000.0)
            st = _stats(latencies)
            scenarios.append(
                {
                    "probe": 2,
                    "name": name,
                    "n": n_runs,
                    "warmup": warmup,
                    **st,
                    "rss_mb": _rss_mb(),
                    "sql_writes": total_sync_row_writes,
                    "db_bytes": db_bytes,
                    "wal_bytes": wal_file.stat().st_size if wal_file.exists() else 0,
                    "recall_at_10": None,
                    "eqp_regressions": [],
                }
            )
    finally:
        if prev_cache is None:
            os.environ.pop("MEMORY_CACHE", None)
        else:
            os.environ["MEMORY_CACHE"] = prev_cache

    # Warm-cache hit path check.
    os.environ["MEMORY_CACHE"] = "1"
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            for _ in range(warmup):
                search_memories(
                    db_path=snap_db,
                    query=PROBE2_QUERIES[0],
                    limit=5,
                    mode="fts",
                    light=True,
                )
        warm_lat: list[float] = []
        for _ in range(n_runs):
            t0 = time.perf_counter()
            with contextlib.redirect_stdout(io.StringIO()):
                search_memories(
                    db_path=snap_db,
                    query=PROBE2_QUERIES[0],
                    limit=5,
                    mode="fts",
                    light=True,
                )
            warm_lat.append((time.perf_counter() - t0) * 1000.0)
        scenarios.append(
            {
                "probe": 2,
                "name": "search_fts_light_warm",
                "n": n_runs,
                "warmup": warmup,
                **_stats(warm_lat),
                "rss_mb": _rss_mb(),
                "sql_writes": 0,
                "db_bytes": db_bytes,
                "wal_bytes": wal_file.stat().st_size if wal_file.exists() else 0,
                "recall_at_10": None,
                "eqp_regressions": [],
            }
        )
    finally:
        if prev_cache is None:
            os.environ.pop("MEMORY_CACHE", None)
        else:
            os.environ["MEMORY_CACHE"] = prev_cache

    # Isolated get_user_profile() latency.
    for _ in range(3):
        get_user_profile(db_path=str(snap_db))
    prof_lat: list[float] = []
    for _ in range(15):
        t0 = time.perf_counter()
        get_user_profile(db_path=str(snap_db))
        prof_lat.append((time.perf_counter() - t0) * 1000.0)
    scenarios.append(
        {
            "probe": 2,
            "name": "get_user_profile",
            "n": 15,
            "warmup": 3,
            **_stats(prof_lat),
            "rss_mb": _rss_mb(),
            "sql_writes": 0,
            "db_bytes": db_bytes,
            "wal_bytes": wal_file.stat().st_size if wal_file.exists() else 0,
            "recall_at_10": None,
            "eqp_regressions": [],
        }
    )

    # Automated EXPLAIN QUERY PLAN check across the 9 hot queries.
    hot_queries = [
        ("memories_count_active", "SELECT COUNT(*) FROM memories WHERE deleted_at IS NULL"),
        ("splade_tokens_by_memory", "SELECT vocab_id, weight FROM splade_tokens WHERE memory_id = 'x'"),
        ("kg_edges_1hop", "SELECT target_id, relation FROM kg_edges WHERE source_id = 'x' AND tenant_id = 'default'"),
        ("belief_assertions_active", "SELECT id FROM belief_assertions WHERE belief_status = 'active' ORDER BY confidence DESC LIMIT 20"),
        ("task_queue_pending", "SELECT id FROM task_queue WHERE status = 'pending' ORDER BY priority DESC, created_at ASC LIMIT 10"),
        ("saga_log_recovery", "SELECT DISTINCT saga_id FROM saga_log WHERE status = 'intent'"),
        ("search_phase_stats_recent", "SELECT phase_name, latency_ms FROM search_phase_stats ORDER BY created_at DESC LIMIT 50"),
        ("memory_ctr_feedback_query", "SELECT id, clicked_at FROM memory_ctr_feedback WHERE query_id = 'q1'"),
        ("user_profile_access_log_recent", "SELECT category, tags FROM user_profile_access_log WHERE accessed_at >= datetime('now', '-90 days')"),
    ]
    con = sqlite3.connect(f"file:{snap_db}?mode=ro", uri=True)
    eqp_plans: dict[str, list[str]] = {}
    eqp_regressions: list[str] = []
    existing = {
        r[0]
        for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    try:
        for label, sql in hot_queries:
            try:
                plan = [r[3] for r in con.execute("EXPLAIN QUERY PLAN " + sql).fetchall()]
            except sqlite3.OperationalError as exc:
                eqp_plans[label] = [f"SKIPPED:{exc}"]
                continue
            eqp_plans[label] = plan
            joined = " | ".join(plan)
            if "SCAN " in joined or "USE TEMP B-TREE" in joined:
                eqp_regressions.append(f"{label}: {joined}")
        has_stat1 = "sqlite_stat1" in existing
    finally:
        con.close()

    if scenarios:
        scenarios[0]["eqp_regressions"] = eqp_regressions

    return {
        "scenarios": scenarios,
        "details": {
            "sync_read_row_deltas": write_deltas,
            "total_sync_row_writes": total_sync_row_writes,
            "eqp_plans": eqp_plans,
            "eqp_regressions": eqp_regressions,
            "has_sqlite_stat1": has_stat1,
        },
    }


def _run_probe_3(run_dir: Path, n_runs: int = 30, warmup: int = 3) -> dict[str, Any]:
    """save_memory(defer_expensive=True) + write_journal enqueue/drain throughput."""
    from background.journal_reconciler import _drain_once
    from fact import ensure_facts_schema
    from infra.db_migrations import run_schema_setup
    from infra.write_journal import SaveRequest, enqueue_write, init_journal_db
    from save.pipeline import save_memory

    p3_dir = run_dir / "probe3"
    p3_dir.mkdir(parents=True, exist_ok=True)
    db_path = p3_dir / "memory.db"
    journal_path = p3_dir / "journal.db"

    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        run_schema_setup(conn)
        ensure_facts_schema(conn)
        conn.commit()
    finally:
        conn.close()

    scenarios: list[dict[str, Any]] = []
    with contextlib.redirect_stdout(io.StringIO()):
        for i in range(warmup):
            save_memory(
                content=f"Warmup perf note {i} content payload",
                category="lessons",
                title_slug=f"perf-warmup-{i}",
                tags=["perf"],
                importance=3,
                safety_wiring=False,
                defer_expensive=True,
                db_path=str(db_path),
            )
        save_lat: list[float] = []
        for i in range(n_runs):
            t0 = time.perf_counter()
            save_memory(
                content=f"Perf benchmark note {i}: isolated save_memory measurement",
                category="lessons",
                title_slug=f"perf-save-{i}",
                tags=["perf"],
                importance=3,
                safety_wiring=False,
                defer_expensive=True,
                db_path=str(db_path),
            )
            save_lat.append((time.perf_counter() - t0) * 1000.0)

    save_st = _stats(save_lat)
    wal_path = db_path.with_name(db_path.name + "-wal")
    scenarios.append(
        {
            "probe": 3,
            "name": "save_memory_defer_expensive",
            "n": n_runs,
            "warmup": warmup,
            **save_st,
            "rss_mb": _rss_mb(),
            "sql_writes": 0,
            "db_bytes": db_path.stat().st_size,
            "wal_bytes": wal_path.stat().st_size if wal_path.exists() else 0,
            "recall_at_10": None,
            "eqp_regressions": [],
        }
    )

    # Isolated journal enqueue + drain measurement.
    init_journal_db(journal_path)
    for i in range(warmup):
        req = SaveRequest(
            content=f"Journal warmup {i}",
            category="lessons",
            title_slug=f"perf-jwarmup-{i}",
            tags=["perf"],
            importance=3,
            safety_wiring=False,
            db_path=str(db_path),
            defer_expensive=True,
        )
        enqueue_write(journal_path, req, "perf-bench")
    enq_lat: list[float] = []
    for i in range(n_runs):
        req = SaveRequest(
            content=f"Journal bench entry {i}: isolated enqueue test",
            category="lessons",
            title_slug=f"perf-j-{i}",
            tags=["perf"],
            importance=3,
            safety_wiring=False,
            db_path=str(db_path),
            defer_expensive=True,
        )
        t0 = time.perf_counter()
        enqueue_write(journal_path, req, "perf-bench")
        enq_lat.append((time.perf_counter() - t0) * 1000.0)

    t_drain = time.perf_counter()
    drained_total = 0
    # Prevent agent_context.init_agent() inside materialize_journal_entry() from
    # writing perf-bench into get_config().db_path (live DB isolation guard).
    import agent_context as _agent_ctx
    from unittest.mock import patch as _mock_patch

    with (
        contextlib.redirect_stdout(io.StringIO()),
        _mock_patch.object(_agent_ctx, "_persist_agent_registration", lambda *a, **k: None),
        _mock_patch.object(_agent_ctx, "_auto_register_rbac_principal", lambda *a, **k: None),
    ):
        while True:
            batch = _drain_once(p3_dir, journal_path, batch_size=50)
            drained_total += batch
            if batch == 0:
                break
    drain_elapsed_s = max(time.perf_counter() - t_drain, 1e-6)
    drain_ops_s = round(drained_total / drain_elapsed_s, 2)
    enq_st = _stats(enq_lat)
    j_bytes = journal_path.stat().st_size if journal_path.exists() else 0
    scenarios.append(
        {
            "probe": 3,
            "name": "save_memory_journal_enqueue",
            "n": n_runs,
            "warmup": warmup,
            **enq_st,
            "rss_mb": _rss_mb(),
            "sql_writes": 0,
            "db_bytes": j_bytes,
            "wal_bytes": 0,
            "recall_at_10": None,
            "eqp_regressions": [],
            "drain_entries": drained_total,
            "drain_elapsed_s": round(drain_elapsed_s, 4),
            "drain_ops_per_sec": drain_ops_s,
        }
    )

    return {
        "scenarios": scenarios,
        "details": {
            "save_p50_ms": save_st["p50_ms"],
            "journal_enqueue_p50_ms": enq_st["p50_ms"],
            "journal_drained": drained_total,
            "journal_drain_ops_per_sec": drain_ops_s,
            "journal_bytes": j_bytes,
        },
    }


def _run_probe_4(snap_db: Path) -> dict[str, Any]:
    """Vector index health metadata, blob size, rebuild readiness, and honest FTS recall."""
    from cron.cron_repair_unindexed import inspect_vec_index_health
    from search.orchestrator import search_memories

    con = sqlite3.connect(f"file:{snap_db}?mode=ro", uri=True)
    try:
        health = inspect_vec_index_health(con)
        blob_bytes = 0
        emb_count = 0
        try:
            row = con.execute("SELECT length(index_blob) FROM memory_vec_idx WHERE id = 1").fetchone()
            if row and row[0]:
                blob_bytes = int(row[0])
        except sqlite3.OperationalError:
            pass
        try:
            emb_count = int(con.execute("SELECT COUNT(*) FROM memory_embeddings").fetchone()[0])
        except sqlite3.OperationalError:
            pass

        # Deterministic self-consistency FTS retrieval probe (no overfit solvers).
        candidates = con.execute(
            "SELECT id, content FROM memories "
            "WHERE deleted_at IS NULL AND length(content) > 80 "
            "ORDER BY id LIMIT 100"
        ).fetchall()
    finally:
        con.close()

    golden: list[tuple[str, str]] = []
    for nid, content in candidates:
        words = [
            w.strip(".,:;()[]{}'\"`#*")
            for w in content.split()
            if len(w.strip(".,:;()[]{}'\"`#*")) >= 5
        ]
        # Pick 4 distinctive body words (skip markdown boilerplate).
        picked = [w for w in words if w.isalpha()][:4]
        if len(picked) >= 3:
            golden.append((nid, " ".join(picked)))
        if len(golden) >= 10:
            break

    hits_1 = hits_5 = hits_10 = 0
    rr_sum = 0.0
    latencies: list[float] = []
    for target_id, query in golden:
        t0 = time.perf_counter()
        with contextlib.redirect_stdout(io.StringIO()):
            res = search_memories(
                db_path=snap_db,
                query=query,
                limit=10,
                mode="fts",
                light=True,
                synthesize=False,
            )
        latencies.append((time.perf_counter() - t0) * 1000.0)
        ids = [r.get("id") for r in res.get("results", [])]
        if target_id in ids:
            rank = ids.index(target_id) + 1
            if rank <= 1:
                hits_1 += 1
            if rank <= 5:
                hits_5 += 1
            if rank <= 10:
                hits_10 += 1
            rr_sum += 1.0 / rank

    denom = max(len(golden), 1)
    recall_1 = round(hits_1 / denom, 4)
    recall_5 = round(hits_5 / denom, 4)
    recall_10 = round(hits_10 / denom, 4)
    mrr = round(rr_sum / denom, 4)

    has_real_encoder = any(
        bool(importlib.util.find_spec(pkg))
        for pkg in ("model2vec", "sentence_transformers", "torch")
    )
    rebuild_status = (
        "encoder_available_not_executed_in_baseline"
        if has_real_encoder
        else "skipped_no_real_encoder_installed"
    )
    scenario = {
        "probe": 4,
        "name": "vec_health_and_fts_recall",
        "n": len(golden),
        "warmup": 0,
        **_stats(latencies),
        "rss_mb": _rss_mb(),
        "sql_writes": 0,
        "db_bytes": blob_bytes,
        "wal_bytes": 0,
        "recall_at_1": recall_1,
        "recall_at_5": recall_5,
        "recall_at_10": recall_10,
        "mrr": mrr,
        "retrieval_mode": "fts_self_consistency_probe",
        "eqp_regressions": [],
        "vec_healthy": health["healthy"],
        "vec_reasons": health["reasons"],
        "rebuild_status": rebuild_status,
    }
    return {
        "scenarios": [scenario],
        "details": {
            "vec_index_health": health,
            "memory_embeddings_count": emb_count,
            "index_blob_bytes": blob_bytes,
            "rebuild_status": rebuild_status,
            "has_real_encoder": has_real_encoder,
            "fts_recall": {
                "queries": len(golden),
                "recall_at_1": recall_1,
                "recall_at_5": recall_5,
                "recall_at_10": recall_10,
                "mrr": mrr,
                "note": "Deterministic FTS self-consistency probe (synthesize=False), not semantic benchmark.",
            },
        },
    }


def _run_probe_5() -> dict[str, Any]:
    """Strict read-only SQLite footprint, WAL, freelist, and top-table bloat audit."""
    dbs: dict[str, Any] = {}
    scenarios: list[dict[str, Any]] = []
    for path in PROBE5_TARGETS:
        if not path.exists():
            continue
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=15.0)
        try:
            pc = int(con.execute("PRAGMA page_count").fetchone()[0])
            fc = int(con.execute("PRAGMA freelist_count").fetchone()[0])
            table_count = int(
                con.execute(
                    "SELECT COUNT(*) FROM sqlite_master WHERE type='table'"
                ).fetchone()[0]
            )
            idx_count = int(
                con.execute(
                    "SELECT COUNT(*) FROM sqlite_master WHERE type='index'"
                ).fetchone()[0]
            )
            has_stat1 = bool(
                con.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='sqlite_stat1'"
                ).fetchone()
            )
            stat1_rows = (
                int(con.execute("SELECT COUNT(*) FROM sqlite_stat1").fetchone()[0])
                if has_stat1
                else 0
            )
            journal_statuses: dict[str, int] = {}
            has_journal_tbl = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='write_journal'"
            ).fetchone()
            if has_journal_tbl:
                for st_name, cnt in con.execute(
                    "SELECT status, COUNT(*) FROM write_journal GROUP BY status"
                ).fetchall():
                    journal_statuses[str(st_name)] = int(cnt)
            top_tables: list[dict[str, Any]] = []
            try:
                for tname, tbytes in con.execute(
                    "SELECT name, SUM(pgsize) AS bytes FROM dbstat "
                    "GROUP BY name ORDER BY bytes DESC LIMIT 10"
                ).fetchall():
                    top_tables.append({"name": str(tname), "bytes": int(tbytes)})
            except sqlite3.OperationalError:
                pass
        finally:
            con.close()

        wal_path = path.with_name(path.name + "-wal")
        size_b = path.stat().st_size
        wal_b = wal_path.stat().st_size if wal_path.exists() else 0
        freelist_pct = round(100.0 * fc / max(pc, 1), 2)
        key = str(path)
        if path.parent == DATA_DIR:
            key = f"data/{path.name}"
        elif path == REPO_ROOT / "memory" / "memory.db":
            key = "repo/memory/memory.db"
        dbs[key] = {
            "path": str(path),
            "size_bytes": size_b,
            "size_mb": round(size_b / 1048576.0, 2),
            "wal_bytes": wal_b,
            "page_count": pc,
            "freelist_count": fc,
            "freelist_pct": freelist_pct,
            "table_count": table_count,
            "index_count": idx_count,
            "has_sqlite_stat1": has_stat1,
            "sqlite_stat1_rows": stat1_rows,
            "journal_statuses": journal_statuses,
            "top_tables": top_tables,
        }
        scenarios.append(
            {
                "probe": 5,
                "name": f"footprint_{key.replace('/', '_')}",
                "n": 1,
                "warmup": 0,
                "p50_ms": 0.0,
                "p95_ms": 0.0,
                "p99_ms": 0.0,
                "mean_ms": 0.0,
                "stddev_ms": 0.0,
                "rss_mb": _rss_mb(),
                "sql_writes": 0,
                "db_bytes": size_b,
                "wal_bytes": wal_b,
                "recall_at_10": None,
                "eqp_regressions": [],
                "freelist_pct": freelist_pct,
                "table_count": table_count,
                "index_count": idx_count,
                "sqlite_stat1_rows": stat1_rows,
            }
        )
    return {"scenarios": scenarios, "details": dbs}


def _time_command(cmd: list[str], runs: int = 1) -> dict[str, Any]:
    times_ms: list[float] = []
    last_rc = 0
    last_out_lines = 0
    for _ in range(runs):
        t0 = time.perf_counter()
        proc = subprocess.run(
            cmd,
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=600,
        )
        times_ms.append((time.perf_counter() - t0) * 1000.0)
        last_rc = proc.returncode
        last_out_lines = len((proc.stdout + proc.stderr).splitlines())
    return {
        "cmd": " ".join(cmd),
        "runs": runs,
        "exit_code": last_rc,
        "output_lines": last_out_lines,
        **_stats(times_ms),
    }


def _run_probe_6(include_pytest: bool = False) -> dict[str, Any]:
    """Static gate timings (ruff, mypy) plus optional pytest timings."""
    scenarios: list[dict[str, Any]] = []
    details: dict[str, Any] = {}

    ruff_bin = REPO_ROOT / "venv" / "bin" / "ruff"
    mypy_bin = REPO_ROOT / "venv" / "bin" / "mypy"

    if ruff_bin.exists():
        res = _time_command(
            [str(ruff_bin), "check", ".", "--select", "E722,F821", "--config", "pyproject.toml"],
            runs=3,
        )
        details["ruff_e722_f821"] = res
        scenarios.append(
            {
                "probe": 6,
                "name": "ruff_e722_f821",
                "n": 3,
                "warmup": 0,
                "p50_ms": res["p50_ms"],
                "p95_ms": res["p95_ms"],
                "p99_ms": res["p99_ms"],
                "mean_ms": res["mean_ms"],
                "stddev_ms": res["stddev_ms"],
                "rss_mb": _rss_mb(),
                "sql_writes": 0,
                "db_bytes": 0,
                "wal_bytes": 0,
                "recall_at_10": None,
                "eqp_regressions": [],
                "exit_code": res["exit_code"],
            }
        )

    if mypy_bin.exists():
        res = _time_command(
            [str(mypy_bin), "--config-file", "pyproject.toml"],
            runs=1,
        )
        details["mypy"] = res
        scenarios.append(
            {
                "probe": 6,
                "name": "mypy",
                "n": 1,
                "warmup": 0,
                "p50_ms": res["p50_ms"],
                "p95_ms": res["p95_ms"],
                "p99_ms": res["p99_ms"],
                "mean_ms": res["mean_ms"],
                "stddev_ms": res["stddev_ms"],
                "rss_mb": _rss_mb(),
                "sql_writes": 0,
                "db_bytes": 0,
                "wal_bytes": 0,
                "recall_at_10": None,
                "eqp_regressions": [],
                "exit_code": res["exit_code"],
            }
        )

    if include_pytest:
        scoped_cmd = [
            sys.executable,
            "-m",
            "pytest",
            "eval/test_rule_enforcement.py",
            "eval/test_migrations_forward_rollback.py",
            "tests/",
            "-q",
        ]
        res = _time_command(scoped_cmd, runs=1)
        details["pytest_scoped"] = res
        scenarios.append(
            {
                "probe": 6,
                "name": "pytest_scoped",
                "n": 1,
                "warmup": 0,
                "p50_ms": res["p50_ms"],
                "p95_ms": res["p95_ms"],
                "p99_ms": res["p99_ms"],
                "mean_ms": res["mean_ms"],
                "stddev_ms": res["stddev_ms"],
                "rss_mb": _rss_mb(),
                "sql_writes": 0,
                "db_bytes": 0,
                "wal_bytes": 0,
                "recall_at_10": None,
                "eqp_regressions": [],
                "exit_code": res["exit_code"],
            }
        )
    else:
        details["pytest_status"] = "skipped_wave0a_latch"
        scenarios.append(
            {
                "probe": 6,
                "name": "pytest_suite",
                "n": 0,
                "warmup": 0,
                "p50_ms": None,
                "p95_ms": None,
                "p99_ms": None,
                "mean_ms": None,
                "stddev_ms": None,
                "rss_mb": _rss_mb(),
                "sql_writes": 0,
                "db_bytes": 0,
                "wal_bytes": 0,
                "recall_at_10": None,
                "eqp_regressions": [],
                "status": "skipped_wave0a_latch",
            }
        )

    return {"scenarios": scenarios, "details": details}


def _parse_probes(spec: str) -> list[int]:
    if spec.strip().lower() == "all":
        return [1, 2, 3, 4, 5, 6]
    out: list[int] = []
    for part in spec.split(","):
        val = int(part.strip())
        if val < 1 or val > 6:
            raise ValueError(f"Probe must be in 1..6, got {val}")
        if val not in out:
            out.append(val)
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="agentic-memory 6-probe perf harness")
    parser.add_argument(
        "--probe",
        default="all",
        help="Probe selector: all or comma-separated 1..6 (default: all)",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="Optional source DB path to snapshot (default: live data/memory.db, fallback synthetic)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON strictly on stdout",
    )
    parser.add_argument(
        "--include-pytest",
        action="store_true",
        help="Include pytest wall-clock check inside Probe 6",
    )
    parser.add_argument(
        "--keep-snapshot",
        action="store_true",
        help="Retain /tmp/perf-bench/<run-id>/ after completion",
    )
    args = parser.parse_args()

    probes = _parse_probes(args.probe)
    run_id = dt.datetime.now(dt.timezone.utc).strftime("run-%Y%m%dT%H%M%SZ")
    run_dir = PERF_TMP_ROOT / run_id
    source_db = args.db if args.db is not None else (DEFAULT_LIVE_DB if DEFAULT_LIVE_DB.exists() else None)
    live_before = _file_fingerprint(DEFAULT_LIVE_DB)

    snap_db: Path | None = None
    corpus_sha = ""
    corpus_source = "none"
    need_snapshot = any(p in probes for p in (2, 4))
    if need_snapshot:
        snap_db, corpus_sha, corpus_source = _snapshot_or_synthetic_db(source_db, run_dir)

    git_sha, dirty = _git_info()
    scenarios: list[dict[str, Any]] = []
    probe_details: dict[str, Any] = {}

    try:
        if 1 in probes:
            res = _run_probe_1()
            scenarios.extend(res["scenarios"])
            probe_details["probe_1"] = res["details"]
        if 2 in probes and snap_db is not None:
            res = _run_probe_2(snap_db)
            scenarios.extend(res["scenarios"])
            probe_details["probe_2"] = res["details"]
        if 3 in probes:
            res = _run_probe_3(run_dir)
            scenarios.extend(res["scenarios"])
            probe_details["probe_3"] = res["details"]
        if 4 in probes and snap_db is not None:
            res = _run_probe_4(snap_db)
            scenarios.extend(res["scenarios"])
            probe_details["probe_4"] = res["details"]
        if 5 in probes:
            res = _run_probe_5()
            scenarios.extend(res["scenarios"])
            probe_details["probe_5"] = res["details"]
        if 6 in probes:
            include_pytest = args.include_pytest or os.environ.get("PERF_BENCH_RUN_PYTEST") == "1"
            res = _run_probe_6(include_pytest=include_pytest)
            scenarios.extend(res["scenarios"])
            probe_details["probe_6"] = res["details"]
    finally:
        if not args.keep_snapshot and run_dir.exists():
            shutil.rmtree(run_dir, ignore_errors=True)

    live_after = _file_fingerprint(DEFAULT_LIVE_DB)
    payload = {
        "git_sha": git_sha,
        "dirty": dirty,
        "timestamp_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "host": f"{platform.machine()}-{platform.system()}-{platform.mac_ver()[0] or platform.release()}",
        "python_version": platform.python_version(),
        "sqlite_version": sqlite3.sqlite_version,
        "corpus_source": corpus_source,
        "corpus_sha256": corpus_sha,
        "live_db_unchanged": live_before == live_after,
        "scenarios": scenarios,
        "details": probe_details,
    }

    if args.json:
        sys.stdout.write(json.dumps(payload, indent=2) + "\n")
    else:
        print(f"perf_bench complete: sha={git_sha} dirty={dirty} live_db_unchanged={payload['live_db_unchanged']}")
        for sc in scenarios:
            print(
                f"  P{sc['probe']} {sc['name']:32s} "
                f"n={sc['n']:2d} p50={sc['p50_ms']} p95={sc['p95_ms']} "
                f"sigma={sc['stddev_ms']} rss={sc['rss_mb']}MB"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
