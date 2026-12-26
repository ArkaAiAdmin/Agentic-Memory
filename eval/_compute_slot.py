"""Host-wide compute slot semaphore aligned with IDE computeSlot.mjs.

Protocol matches ``agentic-memory-ide/scripts/lib/verify/computeSlot.mjs``:
- Shared slot directory (default ``~/.cache/ami-compute-slots`` on POSIX,
  ``%LOCALAPPDATA%\\ami-compute-slots`` on Windows, overridable via
  ``AMI_COMPUTE_SLOT_DIR``).
- Atomic ``O_CREAT | O_EXCL`` ``slot-<n>.lock`` files holding JSON metadata.
- Stale-PID reaping guarded by a per-slot ``.reap.lock`` mutex.
- Re-entrancy via ``AMI_COMPUTE_SLOT_TOKEN`` matching a live lock file.
- Automatic bypass inside CI (``CI``, ``GITHUB_ACTIONS``, etc.).
"""

from __future__ import annotations

import atexit
import contextlib
import ctypes
import errno
import json
import math
import os
import re
import secrets
import signal
import stat
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator, Mapping, MutableMapping

COMPUTE_SLOT_TOKEN_ENV = "AMI_COMPUTE_SLOT_TOKEN"
COMPUTE_SLOT_MAX_ENV = "AMI_COMPUTE_SLOTS"
COMPUTE_SLOT_DIR_ENV = "AMI_COMPUTE_SLOT_DIR"
COMPUTE_SLOT_WAIT_TIMEOUT_ENV = "AMI_COMPUTE_SLOT_WAIT_MS"

DEFAULT_MAX_COMPUTE_SLOTS = 2
DEFAULT_STALE_CORRUPT_MS = 5_000
DEFAULT_POLL_INTERVAL_MS = 150
DEFAULT_WAIT_TIMEOUT_MS = 15 * 60 * 1000

_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SLOT_FILE_RE = re.compile(r"^slot-(\d+)\.lock$")
_MAX_PID = 0xFFFFFFFF
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_ERROR_ACCESS_DENIED = 5


def _is_truthy_ci_flag(value: str | None) -> bool:
    if value is None:
        return False
    normalized = str(value).strip().lower()
    return normalized != "" and normalized != "0" and normalized != "false"


def is_ci_env(env: Mapping[str, str] | None = None) -> bool:
    """Return True when running inside CI where host slot throttling is disabled."""
    environ = os.environ if env is None else env
    if _is_truthy_ci_flag(environ.get("CI")):
        return True
    for key in ("GITHUB_ACTIONS", "GITLAB_CI", "BUILDKITE", "CIRCLECI", "TF_BUILD"):
        if str(environ.get(key) or "").lower() == "true":
            return True
    return bool((environ.get("JENKINS_URL") or "").strip())


def _posix_uid_suffix() -> str:
    getuid = getattr(os, "getuid", None)
    return f"-{getuid()}" if callable(getuid) else ""


