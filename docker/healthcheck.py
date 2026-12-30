#!/usr/bin/env python3
"""Container healthcheck helper for agentic-memory services."""

from __future__ import annotations

import os
import sqlite3
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


def check_db_readable(db_path: str | None = None, timeout: float = 3.0) -> bool:
    """Return True when the SQLite database opens read-only and responds."""
    target = db_path or os.environ.get("MEMORY_DB_PATH", "/data/memory.db")
    uri = f"{Path(target).resolve().as_uri()}?mode=ro"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=timeout)
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        return True
    except (OSError, sqlite3.Error):
        return False
    finally:
        if conn is not None:
            conn.close()


def is_cron_runner_alive(
    proc_dir: Path = Path("/proc"),
    exclude_pids: set[str] | None = None,
) -> bool:
    """Return True when another live process runs cron_runner.py as an argv token."""
    excluded = (
        {str(os.getpid()), str(os.getppid())}
        if exclude_pids is None
        else set(exclude_pids)
    )
    try:
        entries = list(proc_dir.iterdir())
    except OSError:
        return False
    for entry in entries:
        if not entry.name.isdigit() or entry.name in excluded:
            continue
        try:
            data = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if any(
            token == b"cron_runner.py" or token.endswith(b"/cron_runner.py")
            for token in data.split(b"\x00")
            if token
        ):
            return True
    return False


def check_http_readyz(
    url: str,
    timeout: float = 3.0,
    ca_cert: str | None = None,
) -> bool:
    """Return True only when GET /readyz returns HTTP 200 within *timeout*."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    ctx: ssl.SSLContext | None = None
    if parsed.scheme == "https" and ca_cert:
        ctx = ssl.create_default_context(cafile=ca_cert)
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            return int(getattr(resp, "status", 0)) == 200
    except (urllib.error.HTTPError, urllib.error.URLError, OSError, ssl.SSLError, ValueError):
        return False


def _service_readyz_url(service: str) -> tuple[str, str | None]:
    if service == "api":
        raw_port = os.environ.get("MEMORY_API_LISTEN_PORT", "9876").strip() or "9876"
        try:
            port = int(raw_port)
        except ValueError:
            return "", None
        if not (1 <= port <= 65535):
            return "", None
        return f"http://127.0.0.1:{port}/readyz", None
    if service == "sync":
        raw_port = os.environ.get("MEMORY_SYNC_LISTEN_PORT", "9877").strip() or "9877"
        try:
            port = int(raw_port)
        except ValueError:
            return "", None
        if not (1 <= port <= 65535):
            return "", None
        ca_cert = os.environ.get("MEMORY_SYNC_TLS_CERT", "").strip() or None
        scheme = "https" if ca_cert else "http"
        return f"{scheme}://127.0.0.1:{port}/readyz", ca_cert
    return "", None


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    service = args[0] if args else os.environ.get("SERVICE", "mcp")
    if not check_db_readable():
        return 1
    if service == "cron" and not is_cron_runner_alive():
        return 1
    if service in ("api", "sync"):
        url, ca_cert = _service_readyz_url(service)
        if not check_http_readyz(url, ca_cert=ca_cert):
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
