#!/usr/bin/env python3
"""Coordination hook: enforces multi-agent coordination protocol.

Called by the TS plugin at session start and session end:
- Session start: check pending messages, load project state
- Session end: update project state, send completion notification

Also checks file locks on save operations.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sys
import time
from pathlib import Path

logger = logging.getLogger(__name__)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _log_error import log_error  # noqa: E402


def _get_db_path() -> Path:
    """Get the database path."""
    from infra.infrastructure import resolve_active_memory_dir
    return resolve_active_memory_dir() / "memory.db"


_AGENT_ID_RE = re.compile(r"^[a-zA-Z0-9_\-]+$")


def _validate_agent_id(raw: object) -> str | None:
    """Return validated agent_id or None if malformed."""
    if not isinstance(raw, str):
        return None
    if not raw or len(raw) > 128 or not _AGENT_ID_RE.fullmatch(raw):
        return None
    return raw


def _get_agent_id() -> str:
    """Get the current agent's ID."""
    return _validate_agent_id(os.environ.get("MEMORY_AGENT_ID", "default")) or "default"


# Agent capability registry — maps agent_id to task types they handle.
# Sub-agents declare capabilities; the dispatch system uses this to match
# tasks to capable agents instead of blindly assigning by name.
AGENT_CAPABILITIES = {
    "drift-investigator": ["resolve_contradiction", "fix_integrity", "config_drift", "fix"],
    "kg-engineer": ["fix_integrity", "kg_backfill", "implement", "fix"],
    "migration-builder": ["schema_migration", "implement", "fix"],
    "search-optimizer": ["search_quality", "implement", "fix"],
    "security-auditor": ["security_audit", "review", "fix"],
    "test-writer": ["test", "review", "fix"],
    "opencode": ["implement", "fix", "test", "review", "document"],
}


def _register_agent_capabilities(conn, agent_id: str, project_id: str) -> None:
    """Register agent capabilities in project_state so dispatch can match tasks."""
    caps = AGENT_CAPABILITIES.get(agent_id)
    if not caps:
        # Unknown agent — register with generic capabilities
        caps = ["implement", "fix"]

    now = __import__("time").time()
    conn.execute(
        "INSERT OR REPLACE INTO project_state (project_id, key, value, updated_by, updated_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (project_id, f"agent:{agent_id}:capabilities", json.dumps(caps), agent_id, now),
    )
    conn.commit()