def resolve_compute_slot_dir(
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> Path:
    """Resolve the cross-OS host-wide compute slot lock directory."""
    environ = os.environ if env is None else env
    plat = sys.platform if platform is None else platform
    override = (environ.get(COMPUTE_SLOT_DIR_ENV) or "").strip()
    if override:
        return Path(override).resolve()

    is_win = plat == "win32"
    if is_win:
        local_app_data = (environ.get("LOCALAPPDATA") or "").strip()
        if local_app_data:
            return Path(local_app_data) / "ami-compute-slots"
        home_raw = environ.get("USERPROFILE") or environ.get("HOME")
        if home_raw:
            return Path(home_raw) / ".cache" / "ami-compute-slots"
        try:
            return Path.home() / ".cache" / "ami-compute-slots"
        except RuntimeError:
            return Path(tempfile.gettempdir()) / "ami-compute-slots"

    home_raw = environ.get("HOME") or environ.get("USERPROFILE")
    if home_raw:
        return Path(home_raw) / ".cache" / "ami-compute-slots"
    try:
        return Path.home() / ".cache" / "ami-compute-slots"
    except RuntimeError:
        return Path(tempfile.gettempdir()) / f"ami-compute-slots{_posix_uid_suffix()}"


def resolve_max_compute_slots(env: Mapping[str, str] | None = None) -> int:
    """Resolve the configured maximum number of concurrent host compute slots."""
    environ = os.environ if env is None else env
    raw = (environ.get(COMPUTE_SLOT_MAX_ENV) or "").strip()
    if not raw:
        return DEFAULT_MAX_COMPUTE_SLOTS
    try:
        parsed = int(raw)
    except ValueError as exc:
        raise ValueError(
            f'Invalid {COMPUTE_SLOT_MAX_ENV}="{raw}" (expected positive integer)'
        ) from exc
    if parsed < 1:
        raise ValueError(
            f'Invalid {COMPUTE_SLOT_MAX_ENV}="{raw}" (expected positive integer)'
        )
    return parsed


def _resolve_wait_timeout_ms(
    env: Mapping[str, str],
    explicit_timeout_ms: int | float | None,
) -> float:
    if explicit_timeout_ms is not None:
        val = float(explicit_timeout_ms)
        if math.isfinite(val) and val >= 0:
            return val
        return float(DEFAULT_WAIT_TIMEOUT_MS)
    raw = (env.get(COMPUTE_SLOT_WAIT_TIMEOUT_ENV) or "").strip()
    if not raw:
        return float(DEFAULT_WAIT_TIMEOUT_MS)
    try:
        parsed = float(raw)
    except ValueError as exc:
        raise ValueError(
            f'Invalid {COMPUTE_SLOT_WAIT_TIMEOUT_ENV}="{raw}" (expected non-negative number)'
        ) from exc
    if not math.isfinite(parsed) or parsed < 0:
        raise ValueError(
            f'Invalid {COMPUTE_SLOT_WAIT_TIMEOUT_ENV}="{raw}" (expected non-negative number)'
        )
    return parsed


def _is_valid_pid(pid: object) -> bool:
    return isinstance(pid, int) and not isinstance(pid, bool) and 0 < pid <= _MAX_PID


def is_pid_alive(pid: int) -> bool:
    """Cross-OS PID liveness check."""
    if not _is_valid_pid(pid):
        return False
    if os.name == "nt":
        try:
            from ctypes import wintypes

            win_dll = getattr(ctypes, "WinDLL", None)
            if win_dll is None:
                return False
            kernel32 = win_dll("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [
                wintypes.DWORD,
                wintypes.BOOL,
                wintypes.DWORD,
            ]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.GetExitCodeProcess.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(wintypes.DWORD),
            ]
            kernel32.GetExitCodeProcess.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL

            handle = kernel32.OpenProcess(
                _PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
            )
            if not handle:
                return ctypes.get_last_error() == _ERROR_ACCESS_DENIED
            try:
                exit_code = wintypes.DWORD(0)
                ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
                if not ok:
                    return True
                return int(exit_code.value) == _STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False

    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        return exc.errno == errno.EPERM


def _parse_slot_metadata(lock_path: Path) -> tuple[os.stat_result | None, dict | None]:
    try:
        st = os.lstat(lock_path)
    except OSError:
        return None, None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return st, None
    try:
        raw = lock_path.read_text(encoding="utf-8")
        if not raw.strip():
            return st, None
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            return st, None
        return st, parsed
    except (OSError, UnicodeDecodeError, ValueError):
        return st, None


def _is_slot_lock_stale(
    lock_path: Path,
    *,
    now_ms: float,
    corrupt_grace_ms: float = DEFAULT_STALE_CORRUPT_MS,
    is_pid_alive_fn: Callable[[int], bool] = is_pid_alive,
) -> bool:
    st, meta = _parse_slot_metadata(lock_path)
    if st is None:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return True
    if meta is not None and _is_valid_pid(meta.get("pid")):
        pid = int(meta["pid"])
        if pid == os.getpid():
            return False
        return not is_pid_alive_fn(pid)
    age_ms = now_ms - (st.st_mtime * 1000.0)
    return age_ms >= corrupt_grace_ms


