"""Static operator dashboard SPA host mixin (Wave 5).

Mounts under ``/ui`` and ``/ui/*`` for ``GET`` and ``HEAD`` without adding any
lines to ``infra/api_server.py`` (inherited by ``ComplianceMixin`` and invoked
from ``ObservabilityMixin._try_dispatch_observability``).

Security invariants (fail-closed):
  - Resolves ``ui_root`` via ``os.path.realpath``.
  - Strips query/fragment and rejects raw or decoded NUL bytes, backslashes,
    ``..`` segments, control characters, percent-encoded ``%2e``/``%2f``/
    ``%5c``/``%00``, and double-encoded sequences with ``400`` JSON.
  - Enforces strict ``realpath`` containment inside ``ui_root + os.sep`` to
    block sibling-prefix escapes.
  - Traverses directories and opens files with ``O_NOFOLLOW`` + ``O_NONBLOCK``
    and validates ``stat.S_ISREG`` via ``os.fstat`` to reject symlinks, FIFOs,
    directories, and device nodes with ``404`` JSON.
  - Falls back to ``index.html`` ONLY for extensionless paths that do not
    exist on disk under ``ui_root``; missing files whose basename contains
    ``.`` always return ``404`` JSON (never ``index.html``).
  - Emits strict CSP, COOP, nosniff, X-Frame-Options, Referrer-Policy, and
    appropriate ``Cache-Control`` headers on every ``/ui`` response.
"""

from __future__ import annotations

import errno
import json
import logging
import mimetypes
import os
import re
import stat
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote

logger = logging.getLogger(__name__)

_UI_PREFIX = "/ui/"
_UI_MAX_FILE_BYTES = 16 * 1024 * 1024
_JSON_CONTENT_TYPE = "application/json; charset=utf-8"

_FORBIDDEN_RAW_ENCODED_RE = re.compile(r"%(?:2e|2f|5c|00)", re.IGNORECASE)

_UI_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' data:; "
    "font-src 'self'; "
    "connect-src 'self' ws: wss:; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "frame-ancestors 'none'; "
    "form-action 'self'"
)

_UI_SECURITY_HEADERS: tuple[tuple[str, str], ...] = (
    ("Content-Security-Policy", _UI_CSP),
    ("Cross-Origin-Opener-Policy", "same-origin"),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
)

_EXT_CONTENT_TYPES: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".map": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".ttf": "font/ttf",
    ".txt": "text/plain; charset=utf-8",
}

_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)


def _guess_content_type(filename: str) -> str:
    ext = os.path.splitext(filename)[1].lower()
    if ext in _EXT_CONTENT_TYPES:
        return _EXT_CONTENT_TYPES[ext]
    guessed, _enc = mimetypes.guess_type(filename)
    if guessed:
        if guessed.startswith("text/"):
            return f"{guessed}; charset=utf-8"
        return guessed
    return "application/octet-stream"


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _is_strictly_contained(target_real: str, root_real: str) -> bool:
    if not target_real or not root_real:
        return False
    prefix = root_real if root_real.endswith(os.sep) else root_real + os.sep
    return target_real != root_real and target_real.startswith(prefix)


