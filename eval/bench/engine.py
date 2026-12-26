"""Universal honest benchmark execution engine for agentic-memory evaluation.

Separates:
  - Retrieval metrics (recall_all@k, recall_any@k, ndcg@k, mrr, precision@k)
    with ZERO solver prepends and ZERO question_type oracle branches.
  - Abstention metrics (explicit abstention cue, zero hallucination, zero auto-pass).
  - QA metrics (explicit judge/generator only; never raw top-50 concatenation).
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
import traceback
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .adapters import ADAPTERS
from .adapters.base import BaseBenchmarkAdapter
from .db_manager import BenchmarkDBManager
from .metrics import (
    calculate_latency_stats,
    compute_retrieval_metrics,
    score_abstention,
)
from .observability import (
    format_query_progress,
    init_benchmark_stdout,
    print_stage_banner,
    print_summary_report,
    write_live_progress,
)
from .protocol import BenchmarkResult, SuiteSummary

logger = logging.getLogger(__name__)

BENCH_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_RESULTS_DIR = BENCH_ROOT / "results"


def set_benchmark_env() -> None:
    """Set macOS-safe thread/fork environment variables without disabling integrity checks."""
    os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")
    os.environ.setdefault("OMP_NUM_THREADS", "1")
    os.environ.setdefault("RAYON_NUM_THREADS", "1")
    os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
    os.environ.setdefault("MKL_NUM_THREADS", "1")
    os.environ.setdefault("VECLIB_MAXIMUM_THREADS", "1")
    os.environ.setdefault("NUMEXPR_NUM_THREADS", "1")
    os.environ.setdefault("OBJC_DISABLE_INITIALIZE_FORK_SAFETY", "YES")
    os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
    try:
        import torch

        torch.set_num_threads(1)
    except Exception as exc:
        logger.debug("torch.set_num_threads(1) skipped: %s", exc)


def _is_abstention_case(question_id: str, category: str, expected: str | None) -> bool:
    """Return True if a benchmark question expects abstention."""
    qid = (question_id or "").lower()
    cat = (category or "").lower()
    exp = (expected or "").strip().upper()
    return qid.endswith("_abs") or cat.endswith("-abs") or "abstention" in cat or exp == "ABSTAIN"


class BenchmarkHarness:
    """Central harness that runs evaluation queries against the search orchestrator."""

    def __init__(
        self,
        results_dir: Path | None = None,
        db_manager: BenchmarkDBManager | None = None,
    ) -> None:
        self.results_dir = results_dir or DEFAULT_RESULTS_DIR
        self.results_dir.mkdir(parents=True, exist_ok=True)
        self.db_manager = db_manager or BenchmarkDBManager()

    def cleanup(self) -> None:
        """Clean up temporary resources and non-cached database directories."""
        self.db_manager.cleanup_temp_dirs()

    def run_suite(
        self,
        suite_name: str,
        adapter_or_name: str | BaseBenchmarkAdapter,
        max_questions: int | None = None,
        use_cache_db: bool = True,
        force_rebuild: bool = False,
        checkpoint_interval: int = 50,
        config: dict[str, Any] | None = None,
        ingestion_mode: str = "fast_fixture",
    ) -> SuiteSummary:
        """Run a full benchmark suite end-to-end with strict metric separation."""
        init_benchmark_stdout()
        set_benchmark_env()

        if isinstance(adapter_or_name, str):
            if adapter_or_name not in ADAPTERS:
                raise ValueError(
                    f"Unknown adapter '{adapter_or_name}'. Available: {list(ADAPTERS.keys())}"
                )
            adapter = ADAPTERS[adapter_or_name]()
        else:
            adapter = adapter_or_name

        print(f"\n{'='*80}", flush=True)
        print(
            f"BENCHMARK SUITE: {suite_name.upper()} "
            f"(Adapter: {adapter.__class__.__name__}, v{adapter.version}, mode={ingestion_mode})",
            flush=True,
        )
        print(f"{'='*80}", flush=True)

        # Phase 1: Load dataset
        print_stage_banner(1, "Dataset Loading", f"Adapter={adapter.__class__.__name__}")
        t_load = time.time()
        try:
            sessions, questions = adapter.load(limit=max_questions)
            print(
                f"✓ Loaded {len(sessions)} sessions, {len(questions)} questions "
                f"in {time.time() - t_load:.2f}s",
                flush=True,
            )
        except Exception as exc:
            err_msg = (
                f"Failed to load dataset in adapter {adapter.__class__.__name__}: "
                f"{exc}\n{traceback.format_exc()}"
            )
            logger.error(err_msg)
            print(f"ERROR: {err_msg}")
            return SuiteSummary(
                suite_name=suite_name,
                dataset_version=adapter.version,
                total_questions=0,
                total_sessions_ingested=0,
                ingest_time_seconds=0.0,
                wall_time_seconds=round(time.time() - t_load, 2),
                latency_ms={},
                macro_metrics={},
                category_metrics={},
                error=err_msg,
                ingestion_mode=ingestion_mode,
            )

        if not questions:
            print("WARNING: No questions to evaluate.")
            return SuiteSummary(
                suite_name=suite_name,
                dataset_version=adapter.version,
                total_questions=0,
                total_sessions_ingested=len(sessions),
                ingest_time_seconds=0.0,
                wall_time_seconds=0.0,
                latency_ms={},
                macro_metrics={},
                category_metrics={},
                ingestion_mode=ingestion_mode,
            )

        orig_db_env = os.environ.get("MEMORY_DB_PATH")
        # Phase 2: Database Preparation & Indexing
        print_stage_banner(
            2,
            "Database Ingestion & Multi-Index Building",
            f"cache={use_cache_db}, rebuild={force_rebuild}, ingestion_mode={ingestion_mode}",
        )
        db_path, ingest_time, was_cached = self.db_manager.get_or_create_db(
            suite_name=suite_name,
            sessions=sessions,
            tenant_id=adapter.tenant_id,
            use_cache=use_cache_db,
            force_rebuild=force_rebuild,
            ingestion_mode=ingestion_mode,
        )
        os.environ["MEMORY_DB_PATH"] = str(db_path)
        print(
            f"✓ Database ready at {db_path} "
            f"(cached={was_cached}, mode={ingestion_mode}, ingest_time={ingest_time:.2f}s)",
            flush=True,
        )

        # Phase 3: Encoder Warmup
        print_stage_banner(3, "Search Pipeline Warmup", "Pre-warming dense vectors & cross-encoders")
        from search.orchestrator import search_memories
        import memory_mcp

        use_light = bool(config and config.get("light"))
        try:
            _ = search_memories(
                query="warmup query",
                db_path=db_path,
                limit=1,
                include_global=True,
                rerank=not use_light,
                light=use_light,
                tenant_id=adapter.tenant_id,
                category="all",
            )
            print("✓ Encoders pre-warmed successfully.", flush=True)
        except Exception as exc:
            logger.debug("Warmup query non-fatal exception: %s", exc)

        # Phase 4: Pure Retrieval & Honest Abstention Execution Loop
        print_stage_banner(
            4,
            "Evaluation Execution",
            f"{len(questions)} queries (no solver prepends, no oracle question_type branches)",
        )

        results: list[BenchmarkResult] = []
        latencies: list[float] = []
        per_category_scores: dict[str, list[dict[str, float]]] = {}
        per_category_acc: dict[str, list[float]] = {}
        retrieval_rows: list[dict[str, float]] = []
        abstention_rows: list[dict[str, float]] = []
        progress_file = self.results_dir / ".progress.json"
        suite_progress_file = self.results_dir / f".progress_{suite_name}.json"

        t_start_wall = time.time()
        read_conn = sqlite3.connect(str(db_path), timeout=30.0)
        checkpoint_path = self.results_dir / f"{suite_name}_checkpoint.json"

        try:
            total_q = len(questions)
            for q_idx, q in enumerate(questions, start=1):
                if hasattr(memory_mcp, "_search_cache"):
                    memory_mcp._search_cache.clear()

                t0 = time.perf_counter()
                target_tenant = q.tenant_id or adapter.tenant_id
                search_res = search_memories(
                    query=q.query,
                    db_path=db_path,
                    limit=50,
                    include_global=not bool(target_tenant),
                    rerank=not use_light,
                    light=use_light,
                    deep_rerank=False,
                    tenant_id=target_tenant,
                    as_of=q.as_of,
                    category="all",
                )

                latency_ms = (time.perf_counter() - t0) * 1000.0
                latencies.append(latency_ms)

                retrieved_items = search_res.get("results", [])
                retrieved_ids = [r["id"] for r in retrieved_items]

                top10_ids = retrieved_ids[:10]
                id_to_content: dict[str, str] = {}
                if top10_ids:
                    placeholders = ",".join("?" for _ in top10_ids)
                    rows = read_conn.execute(
                        f"SELECT id, content FROM memories WHERE id IN ({placeholders})",
                        tuple(top10_ids),
                    ).fetchall()
                    for r in rows:
                        id_to_content[r[0]] = r[1]
                retrieved_contents = [
                    id_to_content.get(mid, "") for mid in top10_ids if mid in id_to_content
                ]

                scores: dict[str, float] = {}
                is_abs = _is_abstention_case(q.question_id, q.category, q.expected_answer)
                gold_ids = set(q.gold_session_ids) if q.gold_session_ids else set()

                if is_abs:
                    # Honest abstention track: never auto-pass on missing substrings or recall@10.
                    # In retrieval-only runs without a generated answer, mark unjudged instead of scoring 0.0 blindly.
                    raw_answer = search_res.get("answer")
                    if raw_answer is None:
                        scores["abstention_unjudged"] = 1.0
                        abstention_rows.append({"unjudged": 1.0})
                        primary_score = 0.0
                    else:
                        abs_score = score_abstention(
                            str(raw_answer),
                            non_compliance_signs=q.non_compliance_signs,
                        )
                        scores["abstention_accuracy"] = abs_score
                        abstention_rows.append({"abstention_accuracy": abs_score})
                        primary_score = abs_score
                elif gold_ids:
                    # Pure retrieval track: NO solver prepends, NO question_type oracle branches.
                    r_metrics = compute_retrieval_metrics(retrieved_ids, gold_ids)
                    scores.update(r_metrics)
                    retrieval_rows.append(r_metrics)
                    primary_score = r_metrics.get("recall_all@10", r_metrics.get("mrr", 0.0))
                else:
                    primary_score = 0.0

                phase_latencies = search_res.get("phase_latencies", {})
                phase_errors_raw = search_res.get("phase_errors", {})
                if isinstance(phase_errors_raw, dict):
                    phase_errors = [f"{k}:{v}" for k, v in phase_errors_raw.items()]
                elif isinstance(phase_errors_raw, list):
                    phase_errors = [str(x) for x in phase_errors_raw]
                else:
                    phase_errors = []

                scores["primary_score"] = primary_score
                res = BenchmarkResult(
                    question_id=q.question_id,
                    category=q.category,
                    query=q.query,
                    expected=q.expected_answer,
                    retrieved_ids=retrieved_ids[:20],
                    retrieved_content=retrieved_contents[:5],
                    scores=scores,
                    latency_ms=round(latency_ms, 2),
                    phases=list(phase_latencies.keys()),
                    phase_latencies=phase_latencies,
                    phase_errors=phase_errors,
                    metadata={"is_abstention": is_abs},
                )
                results.append(res)
                per_category_scores.setdefault(q.category, []).append(scores)
                per_category_acc.setdefault(q.category, []).append(primary_score)

                running_overall = (
                    sum(sum(scs) for scs in per_category_acc.values()) / len(results)
                )
                running_type_acc = {
                    cat: sum(scs) / len(scs) if scs else 0.0
                    for cat, scs in per_category_acc.items()
                }

                line_msg = format_query_progress(
                    q_num=q_idx,
                    total_q=total_q,
                    score=primary_score,
                    latency_ms=latency_ms,
                    running_acc=running_overall,
                    category=q.category,
                    query_text=q.query,
                )
                print(line_msg, flush=True)

                for p_file in (progress_file, suite_progress_file):
                    write_live_progress(
                        progress_file=p_file,
                        q_num=q_idx,
                        total_q=total_q,
                        category=q.category,
                        question_text=q.query,
                        score=primary_score,
                        latency_ms=latency_ms,
                        running_overall=running_overall,
                        running_per_type=running_type_acc,
                        extra_fields={
                            "suite_name": suite_name,
                            "ingestion_mode": ingestion_mode,
                        },
                    )

                if checkpoint_interval > 0 and q_idx % checkpoint_interval == 0:
                    try:
                        with open(checkpoint_path, "w", encoding="utf-8") as f:
                            json.dump(
                                {
                                    "suite_name": suite_name,
                                    "completed": q_idx,
                                    "total": total_q,
                                    "results": [asdict(r) for r in results],
                                },
                                f,
                                indent=2,
                            )
                    except Exception as exc:
                        logger.debug("Failed writing checkpoint: %s", exc)
        finally:
            read_conn.close()
            if checkpoint_path.exists():
                try:
                    checkpoint_path.unlink(missing_ok=True)
                except OSError:
                    pass

        wall_time = time.time() - t_start_wall
        latency_stats = calculate_latency_stats(latencies)

        print_stage_banner(
            5,
            "Results Aggregation & Receipt Generation",
            f"{len(results)} questions analyzed",
        )

        retrieval_metrics: dict[str, float] = {}
        if retrieval_rows:
            r_keys = sorted({k for row in retrieval_rows for k in row})
            for k in r_keys:
                vals = [row[k] for row in retrieval_rows if k in row]
                retrieval_metrics[k] = round(sum(vals) / len(vals), 4) if vals else 0.0

        abstention_metrics: dict[str, float] = {}
        if abstention_rows:
            judged = [row["abstention_accuracy"] for row in abstention_rows if "abstention_accuracy" in row]
            unjudged_cnt = sum(1 for row in abstention_rows if row.get("unjudged"))
            abstention_metrics["count"] = float(len(abstention_rows))
            abstention_metrics["unjudged_count"] = float(unjudged_cnt)
            if judged:
                abstention_metrics["abstention_accuracy"] = round(sum(judged) / len(judged), 4)
            else:
                abstention_metrics["status"] = 0.0  # retrieval-only: no generator answer available

        # QA metrics are intentionally unpopulated unless a pinned generator + judge runs.
        qa_metrics: dict[str, float] = {}

        macro_metrics: dict[str, float] = {}
        macro_metrics.update(retrieval_metrics)
        if "abstention_accuracy" in abstention_metrics:
            macro_metrics["abstention_accuracy"] = abstention_metrics["abstention_accuracy"]

        category_metrics: dict[str, dict[str, float]] = {}
        for cat, score_dicts in per_category_scores.items():
            cat_summary: dict[str, float] = {}
            c_keys = sorted({k for sd in score_dicts for k in sd})
            for k in c_keys:
                vals = [sd[k] for sd in score_dicts if k in sd]
                if vals:
                    cat_summary[k] = round(sum(vals) / len(vals), 4)
            cat_summary["count"] = len(score_dicts)
            category_metrics[cat] = cat_summary

        summary = SuiteSummary(
            suite_name=suite_name,
            dataset_version=adapter.version,
            total_questions=len(results),
            total_sessions_ingested=len(sessions),
            ingest_time_seconds=ingest_time,
            wall_time_seconds=round(wall_time, 2),
            latency_ms=latency_stats,
            macro_metrics=macro_metrics,
            category_metrics=category_metrics,
            results=results,
            config=config or {},
            retrieval_metrics=retrieval_metrics,
            qa_metrics=qa_metrics,
            abstention_metrics=abstention_metrics,
            ingestion_mode=ingestion_mode,
            was_cached=was_cached,
            cache_key=self.db_manager.last_cache_key,
            git_sha=self.db_manager.last_git_sha,
            schema_version=self.db_manager.last_schema_version,
        )

        ts_str = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        out_file = self.results_dir / f"{suite_name}_{ts_str}.json"
        latest_file = self.results_dir / f"latest_{suite_name}.json"

        summary_dict = {
            "suite_name": summary.suite_name,
            "dataset_version": summary.dataset_version,
            "git_sha": summary.git_sha,
            "schema_version": summary.schema_version,
            "ingestion_mode": summary.ingestion_mode,
            "was_cached": summary.was_cached,
            "cache_key": summary.cache_key,
            "total_questions": summary.total_questions,
            "total_sessions_ingested": summary.total_sessions_ingested,
            "ingest_time_seconds": summary.ingest_time_seconds,
            "wall_time_seconds": summary.wall_time_seconds,
            "latency_ms": summary.latency_ms,
            "retrieval_metrics": summary.retrieval_metrics,
            "qa_metrics": summary.qa_metrics,
            "abstention_metrics": summary.abstention_metrics,
            "macro_metrics": summary.macro_metrics,
            "category_metrics": summary.category_metrics,
            "results": [asdict(r) for r in summary.results],
            "config": summary.config,
            "error": summary.error,
        }

        with open(out_file, "w", encoding="utf-8") as f:
            json.dump(summary_dict, f, indent=2)
        with open(latest_file, "w", encoding="utf-8") as f:
            json.dump(summary_dict, f, indent=2)

        cat_scores_simple = {
            cat: cm.get(
                "primary_score",
                cm.get("recall_all@10", cm.get("abstention_accuracy", 0.0)),
            )
            for cat, cm in category_metrics.items()
        }
        cat_counts = {cat: int(cm.get("count", 0)) for cat, cm in category_metrics.items()}
        retrieval_recalls = {
            k: v
            for k, v in retrieval_metrics.items()
            if k.startswith("recall") or k.startswith("mrr") or k.startswith("ndcg")
        }
        overall_val = retrieval_metrics.get("recall_all@10", 0.0)

        print_summary_report(
            benchmark_name=suite_name,
            total_q=summary.total_questions,
            wall_time_s=summary.wall_time_seconds,
            overall_metric=overall_val,
            metric_name="recall_all@10 (retrieval)",
            category_scores=cat_scores_simple,
            category_counts=cat_counts,
            latency_stats=latency_stats,
            retrieval_recalls=retrieval_recalls,
            output_path=latest_file,
        )
        if orig_db_env is not None:
            os.environ["MEMORY_DB_PATH"] = orig_db_env
        else:
            os.environ.pop("MEMORY_DB_PATH", None)

        return summary
