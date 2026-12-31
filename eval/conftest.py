"""conftest: pytest configuration for the agentic-memory test suite.

What this does:
1. Excludes the standalone `test_all_*.py` scripts (they're manual
   runners, not pytest tests).
2. Provides a `bootstrap_temp_db` helper + `temp_db_path` pytest
   fixture for the H21 migration: tests should use this instead of
   inline `_init_schema()` calls.
3. Keeps test daemon cleanup strictly scoped to isolated temp config
   dirs so tests never signal or kill a live production auto-save daemon.
"""

import os
import shutil
import signal
import sys
import tempfile
from pathlib import Path

WORKTREE_ROOT = str(Path(__file__).resolve().parent.parent)

# CW-R1-T8: seed a session-scoped temp MEMORY_DATA_DIR BEFORE any infra or test
# modules are imported so import-time GLOBAL_MEM_DIR consumers never freeze to
# live ~/Library/Application Support/AgenticMemory/data/. Restored in
# pytest_unconfigure.
_ami_saved_top_level_env = {
    k: os.environ.get(k) for k in ("MEMORY_DATA_DIR", "MEMORY_HOME", "GLOBAL_MEM_DIR")
}
_SESSION_DATA_DIR_ROOT = tempfile.mkdtemp(prefix="ami-pytest-data-")
_SESSION_DATA_DIR = Path(_SESSION_DATA_DIR_ROOT) / "data"
_SESSION_DATA_DIR.mkdir(parents=True, exist_ok=True)
os.environ.pop("MEMORY_HOME", None)
os.environ.pop("GLOBAL_MEM_DIR", None)
os.environ["MEMORY_DATA_DIR"] = str(_SESSION_DATA_DIR)

# Auth mode: tests exercise functionality, not auth enforcement. The secure
# default for deployments is "closed" (fail-closed authorizer); the test
# suite opts into the legacy "open" behavior so the existing functional
# tests stay green. New adversarial auth tests set MEMORY_AUTH_MODE="closed"
# explicitly within the test.
os.environ.setdefault("MEMORY_AUTH_MODE", "open")

# ---------------------------------------------------------------------------
# Test embedding config — activates when MEMORY_TEST_EMBEDDING=1
# ---------------------------------------------------------------------------
# Set env vars BEFORE any infra module imports so that get_config() picks
# them up on first call (including from background threads in
# EmbeddingSearch._load_model).  These are no-ops unless MEMORY_TEST_EMBEDDING=1.
_TEST_EMBEDDING = os.environ.get("MEMORY_TEST_EMBEDDING", "0") == "1"
_TEST_MODEL_ID = "intfloat/e5-small-v2"


def _should_redirect(p) -> bool:
    p_str = str(p)
    if ".venv" in p_str or "site-packages" in p_str:
        return False
    return (p_str.endswith("/.config/agentic-memory") or p_str.endswith("/.config/agentic-memory/")) and "agentic-memory-wt-packaging" not in p_str

class PathRedirector(list):
    def insert(self, index, value):
        if _should_redirect(value):
            value = WORKTREE_ROOT
        super().insert(index, value)

    def append(self, value):
        if _should_redirect(value):
            value = WORKTREE_ROOT
        super().append(value)

    def extend(self, values):
        super().extend(
            WORKTREE_ROOT if _should_redirect(v) else v
            for v in values
        )

    def __setitem__(self, index, value):
        if _should_redirect(value):
            value = WORKTREE_ROOT
        super().__setitem__(index, value)

    def __iadd__(self, values):
        return super().__iadd__(
            WORKTREE_ROOT if _should_redirect(v) else v
            for v in values
        )

# Initialize PathRedirector with current sys.path redirected
initial_paths = []
for p in sys.path:
    if _should_redirect(p):
        initial_paths.append(WORKTREE_ROOT)
    else:
        initial_paths.append(p)

sys.path = PathRedirector(initial_paths)

import time

# Prevent libomp / torch OpenMP segfaults on macOS when multiple
# native libraries (torch, scipy, sklearn) each bundle conflicting
# copies of libomp. Must be set before torch is ever imported.
import faulthandler

faulthandler.enable()
_faulthandler_timeout = os.environ.get("MEMORY_FAULTHANDLER_TIMEOUT", "").strip()
if _faulthandler_timeout:
    try:
        _fh_s = float(_faulthandler_timeout)
        if _fh_s > 0:
            faulthandler.dump_traceback_later(_fh_s, repeat=False)
    except ValueError:
        pass
os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("RAYON_NUM_THREADS", "1")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")
os.environ.setdefault("VECLIB_MAXIMUM_THREADS", "1")
os.environ.setdefault("NUMEXPR_NUM_THREADS", "1")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

# ---------------------------------------------------------------------------
# Tenant-isolation bootstrap for test connections.
#
# The tenant-isolation hardening routes memory reads through the
# `tenant_memories` TEMP VIEW (and the `tenant_id()` SQLite function), which
# is created on every connection handed out by infra/db.py's connection
# pool. Many tests, however, open raw `sqlite3.connect(...)` connections to
# their bootstrapped temp DBs and never go through the pool — so the view
# (and the function) are absent, and any query against `tenant_memories`
# raises "no such table: tenant_memories" / "no such function: tenant_id".
#
# Rather than seeding the view in ~20 individual test files, we seed it on
# every sqlite connection opened during the test session *once the `memories`
# table already exists*. The seeding is idempotent and best-effort: it is a
# no-op for the bootstrap/migration connection (which opens against an empty
# file and builds the schema afterwards, so seeding there would break
# migration 042's RENAME), for connections that already have the view (e.g.
# those created by the pool), and for any connection where `memories` is not
# yet present. This mirrors the production connection-setup contract for the
# test environment.
# ---------------------------------------------------------------------------
import sqlite3 as _sqlite3
from urllib.parse import parse_qs as _parse_qs, unquote as _unquote, urlparse as _urlparse

