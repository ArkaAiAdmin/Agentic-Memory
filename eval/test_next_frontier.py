"""Verification suite for the Next Frontier features (P1–P4).

Covers:
  - Skill CRDT convergence (G-Counter + LWW merge)
  - HTTP skill sync (server + client)
  - Rule-based contradiction resolver (LLM fallback)
  - Federated skill decay (per-agent vs global)
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_db(tmp: Path) -> sqlite3.Connection:
    """Create a fresh in-memory DB with the memory_skills schema, ensuring new columns."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    from skill_extractor import ensure_skill_schema
    ensure_skill_schema(conn)
    for col, ctype in [
        ("hit_vector", "TEXT DEFAULT '{}'"),
        ("last_used_vector", "TEXT DEFAULT '{}'"),
        ("logical_clock", "INTEGER DEFAULT 0"),
    ]:
        try:
            conn.execute(f"ALTER TABLE memory_skills ADD COLUMN {col} {ctype}")
        except sqlite3.OperationalError:
            pass
    conn.commit()
    return conn


# ===================================================================
# Skill CRDT + Merge
# ===================================================================

class TestSkillCRDTConvergence(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_merge_hit_vector_gcounter(self):
        from skill_extractor import merge_skills, ensure_skill_schema

        conn = _make_db(self.tmp)
        ensure_skill_schema(conn)
        conn.execute(
            """INSERT INTO memory_skills
               (name, description, hit_count, last_used_at, created_at, updated_at,
                hit_vector, last_used_vector, logical_clock)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ("s1", "desc", 3, 100.0, 100.0, 100.0,
             json.dumps({"agent-a": 2, "agent-b": 1}),
             json.dumps({"agent-a": 100.0, "agent-b": 80.0}),
             5),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM memory_skills WHERE name='s1'").fetchone()
        skill_a = dict(row)
        skill_b = {
            "name": "s1",
            "hit_vector": json.dumps({"agent-a": 1, "agent-c": 3}),
            "last_used_vector": json.dumps({"agent-a": 120.0, "agent-c": 200.0}),
            "logical_clock": 7,
            "updated_at": 200.0,  # newer than skill_a's 100.0 → skill_b wins LWW
            "description": "new desc",
        }
        merged = merge_skills(skill_a, skill_b)
        hv = json.loads(merged["hit_vector"])
        self.assertEqual(hv["agent-a"], 2)
        self.assertEqual(hv["agent-b"], 1)
        self.assertEqual(hv["agent-c"], 3)
        self.assertEqual(merged["hit_count"], 6)
        self.assertEqual(merged["last_used_at"], 200.0)
        # skill_b has higher updated_at, so skill_b's description wins via LWW
        self.assertEqual(merged["description"], "new desc")
        conn.close()

    def test_record_skill_hit_crdt(self):
        from skill_extractor import ensure_skill_schema, record_skill_hit, _resolve_skill_agent_id as _raid

        conn = _make_db(self.tmp)
        ensure_skill_schema(conn)
        sid = conn.execute(
            "INSERT INTO memory_skills (name, created_at, updated_at) VALUES (?, ?, ?)",
            ("s2", time.time(), time.time()),
        ).lastrowid
        assert sid is not None
        conn.commit()
        record_skill_hit(conn, sid)
        row = conn.execute("SELECT hit_count, hit_vector, logical_clock FROM memory_skills WHERE id=?", (sid,)).fetchone()
        self.assertEqual(row["hit_count"], 1)
        hv = json.loads(row["hit_vector"])
        agent_id = _raid()
        self.assertIn(agent_id, hv)
        self.assertEqual(hv[agent_id], 1)
        self.assertEqual(row["logical_clock"], 1)
        conn.close()

    def test_merge_idempotent(self):
        from skill_extractor import merge_skills

        s = {
            "name": "idemp",
            "hit_vector": json.dumps({"a": 3}),
            "last_used_vector": json.dumps({"a": 150.0}),
            "logical_clock": 3,
            "description": "v1",
            "updated_at": 100.0,
        }
        m1 = merge_skills(s, s)
        m2 = merge_skills(m1, s)
        self.assertEqual(json.loads(m1["hit_vector"]), json.loads(m2["hit_vector"]))

    def test_merge_and_save_skill_insert(self):
        from skill_extractor import merge_and_save_skill

        conn = _make_db(self.tmp)
        result = merge_and_save_skill(conn, {
            "name": "new-skill", "description": "d", "hit_count": 0,
            "triggers": json.dumps(["test"]),
            "steps": json.dumps(["$ run command"]),
        })
        self.assertEqual(result["name"], "new-skill")
        row = conn.execute("SELECT name FROM memory_skills WHERE name='new-skill'").fetchone()
        self.assertIsNotNone(row)
        conn.close()

    def test_merge_and_save_skill_update_existing(self):
        from skill_extractor import merge_and_save_skill
        import time

        conn = _make_db(self.tmp)
        now = time.time()
        merge_and_save_skill(conn, {
            "name": "upd-skill", "description": "old", "updated_at": now,
            "triggers": json.dumps(["test"]),
            "steps": json.dumps(["$ run command"]),
        })
        merge_and_save_skill(conn, {
            "name": "upd-skill", "description": "new", "updated_at": now + 1,
            "hit_vector": json.dumps({"agent-a": 2}),
            "triggers": json.dumps(["test"]),
            "steps": json.dumps(["$ run command"]),
        })
        row = conn.execute("SELECT description, hit_count FROM memory_skills WHERE name='upd-skill'").fetchone()
        self.assertEqual(row["description"], "new")
        self.assertEqual(row["hit_count"], 2)
        conn.close()

    def test_merge_and_save_skill_tenant_isolation(self):
        from skill_extractor import ensure_skill_schema, merge_and_save_skill

        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        ensure_skill_schema(conn)
        for col, ctype in [
            ("hit_vector", "TEXT DEFAULT '{}'"),
            ("last_used_vector", "TEXT DEFAULT '{}'"),
            ("logical_clock", "INTEGER DEFAULT 0"),
            ("tenant_id", "TEXT NOT NULL DEFAULT 'default'"),
        ]:
            try:
                conn.execute(f"ALTER TABLE memory_skills ADD COLUMN {col} {ctype}")
            except sqlite3.OperationalError:
                pass
        conn.commit()

        # Omitted tenant_id defaults to 'default'.
        res_default = merge_and_save_skill(conn, {
            "name": "default-only",
            "description": "default skill",
            "triggers": json.dumps(["default"]),
            "steps": json.dumps(["$ echo default"]),
        })
        self.assertEqual(res_default["tenant_id"], "default")

        # Non-default tenant writes to its own tenant_id.
        res_a = merge_and_save_skill(conn, {
            "name": "shared-name",
            "description": "tenant-a skill",
            "tenant_id": "tenant-a",
            "triggers": json.dumps(["alpha"]),
            "steps": json.dumps(["$ echo alpha"]),
        })
        self.assertEqual(res_a["tenant_id"], "tenant-a")

        # Cross-tenant collision with the same name must be rejected without
        # mutating tenant-a's row.
        res_b = merge_and_save_skill(conn, {
            "name": "shared-name",
            "description": "tenant-b overwrite",
            "tenant_id": "tenant-b",
            "triggers": json.dumps(["beta"]),
            "steps": json.dumps(["$ echo beta"]),
        })
        self.assertEqual(res_b, {})
        row = conn.execute(
            "SELECT description, tenant_id FROM memory_skills WHERE name = ?",
            ("shared-name",),
        ).fetchone()
        self.assertEqual(row["description"], "tenant-a skill")
        self.assertEqual(row["tenant_id"], "tenant-a")
        conn.close()


# ===================================================================
# HTTP Skill Sync (mock server)
# ===================================================================

class TestHTTPSkillSync(unittest.TestCase):
    def setUp(self):
        from eval._fixtures import bootstrap_temp_db_clean

        self.tmp = Path(tempfile.mkdtemp())
        self.db = str(self.tmp / "local.db")
        self.peer_db = str(self.tmp / "peer.db")
        bootstrap_temp_db_clean(self.db)
        bootstrap_temp_db_clean(self.peer_db)

    def tearDown(self):
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_server(self, tenant_id: str = "default"):
        from infra.sync_server import SyncServer
        import socket

        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()

        server = SyncServer(
            db_path=self.peer_db,
            agent_id="agent-a",
            host="127.0.0.1",
            port=port,
            tenant_id=tenant_id,
        )
        started = server.start()
        self.assertTrue(started, "SyncServer failed to start")
        return server, f"http://127.0.0.1:{port}"

    def _seed_skill(
        self,
        db_path: str,
        name: str,
        description: str,
        *,
        topic: str = "ops",
        trigger: str = "run ops",
        step: str = "$ systemctl status app",
        hit_count: int = 1,
        agent: str = "agent-local",
        tenant_id: str = "default",
        updated_at: float | None = None,
    ) -> float:
        from skill_extractor import ensure_skill_schema

        ts = time.time() if updated_at is None else updated_at
        conn = sqlite3.connect(db_path)
        ensure_skill_schema(conn)
        conn.execute(
            """INSERT INTO memory_skills
               (name, topic, description, triggers, steps, hit_count,
                hit_vector, last_used_vector, logical_clock, created_at, updated_at, tenant_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                name,
                topic,
                description,
                json.dumps([trigger]),
                json.dumps([step]),
                hit_count,
                json.dumps({agent: hit_count}),
                json.dumps({agent: ts}),
                1,
                ts,
                ts,
                tenant_id,
            ),
        )
        conn.commit()
        conn.close()
        return ts

    def test_skill_push_and_changes_roundtrip(self):
        import secrets
        from skill_extractor import ensure_skill_schema
        from infra.sync_client import sync_skills_with_peer

        now = time.time()
        local_conn = sqlite3.connect(self.db)
        ensure_skill_schema(local_conn)
        local_conn.execute(
            """INSERT INTO memory_skills
               (name, topic, description, triggers, steps, hit_count,
                hit_vector, last_used_vector, logical_clock, created_at, updated_at, tenant_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "skill-local",
                "ops",
                "Run ops",
                json.dumps(["run ops"]),
                json.dumps(["$ systemctl status app"]),
                3,
                json.dumps({"agent-local": 3}),
                json.dumps({"agent-local": now}),
                1,
                now,
                now,
                "default",
            ),
        )
        local_conn.commit()
        local_conn.close()

        peer_conn = sqlite3.connect(self.peer_db)
        ensure_skill_schema(peer_conn)
        peer_conn.execute(
            """INSERT INTO memory_skills
               (name, topic, description, triggers, steps, hit_count,
                hit_vector, last_used_vector, logical_clock, created_at, updated_at, tenant_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "skill-peer",
                "deploy",
                "Deploy app",
                json.dumps(["deploy app"]),
                json.dumps(["$ ./deploy.sh"]),
                2,
                json.dumps({"peer-a": 2}),
                json.dumps({"peer-a": now}),
                1,
                now,
                now,
                "default",
            ),
        )
        peer_conn.commit()
        peer_conn.close()

        test_token = secrets.token_urlsafe(32)
        with patch("infra.sync_server.SYNC_AUTH_TOKEN", test_token):
            server, url = self._make_server()
            try:
                result = sync_skills_with_peer(
                    db_path=self.db,
                    peer_url=url,
                    peer_name="peer-a",
                    peer_agent_id="peer-a",
                    local_agent_id="agent-local",
                    limit=100,
                )
                self.assertTrue(result.get("success"), f"Unexpected failure: {result}")
                self.assertEqual(result["push_applied"], 1)
                self.assertEqual(result["pull_applied"], 1)
                self.assertEqual(result["push_skipped"], 0)
                self.assertEqual(result["pull_skipped"], 0)

                # 2nd cycle immediately after must not echo skills in either direction.
                second = sync_skills_with_peer(
                    db_path=self.db,
                    peer_url=url,
                    peer_name="peer-a",
                    peer_agent_id="peer-a",
                    local_agent_id="agent-local",
                    limit=100,
                )
                self.assertTrue(second.get("success"), f"Unexpected 2nd-cycle failure: {second}")
                self.assertEqual(second["push_applied"], 0)
                self.assertEqual(second["pull_applied"], 0)
                self.assertEqual(second["push_skipped"], 0)
                self.assertEqual(second["pull_skipped"], 0)

                verify_peer = sqlite3.connect(self.peer_db)
                peer_row = verify_peer.execute(
                    "SELECT description, hit_count, triggers, steps FROM memory_skills WHERE name=?",
                    ("skill-local",),
                ).fetchone()
                verify_peer.close()
                self.assertIsNotNone(peer_row)
                assert peer_row is not None
                self.assertEqual(peer_row[0], "Run ops")
                self.assertEqual(peer_row[1], 3)
                self.assertEqual(json.loads(peer_row[2]), ["run ops"])
                self.assertEqual(json.loads(peer_row[3]), ["$ systemctl status app"])

                verify_local = sqlite3.connect(self.db)
                local_row = verify_local.execute(
                    "SELECT description, hit_count, triggers, steps FROM memory_skills WHERE name=?",
                    ("skill-peer",),
                ).fetchone()
                verify_local.close()
                self.assertIsNotNone(local_row)
                assert local_row is not None
                self.assertEqual(local_row[0], "Deploy app")
                self.assertEqual(local_row[1], 2)
                self.assertEqual(json.loads(local_row[2]), ["deploy app"])
                self.assertEqual(json.loads(local_row[3]), ["$ ./deploy.sh"])

                bad_res = sync_skills_with_peer(
                    db_path=self.db,
                    peer_url="file:///etc/passwd",
                    peer_name="bad",
                )
                self.assertFalse(bad_res.get("success"))
                self.assertIn("error", bad_res)
            finally:
                server.stop()

    def test_skill_sync_cursor_isolated_from_memory_sync(self):
        import secrets
        from infra.sync_client import _log_sync_result, sync_skills_with_peer

        now = time.time()
        self._seed_skill(self.db, "iso-local", "Local skill", updated_at=now - 10)
        self._seed_skill(
            self.peer_db,
            "iso-peer",
            "Peer skill",
            agent="peer-a",
            updated_at=now - 10,
        )
        # Seed future memory-sync rows for the same peer_name; skill sync must ignore them.
        conn = sqlite3.connect(self.db)
        for direction in ("push", "pull"):
            conn.execute(
                """INSERT INTO sync_log
                   (peer_name, peer_url, peer_agent_id, direction, started_at,
                    completed_at, success, changes_pushed, changes_pulled, error_message)
                   VALUES (?, ?, ?, ?, ?, ?, 1, 1, 1, '')""",
                ("peer-a", "http://127.0.0.1:1", "peer-a", direction, now + 3600, now + 3600),
            )
        conn.commit()
        conn.close()

        test_token = secrets.token_urlsafe(32)
        with patch("infra.sync_server.SYNC_AUTH_TOKEN", test_token):
            server, url = self._make_server()
            try:
                res = sync_skills_with_peer(
                    db_path=self.db,
                    peer_url=url,
                    peer_name="peer-a",
                    peer_agent_id="peer-a",
                    local_agent_id="agent-local",
                )
                self.assertTrue(res.get("success"), f"Unexpected failure: {res}")
                self.assertEqual(res["push_applied"], 1)
                self.assertEqual(res["pull_applied"], 1)
            finally:
                server.stop()

    def test_skill_sync_float_since_precision(self):
        import secrets
        from infra.sync_client import _json_get

        base = float(int(time.time()))
        self._seed_skill(self.peer_db, "old-subsec", "Old", updated_at=base + 0.1)
        self._seed_skill(self.peer_db, "new-subsec", "New", updated_at=base + 0.8)

        test_token = secrets.token_urlsafe(32)
        with patch("infra.sync_server.SYNC_AUTH_TOKEN", test_token):
            server, url = self._make_server()
            try:
                resp = _json_get(f"{url}/skills/changes?since={base + 0.5:.6f}&limit=100")
                self.assertIsInstance(resp, dict)
                assert resp is not None
                names = [s["name"] for s in resp["skills"]]
                self.assertEqual(names, ["new-subsec"])
            finally:
                server.stop()

    def test_skill_sync_non_default_tenant_roundtrip(self):
        import secrets
        from infra.sync_client import sync_skills_with_peer

        now = time.time()
        self._seed_skill(
            self.db, "alpha-local", "Alpha local", tenant_id="tenant-alpha", updated_at=now - 5
        )
        self._seed_skill(
            self.db, "default-local", "Default local", tenant_id="default", updated_at=now - 5
        )
        self._seed_skill(
            self.peer_db,
            "alpha-peer",
            "Alpha peer",
            agent="peer-a",
            tenant_id="tenant-alpha",
            updated_at=now - 5,
        )
        self._seed_skill(
            self.peer_db,
            "default-peer",
            "Default peer",
            agent="peer-a",
            tenant_id="default",
            updated_at=now - 5,
        )

        test_token = secrets.token_urlsafe(32)
        with patch("infra.sync_server.SYNC_AUTH_TOKEN", test_token):
            server, url = self._make_server(tenant_id="tenant-alpha")
            try:
                res = sync_skills_with_peer(
                    db_path=self.db,
                    peer_url=url,
                    peer_name="peer-alpha",
                    peer_agent_id="peer-a",
                    local_agent_id="agent-local",
                    tenant_id="tenant-alpha",
                )
                self.assertTrue(res.get("success"), f"Unexpected failure: {res}")
                self.assertEqual(res["push_applied"], 1)
                self.assertEqual(res["pull_applied"], 1)

                peer_conn = sqlite3.connect(self.peer_db)
                peer_rows = dict(
                    peer_conn.execute("SELECT name, tenant_id FROM memory_skills").fetchall()
                )
                peer_conn.close()
                self.assertEqual(peer_rows.get("alpha-local"), "tenant-alpha")
                self.assertNotIn("default-local", peer_rows)

                local_conn = sqlite3.connect(self.db)
                local_rows = dict(
                    local_conn.execute("SELECT name, tenant_id FROM memory_skills").fetchall()
                )
                local_conn.close()
                self.assertEqual(local_rows.get("alpha-peer"), "tenant-alpha")
                self.assertNotIn("default-peer", local_rows)
            finally:
                server.stop()

    def test_skill_sync_rejects_mismatched_remote_tenant(self):
        from infra.sync_client import sync_skills_with_peer

        for idx, bad_tid in enumerate(("tenant-evil", "", "   ")):
            with self.subTest(tenant_id=bad_tid):
                skill_name = f"cross-tenant-skill-{idx}"
                bad_skill = {
                    "name": skill_name,
                    "description": "Should be rejected",
                    "triggers": ["evil"],
                    "steps": ["$ echo evil"],
                    "tenant_id": bad_tid,
                    "updated_at": time.time(),
                }
                with (
                    patch("infra.sync_client._json_get", return_value={"skills": [bad_skill]}),
                    patch("infra.sync_client._json_post", return_value={"applied": 0, "skipped": 0}),
                ):
                    res = sync_skills_with_peer(
                        db_path=self.db,
                        peer_url="http://127.0.0.1:9999",
                        peer_name=f"peer-alpha-{idx}",
                        tenant_id="tenant-alpha",
                    )
                self.assertTrue(res.get("success"), f"Unexpected failure: {res}")
                self.assertEqual(res["pull_applied"], 0)
                self.assertEqual(res["pull_skipped"], 1)
                conn = sqlite3.connect(self.db)
                row = conn.execute(
                    "SELECT 1 FROM memory_skills WHERE name = ?", (skill_name,)
                ).fetchone()
                conn.close()
                self.assertIsNone(row)

    def test_skill_sync_real_server_cross_tenant_rejected(self):
        import secrets
        from infra.sync_client import _json_get, _json_post, sync_skills_with_peer

        now = time.time()
        self._seed_skill(
            self.peer_db,
            "beta-peer",
            "Beta peer skill",
            agent="peer-b",
            tenant_id="tenant-beta",
            updated_at=now - 5,
        )

        test_token = secrets.token_urlsafe(32)
        with patch("infra.sync_server.SYNC_AUTH_TOKEN", test_token):
            server, url = self._make_server(tenant_id="tenant-beta")
            try:
                # Real server responses carry tenant_id scoped to server tenant
                same_tenant_resp = _json_get(
                    f"{url}/skills/changes?since=0&limit=100&tenant_id=tenant-beta"
                )
                self.assertIsInstance(same_tenant_resp, dict)
                assert same_tenant_resp is not None
                self.assertEqual(len(same_tenant_resp["skills"]), 1)
                self.assertEqual(same_tenant_resp["skills"][0]["tenant_id"], "tenant-beta")

                # Empty local skills vs mismatched real SyncServer must fail closed
                res_empty = sync_skills_with_peer(
                    db_path=self.db,
                    peer_url=url,
                    peer_name="peer-beta",
                    peer_agent_id="peer-b",
                    local_agent_id="agent-alpha",
                    tenant_id="tenant-alpha",
                )
                self.assertFalse(res_empty.get("success"), f"Expected 403/failure: {res_empty}")
                local_conn = sqlite3.connect(self.db)
                local_count = local_conn.execute(
                    "SELECT COUNT(*) FROM memory_skills"
                ).fetchone()[0]
                local_conn.close()
                self.assertEqual(local_count, 0)

                # Direct push with empty skills + mismatched tenant_id must also fail closed
                push_res = _json_post(
                    f"{url}/skills/push",
                    {"skills": [], "tenant_id": "tenant-alpha"},
                )
                self.assertIsNone(push_res)

                # Non-empty local skills vs mismatched real SyncServer must fail both directions
                self._seed_skill(
                    self.db,
                    "alpha-local",
                    "Alpha local skill",
                    agent="agent-alpha",
                    tenant_id="tenant-alpha",
                    updated_at=now - 5,
                )
                res_nonempty = sync_skills_with_peer(
                    db_path=self.db,
                    peer_url=url,
                    peer_name="peer-beta-nonempty",
                    peer_agent_id="peer-b",
                    local_agent_id="agent-alpha",
                    tenant_id="tenant-alpha",
                )
                self.assertFalse(
                    res_nonempty.get("success"), f"Expected 403/failure: {res_nonempty}"
                )

                local_conn = sqlite3.connect(self.db)
                local_names = {
                    r[0]
                    for r in local_conn.execute("SELECT name FROM memory_skills").fetchall()
                }
                local_conn.close()
                self.assertEqual(local_names, {"alpha-local"})

                peer_conn = sqlite3.connect(self.peer_db)
                peer_names = {
                    r[0]
                    for r in peer_conn.execute("SELECT name FROM memory_skills").fetchall()
                }
                peer_conn.close()
                self.assertEqual(peer_names, {"beta-peer"})
            finally:
                server.stop()

    def test_skill_sync_rejects_malformed_push_counts(self):
        from infra.sync_client import sync_skills_with_peer

        bad_payloads = [
            {"applied": True, "skipped": 0},
            {"applied": "1", "skipped": 0},
            {"applied": -1, "skipped": 0},
            {"applied": 0, "skipped": False},
            {"applied": 0, "skipped": -2},
            {"applied": 1.5, "skipped": 0},
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload):
                with (
                    patch("infra.sync_client._json_get", return_value={"skills": []}),
                    patch("infra.sync_client._json_post", return_value=payload),
                ):
                    res = sync_skills_with_peer(
                        db_path=self.db,
                        peer_url="http://127.0.0.1:9999",
                        peer_name="peer-bad-counts",
                    )
                self.assertFalse(res.get("success"))
                self.assertIn("error", res)
                self.assertIn("pull_applied", res)
                self.assertIn("pull_skipped", res)

        conn = sqlite3.connect(self.db)
        failed_push_rows = conn.execute(
            """SELECT COUNT(*) FROM sync_log
               WHERE peer_name = 'peer-bad-counts:skills:default'
                 AND direction = 'push' AND success = 0"""
        ).fetchone()[0]
        conn.close()
        self.assertEqual(failed_push_rows, len(bad_payloads))

    def test_skill_sync_rejects_unsafe_peer_urls_without_echo(self):
        from infra.sync_client import sync_skills_with_peer

        unsafe_urls = [
            "http://user:secret@127.0.0.1:8000",
            "http://@127.0.0.1:8000",
            "http://127.0.0.1:8000?a=1",
            "http://127.0.0.1:8000?",
            "http://127.0.0.1:8000#frag",
            "http://127.0.0.1:8000#",
        ]
        for bad_url in unsafe_urls:
            with self.subTest(bad_url=bad_url):
                res = sync_skills_with_peer(
                    db_path=self.db,
                    peer_url=bad_url,
                    peer_name="bad-url-peer",
                )
                self.assertFalse(res.get("success"))
                self.assertNotIn("secret", json.dumps(res))
                self.assertNotIn(bad_url, json.dumps(res))

        conn = sqlite3.connect(self.db)
        log_dump = json.dumps(conn.execute("SELECT * FROM sync_log").fetchall())
        conn.close()
        self.assertNotIn("secret", log_dump)


# ===================================================================
# Rule-based contradiction resolver
# ===================================================================

class TestContradictionResolver(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db = str(self.tmp / "memory.db")

    def _make_note(self, conn, nid, content, ts):
        conn.execute(
            "INSERT INTO memories (id, content, source_file, created_at, updated_at, observed_at) VALUES (?, ?, ?, ?, ?, ?)",
            (nid, content, nid, ts, ts, ts),
        )
        conn.commit()

    def test_auto_keep_both_when_future_enabled(self):
        os_env_patch = {"MEMORY_CONTRADICTION_AUTO_RESOLVE_LLM": "1"}
        with patch.dict("os.environ", os_env_patch, clear=False):
            from knowledge_graph.contradiction_resolver import _pick_strategy

            mock_provider = MagicMock()
            mock_provider.generate.return_value = {"content": '{"action": "keep_both", "rationale": "mock"}'}
            with patch("knowledge_graph.contradiction_resolver._get_provider", return_value=mock_provider):
                row_a = ("note-a", "Content A", "Title A", "2026-01-01", "2026-01-01", "{}")
                row_b = ("note-b", "Content B", "Title B", "2026-02-01", "2026-02-01", "{}")
                strategy = _pick_strategy(row_a, row_b)
                self.assertEqual(strategy, "keep_both")


# ===================================================================
# MCP Federated Skills Tool Test
# ===================================================================

class TestMCPListFederatedSkills(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db_path = str(self.tmp / "memory.db")

    def test_list_federated_skills_filtering(self):
        from skill_extractor import ensure_skill_schema
        from mcp_surface.mcp_maintenance import memory_list_federated_skills

        # Set up database file
        conn = sqlite3.connect(self.db_path)
        ensure_skill_schema(conn)
        for col, ctype in [
            ("hit_vector", "TEXT DEFAULT '{}'"),
            ("last_used_vector", "TEXT DEFAULT '{}'"),
            ("logical_clock", "INTEGER DEFAULT 0"),
        ]:
            try:
                conn.execute(f"ALTER TABLE memory_skills ADD COLUMN {col} {ctype}")
            except sqlite3.OperationalError:
                pass

        # Insert two skills
        conn.execute(
            """INSERT INTO memory_skills
               (name, hit_vector, last_used_vector, hit_count, last_used_at, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            ("skill-ab", json.dumps({"agent-a": 3, "agent-b": 1}), json.dumps({"agent-a": 100.0, "agent-b": 100.0}), 4, 100.0, 100.0, 100.0),
        )
        conn.execute(
            """INSERT INTO memory_skills
               (name, hit_vector, last_used_vector, hit_count, last_used_at, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            ("skill-c", json.dumps({"agent-c": 2}), json.dumps({"agent-c": 150.0}), 2, 150.0, 100.0, 100.0),
        )
        conn.commit()
        conn.close()

        # Call with patched MEMORY_DB_PATH so connection pool routes correctly
        with patch.dict("os.environ", {"MEMORY_DB_PATH": self.db_path}):
            # No filter should return both
            res_all = json.loads(memory_list_federated_skills(limit=10))
            self.assertEqual(res_all["count"], 2)

            # Filter by agent-a should only return skill-ab
            res_a = json.loads(memory_list_federated_skills(limit=10, agent_filter="agent-a"))
            self.assertEqual(res_a["count"], 1)
            self.assertEqual(res_a["skills"][0]["name"], "skill-ab")

            # Filter by agent-c should only return skill-c
            res_c = json.loads(memory_list_federated_skills(limit=10, agent_filter="agent-c"))
            self.assertEqual(res_c["count"], 1)
            self.assertEqual(res_c["skills"][0]["name"], "skill-c")


# ===================================================================
# Federated skill decay
# ===================================================================

class TestFederatedSkillDecay(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_decay_per_agent_vector(self):
        from skill_extractor import ensure_skill_schema
        from cron.cron_skill_decay import _decayed_skills

        conn = _make_db(self.tmp)
        ensure_skill_schema(conn)
        now = time.time()
        conn.execute(
            """INSERT INTO memory_skills
               (name, hit_count, hit_vector, last_used_vector, last_used_at,
                created_at, updated_at, logical_clock)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "skill-v",
                5,
                json.dumps({"agent-a": 3, "agent-b": 2}),
                json.dumps({"agent-a": now - 3_000_000, "agent-b": now - 1000}),
                now - 1000,
                now - 1000,
                now - 1000,
                10,
            ),
        )
        conn.commit()
        cutoff_days = 30
        decayed, deleted = _decayed_skills(conn, max_age_days=cutoff_days, decay_factor=0.5, delete_threshold=0.5)
        self.assertEqual(len(deleted), 0)
        self.assertEqual(len(decayed), 1)
        _sid, _name, new_hit, new_hv, new_luv, new_lu = decayed[0]
        self.assertIsInstance(new_hv, dict)
        self.assertEqual(new_hv.get("agent-a"), 1)
        self.assertEqual(new_hv.get("agent-b"), 2)
        self.assertEqual(new_hit, 3)
        self.assertEqual(new_luv.get("agent-a"), now - 3_000_000)
        self.assertEqual(new_luv.get("agent-b"), now - 1000)
        self.assertEqual(new_lu, now - 1000)

        from cron.cron_skill_decay import _apply_decay
        _apply_decay(conn, decayed)
        row = conn.execute("SELECT hit_count, hit_vector, last_used_vector, last_used_at FROM memory_skills WHERE id=?", (_sid,)).fetchone()
        self.assertEqual(row["hit_count"], 3)
        self.assertEqual(json.loads(row["last_used_vector"]), {"agent-a": now - 3_000_000, "agent-b": now - 1000})
        self.assertEqual(row["last_used_at"], now - 1000)
        conn.close()

    def test_decay_deletes_when_below_threshold(self):
        from skill_extractor import ensure_skill_schema
        from cron.cron_skill_decay import _decayed_skills

        conn = _make_db(self.tmp)
        ensure_skill_schema(conn)
        now = time.time()
        conn.execute(
            """INSERT INTO memory_skills
               (name, hit_count, hit_vector, last_used_vector,
                last_used_at, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                "skill-d",
                1,
                json.dumps({"agent-a": 1}),
                json.dumps({"agent-a": now - 3_000_000}),
                now - 3_000_000,
                now - 3_000_000,
                now - 3_000_000,
            ),
        )
        conn.commit()
        decayed, deleted = _decayed_skills(conn, max_age_days=30, decay_factor=0.5, delete_threshold=0.5)
        self.assertIn("skill-d", deleted)
        conn.close()


if __name__ == "__main__":
    unittest.main()
