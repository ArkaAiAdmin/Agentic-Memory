"""Stdlib-only Unix-socket client for the shared local embedding daemon.

Allows concurrent ``cli.py server`` MCP processes to proxy embedding inference
to the single Kernel API daemon over an ``AF_UNIX`` HTTP socket, collapsing
duplicate ``model2vec`` weights (N x ~125 MB -> 1 x ~125 MB) behind the opt-in
``MEMORY_SHARED_EMBEDDING_DAEMON=1`` flag with fast fail-open fallback.

IMPORTANT: This module MUST import only Python stdlib modules so that
``memory_mcp`` cold-start latency (<=25 ms) and RSS (<=35 MB) budgets are
never impacted.
"""

from __future__ import annotations

import base64
import http.client
import json
import logging
import math
import os
import socket
import stat
import struct
import threading
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

EMBED_ENDPOINT = "/api/v1/internal/embed"
HEALTH_ENDPOINT = "/health"
DEFAULT_TIMEOUT_MS = 200
DEFAULT_READ_TIMEOUT_MS = 2000
DEFAULT_COOLDOWN_S = 5.0
MAX_EMBED_TEXTS = 256
MAX_EMBED_TOTAL_CHARS = 512_000
_MAX_EMBED_DIM = 16384
_MAX_HEALTH_RESPONSE_BYTES = 64 * 1024  # 64 KiB
_MAX_EMBED_RESPONSE_BYTES = 8 * 1024 * 1024  # 8 MiB
_MIN_TIMEOUT_S = 0.01
_MAX_TIMEOUT_S = 30.0
_TRUTHY = frozenset({"1", "true", "yes", "on"})

_daemon_flag_lock = threading.Lock()
_is_daemon_server_process: bool = False
_daemon_server_tokens: set[int] = set()
_daemon_next_token: int = 1
_local_guard = threading.local()

_cb_lock = threading.Lock()
# Maps sock_key -> (open_until_monotonic, auth_tripped)
_cb_state: dict[str, tuple[float, bool]] = {}


@dataclass(frozen=True)
class EmbeddingDaemonResult:
    """Raw float32 embedding matrix returned by the local daemon."""

    data: bytes
    rows: int
    dim: int
    model_revision: str
    dtype: str = "float32"
    model_id: str = ""
    is_mock: bool = False


class _ProxyBypassContext:
    """Thread-local context manager suppressing daemon proxying (anti-recursion)."""

    __slots__ = ("_prev",)

    def __init__(self) -> None:
        self._prev: bool = False

    def __enter__(self) -> _ProxyBypassContext:
        self._prev = bool(getattr(_local_guard, "bypass", False))
        _local_guard.bypass = True
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        _local_guard.bypass = self._prev


def disable_proxy_for_current_thread() -> _ProxyBypassContext:
    """Return a context manager that forces local encoding on the current thread."""
    return _ProxyBypassContext()


def register_daemon_server() -> int:
    """Register an active in-process daemon server and return its unique token."""
    global _daemon_next_token
    with _daemon_flag_lock:
        tok = _daemon_next_token
        _daemon_next_token += 1
        _daemon_server_tokens.add(tok)
        return tok


def unregister_daemon_server(token: int | None) -> None:
    """Unregister a previously registered in-process daemon server token."""
    if token is None:
        return
    with _daemon_flag_lock:
        _daemon_server_tokens.discard(token)


def mark_daemon_server_process(active: bool = True) -> bool:
    """Mark (or unmark) this process as the embedding daemon server.

    Returns the previous manual flag value so callers (e.g., ``cli.py`` or tests)
    can restore prior state cleanly.
    """
    global _is_daemon_server_process
    with _daemon_flag_lock:
        prev = _is_daemon_server_process
        _is_daemon_server_process = bool(active)
        return prev


def is_daemon_server_process() -> bool:
    """Return True if this process hosts the embedding daemon server."""
    if os.environ.get("MEMORY_EMBEDDING_DAEMON_SERVER", "").strip().lower() in _TRUTHY:
        return True
    with _daemon_flag_lock:
        return _is_daemon_server_process or bool(_daemon_server_tokens)


def is_shared_embedding_daemon_enabled() -> bool:
    """Return True only when opt-in is active, AF_UNIX exists, and not in daemon."""
    if not hasattr(socket, "AF_UNIX"):
        return False
    if getattr(_local_guard, "bypass", False):
        return False
    if is_daemon_server_process():
        return False
    raw = os.environ.get("MEMORY_SHARED_EMBEDDING_DAEMON", "").strip().lower()
    return raw in _TRUTHY


