"""HTTP client for auto multi-agent memory sync.

Pushes and pulls CRDT-tracked memories to/from peer sync servers
using the same protocol that ``sync_server.py`` serves.

Pulling
-------
1. Fetch the peer's last-sync timestamp from the local ``sync_log`` table.
2. ``GET /crdt/changes?since=<timestamp>&agent=<agent_id>``
3. For each change received, call ``crdt_save()`` locally.

Pushing
-------
1. Query local notes modified since the last successful push to this peer.
2. ``POST /crdt/push`` with the local changes (in ``crdt_sync_all`` format).
3. Record the result in ``sync_log``.

Thread safety
-------------
All client functions are stateless — they open their own HTTP connections
and DB connections. Safe to call from any thread.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
import urllib.request
import urllib.error
from pathlib import Path
from typing import Optional, cast

from infra.ssrf import ssrf_safe_urlopen

logger = logging.getLogger(__name__)

# Default timeout for HTTP requests (seconds).
_HTTP_TIMEOUT = 30


# ---------------------------------------------------------------------------
# Logging helpers
# ---------------------------------------------------------------------------


def _log_sync_result(
    db_path: str | Path,
    peer_name: str,
    peer_url: str,
    peer_agent_id: str,
    direction: str,
    success: bool,
    changes_pushed: int = 0,
    changes_pulled: int = 0,
    error_message: str = "",
    error_count: int = 0,
    duration_ms: int = 0,
) -> None:
    """Insert a row into ``sync_log`` after a sync cycle."""
    from infra.db import open_db

    db_path = Path(db_path)
    if not db_path.exists():
        logger.warning("sync_log: DB not found at %s", db_path)
        return
    try:
        with open_db(db_path, timeout=10.0) as conn:
            conn.execute(
                """INSERT INTO sync_log
                   (peer_name, peer_url, peer_agent_id, direction,
                    started_at, completed_at, success,
                    changes_pushed, changes_pulled,
                    error_message, error_count, duration_ms)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    peer_name,
                    peer_url,
                    peer_agent_id,
                    direction,
                    time.time() - duration_ms / 1000,
                    time.time(),
                    1 if success else 0,
                    changes_pushed,
                    changes_pulled,
                    error_message[:500] if error_message else "",
                    error_count,
                    duration_ms,
                ),
            )
    except Exception as e:
        logger.warning("sync_log: write failed: %s", e)


def _get_last_push_timestamp(db_path: str | Path, peer_name: str) -> float:
    """Return the unix epoch of the last successful push to ``peer_name``.

    Returns 0 if no successful push has been recorded.
    """
    from infra.db import open_db

    db_path = Path(db_path)
    if not db_path.exists():
        return 0.0
    try:
        with open_db(db_path, timeout=5.0, pooled=True, write=False) as conn:
            row = conn.execute(
                """SELECT MAX(completed_at) FROM sync_log
                   WHERE peer_name=? AND direction='push' AND success=1""",
                (peer_name,),
            ).fetchone()
            return float(row[0]) if row and row[0] else 0.0
    except Exception:
        return 0.0


def _get_last_pull_timestamp(db_path: str | Path, peer_name: str) -> float:
    """Return the unix epoch of the last successful pull from ``peer_name``.

    Returns 0 if no successful pull has been recorded.
    """
    from infra.db import open_db

    db_path = Path(db_path)
    if not db_path.exists():
        return 0.0
    try:
        with open_db(db_path, timeout=5.0, pooled=True, write=False) as conn:
            row = conn.execute(
                """SELECT MAX(completed_at) FROM sync_log
                   WHERE peer_name=? AND direction='pull' AND success=1""",
                (peer_name,),
            ).fetchone()
            return float(row[0]) if row and row[0] else 0.0
    except Exception:
        return 0.0


# ---------------------------------------------------------------------------
# HTTP helpers (M23: retry with exponential backoff)
# ---------------------------------------------------------------------------

_MAX_RETRIES = 3
_BACKOFF_BASE = 0.5  # seconds; doubles each retry