def _find_active_lock_for_token(
    slot_dir: Path,
    token: str,
    is_pid_alive_fn: Callable[[int], bool] = is_pid_alive,
) -> tuple[int, Path, dict] | None:
    if not isinstance(token, str) or not _SAFE_TOKEN_RE.match(token):
        return None
    try:
        entries = os.listdir(slot_dir)
    except OSError:
        return None
    for name in entries:
        match = _SLOT_FILE_RE.match(name)
        if not match:
            continue
        lock_path = slot_dir / name
        _, meta = _parse_slot_metadata(lock_path)
        if not meta or meta.get("token") != token:
            continue
        pid = meta.get("pid")
        if isinstance(pid, int) and _is_valid_pid(pid) and is_pid_alive_fn(pid):
            return int(match.group(1)), lock_path, meta
    return None


def _release_lock_by_token(lock_path: Path, token: str) -> bool:
    try:
        st, meta = _parse_slot_metadata(lock_path)
        if (
            st is not None
            and not stat.S_ISLNK(st.st_mode)
            and stat.S_ISREG(st.st_mode)
            and meta is not None
            and meta.get("token") == token
        ):
            lock_path.unlink(missing_ok=True)
            return True
    except OSError:
        pass
    return False


def _write_lock_file_exclusive(lock_path: Path, payload: dict) -> None:
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | _O_NOFOLLOW
    fd = os.open(str(lock_path), flags, 0o600)
    try:
        encoded = json.dumps(payload).encode("utf-8")
        view = memoryview(encoded)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(fd)
        with contextlib.suppress(OSError):
            lock_path.unlink(missing_ok=True)
        raise
    else:
        os.close(fd)


def _try_acquire_reap_lock(
    reap_lock_path: Path,
    *,
    now_ms: float,
    corrupt_grace_ms: float,
    is_pid_alive_fn: Callable[[int], bool],
) -> Callable[[], bool] | None:
    token = f"{os.getpid()}-{int(now_ms)}-{secrets.token_hex(6)}"
    for attempt in range(2):
        try:
            _write_lock_file_exclusive(
                reap_lock_path,
                {"pid": os.getpid(), "token": token, "startedAtMs": int(now_ms)},
            )
            return lambda: _release_lock_by_token(reap_lock_path, token)
        except FileExistsError:
            if attempt == 0 and _is_slot_lock_stale(
                reap_lock_path,
                now_ms=now_ms,
                corrupt_grace_ms=corrupt_grace_ms,
                is_pid_alive_fn=is_pid_alive_fn,
            ):
                st, meta = _parse_slot_metadata(reap_lock_path)
                pid = meta.get("pid") if meta is not None else None
                has_valid_pid = _is_valid_pid(pid)
                should_unlink = st is not None and (
                    stat.S_ISLNK(st.st_mode)
                    or not stat.S_ISREG(st.st_mode)
                    or meta is None
                    or not has_valid_pid
                    or (isinstance(pid, int) and not is_pid_alive_fn(pid))
                )
                if should_unlink:
                    with contextlib.suppress(OSError):
                        reap_lock_path.unlink(missing_ok=True)
                    continue
            return None
        except OSError:
            return None
    return None


def _reclaim_stale_lock(
    lock_path: Path,
    *,
    now_ms: float,
    corrupt_grace_ms: float,
    is_pid_alive_fn: Callable[[int], bool],
) -> bool:
    reap_lock_path = lock_path.with_name(f"{lock_path.name}.reap.lock")
    release_reap = _try_acquire_reap_lock(
        reap_lock_path,
        now_ms=now_ms,
        corrupt_grace_ms=corrupt_grace_ms,
        is_pid_alive_fn=is_pid_alive_fn,
    )
    if release_reap is None:
        return False
    try:
        # Re-verify staleness AFTER holding the reap mutex to prevent stealing live locks.
        if not _is_slot_lock_stale(
            lock_path,
            now_ms=now_ms,
            corrupt_grace_ms=corrupt_grace_ms,
            is_pid_alive_fn=is_pid_alive_fn,
        ):
            return False
        reclaim_path = lock_path.with_name(
            f"{lock_path.name}.reclaim-{os.getpid()}-{secrets.token_hex(6)}"
        )
        os.replace(lock_path, reclaim_path)
        reclaim_path.unlink(missing_ok=True)
        return True
    except OSError:
        return False
    finally:
        release_reap()


