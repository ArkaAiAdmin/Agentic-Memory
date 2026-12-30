"""CLI entry points for agentic-memory.

Usage:
    python cli.py server        — Start MCP server (default)
    python cli.py search <q>    — Search memories
    python cli.py rebuild       — Rebuild FTS5 index
    python cli.py backfill      — Full backfill (FTS5+chunks+KG+vec)
    python cli.py consolidate   — Dedup + contradiction detect
    python cli.py integrity     — DB health check
    python cli.py tier          — Tier migration
    python cli.py compact       — Full consolidation pipeline
    python cli.py bootstrap     — Initialize project
    python cli.py worker        — Process background tasks
    python cli.py sync          — One-shot peer sync (P2 #2 wire-up)
    python cli.py init          — One-command project bootstrap
    python cli.py doctor        — Comprehensive health check + report
    python cli.py status        — One-line health snapshot
    python cli.py version       — Print installed version, check PyPI
    python cli.py install-mcp   — Register MCP server in harness configs
    python cli.py dashboard     — Launch / stop / check Streamlit dashboard
    python cli.py auth <cmd>    — Manage RBAC principals and roles
"""

from __future__ import annotations

import shutil
import signal
import sys
import os
import subprocess
import logging
from pathlib import Path
from typing import Callable, NoReturn

# Clamp native thread pools (Rayon/OpenMP/BLAS/tokenizers) before any heavy
# imports (model2vec/numpy/tokenizers) to prevent thread oversubscription across
# concurrent MCP servers and CLI invocations. Respect explicit caller overrides.
os.environ.setdefault("RAYON_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")
os.environ.setdefault("VECLIB_MAXIMUM_THREADS", "1")
os.environ.setdefault("NUMEXPR_NUM_THREADS", "1")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

logger = logging.getLogger(__name__)

SCRIPTS: str = os.path.dirname(os.path.abspath(__file__))
PYTHON: str = sys.executable


def _run(script: str, args: list[str] | None = None) -> None:
    script_path: str = os.path.join(SCRIPTS, script)
    if not os.path.exists(script_path):
        script_path = os.path.join(SCRIPTS, "cron", script)
    cmd: list[str] = [PYTHON, script_path] + (args or [])
    subprocess.run(cmd, timeout=300, check=True)


def server_main() -> None:
    """Run the MCP server. Auto-bootstraps the config dir on first run."""
    import argparse
    from pathlib import Path
    from config import GLOBAL_SCRIPTS_DIR

    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--agent-id", default="", help="Set MEMORY_AGENT_ID")
    parsed_args, _ = parser.parse_known_args(sys.argv[2:])
    if parsed_args.agent_id:
        os.environ["MEMORY_AGENT_ID"] = parsed_args.agent_id

    env_db = os.environ.get("MEMORY_DB_PATH", "").strip()
    if env_db:
        db_path = Path(env_db)
        memory_dir = db_path.parent
    else:
        global_dir: Path = GLOBAL_SCRIPTS_DIR
        memory_dir = global_dir / "memory"
        db_path = memory_dir / "memory.db"

        if not db_path.exists():
            memory_dir.mkdir(parents=True, exist_ok=True)
            for sub in [
                "lessons",
                "decisions",
                "preferences",
                "sessions",
                "projects",
                "backups",
            ]:
                (memory_dir / sub).mkdir(exist_ok=True)
            (memory_dir / "MEMORY.md").write_text(
                "---\ncreated: 2026-01-01T00:00:00\nupdated: 2026-01-01T00:00:00\n"
                "observed_at: 2026-01-01T00:00:00\ntags: [index, memory-system]\n---\n\n"
                "# Agentic Memory\n\nSystem populated on first use.\n"
            )
            rb: Path = Path(__file__).resolve().parent / "rebuild_index.py"
            if rb.exists():
                subprocess.run(
                    [sys.executable, str(rb), str(memory_dir), str(db_path)],
                    capture_output=True,
                    timeout=60,
                )

    os.environ.setdefault("MEMORY_DB_PATH", str(db_path))
    import memory_mcp

    # Accessing memory_mcp.mcp ensures logging, [rate_limits], full FP-001 tool
    # module registration, and ADMIN_TOOLS/DEPRECATED stripping always run.
    _mcp_app = memory_mcp.mcp

    # Initialize agent context now that MEMORY_AGENT_ID is resolved.
    agent_id = os.environ.get("MEMORY_AGENT_ID", "")
    effective_db = os.environ.get("MEMORY_DB_PATH") or str(db_path)
    try:
        from agent_context import init_agent

        if agent_id:
            init_agent(agent_id, db_path=effective_db)
            logger.info("cli server: initialized agent context for %s", agent_id)
    except Exception as exc:
        logger.warning("cli server: failed to initialize agent context: %s", exc)

    # Surface actionable guidance on stderr if closed auth denies memory:read.
    memory_mcp._check_closed_auth_startup_diagnostic(
        db_path=effective_db,
        agent_id=agent_id,
    )

    # Multi-client stdio MCP is safe by default (WAL + write_journal CQRS).
    # Singleton lock is opt-in via MEMORY_MCP_SINGLETON=1 so sibling IDE
    # MCP servers are never blocked or killed.
    if not memory_mcp._maybe_acquire_mcp_singleton():
        sys.exit(1)

    # Start the optional CRDT sync server as a daemon thread.
    # Also started from memory_mcp.py:__main__ for direct python memory_mcp.py execution.
    try:
        from infra.sync_server import start_server_from_config
        from infra.infrastructure import resolve_active_memory_dir

        start_server_from_config(resolve_active_memory_dir() / "memory.db")
    except Exception:
        logger.info("sync server not started")

    memory_mcp._install_post_initialize_wal_checkpoint(_mcp_app, effective_db)
    signal.signal(signal.SIGPIPE, signal.SIG_IGN)
    try:
        _mcp_app.run()
    except (BrokenPipeError, OSError, EOFError):
        pass  # parent closed stdio — expected during restart


def search_main() -> NoReturn:
    query: str = " ".join(sys.argv[2:]) if len(sys.argv) > 2 else ""
    if not query:
        print("Usage: cli.py search <query>")
        sys.exit(1)
    _run("search_memory.py", [query])
    sys.exit(0)


def rebuild_main() -> None:
    from infra.infrastructure import resolve_active_memory_dir

    d = resolve_active_memory_dir()
    _run("rebuild_index.py", [str(d), str(d / "memory.db")])


def backfill_main() -> None:
    _run("backfill_all.py", ["--full"])


def consolidate_main() -> None:
    _run("cron_consolidate.py")


def integrity_main() -> None:
    _run("memory_integrity.py")


def tier_main() -> None:
    _run("cron_tier_migration.py", ["--once"])


def compact_main() -> None:
    _run("cron_compact.py")


