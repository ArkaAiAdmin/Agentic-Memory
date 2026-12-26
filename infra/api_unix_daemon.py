"""AF_UNIX listener lifecycle and internal embedding endpoint for APIServer.

Keeps ``infra/api_server.py`` modular and below its 1,500-LOC ceiling while
isolating Unix-socket security checks (0o700 dir, 0o600 socket, safe stale
socket cleanup, no clobbering of regular files/symlinks/live owners) and the
authenticated ``POST /api/v1/internal/embed`` inference handler.
"""

from __future__ import annotations

import base64
import errno
import json
import logging
import os
import socket
import socketserver
import stat
import sys
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

_INTERNAL_EMBED_MAX_BODY_BYTES = 2 * 1024 * 1024  # 2 MiB cap for internal embed requests
_INTERNAL_EMBED_MAX_TEXTS = 256
_INTERNAL_EMBED_MAX_TOTAL_CHARS = 512_000
_UNIX_BIND_LOCK = threading.Lock()


def _unix_socket_max_len() -> int:
    """Return max AF_UNIX sun_path byte length (leaving 1 byte for NUL terminator)."""
    return 103 if sys.platform == "darwin" else 107


if hasattr(socket, "AF_UNIX") and hasattr(socketserver, "UnixStreamServer"):

    class _UnixAPIHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        """Threaded AF_UNIX listener forwarding requests to parent APIServer."""

        daemon_threads = True
        request_queue_size = 64

        def __init__(
            self,
            server_address: str,
            handler_cls: type[BaseHTTPRequestHandler],
            parent: Any,
        ) -> None:
            self._parent = parent
            super().__init__(server_address, handler_cls)

        def finish_request(self, request: Any, client_address: Any) -> None:
            self.RequestHandlerClass(request, client_address, self._parent)  # type: ignore[arg-type]

else:
    _UnixAPIHTTPServer = None  # type: ignore[assignment,misc]


def prepare_and_bind_unix_socket(
    sock_path: Optional[Path],
    handler_cls: type[BaseHTTPRequestHandler],
    parent: Any,
) -> tuple[Any, Optional[Path]]:
    """Safely bind an owner-only AF_UNIX listener.

    Refuses to unlink regular files, symlinks, or sockets with a live owner.
    Returns ``(unix_server, bound_path)`` or ``(None, None)`` if skipped.
    """
    if sock_path is None or _UnixAPIHTTPServer is None or not hasattr(socket, "AF_UNIX"):
        return None, None

    encoded_len = len(os.fsencode(str(sock_path)))
    max_len = _unix_socket_max_len()
    if encoded_len > max_len:
        logger.warning(
            "api_server: Unix socket path length %d exceeds platform limit %d; skipping Unix listener",
            encoded_len,
            max_len,
        )
        return None, None

    parent_dir = sock_path.parent
    parent_existed = parent_dir.exists()
    try:
        parent_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not parent_existed:
            os.chmod(parent_dir, 0o700)
    except OSError as exc:
        logger.warning("api_server: failed to create socket parent dir %s: %s", parent_dir, exc)
        return None, None

    try:
        st = os.lstat(sock_path)
    except FileNotFoundError:
        st = None
    except OSError as exc:
        logger.warning("api_server: failed to inspect socket path %s: %s", sock_path, exc)
        return None, None

    if st is not None:
        if not stat.S_ISSOCK(st.st_mode):
            logger.warning(
                "api_server: refusing to unlink non-socket path %s; skipping Unix listener",
                sock_path,
            )
            return None, None
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            probe.settimeout(0.2)
            probe.connect(str(sock_path))
        except OSError as exc:
            if exc.errno in (errno.ECONNREFUSED, errno.ENOENT):
                try:
                    sock_path.unlink(missing_ok=True)
                except OSError as u_exc:
                    logger.warning(
                        "api_server: failed to unlink stale socket %s: %s", sock_path, u_exc
                    )
                    return None, None
            else:
                logger.warning(
                    "api_server: unable to probe existing socket %s (%s); skipping Unix listener",
                    sock_path,
                    exc,
                )
                return None, None
        else:
            logger.warning(
                "api_server: Unix socket %s already has a live listener; skipping bind",
                sock_path,
            )
            return None, None
        finally:
            try:
                probe.close()
            except OSError:
                pass

    try:
        with _UNIX_BIND_LOCK:
            old_umask = os.umask(0o177)
            try:
                unix_srv = _UnixAPIHTTPServer(str(sock_path), handler_cls, parent=parent)
            finally:
                os.umask(old_umask)
        os.chmod(sock_path, 0o600)
    except OSError as exc:
        logger.warning("api_server: failed to bind Unix socket %s: %s", sock_path, exc)
        return None, None

    return unix_srv, sock_path


def cleanup_unix_socket_path(bound: Optional[Path]) -> None:
    """Unlink a socket path only if it exists and is actually a socket."""
    if bound is None:
        return
    try:
        st = os.lstat(bound)
        if stat.S_ISSOCK(st.st_mode):
            bound.unlink(missing_ok=True)
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.debug("api_server: failed to unlink Unix socket %s: %s", bound, exc)


