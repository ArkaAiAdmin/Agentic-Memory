# Agentic Memory Performance Ledger

> **Active Ledger:** Record every Stage 4 performance hypothesis—kept **and** reverted—as one row below alongside `scripts/perf_bench.py` probe output so discarded ideas are never re-run and no noisy complexity enters `main`.

---

## 1. Environment & Zero-Mutation Safety Protocol

### 1.1 Host & Runtime Metadata Header (Update on Hardware/Python/SQLite Upgrade)

| Field | Baseline Value (`main@8db4c57e`) | Capture Command |
|---|---|---|
| **Git SHA & Dirty Flag** | `8db4c57e` (`dirty=true`, 5 audit-preserved files) | `git rev-parse --short HEAD && git status --short \| wc -l` |
| **Hardware / OS** | Apple Silicon `arm64` · `macOS-27.3-arm64` | `uname -m && sw_vers -productVersion` |
| **Power & Thermal State** | AC power, idle CPU (<10% load before run) | `pmset -g batt \| head -n 1` |
| **Python / SQLite** | Python `3.13.18` · SQLite `3.55.0` | `./venv/bin/python -c "import sys,sqlite3; print(sys.version.split()[0], sqlite3.sqlite_version)"` |
| **ML Extras in `venv/`** | `usearch=True`, `numpy=True`, `model2vec=True` (installed concurrently in Wave 0A-1), `torch=False`, `transformers=False`, `sentence_transformers=False` | `./venv/bin/python -c "import importlib.util as u; print({m: bool(u.find_spec(m)) for m in ('usearch','numpy','model2vec','torch','transformers','spacy','lightgbm')})"` |
| **Pinned Snapshot Corpus** | Isolated copy of `data/memory.db` (`9,212` active memories, `sha256=f870488efe826669090005116a6abfe668d02dcf80bb0637c02e35894953fedd`) | `shasum -a 256 /tmp/perf-bench/corpus.db` |

### 1.2 Mandatory macOS Environment Exports (`AGENTS.md` Rules 20 & 25)

Export these variables before running **any** probe, micro-benchmark, or pytest suite:

```bash
export KMP_DUPLICATE_LIB_OK=TRUE
export OMP_NUM_THREADS=1
export OBJC_DISABLE_INITIALIZE_FORK_SAFETY=YES
export HF_HUB_OFFLINE=1
```

### 1.3 Strict Read-Only / Isolated Temp-Copy DB Rule (HARD)

1. **NEVER run write, search-telemetry, `VACUUM`, `ANALYZE`, or vector-rebuild probes against live production DBs** (`~/Library/Application Support/AgenticMemory/data/*.db` or `/Users/arka/.config/agentic-memory/memory/*.db`).
2. **Read-only footprint probes (Probe 5)** MUST open live files strictly with SQLite URI `?mode=ro&immutable=0` (`sqlite3.connect(f"file:{path}?mode=ro", uri=True)`).
3. **Interactive/mutating probes (Probes 2, 3, 4)** MUST snapshot the source DB into a fresh `/tmp/perf-bench/<run-id>/` directory via SQLite's online backup API (never raw `cp` while a WAL is live), record the snapshot SHA-256, and verify the live DB's `mtime` + size remain unchanged afterward:
   ```bash
   mkdir -p /tmp/perf-bench/baseline
   ./venv/bin/python -c '
   import sqlite3, pathlib
   src_p = pathlib.Path.home() / "Library/Application Support/AgenticMemory/data/memory.db"
   dst_p = pathlib.Path("/tmp/perf-bench/baseline/memory.db")
   src = sqlite3.connect(f"file:{src_p}?mode=ro", uri=True)
   dst = sqlite3.connect(str(dst_p))
   src.backup(dst); dst.close(); src.close()
   print("Snapshot ready:", dst_p, dst_p.stat().st_size)
   '
   ```

---

## 2. Baseline Harness Suite (6 Reproducible Probes)

Wave 0A (Lane 0A-3) ships `scripts/perf_bench.py` implementing all 6 probes under one CLI (`./venv/bin/python scripts/perf_bench.py --probe all|1|2|3|4|5|6 --db /tmp/perf-bench/baseline/memory.db --json`). Every probe below also includes an immediately runnable standalone command using existing repo modules.

### Probe 1 — Cold-Start Import + MCP/CLI Boot Latency & Peak RSS
- **Measures:** Wall-clock import latency (ms) and peak RSS (MB; note macOS `ru_maxrss` reports bytes → divide by `1024*1024`) plus `len(sys.modules)` across fresh subprocesses (`N >= 10`, after `1` warmup spawn to prime OS file-system cache).
- **Targets:** `cli`, `infra.db`, `infra.config`, `infra.api_server`, `save.pipeline`, `search.orchestrator`, `memory_mcp`.
- **Runnable Command:**
  ```bash
  for mod in cli infra.db infra.config infra.api_server save.pipeline search.orchestrator memory_mcp; do
    ./venv/bin/python -c "
  import json, resource, statistics, subprocess, sys
  times, rss, mods = [], [], []
  for i in range(11):
      out = subprocess.check_output([sys.executable, '-c',
          'import importlib, json, resource, sys, time; t0=time.perf_counter(); '
          'importlib.import_module(\"$mod\"); dt=(time.perf_counter()-t0)*1000; '
          'print(json.dumps({\"ms\":dt,\"rss_mb\":resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1048576,\"mods\":len(sys.modules)}))'
      ], text=True)
      d = json.loads(out)
      if i > 0: times.append(d['ms']); rss.append(d['rss_mb']); mods.append(d['mods'])
  print('$mod', round(statistics.median(times),2), 'ms  p95=', round(sorted(times)[-1],2), 'sigma=', round(statistics.stdev(times),2), 'rss=', round(statistics.median(rss),1), 'MB  mods=', int(statistics.median(mods)))
  "
  done
  ```

