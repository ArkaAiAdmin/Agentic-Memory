#!/usr/bin/env python3
"""Lightweight mutation testing for agentic-memory.

Mutates key functions in real subpackage modules inside an isolated temporary
copy of the repository (never mutating the live checkout in-place) and runs
the targeted pytest suite with macOS fork-safety/OpenMP environment variables.
Results are parsed from JUnit XML rather than fragile stdout regexes.

Usage:
    ./venv/bin/python eval/mutation_test.py [--module NAME] [--budget SECS]
"""

import argparse
import ast
import os
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

# Real canonical module paths relative to REPO_ROOT (no legacy root shims).
TARGET_MODULES: dict[str, str] = {
    "memory_common": "infra/memory_common.py",
    "save_pipeline": "save/pipeline.py",
    "search_pipeline": "search/orchestrator.py",
    "embedding_search": "infra/embedding_search.py",
    "audit": "infra/audit.py",
    "contradiction_detector": "knowledge_graph/contradiction_detector.py",
    "knowledge_graph": "knowledge_graph/__init__.py",
    "spaced_repetition": "spaced_repetition.py",
    "memory_delete": "memory_delete.py",
    "recall": "recall/recall.py",
    "consolidation": "consolidation.py",
    "backfill_all": "backfill/orchestrator.py",
    "memory_injection": "memory_injection.py",
    "cron_promote_drafts": "cron/cron_promote_drafts.py",
    "monitor_task_queue": "cron/monitor_task_queue.py",
    "fact_extract": "fact/fact_extract.py",
}

_COPY_IGNORE = shutil.ignore_patterns(
    ".git",
    "venv",
    ".venv",
    "ide",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "memory",
    "repowiki",
    "site",
    "plans",
    "paper_pipeline*",
    ".ami",
    "*.pyc",
    "longmemeval_v2",
)


def _create_isolated_workspace(source_root: Path) -> Path:
    """Copy the repository into a fresh temp directory for safe mutation."""
    sandbox = Path(tempfile.mkdtemp(prefix="ami_mutation_ws_"))
    dest = sandbox / "repo"
    shutil.copytree(source_root, dest, symlinks=True, ignore=_COPY_IGNORE)
    return dest


def _parse_junit_counts(junit_path: Path) -> tuple[int, int]:
    """Return (passed, failed_or_error) counts from a pytest JUnit XML report."""
    if not junit_path.exists():
        return 0, 1
    try:
        root = ET.parse(junit_path).getroot()
    except ET.ParseError:
        return 0, 1
    suites = [root] if root.tag == "testsuite" else list(root.findall("testsuite"))
    if not suites:
        return 0, 1
    total = 0
    failed = 0
    skipped = 0
    for suite in suites:
        total += int(suite.get("tests", 0))
        failed += int(suite.get("failures", 0)) + int(suite.get("errors", 0))
        skipped += int(suite.get("skipped", 0))
    passed = max(0, total - failed - skipped)
    return passed, failed


def mutate_number(node):
    """Change a numeric literal: 0→1, 1→0, N→N+1, N→N-1."""
    if not hasattr(node, "value") or not hasattr(node, "lineno"):
        return None
    if isinstance(node.value, bool):
        return ("bool", ast.Constant(value=not node.value))
    elif isinstance(node.value, int):
        if node.value == 0:
            return ("int", ast.Constant(value=1))
        elif node.value == 1:
            return ("int", ast.Constant(value=0))
        else:
            return ("int", ast.Constant(value=node.value + 1))
    elif isinstance(node.value, float):
        return ("float", ast.Constant(value=node.value + 1.0))
    return None


def mutate_compare(node):
    """Swap comparison operators: <→<=, >→>=, ==→!=, !=→==, <=→<, >=→>."""
    if not hasattr(node, "ops") or not node.ops or not hasattr(node, "lineno"):
        return None
    op_map = {
        ast.Lt: ast.LtE,
        ast.LtE: ast.Lt,
        ast.Gt: ast.GtE,
        ast.GtE: ast.Gt,
        ast.Eq: ast.NotEq,
        ast.NotEq: ast.Eq,
    }
    new_op = op_map.get(type(node.ops[0]))
    if new_op:
        return (
            "compare",
            ast.Compare(left=node.left, ops=[new_op()], comparators=node.comparators),
        )
    return None


def mutate_not(node):
    """Add or remove not in BoolOp or unary expressions."""
    if not hasattr(node, "lineno"):
        return None
    if (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, ast.Not)
        and hasattr(node, "operand")
    ):
        return ("not", node.operand)
    return None


def mutate_return_none(node):
    """Change return X to return None."""
    if (
        isinstance(node, ast.Return)
        and hasattr(node, "value")
        and node.value is not None
        and hasattr(node, "lineno")
    ):
        return ("return_none", ast.Return(value=ast.Constant(value=None)))
    return None