def resolve_unix_socket_path(unix_socket_path: str | Path | None) -> Optional[Path]:
    """Resolve optional AF_UNIX socket path from arg or MEMORY_KERNEL_SOCKET env."""
    if unix_socket_path is None:
        env_sock = os.environ.get("MEMORY_KERNEL_SOCKET", "").strip()
        return Path(env_sock).expanduser() if env_sock else None
    raw_sock = str(unix_socket_path).strip()
    return Path(raw_sock).expanduser() if raw_sock else None


def start_unix_listener(server: Any, handler_cls: type[BaseHTTPRequestHandler]) -> None:
    """Bind and launch APIServer's optional AF_UNIX listener on a daemon thread."""
    if server.unix_socket_path is None:
        return
    import atexit

    unix_srv, bound_path = prepare_and_bind_unix_socket(
        server.unix_socket_path, handler_cls, server
    )
    server._bound_unix_socket = bound_path
    if unix_srv is None:
        return
    from infra.embedding_daemon_client import mark_daemon_server_process

    server._unix_server = unix_srv
    server._prev_daemon_flag = mark_daemon_server_process(True)
    server._unix_atexit_cb = server._cleanup_unix_socket
    atexit.register(server._unix_atexit_cb)
    server._unix_thread = threading.Thread(
        target=unix_srv.serve_forever,
        name="api-unix-socket",
        daemon=True,
    )
    server._unix_thread.start()
    logger.info("API Server Unix socket listening on %s", server._bound_unix_socket)


def stop_unix_listener(server: Any) -> None:
    """Shut down APIServer's AF_UNIX listener, unlink bound socket, restore flag."""
    import atexit

    if server._unix_server is not None:
        try:
            server._unix_server.shutdown()
        except Exception as exc:
            logger.debug("stop: unix server shutdown error: %s", exc)
        try:
            server._unix_server.server_close()
        except Exception as exc:
            logger.debug("stop: unix server close error: %s", exc)
        server._unix_server = None
    if server._unix_thread is not None:
        server._unix_thread.join(timeout=5.0)
        server._unix_thread = None
    if server._unix_atexit_cb is not None:
        try:
            atexit.unregister(server._unix_atexit_cb)
        except Exception:
            pass
        server._unix_atexit_cb = None
    server._cleanup_unix_socket()
    if server._prev_daemon_flag is not None:
        from infra.embedding_daemon_client import mark_daemon_server_process

        mark_daemon_server_process(server._prev_daemon_flag)
        server._prev_daemon_flag = None


def handle_internal_embed(handler: Any) -> None:
    """Serve float32 embeddings locally to authenticated MCP daemon clients."""
    try:
        raw_body = handler._read_raw_body(max_bytes=_INTERNAL_EMBED_MAX_BODY_BYTES)
    except ValueError as exc:
        handler._error(str(exc), 413 if "exceeds" in str(exc) else 400)
        return
    if not raw_body:
        handler._error("empty request body", 400)
        return
    try:
        body = json.loads(raw_body.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        handler._error(f"invalid JSON: {exc}", 400)
        return
    if not isinstance(body, dict):
        handler._error("Request body must be a JSON object", 400)
        return
    texts = body.get("texts")
    if (
        not isinstance(texts, list)
        or not texts
        or not all(isinstance(t, str) for t in texts)
    ):
        handler._error("'texts' must be a non-empty list of strings", 400)
        return
    if len(texts) > _INTERNAL_EMBED_MAX_TEXTS:
        handler._error(
            f"'texts' exceeds maximum batch size of {_INTERNAL_EMBED_MAX_TEXTS}",
            400,
        )
        return
    if sum(len(t) for t in texts) > _INTERNAL_EMBED_MAX_TOTAL_CHARS:
        handler._error(
            f"'texts' exceeds maximum total length of {_INTERNAL_EMBED_MAX_TOTAL_CHARS} chars",
            413,
        )
        return

    from infra.embedding_daemon_client import disable_proxy_for_current_thread

    try:
        with disable_proxy_for_current_thread():
            from infra.embedding_search import get_embedding_search

            es = get_embedding_search()
            vectors = es.encode(texts)
            if vectors is None:
                handler._error("Embedding model unavailable", 503)
                return
            import numpy as np

            arr = np.asarray(vectors, dtype="<f4")
            if arr.ndim == 1:
                arr = arr.reshape(1, -1)
            if arr.ndim != 2 or arr.shape[0] != len(texts) or arr.shape[1] <= 0:
                handler._error("Unexpected embedding shape", 500)
                return
            rows, dim = int(arr.shape[0]), int(arr.shape[1])
            data_b64 = base64.b64encode(arr.tobytes()).decode("ascii")
            model_rev = es._effective_model_revision()
    except Exception as exc:
        logger.warning("_handle_internal_embed failed: %s", exc)
        handler._error("Embedding inference failed", 500)
        return

    handler._write_json(
        {
            "dtype": "float32",
            "shape": [rows, dim],
            "data_b64": data_b64,
            "dim": dim,
            "model_revision": model_rev,
        },
        allow_gzip=False,
    )
