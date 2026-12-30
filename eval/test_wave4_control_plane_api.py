"""Wave 4 Lane A tests: Typed Control-Plane REST API & Red-Team Vectors 1-8.

Covers:
  - All 34 new/aliased control-plane routes + 4 enhanced existing routes
  - AuthN (401), RBAC AuthZ (403 + required_permission), Tenant isolation (403/404)
  - All 8 HTTP-layer Red-Team Spec Hostile Input Vectors (non-vacuous assertions)
  - Hard guardrails: infra/api_server.py <= 1,500 lines
  - DP-6 backup restore pre-restore snapshot + GDPR tombstone replay
  - Saga merge + legal hold conflict (409) + audit entries
  - Secret redaction + zero raw float32 BLOBs + zero host db_path leakage
"""

from __future__ import annotations

import http.client
import json
import os
import sqlite3
import struct
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from infra.api_server import APIServer
from infra.authlib_sso import sign_token
from infra.db import open_db


def _make_principal_jwt(conn: sqlite3.Connection, principal_id: str, tenant_id: str) -> str:
    sub = f"sub-{principal_id}"
    conn.execute(
        "INSERT OR REPLACE INTO principal_identities (principal_id, provider, external_sub, tenant_id, created_at) "
        "VALUES (?, 'oidc', ?, ?, datetime('now'))",
        (principal_id, sub, tenant_id),
    )
    conn.commit()
    token, _kid = sign_token(
        conn,
        {"sub": sub, "provider": "oidc", "tenant_id": tenant_id},
        expires_in=3600,
    )
    return token


