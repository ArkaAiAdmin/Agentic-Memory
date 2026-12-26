"""Cross-platform helper to wire and manage the shared local embedding daemon.

Stdlib-only so CLI and MCP startup remain lightweight. LaunchAgent installation
and ``launchctl`` calls are strictly guarded by ``sys.platform == "darwin"``;
other platforms cleanly fall back to in-process encoding when no Unix-socket
daemon is running.
"""

from __future__ import annotations

import logging
import os
import plistlib
import secrets
import socket
import stat
import subprocess
import sys
import xml.parsers.expat
from pathlib import Path
from typing import Any, Callable

from infra.embedding_daemon_client import health_check, resolve_socket_path

logger = logging.getLogger(__name__)

KERNEL_PLIST_NAME = "com.agentic-memory.kernel-api.plist"
_LAUNCHCTL_TIMEOUT_S = 10.0
_MAX_UNIX_SOCKET_LEN_DARWIN = 103  # 104 incl. NUL
_MAX_UNIX_SOCKET_LEN_POSIX = 107  # 108 incl. NUL


def _unix_socket_max_len() -> int:
    return _MAX_UNIX_SOCKET_LEN_DARWIN if sys.platform == "darwin" else _MAX_UNIX_SOCKET_LEN_POSIX


def is_socket_path_valid(path: Path) -> bool:
    """Return True if *path* fits the platform AF_UNIX sun_path byte limit."""
    if not hasattr(socket, "AF_UNIX"):
        return False
    encoded = os.fsencode(str(path))
    return 0 < len(encoded) <= _unix_socket_max_len()


def build_mcp_daemon_env(
    *,
    socket_path: str | Path | None = None,
    enabled: bool = True,
) -> dict[str, str]:
    """Return MCP server ``env`` overrides enabling the shared embedding daemon."""
    if not enabled or not hasattr(socket, "AF_UNIX"):
        return {}
    env: dict[str, str] = {"MEMORY_SHARED_EMBEDDING_DAEMON": "1"}
    sock = resolve_socket_path(socket_path)
    if is_socket_path_valid(sock):
        env["MEMORY_KERNEL_SOCKET"] = str(sock)
    else:
        logger.debug(
            "embedding daemon socket path exceeds platform AF_UNIX limit (%d bytes): %s",
            _unix_socket_max_len(),
            sock,
        )
    return env


def merge_mcp_entry_env(
    existing_entry: dict[str, Any],
    daemon_env: dict[str, str],
) -> tuple[dict[str, Any], bool]:
    """Merge *daemon_env* defaults into *existing_entry* without clobbering overrides.

    Returns ``(updated_entry, changed)``.
    """
    if not daemon_env:
        return dict(existing_entry), False
    updated = dict(existing_entry)
    raw_env = updated.get("env")
    env: dict[str, Any] = dict(raw_env) if isinstance(raw_env, dict) else {}
    changed = False
    for key, value in daemon_env.items():
        if key not in env or not str(env[key]).strip():
            env[key] = value
            changed = True
    if changed:
        updated["env"] = env
    return updated, changed


def _validate_plist_path_value(value: str, label: str) -> str:
    """Validate a path string embedded into a LaunchAgent XML plist."""
    if not value:
        raise ValueError(f"{label} must not be empty")
    for ch in value:
        code = ord(ch)
        if code < 0x20 or code == 0x7F:
            raise ValueError(f"{label} contains forbidden control character")
    return value


def _render_kernel_plist(
    src_plist: Path,
    base: Path,
    socket_path: str | Path | None,
) -> bytes:
    """Load the plist template and rewrite local paths with ``plistlib``."""
    raw = src_plist.read_bytes()
    data = plistlib.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("plist root must be a dict")

    base_str = _validate_plist_path_value(str(base), "repo_dir")
    script_path = _validate_plist_path_value(
        str(base / "scripts" / "kernel_api_server.sh"),
        "ProgramArguments[0]",
    )
    log_path = _validate_plist_path_value(
        str(base / "memory" / "kernel_api.launchd.log"),
        "launchd_log_path",
    )
    sock = resolve_socket_path(socket_path)
    sock_str = _validate_plist_path_value(str(sock), "socket_path")

    existing_args = data.get("ProgramArguments")
    extra_args = existing_args[1:] if isinstance(existing_args, list) and len(existing_args) > 1 else []
    data["ProgramArguments"] = [script_path, *extra_args]
    data["WorkingDirectory"] = base_str
    data["StandardOutPath"] = log_path
    data["StandardErrorPath"] = log_path

    raw_env = data.get("EnvironmentVariables")
    env_vars: dict[str, Any] = dict(raw_env) if isinstance(raw_env, dict) else {}
    env_vars["MEMORY_KERNEL_SOCKET"] = sock_str
    data["EnvironmentVariables"] = env_vars

    return plistlib.dumps(data, fmt=plistlib.FMT_XML)