def _do_request(req: urllib.request.Request, timeout: int) -> Optional[dict]:
    """Execute a urllib Request with up to _MAX_RETRIES exponential backoff.

    Returns parsed JSON dict on success, None after all retries exhausted.
    Retries on transient errors (network, timeout, server 5xx); does NOT
    retry client errors (4xx) since those indicate a permanent problem.
    """
    import urllib.error as _ue

    last_err: Optional[Exception] = None
    for attempt in range(_MAX_RETRIES):
        try:
            with ssrf_safe_urlopen(
                req,
                timeout=timeout,
                allowed_hosts=frozenset({"127.0.0.1", "localhost"}),
                allow_local=True,
                max_bytes=16 * 1024 * 1024,
            ) as resp:
                body = resp.read().decode("utf-8")
                return cast(Optional[dict], json.loads(body))
        except _ue.HTTPError as exc:
            # Only retry on 5xx server errors; 4xx are not transient.
            if 500 <= exc.code < 600 and attempt < _MAX_RETRIES - 1:
                import time as _time
                _time.sleep(_BACKOFF_BASE * (2 ** attempt))
                last_err = exc
                continue
            logger.debug(
                "sync_client: %s %s failed (HTTP %d, attempt %d/%d): %s",
                req.get_method(), req.full_url, exc.code,
                attempt + 1, _MAX_RETRIES, exc,
            )
            return None
        except (
            _ue.URLError,
            OSError,
            json.JSONDecodeError,
            TimeoutError,
        ) as exc:
            if attempt < _MAX_RETRIES - 1:
                import time as _time
                _time.sleep(_BACKOFF_BASE * (2 ** attempt))
                last_err = exc
                continue
            logger.debug(
                "sync_client: %s %s failed (attempt %d/%d): %s",
                req.get_method(), req.full_url,
                attempt + 1, _MAX_RETRIES, exc,
            )
            return None
    logger.debug("sync_client: %s %s exhausted %d retries, last error: %s",
                 req.get_method(), req.full_url, _MAX_RETRIES, last_err)
    return None


def _json_get(url: str, timeout: int = _HTTP_TIMEOUT) -> Optional[dict]:
    """HTTP GET, return parsed JSON dict or None on failure."""
    req = urllib.request.Request(url, method="GET")
    # sync_server._check_replay requires X-Sync-Timestamp when
    # SYNC_MAX_REQUEST_AGE > 0. Send it on every request.
    req.add_header("X-Sync-Timestamp", str(int(time.time())))
    # Add Authorization header if SYNC_AUTH_TOKEN is set
    from infra.sync_server import SYNC_AUTH_TOKEN
    if SYNC_AUTH_TOKEN:
        req.add_header("Authorization", f"Bearer {SYNC_AUTH_TOKEN}")
    return _do_request(req, timeout)


def _json_post(url: str, data: dict, timeout: int = _HTTP_TIMEOUT) -> Optional[dict]:
    """HTTP POST with JSON body, return parsed JSON dict or None."""
    body_bytes = json.dumps(data).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body_bytes,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Sync-Timestamp": str(int(time.time())),
        },
    )
    # Add Authorization header if SYNC_AUTH_TOKEN is set
    from infra.sync_server import SYNC_AUTH_TOKEN
    if SYNC_AUTH_TOKEN:
        req.add_header("Authorization", f"Bearer {SYNC_AUTH_TOKEN}")
    return _do_request(req, timeout)


# ---------------------------------------------------------------------------
# Pull: fetch remote changes and merge locally
# ---------------------------------------------------------------------------


def _load_local_tombstones(
    db_path: str | Path,
    tenant_id: str,
) -> tuple[set[str], set[str]]:
    """Return ``(note_ids, subject_hashes)`` from local ``gdpr_erasure_tombstones``."""
    db = Path(db_path)
    if not db.exists():
        return set(), set()
    try:
        from infra.db import open_db

        with open_db(db, timeout=5.0, pooled=True, write=False) as conn:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='gdpr_erasure_tombstones'"
            ).fetchone()
            if not exists:
                return set(), set()
            rows = conn.execute(
                "SELECT note_id, data_subject_hash FROM gdpr_erasure_tombstones WHERE tenant_id = ?",
                (tenant_id,),
            ).fetchall()
            note_ids = {str(r[0]) for r in rows if r[0]}
            subj_hashes = {str(r[1]) for r in rows if r[1]}
            return note_ids, subj_hashes
    except Exception as exc:
        logger.debug("sync_client: tombstone lookup skipped: %s", exc)
        return set(), set()


