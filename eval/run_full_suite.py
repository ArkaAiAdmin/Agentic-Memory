#!/usr/bin/env python3
"""Run the full agentic-memory test suite across balanced persistent shard workers.

Packs test files from both ``eval/`` and ``tests/`` into 6–8 balanced pytest
shard subprocesses (LPT bin-packing using prior timings or file size) instead
of spawning 400+ fresh Python/pytest processes per run.  Files marked with
``@pytest.mark.isolate_native`` or invoking ``os.kill(os.getpid(), ...)`` /
``signal.SIGSEGV`` / ``signal.SIGABRT`` run in dedicated single-file
subprocesses.  If a multi-file shard crashes with a signal or times out, its
files are retried individually to pinpoint the culprit without masking sibling
failures.

Counts and per-file timings are parsed from JUnit XML reports (--junit-xml).
"""

from __future__ import annotations

import ast
from collections import deque
import contextlib
from dataclasses import dataclass
import json
import math
import os
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

VENV_PYTHON = Path(sys.executable)
if not VENV_PYTHON.exists():
    VENV_PYTHON = REPO_ROOT / ".venv" / "bin" / "python"
    if not VENV_PYTHON.exists():
        VENV_PYTHON = REPO_ROOT / "venv" / "bin" / "python"

try:
    from eval._fixtures import bootstrap_temp_db_clean
except Exception:
    bootstrap_temp_db_clean = None

try:
    from eval._compute_slot import compute_slot as _compute_slot
except ImportError:
    _compute_slot = None

_active_procs: set[subprocess.Popen[str]] = set()
_active_procs_lock = threading.Lock()
_shutting_down = threading.Event()


def _terminate_proc(proc: subprocess.Popen[str], *, force: bool = False) -> None:
    """Signal a pytest child (and its POSIX process group) without raising."""
    if proc.poll() is not None:
        return
    if os.name != "nt":
        sig = signal.SIGKILL if force else signal.SIGTERM
        try:
            os.killpg(proc.pid, sig)
            return
        except ProcessLookupError:
            return
        except OSError:
            pass
    with contextlib.suppress(OSError):
        if force:
            proc.kill()
        else:
            proc.terminate()


def _terminate_active_procs(grace_s: float = 2.5) -> None:
    """Set shutdown flag, signal active child groups, wait briefly, then SIGKILL survivors."""
    _shutting_down.set()
    with _active_procs_lock:
        procs = list(_active_procs)
    for proc in procs:
        _terminate_proc(proc, force=False)
    if grace_s > 0 and procs:
        deadline = time.monotonic() + grace_s
        while time.monotonic() < deadline:
            if all(p.poll() is not None for p in procs):
                return
            time.sleep(0.02)
    survivors = [p for p in procs if p.poll() is None]
    for proc in survivors:
        _terminate_proc(proc, force=True)
    if survivors:
        kill_deadline = time.monotonic() + 0.5
        while time.monotonic() < kill_deadline:
            if all(p.poll() is not None for p in survivors):
                return
            time.sleep(0.02)

_ISOLATE_PATTERN = re.compile(
    r"pytest\.mark\.isolate_native|os\.kill\(\s*os\.getpid\(\)|signal\.SIGSEGV|signal\.SIGABRT"
)
_TIMING_LINE_RE = re.compile(r"^\s*([0-9]+\.[0-9]+)s\s*\|\s*(\S+)\s*\|")
_MATRIX_SHARD_RE = re.compile(r"^([0-9]+)/([0-9]+)$")
_MATRIX_SPLIT_ID = "commit-intrinsic-v1"
_TOTAL_LINE_RE = re.compile(
    r"^Total:\s*([0-9]+)\s*passed,\s*([0-9]+)\s*failed,\s*([0-9]+)\s*skipped,\s*([0-9]+)\s*xfailed"
    r"(?:\s*\(Suite wall:\s*([0-9]+(?:\.[0-9]+)?)s,\s*aggregate:\s*([0-9]+(?:\.[0-9]+)?)s,\s*"
    r"shards:\s*([0-9]+),\s*isolated:\s*([0-9]+)\))?$"
)
_PASSED_FILES_RE = re.compile(r"^Passed files:\s*([0-9]+)$")
_FAILED_FILES_RE = re.compile(r"^Failed/segfault files:\s*([0-9]+)$")
_SHARD_META_RE = re.compile(
    r"^Matrix shard:\s*([0-9]+)/([0-9]+)\s*"
    r"\(discovered:\s*([0-9]+),\s*split:\s*([A-Za-z0-9._-]+),\s*shard_files:\s*([0-9]+)"
    r"(?:,\s*errors:\s*([0-9]+),\s*xpassed:\s*([0-9]+))?\)$"
)
_MERGED_ROW_RE = re.compile(
    r"^\s*([0-9]+\.[0-9]{2})s\s*\|\s*([^|\s]+)\s*\|\s*([0-9]+)p\s+([0-9]+)f\s*\|\s*(.+?)\s*$"
)
_STATUS_ENTRY_RE = re.compile(r"^\s*(PASSED|FAILED):\s*(\S+)\s*$")


@dataclass(frozen=True)
class _ParsedShard:
    shard_index: int
    shard_total: int
    discovered: int
    split_id: str
    shard_files: int
    passed: int
    failed: int
    skipped: int
    xfailed: int
    errors: int
    xpassed: int
    wall_s: float
    aggregate_s: float
    isolated: int
    passed_names: list[str]
    failed_names: list[str]
    timing_rows: list[tuple[float, str, str, int, int]]
    failure_body: str

_SHARD_TIMEOUT_S = 150
_ISOLATED_TIMEOUT_S = 180
_SUITE_DEADLINE_S = 600


def _resolve_shard_timeout(shard_size: int) -> int:
    """Scale shard timeout proportionally with file count (150s floor)."""
    return max(_SHARD_TIMEOUT_S, shard_size * 4)
_HEAVY_ISOLATED_FILES = frozenset({
    "test_multiwriter_reconciler_fleet.py",
    "test_write_contention_no_spin.py",
    "test_soft_delete.py",
    "test_save_pipeline_behavioral.py",
})

_template_db: Path | None = None
_template_db_dir: Path | None = None
_template_db_lock = threading.Lock()


def _label_for(path: Path) -> str:
    return (
        path.relative_to(REPO_ROOT).as_posix()
        if path.is_relative_to(REPO_ROOT)
        else path.name
    )


def _get_template_db() -> Path:
    """Return a cached, immutable template DB path, creating it once per run."""
    global _template_db, _template_db_dir
    if _template_db is not None and _template_db.exists():
        return _template_db
    with _template_db_lock:
        if _template_db is not None and _template_db.exists():
            return _template_db
        tmp_dir = Path(tempfile.mkdtemp(prefix="ami_runner_tpl_"))
        tpl = tmp_dir / "template.db"
        if bootstrap_temp_db_clean is not None:
            bootstrap_temp_db_clean(tpl)
        else:
            conn = sqlite3.connect(str(tpl), timeout=30.0)
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA busy_timeout = 30000")
                from fact import ensure_facts_schema
                from infra.db_migrations import run_schema_setup

                run_schema_setup(conn)
                ensure_facts_schema(conn)
                conn.commit()
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                conn.execute("PRAGMA journal_mode=DELETE")
                conn.commit()
            finally:
                conn.close()
        _template_db_dir = tmp_dir
        _template_db = tpl
        return tpl


_LOW_CONTENTION_ENV_VARS = (
    "T3CODE_THREAD_ID",
    "T3_ACP_MCP_ENDPOINT",
    "ANTIGRAVITY_APP_DATA_DIR",
    "T3_AGENT",
)


