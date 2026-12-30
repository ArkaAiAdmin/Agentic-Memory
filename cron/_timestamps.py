"""Shared UTC timestamp parsing helpers for cron modules (side-effect free)."""

from __future__ import annotations

from datetime import datetime, timezone


def parse_utc_timestamp(raw: str) -> float | None:
    """Parse a SQLite ``datetime('now')`` or UTC ISO-8601 timestamp into epoch seconds."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        dt = datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        pass
    try:
        iso = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (ValueError, TypeError):
        return None
