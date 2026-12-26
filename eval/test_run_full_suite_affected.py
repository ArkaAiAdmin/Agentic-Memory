"""Unit tests for eval/run_full_suite.py --affected AST reverse-import selector."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from eval import run_full_suite as rfs


def _build_synthetic_repo(root: Path) -> list[Path]:
    """Create a tiny synthetic repo with transitive + relative imports."""
    (root / "pkg").mkdir(parents=True)
    (root / "eval").mkdir(parents=True)
    (root / "tests").mkdir(parents=True)

    (root / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (root / "pkg" / "leaf.py").write_text("VALUE = 42\n", encoding="utf-8")
    (root / "pkg" / "mid.py").write_text(
        "from . import leaf\n\ndef get():\n    return leaf.VALUE\n",
        encoding="utf-8",
    )
    (root / "pkg" / "unrelated.py").write_text("OTHER = 1\n", encoding="utf-8")

    t_mid = root / "eval" / "test_mid.py"
    t_mid.write_text(
        "from pkg.mid import get\n\ndef test_get():\n    assert get() == 42\n",
        encoding="utf-8",
    )
    t_unrelated = root / "eval" / "test_unrelated.py"
    t_unrelated.write_text(
        "from pkg.unrelated import OTHER\n\ndef test_other():\n    assert OTHER == 1\n",
        encoding="utf-8",
    )
    t_root = root / "tests" / "test_root_leaf.py"
    t_root.write_text(
        "import pkg.leaf\n\ndef test_leaf():\n    assert pkg.leaf.VALUE == 42\n",
        encoding="utf-8",
    )
    return sorted([t_mid, t_unrelated, t_root])


def test_direct_test_edit_selects_only_that_test(tmp_path: Path) -> None:
    all_tests = _build_synthetic_repo(tmp_path)
    selected, failed_closed, reason = rfs.select_affected_tests(
        all_tests,
        repo_root=tmp_path,
        changed_files=["eval/test_unrelated.py"],
    )
    assert failed_closed is False
    assert [p.relative_to(tmp_path).as_posix() for p in selected] == ["eval/test_unrelated.py"]
    assert "selected:1/3" in reason


def test_module_edit_selects_direct_and_transitive_importers(tmp_path: Path) -> None:
    all_tests = _build_synthetic_repo(tmp_path)
    selected, failed_closed, _reason = rfs.select_affected_tests(
        all_tests,
        repo_root=tmp_path,
        changed_files=["pkg/leaf.py"],
    )
    assert failed_closed is False
    assert [p.relative_to(tmp_path).as_posix() for p in selected] == [
        "eval/test_mid.py",
        "tests/test_root_leaf.py",
    ]


@pytest.mark.parametrize(
    "changed_path",
    [
        "conftest.py",
        "eval/conftest.py",
        "migrations/085_new_table.sql",
        "memory.toml",
        "pyproject.toml",
        "eval/run_full_suite.py",
        "infra/db.py",
        "infra/config.py",
        "scripts/verify.mjs",
        "docs/unknown_file.md",
        "pkg/does_not_exist.py",
    ],
)
def test_global_or_unknown_file_fails_closed_to_full_suite(
    tmp_path: Path, changed_path: str
) -> None:
    all_tests = _build_synthetic_repo(tmp_path)
    selected, failed_closed, _reason = rfs.select_affected_tests(
        all_tests,
        repo_root=tmp_path,
        changed_files=[changed_path],
    )
    assert failed_closed is True
    assert selected == all_tests


def test_unparseable_python_file_fails_closed(tmp_path: Path) -> None:
    all_tests = _build_synthetic_repo(tmp_path)
    (tmp_path / "pkg" / "broken.py").write_text("def oops(:\n", encoding="utf-8")
    selected, failed_closed, reason = rfs.select_affected_tests(
        all_tests,
        repo_root=tmp_path,
        changed_files=["pkg/leaf.py"],
    )
    assert failed_closed is True
    assert selected == all_tests
    assert "parse_error" in reason


def test_git_diff_failure_fails_closed(tmp_path: Path) -> None:
    all_tests = _build_synthetic_repo(tmp_path)
    with patch.object(rfs, "_detect_changed_files", return_value=None):
        selected, failed_closed, reason = rfs.select_affected_tests(
            all_tests,
            repo_root=tmp_path,
        )
    assert failed_closed is True
    assert selected == all_tests
    assert reason == "git_diff_failed"


def test_detect_changed_files_rejects_option_injection(tmp_path: Path) -> None:
    assert rfs._detect_changed_files(tmp_path, base_ref="--exec=id") is None


def test_detect_changed_files_fails_on_git_error(tmp_path: Path) -> None:
    fail_proc = subprocess.CompletedProcess(["git"], returncode=128, stdout="", stderr="fatal")
    with patch.object(rfs.subprocess, "run", return_value=fail_proc):
        assert rfs._detect_changed_files(tmp_path, base_ref="origin/main") is None


def test_detect_changed_files_reports_both_sides_of_rename_and_non_ascii(tmp_path: Path) -> None:
    def _git(*args: str) -> None:
        subprocess.run(
            ["git", *args],
            cwd=str(tmp_path),
            check=True,
            capture_output=True,
            text=True,
        )

    _git("init")
    _git("config", "user.email", "test@example.com")
    _git("config", "user.name", "Test")
    _git("config", "diff.renames", "true")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "old.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / "pkg" / "café.py").write_text("CAFE = 2\n", encoding="utf-8")
    _git("add", ".")
    _git("commit", "-m", "init")

    _git("mv", "pkg/old.py", "pkg/new.py")
    (tmp_path / "pkg" / "café.py").write_text("CAFE = 3\n", encoding="utf-8")

    changed = rfs._detect_changed_files(tmp_path, base_ref="HEAD")
    assert changed is not None
    assert "pkg/old.py" in changed
    assert "pkg/new.py" in changed
    assert "pkg/café.py" in changed

    # Verify select_affected_tests fails closed on the deleted side of the rename
    (tmp_path / "eval").mkdir()
    t_new = tmp_path / "eval" / "test_new.py"
    t_new.write_text("import pkg.new\n", encoding="utf-8")
    selected, failed_closed, reason = rfs.select_affected_tests(
        [t_new],
        repo_root=tmp_path,
        changed_files=[p for p in changed if p != "pkg/café.py"],
    )
    assert failed_closed is True
    assert selected == [t_new]
    assert "unknown_python_file:pkg/old.py" in reason


def test_detect_changed_files_uses_no_renames_z_and_double_dash(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, returncode=0, stdout="pkg/a.py\0pkg/b.py\0", stderr="")

    with patch.object(rfs.subprocess, "run", side_effect=_fake_run):
        res = rfs._detect_changed_files(tmp_path, base_ref="origin/main")
    assert res == ["pkg/a.py", "pkg/b.py"]
    assert calls[0] == [
        "git",
        "-c",
        "core.quotePath=false",
        "diff",
        "--name-only",
        "--no-renames",
        "-z",
        "origin/main",
        "--",
    ]
    assert "-z" in calls[1]
    assert "core.quotePath=false" in calls[1]


def test_string_literal_subprocess_source_read_and_subdir_imports(tmp_path: Path) -> None:
    all_tests = _build_synthetic_repo(tmp_path)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "helper_mod.py").write_text("H = 1\n", encoding="utf-8")
    (tmp_path / "pkg" / "cli_worker.py").write_text("RUN = 1\n", encoding="utf-8")
    (tmp_path / "dashboard").mkdir()
    (tmp_path / "dashboard" / "tab_ops.py").write_text("OPS = 1\n", encoding="utf-8")

    # Test referencing pkg.cli_worker via subprocess "-m" string literal
    t_sub = tmp_path / "eval" / "test_subproc.py"
    t_sub.write_text(
        'import subprocess, sys\n'
        'def test_s():\n'
        '    subprocess.run([sys.executable, "-m", "pkg.cli_worker"])\n',
        encoding="utf-8",
    )
    # Test reading dashboard/tab_ops.py via source-text path literal
    t_src = tmp_path / "eval" / "test_src_read.py"
    t_src.write_text(
        'from pathlib import Path\n'
        'def test_r():\n'
        '    assert "OPS" in Path("dashboard/tab_ops.py").read_text()\n',
        encoding="utf-8",
    )
    # Test referencing cli_worker.py by basename literal
    t_base = tmp_path / "eval" / "test_basename.py"
    t_base.write_text(
        'TARGET = "cli_worker.py"\n',
        encoding="utf-8",
    )
    # Test importing scripts/helper_mod.py via bare sys.path subdir import
    t_bare = tmp_path / "eval" / "test_bare_subdir.py"
    t_bare.write_text(
        'import helper_mod\n',
        encoding="utf-8",
    )
    # Test patching pkg.leaf.VALUE by string literal
    t_patch = tmp_path / "eval" / "test_patch_leaf.py"
    t_patch.write_text(
        'from unittest.mock import patch\n'
        'def test_p():\n'
        '    with patch("pkg.leaf.VALUE", 99):\n'
        '        pass\n',
        encoding="utf-8",
    )
    extended = sorted([*all_tests, t_sub, t_src, t_base, t_bare, t_patch])

    sel_cli, fc_cli, _ = rfs.select_affected_tests(
        extended, repo_root=tmp_path, changed_files=["pkg/cli_worker.py"]
    )
    assert fc_cli is False
    assert {p.relative_to(tmp_path).as_posix() for p in sel_cli} == {
        "eval/test_subproc.py",
        "eval/test_basename.py",
    }

    sel_ops, fc_ops, _ = rfs.select_affected_tests(
        extended, repo_root=tmp_path, changed_files=["dashboard/tab_ops.py"]
    )
    assert fc_ops is False
    assert [p.relative_to(tmp_path).as_posix() for p in sel_ops] == ["eval/test_src_read.py"]

    sel_sub, fc_sub, _ = rfs.select_affected_tests(
        extended, repo_root=tmp_path, changed_files=["scripts/helper_mod.py"]
    )
    assert fc_sub is False
    assert [p.relative_to(tmp_path).as_posix() for p in sel_sub] == ["eval/test_bare_subdir.py"]

    sel_leaf, fc_leaf, _ = rfs.select_affected_tests(
        extended, repo_root=tmp_path, changed_files=["pkg/leaf.py"]
    )
    assert fc_leaf is False
    assert "eval/test_patch_leaf.py" in {p.relative_to(tmp_path).as_posix() for p in sel_leaf}


def test_dynamic_import_in_changed_or_caller_fails_closed(tmp_path: Path) -> None:
    all_tests = _build_synthetic_repo(tmp_path)
    (tmp_path / "pkg" / "dyn_self.py").write_text(
        "import importlib\n"
        "def load(name):\n"
        "    return importlib.import_module(name)\n",
        encoding="utf-8",
    )
    t_dyn = tmp_path / "eval" / "test_dyn_self.py"
    t_dyn.write_text("import pkg.dyn_self\n", encoding="utf-8")
    extended = sorted([*all_tests, t_dyn])

    sel, fc, reason = rfs.select_affected_tests(
        extended, repo_root=tmp_path, changed_files=["pkg/dyn_self.py"]
    )
    assert fc is True
    assert sel == extended
    assert reason == "dynamic_import:pkg/dyn_self.py"

    # Non-constant __import__ in a transitive caller also fails closed
    (tmp_path / "pkg" / "caller.py").write_text(
        "import pkg.unrelated\n"
        "def dyn(n):\n"
        "    return __import__(n)\n",
        encoding="utf-8",
    )
    sel2, fc2, reason2 = rfs.select_affected_tests(
        extended, repo_root=tmp_path, changed_files=["pkg/unrelated.py"]
    )
    assert fc2 is True
    assert sel2 == extended
    assert reason2 == "dynamic_import:pkg/caller.py"


def test_lazy_imports_hub_is_global_fail_closed(tmp_path: Path) -> None:
    all_tests = _build_synthetic_repo(tmp_path)
    selected, failed_closed, reason = rfs.select_affected_tests(
        all_tests,
        repo_root=tmp_path,
        changed_files=["infra/_lazy_imports.py"],
    )
    assert failed_closed is True
    assert selected == all_tests
    assert reason == "global_file:infra/_lazy_imports.py"


def test_no_changes_selects_empty_without_fail_closed(tmp_path: Path) -> None:
    all_tests = _build_synthetic_repo(tmp_path)
    selected, failed_closed, reason = rfs.select_affected_tests(
        all_tests,
        repo_root=tmp_path,
        changed_files=[],
    )
    assert failed_closed is False
    assert selected == []
    assert reason == "no_changes"


def test_parse_affected_args() -> None:
    assert rfs._parse_affected_args([]) == (False, None)
    assert rfs._parse_affected_args(["--affected"]) == (True, None)
    assert rfs._parse_affected_args(["--affected", "--base", "main"]) == (True, "main")
    assert rfs._parse_affected_args(["--affected", "--base=origin/main"]) == (True, "origin/main")
    # Missing or blank --base must return "" so _detect_changed_files fails closed.
    assert rfs._parse_affected_args(["--affected", "--base="]) == (True, "")
    assert rfs._parse_affected_args(["--affected", "--base", ""]) == (True, "")
    assert rfs._parse_affected_args(["--affected", "--base", "   "]) == (True, "")
    assert rfs._parse_affected_args(["--affected", "--base"]) == (True, "")
    assert rfs._detect_changed_files(Path("."), base_ref="") is None


def test_partial_affected_uses_separate_results_file(tmp_path: Path) -> None:
    eval_dir = tmp_path / "eval"
    eval_dir.mkdir()
    (eval_dir / "test_a.py").write_text("def test_a():\n    assert True\n", encoding="utf-8")
    (eval_dir / "test_b.py").write_text("def test_b():\n    assert True\n", encoding="utf-8")
    results_dir = eval_dir / "results"
    results_dir.mkdir()
    full_results = results_dir / "full_suite_results.txt"
    sentinel = "SENTINEL FULL TIMINGS\n"
    full_results.write_text(sentinel, encoding="utf-8")

    with (
        patch.object(rfs, "HERE", eval_dir),
        patch.object(rfs, "REPO_ROOT", tmp_path),
        patch.object(rfs, "sys") as mock_sys,
        patch.object(rfs, "_compute_slot", None),
        patch.object(
            rfs,
            "select_affected_tests",
            return_value=([eval_dir / "test_a.py"], False, "selected:1/2"),
        ),
        patch.object(
            rfs,
            "_run_pytest_batch",
            return_value={
                "files": [eval_dir / "test_a.py"],
                "rc": 0,
                "dur": 0.1,
                "timed_out": False,
                "is_segfault": False,
                "all_slow": False,
                "output": "",
                "totals": rfs._empty_counts(),
                "per_file": {"eval/test_a.py": {**rfs._empty_counts(), "passed": 1}},
                "per_file_dur": {"eval/test_a.py": 0.1},
                "per_file_msgs": {},
            },
        ),
    ):
        mock_sys.argv = ["run_full_suite.py", "--affected"]
        mock_sys.exit = lambda code: code
        rc = rfs.main()

    assert rc == 0
    assert full_results.read_text(encoding="utf-8") == sentinel
    affected_results = results_dir / "affected_suite_results.txt"
    assert affected_results.exists()
    assert "eval/test_a.py" in affected_results.read_text(encoding="utf-8")