def bootstrap_main() -> None:
    if sys.platform != "win32":
        _run("setup_memory.sh")
    else:
        print("Run setup_memory.sh manually")


def worker_main() -> None:
    """Process pending background tasks. Honors --drain / --once / --type / --max-tasks flags.

    Forwarded flag semantics:
        --drain      process all pending tasks (or until --max-tasks hit), then exit
        --once       process one task and exit (cron-friendly)
        --type=X     only process tasks of type X
        --max-tasks=N safety cap on --drain mode

    Without any flag, defaults to --drain. This is the common operator
    use case (flush a backlog after downtime or first install).

    Examples:
        agentic-memory-worker                       # drain the queue
        agentic-memory-worker --once                # one task
        agentic-memory-worker --drain --type=entity_resolution
        agentic-memory-worker --once --max-tasks=10
    """
    args: list[str] = sys.argv[2:]
    if "--drain" in args:
        passthrough: list[str] = [a for a in args if a != "--drain"]
        _run("background_worker.py", ["--drain"] + passthrough)
    elif "--once" in args:
        passthrough = [a for a in args if a != "--once"]
        _run("background_worker.py", ["--once"] + passthrough)
    else:
        _run("background_worker.py", ["--drain"] + args)


def sync_main() -> int:
    """One-shot peer sync (P2 #2 wire-up).

    Usage:
        python cli.py sync --peer <url> [--db <path>] [--name <n>]
                           [--peer-agent <id>] [--limit N]

    The peer URL can also be provided via MEMORY_SYNC_PEER env var.
    """
    import argparse
    import json

    parser = argparse.ArgumentParser(description="One-shot peer sync (P2 #2)")
    parser.add_argument("--peer", help="Peer sync server URL (or MEMORY_SYNC_PEER)")
    parser.add_argument("--db", help="Local memory.db path (or MEMORY_DB_PATH)")
    parser.add_argument("--name", help="Peer name (for sync_log)")
    parser.add_argument(
        "--peer-agent", help="Peer agent id (or MEMORY_SYNC_PEER_AGENT_ID)"
    )
    parser.add_argument("--limit", type=int, default=200)
    parsed = parser.parse_args(sys.argv[2:])

    package_root: str = os.path.dirname(os.path.abspath(__file__))
    if package_root not in sys.path:
        sys.path.insert(0, package_root)

    from infra.sync_client import sync_once

    result: dict = sync_once(
        peer_url=parsed.peer,
        db_path=parsed.db,
        peer_name=parsed.name,
        peer_agent_id=parsed.peer_agent,
        limit=parsed.limit,
    )

    if "error" in result and not result.get("push"):
        print(f"ERROR: {result['error']}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, default=str))
    return 0 if result.get("success") else 2


# ═══════════════════════════════════════════════════════════════════════════
# NEW COMMANDS — P1 product-polish sprint
# ═══════════════════════════════════════════════════════════════════════════


def init_main() -> None:
    """One-command project bootstrap. Replaces manual setup_memory.sh invocation.

    Idempotent: safe to re-run. Skips steps whose outputs already exist.
    """
    import argparse
    import shutil

    parser = argparse.ArgumentParser(
        description="Bootstrap agentic-memory for the current project"
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-run all steps even if outputs already exist",
    )
    parser.add_argument(
        "--no-install",
        action="store_true",
        help="Skip the pip install check (assumes CLI is already on PATH)",
    )
    parsed = parser.parse_args(sys.argv[2:])

    scripts_dir: str = os.path.dirname(os.path.abspath(__file__))

    # 1. Ensure the agentic-memory CLI is on PATH
    if not parsed.no_install and not shutil.which("agentic-memory-server"):
        print("agentic-memory CLI not found. Installing in editable mode...")
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "-e", scripts_dir],
            check=False,
            timeout=300,
        )
        if not shutil.which("agentic-memory-server"):
            print(
                "WARNING: install finished but CLI still not on PATH. "
                "You may need to restart your shell or run: "
                f"  {sys.executable} -m pip install -e {scripts_dir}"
            )

    # 2. Run the bash setup script (idempotent)
    setup_script = os.path.join(scripts_dir, "setup_memory.sh")
    if not os.path.exists(setup_script):
        print(f"ERROR: setup_memory.sh not found at {setup_script}")
        sys.exit(1)

    env = os.environ.copy()
    env["AGENTIC_MEMORY_DIR"] = str(Path.home() / ".config" / "agentic-memory")
    result = subprocess.run(
        ["bash", setup_script],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode != 0:
        print(f"setup_memory.sh failed (exit {result.returncode}):")
        print(result.stderr or result.stdout)
        sys.exit(result.returncode)

    print(result.stdout)

    # 3. Quick post-init verification
    print("─" * 50)
    print("Post-init verification:")
    db_candidates = [
        Path.home() / ".config" / "agentic-memory" / "memory" / "memory.db",
        Path(".venv")
        / "lib"
        / f"python{sys.version_info.major}.{sys.version_info.minor}"
        / "site-packages"
        / "agentic_memory"
        / "memory"
        / "memory.db",
    ]
    db_found = next((p for p in db_candidates if p.exists()), None)
    if db_found:
        print(f"  DB found: {db_found}")
    else:
        print("  DB: not yet created (will be created on first server run)")

    # Check key directories
    am_dir = Path.home() / ".config" / "agentic-memory"
    for sub in ["memory", "memory/sessions", "memory/lessons", "memory/decisions"]:
        p = am_dir / sub
        status = "OK" if p.exists() else "MISSING"
        print(f"  {sub}/: {status}")

    print()
    print("Next steps:")
    print("  1. Run  : agentic-memory server")
    print("  2. Open : agentic-memory dashboard")
    print("  3. Check: agentic-memory doctor")


def doctor_main() -> None:
    """Comprehensive health check. Exits 0 if all checks pass, 1 on warnings, 2 on failures.

    Writes a JSON report to memory/doctor_report.json for the dashboard to consume.
    """
    import argparse
    import json
    from datetime import datetime, timezone

    parser = argparse.ArgumentParser(description="Run all agentic-memory health checks")
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output results as JSON only (no human-readable summary)",
    )
    parser.add_argument(
        "--fix",
        action="store_true",
        help="Auto-apply safe repairs (recover orphan .md files, repair FTS drift)",
    )
    parser.add_argument(
        "--db",
        default=None,
        help="Path to memory.db (default: from MEMORY_DB_PATH or active dir)",
    )
    parsed = parser.parse_args(sys.argv[2:])

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

    from infra.infrastructure import resolve_active_memory_dir

    mem_dir = resolve_active_memory_dir()
    db_path = Path(parsed.db) if parsed.db else mem_dir / "memory.db"

    checks: list[dict] = []
    worst: str = "ok"

    def add_check(name: str, severity: str, detail: str, fixable: bool = False) -> None:
        nonlocal worst
        rank = {"ok": 0, "info": 0, "warning": 1, "failure": 2}
        if rank.get(severity, 0) > rank.get(worst, 0):
            worst = severity
        checks.append(
            {
                "check": name,
                "severity": severity,
                "detail": detail,
                "fixable": fixable,
                "ts": datetime.now(timezone.utc).isoformat(),
            }
        )

    # ── Check 1: DB file exists ────────────────────────────────────────────
    if not db_path.exists():
        add_check("db_exists", "failure", f"DB not found at {db_path}")
    else:
        add_check("db_exists", "ok", f"DB at {db_path}")

        # ── Check 2: Schema version ────────────────────────────────────────
        try:
            import sqlite3

            with sqlite3.connect(str(db_path), timeout=5) as conn:
                row = conn.execute(
                    "SELECT version FROM schema_version WHERE id=1"
                ).fetchone()
                db_version = row[0] if row else None
                from infra.migration_runner import SCHEMA_VERSION

                if db_version is None:
                    add_check(
                        "schema_version",
                        "warning",
                        f"schema_version table missing (fresh DB expected: v{SCHEMA_VERSION})",
                    )
                elif db_version == SCHEMA_VERSION:
                    add_check(
                        "schema_version",
                        "ok",
                        f"v{db_version} (current: v{SCHEMA_VERSION})",
                    )
                else:
                    add_check(
                        "schema_version",
                        "failure",
                        f"DB at v{db_version}, code expects v{SCHEMA_VERSION} — run migrations",
                    )
        except Exception as exc:
            logger.warning("Unhandled exception in doctor_main: %s", exc)
            add_check("schema_version", "failure", str(exc))

        # ── Check 3: Integrity (via existing module) ───────────────────────
        try:
            from memory_integrity import check_index_integrity

            report = check_index_integrity(db_path, deep=False)
            criticals = [
                f for f in report.get("findings", []) if f.get("severity") == "critical"
            ]
            warnings = [
                f for f in report.get("findings", []) if f.get("severity") == "warning"
            ]
            if criticals:
                add_check(
                    "db_integrity",
                    "failure",
                    f"{len(criticals)} critical, {len(warnings)} warnings",
                    fixable=True,
                )
            elif warnings:
                add_check("db_integrity", "warning", f"{len(warnings)} warnings")
            else:
                add_check("db_integrity", "ok", "No issues found")
        except Exception as exc:
            logger.warning("Unhandled exception in doctor_main: %s", exc)
            add_check("db_integrity", "failure", str(exc))

        # ── Check 4: FTS5 drift ────────────────────────────────────────────
        try:
            from memory_integrity import check_index_integrity

            report = check_index_integrity(db_path, deep=False)
            fts_findings = [
                f
                for f in report.get("findings", [])
                if "fts" in f.get("check", "").lower() and f.get("severity") != "ok"
            ]
            if fts_findings:
                add_check(
                    "fts5_drift",
                    "warning",
                    fts_findings[0].get("message")
                    or fts_findings[0].get("detail", "FTS drift detected"),
                    fixable=True,
                )
            else:
                add_check("fts5_drift", "ok", "FTS5 in sync")
        except Exception as exc:
            logger.warning("Unhandled exception in doctor_main: %s", exc)
            add_check("fts5_drift", "warning", str(exc))

        # ── Check 5: KG orphans ────────────────────────────────────────────
        try:
            import sqlite3

            with sqlite3.connect(str(db_path), timeout=5) as conn:
                from memory_integrity import find_kg_orphans

                kg = find_kg_orphans(conn)
                orphan_ents = len(kg.get("kg_entities", []))
                orphan_edges = len(kg.get("kg_edges", []))
                if orphan_ents or orphan_edges:
                    add_check(
                        "kg_orphans",
                        "warning",
                        f"{orphan_ents} orphan entities, {orphan_edges} orphan edges",
                        fixable=True,
                    )
                else:
                    add_check("kg_orphans", "ok", "No KG orphans")
        except Exception as exc:
            logger.warning("Unhandled exception in doctor_main: %s", exc)
            add_check("kg_orphans", "warning", str(exc))

    # ── Check 6: Hook errors / circuit breaker ─────────────────────────────
    hook_errors = mem_dir / "hook-errors.jsonl"
    if not hook_errors.exists():
        add_check("hook_errors", "ok", "No hook errors logged yet")
    else:
        try:
            import json

            lines = hook_errors.read_text(errors="replace").splitlines()
            recent = [json.loads(line) for line in lines[-50:] if line.strip()]
            open_circuits: dict[str, int] = {}
            for entry in recent:
                label = entry.get("label", "?")
                count = entry.get("failureCount", entry.get("failure_count", 0))
                if count >= 10:
                    open_circuits[label] = count
            if open_circuits:
                add_check(
                    "hook_errors",
                    "warning",
                    f"Circuit OPEN for: {', '.join(f'{k} ({v}fail)' for k, v in open_circuits.items())}",
                )
            else:
                add_check(
                    "hook_errors",
                    "ok",
                    f"OK ({len(lines)} total entries, no open circuits)",
                )
        except Exception as exc:
            logger.warning("Unhandled exception in doctor_main: %s", exc)
            add_check("hook_errors", "warning", str(exc))

    # ── Check 7: Context monitor state ────────────────────────────────────
    state_file = mem_dir / "sessions" / ".context_monitor_state.json"
    if not state_file.exists():
        add_check("context_monitor", "info", "No state file yet (no session started)")
    else:
        try:
            import json

            state = json.loads(state_file.read_text())
            tool_count = state.get("total_tool_calls", state.get("tool_call_count", 0))
            last_compact = state.get("last_compaction_time", 0)
            add_check(
                "context_monitor",
                "ok",
                f"tool_calls={tool_count}, last_compaction={datetime.fromtimestamp(last_compact).isoformat() if last_compact else 'never'}",
            )
        except Exception as exc:
            logger.warning("Unhandled exception in doctor_main: %s", exc)
            add_check("context_monitor", "warning", str(exc))

    # ── Check 8: Allowlist config ─────────────────────────────────────────
    try:
        from background.auto_save import _resolve_allowlist

        al = _resolve_allowlist()
        if al is None:
            add_check("allowlist", "ok", "Unrestricted (allowlist='*')")
        else:
            add_check("allowlist", "ok", f"{len(al)} tools in allowlist")
    except Exception as exc:
        logger.warning("Unhandled exception in doctor_main: %s", exc)
        add_check("allowlist", "warning", str(exc))

    # ── Check 9: Memory dir writable ──────────────────────────────────────
    try:
        test_file = mem_dir / ".perm_test"
        test_file.write_text("ok")
        test_file.unlink()
        add_check("dir_writable", "ok", f"{mem_dir} is writable")
    except Exception as exc:
        logger.warning("Unhandled exception in doctor_main: %s", exc)
        add_check("dir_writable", "failure", str(exc))

    # ── Check 10: Plugin wiring ───────────────────────────────────────────
    try:
        opencode_jsonc = Path.home() / ".config" / "opencode" / "opencode.jsonc"
        if opencode_jsonc.exists():
            text = opencode_jsonc.read_text()
            plugin_path = str(Path.home() / ".config" / "agentic-memory" / "plugin")
            if plugin_path in text:
                add_check(
                    "plugin_wiring",
                    "ok",
                    "agentic-memory/plugin registered in opencode.jsonc",
                )
            else:
                add_check(
                    "plugin_wiring",
                    "warning",
                    f"Plugin path {plugin_path} not found in opencode.jsonc",
                )
        else:
            add_check(
                "plugin_wiring",
                "info",
                "opencode.jsonc not found (not using OpenCode?)",
            )
    except Exception as exc:
        logger.warning("Unhandled exception in doctor_main: %s", exc)
        add_check("plugin_wiring", "warning", str(exc))

    # ── Output ────────────────────────────────────────────────────────────
    report = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "db_path": str(db_path),
        "mem_dir": str(mem_dir),
        "worst": worst,
        "checks": checks,
    }
    report_path = mem_dir / "doctor_report.json"
    try:
        report_path.write_text(json.dumps(report, indent=2))
        report["report_path"] = str(report_path)
    except Exception as e:
        logger.warning("Unhandled exception in doctor_main: %s", e)

    if parsed.json:
        print(json.dumps(report, indent=2))
    else:
        _print_doctor_report(report)

    if parsed.fix and worst != "ok":
        print()
        print("─" * 50)
        print("Auto-repair (--fix):")
        fix_applied = False

        fixable_checks = [c for c in checks if c.get("fixable")]
        if not fixable_checks:
            print("  No auto-fixable issues found.")
        for c in fixable_checks:
            label = c["check"]
            print(f"  Repairing: {label} ...", end=" ", flush=True)
            try:
                if label == "kg_orphans":
                    from memory_integrity import repair_kg_orphans

                    repair_kg_orphans(Path(db_path))
                    print("done")
                    fix_applied = True
                elif label == "fts5_drift":
                    from infra.infrastructure import resolve_active_memory_dir

                    mem_dir = resolve_active_memory_dir()
                    _run("rebuild_index.py", [str(mem_dir), str(mem_dir / "memory.db")])
                    print("done (FTS5 rebuilt)")
                    fix_applied = True
                elif label == "db_integrity":
                    from infra.infrastructure import resolve_active_memory_dir

                    mem_dir = resolve_active_memory_dir()
                    _run(
                        "memory_integrity.py",
                        [str(mem_dir / "memory.db"), "--recover-orphan-files"],
                    )
                    print("done")
                    fix_applied = True
                else:
                    print("skipped (no handler)")
            except Exception as exc:
                logger.warning("Unhandled exception in doctor_main: %s", exc)
                print(f"FAILED: {exc}")

        if fix_applied:
            print("Repairs applied. Re-run 'agentic-memory doctor' to verify.")

    sys.exit({"ok": 0, "info": 0, "warning": 1, "failure": 2}.get(worst, 0))