def resolve_socket_path(socket_path: str | Path | None = None) -> Path:
    """Resolve the Kernel Unix-domain socket path."""
    if socket_path is not None and str(socket_path).strip():
        return Path(str(socket_path).strip()).expanduser()
    env_sock = os.environ.get("MEMORY_KERNEL_SOCKET", "").strip()
    if env_sock:
        return Path(env_sock).expanduser()
    return Path.home() / ".config" / "agentic-memory" / "memory" / "run" / "kernel.sock"


def resolve_timeout_s(timeout_s: float | None = None) -> float:
    """Resolve per-request connect timeout in seconds (default 200 ms)."""
    if timeout_s is not None:
        return max(_MIN_TIMEOUT_S, min(_MAX_TIMEOUT_S, float(timeout_s)))
    raw = os.environ.get("MEMORY_SHARED_EMBEDDING_TIMEOUT_MS", "").strip()
    ms = float(DEFAULT_TIMEOUT_MS)
    if raw:
        try:
            ms = float(raw)
        except ValueError:
            ms = float(DEFAULT_TIMEOUT_MS)
    return max(_MIN_TIMEOUT_S, min(_MAX_TIMEOUT_S, ms / 1000.0))


def resolve_read_timeout_s(timeout_s: float | None = None) -> float:
    """Resolve per-request read timeout in seconds (default 2000 ms)."""
    if timeout_s is not None:
        return max(_MIN_TIMEOUT_S, min(_MAX_TIMEOUT_S, float(timeout_s)))
    raw = os.environ.get("MEMORY_SHARED_EMBEDDING_READ_TIMEOUT_MS", "").strip()
    ms = float(DEFAULT_READ_TIMEOUT_MS)
    if raw:
        try:
            ms = float(raw)
        except ValueError:
            ms = float(DEFAULT_READ_TIMEOUT_MS)
    return max(_MIN_TIMEOUT_S, min(_MAX_TIMEOUT_S, ms / 1000.0))


