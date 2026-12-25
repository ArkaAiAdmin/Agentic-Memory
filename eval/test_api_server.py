#!/usr/bin/env python3
"""Integration tests for the REST and WebSocket API server.
"""

import json
import os
import socket as _socket
import sqlite3
import sys
import tempfile
import time

import pytest
import unittest
from pathlib import Path
from typing import Tuple

INSTALL_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(INSTALL_DIR))

from infra.memory_common import connection_pool
from infra.api_server import APIServer
from agentic_memory.client import MemoryClient


def _get_free_port() -> int:
    """Find an available port on localhost."""
    s = _socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _wait_for_server(host: str, port: int, timeout: float = 5.0) -> None:
    """Poll the server port until it accepts connections or timeout."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            s = _socket.create_connection((host, port), timeout=0.5)
            s.close()
            return
        except (OSError, ConnectionRefusedError):
            time.sleep(0.05)
    raise RuntimeError(f"Server {host}:{port} did not start within {timeout}s")


class TestAPIServer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp_dir = tempfile.mkdtemp(prefix="api_test_setup_")
        cls.db_path = Path(cls.tmp_dir) / "memory.db"
        cls.old_db_path = os.environ.get("MEMORY_DB_PATH")
        os.environ["MEMORY_DB_PATH"] = str(cls.db_path)
        os.environ["MEMORY_RERANKER_DISABLED"] = "true"
        cls.old_journal = os.environ.get("MEMORY_WRITE_JOURNAL_ENABLED")
        os.environ["MEMORY_WRITE_JOURNAL_ENABLED"] = "0"

        # Initialize database schema including migration 031 outbox events
        connection_pool.clear()
        from eval._fixtures import bootstrap_temp_db_clean

        bootstrap_temp_db_clean(cls.db_path)
        for cat in ("lessons", "decisions", "sessions", "projects", "architecture"):
            (Path(cls.tmp_dir) / "memory" / cat).mkdir(parents=True, exist_ok=True)

        cls.port = _get_free_port()
        cls.host = "127.0.0.1"
        cls.token = "test-api-token-0123456789abcdef"
        cls.server = APIServer(
            db_path=cls.db_path,
            agent_id="test-agent",
            host=cls.host,
            port=cls.port,
            token=cls.token,
        )
        cls.server.start()
        _wait_for_server(cls.host, cls.port)

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()
        connection_pool.clear()
        if cls.old_db_path is not None:
            os.environ["MEMORY_DB_PATH"] = cls.old_db_path
        else:
            os.environ.pop("MEMORY_DB_PATH", None)
        os.environ.pop("MEMORY_RERANKER_DISABLED", None)
        if cls.old_journal is not None:
            os.environ["MEMORY_WRITE_JOURNAL_ENABLED"] = cls.old_journal
        else:
            os.environ.pop("MEMORY_WRITE_JOURNAL_ENABLED", None)
        import shutil
        shutil.rmtree(cls.tmp_dir, ignore_errors=True)

    def setUp(self):
        # Clear SDK memories before each test
        client = MemoryClient(db_path=self.db_path)
        client.clear()

        from infra.cache import _search_cache

        _search_cache.clear()

        # Clear event outbox table to isolate tests
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("DELETE FROM memory_events")
        conn.commit()
        conn.close()

    def _http_request(self, path: str, method: str = "GET", body: dict | None = None, headers: dict | None = None, timeout: float = 30.0) -> Tuple[int, dict]:
        status, data = self.server.handle_request_direct(method=method, path=path, body=body, headers=headers)
        return status, data

    def test_health_check(self):
        status, data = self._http_request("/health")
        self.assertEqual(status, 200)
        self.assertIn(data["status"], ("healthy", "degraded"))
        self.assertIn("db_path", data)
        self.assertEqual(data["db_path"], Path(self.db_path).name)
        self.assertNotIn("/", data["db_path"])
        self.assertNotIn("\\", data["db_path"])
        self.assertIn("journal_pending", data)
        self.assertIn("dead_letter", data)
        # SEC (LOW-2): unauth /health must not leak agent identity
        self.assertNotIn("agent_id", data)

    def test_health_check_failure_sanitized_503(self):
        old_path = self.server.db_path
        try:
            self.server.db_path = "/nonexistent/invalid_dir/no_db.db"
            status, data = self._http_request("/health")
            self.assertEqual(status, 503)
            self.assertEqual(data["status"], "unhealthy")
            self.assertFalse(data["db_ok"])
            self.assertEqual(data["db_path"], "no_db.db")
            self.assertNotIn("/", data["db_path"])
            self.assertEqual(data["error"], "Database health probe failed")
            self.assertNotIn("/nonexistent", data["error"])
        finally:
            self.server.db_path = old_path

    def test_invalid_query_params_return_400(self):
        status, data = self._http_request("/api/v1/memories/search?query=test&limit=invalid")
        self.assertEqual(status, 400)
        self.assertIn("Invalid limit", data.get("error", ""))

        status, data = self._http_request("/api/v1/memories?limit=abc")
        self.assertEqual(status, 400)
        self.assertIn("Invalid limit", data.get("error", ""))

    def test_add_and_get_memory(self):
        # 1. Add memory
        status, data = self._http_request("/api/v1/memories", "POST", {
            "content": "User prefers spacing of 4 spaces in indentation",
            "tags": ["formatting", "python"],
            "category": "sdk",
            "is_global": False
        })
        self.assertEqual(status, 201)
        self.assertEqual(data["status"], "success")
        note_id = data["id"]
        self.assertTrue(note_id)

        # 2. Get details
        status, get_data = self._http_request(f"/api/v1/memories/{note_id}")
        self.assertEqual(status, 200)
        self.assertEqual(get_data["id"], note_id)
        self.assertEqual(get_data["content"], "User prefers spacing of 4 spaces in indentation")
        self.assertIn("formatting", get_data["tags"])
        self.assertEqual(get_data["category"], "sdk")

    def test_is_global_defaults_to_false(self):
        # G6: omitting is_global from the request body must default to False.
        # The REST server must NOT share writes into the global pool by
        # default (the pre-hardening default was True, a cross-tenant hole).
        # We capture the kwarg passed to MemoryClient.save rather than
        # asserting on a DB column, because is_global is not stored as a
        # standalone column on the memories table.
        captured = {}
        original_save = MemoryClient.save

        def fake_save(self, **kwargs):
            captured["is_global"] = kwargs.get("is_global")
            return "fake-note-id-" + str(kwargs.get("category", "x"))

        MemoryClient.save = fake_save  # type: ignore[assignment]
        try:
            status, data = self._http_request("/api/v1/memories", "POST", {
                "content": "default is_global regression check",
                "category": "sdk",
            })
        finally:
            MemoryClient.save = original_save
        self.assertEqual(status, 201)
        self.assertEqual(captured.get("is_global"), False,
                         "is_global must default to False when omitted from the body")

    @pytest.mark.timeout(90)
    def test_search_memories(self):
        # Add a record
        status, data = self._http_request("/api/v1/memories", "POST", {
            "content": "Rust memory safety is guaranteed by borrow checker",
            "tags": ["rust"],
            "is_global": False
        })
        self.assertEqual(status, 201)

        # Search via GET — use longer timeout (embedding model cold-start)
        status, data = self._http_request("/api/v1/memories/search?query=borrow+checker", timeout=60.0)
        self.assertEqual(status, 200)
        self.assertGreater(len(data["results"]), 0)
        self.assertEqual(data.get("count"), len(data["results"]))
        self.assertIn("Rust memory safety", data["results"][0]["content"])

        # Search via POST
        status, post_data = self._http_request("/api/v1/memories/search", "POST", {
            "query": "borrow checker",
            "limit": 5
        }, timeout=60.0)
        self.assertEqual(status, 200)
        self.assertGreater(len(post_data["results"]), 0)
        self.assertEqual(post_data.get("count"), len(post_data["results"]))
        self.assertEqual(post_data.get("query"), "borrow checker")
        self.assertIn("Rust memory safety", post_data["results"][0]["content"])

    def test_delete_memory(self):
        # Add memory
        status, data = self._http_request("/api/v1/memories", "POST", {
            "content": "Temporary scratchpad reminder",
            "is_global": False
        })
        note_id = data["id"]

        # Delete memory
        status, del_data = self._http_request(f"/api/v1/memories/{note_id}", "DELETE")
        self.assertEqual(status, 200)
        self.assertTrue(del_data["success"])

        # Getting deleted memory should return 410 (or 404 depending on trash state)
        status, get_data = self._http_request(f"/api/v1/memories/{note_id}")
        self.assertIn(status, (404, 410))

    def test_stats(self):
        status, data = self._http_request("/api/v1/memories/stats")
        self.assertEqual(status, 200)
        self.assertIn("memories", data)
        self.assertIn("vector_keys", data)

    def _ws_handshake(self, path: str = "/ws", extra_headers: str = "") -> Tuple[int, str]:
        """Open a raw socket, send a WS handshake, return (status, response)."""
        sock = _socket.create_connection((self.host, self.port), timeout=2.0)
        key = "dGhlIHNhbXBsZSBub25jZQ=="
        handshake = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {self.host}:{self.port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            f"{extra_headers}\r\n"
        )
        sock.sendall(handshake.encode("utf-8"))
        res = sock.recv(4096).decode("utf-8", errors="replace")
        sock.close()
        status = int(res.split(" ", 2)[1]) if res.startswith("HTTP/") else -1
        return status, res

    def test_websocket_subprotocol_auth_handshake(self):
        # Browser clients cannot set Authorization headers on WebSocket, so
        # the token rides in Sec-WebSocket-Protocol. RFC 6455 §4.2.2
        # requires the server to echo the chosen subprotocol, otherwise the
        # browser aborts the handshake.
        status, res = self._ws_handshake(
            extra_headers=f"Sec-WebSocket-Protocol: {self.token}\r\n"
        )
        self.assertEqual(status, 101, res)
        self.assertIn("Upgrade: websocket", res)
        self.assertIn(f"Sec-WebSocket-Protocol: {self.token}", res)

    def test_websocket_subprotocol_auth_rejects_mismatch(self):
        # Fail closed: subprotocols offered but none match the token.
        status, res = self._ws_handshake(
            extra_headers="Sec-WebSocket-Protocol: wrong-token\r\n"
        )
        self.assertEqual(status, 401, res)

    def test_websocket_token_query_rejected(self):
        # Auth-in-URL is an anti-pattern (leaks into access logs/proxies);
        # the ?token= query path must not be supported.
        status, res = self._ws_handshake(path=f"/ws?token={self.token}")
        self.assertEqual(status, 401, res)

    def test_websocket_ping_pong_and_broadcast(self):
        # Connect raw socket for WS handshake
        sock = _socket.create_connection((self.host, self.port), timeout=2.0)
        
        # Handshake
        key = "dGhlIHNhbXBsZSBub25jZQ=="
        handshake = (
            "GET /ws HTTP/1.1\r\n"
            f"Host: {self.host}:{self.port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Authorization: Bearer {self.token}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        sock.sendall(handshake.encode("utf-8"))
        
        res = sock.recv(1024).decode("utf-8")
        self.assertIn("101 Switching Protocols", res)
        self.assertIn("Upgrade: websocket", res)

        # Helper to send masked text frame
        def send_ws_text(payload_str: str):
            payload = payload_str.encode("utf-8")
            length = len(payload)
            header = bytearray([0x81])
            if length <= 125:
                header.append(length | 0x80)
            elif length <= 65535:
                header.append(126 | 0x80)
                header.extend(length.to_bytes(2, byteorder="big"))
            else:
                header.append(127 | 0x80)
                header.extend(length.to_bytes(8, byteorder="big"))
            masking_key = b"\x01\x02\x03\x04"
            header.extend(masking_key)
            masked = bytearray(payload[i] ^ masking_key[i % 4] for i in range(len(payload)))
            sock.sendall(bytes(header) + masked)

        # Helper to receive unmasked text frame
        def recv_ws_text() -> str:
            hdr = sock.recv(2)
            if not hdr or len(hdr) < 2:
                return ""
            payload_len = hdr[1] & 0x7F
            if payload_len == 126:
                payload_len = int.from_bytes(sock.recv(2), byteorder="big")
            elif payload_len == 127:
                payload_len = int.from_bytes(sock.recv(8), byteorder="big")
            
            data = b""
            while len(data) < payload_len:
                chunk = sock.recv(payload_len - len(data))
                if not chunk:
                    break
                data += chunk
            return data.decode("utf-8")

        # 1. Test ping-pong
        send_ws_text(json.dumps({"action": "ping"}))
        response = recv_ws_text()
        resp_obj = json.loads(response)
        self.assertEqual(resp_obj["event"], "pong")

        # 2. Test event broadcast on database change (insert)
        # Make a write to the database via MemoryClient
        client = MemoryClient(db_path=self.db_path)
        client.save(content="Broadcast test memory item", is_global=False)
        
        # The outbox broadcaster polls memory_events every 200ms.
        # Poll with retries to avoid timing races.
        sock.settimeout(0.5)
        broadcast_payload = ""
        for _attempt in range(10):
            try:
                broadcast_payload = recv_ws_text()
                if broadcast_payload:
                    break
            except _socket.timeout:
                continue
        self.assertTrue(broadcast_payload, "WS broadcast timed out after 5s")
        sock.settimeout(None)
        event_obj = json.loads(broadcast_payload)
        self.assertEqual(event_obj["event"], "memory_event")
        self.assertIn(event_obj["data"]["event_type"], ("memory_added", "memory_updated"))
        self.assertEqual(event_obj["data"]["payload"]["content"], "Broadcast test memory item")

        # Clean up socket
        sock.close()

    def test_query_comment_evasion_blocked(self):
        status, data = self._http_request("/api/v1/query", "POST", {
            "sql": "SELECT * FROM prin/**/cipals",
        })
        self.assertEqual(status, 403)
        self.assertIn("forbidden", data.get("error", "").lower())

    def test_query_literal_string_not_false_positive(self):
        status, data = self._http_request("/api/v1/query", "POST", {
            "sql": "SELECT content FROM memories WHERE content LIKE '%users%'",
        })
        self.assertEqual(status, 200)
        self.assertIn("results", data)

    def test_query_quoted_semicolon_allowed(self):
        status, data = self._http_request("/api/v1/query", "POST", {
            "sql": "SELECT content FROM memories WHERE content = 'test; with semicolon'",
        })
        self.assertEqual(status, 200)
        self.assertIn("results", data)

    def test_query_table_alias_and_qualifiers_allowed(self):
        status, data = self._http_request("/api/v1/query", "POST", {
            "sql": "SELECT m.id, m.content FROM memories AS m WHERE m.content LIKE '%users%'",
        })
        self.assertEqual(status, 200)
        self.assertIn("results", data)

    def test_query_case_insensitive_main_bypass_blocked(self):
        # N1: Case variations on table name and dbname (main.MEMORIES, MAIN.memories) must be blocked
        status, data = self._http_request("/api/v1/query", "POST", {
            "sql": "SELECT * FROM main.MEMORIES",
        })
        self.assertEqual(status, 403)
        self.assertEqual(data.get("error"), "Query forbidden")

        status, data = self._http_request("/api/v1/query", "POST", {
            "sql": "SELECT * FROM MAIN.memories",
        })
        self.assertEqual(status, 403)
        self.assertEqual(data.get("error"), "Query forbidden")

    def test_query_stacked_statements_blocked(self):
        status, data = self._http_request("/api/v1/query", "POST", {
            "sql": "SELECT 1; DROP TABLE memories;",
        })
        self.assertEqual(status, 400)
        self.assertIn("single", data.get("error", "").lower())

    def test_query_exploit_stacked_after_dash_string_blocked(self):
        # Exploit-shaped N3: string literal with dashes followed by stacked statement
        status, data = self._http_request("/api/v1/query", "POST", {
            "sql": "SELECT * FROM memories WHERE content = 'a--b'; DROP TABLE memories;",
        })
        self.assertEqual(status, 400)
        self.assertIn("single", data.get("error", "").lower())

    def test_query_error_sanitization(self):
        status, data = self._http_request("/api/v1/query", "POST", {
            "sql": "SELECT * FROM non_existent_table_12345",
        })
        self.assertEqual(status, 400)
        self.assertEqual(data.get("error"), "Query execution failed")

    def test_query_pragma_table_info_function_blocked(self):
        # N2: pragma_table_info function form must be blocked from schema inspection
        status, data = self._http_request("/api/v1/query", "POST", {
            "sql": "SELECT * FROM pragma_table_info('memories')",
        })
        self.assertEqual(status, 403)
        self.assertIn("pragma", data.get("error", "").lower())

    def test_query_string_literal_with_dashes_and_slashes_allowed(self):
        # N3: Strings containing -- or /* must not cause over-masking to EOL
        status, data = self._http_request("/api/v1/query", "POST", {
            "sql": "SELECT content FROM memories WHERE content = 'foo -- bar; baz /* still literal */'",
        })
        self.assertEqual(status, 200)
        self.assertIn("results", data)

    def test_kg_limits_clamped(self):
        # Insert 550 test entities inside try to strictly prove upper bound max clamp (500)
        from infra.db import open_db
        try:
            with open_db(self.db_path, write=True) as conn:
                for i in range(550):
                    conn.execute(
                        "INSERT OR IGNORE INTO kg_entities (id, name, entity_type) VALUES (?, ?, ?)",
                        (10000 + i, f"bulk_node_{i}", "entity"),
                    )

            # limit=2 should return at most 2 nodes (proving limit clamping)
            status, data = self._http_request("/api/v1/kg/nodes?limit=2", "GET")
            self.assertEqual(status, 200)
            self.assertIn("nodes", data)
            self.assertEqual(len(data["nodes"]), 2)

            # limit=-1 should clamp to 1 (min)
            status, data = self._http_request("/api/v1/kg/nodes?limit=-1", "GET")
            self.assertEqual(status, 200)
            self.assertIn("nodes", data)
            self.assertEqual(len(data["nodes"]), 1)

            # limit=999999 with 550 rows in DB strictly proves max clamp to exactly 500 rows
            status, data = self._http_request("/api/v1/kg/nodes?limit=999999", "GET")
            self.assertEqual(status, 200)
            self.assertIn("nodes", data)
            self.assertEqual(len(data["nodes"]), 500)
        finally:
            # Clean up seeded test entities so shared-DB counts are not polluted
            with open_db(self.db_path, write=True) as conn:
                conn.execute("DELETE FROM kg_entities WHERE name LIKE 'bulk\\_node\\_%' ESCAPE '\\'")

    def test_resolve_db_path_anchor_containment(self):
        from mcp_surface.mcp_verbs import _resolve_db_path
        with self.assertRaises(ValueError) as ctx:
            _resolve_db_path(db_path="/etc/passwd.sqlite")
        self.assertIn("outside allowed anchors", str(ctx.exception))

    def test_tool_call_authorization_denied_closed_mode(self):
        # 1. Anonymous HTTP tool call (empty authorization header) is rejected with 401
        status, data = self._http_request(
            "/api/v1/tools/call",
            "POST",
            {"tool": "memory_search", "args": {"query": "test"}},
            headers={"Authorization": ""},
        )
        self.assertEqual(status, 401)

        # 2. Invalid bearer token is rejected with 401
        status, data = self._http_request(
            "/api/v1/tools/call",
            "POST",
            {"tool": "memory_search", "args": {"query": "test"}},
            headers={"Authorization": "Bearer completely-invalid-token-xyz"},
        )
        self.assertEqual(status, 401)

        # 3. Fail-closed authorizer check when principal is None/unauthorized
        from infra.authorizer import mcp_authorize
        orig_mode = os.environ.get("MEMORY_AUTH_MODE")
        try:
            os.environ["MEMORY_AUTH_MODE"] = "closed"
            self.assertFalse(mcp_authorize(None, "write", "memory", db_path=self.db_path))
            self.assertFalse(mcp_authorize("", "write", "memory", db_path=self.db_path))
            self.assertFalse(mcp_authorize("unauthorized-user-999", "write", "memory", db_path=self.db_path))
        finally:
            if orig_mode is not None:
                os.environ["MEMORY_AUTH_MODE"] = orig_mode
            else:
                os.environ.pop("MEMORY_AUTH_MODE", None)

    def test_strict_token_hard_fails(self):
        from unittest.mock import patch
        from infra.api_server import APIServer
        with patch.dict(os.environ, {"MEMORY_API_STRICT_TOKEN": "1"}, clear=False):
            with self.assertRaises(ValueError) as ctx:
                APIServer(db_path=self.db_path, agent_id="test-agent", token="weak-short-token")
            self.assertIn("minimum security requirements", str(ctx.exception))

    def test_memory_note_importance_parameter(self):
        from mcp_surface.mcp_verbs import memory_note
        # Update action with importance parameter
        note_id = "lessons/test-importance-note"
        res = memory_note(
            note_id=note_id,
            action="update",
            content="Testing importance parameter",
            importance=5,
        )
        self.assertNotIn("Error", res)


    def test_like_escape_prevents_overmatching(self):
        from infra.db import open_db
        with open_db(self.db_path, write=True) as conn:
            conn.execute(
                "INSERT INTO kg_entities (name, entity_type) VALUES (?, ?)",
                ("bulk_node_alpha", "concept"),
            )
            conn.execute(
                "INSERT INTO kg_entities (name, entity_type) VALUES (?, ?)",
                ("bulk-node-bravo", "concept"),
            )
            # Delete with ESCAPE '\' must match literal underscore and delete only bulk_node_alpha
            conn.execute("DELETE FROM kg_entities WHERE name LIKE 'bulk\\_node\\_%' ESCAPE '\\'")

            cur = conn.execute("SELECT name FROM kg_entities WHERE name IN ('bulk_node_alpha', 'bulk-node-bravo')")
            remaining = [r[0] for r in cur.fetchall()]
            self.assertEqual(remaining, ["bulk-node-bravo"])
            conn.execute("DELETE FROM kg_entities WHERE name = 'bulk-node-bravo'")

    def test_non_ascii_token_returns_401_not_500(self):
        # timing_safe_compare should return 401 without throwing TypeError / 500 on unicode/non-ASCII
        status, data = self._http_request(
            "/api/v1/memories",
            "GET",
            headers={"Authorization": "Bearer café_token_ü_ñ"},
        )
        self.assertIn(status, (401, 403))
        self.assertNotEqual(status, 500)

    def test_importance_validation_roundtrip_and_rejection(self):
        # 1. Negative importance rejected with structured INVALID_PARAMS envelope
        status, data = self._http_request(
            "/api/v1/memories",
            "POST",
            body={"content": "Importance test negative", "importance": -1},
        )
        self.assertEqual(status, 400)
        self.assertEqual(data.get("code"), "INVALID_PARAMS")

        # 2. Overflow importance rejected
        status, data = self._http_request(
            "/api/v1/memories",
            "POST",
            body={"content": "Importance test overflow", "importance": 99},
        )
        self.assertEqual(status, 400)
        self.assertEqual(data.get("code"), "INVALID_PARAMS")

        # 3. Valid importance 4 accepted and round-trips
        status, data = self._http_request(
            "/api/v1/memories",
            "POST",
            body={"content": "Importance test valid 4", "importance": 4, "category": "sdk"},
        )
        self.assertEqual(status, 201)
        note_id = data["id"]

        # Read-back fidelity
        status, get_data = self._http_request(f"/api/v1/memories/{note_id}", "GET")
        self.assertEqual(status, 200)
        self.assertEqual(get_data.get("importance"), 4)

        # 3b. Boolean importance rejected (True is not a valid integer importance)
        status, bool_err = self._http_request(
            "/api/v1/memories",
            "POST",
            body={"content": "Importance test bool", "importance": True},
        )
        self.assertEqual(status, 400)
        self.assertEqual(bool_err.get("code"), "INVALID_PARAMS")

        # 3c. Patch with boolean importance rejected
        status, patch_bool_err = self._http_request(
            f"/api/v1/memories/{note_id}",
            "PATCH",
            body={"importance": True},
        )
        self.assertEqual(status, 400)
        self.assertEqual(patch_bool_err.get("code"), "INVALID_PARAMS")

        # 4. Patch with invalid importance rejected
        status, patch_err = self._http_request(
            f"/api/v1/memories/{note_id}",
            "PATCH",
            body={"importance": 0},
        )
        self.assertEqual(status, 400)
        self.assertEqual(patch_err.get("code"), "INVALID_PARAMS")

        # 5. Patch with valid importance 5 succeeds
        status, patch_ok = self._http_request(
            f"/api/v1/memories/{note_id}",
            "PATCH",
            body={"importance": 5},
        )
        self.assertEqual(status, 200)

        # Read-back after patch
        status, get_patched = self._http_request(f"/api/v1/memories/{note_id}", "GET")
        self.assertEqual(status, 200)
        self.assertEqual(get_patched.get("importance"), 5)

    def test_memory_client_importance_validation_rejects_bool_and_non_int(self):
        from agentic_memory.client import MemoryClient
        from agentic_memory.exceptions import ValidationError
        client = MemoryClient(db_path=self.db_path)
        with self.assertRaises(ValidationError):
            client.save("Content", importance=True)  # type: ignore
        with self.assertRaises(ValidationError):
            client.save("Content", importance=False)  # type: ignore
        with self.assertRaises(ValidationError):
            client.save("Content", importance=3.5)  # type: ignore

        note_id = client.save("Valid note for update test", importance=3)
        with self.assertRaises(ValidationError):
            client.update(note_id, importance=True)  # type: ignore
        with self.assertRaises(ValidationError):
            client.update(note_id, importance=False)  # type: ignore
        with self.assertRaises(ValidationError):
            client.update(note_id, importance=4.2)  # type: ignore

    def test_rate_limit_429_and_disable(self):
        # Save original rate limit
        orig_limit = getattr(self.server, "rate_limit", 600)
        orig_buckets = getattr(self.server, "_rate_buckets", {})
        try:
            # Set rate limit to 2
            self.server.rate_limit = 2
            self.server._rate_buckets = {}

            s1, _ = self._http_request("/api/v1/memories", "GET")
            s2, _ = self._http_request("/api/v1/memories", "GET")
            s3, data3 = self._http_request("/api/v1/memories", "GET")
            self.assertEqual(s1, 200)
            self.assertEqual(s2, 200)
            self.assertEqual(s3, 429)
            self.assertEqual(data3.get("error"), "Rate limit exceeded")

            # Disable rate limit by setting to 0
            self.server.rate_limit = 0
            self.server._rate_buckets = {}
            for _ in range(5):
                s, _ = self._http_request("/api/v1/memories", "GET")
                self.assertEqual(s, 200)
        finally:
            self.server.rate_limit = orig_limit
            self.server._rate_buckets = orig_buckets

    def test_tenant_isolation_get_and_patch(self):
        client = MemoryClient(db_path=self.db_path)
        note_alpha = client.save(content="Alpha secret content", tenant_id="tenant_alpha")
        note_beta = client.save(content="Beta normal content", tenant_id="default")

        # 1. Default tenant GET note_alpha must 404 (cross-tenant read blocked)
        status_get, data_get = self._http_request(f"/api/v1/memories/{note_alpha}", "GET")
        self.assertEqual(status_get, 404)
        self.assertIn("not found", data_get.get("error", "").lower())

        # 2. Default tenant PATCH note_alpha must 404 (cross-tenant write blocked)
        status_patch, data_patch = self._http_request(
            f"/api/v1/memories/{note_alpha}",
            "PATCH",
            body={"content": "Tampered by default tenant"},
        )
        self.assertEqual(status_patch, 404)
        self.assertIn("not found", data_patch.get("error", "").lower())

        # Verify note_alpha was NOT modified in the database
        res_alpha = client.get(note_alpha, tenant_id="tenant_alpha")
        self.assertIsNotNone(res_alpha)
        self.assertEqual(res_alpha.content, "Alpha secret content")

        # Verify client.get across tenants returns None
        self.assertIsNone(client.get(note_alpha, tenant_id="default"))
        # Verify client.update across tenants returns False
        self.assertFalse(client.update(note_alpha, content="Hacked", tenant_id="default"))

        # 3. Same-tenant (default) GET and PATCH on note_beta must succeed (200)
        s_beta_get, d_beta_get = self._http_request(f"/api/v1/memories/{note_beta}", "GET")
        self.assertEqual(s_beta_get, 200)
        self.assertEqual(d_beta_get["content"], "Beta normal content")

        s_beta_patch, d_beta_patch = self._http_request(
            f"/api/v1/memories/{note_beta}",
            "PATCH",
            body={"content": "Updated beta content"},
        )
        self.assertEqual(s_beta_patch, 200)
        self.assertEqual(d_beta_patch["status"], "updated")

    def test_importance_float_and_string_rejected(self):
        # POST with float or string importance must 400
        for bad_imp in (3.5, 4.2, "3", "5", True, False):
            status, data = self._http_request(
                "/api/v1/memories",
                "POST",
                body={"content": f"test {bad_imp}", "importance": bad_imp},
            )
            self.assertEqual(status, 400)
            self.assertEqual(data.get("code"), "INVALID_PARAMS")
            self.assertEqual(data.get("field"), "importance")

        # Create valid memory
        client = MemoryClient(db_path=self.db_path)
        nid = client.save(content="Valid note", importance=3)

        # PATCH with float or string importance must 400
        for bad_imp in (3.5, 4.2, "3", "5", True, False):
            status, data = self._http_request(
                f"/api/v1/memories/{nid}",
                "PATCH",
                body={"importance": bad_imp},
            )
            self.assertEqual(status, 400)
            self.assertEqual(data.get("code"), "INVALID_PARAMS")
            self.assertEqual(data.get("field"), "importance")

    def test_empty_patch_rejected_and_client_check(self):
        client = MemoryClient(db_path=self.db_path)
        nid = client.save(content="Existing note")

        # 1. Empty body to REST PATCH returns 400
        status, data = self._http_request(f"/api/v1/memories/{nid}", "PATCH", body={})
        self.assertEqual(status, 400)
        self.assertIn("No fields provided to update", data.get("error", ""))

        # 2. Empty body to nonexistent note returns 400
        status_none, data_none = self._http_request("/api/v1/memories/nonexistent-999", "PATCH", body={})
        self.assertEqual(status_none, 400)
        self.assertIn("No fields provided to update", data_none.get("error", ""))

        # 3. Client.update on empty updates checks existence & tenant containment
        self.assertFalse(client.update("nonexistent-999"))
        self.assertTrue(client.update(nid))
        self.assertFalse(client.update(nid, tenant_id="unowned_tenant"))

    def test_config_and_env_precedence_api_server(self):
        from unittest.mock import patch, MagicMock
        from infra.api_server import APIServer
        from infra.config import get_config

        cfg = get_config()
        # Fallback to config when env is unset
        with patch.dict(os.environ, {"MEMORY_API_RATE_LIMIT": ""}, clear=False):
            server = APIServer(db_path=self.db_path, port=0, agent_id="test-agent")
            try:
                self.assertEqual(server.rate_limit, cfg.api.rate_limit)
            finally:
                server.server_close()

        # Env takes precedence when set
        with patch.dict(os.environ, {"MEMORY_API_RATE_LIMIT": "1234"}, clear=False):
            server = APIServer(db_path=self.db_path, port=0, agent_id="test-agent")
            try:
                self.assertEqual(server.rate_limit, 1234)
            finally:
                server.server_close()

        # Invalid env falls back safely to config default without raising
        with patch.dict(os.environ, {"MEMORY_API_RATE_LIMIT": "garbage_not_int"}, clear=False):
            server = APIServer(db_path=self.db_path, port=0, agent_id="test-agent")
            try:
                self.assertEqual(server.rate_limit, cfg.api.rate_limit)
            finally:
                server.server_close()

        # Rate window default (60)
        with patch.dict(os.environ, {"MEMORY_API_RATE_WINDOW": ""}, clear=False):
            server = APIServer(db_path=self.db_path, port=0, agent_id="test-agent")
            try:
                self.assertEqual(server.rate_window, 60)
            finally:
                server.server_close()

        # Custom rate window
        with patch.dict(os.environ, {"MEMORY_API_RATE_WINDOW": "120"}, clear=False):
            server = APIServer(db_path=self.db_path, port=0, agent_id="test-agent")
            try:
                self.assertEqual(server.rate_window, 120)
            finally:
                server.server_close()

        # Invalid rate window falls back safely to 60 without raising
        for invalid_window in ("invalid_window", "garbage_not_int", "not_a_number", "-"):
            with patch.dict(os.environ, {"MEMORY_API_RATE_WINDOW": invalid_window}, clear=False):
                server = APIServer(db_path=self.db_path, port=0, agent_id="test-agent")
                try:
                    self.assertEqual(server.rate_window, 60)
                finally:
                    server.server_close()

        # Strict token precedence:
        # 1. Env MEMORY_API_STRICT_TOKEN=0 overrides config strict_token=True (warns instead of raising)
        with patch.dict(os.environ, {"MEMORY_API_STRICT_TOKEN": "0"}, clear=False):
            with patch("infra.config.get_config") as mock_get_config:
                mock_cfg = MagicMock()
                mock_cfg.api.strict_token = True
                mock_cfg.api.rate_limit = 600
                mock_get_config.return_value = mock_cfg
                server = APIServer(db_path=self.db_path, port=0, agent_id="test-agent", token="short")
                try:
                    self.assertEqual(server.token, "short")
                finally:
                    server.server_close()

        # 2. Env MEMORY_API_STRICT_TOKEN=1 overrides config strict_token=False (raises ValueError)
        with patch.dict(os.environ, {"MEMORY_API_STRICT_TOKEN": "1"}, clear=False):
            with patch("infra.config.get_config") as mock_get_config:
                mock_cfg = MagicMock()
                mock_cfg.api.strict_token = False
                mock_cfg.api.rate_limit = 600
                mock_get_config.return_value = mock_cfg
                with self.assertRaises(ValueError):
                    APIServer(db_path=self.db_path, port=0, agent_id="test-agent", token="short")

        # 3. Weak token with strict_token=True in config raises ValueError when env is unset
        with patch.dict(os.environ, {"MEMORY_API_STRICT_TOKEN": ""}, clear=False):
            with patch("infra.config.get_config") as mock_get_config:
                mock_cfg = MagicMock()
                mock_cfg.api.strict_token = True
                mock_cfg.api.rate_limit = 600
                mock_get_config.return_value = mock_cfg
                with self.assertRaises(ValueError):
                    APIServer(db_path=self.db_path, port=0, agent_id="test-agent", token="short")

        # 4. Weak token with strict_token=False in config does not raise when env is unset
        with patch.dict(os.environ, {"MEMORY_API_STRICT_TOKEN": ""}, clear=False):
            with patch("infra.config.get_config") as mock_get_config:
                mock_cfg = MagicMock()
                mock_cfg.api.strict_token = False
                mock_cfg.api.rate_limit = 600
                mock_get_config.return_value = mock_cfg
                server = APIServer(db_path=self.db_path, port=0, agent_id="test-agent", token="short")
                try:
                    self.assertEqual(server.token, "short")
                finally:
                    server.server_close()

    def _mint_principal_headers(
        self,
        principal_id: str,
        tenant_id: str,
        *,
        roles: tuple[tuple[str, str, str, list[tuple[str, str]]], ...] = (),
        x_tenant_id: str | None = None,
    ) -> dict[str, str]:
        """Seed a principal (+ optional roles/policies) and return JWT bearer headers."""
        from infra.authlib_sso import sign_token

        sub = f"sub-{principal_id}"
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute(
                "INSERT OR REPLACE INTO principals (id, kind, display_name, tenant_id, created_at, updated_at) "
                "VALUES (?, 'user', ?, ?, datetime('now'), datetime('now'))",
                (principal_id, principal_id, tenant_id),
            )
            conn.execute(
                "INSERT OR REPLACE INTO principal_identities (principal_id, provider, external_sub, tenant_id, created_at) "
                "VALUES (?, 'oidc', ?, ?, datetime('now'))",
                (principal_id, sub, tenant_id),
            )
            for role_id, role_name, role_tenant, policies in roles:
                conn.execute(
                    "INSERT OR IGNORE INTO roles (id, name, tenant_id, description) VALUES (?, ?, ?, '')",
                    (role_id, role_name, role_tenant),
                )
                for resource, action in policies:
                    conn.execute(
                        "INSERT INTO policies (role_id, resource, action) VALUES (?, ?, ?)",
                        (role_id, resource, action),
                    )
                conn.execute(
                    "INSERT OR IGNORE INTO role_bindings (principal_id, role_id, granted_at, granted_by) "
                    "VALUES (?, ?, datetime('now'), 'test')",
                    (principal_id, role_id),
                )
            conn.commit()
            token, _kid = sign_token(
                conn,
                {"sub": sub, "provider": "oidc", "tenant_id": tenant_id},
                expires_in=3600,
            )
        finally:
            conn.close()
        hdrs = {"Authorization": f"Bearer {token}"}
        if x_tenant_id is not None:
            hdrs["X-Tenant-ID"] = x_tenant_id
        return hdrs

    def test_categories_tenant_isolation(self):
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute("DELETE FROM memories WHERE id LIKE 'mem-cat-%'")
            conn.execute(
                "INSERT INTO memories (id, content, category, tenant_id) VALUES (?, ?, ?, ?)",
                ("mem-cat-1", "Alpha memory", "cat_alpha", "tenant_alpha"),
            )
            conn.execute(
                "INSERT INTO memories (id, content, category, tenant_id) VALUES (?, ?, ?, ?)",
                ("mem-cat-2", "Beta memory", "cat_beta", "tenant_beta"),
            )
            conn.execute(
                "INSERT INTO memories (id, content, category, tenant_id, deleted_at) VALUES (?, ?, ?, ?, ?)",
                ("mem-cat-3", "Deleted alpha memory", "cat_deleted", "tenant_alpha", "2026-09-01T00:00:00Z"),
            )
            conn.commit()
        finally:
            conn.close()

        alpha_hdrs = self._mint_principal_headers(
            "cat-alpha-reader",
            "tenant_alpha",
            roles=(("r-cat-alpha", "memory:reader", "tenant_alpha", [("memory", "read")]),),
        )
        beta_hdrs = self._mint_principal_headers(
            "cat-beta-reader",
            "tenant_beta",
            roles=(("r-cat-beta", "memory:reader", "tenant_beta", [("memory", "read")]),),
        )
        empty_hdrs = self._mint_principal_headers(
            "cat-empty-reader",
            "tenant_empty",
            roles=(("r-cat-empty", "memory:reader", "tenant_empty", [("memory", "read")]),),
        )

        status, data_alpha = self._http_request("/api/v1/memories/categories", headers=alpha_hdrs)
        self.assertEqual(status, 200)
        categories_alpha = data_alpha.get("categories", [])
        self.assertIn("cat_alpha", categories_alpha)
        self.assertNotIn("cat_beta", categories_alpha)
        self.assertNotIn("cat_deleted", categories_alpha)

        status, data_beta = self._http_request("/api/v1/memories/categories", headers=beta_hdrs)
        self.assertEqual(status, 200)
        categories_beta = data_beta.get("categories", [])
        self.assertIn("cat_beta", categories_beta)
        self.assertNotIn("cat_alpha", categories_beta)

        # Cross-tenant direct memory access returns 404 (isolation beyond aggregate categories listing)
        status, data = self._http_request("/api/v1/memories/mem-cat-1", headers=beta_hdrs)
        self.assertEqual(status, 404)
        self.assertIn("not found", data.get("error", "").lower())

        status, data = self._http_request("/api/v1/memories/mem-cat-2", headers=alpha_hdrs)
        self.assertEqual(status, 404)
        self.assertIn("not found", data.get("error", "").lower())

        # Non-existent memory returns 404
        status, data = self._http_request("/api/v1/memories/nonexistent-cat-mem", headers=alpha_hdrs)
        self.assertEqual(status, 404)
        self.assertIn("not found", data.get("error", "").lower())

        # Soft-deleted memory returns 410 Gone
        status, data = self._http_request("/api/v1/memories/mem-cat-3", headers=alpha_hdrs)
        self.assertEqual(status, 410)
        self.assertIn("soft-deleted", data.get("error", "").lower())

        # Empty categories for tenant without memories returns 200 with empty list
        status, data_empty = self._http_request("/api/v1/memories/categories", headers=empty_hdrs)
        self.assertEqual(status, 200)
        self.assertEqual(data_empty.get("categories"), [])

    def test_tools_call_tenant_injection(self):
        from unittest.mock import patch
        import mcp_surface.mcp_tools as tools
        import agent_context

        # Authenticate as a resolved global-admin JWT principal so X-Tenant-ID switching is authorized
        admin_hdrs_42 = self._mint_principal_headers(
            "tools-global-admin",
            "default",
            roles=(("999", "ops:admin", "default", [("ops", "admin"), ("memory", "read"), ("memory", "write"), ("memory", "admin")]),),
            x_tenant_id="authenticated-tenant-42",
        )
        admin_hdrs_blank = dict(admin_hdrs_42)
        admin_hdrs_blank["X-Tenant-ID"] = ""

        received_kwargs = {}
        captured_agent = []

        def dummy_search(*args, **kwargs):
            received_kwargs.update(kwargs)
            captured_agent.append(agent_context.get_agent().agent_id)
            return json.dumps({"results": []})

        with patch.object(tools, "memory_search", dummy_search):
            # 1. Caller supplies a spoofed tenant_id; server overrides with authenticated tenant
            status, data = self._http_request(
                "/api/v1/tools/call",
                method="POST",
                body={
                    "tool": "memory_search",
                    "arguments": {
                        "query": "test query",
                        "tenant_id": "malicious-spoofed-tenant",
                    },
                },
                headers=admin_hdrs_42,
            )
            self.assertEqual(status, 200)
            self.assertEqual(received_kwargs.get("tenant_id"), "authenticated-tenant-42")
            self.assertTrue(len(captured_agent) > 0 and captured_agent[-1] is not None)

            # 2. Blank X-Tenant-ID collapses to "default"
            received_kwargs.clear()
            status, data = self._http_request(
                "/api/v1/tools/call",
                method="POST",
                body={
                    "tool": "memory_search",
                    "arguments": {
                        "query": "test query",
                    },
                },
                headers=admin_hdrs_blank,
            )
            self.assertEqual(status, 200)
            self.assertEqual(received_kwargs.get("tenant_id"), "default")

    def test_non_admin_spoofed_header_write_denied(self):
        """Verify that a non-admin principal sending a spoofed X-Tenant-ID header
        for a write or delete operation is denied with HTTP 403 at authz boundary."""
        from unittest.mock import patch
        import mcp_surface.mcp_tools as tools

        alpha_writer_hdrs = self._mint_principal_headers(
            "non-admin-alpha-writer",
            "tenant_alpha",
            roles=(("888", "memory:writer", "tenant_alpha", [("memory", "write"), ("memory", "read")]),),
        )
        spoofed_hdrs = dict(alpha_writer_hdrs)
        spoofed_hdrs["X-Tenant-ID"] = "victim_tenant"

        def dummy_save(*args, **kwargs):
            return json.dumps({"id": "mem-dummy-1", "status": "saved"})

        try:
            with patch.object(tools, "memory_save", dummy_save):
                # 1. Non-admin principal sends spoofed X-Tenant-ID header -> denied with 403
                status, data = self._http_request(
                    "/api/v1/tools/call",
                    method="POST",
                    body={
                        "tool": "memory_save",
                        "arguments": {
                            "content": "Malicious cross-tenant save attempt",
                        },
                    },
                    headers=spoofed_hdrs,
                )
                self.assertEqual(status, 403)
                self.assertIn("tenant", data.get("error", "").lower())

                # 2. Legitimate write within principal's own tenant (tenant_alpha) is allowed
                status, data = self._http_request(
                    "/api/v1/tools/call",
                    method="POST",
                    body={
                        "tool": "memory_save",
                        "arguments": {
                            "content": "Legitimate save in own tenant",
                        },
                    },
                    headers=alpha_writer_hdrs,
                )
                self.assertEqual(status, 200)

                # 3. Create a memory in tenant_alpha and verify cross-tenant write via PATCH with victim_tenant is denied with 403
                status_create, data_create = self._http_request(
                    "/api/v1/memories",
                    method="POST",
                    body={"content": "Alpha memory for scoping test"},
                    headers=alpha_writer_hdrs,
                )
                self.assertEqual(status_create, 201)
                created_id = data_create["id"]

                status_patch, data_patch = self._http_request(
                    f"/api/v1/memories/{created_id}",
                    method="PATCH",
                    body={"content": "Attempted cross-tenant overwrite"},
                    headers=spoofed_hdrs,
                )
                self.assertEqual(status_patch, 403)
                # And verify a separate victim_tenant principal gets 404 (not found in their tenant)
                victim_hdrs = self._mint_principal_headers(
                    "victim-writer",
                    "victim_tenant",
                    roles=(("889", "memory:writer", "victim_tenant", [("memory", "write"), ("memory", "read")]),),
                )
                status_victim, data_victim = self._http_request(
                    f"/api/v1/memories/{created_id}",
                    method="PATCH",
                    body={"content": "Attempted cross-tenant overwrite"},
                    headers=victim_hdrs,
                )
                self.assertEqual(status_victim, 404)
                self.assertIn("not found", data_victim.get("error", "").lower())
        finally:
            conn = sqlite3.connect(str(self.db_path))
            try:
                conn.execute("DELETE FROM role_bindings WHERE principal_id IN ('non-admin-alpha-writer', 'victim-writer')")
                conn.execute("DELETE FROM roles WHERE id IN (888, 889)")
                conn.execute("DELETE FROM policies WHERE role_id IN (888, 889)")
                conn.execute("DELETE FROM principal_identities WHERE principal_id IN ('non-admin-alpha-writer', 'victim-writer')")
                conn.execute("DELETE FROM principals WHERE id IN ('non-admin-alpha-writer', 'victim-writer')")
                conn.commit()
            finally:
                conn.close()

    def test_search_and_list_dual_emit_id_and_note_id(self):
        # 1. Create a memory
        status, data = self._http_request(
            "/api/v1/memories",
            "POST",
            {"content": "Dual emission verification note 12345", "category": "decisions", "tags": ["dual_test"]},
        )
        self.assertEqual(status, 201)
        created_id = data["id"]

        # 2. Test GET /api/v1/memories/<id>
        status, get_data = self._http_request(f"/api/v1/memories/{created_id}", "GET")
        self.assertEqual(status, 200)
        self.assertEqual(get_data["id"], created_id)
        self.assertEqual(get_data["note_id"], created_id)

        # 3. Test GET /api/v1/memories (list)
        status, list_data = self._http_request("/api/v1/memories?limit=10", "GET")
        self.assertEqual(status, 200)
        self.assertIn("memories", list_data)
        found = [m for m in list_data["memories"] if m["id"] == created_id]
        self.assertTrue(len(found) > 0)
        self.assertEqual(found[0]["id"], created_id)
        self.assertEqual(found[0]["note_id"], created_id)

        # 4. Test GET /api/v1/memories/search
        status, search_data = self._http_request("/api/v1/memories/search?query=12345", "GET")
        self.assertEqual(status, 200)
        self.assertIn("results", search_data)
        s_found = [r for r in search_data["results"] if r["id"] == created_id]
        self.assertTrue(len(s_found) > 0)
        self.assertEqual(s_found[0]["id"], created_id)
        self.assertEqual(s_found[0]["note_id"], created_id)

        # 5. Test POST /api/v1/memories/search
        status, post_search_data = self._http_request(
            "/api/v1/memories/search",
            "POST",
            {"query": "12345", "limit": 10},
        )
        self.assertEqual(status, 200)
        self.assertIn("results", post_search_data)
        ps_found = [r for r in post_search_data["results"] if r["id"] == created_id]
        self.assertTrue(len(ps_found) > 0)
        self.assertEqual(ps_found[0]["id"], created_id)
        self.assertEqual(ps_found[0]["note_id"], created_id)

    def test_get_beliefs_endpoint(self):
        from infra.db import open_db
        from belief.belief_lifecycle import ensure_belief_assertion
        with open_db(self.db_path, write=True) as conn:
            conn.execute(
                "INSERT OR IGNORE INTO kg_facts (id, subject, predicate, object, confidence) "
                "VALUES (88801, 'HighConfSubject', 'relates_to', 'TargetA', 0.95)"
            )
            conn.execute(
                "INSERT OR IGNORE INTO kg_facts (id, subject, predicate, object, confidence) "
                "VALUES (88802, 'LowConfSubject', 'relates_to', 'TargetB', 0.35)"
            )
            ensure_belief_assertion(conn, 88801, belief_status="active", confidence=0.95)
            ensure_belief_assertion(conn, 88802, belief_status="active", confidence=0.35)

        # 1. No filter returns all active beliefs
        status, data = self._http_request("/api/v1/beliefs", "GET")
        self.assertEqual(status, 200)
        self.assertIn("beliefs", data)
        self.assertIn("count", data)
        self.assertIsInstance(data["beliefs"], list)
        contents = [b["content"] for b in data["beliefs"]]
        self.assertTrue(any("HighConfSubject" in c for c in contents))
        self.assertTrue(any("LowConfSubject" in c for c in contents))

        # 1b. min_confidence=0.0 (IDE default) treats absent/<=0 as no-filter
        status_zero, data_zero = self._http_request("/api/v1/beliefs?min_confidence=0.0", "GET")
        self.assertEqual(status_zero, 200)
        zero_contents = [b["content"] for b in data_zero["beliefs"]]
        self.assertTrue(any("HighConfSubject" in c for c in zero_contents))
        self.assertTrue(any("LowConfSubject" in c for c in zero_contents))

        # 2. min_confidence acts as ceiling (< min_confidence) to retrieve beliefs needing review (MCP parity)
        status_filtered, data_filtered = self._http_request("/api/v1/beliefs?min_confidence=0.5", "GET")
        self.assertEqual(status_filtered, 200)
        filtered_contents = [b["content"] for b in data_filtered["beliefs"]]
        self.assertTrue(all(b["confidence"] < 0.5 for b in data_filtered["beliefs"]))
        self.assertTrue(any("LowConfSubject" in c for c in filtered_contents))
        self.assertFalse(any("HighConfSubject" in c for c in filtered_contents))

    def test_kg_nodes_query_filter_and_explore(self):
        from infra.db import open_db
        with open_db(self.db_path, write=True) as conn:
            conn.execute(
                "INSERT OR IGNORE INTO kg_entities (id, name, entity_type) VALUES (99991, 'UniqueQuantumEngine', 'technology')"
            )

        try:
            # Query with substring and verify case-insensitivity
            status, data = self._http_request("/api/v1/kg/nodes?query=quantum", "GET")
            self.assertEqual(status, 200)
            self.assertIn("nodes", data)
            matched = [n for n in data["nodes"] if n["id"] == "99991"]
            self.assertEqual(len(matched), 1)
            self.assertEqual(matched[0]["name"], "UniqueQuantumEngine")

            # Query explore endpoint and verify structured response
            status_exp, data_exp = self._http_request("/api/v1/kg/explore", "GET")
            self.assertEqual(status_exp, 200)
            self.assertIn("nodes", data_exp)
            self.assertIn("edges", data_exp)
            self.assertIn("stats", data_exp)
            self.assertIsInstance(data_exp["nodes"], list)
            self.assertIsInstance(data_exp["edges"], list)
            self.assertIsInstance(data_exp["stats"], dict)
        finally:
            with open_db(self.db_path, write=True) as conn:
                conn.execute("DELETE FROM kg_entities WHERE id = 99991")


if __name__ == "__main__":
    unittest.main()