_ami_original_connect = _sqlite3.connect
_EVAL_DIR_STR = str(Path(__file__).resolve().parent)
_TESTS_DIR_STR = str(Path(__file__).resolve().parent.parent / "tests")
_DEFAULT_PROD_CONFIG_DIR = (Path.home() / ".config" / "agentic-memory").resolve()
_REPO_ROOT_RESOLVED = Path(__file__).resolve().parent.parent
_CACHED_MEMORIES_COLUMNS: tuple[str, ...] | None = None


def _is_test_caller() -> bool:
    """Return True only when the immediate sqlite3.connect caller is a test file."""
    try:
        caller_file = sys._getframe(2).f_code.co_filename
        return caller_file.startswith(_EVAL_DIR_STR) or caller_file.startswith(
            _TESTS_DIR_STR
        )
    except Exception:
        return False


def _parse_sqlite_db_path(db_arg) -> Path | None:
    """Extract a resolved filesystem Path from a sqlite3 path or file: URI."""
    if not db_arg:
        return None

    try:
        db_str = os.fsdecode(db_arg)
    except TypeError:
        return None
    if db_str == ":memory:" or db_str.startswith("file::memory:"):
        return None
    path_str = db_str
    if db_str.startswith("file:"):
        parsed = _urlparse(db_str)
        if parsed.netloc not in ("", "localhost"):
            return None
        if "memory" in _parse_qs(parsed.query).get("mode", ()):
            return None
        path_str = _unquote(parsed.path)
        if not path_str:
            return None
    try:
        return Path(path_str).expanduser().resolve()
    except Exception:
        return None


def _is_prod_db_target(db_arg) -> bool:
    """Return True if db_arg resolves inside a live prod or repo memory/data dir."""
    resolved = _parse_sqlite_db_path(db_arg)
    if resolved is None:
        return False
    for protected in (
        _DEFAULT_PROD_CONFIG_DIR / "data",
        _DEFAULT_PROD_CONFIG_DIR / "memory",
        Path.home() / "Library" / "Application Support" / "AgenticMemory" / "data",
        Path.home() / "Library" / "Application Support" / "AgenticMemory" / "memory",
        _REPO_ROOT_RESOLVED / "memory",
        _REPO_ROOT_RESOLVED / "data",
    ):
        try:
            resolved.relative_to(protected.resolve())
            return True
        except ValueError:
            continue
    return False


def _is_readonly_connect(args, kwargs) -> bool:
    """Return True only when sqlite3.connect opens a file: URI with mode=ro."""
    db_arg = args[0] if args else kwargs.get("database")
    uri_flag = bool(kwargs.get("uri", False) or (len(args) > 7 and args[7]))
    if not db_arg or not uri_flag:
        return False

    try:
        db_str = os.fsdecode(db_arg)
    except TypeError:
        return False
    if not db_str.startswith("file:"):
        return False
    parsed = _urlparse(db_str)
    modes = _parse_qs(parsed.query).get("mode", ())
    return bool(modes) and all(m == "ro" for m in modes)


def _is_prod_db_write_allowed(db_arg) -> bool:
    """Allow non-RO prod DB connections only via explicit opt-in or _ProdDBGuarded."""
    if os.environ.get("MEMORY_ALLOW_PROD_DB_WRITE") == "1":
        return True
    target = _parse_sqlite_db_path(db_arg)
    if target is None:
        return False
    frame = sys._getframe(1)
    depth = 0
    while frame is not None and depth < 40:
        self_obj = frame.f_locals.get("self")
        if self_obj is not None:
            mro_names = {c.__name__ for c in type(self_obj).__mro__}
            if "_ProdDBGuarded" in mro_names:
                guarded = getattr(self_obj, "_guarded_db_path", None)
                if guarded is not None:
                    try:
                        if Path(guarded).expanduser().resolve() == target:
                            return True
                    except Exception:
                        pass
        frame = frame.f_back
        depth += 1
    return False


