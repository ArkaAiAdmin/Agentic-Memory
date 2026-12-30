"""MCP tool: memory_system_health — comprehensive green/yellow/red health check.

Consolidates 6 health dimensions into one response with actionable next steps.
Runs alongside (not replacing) the existing memory_health_check tool.
"""

from __future__ import annotations

import json
import logging
import shutil
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from infra.infrastructure import with_audit

logger = logging.getLogger(__name__)


def _open_readonly(db_path: Path, timeout_s: float = 2.0) -> sqlite3.Connection:
    bounded = max(0.1, min(float(timeout_s), 2.0))
    uri = f"file:{quote(str(db_path), safe='/:')}?mode=ro"
    conn = sqlite3.connect(uri, timeout=bounded, uri=True)
    conn.execute(f"PRAGMA busy_timeout = {int(bounded * 1000)}")
    conn.execute("PRAGMA query_only = ON")
    return conn


def _check_database(db_path: Path) -> dict[str, Any]:
    """Check database accessibility and basic integrity (read-only, non-mutating)."""
    if not db_path.exists():
        return {"status": "red", "details": "memory.db not found", "action": "Run: memory_organize(target='full')"}

    conn: sqlite3.Connection | None = None
    try:
        conn = _open_readonly(db_path, timeout_s=2.0)

        try:
            row = conn.execute("SELECT version FROM schema_version WHERE id=1").fetchone()
            schema_ver = row[0] if row else "unknown"
        except Exception:
            schema_ver = "unknown"

        try:
            count = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
        except Exception:
            count = 0

        try:
            mem_count = conn.execute("SELECT COUNT(*) FROM memories WHERE deleted_at IS NULL").fetchone()[0]
            vec_count = conn.execute("SELECT COUNT(*) FROM memory_vec_keys").fetchone()[0]
            drift = abs(mem_count - vec_count)
        except Exception:
            drift = 0

        if drift > 100:
            return {
                "status": "yellow",
                "details": f"schema v{schema_ver}, {count} memories, vec drift={drift}",
                "action": "Run: memory_organize(target='rebuild')",
            }
        return {
            "status": "green",
            "details": f"schema v{schema_ver}, {count} memories",
            "action": None,
        }

    except Exception as exc:
        logger.debug("_check_database failed: %s", type(exc).__name__)
        return {"status": "red", "details": "database probe failed", "action": "Check disk space and permissions"}
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _check_search(db_path: Path) -> dict[str, Any]:
    """Probe search functionality with a fast FTS-only path."""
    if not db_path.exists():
        return {"status": "yellow", "details": "skipped (no DB)", "action": None}

    journal_path = db_path.parent / "journal.db"
    if journal_path.exists():
        try:
            from infra.write_journal import journal_stats

            stats = journal_stats(journal_path)
            pending = stats.get("pending", 0)
            if pending > 0:
                return {
                    "status": "green",
                    "details": f"probe skipped ({pending} journal writes pending)",
                    "action": None,
                }
        except Exception:
            pass

    search_term = "health check probe"
    try:
        conn = _open_readonly(db_path, timeout_s=2.0)
        try:
            row = conn.execute("SELECT category FROM memories WHERE deleted_at IS NULL LIMIT 1").fetchone()
            if row and row[0]:
                search_term = str(row[0])
        finally:
            conn.close()
    except Exception:
        pass

    try:
        from search.orchestrator import search_memories

        t0 = time.time()
        result = search_memories(
            db_path=db_path,
            query=search_term,
            limit=1,
            include_global=False,
            mode="fts",
            light=True,
            hybrid=False,
            rerank=False,
            deep_rerank=False,
            synthesize=False,
            include_facts=False,
        )
        elapsed_ms = int((time.time() - t0) * 1000)
        count = len(result.get("results", []))

        if elapsed_ms > 5000:
            return {
                "status": "yellow",
                "details": f"probe returned {count} results in {elapsed_ms}ms (slow)",
                "action": "Search pipeline may need optimization",
            }
        return {
            "status": "green",
            "details": f"probe returned {count} results in {elapsed_ms}ms",
            "action": None,
        }

    except Exception as exc:
        logger.debug("_check_search failed: %s", type(exc).__name__)
        return {
            "status": "red",
            "details": "search probe failed",
            "action": "Run: memory_organize(target='rebuild') and check embedding model",
        }


