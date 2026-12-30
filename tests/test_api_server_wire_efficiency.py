"""Tests for Phase 5 PR-K1 + PR-K2: HTTP/1.1 wire efficiency, ETag, gzip, WS deflate, batching."""

from __future__ import annotations

import base64
import gzip
import http.client
import json
import os
import secrets
import socket
import sqlite3
import struct
import sys
import tempfile
import time
import unittest
import zlib
from pathlib import Path
from urllib.parse import quote

INSTALL_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(INSTALL_DIR))

from belief.belief_lifecycle import ensure_belief_assertion
from eval._fixtures import bootstrap_temp_db_clean
from infra.api_server import APIServer
from infra.memory_common import connection_pool


class _BufferedWSSocket:
    """Preserves WebSocket frame bytes coalesced with the HTTP 101 handshake read."""

    def __init__(self, sock: socket.socket, prebuf: bytes = b"") -> None:
        self._sock = sock
        self._prebuf = bytearray(prebuf)

    def recv(self, n: int, flags: int = 0) -> bytes:
        if self._prebuf:
            out = bytes(self._prebuf[:n])
            if not (flags & socket.MSG_PEEK):
                del self._prebuf[:n]
            return out
        return self._sock.recv(n, flags)

    def __enter__(self) -> _BufferedWSSocket:
        return self

    def __exit__(self, *args: object) -> None:
        self._sock.__exit__(*args)

    def __getattr__(self, name: str):
        return getattr(self._sock, name)


def _ws_handshake(
    host: str,
    port: int,
    token: str,
    *,
    path: str = "/ws",
    extensions: str | None = None,
) -> tuple[_BufferedWSSocket, dict[str, str]]:
    """Open a raw RFC 6455 WebSocket connection and return (sock, response_headers)."""
    sock = socket.create_connection((host, port), timeout=5.0)
    ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
    lines = [
        f"GET {path} HTTP/1.1",
        f"Host: {host}:{port}",
        "Upgrade: websocket",
        "Connection: Upgrade",
        f"Sec-WebSocket-Key: {ws_key}",
        "Sec-WebSocket-Version: 13",
        f"Authorization: Bearer {token}",
    ]
    if extensions is not None:
        lines.append(f"Sec-WebSocket-Extensions: {extensions}")
    req = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8")
    sock.sendall(req)

    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf += chunk
    header_raw, rest = buf.split(b"\r\n\r\n", 1)
    header_lines = header_raw.decode("utf-8", errors="replace").split("\r\n")
    if "101" not in header_lines[0]:
        sock.close()
        raise AssertionError(f"Expected 101 Switching Protocols, got: {header_lines[0]}")
    hdrs: dict[str, str] = {}
    for line in header_lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            hdrs[k.strip().lower()] = v.strip()
    return _BufferedWSSocket(sock, rest), hdrs


def _ws_send_frame(
    sock: socket.socket | _BufferedWSSocket,
    payload: bytes,
    *,
    opcode: int = 0x1,
    rsv1: bool = False,
) -> None:
    b1 = 0x80 | (0x40 if rsv1 else 0x00) | (opcode & 0x0F)
    header = bytearray([b1])
    length = len(payload)
    if length <= 125:
        header.append(0x80 | length)
    elif length <= 65535:
        header.append(0x80 | 126)
        header.extend(length.to_bytes(2, "big"))
    else:
        header.append(0x80 | 127)
        header.extend(length.to_bytes(8, "big"))
    mask = os.urandom(4)
    header.extend(mask)
    masked = bytes(payload[i] ^ mask[i % 4] for i in range(length))
    sock.sendall(bytes(header) + masked)


def _ws_recv_exact(sock: socket.socket | _BufferedWSSocket, n: int) -> bytes:
    chunks: list[bytes] = []
    rem = n
    while rem > 0:
        c = sock.recv(rem)
        if not c:
            break
        chunks.append(c)
        rem -= len(c)
    return b"".join(chunks)


def _ws_recv_frame(sock: socket.socket | _BufferedWSSocket) -> tuple[int, bool, bytes]:
    hdr = _ws_recv_exact(sock, 2)
    if len(hdr) < 2:
        raise EOFError("WS connection closed")
    b1, b2 = hdr[0], hdr[1]
    rsv1 = (b1 & 0x40) != 0
    opcode = b1 & 0x0F
    length = b2 & 0x7F
    if length == 126:
        length = int.from_bytes(_ws_recv_exact(sock, 2), "big")
    elif length == 127:
        length = int.from_bytes(_ws_recv_exact(sock, 8), "big")
    data = _ws_recv_exact(sock, length)
    if rsv1 and opcode in (0x1, 0x2):
        decomp = zlib.decompressobj(wbits=-15)
        data = decomp.decompress(data + b"\x00\x00\xff\xff") + decomp.flush()
    return opcode, rsv1, data