def _ami_patched_connect(*args, **kwargs):
    db_arg = args[0] if args else kwargs.get("database")
    # Rule 8 hard guard: block any non-read-only connection (direct or indirect)
    # targeting a live production or repo memory/data DB unless explicitly guarded.
    if (
        _is_prod_db_target(db_arg)
        and not _is_readonly_connect(args, kwargs)
        and not _is_prod_db_write_allowed(db_arg)
    ):
        raise RuntimeError(
            f"Rule 8: refusing non-read-only sqlite3.connect to production DB target "
            f"{db_arg!r} during tests. Use a temp DB, open with uri=True and ?mode=ro, "
            "or guard the target DB with _ProdDBGuarded."
        )
    conn = _ami_original_connect(*args, **kwargs)
    # Scope strictly to direct calls from eval/ or tests/ targeting non-prod DBs
    # so missing tenant_memories views/functions in production modules are never
    # silently papered over.
    if not _is_test_caller() or _is_prod_db_target(db_arg):
        return conn
    # Fast-skip exact journal DBs (never match memories DBs named e.g. journal_*.db).
    if db_arg:
        try:
            _db_str = os.fsdecode(db_arg)
            if _db_str.endswith("journal.db") or "/journal" in _db_str:
                _base = os.path.basename(_db_str.split("?", 1)[0])
                if _base in ("journal.db", "journal2.db"):
                    return conn
        except TypeError:
            pass
    try:
        # M10 fix: make tenant_id configurable via env var
        _tid = os.environ.get("TEST_TENANT_ID", "default")
        conn.create_function("tenant_id", 0, lambda: _tid)
        # Only seed the view once `memories` already exists in this database.
        # The bootstrap/migration connection opens against an empty file and
        # builds the schema afterwards; seeding the view there would create a
        # dependency that breaks migration 042's `ALTER ... RENAME TO memories`
        # (a view referencing `memories` forces "no such table: main.memories"
        # at RENAME time). The test's later connection opens against the
        # already-built file and gets the view here.
        _has = conn.execute(
            "SELECT 1 FROM sqlite_master "
            "WHERE type IN ('table','view') AND name='memories'"
        ).fetchone()
        if _has:
            conn.execute(
                "CREATE TEMP VIEW IF NOT EXISTS tenant_memories AS "
                "SELECT * FROM memories WHERE tenant_id = tenant_id()"
            )
            # Add INSTEAD OF trigger so writes through the view work
            # (SQLite views are not directly writable).
            # B30 fix: dynamically resolve actual columns from the table
            # instead of using _MEMORIES_COLUMNS directly, because
            # _MEMORIES_COLUMNS may include columns (e.g. data_subject_sub)
            # that are added by later numbered migrations and don't exist
            # yet in a bare/mid-migration memories table.  Referencing a
            # non-existent column in the trigger body causes FK-validation
            # failures during DDL like `CREATE TABLE ... REFERENCES
            # memories(id)` — see eval/test_db_drift.py cascade failure.
            try:
                existing_cols = {
                    r[1]
                    for r in conn.execute(
                        "PRAGMA table_info(memories)"
                    ).fetchall()
                }
            except Exception:
                existing_cols = set()
            global _CACHED_MEMORIES_COLUMNS
            if _CACHED_MEMORIES_COLUMNS is None:
                from infra.db import _MEMORIES_COLUMNS
                _CACHED_MEMORIES_COLUMNS = tuple(_MEMORIES_COLUMNS)
            trigger_cols = [
                c for c in _CACHED_MEMORIES_COLUMNS if c in existing_cols
            ]
            if trigger_cols:
                cols = ", ".join(f"NEW.{c}" for c in trigger_cols)
                col_list = ", ".join(trigger_cols)
                try:
                    conn.execute("DROP TRIGGER IF EXISTS _tenant_memories_update")
                    conn.execute(
                        f"CREATE TEMP TRIGGER _tenant_memories_update "
                        f"INSTEAD OF UPDATE ON tenant_memories BEGIN "
                        f"UPDATE memories SET "
                        f"({col_list}) = (SELECT {cols}) "
                        f"WHERE id = OLD.id; END"
                    )
                except Exception:
                    pass
    except Exception:
        pass
    return conn


_sqlite3.connect = _ami_patched_connect


# ---------------------------------------------------------------------------
# CW-R1-T8 hard guard: block test file writes to live AgenticMemory/data/
# or ~/.config/agentic-memory/memory/ (including via symlinks).
# ---------------------------------------------------------------------------
import builtins as _builtins
import io as _io

_ami_original_open = _builtins.open
_ami_original_io_open = _io.open
_ami_original_os_open = os.open
_ami_original_os_unlink = os.unlink
_ami_original_os_remove = os.remove
_ami_original_os_rename = os.rename
_ami_original_os_replace = os.replace
_OS_WRITE_FLAGS = (
    os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
)
_PROD_DATA_WRITE_DIRS: tuple[Path, ...] = (
    (Path.home() / "Library" / "Application Support" / "AgenticMemory" / "data").resolve(),
    (Path.home() / "Library" / "Application Support" / "AgenticMemory" / "memory").resolve(),
    (_DEFAULT_PROD_CONFIG_DIR / "data").resolve(),
    (_DEFAULT_PROD_CONFIG_DIR / "memory").resolve(),
    (_REPO_ROOT_RESOLVED / "memory").resolve(),
    (_REPO_ROOT_RESOLVED / "data").resolve(),
)
_PROD_DATA_WRITE_DIRS_CF: tuple[str, ...] = tuple(
    str(p).rstrip("/").casefold() for p in _PROD_DATA_WRITE_DIRS
)


def _is_write_open_mode(mode) -> bool:
    return isinstance(mode, str) and any(ch in mode for ch in ("w", "a", "x", "+"))


def _resolve_guard_path(raw: str, *, follow_symlinks: bool) -> Path:
    p = Path(raw).expanduser()
    if follow_symlinks or p.name in ("", ".", ".."):
        return p.resolve()
    return p.parent.resolve() / p.name


def _is_prod_data_write_target(file_arg, *, follow_symlinks: bool = True) -> bool:
    if not isinstance(file_arg, (str, bytes, os.PathLike)):
        return False
    try:
        raw = os.fsdecode(file_arg)
    except TypeError:
        return False
    if not raw or "\x00" in raw:
        return False
    try:
        resolved = _resolve_guard_path(raw, follow_symlinks=follow_symlinks)
    except Exception:
        return False
    if sys.platform == "darwin":
        resolved_cf = str(resolved).rstrip("/").casefold()
        return any(
            resolved_cf == prot_cf or resolved_cf.startswith(prot_cf + "/")
            for prot_cf in _PROD_DATA_WRITE_DIRS_CF
        )
    for protected in _PROD_DATA_WRITE_DIRS:
        try:
            resolved.relative_to(protected)
            return True
        except ValueError:
            continue
    return False


def _make_guarded_open(orig_open):
    def _guarded_open(file, mode="r", *args, **kwargs):
        if _is_write_open_mode(mode) and _is_prod_data_write_target(file):
            raise RuntimeError(
                f"CW-R1-T8: refusing write/append open to live production data "
                f"path {file!r} (mode={mode!r}) during tests. Redirect writes "
                "via MEMORY_DATA_DIR or tmp_path."
            )
        return orig_open(file, mode, *args, **kwargs)

    return _guarded_open


def _guarded_os_open(path, flags, *args, **kwargs):
    if (
        isinstance(flags, int)
        and (flags & _OS_WRITE_FLAGS)
        and _is_prod_data_write_target(path)
    ):
        raise RuntimeError(
            f"CW-R1-T8: refusing os.open write to live production data "
            f"path {path!r} (flags={flags!r}) during tests. Redirect writes "
            "via MEMORY_DATA_DIR or tmp_path."
        )
    return _ami_original_os_open(path, flags, *args, **kwargs)


