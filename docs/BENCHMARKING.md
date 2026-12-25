# Unified Benchmarking Framework

> **Status: Audit In Progress — Honest Baseline Pending**
>
> All previously published headline numbers have been retracted pending honest re-runs on the hardened SSOT harness (`eval/run_benchmarks.py` + `eval/bench/`). See [docs/reference/benchmarks.md](reference/benchmarks.md) for details.

---

## 1. Quick Start

```bash
export KMP_DUPLICATE_LIB_OK=TRUE OMP_NUM_THREADS=1 OBJC_DISABLE_INITIALIZE_FORK_SAFETY=YES HF_HUB_OFFLINE=1

# Quick smoke test (10 questions per suite)
./venv/bin/python eval/run_benchmarks.py --quick

# Real production save_memory ingestion mode
./venv/bin/python eval/run_benchmarks.py --suite golden --ingestion-mode save_memory

# Fast uncapped batch fixture mode (explicitly labeled in receipt)
./venv/bin/python eval/run_benchmarks.py --suite longmemeval_s --limit 20 --ingestion-mode fast_fixture

# Fail-closed regression comparison against a versioned baseline receipt
./venv/bin/python eval/run_benchmarks.py --suite golden --compare eval/results/baseline_summary.json
```

---

## 2. Benchmark Suites

| Suite | Adapter | Dataset Source | Primary Track Metrics |
|---|---|---|---|
| **LongMemEval-S** | `LongMemEvalSAdapter` | `eval/longmemeval_s/longmemeval_s_cleaned.json` (all 500q incl. 30 `_abs`) | Retrieval: `recall_all@k`, `ndcg@k`, `mrr`; Abstention: `abstention_accuracy` |
| **LongMemEval-V2** | `LongMemEvalV2Adapter` | `eval/longmemeval_v2/data/longmemeval-v2/` (fails closed if missing) | Retrieval: `recall_all@k`, `ndcg@k`, `mrr`; Abstention: `abstention_accuracy` |
| **LoCoMo** | `LoCoMoAdapter` | `eval/datasets/locomo10.json` (`1=multi-hop, 2=temporal, 3=open-domain, 4=single-hop, 5=adversarial`) | Retrieval: `recall_all@k`, `ndcg@k`, `mrr` |
| **BEAM** | `BEAMAdapter` | `eval/datasets/beam/` (real vs synthetic explicitly labeled) | Retrieval: `recall_all@k`, `mrr`; Abstention: `abstention_accuracy` |
| **Adversarial** | `AdversarialAdapter` | Synthetic multi-track generator | Retrieval + strict `abstention_accuracy` (zero auto-pass) |
| **Golden** | `GoldenAdapter` | `eval/real_memory_golden_v2.json` | Retrieval: `recall_all@5`, `recall_all@10`, `ndcg@5`, `mrr` |

---

## 3. SSOT Architecture & Integrity Invariants

- **Collision-Free Ingestion:** Session IDs in LongMemEval-S are namespaced by `(tenant_id, question_id, session_id)`. `BenchmarkDBManager` rejects duplicate keys with `ValueError` and verifies `COUNT(*) == expected_unique_rows`.
- **Dual Explicit Ingestion Modes:**
  - `save_memory`: routes every session through `save.pipeline.save_memory(...)` (real saga/write path).
  - `fast_fixture`: batch fixture insert with `max_kg_facts=None` (no silent 2,000-fact cap), recorded in every JSON receipt.
- **Content-Addressed SHA-256 DB Caching:** Cache keys hash `(git_sha, SCHEMA_VERSION, model_id, chunker_cfg, ingestion_mode, tenant_id, content_hash)` via SHA-256. Stale caches cannot masquerade as current runs.
- **No Integrity-Drift Escape Hatches:** `eval/bench/engine.py` no longer sets `MEMORY_FAIL_ON_INTEGRITY_DRIFT=0`.
- **Fail-Closed Judging:** `eval/eval_judge.py` requires `AGENTIC_MEMORY_JUDGE_COMMAND` (no implicit pass-all `StubJudge` default). Malformed judge output fails closed (`ValueError` / `unjudged=True`, score `0.0`).
- **Live Regression Gate:** `eval/regression_gate.py` disables replay mode and runs live retrieval checks against a versioned baseline receipt.
- **Runner Consolidation:** `eval/bench/scratch/` and duplicate `eval/longmemeval_s/run_*.py` scripts have been removed. `eval/longmemeval_s/run_eval_main_pipeline.py` is retained per `AGENTS.md` Rule 25.

---

## 4. Honesty & Rule Tests

```bash
export KMP_DUPLICATE_LIB_OK=TRUE OMP_NUM_THREADS=1 OBJC_DISABLE_INITIALIZE_FORK_SAFETY=YES HF_HUB_OFFLINE=1
./venv/bin/python -m pytest eval/test_bench_honesty.py eval/test_bench_engine.py eval/test_rule_enforcement.py -q
```
