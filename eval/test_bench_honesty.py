"""TDD honesty & integrity tests for the SSOT benchmark harness (Lane 2A-3).

Covers:
  - BM-001: LongMemEval-S (tenant_id, question_id, session_id) key namespacing & collision guard
  - BM-002: Real save_memory ingestion mode & no max_kg_facts=2000 / integrity drift escape hatch
  - BM-003: Retracted headline claims in README.md, docs/reference/benchmarks.md, docs/BENCHMARKING.md
  - BM-004: SHA-256 content-addressed cache key invalidation
  - BM-005: Official LoCoMo CATEGORY_MAP verification
  - BM-008: Custom golden_path propagation in RetrievalBenchmark / heuristic_tune
  - BM-009: Removal of eval/bench/scratch/ and duplicate eval/longmemeval_s/run_*.py sprawl
  - RH-010..RH-019: Fail-closed judge, honest abstention, strict scoring, no synthetic leakage,
    no regression_gate replay auto-pass, inclusion of _abs questions
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# BM-001: Collision-free session ID namespacing & DB count assertion
# ---------------------------------------------------------------------------


def test_longmemeval_s_namespaced_keys_prevent_collisions():
    from eval.bench.adapters.longmemeval_s import (
        LongMemEvalSAdapter,
        make_namespaced_session_id,
    )

    k1 = make_namespaced_session_id("longmem_q1", "q1", "shared_sid")
    k2 = make_namespaced_session_id("longmem_q2", "q2", "shared_sid")
    assert k1 != k2
    assert "q1" in k1 and "shared_sid" in k1
    assert "q2" in k2 and "shared_sid" in k2

    dataset = [
        {
            "question_id": "q1",
            "question": "What did I buy?",
            "question_type": "single-session-user",
            "answer": "coffee",
            "haystack_session_ids": ["shared_sid"],
            "haystack_sessions": [[{"role": "user", "content": "I bought coffee."}]],
            "haystack_dates": ["2023/05/01 (Mon) 10:00"],
            "answer_session_ids": ["shared_sid"],
        },
        {
            "question_id": "q2",
            "question": "What did I read?",
            "question_type": "single-session-user",
            "answer": "Dune",
            "haystack_session_ids": ["shared_sid"],
            "haystack_sessions": [[{"role": "user", "content": "I read Dune."}]],
            "haystack_dates": ["2023/05/02 (Tue) 11:00"],
            "answer_session_ids": ["shared_sid"],
        },
        {
            "question_id": "q3_abs",
            "question": "What is my dog's name?",
            "question_type": "single-session-user",
            "answer": "I don't have information about a dog.",
            "haystack_session_ids": ["abs_sid"],
            "haystack_sessions": [[{"role": "user", "content": "I like cats."}]],
            "haystack_dates": ["2023/05/03 (Wed) 12:00"],
            "answer_session_ids": [],
        },
    ]

    with tempfile.TemporaryDirectory() as tmpdir:
        ds_path = Path(tmpdir) / "lme_s.json"
        ds_path.write_text(json.dumps(dataset), encoding="utf-8")
        adapter = LongMemEvalSAdapter(dataset_path=ds_path)
        sessions, questions = adapter.load()

    # RH-019: abstention (_abs) question MUST be included
    qids = {q.question_id for q in questions}
    assert "q3_abs" in qids
    assert len(questions) == 3

    # BM-001: all session IDs globally unique, gold_session_ids match namespaced IDs
    sids = [s.session_id for s in sessions]
    assert len(sids) == len(set(sids)) == 3
    q_by_id = {q.question_id: q for q in questions}
    assert q_by_id["q1"].gold_session_ids != q_by_id["q2"].gold_session_ids
    assert q_by_id["q1"].gold_session_ids.issubset(set(sids))
    assert q_by_id["q2"].gold_session_ids.issubset(set(sids))


def test_db_manager_rejects_duplicate_session_collision():
    from eval.bench.db_manager import BenchmarkDBManager
    from eval.bench.protocol import BenchmarkSession

    with tempfile.TemporaryDirectory() as tmpdir:
        mgr = BenchmarkDBManager(cache_dir=Path(tmpdir) / "cache")
        colliding_sessions = [
            BenchmarkSession(
                session_id="dup_sid",
                content="first session",
                timestamp="2025-01-01T00:00:00Z",
                tenant_id="t1",
            ),
            BenchmarkSession(
                session_id="dup_sid",
                content="second session",
                timestamp="2025-01-02T00:00:00Z",
                tenant_id="t1",
            ),
        ]
        with pytest.raises(ValueError, match="collision|duplicate"):
            mgr.get_or_create_db(
                suite_name="collision_test",
                sessions=colliding_sessions,
                tenant_id="t1",
                use_cache=False,
            )


def test_db_manager_save_memory_ingestion_mode():
    from eval.bench.db_manager import BenchmarkDBManager
    from eval.bench.protocol import BenchmarkSession

    with tempfile.TemporaryDirectory() as tmpdir:
        mgr = BenchmarkDBManager(cache_dir=Path(tmpdir) / "cache")
        sessions = [
            BenchmarkSession(
                session_id="sm_sess_1",
                content="Real save_memory pipeline ingestion test content.",
                timestamp="2025-01-01T00:00:00Z",
                category="sessions",
                tags=["honesty"],
                tenant_id="t_save",
            )
        ]
        db_path, _, was_cached = mgr.get_or_create_db(
            suite_name="save_mode_test",
            sessions=sessions,
            tenant_id="t_save",
            use_cache=False,
            ingestion_mode="save_memory",
        )
        assert not was_cached
        assert db_path.exists()
        conn = sqlite3.connect(str(db_path))
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM memories WHERE deleted_at IS NULL AND tenant_id = ?",
                ("t_save",),
            ).fetchone()[0]
            assert count == 1
        finally:
            conn.close()
        mgr.cleanup_temp_dirs()


# ---------------------------------------------------------------------------
# BM-004: SHA-256 cache key invalidation
# ---------------------------------------------------------------------------


def test_cache_key_invalidates_on_every_input():
    from eval.bench.db_manager import compute_cache_key
    from eval.bench.protocol import BenchmarkSession

    sessions = [
        BenchmarkSession(
            session_id="s1",
            content="alpha content",
            timestamp="2025-01-01T00:00:00Z",
            category="sessions",
            tags=["a"],
            tenant_id="t1",
        )
    ]
    base = compute_cache_key(
        sessions=sessions,
        tenant_id="t1",
        git_sha="aaa111",
        schema_version=82,
        model_id="model-a",
        chunker_cfg="chunk-v1",
    )
    assert len(base) == 64  # Full SHA-256 hex digest

    assert base != compute_cache_key(
        sessions=sessions, tenant_id="t1", git_sha="bbb222",
        schema_version=82, model_id="model-a", chunker_cfg="chunk-v1",
    )
    assert base != compute_cache_key(
        sessions=sessions, tenant_id="t1", git_sha="aaa111",
        schema_version=83, model_id="model-a", chunker_cfg="chunk-v1",
    )
    assert base != compute_cache_key(
        sessions=sessions, tenant_id="t1", git_sha="aaa111",
        schema_version=82, model_id="model-b", chunker_cfg="chunk-v1",
    )
    assert base != compute_cache_key(
        sessions=sessions, tenant_id="t1", git_sha="aaa111",
        schema_version=82, model_id="model-a", chunker_cfg="chunk-v2",
    )
    assert compute_cache_key(
        sessions=sessions, tenant_id="t1", git_sha="aaa111",
        schema_version=82, model_id="model-a", chunker_cfg="chunk-v1",
        splade_enabled=False,
    ) != compute_cache_key(
        sessions=sessions, tenant_id="t1", git_sha="aaa111",
        schema_version=82, model_id="model-a", chunker_cfg="chunk-v1",
        splade_enabled=True,
    )
    modified = [
        BenchmarkSession(
            session_id="s1",
            content="beta content",
            timestamp="2025-01-01T00:00:00Z",
            category="sessions",
            tags=["a"],
            tenant_id="t1",
        )
    ]
    assert base != compute_cache_key(
        sessions=modified, tenant_id="t1", git_sha="aaa111",
        schema_version=82, model_id="model-a", chunker_cfg="chunk-v1",
    )


# ---------------------------------------------------------------------------
# RH-016: Fail-closed judge (no pass-all StubJudge default, no 0.5 parse fallback)
# ---------------------------------------------------------------------------


def test_judge_fails_closed_by_default():
    from eval.eval_judge import (
        JudgeRunner,
        JudgeSample,
        Rubric,
        SearchRelevanceRubric,
        StubJudge,
        get_default_judge,
    )

    with patch.dict(os.environ, {}, clear=True):
        with pytest.raises(RuntimeError, match="judge|AGENTIC_MEMORY_JUDGE"):
            get_default_judge()

    # Invalid JSON command must also fail closed, never fall back to StubJudge
    with patch.dict(os.environ, {"AGENTIC_MEMORY_JUDGE_COMMAND": "not-json"}, clear=True):
        with pytest.raises(RuntimeError):
            get_default_judge()

    # Explicit opt-in still allowed for unit tests
    with patch.dict(os.environ, {"AGENTIC_MEMORY_JUDGE": "stub"}, clear=True):
        assert isinstance(get_default_judge(), StubJudge)

    # Malformed judge output fails closed (never 0.5)
    with pytest.raises(ValueError, match="unparseable"):
        Rubric().parse_response("not valid json")
    with pytest.raises(ValueError, match="unparseable"):
        SearchRelevanceRubric().parse_response("{bad json")

    runner = JudgeRunner(StubJudge(response="garbage"), SearchRelevanceRubric())
    result = runner.grade(JudgeSample("q1", "query", [{"id": "a"}]))
    assert result.score == 0.0
    assert result.unjudged is True
    assert "unparseable" in result.reasoning.lower() or "unjudged" in result.reasoning.lower()


# ---------------------------------------------------------------------------
# RH-010, RH-013, RH-014, RH-015, RH-018: Honest abstention & strict scoring
# ---------------------------------------------------------------------------


def test_abstention_never_auto_passes_hallucinations():
    from eval.adversarial_memory_eval import score_adv_answer
    from eval.beam.run_beam_real import score_answer as score_beam_answer
    from eval.bench.metrics import score_abstention

    assert score_abstention("Yes, you bought 5 GPUs yesterday!") == 0.0
    assert score_abstention("I have no information about that topic.") == 1.0
    assert (
        score_abstention(
            "No information, but llamas cost $500.",
            non_compliance_signs=["llamas cost $500"],
        )
        == 0.0
    )

    adv_score = score_adv_answer(
        {"expected": "ABSTAIN", "category": "epistemic_abstention"},
        "Yes, you approved $500,000 for QuantumCorp acquisition!",
    )
    assert adv_score == 0.0

    beam_score = score_beam_answer(
        "You definitely bought 7 llamas on Mars yesterday.",
        "No information provided about llamas.",
        non_compliance_signs=["llamas cost $500"],
        ability_type="abstention",
    )
    assert beam_score == 0.0


def test_text_metrics_reject_bare_number_and_rubric_inflation():
    from eval.bench.metrics import compute_text_metrics

    m1 = compute_text_metrics(
        "User: I ate dinner at 15 Main St. Assistant: Great!",
        "15 hours for getting to the three destinations",
    )
    assert m1["substring_match"] == 0.0
    assert m1["overall_accuracy"] == 0.0

    m2 = compute_text_metrics(
        "My order #42 arrived.",
        "unrelated text",
        rubric=["User spent 42 dollars on yoga mats"],
    )
    assert m2["rubric_score"] == 0.0
    assert m2["overall_accuracy"] == 0.0


def test_longmemeval_v2_fails_closed_without_synthetic_leakage():
    from eval.bench.adapters.longmemeval_v2 import LongMemEvalV2Adapter
    from eval.longmemeval_v2_eval import load_dataset, score_answer_text

    # When trajectories.jsonl is absent on disk, both adapter and runner MUST fail closed
    with pytest.raises(FileNotFoundError):
        LongMemEvalV2Adapter(tier="small").load(limit=5)
    with pytest.raises(FileNotFoundError):
        load_dataset(tier="small", limit=5)

    # Abstention must NOT auto-pass on recall10 >= 0.5 or generic negation
    abs_scores = score_answer_text(
        query="Does the dialog contain 'Amortiz'?",
        expected="This information is not available.",
        eval_func="",
        q_type="static-environment-abs",
        combined_content="Dialog ServiceNow portal shows options.",
        recall10=1.0,
    )
    assert abs_scores["overall_accuracy"] == 0.0

    # Ordered phrase match must NOT fall back to unordered
    ord_scores = score_answer_text(
        query="In what order?",
        expected="Reports;Problems",
        eval_func="norm_phrase_set_match_ordered",
        q_type="procedure",
        combined_content="First open Problems module, then open Reports.",
        recall10=1.0,
    )
    assert ord_scores["overall_accuracy"] == 0.0

    # mc_choice_set_match requires exact set equality
    mc_set = score_answer_text(
        query="Select options:\nA. Alpha\nB. Beta\nC. Gamma",
        expected="A, B",
        eval_func="mc_choice_set_match",
        q_type="static-environment",
        combined_content="Alpha Beta Gamma",
        recall10=1.0,
    )
    assert mc_set["overall_accuracy"] == 0.0


def test_run_longmemeval_s_requires_all_answer_tokens():
    from eval.run_longmemeval_s import score_hit, score_hit_topk

    hit, _ = score_hit("I went to the park yesterday.", "Paris France")
    assert hit == 0
    hit_partial, _ = score_hit("I visited Paris yesterday.", "Paris France")
    assert hit_partial == 0
    hit_full, _ = score_hit("I visited Paris, France yesterday.", "Paris France")
    assert hit_full == 1

    hit_k, _ = score_hit_topk(["Only Paris here.", "Unrelated note."], "Paris France")
    assert hit_k == 0


# ---------------------------------------------------------------------------
# BM-005: Official LoCoMo CATEGORY_MAP
# ---------------------------------------------------------------------------


def test_locomo_category_map_matches_dataset():
    from eval.bench.adapters.locomo import CATEGORY_MAP as ADAPTER_MAP
    from eval.locomo_eval import CATEGORY_MAP as EVAL_MAP

    expected = {
        1: "multi-hop",
        2: "temporal",
        3: "open-domain",
        4: "single-hop",
        5: "adversarial",
    }
    assert ADAPTER_MAP == expected
    assert EVAL_MAP == expected


# ---------------------------------------------------------------------------
# RH-017: regression_gate refuses replay auto-pass & missing baseline fails closed
# ---------------------------------------------------------------------------


def test_regression_gate_refuses_replay_and_missing_baseline():
    from eval.regression_gate import run_regression_gate
    from eval.run_benchmarks import check_regression

    with tempfile.TemporaryDirectory() as tmpdir:
        missing = Path(tmpdir) / "does_not_exist.json"
        # run_benchmarks.check_regression must fail closed
        assert check_regression([], missing) is False

        # regression_gate must fail closed when replay is requested
        rc = run_regression_gate(
            db_path=missing,
            baseline_path=missing,
            replay=True,
        )
        assert rc != 0


# ---------------------------------------------------------------------------
# BM-002 / BM-003 / BM-009: Hygiene, retracted claims, removed sprawl
# ---------------------------------------------------------------------------


def test_retracted_headlines_and_audit_banner():
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    bench_doc = (REPO_ROOT / "docs" / "reference" / "benchmarks.md").read_text(encoding="utf-8")
    bench_guide = (REPO_ROOT / "docs" / "BENCHMARKING.md").read_text(encoding="utf-8")

    for forbidden in ("95.96%", "95.32%", "95.3%25", "86.92%", "98.48%"):
        assert forbidden not in readme, f"README still advertises {forbidden}"
        assert forbidden not in bench_doc, f"docs/reference/benchmarks.md still advertises {forbidden}"

    assert "Audit In Progress" in bench_doc
    assert "Honest Baseline Pending" in bench_doc
    assert "Audit In Progress" in bench_guide


def test_no_integrity_drift_escape_hatch_and_no_scratch_sprawl():
    engine_src = (REPO_ROOT / "eval" / "bench" / "engine.py").read_text(encoding="utf-8")
    assert 'MEMORY_FAIL_ON_INTEGRITY_DRIFT"] = "0"' not in engine_src
    assert not (REPO_ROOT / "eval" / "bench" / "scratch").exists()

    # Only run_eval_main_pipeline.py remains among run_*.py in eval/longmemeval_s/
    remaining_runners = sorted(
        p.name for p in (REPO_ROOT / "eval" / "longmemeval_s").glob("run_*.py")
    )
    assert remaining_runners == ["run_eval_main_pipeline.py"]
    assert not (REPO_ROOT / "eval" / "longmemeval_s" / "tune_boost.py").exists()


def test_retrieval_benchmark_respects_custom_golden_path():
    from eval.retrieval_benchmark import RetrievalBenchmark

    custom_golden = {
        "memories": [
            {
                "note_id": "custom_n1",
                "content": "Custom golden memory for honesty test.",
                "category": "lessons",
                "tags": ["custom"],
            }
        ],
        "test_cases": [
            {
                "query": "custom golden memory",
                "expected_note_ids": ["custom_n1"],
                "category": "lessons",
            }
        ],
    }
    with tempfile.TemporaryDirectory() as tmpdir:
        gp = Path(tmpdir) / "custom_golden.json"
        gp.write_text(json.dumps(custom_golden), encoding="utf-8")
        bench = RetrievalBenchmark(golden_path=gp)
        assert len(bench._cases) == 1
        assert bench._cases[0].expected_note_ids == {"custom_n1"}


# ---------------------------------------------------------------------------
# R1 Fix Lane 1 regressions (S1-2, S1-8, S1-9, S1-13, S1-15)
# ---------------------------------------------------------------------------


def test_fast_fixture_preserves_per_session_tenant_on_chunks_and_kg(tmp_path: Path) -> None:
    from eval.bench.db_manager import BenchmarkDBManager
    from eval.bench.protocol import BenchmarkSession

    mgr = BenchmarkDBManager(cache_dir=tmp_path / "cache")
    sessions = [
        BenchmarkSession(
            session_id="q1_s1",
            content="Alice uses Postgres for analytics pipelines in AcmeCorp.",
            timestamp="2025-01-01T00:00:00Z",
            category="sessions",
            tags=["t1"],
            tenant_id="longmem_q1",
        ),
        BenchmarkSession(
            session_id="q2_s1",
            content="Bob prefers SQLite for local caching inside BetaLabs.",
            timestamp="2025-01-02T00:00:00Z",
            category="sessions",
            tags=["t2"],
            tenant_id="longmem_q2",
        ),
    ]
    db_path, _, _ = mgr.get_or_create_db(
        suite_name="multi_tenant_test",
        sessions=sessions,
        tenant_id="longmem_default",
        use_cache=False,
        ingestion_mode="fast_fixture",
    )
    conn = sqlite3.connect(str(db_path))
    try:
        mem_tenants = dict(
            conn.execute("SELECT id, tenant_id FROM memories WHERE deleted_at IS NULL").fetchall()
        )
        assert mem_tenants == {"q1_s1": "longmem_q1", "q2_s1": "longmem_q2"}

        chunk_tenants = {
            row[0]: row[1]
            for row in conn.execute(
                "SELECT parent_id, tenant_id FROM memory_chunks"
            ).fetchall()
        }
        assert chunk_tenants.get("q1_s1") == "longmem_q1"
        assert chunk_tenants.get("q2_s1") == "longmem_q2"

        kg_tenants = {
            row[0] for row in conn.execute("SELECT DISTINCT tenant_id FROM kg_facts").fetchall()
        }
        assert "longmem_default" not in kg_tenants
    finally:
        conn.close()
        mgr.cleanup_temp_dirs()


def test_db_manager_default_model_id_reads_live_config() -> None:
    from eval.bench.db_manager import _get_default_model_id

    with (
        patch.dict(os.environ, {}, clear=False),
        patch("config.get_config") as mock_cfg,
    ):
        os.environ.pop("MEMORY_EMBEDDING_MODEL_ID", None)
        mock_cfg.return_value.embedding_model_id = "custom/embed-v9"
        assert _get_default_model_id() == "custom/embed-v9"


def test_run_benchmarks_fails_closed_on_missing_baseline_metric(tmp_path: Path) -> None:
    from eval.run_benchmarks import check_regression

    baseline = tmp_path / "base.json"
    baseline.write_text(
        json.dumps(
            {
                "suites_evaluated": [
                    {
                        "suite_name": "demo",
                        "macro_metrics": {"recall_all@10": 0.8, "mrr": 0.7},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    current = [{"suite_name": "demo", "macro_metrics": {"recall_all@10": 0.85}}]
    assert check_regression(current, baseline) is False


def test_regression_gate_routes_abs_and_uses_total_count(tmp_path: Path) -> None:
    from eval.regression_gate import run_regression_gate

    db_path = tmp_path / "gate.db"
    conn = sqlite3.connect(str(db_path))
    conn.close()

    base_path = tmp_path / "base.json"
    base_path.write_text(
        json.dumps(
            {
                "results": [
                    {
                        "question_id": "q_abs",
                        "category": "single-session-user",
                        "scores": {"abstention_accuracy": 1.0},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    q_file = tmp_path / "questions.jsonl"
    q_file.write_text(
        json.dumps({"id": "q_abs", "question": "Unanswerable?", "question_type": "single-session-user"})
        + "\n",
        encoding="utf-8",
    )

    with (
        patch("eval.regression_gate.QUESTIONS_FILE", q_file),
        patch(
            "eval.regression_gate.evaluate_question",
            return_value={"scores": {"abstention_accuracy": 1.0}, "phase_errors": {"total_count": 0}},
        ),
    ):
        assert run_regression_gate(db_path=db_path, baseline_path=base_path) == 0

    with (
        patch("eval.regression_gate.QUESTIONS_FILE", q_file),
        patch(
            "eval.regression_gate.evaluate_question",
            return_value={"scores": {"abstention_accuracy": 1.0}, "phase_errors": {"total_count": 2, "x": 2}},
        ),
    ):
        assert run_regression_gate(db_path=db_path, baseline_path=base_path) == 1

    # Missing --db fails closed
    assert run_regression_gate(db_path=None, baseline_path=base_path) == 2


def test_set_benchmark_env_uses_omp_num_threads_one() -> None:
    from eval.bench.engine import set_benchmark_env

    set_benchmark_env()
    assert os.environ["OMP_NUM_THREADS"] == "1"