def _make_guarded_remove(orig_fn, name: str):
    def _guarded_remove(path, *args, **kwargs):
        if _is_prod_data_write_target(path, follow_symlinks=False):
            raise RuntimeError(
                f"CW-R1-T8: refusing {name} on live production data "
                f"path {path!r} during tests. Redirect writes "
                "via MEMORY_DATA_DIR or tmp_path."
            )
        return orig_fn(path, *args, **kwargs)

    return _guarded_remove


def _make_guarded_rename(orig_fn, name: str):
    def _guarded_rename(src, dst, *args, **kwargs):
        if _is_prod_data_write_target(src, follow_symlinks=False) or _is_prod_data_write_target(
            dst, follow_symlinks=False
        ):
            raise RuntimeError(
                f"CW-R1-T8: refusing {name} touching live production data "
                f"({src!r} -> {dst!r}) during tests. Redirect writes "
                "via MEMORY_DATA_DIR or tmp_path."
            )
        return orig_fn(src, dst, *args, **kwargs)

    return _guarded_rename


_ami_guarded_open = _make_guarded_open(_ami_original_open)
_ami_guarded_io_open = _make_guarded_open(_ami_original_io_open)
_ami_guarded_os_unlink = _make_guarded_remove(_ami_original_os_unlink, "os.unlink")
_ami_guarded_os_remove = _make_guarded_remove(_ami_original_os_remove, "os.remove")
_ami_guarded_os_rename = _make_guarded_rename(_ami_original_os_rename, "os.rename")
_ami_guarded_os_replace = _make_guarded_rename(_ami_original_os_replace, "os.replace")
_builtins.open = _ami_guarded_open
_io.open = _ami_guarded_io_open
os.open = _guarded_os_open
os.unlink = _ami_guarded_os_unlink
os.remove = _ami_guarded_os_remove
os.rename = _ami_guarded_os_rename
os.replace = _ami_guarded_os_replace


def pytest_unconfigure(config):
    """Restore global monkey-patches, top-level env vars, and cancel faulthandler."""
    _sqlite3.connect = _ami_original_connect
    _builtins.open = _ami_original_open
    _io.open = _ami_original_io_open
    os.open = _ami_original_os_open
    os.unlink = _ami_original_os_unlink
    os.remove = _ami_original_os_remove
    os.rename = _ami_original_os_rename
    os.replace = _ami_original_os_replace
    for k, v in _ami_saved_top_level_env.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    shutil.rmtree(_SESSION_DATA_DIR_ROOT, ignore_errors=True)
    try:
        faulthandler.cancel_dump_traceback_later()
    except Exception:
        pass


def embedding_available() -> bool:
    """Check if the embedding model (model2vec) is loaded and usable."""
    try:
        from infra.embedding_search import get_embedding_search
        es = get_embedding_search()
        # M11 fix: check _model_loaded flag instead of es.model to avoid
        # race with background loader thread.
        return es._model_loaded and es.model is not None
    except Exception:
        return False
# NOTE: KMP_DUPLICATE_LIB_OK and OMP_NUM_THREADS stay at module level
# because they must be set before torch is first imported. All other
# test env vars are in the session-scoped _test_env fixture below.

# 2026-06-20: MEMORY_DB_PATH is intentionally NOT set here. The
# 14 production-DB tests in test_p0_p1_p2_fixes.py skip when
# the env var is unset. They DO pass when the env var is set
# (verified: 30/30 pass with MEMORY_DB_PATH pointing at the
# live DB), but the live DB has FK violations (137 critical
# findings in user_profile_access_log as of 2026-06-20) that
# cause cross-pollution failures in other test files. The
# p0_p1_p2 tests should be re-enabled after the FK cleanup
# (separate work item).

import pytest


# ---------------------------------------------------------------------------
# Session-level daemon cleanup: before any test runs, kill the auto-save
# daemon for the default memory dir if it's running.  Tests use isolated
# temp DBs and don't need the daemon; a leftover daemon from a previous
# session can interfere with flcok-based test DB operations.
# ---------------------------------------------------------------------------
def _cleanup_auto_save_daemon() -> bool:
    """Stop a test-scoped auto-save daemon ONLY inside an explicit temp config dir.

    Never touches the live default ~/.config/agentic-memory daemon manifest.
    Returns True if a daemon manifest entry or lock was observed.
    """
    cfg_dir_env = os.environ.get("MEMORY_CONFIG_DIR", "").strip()
    if not cfg_dir_env:
        return False
    try:
        cfg_dir = Path(cfg_dir_env).expanduser().resolve()
    except Exception:
        return False
    if cfg_dir == _DEFAULT_PROD_CONFIG_DIR or cfg_dir == _REPO_ROOT_RESOLVED:
        return False

    found_daemon = False
    killed: list[int] = []
    try:
        manifest_path = cfg_dir / ".auto_save_daemon_manifest.json"
        if manifest_path.exists():
            import json
            manifest = json.loads(manifest_path.read_text())
            if manifest:
                found_daemon = True
            for key, info in list(manifest.items()):
                pid = info.get("pid", 0)
                if pid > 0:
                    try:
                        os.kill(pid, 0)
                        os.kill(pid, signal.SIGTERM)
                        killed.append(pid)
                    except (OSError, ProcessLookupError):
                        pass
            manifest_path.write_text("{}")
    except Exception:
        pass

    # M14 fix: give each PID its own 5s deadline instead of sharing one
    for pid in killed:
        deadline = time.time() + 5.0
        while time.time() < deadline:
            try:
                os.kill(pid, 0)
            except (OSError, ProcessLookupError):
                break
            time.sleep(0.05)
        else:
            try:
                os.kill(pid, signal.SIGKILL)
            except (OSError, ProcessLookupError):
                pass
    return found_daemon

