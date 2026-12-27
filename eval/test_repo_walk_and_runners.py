"""Unit tests for PR-5: pruned repo walk, SHA-256 test-count cache, and single-process runners."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
for _p in (str(REPO_ROOT / "scripts"), str(REPO_ROOT / "infra")):
    if _p not in sys.path:
        sys.path.append(_p)

from scripts import (  # noqa: E402
    _repo_walk,
    doc_drift_check,
    gen_config_doc,
    gen_doc_meta,
    gen_mcp_tools_doc,
    gen_readme_badges,
    gen_schema_doc,
    generate_architecture_md,
    update_docs_all,
    verify_doc_meta,
    verify_rules_all,
)
from infra import agents_md_generator  # noqa: E402


# ---------------------------------------------------------------------------
# Pruned repo walk tests
# ---------------------------------------------------------------------------


def test_iter_repo_files_prunes_default_skip_dirs(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "mod.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "top.py").write_text("y = 2\n", encoding="utf-8")

    for skip_dir in _repo_walk.DEFAULT_SKIP_DIRS:
        d = tmp_path / skip_dir / "nested"
        d.mkdir(parents=True)
        (d / "noise.py").write_text("z = 3\n", encoding="utf-8")

        nested_skip = tmp_path / "pkg" / skip_dir
        nested_skip.mkdir(parents=True)
        (nested_skip / "nested_noise.py").write_text("w = 4\n", encoding="utf-8")

    found = [p.relative_to(tmp_path).as_posix() for p in _repo_walk.iter_repo_files(tmp_path, suffix=".py")]
    assert found == ["pkg/mod.py", "top.py"]


def test_iter_repo_files_skip_hidden_ignores_dot_ancestors(tmp_path: Path) -> None:
    dot_parent = tmp_path / ".t3_hidden_root" / "repo"
    (dot_parent / "src").mkdir(parents=True)
    (dot_parent / "src" / "keep.py").write_text("x = 1\n", encoding="utf-8")
    (dot_parent / ".secret_dir").mkdir(parents=True)
    (dot_parent / ".secret_dir" / "drop.py").write_text("x = 2\n", encoding="utf-8")
    (dot_parent / "src" / ".hidden.py").write_text("x = 3\n", encoding="utf-8")

    found = [
        p.relative_to(dot_parent).as_posix()
        for p in _repo_walk.iter_repo_files(dot_parent, suffix=".py", skip_hidden=True)
    ]
    assert found == ["src/keep.py"]


def test_iter_repo_files_pattern_matching_and_extra_skips(tmp_path: Path) -> None:
    (tmp_path / "search").mkdir()
    (tmp_path / "search" / "a.py").write_text("", encoding="utf-8")
    (tmp_path / "search" / "b.ts").write_text("", encoding="utf-8")
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "c.py").write_text("", encoding="utf-8")
    (tmp_path / "skipme").mkdir()
    (tmp_path / "skipme" / "d.py").write_text("", encoding="utf-8")

    by_base = [
        p.relative_to(tmp_path).as_posix()
        for p in _repo_walk.iter_repo_files(tmp_path, pattern="*.py", extra_skip_dirs={"skipme"})
    ]
    assert by_base == ["other/c.py", "search/a.py"]

    by_rel = [
        p.relative_to(tmp_path).as_posix()
        for p in _repo_walk.iter_repo_files(tmp_path, pattern="search/*.py")
    ]
    assert by_rel == ["search/a.py"]


def test_iter_repo_files_matches_all_tracked_python_files() -> None:
    deleted = {
        line.strip()
        for line in subprocess.check_output(
            ["git", "ls-files", "--deleted", "*.py"],
            cwd=REPO_ROOT,
            text=True,
        ).splitlines()
        if line.strip()
    }
    tracked = sorted(
        line.strip()
        for line in subprocess.check_output(
            ["git", "ls-files", "*.py"],
            cwd=REPO_ROOT,
            text=True,
        ).splitlines()
        if line.strip() and line.strip() not in deleted
    )
    walked = {
        p.relative_to(REPO_ROOT).as_posix()
        for p in _repo_walk.iter_repo_files(REPO_ROOT, suffix=".py")
    }
    missing = [rel for rel in tracked if rel not in walked]
    assert missing == [], f"Pruned walk missed tracked .py files: {missing[:10]}"


# ---------------------------------------------------------------------------
# Fail-closed SHA-256 test-count cache tests
# ---------------------------------------------------------------------------


def _make_fake_repo(root: Path) -> None:
    (root / "eval").mkdir(parents=True)
    (root / "tests").mkdir(parents=True)
    (root / "eval" / "test_a.py").write_text("def test_a(): pass\n", encoding="utf-8")
    (root / "tests" / "test_b.py").write_text("def test_b(): pass\n", encoding="utf-8")
    (root / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")


def test_test_count_cache_hit_and_invalidation(tmp_path: Path) -> None:
    _make_fake_repo(tmp_path)
    cache_path = tmp_path / ".cache" / "eval_test_count.json"
    calls = 0

    def collector(value: int):
        def _run() -> tuple[int | None, str]:
            nonlocal calls
            calls += 1
            return value, ""

        return _run

    # Miss populates cache
    count, err = _repo_walk.get_pytest_test_count(
        tmp_path,
        cache_path=cache_path,
        collector=collector(10),
        pytest_version="pytest 8.3.0",
        python_executable="/fake/python",
        env={},
    )
    assert (count, err, calls) == (10, "", 1)
    assert cache_path.is_file()

    # Unchanged inputs hit cache without calling collector
    count, err = _repo_walk.get_pytest_test_count(
        tmp_path,
        cache_path=cache_path,
        collector=collector(999),
        pytest_version="pytest 8.3.0",
        python_executable="/fake/python",
        env={},
    )
    assert (count, err, calls) == (10, "", 1)

    # Edit eval/**/*.py invalidates
    (tmp_path / "eval" / "test_a.py").write_text("def test_a(): pass\ndef test_a2(): pass\n", encoding="utf-8")
    count, _ = _repo_walk.get_pytest_test_count(
        tmp_path,
        cache_path=cache_path,
        collector=collector(11),
        pytest_version="pytest 8.3.0",
        python_executable="/fake/python",
        env={},
    )
    assert (count, calls) == (11, 2)

    # Edit tests/**/*.py invalidates
    (tmp_path / "tests" / "test_b.py").write_text("def test_b(): assert True\n", encoding="utf-8")
    count, _ = _repo_walk.get_pytest_test_count(
        tmp_path,
        cache_path=cache_path,
        collector=collector(12),
        pytest_version="pytest 8.3.0",
        python_executable="/fake/python",
        env={},
    )
    assert (count, calls) == (12, 3)

    # Add root conftest.py invalidates
    (tmp_path / "conftest.py").write_text("# root conftest\n", encoding="utf-8")
    count, _ = _repo_walk.get_pytest_test_count(
        tmp_path,
        cache_path=cache_path,
        collector=collector(13),
        pytest_version="pytest 8.3.0",
        python_executable="/fake/python",
        env={},
    )
    assert (count, calls) == (13, 4)

    # Edit pyproject.toml invalidates
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\nversion='1.0'\n", encoding="utf-8")
    count, _ = _repo_walk.get_pytest_test_count(
        tmp_path,
        cache_path=cache_path,
        collector=collector(14),
        pytest_version="pytest 8.3.0",
        python_executable="/fake/python",
        env={},
    )
    assert (count, calls) == (14, 5)

    # pytest --version change invalidates
    count, _ = _repo_walk.get_pytest_test_count(
        tmp_path,
        cache_path=cache_path,
        collector=collector(15),
        pytest_version="pytest 8.4.0",
        python_executable="/fake/python",
        env={},
    )
    assert (count, calls) == (15, 6)


def test_test_count_cache_bypass_on_no_cache_and_ci(tmp_path: Path) -> None:
    _make_fake_repo(tmp_path)
    cache_path = tmp_path / ".cache" / "eval_test_count.json"
    calls = 0

    def collector(value: int):
        def _run() -> tuple[int | None, str]:
            nonlocal calls
            calls += 1
            return value, ""

        return _run

    # Seed cache
    _repo_walk.get_pytest_test_count(
        tmp_path,
        cache_path=cache_path,
        collector=collector(20),
        pytest_version="pytest 8.3.0",
        python_executable="/fake/python",
        env={},
    )
    assert calls == 1

    # no_cache=True bypasses
    count, _ = _repo_walk.get_pytest_test_count(
        tmp_path,
        no_cache=True,
        cache_path=cache_path,
        collector=collector(21),
        pytest_version="pytest 8.3.0",
        python_executable="/fake/python",
        env={},
    )
    assert (count, calls) == (21, 2)

    # CI=true bypasses
    count, _ = _repo_walk.get_pytest_test_count(
        tmp_path,
        cache_path=cache_path,
        collector=collector(22),
        pytest_version="pytest 8.3.0",
        python_executable="/fake/python",
        env={"CI": "true"},
    )
    assert (count, calls) == (22, 3)

    # CI=0 / CI=false / CI="" still use cache
    for falsy in ("", "0", "false"):
        count, _ = _repo_walk.get_pytest_test_count(
            tmp_path,
            cache_path=cache_path,
            collector=collector(999),
            pytest_version="pytest 8.3.0",
            python_executable="/fake/python",
            env={"CI": falsy},
        )
        assert (count, calls) == (20, 3)


def test_test_count_cache_fails_closed_on_error_and_corruption(tmp_path: Path) -> None:
    _make_fake_repo(tmp_path)
    cache_path = tmp_path / ".cache" / "eval_test_count.json"

    # Corrupt JSON treated as miss
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text("{not json", encoding="utf-8")
    count, err = _repo_walk.get_pytest_test_count(
        tmp_path,
        cache_path=cache_path,
        collector=lambda: (42, ""),
        pytest_version="pytest 8.3.0",
        python_executable="/fake/python",
        env={},
    )
    assert (count, err) == (42, "")

    # Bool count rejected
    key = _repo_walk.compute_eval_test_cache_key(
        tmp_path,
        pytest_version="pytest 8.3.0",
        python_executable="/fake/python",
    )
    assert key is not None
    cache_path.write_text(json.dumps({"schema": 1, "key": key, "count": True}), encoding="utf-8")
    assert _repo_walk.read_cached_test_count(cache_path, key) is None

    # Collector failure does NOT fall back to stale cache
    cache_path.write_text(json.dumps({"schema": 1, "key": "stale-key", "count": 42}), encoding="utf-8")
    count, err = _repo_walk.get_pytest_test_count(
        tmp_path,
        cache_path=cache_path,
        collector=lambda: (None, "boom during collection"),
        pytest_version="pytest 8.3.0",
        python_executable="/fake/python",
        env={},
    )
    assert count is None
    assert "boom" in err


def test_consumers_delegate_to_shared_test_count_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[Path, bool]] = []

    def fake_get_count(root: Path, *, no_cache: bool = False):
        seen.append((root, no_cache))
        return 1234, ""

    monkeypatch.setattr(verify_doc_meta, "get_pytest_test_count", fake_get_count)
    monkeypatch.setattr(gen_doc_meta, "get_pytest_test_count", fake_get_count)
    monkeypatch.setattr(gen_readme_badges, "get_pytest_test_count", fake_get_count)

    assert verify_doc_meta._get_pytest_test_count(no_cache=False) == (1234, "")
    assert gen_doc_meta._collect_pytest_count(no_cache=True) == 1234
    assert gen_readme_badges._get_test_count_from_pytest(no_cache=False) == 1234
    assert seen == [
        (REPO_ROOT, False),
        (REPO_ROOT, True),
        (REPO_ROOT, False),
    ]


def test_iter_repo_files_top_level_skip_dirs_preserves_nested_dirs(tmp_path: Path) -> None:
    (tmp_path / "eval").mkdir()
    (tmp_path / "eval" / "top_skip.py").write_text("", encoding="utf-8")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "top_skip.py").write_text("", encoding="utf-8")
    (tmp_path / "search" / "eval").mkdir(parents=True)
    (tmp_path / "search" / "eval" / "keep_nested.py").write_text("", encoding="utf-8")
    (tmp_path / "save" / "scripts").mkdir(parents=True)
    (tmp_path / "save" / "scripts" / "keep_nested.py").write_text("", encoding="utf-8")

    found = [
        p.relative_to(tmp_path).as_posix()
        for p in _repo_walk.iter_repo_files(
            tmp_path,
            suffix=".py",
            top_level_skip_dirs={"eval", "scripts"},
        )
    ]
    assert found == ["save/scripts/keep_nested.py", "search/eval/keep_nested.py"]


def test_iter_repo_files_pattern_does_not_cross_slash_or_fold_case(tmp_path: Path) -> None:
    (tmp_path / "search" / "sub").mkdir(parents=True)
    (tmp_path / "search" / "a.py").write_text("", encoding="utf-8")
    (tmp_path / "search" / "sub" / "nested.py").write_text("", encoding="utf-8")
    (tmp_path / "search" / "UPPER.PY").write_text("", encoding="utf-8")
    (tmp_path / "other" / "search").mkdir(parents=True)
    (tmp_path / "other" / "search" / "b.py").write_text("", encoding="utf-8")

    found = [
        p.relative_to(tmp_path).as_posix()
        for p in _repo_walk.iter_repo_files(tmp_path, pattern="search/*.py")
    ]
    assert found == ["search/a.py"]

    base_found = [
        p.relative_to(tmp_path).as_posix()
        for p in _repo_walk.iter_repo_files(tmp_path, pattern="*.py")
    ]
    assert "search/UPPER.PY" not in base_found
    assert "search/a.py" in base_found


def test_pytest_addopts_cannot_poison_test_count_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _make_fake_repo(tmp_path)
    cache_path = tmp_path / ".cache" / "eval_test_count.json"

    seen_envs: list[dict[str, str]] = []

    def fake_run(cmd, *, capture_output, text, cwd, env, timeout):
        seen_envs.append(dict(env))
        if "--version" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "pytest 8.3.0\n", "")
        assert "PYTEST_ADDOPTS" not in env
        assert "ADDOPTS" not in env
        return subprocess.CompletedProcess(cmd, 0, "1 test collected in 0.01s\n", "")

    monkeypatch.setattr(subprocess, "run", fake_run)

    # First run with PYTEST_ADDOPTS & ADDOPTS set must bypass cache writes and strip env.
    count, err = _repo_walk.get_pytest_test_count(
        tmp_path,
        cache_path=cache_path,
        collector=lambda: (0, ""),
        pytest_version="pytest 8.3.0",
        python_executable="/fake/python",
        env={"PYTEST_ADDOPTS": "-k nonexistent", "ADDOPTS": "-k nope"},
    )
    assert (count, err) == (0, "")
    assert not cache_path.exists()

    # Real subprocess helper strips PYTEST_ADDOPTS and ADDOPTS before invoking pytest.
    count, err = _repo_walk.get_pytest_test_count(
        tmp_path,
        cache_path=cache_path,
        python_executable="/fake/python",
        env={"PYTEST_ADDOPTS": "-k nonexistent", "ADDOPTS": "-k nope"},
    )
    assert (count, err) == (1, "")
    assert not cache_path.exists()
    assert len(seen_envs) == 1
    assert "PYTEST_ADDOPTS" not in seen_envs[0]
    assert "ADDOPTS" not in seen_envs[0]

    # Clean run caches the real unfiltered count.
    count, err = _repo_walk.get_pytest_test_count(
        tmp_path,
        cache_path=cache_path,
        python_executable="/fake/python",
        env={},
    )
    assert (count, err) == (1, "")
    assert cache_path.is_file()
    stored = json.loads(cache_path.read_text(encoding="utf-8"))
    assert stored["count"] == 1


def test_test_count_cache_key_hashes_all_pytest_configs(tmp_path: Path) -> None:
    _make_fake_repo(tmp_path)
    base_key = _repo_walk.compute_eval_test_cache_key(
        tmp_path,
        pytest_version="pytest 8.3.0",
        python_executable="/fake/python",
    )
    assert base_key is not None

    prev_key = base_key
    for cfg_name in ("pytest.ini", "setup.cfg", "tox.ini"):
        (tmp_path / cfg_name).write_text("[pytest]\naddopts = -q\n", encoding="utf-8")
        new_key = _repo_walk.compute_eval_test_cache_key(
            tmp_path,
            pytest_version="pytest 8.3.0",
            python_executable="/fake/python",
        )
        assert new_key is not None
        assert new_key != prev_key, f"{cfg_name} did not invalidate cache key"
        prev_key = new_key


def test_write_cached_test_count_degrades_cleanly_on_oserror(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _make_fake_repo(tmp_path)
    cache_path = tmp_path / "readonly" / "eval_test_count.json"

    def fail_mkdir(self, *args, **kwargs):
        raise PermissionError("read-only filesystem")

    monkeypatch.setattr(Path, "mkdir", fail_mkdir)
    count, err = _repo_walk.get_pytest_test_count(
        tmp_path,
        cache_path=cache_path,
        collector=lambda: (7, ""),
        pytest_version="pytest 8.3.0",
        python_executable="/fake/python",
        env={},
    )
    assert (count, err) == (7, "")
    assert not cache_path.exists()

    # Also verify mkstemp OSError degrades cleanly.
    monkeypatch.undo()

    def fail_mkstemp(*args, **kwargs):
        raise PermissionError("read-only dir")

    monkeypatch.setattr(_repo_walk.tempfile, "mkstemp", fail_mkstemp)
    count, err = _repo_walk.get_pytest_test_count(
        tmp_path,
        cache_path=cache_path,
        collector=lambda: (9, ""),
        pytest_version="pytest 8.3.0",
        python_executable="/fake/python",
        env={},
    )
    assert (count, err) == (9, "")
    assert not cache_path.exists()


def test_test_count_cache_hardening_schema_bool_onerror_and_python_exe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _make_fake_repo(tmp_path)
    cache_path = tmp_path / ".cache" / "eval_test_count.json"
    key = _repo_walk.compute_eval_test_cache_key(
        tmp_path,
        pytest_version="pytest 8.3.0",
        python_executable="/fake/python",
    )
    assert key is not None

    # schema=true must be rejected (True == 1 in Python).
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(
        json.dumps({"schema": True, "key": key, "count": 5}),
        encoding="utf-8",
    )
    assert _repo_walk.read_cached_test_count(cache_path, key) is None

    # onerror during os.walk must fail closed and return None.
    real_walk = _repo_walk.os.walk

    def failing_walk(top, *, onerror=None, **kwargs):
        if onerror is not None:
            onerror(PermissionError("unreadable dir"))
        return iter(())

    monkeypatch.setattr(_repo_walk.os, "walk", failing_walk)
    assert (
        _repo_walk.compute_eval_test_cache_key(
            tmp_path,
            pytest_version="pytest 8.3.0",
            python_executable="/fake/python",
        )
        is None
    )
    monkeypatch.setattr(_repo_walk.os, "walk", real_walk)

    # python_executable must be forwarded to both version probe and collector.
    seen_cmds: list[list[str]] = []

    def fake_run(cmd, *, capture_output, text, cwd, env, timeout):
        seen_cmds.append(list(cmd))
        if "--version" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "pytest 8.3.0\n", "")
        return subprocess.CompletedProcess(cmd, 0, "3 tests collected in 0.01s\n", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    count, err = _repo_walk.get_pytest_test_count(
        tmp_path,
        cache_path=cache_path,
        python_executable="/custom/python3",
        env={},
    )
    assert (count, err) == (3, "")
    assert [cmd[0] for cmd in seen_cmds] == ["/custom/python3", "/custom/python3"]


def test_sys_path_keeps_repo_root_ahead_of_infra() -> None:
    repo_str = str(REPO_ROOT)
    infra_str = str(REPO_ROOT / "infra")
    assert sys.path.index(repo_str) < sys.path.index(infra_str)
    for mod in (verify_rules_all, update_docs_all, gen_doc_meta):
        assert Path(mod.__file__).resolve().parent == REPO_ROOT / "scripts"


# ---------------------------------------------------------------------------
# Single-process runner tests
# ---------------------------------------------------------------------------


def test_doc_drift_check_architecture_runs_without_subprocess(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbid_subprocess(*args, **kwargs):
        raise AssertionError("Nested subprocess should not be called in check_architecture_md")

    monkeypatch.setattr(subprocess, "run", forbid_subprocess)
    saved_path = sys.path[:]
    errors = doc_drift_check.check_architecture_md()
    assert isinstance(errors, list)
    assert sys.path == saved_path


def test_doc_drift_check_architecture_restores_path_and_catches_system_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scripts_dir = tmp_path / "scripts"
    docs_dir = tmp_path / "docs"
    scripts_dir.mkdir()
    docs_dir.mkdir()
    (scripts_dir / "generate_architecture_md.py").write_text(
        "def generate_doc():\n    raise SystemExit(2)\n",
        encoding="utf-8",
    )
    (docs_dir / "architecture.md").write_text("# arch\n", encoding="utf-8")

    monkeypatch.setattr(doc_drift_check, "REPO", tmp_path)
    saved_path = sys.path[:]
    errors = doc_drift_check.check_architecture_md()
    assert sys.path == saved_path
    assert str(tmp_path) not in sys.path
    assert len(errors) == 1
    assert "Generator failed:" in errors[0]
    assert "scripts.generate_architecture_md" not in sys.modules or (
        Path(sys.modules["scripts.generate_architecture_md"].__file__).resolve()
        == (REPO_ROOT / "scripts" / "generate_architecture_md.py").resolve()
    )


def test_verify_rules_all_catches_injected_failure_and_reports_all(
    capsys: pytest.CaptureFixture[str],
) -> None:
    executed: list[str] = []

    def ok_check() -> int:
        executed.append("ok")
        return 0

    def fail_exit_2() -> int:
        executed.append("fail_2")
        return 2

    def fail_system_exit() -> int:
        executed.append("fail_sysexit")
        raise SystemExit(1)

    rc = verify_rules_all.run_checks(
        checks=[
            ("ok", ok_check),
            ("injected_rule", fail_exit_2),
            ("second_failure", fail_system_exit),
        ],
        cwd=None,
    )
    assert rc == 2
    assert executed == ["ok", "fail_2", "fail_sysexit"]
    stderr = capsys.readouterr().err
    assert "injected_rule (exit 2)" in stderr
    assert "second_failure (exit 1)" in stderr


def test_verify_rules_all_success_banner(capsys: pytest.CaptureFixture[str]) -> None:
    rc = verify_rules_all.run_checks(checks=[("ok", lambda: 0)], cwd=None)
    assert rc == 0
    assert "All rule guards pass" in capsys.readouterr().out


def test_verify_rules_all_gathers_once(monkeypatch: pytest.MonkeyPatch) -> None:
    from scripts import (
        check_agents_md,
        check_benchmark_literals,
        check_secrets,
        check_todo_markers,
        check_ts_sdk_drift,
        check_worktrees,
    )

    gather_calls = 0
    seen_gather: list[dict] = []
    real_gather = agents_md_generator.gather

    def counting_gather():
        nonlocal gather_calls
        gather_calls += 1
        return real_gather()

    def fake_verify_doc_meta(argv, *, gather_data=None):
        seen_gather.append(gather_data)
        return 0

    monkeypatch.setattr(agents_md_generator, "gather", counting_gather)
    monkeypatch.setattr(check_worktrees, "main", lambda: 0)
    monkeypatch.setattr(check_todo_markers, "main", lambda: 0)
    monkeypatch.setattr(check_secrets, "main", lambda: 0)
    monkeypatch.setattr(check_agents_md, "main", lambda: 0)
    monkeypatch.setattr(check_benchmark_literals, "main", lambda argv=None: 0)
    monkeypatch.setattr(doc_drift_check, "main", lambda argv=None: 0)
    monkeypatch.setattr(verify_doc_meta, "main", fake_verify_doc_meta)
    monkeypatch.setattr(check_ts_sdk_drift, "main", lambda: 0)

    rc = verify_rules_all.run_checks(cwd=None)
    assert rc == 0
    assert gather_calls == 1
    assert len(seen_gather) == 1
    assert seen_gather[0] is not None


def test_verify_rules_all_gather_failure_does_not_abort_other_guards(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from scripts import (
        check_agents_md,
        check_benchmark_literals,
        check_secrets,
        check_todo_markers,
        check_ts_sdk_drift,
        check_worktrees,
    )

    ran: list[str] = []

    def boom_gather():
        raise RuntimeError("tool_registry exploded")

    monkeypatch.setattr(agents_md_generator, "gather", boom_gather)
    monkeypatch.setattr(check_worktrees, "main", lambda: (ran.append("worktrees"), 0)[1])
    monkeypatch.setattr(check_todo_markers, "main", lambda: (ran.append("todo"), 0)[1])
    monkeypatch.setattr(check_secrets, "main", lambda: (ran.append("secrets"), 0)[1])
    monkeypatch.setattr(check_agents_md, "main", lambda: (ran.append("agents"), 0)[1])
    monkeypatch.setattr(
        check_benchmark_literals,
        "main",
        lambda argv=None: (ran.append("bench"), 0)[1],
    )
    monkeypatch.setattr(
        doc_drift_check,
        "main",
        lambda argv=None: (ran.append("drift"), 0)[1],
    )
    monkeypatch.setattr(
        verify_doc_meta,
        "main",
        lambda argv=None, *, gather_data=None: (ran.append("meta"), 0)[1],
    )
    monkeypatch.setattr(check_ts_sdk_drift, "main", lambda: (ran.append("ts_sdk"), 0)[1])

    rc = verify_rules_all.run_checks(cwd=None)
    assert rc == 1
    assert ran == ["worktrees", "todo", "secrets", "agents", "bench", "drift", "ts_sdk"]
    stderr = capsys.readouterr().err
    assert "verify_doc_meta (exit 1)" in stderr
    assert "tool_registry exploded" in stderr


def test_update_docs_all_failed_test_count_never_recollects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbid_collect(*args, **kwargs):
        raise AssertionError("Downstream step must not re-run pytest --collect-only")

    monkeypatch.setattr(gen_doc_meta, "_collect_pytest_count", forbid_collect)
    monkeypatch.setattr(gen_readme_badges, "_get_test_count_from_pytest", forbid_collect)
    monkeypatch.setattr(verify_doc_meta, "_get_pytest_test_count", forbid_collect)

    seen_doc_meta: list[tuple[int | None, str] | None] = []
    seen_verify: list[tuple[int | None, str] | None] = []
    seen_badges: list[tuple[int | None, str] | None] = []

    def fake_doc_meta(argv=None, *, gather_data=None, test_count_override=None, test_count_result=None):
        seen_doc_meta.append(test_count_result)
        return 0

    def fake_verify(argv=None, *, gather_data=None, test_count_result=None):
        seen_verify.append(test_count_result)
        return 0

    def fake_badges(argv=None, *, test_count_override=None, test_count_result=None):
        seen_badges.append(test_count_result)
        return 0

    monkeypatch.setattr(gen_doc_meta, "main", fake_doc_meta)
    monkeypatch.setattr(verify_doc_meta, "main", fake_verify)
    monkeypatch.setattr(gen_readme_badges, "main", fake_badges)

    failed_result: tuple[int | None, str] = (None, "err")
    steps = dict(
        update_docs_all._build_default_steps(
            gather_data={"schema_version": 84},
            test_count_result=failed_result,
        )
    )
    assert steps["gen_doc_meta"]() == 0
    assert steps["verify_doc_meta"]() == 0
    assert steps["gen_readme_badges"]() == 0
    assert seen_doc_meta == [failed_result]
    assert seen_verify == [failed_result]
    assert seen_badges == [failed_result]


def test_gen_doc_meta_and_badges_skip_recollect_on_failed_test_count_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbid_collect(*args, **kwargs):
        raise AssertionError("Must not re-run pytest collection when test_count_result is supplied")

    monkeypatch.setattr(gen_doc_meta, "_collect_pytest_count", forbid_collect)
    monkeypatch.setattr(gen_readme_badges, "_get_test_count_from_pytest", forbid_collect)

    meta_path = tmp_path / "_meta.json"
    meta_path.write_text(json.dumps({"num_tests": 777}), encoding="utf-8")
    monkeypatch.setattr(
        gen_doc_meta,
        "get_meta_for_json",
        lambda *, gather_data=None: {"schema_version": 84, "num_tests": None},
    )
    assert (
        gen_doc_meta.main(
            ["--meta-path", str(meta_path)],
            gather_data={"schema_version": 84},
            test_count_result=(None, "err"),
        )
        == 0
    )
    assert json.loads(meta_path.read_text(encoding="utf-8"))["num_tests"] == 777

    readme_path = tmp_path / "README.md"
    readme_path.write_text("![tests](https://img.shields.io/badge/tests-1%2B-blue)\n", encoding="utf-8")
    monkeypatch.setattr(gen_readme_badges, "README", readme_path)
    monkeypatch.setattr(gen_readme_badges, "_count_tests", lambda: 321)
    assert gen_readme_badges.main([], test_count_result=(None, "err")) == 0
    assert "badge/tests-321\\+-blue" in readme_path.read_text(encoding="utf-8")


def test_update_docs_all_shares_gather_and_test_count_and_fails_fast(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    gather_calls = 0
    count_calls = 0

    def fake_gather():
        nonlocal gather_calls
        gather_calls += 1
        return {"schema_version": 84}

    def fake_get_count(root: Path, *, no_cache: bool = False):
        nonlocal count_calls
        count_calls += 1
        return 4321, ""

    monkeypatch.setattr(agents_md_generator, "gather", fake_gather)
    monkeypatch.setattr(_repo_walk, "get_pytest_test_count", fake_get_count)
    monkeypatch.setattr(
        update_docs_all,
        "_build_default_steps",
        lambda *, gather_data, test_count_result: [
            ("step_ok", lambda: 0),
            ("step_fail", lambda: 3),
            ("step_never", lambda: (_ for _ in ()).throw(AssertionError("should stop"))),
        ],
    )

    rc = update_docs_all.run_steps(cwd=None)
    assert rc == 3
    assert gather_calls == 1
    assert count_calls == 1
    assert "step_fail" in capsys.readouterr().err


def test_update_docs_generators_match_standalone_bytes() -> None:
    """Confirm shared/in-process generator outputs match standalone subprocess stdout."""
    arch_proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; sys.path.insert(0, '.'); from scripts import generate_architecture_md as m; sys.stdout.write(m.generate_doc())",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert generate_architecture_md.generate_doc() == arch_proc.stdout

    from scripts._docgen_markers import assemble, extract_manual

    for module_name, mod, rel_target in (
        ("gen_mcp_tools_doc", gen_mcp_tools_doc, "docs/reference/mcp-tools.md"),
        ("gen_schema_doc", gen_schema_doc, "docs/reference/schema.md"),
        ("gen_config_doc", gen_config_doc, "docs/reference/configuration.md"),
    ):
        proc = subprocess.run(
            [sys.executable, f"scripts/{module_name}.py", "--stdout"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        target = REPO_ROOT / rel_target
        existing = target.read_text(encoding="utf-8") if target.exists() else ""
        expected = assemble(mod.generate_doc(), extract_manual(existing))
        assert proc.stdout == expected + "\n"