def _print_doctor_report(report: dict) -> None:
    """Pretty-print doctor report for TTY consumption."""
    SEV_ICON = {"ok": "✅", "warning": "⚠️", "failure": "❌"}
    print(f"Agentic Memory Doctor — {report['ts']}")
    print(f"DB: {report['db_path']}")
    print()
    for c in report["checks"]:
        icon = SEV_ICON.get(c["severity"], "?")
        print(f"  {icon} [{c['severity'].upper():8s}] {c['check']}: {c['detail']}")
    print()
    if report["worst"] == "ok":
        print("All checks passed.")
    elif report["worst"] == "warning":
        print(
            "Warnings found — review above. Run with --fix to auto-repair safe items."
        )
    else:
        print(
            "FAILURES found — action required. Run with --fix for auto-repair where possible."
        )
    rp = report.get("report_path")
    if rp:
        print(f"\nReport: {rp}")


def status_main() -> None:
    """One-line health snapshot for tmux status bars and quick TTY checks."""
    import json

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

    from infra.infrastructure import resolve_active_memory_dir
    from infra.migration_runner import SCHEMA_VERSION

    mem_dir = resolve_active_memory_dir()
    db_path = mem_dir / "memory.db"

    ok_color = "\033[32m"
    warn_color = "\033[33m"
    fail_color = "\033[31m"
    reset = "\033[0m"
    use_color = sys.stdout.isatty()

    def _c(text: str, color: str) -> str:
        return f"{color}{text}{reset}" if use_color else text

    parts: list[str] = []

    # DB
    if db_path.exists():
        size_mb = db_path.stat().st_size / 1024 / 1024
        parts.append(f"db={size_mb:.1f}MB")
        try:
            import sqlite3

            with sqlite3.connect(str(db_path), timeout=3) as conn:
                n = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
                parts.append(f"memories={n}")
                row = conn.execute(
                    "SELECT version FROM schema_version WHERE id=1"
                ).fetchone()
                db_ver = row[0] if row else "?"
                if db_ver != SCHEMA_VERSION:
                    parts.append(
                        _c(f"SCHEMA=v{db_ver}!need=v{SCHEMA_VERSION}", fail_color)
                    )
                else:
                    parts.append(_c(f"schema=v{db_ver}", ok_color))
        except Exception as exc:
            logger.warning("Unhandled exception in status_main: %s", exc)
            parts.append(_c(f"db_err={exc}", fail_color))
    else:
        parts.append(_c("db=missing", fail_color))

    # Circuit breaker
    hook_errors = mem_dir / "hook-errors.jsonl"
    if hook_errors.exists():
        try:
            lines = hook_errors.read_text(errors="replace").splitlines()
            import json as _json

            recent = [_json.loads(line) for line in lines[-20:] if line.strip()]
            open_circuits = {
                e["label"]
                for e in recent
                if (e.get("failureCount") or e.get("failure_count") or 0) >= 10
            }
            if open_circuits:
                parts.append(
                    _c(f"circuits=OPEN:{','.join(sorted(open_circuits))}", fail_color)
                )
            else:
                parts.append(_c("circuits=ok", ok_color))
        except Exception as e:
            logger.warning("Unhandled exception in status_main: %s", e)
            parts.append(_c("circuits=?", warn_color))
    else:
        parts.append(_c("circuits=ok", ok_color))

    # Auto-save state
    state_file = mem_dir / "sessions" / ".context_monitor_state.json"
    if state_file.exists():
        try:
            state = json.loads(state_file.read_text())
            tc = state.get("tool_calls", state.get("total_tool_calls", 0))
            parts.append(f"tool_calls={tc}")
        except Exception as e:
            logger.warning("Unhandled exception in status_main: %s", e)

    # Allowlist
    try:
        from background.auto_save import _resolve_allowlist

        al = _resolve_allowlist()
        parts.append(f"allowlist={'*' if al is None else len(al)}")
    except Exception as e:
        logger.warning("Unhandled exception in status_main: %s", e)
        parts.append("allowlist=?")

    print(" | ".join(parts))


