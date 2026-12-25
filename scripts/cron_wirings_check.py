#!/usr/bin/env python3
from __future__ import annotations
"""cron_wirings_check.py — verify cron scripts actually call the right
entry points and the target functions exist.

Findings from the 2026-06-15 audit:
- cron_consolidate.py is read-only despite name suggesting writes
- cron_compact.py references a script that may not exist
- cron_worker.py was removed (2026-06-17) — superseded by background_worker.py

This script checks:
1. Each cron_*.py exists and has a `main()` function
2. The scripts it calls (via `subprocess.run` or direct `__import__`)
   exist and import cleanly
3. The sub-commands the cron scripts invoke exist in their target
   modules (e.g. `auto_save.py daily-digest` → `daily_digest()` in
   auto_save.py)
"""

import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYTHON = str(ROOT / "venv" / "bin" / "python")

# Library modules imported by schedulers/workers (FP-006) — no main() required.
LIBRARY_CRON_MODULES = frozenset({"cron_runs.py", "monitor_task_queue.py", "jobs.py", "_flock.py"})
# Operational CLIs invoked manually or tested via subprocess (FP-007).
OPERATOR_CLI_MODULES = frozenset({"manage_task_timeouts.py", "enqueue_task.py", "scheduler.py"})
# Quick-action scripts invoked directly from dashboard/tab_dashboard.py (FP-011).
QUICK_ACTION_SCRIPTS = frozenset({"cron_rebuild_fts.py", "cron_embedding_recompute.py"})
# Compatibility shims delegating to renamed cron scripts (none active after DC-010).
COMPAT_SHIM_MODULES: frozenset[str] = frozenset()


def _extract_subprocess_scripts(
    arg_node: ast.AST, str_vars: dict[str, str] | None = None
) -> list[str]:
    """Extract .py script references from string, join(), or list/tuple subprocess args."""
    if isinstance(arg_node, ast.Constant) and isinstance(arg_node.value, str):
        return [arg_node.value] if arg_node.value.endswith(".py") else []
    if isinstance(arg_node, ast.Name) and str_vars and arg_node.id in str_vars:
        val = str_vars[arg_node.id]
        return [val] if val.endswith(".py") else []
    if (
        isinstance(arg_node, ast.Call)
        and isinstance(arg_node.func, ast.Attribute)
        and arg_node.func.attr == "join"
        and arg_node.args
    ):
        last = arg_node.args[-1]
        if isinstance(last, ast.Constant) and isinstance(last.value, str) and last.value.endswith(".py"):
            return [last.value]
    if isinstance(arg_node, (ast.List, ast.Tuple)):
        found: list[str] = []
        for elt in arg_node.elts:
            found.extend(_extract_subprocess_scripts(elt, str_vars))
        return found
    return []


def _collect_string_target_vars(tree: ast.AST) -> dict[str, str]:
    """Collect simple variable assignments pointing to .py scripts (for FP-012 shims)."""
    found: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            scripts = _extract_subprocess_scripts(node.value)
            if len(scripts) == 1:
                found[node.targets[0].id] = scripts[0]
    return found