def _resolve_default_workers(env: dict[str, str] | None = None) -> int:
    """Right-size default shard workers from CPU count and low-contention envs."""
    environ = os.environ if env is None else env
    workers = min(8, max(4, (os.cpu_count() or 4) // 2))
    if any(environ.get(name) for name in _LOW_CONTENTION_ENV_VARS):
        workers = min(workers, 4)
    return workers


_AFFECTED_SKIP_DIRS = frozenset({
    ".git",
    "venv",
    ".venv",
    "__pycache__",
    "node_modules",
    "ide",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "memory",
    "build",
    "dist",
    "results",
})
_AFFECTED_GLOBAL_EXACT = frozenset({
    "conftest.py",
    "eval/conftest.py",
    "tests/conftest.py",
    "memory.toml",
    "pyproject.toml",
    "pytest.ini",
    "setup.py",
    "setup.cfg",
    "Makefile",
    "uv.lock",
    "eval/run_full_suite.py",
    "eval/_fixtures.py",
    "eval/_compute_slot.py",
    "infra/_lazy_imports.py",
    "scripts/verify.mjs",
})
_AFFECTED_SYS_PATH_SUBDIRS = ("eval", "cron", "infra", "scripts", "dashboard")
_MOD_LITERAL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$")
_DYNAMIC_IMPORT_FUNCS = frozenset({"import_module", "__import__", "run_module"})
_STRING_IMPORT_FUNCS = _DYNAMIC_IMPORT_FUNCS | frozenset({"patch", "find_spec", "reload"})
_AFFECTED_GLOBAL_PREFIXES = (
    "migrations/",
    "infra/db",
    "infra/migration",
    "infra/config",
    "infra/connection",
    "infra/saga",
    "infra/lock_manager",
)


def _normalize_repo_path(raw: str) -> str:
    """Normalize a git-reported path to a clean POSIX repo-relative string."""
    p = raw.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def _is_global_affected_path(rel_path: str) -> bool:
    """Return True if changing *rel_path* must fail closed to the full suite."""
    norm = _normalize_repo_path(rel_path)
    if not norm:
        return True
    if norm in _AFFECTED_GLOBAL_EXACT:
        return True
    name = Path(norm).name
    if name == "conftest.py" or (name.startswith("requirements") and name.endswith(".txt")):
        return True
    return norm.startswith(_AFFECTED_GLOBAL_PREFIXES)


def _parse_affected_args(argv: list[str]) -> tuple[bool, str | None]:
    """Parse ``--affected`` and optional ``--base <ref>`` flags from argv."""
    affected = False
    base_ref: str | None = None
    idx = 0
    while idx < len(argv):
        arg = argv[idx]
        if arg == "--affected":
            affected = True
        elif arg.startswith("--base="):
            val = arg.split("=", 1)[1].strip()
            base_ref = val if val else ""
        elif arg == "--base":
            if idx + 1 < len(argv):
                val = argv[idx + 1].strip()
                base_ref = val if val else ""
                idx += 1
            else:
                base_ref = ""
        idx += 1
    return affected, base_ref


def _parse_git_z_paths(stdout: str) -> list[str]:
    """Parse NUL-delimited git path output into normalized repo-relative paths."""
    paths: list[str] = []
    for entry in stdout.split("\0"):
        if not entry:
            continue
        norm = _normalize_repo_path(entry)
        if norm:
            paths.append(norm)
    return paths


def _detect_changed_files(repo_root: Path, base_ref: str | None = None) -> list[str] | None:
    """Return repo-relative changed paths, or None when git diff fails."""
    if base_ref is not None and (not base_ref or base_ref.startswith("-")):
        return None
    changed: set[str] = set()
    try:
        if base_ref is not None:
            proc = subprocess.run(
                [
                    "git",
                    "-c",
                    "core.quotePath=false",
                    "diff",
                    "--name-only",
                    "--no-renames",
                    "-z",
                    base_ref,
                    "--",
                ],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                timeout=15,
            )
            if proc.returncode != 0:
                return None
            changed.update(_parse_git_z_paths(proc.stdout))
        else:
            proc = subprocess.run(
                [
                    "git",
                    "-c",
                    "core.quotePath=false",
                    "diff",
                    "--name-only",
                    "--no-renames",
                    "-z",
                    "HEAD",
                    "--",
                ],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                timeout=15,
            )
            if proc.returncode != 0:
                # Fallback for repos without an initial HEAD commit.
                for extra_args in (
                    ["-c", "core.quotePath=false", "diff", "--name-only", "--no-renames", "-z", "--"],
                    [
                        "-c",
                        "core.quotePath=false",
                        "diff",
                        "--cached",
                        "--name-only",
                        "--no-renames",
                        "-z",
                        "--",
                    ],
                ):
                    sub = subprocess.run(
                        ["git", *extra_args],
                        cwd=str(repo_root),
                        capture_output=True,
                        text=True,
                        timeout=15,
                    )
                    if sub.returncode != 0:
                        return None
                    changed.update(_parse_git_z_paths(sub.stdout))
            else:
                changed.update(_parse_git_z_paths(proc.stdout))

        untracked = subprocess.run(
            [
                "git",
                "-c",
                "core.quotePath=false",
                "ls-files",
                "--others",
                "--exclude-standard",
                "-z",
            ],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=15,
        )
        if untracked.returncode != 0:
            return None
        changed.update(_parse_git_z_paths(untracked.stdout))
    except (OSError, subprocess.SubprocessError):
        return None
    return sorted(changed)


def _iter_repo_python_files(repo_root: Path) -> list[Path]:
    """Yield repo Python files while skipping venvs, caches, IDE, and benchmark subtrees."""
    py_files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(repo_root):
        rel_dir = Path(dirpath).relative_to(repo_root).as_posix()
        pruned: list[str] = []
        for d in sorted(dirnames):
            if d in _AFFECTED_SKIP_DIRS or d.startswith("."):
                continue
            if rel_dir == "eval" and d == "longmemeval_v2":
                continue
            pruned.append(d)
        dirnames[:] = pruned
        for fname in sorted(filenames):
            if fname.endswith(".py"):
                py_files.append(Path(dirpath) / fname)
    return py_files


def _docstring_constant_ids(tree: ast.AST) -> set[int]:
    """Return ``id(node)`` for module/class/function docstring Constant nodes."""
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                ids.add(id(body[0].value))
    return ids


def _call_func_name(node: ast.Call) -> str:
    """Return the bare function or method name called by *node*."""
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _build_reverse_import_graph(
    repo_root: Path,
) -> tuple[dict[str, set[str]], set[str], list[str], set[str]]:
    """Build AST reverse-import graph: ``(reverse_imports, known_rels, parse_errors, dynamic_import_files)``."""
    py_files = _iter_repo_python_files(repo_root)
    mod_to_rel: dict[str, str] = {}
    subdir_mod_to_rels: dict[str, set[str]] = {}
    basename_py_to_rels: dict[str, set[str]] = {}
    rel_to_pkg: dict[str, list[str]] = {}
    known_rels: set[str] = set()

    for path in py_files:
        rel_path = path.relative_to(repo_root)
        rel = rel_path.as_posix()
        known_rels.add(rel)
        basename_py_to_rels.setdefault(path.name, set()).add(rel)
        parts = list(rel_path.with_suffix("").parts)
        if parts and parts[-1] == "__init__":
            pkg_parts = parts[:-1]
            if pkg_parts:
                mod_to_rel[".".join(pkg_parts)] = rel
            rel_to_pkg[rel] = pkg_parts
            if len(pkg_parts) >= 2 and pkg_parts[0] in _AFFECTED_SYS_PATH_SUBDIRS:
                subdir_mod_to_rels.setdefault(".".join(pkg_parts[1:]), set()).add(rel)
        else:
            mod_to_rel[".".join(parts)] = rel
            rel_to_pkg[rel] = parts[:-1]
            if len(parts) >= 2 and parts[0] in _AFFECTED_SYS_PATH_SUBDIRS:
                subdir_mod_to_rels.setdefault(".".join(parts[1:]), set()).add(rel)

    reverse_imports: dict[str, set[str]] = {}
    parse_errors: list[str] = []
    dynamic_import_files: set[str] = set()

    def _add_edge(target_rel: str, importer_rel: str) -> None:
        if target_rel != importer_rel:
            reverse_imports.setdefault(target_rel, set()).add(importer_rel)

    def _add_candidate(mod_name: str, importer_rel: str, *, include_subdir: bool = True) -> None:
        if not mod_name:
            return
        cur = mod_name
        while cur:
            target_rel = mod_to_rel.get(cur)
            if target_rel is not None:
                _add_edge(target_rel, importer_rel)
            if include_subdir:
                for sub_rel in subdir_mod_to_rels.get(cur, ()):
                    _add_edge(sub_rel, importer_rel)
            if "." not in cur:
                break
            cur = cur.rsplit(".", 1)[0]

    def _add_string_literal(value: str, importer_rel: str, *, in_import_call: bool) -> None:
        raw = value.strip()
        if not raw or "\n" in raw or " " in raw:
            return
        norm = _normalize_repo_path(raw)
        if norm in known_rels:
            _add_edge(norm, importer_rel)
            return
        if norm.endswith(".py") and "/" not in norm:
            for target_rel in basename_py_to_rels.get(norm, ()):
                _add_edge(target_rel, importer_rel)
            return
        if _MOD_LITERAL_RE.match(raw) and ("." in raw or in_import_call):
            _add_candidate(raw, importer_rel, include_subdir=True)

    for path in py_files:
        rel = path.relative_to(repo_root).as_posix()
        try:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=rel)
        except (OSError, UnicodeDecodeError, SyntaxError, ValueError):
            parse_errors.append(rel)
            continue

        docstring_ids = _docstring_constant_ids(tree)
        pkg_parts = rel_to_pkg.get(rel, [])
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    _add_candidate(alias.name, rel)
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0:
                    base = node.module or ""
                else:
                    up = node.level - 1
                    if up > len(pkg_parts):
                        continue
                    prefix = pkg_parts[: len(pkg_parts) - up] if up else pkg_parts
                    base = ".".join(prefix + ([node.module] if node.module else []))
                if base:
                    _add_candidate(base, rel)
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    full = f"{base}.{alias.name}" if base else alias.name
                    _add_candidate(full, rel)
            elif isinstance(node, ast.Call):
                fname = _call_func_name(node)
                if fname in _DYNAMIC_IMPORT_FUNCS:
                    target_arg: ast.AST | None = node.args[0] if node.args else None
                    if target_arg is None:
                        for kw in node.keywords:
                            if kw.arg == "name":
                                target_arg = kw.value
                                break
                    if (
                        target_arg is None
                        or not (isinstance(target_arg, ast.Constant) and isinstance(target_arg.value, str))
                    ):
                        dynamic_import_files.add(rel)
                    elif fname in _DYNAMIC_IMPORT_FUNCS:
                        _add_string_literal(target_arg.value, rel, in_import_call=True)
                elif fname in _STRING_IMPORT_FUNCS and node.args:
                    first = node.args[0]
                    if isinstance(first, ast.Constant) and isinstance(first.value, str):
                        _add_string_literal(first.value, rel, in_import_call=True)
            elif (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in docstring_ids
            ):
                _add_string_literal(node.value, rel, in_import_call=False)

    return reverse_imports, known_rels, parse_errors, dynamic_import_files


def select_affected_tests(
    all_test_files: list[Path],
    *,
    repo_root: Path = REPO_ROOT,
    changed_files: list[str] | None = None,
    base_ref: str | None = None,
) -> tuple[list[Path], bool, str]:
    """Select affected test files using AST reverse imports; fail closed on risk.

    Returns ``(selected_tests, failed_closed, reason)``.
    """
    if changed_files is None:
        changed_files = _detect_changed_files(repo_root, base_ref=base_ref)
    if changed_files is None:
        return list(all_test_files), True, "git_diff_failed"
    if not changed_files:
        return [], False, "no_changes"

    norm_changed = [_normalize_repo_path(p) for p in changed_files]
    for rel in norm_changed:
        if _is_global_affected_path(rel):
            return list(all_test_files), True, f"global_file:{rel}"
        if not rel.endswith(".py"):
            return list(all_test_files), True, f"unmapped_file:{rel}"

    reverse_imports, known_rels, parse_errors, dynamic_import_files = _build_reverse_import_graph(
        repo_root
    )
    if parse_errors:
        return list(all_test_files), True, f"parse_error:{parse_errors[0]}"

    test_by_rel = {
        f.relative_to(repo_root).as_posix() if f.is_relative_to(repo_root) else f.name: f
        for f in all_test_files
    }

    selected_rels: set[str] = set()
    for rel in norm_changed:
        if rel not in known_rels:
            return list(all_test_files), True, f"unknown_python_file:{rel}"
        visited: set[str] = {rel}
        queue: deque[str] = deque([rel])
        matched_for_file: set[str] = set()
        if rel in test_by_rel:
            matched_for_file.add(rel)
        while queue:
            cur = queue.popleft()
            if cur in dynamic_import_files:
                return list(all_test_files), True, f"dynamic_import:{cur}"
            for importer in reverse_imports.get(cur, ()):
                if importer in visited:
                    continue
                visited.add(importer)
                if importer in test_by_rel:
                    matched_for_file.add(importer)
                queue.append(importer)
        if not matched_for_file:
            return list(all_test_files), True, f"no_importers:{rel}"
        selected_rels.update(matched_for_file)

    selected = [f for rel, f in sorted(test_by_rel.items()) if rel in selected_rels]
    return selected, False, f"selected:{len(selected)}/{len(all_test_files)}"


def _resolve_num_shards(
    shardable_count: int, max_workers: int, has_prior_timings: bool
) -> int:
    """Compute shard count: 2x workers with warm timings, 3x when cold."""
    if shardable_count <= 0:
        return 0
    multiplier = 2 if has_prior_timings else 3
    return min(shardable_count, max(1, max_workers) * multiplier)


def _resolve_include_slow(argv: list[str], env: dict[str, str] | None = None) -> bool:
    """Resolve whether slow-marked tests should run (CLI flags override env)."""
    environ = os.environ if env is None else env
    for idx, arg in enumerate(argv):
        if arg == "--fast" or arg == "-m=not slow":
            return False
        if arg == "-m" and idx + 1 < len(argv) and argv[idx + 1].strip() == "not slow":
            return False
    if "--include-slow" in argv:
        return True
    if environ.get("INCLUDE_SLOW") == "0" or environ.get("MEMORY_TEST_INCLUDE_SLOW") == "0":
        return False
    return (
        environ.get("INCLUDE_SLOW") == "1"
        or environ.get("MEMORY_TEST_INCLUDE_SLOW") == "1"
    )


def _build_base_env() -> dict[str, str]:
    base = os.environ.copy()
    base["KMP_DUPLICATE_LIB_OK"] = "TRUE"
    base["OMP_NUM_THREADS"] = "1"
    base["OPENBLAS_NUM_THREADS"] = "1"
    base["MKL_NUM_THREADS"] = "1"
    base["VECLIB_MAXIMUM_THREADS"] = "1"
    base["NUMEXPR_NUM_THREADS"] = "1"
    base["TORCH_NUM_THREADS"] = "1"
    base["TOKENIZERS_PARALLELISM"] = "false"
    base["RAYON_NUM_THREADS"] = "1"
    base["OBJC_DISABLE_INITIALIZE_FORK_SAFETY"] = "YES"
    base["HF_HUB_OFFLINE"] = "1"
    base.setdefault("MEMORY_SQLITE_CACHE_SIZE", "-2000")
    base.setdefault("MEMORY_SQLITE_MMAP_SIZE", "0")
    # Keep existing test runner parity; eval/conftest.py also configures test drift policy.
    base["MEMORY_FAIL_ON_INTEGRITY_DRIFT"] = "0"
    base["PYTHONPATH"] = str(REPO_ROOT)
    return base


def _needs_isolation(test_file: Path) -> bool:
    """Return True if *test_file* requests native/process isolation."""
    if test_file.name in _HEAVY_ISOLATED_FILES:
        return True
    try:
        text = test_file.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    # Never isolate the contract test itself merely because it writes a temp
    # script string containing signal.SIGSEGV; isolate both runner contract
    # suites explicitly so nested pytest subprocesses get the 60s timeout.
    if test_file.name in {"test_run_full_suite_contract.py", "test_run_full_suite_sharding.py"}:
        return True
    return bool(_ISOLATE_PATTERN.search(text))


def _load_prior_timings(results_path: Path) -> dict[str, float]:
    """Load per-file durations from the previous full_suite_results.txt."""
    weights: dict[str, float] = {}
    if not results_path.exists():
        return weights
    try:
        for line in results_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            m = _TIMING_LINE_RE.match(line)
            if m:
                val = float(m.group(1))
                if math.isfinite(val) and val > 0.0:
                    weights[m.group(2)] = val
    except (OSError, ValueError):
        return {}
    return weights


def _intrinsic_file_weight(path: Path) -> float:
    """Commit-intrinsic deterministic weight (file size) for outer matrix splits."""
    try:
        raw = path.stat().st_size / 10_000.0
    except OSError:
        return 1.0
    if not math.isfinite(raw) or raw <= 0.0:
        return 0.25
    return max(raw, 0.25)


def _file_weight(path: Path, prior_timings: dict[str, float]) -> float:
    label = _label_for(path)
    raw = prior_timings.get(label)
    if (
        raw is not None
        and not isinstance(raw, bool)
        and isinstance(raw, (int, float))
        and math.isfinite(raw)
        and raw > 0.0
    ):
        return max(float(raw), 0.05)
    return _intrinsic_file_weight(path)


def _parse_matrix_shard_value(raw: object) -> tuple[int, int]:
    """Strictly parse a ``<k>/<n>`` matrix shard spec (rejects bool, whitespace, invalid bounds)."""
    if isinstance(raw, bool) or not isinstance(raw, str):
        raise ValueError(f"invalid --matrix-shard value: {raw!r}")
    m = _MATRIX_SHARD_RE.fullmatch(raw)
    if not m:
        raise ValueError(f"malformed --matrix-shard value (expected <k>/<n>): {raw!r}")
    shard_index = int(m.group(1))
    shard_total = int(m.group(2))
    if shard_total < 1 or shard_index < 1 or shard_index > shard_total:
        raise ValueError(
            f"out-of-range --matrix-shard value {raw!r}: require 1 <= k <= n and n >= 1"
        )
    return shard_index, shard_total


def _parse_matrix_shard_args(argv: list[str]) -> tuple[int, int] | None:
    """Parse at most one ``--matrix-shard <k>/<n>`` flag from argv."""
    parsed: tuple[int, int] | None = None
    idx = 0
    while idx < len(argv):
        arg = argv[idx]
        if arg == "--matrix-shard":
            if parsed is not None:
                raise ValueError("duplicate --matrix-shard flag")
            if idx + 1 >= len(argv):
                raise ValueError("--matrix-shard requires a <k>/<n> argument")
            parsed = _parse_matrix_shard_value(argv[idx + 1])
            idx += 2
            continue
        if arg.startswith("--matrix-shard="):
            if parsed is not None:
                raise ValueError("duplicate --matrix-shard flag")
            parsed = _parse_matrix_shard_value(arg.split("=", 1)[1])
        idx += 1
    return parsed


def _partition_matrix_shards(files: list[Path], num_shards: int) -> list[list[Path]]:
    """Deterministically partition *files* into exactly *num_shards* disjoint buckets.

    Uses commit-intrinsic weights (file size + ``_label_for``) so independent
    matrix VMs always agree on the outer split regardless of LPT cache state.
    Preserves empty tail buckets when ``num_shards > len(files)``.
    """
    if isinstance(num_shards, bool) or not isinstance(num_shards, int) or num_shards < 1:
        raise ValueError(f"invalid num_shards: {num_shards!r}")
    by_label: dict[str, Path] = {}
    for f in sorted(files, key=_label_for):
        lbl = _label_for(f)
        if lbl in by_label:
            raise ValueError(f"duplicate test file label: {lbl}")
        by_label[lbl] = f
    ordered = [by_label[lbl] for lbl in sorted(by_label)]
    buckets: list[list[Path]] = [[] for _ in range(num_shards)]
    if not ordered:
        return buckets
    loads = [0.0] * num_shards
    weighted = sorted(
        ((_intrinsic_file_weight(f), _label_for(f), f) for f in ordered),
        key=lambda item: (-item[0], item[1]),
    )
    for weight, _, path in weighted:
        idx = min(range(num_shards), key=lambda i: (loads[i], i))
        buckets[idx].append(path)
        loads[idx] += weight
    return [sorted(b, key=_label_for) for b in buckets]


def _read_regular_file_utf8(path: Path) -> str:
    """Read a regular non-symlink UTF-8 file fail-closed using O_NOFOLLOW + fstat."""
    if path.is_symlink():
        raise ValueError(f"refusing symlink input: {path}")
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"input is not a regular file: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(str(path), flags)
    chunks: list[bytes] = []
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"input is not a regular file: {path}")
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        os.close(fd)
    text = b"".join(chunks).decode("utf-8")
    if not text.strip():
        raise ValueError(f"input file is empty: {path}")
    return text


