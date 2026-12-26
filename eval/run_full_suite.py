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

import contextlib
import os
import re
import shutil
import signal
import sqlite3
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
            time.sleep(0.05)
    survivors = [p for p in procs if p.poll() is None]
    for proc in survivors:
        _terminate_proc(proc, force=True)
    if survivors:
        kill_deadline = time.monotonic() + 0.5
        while time.monotonic() < kill_deadline:
            if all(p.poll() is not None for p in survivors):
                return
            time.sleep(0.05)

_ISOLATE_PATTERN = re.compile(
    r"pytest\.mark\.isolate_native|os\.kill\(\s*os\.getpid\(\)|signal\.SIGSEGV|signal\.SIGABRT"
)
_TIMING_LINE_RE = re.compile(r"^\s*([0-9]+\.[0-9]+)s\s*\|\s*(\S+)\s*\|")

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


def _detect_perf_cores() -> int | None:
    """Return Apple Silicon performance-core count on macOS, else None."""
    if sys.platform != "darwin":
        return None
    try:
        out = subprocess.check_output(
            ["sysctl", "-n", "hw.perflevel0.physicalcpu"],
            text=True,
            timeout=2,
            stderr=subprocess.DEVNULL,
        )
        n = int(out.strip())
        return n if n > 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _resolve_default_workers(env: dict[str, str] | None = None) -> int:
    """Right-size default shard workers for P-cores and low-contention envs."""
    environ = os.environ if env is None else env
    perf_cores = _detect_perf_cores()
    base = perf_cores if perf_cores is not None else (os.cpu_count() or 6)
    workers = min(max(base, 4), 6)
    if any(environ.get(name) for name in _LOW_CONTENTION_ENV_VARS):
        workers = min(workers, 4)
    return workers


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
    # script string containing signal.SIGSEGV.
    if test_file.name == "test_run_full_suite_contract.py":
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
                weights[m.group(2)] = float(m.group(1))
    except OSError:
        return {}
    return weights


def _file_weight(path: Path, prior_timings: dict[str, float]) -> float:
    label = _label_for(path)
    if label in prior_timings:
        return max(prior_timings[label], 0.05)
    try:
        return max(path.stat().st_size / 10_000.0, 0.25)
    except OSError:
        return 1.0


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


def main() -> int:
    _shutting_down.clear()
    wall_start = time.time()
    results_file = HERE / "results" / "full_suite_results.txt"
    results_file.parent.mkdir(parents=True, exist_ok=True)
    prior_timings = _load_prior_timings(results_file)

    # Top-level glob intentionally matches pytest --collect-only (6,469 tests):
    # the only nested test_*.py outside cache/submodule eval subtrees is
    # eval/longmemeval_s/test_harness.py, a standalone benchmark script (0 tests).
    tests_dir = REPO_ROOT / "tests"
    test_files = [
        f for f in sorted(HERE.glob("test_*.py")) if not f.name.startswith("test_all_")
    ]
    if tests_dir.is_dir():
        test_files.extend(sorted(tests_dir.glob("test_*.py")))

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
        r.write(f"Failed/segfault files: {len(failed_names)}\n\n")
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