def install_kernel_launchagent(
    *,
    repo_dir: Path | None = None,
    launch_agents_dir: Path | None = None,
    socket_path: str | Path | None = None,
    runner: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    """Install and load ``com.agentic-memory.kernel-api.plist`` on macOS.

    Returns a structured status dict and never raises on missing plist,
    non-macOS platforms, or ``launchctl`` errors so callers fall back gracefully.
    """
    if sys.platform != "darwin":
        return {"status": "skipped", "reason": "non_macos", "installed": False}

    base = (repo_dir or (Path.home() / ".config" / "agentic-memory")).resolve()
    src_plist = base / "scripts" / "launchd" / KERNEL_PLIST_NAME
    if not src_plist.is_file() or src_plist.is_symlink():
        # Fall back to current repo checkout when installed dir lacks the plist.
        alt_plist = Path(__file__).resolve().parent.parent / "scripts" / "launchd" / KERNEL_PLIST_NAME
        if alt_plist.is_file() and not alt_plist.is_symlink():
            src_plist = alt_plist
        else:
            return {"status": "skipped", "reason": "plist_missing", "installed": False}

    try:
        rendered_plist = _render_kernel_plist(src_plist, base, socket_path)
    except (ValueError, plistlib.InvalidFileException, xml.parsers.expat.ExpatError, OSError) as exc:
        logger.debug("install_kernel_launchagent plist render failed: %s", exc)
        return {"status": "error", "reason": f"invalid_plist: {exc}", "installed": False}

    agent_dir = launch_agents_dir or (Path.home() / "Library" / "LaunchAgents")
    dest_plist = agent_dir / KERNEL_PLIST_NAME

    tmp_plist: Path | None = None
    try:
        if agent_dir.is_symlink():
            return {"status": "skipped", "reason": "unsafe_launch_agents_dir", "installed": False}
        agent_dir.mkdir(parents=True, exist_ok=True)
        dir_st = os.lstat(agent_dir)
        if stat.S_ISLNK(dir_st.st_mode) or not stat.S_ISDIR(dir_st.st_mode):
            return {"status": "skipped", "reason": "unsafe_launch_agents_dir", "installed": False}
        if dest_plist.is_symlink():
            return {"status": "skipped", "reason": "unsafe_plist_destination", "installed": False}
        try:
            dest_st = os.lstat(dest_plist)
        except FileNotFoundError:
            dest_st = None
        if dest_st is not None and (stat.S_ISLNK(dest_st.st_mode) or not stat.S_ISREG(dest_st.st_mode)):
            return {"status": "skipped", "reason": "unsafe_plist_destination", "installed": False}

        tmp_plist = agent_dir / f".{KERNEL_PLIST_NAME}.tmp.{os.getpid()}.{secrets.token_hex(8)}"
        open_flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(tmp_plist), open_flags, 0o600)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(rendered_plist)
                fh.flush()
                os.fchmod(fh.fileno(), 0o644)
                os.fsync(fh.fileno())
        except BaseException:
            if tmp_plist.exists() or tmp_plist.is_symlink():
                try:
                    tmp_plist.unlink()
                except OSError:
                    pass
            raise
        os.replace(tmp_plist, dest_plist)
        tmp_plist = None
    except OSError as exc:
        if tmp_plist is not None:
            try:
                tmp_plist.unlink()
            except OSError:
                pass
        logger.debug("install_kernel_launchagent copy failed: %s", exc)
        return {"status": "error", "reason": f"copy_failed: {exc}", "installed": False}

    try:
        runner(
            ["launchctl", "unload", str(dest_plist)],
            capture_output=True,
            text=True,
            timeout=_LAUNCHCTL_TIMEOUT_S,
            check=False,
        )
        load_res = runner(
            ["launchctl", "load", str(dest_plist)],
            capture_output=True,
            text=True,
            timeout=_LAUNCHCTL_TIMEOUT_S,
            check=False,
        )
        rc = getattr(load_res, "returncode", 1)
        if rc != 0:
            err = (getattr(load_res, "stderr", "") or "").strip()
            logger.debug("launchctl load returned %s: %s", rc, err)
            return {
                "status": "warning",
                "reason": f"launchctl_load_failed_{rc}",
                "installed": True,
                "plist": str(dest_plist),
            }
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("install_kernel_launchagent launchctl failed: %s", exc)
        return {
            "status": "warning",
            "reason": f"launchctl_error: {type(exc).__name__}",
            "installed": True,
            "plist": str(dest_plist),
        }

    return {
        "status": "loaded",
        "reason": "ok",
        "installed": True,
        "plist": str(dest_plist),
    }


def ensure_embedding_daemon(
    *,
    socket_path: str | Path | None = None,
    install_launchagent: bool = True,
    repo_dir: Path | None = None,
    launch_agents_dir: Path | None = None,
    runner: Callable[..., Any] = subprocess.run,
    health_fn: Callable[..., bool] = health_check,
) -> dict[str, Any]:
    """Check daemon health and (on macOS) install/load the LaunchAgent if absent.

    Always returns cleanly with ``fallback=True`` when the daemon is not ready
    so MCP installation and tool execution fail open immediately.
    """
    sock = resolve_socket_path(socket_path)
    if not hasattr(socket, "AF_UNIX"):
        return {
            "status": "fallback",
            "reason": "af_unix_unsupported",
            "daemon_healthy": False,
            "socket_path": str(sock),
            "fallback": True,
        }

    if health_fn(socket_path=sock):
        return {
            "status": "running",
            "reason": "healthy",
            "daemon_healthy": True,
            "socket_path": str(sock),
            "fallback": False,
        }

    if not install_launchagent:
        return {
            "status": "fallback",
            "reason": "daemon_not_running",
            "daemon_healthy": False,
            "socket_path": str(sock),
            "fallback": True,
        }

    install_result = install_kernel_launchagent(
        repo_dir=repo_dir,
        launch_agents_dir=launch_agents_dir,
        socket_path=sock,
        runner=runner,
    )
    healthy = bool(health_fn(socket_path=sock))
    return {
        "status": "running" if healthy else install_result.get("status", "fallback"),
        "reason": "healthy" if healthy else install_result.get("reason", "unavailable"),
        "daemon_healthy": healthy,
        "installed": bool(install_result.get("installed", False)),
        "socket_path": str(sock),
        "fallback": not healthy,
    }
