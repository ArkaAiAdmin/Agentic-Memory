#!/usr/bin/env python3
"""Shared pruned repository walker and fail-closed SHA-256 test-count cache.

Used by rule guards, doc generators, and enforcement tests to avoid walking
large non-source trees (virtualenvs, submodules, caches, node_modules) and to
avoid redundant ``pytest --collect-only`` subprocesses when test inputs have
not changed.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Collection, Mapping
from pathlib import Path

DEFAULT_SKIP_DIRS: frozenset[str] = frozenset(
    {
        "venv",
        ".venv",
        "ide",
        ".git",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".cache",
    }
)

DEFAULT_TEST_COUNT_CACHE_REL = Path(".cache") / "eval_test_count.json"
_CACHE_SCHEMA_VERSION = 1
_COLLECTED_RE = re.compile(r"(\d+)\s+tests?\s+collected")
_FALSY_ENV = frozenset({"", "0", "false", "no", "off"})
_STRIPPED_PYTEST_ENV_VARS = ("PYTEST_ADDOPTS", "ADDOPTS")
_PYTEST_CONFIG_FILES = (
    "conftest.py",
    "pyproject.toml",
    "pytest.ini",
    "setup.cfg",
    "tox.ini",
)


def _sanitized_pytest_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return a copy of ``env`` with pytest option overrides removed."""
    base = dict(os.environ if env is None else env)
    for var in _STRIPPED_PYTEST_ENV_VARS:
        base.pop(var, None)
    return base


def _has_pytest_addopts(env: Mapping[str, str] | None = None) -> bool:
    """Return True when ``PYTEST_ADDOPTS`` or ``ADDOPTS`` is non-empty."""
    environ = os.environ if env is None else env
    return any(environ.get(var, "").strip() for var in _STRIPPED_PYTEST_ENV_VARS)


def _pattern_matches(candidate: str, pattern: str, *, match_rel: bool) -> bool:
    """Match using case-sensitive POSIX rules without ``*`` crossing ``/``."""
    if not match_rel:
        return fnmatch.fnmatchcase(candidate, pattern)
    pat_parts = pattern.split("/")
    if "**" in pat_parts:
        return fnmatch.fnmatchcase(candidate, pattern)
    cand_parts = candidate.split("/")
    return len(pat_parts) == len(cand_parts) and all(
        fnmatch.fnmatchcase(c, p) for c, p in zip(cand_parts, pat_parts)
    )


def iter_repo_files(
    root: Path,
    *,
    suffix: str | None = None,
    pattern: str | None = None,
    skip_dirs: Collection[str] = DEFAULT_SKIP_DIRS,
    extra_skip_dirs: Collection[str] = (),
    top_level_skip_dirs: Collection[str] = (),
    skip_hidden: bool = False,
    onerror: Callable[[OSError], object] | None = None,
) -> list[Path]:
    """Walk ``root`` using ``os.walk`` with in-place directory pruning.

    Args:
        root: Directory to traverse. Returns ``[]`` if it does not exist.
        suffix: Optional filename suffix filter (e.g. ``".py"``).
        pattern: Optional case-sensitive POSIX ``fnmatchcase`` glob matched
            against basename (or segment-wise against the relative POSIX path
            when ``pattern`` contains ``"/"``; ``*`` does not cross ``"/"``
            unless ``**`` is present).
        skip_dirs: Directory names pruned in-place at any depth (defaults to
            ``DEFAULT_SKIP_DIRS``).
        extra_skip_dirs: Additional directory names pruned at any depth
            alongside ``skip_dirs``.
        top_level_skip_dirs: Directory names pruned only directly under
            ``root`` (nested subdirectories with the same name are kept).
        skip_hidden: When True, prune relative directories and skip files
            whose own name starts with ``"."``. Names above ``root`` are
            never inspected.
        onerror: Optional callback forwarded to ``os.walk(..., onerror=...)``.

    Returns:
        Deterministically sorted list of matching ``Path`` objects.
    """
    base_root = Path(root)
    if not base_root.is_dir():
        return []

    excluded = frozenset(skip_dirs) | frozenset(extra_skip_dirs)
    top_excluded = frozenset(top_level_skip_dirs)
    match_rel = pattern is not None and "/" in pattern
    results: list[Path] = []

    for dirpath, dirnames, filenames in os.walk(base_root, onerror=onerror):
        cur_dir = Path(dirpath)
        cur_excluded = excluded | top_excluded if cur_dir == base_root else excluded
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in cur_excluded and not (skip_hidden and d.startswith("."))
        )
        for name in sorted(filenames):
            if skip_hidden and name.startswith("."):
                continue
            if suffix is not None and not name.endswith(suffix):
                continue
            full_path = cur_dir / name
            if pattern is not None:
                candidate = (
                    full_path.relative_to(base_root).as_posix()
                    if match_rel
                    else name
                )
                if not _pattern_matches(candidate, pattern, match_rel=match_rel):
                    continue
            results.append(full_path)

    results.sort()
    return results