def _write_text_atomic(path: Path, payload: str, *, label: str = "output") -> None:
    """Atomically write UTF-8 text, refusing symlink targets."""
    if path.is_symlink():
        raise ValueError(f"refusing to overwrite symlink {label}: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".merge_tmp_", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp_name, str(path))
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _parse_shard_results_text(text: str, source_label: str) -> _ParsedShard:
    """Strictly parse and validate one sharded ``full_suite_results.txt`` payload."""
    if "WORKER ERROR: suite deadline exceeded" in text:
        raise ValueError(f"{source_label}: suite deadline exceeded (incomplete shard)")

    lines = text.splitlines()
    if not lines:
        raise ValueError(f"{source_label}: empty results file")

    total_m = _TOTAL_LINE_RE.match(lines[0])
    if not total_m:
        raise ValueError(f"{source_label}: missing or malformed Total header")
    passed = int(total_m.group(1))
    failed = int(total_m.group(2))
    skipped = int(total_m.group(3))
    xfailed = int(total_m.group(4))
    wall_s = float(total_m.group(5) or 0.0)
    agg_s = float(total_m.group(6) or 0.0)
    isolated = int(total_m.group(8) or 0)

    passed_files: int | None = None
    failed_files: int | None = None
    shard_meta: tuple[int, int, int, str, int, int, int] | None = None
    timings_idx: int | None = None
    failure_idx: int | None = None

    for i, line in enumerate(lines):
        if passed_files is None and (m := _PASSED_FILES_RE.match(line)):
            passed_files = int(m.group(1))
        elif failed_files is None and (m := _FAILED_FILES_RE.match(line)):
            failed_files = int(m.group(1))
        elif shard_meta is None and (m := _SHARD_META_RE.match(line)):
            k = int(m.group(1))
            n = int(m.group(2))
            discovered = int(m.group(3))
            split_id = m.group(4)
            shard_files = int(m.group(5))
            errors = int(m.group(6) or 0)
            xpassed = int(m.group(7) or 0)
            shard_meta = (k, n, discovered, split_id, shard_files, errors, xpassed)
        elif timings_idx is None and line.startswith("All File Timings"):
            timings_idx = i
        elif timings_idx is not None and failure_idx is None and line.startswith("Failure details:"):
            failure_idx = i

    if passed_files is None or failed_files is None:
        raise ValueError(f"{source_label}: missing Passed/Failed files counts")
    if shard_meta is None:
        raise ValueError(f"{source_label}: missing Matrix shard metadata header")
    if timings_idx is None or failure_idx is None or failure_idx <= timings_idx:
        raise ValueError(f"{source_label}: missing All File Timings or Failure details section")

    k, n, discovered, split_id, shard_files, errors, xpassed = shard_meta
    if n < 1 or k < 1 or k > n:
        raise ValueError(f"{source_label}: invalid shard index {k}/{n}")
    if discovered < 1:
        raise ValueError(f"{source_label}: invalid discovered count {discovered}")
    if passed_files + failed_files != shard_files:
        raise ValueError(
            f"{source_label}: file count mismatch ({passed_files} + {failed_files} != {shard_files})"
        )

    passed_names: list[str] = []
    failed_names: list[str] = []
    seen_status: set[str] = set()
    for line in lines[1:timings_idx]:
        sm = _STATUS_ENTRY_RE.match(line)
        if not sm:
            continue
        kind, name = sm.group(1), sm.group(2)
        if name in seen_status:
            raise ValueError(f"{source_label}: duplicate status entry for {name}")
        seen_status.add(name)
        if kind == "PASSED":
            passed_names.append(name)
        else:
            failed_names.append(name)
    if len(passed_names) != passed_files or len(failed_names) != failed_files:
        raise ValueError(
            f"{source_label}: status listing count mismatch "
            f"(got {len(passed_names)}p/{len(failed_names)}f, expected {passed_files}p/{failed_files}f)"
        )

    timing_rows: list[tuple[float, str, str, int, int]] = []
    seen_timing: set[str] = set()
    for line in lines[timings_idx + 1 : failure_idx]:
        if not line.strip():
            continue
        tm = _MERGED_ROW_RE.match(line)
        if not tm:
            raise ValueError(f"{source_label}: malformed timing row: {line!r}")
        dur = float(tm.group(1))
        name = tm.group(2)
        p_cnt = int(tm.group(3))
        f_cnt = int(tm.group(4))
        st_text = tm.group(5)
        if not math.isfinite(dur) or dur < 0.0:
            raise ValueError(f"{source_label}: invalid duration {dur!r} for {name}")
        if name in seen_timing:
            raise ValueError(f"{source_label}: duplicate timing row for {name}")
        seen_timing.add(name)
        timing_rows.append((dur, name, st_text, p_cnt, f_cnt))

    if len(timing_rows) != shard_files:
        raise ValueError(
            f"{source_label}: timing row count {len(timing_rows)} != shard_files {shard_files}"
        )
    if seen_timing != seen_status:
        raise ValueError(f"{source_label}: timing rows do not match PASSED/FAILED status entries")

    row_passed = sum(r[3] for r in timing_rows)
    row_failed = sum(r[4] for r in timing_rows)
    if row_passed != passed or row_failed != failed:
        raise ValueError(
            f"{source_label}: header/row count mismatch "
            f"(rows {row_passed}p/{row_failed}f != header {passed}p/{failed}f)"
        )

    if shard_files == 0:
        if k <= discovered:
            raise ValueError(
                f"{source_label}: empty shard {k}/{n} unexpected for discovered={discovered}"
            )
        if passed != 0 or failed != 0 or skipped != 0 or xfailed != 0 or errors != 0 or xpassed != 0:
            raise ValueError(f"{source_label}: empty shard carries non-zero test counts")

    failure_body = "\n".join(lines[failure_idx + 1 :]).strip()
    return _ParsedShard(
        shard_index=k,
        shard_total=n,
        discovered=discovered,
        split_id=split_id,
        shard_files=shard_files,
        passed=passed,
        failed=failed,
        skipped=skipped,
        xfailed=xfailed,
        errors=errors,
        xpassed=xpassed,
        wall_s=wall_s,
        aggregate_s=agg_s,
        isolated=isolated,
        passed_names=passed_names,
        failed_names=failed_names,
        timing_rows=timing_rows,
        failure_body=failure_body,
    )


def merge_suite_results(
    result_paths: list[Path],
    output_path: Path,
    *,
    expected_shards: int | None = None,
    expected_discovered: int | None = None,
    require_all_ok: bool = False,
) -> dict[str, object]:
    """Validate, merge, and atomically write sharded ``full_suite_results.txt`` files."""
    if not result_paths:
        raise ValueError("merge_suite_results requires at least one shard result file")
    if expected_shards is not None and (
        isinstance(expected_shards, bool) or not isinstance(expected_shards, int) or expected_shards < 1
    ):
        raise ValueError(f"invalid expected_shards: {expected_shards!r}")
    if expected_discovered is not None and (
        isinstance(expected_discovered, bool)
        or not isinstance(expected_discovered, int)
        or expected_discovered < 1
    ):
        raise ValueError(f"invalid expected_discovered: {expected_discovered!r}")
    if output_path.is_symlink():
        raise ValueError(f"refusing to overwrite symlink output: {output_path}")

    parsed_shards = [
        _parse_shard_results_text(_read_regular_file_utf8(path), str(path))
        for path in result_paths
    ]

    shard_total = parsed_shards[0].shard_total
    discovered = parsed_shards[0].discovered
    split_id = parsed_shards[0].split_id

    if expected_shards is not None and shard_total != expected_shards:
        raise ValueError(f"shard_total mismatch: got {shard_total}, expected {expected_shards}")
    if expected_discovered is not None and discovered != expected_discovered:
        raise ValueError(f"discovered mismatch: got {discovered}, expected {expected_discovered}")

    seen_indices: set[int] = set()
    all_passed_names: list[str] = []
    all_failed_names: list[str] = []
    all_timing_rows: list[tuple[float, str, str, int, int]] = []
    seen_files: set[str] = set()
    failure_bodies: list[str] = []

    tot_passed = 0
    tot_failed = 0
    tot_skipped = 0
    tot_xfailed = 0
    tot_errors = 0
    tot_xpassed = 0
    tot_isolated = 0
    max_wall = 0.0
    sum_agg = 0.0

    for sh in parsed_shards:
        if sh.shard_total != shard_total:
            raise ValueError(f"inconsistent shard_total across shards: {sh.shard_total} != {shard_total}")
        if sh.discovered != discovered:
            raise ValueError(f"inconsistent discovered count across shards: {sh.discovered} != {discovered}")
        if sh.split_id != split_id:
            raise ValueError(f"inconsistent split_id across shards: {sh.split_id!r} != {split_id!r}")
        if sh.shard_index in seen_indices:
            raise ValueError(f"duplicate shard index {sh.shard_index}/{shard_total}")
        seen_indices.add(sh.shard_index)

        tot_passed += sh.passed
        tot_failed += sh.failed
        tot_skipped += sh.skipped
        tot_xfailed += sh.xfailed
        tot_errors += sh.errors
        tot_xpassed += sh.xpassed
        tot_isolated += sh.isolated
        max_wall = max(max_wall, sh.wall_s)
        sum_agg += sh.aggregate_s

        for name in (*sh.passed_names, *sh.failed_names):
            if name in seen_files:
                raise ValueError(f"duplicate test file across shards: {name}")
            seen_files.add(name)
        all_passed_names.extend(sh.passed_names)
        all_failed_names.extend(sh.failed_names)
        all_timing_rows.extend(sh.timing_rows)
        if sh.failure_body:
            failure_bodies.append(sh.failure_body)

    expected_indices = set(range(1, shard_total + 1))
    if seen_indices != expected_indices:
        missing = sorted(expected_indices - seen_indices)
        raise ValueError(f"missing shard(s) for {shard_total}-way split: {missing}")

    if len(seen_files) != discovered:
        raise ValueError(
            f"merged file count {len(seen_files)} != expected discovered count {discovered}"
        )

    badge_eligible = (
        tot_passed > 0
        and tot_failed == 0
        and len(all_failed_names) == 0
        and tot_errors == 0
        and tot_xpassed == 0
    )
    if require_all_ok and not badge_eligible:
        raise ValueError(
            f"merged results not green: passed={tot_passed}, failed={tot_failed}, "
            f"failed_files={len(all_failed_names)}, errors={tot_errors}, xpassed={tot_xpassed}"
        )

    sorted_timings = sorted(all_timing_rows, key=lambda x: (-x[0], x[1]))
    sorted_failed = sorted(all_failed_names)
    sorted_passed = sorted(all_passed_names)
    buf: list[str] = [
        f"Total: {tot_passed} passed, {tot_failed} failed, "
        f"{tot_skipped} skipped, {tot_xfailed} xfailed "
        f"(Suite wall: {max_wall:.1f}s, aggregate: {sum_agg:.1f}s, "
        f"shards: {shard_total}, isolated: {tot_isolated})",
        f"Passed files: {len(sorted_passed)}",
        f"Failed/segfault files: {len(sorted_failed)}",
        f"Merged shards: {shard_total}/{shard_total} (discovered: {discovered}, split: {split_id})",
        "",
    ]
    for name in sorted_failed:
        buf.append(f"  FAILED: {name}")
    buf.append("")
    for name in sorted_passed:
        buf.append(f"  PASSED: {name}")
    buf.append("")
    buf.append("")
    buf.append("All File Timings (Slowest First):")
    for dur, name, st_text, p_cnt, f_cnt in sorted_timings:
        buf.append(f"  {dur:6.2f}s | {name:<50} | {p_cnt}p {f_cnt}f | {st_text}")
    buf.append("")
    buf.append("")
    buf.append("Failure details:")
    if failure_bodies:
        buf.append("")
        buf.append("\n\n".join(failure_bodies))
    payload = "\n".join(buf) + "\n"

    _write_text_atomic(output_path, payload, label="output")

    return {
        "passed": tot_passed,
        "failed": tot_failed,
        "skipped": tot_skipped,
        "xfailed": tot_xfailed,
        "errors": tot_errors,
        "xpassed": tot_xpassed,
        "passed_files": len(sorted_passed),
        "failed_files": len(sorted_failed),
        "discovered": discovered,
        "shards": shard_total,
        "split_id": split_id,
        "wall_s": max_wall,
        "aggregate_s": sum_agg,
        "badge_eligible": badge_eligible,
    }


def _run_merge_cli(argv: list[str]) -> int:
    """Handle ``--merge-results`` CLI invocation fail-closed."""
    inputs: list[Path] = []
    output_path: Path | None = None
    expected_shards: int | None = None
    expected_discovered: int | None = None
    require_all_ok = False
    summary_json: Path | None = None

    idx = 0
    in_inputs = False
    while idx < len(argv):
        arg = argv[idx]
        if arg == "--merge-results":
            in_inputs = True
            idx += 1
            continue
        if arg == "--output":
            in_inputs = False
            if idx + 1 >= len(argv):
                print("ERROR: --output requires a path", file=sys.stderr)
                return 2
            output_path = Path(argv[idx + 1])
            idx += 2
            continue
        if arg == "--expected-shards":
            in_inputs = False
            if idx + 1 >= len(argv) or not argv[idx + 1].isascii() or not argv[idx + 1].isdigit():
                print("ERROR: --expected-shards requires a positive integer", file=sys.stderr)
                return 2
            expected_shards = int(argv[idx + 1])
            idx += 2
            continue
        if arg == "--expected-discovered":
            in_inputs = False
            if idx + 1 >= len(argv) or not argv[idx + 1].isascii() or not argv[idx + 1].isdigit():
                print("ERROR: --expected-discovered requires a positive integer", file=sys.stderr)
                return 2
            expected_discovered = int(argv[idx + 1])
            idx += 2
            continue
        if arg == "--require-all-ok":
            in_inputs = False
            require_all_ok = True
            idx += 1
            continue
        if arg == "--summary-json":
            in_inputs = False
            if idx + 1 >= len(argv):
                print("ERROR: --summary-json requires a path", file=sys.stderr)
                return 2
            summary_json = Path(argv[idx + 1])
            idx += 2
            continue
        if arg.startswith("--merge-results="):
            print("ERROR: --merge-results does not accept '=' syntax", file=sys.stderr)
            return 2
        if in_inputs:
            if arg.startswith("-"):
                print(f"ERROR: unknown flag: {arg}", file=sys.stderr)
                return 2
            inputs.append(Path(arg))
            idx += 1
            continue
        print(f"ERROR: unexpected argument: {arg}", file=sys.stderr)
        return 2

    if output_path is None:
        print("ERROR: --merge-results requires --output <path>", file=sys.stderr)
        return 2
    try:
        summary = merge_suite_results(
            inputs,
            output_path,
            expected_shards=expected_shards,
            expected_discovered=expected_discovered,
            require_all_ok=require_all_ok,
        )
    except Exception as exc:
        print(f"ERROR: merge failed: {exc}", file=sys.stderr)
        return 2
    if summary_json is not None:
        try:
            _write_text_atomic(
                summary_json,
                json.dumps(summary, sort_keys=True) + "\n",
                label="summary-json",
            )
        except Exception as exc:
            print(f"ERROR: failed to write --summary-json: {exc}", file=sys.stderr)
            return 2
    print(json.dumps(summary, sort_keys=True))
    return 0


def _pack_shards(
    files: list[Path], num_shards: int, prior_timings: dict[str, float]
) -> list[list[Path]]:
    """Distribute *files* across *num_shards* using LPT bin packing."""
    if not files:
        return []
    k = max(1, min(num_shards, len(files)))
    weighted = sorted(
        ((_file_weight(f, prior_timings), _label_for(f), f) for f in files),
        key=lambda item: (-item[0], item[1]),
    )
    shard_loads = [0.0] * k
    shards: list[list[Path]] = [[] for _ in range(k)]
    for weight, _, path in weighted:
        idx = min(range(k), key=lambda i: shard_loads[i])
        shards[idx].append(path)
        shard_loads[idx] += weight
    return [sorted(s, key=_label_for) for s in shards if s]


def _resolve_testcase_label(
    tc: ET.Element, shard_labels: set[str], label_by_stem: dict[str, str]
) -> str | None:
    file_attr = (tc.get("file") or "").replace("\\", "/")
    if file_attr:
        if file_attr in shard_labels:
            return file_attr
        for lbl in shard_labels:
            if file_attr.endswith(lbl) or lbl.endswith(file_attr):
                return lbl

    classname = tc.get("classname") or ""
    if classname:
        candidate = classname.replace(".", "/") + ".py"
        if candidate in shard_labels:
            return candidate
        parts = classname.split(".")
        for part in reversed(parts):
            if part in label_by_stem:
                return label_by_stem[part]
        for lbl in shard_labels:
            mod = lbl.removesuffix(".py").replace("/", ".")
            if classname == mod or classname.startswith(mod + "."):
                return lbl

    name_attr = tc.get("name") or ""
    if name_attr:
        for lbl in shard_labels:
            stem = Path(lbl).stem
            if name_attr == stem or name_attr.endswith("." + stem) or name_attr.endswith("/" + Path(lbl).name):
                return lbl

    if len(shard_labels) == 1:
        return next(iter(shard_labels))
    return None


def _empty_counts() -> dict[str, int]:
    return {
        "passed": 0,
        "failed": 0,
        "skipped": 0,
        "xfailed": 0,
        "xpassed": 0,
        "errors": 0,
    }


def _parse_junit_by_file(
    junit_path: Path, shard_files: list[Path]
) -> tuple[dict[str, int], dict[str, dict[str, int]], dict[str, float], dict[str, str]]:
    """Parse pytest JUnit XML into suite totals and per-file breakdowns."""
    totals = _empty_counts()
    shard_labels = {_label_for(f) for f in shard_files}
    label_by_stem = {f.stem: _label_for(f) for f in shard_files}
    per_file: dict[str, dict[str, int]] = {lbl: _empty_counts() for lbl in shard_labels}
    per_file_dur: dict[str, float] = {lbl: 0.0 for lbl in shard_labels}
    per_file_msgs: dict[str, list[str]] = {}

    if not junit_path.exists():
        return totals, per_file, per_file_dur, {}
    try:
        root = ET.parse(junit_path).getroot()
    except ET.ParseError:
        return totals, per_file, per_file_dur, {}

    suites = [root] if root.tag == "testsuite" else list(root.findall("testsuite"))
    for suite in suites:
        for tc in suite.findall("testcase"):
            lbl = _resolve_testcase_label(tc, shard_labels, label_by_stem)
            tc_time = float(tc.get("time") or 0.0)
            if lbl is not None:
                per_file_dur[lbl] += tc_time

            outcome = "passed"
            detail_msg = ""
            for child in tc:
                tag = child.tag
                if tag == "error":
                    outcome = "errors"
                    detail_msg = (child.get("message") or child.text or "").strip()
                    break
                if tag == "failure":
                    msg_attr = child.get("message") or ""
                    body = (child.text or "").strip()
                    if "xpass(strict)" in msg_attr.lower() or "xpass" in msg_attr.lower():
                        outcome = "xpassed"
                    else:
                        outcome = "failed"
                    detail_msg = (msg_attr + ("\n" + body if body else "")).strip()
                    break
                if tag == "skipped":
                    skip_type = (child.get("type") or "").lower()
                    msg_attr = (child.get("message") or "").lower()
                    if skip_type == "pytest.xfail" or "xfail" in msg_attr:
                        outcome = "xfailed"
                    elif skip_type == "pytest.xpass" or "xpass" in msg_attr:
                        outcome = "xpassed"
                    else:
                        outcome = "skipped"
                    break

            totals[outcome] += 1
            if lbl is not None:
                per_file[lbl][outcome] += 1
                if outcome in ("failed", "errors", "xpassed") and detail_msg:
                    name = tc.get("name") or ""
                    cname = tc.get("classname") or ""
                    per_file_msgs.setdefault(lbl, []).append(f"{cname}::{name}: {detail_msg[:400]}")

    joined_msgs = {lbl: "\n".join(msgs) for lbl, msgs in per_file_msgs.items()}
    return totals, per_file, per_file_dur, joined_msgs


_SHARD_PLUGIN_SOURCE = '''"""Per-module isolation plugin generated into shard worker_dir by run_full_suite.py."""
import os
import shutil
import sys
from pathlib import Path

_LAST_MODULE = None
_MOD_COUNTER = 0
_BASE_ENV = None
_WORKER_DIR = Path(os.environ.get("_AMI_SHARD_DIR", "."))
_TEMPLATE_DB = Path(os.environ.get("_AMI_TEMPLATE_DB", ""))


def _capture_base_env() -> dict[str, str]:
    global _BASE_ENV
    if _BASE_ENV is None:
        env = dict(os.environ)
        # Merge eval/conftest.py _TEST_ENV_VARS (applied in a session-scoped
        # autouse fixture that runs after pytest_sessionstart).
        for mod_name, mod in list(sys.modules.items()):
            if mod_name == "conftest" or mod_name.endswith(".conftest"):
                test_vars = getattr(mod, "_TEST_ENV_VARS", None)
                if isinstance(test_vars, dict):
                    for k, v in test_vars.items():
                        env.setdefault(k, str(v))
        _BASE_ENV = env
    return _BASE_ENV


def pytest_sessionstart(session):
    # Capture full environment after conftest.py import + _TEST_ENV_VARS.
    _capture_base_env()


def _reset_between_modules(mod_path: str) -> None:
    global _LAST_MODULE, _MOD_COUNTER
    if mod_path == _LAST_MODULE:
        return
    _LAST_MODULE = mod_path
    _MOD_COUNTER += 1

    # 1. Clear pooled SQLite connections so sibling modules never share stale FDs.
    db_mod = sys.modules.get("infra.db")
    if db_mod is not None:
        pool = getattr(db_mod, "connection_pool", None)
        if pool is not None:
            try:
                pool.clear()
            except Exception:
                pass

    # 1b. Drain & generation-reset infra.audit so stalled prior tests never
    # poison later modules or drive _PENDING negative.
    audit_mod = sys.modules.get("infra.audit")
    if audit_mod is not None:
        flush_fn = getattr(audit_mod, "flush_audit", None)
        if callable(flush_fn):
            try:
                flush_fn(timeout=0.5)
            except Exception:
                pass
        reset_audit = getattr(audit_mod, "reset_audit_state_for_tests", None)
        if callable(reset_audit):
            try:
                reset_audit()
            except Exception:
                pass
        else:
            cache = getattr(audit_mod, "_AGENT_PRINCIPAL_CACHE", None)
            if isinstance(cache, dict):
                cache.clear()

    # 1c. Reset cached in-process singletons that leak across sibling modules.
    cfg_mod = sys.modules.get("infra.config")
    if cfg_mod is not None:
        reset_cfg = getattr(cfg_mod, "reset_config", None)
        if callable(reset_cfg):
            try:
                reset_cfg()
            except Exception:
                pass
        toml_cache = getattr(cfg_mod, "_TOML_CACHE", None)
        if isinstance(toml_cache, dict):
            toml_cache.clear()

    ctx_mod = sys.modules.get("agent_context")
    if ctx_mod is not None:
        clear_agent = getattr(ctx_mod, "clear_agent", None)
        if callable(clear_agent):
            try:
                clear_agent()
            except Exception:
                pass

    for up_name in ("user_profile", "search.user_profile"):
        up_mod = sys.modules.get(up_name)
        if up_mod is not None:
            inv_up = getattr(up_mod, "invalidate_user_profile_cache", None)
            if callable(inv_up):
                try:
                    inv_up()
                except Exception:
                    pass

    kg_mod = sys.modules.get("knowledge_graph")
    if kg_mod is not None:
        for fn_name in ("_clear_kg_enabled_cache", "clear_graph_cache", "clear_extraction_cache"):
            fn = getattr(kg_mod, fn_name, None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass

    cache_mod = sys.modules.get("infra.cache")
    if cache_mod is not None:
        clear_all = getattr(cache_mod, "clear_all_caches", None)
        if callable(clear_all):
            try:
                clear_all()
            except Exception:
                pass

    orch_mod = sys.modules.get("search.orchestrator")
    if orch_mod is not None:
        clear_orch = getattr(orch_mod, "clear_orchestrator_caches", None)
        if callable(clear_orch):
            try:
                clear_orch()
            except Exception:
                pass

    for cfg_name in ("infra.config", "config", "background.config"):
        sub_cfg = sys.modules.get(cfg_name)
        if sub_cfg is not None:
            reset_fn = getattr(sub_cfg, "reset_config", None)
            if callable(reset_fn):
                try:
                    reset_fn()
                except Exception:
                    pass
            toml_cache = getattr(sub_cfg, "_TOML_CACHE", None)
            if isinstance(toml_cache, dict):
                toml_cache.clear()

    # 2. Snapshot-restore the FULL os.environ dict captured after conftest init.
    base_env = _capture_base_env()
    current_test = os.environ.get("PYTEST_CURRENT_TEST")
    for key in list(os.environ.keys()):
        if key not in base_env and key != "PYTEST_CURRENT_TEST":
            os.environ.pop(key, None)
    for key, val in base_env.items():
        if key == "PYTEST_CURRENT_TEST":
            continue
        if os.environ.get(key) != val:
            os.environ[key] = val
    if current_test is not None:
        os.environ["PYTEST_CURRENT_TEST"] = current_test

    # 3. Allocate a fresh per-module directory & template DB clone.
    mod_dir = _WORKER_DIR / f"mod_{_MOD_COUNTER}"
    mod_dir.mkdir(parents=True, exist_ok=True)
    os.environ["AGENTIC_MEMORY_DIR"] = str(mod_dir)
    os.environ["MEMORY_CONFIG_DIR"] = str(mod_dir)
    os.environ["TMPDIR"] = str(mod_dir)
    if _TEMPLATE_DB.exists():
        mod_db = mod_dir / "memory.db"
        for suffix in ("-wal", "-shm"):
            Path(f"{mod_db}{suffix}").unlink(missing_ok=True)
        shutil.copyfile(_TEMPLATE_DB, mod_db)
        os.environ["MEMORY_DB_PATH"] = str(mod_db)


def pytest_runtest_setup(item):
    _reset_between_modules(str(getattr(item, "path", "") or item.nodeid.split("::")[0]))
'''


def _run_pytest_batch(
    files: list[Path],
    base_env: dict[str, str],
    include_slow: bool,
    timeout_s: int,
) -> dict:
    """Execute one pytest subprocess covering *files* inside a hermetic temp dir."""
    if _shutting_down.is_set():
        return {
            "files": files,
            "rc": -1,
            "dur": 0.0,
            "timed_out": False,
            "is_segfault": False,
            "all_slow": False,
            "output": "[ABORTED: suite shutting down]",
            "totals": _empty_counts(),
            "per_file": {},
            "per_file_dur": {},
            "per_file_msgs": {},
        }

    start = time.time()
    worker_dir = Path(tempfile.mkdtemp(prefix="runner_shard_"))
    junit_path = worker_dir / "junit.xml"
    temp_db_path = worker_dir / "memory.db"

    template = _get_template_db()
    shutil.copyfile(str(template), str(temp_db_path))

    test_env = base_env.copy()
    test_env["TMPDIR"] = str(worker_dir)
    test_env["AGENTIC_MEMORY_DIR"] = str(worker_dir)
    test_env["MEMORY_CONFIG_DIR"] = str(worker_dir)
    test_env["MEMORY_DB_PATH"] = str(temp_db_path)

    plugin_args: list[str] = []
    if len(files) > 1:
        plugin_path = worker_dir / "_ami_shard_isolation.py"
        plugin_path.write_text(_SHARD_PLUGIN_SOURCE, encoding="utf-8")
        test_env["_AMI_SHARD_DIR"] = str(worker_dir)
        test_env["_AMI_TEMPLATE_DB"] = str(template)
        test_env["PYTHONPATH"] = f"{worker_dir}{os.pathsep}{REPO_ROOT}"
        plugin_args = ["-p", "_ami_shard_isolation"]

    marker_args = [] if include_slow else ["-m", "not slow"]
    per_test_timeout = 30 if len(files) > 1 else 60
    cmd = [
        str(VENV_PYTHON),
        "-m",
        "pytest",
        *[str(f) for f in files],
        "-p",
        "no:xdist",
        "-p",
        "no:faulthandler",
        "-p",
        "no:cacheprovider",
        *plugin_args,
        *marker_args,
        f"--timeout={per_test_timeout}",
        "--timeout-method=thread",
        "--tb=line",
        "-q",
        f"--junit-xml={junit_path}",
    ]

    timed_out = False
    output = ""
    rc = -1
    proc: subprocess.Popen[str] | None = None
    try:
        if _shutting_down.is_set():
            output = "[ABORTED: suite shutting down]"
        else:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=test_env,
                start_new_session=(os.name != "nt"),
            )
            abort_now = False
            with _active_procs_lock:
                _active_procs.add(proc)
                if _shutting_down.is_set():
                    abort_now = True
            if abort_now:
                _terminate_proc(proc, force=False)
                try:
                    stdout_s, stderr_s = proc.communicate(timeout=2.0)
                    output = (stdout_s or "") + (stderr_s or "")
                except subprocess.TimeoutExpired:
                    _terminate_proc(proc, force=True)
                    with contextlib.suppress(Exception):
                        stdout_s, stderr_s = proc.communicate(timeout=2.0)
                        output = (stdout_s or "") + (stderr_s or "")
                rc = proc.returncode if proc.returncode is not None else -1
            else:
                stdout_s, stderr_s = proc.communicate(timeout=timeout_s)
                rc = proc.returncode
                output = (stdout_s or "") + (stderr_s or "")
    except subprocess.TimeoutExpired:
        timed_out = True
        partial_out = ""
        partial_err = ""
        if proc is not None:
            _terminate_proc(proc, force=True)
            try:
                stdout_s, stderr_s = proc.communicate(timeout=5)
                partial_out = stdout_s or ""
                partial_err = stderr_s or ""
            except Exception:
                pass
        output = f"{partial_out}{partial_err}\n[TIMEOUT after {timeout_s}s]"
    except Exception as exc:
        output = str(exc)
    finally:
        if proc is not None:
            with _active_procs_lock:
                _active_procs.discard(proc)

    totals, per_file, per_file_dur, per_file_msgs = _parse_junit_by_file(junit_path, files)
    shutil.rmtree(str(worker_dir), ignore_errors=True)
    dur = time.time() - start

    is_signal_crash = (not timed_out) and isinstance(rc, int) and rc < 0
    is_segfault = (
        is_signal_crash
        or "CRASHED" in output
        or "signal 11" in output
        or "Segmentation fault" in output
        or "Fatal Python error" in output
    )
    all_slow = (
        rc == 5
        and (
            "deselected" in output
            or "0 tests" in output
            or "collected 0 items" in output
        )
    )

    return {
        "files": files,
        "rc": rc,
        "dur": dur,
        "timed_out": timed_out,
        "is_segfault": is_segfault,
        "all_slow": all_slow,
        "output": output,
        "totals": totals,
        "per_file": per_file,
        "per_file_dur": per_file_dur,
        "per_file_msgs": per_file_msgs,
    }