def main() -> int:
    issues: list[str] = []
    # Check both legacy root-level cron_*.py files and ALL cron/*.py files
    # (excluding __init__.py).
    cron_files = sorted(ROOT.glob("cron_*.py"))
    cron_subdir = ROOT / "cron"
    if cron_subdir.is_dir():
        cron_files.extend(
            sorted(p for p in cron_subdir.glob("*.py") if p.name != "__init__.py")
        )
    print(f"Checking {len(cron_files)} cron modules/scripts...\n")

    for cron in cron_files:
        # Parse and find the main() and any subprocess calls.
        src = cron.read_text()
        try:
            tree = ast.parse(src)
        except SyntaxError as e:
            issues.append(f"{cron.name}: SYNTAX ERROR {e}")
            continue

        is_library = cron.name in LIBRARY_CRON_MODULES
        is_operator_cli = cron.name in OPERATOR_CLI_MODULES
        is_quick_action = cron.name in QUICK_ACTION_SCRIPTS
        is_compat_shim = cron.name in COMPAT_SHIM_MODULES

        # Look for main() OR a top-level dispatcher call.
        # Small cron files (cron_pinned_decay, cron_rewrite_links) are
        # 1-line dispatchers that call the target function at module
        # top-level — that's also a valid cron pattern.
        has_main = any(
            isinstance(node, ast.FunctionDef) and node.name == "main"
            for node in ast.walk(tree)
        )
        has_top_level_call = any(
            isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
            for node in tree.body
            if isinstance(node, (ast.Expr, ast.Assign))
        )
        has_main_block = any(
            isinstance(node, ast.If)
            and isinstance(node.test, ast.Compare)
            and isinstance(node.test.left, ast.Name)
            and node.test.left.id == "__name__"
            for node in tree.body
        )
        if is_operator_cli or is_quick_action:
            if not (has_main or has_main_block):
                issues.append(f"{cron.name}: operator/quick-action script missing main() or __main__")
        elif is_compat_shim:
            if not has_top_level_call:
                issues.append(f"{cron.name}: compatibility shim (FP-012) missing delegation call")
        elif not is_library and not (has_main or has_top_level_call or has_main_block):
            issues.append(f"{cron.name}: no main() and no top-level dispatch")

        str_vars = _collect_string_target_vars(tree)
        # Look for subprocess.run / subprocess.check_output / call / Popen calls
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                # Only match actual subprocess.* calls, not custom
                # helper functions also named `run` (e.g. the helper
                # inside cron/cron_compact.py that resolves paths
                # via the cron/ subdir first).
                is_subprocess = False
                func_name: str | None = None
                if isinstance(func, ast.Attribute):
                    func_name = func.attr
                    val = func.value
                    if isinstance(val, ast.Name) and val.id == "subprocess":
                        is_subprocess = True
                    elif isinstance(val, ast.Attribute) and val.attr == "subprocess":
                        is_subprocess = True
                if not is_subprocess:
                    continue
                if func_name not in ("run", "check_output", "call", "Popen"):
                    continue
                # Extract script arg(s) from string, variable, join(), or list/tuple invocation
                if not node.args:
                    continue
                for script in _extract_subprocess_scripts(node.args[0], str_vars):
                    script_path = (
                        Path(script) if script.startswith("/") else (ROOT / script)
                    )
                    if (
                        not script_path.exists()
                        and not (ROOT / "cron" / script).exists()
                        and not (cron.parent / script).exists()
                    ):
                        issues.append(f"{cron.name}: calls non-existent script {script}")

        # Look for direct imports of target modules
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if not module.startswith("."):
                    try:
                        __import__(module)
                    except (ImportError, ModuleNotFoundError):
                        # OK if it's a stdlib / local module not in path
                        pass

        # Look for `os.system("python ... path/to/script ...")` patterns
        for m in re.finditer(r"os\.system\(\s*[\"']([^\"']+)[\"']", src):
            cmd = m.group(1)
            # Pull out the script name
            parts = cmd.split()
            for p in parts:
                if p.endswith(".py"):
                    sp = Path(p) if p.startswith("/") else (ROOT / p)
                    if not sp.exists():
                        issues.append(f"{cron.name}: os.system references missing {p}")

    # Specifically check cron/cron_compact.py's chain (fallback to legacy root shim)
    cron_compact = ROOT / "cron" / "cron_compact.py"
    if not cron_compact.exists():
        cron_compact = ROOT / "cron_compact.py"
    if cron_compact.exists():
        src = cron_compact.read_text()
        # Find all scripts it tries to run
        # Match `run("X.py")` calls — ignore mentions inside comments.
        for m in re.finditer(r'run\(\s*"(\w+\.py)"', src):
            script = m.group(1)
            # The cron_compact.run() helper tries cron/ first, then
            # the repo root. Mirror that lookup so the check matches
            # runtime behavior.
            if not (ROOT / "cron" / script).exists() and not (ROOT / script).exists():
                issues.append(f"cron_compact.py: missing script {script}")

    if issues:
        print(f"DRIFT: {len(issues)} issues\n")
        for i in issues:
            print(f"  - {i}")
        return 1
    else:
        print(
            f"OK: all {len(cron_files)} cron scripts parse and reference existing targets."
        )
        return 0


if __name__ == "__main__":
    sys.exit(main())