def is_ci_env(env: Mapping[str, str] | None = None) -> bool:
    """Return True when ``CI`` is set to a truthy value."""
    environ = os.environ if env is None else env
    raw = environ.get("CI")
    if raw is None:
        return False
    return raw.strip().lower() not in _FALSY_ENV


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _detect_pytest_version(
    repo_root: Path,
    *,
    python_executable: str | None = None,
    env: Mapping[str, str] | None = None,
    timeout: int = 30,
) -> str | None:
    """Return ``pytest --version`` output for the active interpreter, or None."""
    exe = python_executable if python_executable is not None else sys.executable
    try:
        proc = subprocess.run(
            [exe, "-m", "pytest", "--version"],
            capture_output=True,
            text=True,
            cwd=repo_root,
            env=_sanitized_pytest_env(env),
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    combined = " ".join(
        part.strip() for part in (proc.stdout, proc.stderr) if part.strip()
    )
    return combined or None


def compute_eval_test_cache_key(
    repo_root: Path,
    *,
    pytest_version: str | None = None,
    python_executable: str | None = None,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Compute a fail-closed SHA-256 cache key for ``pytest eval/ --collect-only``.

    Covers exact SHA-256 digests of:
    - every ``eval/**/*.py`` file (pruned walk, fail-closed on walk errors)
    - every ``tests/**/*.py`` file (pruned walk, fail-closed on walk errors)
    - root ``conftest.py``, ``pyproject.toml``, ``pytest.ini``, ``setup.cfg``,
      and ``tox.ini`` (existence + digest)
    - ``pytest --version`` output
    - active interpreter executable path

    Returns ``None`` if ``pytest --version``, any directory walk, or any file
    hash cannot be read, so callers fail closed and bypass the cache.
    """
    root = Path(repo_root).resolve()
    exe = python_executable if python_executable is not None else sys.executable
    version = (
        pytest_version
        if pytest_version is not None
        else _detect_pytest_version(root, python_executable=exe, env=env)
    )
    if not version:
        return None

    hasher = hashlib.sha256()
    hasher.update(f"schema:{_CACHE_SCHEMA_VERSION}\0".encode("utf-8"))
    hasher.update(b"scope:eval/\0")
    hasher.update(f"python:{exe}\0".encode("utf-8"))
    hasher.update(f"pytest:{version}\0".encode("utf-8"))

    for rel_name in _PYTEST_CONFIG_FILES:
        target = root / rel_name
        if target.is_file():
            try:
                digest = _sha256_file(target)
            except OSError:
                return None
            hasher.update(f"file:{rel_name}\0{digest}\n".encode("utf-8"))
        else:
            hasher.update(f"missing:{rel_name}\n".encode("utf-8"))

    walk_errors: list[OSError] = []
    for subdir in ("eval", "tests"):
        sub_path = root / subdir
        py_files = iter_repo_files(
            sub_path,
            suffix=".py",
            onerror=walk_errors.append,
        )
        if walk_errors:
            return None
        for py_file in py_files:
            rel_posix = py_file.relative_to(root).as_posix()
            try:
                digest = _sha256_file(py_file)
            except OSError:
                return None
            hasher.update(f"py:{rel_posix}\0{digest}\n".encode("utf-8"))

    return hasher.hexdigest()


def read_cached_test_count(cache_path: Path, expected_key: str) -> int | None:
    """Read cached test count only when schema and SHA-256 key match exactly."""
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    schema = raw.get("schema")
    if isinstance(schema, bool) or schema != _CACHE_SCHEMA_VERSION:
        return None
    if raw.get("key") != expected_key:
        return None
    count = raw.get("count")
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        return None
    return count


def write_cached_test_count(
    cache_path: Path,
    cache_key: str,
    count: int,
    *,
    pytest_version: str | None = None,
) -> None:
    """Atomically persist a validated test count entry to ``cache_path``."""
    payload: dict[str, object] = {
        "schema": _CACHE_SCHEMA_VERSION,
        "key": cache_key,
        "count": count,
    }
    if pytest_version:
        payload["pytest_version"] = pytest_version
    rendered = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    tmp_name: str | None = None
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".eval_test_count.",
            suffix=".tmp",
            dir=str(cache_path.parent),
        )
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(rendered)
        os.replace(tmp_name, cache_path)
    except OSError:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _run_pytest_collect_eval(
    repo_root: Path,
    *,
    python_executable: str | None = None,
    env: Mapping[str, str] | None = None,
    timeout: int = 120,
) -> tuple[int | None, str]:
    """Run ``pytest eval/ --collect-only -q`` and return ``(count, diag)``."""
    exe = python_executable if python_executable is not None else sys.executable
    try:
        result = subprocess.run(
            [exe, "-m", "pytest", "eval/", "--collect-only", "-q"],
            capture_output=True,
            text=True,
            cwd=repo_root,
            env=_sanitized_pytest_env(env),
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, str(exc)

    combined = "\n".join(
        part for part in (result.stderr.strip(), result.stdout.strip()) if part
    )
    if result.returncode != 0:
        return None, combined or f"pytest exited with code {result.returncode}"

    for stream in (result.stderr, result.stdout):
        for line in reversed(stream.strip().splitlines()):
            m = _COLLECTED_RE.match(line.strip())
            if m:
                return int(m.group(1)), ""
    return None, combined or "pytest output did not report a collected test count"


def get_pytest_test_count(
    repo_root: Path,
    *,
    no_cache: bool = False,
    cache_path: Path | None = None,
    collector: Callable[[], tuple[int | None, str]] | None = None,
    pytest_version: str | None = None,
    python_executable: str | None = None,
    env: Mapping[str, str] | None = None,
    timeout: int = 120,
) -> tuple[int | None, str]:
    """Return ``(collected_count, diagnostic_error)`` with fail-closed caching.

    Bypasses the cache when ``no_cache=True``, ``CI`` is set, or
    ``PYTEST_ADDOPTS``/``ADDOPTS`` is non-empty in the environment. Never
    falls back to stale cache entries when collection fails or when the cache
    key cannot be computed.
    """
    root = Path(repo_root).resolve()
    target_cache = (
        Path(cache_path)
        if cache_path is not None
        else root / DEFAULT_TEST_COUNT_CACHE_REL
    )
    bypass_cache = no_cache or is_ci_env(env) or _has_pytest_addopts(env)
    resolved_version: str | None = None
    cache_key: str | None = None

    if not bypass_cache:
        resolved_version = (
            pytest_version
            if pytest_version is not None
            else _detect_pytest_version(
                root,
                python_executable=python_executable,
                env=env,
            )
        )
        if resolved_version:
            cache_key = compute_eval_test_cache_key(
                root,
                pytest_version=resolved_version,
                python_executable=python_executable,
                env=env,
            )
        if cache_key is not None:
            cached = read_cached_test_count(target_cache, cache_key)
            if cached is not None:
                return cached, ""

    collect_fn = (
        collector
        if collector is not None
        else lambda: _run_pytest_collect_eval(
            root,
            python_executable=python_executable,
            env=env,
            timeout=timeout,
        )
    )
    count, err = collect_fn()
    if count is None:
        return None, err

    if not bypass_cache and cache_key is not None:
        write_cached_test_count(
            target_cache,
            cache_key,
            count,
            pytest_version=resolved_version,
        )

    return count, ""