@dataclass
class ComputeSlotHandle:
    acquired: bool
    reentrant: bool
    bypassed: bool
    reason: str | None
    slot_index: int | None
    slot_dir: Path | None
    lock_path: Path | None
    token: str | None
    _release_fn: Callable[[], None] = field(default=lambda: None, repr=False)
    _released: bool = field(default=False, init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def release(self) -> None:
        with self._lock:
            if self._released:
                return
            self._released = True
        self._release_fn()


def _try_acquire_slot_once(
    *,
    slot_dir: Path,
    max_slots: int,
    label: str,
    repo_root: str | Path,
    now_ms: float,
    corrupt_grace_ms: float,
    is_pid_alive_fn: Callable[[int], bool],
) -> ComputeSlotHandle | None:
    slot_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    token = f"{os.getpid()}-{int(now_ms)}-{secrets.token_hex(8)}"
    started_at = datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc).isoformat()
    resolved_root = str(Path(repo_root).resolve())

    for slot_index in range(max_slots):
        lock_path = slot_dir / f"slot-{slot_index}.lock"
        for attempt in range(2):
            try:
                _write_lock_file_exclusive(
                    lock_path,
                    {
                        "pid": os.getpid(),
                        "token": token,
                        "slotIndex": slot_index,
                        "label": str(label or "verify"),
                        "repoRoot": resolved_root,
                        "startedAtMs": int(now_ms),
                        "startedAt": started_at,
                    },
                )
            except FileExistsError:
                if (
                    attempt == 0
                    and _is_slot_lock_stale(
                        lock_path,
                        now_ms=now_ms,
                        corrupt_grace_ms=corrupt_grace_ms,
                        is_pid_alive_fn=is_pid_alive_fn,
                    )
                    and _reclaim_stale_lock(
                        lock_path,
                        now_ms=now_ms,
                        corrupt_grace_ms=corrupt_grace_ms,
                        is_pid_alive_fn=is_pid_alive_fn,
                    )
                ):
                    continue
                break

            def _on_exit() -> None:
                _release_lock_by_token(lock_path, token)

            atexit.register(_on_exit)

            def _release() -> None:
                with contextlib.suppress(Exception):
                    atexit.unregister(_on_exit)
                _release_lock_by_token(lock_path, token)

            return ComputeSlotHandle(
                acquired=True,
                reentrant=False,
                bypassed=False,
                reason=None,
                slot_index=slot_index,
                slot_dir=slot_dir,
                lock_path=lock_path,
                token=token,
                _release_fn=_release,
            )

    return None


def acquire_compute_slot(
    *,
    env: Mapping[str, str] | None = None,
    slot_dir: str | Path | None = None,
    max_slots: int | None = None,
    label: str = "kernel-suite",
    repo_root: str | Path | None = None,
    poll_interval_ms: int = DEFAULT_POLL_INTERVAL_MS,
    wait_timeout_ms: int | float | None = None,
    corrupt_grace_ms: float = DEFAULT_STALE_CORRUPT_MS,
    is_pid_alive_fn: Callable[[int], bool] = is_pid_alive,
    on_wait: Callable[[dict], None] | None = None,
    stop_event: threading.Event | None = None,
) -> ComputeSlotHandle:
    """Acquire a host-wide compute slot semaphore matching IDE computeSlot.mjs."""
    environ = os.environ if env is None else env
    if is_ci_env(environ):
        return ComputeSlotHandle(
            acquired=False,
            reentrant=False,
            bypassed=True,
            reason="ci-disabled",
            slot_index=None,
            slot_dir=None,
            lock_path=None,
            token=None,
        )

    resolved_dir = (
        Path(slot_dir).resolve()
        if slot_dir is not None
        else resolve_compute_slot_dir(environ)
    )
    resolved_max = (
        resolve_max_compute_slots(environ) if max_slots is None else max_slots
    )
    if isinstance(resolved_max, bool) or not isinstance(resolved_max, int) or resolved_max < 1:
        raise ValueError(f"Invalid max_slots={resolved_max!r} (expected positive integer)")

    inherited_token = (environ.get(COMPUTE_SLOT_TOKEN_ENV) or "").strip()
    if inherited_token:
        active = _find_active_lock_for_token(
            resolved_dir, inherited_token, is_pid_alive_fn
        )
        if active is not None:
            slot_idx, lock_path, _ = active
            return ComputeSlotHandle(
                acquired=True,
                reentrant=True,
                bypassed=False,
                reason="reentrant-token",
                slot_index=slot_idx,
                slot_dir=resolved_dir,
                lock_path=lock_path,
                token=inherited_token,
            )

    timeout_ms = _resolve_wait_timeout_ms(environ, wait_timeout_ms)
    resolved_root = Path.cwd() if repo_root is None else repo_root
    start_ms = time.time() * 1000.0
    notified_wait = False

    while True:
        if stop_event is not None and stop_event.is_set():
            raise InterruptedError("Compute slot acquisition aborted")

        now_ms = time.time() * 1000.0
        handle = _try_acquire_slot_once(
            slot_dir=resolved_dir,
            max_slots=resolved_max,
            label=label,
            repo_root=resolved_root,
            now_ms=now_ms,
            corrupt_grace_ms=corrupt_grace_ms,
            is_pid_alive_fn=is_pid_alive_fn,
        )
        if handle is not None:
            return handle

        elapsed_ms = now_ms - start_ms
        if elapsed_ms >= timeout_ms:
            raise TimeoutError(
                f"Timed out after {int(timeout_ms)}ms waiting for a host compute slot "
                f"({resolved_max} max in {resolved_dir})"
            )

        if not notified_wait:
            notified_wait = True
            if on_wait is not None:
                on_wait(
                    {
                        "slot_dir": resolved_dir,
                        "max_slots": resolved_max,
                        "elapsed_ms": elapsed_ms,
                    }
                )

        remaining_s = max(0.01, min(poll_interval_ms, timeout_ms - elapsed_ms) / 1000.0)
        if stop_event is not None:
            if stop_event.wait(timeout=remaining_s):
                raise InterruptedError("Compute slot acquisition aborted")
        else:
            time.sleep(remaining_s)