# Make sibling modules (eval/_fixtures.py) importable when this conftest
# is loaded. Pytest doesn't add the conftest's directory to sys.path
# automatically, but the bootstrap helper is needed at conftest-load time.
_CONFTEST_DIR = Path(__file__).resolve().parent
if str(_CONFTEST_DIR) not in sys.path:
    sys.path.insert(0, str(_CONFTEST_DIR))

# 2026-06-21: cron scripts moved to cron/ subdirectory. Add the cron/
# directory to sys.path so `import cron_backup` etc. still work in tests.
_CRON_DIR = _CONFTEST_DIR.parent / "cron"
if _CRON_DIR.is_dir() and str(_CRON_DIR) not in sys.path:
    sys.path.insert(0, str(_CRON_DIR))

from _fixtures import bootstrap_temp_db  # noqa: E402


# H21 migration goal: get every test onto a fixture that gives it a
# fully-bootstrapped temp DB. The canonical pattern is to copy the live
# prod schema (which has all 6 migrations applied). Tests that use this
# pattern pass reliably.
#
# See: projects/h21-fix-plan-2026-06-16
#      test_no_silent_search_failures.py for the working pattern.
#
# bootstrap_temp_db is defined in eval/_fixtures.py so test files can
# import it directly. The temp_db_path fixture below uses it.

_TEST_ENV_VARS = {
    "MEMORY_LLM_EXTRACTION": "0",
    "MEMORY_KNOWLEDGE_GRAPH": "1",
    "MEMORY_ADAPTIVE_RETENTION": "1",
    "MEMORY_LLM_HYBRID": "0",
    "MEMORY_QUALITY_GATES": "1",
    # CQRS journal disabled in tests (overrides memory.toml). Most tests
    # directly read memory.db after writes and expect synchronous behavior.
    # Dedicated write-journal integration tests opt in via their own config.
    "MEMORY_WRITE_JOURNAL_ENABLED": "0",
    # Downgrade config drift enforcement from hard_fail to warn so that
    # env-var overrides (like MEMORY_WRITE_JOURNAL_ENABLED=0 above) don't
    # block startup. Tests intentionally override TOML flags.
    "MEMORY_FAIL_ON_INTEGRITY_DRIFT": "0",
    "OMP_NUM_THREADS": "1",
    "RAYON_NUM_THREADS": "1",
    "OPENBLAS_NUM_THREADS": "1",
    "MKL_NUM_THREADS": "1",
    "VECLIB_MAXIMUM_THREADS": "1",
    "NUMEXPR_NUM_THREADS": "1",
    "TOKENIZERS_PARALLELISM": "false",
    "OBJC_DISABLE_INITIALIZE_FORK_SAFETY": "YES",
}

@pytest.fixture(scope="session", autouse=False)
def _test_embedding_setup():
    """Activate the test embedding model (intfloat/e5-small-v2) for embedding tests.

    When MEMORY_TEST_EMBEDDING=1: sets env vars + resets the config singleton
    so EmbeddingSearch._load_model picks up sentence-transformers + e5-small-v2.
    When MEMORY_TEST_EMBEDDING is not set: no-op (embedding tests are skipped).

    Embedding test files opt in with:
        @pytest.mark.usefixtures("_test_embedding_setup")
    """
    if not _TEST_EMBEDDING:
        yield
        return
    os.environ["MEMORY_EMBEDDING_BACKEND"] = "sentence-transformers"
    os.environ["MEMORY_EMBEDDING_MODEL_ID"] = _TEST_MODEL_ID
    os.environ["MEMORY_EMBEDDING_MODEL_REVISION"] = ""
    try:
        from config import reset_config
        reset_config()
    except Exception:
        pass
    try:
        from infra.embedding_search import reset_embedding_search
        reset_embedding_search()
    except Exception:
        pass
    yield


@pytest.fixture(scope="session", autouse=True)
def _test_session_env():
    _saved = {}
    for k, v in _TEST_ENV_VARS.items():
        _saved[k] = os.environ.get(k)
        os.environ[k] = v
    # CW-R1-T8: isolate runtime JSONL/data writers away from live
    # ~/Library/Application Support/AgenticMemory/data/ even for subprocesses
    # that inherit os.environ without using a per-test tmp_path fixture.
    for k in (
        "MEMORY_DRIFT_AUDIT_PATH",
        "MEMORY_AUDIT_DEAD_LETTER_PATH",
        "MEMORY_HOME",
        "GLOBAL_MEM_DIR",
    ):
        _saved[k] = os.environ.get(k)
        os.environ.pop(k, None)
    _saved["MEMORY_DATA_DIR"] = os.environ.get("MEMORY_DATA_DIR")
    os.environ["MEMORY_DATA_DIR"] = str(_SESSION_DATA_DIR)
    # H12 fix: set embedding env vars in fixture with cleanup
    if _TEST_EMBEDDING:
        for k, v in {
            "MEMORY_EMBEDDING_BACKEND": "sentence-transformers",
            "MEMORY_EMBEDDING_MODEL_ID": _TEST_MODEL_ID,
            "MEMORY_EMBEDDING_MODEL_REVISION": "",
        }.items():
            _saved[k] = os.environ.get(k)
            os.environ.setdefault(k, v)
    yield
    for k, v in _saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


@pytest.fixture(autouse=True)
def isolate_test_data_dir(tmp_path, monkeypatch):
    """Autouse fixture: point MEMORY_DATA_DIR at a per-test temp directory."""
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("MEMORY_DATA_DIR", str(data_dir))
    monkeypatch.delenv("MEMORY_HOME", raising=False)
    monkeypatch.delenv("GLOBAL_MEM_DIR", raising=False)
    monkeypatch.delenv("MEMORY_DRIFT_AUDIT_PATH", raising=False)
    monkeypatch.delenv("MEMORY_AUDIT_DEAD_LETTER_PATH", raising=False)
    yield data_dir


