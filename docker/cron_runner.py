"""Containerized cron scheduler for agentic-memory.

Runs each entry from `cron/schedule.json` in a loop, sleeping
until the next due time. This replaces the host crontab so the
cron service is portable across containers.

Supports two schedule.json formats:

    # New format (cron expression + full command)
    {"cmd": "venv/bin/python -m cron.consolidate", "schedule": "0 0 * * 0"}

    # Legacy format (kept for backward compatibility)
    {"name": "cron_consolidate.py", "interval_minutes": 60, "args": [], "enabled": true}

This file is part of Phase 4.1 (Docker compose).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

logger = logging.getLogger("agentic_memory.cron_runner")
DEFAULT_SCHEDULE = Path("/app/docker/schedule.json")
BACKOFF_BASE_SECONDS = 30.0
BACKOFF_MAX_SECONDS = 3600.0
PYTHON_ALIASES = {"python", "python3", "venv/bin/python"}


def load_schedule(path: Path) -> list[dict]:
    with path.open() as f:
        items = json.load(f)
    if not isinstance(items, list):
        raise ValueError(f"schedule.json must be a list, got {type(items).__name__}")
    return items


def _entry_key(entry: dict) -> str:
    """Stable dedup key so cron-expression and legacy entries both track last-run."""
    return entry.get("cmd") or entry.get("name") or json.dumps(entry, sort_keys=True)


def compute_backoff_seconds(consecutive_failures: int) -> float:
    """Return bounded exponential backoff delay in seconds."""
    if consecutive_failures <= 0:
        return 0.0
    exponent = min(consecutive_failures - 1, 16)
    return float(min(BACKOFF_BASE_SECONDS * (2 ** exponent), BACKOFF_MAX_SECONDS))


def _resolve_module_exists(module_name: str, repo_root: Path) -> bool:
    rel = Path(*module_name.split("."))
    for base in (Path.cwd(), repo_root):
        if (base / f"{rel}.py").exists() or (base / rel / "__init__.py").exists():
            return True
    return False


def run_once(entry: dict, scripts_dir: Path) -> bool:
    cmd = entry.get("cmd")
    repo_root = scripts_dir.parent
    if cmd:
        # New format: command string executed via sys.executable when invoking Python.
        parts = shlex.split(cmd)
        if not parts:
            logger.error("empty command in schedule entry: %s", entry)
            return False
        exe = parts[0]
        if exe in PYTHON_ALIASES or exe.endswith("/venv/bin/python"):
            if len(parts) >= 3 and parts[1] == "-m":
                module_name = parts[2]
                if not _resolve_module_exists(module_name, repo_root):
                    logger.error("module not found: %s", module_name)
                    return False
                full_cmd = [sys.executable, *parts[1:]]
            elif len(parts) >= 2:
                script = Path(parts[1])
                if not script.is_absolute() and not script.exists():
                    for base in (repo_root, scripts_dir):
                        candidate = base / parts[1]
                        if candidate.exists():
                            script = candidate
                            break
                if not script.exists():
                    logger.error("script not found: %s", script)
                    return False
                full_cmd = [sys.executable, str(script), *parts[2:]]
            else:
                logger.error("incomplete python command: %s", cmd)
                return False
        else:
            script = Path(exe)
            if not script.is_absolute() and not script.exists():
                candidate = scripts_dir / exe
                if candidate.exists():
                    script = candidate
            if not script.exists():
                logger.error("script not found: %s", script)
                return False
            full_cmd = [str(script), *parts[1:]]
    else:
        # Legacy format: name + args resolved under scripts_dir.
        name = entry["name"]
        args = entry.get("args", [])
        script_path = scripts_dir / name
        if not script_path.exists():
            logger.error("script not found: %s", script_path)
            return False
        full_cmd = [sys.executable, str(script_path), *args]

    extra_env = entry.get("env", {})
    started = time.time()
    run_env = os.environ.copy()
    run_env.update({k: str(v) for k, v in extra_env.items()})
    logger.info("running %s", full_cmd)
    try:
        result = subprocess.run(
            full_cmd,
            capture_output=True,
            text=True,
            timeout=entry.get("timeout_seconds", 300),
            env=run_env,
        )
        elapsed = time.time() - started
        label = _entry_key(entry)
        if result.returncode == 0:
            logger.info("ok %s in %.1fs", label, elapsed)
            return True
        logger.error(
            "fail %s rc=%d in %.1fs — stderr=%s",
            label,
            result.returncode,
            elapsed,
            result.stderr[:500],
        )
        return False
    except subprocess.TimeoutExpired:
        logger.error("timeout %s after %ds", _entry_key(entry), entry.get("timeout_seconds", 300))
        return False
    except OSError as exc:
        logger.error("exec error %s: %s", _entry_key(entry), exc)
        return False


def _cron_fields(schedule: str) -> list[str]:
    return schedule.strip().split()


def _matches_field(field: str, val: int, max_val: int) -> bool:
    """Match a single cron field (supports *, */n, lists, ranges, exact)."""
    if field == "*":
        return True
    for part in field.split(","):
        if part.startswith("*/"):
            step = int(part[2:])
            if val % step == 0:
                return True
        elif "-" in part:
            lo, hi = part.split("-")
            if int(lo) <= val <= int(hi):
                return True
        elif val == int(part):
            return True
    return False


def _next_cron_due(schedule: str, now_ts: float, last_run: float) -> float:
    """Return the next timestamp (epoch s) at or after now that satisfies the cron expr.

    Uses a 1-minute granularity scan up to 1 year out (safe upper bound).
    """
    minute, hour, dom, month, dow = _cron_fields(schedule)
    t = int(now_ts)
    # Align to the start of the current minute.
    t -= t % 60
    for _ in range(60 * 24 * 366):  # up to ~1 year
        lt = time.localtime(t)
        if (
            _matches_field(minute, lt.tm_min, 59)
            and _matches_field(hour, lt.tm_hour, 23)
            and _matches_field(dom, lt.tm_mday, 31)
            and _matches_field(month, lt.tm_mon, 12)
            and _matches_field(dow, (lt.tm_wday + 1) % 7, 6)
        ):
            # Don't return a time in the past relative to now.
            if t >= int(now_ts):
                return float(t)
        t += 60
    return float(now_ts)


def next_due(entry: dict, now_ts: float, last_run: float) -> float:
    """Return the next due time (epoch seconds) for an entry.

    `last_run` is the timestamp of the last run; 0 means never.
    Supports both cron-expression ("schedule") and legacy ("interval_minutes").
    """
    schedule = entry.get("schedule")
    if schedule:
        if last_run == 0:
            return now_ts
        # Advance from the minute after last_run so a completed run never
        # re-triggers within the same cron interval.
        return _next_cron_due(schedule, last_run + 60.0, last_run)
    interval_s = entry["interval_minutes"] * 60
    if last_run == 0:
        return now_ts
    return float(last_run + interval_s)


def main() -> int:
    parser = argparse.ArgumentParser(description="Containerized cron runner")
    parser.add_argument(
        "--schedule",
        type=Path,
        default=DEFAULT_SCHEDULE,
        help="Path to schedule.json (default: /app/docker/schedule.json)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run all enabled entries once and exit (for smoke tests)",
    )
    parser.add_argument(
        "--scripts-dir",
        type=Path,
        default=Path("/app/cron"),
        help="Directory containing the cron scripts",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(name)s %(levelname)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    schedule = load_schedule(args.schedule)
    enabled = [e for e in schedule if e.get("enabled", True)]
    logger.info(
        "loaded %d schedule entries (%d enabled)",
        len(schedule),
        len(enabled),
    )

    if args.once:
        failures = 0
        for entry in enabled:
            if not run_once(entry, args.scripts_dir):
                failures += 1
        return 1 if failures else 0

    last_runs: dict[str, float] = {}
    failure_counts: dict[str, int] = {}
    retry_after: dict[str, float] = {}
    logger.info("entering cron loop — pid=%d", os.getpid())
    while True:
        now_ts = time.time()
        for entry in enabled:
            key = _entry_key(entry)
            if now_ts < retry_after.get(key, 0.0):
                continue
            last = last_runs.get(key, 0)
            due = next_due(entry, now_ts, last)
            if due <= now_ts:
                ok = run_once(entry, args.scripts_dir)
                finished = time.time()
                if ok:
                    last_runs[key] = finished
                    failure_counts.pop(key, None)
                    retry_after.pop(key, None)
                else:
                    count = failure_counts.get(key, 0) + 1
                    failure_counts[key] = count
                    delay = compute_backoff_seconds(count)
                    retry_after[key] = finished + delay
                    logger.warning(
                        "backing off %s for %.0fs (consecutive_failures=%d)",
                        key,
                        delay,
                        count,
                    )
        time.sleep(5)


if __name__ == "__main__":
    sys.exit(main())
