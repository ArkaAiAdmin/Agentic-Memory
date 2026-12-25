"""Unit tests for the LongMemEval-V2 benchmark evaluation runner and adapter."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

from eval.bench.adapters.longmemeval_v2 import LongMemEvalV2Adapter, _extract_axtree_snippets, _build_trajectory_summary, _build_step_facts
from eval.longmemeval_v2_eval import (
    extract_boxed_answer,
    mc_choice_match,
    norm_phrase_set_match,
    norm_phrase_set_match_ordered,
    load_dataset,
    build_or_load_db,
    run_evaluation,
)


def test_extract_axtree_snippets():
    raw_ax = """
    [a10] heading 'ServiceNow Portal'
    [a20] StaticText 'Total Incidents: 42'
    [a30] textbox 'Search catalog'
    [a40] button 'Submit'
    """
    snippets = _extract_axtree_snippets(raw_ax)
    assert "Total Incidents: 42" in snippets
    assert "Search catalog" in snippets
    assert "Submit" in snippets


def test_trajectory_summary_and_facts_builder():
    traj = {
        "id": "test_traj_001",
        "domain": "enterprise",
        "outcome": "success",
        "goal": "Reassign tickets to tier 2 engineers",
        "start_url": "https://service-now.com/nav",
        "states": [
            {
                "state_index": 0,
                "url": "https://service-now.com/incidents",
                "action": "click on incident filter",
                "thought": "Opening incident dropdown to filter open tickets.",
                "accessibility_tree": "StaticText 'Active Incidents'; button 'Filter'",
            },
            {
                "state_index": 1,
                "url": "https://service-now.com/reassign",
                "action": "select assignment group: Tier 2 Support",
                "thought": "Assigned problem tag to Tier 2 group.",
                "accessibility_tree": "StaticText 'Tier 2 Support'",
            },
        ],
    }

    summary = _build_trajectory_summary(traj)
    assert "[Trajectory test_traj_001]" in summary
    assert "Reassign tickets to tier 2 engineers" in summary
    assert "Tier 2 Support" in summary

    facts = _build_step_facts(traj)
    assert len(facts) >= 3
    assert any("Step 0 Action" in f or "Step 0" in f for f in facts)
    assert any("Tier 2 Support" in f for f in facts)


def test_norm_phrase_matching_evaluators():
    # Phrase set match (unordered)
    pred = "The open incident portal shows Incident Mobile, My Open Incidents, and Incident Portal options."
    gold = "Incident Mobile, Incident Portal, My Open Incidents"
    assert norm_phrase_set_match(pred, gold)

    # Missing phrase should fail
    incomplete_pred = "The open portal shows Incident Mobile and Incident Portal."
    assert not norm_phrase_set_match(incomplete_pred, gold)

    # Ordered phrase set match
    ordered_pred = "First navigate to Reports, then open Problems module."
    ordered_gold = "Reports;Problems"
    assert norm_phrase_set_match_ordered(ordered_pred, ordered_gold)

    reversed_pred = "First open Problems module, then view Reports."
    assert not norm_phrase_set_match_ordered(reversed_pred, ordered_gold)


def test_mc_choice_matching():
    assert mc_choice_match("\\boxed{B}", "B")
    assert mc_choice_match("Option B.", "B")
    assert mc_choice_match("Choice G", "G")
    assert not mc_choice_match("\\boxed{A}", "B")


def test_boxed_answer_extraction():
    assert extract_boxed_answer("Final decision is \\boxed{Austin, Texas} for location.") == "Austin, Texas"
    assert extract_boxed_answer("The result is \\boxed{300}") == "300"
    assert extract_boxed_answer("Plain answer without box") == "Plain answer without box"


def _write_v2_fixture(tmp_path: Path) -> tuple[Path, Path, Path]:
    questions_file = tmp_path / "questions.jsonl"
    trajectories_file = tmp_path / "trajectories.jsonl"
    haystack_file = tmp_path / "lme_v2_small.json"

    trajectories = []
    questions = []
    haystack = {}
    for i in range(5):
        tid = f"traj_{i:03d}"
        qid = f"q_{i:03d}"
        trajectories.append(
            {
                "id": tid,
                "domain": "enterprise",
                "outcome": "success",
                "goal": f"Resolve incident ticket INC-{1000 + i} for tier {i + 1} support queue",
                "start_url": f"https://service-now.example/incident/{i}",
                "states": [
                    {
                        "state_index": 0,
                        "url": f"https://service-now.example/incident/{i}/view",
                        "action": f"open incident INC-{1000 + i}",
                        "thought": f"Checking assignment group and priority status for ticket INC-{1000 + i}.",
                        "accessibility_tree": f"StaticText 'INC-{1000 + i}'; button 'Assign Tier {i + 1}'",
                    }
                ],
            }
        )
        questions.append(
            {
                "id": qid,
                "question": f"Which ticket corresponds to tier {i + 1} support queue?",
                "answer": f"INC-{1000 + i}",
                "question_type": "single-session-user",
                "domain": "enterprise",
                "environment": "servicenow",
                "eval_function": "norm_phrase_set_match",
                "evidence_trajectory_ids": [tid],
            }
        )
        haystack[qid] = [tid]

    questions_file.write_text("\n".join(json.dumps(q) for q in questions) + "\n", encoding="utf-8")
    trajectories_file.write_text("\n".join(json.dumps(t) for t in trajectories) + "\n", encoding="utf-8")
    haystack_file.write_text(json.dumps(haystack), encoding="utf-8")
    return questions_file, trajectories_file, haystack_file


def test_adapter_fails_closed_when_dataset_missing(tmp_path, monkeypatch):
    import eval.bench.adapters.longmemeval_v2 as adapter_mod

    monkeypatch.setattr(adapter_mod, "QUESTIONS_FILE", tmp_path / "missing_q.jsonl")
    monkeypatch.setattr(adapter_mod, "TRAJECTORIES_FILE", tmp_path / "missing_t.jsonl")
    adapter = LongMemEvalV2Adapter(tier="small")
    with pytest.raises(FileNotFoundError):
        adapter.load(limit=5)


def test_adapter_loading(tmp_path, monkeypatch):
    import eval.bench.adapters.longmemeval_v2 as adapter_mod

    q_file, t_file, h_file = _write_v2_fixture(tmp_path)
    monkeypatch.setattr(adapter_mod, "QUESTIONS_FILE", q_file)
    monkeypatch.setattr(adapter_mod, "TRAJECTORIES_FILE", t_file)
    monkeypatch.setattr(adapter_mod, "HAYSTACK_SMALL", h_file)

    adapter = LongMemEvalV2Adapter(tier="small")
    adapter.haystack_file = h_file
    sessions, questions = adapter.load(limit=5)
    assert len(questions) == 5
    assert len(sessions) > 0
    q0 = questions[0]
    assert q0.question_id != ""
    assert q0.query != ""
    assert q0.metadata is not None
    assert "domain" in q0.metadata


def test_quick_evaluation_run(tmp_path, monkeypatch):
    import eval.longmemeval_v2_eval as eval_mod

    q_file, t_file, h_file = _write_v2_fixture(tmp_path)
    monkeypatch.setattr(eval_mod, "QUESTIONS_FILE", q_file)
    monkeypatch.setattr(eval_mod, "TRAJECTORIES_FILE", t_file)
    monkeypatch.setattr(eval_mod, "HAYSTACK_SMALL", h_file)

    with tempfile.TemporaryDirectory() as tmpdir:
        out_dir = Path(tmpdir)
        results = run_evaluation(
            tier="small",
            domain="all",
            max_questions=3,
            use_cache_db=False,
            rebuild=True,
            light=True,
            output_path=out_dir / "test_results.json",
        )
        assert results["total_questions"] == 3
        assert "overall_accuracy" in results["macro_metrics"]
        assert len(results["results"]) == 3
        assert (out_dir / "test_results.json").exists()