def version_main() -> None:
    """Print the installed version and check PyPI for updates."""
    try:
        from importlib.metadata import version as _pkg_version

        installed = _pkg_version("agentic-memory")
    except Exception as e:
        logger.warning("Unhandled exception in version_main: %s", e)
        installed = "dev (unknown)"

    try:
        import urllib.request

        with urllib.request.urlopen(
            "https://pypi.org/pypi/agentic-memory/json", timeout=5
        ) as resp:
            data = __import__("json").loads(resp.read())
        latest = data["info"]["version"]

        if installed == latest:
            print(f"agentic-memory {installed} (latest)")
        else:
            try:
                from packaging.version import Version

                if Version(installed) < Version(latest):
                    print(
                        f"agentic-memory {installed} (update available: {latest})"
                    )
                else:
                    print(f"agentic-memory {installed} (newer than PyPI {latest})")
            except Exception as e:
                logger.warning("Unhandled exception in version_main: %s", e)
                print(f"agentic-memory {installed} (PyPI: {latest})")
    except Exception as e:
        logger.warning("Unhandled exception in version_main: %s", e)
        print(f"agentic-memory {installed}")


def install_mcp_main() -> None:
    """Register agentic-memory as an MCP server in harness config files.

    Updates:
      OpenCode   ~/.opencode/mcp-configs/mcp-servers.json
      Claude Desktop  ~/Library/Application Support/Claude/claude_desktop_config.json
      Claude Code     ~/.claude.json  or  ~/.claude/settings.json

    The entry uses ``agentic-memory-server`` when available, otherwise
    falls back to ``python -m memory_mcp``, and enables the shared
    Unix-socket embedding daemon fast-path (``MEMORY_SHARED_EMBEDDING_DAEMON=1``)
    with instant fail-open fallback when the daemon is unavailable.
    Pass ``--no-daemon`` (or set ``MEMORY_NO_DAEMON_INSTALL=1``) to skip
    LaunchAgent setup.
    """
    import json

    from infra.embedding_daemon_installer import (
        build_mcp_daemon_env,
        ensure_embedding_daemon,
        merge_mcp_entry_env,
    )

    no_daemon = "--no-daemon" in sys.argv[1:] or os.environ.get(
        "MEMORY_NO_DAEMON_INSTALL", ""
    ).strip().lower() in {"1", "true", "yes", "on"}

    # Resolve launch command: prefer installed console script, fall back to
    # venv python + module, then system python.
    am_dir = Path.home() / ".config" / "agentic-memory"
    command: str
    args: list[str]
    cli_path = shutil.which("agentic-memory-server")
    if cli_path:
        command = cli_path
        args = []
    else:
        for venv_name in ["venv", ".venv"]:
            candidate = am_dir / venv_name / "bin" / "python"
            if candidate.exists():
                command = str(candidate)
                args = ["-m", "memory_mcp"]
                break
        else:
            command = sys.executable
            args = ["-m", "memory_mcp"]

    daemon_env = build_mcp_daemon_env(enabled=not no_daemon)
    entry: dict[str, object] = {
        "command": command,
        "args": args,
        "description": "Agentic Memory: local-first hybrid agent memory system",
    }
    if daemon_env:
        entry["env"] = dict(daemon_env)
    updated: list[str] = []

    def _update(path: Path) -> bool:
        data = json.loads(path.read_text())
        servers = data.setdefault("mcpServers", {})
        if "agentic-memory" in servers:
            existing = servers["agentic-memory"]
            if not daemon_env or not isinstance(existing, dict):
                return False
            merged, changed = merge_mcp_entry_env(existing, daemon_env)
            if not changed:
                return False
            servers["agentic-memory"] = merged
            path.write_text(json.dumps(data, indent=4) + "\n")
            return True
        servers["agentic-memory"] = entry
        path.write_text(json.dumps(data, indent=4) + "\n")
        return True

    # OpenCode
    oc_mcp = Path.home() / ".opencode" / "mcp-configs" / "mcp-servers.json"
    if oc_mcp.exists():
        try:
            if _update(oc_mcp):
                updated.append(str(oc_mcp))
        except Exception as exc:
            logger.warning("Unhandled exception in install_mcp_main: %s", exc)
            print(f"warning: {oc_mcp}: {exc}", file=sys.stderr)

    # Claude Desktop
    cd_cfg = (
        Path.home()
        / "Library"
        / "Application Support"
        / "Claude"
        / "claude_desktop_config.json"
    )
    if cd_cfg.exists():
        try:
            if _update(cd_cfg):
                updated.append(str(cd_cfg))
        except Exception as exc:
            logger.warning("Unhandled exception in install_mcp_main: %s", exc)
            print(f"warning: {cd_cfg}: {exc}", file=sys.stderr)

    # Claude Code
    for cc_cfg in [Path.home() / ".claude.json", Path.home() / ".claude" / "settings.json"]:
        if cc_cfg.exists():
            try:
                if _update(cc_cfg):
                    updated.append(str(cc_cfg))
            except Exception as exc:
                logger.warning("Unhandled exception in install_mcp_main: %s", exc)
                print(f"warning: {cc_cfg}: {exc}", file=sys.stderr)

    if updated:
        print(f"Registered agentic-memory in {len(updated)} config(s):")
        for p in updated:
            print(f"  {p}")
    else:
        print("No harness config found. Add this to your MCP config:\n")
        print(json.dumps({"agentic-memory": entry}, indent=4))

    if not no_daemon:
        daemon_status = ensure_embedding_daemon(install_launchagent=True)
        if daemon_status.get("daemon_healthy"):
            print(f"\nShared embedding daemon: healthy ({daemon_status['socket_path']})")
        elif daemon_status.get("installed"):
            print(
                f"\nShared embedding daemon: LaunchAgent {daemon_status['status']} "
                "(MCP will fail open to in-process encoding until ready)."
            )
        else:
            print(
                f"\nShared embedding daemon: unavailable ({daemon_status.get('reason', 'fallback')}); "
                "MCP will fail open to in-process encoding."
            )
    print("\nRestart your harness to pick up the new MCP server.")