@pytest.fixture(autouse=True)
def _clear_reranker_caches_between_tests():
    """Reset reranker caches between tests to prevent cross-test pollution.

    Only activates when the reranker module is already imported.
    """
    yield
    import sys
    if "search.rerankers" in sys.modules:
        from search.rerankers import clear_reranker_caches
        clear_reranker_caches()


@pytest.fixture
def temp_db_path(tmp_path):
    """Pytest fixture: yields a fully-bootstrapped temp DB path.

    Usage in a test:
        def test_x(self, temp_db_path):
            db = temp_db_path
            with open_db(db) as conn:
                ...
    """
    db = tmp_path / "memory.db"
    bootstrap_temp_db(db)
    return db


# ---------------------------------------------------------------------------
# CHANGE 7 — RBAC-in-CI fixtures.
#
# The main test suite opts into the legacy "open" auth mode (see the
# MEMORY_AUTH_MODE setdefault near the top of this file) so functional tests
# stay green.  Security / auth-enforcement tests must exercise the SECURE
# default ("closed", fail-closed authorizer) against a REAL principal + RBAC
# store — not a mocked authorizer.  These fixtures provide exactly that:
#
#   * closed_auth_env   — switches the process into MEMORY_AUTH_MODE=closed
#                         for the duration of the test and restores it after.
#   * mock_admin_principal — a fully-migrated temp DB with default roles
#                         seeded and a mock admin principal (memory:admin +
#                         ops:admin) granted, scoped to its own tenant.
#   * ClosedClient      — an AgenticMemoryClient bound to that DB with the
#                         admin principal activated in agent_context, so its
#                         save/search/delete calls flow through the real
#                         mcp_authorize path under closed mode.
#
# A dedicated CI job (see .github/workflows/ci.yml "security-closed-auth")
# runs the auth/security test subset with these fixtures; the global
# MEMORY_AUTH_MODE default is left as "open" so the rest of the suite is
# unaffected.
# ---------------------------------------------------------------------------


@pytest.fixture
def closed_auth_env(monkeypatch):
    """Force the fail-closed auth mode for the duration of a test.

    Yields the mode string ("closed") so callers can assert against it.
    Restores the previous mode afterwards (the suite default is "open").
    """
    monkeypatch.setenv("MEMORY_AUTH_MODE", "closed")
    yield "closed"
    # monkeypatch reverts the env var automatically on teardown.


@pytest.fixture
def mock_admin_principal(tmp_path):
    """A migrated temp DB with a mock admin principal granted full admin.

    Yields ``(db_path, principal_id, tenant_id)``.  The principal holds both
    ``memory:admin`` and ``ops:admin`` roles, so it passes the real
    ``mcp_authorize`` check under closed mode for any memory/ops action.

    Setup uses a raw ``sqlite3.Connection`` (not the proxy-backed
    ``open_db``) so the RBAC helper signatures, which require a concrete
    ``sqlite3.Connection``, type-check cleanly.
    """
    import sqlite3

    from infra.rbac import seed_default_roles, grant_role

    db_path = tmp_path / "closed_auth.db"
    bootstrap_temp_db(db_path)
    conn = sqlite3.connect(str(db_path), timeout=10)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        seed_default_roles(conn)
        conn.commit()
    finally:
        conn.close()

    principal_id = "mock-admin-principal"
    tenant_id = "closed-auth-tenant"
    conn = sqlite3.connect(str(db_path), timeout=10)
    try:
        conn.execute(
            "INSERT INTO principals (id, kind, tenant_id) VALUES (?, 'service', ?)",
            (principal_id, tenant_id),
        )
        grant_role(conn, principal_id, "role:memory:admin:default")
        grant_role(conn, principal_id, "role:ops:admin:default")
        conn.commit()
    finally:
        conn.close()

    yield str(db_path), principal_id, tenant_id


@pytest.fixture
def closed_auth_principal(closed_auth_env, mock_admin_principal):
    """Activate the mock admin principal in agent_context, contamination-safe.

    Saves and restores the surrounding agent_context state (current agent +
    attached principal_id) so security tests that flip the process into closed
    auth mode never leak principal state into later (open-mode) tests.  Yields
    ``(db_path, principal_id, tenant_id)``.
    """
    import agent_context as _agent_context

    db_path, principal_id, tenant_id = mock_admin_principal

    # Save prior state for restoration.
    _saved_current = getattr(_agent_context._AGENT_CONTEXT, "current", None)
    _saved_principal = getattr(_agent_context._AGENT_CONTEXT, "principal_id", None)

    # AgentContext is frozen, so the principal id is attached to the
    # threading.local itself (which is what the pipeline reads) rather than to
    # the context object.  The agent_id is set to the principal's tenant so the
    # save-path tenant fallback resolves to the SAME tenant the principal is
    # bound to — otherwise tenant-scoped delete would refuse the row written by
    # this principal.
    _agent_context.init_agent(agent_id=tenant_id, namespace=tenant_id, principal_id=principal_id)

    yield db_path, principal_id, tenant_id

    # Restore prior state exactly (contamination-safe teardown).
    if _saved_current is None:
        try:
            del _agent_context._AGENT_CONTEXT.current
        except AttributeError:
            pass
    else:
        _agent_context._AGENT_CONTEXT.current = _saved_current
    if _saved_principal is None:
        try:
            del _agent_context._AGENT_CONTEXT.principal_id
        except AttributeError:
            pass
    else:
        _agent_context._AGENT_CONTEXT.principal_id = _saved_principal


