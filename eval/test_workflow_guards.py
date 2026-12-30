"""Static guards for .github/workflows/*.yml files.

Catches disallowed GitHub Actions expression contexts (e.g. ``runner.*``) in
workflow-level or job-level ``env:`` and ``if:`` blocks that fail workflow
validation with 0 jobs run.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"

# GitHub Actions rejects `runner.*` in workflow-level and job-level `env:` / `if:`.
_RUNNER_CTX_RE = re.compile(r"\$\{\{[^}]*\brunner\.[A-Za-z0-9_.-]+[^}]*\}\}")
_BARE_RUNNER_CTX_RE = re.compile(r"(?<![A-Za-z0-9_.$])runner\.[A-Za-z0-9_.-]+")


def _collect_disallowed_runner_refs(doc: dict[str, Any]) -> list[str]:
    """Return human-readable locations where `runner.*` appears in disallowed scopes."""
    violations: list[str] = []

    top_env = doc.get("env")
    if isinstance(top_env, dict):
        for k, v in top_env.items():
            if isinstance(v, str) and _RUNNER_CTX_RE.search(v):
                violations.append(f"workflow.env.{k}: {v}")

    jobs = doc.get("jobs")
    if isinstance(jobs, dict):
        for job_id, job in jobs.items():
            if not isinstance(job, dict):
                continue
            job_if = job.get("if")
            if isinstance(job_if, str) and (
                _RUNNER_CTX_RE.search(job_if) or _BARE_RUNNER_CTX_RE.search(job_if)
            ):
                violations.append(f"jobs.{job_id}.if: {job_if}")
            job_env = job.get("env")
            if isinstance(job_env, dict):
                for k, v in job_env.items():
                    if isinstance(v, str) and _RUNNER_CTX_RE.search(v):
                        violations.append(f"jobs.{job_id}.env.{k}: {v}")

    return violations


def test_all_workflows_avoid_runner_context_in_disallowed_scopes() -> None:
    workflow_files = sorted(WORKFLOWS_DIR.glob("*.yml")) + sorted(
        WORKFLOWS_DIR.glob("*.yaml")
    )
    assert workflow_files, f"No workflow files found in {WORKFLOWS_DIR}"

    all_violations: list[str] = []
    for wf in workflow_files:
        doc = yaml.safe_load(wf.read_text(encoding="utf-8"))
        assert isinstance(doc, dict), f"{wf.name} did not parse to a YAML mapping"
        for v in _collect_disallowed_runner_refs(doc):
            all_violations.append(f"{wf.name}: {v}")

    assert all_violations == [], (
        "Disallowed ${{ runner.* }} context found in workflow/job env or if:\n  - "
        + "\n  - ".join(all_violations)
    )


@pytest.mark.parametrize(
    ("name", "yaml_text", "expected_substrs"),
    [
        (
            "job_env_runner_temp",
            """
name: Bad
jobs:
  build:
    runs-on: ubuntu-latest
    env:
      UV_CACHE_DIR: ${{ runner.temp }}/uv-cache
    steps:
      - run: echo ok
""",
            ["jobs.build.env.UV_CACHE_DIR"],
        ),
        (
            "workflow_env_runner_os",
            """
name: Bad
env:
  OS_NAME: ${{ runner.os }}
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: echo ok
""",
            ["workflow.env.OS_NAME"],
        ),
        (
            "job_if_runner_arch",
            """
name: Bad
jobs:
  build:
    if: runner.arch == 'X64' && ${{ runner.os == 'Linux' }}
    runs-on: ubuntu-latest
    steps:
      - run: echo ok
""",
            ["jobs.build.if"],
        ),
        (
            "job_if_bare_runner_os",
            """
name: Bad
jobs:
  build:
    if: runner.os == 'Linux'
    runs-on: ubuntu-latest
    steps:
      - run: echo ok
""",
            ["jobs.build.if"],
        ),
    ],
)
def test_workflow_guard_rejects_disallowed_runner_vectors(
    name: str, yaml_text: str, expected_substrs: list[str]
) -> None:
    doc = yaml.safe_load(yaml_text)
    violations = _collect_disallowed_runner_refs(doc)
    assert violations, f"Expected violation for vector {name}"
    joined = "\n".join(violations)
    for substr in expected_substrs:
        assert substr in joined, f"Missing {substr!r} in {violations}"


def test_workflow_guard_allows_step_level_runner_context() -> None:
    doc = yaml.safe_load(
        """
name: Good
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - name: Restore cache
        uses: actions/cache/restore@v5
        with:
          path: ${{ runner.temp }}/uv-cache
          key: uv-${{ runner.os }}-${{ runner.arch }}
      - name: Install
        env:
          UV_CACHE_DIR: ${{ runner.temp }}/uv-cache
        run: echo ok
"""
    )
    assert _collect_disallowed_runner_refs(doc) == []