### Probe 2 — `search_memories` 14-Phase p50/p95/p99 + Phase Attribution + `EXPLAIN QUERY PLAN` Guard
- **Measures:**
  1. `search_memories` end-to-end latency (`p50`, `p95`, `p99`, `σ`) on isolated snapshot DB across a fixed 10-query set (`mode="fts"` `light=True`, `mode="fts"` `light=False`, `mode="hybrid"` cold-cache `MEMORY_CACHE=0`, and warm-cache hit path), `warmup=3`, `N=30`.
  2. Per-phase attribution (`_phase_latencies` + `get_user_profile()` isolated ms).
  3. Synchronous SQLite write count per read query (`conn.total_changes` delta — must reach `0` after `F-010`).
  4. Automated SQLite `EXPLAIN QUERY PLAN` check on the 9 hot queries (`memories` count/project filter, `splade_tokens`, `kg_edges` 1-hop, `belief_assertions`, `task_queue` pending, `saga_log` recovery, `search_phase_stats`, `memory_ctr_feedback`, `user_profile_access_log`), failing if any indexed query regresses to unexpected `SCAN` or `TEMP B-TREE`.
- **Runnable Command:**
  ```bash
  MEMORY_CACHE=0 ./venv/bin/python -c "
  import sqlite3, statistics, time
  from search.orchestrator import search_memories
  DB = '/tmp/perf-bench/baseline/memory.db'
  QS = ['sqlite lock order', 'migration rollback', 'tenant isolation', 'vector index dim', 'session handoff']
  for _ in range(3): search_memories(QS[0], db_path=DB, mode='fts', light=True, limit=5)
  lat = []
  for i in range(30):
      t0 = time.perf_counter()
      search_memories(QS[i % len(QS)], db_path=DB, mode='fts', light=True, limit=5)
      lat.append((time.perf_counter() - t0) * 1000)
  lat.sort()
  print(f'fts_light n=30 p50={statistics.median(lat):.2f}ms p95={lat[28]:.2f}ms p99={lat[29]:.2f}ms sigma={statistics.stdev(lat):.2f}ms')
  con = sqlite3.connect(f'file:{DB}?mode=ro', uri=True)
  for label, sql in [
      ('count_active', 'SELECT COUNT(*) FROM memories WHERE deleted_at IS NULL'),
      ('task_pending', \"SELECT id FROM task_queue WHERE status='pending' ORDER BY priority DESC, created_at ASC LIMIT 10\"),
      ('saga_recovery', \"SELECT DISTINCT saga_id FROM saga_log WHERE status='intent'\"),
      ('belief_active', \"SELECT id FROM belief_assertions WHERE belief_status='active' ORDER BY confidence DESC LIMIT 20\"),
  ]:
      print(label, '=>', [r[3] for r in con.execute('EXPLAIN QUERY PLAN ' + sql).fetchall()])
  "
  ```

### Probe 3 — `save_memory` / `save_memory_journal` Latency & Background Worker Drain Rate
- **Measures:**
  1. Direct `save_memory(..., defer_expensive=True)` `p50/p95/p99/σ` (`N >= 30`, `warmup = 3`) in an isolated temp directory (also reuses `eval/benchmarks/bench_save.py`).
  2. CQRS `save_memory_journal(...)` enqueue `p50/p95/p99/σ` (`N >= 30`) and `background_worker` sequential drain throughput (`entries/sec`), verifying `AGENTS.md` `<200 ms` `defer_expensive=True` contract and `journal.db` post-prune footprint.
- **Runnable Command:**
  ```bash
  ./venv/bin/python eval/benchmarks/bench_save.py --sizes 100 1000 > /tmp/perf-bench/probe3-save.log 2>&1 && tail -n 25 /tmp/perf-bench/probe3-save.log
  ```

### Probe 4 — Vector Index Consistency, Rebuild Latency, Peak RSS & Honest Recall@k
- **Measures:**
  1. Integrity metadata check on `memory_vec_idx` vs `memory_embeddings` vs active `memories` (`n_vectors`, `dim`, `model_id`, blob bytes; flags `dim=128` mock corruption immediately).
  2. Isolated rebuild time (`N >= 5` on `1k` corpus or `N = 3` on `10k` snapshot copy) + peak RSS + serialized `memory_vec_idx` bytes via `rebuild_vec_index.py`.
  3. Honest deterministic retrieval quality (`recall@1`, `recall@5`, `recall@10`, `mrr`, `ndcg@10`) against pinned golden queries with zero benchmark-overfit solvers (`synthesize=False`) so no speed win hides a recall drop.