def _on_session_start(agent_id: str, project_id: str = "default") -> str:
    """Enforce coordination on session start with durability."""
    output = []

    try:
        from infra.db import open_db

        with open_db(_get_db_path(), timeout=10.0, write=True) as conn:
            # Durability: cleanup stale state
            from coordination.durability import (
                ensure_durability_tables, release_stale_locks,
                abandon_stale_tasks, update_heartbeat, record_coordination_event,
                get_safety_report,
            )
            ensure_durability_tables(conn)
            release_stale_locks(conn)
            abandon_stale_tasks(conn)

            # Update heartbeat
            update_heartbeat(conn, agent_id, project_id=project_id)
            record_coordination_event(conn, "session_start", agent_id, project_id)

            # 0. Register agent capabilities (what task types this agent handles)
            try:
                _register_agent_capabilities(conn, agent_id, project_id)
            except Exception as exc:
                logger.debug("capability registration failed for %s: %s", agent_id, exc)

            # 1. Claim pending tasks (the core coordination integration)
            try:
                from coordination.hooks import claim_pending_tasks
                claimed = claim_pending_tasks(agent_id, project_id, limit=3)
                if claimed:
                    output.append(f"\n\n**Claimed {len(claimed)} task(s):**")
                    for t in claimed:
                        output.append(f"- [{t['task_type']}] {t['description'][:80]}")
            except Exception as exc:
                logger.debug("claim_pending_tasks failed for %s: %s", agent_id, exc)

            # 1. Check pending messages
            messages = conn.execute(
                "SELECT id, from_agent, message_type, payload "
                "FROM agent_messages WHERE (to_agent=? OR to_agent='*') AND status='pending' "
                "ORDER BY created_at ASC LIMIT 10",
                (agent_id,),
            ).fetchall()

            if messages:
                output.append(f"\n\n**{len(messages)} pending message(s):**")
                msg_ids = []
                for msg in messages:
                    payload = msg[3][:100] if msg[3] else ""
                    output.append(f"- From {msg[1]} [{msg[2]}]: {payload}")
                    msg_ids.append(msg[0])

                # Mark as delivered
                if msg_ids:
                    placeholders = ",".join("?" for _ in msg_ids)
                    conn.execute(
                        f"UPDATE agent_messages SET status='delivered', delivered_at=? WHERE id IN ({placeholders})",
                        [time.time()] + msg_ids,
                    )
                    conn.commit()

            # 2. Load project state
            state = conn.execute(
                "SELECT key, value, updated_by FROM project_state WHERE project_id=?",
                (project_id,),
            ).fetchall()

            if state:
                output.append(f"\n\n**Project state ({project_id}):**")
                for s in state:
                    try:
                        val = json.loads(s[1]) if s[1] else ""
                        if isinstance(val, dict):
                            val = json.dumps(val, indent=None)[:80]
                        output.append(f"- {s[0]}: {val} (by {s[2]})")
                    except Exception:
                        output.append(f"- {s[0]}: {s[1][:80]} (by {s[2]})")

            # 3. Check file locks held by other agents
            locks = conn.execute(
                "SELECT file_path, locked_by, expires_at FROM file_locks WHERE locked_by != ? AND expires_at > ?",
                (agent_id, time.time()),
            ).fetchall()

            if locks:
                output.append("\n\n**Files locked by other agents:**")
                for lock in locks:
                    remaining = max(0, (lock[2] - time.time()))
                    output.append(f"- {lock[0]} (locked by {lock[1]}, {remaining:.0f}s remaining)")

            # 4. Safety report
            safety = get_safety_report(conn)
            if safety["safety_score"] < 100:
                output.append(f"\n\n**Safety: {safety['safety_score']}/100**")
                if safety["stale_agents"] > 0:
                    output.append(f"- {safety['stale_agents']} stale agent(s) detected")
                if safety["stale_locks"] > 0:
                    output.append(f"- {safety['stale_locks']} expired lock(s) cleaned")
                if safety["abandoned_tasks"] > 0:
                    output.append(f"- {safety['abandoned_tasks']} abandoned task(s) recovered")

    except Exception as e:
        log_error(e, context="memory-coordination.session_start")

    return "".join(output)


def _on_session_end(agent_id: str, project_id: str = "default") -> str:
    """Enforce coordination on session end with durability."""
    output = []

    try:
        from infra.db import open_db

        with open_db(_get_db_path(), timeout=10.0, write=True) as conn:
            now = time.time()

            # Durability: record session end
            from coordination.durability import record_coordination_event
            record_coordination_event(conn, "session_end", agent_id, project_id)

            # 1. Update project state with last activity
            conn.execute(
                "INSERT OR REPLACE INTO project_state (project_id, key, value, updated_by, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (project_id, f"agent:{agent_id}:last_active", now, agent_id, now),
            )
            conn.commit()

            # 2. Release any locks held by this agent (crash recovery)
            released = conn.execute(
                "DELETE FROM file_locks WHERE locked_by=?", (agent_id,)
            ).rowcount
            if released:
                conn.commit()
                output.append(f"\n\nReleased {released} file lock(s).")
                record_coordination_event(conn, "locks_released", agent_id, detail=f"{released} locks")

            # 3. Notify other agents of session end
            conn.execute(
                "INSERT INTO agent_messages (from_agent, to_agent, message_type, payload, status, created_at) "
                "VALUES (?, '*', 'session_end', ?, 'pending', ?)",
                (agent_id, json.dumps({"agent_id": agent_id, "project_id": project_id}), now),
            )
            conn.commit()

    except Exception as e:
        log_error(e, context="memory-coordination.session_end")

    return "".join(output)