def pull_from_peer(
    db_path: str | Path,
    peer_url: str,
    peer_name: str,
    peer_agent_id: str,
    local_agent_id: str,
    since: float = 0.0,
    limit: int = 200,
    tenant_id: str | None = None,
) -> dict:
    """Pull changes from a peer server and merge them into local storage.

    Args:
        db_path: Path to local memory.db.
        peer_url: Base URL of the peer sync server (e.g. ``http://host:9877``).
        peer_name: Human-readable peer name for logging.
        peer_agent_id: The agent id the peer identifies as.
        local_agent_id: This agent's id (used for CRDT saves).
        since: Unix epoch timestamp. Only fetch notes changed after this.
        limit: Maximum number of changes per request.

    Returns:
        Dict with ``applied``, ``conflict``, ``rejected``, ``total``, ``error``.
    """
    start = time.time()

    changes_url = (
        f"{peer_url.rstrip('/')}/crdt/changes"
        f"?since={int(since)}&agent={local_agent_id}&limit={limit}"
    )
    resp = _json_get(changes_url)
    if resp is None:
        return {"error": f"Failed to fetch changes from {peer_url}"}

    changes = resp.get("changes", [])
    if not changes:
        duration = int((time.time() - start) * 1000)
        _log_sync_result(
            db_path,
            peer_name,
            peer_url,
            peer_agent_id,
            "pull",
            True,
            changes_pulled=0,
            duration_ms=duration,
        )
        return {"applied": 0, "conflict": 0, "rejected": 0, "total": 0}

    from crdt.crdt_merge import crdt_save
    import hashlib

    eff_tenant = (
        tenant_id
        or os.environ.get("MEMORY_CRON_TENANT_ID")
        or os.environ.get("MEMORY_TENANT_ID")
        or "default"
    )
    tombstoned_notes, tombstoned_hashes = _load_local_tombstones(db_path, eff_tenant)
    rejected_tombstones: list[str] = []

    applied = conflict = rejected = 0
    for note in changes:
        note_id = note.get("id", "")
        if not note_id:
            continue
        # DP-6 anti-resurrection: skip tombstoned notes/subjects even with higher clocks.
        is_tombstoned = note_id in tombstoned_notes
        if not is_tombstoned and tombstoned_hashes:
            raw_h = note.get("data_subject_hash")
            if isinstance(raw_h, str) and raw_h.strip() in tombstoned_hashes:
                is_tombstoned = True
            raw_sub = note.get("data_subject_sub")
            if not is_tombstoned and isinstance(raw_sub, str) and raw_sub.strip():
                sub = raw_sub.strip()
                note_tid = note.get("tenant_id") or eff_tenant
                hmac_h: str | None = None
                try:
                    from infra.gdpr import subject_hash_if_key_exists

                    hmac_h = subject_hash_if_key_exists(sub, note_tid, db_path=db_path)
                except Exception:
                    pass
                if (
                    hashlib.sha256(sub.encode("utf-8")).hexdigest() in tombstoned_hashes
                    or hashlib.sha256(f"{note_tid}:{sub}".encode("utf-8")).hexdigest() in tombstoned_hashes
                    or (hmac_h and hmac_h in tombstoned_hashes)
                ):
                    is_tombstoned = True
        if is_tombstoned:
            rejected += 1
            rejected_tombstones.append(note_id)
            continue
        # 2026-06-20 (v13): prefer the per-field LWWES path when
        # the server includes field_crdt in the response. The
        # note-level fallback is still there for pre-v13 peers
        # (where the field_crdt list is absent or empty).
        field_crdt = note.get("field_crdt") or []
        if field_crdt:
            # P0-2 FIX: Apply field-level updates directly from the
            # change feed data (including tombstones), rather than
            # re-deriving fields from the note-level content string.
            # This ensures tombstones propagate across replicas.
            from crdt.crdt_field import (
                FieldUpdate,
                apply_field_updates_to_db,
                ensure_field_crdt_schema,
                TOMBSTONE,
            )
            from infra.db import get_db_connection, safe_close_db

            field_updates: list[FieldUpdate] = []
            for fc in field_crdt:
                fname = fc.get("field", "")
                fvalue = fc.get("value", "")
                is_del = fc.get("is_deleted", False)
                if is_del and fvalue != TOMBSTONE:
                    fvalue = TOMBSTONE
                vv = json.loads(fc.get("version_vector", "{}") or "{}")
                field_updates.append(FieldUpdate(
                    memory_id=note_id,
                    field_name=fname,
                    value=fvalue,
                    version_vector=vv,
                    logical_clock=int(fc.get("logical_clock", 0)),
                    last_writer_agent=fc.get("last_writer_agent", peer_agent_id),
                ))

            conn = get_db_connection(db_path)
            try:
                ensure_field_crdt_schema(conn)
                # H7 fix: resolve tenant_id before applying field updates.
                # Use the peer's tenant_id if present, else look up the
                # existing note's tenant, else fall back to "default".
                _sync_tid = note.get("tenant_id") or os.environ.get("MEMORY_CRON_TENANT_ID") or os.environ.get("MEMORY_TENANT_ID") or "default"
                try:
                    _tid_row = conn.execute(
                        "SELECT tenant_id FROM memories WHERE id = ?", (note_id,)
                    ).fetchone()
                    if _tid_row:
                        _sync_tid = _tid_row[0]
                except Exception:
                    pass
                applied_fields = apply_field_updates_to_db(conn, field_updates, tenant_id=_sync_tid)
                conn.commit()
                if applied_fields:
                    applied += 1
                else:
                    rejected += 1
            except Exception as e:
                logger.warning("sync_client: field_crdt apply failed for %s: %s", note_id, e)
                rejected += 1
            finally:
                safe_close_db(conn)
        else:
            r = crdt_save(
                db_path,
                note_id,
                note.get("content", ""),
                peer_agent_id,
                local_agent_id,
                source_file=note.get("source_file", ""),
                remote_vv_str=note.get("version_vector", "{}"),
                remote_logical_clock=int(note.get("logical_clock", 0)),
            )
            if r.get("applied"):
                applied += 1
            if r.get("conflict"):
                conflict += 1
            if r.get("rejected"):
                rejected += 1

    duration = int((time.time() - start) * 1000)
    _log_sync_result(
        db_path,
        peer_name,
        peer_url,
        peer_agent_id,
        "pull",
        True,
        changes_pulled=len(changes),
        duration_ms=duration,
    )
    res: dict = {
        "applied": applied,
        "conflict": conflict,
        "rejected": rejected,
        "total": len(changes),
    }
    if rejected_tombstones:
        res["rejected_tombstones"] = rejected_tombstones
    return res