def resolve_cooldown_s() -> float:
    """Resolve circuit-breaker cooldown duration in seconds (default 5.0 s)."""
    raw = os.environ.get("MEMORY_SHARED_EMBEDDING_COOLDOWN_S", "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            return DEFAULT_COOLDOWN_S
    return DEFAULT_COOLDOWN_S


def _validate_socket_path(path: Path) -> bool:
    """Verify ``path`` is a real AF_UNIX socket owned by the current user (no symlinks)."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISSOCK(st.st_mode):
        logger.debug("embedding daemon path %s is not a socket; refusing connect", path)
        return False
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        logger.debug(
            "embedding daemon socket %s owned by uid %d (expected %d); refusing connect",
            path,
            st.st_uid,
            os.getuid(),
        )
        return False
    return True


def _read_token_file(path: Path) -> str:
    try:
        if path.is_file():
            return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return ""


def _read_toml_api_token(path: Path) -> str:
    """Parse ``[api] token`` from ``memory.toml`` using stdlib ``tomllib``."""
    try:
        if not path.is_file():
            return ""
        text = path.read_text(encoding="utf-8")
        data = tomllib.loads(text)
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
        return ""
    api_sec = data.get("api")
    if isinstance(api_sec, dict):
        tok = api_sec.get("token")
        if isinstance(tok, str):
            return tok.strip()
    return ""


def resolve_api_token(explicit_token: str | None = None) -> str:
    """Resolve Bearer token without logging raw secret material.

    Search order:
      1. ``explicit_token`` argument
      2. ``MEMORY_API_TOKEN`` env var
      3. ``<db_dir>/.api_token`` (from ``MEMORY_DB_PATH`` if set)
      4. ``<repo_dir>/memory/.api_token`` and ``~/.config/agentic-memory/memory/.api_token``
      5. ``[api] token`` in ``<repo_dir>/memory.toml`` or ``~/.config/agentic-memory/memory.toml``
    """
    if explicit_token is not None and explicit_token.strip():
        return explicit_token.strip()

    env_tok = os.environ.get("MEMORY_API_TOKEN", "").strip()
    if env_tok:
        return env_tok

    env_db = os.environ.get("MEMORY_DB_PATH", "").strip()
    if env_db:
        tok = _read_token_file(Path(env_db).expanduser().parent / ".api_token")
        if tok:
            return tok

    repo_dir = Path(__file__).resolve().parent.parent
    config_dir = Path.home() / ".config" / "agentic-memory"
    for base in (repo_dir, config_dir):
        tok = _read_token_file(base / "memory" / ".api_token")
        if tok:
            return tok

    for base in (repo_dir, config_dir):
        tok = _read_toml_api_token(base / "memory.toml")
        if tok:
            return tok

    return ""


def _is_circuit_open(sock_key: str) -> bool:
    now = time.monotonic()
    with _cb_lock:
        entry = _cb_state.get(sock_key)
        if entry is None:
            return False
        until, _auth_tripped = entry
        if until <= 0.0:
            return False
        if now >= until:
            _cb_state.pop(sock_key, None)
            return False
        return True


def _trip_circuit(
    sock_key: str,
    cooldown_s: float | None = None,
    *,
    auth_tripped: bool = False,
) -> None:
    cd = resolve_cooldown_s() if cooldown_s is None else max(0.0, float(cooldown_s))
    if cd <= 0.0:
        return
    with _cb_lock:
        _cb_state[sock_key] = (time.monotonic() + cd, bool(auth_tripped))


def _reset_circuit(sock_key: str, *, clear_auth: bool = True) -> None:
    with _cb_lock:
        entry = _cb_state.get(sock_key)
        if entry is None:
            return
        if not clear_auth and entry[1]:
            return
        _cb_state.pop(sock_key, None)


def reset_circuit_breaker(socket_path: str | Path | None = None) -> None:
    """Reset circuit-breaker state (for tests or manual recovery)."""
    with _cb_lock:
        if socket_path is None:
            _cb_state.clear()
        else:
            _cb_state.pop(str(resolve_socket_path(socket_path)), None)


class UnixHTTPConnection(http.client.HTTPConnection):
    """HTTP/1.1 client connection over an ``AF_UNIX`` stream socket."""

    def __init__(
        self,
        socket_path: str | Path,
        timeout: float = 0.2,
        read_timeout: float | None = None,
    ) -> None:
        super().__init__("localhost", timeout=timeout)
        self.socket_path = str(socket_path)
        self.read_timeout = timeout if read_timeout is None else read_timeout

    def connect(self) -> None:
        if not hasattr(socket, "AF_UNIX"):
            raise OSError("AF_UNIX is not supported on this platform")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(self.timeout)
            sock.connect(self.socket_path)
            sock.settimeout(self.read_timeout)
            self.sock = sock
        except BaseException:
            try:
                sock.close()
            except OSError:
                pass
            raise


def _build_auth_headers(token: str, *, content_type: str | None = None) -> dict[str, str]:
    headers: dict[str, str] = {"Accept": "application/json"}
    if content_type:
        headers["Content-Type"] = content_type
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def health_check(
    *,
    socket_path: str | Path | None = None,
    token: str | None = None,
    timeout_s: float | None = None,
) -> bool:
    """Return True if the Kernel daemon responds HTTP 200 on ``GET /health``."""
    if not hasattr(socket, "AF_UNIX"):
        return False
    path = resolve_socket_path(socket_path)
    if not _validate_socket_path(path):
        return False
    tok = resolve_api_token(token)
    connect_timeout = resolve_timeout_s(timeout_s)
    read_timeout = resolve_read_timeout_s(timeout_s)
    conn: UnixHTTPConnection | None = None
    try:
        conn = UnixHTTPConnection(path, timeout=connect_timeout, read_timeout=read_timeout)
        conn.request("GET", HEALTH_ENDPOINT, headers=_build_auth_headers(tok))
        resp = conn.getresponse()
        body = resp.read(_MAX_HEALTH_RESPONSE_BYTES + 1)
        if len(body) > _MAX_HEALTH_RESPONSE_BYTES:
            return False
        ok = resp.status == 200
        if ok:
            # Unauthenticated /health must never clear an auth-tripped circuit.
            _reset_circuit(str(path), clear_auth=False)
        return ok
    except (OSError, http.client.HTTPException):
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass


def _all_little_endian_f32_finite(raw: bytes, count: int) -> bool:
    """Return True iff all *count* little-endian float32 values in *raw* are finite."""
    if len(raw) != count * 4:
        return False
    try:
        for val in struct.unpack(f"<{count}f", raw):
            if not math.isfinite(val):
                return False
    except struct.error:
        return False
    return True


def embed_texts(
    texts: list[str],
    *,
    socket_path: str | Path | None = None,
    token: str | None = None,
    timeout_s: float | None = None,
) -> EmbeddingDaemonResult | None:
    """Request float32 embeddings from the local Unix-socket daemon.

    Returns ``EmbeddingDaemonResult`` on success, or ``None`` on any disabled,
    transport, timeout, auth, or protocol error so callers can fail open cleanly.
    """
    if not texts or len(texts) > MAX_EMBED_TEXTS or not hasattr(socket, "AF_UNIX"):
        return None
    if not all(isinstance(t, str) for t in texts):
        return None
    if sum(len(t) for t in texts) > MAX_EMBED_TOTAL_CHARS:
        return None

    path = resolve_socket_path(socket_path)
    sock_key = str(path)
    if _is_circuit_open(sock_key):
        return None
    if not _validate_socket_path(path):
        _trip_circuit(sock_key)
        return None

    tok = resolve_api_token(token)
    connect_timeout = resolve_timeout_s(timeout_s)
    read_timeout = resolve_read_timeout_s(timeout_s)
    payload = json.dumps({"texts": list(texts)}).encode("utf-8")
    headers = _build_auth_headers(tok, content_type="application/json")
    headers["Content-Length"] = str(len(payload))

    conn: UnixHTTPConnection | None = None
    try:
        conn = UnixHTTPConnection(path, timeout=connect_timeout, read_timeout=read_timeout)
        try:
            conn.request("POST", EMBED_ENDPOINT, body=payload, headers=headers)
        except (BrokenPipeError, ConnectionResetError) as req_exc:
            # RFC 9112 §9.6 race: server may reject with 401/403 and close
            # before client finishes writing body. Attempt to read the status
            # so auth errors still trip auth_tripped=True instead of a generic
            # circuit trip that /health could clear.
            try:
                err_resp = conn.getresponse()
                err_resp.read(_MAX_EMBED_RESPONSE_BYTES + 1)
                if err_resp.status in (401, 403):
                    _trip_circuit(sock_key, auth_tripped=True)
                else:
                    _trip_circuit(sock_key)
                logger.debug(
                    "embedding daemon closed during request with HTTP %d (fail-open fallback)",
                    err_resp.status,
                )
                return None
            except (OSError, http.client.HTTPException, ValueError):
                raise req_exc
        resp = conn.getresponse()
        body = resp.read(_MAX_EMBED_RESPONSE_BYTES + 1)
        if len(body) > _MAX_EMBED_RESPONSE_BYTES:
            _trip_circuit(sock_key)
            logger.debug("embedding daemon response exceeded %d bytes", _MAX_EMBED_RESPONSE_BYTES)
            return None
        if resp.status != 200:
            if resp.status in (401, 403):
                _trip_circuit(sock_key, auth_tripped=True)
            elif resp.status >= 500:
                _trip_circuit(sock_key)
            logger.debug(
                "embedding daemon returned HTTP %d (fail-open fallback)", resp.status
            )
            return None
        parsed = json.loads(body.decode("utf-8"))
        if not isinstance(parsed, dict):
            _trip_circuit(sock_key)
            return None
        dtype = parsed.get("dtype")
        shape = parsed.get("shape")
        data_b64 = parsed.get("data_b64")
        model_rev = str(parsed.get("model_revision") or "")
        model_id = str(parsed.get("model_id") or "")
        raw_is_mock = parsed.get("is_mock", False)
        is_mock = raw_is_mock if isinstance(raw_is_mock, bool) else False
        if dtype != "float32" or not isinstance(data_b64, str):
            _trip_circuit(sock_key)
            return None
        if (
            not isinstance(shape, list)
            or len(shape) != 2
            or not all(isinstance(v, int) and not isinstance(v, bool) for v in shape)
        ):
            _trip_circuit(sock_key)
            return None
        rows, dim = shape[0], shape[1]
        if rows != len(texts) or dim <= 0 or dim > _MAX_EMBED_DIM:
            _trip_circuit(sock_key)
            return None
        expected_raw_len = rows * dim * 4
        expected_b64_len = ((expected_raw_len + 2) // 3) * 4
        if len(data_b64) != expected_b64_len:
            _trip_circuit(sock_key)
            return None
        raw = base64.b64decode(data_b64, validate=True)
        if not _all_little_endian_f32_finite(raw, rows * dim):
            _trip_circuit(sock_key)
            return None
        _reset_circuit(sock_key, clear_auth=True)
        return EmbeddingDaemonResult(
            data=raw,
            rows=rows,
            dim=dim,
            model_revision=model_rev,
            dtype="float32",
            model_id=model_id,
            is_mock=is_mock,
        )
    except (OSError, http.client.HTTPException, json.JSONDecodeError, ValueError, KeyError) as exc:
        _trip_circuit(sock_key)
        logger.debug("embedding daemon call failed (%s); failing open", type(exc).__name__)
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
