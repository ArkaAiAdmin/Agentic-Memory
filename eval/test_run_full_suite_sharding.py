"""Contract and red-team tests for eval/run_full_suite.py matrix sharding (Wave 2 PR A6).

Covers:
1. Deterministic commit-intrinsic partition across real repo test files (isolated + shardable).
2. Fail-closed CLI validation (malformed, bool, out-of-range, duplicate flags, empty discovery).
3. Clean empty tail shard handling when n > len(files) and total_discovered > 0.
4. End-to-end sandbox 1/2 + 2/2 execution and strict merge matching A7 Total: regex.
5. Negative merge tamper checks (missing shard, duplicate file, mismatched discovered count,
   truncated/deadline-hit shard, symlink input, failed > 0 badge gate).
6. Workflow YAML contract assertions on .github/workflows/ci.yml plus mutation checks.
"""

from __future__ import annotations

import copy
import math
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

import eval.run_full_suite as rfs

REPO_ROOT = Path(__file__).resolve().parent.parent
RUNNER = REPO_ROOT / "eval" / "run_full_suite.py"
CI_YML = REPO_ROOT / ".github" / "workflows" / "ci.yml"
A7_TOTAL_RE = re.compile(
    r"Total:\s*(\d+)\s*passed,\s*(\d+)\s*failed,\s*(\d+)\s*skipped,\s*(\d+)\s*xfailed"
)
HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
EXPR_RE = re.compile(r"\$\{\{")


def _discover_real_repo_files() -> list[Path]:
    eval_dir = REPO_ROOT / "eval"
    tests_dir = REPO_ROOT / "tests"
    files = [
        f for f in sorted(eval_dir.glob("test_*.py")) if not f.name.startswith("test_all_")
    ]
    if tests_dir.is_dir():
        files.extend(sorted(tests_dir.glob("test_*.py")))
    return sorted(files, key=rfs._label_for)


def _setup_sandbox(sandbox_root: Path) -> Path:
    eval_dir = sandbox_root / "eval"
    eval_dir.mkdir(parents=True, exist_ok=True)
    runner_copy = eval_dir / "run_full_suite.py"
    runner_copy.write_text(RUNNER.read_text(encoding="utf-8"), encoding="utf-8")
    (eval_dir / "__init__.py").write_text("", encoding="utf-8")
    (eval_dir / "_fixtures.py").write_text(
        "import sqlite3\n"
        "def bootstrap_temp_db_clean(p):\n"
        "    c = sqlite3.connect(str(p))\n"
        "    c.execute('CREATE TABLE IF NOT EXISTS memories (id TEXT PRIMARY KEY)')\n"
        "    c.commit()\n"
        "    c.close()\n",
        encoding="utf-8",
    )
    return runner_copy