# ---------------------------------------------------------------------------
# Push: send local changes to a peer
# ---------------------------------------------------------------------------


def push_to_peer(
    db_path: str | Path,
    peer_url: str,
    peer_name: str,
    peer_agent_id: str,
    local_agent_id: str,
    since: float = 0.0,
    limit: int = 200,
    tenant_id: str = "default",
) -> dict:
    """Push local changes since ``since`` to a peer server.

    Args:
        db_path: Path to local memory.db.
        peer_url: Base URL of the peer sync server.
        peer_name: Human-readable peer name.
        peer_agent_id: The agent id the peer identifies as.
        local_agent_id: This agent's id (sent in the push payload).
        since: Unix epoch timestamp. Only push notes modified after this.
        limit: Maximum number of notes per push.
        tenant_id: Tenant scope — only push notes belonging to this tenant.

    Returns:
        Dict with peer's response (applied/conflict/rejected/total) or error.
    """
    start = time.time()

    try:
        from infra.db import open_db

        db = Path(db_path)
        if not db.exists():
            return {"error": "local memory.db not found"}

        with open_db(db, timeout=10.0, pooled=True, write=False) as conn:
            rows = conn.execute(
                """SELECT id, content, source_file, logical_clock,
                          version_vector
                   FROM memories
                   WHERE deleted_at IS NULL
                     AND tenant_id = ?
                     AND CAST(strftime('%s', updated_at) AS INTEGER) > ?
                   ORDER BY updated_at ASC
                   LIMIT ?""",
                (tenant_id, int(since), limit),
            ).fetchall()
    except Exception as e:
        return {"error": f"Local query failed: {e}"}

    if not rows:
        duration = int((time.time() - start) * 1000)
        _log_sync_result(
            db_path,
            peer_name,
            peer_url,
            peer_agent_id,
            "push",
            True,
            changes_pushed=0,
            duration_ms=duration,
        )
        return {"applied": 0, "conflict": 0, "rejected": 0, "total": 0}

    notes = {}
    for row in rows:
        notes[row[0]] = {
            "content": row[1] or "",
            "source_file": row[2] or row[0],
            "logical_clock": row[3] or 0,
            "version_vector": row[4] or "{}",
        }

    push_url = f"{peer_url.rstrip('/')}/crdt/push"
    resp = _json_post(
        push_url,
        {"agent_id": local_agent_id, "notes": notes},
    )
    if resp is None:
        return {"error": f"Failed to push to {push_url}"}

    duration = int((time.time() - start) * 1000)
    _log_sync_result(
        db_path,
        peer_name,
        peer_url,
        peer_agent_id,
        "push",
        True,
        changes_pushed=len(notes),
        duration_ms=duration,
    )
    return {
        "applied": resp.get("applied", 0),
        "conflict": resp.get("conflict", 0),
        "rejected": resp.get("rejected", 0),
        "total": resp.get("total", len(notes)),
        "response": resp,
    }


