#!/usr/bin/env python3
"""Cron: log retention — keep log files and telemetry tables under control.

Archives and truncates any log > 1MB (keeping at most 2 archive generations)
and runs rolling TTL retention + daily rollups across the 9 unbounded SQLite
telemetry/log tables via ``infra.telemetry_retention``.

Usage:
    venv/bin/python cron/cron_log_retention.py [--dry-run] [--batch-size N]
                                               [--ttl TABLE=DAYS ...]
                                               [--db-path PATH] [--vacuum]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path

try:
    from _flock import acquire_lock_or_exit
except ImportError:
    from cron._flock import acquire_lock_or_exit

_parent = Path(__file__).resolve().parent.parent
if str(_parent) not in sys.path:
    sys.path.insert(0, str(_parent))
from infra.infrastructure import resolve_active_memory_dir
from infra.telemetry_retention import DEFAULT_BATCH_SIZE, DEFAULT_TTLS, run_telemetry_retention

MEMORY_DIR = resolve_active_memory_dir()
ARCHIVE_DIR = MEMORY_DIR / "log-archive"
MAX_LOG_BYTES = 1_000_000
MAX_GENERATIONS = 2


def rotate_log(log_path: Path) -> bool:
    """Archive and truncate a log file if it exceeds MAX_LOG_BYTES."""
    if not log_path.exists() or log_path.stat().st_size < MAX_LOG_BYTES:
        return False

    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    base = log_path.name

    # Shift generations: gen2 -> discard, gen1 -> gen2, current -> gen1
    gen2 = ARCHIVE_DIR / f"{base}.2"
    gen1 = ARCHIVE_DIR / f"{base}.1"
    if gen2.exists():
        gen2.unlink()
    if gen1.exists():
        shutil.move(str(gen1), str(gen2))
        gen2.stat().st_size

    shutil.copy2(str(log_path), str(gen1))
    gen1.stat().st_size

    with open(log_path, "w") as f:
        f.truncate(0)

    return True


def _parse_ttl_args(raw_ttls: list[str] | None) -> dict[str, int]:
    overrides: dict[str, int] = {}
    for spec in raw_ttls or []:
        if "=" not in spec:
            raise ValueError(f"Invalid --ttl {spec!r}: expected TABLE=DAYS")
        table, days_s = spec.split("=", 1)
        table = table.strip()
        if table not in DEFAULT_TTLS:
            raise ValueError(
                f"Unknown table {table!r} in --ttl; valid: {', '.join(sorted(DEFAULT_TTLS))}"
            )
        try:
            days = int(days_s.strip())
        except ValueError as exc:
            raise ValueError(f"Invalid days in --ttl {spec!r}: must be a positive integer") from exc
        if days <= 0:
            raise ValueError(f"Invalid days in --ttl {spec!r}: must be > 0")
        overrides[table] = days
    return overrides


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Rotate oversized log files and run SQLite telemetry TTL retention."
    )
    parser.add_argument("--dry-run", action="store_true", help="Report eligible actions without mutating files or DB.")
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE, help="Rows per DELETE batch.")
    parser.add_argument("--ttl", action="append", default=[], metavar="TABLE=DAYS", help="Override TTL for a telemetry table.")
    parser.add_argument("--db-path", default=None, help="Explicit path to memory.db.")
    parser.add_argument("--no-rollup", action="store_true", help="Skip daily rollup aggregation.")
    parser.add_argument("--vacuum", action="store_true", help="Run full VACUUM after pruning.")
    parser.add_argument("--incremental-vacuum", type=int, default=0, metavar="PAGES", help="Run PRAGMA incremental_vacuum(PAGES) if enabled.")
    args = parser.parse_args(argv)

    try:
        ttl_overrides = _parse_ttl_args(args.ttl)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if not args.dry_run:
        acquire_lock_or_exit("cron_log_retention")

    default_db_path = (
        Path(os.environ["MEMORY_DB_PATH"])
        if os.environ.get("MEMORY_DB_PATH")
        else MEMORY_DIR / "memory.db"
    )
    db_path = Path(args.db_path) if args.db_path else default_db_path
    explicit_other_db = (
        bool(args.db_path) and db_path.resolve() != default_db_path.resolve()
    )

    root_dir = Path(__file__).resolve().parent.parent
    rotated = 0
    pruned_drift = 0

    if not explicit_other_db:
        # Match both *.log and *.jsonl log sinks
        log_patterns = list(MEMORY_DIR.glob("*.log")) + list(MEMORY_DIR.glob("*.jsonl"))

        # Also check system root logs
        for p in list(root_dir.glob("*.log")) + list(root_dir.glob("*.jsonl")):
            if p not in log_patterns:
                log_patterns.append(p)

        for log_path in sorted(log_patterns):
            if args.dry_run:
                if log_path.exists() and log_path.stat().st_size >= MAX_LOG_BYTES:
                    rotated += 1
                    print(f"  [dry-run] Would rotate: {log_path.name}")
                continue
            if rotate_log(log_path):
                rotated += 1
                size_mb = log_path.stat().st_size / 1_000_000
                print(f"  Rotated: {log_path.name} (now {size_mb:.1f} MB)")

        # Prune old .drift_cron_*.json files older than 14 days in cron/
        cron_dir = root_dir / "cron"
        now = time.time()
        if cron_dir.exists():
            for df in cron_dir.glob(".drift_cron_*.json"):
                try:
                    if now - df.stat().st_mtime > 14 * 86400:
                        if not args.dry_run:
                            df.unlink(missing_ok=True)
                        pruned_drift += 1
                except Exception:
                    pass

    retention_report = run_telemetry_retention(
        db_path,
        dry_run=args.dry_run,
        batch_size=args.batch_size,
        ttls=ttl_overrides,
        rollup=not args.no_rollup,
        optimize=True,
        incremental_vacuum_pages=args.incremental_vacuum,
        vacuum=args.vacuum,
    )

    print(
        f"Log retention: {rotated} files rotated, {pruned_drift} old drift snapshots pruned, "
        f"telemetry deleted={retention_report.get('total_deleted', 0)} "
        f"(eligible={retention_report.get('total_eligible', 0)}, dry_run={args.dry_run})"
    )
    if args.dry_run:
        print(json.dumps(retention_report, indent=2))

    table_errors = {
        t: info["error"]
        for t, info in (retention_report.get("tables") or {}).items()
        if isinstance(info, dict) and info.get("error")
    }
    if retention_report.get("error") or table_errors:
        if retention_report.get("error"):
            print(f"Retention error: {retention_report['error']}", file=sys.stderr)
        for t, err in table_errors.items():
            print(f"Retention error ({t}): {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    main()