def _node_position(node):
    """Get (lineno, col_offset) for a node, used as identity."""
    return (getattr(node, "lineno", None), getattr(node, "col_offset", None))


class MutantCollector(ast.NodeTransformer):
    """Collect and apply one mutation at a time to an AST."""

    def __init__(self, source, mutators):
        self.source = source
        self.mutators = mutators
        self.mutations = []
        self._collect(ast.parse(source))

    def _collect(self, tree):
        for node in ast.walk(tree):
            for mutator in self.mutators:
                result = mutator(node)
                if result is not None:
                    mut_type, replacement = result
                    pos = _node_position(node)
                    self.mutations.append((pos, replacement, mut_type))

    def apply(self, index):
        """Return source with mutation at index applied."""
        tree = ast.parse(self.source)
        target_pos, replacement, _ = self.mutations[index]

        class Applier(ast.NodeTransformer):
            def generic_visit(self, node):
                if _node_position(node) == target_pos:
                    return ast.copy_location(replacement, node)
                return super().generic_visit(node)

        new_tree = Applier().visit(tree)
        ast.fix_missing_locations(new_tree)
        return ast.unparse(new_tree)


def _build_test_env(workspace_root: Path) -> dict[str, str]:
    """Build macOS fork-safe environment pointing at the isolated workspace."""
    env = os.environ.copy()
    env["KMP_DUPLICATE_LIB_OK"] = "TRUE"
    env["OMP_NUM_THREADS"] = "1"
    env["OPENBLAS_NUM_THREADS"] = "1"
    env["MKL_NUM_THREADS"] = "1"
    env["VECLIB_MAXIMUM_THREADS"] = "1"
    env["NUMEXPR_NUM_THREADS"] = "1"
    env["TOKENIZERS_PARALLELISM"] = "false"
    env["OBJC_DISABLE_INITIALIZE_FORK_SAFETY"] = "YES"
    env["HF_HUB_OFFLINE"] = "1"
    env["MEMORY_RERANKER_DISABLED"] = "1"
    env["PYTHONPATH"] = str(workspace_root)
    return env