- **Runnable Command:**
  ```bash
  ./venv/bin/python -c "
  import sqlite3
  con = sqlite3.connect('file:/tmp/perf-bench/baseline/memory.db?mode=ro', uri=True)
  print('active_memories:', con.execute('SELECT COUNT(*) FROM memories WHERE deleted_at IS NULL').fetchone()[0])
  print('memory_embeddings:', con.execute('SELECT COUNT(*) FROM memory_embeddings').fetchone()[0])
  print('memory_vec_keys:', con.execute('SELECT COUNT(*) FROM memory_vec_keys').fetchone()[0])
  print('memory_vec_idx:', con.execute('SELECT n_vectors, dim, model_id, length(index_blob) FROM memory_vec_idx').fetchall())
  "
  ```

### Probe 5 — Read-Only SQLite Footprint, WAL, Freelist & Top-Table Bloat Audit
- **Measures:** Strict `?mode=ro` inspection of all live databases (`data/memory.db`, `data/journal.db`, `data/ami_memory_local.db`, `data/ami_state.db`, repo `memory/memory.db`): on-disk bytes, `-wal` bytes, freelist %, `sqlite_stat1` row count, total index count, `journal.db` row counts by `status` (vs `50 MiB` cap), and top-15 tables by `dbstat` bytes.
- **Runnable Command:**
  ```bash
  ./venv/bin/python -c "
  import pathlib, sqlite3
  data = pathlib.Path.home() / 'Library/Application Support/AgenticMemory/data'
  for p in [data/'memory.db', data/'journal.db', data/'ami_memory_local.db', data/'ami_state.db', pathlib.Path('memory/memory.db')]:
      if not p.exists(): continue
      con = sqlite3.connect(f'file:{p}?mode=ro', uri=True)
      pc = con.execute('PRAGMA page_count').fetchone()[0]
      fc = con.execute('PRAGMA freelist_count').fetchone()[0]
      idx = con.execute(\"SELECT COUNT(*) FROM sqlite_master WHERE type='index'\").fetchone()[0]
      stat1 = con.execute(\"SELECT COUNT(*) FROM sqlite_master WHERE name='sqlite_stat1'\").fetchone()[0]
      wal = p.with_name(p.name + '-wal').stat().st_size if p.with_name(p.name + '-wal').exists() else 0
      print(f'{p.name:22s} size={p.stat().st_size/1048576:6.2f}MB wal={wal/1024:6.1f}KB freelist={100*fc/max(pc,1):5.1f}% idx={idx:3d} stat1={stat1}')
      con.close()
  "
  ```

### Probe 6 — Scoped & Full-Suite Verify / Pytest Wall-Clock Runtime
- **Measures:** Wall-clock seconds (`N >= 5` for fast gates; `N >= 3` for full suite), exit codes, and test counts for: `ruff check`, `mypy`, `eval/test_rule_enforcement.py`, `tests/` (37 security/RPC tests), `verify.mjs --fast --affected`, and full `eval/run_full_suite.py` (`eval/` + `tests/`).
- **Runnable Command:**
  ```bash
  /usr/bin/time -p ./venv/bin/python -m pytest eval/test_rule_enforcement.py eval/test_migrations_forward_rollback.py tests/ -q > /tmp/perf-bench/probe6-scoped.log 2>&1 && tail -n 15 /tmp/perf-bench/probe6-scoped.log
  ```

### 2.1 `scripts/perf_bench.py --json` Output Contract

```json
{
  "git_sha": "8db4c57e",
  "dirty": false,
  "timestamp_utc": "2026-12-25T12:00:00Z",
  "host": "arm64-macOS",
  "python_version": "3.13.18",
  "sqlite_version": "3.55.0",
  "corpus_sha256": "<sha256>",
  "scenarios": [
    {
      "probe": 2,
      "name": "search_fts_light_cold",
      "n": 30,
      "warmup": 3,
      "p50_ms": 0.0,
      "p95_ms": 0.0,
      "p99_ms": 0.0,
      "mean_ms": 0.0,
      "stddev_ms": 0.0,
      "rss_mb": 0.0,
      "sql_writes": 0,
      "db_bytes": 0,
      "wal_bytes": 0,
      "recall_at_10": null,
      "eqp_regressions": []
    }
  ]
}
```

---

## 3. Keep / Revert Governance (`>3× σ` Noise Floor)

Every isolated performance hypothesis follows **Measure → One Hypothesis → Interleaved A/B Re-Measure → Keep or Revert**:

