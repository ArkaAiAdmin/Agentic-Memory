"""Adversarial security and correctness tests for sync_server and CRDT paths.

Covers Lane 1A-3 (sync-crdt-path-safety):
- Gate 3=A: MEMORY_AUTH_MODE defaults to "closed" for sync_server.
- SEC-002 (F-002): SQL tenant bypass, schema/secret table reads, PRAGMA, ATTACH,
  writable CTEs, and dangerous functions blocked via validator + authorizer.
- SEC-003 (F-003): source_file path traversal and symlink escapes rejected in
  both sync push and CRDT .md write paths.
- Rule 10 (AGENTS.md): CRDT .md writes pass expected_existing so concurrent
  local edits are preserved in .conflict-* files.
- SEC-006 (F-018): Credentialed CORS uses exact origin allowlist matching.
- B-001 (F-019): Optional-since pull endpoints succeed without ?since=.
- SEC-010 (F-019): Cross-tenant sync pushes and PK overwrites return 403.
- P-019 (F-039): Canonical UTC ISO-8601 updated_at > ? replaces strftime().
- F-036: Masked errors, safe headers/bind defaults, negative/invalid CL 400,
  and oversized payload 413.
"""

from __future__ import annotations

import ast
import http.client
import json
import socket
import sqlite3
import threading
import time
import urllib.parse
from pathlib import Path

import pytest

from crdt import crdt_common, crdt_merge
from infra import sync_server
from infra.db import connection_pool
from infra.sync_server import SyncServer

TEST_TOKEN = "unit-test-sync-token-not-real-0123456789"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_port(host: str, port: int, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.25):
                return
        except OSError:
            time.sleep(0.02)
    raise RuntimeError(f"SyncServer did not open {host}:{port} within {timeout}s")