class UIMixin:
    """Safe static SPA hosting mixin for ``/ui`` and ``/ui/*``."""

    if TYPE_CHECKING:
        server: Any
        path: str
        wfile: Any
        close_connection: bool
        _finalize_connection_policy: Any
        send_response: Any
        send_header: Any
        end_headers: Any

    def _resolve_ui_root(self) -> Path:
        configured = getattr(getattr(self, "server", None), "ui_dist_dir", None)
        if not configured:
            configured = os.environ.get("MEMORY_UI_DIST_DIR") or ""
        if configured:
            base = Path(str(configured))
        else:
            base = Path(__file__).resolve().parent.parent / "dashboard_ui" / "dist"
        return Path(os.path.realpath(str(base)))

    def _ui_send_response(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        cache_control: str = "no-store",
        head_only: bool = False,
        content_length: int | None = None,
    ) -> None:
        if hasattr(self, "_finalize_connection_policy"):
            self._finalize_connection_policy(status)
        length = len(body) if content_length is None else int(content_length)
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(length))
            self.send_header("Cache-Control", cache_control)
            for hdr_name, hdr_val in _UI_SECURITY_HEADERS:
                self.send_header(hdr_name, hdr_val)
            if getattr(self, "close_connection", False):
                self.send_header("Connection", "close")
            self.end_headers()
            if not head_only and body:
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _ui_send_error(
        self,
        status: int,
        code: str,
        message: str,
        *,
        head_only: bool = False,
    ) -> None:
        payload = json.dumps(
            {"error": {"code": code, "message": message}},
            separators=(",", ":"),
        ).encode("utf-8")
        self._ui_send_response(
            status,
            payload,
            _JSON_CONTENT_TYPE,
            cache_control="no-store",
            head_only=head_only,
        )

    def _ui_validate_relative_path(self, raw_rel: str) -> tuple[bool, list[str]]:
        """Validate raw URL suffix after ``/ui/`` and return safe path segments.

        Returns ``(ok, segments)``. Rejects traversal, encoding tricks,
        backslashes, NUL bytes, control chars, and dot segments fail-closed.
        """
        if not raw_rel:
            return True, []
        if "\x00" in raw_rel or "\\" in raw_rel or _has_control_chars(raw_rel):
            return False, []
        if _FORBIDDEN_RAW_ENCODED_RE.search(raw_rel):
            return False, []

        decoded = unquote(raw_rel)
        if unquote(decoded) != decoded:
            return False, []
        if "\x00" in decoded or "\\" in decoded or _has_control_chars(decoded):
            return False, []
        if decoded.startswith("/"):
            return False, []

        parts = decoded.split("/")
        segments: list[str] = []
        for idx, seg in enumerate(parts):
            if seg == "":
                # Allow a single trailing slash on extensionless paths.
                if idx == len(parts) - 1:
                    continue
                return False, []
            if seg in (".", "..") or "/" in seg or "\\" in seg or "\x00" in seg:
                return False, []
            segments.append(seg)
        return True, segments

    def _ui_open_regular_file(
        self,
        ui_root_str: str,
        segments: list[str],
    ) -> tuple[str, int | None, int | None]:
        """Safely open ``segments`` strictly inside ``ui_root_str``.

        Returns ``(outcome, fd, size_bytes)`` where ``outcome`` is one of:
        ``"ok"``, ``"not_found"``, ``"forbidden_target"``, ``"root_missing"``,
        ``"too_large"``.
        """
        if not segments:
            return ("forbidden_target", None, None)

        joined = os.path.join(ui_root_str, *segments)
        target_real = os.path.realpath(joined)
        if not _is_strictly_contained(target_real, ui_root_str):
            return ("forbidden_target", None, None)

        try:
            root_fd = os.open(ui_root_str, os.O_RDONLY | _O_DIRECTORY)
        except FileNotFoundError:
            return ("root_missing", None, None)
        except NotADirectoryError:
            return ("forbidden_target", None, None)
        except OSError:
            return ("not_found", None, None)

        cur_fd = root_fd
        try:
            for dir_seg in segments[:-1]:
                try:
                    nxt_fd = os.open(
                        dir_seg,
                        os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW,
                        dir_fd=cur_fd,
                    )
                except FileNotFoundError:
                    return ("not_found", None, None)
                except OSError as exc:
                    if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.EACCES, errno.EPERM):
                        return ("forbidden_target", None, None)
                    return ("not_found", None, None)
                os.close(cur_fd)
                cur_fd = nxt_fd

            leaf = segments[-1]
            # Confirm final entry with lstat before open so symlinks/non-regulars
            # fail closed even on platforms lacking O_NOFOLLOW or O_NONBLOCK.
            try:
                lst = os.lstat(leaf, dir_fd=cur_fd)
            except FileNotFoundError:
                return ("not_found", None, None)
            except OSError:
                return ("forbidden_target", None, None)

            if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
                return ("forbidden_target", None, None)

            try:
                file_fd = os.open(
                    leaf,
                    os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK,
                    dir_fd=cur_fd,
                )
            except FileNotFoundError:
                return ("not_found", None, None)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.EACCES, errno.EPERM, errno.EISDIR):
                    return ("forbidden_target", None, None)
                return ("not_found", None, None)

            try:
                fst = os.fstat(file_fd)
                if not stat.S_ISREG(fst.st_mode):
                    os.close(file_fd)
                    return ("forbidden_target", None, None)
                if fst.st_size > _UI_MAX_FILE_BYTES:
                    os.close(file_fd)
                    return ("too_large", None, None)
                return ("ok", file_fd, int(fst.st_size))
            except OSError:
                os.close(file_fd)
                return ("not_found", None, None)
        finally:
            os.close(cur_fd)

    def _ui_serve_fd(
        self,
        fd: int,
        size_bytes: int,
        filename: str,
        *,
        cache_control: str,
        head_only: bool,
    ) -> None:
        try:
            content_type = _guess_content_type(filename)
            if head_only:
                self._ui_send_response(
                    200,
                    b"",
                    content_type,
                    cache_control=cache_control,
                    head_only=True,
                    content_length=size_bytes,
                )
                return

            chunks: list[bytes] = []
            remaining = _UI_MAX_FILE_BYTES + 1
            while remaining > 0:
                chunk = os.read(fd, min(65536, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            body = b"".join(chunks)
            if len(body) > _UI_MAX_FILE_BYTES:
                self._ui_send_error(404, "UI_ASSET_TOO_LARGE", "Asset exceeds size limit", head_only=head_only)
                return
            self._ui_send_response(
                200,
                body,
                content_type,
                cache_control=cache_control,
                head_only=False,
            )
        finally:
            os.close(fd)

    def _ui_serve_index(self, ui_root_str: str, *, head_only: bool) -> None:
        outcome, fd, size_bytes = self._ui_open_regular_file(ui_root_str, ["index.html"])
        if outcome == "ok" and fd is not None and size_bytes is not None:
            self._ui_serve_fd(
                fd,
                size_bytes,
                "index.html",
                cache_control="no-store",
                head_only=head_only,
            )
            return
        if outcome in ("root_missing", "not_found"):
            self._ui_send_error(
                503,
                "UI_NOT_BUILT",
                "Dashboard UI bundle is not built",
                head_only=head_only,
            )
            return
        self._ui_send_error(404, "NOT_FOUND", "Not found", head_only=head_only)

    def _try_dispatch_ui(self, method: str, path: str, query_string: str = "") -> bool:
        """Serve ``GET`` and ``HEAD`` requests under ``/ui`` and ``/ui/*``."""
        upper_method = (method or "").upper()
        if upper_method not in ("GET", "HEAD"):
            return False

        raw_req = str(getattr(self, "path", "") or path or "")
        # Strip query and fragment without normalizing path traversal segments.
        raw_path_only = raw_req.split("?", 1)[0].split("#", 1)[0]

        if raw_path_only != "/ui" and not raw_path_only.startswith(_UI_PREFIX):
            return False

        head_only = upper_method == "HEAD"
        if raw_path_only == "/ui" or raw_path_only == _UI_PREFIX:
            ui_root_str = str(self._resolve_ui_root())
            self._ui_serve_index(ui_root_str, head_only=head_only)
            return True

        raw_rel = raw_path_only[len(_UI_PREFIX) :]
        ok, segments = self._ui_validate_relative_path(raw_rel)
        if not ok:
            self._ui_send_error(400, "INVALID_UI_PATH", "Invalid UI path", head_only=head_only)
            return True

        ui_root_str = str(self._resolve_ui_root())
        if not segments:
            self._ui_serve_index(ui_root_str, head_only=head_only)
            return True

        basename = segments[-1]
        is_asset_path = "." in basename
        if raw_rel.endswith("/") and is_asset_path:
            self._ui_send_error(404, "NOT_FOUND", "Not found", head_only=head_only)
            return True
        is_hashed_asset = len(segments) >= 2 and segments[0] == "assets"

        outcome, fd, size_bytes = self._ui_open_regular_file(ui_root_str, segments)
        if outcome == "ok" and fd is not None and size_bytes is not None:
            if basename.lower().endswith((".html", ".htm")):
                cache_ctrl = "no-store"
            elif is_hashed_asset:
                cache_ctrl = "public, max-age=31536000, immutable"
            else:
                cache_ctrl = "no-cache"
            self._ui_serve_fd(
                fd,
                size_bytes,
                basename,
                cache_control=cache_ctrl,
                head_only=head_only,
            )
            return True

        if outcome == "forbidden_target" or outcome == "too_large":
            self._ui_send_error(404, "NOT_FOUND", "Not found", head_only=head_only)
            return True

        # Missing entry: only extensionless paths fall back to SPA index.html.
        if is_asset_path:
            self._ui_send_error(404, "NOT_FOUND", "Not found", head_only=head_only)
            return True

        self._ui_serve_index(ui_root_str, head_only=head_only)
        return True


__all__ = ["UIMixin"]