def _check_worker(db_path: Path) -> dict[str, Any]:
    """Check background worker health via cron_runs table."""
    conn: sqlite3.Connection | None = None
    try:
        conn = _open_readonly(db_path, timeout_s=2.0)
        row = conn.execute(
            """SELECT started_at, status, duration_ms
               FROM cron_runs
               WHERE job_name = 'background_worker'
               ORDER BY started_at DESC LIMIT 1"""
        ).fetchone()

        if row is None:
            return {
                "status": "yellow",
                "details": "no background_worker runs recorded",
                "action": "Run: bash cron/install_crontab.sh to install scheduler",
            }

        last_run_str, status, duration_ms = row
        try:
            last_run = datetime.fromisoformat(last_run_str)
            if last_run.tzinfo is None:
                last_run = last_run.replace(tzinfo=timezone.utc)
            minutes_ago = int((datetime.now(timezone.utc) - last_run).total_seconds() / 60)
        except Exception:
            minutes_ago = -1

        if status == "failed":
            return {
                "status": "red",
                "details": f"last run FAILED ({minutes_ago}min ago, {duration_ms}ms)",
                "action": "Check memory/worker.log for errors",
            }
        if minutes_ago > 60:
            return {
                "status": "red",
                "details": f"last run {minutes_ago}min ago (>60min)",
                "action": "background_worker cron may not be running — check crontab",
            }
        if minutes_ago > 15:
            return {
                "status": "yellow",
                "details": f"last run {minutes_ago}min ago",
                "action": None,
            }
        return {
            "status": "green",
            "details": f"last run {minutes_ago}min ago, {duration_ms}ms",
            "action": None,
        }

    except Exception:
        return {"status": "yellow", "details": "cron_runs table not available", "action": None}
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _check_crons(db_path: Path) -> dict[str, Any]:
    """Check cron job execution health from cron_runs table."""
    try:
        from cron.cron_runs import query_recent

        recent = query_recent(hours=24, db_path=db_path)
    except Exception:
        return {"status": "yellow", "details": "cron_runs not available", "action": None}

    total = recent.get("total_runs", 0)
    failed = recent.get("failed", 0)

    if total == 0:
        return {
            "status": "yellow",
            "details": "no cron runs in last 24h",
            "action": "Run: bash cron/install_crontab.sh to install scheduler",
        }

    if failed > 3:
        last_fail = recent.get("last_failure", {}) or {}
        return {
            "status": "red",
            "details": f"{failed}/{total} failed in 24h (last: {last_fail.get('job', '?')})",
            "action": f"Run: memory_maintenance(operation='audit_query', tool_name='{last_fail.get('job', '')}')",
        }

    if failed > 0:
        return {
            "status": "yellow",
            "details": f"{failed}/{total} failed in 24h",
            "action": "Check scheduler.log for details",
        }

    return {
        "status": "green",
        "details": f"{total} runs, all successful",
        "action": None,
    }


def _check_auto_save() -> dict[str, Any]:
    """Check auto-save pipeline health aligned with ``background.auto_save.health_check`` keys."""
    try:
        from background.auto_save import health_check

        result = health_check(minutes=30)
        if not isinstance(result, dict):
            return {"status": "yellow", "details": "auto-save probe returned invalid result", "action": None}

        if result.get("db_error"):
            return {
                "status": "red",
                "details": "auto-save database check failed",
                "action": "Check auto-save daemon and database integrity",
            }

        healthy = bool(result.get("healthy", False))
        recent_saves = int(result.get("auto_save_recent", 0) or 0)
        db_writable = bool(result.get("db_writable", False))
        hook_failures = int(result.get("hook_failure_count", 0) or 0)

        if not db_writable:
            return {
                "status": "red",
                "details": "auto-save database is not writable",
                "action": "Check auto-save daemon and database permissions",
            }
        if not healthy:
            return {
                "status": "yellow",
                "details": f"no recent auto-saves in last 30min (hook_failures={hook_failures})",
                "action": "Verify auto-save daemon activity",
            }
        return {
            "status": "green",
            "details": f"healthy, {recent_saves} saves in last 30min",
            "action": None,
        }

    except Exception as exc:
        logger.debug("_check_auto_save failed: %s", type(exc).__name__)
        return {"status": "yellow", "details": "auto-save check failed", "action": None}


def _check_disk() -> dict[str, Any]:
    """Check disk space."""
    try:
        usage = shutil.disk_usage("/")
        pct_used = (usage.used / usage.total) * 100
        free_gb = usage.free / (1024**3)

        if pct_used > 95:
            return {
                "status": "red",
                "details": f"{free_gb:.1f} GB free ({pct_used:.0f}% used)",
                "action": "Free disk space — critical for DB writes",
            }
        if pct_used > 80:
            return {
                "status": "yellow",
                "details": f"{free_gb:.1f} GB free ({pct_used:.0f}% used)",
                "action": None,
            }
        return {
            "status": "green",
            "details": f"{free_gb:.1f} GB free ({pct_used:.0f}% used)",
            "action": None,
        }

    except Exception as exc:
        logger.debug("_check_disk failed: %s", type(exc).__name__)
        return {"status": "yellow", "details": "disk check failed", "action": None}


@with_audit("memory_system_health")
def memory_system_health() -> str:
    """Comprehensive system health: green/yellow/red with actionable next steps."""
    from infra.infrastructure import resolve_active_memory_dir

    db_path = resolve_active_memory_dir() / "memory.db"

    subsystems = {
        "database": _check_database(db_path),
        "search": _check_search(db_path),
        "worker": _check_worker(db_path),
        "crons": _check_crons(db_path),
        "auto_save": _check_auto_save(),
        "disk": _check_disk(),
    }

    statuses = [s["status"] for s in subsystems.values()]
    if "red" in statuses:
        overall = "critical"
    elif "yellow" in statuses:
        overall = "degraded"
    else:
        overall = "healthy"

    action_required = [
        f"[{name}] {sub['action']}"
        for name, sub in subsystems.items()
        if sub.get("action")
    ]

    try:
        from cron.cron_runs import query_recent

        recent = query_recent(hours=24, db_path=db_path)
    except Exception:
        recent = {"total_runs": 0, "successful": 0, "failed": 0, "last_failure": None}

    result = {
        "overall": overall,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "subsystems": subsystems,
        "recent_crons": {
            "total_runs_24h": recent.get("total_runs", 0),
            "successful": recent.get("successful", 0),
            "failed": recent.get("failed", 0),
            "last_failure": recent.get("last_failure"),
        },
        "action_required": action_required,
    }

    return json.dumps(result, indent=2, default=str)