@pytest.fixture
def ClosedClient(closed_auth_principal):
    """An authorized client operating under closed auth mode.

    Returns an ``AgenticMemoryClient`` bound to the admin principal's DB.
    Operations genuinely pass through ``mcp_authorize`` (closed mode); there
    is no mocked authorizer.  Use it in security tests that must verify the
    enforcement path end-to-end:

        def test_something(ClosedClient):
            note_id = ClosedClient.save("secret")
            assert ClosedClient.search("secret")
    """
    from agentic_memory.client import MemoryClient

    db_path, principal_id, tenant_id = closed_auth_principal

    client = MemoryClient(db_path=db_path)
    yield client
    # agent_context + principal_id are restored by closed_auth_principal.


# ---------------------------------------------------------------------------
# 2026-06-29: Path resolution fixtures for tests that previously hardcoded
# ~/.config/agentic-memory or wrote driver scripts to REPO/memory/. On CI
# the project lives at a non-standard path (e.g. /home/runner/work/...) and
# the user install dir does not exist, so hardcoded paths broke a dozen
# tests. Use these fixtures instead of Path.home() / ".config" / "agentic-memory".
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def project_root() -> Path:
    """Repo root (directory containing pyproject.toml / conftest.py's parent)."""
    return Path(__file__).resolve().parent.parent


@pytest.fixture(scope="session")
def project_venv_python(project_root) -> Path:
    """Path to the venv python inside the project root.

    On local dev installs: <project_root>/venv/bin/python
    On CI: same path (CI uses the same venv layout).
    Falls back to sys.executable if no project-local venv exists.
    """
    venv_py = project_root / "venv" / "bin" / "python"
    if not venv_py.exists():
        venv_py = project_root / ".venv" / "bin" / "python"
    if not venv_py.exists():
        venv_py = Path(str(sys.executable))
    return Path(venv_py)


@pytest.fixture
def project_memory_dir(project_root, tmp_path):
    """A writable memory/ dir for driver scripts and test artifacts.

    Uses tmp_path by default so the test is hermetic. Tests that need
    a real REPO/memory/ dir can opt in via the `use_real_memory_dir`
    marker, but the default is tmp_path to avoid CI side-effects.
    """
    d = tmp_path / "memory"
    d.mkdir(exist_ok=True)
    return d


collect_ignore = []
for _f in os.listdir(os.path.dirname(__file__)):
    if _f.startswith("test_all_") and _f.endswith(".py"):
        collect_ignore.append(_f)


def pytest_configure(config):
    """Register custom markers."""
    config.addinivalue_line(
        "markers", "slow: marks tests as slow (use -m 'not slow' to skip)"
    )


# Phase 2 (Rule #4): pytest plugin that auto-saves a flaky-test
# memory when a session finishes with xpass (or other flaky) tests.
# Best-effort: never blocks test completion.
_flaky_items: list[tuple[str, str]] = []


def pytest_runtest_makereport(item, call):
    """Collect xpass tests as flaky indicators."""
    try:
        report = call.get_result()
    except AttributeError:
        return
    if report.outcome == "passed" and item.get_closest_marker("xfail"):
        when = call.when
        _flaky_items.append((item.nodeid, when))


def pytest_sessionfinish(session, exitstatus):  # noqa: ARG001
    """Session-end hooks: drain the write queue, close the pool, save lessons.

    2026-06-29 fix: the sqlite_write_queue module-level singleton starts a
    daemon thread on import. When a worker process exits (especially under
    xdist or --forked, or when a test segfaults), the daemon thread is killed
    abruptly without releasing the SQLite connection or the db_path_flock. That
    triggered the exit-139 segfault in the no-extras job: the main process was
    stuck waiting on a queue whose worker thread had already died holding a
    locked DB file, and atexit finalisation then segfaulted during native
    shutdown (sqlite + numpy + usearch). Stopping the queue at session end
    gives the thread a chance to drain pending writes and release the
    flock before the process exits.
    """
    # 1. Close every connection the pool is still holding FIRST so any
    #    WAL-mode locks held by pool connections are released before we
    #    ask the write queue to stop.
    try:
        from infra.db import connection_pool
        connection_pool.close_all()
    except Exception:
        pass
    # 2. Drain the singleton write queue and join its thread.
    try:
        from infra import db_write_queue

        q = getattr(db_write_queue, "sqlite_write_queue", None)
        if q is not None and hasattr(q, "stop"):
            try:
                q.stop(timeout=30.0)
            except TypeError:
                q.stop()
            except Exception:
                pass
    except Exception:
        pass

    # 3. Stop any test-scoped auto-save daemon (never prod).
    _cleanup_auto_save_daemon()

    # 4. Cancel faulthandler timer and clear flaky tracking (no discarded temp DB write).
    try:
        faulthandler.cancel_dump_traceback_later()
    except Exception:
        pass
    _flaky_items.clear()


@pytest.fixture(autouse=True)
def clear_pool_between_tests():
    """Autouse fixture to clear the connection pool before and after every test.

    This prevents tests that leak connections (by calling connection_pool.get()
    and not returning them) from causing PoolExhaustedError in subsequent tests
    now that the pool strictly enforces max_size limits.
    """
    try:
        from infra.db import connection_pool

        if (
            connection_pool._pool
            or connection_pool._ro_pool
            or connection_pool._ro_detached_conns
            or connection_pool._journal_conns
        ):
            connection_pool.clear(optimize=False)
    except Exception:
        pass
    yield
    try:
        from infra.db import connection_pool

        if (
            connection_pool._pool
            or connection_pool._ro_pool
            or connection_pool._ro_detached_conns
            or connection_pool._journal_conns
        ):
            connection_pool.clear(optimize=False)
    except Exception:
        pass


_wq_ops_since_reset = 0
_wq_hooked_obj = None