def _check_file_lock(file_path: str, agent_id: str) -> bool:
    """Check if a file is locked by another agent. Returns True if safe to proceed."""
    try:
        from infra.db import open_db

        now = time.time()
        with open_db(_get_db_path(), timeout=10.0, write=False) as conn:
            # Check for active locks by other agents
            lock = conn.execute(
                "SELECT locked_by, expires_at FROM file_locks WHERE file_path=?",
                (file_path,),
            ).fetchone()

        if not lock:
            return True  # No lock, safe to proceed

        if lock[0] == agent_id:
            return True  # Locked by this agent, safe

        if lock[1] and lock[1] < now:
            return True  # Lock expired, safe

        logger.warning("File %s locked by %s, cannot write", file_path, lock[0])
        return False

    except Exception as e:
        log_error(e, context="memory-coordination.check_lock")
        return False  # Fail closed — don't allow writes if coordination is broken


def _acquire_file_lock(file_path: str, agent_id: str, ttl: int = 300) -> bool:
    """Acquire file lock atomically using BEGIN IMMEDIATE. Returns True if acquired."""
    try:
        from infra.db import open_db

        with open_db(_get_db_path(), timeout=10.0, write=True) as conn:
            now = time.time()
            conn.execute("BEGIN IMMEDIATE")

            existing = conn.execute(
                "SELECT locked_by, expires_at FROM file_locks WHERE file_path=?",
                (file_path,),
            ).fetchone()

            if existing:
                if existing[0] == agent_id:
                    conn.execute(
                        "UPDATE file_locks SET locked_at=?, expires_at=? WHERE file_path=?",
                        (now, now + ttl, file_path),
                    )
                    conn.commit()
                    return True
                if existing[1] and existing[1] < now:
                    conn.execute("DELETE FROM file_locks WHERE file_path=?", (file_path,))
                else:
                    conn.rollback()
                    return False

            conn.execute(
                "INSERT OR REPLACE INTO file_locks (file_path, locked_by, locked_at, expires_at) VALUES (?, ?, ?, ?)",
                (file_path, agent_id, now, now + ttl),
            )
            conn.commit()
            return True

    except Exception as e:
        log_error(e, context="memory-coordination.acquire_lock")
        return False  # Fail closed — don't allow lock acquisition if coordination is broken


# ── Main entry point ─────────────────────────────────────────────────────

def main():
    """Hook entry point. Reads action from stdin JSON."""
    try:
        raw = sys.stdin.read()
        data = {}
        if raw.strip():
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                pass

        if not isinstance(data, dict):
            print(json.dumps({"error": "invalid JSON payload"}))
            return

        action = data.get("action", "session_start")
        if "agent_id" in data:
            validated = _validate_agent_id(data.get("agent_id"))
            if validated is None:
                print(json.dumps({"error": "invalid agent_id"}))
                return
            agent_id = validated
        else:
            agent_id = _get_agent_id()
        project_id = data.get("project_id", "default")

        if action == "session_start":
            output = _on_session_start(agent_id, project_id)
            print(output)

        elif action == "session_end":
            output = _on_session_end(agent_id, project_id)
            print(output)

        elif action == "check_lock":
            file_path = data.get("file_path", "")
            safe = _check_file_lock(file_path, agent_id)
            print(json.dumps({"safe": safe, "file_path": file_path}))

        elif action == "acquire_lock":
            file_path = data.get("file_path", "")
            acquired = _acquire_file_lock(file_path, agent_id)
            print(json.dumps({"acquired": acquired, "file_path": file_path}))

        else:
            print(json.dumps({"error": f"Unknown action: {action}"}))

    except Exception as e:
        log_error(e, context="memory-coordination.main")
        print(json.dumps({"error": str(e)}))


if __name__ == "__main__":
    main()
