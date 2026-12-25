# Benchmarks

> **Status: Audit In Progress — Honest Baseline Pending**
>
> Previously published headline metrics for LongMemEval-S, "Prod Pipeline", LongMemEval-V2, LoCoMo, and BEAM have been **retracted** following the 2026-12-25 Zero-Trust SSOT Audit. Those figures were affected by cross-question `session_id` collisions (`4,168` in LongMemEval-S), `light=True` runs without cross-encoder reranking, dropped abstention (`_abs`) questions, abstention auto-passes, synthetic answer-leaking fallbacks, and permissive text scoring.

---

## Methodology Upgrade (SSOT Harness)

The unified harness ([eval/run_benchmarks.py](../../eval/run_benchmarks.py) + `eval/bench/`) now enforces:

1. **Strict Track Separation**
   - **Retrieval:** `recall_all@k`, `recall_any@k`, `ndcg@k`, `mrr`, and `precision@k` computed purely from ranked retrieved IDs with **zero solver prepends** and **zero `question_type` oracle branches**.
   - **QA:** Evaluated separately with a pinned, configured judge ([eval/eval_judge.py](../../eval/eval_judge.py)). `StubJudge` is no longer the default; missing or unparseable judge responses fail closed (`unjudged=True`, score `0.0`).
   - **Abstention:** All `_abs` questions (including all 30 LongMemEval-S `_abs` questions) are evaluated via `score_abstention(...)`, requiring an explicit abstention statement and zero hallucinated non-compliance assertions. Auto-pass logic has been removed.
2. **Zero Ingestion Collisions**
   - LongMemEval-S sessions are namespaced by `(tenant_id, question_id, session_id)` and checked with exact `COUNT(*) == expected_unique_rows`. Duplicate keys raise `ValueError`.
3. **Real & Synthetic Ingestion Modes**
   - `--ingestion-mode save_memory` routes writes through production `save.pipeline.save_memory(...)` (saga + integrity checks).
   - `--ingestion-mode fast_fixture` runs batch fixture indexing with **no `max_kg_facts=2000` silent cap** and is explicitly labeled in receipts.
   - `MEMORY_FAIL_ON_INTEGRITY_DRIFT=0` escape hatches have been removed from the harness.
4. **Content-Addressed SHA-256 Caches**
   - Prebuilt DB caches are keyed by SHA-256 of `(git_sha, SCHEMA_VERSION, model_id, chunker_cfg, ingestion_mode, tenant_id, content_hash)`.
5. **No Synthetic Answer Leakage**
   - Missing LongMemEval-V2 trajectory files fail closed with `FileNotFoundError` instead of fabricating trajectories containing ground-truth answers.
6. **Live Regression Gate**
   - [eval/regression_gate.py](../../eval/regression_gate.py) rejects replay mode from cached JSON and runs live retrieval comparisons against a versioned baseline receipt.

---

## Suite Overview (Baselines Pending Re-Run)

| Suite | Adapter | Status | Notes |
|---|---|---|---|
| **LongMemEval-S** | `LongMemEvalSAdapter` | Pending honest re-run | 500 questions (470 standard + 30 `_abs`); collision-free namespaced session IDs. |
| **LongMemEval-V2** | `LongMemEvalV2Adapter` | Blocked on raw data | Fails closed when `eval/longmemeval_v2/data/longmemeval-v2/trajectories.jsonl` is absent. |
| **LoCoMo** | `LoCoMoAdapter` | Pending honest re-run | Official `CATEGORY_MAP` verified against `eval/datasets/locomo10.json`: `1=multi-hop`, `2=temporal`, `3=open-domain`, `4=single-hop`, `5=adversarial`. |
| **BEAM** | `BEAMAdapter` | Pending honest re-run | Abstention auto-pass removed; synthetic `fact_lookup` runs labeled separately from real QA. |
| **Adversarial** | `AdversarialAdapter` | Pending honest re-run | Abstention auto-pass and `ratio >= 0.5` inflation removed. |
| **Golden** | `GoldenAdapter` | Pending honest re-run | Queries `category="all"` so heterogeneous golden memory categories are not dropped. |

---

## Running Honest Benchmarks

```bash
export KMP_DUPLICATE_LIB_OK=TRUE OMP_NUM_THREADS=1 OBJC_DISABLE_INITIALIZE_FORK_SAFETY=YES HF_HUB_OFFLINE=1

# Fast fixture mode (labeled in receipt)
./venv/bin/python eval/run_benchmarks.py --suite golden --ingestion-mode fast_fixture

# Real production write-path ingestion mode
./venv/bin/python eval/run_benchmarks.py --suite golden --ingestion-mode save_memory

# Fail-closed baseline comparison
./venv/bin/python eval/run_benchmarks.py --suite golden --compare eval/results/baseline_summary.json
```

See [docs/BENCHMARKING.md](../BENCHMARKING.md) for full harness documentation.