@contextlib.contextmanager
def compute_slot(
    *,
    env: MutableMapping[str, str] | None = None,
    slot_dir: str | Path | None = None,
    max_slots: int | None = None,
    label: str = "kernel-suite",
    repo_root: str | Path | None = None,
    poll_interval_ms: int = DEFAULT_POLL_INTERVAL_MS,
    wait_timeout_ms: int | float | None = None,
    corrupt_grace_ms: float = DEFAULT_STALE_CORRUPT_MS,
    is_pid_alive_fn: Callable[[int], bool] = is_pid_alive,
    on_wait: Callable[[dict], None] | None = None,
    on_signal: Callable[[int], None] | None = None,
    install_signal_handlers: bool = True,
) -> Iterator[ComputeSlotHandle]:
    """Context manager acquiring a host compute slot with signal-safe cleanup."""
    environ: MutableMapping[str, str] = os.environ if env is None else env
    handle = acquire_compute_slot(
        env=environ,
        slot_dir=slot_dir,
        max_slots=max_slots,
        label=label,
        repo_root=repo_root,
        poll_interval_ms=poll_interval_ms,
        wait_timeout_ms=wait_timeout_ms,
        corrupt_grace_ms=corrupt_grace_ms,
        is_pid_alive_fn=is_pid_alive_fn,
        on_wait=on_wait,
    )

    had_prev = COMPUTE_SLOT_TOKEN_ENV in environ
    prev_token = environ.get(COMPUTE_SLOT_TOKEN_ENV)
    did_set = (not handle.bypassed) and (not handle.reentrant) and bool(handle.token)
    if did_set and handle.token is not None:
        environ[COMPUTE_SLOT_TOKEN_ENV] = handle.token

    prev_handlers: dict[signal.Signals, object] = {}
    if install_signal_handlers and threading.current_thread() is threading.main_thread():
        def _handle_signal(signum: int, _frame: object) -> None:
            if on_signal is not None:
                with contextlib.suppress(Exception):
                    on_signal(signum)
            raise SystemExit(128 + signum)

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                prev_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _handle_signal)
            except (OSError, ValueError):
                pass

    try:
        yield handle
    finally:
        for sig, prev in prev_handlers.items():
            with contextlib.suppress(OSError, ValueError):
                if callable(prev) or isinstance(prev, (int, signal.Handlers)):
                    signal.signal(sig, prev)
        if did_set:
            if had_prev and prev_token is not None:
                environ[COMPUTE_SLOT_TOKEN_ENV] = prev_token
            else:
                environ.pop(COMPUTE_SLOT_TOKEN_ENV, None)
        handle.release()