1. **Sample & Warmup Minimums:** Discard `>=3` warmup iterations. Collect **`N >= 30`** for query/save micro-probes (Probes 2–3), **`N >= 10`** for cold-start subprocess probes (Probe 1), and **`N >= 5`** for heavy rebuild/suite probes (Probes 4, 6; minimum `N >= 5` everywhere — never decide from `n=1`). Run `before` and `after` interleaved on the same host and AC power state to cancel thermal drift.
2. **Statistical Decision Formula:**
   $$\Delta = \text{median}(\text{after}) - \text{median}(\text{before}), \qquad \sigma = \max(\text{stddev}(\text{before}),\; \text{stddev}(\text{after}))$$
   - **KEEP** ONLY if **ALL four** hold:
     1. `$|\Delta| > 3 \times \sigma$` in the favorable direction (statistically real improvement, not thermal/scheduler noise);
     2. Zero regression on any secondary budget metric (RSS, WAL/DB size, cold-start latency, `EXPLAIN QUERY PLAN`);
     3. Retrieval quality gate passes (`recall@10`, `ndcg@10`, `mrr` `Δ >= 0.00` within noise);
     4. Security & repo rules gate passes (`eval/test_rule_enforcement.py`, tenant isolation, `mypy`, `ruff`, `make verify-rules` 100% green).
   - **REVERT IMMEDIATELY** if `$|\Delta| \le 3 \times \sigma$` (never keep neutral complexity!), if ANY primary/secondary metric worsens beyond `3 × σ`, or if ANY quality/security/Rule 1–25 check turns red.
3. **Commit & Ledger Requirement:** Every kept commit cites `Before → After (median, p95, p99, σ, RSS)` in the commit message. Every **kept AND reverted** attempt gets a row in Section 4.2 below.

---

## 4. Baseline Snapshot & Experiment Ledger Tables

### 4.1 Phase 0 Baseline Snapshot (`feat/audit-p0-safety-net@8db4c57e` — Measured `2026-12-25T07:36:58Z`)

> Source artifact: `/tmp/kernel-audit-2026-12-25/p0-baseline.json` (`live_db_unchanged=true`, `corpus_sha256=f870488efe826669090005116a6abfe668d02dcf80bb0637c02e35894953fedd`, `scenarios=23`). MiB values use `1,048,576` B/MiB (`data/memory.db` = `224,907,264 B` = `214.49 MiB` / `224.9 MB`).
> Note: During the initial Probe 3 run before guarding `agent_context.init_agent()`, `save/pipeline.py:2091` wrote `perf-bench` to live `data/memory.db` (`agent_registry_crdt`, `principals`, 3 `role_bindings` rows) despite `db_path` pointing at `/tmp/perf-bench/`; Probe 3 now patches `_persist_agent_registration` / `_auto_register_rbac_principal` and the recorded baseline run verified `live_db_unchanged=true`.

