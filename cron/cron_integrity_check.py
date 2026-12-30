#!/usr/bin/env python3
"""Cron wrapper: integrity check — DB health, FTS consistency, orphan detection."""

import argparse
import os
import sys
from pathlib import Path

_cron_dir = os.path.dirname(os.path.abspath(__file__))
if _cron_dir not in sys.path:
    sys.path.insert(0, _cron_dir)
from _flock import acquire_lock_or_exit

os.environ.setdefault("MEMORY_KNOWLEDGE_GRAPH", "1")
_repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_repo_root)

_parent = os.path.dirname(os.path.abspath(__file__))
if os.path.basename(_parent) == "cron":
    _parent = os.path.dirname(_parent)
sys.path.insert(0, _parent)
from infra.infrastructure import resolve_active_memory_dir
from memory_integrity import check_index_integrity, repair_kg_orphans


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Cron job — DB health, FTS consistency, and KG orphan integrity check."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report findings without creating tasks or repairing orphan records.",
    )
    args = parser.parse_args()

    db_path = Path(os.environ.get("MEMORY_DB_PATH", resolve_active_memory_dir() / "memory.db"))
    if not db_path.exists():
        print(f"ERROR: no memory.db at {db_path}")
        return 1
    acquire_lock_or_exit("cron_integrity_check")
    report = check_index_integrity(db_path, deep=False)
    findings = report.get("findings", [])
    print(f"Integrity: {report['summary']}")
    for f in findings[:10]:
        print(
            f"  [{f['severity']}] {f.get('check', f.get('code', '?'))}: {f['message']}"
        )
    if len(findings) > 10:
        print(f"  ... and {len(findings) - 10} more")
    if not findings:
        print("  No issues found.")
    elif not args.dry_run:
        # Coordination: auto-create tasks for critical/warning findings
        try:
            from coordination.hooks import create_integrity_tasks
            tasks_created = create_integrity_tasks(findings)
            if tasks_created:
                print(f"  Coordination: {tasks_created} task(s) created for actionable findings")
        except Exception:
            pass
    # Self-healing: repair orphan KG edges, entities, and backlinks.
    try:
        repair_result = repair_kg_orphans(db_path, dry_run=args.dry_run)
        if repair_result.get("was_orphaned"):
            prefix = "Would repair (dry-run)" if args.dry_run else "Repaired"
            print(
                f"{prefix}: kg_edges={repair_result['deleted_kg_edges']}, "
                f"kg_entities={repair_result['deleted_kg_entities']}, "
                f"backlinks={repair_result['deleted_backlinks']}"
            )
    except TimeoutError:
        print("Repair skipped: DB write lock held by worker (will retry next run)")
    except Exception as e:
        print(f"Repair skipped: {e}")

    has_critical = any(f.get("severity") == "critical" for f in findings)
    return 1 if has_critical else 0


if __name__ == "__main__":
    sys.exit(main())