def push_gdpr_tombstones(
    db_path: str | Path,
    peer_url: str,
    peer_name: str,
    peer_agent_id: str,
    local_agent_id: str,
    *,
    tombstones: list[dict] | None = None,
    tenant_id: str = "default",
) -> dict:
    """Replicate ``gdpr_erasure_tombstones`` to a peer via ``POST /crdt/gdpr-tombstones``."""
    start = time.time()
    payload_rows: list[dict]
    if tombstones is not None:
        payload_rows = list(tombstones)
    else:
        try:
            from infra.db import open_db

            db = Path(db_path)
            if not db.exists():
                return {"error": "local memory.db not found"}
            with open_db(db, timeout=10.0, pooled=True, write=False) as conn:
                exists = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='gdpr_erasure_tombstones'"
                ).fetchone()
                if not exists:
                    return {"persisted": 0, "erased_local": 0, "total": 0}
                rows = conn.execute(
                    """SELECT id, tenant_id, note_id, data_subject_hash,
                              request_id, erased_at, origin_agent_id
                       FROM gdpr_erasure_tombstones
                       WHERE tenant_id = ?""",
                    (tenant_id,),
                ).fetchall()
            payload_rows = [
                {
                    "id": r[0],
                    "tenant_id": r[1],
                    "note_id": r[2],
                    "data_subject_hash": r[3],
                    "request_id": r[4],
                    "erased_at": r[5],
                    "origin_agent_id": r[6],
                }
                for r in rows
            ]
        except Exception as e:
            return {"error": f"Local tombstone query failed: {e}"}

    if not payload_rows:
        return {"persisted": 0, "erased_local": 0, "total": 0}

    url = f"{peer_url.rstrip('/')}/crdt/gdpr-tombstones"
    resp = _json_post(
        url,
        {
            "agent_id": local_agent_id,
            "tenant_id": tenant_id,
            "tombstones": payload_rows,
        },
    )
    duration = int((time.time() - start) * 1000)
    if resp is None:
        _log_sync_result(
            db_path,
            peer_name,
            peer_url,
            peer_agent_id,
            "push",
            False,
            error_message=f"Failed to push tombstones to {url}",
            error_count=1,
            duration_ms=duration,
        )
        return {"error": f"Failed to push tombstones to {url}"}

    _log_sync_result(
        db_path,
        peer_name,
        peer_url,
        peer_agent_id,
        "push",
        True,
        changes_pushed=len(payload_rows),
        duration_ms=duration,
    )
    return {
        "persisted": resp.get("persisted", 0),
        "erased_local": resp.get("erased_local", 0),
        "total": len(payload_rows),
        "response": resp,
    }