| Probe | Metric | Stage 1/2 Measured Baseline | Phase 0 Harness (`p0-baseline.json`) | Target Budget (Post-Phase 4) | Hard Fail Regression |
|---|---|---:|---:|---:|---|
| **P1** | `memory_mcp` cold-start latency (p50 / p95 / σ) | `566.6 ms` (`n=1` cold) / `399.8 ms` (warm OS cache) | `549.33 / 632.59 / 67.96 ms` (`n=10`) | `<= 200 ms` / `<= 280 ms` | `> baseline + 3σ` |
| **P1** | `memory_mcp` cold peak RSS / modules | `78.7 MB` / `796` modules | `78.20 MB` / `796` modules (`n=10`) | `<= 35 MB` / `<= 350` mods | `> baseline + 3σ` |
| **P1** | `search.orchestrator` import latency / RSS / mods | `212.0 ms` / `44.9 MB` | `247.36 ms` (p95 `361.64`, σ `59.60`) / `45.12 MB` / `378` mods | `<= 100 ms` / `<= 25 MB` | `> baseline + 3σ` |
| **P1** | `save.pipeline` / `infra.api_server` / `infra.config` / `infra.db` / `cli` p50 | — | `216.50 / 79.38 / 33.25 / 16.06 / 17.19 ms` (`n=10`) | Tracked | `> baseline + 3σ` |
| **P2** | `search_memories(mode='fts', light=True)` cold p50 / p95 / p99 / σ | `TBD (W0A)` | `0.412 / 19.332 / 24.572 / 7.401 ms` (`n=30`) | `<= 5 ms` / `<= 15 ms` / `<= 25 ms` | `> baseline + 3σ` |
| **P2** | `search_memories(mode='fts', light=False)` cold p50 / p95 / p99 / σ | — | `0.651 / 35.314 / 44.659 / 14.359 ms` (`n=30`) | Tracked | `> baseline + 3σ` |
| **P2** | `search_memories(mode='fts', light=True)` warm p50 / p95 / p99 / σ | — | `0.739 / 0.846 / 0.874 / 0.081 ms` (`n=30`) | Tracked | `> baseline + 3σ` |
| **P2** | `search_memories(mode='hybrid', light=True)` cold p50 / p95 / p99 | `8,000–23,000 ms` (`api_server.py:1292`) | `2.351 / 48.477 / 56.809 ms` (`n=30`, `HF_HUB_OFFLINE=1` fallback) | `<= 60 ms` / `<= 150 ms` / `<= 300 ms` | `> baseline + 3σ` |
| **P2** | `get_user_profile()` latency (p50 / p95 / σ) | `16.15 ms` (`n=5`) | `17.711 / 19.969 / 1.270 ms` (`n=15`) | `<= 0.10 ms` (cached) | `> 1.0 ms` |
| **P2** | Sync SQLite row writes per read search (`light=False`) | `5 commits / 40 rows` (`3.39 ms`) | `61 rows` (`search_phase_stats=6`, `memory_ctr_feedback=55`) | `0 sync commits` (async flush) | `> 0` writes on `memories` |
| **P2** | Hot-query `EXPLAIN QUERY PLAN` regressions | `9` missing covering/partial indexes; `0` `sqlite_stat1` | `5/9` flagged `SCAN`/`TEMP B-TREE`; `has_sqlite_stat1=false` | `0` unexpected `SCAN`/`TEMP B-TREE`; `stat1 > 0` | Any new `SCAN` |
| **P3** | `save_memory(defer_expensive=True)` p50 / p95 / p99 / σ | `TBD (W0A)` | `36.584 / 43.888 / 54.027 / 5.130 ms` (`n=30`) | `<= 25 ms` / `<= 80 ms` (`< 200 ms` contract) | `> 200 ms` p95 |
| **P3** | `save_memory_journal` enqueue p50 / p95 / drain rate | `TBD (W0A)` | `0.074 / 0.123 ms` (`n=30`) / `46.32 ops/s` (`33` entries, `4096 B` db) | `<= 5 ms` / `>= 200 ops/s` | `> baseline + 3σ` |
| **P4** | `memory_vec_idx` dim / coverage / FTS self-consistency `recall@10` | **BROKEN** (`dim=128`, `6,690/9,212`, `0` embeddings) | **UNHEALTHY** (`dim_mismatch:128!=768`, `count_mismatch:6690<9212`, `0` emb, `2,707,256 B` blob); FTS probe `R@1=0.40 R@5=0.90 R@10=1.00 MRR=0.631` (`n=10`, `synthesize=False`) | `dim == active model`, `100%` coverage, `Δrecall >= 0` | Any dim mismatch or recall drop |
| **P5** | `data/memory.db` on-disk size / WAL / tbl / idx / `stat1` | `224.9 MB` (`24.4 KB/mem`, `69.2%` dead) | `214.49 MiB` (`224,907,264 B`) / `297.8 KB` WAL / `105` tbl / `239` idx / `stat1=0` | `<= 100 MB` (`<= 10 KB/mem`) | `> +10%` without corpus growth |
| **P5** | `data/journal.db` idle size / tables / indexes / rows | `36.1 MB` (`34,176` `applied`, `93` tbl, `205` idx) | `34.44 MiB` (`36,114,432 B`) / `93` tbl / `205` idx / `applied=34,176` (`0.02%` free) | `<= 5 MB` (`1` tbl, `<= 3` idx) | `> 25 MB` (50% of 50 MiB cap) |
| **P5** | `data/ami_memory_local.db` size / freelist % / tbl / idx | `41.5 MB` (`65.8%` freelist) | `39.56 MiB` (`41,480,192 B`) / `65.84%` free / `31` tbl / `70` idx / `stat1=51` | `<= 15 MB` (`<= 10%` freelist) | `> 30%` freelist |
| **P5** | `data/ami_state.db` & `repo/memory/memory.db` | — | `82.02 MiB` (`6.52%` free, `stat1=61`) / `1.93 MiB` (`4,035.5 KB` WAL, `105` tbl, `238` idx) | Tracked | Split-brain growth |
| **P6** | `ruff check . --select E722,F821` / `mypy` | — | `ruff`: `24.96 ms` p50 (`rc=1`, `210` lines, `n=3`) / `mypy`: `416.93 ms` (`rc=1`, `102` lines, `n=1`) | `rc=0` for both | Any regression |
| **P6** | `eval/` + `tests/` pytest suites | `~184–240 s` (`tests/` excluded, exits `0`!) | `deferred (skipped_wave0a_latch; run with --include-pytest post-0A-2)` | `<= 45 s` (`5,936+` tests, real exit code) | `> 60 s` or any fail |

### 4.2 Stage 4 Experiment Log (Append Every Kept AND Reverted Hypothesis)

> **Clean R1 Rerun (`S2-12` Closure):** All R1 measurements below come from clean commit `8d10b830` (`dirty=false`, `live_db_unchanged=true`, `vec_healthy=true`, `corpus_sha256=43447004a10d789a08aa29070bd5cc08785416bc2f7fd2e29b83bc329b874f89`) saved to `/tmp/kernel-audit-2026-12-25/p2-r1-perf.json`, compared against `/tmp/kernel-audit-2026-12-25/p0-baseline.json` (`8db4c57e`) via `σ = max(stddev(before), stddev(after))`. Historical pre-fix `p2-perf.json` (dirty `0fed1863`, `live_db_unchanged=false`, `vec_healthy=false`, pre-DB cache leak `0.023 ms`) is superseded and no longer cited for wins.

