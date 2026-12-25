"""Zero-Regression Strict Live Retrieval Gate.

Evaluates benchmark questions using LIVE search execution against the golden
baseline receipt. Replay mode from cached/saved ``retrieved_ids`` is permanently
removed and fails closed.

Guarantees:
  1. Zero regressions on previously passing questions (must be 0).
  2. Fails closed when baseline, DB, questions file, or phase errors occur.
  3. Never defaults missing recall to 1.0.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

from eval.longmemeval_v2_eval import evaluate_question

REPO_ROOT = Path(__file__).resolve().parent.parent
QUESTIONS_FILE = (
    REPO_ROOT / "eval" / "longmemeval_v2" / "data" / "longmemeval-v2" / "questions.jsonl"
)
BASELINE_FILE = REPO_ROOT / "eval" / "results" / "longmemeval_v2_baseline_summary.json"


def run_regression_gate(
    db_path: Path | None = None,
    baseline_path: Path | None = None,
    verbose: bool = False,
    live: bool = True,
    replay: bool = False,
    light: bool = False,
) -> int:
    """Run live retrieval regression gate against a baseline receipt.

    Replay mode is forbidden and always returns non-zero (exit code 2).
    """
    if replay or not live:
        print(
            "Error: Replay mode from cached JSON retrieved_ids is disabled. "
            "Run live retrieval evaluation instead.",
            file=sys.stderr,
        )
        return 2

    if db_path is None:
        print(
            "Error: --db is required (legacy non-SHA-256 default DB path was removed).",
            file=sys.stderr,
        )
        return 2
    db_p = db_path
    base_p = baseline_path or BASELINE_FILE

    if not db_p.exists():
        print(f"Error: Database not found at {db_p}", file=sys.stderr)
        return 2

    if not base_p.exists():
        print(f"Error: Baseline summary not found at {base_p}", file=sys.stderr)
        return 2

    if not QUESTIONS_FILE.exists():
        print(f"Error: Questions file not found at {QUESTIONS_FILE}", file=sys.stderr)
        return 2

    with open(QUESTIONS_FILE, "r", encoding="utf-8") as f:
        q_map = {
            obj["id"]: obj
            for line in f
            if line.strip()
            for obj in [json.loads(line)]
        }

    with open(base_p, "r", encoding="utf-8") as f:
        base_data = json.load(f)

    base_results = base_data.get("results", [])
    if not base_results:
        print("Error: Baseline summary contains zero results (fail closed).", file=sys.stderr)
        return 2

    conn = sqlite3.connect(f"file:{db_p}?mode=ro", uri=True)
    gains: list[dict[str, Any]] = []
    regressions: list[dict[str, Any]] = []
    phase_error_count = 0
    total_passed = 0
    baseline_passed = 0

    try:
        print(
            f"Running live retrieval regression gate (light={light}) "
            f"across {len(base_results)} baseline questions..."
        )
        for idx, r in enumerate(base_results, 1):
            qid = r["question_id"]
            q_obj = q_map.get(qid)
            if q_obj is None:
                print(f"Error: Question {qid} missing from {QUESTIONS_FILE}", file=sys.stderr)
                return 2

            q_type = str(q_obj.get("question_type") or r.get("category") or "").lower()
            is_abs = qid.lower().endswith("_abs") or q_type.endswith("-abs") or "abstention" in q_type
            base_scores = r.get("scores", {})
            if is_abs:
                base_score = float(base_scores.get("abstention_accuracy", r.get("primary_score", 0.0)))
            elif "recall_all@10" in base_scores:
                base_score = float(base_scores["recall_all@10"])
            elif "recall@10" in base_scores:
                base_score = float(base_scores["recall@10"])
            else:
                base_score = float(r.get("primary_score", 0.0))

            base_pass = base_score >= 0.5
            if base_pass:
                baseline_passed += 1

            res = evaluate_question(q_obj, db_path=db_p, read_conn=conn, light=light)
            p_errs = res.get("phase_errors") or {}
            if isinstance(p_errs, dict):
                phase_error_count += int(p_errs.get("total_count", 0))
            elif p_errs:
                phase_error_count += len(p_errs)

            scores = res.get("scores", {})
            if is_abs:
                current_score = float(scores.get("abstention_accuracy", 0.0))
            else:
                current_score = float(
                    scores.get("recall_all@10", scores.get("recall@10", 0.0))
                )
            current_pass = current_score >= 0.5
            if current_pass:
                total_passed += 1

            if not base_pass and current_pass:
                gains.append(
                    {
                        "index": idx,
                        "question_id": qid,
                        "category": r.get("category", ""),
                        "question": q_obj.get("question", "")[:90],
                    }
                )
            elif base_pass and not current_pass:
                regressions.append(
                    {
                        "index": idx,
                        "question_id": qid,
                        "category": r.get("category", ""),
                        "question": q_obj.get("question", "")[:90],
                        "scores": scores,
                    }
                )
    finally:
        conn.close()

    print("\n" + "=" * 80)
    print("ZERO-REGRESSION LIVE RETRIEVAL GATE REPORT")
    print("=" * 80)
    print(f"Total Benchmark Questions : {len(base_results)}")
    print(
        f"Baseline Passing Questions: {baseline_passed} / {len(base_results)} "
        f"({baseline_passed / len(base_results) * 100:.2f}%)"
    )
    print(
        f"Current Passing Questions : {total_passed} / {len(base_results)} "
        f"({total_passed / len(base_results) * 100:.2f}%)"
    )
    print(f"Net Gain                  : {total_passed - baseline_passed:+d} passes")
    print(f"Phase Errors              : {phase_error_count}")
    print("-" * 80)

    if phase_error_count > 0:
        print("GATE STATUS: FAILED (Search phase errors detected)")
        return 1

    if gains:
        print(f"\n[+] GAINS ({len(gains)} questions flipped to PASS):")
        for g in gains:
            print(f"  + Q{g['index']:03d} [{g['question_id']}] ({g['category']})")
            if verbose:
                print(f"        Q: {g['question']}...")

    if regressions:
        print(f"\n[-] REGRESSIONS ({len(regressions)} questions regressed to FAIL):")
        for reg in regressions:
            print(f"  - Q{reg['index']:03d} [{reg['question_id']}] ({reg['category']})")
            if verbose:
                print(f"        Q: {reg['question']}...")
                print(f"        Scores: {reg['scores']}")
        print("\nGATE STATUS: FAILED (Regressions detected)")
        return 1

    print("\nGATE STATUS: PASSED (0 regressions confirmed via live retrieval)")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Zero-Regression Live Retrieval Gate for LongMemEval-V2"
    )
    parser.add_argument("--db", type=str, default=None, help="Path to evaluation SQLite database")
    parser.add_argument("--baseline", type=str, default=None, help="Path to golden baseline results JSON")
    parser.add_argument("--light", action="store_true", help="Explicitly run in light mode (no CE reranker)")
    parser.add_argument("-v", "--verbose", action="store_true", help="Verbose diff printing")
    args = parser.parse_args()

    db_path = Path(args.db) if args.db else None
    baseline_path = Path(args.baseline) if args.baseline else None

    rc = run_regression_gate(
        db_path=db_path,
        baseline_path=baseline_path,
        verbose=args.verbose,
        live=True,
        replay=False,
        light=args.light,
    )
    sys.exit(rc)


if __name__ == "__main__":
    main()
