"""IDE-to-kernel contract verification suite (Phase 3, Lane 3A-2).

Exercises real APIServer HTTP routes, real MCP verb handlers, real RBAC
enforcement, and read-only drift guards against tool_registry.py without
mutating ide/ or mocking away contract boundaries.

Covered findings:
- W-001 / IDE-004: percent-encoded note IDs (unquote + traversal rejection)
- IDE-002 / W-006: POST /api/v1/memories/{id}/outdated returns 200 and persists metadata
- IDE-009 / F-048: POST /api/v1/beliefs/{id}/pin honors pinned=true and pinned=false
- IDE-001 / W-005: memory_note(action="patch") updates content + metadata via save_memory
  and .md file, scoped strictly by tenant_id
- IDE-003: memory_check_contradictions({}) handles empty payload safely
- IDE-006 / FP-015 / SEC-007: POST /api/v1/tools/call gates CORE_TOOLS + the 4 RBAC-checked
  IDE admin tools while rejecting all other ADMIN/DEPRECATED tools with 403
- IDE-007 / IDE-008 / DEP-008: read-only gen_ide_memory_tools.py --check, check_ts_sdk_drift.py,
  negative drift detection, and package.json/ts-sdk version parity
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import tool_registry
from agent_context import temporary_agent_context
from eval._fixtures import bootstrap_temp_db_clean
from infra.api_server import APIServer, _IDE_ADMIN_TOOL_ALLOWLIST
from infra.authlib_sso import sign_token
from infra.memory_common import connection_pool
from infra.rbac import grant_role, seed_default_roles
from infra.write_journal import dequeue_pending
from mcp_surface.mcp_safety import memory_check_contradictions
from mcp_surface.mcp_verbs import memory_note
from save.pipeline import materialize_journal_entry
from scripts.check_ts_sdk_drift import check_package_versions
from scripts.gen_ide_memory_tools import (
    IDE_BRIDGE_ADMIN_ALLOWLIST,
    IDE_BRIDGE_CORE_TOOLS,
    IDE_TOOL_NAMES_PATH,
    check_ide_parity,
)


def _drain_journal(mem_dir: Path) -> int:
    """Drain pending CQRS journal entries using the real worker materializer."""
    journal_path = mem_dir / "journal.db"
    if not journal_path.is_file():
        return 0
    drained = 0
    while True:
        entries = dequeue_pending(journal_path, batch_size=50)
        if not entries:
            break
        for entry in entries:
            materialize_journal_entry(entry, mem_dir, journal_path)
            drained += 1
    return drained


def _seed_principal(
    db_path: Path,
    principal_id: str,
    tenant_id: str,
    role_names: tuple[str, ...],
) -> str:
    """Seed a principal with RBAC roles and return a signed JWT bound to it."""
    with sqlite3.connect(str(db_path)) as conn:
        seed_default_roles(conn, tenant_id="default")
        conn.execute(
            "INSERT OR IGNORE INTO principals (id, kind, tenant_id, display_name) "
            "VALUES (?, 'agent', ?, ?)",
            (principal_id, tenant_id, principal_id),
        )
        conn.execute(
            "INSERT OR IGNORE INTO principal_identities "
            "(principal_id, provider, external_sub, tenant_id, created_at) "
            "VALUES (?, 'oidc', ?, ?, datetime('now'))",
            (principal_id, f"sub-{principal_id}", tenant_id),
        )
        for role_name in role_names:
            row = conn.execute(
                "SELECT id FROM roles WHERE name = ? AND tenant_id = 'default'",
                (role_name,),
            ).fetchone()
            assert row is not None, f"Missing default RBAC role: {role_name}"
            grant_role(conn, principal_id, row[0])
        conn.commit()
        tok, _kid = sign_token(
            conn,
            {
                "sub": principal_id,
                "provider": "dashboard",
                "auth_kind": "dashboard_principal",
            },
            expires_in=3600,
        )
        conn.commit()
    return tok


def _http_json(
    base_url: str,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    token: str | None = None,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers: dict[str, str] = {}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        f"{base_url}{path}",
        data=data,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            payload = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            payload = {"raw": raw}
        return exc.code, payload


@contextmanager
def _live_api_server() -> Iterator[tuple[str, Path, Path, dict[str, str]]]:
    """Start a real APIServer on an ephemeral loopback port in closed auth mode."""
    env_keys = (
        "MEMORY_DB_PATH",
        "MEMORY_DIR",
        "MEMORY_AUTH_MODE",
        "MEMORY_RERANKER_DISABLED",
        "MEMORY_WRITE_JOURNAL_ENABLED",
        "MEMORY_LLM_EXTRACTION",
        "MEMORY_API_TOKEN",
    )
    prev_env = {k: os.environ.get(k) for k in env_keys}
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
        tmp_path = Path(tmpdir)
        mem_dir = tmp_path / "memory"
        mem_dir.mkdir(parents=True, exist_ok=True)
        for cat in ("lessons", "decisions", "projects", "sessions", "belief"):
            (mem_dir / cat).mkdir(parents=True, exist_ok=True)
        db_path = mem_dir / "memory.db"

        os.environ["MEMORY_DB_PATH"] = str(db_path)
        os.environ["MEMORY_DIR"] = str(mem_dir)
        os.environ["MEMORY_AUTH_MODE"] = "closed"
        os.environ.pop("MEMORY_API_TOKEN", None)
        os.environ.pop("MEMORY_RERANKER_DISABLED", None)
        os.environ.pop("MEMORY_WRITE_JOURNAL_ENABLED", None)
        os.environ.pop("MEMORY_LLM_EXTRACTION", None)

        connection_pool.clear()
        bootstrap_temp_db_clean(db_path)

        tokens = {
            "writer_a": _seed_principal(
                db_path,
                "ide-writer-a",
                "tenant-a",
                ("memory:read", "memory:write", "memory:delete"),
            ),
            "reader_a": _seed_principal(
                db_path,
                "ide-reader-a",
                "tenant-a",
                ("memory:read",),
            ),
            "admin_a": _seed_principal(
                db_path,
                "ide-admin-a",
                "tenant-a",
                ("memory:read", "memory:write", "memory:delete", "memory:admin", "ops:admin"),
            ),
            "ops_admin_a": _seed_principal(
                db_path,
                "ide-ops-admin-a",
                "tenant-a",
                ("memory:read", "ops:admin"),
            ),
            "memory_admin_a": _seed_principal(
                db_path,
                "ide-memory-admin-a",
                "tenant-a",
                ("memory:read", "memory:admin"),
            ),
            "writer_b": _seed_principal(
                db_path,
                "ide-writer-b",
                "tenant-b",
                ("memory:read", "memory:write", "memory:delete"),
            ),
        }

        server = APIServer(
            db_path=db_path,
            agent_id="ide-contract-test",
            host="127.0.0.1",
            port=0,
            token="",
            auth_mode="closed",
        )
        port = int(server.server_address[1])
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base_url = f"http://127.0.0.1:{port}"
        try:
            yield base_url, db_path, mem_dir, tokens
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
            connection_pool.clear()
            for key, old_val in prev_env.items():
                if old_val is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = old_val


def test_percent_encoded_memory_routes_and_outdated_contract() -> None:
    """W-001/IDE-004/IDE-002: encoded category/slug IDs work across CRUD, supersede, restore, outdated."""
    with _live_api_server() as (base_url, _db_path, mem_dir, tokens):
        token = tokens["writer_a"]
        status, created = _http_json(
            base_url,
            "POST",
            "/api/v1/memories",
            body={
                "content": "Encoded note initial body",
                "category": "lessons",
                "title_slug": "encoded-contract-note",
                "tags": ["contract"],
                "metadata": {"source": "ide-contract-test"},
            },
            token=token,
        )
        assert status in (200, 201), created
        note_id = created["id"]
        assert "/" in note_id
        _drain_journal(mem_dir)
        encoded = urllib.parse.quote(note_id, safe="")
        assert "%2F" in encoded

        # Unauthenticated request fails closed under closed auth mode
        unauth_status, _ = _http_json(base_url, "GET", f"/api/v1/memories/{encoded}")
        assert unauth_status == 401

        # GET
        status, fetched = _http_json(base_url, "GET", f"/api/v1/memories/{encoded}", token=token)
        assert status == 200, fetched
        assert fetched["id"] == note_id
        assert "Encoded note initial body" in fetched["content"]

        # PUT
        status, updated = _http_json(
            base_url,
            "PUT",
            f"/api/v1/memories/{encoded}",
            body={"content": "Encoded note updated via PUT"},
            token=token,
        )
        assert status == 200, updated

        # PATCH
        status, patched = _http_json(
            base_url,
            "PATCH",
            f"/api/v1/memories/{encoded}",
            body={"content": "Encoded note updated via PATCH"},
            token=token,
        )
        assert status == 200, patched

        # POST /api/v1/memories/{id}/outdated (IDE-002 / W-006)
        status, bad_outdated = _http_json(
            base_url,
            "POST",
            f"/api/v1/memories/{encoded}/outdated",
            body={"reason": 123},
            token=token,
        )
        assert status == 400, bad_outdated

        status, outdated = _http_json(
            base_url,
            "POST",
            f"/api/v1/memories/{encoded}/outdated",
            body={"reason": "Replaced by newer guidance"},
            token=token,
        )
        assert status == 200, outdated
        assert outdated["ok"] is True
        assert outdated["outdated"] is True
        assert outdated["note_id"] == note_id

        status, after_outdated = _http_json(base_url, "GET", f"/api/v1/memories/{encoded}", token=token)
        assert status == 200, after_outdated
        assert after_outdated["metadata"]["outdated"] is True
        assert after_outdated["metadata"]["outdated_reason"] == "Replaced by newer guidance"

        # POST /api/v1/memories/{id}/supersede
        status, replacement = _http_json(
            base_url,
            "POST",
            "/api/v1/memories",
            body={
                "content": "Replacement contract note",
                "category": "lessons",
                "title_slug": "encoded-contract-replacement",
            },
            token=token,
        )
        assert status in (200, 201), replacement
        _drain_journal(mem_dir)
        status, superseded = _http_json(
            base_url,
            "POST",
            f"/api/v1/memories/{encoded}/supersede",
            body={"superseded_by": replacement["id"], "rationale": "Superseded in contract test"},
            token=token,
        )
        assert status == 200, superseded

        # DELETE + restore
        status, deleted = _http_json(base_url, "DELETE", f"/api/v1/memories/{encoded}", token=token)
        assert status == 200, deleted
        status, restored = _http_json(
            base_url,
            "POST",
            f"/api/v1/memories/{encoded}/restore",
            body={},
            token=token,
        )
        assert status == 200, restored

        # Traversal and null-byte payloads are rejected with 400
        for bad_id in ("..%2Fetc%2Fpasswd", "lessons%2F..%2Fsecret", "lessons%2Ffoo%00bar"):
            bad_status, _ = _http_json(base_url, "GET", f"/api/v1/memories/{bad_id}", token=token)
            assert bad_status == 400, f"Expected 400 for {bad_id}, got {bad_status}"


def test_belief_pin_and_unpin_contract() -> None:
    """IDE-009 / F-048: POST /api/v1/beliefs/{id}/pin honors pinned=true and pinned=false."""
    with _live_api_server() as (base_url, db_path, mem_dir, tokens):
        token = tokens["writer_a"]
        status, created = _http_json(
            base_url,
            "POST",
            "/api/v1/memories",
            body={
                "content": "Pin contract memory belief",
                "category": "belief",
                "title_slug": "pin-contract-belief",
            },
            token=token,
        )
        assert status in (200, 201), created
        note_id = created["id"]
        _drain_journal(mem_dir)
        encoded_note = urllib.parse.quote(note_id, safe="")

        # Invalid non-boolean pinned rejected
        bad_status, _ = _http_json(
            base_url,
            "POST",
            f"/api/v1/beliefs/{encoded_note}/pin",
            body={"pinned": "yes"},
            token=token,
        )
        assert bad_status == 400

        # Memory-backed belief pin then unpin
        status, pinned_resp = _http_json(
            base_url,
            "POST",
            f"/api/v1/beliefs/{encoded_note}/pin",
            body={"pinned": True},
            token=token,
        )
        assert status == 200, pinned_resp
        assert pinned_resp.get("pinned") is True or pinned_resp.get("belief", {}).get("pinned") is True

        status, unpinned_resp = _http_json(
            base_url,
            "POST",
            f"/api/v1/beliefs/{encoded_note}/pin",
            body={"pinned": False},
            token=token,
        )
        assert status == 200, unpinned_resp
        assert unpinned_resp.get("pinned") is False or unpinned_resp.get("belief", {}).get("pinned") is False

        with sqlite3.connect(str(db_path)) as conn:
            row = conn.execute(
                "SELECT pinned, metadata FROM memories WHERE id = ? AND tenant_id = 'tenant-a'",
                (note_id,),
            ).fetchone()
            assert row is not None
            assert row[0] == 0
            assert json.loads(row[1]).get("pinned") is False

        # belief_assertions row pin then unpin
        now = time.time()
        with sqlite3.connect(str(db_path)) as conn:
            cur = conn.execute(
                "INSERT INTO belief_assertions "
                "(memory_id, belief_status, confidence, epistemic_source, content, "
                "pinned, created_at, updated_at, tenant_id) "
                "VALUES (?, 'active', 0.7, 'agent', 'Assertion pin contract', 0, ?, ?, 'tenant-a')",
                (note_id, now, now),
            )
            assertion_id = cur.lastrowid
            conn.commit()

        status, ba_pin = _http_json(
            base_url,
            "POST",
            f"/api/v1/beliefs/{assertion_id}/pin",
            body={"pinned": True},
            token=token,
        )
        assert status == 200, ba_pin

        with sqlite3.connect(str(db_path)) as conn:
            ba_pinned = conn.execute(
                "SELECT pinned FROM belief_assertions WHERE id = ? AND tenant_id = 'tenant-a'",
                (assertion_id,),
            ).fetchone()
            assert ba_pinned is not None and ba_pinned[0] == 1

        status, ba_unpin = _http_json(
            base_url,
            "POST",
            f"/api/v1/beliefs/{assertion_id}/pin",
            body={"pinned": False},
            token=token,
        )
        assert status == 200, ba_unpin

        with sqlite3.connect(str(db_path)) as conn:
            ba_after = conn.execute(
                "SELECT pinned FROM belief_assertions WHERE id = ? AND tenant_id = 'tenant-a'",
                (assertion_id,),
            ).fetchone()
            assert ba_after is not None and ba_after[0] == 0


def test_memory_note_patch_updates_content_metadata_md_and_tenant_scope() -> None:
    """IDE-001 / W-005: patch persists content + metadata through save_memory and .md, tenant-scoped."""
    with _live_api_server() as (base_url, db_path, mem_dir, tokens):
        status, created = _http_json(
            base_url,
            "POST",
            "/api/v1/memories",
            body={
                "content": "Original patch content",
                "category": "lessons",
                "title_slug": "patch-contract-note",
                "metadata": {"keep_key": "keep_val"},
            },
            token=tokens["writer_a"],
        )
        assert status in (200, 201), created
        note_id = created["id"]
        _drain_journal(mem_dir)

        # Patch both content and metadata via memory_note MCP verb (real tenant context)
        with temporary_agent_context("ide-writer-a", principal_id="ide-writer-a", tenant_id="tenant-a"):
            patch_res = memory_note(
                note_id=note_id,
                action="patch",
                content="Updated patch content body",
                rationale="Contract test patch",
                tenant_id="tenant-a",
                metadata={"patched_flag": True},
            )
        assert not patch_res.startswith("Error [") and '"error"' not in patch_res, patch_res
        _drain_journal(mem_dir)

        with sqlite3.connect(str(db_path)) as conn:
            row = conn.execute(
                "SELECT content, metadata, source_file FROM memories WHERE id = ? AND tenant_id = 'tenant-a'",
                (note_id,),
            ).fetchone()
            assert row is not None
            content_db, meta_raw, source_file = row
            assert "Updated patch content body" in content_db
            meta = json.loads(meta_raw)
            assert meta["keep_key"] == "keep_val"
            assert meta["patched_flag"] is True

        md_path = mem_dir / source_file
        assert md_path.is_file(), f"Expected markdown source of truth at {md_path}"
        md_text = md_path.read_text(encoding="utf-8")
        assert "Updated patch content body" in md_text

        # Cross-tenant patch must fail with not-found and leave tenant-a intact
        with temporary_agent_context("ide-writer-b", principal_id="ide-writer-b", tenant_id="tenant-b"):
            cross_res = memory_note(
                note_id=note_id,
                action="patch",
                content="Cross-tenant overwrite attempt",
                rationale="Should be rejected",
                tenant_id="tenant-b",
                metadata={"evil": True},
            )
        assert cross_res.startswith("Error [") or '"error"' in cross_res, cross_res

        # Combining content/metadata with additions/deletions must return INVALID_PARAMS (S1-P2-6)
        with temporary_agent_context("ide-writer-a", principal_id="ide-writer-a", tenant_id="tenant-a"):
            combo_content_res = memory_note(
                note_id=note_id,
                action="patch",
                content="Conflicting body",
                additions=["extra line"],
                rationale="Invalid combo check",
                tenant_id="tenant-a",
            )
            combo_meta_res = memory_note(
                note_id=note_id,
                action="patch",
                deletions=["old line"],
                rationale="Invalid meta combo check",
                tenant_id="tenant-a",
                metadata={"k": "v"},
            )
        assert "INVALID_PARAMS" in combo_content_res, combo_content_res
        assert "INVALID_PARAMS" in combo_meta_res, combo_meta_res

        with sqlite3.connect(str(db_path)) as conn:
            row_after = conn.execute(
                "SELECT content, metadata FROM memories WHERE id = ? AND tenant_id = 'tenant-a'",
                (note_id,),
            ).fetchone()
            assert row_after is not None
            assert "Cross-tenant overwrite attempt" not in row_after[0]
            assert "evil" not in json.loads(row_after[1])


def test_tools_call_enforces_core_plus_fp015_allowlist_and_contradictions_empty() -> None:
    """IDE-003 / IDE-006 / FP-015 / SEC-007: /api/v1/tools/call gates tools strictly."""
    # Direct MCP safety check with empty args does not raise TypeError
    assert memory_check_contradictions() == "No contradictions found."
    assert memory_check_contradictions(content="") == "No contradictions found."

    with _live_api_server() as (base_url, _db_path, _mem_dir, tokens):
        reader_token = tokens["reader_a"]
        admin_token = tokens["admin_a"]
        ops_admin_token = tokens["ops_admin_a"]
        memory_admin_token = tokens["memory_admin_a"]

        # CORE tool permitted for memory:read principal
        status, core_res = _http_json(
            base_url,
            "POST",
            "/api/v1/tools/call",
            body={"tool": "memory_health_check", "arguments": {}},
            token=reader_token,
        )
        assert status == 200, core_res

        # Non-admin principal denied on all 4 FP-015 IDE admin allowlist tools
        for admin_tool in sorted(IDE_BRIDGE_ADMIN_ALLOWLIST):
            deny_status, _ = _http_json(
                base_url,
                "POST",
                "/api/v1/tools/call",
                body={"tool": admin_tool, "arguments": {}},
                token=reader_token,
            )
            assert deny_status == 403, f"Expected 403 for non-admin calling {admin_tool}, got {deny_status}"

        # S1-P2-6: All 4 FP-015 tools verified positively with role-specific principals
        # memory_check_contradictions: permitted for BOTH ops:admin and memory:admin
        for role_label, tok in (("ops:admin", ops_admin_token), ("memory:admin", memory_admin_token)):
            status, contra_res = _http_json(
                base_url,
                "POST",
                "/api/v1/tools/call",
                body={"tool": "memory_check_contradictions", "arguments": {}},
                token=tok,
            )
            assert status == 200, f"{role_label} failed memory_check_contradictions: {contra_res}"
            assert "No contradictions found." in json.dumps(contra_res)

        # memory_graph_traverse: permitted for BOTH ops:admin and memory:admin
        for role_label, tok in (("ops:admin", ops_admin_token), ("memory:admin", memory_admin_token)):
            status, trav_res = _http_json(
                base_url,
                "POST",
                "/api/v1/tools/call",
                body={"tool": "memory_graph_traverse", "arguments": {"start": "nonexistent"}},
                token=tok,
            )
            assert status == 200, f"{role_label} failed memory_graph_traverse: {status} {trav_res}"

        # memory_maintenance: requires ops:admin (memory:admin must be denied 403)
        status, maint_denied = _http_json(
            base_url,
            "POST",
            "/api/v1/tools/call",
            body={"tool": "memory_maintenance", "arguments": {"operation": "memory_stats"}},
            token=memory_admin_token,
        )
        assert status == 403, f"Expected 403 for memory:admin calling memory_maintenance, got {status}: {maint_denied}"
        status, maint_ok = _http_json(
            base_url,
            "POST",
            "/api/v1/tools/call",
            body={"tool": "memory_maintenance", "arguments": {"operation": "memory_stats"}},
            token=ops_admin_token,
        )
        assert status == 200, f"ops:admin failed memory_maintenance: {status} {maint_ok}"

        # Non-allowlisted ADMIN tools and DEPRECATED tools are blocked with 403 even for admin
        blocked_tools = ("memory_gdpr_erase", "memory_rotate_key", "memory_audit_query") + tuple(
            tool_registry.DEPRECATED
        )
        for blocked in blocked_tools:
            status, payload = _http_json(
                base_url,
                "POST",
                "/api/v1/tools/call",
                body={"tool": blocked, "arguments": {}},
                token=admin_token,
            )
            assert status == 403, f"Expected 403 for {blocked}, got {status}: {payload}"

        # Unknown memory_* tool returns 404; invalid name returns 400
        unk_status, _ = _http_json(
            base_url,
            "POST",
            "/api/v1/tools/call",
            body={"tool": "memory_does_not_exist_xyz", "arguments": {}},
            token=admin_token,
        )
        assert unk_status == 404
        inv_status, _ = _http_json(
            base_url,
            "POST",
            "/api/v1/tools/call",
            body={"tool": "os_system", "arguments": {}},
            token=admin_token,
        )
        assert inv_status == 400

        # Ensure allowlist matches tool_registry and api_server SSOT (S1-P2-2)
        assert IDE_BRIDGE_CORE_TOOLS.issubset(set(tool_registry.CORE_TOOLS))
        assert IDE_BRIDGE_ADMIN_ALLOWLIST.issubset(set(tool_registry.ADMIN_TOOLS))
        assert IDE_BRIDGE_ADMIN_ALLOWLIST == _IDE_ADMIN_TOOL_ALLOWLIST


def test_memory_compact_fp015_requires_ops_admin() -> None:
    """S1-P2-6: memory_compact requires ops:admin (memory:admin denied 403).

    Runs in its own isolated temp server because mcp_surface/mcp_rebuild.py's
    memory_compact currently invokes rebuild_index.py even when dry_run=True,
    replacing the temp SQLite file inode.
    """
    with _live_api_server() as (base_url, _db_path, _mem_dir, tokens):
        status, compact_denied = _http_json(
            base_url,
            "POST",
            "/api/v1/tools/call",
            body={"tool": "memory_compact", "arguments": {"dry_run": True}},
            token=tokens["memory_admin_a"],
        )
        assert status == 403, f"Expected 403 for memory:admin calling memory_compact, got {status}: {compact_denied}"

        status, compact_ok = _http_json(
            base_url,
            "POST",
            "/api/v1/tools/call",
            body={"tool": "memory_compact", "arguments": {"dry_run": True}},
            token=tokens["ops_admin_a"],
        )
        assert status == 200, f"ops:admin failed memory_compact: {status} {compact_ok}"


def test_readonly_ide_parity_and_ts_sdk_drift_guards() -> None:
    """IDE-007 / IDE-008 / DEP-008: read-only guards pass cleanly and catch simulated drift."""
    had_tool_names = IDE_TOOL_NAMES_PATH.is_file()
    before_bytes = IDE_TOOL_NAMES_PATH.read_bytes() if had_tool_names else None
    before_mtime = IDE_TOOL_NAMES_PATH.stat().st_mtime_ns if had_tool_names else None
    before_hash = hashlib.sha256(before_bytes).hexdigest() if before_bytes is not None else None

    gen_check = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "gen_ide_memory_tools.py"), "--check"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    assert gen_check.returncode == 0, gen_check.stderr or gen_check.stdout

    sdk_check = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "check_ts_sdk_drift.py")],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    assert sdk_check.returncode == 0, sdk_check.stderr or sdk_check.stdout

    if had_tool_names:
        after_bytes = IDE_TOOL_NAMES_PATH.read_bytes()
        after_mtime = IDE_TOOL_NAMES_PATH.stat().st_mtime_ns
        assert hashlib.sha256(after_bytes).hexdigest() == before_hash
        assert after_mtime == before_mtime

    # Negative control: drifted toolNames.ts must fail read-only parity check
    with tempfile.TemporaryDirectory() as tmpdir:
        drifted = Path(tmpdir) / "toolNames.ts"
        drifted.write_text("export const CORE_TOOL_NAMES = [] as const;\n", encoding="utf-8")
        ok, msg = check_ide_parity(ts_path=drifted)
        assert ok is False
        assert "drifted" in msg

    # Negative control: ide/packages present with missing toolNames.ts must fail closed (S1-P2-2)
    import scripts.gen_ide_memory_tools as gimt

    with tempfile.TemporaryDirectory() as tmpdir:
        fake_root = Path(tmpdir)
        (fake_root / "ide" / "packages").mkdir(parents=True)
        missing_ts = fake_root / "ide" / "packages" / "memory-bridge" / "src" / "__generated__" / "toolNames.ts"
        orig_root, orig_ts = gimt.REPO_ROOT, gimt.IDE_TOOL_NAMES_PATH
        try:
            gimt.REPO_ROOT = fake_root
            gimt.IDE_TOOL_NAMES_PATH = missing_ts
            ok_missing, msg_missing = gimt.check_ide_parity()
        finally:
            gimt.REPO_ROOT = orig_root
            gimt.IDE_TOOL_NAMES_PATH = orig_ts
        assert ok_missing is False
        assert "missing" in msg_missing.lower()

    # Package version parity & kernel decoupling (DEP-008)
    versions_ok, versions_msg = check_package_versions(REPO_ROOT)
    assert versions_ok is True, versions_msg

    pyproject_ver = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    root_pkg = json.loads((REPO_ROOT / "package.json").read_text(encoding="utf-8"))
    sdk_pkg = json.loads((REPO_ROOT / "ts-sdk" / "package.json").read_text(encoding="utf-8"))
    assert root_pkg["version"] == pyproject_ver
    assert sdk_pkg["version"] == pyproject_ver
    for script_name, script_cmd in root_pkg["scripts"].items():
        assert "pnpm --dir ide" not in script_cmd, (
            f"Root package.json script '{script_name}' must not couple directly to ide/: {script_cmd}"
        )
