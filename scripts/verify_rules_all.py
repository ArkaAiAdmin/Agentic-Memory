#!/usr/bin/env python3
"""Single-process runner for all ``make verify-rules`` checks.

Executes every rule guard inside one Python interpreter, computes
``infra.agents_md_generator.gather()`` once, eliminates nested subprocesses
in ``doc_drift_check``, and preserves exact exit codes and failure reporting.

Usage:
    venv/bin/python scripts/verify_rules_all.py [--no-cache]
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
for _p in (str(REPO_ROOT / "scripts"), str(REPO_ROOT / "infra")):
    if _p not in sys.path:
        sys.path.append(_p)


def _normalize_exit_code(result: Any) -> int:
    if result is None:
        return 0
    if isinstance(result, bool):
        return 0 if result else 1
    if isinstance(result, int):
        return result
    return 1


def _invoke_check(name: str, fn: Callable[[], Any]) -> int:
    old_argv = sys.argv[:]
    try:
        sys.argv = [name]
        return _normalize_exit_code(fn())
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        if isinstance(code, int):
            return code
        print(code, file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"ERROR: rule guard '{name}' crashed: {exc}", file=sys.stderr)
        return 1
    finally:
        sys.argv = old_argv


def _build_default_checks(
    *,
    gather_data: dict[str, Any] | None = None,
    no_cache: bool,
) -> list[tuple[str, Callable[[], Any]]]:
    from scripts import (
        check_agents_md,
        check_benchmark_literals,
        check_secrets,
        check_todo_markers,
        check_ts_sdk_drift,
        check_worktrees,
        doc_drift_check,
        verify_doc_meta,
    )

    verify_meta_argv = ["--no-cache"] if no_cache else []

    def _run_verify_doc_meta() -> Any:
        from infra import agents_md_generator

        data = (
            agents_md_generator.gather()
            if gather_data is None
            else gather_data
        )
        return verify_doc_meta.main(
            verify_meta_argv,
            gather_data=data,
        )

    return [
        ("check_worktrees", check_worktrees.main),
        ("check_todo_markers", check_todo_markers.main),
        ("check_secrets", check_secrets.main),
        ("check_agents_md", check_agents_md.main),
        ("check_benchmark_literals", lambda: check_benchmark_literals.main([])),
        ("doc_drift_check", lambda: doc_drift_check.main([])),
        ("verify_doc_meta", _run_verify_doc_meta),
        ("check_ts_sdk_drift", check_ts_sdk_drift.main),
    ]


def run_checks(
    checks: Sequence[tuple[str, Callable[[], Any]]] | None = None,
    *,
    no_cache: bool = False,
    gather_data: dict[str, Any] | None = None,
    cwd: Path | None = REPO_ROOT,
) -> int:
    """Run all rule checks in-process and return the first non-zero exit code."""
    old_cwd = Path.cwd()
    try:
        if cwd is not None and old_cwd.resolve() != Path(cwd).resolve():
            os.chdir(cwd)

        if checks is None:
            active_checks = _build_default_checks(
                gather_data=gather_data,
                no_cache=no_cache,
            )
        else:
            active_checks = list(checks)

        failures: list[tuple[str, int]] = []
        for name, fn in active_checks:
            rc = _invoke_check(name, fn)
            if rc != 0:
                failures.append((name, rc))

        if failures:
            summary = ", ".join(f"{name} (exit {rc})" for name, rc in failures)
            print(
                f"verify_rules_all: FAILED ({len(failures)}/{len(active_checks)} guards): {summary}",
                file=sys.stderr,
            )
            return failures[0][1]

        print(
            "All rule guards pass (16, 17, 18, 22, 23, 24, benchmark-literals, ts-sdk)."
        )
        return 0
    finally:
        if Path.cwd() != old_cwd:
            os.chdir(old_cwd)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--no-cache",
        action="store_true",
        default=False,
        help="Bypass the SHA-256 eval test-count cache.",
    )
    args = parser.parse_args(argv)
    return run_checks(no_cache=args.no_cache)


if __name__ == "__main__":
    raise SystemExit(main())