def _ensure_write_queue_tracker() -> None:
    """Wrap sqlite_write_queue submission methods once so teardown skips idle restarts."""
    global _wq_hooked_obj, _wq_ops_since_reset
    if "infra.db_write_queue" not in sys.modules:
        return
    q = getattr(sys.modules["infra.db_write_queue"], "sqlite_write_queue", None)
    if q is None or q is _wq_hooked_obj:
        return
    for _method_name in ("start_session", "enqueue_write", "enqueue_transaction"):
        _orig = getattr(q, _method_name, None)
        if _orig is None:
            continue

        def _make_wrapper(orig_fn):
            def _wrapped(*args, **kwargs):
                global _wq_ops_since_reset
                _wq_ops_since_reset += 1
                return orig_fn(*args, **kwargs)
            return _wrapped

        setattr(q, _method_name, _make_wrapper(_orig))
    _wq_hooked_obj = q


def _has_auto_save_daemon_activity() -> bool:
    """Return True only if an auto-save daemon lock or manifest is present."""
    auto_save_mod = sys.modules.get("background.auto_save")
    if auto_save_mod is not None:
        locks = getattr(auto_save_mod, "_DAEMON_LOCKS", None)
        if locks:
            return True
    cfg_dir_env = os.environ.get("MEMORY_CONFIG_DIR", "").strip()
    if cfg_dir_env:
        try:
            cfg_dir = Path(cfg_dir_env).expanduser().resolve()
            if cfg_dir != _DEFAULT_PROD_CONFIG_DIR and cfg_dir != _REPO_ROOT_RESOLVED:
                manifest_path = cfg_dir / ".auto_save_daemon_manifest.json"
                if manifest_path.exists():
                    return True
        except Exception:
            pass
    return False


@pytest.fixture(autouse=True)
def reset_auto_save_state():
    """Autouse fixture: reset auto-save circuit breaker state and stop daemon
    before every test.

    The auto-save module holds circuit-breaker state (failure_times,
    circuit_open_until) at module level. Without this fixture, a test that
    triggers failures leaves the breaker open for the next test, causing
    it to see 'simulated DB locked' instead of the expected error.

    Also stops any leftover auto-save daemon from a previous test in the
    same xdist worker, which can cause worker crashes when the daemon's
    background threads conflict with the test's own threads.
    """
    global _wq_ops_since_reset
    _wq_loaded_before = "infra.db_write_queue" in sys.modules
    _ensure_write_queue_tracker()
    _wq_obj_before = _wq_hooked_obj
    _wq_ops_before = _wq_ops_since_reset
    # L7 fix: skip daemon cleanup if no daemon was ever started in this worker
    if getattr(reset_auto_save_state, "_daemon_ever_started", False):
        _cleanup_auto_save_daemon()
    try:
        from background.auto_save import _auto_save_reset_state, _AUTO_SAVE_STATE

        _auto_save_reset_state()
        _AUTO_SAVE_STATE["failure_times"] = []
        _AUTO_SAVE_STATE["circuit_open_until"] = 0.0
        _AUTO_SAVE_STATE["last_backoff_seconds"] = 0.0
    except Exception:
        pass
    yield
    try:
        from background.auto_save import _auto_save_reset_state

        if getattr(reset_auto_save_state, "_daemon_ever_started", False) or _has_auto_save_daemon_activity():
            if _cleanup_auto_save_daemon() or _has_auto_save_daemon_activity():
                reset_auto_save_state._daemon_ever_started = True
        _auto_save_reset_state()
    except Exception:
        pass
    # Flush pending audit rows before restarting the write queue so the
    # background audit writer never gets stranded waiting on a dead session.
    try:
        from infra.audit import flush_audit

        flush_audit(timeout=2.0)
    except Exception:
        pass
    # Drain the write-queue singleton only when the test actually used it
    # (or left active/pending work behind), avoiding thousands of unnecessary
    # worker thread destroy/recreate cycles on pure unit tests.
    if "infra.db_write_queue" in sys.modules:
        try:
            q = getattr(sys.modules["infra.db_write_queue"], "sqlite_write_queue", None)
            _ensure_write_queue_tracker()
            _wq_changed = (not _wq_loaded_before) or (_wq_hooked_obj is not _wq_obj_before)
            _q_used = _wq_changed or (_wq_ops_since_reset != _wq_ops_before)
            if q is not None and not _q_used:
                _shutdown_ev = getattr(q, "_shutdown", None)
                _thread = getattr(q, "_thread", None)
                _q_used = bool(
                    getattr(q, "_sessions", None)
                    or getattr(q, "_session_cmd_queues", None)
                    or getattr(q, "_dead_sessions", None)
                    or getattr(q, "_pending_futures", None)
                    or getattr(q, "_path_conns", None)
                    or (hasattr(q, "_queue") and not q._queue.empty())
                    or (_shutdown_ev is not None and _shutdown_ev.is_set())
                    or (_thread is not None and not _thread.is_alive())
                )
            if q is not None and _q_used:
                if hasattr(q, "restart"):
                    try:
                        q.restart(timeout=5.0)
                    except Exception:
                        pass
                elif hasattr(q, "stop"):
                    if q._thread is not None and q._thread.is_alive():
                        try:
                            q.stop(timeout=5.0)
                        except Exception:
                            pass
        except Exception:
            pass


@pytest.fixture(autouse=True)
def reset_lazy_config_cache():
    """Autouse fixture: clear lazy-getattr cache across test boundaries."""
    try:
        from infra.memory_common import reset_all_lazy_config_attrs

        reset_all_lazy_config_attrs()
    except Exception:
        pass
    yield
    try:
        from infra.memory_common import reset_all_lazy_config_attrs

        reset_all_lazy_config_attrs()
    except Exception:
        pass


@pytest.fixture(autouse=True)
def reset_rate_limiter_state():
    """Autouse fixture: restore infra.rate_limiter buckets across test boundaries."""

    def _reset() -> None:
        mod = sys.modules.get("infra.rate_limiter")
        if mod is not None and getattr(mod, "RATE_LIMITERS", None):
            try:
                mod.configure_rate_limits()
            except Exception:
                pass

    _reset()
    yield
    _reset()