def _discover_test_files() -> list[Path]:
    # Top-level glob intentionally matches pytest --collect-only (6,469 tests):
    # the only nested test_*.py outside cache/submodule eval subtrees is
    # eval/longmemeval_s/test_harness.py, a standalone benchmark script (0 tests).
    tests_dir = REPO_ROOT / "tests"
    test_files = [
        f for f in sorted(HERE.glob("test_*.py")) if not f.name.startswith("test_all_")
    ]
    if tests_dir.is_dir():
        test_files.extend(sorted(tests_dir.glob("test_*.py")))
    return sorted(test_files, key=_label_for)


def main() -> int:
    if any(a == "--discover-count" or a.startswith("--discover-count=") for a in sys.argv[1:]):
        if sys.argv[1:] != ["--discover-count"]:
            print("ERROR: --discover-count accepts no additional arguments", file=sys.stderr)
            return 2
        print(len(_discover_test_files()))
        return 0

    if any(a == "--merge-results" or a.startswith("--merge-results=") for a in sys.argv[1:]):
        return _run_merge_cli(sys.argv[1:])

    try:
        matrix_shard = _parse_matrix_shard_args(sys.argv[1:])
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    _shutting_down.clear()
    wall_start = time.time()
    results_file = HERE / "results" / "full_suite_results.txt"
    results_file.parent.mkdir(parents=True, exist_ok=True)
    prior_timings = _load_prior_timings(results_file)

    test_files = _discover_test_files()
    total_discovered = len(test_files)

    affected_mode, base_ref = _parse_affected_args(sys.argv[1:])
    if affected_mode and matrix_shard is not None:
        print("ERROR: --matrix-shard cannot be combined with --affected", file=sys.stderr)
        return 2

    if matrix_shard is not None:
        shard_index, shard_total = matrix_shard
        if total_discovered == 0:
            print("ERROR: no test files discovered for --matrix-shard", file=sys.stderr)
            return 2
        buckets = _partition_matrix_shards(test_files, shard_total)
        test_files = buckets[shard_index - 1]
        print(
            f"[matrix-shard] {shard_index}/{shard_total}: selected {len(test_files)}/{total_discovered} file(s) "
            f"(split={_MATRIX_SPLIT_ID})",
            flush=True,
        )
        if not test_files:
            wall_elapsed = time.time() - wall_start
            with open(results_file, "w", encoding="utf-8") as r:
                r.write(
                    f"Total: 0 passed, 0 failed, 0 skipped, 0 xfailed "
                    f"(Suite wall: {wall_elapsed:.1f}s, aggregate: 0.0s, shards: 0, isolated: 0)\n"
                )
                r.write("Passed files: 0\n")
                r.write("Failed/segfault files: 0\n")
                r.write(
                    f"Matrix shard: {shard_index}/{shard_total} "
                    f"(discovered: {total_discovered}, split: {_MATRIX_SPLIT_ID}, "
                    f"shard_files: 0, errors: 0, xpassed: 0)\n\n"
                )
                r.write("\n\nAll File Timings (Slowest First):\n")
                r.write("\n\nFailure details:\n")
            print(
                f"[matrix-shard] {shard_index}/{shard_total}: empty tail shard "
                f"(discovered={total_discovered}); exiting 0",
                flush=True,
            )
            return 0

    if affected_mode:
        test_files, failed_closed, reason = select_affected_tests(
            test_files,
            repo_root=REPO_ROOT,
            base_ref=base_ref,
        )
        if failed_closed:
            print(
                f"[affected] fail-closed to full suite ({len(test_files)} files; reason={reason})",
                flush=True,
            )
        elif not test_files:
            print(f"[affected] 0 test files selected (reason={reason})", flush=True)
            return 0
        else:
            results_file = HERE / "results" / "affected_suite_results.txt"
            print(
                f"[affected] selected {len(test_files)} test file(s) ({reason})",
                flush=True,
            )

    include_slow = _resolve_include_slow(sys.argv)
    default_workers = _resolve_default_workers()
    max_workers = max(1, int(os.environ.get("SUITE_WORKERS") or default_workers))
    base_env = _build_base_env()

    isolated_files: list[Path] = []
    shardable_files: list[Path] = []
    for f in test_files:
        if _needs_isolation(f):
            isolated_files.append(f)
        else:
            shardable_files.append(f)

    # Balance shardable files into smaller work-stealing shards
    # (2x workers when LPT timing cache is warm, 3x when cold) to cut
    # subprocess boot overhead without creating straggler tails.
    num_shards = _resolve_num_shards(
        len(shardable_files), max_workers, bool(prior_timings)
    )
    batches: list[tuple[list[Path], int]] = []
    for shard in _pack_shards(shardable_files, num_shards, prior_timings):
        batches.append((shard, _resolve_shard_timeout(len(shard))))
    for iso in isolated_files:
        batches.append(([iso], _ISOLATED_TIMEOUT_S))

    summary = _empty_counts()
    passed_names: list[str] = []
    failed_names: list[str] = []
    failures: list[tuple[str, str]] = []
    file_timings: list[tuple[float, str, str, int, int]] = []
    worker_errors: list[str] = []
    lock = threading.Lock()

    def _record_single_result(res: dict) -> None:
        files = res["files"]
        rc = res["rc"]
        dur = res["dur"]
        timed_out = res["timed_out"]
        is_segfault = res["is_segfault"]
        all_slow = res["all_slow"]
        output = res["output"]
        per_file = res["per_file"]
        per_file_dur = res["per_file_dur"]
        per_file_msgs = res["per_file_msgs"]

        with lock:
            if len(files) == 1:
                lbl = _label_for(files[0])
                c = per_file.get(lbl, _empty_counts())
                pp, ff, ss, xxf, xxp, ee = (
                    c["passed"],
                    c["failed"],
                    c["skipped"],
                    c["xfailed"],
                    c["xpassed"],
                    c["errors"],
                )
                if timed_out:
                    status = f"TIMEOUT ({dur:.1f}s)"
                    ff = max(ff, 1)
                elif is_segfault:
                    status = f"SEGFAULT (rc={rc})"
                    ff = max(ff, 1)
                elif all_slow:
                    status = f"SKIP (all slow) ({dur:.1f}s)"
                elif rc == 5 and pp == 0 and ff == 0 and ee == 0:
                    status = f"EMPTY ({dur:.1f}s)"
                elif ff == 0 and ee == 0 and xxp == 0 and rc == 0:
                    status = f"OK ({dur:.1f}s)"
                else:
                    if ff == 0 and ee == 0:
                        ee = 1
                    status = f"FAIL ({ff}f {ee}e rc={rc}) {dur:.1f}s"

                is_ok = status.startswith(("OK", "EMPTY", "SKIP"))
                file_timings.append((dur, lbl, status, pp, ff))
                if is_ok:
                    passed_names.append(lbl)
                else:
                    failed_names.append(lbl)
                    failures.append((lbl, (per_file_msgs.get(lbl) or output)[-2000:]))
                summary["passed"] += pp
                summary["failed"] += ff
                summary["skipped"] += ss
                summary["xfailed"] += xxf
                summary["xpassed"] += xxp
                summary["errors"] += ee
                print(f"  {lbl} ... {status}", flush=True)
                return

            # Multi-file shard succeeded or finished without process crash:
            # record per-file results from JUnit XML.
            shard_had_failure = (rc != 0 and not all_slow) or timed_out or is_segfault
            unattributed_error = shard_had_failure and all(
                (c["failed"] + c["errors"] + c["xpassed"]) == 0 for c in per_file.values()
            )
            for f in files:
                lbl = _label_for(f)
                c = per_file.get(lbl, _empty_counts())
                fdur = per_file_dur.get(lbl, 0.0)
                pp, ff, ss, xxf, xxp, ee = (
                    c["passed"],
                    c["failed"],
                    c["skipped"],
                    c["xfailed"],
                    c["xpassed"],
                    c["errors"],
                )
                if unattributed_error:
                    status = f"FAIL (shard rc={rc}) {fdur:.1f}s"
                    ee = max(ee, 1)
                elif ff == 0 and ee == 0 and xxp == 0:
                    if pp == 0 and ss == 0 and xxf == 0:
                        status = f"EMPTY ({fdur:.1f}s)" if not all_slow else f"SKIP (all slow) ({fdur:.1f}s)"
                    else:
                        status = f"OK ({fdur:.1f}s)"
                else:
                    status = f"FAIL ({ff}f {ee}e rc={rc}) {fdur:.1f}s"

                is_ok = status.startswith(("OK", "EMPTY", "SKIP"))
                file_timings.append((fdur, lbl, status, pp, ff))
                if is_ok:
                    passed_names.append(lbl)
                else:
                    failed_names.append(lbl)
                    detail = per_file_msgs.get(lbl) or output[-2000:]
                    failures.append((lbl, detail))
                summary["passed"] += pp
                summary["failed"] += ff
                summary["skipped"] += ss
                summary["xfailed"] += xxf
                summary["xpassed"] += xxp
                summary["errors"] += ee
                print(f"  {lbl} ... {status}", flush=True)

    slot_ctx = (
        _compute_slot(
            env=os.environ,
            label="kernel-full-suite",
            repo_root=REPO_ROOT,
            on_signal=lambda _sig: _terminate_active_procs(),
            on_wait=lambda info: print(
                f"Waiting for host compute slot (max {info['max_slots']} in {info['slot_dir']})...",
                flush=True,
            ),
        )
        if _compute_slot is not None
        else contextlib.nullcontext(None)
    )

    with slot_ctx as slot_handle:
        if slot_handle is not None and slot_handle.token and not slot_handle.bypassed:
            base_env["AMI_COMPUTE_SLOT_TOKEN"] = slot_handle.token

        watchdog_stop = threading.Event()

        def _suite_watchdog() -> None:
            if watchdog_stop.wait(timeout=_SUITE_DEADLINE_S):
                return
            print(f"\nSUITE WATCHDOG: {_SUITE_DEADLINE_S}s elapsed — terminating", flush=True)
            _terminate_active_procs(grace_s=2.5)
            if slot_handle is not None:
                slot_handle.release()
            import faulthandler

            faulthandler.dump_traceback()
            os._exit(2)

        watchdog_thread = threading.Thread(
            target=_suite_watchdog, daemon=True, name="suite-watchdog"
        )
        watchdog_thread.start()

        executor = ThreadPoolExecutor(max_workers=max_workers)
        try:
            pending = {
                executor.submit(_run_pytest_batch, batch_files, base_env, include_slow, timeout_s): batch_files
                for batch_files, timeout_s in batches
            }
            while pending and not _shutting_down.is_set():
                elapsed = time.time() - wall_start
                remaining = max(1.0, _SUITE_DEADLINE_S - elapsed)
                done, _ = wait(pending, timeout=remaining, return_when=FIRST_COMPLETED)
                if not done:
                    _shutting_down.set()
                    for fut, batch_files in list(pending.items()):
                        fut.cancel()
                        for f in batch_files:
                            lbl = _label_for(f)
                            worker_errors.append(f"{lbl}: suite deadline exceeded")
                            with lock:
                                failed_names.append(lbl)
                                failures.append((lbl, "WORKER ERROR: suite deadline exceeded"))
                                summary["errors"] += 1
                            print(f"  {lbl} ... WORKER ERROR: suite deadline exceeded", flush=True)
                    pending.clear()
                    break
                for future in done:
                    batch_files = pending.pop(future)
                    try:
                        res = future.result()
                    except Exception as exc:
                        for f in batch_files:
                            lbl = _label_for(f)
                            worker_errors.append(f"{lbl}: {exc}")
                            with lock:
                                failed_names.append(lbl)
                                failures.append((lbl, f"WORKER ERROR: {exc}"))
                                summary["errors"] += 1
                            print(f"  {lbl} ... WORKER ERROR: {exc}", flush=True)
                        continue
                    # Re-submit timed-out/crashed shard files back to the pool in
                    # parallel instead of retrying them sequentially on 1 worker.
                    if (
                        not _shutting_down.is_set()
                        and len(batch_files) > 1
                        and (res["is_segfault"] or res["timed_out"])
                    ):
                        print(
                            f"  [shard fallback] {len(batch_files)} files exited rc={res['rc']} "
                            f"(segfault={res['is_segfault']}, timeout={res['timed_out']}); "
                            "retrying individually in parallel",
                            flush=True,
                        )
                        for f in batch_files:
                            retry_fut = executor.submit(
                                _run_pytest_batch,
                                [f],
                                base_env,
                                include_slow,
                                _ISOLATED_TIMEOUT_S,
                            )
                            pending[retry_fut] = [f]
                        continue
                    _record_single_result(res)
        finally:
            if _shutting_down.is_set():
                _terminate_active_procs(grace_s=0.5)
            executor.shutdown(wait=True, cancel_futures=True)
            watchdog_stop.set()
            watchdog_thread.join(timeout=0.5)
            if _template_db_dir and _template_db_dir.exists():
                shutil.rmtree(str(_template_db_dir), ignore_errors=True)

    wall_elapsed = time.time() - wall_start
    sorted_timings = sorted(file_timings, key=lambda x: x[0], reverse=True)
    total_dur = sum(t[0] for t in file_timings)

    with open(results_file, "w", encoding="utf-8") as r:
        r.write(
            f"Total: {summary['passed']} passed, {summary['failed']} failed, "
            f"{summary['skipped']} skipped, {summary['xfailed']} xfailed "
            f"(Suite wall: {wall_elapsed:.1f}s, aggregate: {total_dur:.1f}s, "
            f"shards: {num_shards}, isolated: {len(isolated_files)})\n"
        )
        r.write(f"Passed files: {len(passed_names)}\n")
        r.write(f"Failed/segfault files: {len(failed_names)}\n")
        if matrix_shard is not None:
            r.write(
                f"Matrix shard: {matrix_shard[0]}/{matrix_shard[1]} "
                f"(discovered: {total_discovered}, split: {_MATRIX_SPLIT_ID}, "
                f"shard_files: {len(passed_names) + len(failed_names)}, "
                f"errors: {summary['errors']}, xpassed: {summary['xpassed']})\n"
            )
        r.write("\n")
        for name in failed_names:
            r.write(f"  FAILED: {name}\n")
        r.write("\n")
        for name in passed_names:
            r.write(f"  PASSED: {name}\n")
        r.write("\n\nAll File Timings (Slowest First):\n")
        for dur, name, st, p, f_cnt in sorted_timings:
            r.write(f"  {dur:6.2f}s | {name:<50} | {p}p {f_cnt}f | {st}\n")
        r.write("\n\nFailure details:\n")
        for name, out in failures:
            r.write(f"\n=== {name} ===\n{out}\n")

    print(f"\n{'=' * 75}")
    print(
        f"TOP 25 SLOWEST TEST FILES (Wall: {wall_elapsed:.1f}s, Aggregate: {total_dur:.1f}s, "
        f"Shards: {num_shards}, Isolated: {len(isolated_files)}):"
    )
    print(f"{'-' * 75}")
    for dur, name, st, p, f_cnt in sorted_timings[:25]:
        print(f"  {dur:6.2f}s | {name:<45} | {p}p {f_cnt}f | {st}")
    print(f"{'=' * 75}")
    print(
        f"SUMMARY: {summary['passed']}p {summary['failed']}f {summary['skipped']}s "
        f"{summary['xfailed']}xf {summary['xpassed']}xp {summary['errors']}e"
    )
    print(f"Failures: {[n for n, _ in failures]}")
    print(f"Results saved to: {results_file}")

    if os.environ.get("CI") and failures:
        print("\n=== CI FAILURE TRACEBACK TAILS ===", flush=True)
        for name, out in failures:
            print(f"\n--- {name} ---\n{out[-2000:]}", flush=True)

    return (
        1
        if (
            failed_names
            or worker_errors
            or summary["failed"] > 0
            or summary["errors"] > 0
            or summary["xpassed"] > 0
        )
        else 0
    )


if __name__ == "__main__":
    sys.exit(main())