# ---------------------------------------------------------------------------
# Full sync: push then pull
# ---------------------------------------------------------------------------


def sync_with_peer(
    db_path: str | Path,
    peer_url: str,
    peer_name: str,
    peer_agent_id: str = "",
    local_agent_id: str = "",
    limit: int = 200,
    tenant_id: str | None = None,
) -> dict:
    """Run a full two-way sync with a peer (tombstones, push local, pull remote).

    Returns aggregated results for tombstone replication and both directions.
    """
    start = time.time()
    eff_tenant = (tenant_id or os.environ.get("MEMORY_TENANT_ID", "") or "default").strip() or "default"
    last_push_ts = _get_last_push_timestamp(db_path, peer_name)
    last_pull_ts = _get_last_pull_timestamp(db_path, peer_name)

    tombstone_result = push_gdpr_tombstones(
        db_path,
        peer_url,
        peer_name,
        peer_agent_id,
        local_agent_id,
        tenant_id=eff_tenant,
    )
    push_result = push_to_peer(
        db_path,
        peer_url,
        peer_name,
        peer_agent_id,
        local_agent_id,
        since=last_push_ts,
        limit=limit,
        tenant_id=eff_tenant,
    )
    pull_result = pull_from_peer(
        db_path,
        peer_url,
        peer_name,
        peer_agent_id,
        local_agent_id,
        since=last_pull_ts,
        limit=limit,
        tenant_id=eff_tenant,
    )

    duration = int((time.time() - start) * 1000)
    success = (
        ("error" not in tombstone_result or not tombstone_result.get("error"))
        and ("error" not in push_result or not push_result.get("error"))
        and ("error" not in pull_result or not pull_result.get("error"))
    )

    _log_sync_result(
        db_path,
        peer_name,
        peer_url,
        peer_agent_id,
        "sync",
        success,
        changes_pushed=push_result.get("total", 0),
        changes_pulled=pull_result.get("total", 0),
        error_message=(
            tombstone_result.get("error", "")
            or push_result.get("error", "")
            or pull_result.get("error", "")
        ),
        error_count=(1 if tombstone_result.get("error") else 0)
        + (1 if push_result.get("error") else 0)
        + (1 if pull_result.get("error") else 0),
        duration_ms=duration,
    )

    return {
        "tombstones": tombstone_result,
        "push": push_result,
        "pull": pull_result,
        "duration_ms": duration,
        "success": success,
    }


sync_kg_with_peer = sync_with_peer
sync_agents_with_peer = sync_with_peer

# ---------------------------------------------------------------------------
# One-shot sync (P2 #2 wire-up)
# ---------------------------------------------------------------------------


