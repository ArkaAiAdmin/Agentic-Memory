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

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - non-Unix platforms
    _fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

_INTERNAL_EMBED_MAX_BODY_BYTES = 2 * 1024 * 1024  # 2 MiB cap for internal embed requests
_INTERNAL_EMBED_MAX_TEXTS = 256
_INTERNAL_EMBED_MAX_TOTAL_CHARS = 512_000
_UNIX_BIND_LOCK = threading.Lock()
_SOCKET_ID_MAP_LOCK = threading.Lock()


def is_unix_connection(handler: Any) -> bool:
    """Return True iff *handler*'s underlying socket is an ``AF_UNIX`` stream."""
    af_unix = getattr(socket, "AF_UNIX", None)
    if af_unix is None:
        return False
    conn = getattr(handler, "connection", None)
    if conn is None:
        return False
    return getattr(conn, "family", None) == af_unix


def _unix_socket_max_len() -> int:
    """Return max AF_UNIX sun_path byte length (leaving 1 byte for NUL terminator)."""
    return 103 if sys.platform == "darwin" else 107


def _ensure_private_parent_dir(parent_dir: Path) -> bool:
    """Create and verify an owner-only ``0o700`` non-symlink parent directory."""
    has_getuid = hasattr(os, "getuid")
    try:
        if parent_dir.is_symlink():
            logger.warning(
                "api_server: refusing to use symlinked socket parent dir %s", parent_dir
            )
            return False
        parent_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        st = os.lstat(parent_dir)
    except OSError as exc:
        logger.warning("api_server: failed to create socket parent dir %s: %s", parent_dir, exc)
        return False

    if not stat.S_ISDIR(st.st_mode):
        logger.warning(
            "api_server: socket parent %s is not a real directory; skipping Unix listener",
            parent_dir,
        )
        return False

    if has_getuid and st.st_uid != os.getuid():
        logger.warning(
            "api_server: socket parent %s is owned by uid %d (expected %d); skipping Unix listener",
            parent_dir,
            st.st_uid,
            os.getuid(),
        )
        return False

    if has_getuid and (stat.S_IMODE(st.st_mode) & 0o077) != 0:
        try:
            os.chmod(parent_dir, 0o700)
            st = os.lstat(parent_dir)
        except OSError as exc:
            logger.warning(
                "api_server: failed to secure socket parent dir %s to 0o700: %s",
                parent_dir,
                exc,
            )
            return False
        if (stat.S_IMODE(st.st_mode) & 0o077) != 0:
            logger.warning(
                "api_server: socket parent dir %s permissions %s remain group/world accessible",
                parent_dir,
                oct(stat.S_IMODE(st.st_mode)),
            )
            return False
    return True


def _open_bind_lockfile(sock_path: Path) -> Optional[int]:
    """Open and exclusively flock ``<sock>.lock`` without following symlinks."""
    if _fcntl is None:
        return None
    lock_path = sock_path.parent / f"{sock_path.name}.lock"
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(lock_path), flags, 0o600)
    except OSError as exc:
        logger.warning("api_server: failed to open socket lockfile %s: %s", lock_path, exc)
        return None
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            logger.warning("api_server: socket lockfile %s is not a regular file", lock_path)
            os.close(fd)
            return None
        if hasattr(os, "getuid") and fst.st_uid != os.getuid():
            logger.warning(
                "api_server: socket lockfile %s owned by wrong uid %d", lock_path, fst.st_uid
            )
            os.close(fd)
            return None
        _fcntl.flock(fd, _fcntl.LOCK_EX)
        return fd
    except OSError as exc:
        logger.warning("api_server: failed to lock %s: %s", lock_path, exc)
        try:
            os.close(fd)
        except OSError:
            pass
        return None