def _seed_rbac(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT OR IGNORE INTO principals (id, kind, display_name, tenant_id) VALUES ('admin_a', 'user', 'Admin A', 'alpha')")
    conn.execute("INSERT OR IGNORE INTO principals (id, kind, display_name, tenant_id) VALUES ('reader_a', 'user', 'Reader A', 'alpha')")
    conn.execute("INSERT OR IGNORE INTO principals (id, kind, display_name, tenant_id) VALUES ('audit_only_a', 'user', 'Audit Only A', 'alpha')")
    conn.execute("INSERT OR IGNORE INTO principals (id, kind, display_name, tenant_id) VALUES ('admin_b', 'user', 'Admin B', 'beta')")
    conn.execute("INSERT OR IGNORE INTO principals (id, kind, display_name, tenant_id) VALUES ('global_adm', 'user', 'Global Admin', 'global')")

    conn.execute("INSERT OR IGNORE INTO roles (id, name, tenant_id) VALUES ('r_admin_a', 'Alpha Admin', 'alpha')")
    conn.execute("INSERT OR IGNORE INTO roles (id, name, tenant_id) VALUES ('r_reader_a', 'Alpha Reader', 'alpha')")
    conn.execute("INSERT OR IGNORE INTO roles (id, name, tenant_id) VALUES ('r_audit_only_a', 'Alpha Audit Reader', 'alpha')")
    conn.execute("INSERT OR IGNORE INTO roles (id, name, tenant_id) VALUES ('r_admin_b', 'Beta Admin', 'beta')")
    row_g = conn.execute("SELECT id FROM roles WHERE name = 'ops:admin' AND tenant_id = 'global' LIMIT 1").fetchone()
    if row_g is not None:
        global_role_id = str(row_g[0])
    else:
        global_role_id = "r_global_adm"
        conn.execute("INSERT OR IGNORE INTO roles (id, name, tenant_id) VALUES (?, 'ops:admin', 'global')", (global_role_id,))

    for rid in ("r_admin_a", "r_admin_b", global_role_id):
        for res in ("ops", "memory", "audit", "compliance", "gdpr", "coordination", "gdpr-erase"):
            for act in ("read", "write", "delete", "admin", "export", "compliance"):
                conn.execute(
                    "INSERT OR IGNORE INTO policies (role_id, resource, action, effect) VALUES (?, ?, ?, 'allow')",
                    (rid, res, act),
                )
    conn.execute("INSERT OR IGNORE INTO policies (role_id, resource, action, effect) VALUES ('r_reader_a', 'memory', 'read', 'allow')")
    conn.execute("INSERT OR IGNORE INTO policies (role_id, resource, action, effect) VALUES ('r_audit_only_a', 'audit', 'read', 'allow')")

    conn.execute("INSERT OR IGNORE INTO role_bindings (principal_id, role_id) VALUES ('admin_a', 'r_admin_a')")
    conn.execute("INSERT OR IGNORE INTO role_bindings (principal_id, role_id) VALUES ('reader_a', 'r_reader_a')")
    conn.execute("INSERT OR IGNORE INTO role_bindings (principal_id, role_id) VALUES ('audit_only_a', 'r_audit_only_a')")
    conn.execute("INSERT OR IGNORE INTO role_bindings (principal_id, role_id) VALUES ('admin_b', 'r_admin_b')")
    conn.execute("INSERT OR IGNORE INTO role_bindings (principal_id, role_id) VALUES ('global_adm', ?)", (global_role_id,))

    conn.execute(
        "INSERT OR IGNORE INTO acl_overrides (principal_id, resource_id, action, effect) VALUES ('reader_a', 'mem-secret', 'read', 'deny')"
    )
    conn.commit()


def _seed_corpus(conn: sqlite3.Connection) -> None:
    now_iso = "2026-12-01T00:00:00Z"
    now_ts = time.time()
    # Memories across alpha & beta
    rows = [
        ("lessons/alpha-one", "Alpha secret architecture note about SQLite indexing.", "lessons/alpha-one.md", '["alpha","sqlite"]', now_iso, now_iso, now_iso, 0, 4, "alpha", "warm", "sub-alice"),
        ("lessons/alpha-two", "Alpha duplicate architecture note about SQLite indexing.", "lessons/alpha-two.md", '["alpha","dup"]', now_iso, now_iso, now_iso, 0, 3, "alpha", "hot", "sub-alice"),
        ("lessons/alpha-dup-b", "Alpha same content prefix for near duplicate quality detection check.", "lessons/alpha-dup-b.md", '["dup"]', now_iso, now_iso, now_iso, 0, 2, "alpha", "warm", "sub-bob"),
        ("lessons/alpha-dup-c", "Alpha same content prefix for near duplicate quality detection check.", "lessons/alpha-dup-c.md", '["dup"]', now_iso, now_iso, now_iso, 0, 2, "alpha", "warm", "sub-bob"),
        ("lessons/alpha-held", "Alpha legal hold protected note.", "lessons/alpha-held.md", '["hold"]', now_iso, now_iso, now_iso, 0, 5, "alpha", "warm", "sub-hold"),
        ("lessons/beta-only", "Beta private confidential record should never leak to alpha.", "lessons/beta-only.md", '["beta"]', now_iso, now_iso, now_iso, 0, 5, "beta", "warm", "sub-beta"),
    ]
    cols = {r[1] for r in conn.execute("PRAGMA table_info(memories)").fetchall()}
    for mid, content, src, tags, ca, ua, oa, pinned, imp, tid, tier, sub in rows:
        data: dict[str, Any] = {
            "id": mid,
            "content": content,
            "source_file": src,
            "tags": tags,
            "created_at": ca,
            "updated_at": ua,
            "observed_at": oa,
            "pinned": pinned,
            "importance": imp,
            "tenant_id": tid,
        }
        if "tier" in cols:
            data["tier"] = tier
        if "category" in cols:
            data["category"] = "lessons"
        if "data_subject_sub" in cols:
            data["data_subject_sub"] = sub
        ph = ",".join("?" * len(data))
        conn.execute(f"INSERT OR REPLACE INTO memories ({','.join(data.keys())}) VALUES ({ph})", tuple(data.values()))

    # Legal hold on sub-hold (covers lessons/alpha-held) using real migrations/093 schema
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gdpr_legal_holds'").fetchone():
        from infra.gdpr import place_legal_hold

        place_legal_hold(
            conn,
            data_subject_sub="sub-hold",
            reason="litigation",
            tenant_id="alpha",
            created_by="admin_a",
        )

    # Embeddings (raw float32 BLOBs — must NEVER appear in API responses)
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_embeddings'").fetchone():
        for i, mid in enumerate(("lessons/alpha-one", "lessons/alpha-two", "lessons/alpha-dup-b")):
            vec = [float(i + 1), float(i * 2 - 1), 0.5, -0.25]
            blob = struct.pack("<4f", *vec)
            conn.execute(
                "INSERT OR REPLACE INTO memory_embeddings (memory_id, content_hash, embedding, model_revision, dim, updated_at) "
                "VALUES (?, ?, ?, 'test-v1', 4, ?)",
                (mid, f"h{i}", blob, now_ts),
            )

    # KG facts
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='kg_facts'").fetchone():
        kf_cols = {r[1] for r in conn.execute("PRAGMA table_info(kg_facts)").fetchall()}
        if "tenant_id" in kf_cols:
            conn.execute(
                "INSERT INTO kg_facts (subject, predicate, object, confidence, first_seen, last_seen, source_memory, tenant_id) "
                "VALUES ('Alpha', 'uses', 'SQLite', 0.95, ?, ?, 'lessons/alpha-one', 'alpha')",
                (now_ts - 100, now_ts),
            )
            conn.execute(
                "INSERT INTO kg_facts (subject, predicate, object, confidence, first_seen, last_seen, source_memory, tenant_id) "
                "VALUES ('Beta', 'uses', 'Postgres', 0.90, ?, ?, 'lessons/beta-only', 'beta')",
                (now_ts - 100, now_ts),
            )

    # Audit log rows
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_audit_log'").fetchone():
        conn.execute(
            "INSERT INTO memory_audit_log (ts, tool, latency_ms, results_count, error, args, tenant_id) "
            "VALUES (?, 'alpha_tool', 42.0, 3, NULL, '{}', 'alpha')",
            (now_ts - 10,),
        )
        conn.execute(
            "INSERT INTO memory_audit_log (ts, tool, latency_ms, results_count, error, args, tenant_id) "
            "VALUES (?, 'beta_secret_tool', 99.0, 1, 'boom', '{}', 'beta')",
            (now_ts - 5,),
        )

    # Coordination rows
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_registry_crdt'").fetchone():
        conn.execute(
            "INSERT OR REPLACE INTO agent_registry_crdt (agent_id, display_name, namespace, last_seen, tenant_id) "
            "VALUES ('agent-alpha', 'Agent Alpha', 'core', ?, 'alpha')",
            (now_ts,),
        )
        conn.execute(
            "INSERT OR REPLACE INTO agent_registry_crdt (agent_id, display_name, namespace, last_seen, tenant_id) "
            "VALUES ('agent-beta', 'Agent Beta', 'core', ?, 'beta')",
            (now_ts,),
        )
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='system_locks'").fetchone():
        conn.execute(
            "INSERT OR REPLACE INTO system_locks (lock_key, holder_id, acquired_at, expires_at, lease_token) "
            "VALUES ('lock-1', 'agent-alpha', '2026-12-01T00:00:00Z', '2026-12-31T23:59:59Z', 'tok-secret-value')"
        )
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='shared_tasks'").fetchone():
        st_cols = {r[1] for r in conn.execute("PRAGMA table_info(shared_tasks)").fetchall()}
        if "tenant_id" in st_cols:
            conn.execute(
                "INSERT INTO shared_tasks (project_id, task_type, description, assigned_to, status, created_by, created_at, updated_at, tenant_id) "
                "VALUES ('p1', 'sync', 'stale task', 'agent-alpha', 'in_progress', 'admin_a', ?, ?, 'alpha')",
                (now_ts - 1000, now_ts - 1000),
            )
        else:
            conn.execute(
                "INSERT INTO shared_tasks (project_id, task_type, description, assigned_to, status, created_by, created_at, updated_at) "
                "VALUES ('p1', 'sync', 'stale task', 'agent-alpha', 'in_progress', 'admin_a', ?, ?)",
                (now_ts - 1000, now_ts - 1000),
            )
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_messages'").fetchone():
        conn.execute(
            "INSERT INTO agent_messages (from_agent, to_agent, message_type, payload, status, created_at) "
            "VALUES ('agent-alpha', 'admin_a', 'info', 'hello', 'pending', ?)",
            (now_ts,),
        )
    conn.commit()


@pytest.fixture
def cp_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    mem_dir = tmp_path / "memory"
    mem_dir.mkdir(parents=True, exist_ok=True)
    db_path = mem_dir / "memory.db"
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    toml_path = cfg_dir / "memory.toml"
    toml_path.write_text(
        '[server]\napi_token = "' + 'sk-' + 'ant-supersecret123456"\npassword = "hunter2"\n'
        'private_jwk = "jwk-secret"\nsecret = "topsecret"\n\n'
        '[features]\nmemory_write_journal_enabled = true\n',
        encoding="utf-8",
    )
    os.environ["MEMORY_HOME"] = str(tmp_path)
    monkeypatch.setenv("MEMORY_HOME", str(tmp_path))
    monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
    monkeypatch.setenv("MEMORY_API_TOKEN", "w4_static_token_" + "x" * 24)
    monkeypatch.setenv("MEMORY_JWT_SECRET", "w4_jwt_secret_" + "y" * 32)
    monkeypatch.setenv("MEMORY_AUTH_MODE", "closed")
    monkeypatch.setenv("MEMORY_AUDIT_DEAD_LETTER_PATH", str(mem_dir / "audit_sink_dead_letter.jsonl"))

    with open_db(db_path, write=True) as conn:
        _seed_rbac(conn)
        _seed_corpus(conn)
        tokens = {
            "admin_a": _make_principal_jwt(conn, "admin_a", "alpha"),
            "reader_a": _make_principal_jwt(conn, "reader_a", "alpha"),
            "audit_only_a": _make_principal_jwt(conn, "audit_only_a", "alpha"),
            "admin_b": _make_principal_jwt(conn, "admin_b", "beta"),
            "global": _make_principal_jwt(conn, "global_adm", "global"),
            "expired": sign_token(
                conn,
                {"sub": "sub-admin_a", "provider": "oidc", "tenant_id": "alpha"},
                expires_in=-60,
            )[0],
            "unmapped": sign_token(
                conn,
                {"sub": "sub-nobody-mapped", "provider": "oidc", "tenant_id": "alpha"},
                expires_in=3600,
            )[0],
        }

    # Write a tenant-scoped + cross-tenant DLQ entry
    dlq_path = mem_dir / "audit_sink_dead_letter.jsonl"
    dlq_path.write_text(
        json.dumps({"sink": "HttpAuditSink", "error": "timeout", "event": {"tenant_id": "alpha", "tool": "a_ev", "token": "sk-ant-hidden999"}}) + "\n"
        + json.dumps({"sink": "HttpAuditSink", "error": "timeout", "event": {"tenant_id": "beta", "tool": "b_ev"}}) + "\n",
        encoding="utf-8",
    )

    srv = APIServer(
        db_path=db_path,
        agent_id="w4test",
        host="127.0.0.1",
        port=0,
        token="",
        auth_mode="closed",
    )
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()

    def req(
        method: str,
        path: str,
        *,
        body: Any = None,
        token: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, Any, dict[str, str]]:
        conn_http = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        try:
            hdrs: dict[str, str] = {"Accept": "application/json"}
            if token:
                hdrs["Authorization"] = f"Bearer {token}"
            if headers:
                hdrs.update(headers)
            raw = None
            if body is not None:
                raw = json.dumps(body).encode("utf-8")
                hdrs["Content-Type"] = "application/json"
            conn_http.request(method, path, body=raw, headers=hdrs)
            resp = conn_http.getresponse()
            data = resp.read()
            resp_hdrs = {k.lower(): v for k, v in resp.getheaders()}
            ct = resp_hdrs.get("content-type", "")
            if "application/json" in ct:
                parsed: Any = json.loads(data.decode("utf-8"))
            else:
                parsed = data.decode("utf-8", errors="replace")
            return resp.status, parsed, resp_hdrs
        finally:
            conn_http.close()

    with patch("infra.api_control_plane_ops.ControlPlaneOpsMixin._cp_config_path", return_value=toml_path):
        try:
            yield {
                "req": req,
                "tokens": tokens,
                "db_path": db_path,
                "mem_dir": mem_dir,
                "toml_path": toml_path,
                "server": srv,
            }
        finally:
            srv.shutdown()
            srv.server_close()


def test_api_server_line_cap():
    lines = Path("infra/api_server.py").read_text(encoding="utf-8").splitlines()
    assert len(lines) <= 1500, f"infra/api_server.py exceeded 1,500 lines: {len(lines)}"


def test_all_34_routes_happy_path_and_enhanced(cp_env):
    req = cp_env["req"]
    tok = cp_env["tokens"]["admin_a"]

    # 1. observability/summary
    st, data, _ = req("GET", "/api/v1/observability/summary", token=tok)
    assert st == 200 and data["corpus"]["memories_active"] >= 5 and "meta" in data
    assert str(cp_env["db_path"]) not in json.dumps(data)

    # 2. schema/tables
    st, data, _ = req("GET", "/api/v1/schema/tables?names=memories,system_locks", token=tok)
    assert st == 200 and data["tables"]["memories"] is True and data["tables"]["system_locks"] is True

    # 3. memories/{id}/feedback
    st, data, _ = req("POST", "/api/v1/memories/lessons/alpha-one/feedback", body={"signal": "helpful", "query": "sqlite"}, token=tok)
    assert st == 200 and data["ok"] is True

    # 4. memories/quality
    st, data, _ = req("GET", "/api/v1/memories/quality?limit=20", token=tok)
    assert st == 200 and "staleness_buckets" in data and "near_duplicates" in data and data["total"] >= 4

    # 5. memories/merge (positive)
    st, data, _ = req(
        "POST",
        "/api/v1/memories/merge",
        body={"keep_id": "lessons/alpha-one", "merge_ids": ["lessons/alpha-two"], "confirm": True},
        token=tok,
    )
    assert st == 200 and data["ok"] is True and "lessons/alpha-two" in data["merged_ids"]

    # 5b. memories/merge legal hold conflict (409)
    st, data, _ = req(
        "POST",
        "/api/v1/memories/merge",
        body={"keep_id": "lessons/alpha-one", "merge_ids": ["lessons/alpha-held"], "confirm": True},
        token=tok,
    )
    assert st == 409 and data["error"]["code"] == "CONFLICT"

    # 6. kg/facts (+ csv)
    st, data, _ = req("GET", "/api/v1/kg/facts?min_confidence=0.5&limit=10", token=tok)
    assert st == 200 and data["total"] == 1 and data["items"][0]["subject"] == "Alpha"
    st, csv_body, hdrs = req("GET", "/api/v1/kg/facts?format=csv", token=tok)
    assert st == 200 and "text/csv" in hdrs["content-type"] and "Alpha" in csv_body

    # 7. kg/embeddings-2d
    st, data, _ = req("GET", "/api/v1/kg/embeddings-2d?limit=100", token=tok)
    assert st == 200 and isinstance(data["items"], list)
    assert "embedding" not in json.dumps(data) and "blob" not in json.dumps(data).lower()

    # 8. compliance/gdpr/subjects
    st, data, _ = req("GET", "/api/v1/compliance/gdpr/subjects?limit=10", token=tok)
    assert st == 200 and any(r["data_subject_sub"] == "sub-alice" for r in data["items"])

    # 9. compliance/drift
    st, data, _ = req("GET", "/api/v1/compliance/drift", token=tok)
    assert st == 200 and "has_drift" in data and "entries" in data

    # 10. compliance/policy-hash
    st, data, _ = req("GET", "/api/v1/compliance/policy-hash", token=tok)
    assert st == 200 and "meta" in data

    # 11-16. rbac & acl reads
    for path in (
        "/api/v1/rbac/principals",
        "/api/v1/rbac/roles",
        "/api/v1/rbac/policies",
        "/api/v1/rbac/bindings",
        "/api/v1/rbac/matrix",
        "/api/v1/acl/rules",
    ):
        st, data, _ = req("GET", path, token=tok)
        assert st == 200, f"{path} failed: {st} {data}"
        assert "items" in data and "total" in data

    # RBAC create role fix (NOT NULL name + audit)
    st, data, _ = req("POST", "/api/v1/rbac/roles", body={"id": "r_custom_a", "name": "Custom A"}, token=tok)
    assert st == 200 and data["id"] == "r_custom_a" and data["name"] == "Custom A"
    st, _, _ = req("POST", "/api/v1/rbac/roles", body={"id": "r_bad_bool", "name": True}, token=tok)
    assert st == 400

    # 17-20. audit sinks, dead-letter, replay, verify-chain
    st, data, _ = req("GET", "/api/v1/audit/sinks", token=tok)
    assert st == 200 and "sinks" in data and "drop_counters" in data

    st, data, _ = req("GET", "/api/v1/audit/dead-letter", token=tok)
    assert st == 200 and data["total"] == 1 and data["items"][0]["event"]["tool"] == "a_ev"
    assert "sk-ant-hidden999" not in json.dumps(data)

    st, data, _ = req("POST", "/api/v1/audit/dead-letter/replay", body={"max_events": 10, "dry_run": True}, token=tok)
    assert st == 200

    st, data, _ = req("GET", "/api/v1/audit/verify-chain", token=tok)
    assert st == 200

    # 21-22. operations/jobs & enqueue (host-global enqueue requires global admin)
    tok_g = cp_env["tokens"]["global"]
    st, data, _ = req("GET", "/api/v1/operations/jobs?limit=20", token=tok_g)
    assert st == 200 and data["total"] > 0
    assert "task_type" in data["items"][0] and "pending_count" in data["items"][0] and "attempts" in data["items"][0]
    job_name = data["items"][0]["name"]
    st, enq, _ = req("POST", f"/api/v1/operations/jobs/{job_name}/enqueue", body={"params": {}}, token=tok_g)
    assert st == 202 and enq["status"] == "enqueued" and "task_type" in enq

    # 23-26. backups create / list / validate / restore (host-global requires global admin)
    st, bk, _ = req("POST", "/api/v1/operations/backups", body={"label": "w4test"}, token=tok_g)
    assert st == 201 and bk["id"].endswith(".enc")
    backup_id = bk["id"]

    st, blist, _ = req("GET", "/api/v1/operations/backups", token=tok_g)
    assert st == 200 and any(x["id"] == backup_id for x in blist["items"])

    st, bval, _ = req("POST", f"/api/v1/operations/backups/{backup_id}/validate", token=tok_g)
    assert st == 200 and bval["valid"] is True

    # Restore requires confirm:true + matching confirm_id
    st, _, _ = req("POST", f"/api/v1/operations/backups/{backup_id}/restore", body={"confirm": False, "confirm_id": backup_id}, token=tok_g)
    assert st == 400
    st, bres, _ = req(
        "POST",
        f"/api/v1/operations/backups/{backup_id}/restore",
        body={"confirm": True, "confirm_id": backup_id},
        token=tok_g,
    )
    assert st == 200 and bres["status"] == "restored" and bres["pre_restore_snapshot"]

    # 27-32. coordination endpoints + reclaim (locks requires global admin)
    for sub in ("agents", "tasks", "messages", "audit"):
        st, data, _ = req("GET", f"/api/v1/coordination/{sub}", token=tok)
        assert st == 200, f"coordination/{sub} failed: {st} {data}"
        assert "items" in data and "total" in data
    st, data, _ = req("GET", "/api/v1/coordination/locks", token=tok_g)
    assert st == 200 and data["total"] >= 1 and "<REDACTED>" in json.dumps(data)  # lease_token redacted!

    st, data, _ = req("POST", "/api/v1/coordination/tasks/reclaim", body={"stale_seconds": 60}, token=tok)
    assert st == 200 and data["reclaimed"] >= 1

    # 33-34. config get + flags patch (host-global requires global admin)
    st, cfg, _ = req("GET", "/api/v1/config", token=tok_g)
    assert st == 200
    raw_cfg = json.dumps(cfg)
    for secret in ("sk-" + "ant-supersecret123456", "hunter2", "jwk-secret", "topsecret"):
        assert secret not in raw_cfg, f"Secret leaked in /api/v1/config: {secret}"
    assert cfg["config"]["server"]["api_token"] == "<REDACTED>"

    st, _, _ = req("PATCH", "/api/v1/config/flags", body={"flags": {"NONEXISTENT_FLAG_XYZ": True}}, token=tok_g)
    assert st == 400
    st, _, _ = req("PATCH", "/api/v1/config/flags", body={"flags": {"api_token": "evil"}}, token=tok_g)
    assert st == 400

    # Enhanced existing routes preserve legacy keys + add universal envelope
    st, mems, _ = req("GET", "/api/v1/memories?limit=10", token=tok)
    assert st == 200 and "memories" in mems and "items" in mems and "total" in mems and "meta" in mems

    st, created, _ = req("POST", "/api/v1/memories", body={"content": "Tier test note", "tier": "cold", "importance": 4}, token=tok)
    assert st == 201 and created["status"] == "success"
    cid = created["id"]
    st, upd, _ = req("PATCH", f"/api/v1/memories/{cid}", body={"tier": "hot", "importance": 5}, token=tok)
    assert st == 200 and upd["status"] == "updated"

    st, aud, _ = req("GET", "/api/v1/audit/logs?limit=10", token=tok)
    assert st == 200 and "logs" in aud and "count" in aud and "items" in aud and "total" in aud


def test_redteam_vectors_1_to_8(cp_env):
    req = cp_env["req"]
    tok_a = cp_env["tokens"]["admin_a"]
    tok_b = cp_env["tokens"]["admin_b"]
    reader_a = cp_env["tokens"]["reader_a"]

    # Vector 1: SQLi via sort, q, tool
    st, data, _ = req("GET", "/api/v1/audit/logs?sort=ts;DROP+TABLE+memories--", token=tok_a)
    assert st == 400 and data["error"]["code"] == "INVALID_SORT_FIELD"
    st, data, _ = req("GET", "/api/v1/memories?q=a%27+OR+1=1--", token=tok_a)
    assert st == 200 and data["total"] == 0
    # Positive precondition: normal row is findable
    st, data, _ = req("GET", "/api/v1/memories?q=SQLite", token=tok_a)
    assert st == 200 and data["total"] >= 1

    # Vector 2: /api/v1/query bypass suite + Deprecation header
    for bad_sql in (
        "SELECT * FROM memories_fts_content",
        "SELECT * FROM sqlite_master",
        "SELECT * FROM pragma_table_info('memories')",
        "UPDATE shared_tasks SET status='pending'",
        "SELECT * FROM memories; DROP TABLE memories",
    ):
        st, _, hdrs = req("POST", "/api/v1/query", body={"sql": bad_sql}, token=tok_a)
        assert st in (400, 403), f"Expected 400/403 for {bad_sql}, got {st}"
        assert hdrs.get("deprecation") == "true"
        assert "299" in hdrs.get("warning", "")
    # bool in params rejected
    st, _, hdrs = req("POST", "/api/v1/query", body={"sql": "SELECT id FROM memories WHERE pinned = ?", "params": [True]}, token=tok_a)
    assert st == 400 and hdrs.get("deprecation") == "true"

    # Vector 3: Cross-tenant IDOR & override forgery (positive check: beta data exists for beta)
    st, b_mem, _ = req("GET", "/api/v1/memories?q=confidential", token=tok_b)
    assert st == 200 and b_mem["total"] == 1
    for path in (
        "/api/v1/audit/logs?tenant_id=beta",
        "/api/v1/rbac/principals?tenant_id=beta",
        "/api/v1/memories?tenant_id=beta",
    ):
        st, data, _ = req("GET", path, token=tok_a)
        assert st == 403 and "beta_secret_tool" not in json.dumps(data)
    st, _, _ = req("PATCH", "/api/v1/memories/lessons/beta-only", body={"importance": 1}, token=tok_a)
    assert st == 404
    st, _, _ = req("POST", "/api/v1/memories/lessons/beta-only/feedback", body={"signal": "helpful"}, token=tok_a)
    assert st == 404

    # Vector 4: Python bool and "true"/"false" for int injection
    st, data, _ = req("POST", "/api/v1/memories", body={"content": "x", "importance": True}, token=tok_a)
    assert st == 400 and data["code"] == "INVALID_PARAMS"
    st, data, _ = req("GET", "/api/v1/memories?limit=true&offset=false", token=tok_a)
    assert st == 400 and data["error"]["code"] == "INVALID_PARAMS"
    st, data, _ = req("GET", "/api/v1/audit/logs?min_latency_ms=true", token=tok_a)
    assert st == 400 and data["error"]["code"] == "INVALID_PARAMS"
    st, data, _ = req("POST", "/api/v1/coordination/tasks/reclaim", body={"stale_seconds": True}, token=tok_a)
    assert st == 400 and data["error"]["code"] == "INVALID_PARAMS"

    # Vector 5: Negative / huge bounds & malformed cursors
    for q in ("limit=-1", "limit=999999", "offset=-5", "cursor=!!!notbase64!!!"):
        st, _, _ = req("GET", f"/api/v1/memories?{q}", token=tok_a)
        assert st == 400, f"Expected 400 for ?{q}, got {st}"

    # Vector 6: Path traversal, control-char & null-byte filters (use global admin on host-global ops routes)
    tok_g = cp_env["tokens"]["global"]
    st, _, _ = req("GET", "/api/v1/memories?category=a%00b", token=tok_a)
    assert st == 400
    st, _, _ = req("POST", "/api/v1/operations/backups/..%2F..%2Fmemory.db/validate", token=tok_g)
    assert st == 400
    st, _, _ = req("POST", "/api/v1/operations/backups/..%2F..%2Fmemory.db/restore", body={"confirm": True, "confirm_id": "../../memory.db"}, token=tok_g)
    assert st == 400
    st, _, _ = req("POST", "/api/v1/operations/jobs/..%2Fevil/enqueue", body={}, token=tok_g)
    assert st == 400
    st, _, _ = req("GET", "/api/v1/compliance/gdpr/subjects?q=alice%0d%0a", token=tok_a)
    assert st == 400

    # Vector 7: Unauthenticated (401) & wrong-scope RBAC (403 + required_permission)
    for path in (
        "/api/v1/rbac/principals",
        "/api/v1/config",
        "/api/v1/operations/backups",
        "/api/v1/audit/sinks",
        "/api/v1/compliance/drift",
    ):
        st, _, _ = req("GET", path)
        assert st == 401, f"Expected 401 unauth for {path}, got {st}"
        st, data, _ = req("GET", path, token=reader_a)
        assert st == 403, f"Expected 403 wrong-scope for {path}, got {st}"
        assert "required_permission" in data["error"]

    st, _, _ = req("PATCH", "/api/v1/config/flags", body={"flags": {"x": 1}})
    assert st == 401
    st, data, _ = req("PATCH", "/api/v1/config/flags", body={"flags": {"x": 1}}, token=reader_a)
    assert st == 403 and "required_permission" in data["error"]

    # Vector 8: Secret / BLOB / path exfiltration (host-global config uses global admin)
    tok_g = cp_env["tokens"]["global"]
    st, cfg, _ = req("GET", "/api/v1/config", token=tok_g)
    assert st == 200 and "<REDACTED>" in json.dumps(cfg)
    assert ("sk-" + "ant-supersecret123456") not in json.dumps(cfg)
    assert str(cp_env["db_path"]) not in json.dumps(cfg)
    st, drift, _ = req("GET", "/api/v1/compliance/drift", token=tok_a)
    assert st == 200 and str(cp_env["db_path"]) not in json.dumps(drift)
    st, emb, _ = req("GET", "/api/v1/kg/embeddings-2d", token=tok_a)
    assert st == 200 and "embedding" not in json.dumps(emb)
    st, obs, _ = req("GET", "/api/v1/observability/summary", token=tok_a)
    assert st == 200 and "db_path" not in json.dumps(obs) and str(cp_env["db_path"]) not in json.dumps(obs)
    assert obs["worker"]["task_queue"] is None and obs["backups"] is None and obs["db_size_bytes"] is None
    st, obs_g, _ = req("GET", "/api/v1/observability/summary", token=tok_g)
    assert st == 200 and isinstance(obs_g["db_size_bytes"], int) and obs_g["db_size_bytes"] > 0


def test_wave4_r2_remediation_regressions(cp_env, monkeypatch):
    """Non-vacuous regression tests covering every Wave 4 R1 P0/P1/P2 defect."""
    import shutil
    import tomllib

    req = cp_env["req"]
    tok_a = cp_env["tokens"]["admin_a"]
    tok_b = cp_env["tokens"]["admin_b"]
    tok_g = cp_env["tokens"]["global"]
    reader_a = cp_env["tokens"]["reader_a"]
    audit_a = cp_env["tokens"]["audit_only_a"]
    db_path = cp_env["db_path"]

    # P0 #1 + Vector 3: tenant-scoped ops:admin gets 403 on ALL host-global endpoints
    st, bk, _ = req("POST", "/api/v1/operations/backups", body={"label": "r2"}, token=tok_g)
    assert st == 201
    bid = bk["id"]
    for method, path, body in (
        ("GET", "/api/v1/operations/backups", None),
        ("POST", "/api/v1/operations/backups", {"label": "evil"}),
        ("POST", f"/api/v1/operations/backups/{bid}/validate", None),
        ("POST", f"/api/v1/operations/backups/{bid}/restore", {"confirm": True, "confirm_id": bid}),
        ("POST", "/api/v1/operations/jobs/sync/enqueue", {"params": {}}),
        ("GET", "/api/v1/config", None),
        ("PATCH", "/api/v1/config/flags", {"flags": {"MEMORY_MULTI_AGENT": True}}),
        ("GET", "/api/v1/coordination/locks", None),
    ):
        st, data, _ = req(method, path, body=body, token=tok_a)
        assert st == 403, f"Expected 403 for tenant admin on {method} {path}, got {st} {data}"

    # P0 #3: override guards on audit/sinks, schema/tables, operations/jobs, backups
    for path in (
        "/api/v1/audit/sinks?tenant_id=beta",
        "/api/v1/schema/tables?tenant_id=beta",
        "/api/v1/operations/jobs?tenant_id=beta",
        "/api/v1/operations/backups?tenant_id=beta",
    ):
        st, _, _ = req("GET", path, token=tok_a)
        assert st == 403, f"Expected 403 on tenant override {path}, got {st}"

    # P0 #3: audit/sinks dead_letter_count scoped to tenant for non-global; global explicit ?tenant_id= filters
    st, sinks_a, _ = req("GET", "/api/v1/audit/sinks", token=tok_a)
    assert st == 200 and sinks_a["dead_letter_count"] == 1
    st, dlq_g_alpha, _ = req("GET", "/api/v1/audit/dead-letter?tenant_id=alpha", token=tok_g)
    assert st == 200 and dlq_g_alpha["total"] == 1 and dlq_g_alpha["items"][0]["event"]["tenant_id"] == "alpha"

    # P0 #2 & P0 #4: block MEMORY_DB_PATH / general.db_path / non-finite float / fail-closed specs / real memory.toml [[sync.peers]]
    for bad_key, bad_val in (
        ("MEMORY_DB_PATH", "/tmp/evil.db"),
        ("general.db_path", "../../evil.db"),
    ):
        st, _, _ = req("PATCH", "/api/v1/config/flags", body={"flags": {bad_key: bad_val}}, token=tok_g)
        assert st in (400, 403), f"Expected block for {bad_key}, got {st}"

    # Fail-closed specs (500) with zero traceback or db_path leakage
    with patch("infra.config_drift._all_flag_specs", side_effect=RuntimeError("boom")):
        st, data, _ = req("PATCH", "/api/v1/config/flags", body={"flags": {"MEMORY_MULTI_AGENT": True}}, token=tok_g)
        assert st == 500 and "traceback" not in json.dumps(data).lower() and str(db_path) not in json.dumps(data)

    # Real repo memory.toml (contains [[sync.peers]]) round-trips cleanly
    repo_toml = Path("memory.toml")
    if repo_toml.exists():
        shutil.copy2(repo_toml, cp_env["toml_path"])
        st, upd, _ = req("PATCH", "/api/v1/config/flags", body={"flags": {"MEMORY_DB_POOL_SIZE": 32}}, token=tok_g)
        assert st == 200, f"Real memory.toml patch failed: {st} {upd}"
        reparsed = tomllib.loads(cp_env["toml_path"].read_text(encoding="utf-8"))
        assert reparsed["general"]["db_pool_size"] == 32
        assert isinstance(reparsed["sync"]["peers"], list) and len(reparsed["sync"]["peers"]) >= 1

    # P0 #5: operations/jobs returns task_type and enqueue accepts canonical cron_sync via enqueue_task
    st, jobs_g, _ = req("GET", "/api/v1/operations/jobs?limit=100", token=tok_g)
    assert st == 200
    sync_job = next((j for j in jobs_g["items"] if j["name"] == "sync"), None)
    assert sync_job is not None and sync_job["task_type"] == "cron_sync"
    st, enq, _ = req("POST", "/api/v1/operations/jobs/cron_sync/enqueue", body={"params": {"src": "r2"}}, token=tok_g)
    assert st == 202 and enq["task_type"] == "cron_sync" and enq["job"] == "sync"

    # P0 #6: schema/tables allowlist includes agent_heartbeats etc.; agents exposes last_heartbeat & filters is_deleted; reclaim hits 'active'
    st, stbl, _ = req(
        "GET",
        "/api/v1/schema/tables?names=agent_heartbeats,memory_vec_keys,shared_memories,schema_version,principal_identities",
        token=tok_a,
    )
    assert st == 200 and "agent_heartbeats" in stbl["tables"]
    with open_db(db_path, write=True) as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_registry_crdt'").fetchone():
            ar_cols = {r[1] for r in conn.execute("PRAGMA table_info(agent_registry_crdt)").fetchall()}
            if "is_deleted" in ar_cols:
                conn.execute(
                    "INSERT OR REPLACE INTO agent_registry_crdt (agent_id, display_name, namespace, last_seen, tenant_id, is_deleted) "
                    "VALUES ('agent-deleted', 'Deleted', 'core', ?, 'alpha', 1)",
                    (time.time(),),
                )
        st_cols = {r[1] for r in conn.execute("PRAGMA table_info(shared_tasks)").fetchall()}
        if "tenant_id" in st_cols:
            conn.execute(
                "INSERT INTO shared_tasks (project_id, task_type, description, assigned_to, status, created_by, created_at, updated_at, tenant_id) "
                "VALUES ('p1', 'fix', 'stale active', 'agent-alpha', 'active', 'admin_a', ?, ?, 'alpha')",
                (time.time() - 900, time.time() - 900),
            )
        conn.commit()
    st, agents, _ = req("GET", "/api/v1/coordination/agents", token=tok_a)
    assert st == 200 and all(a["agent_id"] != "agent-deleted" for a in agents["items"])
    assert all(a.get("last_heartbeat") is not None for a in agents["items"])
    st, rec, _ = req("POST", "/api/v1/coordination/tasks/reclaim", body={"stale_seconds": 60}, token=tok_a)
    assert st == 200 and rec["reclaimed"] >= 1

    # P1 #7 & Vector 7: audit/verify-chain allows audit:read-only; audit/logs 403 has required_permission; expired/unmapped JWT -> 401
    st, vc, _ = req("GET", "/api/v1/audit/verify-chain", token=audit_a)
    assert st == 200, f"Expected 200 for audit:read on verify-chain, got {st} {vc}"
    st, aud_deny, _ = req("GET", "/api/v1/audit/logs", token=reader_a)
    assert st == 403 and aud_deny["error"].get("required_permission") == "audit:read"
    for bad_tok in ("expired", "unmapped"):
        st, _, _ = req("GET", "/api/v1/memories", token=cp_env["tokens"][bad_tok])
        assert st == 401, f"Expected 401 for {bad_tok} JWT, got {st}"

    # P1 #8: merge checks keep_id hold & aborts on save_memory error return
    st, hold_keep, _ = req(
        "POST",
        "/api/v1/memories/merge",
        body={"keep_id": "lessons/alpha-held", "merge_ids": ["lessons/alpha-dup-b"], "confirm": True},
        token=tok_a,
    )
    assert st == 409
    with patch("save.pipeline.save_memory", return_value="Error [QUALITY]: content too short"):
        st, mfail, _ = req(
            "POST",
            "/api/v1/memories/merge",
            body={"keep_id": "lessons/alpha-dup-b", "merge_ids": ["lessons/alpha-dup-c"], "confirm": True},
            token=tok_a,
        )
        assert st == 500
    with open_db(db_path, write=False) as conn:
        still_there = conn.execute("SELECT deleted_at FROM memories WHERE id = 'lessons/alpha-dup-c'").fetchone()
        assert still_there is not None and still_there[0] is None

    # P1 #10: coordination/audit sort field, invalid multi-sort, hours=-5, structured error in memories list
    st, ca_ok, _ = req("GET", "/api/v1/coordination/audit?sort=timestamp", token=tok_a)
    assert st == 200
    st, ca_bad, _ = req("GET", "/api/v1/coordination/audit?sort=id,ts", token=tok_a)
    assert st == 400 and ca_bad["error"]["code"] == "INVALID_SORT_FIELD"
    st, h_bad, _ = req("GET", "/api/v1/audit/logs?hours=-5", token=tok_a)
    assert st == 400 and h_bad["error"]["code"] == "INVALID_PARAMS"
    st, l_bad, _ = req("GET", "/api/v1/memories?limit=abc", token=tok_a)
    assert st == 400 and isinstance(l_bad["error"], dict) and l_bad["error"]["code"] == "INVALID_PARAMS"

    # P1 #11: ?project= exact json_extract match
    with open_db(db_path, write=True) as conn:
        conn.execute(
            "UPDATE memories SET metadata = ? WHERE id = 'lessons/alpha-dup-b'",
            (json.dumps({"project": "proj-exact"}),),
        )
        conn.execute(
            "UPDATE memories SET metadata = ? WHERE id = 'lessons/alpha-dup-c'",
            (json.dumps({"notes": "mentions proj-exact in text"}),),
        )
        conn.commit()
    st, p_res, _ = req("GET", "/api/v1/memories?project=proj-exact", token=tok_a)
    assert st == 200 and [m["id"] for m in p_res["items"]] == ["lessons/alpha-dup-b"]

    # Vector 5: CSV export exceeding max_export_rows -> 400 EXPORT_LIMIT_EXCEEDED
    with patch("infra.api_control_plane._MAX_EXPORT_ROWS", 0):
        st, csv_err, _ = req("GET", "/api/v1/kg/facts?format=csv", token=tok_a)
        assert st == 400 and csv_err["error"]["code"] == "EXPORT_LIMIT_EXCEEDED"

    # P2 #14: feedback failure returns 500
    with patch("search.feedback.record_ctr_feedback_db", side_effect=RuntimeError("db down")):
        st, fb_err, _ = req("POST", "/api/v1/memories/lessons/alpha-one/feedback", body={"signal": "helpful"}, token=tok_a)
        assert st == 500 and fb_err["error"]["code"] == "INTERNAL_ERROR"

    # P2 #15: audit/logs redacts secrets inside args
    with open_db(db_path, write=True) as conn:
        conn.execute(
            "INSERT INTO memory_audit_log (ts, tool, latency_ms, results_count, error, args, tenant_id) "
            "VALUES (?, 'secret_test', 1.0, 1, NULL, ?, 'alpha')",
            (time.time(), json.dumps({"api_key": "sk-" + "ant-neverleak999", "ok": True})),
        )
        conn.commit()
    st, aud_red, _ = req("GET", "/api/v1/audit/logs?tool=secret_test", token=tok_a)
    assert st == 200 and ("sk-" + "ant-neverleak999") not in json.dumps(aud_red) and "<REDACTED>" in json.dumps(aud_red)

    # DP-6 real tombstone replay: create memory -> backup -> GDPR erase -> restore -> tombstones_replayed >= 1 & absent
    with open_db(db_path, write=True) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO memories (id, content, source_file, tags, created_at, updated_at, observed_at, pinned, importance, tenant_id, category, data_subject_sub) "
            "VALUES ('lessons/erase-me', 'GDPR erasable note', 'lessons/erase-me.md', '[]', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', 0, 3, 'alpha', 'lessons', 'sub-erase-r2')"
        )
        conn.commit()
    st, bk2, _ = req("POST", "/api/v1/operations/backups", body={"label": "pre-erase"}, token=tok_g)
    assert st == 201
    bid2 = bk2["id"]
    with open_db(db_path, write=True) as conn:
        from infra.gdpr import gdpr_erase
        gdpr_erase(
            conn,
            principal_id="global_adm",
            data_subject_sub="sub-erase-r2",
            tenant_id="alpha",
            db_path=db_path,
        )
        conn.commit()
    st, rres, _ = req(
        "POST",
        f"/api/v1/operations/backups/{bid2}/restore",
        body={"confirm": True, "confirm_id": bid2},
        token=tok_g,
    )
    assert st == 200 and rres["tombstones_replayed"] >= 1
    with open_db(db_path, write=False) as conn:
        erased_row = conn.execute("SELECT id FROM memories WHERE id = 'lessons/erase-me'").fetchone()
        assert erased_row is None, "GDPR-erased memory must remain absent after backup restore"

    # #21: tenant-scoped caller receives empty siem.drop_counters; global admin sees drop counts.
    with patch("infra.audit_sink.get_sink_drop_metrics", return_value={"sink_emit_error": 7}):
        st_t, sum_t, _ = req("GET", "/api/v1/observability/summary", token=tok_a)
        st_g, sum_g, _ = req("GET", "/api/v1/observability/summary", token=tok_g)
    assert st_t == 200 and sum_t["siem"]["drop_counters"] == {}
    assert st_g == 200 and sum_g["siem"]["drop_counters"] == {"sink_emit_error": 7}

    # #22: agent_heartbeats with tenant_id column must filter to caller's tenant.
    with open_db(db_path, write=True) as conn:
        hb_cols = {r[1] for r in conn.execute("PRAGMA table_info(agent_heartbeats)").fetchall()}
        if "tenant_id" not in hb_cols:
            conn.execute("ALTER TABLE agent_heartbeats ADD COLUMN tenant_id TEXT")
        conn.execute(
            "INSERT OR REPLACE INTO agent_registry_crdt (agent_id, display_name, namespace, last_seen, tenant_id, is_deleted) "
            "VALUES ('shared-hb-agent', 'Shared', 'core', ?, 'alpha', 0)",
            (time.time() - 500,),
        )
        conn.execute(
            "INSERT OR REPLACE INTO agent_heartbeats (agent_id, last_heartbeat, session_id, project_id, tenant_id) "
            "VALUES ('shared-hb-agent', ?, 'sess-beta', 'proj-beta', 'beta')",
            (9999999999.0,),
        )
        conn.commit()
    st_hb, agents_hb, _ = req("GET", "/api/v1/coordination/agents", token=tok_a)
    assert st_hb == 200
    target_ag = [a for a in agents_hb["items"] if a["agent_id"] == "shared-hb-agent"]
    assert len(target_ag) == 1
    assert target_ag[0].get("session_id") != "sess-beta"
    assert target_ag[0].get("last_heartbeat") != 9999999999.0

    # #19 & #20: stripped schemas execute cleanly with HTTP 200.
    stripped_db = db_path.parent / "stripped_nit.db"
    shutil.copy2(db_path, stripped_db)
    with sqlite3.connect(str(stripped_db)) as sconn:
        sconn.execute("PRAGMA foreign_keys=OFF")
        sconn.execute("DROP TABLE IF EXISTS memories")
        sconn.execute(
            "CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT, created_at TEXT, updated_at TEXT, "
            "importance INTEGER, tenant_id TEXT, deleted_at TEXT)"
        )
        sconn.execute(
            "INSERT INTO memories VALUES ('m1', 'stripped note', '2026-01-01', '2026-01-01', 3, 'alpha', NULL)"
        )
        sconn.execute("DROP TABLE IF EXISTS task_queue")
        sconn.execute(
            "CREATE TABLE task_queue (id INTEGER PRIMARY KEY AUTOINCREMENT, task_type TEXT, status TEXT)"
        )
        sconn.execute("INSERT INTO task_queue (task_type, status) VALUES ('vacuum', 'pending')")
        sconn.commit()
    orig_db_path = cp_env["server"].db_path
    cp_env["server"].db_path = stripped_db
    try:
        st_q1, _, _ = req("GET", "/api/v1/memories/quality?sort=-access_count", token=tok_g)
        st_q2, _, _ = req("GET", "/api/v1/memories/quality?sort=-fitness_score", token=tok_g)
        st_jobs, _, _ = req("GET", "/api/v1/operations/jobs", token=tok_g)
        assert st_q1 == 200 and st_q2 == 200 and st_jobs == 200
    finally:
        cp_env["server"].db_path = orig_db_path