def _init_sync_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS memories (
            id TEXT PRIMARY KEY,
            content TEXT NOT NULL DEFAULT '',
            source_file TEXT NOT NULL DEFAULT '',
            tags TEXT DEFAULT '[]',
            category TEXT DEFAULT '',
            created_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT '',
            observed_at TEXT NOT NULL DEFAULT '',
            deleted_at TEXT,
            pinned INTEGER DEFAULT 0,
            importance INTEGER DEFAULT 3,
            decay TEXT DEFAULT 'none',
            score REAL DEFAULT 1.0,
            supersedes TEXT,
            repo_id TEXT,
            access_count INTEGER DEFAULT 1,
            success_score REAL DEFAULT 0.0,
            fitness_score REAL DEFAULT 1.0,
            conflict_policy TEXT DEFAULT 'supersede',
            version_vector TEXT DEFAULT '{}',
            logical_clock INTEGER DEFAULT 0,
            consolidation_state TEXT DEFAULT 'working',
            valid_from TEXT,
            valid_to TEXT,
            tier TEXT DEFAULT 'warm',
            metadata TEXT DEFAULT '{}',
            tenant_id TEXT NOT NULL DEFAULT 'default'
        );
        CREATE INDEX IF NOT EXISTS idx_memories_updated_at ON memories(updated_at);
        CREATE INDEX IF NOT EXISTS idx_memories_tenant_id ON memories(tenant_id);

        CREATE TABLE IF NOT EXISTS memory_field_crdt (
            memory_id TEXT NOT NULL,
            field_name TEXT NOT NULL,
            value TEXT,
            version_vector TEXT DEFAULT '{}',
            logical_clock INTEGER DEFAULT 0,
            last_writer_agent TEXT DEFAULT '',
            is_deleted INTEGER DEFAULT 0,
            updated_at TEXT NOT NULL DEFAULT '',
            tenant_id TEXT NOT NULL DEFAULT 'default',
            PRIMARY KEY (memory_id, field_name, tenant_id)
        );
        CREATE INDEX IF NOT EXISTS idx_memory_field_crdt_updated
            ON memory_field_crdt(updated_at);

        CREATE TABLE IF NOT EXISTS kg_entity_crdt (
            entity_id INTEGER PRIMARY KEY,
            agent_id TEXT NOT NULL,
            op TEXT NOT NULL CHECK (op IN ('add', 'remove')),
            version_vector TEXT NOT NULL,
            name TEXT,
            entity_type TEXT,
            description TEXT,
            timestamp REAL NOT NULL,
            tenant_id TEXT NOT NULL DEFAULT 'default'
        );

        CREATE TABLE IF NOT EXISTS kg_edge_crdt (
            edge_id INTEGER PRIMARY KEY,
            source_id INTEGER NOT NULL,
            target_id INTEGER NOT NULL,
            relation TEXT NOT NULL,
            weight REAL NOT NULL DEFAULT 1.0,
            valid_at TEXT,
            agent_id TEXT NOT NULL,
            version_vector TEXT NOT NULL,
            timestamp REAL NOT NULL,
            tenant_id TEXT NOT NULL DEFAULT 'default'
        );

        CREATE TABLE IF NOT EXISTS memory_skills (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            source_memory_id TEXT,
            topic TEXT,
            description TEXT,
            triggers TEXT DEFAULT '[]',
            steps TEXT DEFAULT '[]',
            content_hash TEXT,
            hit_count INTEGER DEFAULT 0,
            last_used_at REAL,
            hit_vector TEXT DEFAULT '{}',
            last_used_vector TEXT DEFAULT '{}',
            logical_clock INTEGER DEFAULT 0,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            tenant_id TEXT NOT NULL DEFAULT 'default'
        );

        CREATE TABLE IF NOT EXISTS agent_registry_crdt (
            agent_id TEXT NOT NULL,
            display_name TEXT NOT NULL DEFAULT '',
            parent_agent TEXT DEFAULT '',
            namespace TEXT NOT NULL DEFAULT '',
            logical_clock INTEGER NOT NULL DEFAULT 0,
            version_vector TEXT NOT NULL DEFAULT '{}',
            last_seen REAL NOT NULL,
            is_deleted INTEGER NOT NULL DEFAULT 0,
            tenant_id TEXT NOT NULL DEFAULT 'default',
            PRIMARY KEY (agent_id, tenant_id)
        );

        CREATE TABLE IF NOT EXISTS api_tokens (
            id TEXT PRIMARY KEY,
            token_hash TEXT NOT NULL,
            tenant_id TEXT NOT NULL
        );
        INSERT INTO api_tokens (id, token_hash, tenant_id)
        VALUES ('tok-1', 'secret-hash-value', 'tenant-a');
        """
    )
    conn.commit()
    conn.close()


def _seed_memory(
    db_path: Path,
    note_id: str,
    content: str,
    tenant_id: str,
    updated_at: str,
    source_file: str | None = None,
) -> None:
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.execute(
        """INSERT OR REPLACE INTO memories
           (id, content, source_file, created_at, updated_at, observed_at,
            version_vector, logical_clock, tenant_id)
           VALUES (?, ?, ?, ?, ?, ?, '{}', 1, ?)""",
        (note_id, content, source_file or f"{note_id}.md", updated_at, updated_at, updated_at, tenant_id),
    )
    conn.commit()
    conn.close()


def _http_call(
    port: int,
    method: str,
    path: str,
    *,
    body: dict | str | bytes | None = None,
    headers: dict[str, str] | None = None,
    include_auth: bool = True,
    include_ts: bool = True,
) -> tuple[int, dict[str, str], str]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    req_headers: dict[str, str] = {}
    if include_auth:
        req_headers["Authorization"] = f"Bearer {TEST_TOKEN}"
    if include_ts:
        req_headers["X-Sync-Timestamp"] = str(int(time.time()))
    if headers:
        req_headers.update(headers)
    payload: bytes | None = None
    if isinstance(body, dict):
        payload = json.dumps(body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    elif isinstance(body, str):
        payload = body.encode("utf-8")
    elif isinstance(body, bytes):
        payload = body
    conn.request(method, path, body=payload, headers=req_headers)
    resp = conn.getresponse()
    raw = resp.read().decode("utf-8", errors="replace")
    resp_headers = {k.lower(): v for k, v in resp.getheaders()}
    status = resp.status
    conn.close()
    return status, resp_headers, raw


def _raw_http_exchange(port: int, request_bytes: bytes) -> str:
    with socket.create_connection(("127.0.0.1", port), timeout=3.0) as sock:
        sock.settimeout(3.0)
        sock.sendall(request_bytes)
        chunks: list[bytes] = []
        while True:
            try:
                data = sock.recv(4096)
            except TimeoutError:
                break
            if not data:
                break
            chunks.append(data)
        return b"".join(chunks).decode("utf-8", errors="replace")


@pytest.fixture
def sync_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "memory.db"
    connection_pool.clear()
    _init_sync_db(db_path)

    _seed_memory(db_path, "lessons/a1", "alpha secret", "tenant-a", "2026-12-25T10:00:00+00:00")
    _seed_memory(db_path, "lessons/a2", "alpha newer", "tenant-a", "2026-12-25T12:00:00+00:00")
    _seed_memory(db_path, "lessons/b1", "bravo private", "tenant-b", "2026-12-25T11:00:00+00:00")

    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.execute(
        """INSERT INTO kg_entity_crdt
           (entity_id, agent_id, op, version_vector, name, entity_type, description, timestamp, tenant_id)
           VALUES (1, 'a', 'add', '{"a": 1}', 'AlphaEntity', 'concept', 'owned by A', 100.0, 'tenant-a'),
                  (2, 'b', 'add', '{"b": 1}', 'BravoEntity', 'concept', 'owned by B', 110.0, 'tenant-b')"""
    )
    conn.execute(
        """INSERT INTO kg_edge_crdt
           (edge_id, source_id, target_id, relation, weight, valid_at, agent_id, version_vector, timestamp, tenant_id)
           VALUES (10, 1, 1, 'self', 1.0, NULL, 'a', '{"a": 1}', 100.0, 'tenant-a'),
                  (20, 2, 2, 'self', 1.0, NULL, 'b', '{"b": 1}', 110.0, 'tenant-b')"""
    )
    conn.execute(
        """INSERT INTO memory_skills
           (name, source_memory_id, topic, description, triggers, steps, content_hash,
            hit_count, created_at, updated_at, tenant_id)
           VALUES ('skill-a', 'lessons/a1', 't', 'alpha skill', '["alpha"]', '["do alpha"]', 'ha', 1, 100.0, 100.0, 'tenant-a'),
                  ('skill-b', 'lessons/b1', 't', 'bravo skill', '["bravo"]', '["do bravo"]', 'hb', 1, 110.0, 110.0, 'tenant-b')"""
    )
    conn.execute(
        """INSERT INTO agent_registry_crdt
           (agent_id, display_name, parent_agent, namespace, logical_clock, version_vector, last_seen, is_deleted, tenant_id)
           VALUES ('agent-a', 'Agent A', '', 'a', 1, '{"a": 1}', 100.0, 0, 'tenant-a'),
                  ('agent-b', 'Agent B', '', 'b', 1, '{"b": 1}', 110.0, 0, 'tenant-b')"""
    )
    conn.commit()
    conn.close()

    monkeypatch.setenv("MEMORY_SYNC_TOKEN", TEST_TOKEN)
    monkeypatch.setenv("MEMORY_SYNC_ALLOW_UNAUTHENTICATED_LOOPBACK", "0")
    monkeypatch.setenv("MEMORY_AUTH_MODE", "closed")
    monkeypatch.delenv("MEMORY_SYNC_CORS_ORIGINS", raising=False)
    monkeypatch.setattr(sync_server, "SYNC_AUTH_TOKEN", TEST_TOKEN)
    monkeypatch.setattr(sync_server, "_ALLOW_UNAUTH_LOOPBACK", False)

    port = _free_port()
    server = SyncServer(
        db_path=str(db_path),
        agent_id="srv-a",
        host="127.0.0.1",
        port=port,
        tenant_id="tenant-a",
    )
    assert server.start() is True
    _wait_for_port("127.0.0.1", port)
    try:
        yield {"server": server, "port": port, "db_path": db_path, "root": tmp_path}
    finally:
        server.stop()
        connection_pool.clear()


# ---------------------------------------------------------------------------
# (a) Gate 3 = Option A: fail-closed auth defaults
# ---------------------------------------------------------------------------


def test_gate3_default_auth_mode_is_closed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("MEMORY_AUTH_MODE", raising=False)
    assert sync_server._sync_auth_mode() == "closed"

    monkeypatch.delenv("MEMORY_SYNC_TOKEN", raising=False)
    monkeypatch.delenv("MEMORY_API_TOKEN", raising=False)
    monkeypatch.delenv("MEMORY_SYNC_ALLOW_UNAUTHENTICATED_LOOPBACK", raising=False)
    monkeypatch.delenv("MEMORY_SYNC_TOKEN_REQUIRED", raising=False)
    monkeypatch.setattr(sync_server, "SYNC_AUTH_TOKEN", "")
    monkeypatch.setattr(sync_server, "_ALLOW_UNAUTH_LOOPBACK", False)

    db_path = tmp_path / "gate3.db"
    _init_sync_db(db_path)
    port = _free_port()
    server = SyncServer(db_path=str(db_path), agent_id="srv", port=port)
    assert server.host == "127.0.0.1"
    assert server.start() is False
    assert server.is_running is False
    with pytest.raises(OSError):
        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
            pass


def test_gate3_non_loopback_refuses_start_without_token(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("MEMORY_SYNC_TOKEN", raising=False)
    monkeypatch.delenv("MEMORY_API_TOKEN", raising=False)
    monkeypatch.setenv("MEMORY_SYNC_ALLOW_UNAUTHENTICATED_LOOPBACK", "1")
    monkeypatch.setenv("MEMORY_SYNC_TOKEN_REQUIRED", "0")
    monkeypatch.setattr(sync_server, "SYNC_AUTH_TOKEN", "")
    monkeypatch.setattr(sync_server, "_ALLOW_UNAUTH_LOOPBACK", True)

    db_path = tmp_path / "nonloop.db"
    _init_sync_db(db_path)
    port = _free_port()
    server = SyncServer(db_path=str(db_path), agent_id="srv", host="0.0.0.0", port=port)
    assert server.start() is False
    assert server.is_running is False


# ---------------------------------------------------------------------------
# (b) SEC-002 (F-002): SQL tenant bypass & authorizer lockdown
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "malicious_sql",
    [
        "SELECT id, content, 'tenant-a' AS tenant_id FROM memories",
        "SELECT id, content, 'tenant-a' tenant_id FROM memories",
        "SELECT id, content, 'tenant-a' AS \"tenant_id\" FROM memories",
        "SELECT id, content FROM main.memories",
        "SELECT id, content FROM main.memories AS memories",
        "SELECT * FROM sqlite_master",
        "SELECT * FROM api_tokens",
        "SELECT * FROM pragma_table_info('memories')",
        "PRAGMA table_info(memories)",
        "SELECT load_extension('evil')",
        "SELECT randomblob(100000000)",
        "ATTACH DATABASE ':memory:' AS other",
        "WITH c AS (SELECT 1) DELETE FROM memories",
        "SELECT /* comment */ id FROM memories; DROP TABLE memories",
    ],
)
def test_sec002_query_rejects_bypass_and_dangerous_sql(sync_env: dict, malicious_sql: str) -> None:
    status, _headers, raw = _http_call(
        sync_env["port"],
        "POST",
        "/api/v1/query",
        body={"sql": malicious_sql},
    )
    assert status == 403, f"Expected 403 for {malicious_sql!r}, got {status}: {raw}"
    assert "bravo private" not in raw
    assert "secret-hash-value" not in raw
    assert "Traceback" not in raw


def test_sec002_query_returns_only_server_tenant_rows(sync_env: dict) -> None:
    status, _headers, raw = _http_call(
        sync_env["port"],
        "POST",
        "/api/v1/query",
        body={"sql": "SELECT id, content FROM memories ORDER BY id"},
    )
    assert status == 200, raw
    data = json.loads(raw)
    ids = [row["id"] for row in data["results"]]
    assert ids == ["lessons/a1", "lessons/a2"]
    assert "bravo private" not in raw

    status2, _h2, raw2 = _http_call(
        sync_env["port"],
        "POST",
        "/api/v1/query",
        body={"sql": "SELECT id, content, tenant_id FROM memories ORDER BY id"},
    )
    assert status2 == 200, raw2
    data2 = json.loads(raw2)
    assert [row["id"] for row in data2["results"]] == ["lessons/a1", "lessons/a2"]
    assert all(row["tenant_id"] == "tenant-a" for row in data2["results"])


def test_sec002_direct_authorizer_blocks_bypass_actions() -> None:
    auth = sync_server._build_query_authorizer(frozenset({"memories"}))
    assert auth(sqlite3.SQLITE_ATTACH, None, None, None, None) == sqlite3.SQLITE_DENY
    assert auth(sqlite3.SQLITE_PRAGMA, "table_info", None, None, None) == sqlite3.SQLITE_DENY
    assert auth(sqlite3.SQLITE_READ, "sqlite_master", "sql", "main", None) == sqlite3.SQLITE_DENY
    assert auth(sqlite3.SQLITE_READ, "memories", "content", "main", None) == sqlite3.SQLITE_DENY
    assert auth(sqlite3.SQLITE_READ, "memories", "content", "main", "memories") == sqlite3.SQLITE_OK
    assert auth(sqlite3.SQLITE_FUNCTION, None, "load_extension", None, None) == sqlite3.SQLITE_DENY
    assert auth(sqlite3.SQLITE_FUNCTION, None, "pragma_table_info", None, None) == sqlite3.SQLITE_DENY
    assert auth(sqlite3.SQLITE_FUNCTION, None, "randomblob", None, None) == sqlite3.SQLITE_DENY


# ---------------------------------------------------------------------------
# (c) SEC-003 (F-003): Path traversal & symlink escapes
# ---------------------------------------------------------------------------


def test_sec003_sync_push_rejects_traversal_and_symlinks(sync_env: dict, tmp_path: Path) -> None:
    outside_dir = tmp_path.parent / f"{tmp_path.name}_outside"
    outside_dir.mkdir(exist_ok=True)
    outside_target = outside_dir / "pwned.md"
    outside_target.write_text("original", encoding="utf-8")

    # Symlink inside memory_root pointing outside
    lessons_dir = sync_env["root"] / "lessons"
    lessons_dir.mkdir(exist_ok=True)
    sym_path = lessons_dir / "sym_escape.md"
    sym_path.symlink_to(outside_target)

    payloads = [
        {"notes": {"lessons/x": {"content": "bad", "source_file": "../../etc/passwd", "logical_clock": 1, "version_vector": '{"x": 1}'}}},
        {"notes": {"lessons/x2": {"content": "bad", "source_file": "/etc/passwd", "logical_clock": 1, "version_vector": '{"x": 1}'}}},
        {"notes": {"lessons/sym": {"content": "bad", "source_file": "lessons/sym_escape.md", "logical_clock": 1, "version_vector": '{"x": 1}'}}},
        {"notes": {"../../etc/escape": {"content": "bad", "logical_clock": 1, "version_vector": '{"x": 1}'}}},
    ]
    for extra in payloads:
        body = {"agent_id": "peer-x", **extra}
        status, _headers, raw = _http_call(sync_env["port"], "POST", "/crdt/push", body=body)
        assert status == 400, f"Expected 400 for {body!r}, got {status}: {raw}"

    assert outside_target.read_text(encoding="utf-8") == "original"


def test_sec003_crdt_write_rejects_traversal_and_symlink_escape(tmp_path: Path) -> None:
    mem_root = tmp_path / "mem"
    mem_root.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("intact", encoding="utf-8")
    db_path = mem_root / "memory.db"
    _init_sync_db(db_path)

    # Direct crdt_save traversal must be rejected before DB/disk write
    res = crdt_merge.crdt_save(
        db_path,
        note_id="lessons/trav",
        content="evil",
        remote_agent_id="peer-a",
        local_agent_id="local",
        source_file="../outside.md",
        remote_vv_str='{"peer-a": 1}',
        remote_logical_clock=1,
    )
    assert res["rejected"] is True
    assert res["applied"] is False
    assert outside.read_text(encoding="utf-8") == "intact"

    # Symlink parent directory escape in _write_note_markdown_file
    sym_dir = mem_root / "linked"
    sym_dir.symlink_to(tmp_path)
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.execute(
        """INSERT INTO memories (id, content, source_file, created_at, updated_at, observed_at, tenant_id)
           VALUES ('lessons/sym1', 'evil', 'linked/outside.md', '2026-12-25T10:00:00+00:00',
                   '2026-12-25T10:00:00+00:00', '2026-12-25T10:00:00+00:00', 'default')"""
    )
    conn.commit()
    crdt_common._write_note_markdown_file(db_path, "lessons/sym1", "pwned", conn)
    conn.close()
    assert outside.read_text(encoding="utf-8") == "intact"

    # Traversal source_file already stored in DB must also be refused
    with pytest.raises(ValueError):
        crdt_common.resolve_safe_source_path(mem_root, "../outside.md")
    with pytest.raises(ValueError):
        crdt_common.resolve_safe_source_path(mem_root, "/etc/passwd")
    with pytest.raises(ValueError):
        crdt_common.resolve_safe_source_path(mem_root, "linked/outside.md")


# ---------------------------------------------------------------------------
# (d) Rule 10 (AGENTS.md): expected_existing preserves losing .md content
# ---------------------------------------------------------------------------


def test_rule10_crdt_common_passes_expected_existing_in_ast() -> None:
    src = Path(crdt_common.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id == "safe_atomic_write")
            or (isinstance(node.func, ast.Attribute) and node.func.attr == "safe_atomic_write")
        )
    ]
    assert calls, "Expected safe_atomic_write call in crdt_common.py"
    for call in calls:
        kw_names = {kw.arg for kw in call.keywords if kw.arg is not None}
        assert "expected_existing" in kw_names, "safe_atomic_write must pass expected_existing="


def test_rule10_concurrent_markdown_edit_creates_conflict_file(tmp_path: Path) -> None:
    mem_root = tmp_path / "mem"
    mem_root.mkdir()
    db_path = mem_root / "memory.db"
    _init_sync_db(db_path)
    md_path = mem_root / "lessons" / "race.md"
    md_path.parent.mkdir(parents=True)
    md_path.write_text("initial disk v1", encoding="utf-8")

    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.execute(
        """INSERT INTO memories (id, content, source_file, created_at, updated_at, observed_at, tenant_id)
           VALUES ('lessons/race', 'initial db v1', 'lessons/race.md', '2026-12-25T10:00:00+00:00',
                   '2026-12-25T10:00:00+00:00', '2026-12-25T10:00:00+00:00', 'default')"""
    )
    conn.commit()

    # Simulate concurrent local edit occurring after pre-state snapshot
    md_path.write_text("concurrent local loser", encoding="utf-8")
    crdt_common._write_note_markdown_file(
        db_path,
        "lessons/race",
        "merged winner",
        conn,
        expected_existing="initial disk v1",
    )
    conn.close()

    conflicts = list(md_path.parent.glob("race.md.conflict-*"))
    assert len(conflicts) == 1, f"Expected 1 conflict file, got {conflicts}"
    assert conflicts[0].read_text(encoding="utf-8") == "concurrent local loser"
    assert "merged winner" in md_path.read_text(encoding="utf-8")


def test_rule10_crdt_save_snapshots_and_preserves_concurrent_md_edit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mem_root = tmp_path / "mem"
    mem_root.mkdir()
    db_path = mem_root / "memory.db"
    connection_pool.clear()
    _init_sync_db(db_path)
    _seed_memory(
        db_path,
        "lessons/merge-race",
        "db v1",
        "default",
        "2026-12-25T10:00:00+00:00",
        source_file="lessons/merge-race.md",
    )
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.execute("UPDATE memories SET version_vector = '{\"local\": 1}', logical_clock = 1 WHERE id = 'lessons/merge-race'")
    conn.commit()
    conn.close()

    md_path = mem_root / "lessons" / "merge-race.md"
    md_path.parent.mkdir(parents=True)
    md_path.write_text("disk v1 before merge", encoding="utf-8")

    # Force note-level merge path and race the .md file right before write
    orig_writer = crdt_merge._write_note_markdown_file
    wrote_race = threading.Event()

    def _raced_writer(*args, **kwargs):
        if not wrote_race.is_set():
            md_path.write_text("concurrent local edit", encoding="utf-8")
            wrote_race.set()
        return orig_writer(*args, **kwargs)

    monkeypatch.setattr(crdt_merge, "_has_field_crdt_table", lambda *_a, **_kw: False)
    monkeypatch.setattr(crdt_merge, "_write_note_markdown_file", _raced_writer)

    res = crdt_merge.crdt_save(
        db_path,
        note_id="lessons/merge-race",
        content="remote v2",
        remote_agent_id="peer-a",
        local_agent_id="local",
        source_file="lessons/merge-race.md",
        remote_vv_str='{"local": 1, "peer-a": 2}',
        remote_logical_clock=2,
        tenant_id="default",
    )
    assert res["applied"] is True
    conflicts = list(md_path.parent.glob("merge-race.md.conflict-*"))
    assert len(conflicts) == 1, f"Expected conflict file from crdt_save race, got {conflicts}"
    assert conflicts[0].read_text(encoding="utf-8") == "concurrent local edit"


# ---------------------------------------------------------------------------
# (e) SEC-006 (F-018): Exact CORS origin validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "evil_origin",
    [
        "http://localhost.evil.com",
        "http://127.0.0.1.evil.com",
        "http://[::1].evil.com",
        "https://tauri.localhost.evil.com",
        "http://localhost@evil.com",
        "http://localhost:3000/extra",
        "http://localhost:99999",
        "tauri://evil.com",
        "asset://evil.com",
        "null",
        "*",
    ],
)
def test_sec006_cors_rejects_spoofed_origins(sync_env: dict, evil_origin: str) -> None:
    assert sync_server._is_allowed_origin(evil_origin) is False
    status, headers, _raw = _http_call(
        sync_env["port"],
        "OPTIONS",
        "/crdt/push",
        headers={"Origin": evil_origin},
        include_auth=False,
        include_ts=False,
    )
    assert status == 204
    assert "access-control-allow-origin" not in headers
    assert "access-control-allow-credentials" not in headers

    status2, headers2, _raw2 = _http_call(
        sync_env["port"],
        "GET",
        "/health",
        headers={"Origin": evil_origin},
        include_auth=False,
        include_ts=False,
    )
    assert status2 == 200
    assert "access-control-allow-origin" not in headers2
    assert "access-control-allow-credentials" not in headers2


def test_sec006_cors_allows_exact_origins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MEMORY_SYNC_CORS_ORIGINS", "https://app.example.com")
    assert sync_server._is_allowed_origin("http://localhost") is True
    assert sync_server._is_allowed_origin("http://localhost:3000") is True
    assert sync_server._is_allowed_origin("http://127.0.0.1:9877") is True
    assert sync_server._is_allowed_origin("http://[::1]:8080") is True
    assert sync_server._is_allowed_origin("https://tauri.localhost") is True
    assert sync_server._is_allowed_origin("tauri://localhost") is True
    assert sync_server._is_allowed_origin("asset://localhost") is True
    assert sync_server._is_allowed_origin("https://app.example.com") is True
    assert sync_server._is_allowed_origin("https://app.example.com.evil.com") is False


# ---------------------------------------------------------------------------
# (f) B-001 (F-019): Pull endpoints without ?since= succeed cleanly
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "list_key", "expected_present", "expected_absent"),
    [
        ("/crdt/kg/changes", "entity_ops", "AlphaEntity", "BravoEntity"),
        ("/skills/changes", "skills", "skill-a", "skill-b"),
        ("/agents/changes", "agents", "agent-a", "agent-b"),
    ],
)
def test_b001_pull_without_since_succeeds_and_is_tenant_scoped(
    sync_env: dict,
    path: str,
    list_key: str,
    expected_present: str,
    expected_absent: str,
) -> None:
    status, _headers, raw = _http_call(sync_env["port"], "GET", path)
    assert status == 200, f"{path} failed with {status}: {raw}"
    data = json.loads(raw)
    assert list_key in data
    assert expected_present in raw
    assert expected_absent not in raw


def test_b001_crdt_changes_missing_since_returns_400(sync_env: dict) -> None:
    status, _headers, raw = _http_call(sync_env["port"], "GET", "/crdt/changes?agent=peer")
    assert status == 400, raw


def test_b001_crdt_changes_whitespace_since_returns_400(sync_env: dict) -> None:
    status, _headers, raw = _http_call(sync_env["port"], "GET", "/crdt/changes?since=%20")
    assert status == 400, raw


# ---------------------------------------------------------------------------
# (g) SEC-010 (F-019): Cross-tenant pushes return 403
# ---------------------------------------------------------------------------


def test_sec010_cross_tenant_push_rejected_with_403(sync_env: dict) -> None:
    # Mismatched X-Tenant-ID header
    status, _h, raw = _http_call(
        sync_env["port"],
        "POST",
        "/crdt/push",
        headers={"X-Tenant-ID": "tenant-b"},
        body={"agent_id": "peer", "notes": {"lessons/new-a": {"content": "x", "source_file": "lessons/new-a.md", "logical_clock": 1, "version_vector": '{"peer": 1}'}}},
    )
    assert status == 403, raw

    # Mismatched top-level tenant_id in body
    status, _h, raw = _http_call(
        sync_env["port"],
        "POST",
        "/crdt/push",
        body={
            "agent_id": "peer",
            "tenant_id": "tenant-b",
            "notes": {"lessons/new-a2": {"content": "x", "source_file": "lessons/new-a2.md", "logical_clock": 1, "version_vector": '{"peer": 1}'}},
        },
    )
    assert status == 403, raw

    # Mismatched per-note tenant_id
    status, _h, raw = _http_call(
        sync_env["port"],
        "POST",
        "/crdt/push",
        body={
            "agent_id": "peer",
            "notes": {
                "lessons/new-a3": {
                    "content": "x",
                    "source_file": "lessons/new-a3.md",
                    "logical_clock": 1,
                    "version_vector": '{"peer": 1}',
                    "tenant_id": "tenant-b",
                }
            },
        },
    )
    assert status == 403, raw

    # PK collision overwrite attempt on existing tenant-b memory (no tenant_id field!)
    status, _h, raw = _http_call(
        sync_env["port"],
        "POST",
        "/crdt/push",
        body={
            "agent_id": "peer",
            "notes": {
                "lessons/b1": {
                    "content": "OVERWRITTEN BY A",
                    "source_file": "lessons/b1.md",
                    "logical_clock": 99,
                    "version_vector": '{"peer": 99}',
                }
            },
        },
    )
    assert status == 403, raw

    # KG entity/edge PK collision overwrite attempt on tenant-b rows
    status, _h, raw = _http_call(
        sync_env["port"],
        "POST",
        "/crdt/kg/push",
        body={
            "entity_ops": [{"entity_id": 2, "agent_id": "a", "op": "add", "version_vector": {"a": 9}, "name": "Hijacked", "timestamp": 999.0}],
            "edge_ops": [],
        },
    )
    assert status == 403, raw

    status, _h, raw = _http_call(
        sync_env["port"],
        "POST",
        "/crdt/kg/push",
        body={
            "entity_ops": [],
            "edge_ops": [{"edge_id": 20, "source_id": 1, "target_id": 1, "relation": "hijack", "agent_id": "a", "version_vector": {"a": 9}, "timestamp": 999.0}],
        },
    )
    assert status == 403, raw

    # Skill UNIQUE name collision overwrite attempt on tenant-b skill
    status, _h, raw = _http_call(
        sync_env["port"],
        "POST",
        "/skills/push",
        body={
            "skills": [{"name": "skill-b", "description": "hijacked", "triggers": ["x"], "steps": ["step 1"]}],
        },
    )
    assert status == 403, raw

    # Cross-tenant agent push
    status, _h, raw = _http_call(
        sync_env["port"],
        "POST",
        "/agents/push",
        body={"tenant_id": "tenant-b", "agents": [{"agent_id": "x"}]},
    )
    assert status == 403, raw

    # Verify tenant-b data remained completely intact
    conn = sqlite3.connect(str(sync_env["db_path"]), timeout=5.0)
    mem_b = conn.execute("SELECT content FROM memories WHERE id='lessons/b1'").fetchone()
    ent_b = conn.execute("SELECT name FROM kg_entity_crdt WHERE entity_id=2").fetchone()
    edge_b = conn.execute("SELECT relation FROM kg_edge_crdt WHERE edge_id=20").fetchone()
    skill_b = conn.execute("SELECT description FROM memory_skills WHERE name='skill-b'").fetchone()
    conn.close()
    assert mem_b == ("bravo private",)
    assert ent_b == ("BravoEntity",)
    assert edge_b == ("self",)
    assert skill_b == ("bravo skill",)


# ---------------------------------------------------------------------------
# (h) P-019 (F-039): Canonical UTC ISO-8601 updated_at > ? replaces strftime
# ---------------------------------------------------------------------------


def test_p019_sync_changes_uses_iso_predicate_and_index(sync_env: dict) -> None:
    src = Path(sync_server.__file__).read_text(encoding="utf-8")
    assert "strftime(" not in src, "sync_server.py must not use index-defeating strftime() predicates"

    conn = sqlite3.connect(str(sync_env["db_path"]), timeout=5.0)
    plan_rows = conn.execute(
        """EXPLAIN QUERY PLAN
           SELECT id, content, source_file, logical_clock,
                  version_vector, updated_at, tenant_id
           FROM memories
           WHERE deleted_at IS NULL
             AND tenant_id = ?
             AND updated_at > ?
           ORDER BY updated_at ASC
           LIMIT ?""",
        ("tenant-a", "2026-12-25T10:30:00+00:00", 200),
    ).fetchall()
    updated_idx_rows = conn.execute(
        """EXPLAIN QUERY PLAN
           SELECT id FROM memories
           WHERE updated_at > ?
           ORDER BY updated_at ASC""",
        ("2026-12-25T10:30:00+00:00",),
    ).fetchall()
    conn.close()
    plan_text = " ".join(str(r) for r in plan_rows)
    assert "SEARCH memories USING INDEX" in plan_text, f"Expected indexed lookup, got: {plan_text}"
    updated_plan_text = " ".join(str(r) for r in updated_idx_rows)
    assert "idx_memories_updated_at" in updated_plan_text, (
        f"Expected idx_memories_updated_at range scan, got: {updated_plan_text}"
    )

    # Naive ISO timestamp must be interpreted as UTC (not local timezone)
    since_param = urllib.parse.quote("2026-12-25T10:30:00", safe="")
    status, _headers, raw = _http_call(sync_env["port"], "GET", f"/crdt/changes?since={since_param}")
    assert status == 200, raw
    changes = json.loads(raw)["changes"]
    assert [c["id"] for c in changes] == ["lessons/a2"]

    # Boundary exact match excluded (strict >)
    exact_param = urllib.parse.quote("2026-12-25T12:00:00+00:00", safe="")
    status2, _h2, raw2 = _http_call(sync_env["port"], "GET", f"/crdt/changes?since={exact_param}")
    assert status2 == 200, raw2
    assert json.loads(raw2)["changes"] == []


# ---------------------------------------------------------------------------
# (i) F-036: Masked errors, Content-Length validation, security headers
# ---------------------------------------------------------------------------


def test_f036_negative_invalid_and_oversized_content_length(sync_env: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    ts = str(int(time.time()))
    for bad_cl in ("-5", "not-a-number"):
        raw_req = (
            f"POST /crdt/push HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{sync_env['port']}\r\n"
            f"Authorization: Bearer {TEST_TOKEN}\r\n"
            f"X-Sync-Timestamp: {ts}\r\n"
            f"Content-Length: {bad_cl}\r\n"
            f"\r\n"
        ).encode("ascii")
        resp = _raw_http_exchange(sync_env["port"], raw_req)
        assert resp.startswith("HTTP/1.0 400") or resp.startswith("HTTP/1.1 400"), (
            f"Expected 400 for Content-Length: {bad_cl!r}, got: {resp!r}"
        )

    # Duplicate conflicting Content-Length headers
    dup_req = (
        f"POST /crdt/push HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{sync_env['port']}\r\n"
        f"Authorization: Bearer {TEST_TOKEN}\r\n"
        f"X-Sync-Timestamp: {ts}\r\n"
        f"Content-Length: 2\r\n"
        f"Content-Length: 10\r\n"
        f"\r\n{{}}"
    ).encode("ascii")
    dup_resp = _raw_http_exchange(sync_env["port"], dup_req)
    assert dup_resp.startswith("HTTP/1.0 400") or dup_resp.startswith("HTTP/1.1 400"), dup_resp

    # Oversized payload rejected with 413
    monkeypatch.setattr(sync_server, "SYNC_MAX_BODY_SIZE", 16)
    status, _headers, raw = _http_call(
        sync_env["port"],
        "POST",
        "/crdt/push",
        body={"agent_id": "peer", "notes": {"a": {"content": "x" * 64}}},
    )
    assert status == 413, raw
    assert "Traceback" not in raw


def test_f036_masked_errors_and_security_headers(sync_env: dict) -> None:
    # Security headers and masked Server banner
    status, headers, _raw = _http_call(sync_env["port"], "GET", "/health", include_auth=False, include_ts=False)
    assert status == 200
    assert headers.get("x-content-type-options") == "nosniff"
    assert headers.get("x-frame-options") == "DENY"
    assert headers.get("cache-control") == "no-store"
    assert "python/" not in headers.get("server", "").lower()

    # Invalid JSON does not leak parser internals or tracebacks
    status2, _h2, raw2 = _http_call(sync_env["port"], "POST", "/crdt/push", body="{not-json", headers={"Content-Type": "application/json"})
    assert status2 == 400
    assert "Traceback" not in raw2
    assert "Expecting property name" not in raw2

    # Missing DB error does not leak internal path or filename
    orig_db = sync_env["server"].db_path
    missing_path = str(sync_env["root"] / "does_not_exist_secret_path.db")
    sync_env["server"].stop()
    sync_env["server"].db_path = missing_path
    assert sync_env["server"].start() is True
    _wait_for_port("127.0.0.1", sync_env["port"])
    try:
        status3, _h3, raw3 = _http_call(sync_env["port"], "GET", "/crdt/changes?since=0")
        assert status3 == 500
        assert "does_not_exist_secret_path" not in raw3
        assert "memory.db" not in raw3
        assert "Traceback" not in raw3
    finally:
        sync_env["server"].stop()
        sync_env["server"].db_path = orig_db
        sync_env["server"].start()
        _wait_for_port("127.0.0.1", sync_env["port"])


# ---------------------------------------------------------------------------
# (j) Phase 1 R1 fixes: F1, F6, F7, F8, F12
# ---------------------------------------------------------------------------


def test_p1_r1_f1_sync_query_authorizer_strict_allowlist(sync_env: dict) -> None:
    auth = sync_server._build_query_authorizer(frozenset({"memories"}))
    assert auth(sqlite3.SQLITE_READ, "memories", "content", "main", "memories") == sqlite3.SQLITE_OK
    assert auth(sqlite3.SQLITE_READ, "_sync_query_ctx", "tenant_id", "temp", "memories") == sqlite3.SQLITE_OK
    for denied_tbl in (
        "memories_fts",
        "kg_facts_fts",
        "memory_revision_log",
        "backlinks",
        "gdpr_requests",
        "user_access_log",
        "memory_archive",
    ):
        assert auth(sqlite3.SQLITE_READ, denied_tbl, "id", "main", denied_tbl) == sqlite3.SQLITE_DENY


def test_p1_r1_f6_changes_mixed_timestamp_formats(sync_env: dict) -> None:
    db_path = sync_env["db_path"]
    _seed_memory(db_path, "lessons/space-same-day", "space fmt", "tenant-a", "2026-12-25 11:15:00")
    _seed_memory(db_path, "lessons/exact-dotz", "dotz exact", "tenant-a", "2026-12-25T10:30:00.000Z")
    _seed_memory(db_path, "lessons/offset-earlier", "offset earlier", "tenant-a", "2026-12-25T18:00:00+08:00")

    since_param = urllib.parse.quote("2026-12-25T10:30:00+00:00", safe="")
    status, _h, raw = _http_call(sync_env["port"], "GET", f"/crdt/changes?since={since_param}")
    assert status == 200, raw
    ids = [c["id"] for c in json.loads(raw)["changes"]]
    assert "lessons/space-same-day" in ids
    assert "lessons/exact-dotz" not in ids
    assert "lessons/offset-earlier" not in ids


def test_p1_r1_f7_crdt_coexist_distinct_source_and_no_main_overwrite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mem_root = tmp_path / "mem"
    mem_root.mkdir()
    db_path = mem_root / "memory.db"
    connection_pool.clear()
    _init_sync_db(db_path)
    _seed_memory(
        db_path,
        "lessons/coex",
        "local content",
        "default",
        "2026-12-25T10:00:00+00:00",
        source_file="lessons/coex.md",
    )
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.execute(
        "UPDATE memories SET version_vector = '{\"local\": 2}', logical_clock = 2, conflict_policy = 'coexist' "
        "WHERE id = 'lessons/coex'"
    )
    conn.commit()
    conn.close()

    main_md = mem_root / "lessons" / "coex.md"
    main_md.parent.mkdir(parents=True)
    main_md.write_text("local disk content", encoding="utf-8")

    monkeypatch.setattr(crdt_merge, "_has_field_crdt_table", lambda *_a, **_kw: False)
    res = crdt_merge.crdt_save(
        db_path,
        note_id="lessons/coex",
        content="remote content",
        remote_agent_id="peer-long-agent-id",
        local_agent_id="local",
        source_file="lessons/coex.md",
        remote_vv_str='{"peer-long-agent-id": 2}',
        remote_logical_clock=2,
        conflict_policy="coexist",
        tenant_id="default",
    )
    assert res["applied"] is True
    assert res["conflict"] is True
    conflict_id = res["conflict_id"]
    assert conflict_id == "lessons/coex__conflict_peer-lon"
    assert main_md.read_text(encoding="utf-8") == "local disk content"
    spurious_conflicts = list(main_md.parent.glob("coex.md.conflict-*"))
    assert spurious_conflicts == []

    conn = sqlite3.connect(str(db_path), timeout=5.0)
    try:
        crow = conn.execute("SELECT source_file, tenant_id FROM memories WHERE id = ?", (conflict_id,)).fetchone()
    finally:
        conn.close()
    assert crow is not None
    assert crow[0] != "lessons/coex.md"
    assert crow[1] == "default"


def test_p1_r1_f8_agent_push_pk_collision_and_fail_closed(sync_env: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = sync_env["db_path"]
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    try:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS agent_registry_crdt (
                agent_id TEXT PRIMARY KEY,
                display_name TEXT,
                parent_agent TEXT,
                namespace TEXT,
                logical_clock INTEGER DEFAULT 0,
                version_vector TEXT DEFAULT '{}',
                last_seen REAL DEFAULT 0,
                is_deleted INTEGER DEFAULT 0,
                tenant_id TEXT DEFAULT 'default'
            )"""
        )
        conn.execute(
            "INSERT OR REPLACE INTO agent_registry_crdt (agent_id, display_name, last_seen, tenant_id) "
            "VALUES ('agent-b', 'B', 0, 'tenant-b')"
        )
        conn.commit()
    finally:
        conn.close()

    status, _h, _raw = _http_call(
        sync_env["port"],
        "POST",
        "/agents/push",
        body={"agents": [{"agent_id": "agent-b", "display_name": "hijack"}]},
        headers={"Content-Type": "application/json"},
    )
    assert status == 403

    # Fail closed on non-missing-table OperationalError in crdt_save SEC-010 check.
    def _boom_connect(*_a, **_kw):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr("infra.db.open_db", _boom_connect)
    monkeypatch.setattr("infra._lazy_imports.open_db", _boom_connect)
    res = crdt_merge.crdt_save(
        db_path,
        note_id="lessons/locked",
        content="locked",
        remote_agent_id="peer-a",
        local_agent_id="local",
        source_file="lessons/locked.md",
        tenant_id="default",
    )
    assert res["rejected"] is True
    assert res["applied"] is False


def test_p1_r1_f12_query_regex_and_quoted_identifiers() -> None:
    assert sync_server._TENANT_ID_RE.match("tenant-a\n") is None
    clean, err, status = sync_server._validate_readonly_query(
        'SELECT m.tenant_id AS tenant_id, "col; -- not comment" FROM memories m'
    )
    assert status == 200, err
    assert clean is not None
    _c2, _e2, st_spoof = sync_server._validate_readonly_query(
        "SELECT id, 'tenant-a' AS tenant_id FROM memories"
    )
    assert st_spoof == 403