def _run_sandbox(runner_copy: Path, sandbox_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "KMP_DUPLICATE_LIB_OK": "TRUE",
        "OMP_NUM_THREADS": "1",
        "OBJC_DISABLE_INITIALIZE_FORK_SAFETY": "YES",
        "HF_HUB_OFFLINE": "1",
        "SUITE_WORKERS": "2",
        "MEMORY_CONFIG_DIR": str(sandbox_root / "cfg"),
        "AGENTIC_MEMORY_DIR": str(sandbox_root / "cfg"),
    }
    return subprocess.run(
        [sys.executable, str(runner_copy), *args],
        cwd=str(sandbox_root),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _make_shard_text(
    *,
    k: int,
    n: int,
    discovered: int,
    files: list[str],
    passed: int = 2,
    failed: int = 0,
    skipped: int = 0,
    xfailed: int = 0,
    errors: int = 0,
    xpassed: int = 0,
    split_id: str = "commit-intrinsic-v1",
    extra_footer: str = "",
) -> str:
    failed_files = 1 if (failed > 0 or errors > 0) and files else 0
    passed_files = len(files) - failed_files
    lines = [
        f"Total: {passed} passed, {failed} failed, {skipped} skipped, {xfailed} xfailed "
        f"(Suite wall: 1.5s, aggregate: 2.0s, shards: 1, isolated: 0)",
        f"Passed files: {passed_files}",
        f"Failed/segfault files: {failed_files}",
        f"Matrix shard: {k}/{n} (discovered: {discovered}, split: {split_id}, "
        f"shard_files: {len(files)}, errors: {errors}, xpassed: {xpassed})",
        "",
    ]
    for name in files[:failed_files]:
        lines.append(f"  FAILED: {name}")
    lines.append("")
    for name in files[failed_files:]:
        lines.append(f"  PASSED: {name}")
    lines.extend(["", "", "All File Timings (Slowest First):"])
    rem_p, rem_f = passed, failed
    for idx, name in enumerate(files):
        is_last = idx == len(files) - 1
        if idx < failed_files:
            ff = rem_f if idx == failed_files - 1 else (1 if rem_f > 0 else 0)
            rem_f -= ff
            pp = rem_p if is_last else 0
            rem_p -= pp
            st = f"FAIL ({ff}f 0e rc=1) 0.5s"
        else:
            ff = 0
            pp = rem_p if is_last else (1 if rem_p > 0 else 0)
            rem_p -= pp
            st = "OK (0.5s)"
        lines.append(f"    0.50s | {name:<50} | {pp}p {ff}f | {st}")
    lines.extend(["", "", "Failure details:"])
    if extra_footer:
        lines.append(extra_footer)
    return "\n".join(lines) + "\n"


def _audit_ci_workflow(doc: dict[str, Any]) -> list[str]:
    """Return a list of contract violations found in a parsed ci.yml document."""
    errors: list[str] = []

    perms = doc.get("permissions")
    if perms != {"contents": "read"}:
        errors.append(f"permissions must be {{'contents': 'read'}}, got {perms!r}")

    jobs = doc.get("jobs")
    if not isinstance(jobs, dict):
        return ["missing jobs mapping"]

    for job_id, job in jobs.items():
        if not isinstance(job, dict):
            errors.append(f"job {job_id!r} is not a mapping")
            continue
        tm = job.get("timeout-minutes")
        if isinstance(tm, bool) or not isinstance(tm, int) or tm <= 0:
            errors.append(f"job {job_id!r} missing positive integer timeout-minutes: {tm!r}")
        if "permissions" in job and job["permissions"] != {"contents": "read"}:
            errors.append(f"job {job_id!r} elevates permissions: {job['permissions']!r}")

        for step in job.get("steps") or []:
            if not isinstance(step, dict):
                continue
            uses = step.get("uses")
            if isinstance(uses, str):
                if "@" not in uses:
                    errors.append(f"job {job_id!r} step {step.get('name')!r} unpinned uses: {uses}")
                else:
                    ref = uses.rsplit("@", 1)[1]
                    if not HEX40_RE.fullmatch(ref):
                        errors.append(f"job {job_id!r} step {step.get('name')!r} non-SHA pin: {uses}")
            run_cmd = step.get("run")
            if isinstance(run_cmd, str) and EXPR_RE.search(run_cmd):
                errors.append(
                    f"job {job_id!r} step {step.get('name')!r} injects ${{{{ }}}} inside run:"
                )
            if isinstance(uses, str) and uses.startswith("astral-sh/setup-uv@"):
                if (step.get("with") or {}).get("enable-cache") is not False:
                    errors.append(f"job {job_id!r} setup-uv must set enable-cache: false")

    test_job = jobs.get("test") or {}
    test_steps = test_job.get("steps") or []
    saw_unsharded_upload = False
    saw_sharded_upload = False
    saw_uv_prune_guard = False
    saw_uv_save_guard = False
    saw_lpt_save_guard = False

    for step in test_steps:
        name = str(step.get("name") or "")
        cond = str(step.get("if") or "")
        uses = str(step.get("uses") or "")
        with_cfg = step.get("with") or {}
        if "Prune uv cache" in name:
            if (
                "github.event_name == 'push'" in cond
                and "refs/heads/main" in cond
                and "matrix.shard == 1" in cond
            ):
                saw_uv_prune_guard = True
            else:
                errors.append("test uv cache prune missing main-push or matrix.shard == 1 guard")
        if "Save uv cache" in name or (
            uses.startswith("actions/cache/save@") and "uv-" in str(with_cfg.get("key") or "")
        ):
            if "github.event_name == 'push'" in cond and "refs/heads/main" in cond:
                if "matrix.shard == 1" in cond:
                    saw_uv_save_guard = True
                else:
                    errors.append("test uv cache save missing matrix.shard == 1 guard")
            else:
                errors.append("test uv cache save missing main-push guard")
        if "Save LPT shard timings cache" in name:
            if (
                "github.event_name == 'push'" in cond
                and "refs/heads/main" in cond
                and "matrix.shard-total == 1" in cond
            ):
                saw_lpt_save_guard = True
            else:
                errors.append("test LPT cache save missing main-push or shard-total == 1 guard")
        if uses.startswith("actions/upload-artifact@"):
            art_name = str(with_cfg.get("name") or "")
            if with_cfg.get("overwrite") is not True:
                errors.append(f"test upload step {name!r} missing overwrite: true")
            if "-shard-" in art_name and "matrix.shard-total > 1" in cond:
                saw_sharded_upload = True
            elif "-shard-" not in art_name and "matrix.shard-total == 1" in cond:
                saw_unsharded_upload = True
            else:
                errors.append(f"test upload step {name!r} violates shard/unsharded artifact naming")

    if not saw_uv_prune_guard:
        errors.append("test job missing guarded uv cache prune step")
    if not saw_uv_save_guard:
        errors.append("test job missing guarded uv cache save step")
    if not saw_lpt_save_guard:
        errors.append("test job missing guarded unsharded LPT cache save step")
    if not saw_unsharded_upload:
        errors.append("test job missing unsharded artifact upload step")
    if not saw_sharded_upload:
        errors.append("test job missing sharded artifact upload step (-shard-)")

    merge_job = jobs.get("merge-lpt-timings")
    if not isinstance(merge_job, dict):
        errors.append("missing merge-lpt-timings job")
    else:
        if merge_job.get("runs-on") != "ubuntu-slim":
            errors.append(f"merge-lpt-timings must run on ubuntu-slim, got {merge_job.get('runs-on')!r}")
        if merge_job.get("needs") != ["changes", "test"]:
            errors.append(f"merge-lpt-timings needs must be ['changes', 'test'], got {merge_job.get('needs')!r}")
        merge_if = str(merge_job.get("if") or "")
        if "github.event_name == 'push'" not in merge_if or "refs/heads/main" not in merge_if:
            errors.append("merge-lpt-timings missing main-push guard")
        if "!cancelled()" not in merge_if:
            errors.append("merge-lpt-timings missing !cancelled() guard")
        saw_download = False
        saw_merge_cmd = False
        saw_badge_upload = False
        for step in merge_job.get("steps") or []:
            uses = str(step.get("uses") or "")
            cond = str(step.get("if") or "")
            with_cfg = step.get("with") or {}
            run_cmd = str(step.get("run") or "")
            if "--merge-results" in run_cmd:
                saw_merge_cmd = True
                if "--discover-count" not in run_cmd or "--expected-discovered" not in run_cmd:
                    errors.append(
                        "merge-lpt-timings merge step must compute --discover-count and pass --expected-discovered"
                    )
                for var in ("valid_311", "valid_312", "valid_313", "badge_eligible_312"):
                    if f'"${var}" != "true"' not in run_cmd:
                        errors.append(
                            f"merge-lpt-timings merge step missing fail-closed check for {var}"
                        )
            if uses.startswith("actions/download-artifact@"):
                if with_cfg.get("merge-multiple") is False and "-shard-" in str(
                    with_cfg.get("pattern") or ""
                ):
                    saw_download = True
                else:
                    errors.append(
                        "merge-lpt-timings download-artifact must use merge-multiple: false and -shard- pattern"
                    )
            if uses.startswith("actions/cache/save@"):
                if "github.event_name == 'push'" not in cond or "refs/heads/main" not in cond:
                    errors.append("merge-lpt-timings cache save missing main-push guard")
            if uses.startswith("actions/upload-artifact@"):
                if with_cfg.get("name") == "full-suite-results-ubuntu-latest-py3.12":
                    if "needs.test.result == 'success'" in cond and "badge_eligible_312 == 'true'" in cond:
                        saw_badge_upload = True
                    else:
                        errors.append("merge-lpt-timings badge upload missing success/eligibility guards")
        if not saw_download:
            errors.append("merge-lpt-timings missing shard download step")
        if not saw_merge_cmd:
            errors.append("merge-lpt-timings missing --merge-results step")
        if not saw_badge_upload:
            errors.append("merge-lpt-timings missing guarded unified py3.12 badge upload step")

    return errors


def test_real_repo_partition_zero_drop_disjoint_and_deterministic():
    all_files = _discover_real_repo_files()
    assert len(all_files) > 0, "expected real repo test files"

    isolated = {rfs._label_for(f) for f in all_files if rfs._needs_isolation(f)}
    shardable = {rfs._label_for(f) for f in all_files if not rfs._needs_isolation(f)}
    assert isolated, "expected at least one isolated test file in repo"
    assert shardable, "expected shardable test files in repo"
    assert "eval/test_run_full_suite_sharding.py" in isolated

    all_labels = {rfs._label_for(f) for f in all_files}
    for n in (1, 2, 3, 4):
        buckets = rfs._partition_matrix_shards(all_files, n)
        rev_buckets = rfs._partition_matrix_shards(list(reversed(all_files)), n)
        assert len(buckets) == n
        assert buckets == rev_buckets, f"partition depended on input order for n={n}"

        seen: list[str] = []
        for b in buckets:
            seen.extend(rfs._label_for(p) for p in b)
        assert len(seen) == len(all_labels), f"duplicate or dropped file for n={n}"
        assert set(seen) == all_labels, f"partition union mismatch for n={n}"
        if n >= 2:
            assert all(len(b) > 0 for b in buckets), f"unexpected empty bucket for n={n}"


def test_file_weight_clamps_invalid_prior_timings(tmp_path: Path):
    f = tmp_path / "test_sample.py"
    f.write_text("x" * 20_000, encoding="utf-8")
    expected = rfs._intrinsic_file_weight(f)
    lbl = rfs._label_for(f)
    for bad in (math.nan, math.inf, -math.inf, -5.0, 0.0, True):
        timings: dict[str, Any] = {lbl: bad}
        w = rfs._file_weight(f, timings)
        assert math.isfinite(w) and w == expected
    # Outer partition ignores prior timings completely (no cache-asymmetry drift).
    assert rfs._partition_matrix_shards([f], 2) == [[f], []]


def test_partition_more_shards_than_files_keeps_empty_tail_buckets(tmp_path: Path):
    f1 = tmp_path / "eval" / "test_a.py"
    f2 = tmp_path / "eval" / "test_b.py"
    f1.parent.mkdir(parents=True)
    f1.write_text("def test_a(): pass\n", encoding="utf-8")
    f2.write_text("def test_b(): pass\n", encoding="utf-8")
    buckets = rfs._partition_matrix_shards([f1, f2], 4)
    assert len(buckets) == 4
    assert sum(len(b) for b in buckets) == 2
    assert buckets[2] == [] and buckets[3] == []


@pytest.mark.parametrize(
    "bad_arg",
    ["0/2", "3/2", "1/0", "-1/2", "1/2/3", "abc", " 1/2", "1/2 ", "1 / 2", "", "1/", "/2", "True/2"],
)
def test_parse_matrix_shard_rejects_malformed_args(bad_arg: str):
    with pytest.raises(ValueError):
        rfs._parse_matrix_shard_value(bad_arg)


def test_parse_matrix_shard_rejects_bool_and_duplicate_flags():
    with pytest.raises(ValueError):
        rfs._parse_matrix_shard_value(True)
    with pytest.raises(ValueError):
        rfs._parse_matrix_shard_value(False)
    with pytest.raises(ValueError):
        rfs._parse_matrix_shard_args(["--matrix-shard", "1/2", "--matrix-shard", "2/2"])
    with pytest.raises(ValueError):
        rfs._parse_matrix_shard_args(["--matrix-shard=1/2", "--matrix-shard", "1/2"])
    with pytest.raises(ValueError):
        rfs._parse_matrix_shard_args(["--matrix-shard"])
    assert rfs._parse_matrix_shard_args(["--fast", "--matrix-shard", "2/3"]) == (2, 3)


def test_partition_rejects_duplicate_labels(tmp_path: Path):
    f1 = tmp_path / "eval" / "test_dup.py"
    f2 = tmp_path / "tests" / "test_dup.py"
    f1.parent.mkdir(parents=True)
    f2.parent.mkdir(parents=True)
    f1.write_text("def test_1(): pass\n", encoding="utf-8")
    f2.write_text("def test_2(): pass\n", encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate test file label"):
        rfs._partition_matrix_shards([f1, f2], 2)


def test_cli_rejects_empty_discovery_and_invalid_flag(tmp_path: Path):
    runner = _setup_sandbox(tmp_path)
    p_empty = _run_sandbox(runner, tmp_path, "--matrix-shard", "1/2")
    assert p_empty.returncode != 0
    assert "no test files discovered" in p_empty.stderr

    p_bad = _run_sandbox(runner, tmp_path, "--matrix-shard", "True/2")
    assert p_bad.returncode != 0

    p_dup = _run_sandbox(runner, tmp_path, "--matrix-shard", "1/2", "--matrix-shard=2/2")
    assert p_dup.returncode != 0

    p_merge_eq = _run_sandbox(runner, tmp_path, "--merge-results=foo.txt")
    assert p_merge_eq.returncode == 2

    p_disc_extra = _run_sandbox(runner, tmp_path, "--discover-count", "extra")
    assert p_disc_extra.returncode == 2

    (tmp_path / "eval" / "test_combo.py").write_text("def test_c(): pass\n", encoding="utf-8")
    p_combo = _run_sandbox(runner, tmp_path, "--matrix-shard", "1/2", "--affected")
    assert p_combo.returncode == 2
    assert "cannot be combined with --affected" in p_combo.stderr

    p_disc = _run_sandbox(runner, tmp_path, "--discover-count")
    assert p_disc.returncode == 0
    assert p_disc.stdout.strip() == "1"


def test_cli_empty_tail_shard_exits_zero_when_discovered_nonzero(tmp_path: Path):
    runner = _setup_sandbox(tmp_path)
    (tmp_path / "eval" / "test_only.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    p_tail = _run_sandbox(runner, tmp_path, "--matrix-shard", "2/2")
    assert p_tail.returncode == 0, p_tail.stderr
    res_text = (tmp_path / "eval" / "results" / "full_suite_results.txt").read_text(encoding="utf-8")
    assert "Matrix shard: 2/2 (discovered: 1," in res_text


def test_sandbox_e2e_sharded_run_and_merge(tmp_path: Path):
    runner = _setup_sandbox(tmp_path)
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tmp_path / "eval" / "test_eval_one.py").write_text(
        "def test_e1():\n    assert 1 + 1 == 2\n", encoding="utf-8"
    )
    (tmp_path / "eval" / "test_eval_two.py").write_text(
        "def test_e2():\n    assert 2 + 2 == 4\n", encoding="utf-8"
    )
    (tests_dir / "test_root_one.py").write_text(
        "def test_r1():\n    assert True\n", encoding="utf-8"
    )
    (tests_dir / "test_root_two.py").write_text(
        "def test_r2():\n    assert True\n", encoding="utf-8"
    )

    shard_files: list[Path] = []
    for k in (1, 2):
        proc = _run_sandbox(runner, tmp_path, "--fast", "--matrix-shard", f"{k}/2")
        assert proc.returncode == 0, f"shard {k}/2 failed:\n{proc.stdout}\n{proc.stderr}"
        out = tmp_path / f"shard_{k}.txt"
        out.write_text(
            (tmp_path / "eval" / "results" / "full_suite_results.txt").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        shard_files.append(out)

    merged_out = tmp_path / "merged" / "full_suite_results.txt"
    merge_proc = _run_sandbox(
        runner,
        tmp_path,
        "--merge-results",
        str(shard_files[0]),
        str(shard_files[1]),
        "--output",
        str(merged_out),
        "--expected-shards",
        "2",
        "--expected-discovered",
        "4",
        "--require-all-ok",
    )
    assert merge_proc.returncode == 0, merge_proc.stderr
    merged_text = merged_out.read_text(encoding="utf-8")
    m = A7_TOTAL_RE.search(merged_text)
    assert m is not None, f"merged output missing A7 Total: header:\n{merged_text}"
    assert (int(m.group(1)), int(m.group(2))) == (4, 0)
    for label in (
        "eval/test_eval_one.py",
        "eval/test_eval_two.py",
        "tests/test_root_one.py",
        "tests/test_root_two.py",
    ):
        assert label in merged_text


def test_merge_negative_tamper_cases(tmp_path: Path):
    s1 = tmp_path / "s1.txt"
    s2 = tmp_path / "s2.txt"
    out = tmp_path / "out.txt"
    s1.write_text(_make_shard_text(k=1, n=2, discovered=2, files=["eval/test_a.py"]), encoding="utf-8")
    s2.write_text(_make_shard_text(k=2, n=2, discovered=2, files=["eval/test_b.py"]), encoding="utf-8")

    # Missing shard
    with pytest.raises(ValueError, match="missing shard"):
        rfs.merge_suite_results([s1], out, expected_shards=2)
    assert not out.exists()

    # Duplicate file label across shards
    dup = tmp_path / "dup.txt"
    dup.write_text(_make_shard_text(k=2, n=2, discovered=2, files=["eval/test_a.py"]), encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate test file"):
        rfs.merge_suite_results([s1, dup], out, expected_shards=2)

    # Mismatched discovered count
    bad_disc = tmp_path / "bad_disc.txt"
    bad_disc.write_text(_make_shard_text(k=2, n=2, discovered=3, files=["eval/test_b.py"]), encoding="utf-8")
    with pytest.raises(ValueError, match="inconsistent discovered"):
        rfs.merge_suite_results([s1, bad_disc], out, expected_shards=2)

    # Truncated / missing Failure details section
    trunc = tmp_path / "trunc.txt"
    trunc.write_text("Total: 2 passed, 0 failed, 0 skipped, 0 xfailed\n", encoding="utf-8")
    with pytest.raises(ValueError):
        rfs.merge_suite_results([s1, trunc], out, expected_shards=2)

    # Deadline-hit shard
    dl = tmp_path / "dl.txt"
    dl.write_text(
        _make_shard_text(
            k=2,
            n=2,
            discovered=2,
            files=["eval/test_b.py"],
            extra_footer="WORKER ERROR: suite deadline exceeded",
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="deadline exceeded"):
        rfs.merge_suite_results([s1, dl], out, expected_shards=2)

    # Symlink input refused
    sym = tmp_path / "sym.txt"
    sym.symlink_to(s2)
    with pytest.raises(ValueError, match="symlink"):
        rfs.merge_suite_results([s1, sym], out, expected_shards=2)

    # Failed > 0 rejected by require_all_ok badge gate
    fail_s2 = tmp_path / "fail_s2.txt"
    fail_s2.write_text(
        _make_shard_text(k=2, n=2, discovered=2, files=["eval/test_b.py"], passed=0, failed=1),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="not green"):
        rfs.merge_suite_results([s1, fail_s2], out, expected_shards=2, require_all_ok=True)

    # Header vs timing-row count mismatch rejected
    mismatch = tmp_path / "mismatch.txt"
    mismatch_text = _make_shard_text(
        k=2, n=2, discovered=2, files=["eval/test_b.py"], passed=2, failed=0
    ).replace("2p 0f", "1p 0f")
    mismatch.write_text(mismatch_text, encoding="utf-8")
    with pytest.raises(ValueError, match="header/row count mismatch"):
        rfs.merge_suite_results([s1, mismatch], out, expected_shards=2)

    # Non-ASCII digits rejected by ASCII-only parser regexes
    non_ascii = tmp_path / "non_ascii.txt"
    non_ascii.write_text(
        _make_shard_text(k=2, n=2, discovered=2, files=["eval/test_b.py"]).replace(
            "Total: 2 passed", "Total: \u0662 passed"
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="missing or malformed Total header"):
        rfs.merge_suite_results([s1, non_ascii], out, expected_shards=2)

    # --summary-json symlink target refused
    sym_summary = tmp_path / "summary_sym.json"
    real_target = tmp_path / "summary_target.json"
    real_target.write_text("keep\n", encoding="utf-8")
    sym_summary.symlink_to(real_target)
    rc_sym = rfs._run_merge_cli(
        [
            "--merge-results",
            str(s1),
            str(s2),
            "--output",
            str(out),
            "--expected-shards",
            "2",
            "--expected-discovered",
            "2",
            "--summary-json",
            str(sym_summary),
        ]
    )
    assert rc_sym == 2
    assert real_target.read_text(encoding="utf-8") == "keep\n"


def test_merge_cli_rejects_unknown_flag_in_inputs(tmp_path: Path):
    """Unknown flags after --merge-results must fail closed, even if a matching file exists."""
    runner = _setup_sandbox(tmp_path)
    s1 = tmp_path / "s1.txt"
    bogus_file = tmp_path / "--unknown-flag"
    out = tmp_path / "out.txt"
    s1.write_text(_make_shard_text(k=1, n=2, discovered=2, files=["eval/test_a.py"]), encoding="utf-8")
    bogus_file.write_text(
        _make_shard_text(k=2, n=2, discovered=2, files=["eval/test_b.py"]), encoding="utf-8"
    )

    proc = _run_sandbox(
        runner,
        tmp_path,
        "--merge-results",
        str(s1),
        "--unknown-flag",
        "--output",
        str(out),
        "--expected-shards",
        "2",
    )
    assert proc.returncode == 2
    assert "unknown flag: --unknown-flag" in proc.stderr
    assert "merge failed:" not in proc.stderr
    assert not out.exists()

    proc_short = _run_sandbox(
        runner,
        tmp_path,
        "--merge-results",
        str(s1),
        "-x",
        "--output",
        str(out),
        "--expected-shards",
        "2",
    )
    assert proc_short.returncode == 2
    assert "unknown flag: -x" in proc_short.stderr
    assert "merge failed:" not in proc_short.stderr
    assert not out.exists()


@pytest.mark.parametrize(
    "case",
    ["zero_passed", "badge_ineligible_312"],
)
def test_merge_workflow_step_fails_closed_on_success(tmp_path: Path, case: str):
    """Execute the real merge-lpt-timings run: script and assert fail-closed exit."""
    raw_doc = yaml.safe_load(CI_YML.read_text(encoding="utf-8"))
    merge_step = next(
        st
        for st in raw_doc["jobs"]["merge-lpt-timings"]["steps"]
        if "--merge-results" in str(st.get("run") or "")
    )
    _setup_sandbox(tmp_path)
    (tmp_path / "eval" / "test_a.py").write_text("def test_a(): pass\n", encoding="utf-8")
    (tmp_path / "eval" / "test_b.py").write_text("def test_b(): pass\n", encoding="utf-8")

    for ver in ("3.11", "3.12", "3.13"):
        for k, fname in ((1, "eval/test_a.py"), (2, "eval/test_b.py")):
            d = tmp_path / "shard-artifacts" / f"full-suite-results-ubuntu-latest-py{ver}-shard-{k}"
            d.mkdir(parents=True, exist_ok=True)
            passed, failed = 1, 0
            if case == "zero_passed" and ver == "3.11":
                passed, failed = 0, 0
            elif case == "badge_ineligible_312" and ver == "3.12" and k == 2:
                passed, failed = 0, 1
            (d / "full_suite_results.txt").write_text(
                _make_shard_text(
                    k=k, n=2, discovered=2, files=[fname], passed=passed, failed=failed
                ),
                encoding="utf-8",
            )

    gh_out = tmp_path / "github_output.txt"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    py_shim = bin_dir / "python"
    py_shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    py_shim.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "EXPECTED_SHARDS": "2",
        "EXPECTED_VERSIONS": "3.11 3.12 3.13",
        "TEST_RESULT": "success",
        "GITHUB_OUTPUT": str(gh_out),
    }
    proc = subprocess.run(
        ["sh", "-c", merge_step["run"]],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode != 0, f"{case} unexpectedly exited 0:\n{proc.stdout}\n{proc.stderr}"


def test_ci_workflow_contract_positive_and_mutations():
    raw_doc = yaml.safe_load(CI_YML.read_text(encoding="utf-8"))
    assert isinstance(raw_doc, dict)
    assert _audit_ci_workflow(raw_doc) == []

    # Mutation 1: drop timeout-minutes on merge-lpt-timings
    m1 = copy.deepcopy(raw_doc)
    m1["jobs"]["merge-lpt-timings"].pop("timeout-minutes")
    assert _audit_ci_workflow(m1)

    # Mutation 2: swap SHA pin to mutable tag
    m2 = copy.deepcopy(raw_doc)
    m2["jobs"]["merge-lpt-timings"]["steps"][0]["uses"] = "actions/checkout@v7"
    assert _audit_ci_workflow(m2)

    # Mutation 3: inject ${{ matrix.shard }} inside run:
    m3 = copy.deepcopy(raw_doc)
    first_run = next(st for st in m3["jobs"]["test"]["steps"] if "run" in st)
    first_run["run"] += "\necho ${{ matrix.shard }}\n"
    assert _audit_ci_workflow(m3)

    # Mutation 4: drop main-push guard on merge-lpt-timings
    m4 = copy.deepcopy(raw_doc)
    m4["jobs"]["merge-lpt-timings"]["if"] = "always()"
    assert _audit_ci_workflow(m4)

    # Mutation 5: drop matrix.shard == 1 guard on test uv cache save
    m5 = copy.deepcopy(raw_doc)
    for st in m5["jobs"]["test"]["steps"]:
        if "Save uv cache" in str(st.get("name") or ""):
            st["if"] = str(st["if"]).replace(" && matrix.shard == 1", "")
    assert _audit_ci_workflow(m5)

    # Mutation 6: remove -shard- suffix on sharded upload artifact
    m6 = copy.deepcopy(raw_doc)
    for st in m6["jobs"]["test"]["steps"]:
        if st.get("name") == "Upload full_suite_results.txt (shard)":
            st["with"]["name"] = "full-suite-results-${{ matrix.os }}-py${{ matrix.python-version }}"
    assert _audit_ci_workflow(m6)

    # Mutation 7: drop needs.test.result == 'success' on unified badge upload
    m7 = copy.deepcopy(raw_doc)
    for st in m7["jobs"]["merge-lpt-timings"]["steps"]:
        if (st.get("with") or {}).get("name") == "full-suite-results-ubuntu-latest-py3.12":
            st["if"] = "always()"
    assert _audit_ci_workflow(m7)

    # Mutation 8: elevate permissions
    m8 = copy.deepcopy(raw_doc)
    m8["permissions"] = {"contents": "write"}
    assert _audit_ci_workflow(m8)

    # Mutation 9: drop --expected-discovered from merge step
    m9 = copy.deepcopy(raw_doc)
    for st in m9["jobs"]["merge-lpt-timings"]["steps"]:
        if "--merge-results" in str(st.get("run") or ""):
            st["run"] = st["run"].replace('--expected-discovered "$expected_discovered"', "")
    assert _audit_ci_workflow(m9)

    # Mutation 10: drop badge_eligible_312 check in final gate
    m10 = copy.deepcopy(raw_doc)
    for st in m10["jobs"]["merge-lpt-timings"]["steps"]:
        if "--merge-results" in str(st.get("run") or ""):
            st["run"] = st["run"].replace(' || [ "$badge_eligible_312" != "true" ]', "")
    assert _audit_ci_workflow(m10)

    # Mutation 11: elevate job-level permissions
    m11 = copy.deepcopy(raw_doc)
    m11["jobs"]["merge-lpt-timings"]["permissions"] = {"contents": "write"}
    assert _audit_ci_workflow(m11)

    # Mutation 12: drop matrix.shard == 1 on Prune uv cache
    m12 = copy.deepcopy(raw_doc)
    for st in m12["jobs"]["test"]["steps"]:
        if "Prune uv cache" in str(st.get("name") or ""):
            st["if"] = str(st["if"]).replace(" && matrix.shard == 1", "")
    assert _audit_ci_workflow(m12)

    # Mutation 13: drop !cancelled() on merge-lpt-timings
    m13 = copy.deepcopy(raw_doc)
    m13["jobs"]["merge-lpt-timings"]["if"] = str(m13["jobs"]["merge-lpt-timings"]["if"]).replace(
        " && !cancelled()", ""
    )
    assert _audit_ci_workflow(m13)

    # Mutation 14: drop overwrite: true on shard upload
    m14 = copy.deepcopy(raw_doc)
    for st in m14["jobs"]["test"]["steps"]:
        if st.get("name") == "Upload full_suite_results.txt (shard)":
            st["with"].pop("overwrite", None)
    assert _audit_ci_workflow(m14)
