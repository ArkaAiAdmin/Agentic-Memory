"""API token validation helper for agentic-memory.

Validates that API tokens meet minimum security requirements before
they are accepted by the REST server.
"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Mapping
from pathlib import Path

# Minimum entropy: 32 bytes (256 bits) of randomness.
# Runtime startup auto-generates a 256-bit token into 0600 memory/.api_token
# when MEMORY_API_TOKEN is unset; operators should supply a 32+ byte random
# value for production deployments.
_MIN_TOKEN_BYTES = 32
_MAX_TOKEN_FILE_BYTES = 4096

# Allowed character set: alphanumeric plus common URL-safe symbols.
_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9\-_\.]+$")


def validate_api_token(token: str) -> bool:
    """Return True if the token meets minimum security requirements.

    Checks:
    1. Non-empty
    2. Length >= _MIN_TOKEN_BYTES
    3. Contains only URL-safe characters (no whitespace, control chars)
    """
    if not token:
        return False
    if len(token) < _MIN_TOKEN_BYTES:
        return False
    if not _TOKEN_PATTERN.match(token):
        return False
    return True


def read_token_file(token_file: str | Path) -> str:
    """Read a Bearer token from a regular non-symlink file safely (O_NOFOLLOW).

    Rejects symlinks, non-regular files, empty/whitespace-only content, and
    control characters (CR, LF, NUL).
    """
    raw_path = str(token_file).strip()
    if not raw_path:
        raise ValueError("Token file path is empty")
    if "\x00" in raw_path:
        raise ValueError("Token file path contains NUL byte")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    import errno as _errno

    try:
        fd = os.open(raw_path, flags)
    except OSError as exc:
        if exc.errno == _errno.ELOOP:
            raise ValueError("Refusing to read token from symlink") from exc
        if exc.errno == _errno.ENOENT:
            raise ValueError("Token file does not exist") from exc
        raise ValueError("Failed to open token file") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("Token file must be a regular file")
        raw = os.read(fd, _MAX_TOKEN_FILE_BYTES + 1)
    finally:
        os.close(fd)
    if len(raw) > _MAX_TOKEN_FILE_BYTES:
        raise ValueError("Token file exceeds maximum allowed size")
    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("Token file is not valid UTF-8") from exc
    token = decoded.strip()
    if not token:
        raise ValueError("Token file is empty")
    if any(ch in token for ch in ("\r", "\n", "\x00")):
        raise ValueError("Token contains invalid control characters")
    return token


def resolve_api_token_from_env(env: Mapping[str, str] | None = None) -> str:
    """Resolve API token from MEMORY_API_TOKEN or MEMORY_API_TOKEN_FILE.

    When MEMORY_API_TOKEN is set and non-blank, returns its stripped value.
    Otherwise, if MEMORY_API_TOKEN_FILE is set and non-blank, reads it via
    ``read_token_file()`` (failing closed on symlinks or invalid content).
    """
    source = os.environ if env is None else env
    direct = str(source.get("MEMORY_API_TOKEN", "") or "").strip()
    if direct:
        return direct
    token_file = str(source.get("MEMORY_API_TOKEN_FILE", "") or "").strip()
    if token_file:
        return read_token_file(token_file)
    return ""