def _close_bind_lockfile(fd: Optional[int]) -> None:
    if fd is None:
        return
    try:
        if _fcntl is not None:
            _fcntl.flock(fd, _fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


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
            self._bound_socket_id: Optional[tuple[int, int, int]] = None
            super().__init__(server_address, handler_cls)

        def finish_request(self, request: Any, client_address: Any) -> None:
            self.RequestHandlerClass(request, client_address, self._parent)  # type: ignore[arg-type]

else:
    _UnixAPIHTTPServer = None  # type: ignore[assignment,misc]


def init_unix_listener_state(server: Any, unix_socket_path: str | Path | None) -> None:
    """Initialize AF_UNIX listener attributes on APIServer without reading env."""
    server._unix_server = None
    server._unix_thread = None
    server._bound_unix_socket = None
    server._bound_unix_socket_id = None
    server._daemon_server_token = None
    server._unix_atexit_cb = None
    server.unix_socket_path = resolve_unix_socket_path(unix_socket_path)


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

    if not _ensure_private_parent_dir(sock_path.parent):
        return None, None

    lock_fd = _open_bind_lockfile(sock_path)
    if _fcntl is not None and lock_fd is None:
        return None, None

    try:
        with _UNIX_BIND_LOCK:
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
                                "api_server: failed to unlink stale socket %s: %s",
                                sock_path,
                                u_exc,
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
                unix_srv = _UnixAPIHTTPServer(str(sock_path), handler_cls, parent=parent)
                os.chmod(sock_path, 0o600)
                bound_st = os.lstat(sock_path)
                unix_srv._bound_socket_id = (bound_st.st_dev, bound_st.st_ino, bound_st.st_uid)
            except OSError as exc:
                logger.warning("api_server: failed to bind Unix socket %s: %s", sock_path, exc)
                return None, None
    finally:
        _close_bind_lockfile(lock_fd)

    return unix_srv, sock_path


def cleanup_unix_socket_path(
    bound: Optional[Path],
    expected_id: Optional[tuple[int, int, int]] = None,
) -> None:
    """Unlink a socket path only if it is an owned socket matching ``expected_id``."""
    if bound is None:
        return
    try:
        st = os.lstat(bound)
        if not stat.S_ISSOCK(st.st_mode):
            return
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            logger.debug("api_server: refusing to unlink socket %s owned by uid %d", bound, st.st_uid)
            return
        if expected_id is not None and (st.st_dev, st.st_ino, st.st_uid) != expected_id:
            logger.debug(
                "api_server: socket %s identity changed since bind; refusing to unlink", bound
            )
            return
        bound.unlink(missing_ok=True)
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.debug("api_server: failed to unlink Unix socket %s: %s", bound, exc)


_DEFAULT_SERVE_POLL_INTERVAL = 0.25
_TEST_SERVE_POLL_INTERVAL = 0.02


def resolve_serve_poll_interval() -> float:
    """Return server poll interval: env override, 0.02s in pytest, 0.25s in prod."""
    raw = os.environ.get("MEMORY_API_POLL_INTERVAL")
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
        except ValueError:
            logger.debug("Ignoring invalid MEMORY_API_POLL_INTERVAL=%r", raw)
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return _TEST_SERVE_POLL_INTERVAL
    return _DEFAULT_SERVE_POLL_INTERVAL


def resolve_unix_socket_path(unix_socket_path: str | Path | None) -> Optional[Path]:
    """Resolve explicit AF_UNIX socket path (never implicitly reads env vars)."""
    if unix_socket_path is None:
        return None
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
    server._bound_unix_socket_id = getattr(unix_srv, "_bound_socket_id", None)
    if unix_srv is None:
        return
    from infra.embedding_daemon_client import register_daemon_server

    server._unix_server = unix_srv
    server._daemon_server_token = register_daemon_server()
    server._unix_atexit_cb = server._cleanup_unix_socket
    atexit.register(server._unix_atexit_cb)
    server._unix_thread = threading.Thread(
        target=unix_srv.serve_forever,
        kwargs={"poll_interval": resolve_serve_poll_interval()},
        name="api-unix-socket",
        daemon=True,
    )
    server._unix_thread.start()
    logger.info("API Server Unix socket listening on %s", server._bound_unix_socket)


def shutdown_server_listeners(server: Any, tcp_thread: Optional[threading.Thread]) -> None:
    """Concurrently shut down AF_UNIX and TCP HTTP listeners and close both."""
    unix_srv = server._unix_server
    unix_thread = server._unix_thread
    unix_shutdown_thread: Optional[threading.Thread] = None
    if unix_srv is not None and unix_thread is not None and unix_thread.is_alive():

        def _shutdown_unix() -> None:
            try:
                unix_srv.shutdown()
            except Exception as exc:
                logger.debug("stop: unix server shutdown error: %s", exc)

        unix_shutdown_thread = threading.Thread(
            target=_shutdown_unix, name="api-unix-shutdown", daemon=True
        )
        unix_shutdown_thread.start()

    try:
        if tcp_thread is not None and tcp_thread.is_alive():
            try:
                server.shutdown()
            except Exception as exc:
                logger.debug("stop: tcp server shutdown error: %s", exc)
        try:
            server.server_close()
        except Exception as exc:
            logger.debug("stop: tcp server close error: %s", exc)
    finally:
        if unix_shutdown_thread is not None:
            unix_shutdown_thread.join(timeout=5.0)
        stop_unix_listener(server, skip_shutdown=unix_shutdown_thread is not None)


def stop_unix_listener(server: Any, *, skip_shutdown: bool = False) -> None:
    """Shut down APIServer's AF_UNIX listener, unlink owned socket, unregister token."""
    import atexit

    unix_thread = server._unix_thread
    if server._unix_server is not None:
        if not skip_shutdown and unix_thread is not None and unix_thread.is_alive():
            try:
                server._unix_server.shutdown()
            except Exception as exc:
                logger.debug("stop: unix server shutdown error: %s", exc)
        try:
            server._unix_server.server_close()
        except Exception as exc:
            logger.debug("stop: unix server close error: %s", exc)
        server._unix_server = None
    if unix_thread is not None:
        unix_thread.join(timeout=5.0)
        server._unix_thread = None
    if server._unix_atexit_cb is not None:
        try:
            atexit.unregister(server._unix_atexit_cb)
        except Exception:
            pass
        server._unix_atexit_cb = None
    server._cleanup_unix_socket()
    tok = getattr(server, "_daemon_server_token", None)
    if tok is not None:
        from infra.embedding_daemon_client import unregister_daemon_server

        unregister_daemon_server(tok)
        server._daemon_server_token = None


def handle_internal_embed(handler: Any) -> None:
    """Serve float32 embeddings locally to authenticated AF_UNIX daemon clients."""
    if not is_unix_connection(handler):
        handler._error("Internal embed endpoint requires AF_UNIX connection", 403)
        return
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
            from infra.embedding_search import _is_mock_model, get_embedding_search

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
            if not np.isfinite(arr).all():
                handler._error("Non-finite embedding values", 500)
                return
            rows, dim = int(arr.shape[0]), int(arr.shape[1])
            data_b64 = base64.b64encode(arr.tobytes()).decode("ascii")
            model_rev = es._effective_model_revision()
            model_id = es._effective_model_id()
            is_mock = bool(_is_mock_model(es.model))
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
            "model_id": model_id,
            "is_mock": is_mock,
        },
        allow_gzip=False,
    )