| Date | Phase / Lane | Finding ID | Single Isolated Hypothesis (or Honest Bundle Note) | Metric: Before → After (`median`, `p95`, `σ`) | `Δ / σ` | Quality & Rule 1–25 Gate | Verdict | Commit / Notes |
|---|---|---|---|---|---:|---|---|---|
| `2026-12-25` | `P2 / 2A-1 + R1` | `F-010`, `S1-6` | Buffer search telemetry, `last_accessed`, & ARC hits onto bounded async rings; fix `MEMORY_CACHE=0` to bypass pre-DB shortcut so cold search is honest | sync SQL writes/search: `61 → 0`; `fts_light_warm` p50 `0.739 → 0.020 ms` (`p95=0.025`, `σ=0.081`); `fts_light_cold` p50 `0.412 → 2.860 ms` (`p95=3.800`, `p99=3.961`, `σ=7.401`, real uncached cold path vs earlier `0.023 ms` leak) | `-8.88×` (warm) / `+0.33×` (cold) | recall Δ=0.00 (`R@10=1.00`), Rules 1–25 green | `WIN (warm)` / `NEUTRAL (cold)` | `8d10b830` (`p2-r1-perf.json`) — zero read WAL contention |
| `2026-12-25` | `P2 / 2A-1 + R1` | `F-028`, `S1-7` | Cache `get_user_profile()` by `(db_path, inode, tenant_id, window_days, write_epoch)` with 60s TTL & invalidation | profile p50: `17.711 → 0.100 ms` (`p95=0.108`, `p99=0.111`, `σ=1.270`) | `-13.87×` | tenant isolation & recall green | `WIN` | `8d10b830` (`p2-r1-perf.json`) — `177×` faster |
| `2026-12-25` | `P2 / 2A-1 + R1` | `F-029`, `F-039` | Bundled cold-start optimizations: lazy `colbert_encoder` import, vectorized MaxSim, batch cache-miss encode | `memory_mcp` `549.328 → 242.439 ms` (`p95=245.798`, `σ=67.956`, RSS `78.20 → 78.26 MB`); `save.pipeline` `216.497 → 92.917 ms` (`p95=97.795`, `σ=22.866`); `infra.api_server` `79.379 → 33.242 ms` (`p95=33.712`, `σ=12.521`) | `-4.52×` / `-5.40×` / `-3.68×` | recall Δ=0.00, Rules 1–25 green | `WIN (bundled)` | `8d10b830` (`p2-r1-perf.json`); `search.orchestrator` (`-2.67×`), `infra.db` (`-2.64×`), `infra.config` (`-2.52×`), `cli` (`-1.33×`) below `3× σ` → logged as `NEUTRAL` |
| `2026-12-25` | `P2 / 2A-2 + R1` | `F-008`, `F-039`, `S2-6`, `S2-9` | Inode/schema-version `_pragma_cache`, `OrderedDict` pool (optimize outside lock), `ProxyConnection`, adaptive worker backoff | `save_memory(defer_expensive=True)` p50 `36.584 → 24.223 ms` (`p95=28.009`, `p99=28.430`, `σ=5.130`, `<200 ms` contract); journal enqueue `0.074 → 0.039 ms` (`p95=0.048`, `σ=0.026`); drain `46.32 → 72.51 ops/s` | `-2.41×` (save) / `-1.35×` (enqueue) | Rules 1, 2, 9, 13, 19 green | `NEUTRAL (<3× σ)` | `8d10b830` (`p2-r1-perf.json`) — retained for correctness (`S2-6`, `S2-9`, `<200 ms` contract), not claimed as `>3× σ` win |
| `2026-12-25` | `P2 / 2A-1 + R1` | `S1-6`, `S2-2` | Uncached FTS-full and hybrid search now running real `model2vec` 256-dim vector search (no silent `sentence_transformers` fallback) | `fts_full_cold` p50 `0.651 → 5.372 ms` (`p95=5.857`, `σ=14.359`); `hybrid_light_cold` p50 `2.351 → 21.188 ms` (`p95=27.907`, `σ=19.094`, RSS `184.12 → 270.78 MB` from live `model2vec`) | `+0.33×` / `+0.99×` | recall Δ=0.00 (`R@10=1.00`), `vec_healthy=true` | `NEUTRAL (honest)` | `8d10b830` (`p2-r1-perf.json`) — eliminates fake fallback / cache hit masking |
| `2026-12-25` | `P2 / 2A-2 + R1` | `F-027`, `S2-3`, `S2-11` | Migration `083`: drop redundant indexes, add 9 covering/partial/expression indexes with leading `tenant_id` on tenant-scoped tables | live `data/memory.db`: `239 → 220` idx (`-19`), `sqlite_stat1=157`. Raw `perf_bench.py` `eqp_regressions` reports 4 strings (3 `SCAN ... USING COVERING INDEX` substring matches + unscoped `belief_assertions_active` query lacking `tenant_id`); tenant-scoped `EXPLAIN QUERY PLAN` uses covering `SEARCH` with zero temp B-tree | `N/A (schema)` | Rule 4/19 roundtrip + checksum match (`83`) | `KEPT (schema)` | `8d10b830` (`p2-r1-perf.json`); follow-up: teach `perf_bench.py` tenant-scoped `belief_assertions` & covering-index `SCAN` |
| `2026-12-25` | `P2 / 2B-1 + R1` | `Gate 5A`, `Gate 6A`, `S2-2`, `S2-11` | Live DB v83 migration, tenant-leading 083 index sync, checksum repair (`83`), retention prune, `journal.db` prune, `VACUUM`, `ANALYZE`, real `model2vec` (`minishlab/potion-base-8M`, `dim=256`) rebuild + live `memory.toml` sync | `data/memory.db` `214.49 → 201.44 MiB` (`211,226,624 B`, `4.68 MiB` WAL, `0.0%` free, `stat1=157`); `data/journal.db` `34.44 → 1.25 MiB` (`0` WAL, `0.0%` free); `data/ami_memory_local.db` `39.56 → 13.02 MiB` (`0.0%` free); `data/ami_state.db` `82.02 MiB` (`6.15%` free); `memory_vec_idx` `9,213/9,213` (`dim=256`, `healthy=true` with **no env overrides**) | `N/A (disk/health)` | `memory_integrity.py` `0 critical` (90 pre-existing orphan warnings); `inspect_vec_index_health` `healthy=True` | `KEPT` | `backups/audit-2026-12-25/phase2b/` (`memory.toml.pre-r1-fix.bak`, `memory.db.pre-r1-fix.bak`) |
| `2026-12-25` | `P2 / P6` | `—` | Static checks timing (`ruff`, `mypy`) | `ruff_e722_f821`: `24.961 → 16.570 ms` (`σ=28.324`, `rc=1 → 0`); `mypy`: `416.931 → 2260.173 ms` (`n=1`, `σ=0.0`, `rc=1 → 0` — baseline aborted early on type errors) | `-0.30×` (ruff) / `N/A n=1` (mypy) | `ruff` & `mypy` exit `0` | `NEUTRAL (correctness)` | `8d10b830` (`p2-r1-perf.json`) |
| `2026-12-25` | `P3 / 3A-3` | `F-046`, `P-020` | Lazy-load `numpy` in `search/rerankers.py` (pure-Python linear percentile) + `search/scoring.py` (`_get_numpy()` + `find_spec`) | `save.pipeline`: `92.78 → 76.26 ms` (`p95=77.33`, `σ=0.88`, RSS `45.50 → 37.80 MB`, mods `398 → 310`); `search.orchestrator`: `90.45 → 73.11 ms` (`p95=77.06`, `σ=2.98`, RSS `44.75 → 36.97 MB`, mods `379 → 291`); pre-FP-001-complete `memory_mcp`: `247.44 → 228.65 ms` (RSS `78.27 → 70.83 MB`, mods `797 → 713`) | `-18.84×` (save) / `-5.83×` (search) | `percentile` matches `np.percentile` (`<1e-12`), `numpy` absent from `search.orchestrator` import | `WIN` | `feat/audit-p3-ssot-contracts` (`p3-probe1-hypA2.json`; `rerankers.py` alone was neutral `-2.47 ms`, required `scoring.py` too) |
| `2026-12-25` | `P3 / 3A-3 + R1 Fix` | `F-046`, `P-020`, `S2-P1-1`, `S2-P1-2` | PEP 562 lazy `__getattr__` + `_ensure_tools_registered()` in `memory_mcp.py` with **split honest Probe 1 reporting** (`import_stub` vs full `server_boot` after restoring complete `FP-001` dynamic discovery of all 30 `mcp_surface/mcp_*.py` modules before stripping) | `memory_mcp_import_stub`: `3.601 ms` (`p95=3.666`, `σ=0.053`, RSS `14.89 MB`, `90` mods, `n=10`); **`memory_mcp_server_boot`** (`import memory_mcp; _ = memory_mcp.mcp`): P0 `549.33 / 78.20 MB / 796 mods` → P3 R1-fix **`284.440 ms` (`p95=301.992`, `σ=8.349`, RSS `82.79 MB`, `951` mods, `n=10`)**; `save.pipeline` `82.665 ms` / `37.68 MB` / `310` mods; `search.orchestrator` `78.865 ms` / `36.92 MB` / `291` mods | `-3.90×` (server boot vs P0 `σ=67.96`; **NOT** `168.5×` — `3.60 ms` is bare PEP 562 stub only) | `eval/test_cold_start_budget.py` green (stub, server_boot, `cli.server_main`, post-boot ADMIN non-leak, `HAS_NUMPY=False`) | `WIN (stub + numpy deferral)` / `HONEST SPLIT (server boot)` | `feat/audit-p3-ssot-contracts` (`/tmp/p3-r1-fix2-probe1.json`); full 30-module `FP-001` discovery adds ~56 ms / ~12 MB / ~238 mods vs omitted-module boot (`~229 ms / 71 MB / 713 mods`) to guarantee zero ADMIN leaks |
| `2026-12-25` | `P4 / 4A+4B + R1 Fix` | `DC-001..010`, `SIMP-001..011`, `F-032`, `F-044`, `F-045`, `R1-P1-1..5`, `S2-F1..F10` | Tier A/B cuts, 13 `DC-009` root shims deleted, `kg/` → `knowledge_graph/` merge, `api_server.py` split (`6,378 → 1,440 L`), R1 remediation (dashboard auth gate, `sync_server` strip, `tab_operations` filter, `audit.py` retry deque & generation reset, 30 micro-shards w/ full-env + `conftest._TEST_ENV_VARS` isolation & parallel fallback) | `import_infra.api_server` `79.379 → 37.007 ms` (`p95=37.861`, `σ=12.521`); `import_save.pipeline` `216.497 → 80.534 ms` (`p95=81.556`, `σ=22.866`); `import_search.orchestrator` `247.358 → 76.642 ms` (`p95=78.114`, `σ=59.602`, `<3× σ` neutral vs P0 noise); `memory_mcp_server_boot` `549.33 → 274.961 ms` (`p95=281.070`, `σ=3.091`, RSS `82.96 MB`, `953` mods; `stub 5.140 ms` / `90` mods / `14.84 MB` vs P3 `3.601 ms` due to lazy-export wiring); `search_fts_light_cold` `3.212 ms` (honest uncached); `search_fts_light_warm` `0.739 → 0.021 ms` (`p95=0.025`, `σ=0.081`); `get_user_profile` `17.711 → 0.107 ms` (`p95=0.111`, `σ=1.270`); `save_memory_defer_expensive` `36.584 → 23.936 ms` (`p95=28.069`, `σ=5.130`, `<200 ms` contract); `save_memory_journal_enqueue` `0.074 → 0.042 ms` (`p95=0.050`, `σ=0.026`); `total_sync_row_writes=0`; full suite `6w` wall `269.0s → 84.3s` (`3.19×` faster wall; aggregate `790.4s → 444.3s`; `30` micro-shards, `5` isolated, `0` shard timeouts/fallbacks) | `0` regressions `>3× σ` (`-3.38×` api_server, `-5.95×` save, `-2.86×` search, `-4.04×` server_boot vs P0, `-8.86×` warm search, `-13.86×` profile) | `ruff=0`, `mypy=0` (219 files), `build_wheel=0`, `IDE=0`, `ts-sdk=0`, `cron=0`, `cfg=0`, `integrity=0 critical`; full suite `5979p 87f 91s 28e` (**`43` failing files** vs `48` pre-fix R1 and `44` P0 baseline) | `KEPT` | `feat/audit-p4-simplify-test-speed@77ed07ea` (`p4-final-perf-r1fix.json`, `corpus_sha256=c166fc3e...`, `vec_healthy=True` `9213×256`, `recall@10=1.0`, `dirty=True` solely pre-existing `eval/longmemeval_v2`, `live_db_unchanged=False` solely live daemon WAL touch during Probe 5; `perf_memories=0 / perf_agents=0 / perf_task_queue=0`). `repo/memory/memory.db` (`211.72 MiB`) is now a symlink to `data/memory.db` (unifying the `1.93 MiB` P0 split-brain DB). Pre-fix `171eae4e` had `269.0s` wall / `48` failing files (`44→48` delta now eliminated: `43 <= 44`). |

