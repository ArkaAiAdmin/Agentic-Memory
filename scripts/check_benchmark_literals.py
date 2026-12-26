#!/usr/bin/env python3
"""CI guard banning benchmark-specific literals and rubric strings outside eval/.

Prevents dataset overfitting (Gate 2 Option A / F-004) from creeping back into
production search, synthesis, or knowledge-graph modules.

Exit codes:
  0 — clean (no forbidden literals found)
  1 — one or more violations found
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts._repo_walk import iter_repo_files

_SKIP_DIRS = frozenset(
    {
        ".git",
        ".ami",
        ".venv",
        "venv",
        "__pycache__",
        "node_modules",
        "eval",
        "tests",
        "ide",
        "docs",
        "plans",
        "repowiki",
        "dist",
        "build",
    }
)

# Patterns banned in production Python code outside eval/.
_FORBIDDEN_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("rubric_prose", re.compile(r"is also acceptable", re.IGNORECASE)),
    (
        "benchmark_dataset_literal",
        re.compile(
            r"in total do i spent|"
            r"Sen2Cor|"
            r"Lake Charles Refinery|"
            r"organic scratch grains|"
            r"my favorite murder|"
            r"how i built this|"
            r"Pilsner or Lager|"
            r"rotation for Admon|"
            r"jumpsuit was|"
            r"The Nightingale",
            re.IGNORECASE,
        ),
    ),
    (
        "locomo_entity_literal",
        re.compile(r"\bCaroline\b"),
    ),
)

# Patterns banned specifically inside search/ (and explicit --paths checks).
_SEARCH_ONLY_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "consolidated_id_boost",
        re.compile(
            r"""\.startswith\s*\(\s*["']consolidated_["']\s*\)"""
        ),
    ),
    (
        "oracle_abs_branch",
        re.compile(
            r"""(?:q_type|question_type)\s*(?:\.\s*lower\s*\(\s*\))?\s*\.\s*endswith\s*\(\s*["'][-_]abs["']\s*\)"""
        ),
    ),
)

_SELF_NAME = "check_benchmark_literals.py"


def _iter_python_files(root: Path) -> list[Path]:
    return [
        path
        for path in iter_repo_files(root, suffix=".py", extra_skip_dirs=_SKIP_DIRS)
        if path.name != _SELF_NAME
    ]


def scan_paths(paths: list[Path], base_dir: Path | None = None) -> list[str]:
    """Return formatted violation strings for the given Python files."""
    violations: list[str] = []
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        in_repo_rel = path.relative_to(base_dir) if base_dir and path.is_relative_to(base_dir) else None
        display = str(in_repo_rel) if in_repo_rel is not None else str(path)
        apply_search_rules = in_repo_rel is None or (len(in_repo_rel.parts) > 0 and in_repo_rel.parts[0] == "search")
        active_rules = _FORBIDDEN_RULES + (_SEARCH_ONLY_RULES if apply_search_rules else ())
        for lineno, line in enumerate(text.splitlines(), start=1):
            for rule_name, pattern in active_rules:
                match = pattern.search(line)
                if match:
                    violations.append(f"{display}:{lineno}: [{rule_name}] {match.group(0)!r}")
    return violations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Repository root to scan when --paths is omitted.",
    )
    parser.add_argument(
        "--paths",
        nargs="*",
        type=Path,
        default=None,
        help="Explicit files to scan (useful for tests).",
    )
    args = parser.parse_args(argv)

    if args.paths is not None:
        targets = [p for p in args.paths if p.suffix == ".py" and p.exists()]
        base_dir = None
    else:
        targets = _iter_python_files(args.root.resolve())
        base_dir = args.root.resolve()

    violations = scan_paths(targets, base_dir=base_dir)
    if violations:
        for v in violations:
            print(v, file=sys.stderr)
        print(
            f"check_benchmark_literals: FAILED ({len(violations)} violation(s) found)",
            file=sys.stderr,
        )
        return 1
    print(f"check_benchmark_literals: OK ({len(targets)} files scanned)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