def dashboard_main() -> None:
    """Launch, stop, or check the Streamlit dashboard.

    Usage:
        agentic-memory dashboard start [--port 8501] [--address 127.0.0.1]
        agentic-memory dashboard stop
        agentic-memory dashboard status
    """
    import argparse

    parser = argparse.ArgumentParser(
        description="Manage the agentic-memory Streamlit dashboard"
    )
    parser.add_argument(
        "action",
        choices=["start", "stop", "status"],
        help="Action: start, stop, or check status",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8501,
        help="HTTP port (default: 8501)",
    )
    parser.add_argument(
        "--address",
        default=None,
        help="Bind address for the dashboard (default: 127.0.0.1, loopback only)",
    )
    parser.add_argument(
        "--ui",
        action="store_true",
        help="Show the built-in operator UI URL served by APIServer (/ui on api_listen_port)",
    )
    parsed = parser.parse_args(sys.argv[2:])

    scripts_dir = os.path.dirname(os.path.abspath(__file__))
    dashboard_script = Path(scripts_dir) / "dashboard.py"

    # Resolve the dashboard bind address. Default to loopback (127.0.0.1) so
    # the UI is never exposed on all interfaces. Reject wildcard or non-loopback
    # addresses fail-closed (0.0.0.0, ::, [::], etc.).
    import ipaddress
    import stat
    from infra.infrastructure import resolve_active_memory_dir

    raw_bind = parsed.address
    if raw_bind is None or raw_bind.strip() == "":
        try:
            from config import get_config

            raw_bind = get_config().dashboard_address or "127.0.0.1"
        except Exception as e:
            logger.warning("Unhandled exception in dashboard_main: %s", e)
            raw_bind = "127.0.0.1"

    bind_norm = str(raw_bind).strip().lower()
    if bind_norm.startswith("[") and bind_norm.endswith("]"):
        bind_norm = bind_norm[1:-1].strip()
    if not bind_norm:
        bind_norm = "127.0.0.1"

    if bind_norm in ("0.0.0.0", "::", "0:0:0:0:0:0:0:0"):
        print(
            f"ERROR: refusing wildcard bind address {raw_bind!r} for dashboard (loopback only)",
            file=sys.stderr,
        )
        sys.exit(1)

    if bind_norm != "localhost":
        try:
            parsed_ip = ipaddress.ip_address(bind_norm)
        except ValueError:
            print(
                f"ERROR: refusing non-loopback bind address {raw_bind!r} for dashboard (loopback only)",
                file=sys.stderr,
            )
            sys.exit(1)
        if not parsed_ip.is_loopback:
            print(
                f"ERROR: refusing non-loopback bind address {raw_bind!r} for dashboard (loopback only)",
                file=sys.stderr,
            )
            sys.exit(1)
    bind_address = bind_norm

    if parsed.ui:
        try:
            from config import get_config

            api_port = int(getattr(get_config(), "api_listen_port", 9876) or 9876)
        except Exception:
            api_port = 9876
        if parsed.port and parsed.port != 8501:
            api_port = int(parsed.port)
        ui_host = "127.0.0.1" if bind_address == "localhost" else bind_address
        if ":" in ui_host and not ui_host.startswith("["):
            ui_host = f"[{ui_host}]"
        print(f"Operator UI: http://{ui_host}:{api_port}/ui")
        if parsed.action == "start":
            print("Start API + worker with: agentic-memory up")
        return

    if not dashboard_script.exists():
        print(f"ERROR: dashboard.py not found at {dashboard_script}")
        sys.exit(1)

    # Find streamlit binary
    streamlit_bin = shutil.which("streamlit")
    if not streamlit_bin:
        bin_dir = Path(sys.executable).parent
        for candidate in [
            bin_dir / "streamlit",
            Path(sys.prefix) / "bin" / "streamlit",
        ]:
            if candidate.exists():
                streamlit_bin = str(candidate)
                break
    if not streamlit_bin:
        print(
            "ERROR: streamlit not found. Install with:\n"
            f"  {sys.executable} -m pip install streamlit pandas plotly"
        )
        sys.exit(1)

    pid_file = resolve_active_memory_dir() / ".dashboard.pid"

    def _reject_symlink_pid() -> None:
        if os.path.islink(pid_file):
            print(
                f"ERROR: refusing symlink dashboard PID file: {pid_file}",
                file=sys.stderr,
            )
            sys.exit(1)

    def _read_pid_safe() -> int:
        _reject_symlink_pid()
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(pid_file), flags)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise OSError("PID file is not a regular file")
            raw = os.read(fd, 64).decode("utf-8").strip()
            pid = int(raw)
            if pid <= 0:
                raise ValueError(f"invalid pid: {pid}")
            return pid
        finally:
            os.close(fd)

    def _write_pid_safe(pid: int) -> None:
        _reject_symlink_pid()
        pid_file.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(pid_file), flags, 0o600)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise OSError("PID file is not a regular file")
            os.write(fd, str(pid).encode("utf-8"))
        finally:
            os.close(fd)

    _reject_symlink_pid()

    if parsed.action == "start":
        if pid_file.exists():
            try:
                old_pid = _read_pid_safe()
                os.kill(old_pid, 0)
                print(
                    f"Dashboard already running (PID {old_pid}, http://localhost:{parsed.port})"
                )
                return
            except (ProcessLookupError, ValueError, OSError):
                _reject_symlink_pid()
                pid_file.unlink(missing_ok=True)

        proc = subprocess.Popen(
            [
                streamlit_bin,
                "run",
                str(dashboard_script),
                "--server.port",
                str(parsed.port),
                "--server.address",
                bind_address,
                "--server.headless",
                "true",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        _write_pid_safe(proc.pid)
        print(f"Dashboard started (PID {proc.pid}): http://localhost:{parsed.port}")

    elif parsed.action == "stop":
        if not pid_file.exists():
            print("Dashboard not running (no PID file)")
            return
        try:
            pid = _read_pid_safe()
            os.kill(pid, signal.SIGINT)
            try:
                os.waitpid(pid, 0)
            except (ChildProcessError, OSError):
                pass
            _reject_symlink_pid()
            pid_file.unlink(missing_ok=True)
            print(f"Dashboard stopped (was PID {pid})")
        except (ProcessLookupError, ValueError, OSError) as exc:
            print(f"Dashboard stop failed: {exc}")
            _reject_symlink_pid()
            pid_file.unlink(missing_ok=True)

    elif parsed.action == "status":
        if pid_file.exists():
            try:
                pid = _read_pid_safe()
                os.kill(pid, 0)
                print(f"Dashboard RUNNING (PID {pid}, http://localhost:{parsed.port})")
            except (ProcessLookupError, ValueError, OSError):
                print("Dashboard PID file exists but process is dead (stale PID file)")
                _reject_symlink_pid()
                pid_file.unlink(missing_ok=True)
        else:
            print("Dashboard not running")

def api_server_main() -> None:
    """Run the REST & WebSocket API server standalone."""
    import argparse
    import threading
    import sqlite3
    from pathlib import Path
    from config import get_config
    from infra.api_server import APIServer
    from save_pipeline import _crdt_agent_id

    parser = argparse.ArgumentParser(description="REST and WebSocket API server")
    parser.add_argument("--port", type=int, help="Port to run on (overrides config)")
    parser.add_argument("--host", help="Host to run on (overrides config)")
    parser.add_argument("--db", help="Path to memory.db (overrides config)")
    parser.add_argument(
        "--unix-socket",
        default=os.environ.get("MEMORY_KERNEL_SOCKET", ""),
        help="Optional AF_UNIX socket path for shared local embedding daemon",
    )
    parser.add_argument(
        "--dev-open",
        action="store_true",
        help="Explicit opt-in: run with MEMORY_AUTH_MODE=open for local development only",
    )
    
    # Handle sys.argv correctly
    args_slice = sys.argv[2:] if len(sys.argv) > 1 and sys.argv[1] == "api" else sys.argv[1:]
    parsed = parser.parse_args(args_slice)

    db_path = parsed.db
    if not db_path:
        db_path = get_config().db_path
    os.environ.setdefault("MEMORY_DB_PATH", str(db_path))

    db_path_obj = Path(db_path)
    if not db_path_obj.exists():
        db_path_obj.parent.mkdir(parents=True, exist_ok=True)
        from infra.db_migrations import run_schema_setup
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys=ON")
        run_schema_setup(conn)
        conn.close()

    cfg = get_config()
    host = parsed.host or getattr(cfg, "api_listen_host", "127.0.0.1")
    port = parsed.port if parsed.port is not None else getattr(cfg, "api_listen_port", 9876)
    api_token = str(getattr(cfg, "api_token", "") or "").strip()
    if not api_token:
        from infra.api_token import resolve_api_token_from_env

        api_token = resolve_api_token_from_env()
    api_insecure_loopback = getattr(cfg, "api_insecure_loopback", False)

    if parsed.dev_open:
        os.environ["MEMORY_AUTH_MODE"] = "open"
        logger.warning("--dev-open set: MEMORY_AUTH_MODE=open (local development only)")
    else:
        os.environ.setdefault("MEMORY_AUTH_MODE", "closed")

    if not api_token and not api_insecure_loopback:
        token_path = db_path_obj.resolve().parent / ".api_token"
        if token_path.exists():
            try:
                existing = token_path.read_text(encoding="utf-8").strip()
                if existing:
                    api_token = existing
            except Exception:
                pass

        if not api_token:
            import secrets
            candidate = secrets.token_hex(32)
            try:
                token_path.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(
                    str(token_path),
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                    0o600,
                )
                try:
                    os.write(fd, candidate.encode("utf-8"))
                    os.fsync(fd)
                finally:
                    os.close(fd)
                api_token = candidate
                print(f"API token auto-generated and persisted at {token_path} (mode 0600)")
            except FileExistsError:
                import time as _time

                logger.info("API token file already exists at %s; reading existing token", token_path)
                for attempt in range(5):
                    try:
                        existing = token_path.read_text(encoding="utf-8").strip()
                        if existing:
                            api_token = existing
                            break
                    except OSError as exc:
                        logger.warning(f"Failed to read existing API token at {token_path}: {exc}")
                        break
                    if attempt < 4:
                        _time.sleep(0.05)
            except OSError as exc:
                logger.warning(f"Failed to persist API token to {token_path}: {exc}")
                api_token = candidate

    agent_id = _crdt_agent_id()

    # Start the optional CRDT sync server as a daemon thread (same as
    # server_main) so the API server exposes the agent on its [[sync.peers]]
    # port for cross-agent CRDT sync and coordination.
    try:
        from infra.sync_server import start_server_from_config

        start_server_from_config(db_path_obj)
    except Exception as exc:
        logger.warning("sync server failed to start (non-fatal): %s", exc)

    # Periodic heartbeat so coordination durability sees this agent as alive
    # even while the API server is idle. Doubles as a liveness watchdog:
    # after 3 consecutive DB failures (e.g. EMFILE / lock death) or a dead
    # serve thread, exit non-zero so launchd KeepAlive restarts the kernel
    # instead of leaving it hung-but-alive and silently unresponsive.
    def _heartbeat_loop() -> None:
        from coordination.durability import ensure_durability_tables, update_heartbeat

        consecutive_failures = 0
        while True:
            try:
                conn = sqlite3.connect(str(db_path_obj), timeout=30)
                ensure_durability_tables(conn)
                update_heartbeat(conn, agent_id, project_id="default")
                conn.close()
                consecutive_failures = 0
            except Exception as exc:
                consecutive_failures += 1
                logger.error(
                    "heartbeat loop failed (%d consecutive): %s",
                    consecutive_failures,
                    exc,
                )
                if consecutive_failures >= 3:
                    logger.error("heartbeat unrecoverable — exiting for launchd restart")
                    os._exit(1)
            if server._thread is not None and not server._thread.is_alive():
                logger.error("API server serve thread died — exiting for launchd restart")
                os._exit(1)
            threading.Event().wait(60)

    from infra.embedding_daemon_client import mark_daemon_server_process

    os.environ["MEMORY_EMBEDDING_DAEMON_SERVER"] = "1"
    mark_daemon_server_process(True)

    server = APIServer(
        db_path=db_path,
        agent_id=agent_id,
        host=host,
        port=port,
        token=api_token,
        insecure_loopback=api_insecure_loopback,
        unix_socket_path=parsed.unix_socket or "",
    )
    server.start()

    print(f"API server running on http://{host}:{port}")
    stop_event = threading.Event()

    def _handle_stop_signal(_signum: int, _frame: Any) -> None:
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_stop_signal)
    signal.signal(signal.SIGINT, _handle_stop_signal)

    threading.Thread(target=_heartbeat_loop, name="api-heartbeat", daemon=True).start()
    try:
        while not stop_event.is_set():
            stop_event.wait(timeout=1.0)
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()


def auth_cli_main() -> int:
    """Delegate ``cli.py auth ...`` to ``infra.rbac_cli.auth_main``."""
    from infra.rbac_cli import auth_main

    return int(auth_main(sys.argv[2:]) or 0)


def up_main() -> None:
    """Launch the local API server + background worker and print the /ui URL."""
    import argparse
    import ipaddress
    import secrets
    import sqlite3
    import threading
    import time
    import urllib.error
    import urllib.request
    from config import get_config
    from infra.api_server import APIServer
    from save_pipeline import _crdt_agent_id

    parser = argparse.ArgumentParser(
        description="Launch APIServer (with /ui operator dashboard) and background worker on loopback"
    )
    parser.add_argument("--port", type=int, help="API listen port (default: config api_listen_port / 9876)")
    parser.add_argument("--host", help="Loopback bind host (default: 127.0.0.1)")
    parser.add_argument("--db", help="Path to memory.db (overrides config)")
    parser.add_argument("--no-worker", action="store_true", help="Do not launch background_worker.py")
    parser.add_argument(
        "--dev-open",
        action="store_true",
        help="Explicit opt-in: run with MEMORY_AUTH_MODE=open for local development only",
    )
    args_slice = sys.argv[2:] if len(sys.argv) > 1 and sys.argv[1] == "up" else sys.argv[1:]
    parsed = parser.parse_args(args_slice)

    cfg = get_config()
    raw_host = parsed.host or getattr(cfg, "api_listen_host", "127.0.0.1") or "127.0.0.1"
    host_norm = str(raw_host).strip().lower()
    if host_norm.startswith("[") and host_norm.endswith("]"):
        host_norm = host_norm[1:-1].strip()
    if host_norm in ("0.0.0.0", "::", "0:0:0:0:0:0:0:0"):
        print(f"ERROR: refusing wildcard bind address {raw_host!r} for up (loopback only)", file=sys.stderr)
        sys.exit(1)
    if host_norm != "localhost":
        try:
            ip_obj = ipaddress.ip_address(host_norm)
        except ValueError:
            print(f"ERROR: refusing non-loopback bind address {raw_host!r} for up (loopback only)", file=sys.stderr)
            sys.exit(1)
        if not ip_obj.is_loopback:
            print(f"ERROR: refusing non-loopback bind address {raw_host!r} for up (loopback only)", file=sys.stderr)
            sys.exit(1)
    host = host_norm
    port = parsed.port if parsed.port is not None else int(getattr(cfg, "api_listen_port", 9876) or 9876)
    if isinstance(port, bool) or not isinstance(port, int) or port < 1 or port > 65535:
        print(f"ERROR: invalid port {port!r} for up (must be 1..65535)", file=sys.stderr)
        sys.exit(1)

    db_path = parsed.db or cfg.db_path
    os.environ.setdefault("MEMORY_DB_PATH", str(db_path))
    db_path_obj = Path(db_path)
    if not db_path_obj.exists():
        db_path_obj.parent.mkdir(parents=True, exist_ok=True)
        from infra.db_migrations import run_schema_setup
        conn = sqlite3.connect(str(db_path_obj))
        conn.execute("PRAGMA foreign_keys=ON")
        run_schema_setup(conn)
        conn.close()

    if parsed.dev_open:
        os.environ["MEMORY_AUTH_MODE"] = "open"
        logger.warning("--dev-open set: MEMORY_AUTH_MODE=open (local development only)")
    else:
        os.environ.setdefault("MEMORY_AUTH_MODE", "closed")

    def _read_regular_token(path: Path) -> str:
        import stat as _stat

        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(path), flags)
        try:
            fst = os.fstat(fd)
            if not _stat.S_ISREG(fst.st_mode):
                raise OSError(f"Token path is not a regular file: {path}")
            return os.read(fd, 4096).decode("utf-8").strip()
        finally:
            os.close(fd)

    api_token = str(getattr(cfg, "api_token", "") or "").strip()
    if not api_token:
        from infra.api_token import resolve_api_token_from_env
        api_token = resolve_api_token_from_env()
    api_insecure_loopback = getattr(cfg, "api_insecure_loopback", False)
    token_path = db_path_obj.resolve().parent / ".api_token"
    if not api_token and not api_insecure_loopback:
        if token_path.exists() or token_path.is_symlink():
            try:
                api_token = _read_regular_token(token_path)
            except OSError as exc:
                print(f"ERROR: refusing unsafe API token file {token_path}: {exc}", file=sys.stderr)
                sys.exit(1)
        if not api_token:
            candidate = secrets.token_hex(32)
            try:
                token_path.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(str(token_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                try:
                    os.write(fd, candidate.encode("utf-8"))
                    os.fsync(fd)
                finally:
                    os.close(fd)
                api_token = candidate
            except FileExistsError:
                try:
                    api_token = _read_regular_token(token_path)
                except OSError as exc:
                    print(f"ERROR: refusing unsafe API token file {token_path}: {exc}", file=sys.stderr)
                    sys.exit(1)
            except OSError:
                api_token = candidate

    stop_event = threading.Event()

    def _handle_stop(_signum: int, _frame: Any) -> None:
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    agent_id = _crdt_agent_id()
    server = APIServer(
        db_path=db_path_obj,
        agent_id=agent_id,
        host=host,
        port=port,
        token=api_token,
        insecure_loopback=api_insecure_loopback,
    )
    server_started = False
    worker_proc: subprocess.Popen[bytes] | None = None
    try:
        server.start()
        server_started = True

        worker_script = Path(__file__).resolve().parent / "background_worker.py"
        if not parsed.no_worker and worker_script.exists() and not stop_event.is_set():
            worker_env = os.environ.copy()
            worker_env["MEMORY_DB_PATH"] = str(db_path_obj)
            worker_proc = subprocess.Popen(
                [sys.executable, str(worker_script)],
                env=worker_env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

        url_host = f"[{host}]" if ":" in host else host
        ready_url = f"http://{url_host}:{port}/readyz"
        deadline = time.monotonic() + 5.0
        ready = False
        while time.monotonic() < deadline and not stop_event.is_set():
            try:
                with urllib.request.urlopen(ready_url, timeout=0.5) as resp:
                    if resp.status == 200:
                        ready = True
                        break
            except (urllib.error.URLError, OSError):
                stop_event.wait(timeout=0.1)

        if not stop_event.is_set():
            print(f"Operator UI: http://{url_host}:{port}/ui")
            print(f"API Server:  http://{url_host}:{port} ({'ready' if ready else 'starting'})")
            if token_path.exists() and not token_path.is_symlink():
                print(f"Token file:  {token_path} (mode 0600)")
            if worker_proc is not None:
                print(f"Worker PID:  {worker_proc.pid}")

        while not stop_event.is_set():
            stop_event.wait(timeout=1.0)
    except KeyboardInterrupt:
        pass
    finally:
        if worker_proc is not None and worker_proc.poll() is None:
            worker_proc.terminate()
            try:
                worker_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                worker_proc.kill()
        if server_started:
            server.stop()


COMMANDS: dict[str, Callable[[], int | None]] = {
    "up": up_main,
    "server": server_main,
    "auth": auth_cli_main,
    "search": search_main,
    "rebuild": rebuild_main,
    "backfill": backfill_main,
    "consolidate": consolidate_main,
    "integrity": integrity_main,
    "tier": tier_main,
    "compact": compact_main,
    "bootstrap": bootstrap_main,
    "worker": worker_main,
    "sync": sync_main,
    "init": init_main,
    "doctor": doctor_main,
    "status": status_main,
    "version": version_main,
    "install-mcp": install_mcp_main,
    "dashboard": dashboard_main,
    "api": api_server_main,
}


def main() -> NoReturn:
    if len(sys.argv) > 1:
        cmd = COMMANDS.get(sys.argv[1])
        if cmd:
            sys.exit(cmd() or 0)
        print(f"Unknown command: {sys.argv[1]}")
        print(f"Available: {', '.join(sorted(COMMANDS))}")
        sys.exit(1)
    server_main()
    sys.exit(0)


if __name__ == "__main__":
    main()