### 4.3 Phase Gate Roll-Up Summary

| Phase | Branch / Merge SHA | Baseline `p50` Search (ms) | `memory_mcp` Cold Start (ms / MB) | `data/memory.db` / `journal.db` (MiB) | Scoped Gate Runtime (s) | Full Suite Wall Time (`eval/run_full_suite.py`) | Neon R1/R2 Verdict |
|---|---|---:|---:|---:|---:|---:|---|
| **P0 Baseline** | `main@8db4c57e` (`feat/audit-p0-safety-net`) | `0.412` (`fts_light_cold`) | `549.3 / 78.2` | `214.49 / 34.44` | `—` | `deferred (W0A latch)` | Audit Baseline |
| **P0 Exit** | `fecc2c0e` | `0.412` | `549.3 / 78.2` | `214.49 / 34.44` | `—` | `—` | Closed |
| **P1 Exit** | `0fed1863` | `0.412` | `549.3 / 78.2` | `214.70 / 34.44` | `—` | `—` | Closed |
| **P2 Exit (R1)** | `feat/audit-p2-honest-bench-perf@8d10b830` | `2.860` (`fts_light_cold`, real uncached; warm `0.020`; `0` sync writes) | `242.4 / 78.3` | `201.44 / 1.25` (`9,213` real `dim=256` vecs, `vec_healthy=true`) | `24.19s` (`456` R1 tests; post-fix re-run `138` in `5.57s`) | `not re-run in R1 integration` | `PENDING R2` |
| **P3 Exit** | `feat/audit-p3-ssot-contracts` (R1 Fix 2) | `TBD` | `stub 3.60 / 14.89` (`90` mods); **`server_boot 284.44 / 82.79`** (`951` mods, full `FP-001`) | `TBD` | `TBD` | `TBD` | `PENDING R2` |
| **P4 Final** | `feat/audit-p4-simplify-test-speed@77ed07ea` (pre-fix `171eae4e`) | `3.212` (`fts_light_cold`; warm `0.021`; `0` sync writes; `save p50=23.936 / p95=28.069`) | `stub 5.14 / 14.84` (`90` mods); **`server_boot 274.96 / 82.96`** (`953` mods) | `211.72 / 1.25` (`9,213` real `dim=256` vecs, `vec_healthy=true`; `repo/memory/memory.db` symlinked to `data/memory.db`) | `ruff 17.5ms` / `mypy 2.64s` (`rc=0`, 219 files) | **`6w` wall `84.3s`** (agg `444.3s` vs `790.4s` P0; `30` micro-shards, `5` isolated, `0` timeouts; **`5979p 87f 91s 28e` / `43` failing files** vs `48` pre-fix R1 and `44` baseline) | `R1 REMEDIATED (PENDING R2)` |