def sync_once(
    peer_url: str | None = None,
    db_path: str | Path | None = None,
    peer_name: str | None = None,
    peer_agent_id: str | None = None,
    local_agent_id: str | None = None,
    limit: int = 200,
    tenant_id: str | None = None,
) -> dict:
    """Run a one-shot two-way sync to a single peer.

    This is the P2 #2 wire-up: the function that ``agentic-memory-sync
    --peer <url>`` and the ``cron/cron_sync.py`` cron invoke. It
    resolves sensible defaults from env / config and writes a row to
    ``sync_log`` (via ``sync_with_peer``) so the sync_log table stops
    being empty.

    Args:
        peer_url:        URL of the peer sync server. Falls back to
                         ``MEMORY_SYNC_PEER`` env var.
        db_path:         local memory.db path. Falls back to
                         ``MEMORY_DB_PATH`` env var, then
                         ``config.get().db_path``.
        peer_name:       human-readable peer name. Defaults to the host
                         portion of ``peer_url`` or ``"peer"``.
        peer_agent_id:   agent id the peer identifies as. Falls back
                         to ``MEMORY_SYNC_PEER_AGENT_ID`` env var.
        local_agent_id:  this agent's id. Falls back to the
                         ``_crdt_agent_id()`` helper (env >
                         config.agent_id > hostname > "local").
        limit:           max notes per push/pull.

    Returns:
        dict from ``sync_with_peer`` (push/pull/duration_ms/success),
        or ``{"error": "..."}`` when the call cannot run (no peer,
        no db, etc.).
    """
    # Resolve peer_url.
    if not peer_url:
        peer_url = os.environ.get("MEMORY_SYNC_PEER", "").strip()
    if not peer_url:
        from infra.pex_protocol import peer_directory
        active_peers = peer_directory.get_active_peers(max_age_s=60.0)
        if active_peers:
            # Sync with all active discovered peers
            results = []
            for p in active_peers:
                r = sync_with_peer(
                    db_path=db_path or "memory/memory.db",
                    peer_url=p["url"],
                    peer_name=p["agent_id"],
                    peer_agent_id=p["agent_id"],
                    local_agent_id=local_agent_id or "local",
                    limit=limit,
                    tenant_id=tenant_id,
                )
                results.append(r)
            success = all(r.get("success", False) for r in results)
            return {"success": success, "results": results, "total_peers": len(results)}
        return {
            "error": (
                "peer_url is required (positional arg or MEMORY_SYNC_PEER env var), and no discovered peers found."
            )
        }

    # Resolve db_path.
    if db_path is None:
        env_db = os.environ.get("MEMORY_DB_PATH", "").strip()
        if env_db:
            db_path = env_db
        else:
            try:
                from infra._lazy_imports import get_config

                cfg = get_config()
                db_path = cfg.db_path
            except Exception:
                db_path = "memory/memory.db"
    db_path = str(db_path)

    # Resolve peer_name and peer_agent_id.
    if not peer_name:
        # Best-effort: hostname from URL.
        from urllib.parse import urlparse

        try:
            u = urlparse(peer_url)
            peer_name = (u.hostname or "peer") + (f":{u.port}" if u.port else "")
        except Exception:
            peer_name = "peer"
    if not peer_agent_id:
        peer_agent_id = (
            os.environ.get("MEMORY_SYNC_PEER_AGENT_ID", "").strip() or peer_name
        )
    if not local_agent_id:
        try:
            from save.crdt_helpers import _crdt_agent_id

            local_agent_id = _crdt_agent_id()
        except Exception:
            local_agent_id = "local"

    if not Path(db_path).exists():
        return {"error": f"local memory.db not found: {db_path}"}

    return sync_with_peer(
        db_path=db_path,
        peer_url=peer_url,
        peer_name=peer_name,
        peer_agent_id=peer_agent_id,
        local_agent_id=local_agent_id,
        limit=limit,
        tenant_id=tenant_id,
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _main(argv: list) -> int:
    """Standalone CLI for one-shot peer sync.

    Usage::

        python sync_client.py --peer <url> [--db <path>] [--name <n>]
                              [--peer-agent <id>] [--limit N]
    """
    import argparse

    parser = argparse.ArgumentParser(description="One-shot peer sync (P2 #2)")
    parser.add_argument("--peer", help="Peer sync server URL (or MEMORY_SYNC_PEER)")
    parser.add_argument("--db", help="Local memory.db path (or MEMORY_DB_PATH)")
    parser.add_argument("--name", help="Peer name (for sync_log)")
    parser.add_argument(
        "--peer-agent", help="Peer agent id (or MEMORY_SYNC_PEER_AGENT_ID)"
    )
    parser.add_argument("--limit", type=int, default=200)
    args = parser.parse_args(argv[1:])

    result = sync_once(
        peer_url=args.peer,
        db_path=args.db,
        peer_name=args.name,
        peer_agent_id=args.peer_agent,
        limit=args.limit,
    )
    if "error" in result and not result.get("push"):
        print(f"ERROR: {result['error']}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, default=str))
    return 0 if result.get("success") else 2


if __name__ == "__main__":
    import sys

    sys.exit(_main(sys.argv))
