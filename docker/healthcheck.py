#!/usr/bin/env python3
"""Container healthcheck helper for agentic-memory services."""

from __future__ import annotations

import os
import sqlite3
import sys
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


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    service = args[0] if args else os.environ.get("SERVICE", "mcp")
    if not check_db_readable():
        return 1
    if service == "cron" and not is_cron_runner_alive():
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
