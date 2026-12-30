"""MCP tools for the Prometheus metrics server.

Allows starting, stopping, and checking the status of the
standalone metrics HTTP server (root ``metrics_server.py``).
"""

from __future__ import annotations

import json
import logging
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

from mcp_surface.mcp_common import ErrorCode, _err, with_audit
from mcp_surface.mcp_instance import mcp

logger = logging.getLogger(__name__)

_ALLOWED_ACTIONS = frozenset({"start", "stop", "status"})
_METRICS_PROCESS: subprocess.Popen | None = None
_METRICS_SCRIPT: Path | None = None
_METRICS_PORT: int | None = None
_READINESS_TIMEOUT_S = 5.0
_READINESS_POLL_INTERVAL_S = 0.1


def _resolve_metrics_script() -> Path:
    return Path(__file__).resolve().parent.parent / "metrics_server.py"


def _validate_port(port: Any) -> int | None:
    if isinstance(port, bool) or not isinstance(port, int):
        return None
    if port < 1 or port > 65535:
        return None
    return port


def _authorize_metrics_action(action: str) -> str | None:
    """Fail-closed RBAC gate for metrics server lifecycle operations."""
    try:
        from agent_context import get_agent
        from infra.authorizer import log_authorization_decision, mcp_authorize
        from infra.infrastructure import resolve_active_memory_dir

        ctx = get_agent()
        principal_id = getattr(ctx, "principal_id", None) or getattr(ctx, "agent_id", None)
        tenant_id = getattr(ctx, "tenant_id", None)
        db_path = str(resolve_active_memory_dir() / "memory.db")
        perm_action = "read" if action == "status" else "admin"

        allowed = mcp_authorize(
            principal_id=principal_id,
            action=perm_action,
            resource="ops",
            db_path=db_path,
            tenant_id=tenant_id,
        )
        log_authorization_decision(
            principal_id=principal_id,
            action=perm_action,
            resource="ops",
            allowed=bool(allowed),
            db_path=db_path,
        )
        if not allowed:
            return _err(ErrorCode.AUTHORIZATION_DENIED, "Not authorized for metrics server action")
        return None
    except Exception as exc:
        logger.warning("memory_metrics_server authorization check failed: %s", type(exc).__name__)
        return _err(ErrorCode.AUTHORIZATION_DENIED, "Authorization check failed")


def _port_is_listening(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
            return True
    except OSError:
        return False


def _wait_for_readiness(proc: subprocess.Popen, port: int, timeout_s: float = _READINESS_TIMEOUT_S) -> bool:
    deadline = time.monotonic() + max(0.2, float(timeout_s))
    url = f"http://127.0.0.1:{port}/healthz"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False
        try:
            with opener.open(url, timeout=0.5) as resp:
                if resp.status == 200 and proc.poll() is None:
                    raw = resp.read(256)
                    data = json.loads(raw.decode("utf-8"))
                    if isinstance(data, dict) and data.get("status") == "alive":
                        return proc.poll() is None
        except Exception:
            pass
        time.sleep(_READINESS_POLL_INTERVAL_S)
    return False


def _terminate_process(proc: subprocess.Popen) -> str:
    try:
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=5)
        return "stopped"
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)
        return "killed"
    except ProcessLookupError:
        return "not_running"


@mcp.tool()
@with_audit("memory_metrics_server")
def memory_metrics_server(action: str = "status", port: int = 9464) -> str:
    """Start, stop, or check the Prometheus metrics exporter server.

    Args:
        action: "start", "stop", or "status" (default).
        port: TCP port between 1 and 65535 (default: 9464).
    """
    global _METRICS_PROCESS, _METRICS_SCRIPT, _METRICS_PORT

    if not isinstance(action, str):
        return _err(ErrorCode.INVALID_ARGUMENT, "action must be one of: start, stop, status")
    norm_action = action.strip().lower()
    if norm_action not in _ALLOWED_ACTIONS:
        return _err(ErrorCode.INVALID_ARGUMENT, "action must be one of: start, stop, status")

    valid_port = _validate_port(port)
    if valid_port is None:
        return _err(ErrorCode.INVALID_ARGUMENT, "port must be an integer between 1 and 65535")

    auth_err = _authorize_metrics_action(norm_action)
    if auth_err is not None:
        return auth_err

    if norm_action == "start":
        if _METRICS_PROCESS is not None and _METRICS_PROCESS.poll() is None:
            active_port = _METRICS_PORT if _METRICS_PORT is not None else valid_port
            return json.dumps(
                {
                    "ok": True,
                    "status": "already_running",
                    "pid": _METRICS_PROCESS.pid,
                    "port": active_port,
                    "metrics_url": f"http://127.0.0.1:{active_port}/metrics",
                }
            )
        _METRICS_PROCESS = None
        _METRICS_PORT = None
        script = _resolve_metrics_script()
        if not script.exists() or not script.is_file():
            return _err(ErrorCode.NOT_FOUND, "metrics server entrypoint not found")
        if _port_is_listening(valid_port):
            return _err(ErrorCode.DB_ERROR, "metrics server port is already in use")
        try:
            proc = subprocess.Popen(
                [sys.executable, str(script), "--host", "127.0.0.1", "--port", str(valid_port)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as exc:
            logger.warning("memory_metrics_server start failed: %s", type(exc).__name__)
            return _err(ErrorCode.DB_ERROR, "metrics server failed to start")

        if not _wait_for_readiness(proc, valid_port):
            try:
                if proc.poll() is None:
                    _terminate_process(proc)
            except Exception:
                pass
            _METRICS_PROCESS = None
            _METRICS_PORT = None
            return _err(ErrorCode.DB_ERROR, "metrics server failed readiness probe")

        _METRICS_PROCESS = proc
        _METRICS_SCRIPT = script
        _METRICS_PORT = valid_port
        return json.dumps(
            {
                "ok": True,
                "status": "started",
                "pid": proc.pid,
                "port": valid_port,
                "metrics_url": f"http://127.0.0.1:{valid_port}/metrics",
            }
        )

    if norm_action == "stop":
        proc = _METRICS_PROCESS
        if proc is None or proc.poll() is not None:
            _METRICS_PROCESS = None
            _METRICS_PORT = None
            return json.dumps({"ok": True, "status": "not_running"})
        try:
            status = _terminate_process(proc)
            _METRICS_PROCESS = None
            _METRICS_PORT = None
            return json.dumps({"ok": True, "status": status})
        except Exception as exc:
            logger.warning("memory_metrics_server stop failed: %s", type(exc).__name__)
            _METRICS_PROCESS = None
            _METRICS_PORT = None
            return _err(ErrorCode.DB_ERROR, "metrics server failed to stop")

    # action == "status"
    if _METRICS_PROCESS is not None and _METRICS_PROCESS.poll() is None:
        active_port = _METRICS_PORT if _METRICS_PORT is not None else valid_port
        return json.dumps(
            {
                "ok": True,
                "status": "running",
                "pid": _METRICS_PROCESS.pid,
                "port": active_port,
            }
        )
    _METRICS_PROCESS = None
    _METRICS_PORT = None
    return json.dumps({"ok": True, "status": "not_running"})
