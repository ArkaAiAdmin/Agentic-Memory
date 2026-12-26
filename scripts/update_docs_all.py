#!/usr/bin/env python3
"""Single-process runner for all ``make update-docs`` generators and checks.

Computes ``infra.agents_md_generator.gather()`` once and collects the pytest
test count at most once (backed by the fail-closed SHA-256 cache), then runs
each generator in the exact same order as ``Makefile``'s ``update-docs`` target.

Usage:
    venv/bin/python scripts/update_docs_all.py [--no-cache]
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


def _invoke_step(name: str, fn: Callable[[], Any]) -> int:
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
        print(f"ERROR: doc step '{name}' crashed: {exc}", file=sys.stderr)
        return 1
    finally:
        sys.argv = old_argv


def _build_default_steps(
    *,
    gather_data: dict[str, Any],
    test_count_result: tuple[int | None, str],
) -> list[tuple[str, Callable[[], Any]]]:
    from infra import agents_md_generator
    from scripts import (
        doc_drift_check,
        gen_config_doc,
        gen_doc_meta,
        gen_ide_memory_tools,
        gen_mcp_tools_doc,
        gen_readme_badges,
        gen_schema_doc,
        generate_architecture_md,
        verify_doc_meta,
        verify_repowiki,
    )

    return [
        (
            "gen_doc_meta",
            lambda: gen_doc_meta.main(
                [],
                gather_data=gather_data,
                test_count_result=test_count_result,
            ),
        ),
        (
            "agents_md_generator",
            lambda: agents_md_generator.main([], gather_data=gather_data),
        ),
        (
            "verify_doc_meta",
            lambda: verify_doc_meta.main(
                [],
                gather_data=gather_data,
                test_count_result=test_count_result,
            ),
        ),
        ("generate_architecture_md", lambda: generate_architecture_md.main([])),
        ("gen_mcp_tools_doc", gen_mcp_tools_doc.main),
        (
            "gen_readme_badges",
            lambda: gen_readme_badges.main(
                [],
                test_count_result=test_count_result,
            ),
        ),
        ("doc_drift_check --fix", lambda: doc_drift_check.main(["--fix"])),
        ("gen_schema_doc", gen_schema_doc.main),
        ("gen_config_doc", gen_config_doc.main),
        ("verify_repowiki", verify_repowiki.verify_repowiki),
        ("gen_ide_memory_tools --check", lambda: gen_ide_memory_tools.main(["--check"])),
    ]


def run_steps(
    steps: Sequence[tuple[str, Callable[[], Any]]] | None = None,
    *,
    no_cache: bool = False,
    gather_data: dict[str, Any] | None = None,
    test_count_result: tuple[int | None, str] | None = None,
    cwd: Path | None = REPO_ROOT,
) -> int:
    """Run all doc-generation steps fail-fast in order."""
    old_cwd = Path.cwd()
    try:
        if cwd is not None and old_cwd.resolve() != Path(cwd).resolve():
            os.chdir(cwd)

        if steps is None:
            from infra import agents_md_generator
            from scripts._repo_walk import get_pytest_test_count

            shared_gather = (
                agents_md_generator.gather()
                if gather_data is None
                else gather_data
            )
            shared_test_count = (
                get_pytest_test_count(REPO_ROOT, no_cache=no_cache)
                if test_count_result is None
                else test_count_result
            )
            active_steps = _build_default_steps(
                gather_data=shared_gather,
                test_count_result=shared_test_count,
            )
        else:
            active_steps = list(steps)

        for name, fn in active_steps:
            rc = _invoke_step(name, fn)
            if rc != 0:
                print(
                    f"update_docs_all: FAILED at '{name}' (exit {rc})",
                    file=sys.stderr,
                )
                return rc

        print("All kernel docs regenerated and IDE contract verified read-only.")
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
    return run_steps(no_cache=args.no_cache)


if __name__ == "__main__":
    raise SystemExit(main())