def run_tests(test_files, workspace_root: Path | None = None, timeout=300):
    """Run test files in *workspace_root* and return (passed, failed, output)."""
    cwd = workspace_root or REPO_ROOT
    with tempfile.TemporaryDirectory(prefix="ami_mut_junit_") as jdir:
        junit_path = Path(jdir) / "junit.xml"
        cmd = [
            sys.executable,
            "-m",
            "pytest",
            *test_files,
            "-x",
            "-q",
            "-p",
            "no:cacheprovider",
            "--tb=line",
            "--no-header",
            f"--junit-xml={junit_path}",
        ]
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=str(cwd),
                env=_build_test_env(cwd),
            )
            output = (result.stdout or "") + (result.stderr or "")
            passed, failed = _parse_junit_counts(junit_path)
            if result.returncode != 0 and failed == 0:
                failed = 1
            return passed, failed, output
        except subprocess.TimeoutExpired:
            return 0, 1, "TIMEOUT"
        except Exception as e:
            return 0, 1, str(e)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--module", default="all", help="Module to mutate (or 'all')")
    parser.add_argument(
        "--budget", type=int, default=600, help="Time budget in seconds"
    )
    parser.add_argument(
        "--test",
        default="adversarial",
        help="Test suite: adversarial, concurrent, unit, both, all",
    )
    args = parser.parse_args()

    test_files_map = {
        "adversarial": ["eval/test_adversarial_e2e.py"],
        "concurrent": ["eval/test_concurrent.py"],
        "unit": [
            "eval/test_save_pipeline_unit.py",
            "eval/test_search_pipeline_unit.py",
            "eval/test_memory_common_unit.py",
        ],
        "unit-save": [
            "eval/test_save_pipeline_unit.py",
            "eval/test_mutation_killers.py",
        ],
        "unit-search": [
            "eval/test_search_pipeline_unit.py",
            "eval/test_mutation_killers.py",
        ],
        "unit-memory": [
            "eval/test_memory_common_unit.py",
            "eval/test_memory_common_mutation_killers.py",
        ],
        "unit-save-fast": ["eval/test_save_pipeline_unit.py"],
        "unit-search-fast": ["eval/test_search_pipeline_unit.py"],
        "unit-memory-fast": ["eval/test_memory_common_unit.py"],
        "both": ["eval/test_adversarial_e2e.py", "eval/test_concurrent.py"],
        "all": [
            "eval/test_adversarial_e2e.py",
            "eval/test_concurrent.py",
            "eval/test_save_pipeline_unit.py",
            "eval/test_search_pipeline_unit.py",
            "eval/test_memory_common_unit.py",
        ],
    }
    test_files = test_files_map[args.test]

    if args.module == "all":
        module_rel_map = TARGET_MODULES
    else:
        if args.module not in TARGET_MODULES:
            print(
                f"Unknown module: {args.module}. Available: {list(TARGET_MODULES.keys())}"
            )
            sys.exit(1)
        module_rel_map = {args.module: TARGET_MODULES[args.module]}

    # Copy repo into an isolated temporary workspace; never mutate live checkout.
    workspace = _create_isolated_workspace(REPO_ROOT)
    try:
        modules = {name: workspace / rel for name, rel in module_rel_map.items()}
        for name, mod_path in modules.items():
            if not mod_path.exists():
                print(f"FAIL: Target module '{name}' not found at {mod_path}")
                sys.exit(1)

        # First, run baseline to confirm tests pass
        print("=" * 60)
        print("BASELINE: Running tests against isolated workspace copy...")
        print("=" * 60)
        passed, failed, output = run_tests(test_files, workspace_root=workspace)
        if failed > 0:
            print(f"FAIL: Baseline tests failing ({failed} failed). Fix tests first.")
            print(output[-500:])
            sys.exit(1)
        print(f"  Baseline: {passed} passed, {failed} failed")

        t0 = time.time()
        passed, failed, _ = run_tests(test_files, workspace_root=workspace)
        baseline_time = time.time() - t0
        print(f"  Baseline time: {baseline_time:.1f}s")

        mutators = [mutate_number, mutate_compare, mutate_not, mutate_return_none]
        total_mutations = 0
        killed = 0
        survived = 0
        errors_count = 0
        survived_details = []
        start_time = time.time()

        for mod_name, mod_path in modules.items():
            if time.time() - start_time > args.budget:
                print(f"\nBudget exhausted after {args.budget}s")
                break

            original_source = mod_path.read_text(encoding="utf-8")
            collector = MutantCollector(original_source, mutators)
            n_mutations = len(collector.mutations)
            print(f"\n{'=' * 60}")
            print(f"MODULE: {mod_name} ({n_mutations} mutations found)")
            print(f"{'=' * 60}")

            est_time = (n_mutations * baseline_time) + (n_mutations * 2)
            remaining_budget = args.budget - (time.time() - start_time)
            max_mutants = min(
                n_mutations, int(remaining_budget / max(baseline_time + 2, 5))
            )
            print(
                f"  Testing {max_mutants}/{n_mutations} mutations (est {est_time:.0f}s total, budget {remaining_budget:.0f}s)"
            )

            for i in range(max_mutants):
                if time.time() - start_time > args.budget:
                    print(f"\n  Budget exhausted at mutation {i}/{max_mutants}")
                    break

                mutated_source = collector.apply(i)
                _, _, mutation_desc = collector.mutations[i]

                try:
                    mod_path.write_text(mutated_source, encoding="utf-8")
                    t_start = time.time()
                    _, f, output = run_tests(
                        test_files,
                        workspace_root=workspace,
                        timeout=max(int(baseline_time * 3), 60),
                    )
                    elapsed = time.time() - t_start
                    total_mutations += 1

                    if f > 0:
                        killed += 1
                        status = "KILLED"
                    elif "ERROR" in output or "error" in output.lower():
                        errors_count += 1
                        status = "ERROR"
                    else:
                        survived += 1
                        survived_details.append((mod_name, i, mutation_desc, output[-200:]))
                        status = "SURVIVED"

                    print(
                        f"  [{i + 1}/{max_mutants}] {mutation_desc:30s} → {status:10s} ({elapsed:.1f}s)"
                    )
                finally:
                    mod_path.write_text(original_source, encoding="utf-8")

        elapsed_total = time.time() - start_time
        print(f"\n{'=' * 60}")
        print("MUTATION TESTING SUMMARY")
        print(f"{'=' * 60}")
        print(f"  Total mutations tested: {total_mutations}")
        print(f"  Killed (caught by tests): {killed}")
        print(f"  Survived (not caught):   {survived}")
        print(f"  Errors:                  {errors_count}")
        if total_mutations > 0:
            kill_rate = killed / total_mutations * 100
            print(f"  Kill rate:               {kill_rate:.1f}%")
        print(f"  Time:                    {elapsed_total:.1f}s")

        if survived_details:
            print(f"\n{'=' * 60}")
            print("SURVIVED MUTANTS (weak test coverage)")
            print(f"{'=' * 60}")
            for mod, idx, desc, _ in survived_details:
                print(f"  {mod} mutation #{idx}: {desc}")
    finally:
        shutil.rmtree(workspace.parent, ignore_errors=True)


if __name__ == "__main__":
    main()