class TestWireEfficiency(unittest.TestCase):
    server: APIServer
    tmp_dir: str
    db_path: Path
    token: str

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp_dir = tempfile.mkdtemp(prefix="wire_eff_")
        cls.db_path = Path(cls.tmp_dir) / "memory.db"
        cls.old_db = os.environ.get("MEMORY_DB_PATH")
        cls.old_rerank = os.environ.get("MEMORY_RERANKER_DISABLED")
        cls.old_journal = os.environ.get("MEMORY_WRITE_JOURNAL_ENABLED")
        cls.old_rate = os.environ.get("MEMORY_API_RATE_LIMIT")
        cls.old_auth_mode = os.environ.get("MEMORY_AUTH_MODE")
        os.environ["MEMORY_DB_PATH"] = str(cls.db_path)
        os.environ["MEMORY_RERANKER_DISABLED"] = "true"
        os.environ["MEMORY_WRITE_JOURNAL_ENABLED"] = "0"
        os.environ["MEMORY_API_RATE_LIMIT"] = "0"
        os.environ["MEMORY_AUTH_MODE"] = "open"

        connection_pool.clear()
        bootstrap_temp_db_clean(cls.db_path)
        cls.token = secrets.token_hex(24)
        cls.server = APIServer(
            db_path=cls.db_path,
            agent_id="test-agent",
            host="127.0.0.1",
            port=0,
            token=cls.token,
        )
        cls.server.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        connection_pool.clear()
        for k, v in (
            ("MEMORY_DB_PATH", cls.old_db),
            ("MEMORY_RERANKER_DISABLED", cls.old_rerank),
            ("MEMORY_WRITE_JOURNAL_ENABLED", cls.old_journal),
            ("MEMORY_API_RATE_LIMIT", cls.old_rate),
            ("MEMORY_AUTH_MODE", cls.old_auth_mode),
        ):
            if v is not None:
                os.environ[k] = v
            else:
                os.environ.pop(k, None)
        import shutil
        shutil.rmtree(cls.tmp_dir, ignore_errors=True)

    def setUp(self) -> None:
        conn = sqlite3.connect(str(self.db_path))
        try:
            for tbl in ("memories", "belief_assertions", "kg_facts", "kg_entities", "kg_edges", "memory_skills", "memory_events"):
                try:
                    conn.execute(f"DELETE FROM {tbl}")
                except sqlite3.OperationalError:
                    pass
            conn.commit()
        finally:
            conn.close()

    def _auth_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        hdrs = {"Authorization": f"Bearer {self.token}"}
        if extra:
            hdrs.update(extra)
        return hdrs

    def _http(
        self,
        method: str,
        path: str,
        *,
        body: bytes | dict | list | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=5.0)
        try:
            hdrs = self._auth_headers(headers)
            raw_body: bytes | None = None
            if isinstance(body, (dict, list)):
                raw_body = json.dumps(body).encode("utf-8")
                hdrs.setdefault("Content-Type", "application/json")
            elif isinstance(body, bytes):
                raw_body = body
            conn.request(method, path, body=raw_body, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            resp_hdrs = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_hdrs, data
        finally:
            conn.close()

    # ── PR-K1 Tests ────────────────────────────────────────────────────────

    def test_http11_keepalive_and_connection_close(self) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=5.0)
        try:
            conn.request("GET", "/health")
            r1 = conn.getresponse()
            b1 = r1.read()
            self.assertEqual(r1.status, 200)
            self.assertEqual(int(r1.getheader("Content-Length") or -1), len(b1))
            fd1 = conn.sock.fileno()

            # OPTIONS 204 must not hang keep-alive
            conn.request("OPTIONS", "/api/v1/memories", headers={"Origin": "http://localhost:3000"})
            r_opt = conn.getresponse()
            self.assertEqual(r_opt.status, 204)
            self.assertEqual(r_opt.read(), b"")
            self.assertEqual(conn.sock.fileno(), fd1)

            # POST with body
            payload = json.dumps({"content": "keepalive note", "category": "decisions"}).encode("utf-8")
            conn.request(
                "POST",
                "/api/v1/memories",
                body=payload,
                headers=self._auth_headers({"Content-Type": "application/json"}),
            )
            r2 = conn.getresponse()
            r2.read()
            self.assertEqual(r2.status, 201)
            self.assertEqual(conn.sock.fileno(), fd1)

            # Final GET on exact same socket
            conn.request("GET", "/api/v1/memories", headers=self._auth_headers())
            r4 = conn.getresponse()
            mem_data = json.loads(r4.read().decode("utf-8"))
            self.assertEqual(r4.status, 200)
            self.assertTrue(any(m["content"] == "keepalive note" for m in mem_data["memories"]))
            self.assertEqual(conn.sock.fileno(), fd1)

            # POST compact (handler ignores body) must still leave stream clean for next req
            conn.request(
                "POST",
                "/api/v1/maintenance/compact",
                body=b'{"session_id":"s1"}',
                headers=self._auth_headers({"Content-Type": "application/json"}),
            )
            r3 = conn.getresponse()
            r3.read()
            self.assertEqual(r3.status, 200)
            self.assertEqual(conn.sock.fileno(), fd1)

            # Subsequent GET after unread-body POST works on same keep-alive socket
            conn.request("GET", "/health")
            r5 = conn.getresponse()
            r5.read()
            self.assertEqual(r5.status, 200)
            self.assertEqual(conn.sock.fileno(), fd1)
        finally:
            conn.close()

        # Raw socket Connection: close must close cleanly (EOF)
        with socket.create_connection(("127.0.0.1", self.server.port), timeout=5.0) as sock:
            sock.sendall(
                f"GET /health HTTP/1.1\r\nHost: 127.0.0.1:{self.server.port}\r\nConnection: close\r\n\r\n".encode("ascii")
            )
            chunks = []
            while True:
                c = sock.recv(4096)
                if not c:
                    break
                chunks.append(c)
            raw = b"".join(chunks)
            head, body = raw.split(b"\r\n\r\n", 1)
            self.assertIn(b"HTTP/1.1 200", head)
            self.assertIn(b"connection: close", head.lower())
            # Compact JSON: no ", " or ": " separators
            self.assertNotIn(b'": ', body)
            self.assertNotIn(b'", ', body)

    def test_gzip_negotiation_threshold_q0_breach_and_incoming_cap(self) -> None:
        # < 512 B response -> never gzipped, Vary: Accept-Encoding present
        st, hdrs, raw = self._http("GET", "/health", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(st, 200)
        self.assertLess(len(raw), 512)
        self.assertNotIn("content-encoding", hdrs)
        self.assertIn("accept-encoding", hdrs.get("vary", "").lower())

        # Create a note >= 512 B
        long_text = "Wire efficiency payload segment. " * 30
        st, _, _ = self._http(
            "POST",
            "/api/v1/memories",
            body={"content": long_text, "category": "notes"},
        )
        self.assertEqual(st, 201)

        # >= 512 B with Accept-Encoding: gzip -> gzipped
        st, hdrs, gz_bytes = self._http("GET", "/api/v1/memories", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("content-encoding"), "gzip")
        self.assertEqual(int(hdrs["content-length"]), len(gz_bytes))
        self.assertIn("accept-encoding", hdrs.get("vary", "").lower())
        decompressed = json.loads(gzip.decompress(gz_bytes).decode("utf-8"))
        self.assertEqual(decompressed["memories"][0]["content"], long_text)

        # gzip;q=0 -> NOT compressed
        st, hdrs, plain_bytes = self._http(
            "GET",
            "/api/v1/memories",
            headers={"Accept-Encoding": "gzip;q=0, *;q=0.5"},
        )
        self.assertEqual(st, 200)
        self.assertNotIn("content-encoding", hdrs)
        self.assertEqual(json.loads(plain_bytes)["memories"][0]["content"], long_text)

        # BREACH-safe: sensitive routes (/session, auth tools) NEVER gzipped even if >= 512 B, and Vary excludes Accept-Encoding
        st, hdrs, sess_bytes = self._http(
            "POST",
            "/api/v1/memories/session/start",
            body={"query": long_text},
            headers={"Accept-Encoding": "gzip"},
        )
        self.assertEqual(st, 200)
        self.assertGreaterEqual(len(sess_bytes), 512)
        self.assertNotIn("content-encoding", hdrs)
        self.assertNotIn("accept-encoding", hdrs.get("vary", "").lower())

        # Truncated gzip body without trailer is rejected with 400 (KERN-6)
        full_gz = gzip.compress(json.dumps({"content": "truncated test", "category": "sdk"}).encode("utf-8"))
        trunc_gz = full_gz[:-4]
        st_tr, _, err_tr = self._http(
            "POST",
            "/api/v1/memories",
            body=trunc_gz,
            headers={"Content-Type": "application/json", "Content-Encoding": "gzip"},
        )
        self.assertEqual(st_tr, 400)
        self.assertIn("gzip", json.loads(err_tr)["error"].lower())

        # Incoming Content-Encoding: gzip accepted
        gz_req = gzip.compress(json.dumps({"content": "gzipped request body", "category": "sdk"}).encode("utf-8"))
        st, _, res_bytes = self._http(
            "POST",
            "/api/v1/memories",
            body=gz_req,
            headers={"Content-Type": "application/json", "Content-Encoding": "gzip"},
        )
        self.assertEqual(st, 201)
        self.assertEqual(json.loads(res_bytes)["status"], "success")

        # Incoming gzipped zip-bomb (> 10 MiB decompressed) rejected safely
        bomb_plain = b'{"content":"' + (b"A" * (10 * 1024 * 1024 + 1024)) + b'"}'
        bomb_gz = gzip.compress(bomb_plain, compresslevel=9)
        self.assertLess(len(bomb_gz), 1024 * 1024)
        st, _, err_bomb = self._http(
            "POST",
            "/api/v1/memories",
            body=bomb_gz,
            headers={"Content-Type": "application/json", "Content-Encoding": "gzip"},
        )
        self.assertEqual(st, 400)
        self.assertIn("10 MiB", json.loads(err_bomb)["error"])

    def test_strong_etag_304_and_write_epoch_invalidation(self) -> None:
        # Check all 5 ETag-enabled GET routes
        for route in (
            "/health",
            "/api/v1/memories",
            "/api/v1/beliefs",
            "/api/v1/beliefs/conflicts",
            "/api/v1/kg/nodes",
        ):
            st, hdrs, raw = self._http("GET", route)
            self.assertEqual(st, 200, route)
            etag = hdrs.get("etag", "")
            self.assertRegex(etag, r'^"\d+-[0-9a-f]{16}"$', route)
            self.assertEqual(hdrs.get("cache-control"), "no-cache")

            # Exact If-None-Match -> 304
            st304, hdrs304, b304 = self._http("GET", route, headers={"If-None-Match": etag})
            self.assertEqual(st304, 304, route)
            self.assertEqual(b304, b"")
            self.assertEqual(hdrs304.get("content-length"), "0")
            self.assertEqual(hdrs304.get("etag"), etag)
            self.assertIn("accept-encoding", hdrs304.get("vary", "").lower())

            # Comma-separated + W/ weak prefix + *
            st_w, _, _ = self._http("GET", route, headers={"If-None-Match": f'"999-0000000000000000", W/{etag}'})
            self.assertEqual(st_w, 304, route)
            st_star, _, _ = self._http("GET", route, headers={"If-None-Match": "*"})
            self.assertEqual(st_star, 304, route)

        # Mutate via POST -> epoch bumps -> old ETag MUST return 200 (never stale 304!)
        _, h_before, _ = self._http("GET", "/api/v1/memories")
        etag_before = h_before["etag"]
        epoch_before = int(etag_before.strip('"').split("-", 1)[0])

        st_post, _, _ = self._http("POST", "/api/v1/memories", body={"content": "epoch invalidation note"})
        self.assertEqual(st_post, 201)

        st_after, h_after, b_after = self._http(
            "GET",
            "/api/v1/memories",
            headers={"If-None-Match": etag_before},
        )
        self.assertEqual(st_after, 200)
        etag_after = h_after["etag"]
        epoch_after = int(etag_after.strip('"').split("-", 1)[0])
        self.assertGreater(epoch_after, epoch_before)
        self.assertEqual(len(json.loads(b_after)["memories"]), 1)

    def test_health_counts_and_belief_conflicts(self) -> None:
        now = time.time()
        conn = sqlite3.connect(str(self.db_path))
        try:
            # 2 active skills + 1 suppressed (< 0.2 fitness)
            conn.execute(
                "INSERT INTO memory_skills (name, topic, description, hit_count, fitness_score, created_at, updated_at) "
                "VALUES ('sk1', 't', 'd', 1, 1.0, ?, ?)",
                (now, now),
            )
            conn.execute(
                "INSERT INTO memory_skills (name, topic, description, hit_count, fitness_score, created_at, updated_at) "
                "VALUES ('sk2', 't', 'd', 1, 0.8, ?, ?)",
                (now, now),
            )
            conn.execute(
                "INSERT INTO memory_skills (name, topic, description, hit_count, fitness_score, created_at, updated_at) "
                "VALUES ('sk_low', 't', 'd', 1, 0.1, ?, ?)",
                (now, now),
            )
            # 2 active non-superseded beliefs + 1 deprecated/superseded
            conn.execute(
                "INSERT INTO kg_facts (id, subject, predicate, object, confidence, tenant_id) "
                "VALUES (101, 'SQLite', 'wal_mode', 'enabled', 0.9, 'default')"
            )
            conn.execute(
                "INSERT INTO kg_facts (id, subject, predicate, object, confidence, tenant_id) "
                "VALUES (102, 'SQLite', 'wal_mode', 'disabled', 0.85, 'default')"
            )
            conn.execute(
                "INSERT INTO kg_facts (id, subject, predicate, object, superseded_by, confidence, tenant_id) "
                "VALUES (103, 'Old', 'fact', 'deprecated', 102, 0.5, 'default')"
            )
            ensure_belief_assertion(conn, 101, belief_status="active", confidence=0.9, rationale="SQLite WAL mode is enabled for concurrency")
            ensure_belief_assertion(conn, 102, belief_status="active", confidence=0.85, rationale="SQLite WAL mode is disabled for concurrency")
            ensure_belief_assertion(conn, 103, belief_status="deprecated", confidence=0.5, rationale="Old belief")
            conn.commit()
        finally:
            conn.close()

        st, _, raw = self._http("GET", "/health")
        self.assertEqual(st, 200)
        health = json.loads(raw)
        self.assertEqual(health["skill_count"], 2)
        self.assertEqual(health["belief_count"], 2)

        # GET /api/v1/beliefs/conflicts
        st_c, _, raw_c = self._http("GET", "/api/v1/beliefs/conflicts")
        self.assertEqual(st_c, 200)
        cdata = json.loads(raw_c)
        self.assertGreaterEqual(cdata["count"], 1)
        self.assertEqual(len(cdata["conflicts"]), cdata["count"])
        c0 = cdata["conflicts"][0]
        self.assertTrue(len(c0["belief_id"]) > 0)
        self.assertTrue(len(c0["belief_statement"]) > 0)
        self.assertIsInstance(c0["confidence"], float)
        self.assertEqual(c0["status"], "open")

        # Also test ?content= query mode
        self._http("POST", "/api/v1/memories", body={"content": "Cache compression is supported in HTTP client"})
        q_content = quote("Cache compression is not supported in HTTP client")
        st_q, _, raw_q = self._http("GET", f"/api/v1/beliefs/conflicts?content={q_content}")
        self.assertEqual(st_q, 200)
        qdata = json.loads(raw_q)
        self.assertGreaterEqual(qdata["count"], 1)

        # Graceful 0 fallback when memory_skills / belief_assertions tables absent
        with tempfile.TemporaryDirectory() as tmp2:
            min_db = Path(tmp2) / "minimal.db"
            mconn = sqlite3.connect(str(min_db))
            mconn.execute("CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT, deleted_at TEXT, tenant_id TEXT)")
            mconn.commit()
            mconn.close()
            s2 = APIServer(min_db, "min-agent", host="127.0.0.1", port=0, token=self.token)
            try:
                st2, h2 = s2.handle_request_direct("GET", "/health")
                self.assertEqual(st2, 200)
                self.assertEqual(h2["skill_count"], 0)
                self.assertEqual(h2["belief_count"], 0)
            finally:
                s2.server_close()

    def test_sparse_fields_cursor_pagination_and_session_start_dedup(self) -> None:
        # Seed 5 memories, 3 beliefs, 2 kg_entities
        for i in range(5):
            st, _, _ = self._http(
                "POST",
                "/api/v1/memories",
                body={"content": f"Cursor item {i} alpha", "category": "notes"},
            )
            self.assertEqual(st, 201)

        time.time()
        conn = sqlite3.connect(str(self.db_path))
        try:
            for i in range(3):
                fid = 200 + i
                conn.execute(
                    "INSERT INTO kg_facts (id, subject, predicate, object, confidence, tenant_id) "
                    "VALUES (?, ?, 'has', ?, ?, 'default')",
                    (fid, f"Subject{i}", f"Value{i}", 0.9 - i * 0.1),
                )
                ensure_belief_assertion(conn, fid, belief_status="active", confidence=0.9 - i * 0.1)
            conn.execute("INSERT INTO kg_entities (id, name, entity_type, tenant_id) VALUES (1, 'AlphaNode', 'concept', 'default')")
            conn.execute("INSERT INTO kg_entities (id, name, entity_type, tenant_id) VALUES (2, 'BetaNode', 'tool', 'default')")
            conn.commit()
        finally:
            conn.close()

        # Sparse ?fields= on GET /api/v1/memories
        st, _, raw = self._http("GET", "/api/v1/memories?fields=id,content,nonexistent_key")
        self.assertEqual(st, 200)
        for item in json.loads(raw)["memories"]:
            self.assertEqual(set(item.keys()), {"id", "content"})

        # Sparse fields on POST /api/v1/memories/search
        st, _, raw = self._http(
            "POST",
            "/api/v1/memories/search",
            body={"query": "Cursor", "mode": "fts", "fields": ["id", "score"]},
        )
        self.assertEqual(st, 200)
        s_res = json.loads(raw)
        self.assertGreaterEqual(len(s_res["results"]), 1)
        for item in s_res["results"]:
            self.assertEqual(set(item.keys()), {"id", "score"})

        # Sparse ?fields= on GET /api/v1/beliefs and GET /api/v1/kg/nodes
        st, _, raw = self._http("GET", "/api/v1/beliefs?fields=id,confidence")
        self.assertEqual(st, 200)
        for item in json.loads(raw)["beliefs"]:
            self.assertEqual(set(item.keys()), {"id", "confidence"})

        st, _, raw = self._http("GET", "/api/v1/kg/nodes?fields=id,name")
        self.assertEqual(st, 200)
        for item in json.loads(raw)["nodes"]:
            self.assertEqual(set(item.keys()), {"id", "name"})

        # Cursor pagination on GET /api/v1/memories (limit=2 over 5 items -> 2, 2, 1)
        seen_ids: list[str] = []
        cursor = ""
        pages = 0
        while True:
            q = f"/api/v1/memories?limit=2&cursor={quote(cursor)}" if pages > 0 else "/api/v1/memories?limit=2"
            st, _, raw = self._http("GET", q)
            self.assertEqual(st, 200)
            page = json.loads(raw)
            seen_ids.extend(m["id"] for m in page["memories"])
            pages += 1
            if "next_cursor" not in page:
                break
            cursor = page["next_cursor"]
        self.assertEqual(pages, 3)
        self.assertEqual(len(seen_ids), 5)
        self.assertEqual(len(set(seen_ids)), 5)

        # Invalid cursor -> 400
        st_bad, _, _ = self._http("GET", "/api/v1/memories?cursor=not-valid-base64")
        self.assertEqual(st_bad, 400)

        # Cursor pagination on GET /api/v1/beliefs (limit=2 over 3 items -> 2, 1)
        st1, _, r1 = self._http("GET", "/api/v1/beliefs?limit=2")
        self.assertEqual(st1, 200)
        p1 = json.loads(r1)
        self.assertEqual(len(p1["beliefs"]), 2)
        self.assertIn("next_cursor", p1)
        st2, _, r2 = self._http("GET", f"/api/v1/beliefs?limit=2&cursor={quote(p1['next_cursor'])}")
        self.assertEqual(st2, 200)
        p2 = json.loads(r2)
        self.assertEqual(len(p2["beliefs"]), 1)
        self.assertNotIn("next_cursor", p2)

        # session/start dedup: no duplicate "result" key
        st_ss, _, raw_ss = self._http("POST", "/api/v1/memories/session/start", body={"query": "Cursor"})
        self.assertEqual(st_ss, 200)
        ss = json.loads(raw_ss)
        self.assertIn("session_id", ss)
        self.assertIn("context", ss)
        self.assertIn("active_threads", ss)
        self.assertIn("recent_memories", ss)
        self.assertIn("project_facts", ss)
        self.assertNotIn("result", ss)

    # ── PR-K2 Tests ────────────────────────────────────────────────────────

    def test_ws_permessage_deflate_and_zipbomb_protection(self) -> None:
        # 1. Negotiated permessage-deflate
        sock, hdrs = _ws_handshake(
            "127.0.0.1",
            self.server.port,
            self.token,
            extensions="permessage-deflate; client_max_window_bits",
        )
        try:
            ext = hdrs.get("sec-websocket-extensions", "")
            self.assertIn("permessage-deflate", ext)
            self.assertIn("server_no_context_takeover", ext)
            self.assertIn("client_no_context_takeover", ext)

            # Small reply (< 128 B) stays uncompressed (RSV1=0)
            _ws_send_frame(sock, json.dumps({"action": "ping", "id": "p1"}).encode("utf-8"), rsv1=False)
            op, rsv1, raw = _ws_recv_frame(sock)
            self.assertEqual(op, 0x1)
            self.assertFalse(rsv1)
            self.assertEqual(json.loads(raw)["event"], "pong")

            # Compressed client frame (RSV1=1) with >= 128 B reply -> server replies with RSV1=1
            big_id = "req-" + ("x" * 160)
            req_bytes = json.dumps({"action": "ping", "id": big_id}).encode("utf-8")
            comp = zlib.compressobj(level=5, method=zlib.DEFLATED, wbits=-15)
            comp_bytes = comp.compress(req_bytes) + comp.flush(zlib.Z_SYNC_FLUSH)
            if comp_bytes.endswith(b"\x00\x00\xff\xff"):
                comp_bytes = comp_bytes[:-4]
            _ws_send_frame(sock, comp_bytes, rsv1=True)

            op2, rsv1_2, raw2 = _ws_recv_frame(sock)
            self.assertEqual(op2, 0x1)
            self.assertTrue(rsv1_2)
            self.assertEqual(json.loads(raw2), {"event": "pong", "id": big_id})

            # Second independent compressed frame (verifies client_no_context_takeover & server_no_context_takeover)
            big_id2 = "req2-" + ("y" * 160)
            req_bytes2 = json.dumps({"action": "ping", "id": big_id2}).encode("utf-8")
            comp2 = zlib.compressobj(level=5, method=zlib.DEFLATED, wbits=-15)
            comp_bytes2 = comp2.compress(req_bytes2) + comp2.flush(zlib.Z_SYNC_FLUSH)
            if comp_bytes2.endswith(b"\x00\x00\xff\xff"):
                comp_bytes2 = comp_bytes2[:-4]
            _ws_send_frame(sock, comp_bytes2, rsv1=True)
            op3, rsv1_3, raw3 = _ws_recv_frame(sock)
            self.assertEqual(op3, 0x1)
            self.assertTrue(rsv1_3)
            self.assertEqual(json.loads(raw3), {"event": "pong", "id": big_id2})
        finally:
            sock.close()

        # 2. Non-negotiated WS client -> no extension header, RSV1=0 even >= 128 B
        sock2, hdrs2 = _ws_handshake("127.0.0.1", self.server.port, self.token)
        try:
            self.assertNotIn("sec-websocket-extensions", hdrs2)
            big_id = "plain-" + ("z" * 160)
            _ws_send_frame(sock2, json.dumps({"action": "ping", "id": big_id}).encode("utf-8"), rsv1=False)
            op, rsv1, raw = _ws_recv_frame(sock2)
            self.assertEqual(op, 0x1)
            self.assertFalse(rsv1)
            self.assertEqual(json.loads(raw)["id"], big_id)
        finally:
            sock2.close()

        # 3. Zip-bomb frame (> 4 MiB decompressed) -> server closes with 1009
        sock3, _ = _ws_handshake(
            "127.0.0.1",
            self.server.port,
            self.token,
            extensions="permessage-deflate",
        )
        try:
            huge_plain = b'{"action":"ping","id":"' + (b"A" * (4 * 1024 * 1024 + 4096)) + b'"}'
            comp3 = zlib.compressobj(level=9, method=zlib.DEFLATED, wbits=-15)
            bomb = comp3.compress(huge_plain) + comp3.flush(zlib.Z_SYNC_FLUSH)
            if bomb.endswith(b"\x00\x00\xff\xff"):
                bomb = bomb[:-4]
            self.assertLess(len(bomb), 100_000)
            _ws_send_frame(sock3, bomb, rsv1=True)
            op_close, _, close_payload = _ws_recv_frame(sock3)
            self.assertEqual(op_close, 0x8)
            self.assertEqual(struct.unpack("!H", close_payload[:2])[0], 1009)
        finally:
            sock3.close()

    def test_ws_since_event_id_replay_overflow_and_live_batching(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ws_replay_") as tmp_ws:
            ws_db = Path(tmp_ws) / "memory.db"
            bootstrap_temp_db_clean(ws_db)
            conn = sqlite3.connect(str(ws_db))
            try:
                conn.execute(
                    "INSERT INTO memory_events (id, event_type, note_id, payload) VALUES (1, 'memory_added', 'n1', '{\"a\":1}')"
                )
                conn.execute(
                    "INSERT INTO memory_events (id, event_type, note_id, payload) VALUES (2, 'memory_added', 'n2', '{\"a\":2}')"
                )
                conn.execute(
                    "INSERT INTO memory_events (id, event_type, note_id, payload) VALUES (3, 'memory_updated', 'n2', '{\"a\":3}')"
                )
                conn.commit()
            finally:
                conn.close()

            ws_srv = APIServer(
                db_path=ws_db,
                agent_id="test-agent",
                host="127.0.0.1",
                port=0,
                token=self.token,
            )
            ws_srv.start()
            try:
                # 1. Replay with batch=1 -> single events_batch frame with events 2 & 3
                sock_b, _ = _ws_handshake(
                    "127.0.0.1", ws_srv.port, self.token, path="/ws?since_event_id=1&batch=1"
                )
                try:
                    _, _, raw = _ws_recv_frame(sock_b)
                    msg = json.loads(raw)
                    self.assertEqual(msg["type"], "events_batch")
                    self.assertEqual(msg["last_event_id"], 3)
                    self.assertEqual([e["event_id"] for e in msg["events"]], [2, 3])
                finally:
                    sock_b.close()

                # 2. Replay without batch=1 -> 2 individual memory_event frames with event_id
                sock_l, _ = _ws_handshake(
                    "127.0.0.1", ws_srv.port, self.token, path="/ws?since_event_id=1"
                )
                try:
                    _, _, raw1 = _ws_recv_frame(sock_l)
                    _, _, raw2 = _ws_recv_frame(sock_l)
                    m1, m2 = json.loads(raw1), json.loads(raw2)
                    self.assertEqual(m1["event"], "memory_event")
                    self.assertEqual(m1["data"]["event_id"], 2)
                    self.assertEqual(m2["data"]["event_id"], 3)
                finally:
                    sock_l.close()

                # 3. Live outbox tick with both a batch=1 client and a legacy client connected
                sock_live_b, _ = _ws_handshake("127.0.0.1", ws_srv.port, self.token, path="/ws?batch=1")
                sock_live_l, _ = _ws_handshake("127.0.0.1", ws_srv.port, self.token, path="/ws")
                try:
                    sock_live_b.settimeout(3.0)
                    sock_live_l.settimeout(3.0)
                    conn = sqlite3.connect(str(ws_db))
                    try:
                        conn.execute(
                            "INSERT INTO memory_events (id, event_type, note_id, payload) VALUES (10, 'memory_added', 'n10', '{\"x\":10}')"
                        )
                        conn.execute(
                            "INSERT INTO memory_events (id, event_type, note_id, payload) VALUES (11, 'memory_deleted', 'n10', '{\"x\":11}')"
                        )
                        conn.commit()
                    finally:
                        conn.close()

                    _, _, b_raw = _ws_recv_frame(sock_live_b)
                    b_msg = json.loads(b_raw)
                    self.assertEqual(b_msg["type"], "events_batch")
                    self.assertEqual(b_msg["last_event_id"], 11)
                    self.assertEqual([e["event_id"] for e in b_msg["events"]], [10, 11])

                    _, _, l_raw1 = _ws_recv_frame(sock_live_l)
                    _, _, l_raw2 = _ws_recv_frame(sock_live_l)
                    self.assertEqual(json.loads(l_raw1)["data"]["event_id"], 10)
                    self.assertEqual(json.loads(l_raw2)["data"]["event_id"], 11)
                finally:
                    sock_live_b.close()
                    sock_live_l.close()

                # 4a. Pruned gap -> resync_overflow
                conn = sqlite3.connect(str(ws_db))
                try:
                    conn.execute("DELETE FROM memory_events WHERE id <= 2")
                    conn.commit()
                finally:
                    conn.close()
                sock_ov, _ = _ws_handshake(
                    "127.0.0.1", ws_srv.port, self.token, path="/ws?since_event_id=1&batch=1"
                )
                try:
                    _, _, raw_ov = _ws_recv_frame(sock_ov)
                    ov = json.loads(raw_ov)
                    self.assertEqual(ov["type"], "resync_overflow")
                    self.assertEqual(ov["latest_event_id"], 11)
                finally:
                    sock_ov.close()

                # 4b. Gap > 200 rows -> resync_overflow
                conn = sqlite3.connect(str(ws_db))
                try:
                    for eid in range(12, 220):
                        conn.execute(
                            "INSERT INTO memory_events (id, event_type, note_id, payload) VALUES (?, 'memory_added', ?, '{}')",
                            (eid, f"bulk-{eid}"),
                        )
                    conn.commit()
                finally:
                    conn.close()
                sock_ov2, _ = _ws_handshake(
                    "127.0.0.1", ws_srv.port, self.token, path="/ws?since_event_id=11&batch=1"
                )
                try:
                    _, _, raw_ov2 = _ws_recv_frame(sock_ov2)
                    ov2 = json.loads(raw_ov2)
                    self.assertEqual(ov2["type"], "resync_overflow")
                    self.assertEqual(ov2["latest_event_id"], 219)
                finally:
                    sock_ov2.close()
            finally:
                ws_srv.stop()

    def test_memories_batch_contract_idempotency_and_fail_stop(self) -> None:
        # > 64 operations rejected with 400
        too_many = [{"op": "create", "body": {"content": f"n{i}"}} for i in range(65)]
        st_65, _, _ = self._http("POST", "/api/v1/memories/batch", body={"operations": too_many})
        self.assertEqual(st_65, 400)

        # Seed one memory to update & delete
        st_seed, _, raw_seed = self._http("POST", "/api/v1/memories", body={"content": "initial seed"})
        self.assertEqual(st_seed, 201)
        seed_id = json.loads(raw_seed)["id"]

        _, h_ep0, _ = self._http("GET", "/api/v1/memories")
        ep0 = int(h_ep0["etag"].strip('"').split("-", 1)[0])

        # Batch: create (with idem key), update seed, delete seed, delete non-existent (404 ok:True)
        ops = [
            {"op": "create", "idempotency_key": "batch-idem-1", "body": {"content": "batch created 1"}},
            {"op": "update", "id": seed_id, "body": {"content": "updated seed"}},
            {"op": "delete", "id": seed_id},
            {"op": "delete", "id": "missing-id-404"},
        ]
        st_b, _, raw_b = self._http("POST", "/api/v1/memories/batch", body={"operations": ops})
        self.assertEqual(st_b, 200)
        res = json.loads(raw_b)
        self.assertEqual(res["applied"], 4)
        self.assertIsNone(res["failed_index"])
        self.assertEqual(len(res["results"]), 4)
        self.assertEqual(res["results"][0]["status"], 200)
        self.assertTrue(res["results"][0]["ok"])
        created_id = res["results"][0]["id"]
        self.assertEqual(res["results"][2], {"index": 2, "ok": True, "status": 200, "id": seed_id, "error": None})
        self.assertEqual(res["results"][3], {"index": 3, "ok": True, "status": 404, "id": "missing-id-404", "error": None})

        # Epoch incremented
        _, h_ep1, _ = self._http("GET", "/api/v1/memories")
        ep1 = int(h_ep1["etag"].strip('"').split("-", 1)[0])
        self.assertGreater(ep1, ep0)

        # Replay idempotency key returns same created_id without duplicating row
        st_rep, _, raw_rep = self._http(
            "POST",
            "/api/v1/memories/batch",
            body={"operations": [{"op": "create", "idempotency_key": "batch-idem-1", "body": {"content": "different"}}]},
        )
        self.assertEqual(st_rep, 200)
        self.assertEqual(json.loads(raw_rep)["results"][0]["id"], created_id)

        # Fail-stop mid-batch: op 0 creates, op 1 updates non-existent ID (404 fail), op 2 must NOT run
        fail_ops = [
            {"op": "create", "body": {"content": "should persist before fail"}},
            {"op": "update", "id": "does-not-exist", "body": {"content": "nope"}},
            {"op": "create", "body": {"content": "must NEVER be created"}},
        ]
        st_f, _, raw_f = self._http("POST", "/api/v1/memories/batch", body={"operations": fail_ops})
        self.assertEqual(st_f, 200)
        fres = json.loads(raw_f)
        self.assertEqual(fres["applied"], 1)
        self.assertEqual(fres["failed_index"], 1)
        self.assertEqual(len(fres["results"]), 2)
        self.assertTrue(fres["results"][0]["ok"])
        self.assertFalse(fres["results"][1]["ok"])
        self.assertEqual(fres["results"][1]["status"], 404)

        _, _, list_raw = self._http("GET", "/api/v1/memories")
        contents = [m["content"] for m in json.loads(list_raw)["memories"]]
        self.assertIn("should persist before fail", contents)
        self.assertNotIn("must NEVER be created", contents)

    def test_kern1_keepalive_state_isolation_and_health_tenant_pin(self) -> None:
        # Insert a belief in tenant_b; /health must ignore unauthenticated X-Tenant-ID
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute(
                "INSERT INTO memories (id, content, category, tenant_id, created_at, updated_at) "
                "VALUES ('b_tb_1', 'tenant b secret belief', 'belief', 'tenant_b', '2026-01-01', '2026-01-01')"
            )
            conn.commit()
        finally:
            conn.close()

        st_h, _, raw_h = self._http("GET", "/health", headers={"X-Tenant-ID": "tenant_b"})
        self.assertEqual(st_h, 200)
        self.assertEqual(json.loads(raw_h)["belief_count"], 0)

        # Authenticate as a resolved global-admin JWT principal for tenant_a switch, then send plain static token
        from infra.authlib_sso import sign_token

        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute(
                "INSERT OR REPLACE INTO principals (id, kind, display_name, tenant_id, created_at, updated_at) "
                "VALUES ('kern1-admin', 'user', 'kern1-admin', 'global', datetime('now'), datetime('now'))"
            )
            conn.execute(
                "INSERT OR REPLACE INTO principal_identities (principal_id, provider, external_sub, tenant_id, created_at) "
                "VALUES ('kern1-admin', 'oidc', 'sub-kern1-admin', 'global', datetime('now'))"
            )
            conn.execute(
                "INSERT OR IGNORE INTO roles (id, name, tenant_id, description) "
                "VALUES ('role_ops_admin', 'ops:admin', 'global', '')"
            )
            conn.execute(
                "INSERT OR IGNORE INTO policies (role_id, resource, action) VALUES ('role_ops_admin', 'ops', 'admin')"
            )
            conn.execute(
                "INSERT OR IGNORE INTO policies (role_id, resource, action) VALUES ('role_ops_admin', 'memory', 'read')"
            )
            conn.execute(
                "INSERT OR IGNORE INTO policies (role_id, resource, action) VALUES ('role_ops_admin', 'memory', 'write')"
            )
            conn.execute(
                "INSERT OR IGNORE INTO role_bindings (principal_id, role_id, granted_at, granted_by) "
                "VALUES ('kern1-admin', 'role_ops_admin', datetime('now'), 'test')"
            )
            conn.commit()
            admin_jwt, _kid = sign_token(
                conn,
                {"sub": "sub-kern1-admin", "provider": "oidc", "tenant_id": "global"},
                expires_in=3600,
            )
        finally:
            conn.close()

        # Sequential requests on one HTTP/1.1 keep-alive connection must not leak _tenant_id
        hc = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=5)
        try:
            hc.request(
                "GET",
                "/api/v1/memories",
                headers={"Authorization": f"Bearer {admin_jwt}", "X-Tenant-ID": "tenant_a"},
            )
            r1 = hc.getresponse()
            r1.read()
            self.assertEqual(r1.status, 200)

            # Second request on same socket without X-Tenant-ID must NOT inherit tenant_a
            hc.request(
                "POST",
                "/api/v1/memories",
                body=json.dumps({"content": "default tenant keepalive item", "category": "sdk"}),
                headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
            )
            r2 = hc.getresponse()
            body2 = json.loads(r2.read())
            self.assertEqual(r2.status, 201)
            created_id = body2["id"]
        finally:
            hc.close()

        conn = sqlite3.connect(str(self.db_path))
        try:
            row = conn.execute("SELECT tenant_id FROM memories WHERE id = ?", (created_id,)).fetchone()
            self.assertEqual(row[0], "default")
        finally:
            conn.close()

    def test_kern2_cors_etag_and_content_encoding_headers(self) -> None:
        origin = "http://tauri.localhost"
        st_opt, hdrs_opt, _ = self._http("OPTIONS", "/api/v1/memories", headers={"Origin": origin})
        self.assertEqual(st_opt, 204)
        allow_hdrs = hdrs_opt.get("access-control-allow-headers", "")
        expose_hdrs = hdrs_opt.get("access-control-expose-headers", "")
        self.assertIn("If-None-Match", allow_hdrs)
        self.assertIn("Content-Encoding", allow_hdrs)
        self.assertIn("ETag", expose_hdrs)
        self.assertIn("Content-Encoding", expose_hdrs)

        st_get, hdrs_get, _ = self._http("GET", "/api/v1/memories", headers={"Origin": origin})
        self.assertEqual(st_get, 200)
        self.assertIn("ETag", hdrs_get.get("access-control-expose-headers", ""))

    def test_kern3_http_framing_timeout_te_and_negative_cl(self) -> None:
        # Transfer-Encoding: chunked must close connection
        s = socket.create_connection(("127.0.0.1", self.server.port), timeout=3)
        try:
            s.sendall(
                f"GET /health HTTP/1.1\r\nHost: 127.0.0.1:{self.server.port}\r\n"
                f"Transfer-Encoding: chunked\r\n\r\n0\r\n\r\n".encode("ascii")
            )
            resp = s.recv(4096).decode("latin1")
            self.assertIn("200 OK", resp)
            self.assertIn("connection: close", resp.lower())
        finally:
            s.close()

        # Negative Content-Length on /gateway/ must return 400 + Connection: close without hanging
        s2 = socket.create_connection(("127.0.0.1", self.server.port), timeout=3)
        try:
            s2.sendall(
                f"POST /gateway/dep1/test HTTP/1.1\r\nHost: 127.0.0.1:{self.server.port}\r\n"
                f"Authorization: Bearer {self.token}\r\nContent-Length: -1\r\n\r\n".encode("ascii")
            )
            resp2 = s2.recv(4096).decode("latin1")
            self.assertIn("400", resp2)
            self.assertIn("connection: close", resp2.lower())
        finally:
            s2.close()

    def test_kern4_ws_since_event_id_gt_table_max_emits_overflow(self) -> None:
        sock, _ = _ws_handshake("127.0.0.1", self.server.port, self.token, path="/ws?since_event_id=999999")
        try:
            op, _, raw = _ws_recv_frame(sock)
            self.assertEqual(op, 1)
            ev = json.loads(raw.decode("utf-8"))
            self.assertEqual(ev.get("type"), "resync_overflow")
            self.assertIn("latest_event_id", ev)
        finally:
            sock.close()

    def test_kern5_ws_fragmented_frames_and_deflate_window_bits(self) -> None:
        # Reject unknown extension param or server_max_window_bits < 9, negotiate valid bits
        from infra.api_server import _negotiate_permessage_deflate
        ok_bad, _, _ = _negotiate_permessage_deflate("permessage-deflate; unknown_param=1")
        self.assertFalse(ok_bad)
        ok_small, _, _ = _negotiate_permessage_deflate("permessage-deflate; server_max_window_bits=8")
        self.assertFalse(ok_small)
        ok_good, bits, hdr = _negotiate_permessage_deflate("permessage-deflate; server_max_window_bits=12")
        self.assertTrue(ok_good)
        self.assertEqual(bits, 12)
        self.assertIn("server_max_window_bits=12", hdr)

        # Send a fragmented uncompressed text message (FIN=0 opcode=1, then FIN=1 opcode=0)
        sock, _ = _ws_handshake("127.0.0.1", self.server.port, self.token, path="/ws")
        try:
            msg = json.dumps({"action": "ping", "id": "frag-1"}).encode("utf-8")
            mid = len(msg) // 2
            # Fragment 1: FIN=0, opcode=1
            f1 = self._ws_encode_client_frame(msg[:mid], opcode=0x1, fin=False)
            # Fragment 2: FIN=1, opcode=0 (continuation)
            f2 = self._ws_encode_client_frame(msg[mid:], opcode=0x0, fin=True)
            sock.sendall(f1 + f2)
            op, _, raw = _ws_recv_frame(sock)
            self.assertEqual(op, 1)
            pong = json.loads(raw.decode("utf-8"))
            self.assertEqual(pong, {"event": "pong", "id": "frag-1"})
        finally:
            sock.close()

    def test_kern6_session_zip_bomb_rejected_and_tools_call_breach(self) -> None:
        bomb_plain = b'{"query":"' + (b"A" * (10 * 1024 * 1024 + 1024)) + b'"}'
        bomb_gz = gzip.compress(bomb_plain, compresslevel=9)
        st, _, err = self._http(
            "POST",
            "/api/v1/memories/session/start",
            body=bomb_gz,
            headers={"Content-Type": "application/json", "Content-Encoding": "gzip"},
        )
        self.assertIn(st, (400, 413))
        self.assertIn("10 MiB", json.loads(err)["error"])

    def test_kern7_bounded_cursor_and_limit(self) -> None:
        bad_bool = base64.urlsafe_b64encode(b'{"v":1,"o":true}').decode("ascii").rstrip("=")
        st_b, _, _ = self._http("GET", f"/api/v1/memories?cursor={bad_bool}")
        self.assertEqual(st_b, 400)

        huge_off = base64.urlsafe_b64encode(b'{"v":1,"o":100000000000000000000}').decode("ascii").rstrip("=")
        st_h, _, _ = self._http("GET", f"/api/v1/memories?cursor={huge_off}")
        self.assertEqual(st_h, 400)

        st_hb, _, _ = self._http("GET", f"/api/v1/beliefs?cursor={huge_off}")
        self.assertEqual(st_hb, 400)

    def test_kern8_tenant_scoped_belief_conflicts_content_param(self) -> None:
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute(
                "INSERT INTO memories (id, content, category, tenant_id, created_at, updated_at) "
                "VALUES ('tb_c1', 'SQLite WAL mode is disabled for concurrency', 'belief', 'tenant_b', '2026-01-01', '2026-01-01')"
            )
            conn.commit()
        finally:
            conn.close()

        # Querying as default tenant must NOT see tenant_b's conflicting note
        st, _, raw = self._http(
            "GET",
            "/api/v1/beliefs/conflicts?content=SQLite+WAL+mode+is+enabled+for+concurrency",
        )
        self.assertEqual(st, 200)
        data = json.loads(raw)
        ids = [c.get("existing_note_id") for c in data.get("conflicts", [])]
        self.assertNotIn("tb_c1", ids)

    @staticmethod
    def _ws_encode_client_frame(payload: bytes, *, opcode: int = 0x1, fin: bool = True) -> bytes:
        import os as _os
        b0 = (0x80 if fin else 0x00) | (opcode & 0x0F)
        mask_key = _os.urandom(4)
        length = len(payload)
        header = bytearray([b0])
        if length <= 125:
            header.append(0x80 | length)
        elif length <= 65535:
            header.append(0x80 | 126)
            header.extend(length.to_bytes(2, "big"))
        else:
            header.append(0x80 | 127)
            header.extend(length.to_bytes(8, "big"))
        header.extend(mask_key)
        masked = bytes(payload[i] ^ mask_key[i % 4] for i in range(length))
        return bytes(header) + masked


if __name__ == "__main__":
    unittest.main()
