"""Wave 1 Lane 1 comprehensive tests: GDPR lifecycle, crypto, holds, DSAR, security."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import stat
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))


def _bootstrap_db(db_path: Path) -> sqlite3.Connection:
    from fact.fact_schema import ensure_facts_schema
    from infra.migration_runner import run_migrations

    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    run_migrations(conn)
    ensure_facts_schema(conn)
    conn.commit()
    return conn


def _grant_gdpr_role(conn: sqlite3.Connection, principal_id: str, tenant_id: str) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO principals (id, kind, display_name, tenant_id) "
        "VALUES (?, 'agent', ?, ?)",
        (principal_id, principal_id, tenant_id),
    )
    conn.execute(
        "INSERT OR IGNORE INTO role_bindings (principal_id, role_id) "
        "VALUES (?, 'role_gdpr_erase')",
        (principal_id,),
    )
    conn.commit()


class TestCryptoEd25519:
    def test_persists_encrypted_0600_key_and_signs_verifies(self, tmp_path: Path, monkeypatch) -> None:
        from infra.crypto import (
            is_encrypted_secret,
            load_or_create_ed25519_signing_key,
            sign_ed25519,
            verify_ed25519,
        )

        master = tmp_path / ".master_key"
        monkeypatch.setenv("MEMORY_MASTER_KEY", "a" * 64)
        key_file = tmp_path / ".gdpr_signing_key"
        priv, pub, kid = load_or_create_ed25519_signing_key(key_path=key_file, create=True)
        assert key_file.exists()
        assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
        raw_on_disk = key_file.read_text(encoding="utf-8").strip()
        assert is_encrypted_secret(raw_on_disk)
        assert b"BEGIN PRIVATE KEY" not in raw_on_disk.encode("utf-8")
        assert len(kid) == 16

        priv2, pub2, kid2 = load_or_create_ed25519_signing_key(key_path=key_file, create=False)
        assert (priv2, pub2, kid2) == (priv, pub, kid)

        sig = sign_ed25519(b"canonical-payload", priv)
        assert verify_ed25519(b"canonical-payload", sig, pub) is True
        assert verify_ed25519(b"tampered-payload", sig, pub) is False
        assert verify_ed25519(b"canonical-payload", "not-base64!!!", pub) is False
        assert verify_ed25519(b"canonical-payload", sig, b"not-a-pem") is False
        assert not master.exists()


class TestMigration093OutboxAndRollback:
    def test_delete_trigger_emits_redacted_metadata_only(self, tmp_path: Path) -> None:
        db_path = tmp_path / "memory.db"
        conn = _bootstrap_db(db_path)
        try:
            conn.execute(
                "INSERT INTO memories (id, content, tags, category, tenant_id, data_subject_sub) "
                "VALUES ('m1', 'TOP_SECRET_CANARY_99', 'secret-tag', 'private', 'tenant-a', 'alice@example.com')"
            )
            conn.execute("DELETE FROM memory_events")
            conn.execute("DELETE FROM memories WHERE id = 'm1'")
            conn.commit()
            rows = conn.execute(
                "SELECT event_type, note_id, payload FROM memory_events"
            ).fetchall()
            assert len(rows) == 1
            assert rows[0][0] == "memory_deleted"
            assert rows[0][1] == "m1"
            payload = json.loads(rows[0][2])
            assert payload == {"id": "m1", "tenant_id": "tenant-a", "deleted": True}
            assert payload["deleted"] is True
            assert "TOP_SECRET_CANARY_99" not in rows[0][2]
            assert "secret-tag" not in rows[0][2]
        finally:
            conn.close()

    def test_093_down_preserves_gdpr_requests_rows(self, tmp_path: Path) -> None:
        from infra.migration_runner import migrate_down, run_migrations

        db_path = tmp_path / "memory.db"
        conn = _bootstrap_db(db_path)
        try:
            conn.execute(
                "INSERT INTO gdpr_requests "
                "(id, principal_id, data_subject_hash, status, tenant_id, request_type) "
                "VALUES ('req-keep-1', 'admin', 'hash123', 'completed', 'tenant-a', 'erase')"
            )
            conn.commit()
            migrate_down(conn, target_version=92)
            row = conn.execute(
                "SELECT id, principal_id, data_subject_hash, status, tenant_id FROM gdpr_requests WHERE id = 'req-keep-1'"
            ).fetchone()
            assert row == ("req-keep-1", "admin", "hash123", "completed", "tenant-a")
            run_migrations(conn)
            row2 = conn.execute(
                "SELECT id, request_type FROM gdpr_requests WHERE id = 'req-keep-1'"
            ).fetchone()
            assert row2 == ("req-keep-1", "erase")
        finally:
            conn.close()


class TestGDPRLifecycleAndSecurity:
    @pytest.mark.parametrize(
        "bad_sub",
        ["", "   ", "\t\n", "a\x00b", "x" * 513, True, False, 123, None, ["a"]],
    )
    def test_rejects_invalid_data_subject_sub_before_db_touch(self, tmp_path: Path, bad_sub) -> None:
        from infra.gdpr import gdpr_erase

        db_path = tmp_path / "memory.db"
        conn = _bootstrap_db(db_path)
        try:
            conn.execute(
                "INSERT INTO memories (id, content, tenant_id, data_subject_sub) "
                "VALUES ('keep', 'do not wipe', 'tenant-a', 'alice@a.com')"
            )
            conn.commit()
            with pytest.raises(ValueError):
                gdpr_erase(conn, "admin", bad_sub, tenant_id="tenant-a", db_path=db_path)
            assert conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 1
        finally:
            conn.close()

    def test_legal_hold_blocks_erase_with_zero_side_effects(self, tmp_path: Path) -> None:
        from infra.gdpr import gdpr_erase, list_legal_holds, place_legal_hold, release_legal_hold

        db_path = tmp_path / "memory.db"
        md_file = tmp_path / "lessons" / "held.md"
        md_file.parent.mkdir(parents=True)
        md_file.write_text("held content", encoding="utf-8")
        conn = _bootstrap_db(db_path)
        try:
            conn.execute(
                "INSERT INTO memories (id, content, source_file, tenant_id, data_subject_sub) "
                "VALUES ('held-1', 'held content', 'lessons/held.md', 'tenant-a', 'alice@a.com')"
            )
            conn.commit()
            hold = place_legal_hold(
                conn, "tenant-a", "alice@a.com", "Litigation hold", "legal-admin", db_path=db_path
            )
            assert len(list_legal_holds(conn, "tenant-a", status="active")) == 1
            assert list_legal_holds(conn, "tenant-b") == []

            res = gdpr_erase(conn, "admin", "alice@a.com", tenant_id="tenant-a", db_path=db_path)
            assert res["status"] == "held_legal_hold"
            assert res["hold_id"] == hold["id"]
            assert res["rows_deleted"] == {}
            assert conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM gdpr_requests").fetchone()[0] == 0
            assert md_file.exists()

            release_legal_hold(conn, "tenant-a", hold["id"], "legal-admin")
            res2 = gdpr_erase(conn, "admin", "alice@a.com", tenant_id="tenant-a", db_path=db_path)
            assert res2["status"] == "completed"
            assert conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 0
            assert not md_file.exists()
        finally:
            conn.close()

    def test_ed25519_cert_verify_and_duplicate_request_rejected(self, tmp_path: Path) -> None:
        from infra.gdpr import DuplicateRequestError, gdpr_erase, verify_certificate

        db_path = tmp_path / "memory.db"
        key_path = tmp_path / ".gdpr_signing_key"
        conn = _bootstrap_db(db_path)
        try:
            conn.execute(
                "INSERT INTO memories (id, content, tenant_id, data_subject_sub) "
                "VALUES ('m1', 'hello', 'tenant-a', 'u1@a.com')"
            )
            conn.commit()
            cert = gdpr_erase(
                conn, "admin", "u1@a.com", tenant_id="tenant-a", request_id="req-fixed-1", db_path=db_path
            )
            assert cert["signature_algorithm"] == "ed25519"
            assert len(cert["certificate_hash"]) == 64
            assert cert["signature"]
            assert verify_certificate(cert, key_path=key_path) is True

            tampered = dict(cert, md_files_deleted=99)
            assert verify_certificate(tampered, key_path=key_path) is False
            bad_alg = dict(cert, signature_algorithm="none")
            assert verify_certificate(bad_alg, key_path=key_path) is False
            sha_alg = dict(cert, signature_algorithm="sha256")
            assert verify_certificate(sha_alg, key_path=key_path) is False
            bad_sig = dict(cert, signature="AAAA" + cert["signature"][4:])
            assert verify_certificate(bad_sig, key_path=key_path) is False

            with pytest.raises(DuplicateRequestError):
                gdpr_erase(
                    conn, "admin", "u1@a.com", tenant_id="tenant-a", request_id="req-fixed-1", db_path=db_path
                )
        finally:
            conn.close()

    def test_path_containment_and_conflict_unlink_post_commit(self, tmp_path: Path, monkeypatch) -> None:
        from infra.gdpr import gdpr_erase, resolve_safe_source_path

        mem_root = tmp_path / "mem"
        evil_root = tmp_path / "mem-evil"
        mem_root.mkdir()
        evil_root.mkdir()
        victim = evil_root / "victim.md"
        victim.write_text("do not delete", encoding="utf-8")
        symlink_escape = mem_root / "link.md"
        symlink_escape.symlink_to(victim)

        in_root = mem_root / "cat" / "note.md"
        in_root.parent.mkdir(parents=True)
        in_root.write_text("erase me", encoding="utf-8")
        conflict = mem_root / "cat" / "note.md.conflict-123-456"
        conflict.write_text("conflict copy", encoding="utf-8")

        assert resolve_safe_source_path("../../etc/passwd", mem_root) is None
        assert resolve_safe_source_path("a\x00b.md", mem_root) is None
        assert resolve_safe_source_path(str(victim), mem_root) is None
        assert resolve_safe_source_path(str(symlink_escape), mem_root) is None
        assert resolve_safe_source_path("cat/note.md", mem_root) == in_root.resolve()

        monkeypatch.chdir(evil_root)
        db_path = mem_root / "memory.db"
        conn = _bootstrap_db(db_path)
        try:
            conn.execute(
                "INSERT INTO memories (id, content, source_file, tenant_id, data_subject_sub) "
                "VALUES ('safe-1', 'erase', 'cat/note.md', 't1', 's1'), "
                "('esc-1', 'escape', ?, 't1', 's1'), "
                "('sym-1', 'sym', 'link.md', 't1', 's1')",
                (str(victim),),
            )
            conn.commit()
            res = gdpr_erase(conn, "admin", "s1", tenant_id="t1", db_path=db_path)
            assert res["status"] == "completed"
            assert not in_root.exists()
            assert not conflict.exists()
            assert victim.exists()
        finally:
            conn.close()

    def test_mid_erase_failure_rolls_back_atomically(self, tmp_path: Path, monkeypatch) -> None:
        from infra import gdpr

        db_path = tmp_path / "memory.db"
        md_file = tmp_path / "lessons" / "keep.md"
        md_file.parent.mkdir(parents=True)
        md_file.write_text("must survive rollback", encoding="utf-8")
        conn = _bootstrap_db(db_path)
        try:
            conn.execute(
                "INSERT INTO memories (id, content, source_file, tenant_id, data_subject_sub) "
                "VALUES ('rb-1', 'must survive', 'lessons/keep.md', 't1', 's1')"
            )
            conn.commit()

            def _boom(*_a, **_kw):
                raise RuntimeError("injected mid-erase failure")

            monkeypatch.setattr(gdpr, "_record_erasure_tombstones", _boom)
            with pytest.raises(RuntimeError, match="rolled back"):
                gdpr.gdpr_erase(conn, "admin", "s1", tenant_id="t1", db_path=db_path)

            assert conn.execute("SELECT COUNT(*) FROM memories WHERE id='rb-1'").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM gdpr_requests").fetchone()[0] == 0
            assert md_file.exists()
        finally:
            conn.close()

    def test_audit_anonymization_matches_alias_and_null_tenant(self, tmp_path: Path) -> None:
        from infra.gdpr import gdpr_erase

        db_path = tmp_path / "memory.db"
        conn = _bootstrap_db(db_path)
        try:
            sub = "alice@t1.com"
            alias = "sub_" + hashlib.sha256(sub.encode("utf-8")).hexdigest()[:32]
            conn.execute(
                "INSERT INTO memories (id, content, tenant_id, data_subject_sub) "
                "VALUES ('a-m1', 'secret', 't1', ?)",
                (sub,),
            )
            conn.execute(
                "INSERT INTO memory_audit_log (ts, tool, args, latency_ms, tenant_id, principal_id, top1_id) "
                "VALUES (1.0, 'search', '{\"q\":\"secret\"}', 1.0, 't1', ?, 'a-m1'), "
                "(2.0, 'save', '{\"text\":\"pii\"}', 1.0, NULL, ?, 'a-m1')",
                (sub, alias),
            )
            conn.commit()
            res = gdpr_erase(conn, "admin", sub, tenant_id="t1", db_path=db_path)
            assert res["status"] == "completed"
            rows = conn.execute(
                "SELECT principal_id, args, top1_id FROM memory_audit_log ORDER BY ts"
            ).fetchall()
            assert len(rows) == 2
            for pid, args, top1 in rows:
                assert pid.startswith("erased-subject-")
                assert args == '{"redacted": true}'
                assert top1 is None
        finally:
            conn.close()

    def test_dsar_export_scopes_subject_and_redacts_audit_secrets(self, tmp_path: Path) -> None:
        from infra.gdpr import gdpr_export_subject, verify_certificate

        db_path = tmp_path / "memory.db"
        conn = _bootstrap_db(db_path)
        try:
            sk = "sk-proj-" + ("AbCdEf12" * 3)
            conn.execute(
                "INSERT INTO memories (id, content, tenant_id, data_subject_sub) "
                "VALUES ('e1', 'alice data', 't1', 'alice'), "
                "('e2', 'bob secret', 't1', 'bob'), "
                "('e3', 'tenant2 secret', 't2', 'alice')"
            )
            conn.execute(
                "INSERT INTO memory_audit_log (ts, tool, args, latency_ms, tenant_id, principal_id) "
                "VALUES (1.0, 'save', ?, 1.0, 't1', 'alice')",
                (json.dumps({"token": sk, "email": "alice@x.com"}),),
            )
            conn.commit()
            export = gdpr_export_subject(conn, "admin", "alice", "t1", db_path=db_path)
            assert [m["id"] for m in export["memories"]] == ["e1"]
            assert "bob secret" not in json.dumps(export)
            assert "tenant2 secret" not in json.dumps(export)
            assert sk not in json.dumps(export["audit_summary"])
            assert "alice@x.com" not in json.dumps(export["audit_summary"])
            assert verify_certificate(export["manifest"], key_path=tmp_path / ".gdpr_signing_key") is True
        finally:
            conn.close()

    def test_tombstone_replay_deletes_resurrected_rows(self, tmp_path: Path) -> None:
        from infra.gdpr import replay_erasure_tombstones

        db_path = tmp_path / "memory.db"
        conn = _bootstrap_db(db_path)
        try:
            conn.execute(
                "INSERT INTO memories (id, content, tenant_id, data_subject_sub) "
                "VALUES ('res-1', 'resurrected', 't1', 'alice'), "
                "('keep-2', 'other', 't2', 'alice')"
            )
            conn.commit()
            out = replay_erasure_tombstones(
                conn,
                [{"tenant_id": "t1", "note_id": "res-1"}],
                tenant_id="t1",
            )
            assert out["memories_deleted"] == 1
            remaining = [r[0] for r in conn.execute("SELECT id FROM memories").fetchall()]
            assert remaining == ["keep-2"]
        finally:
            conn.close()


class TestGDPRMCPAndAuth:
    def test_mcp_gdpr_erase_rejects_forgery_and_non_bool_confirm(self, tmp_path: Path, monkeypatch) -> None:
        from mcp_surface.mcp_maintenance_ops import _op_gdpr_erase

        db_path = tmp_path / "memory.db"
        conn = _bootstrap_db(db_path)
        _grant_gdpr_role(conn, "admin-a", "tenant-a")
        conn.execute(
            "INSERT INTO memories (id, content, tenant_id, data_subject_sub) "
            "VALUES ('m-b', 'tenant b', 'tenant-b', 'victim')"
        )
        conn.commit()
        conn.close()
        monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))

        r_yes = _op_gdpr_erase(data_subject_sub="victim", confirm="yes")
        assert "INVALID_PARAMS" in r_yes
        r_one = _op_gdpr_erase(data_subject_sub="victim", confirm=1)
        assert "INVALID_PARAMS" in r_one

        fake_ctx = SimpleNamespace(principal_id="admin-a", tenant_id="tenant-a", agent_id="admin-a")
        with patch("agent_context.get_agent", return_value=fake_ctx):
            r_forge_t = _op_gdpr_erase(
                data_subject_sub="victim", tenant_id="tenant-b", confirm=True
            )
            assert "AUTHORIZATION_DENIED" in r_forge_t
            r_forge_p = _op_gdpr_erase(
                principal_id="root", data_subject_sub="victim", confirm=True
            )
            assert "AUTHORIZATION_DENIED" in r_forge_p

        with patch("agent_context.get_agent", return_value=SimpleNamespace(principal_id=None, tenant_id=None)):
            r_anon = _op_gdpr_erase(data_subject_sub="victim", confirm=True)
            assert "AUTHORIZATION_DENIED" in r_anon

    def test_api_server_gdpr_mixin_wiring_and_forgery_gate(self, tmp_path: Path, monkeypatch) -> None:
        from infra.api_gdpr import GdprMixin

        monkeypatch.setenv("MEMORY_AUTH_MODE", "closed")

        class _DummyHandler(GdprMixin):
            def __init__(self, db_path: Path, body: dict):
                self.server = SimpleNamespace(db_path=db_path, bump_write_epoch=lambda: None)
                self._principal = SimpleNamespace(id="admin-a", tenant_id="tenant-a")
                self._principal_id = "admin-a"
                self._tenant_id = "tenant-a"
                self._body = body
                self.status = None
                self.payload = None

            def _read_json_body(self):
                return self._body

            def _error(self, message, status_code):
                self.status = status_code
                self.payload = {"error": message}

            def _write_json(self, data, status_code=200):
                self.status = status_code
                self.payload = data

            def _authorize(self, **kw):
                from infra.authorizer import mcp_authorize

                return mcp_authorize(**kw)

        db_path = tmp_path / "memory.db"
        conn = _bootstrap_db(db_path)
        _grant_gdpr_role(conn, "admin-a", "tenant-a")
        conn.close()

        auth_decisions: list[bool] = []
        from infra import authorizer as _auth_mod
        orig_log_auth = _auth_mod.log_authorization_decision

        def _capture_auth(**kw):
            auth_decisions.append(bool(kw.get("allowed")))
            return orig_log_auth(**kw)

        with patch("infra.authorizer.log_authorization_decision", side_effect=_capture_auth):
            # Real RBAC denial (ungranted principal) across routes.
            h_unauth = _DummyHandler(db_path, {"data_subject_sub": "u1", "confirm": True})
            h_unauth._principal = SimpleNamespace(id="reader-a", tenant_id="tenant-a")
            h_unauth._principal_id = "reader-a"
            h_unauth._handle_gdpr_erase()
            assert h_unauth.status == 403
            assert auth_decisions[-1] is False

            # Forgery rejected on all GDPR routes (query & body).
            h_forge = _DummyHandler(db_path, {"data_subject_sub": "u1", "tenant_id": "tenant-b", "confirm": True})
            h_forge._handle_gdpr_erase()
            assert h_forge.status == 403
            h_req_forge = _DummyHandler(db_path, {})
            h_req_forge._handle_gdpr_list_requests({"tenant_id": ["tenant-b"]})
            assert h_req_forge.status == 403
            h_hl_forge = _DummyHandler(db_path, {})
            h_hl_forge._handle_gdpr_list_holds({"tenant_id": ["tenant-b"]})
            assert h_hl_forge.status == 403
            h_hd_forge = _DummyHandler(db_path, {"tenant_id": "tenant-b"})
            h_hd_forge._handle_gdpr_hold_release("hold-x", {})
            assert h_hd_forge.status == 403
            h_vf_forge = _DummyHandler(db_path, {"tenant_id": "tenant-b", "certificate": {}})
            h_vf_forge._handle_gdpr_verify()
            assert h_vf_forge.status == 403

            h_confirm = _DummyHandler(db_path, {"data_subject_sub": "u1", "confirm": "yes"})
            h_confirm._handle_gdpr_erase()
            assert h_confirm.status == 400

            h_confirm_int = _DummyHandler(db_path, {"data_subject_sub": "u1", "confirm": 1})
            h_confirm_int._handle_gdpr_erase()
            assert h_confirm_int.status == 400

            h_long_sub = _DummyHandler(db_path, {"data_subject_sub": "x" * 10000, "confirm": True})
            h_long_sub._handle_gdpr_erase()
            assert h_long_sub.status == 400

            h_ok = _DummyHandler(db_path, {"data_subject_sub": "u1", "confirm": True, "request_id": "rest-dup-1"})
            h_ok._handle_gdpr_erase()
            assert h_ok.status == 200
            assert True in auth_decisions
            cert = h_ok.payload

            # Verify rejects caller-supplied public_pem and cross-tenant cert.
            from infra.crypto import generate_ed25519_keypair
            _other_priv, other_pub = generate_ed25519_keypair()
            h_pub = _DummyHandler(db_path, {"certificate": cert, "public_pem": other_pub.decode("ascii")})
            h_pub._handle_gdpr_verify()
            assert h_pub.status == 400
            h_xtenant = _DummyHandler(db_path, {"certificate": {**cert, "tenant_id": "tenant-b"}})
            h_xtenant._handle_gdpr_verify()
            assert h_xtenant.status == 403
            h_vok = _DummyHandler(db_path, {"certificate": cert})
            h_vok._handle_gdpr_verify()
            assert h_vok.status == 200
            assert h_vok.payload == {"valid": True}

            # Hold release returns 404 for missing hold and 400 for empty/invalid hold_id.
            h_h400 = _DummyHandler(db_path, {})
            h_h400._handle_gdpr_hold_release("", {})
            assert h_h400.status == 400
            h_h404 = _DummyHandler(db_path, {})
            h_h404._handle_gdpr_hold_release("missing-hold-id", {})
            assert h_h404.status == 404

            h_dup = _DummyHandler(db_path, {"data_subject_sub": "u1", "confirm": True, "request_id": "rest-dup-1"})
            h_dup._handle_gdpr_erase()
            assert h_dup.status == 409


class TestPreR1AdversarialVectors:
    """Cross-lane end-to-end tests closing every Wave 1 hostile input vector."""

    def test_pre_v44_schema_rejects_bad_sub_and_fails_closed_on_valid_sub(self, tmp_path: Path) -> None:
        from infra.gdpr import gdpr_erase

        db_path = tmp_path / "pre_v44.db"
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT, source_file TEXT)")
            conn.execute("CREATE TABLE memory_audit_log (ts REAL, tool TEXT, args TEXT, principal_id TEXT)")
            conn.execute("INSERT INTO memories VALUES ('m1', 'keep-me', 'm1.md')")
            conn.execute("INSERT INTO memory_audit_log VALUES (1.0, 'save', '{}', 'alice')")
            conn.commit()
            assert conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 1

            with pytest.raises(ValueError):
                gdpr_erase(conn, "admin", "", tenant_id="tenant-a", db_path=db_path)
            with pytest.raises(RuntimeError, match="rolled back"):
                gdpr_erase(conn, "admin", "alice", tenant_id="tenant-a", db_path=db_path)

            assert conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 1
            assert conn.execute("SELECT principal_id FROM memory_audit_log").fetchone()[0] == "alice"
        finally:
            conn.close()

    def test_racing_legal_hold_and_iso_expiry_and_purge_expired_hmac_match(self, tmp_path: Path) -> None:
        from datetime import datetime, timedelta, timezone
        from infra import gdpr
        from memory_delete import purge_expired

        db_path = tmp_path / "memory.db"
        md_file = tmp_path / "lessons" / "race.md"
        md_file.parent.mkdir(parents=True)
        md_file.write_text("race canary", encoding="utf-8")
        conn = _bootstrap_db(db_path)
        try:
            old_ts = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat()
            conn.execute(
                "INSERT INTO memories (id, content, source_file, tenant_id, data_subject_sub, deleted_at) "
                "VALUES ('race-1', 'race canary', 'lessons/race.md', 'tenant-a', 'alice@a.com', ?)",
                (old_ts,),
            )
            conn.commit()
            assert conn.execute("SELECT COUNT(*) FROM memories WHERE id='race-1'").fetchone()[0] == 1

            # Race: insert hold right before inside-tx hold check executes.
            orig_check = gdpr.has_active_legal_hold

            def _racing_check(c, tid, sub, **kw):
                sub_h = gdpr._hash_subject(sub, tid, conn=c, **kw)
                c.execute(
                    "INSERT INTO gdpr_legal_holds (id, tenant_id, data_subject_hash, reason, created_by, status) "
                    "VALUES ('hold-race', ?, ?, 'mid-erase race', 'legal', 'active')",
                    (tid, sub_h),
                )
                return orig_check(c, tid, sub, **kw)

            with patch.object(gdpr, "has_active_legal_hold", side_effect=_racing_check):
                res = gdpr.gdpr_erase(conn, "admin", "alice@a.com", tenant_id="tenant-a", db_path=db_path)
            assert res["status"] == "held_legal_hold"
            assert conn.execute("SELECT COUNT(*) FROM memories WHERE id='race-1'").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM gdpr_requests").fetchone()[0] == 0
            assert md_file.exists()

            # Cross-lane: place hold via infra.gdpr (HMAC-SHA256) and verify memory_delete.purge_expired honors it!
            hold = gdpr.place_legal_hold(
                conn, "tenant-a", "alice@a.com", "Litigation hold", "legal", db_path=db_path
            )
            with patch("infra.authorizer.mcp_authorize", return_value=True):
                assert purge_expired(db_path, tenant_id="tenant-a") == 0
            assert conn.execute("SELECT COUNT(*) FROM memories WHERE id='race-1'").fetchone()[0] == 1

            # Same-day expired ISO-8601 timestamp must NOT stay active.
            gdpr.release_legal_hold(conn, "tenant-a", hold["id"], "legal")
            expired_iso = (datetime.now(timezone.utc) - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
            gdpr.place_legal_hold(
                conn, "tenant-a", "alice@a.com", "Expired hold", "legal",
                expires_at=expired_iso, db_path=db_path,
            )
            res2 = gdpr.gdpr_erase(conn, "admin", "alice@a.com", tenant_id="tenant-a", db_path=db_path)
            assert res2["status"] == "completed"
            assert conn.execute("SELECT COUNT(*) FROM memories WHERE id='race-1'").fetchone()[0] == 0
            assert not md_file.exists()
        finally:
            conn.close()

    def test_full_store_canary_and_real_journal_purge_keeps_cert_valid(self, tmp_path: Path) -> None:
        from contextlib import contextmanager
        from infra import gdpr
        from infra.crypto import generate_ed25519_keypair
        from infra.write_journal import _get_journal_conn, init_journal_db

        canary = "ULTRA_SECRET_CANARY_WV1_998877"
        sub = "canary@tenant-a.test"
        alias = "sub_" + hashlib.sha256(sub.encode("utf-8")).hexdigest()[:32]
        mem_id = "lessons/canary-note"
        db_path = tmp_path / "memory.db"
        journal_path = tmp_path / "journal.db"
        md_file = tmp_path / "lessons" / "canary-note.md"
        md_file.parent.mkdir(parents=True)
        md_file.write_text(canary, encoding="utf-8")
        usearch_file = tmp_path / "memory.usearch"
        usearch_file.write_bytes(b"fake-usearch-index")

        init_journal_db(journal_path)
        jconn = _get_journal_conn(journal_path)
        jconn.execute(
            "INSERT INTO write_journal (note_id, agent_id, category, title_slug, content, tenant_id, data_subject_sub) "
            "VALUES (?, 'ag', 'lessons', 'canary-note', ?, 'tenant-a', ?)",
            (mem_id, canary, sub),
        )
        jconn.execute(
            "INSERT INTO journal_failed (note_id, agent_id, category, title_slug, content, tenant_id, data_subject_sub, error) "
            "VALUES (?, 'ag', 'lessons', 'canary-note', ?, 'tenant-a', ?, 'err')",
            (mem_id, canary, sub),
        )
        jconn.commit()
        assert jconn.execute("SELECT COUNT(*) FROM write_journal").fetchone()[0] == 1
        assert jconn.execute("SELECT COUNT(*) FROM journal_failed").fetchone()[0] == 1

        conn = _bootstrap_db(db_path)
        try:
            conn.execute(
                "INSERT INTO memories (id, content, source_file, tags, tenant_id, data_subject_sub) "
                "VALUES (?, ?, 'lessons/canary-note.md', '[]', 'tenant-a', ?)",
                (mem_id, canary, sub),
            )
            mem_rowid = conn.execute("SELECT rowid FROM memories WHERE id = ?", (mem_id,)).fetchone()[0]
            conn.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts "
                "USING fts5(content, content='memories', content_rowid='rowid')"
            )
            conn.execute(
                "INSERT INTO memories_fts(rowid, content) VALUES (?, ?)",
                (mem_rowid, canary),
            )
            conn.execute(
                "INSERT INTO memory_events (event_type, note_id, payload) VALUES ('saved', ?, ?)",
                (mem_id, json.dumps({"content": canary})),
            )
            conn.execute(
                "INSERT INTO memory_revision_log (memory_id, revision_type, old_content, new_content) "
                "VALUES (?, 'amend', ?, 'new')",
                (mem_id, canary),
            )
            conn.execute(
                "INSERT INTO colbert_tokens (memory_id, position, token_text, vec, tenant_id) "
                "VALUES (?, 0, ?, X'00', 'tenant-a')",
                (mem_id, canary),
            )
            conn.execute(
                "INSERT INTO splade_tokens (memory_id, vocab_id, weight, tenant_id) "
                "VALUES (?, 7, 1.0, 'tenant-a')",
                (mem_id,),
            )
            conn.execute(
                "INSERT INTO task_queue (task_type, payload, source_note_id) VALUES ('embed', ?, ?)",
                (json.dumps({"content": canary, "note_id": mem_id}), mem_id),
            )
            conn.execute(
                "INSERT INTO shared_memories (agent_id, content, category, shared_at, source_note_id, tenant_id) "
                "VALUES ('ag', ?, 'lessons', '2026-01-01', ?, 'tenant-a')",
                (canary, mem_id),
            )
            conn.execute(
                "INSERT INTO belief_assertions (id, memory_id, belief_status, tenant_id, content) "
                "VALUES (55, ?, 'active', 'tenant-a', ?)",
                (mem_id, canary),
            )
            conn.execute(
                "INSERT INTO sessions (id, started_at, agent_id, summary_note_id, tenant_id) "
                "VALUES ('sess-c', '2026-01-01', ?, ?, 'tenant-a')",
                (sub, mem_id),
            )
            conn.execute(
                "INSERT INTO memory_embeddings (memory_id, content_hash, embedding, model_revision, dim, updated_at, tenant_id) "
                "VALUES (?, 'h1', X'00', 'rev', 1, '2026-01-01', 'tenant-a')",
                (mem_id,),
            )
            conn.execute(
                "INSERT INTO memory_vec_idx (id, n_vectors, dim, metric, quantization, connectivity, expansion_add, expansion_search, built_at, index_blob, key_count) "
                "VALUES (1, 1, 1, 'cos', 'f32', 16, 64, 64, '2026-01-01', X'BEEF', 1)"
            )
            conn.commit()
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute(
                "INSERT INTO backlinks (source_id, target_id, tenant_id) VALUES ('canary-note', 'other/note', 'tenant-a')"
            )
            conn.commit()
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute(
                "INSERT INTO memory_audit_log (ts, tool, args, latency_ms, tenant_id, principal_id, top1_id) "
                "VALUES (1.0, 'save', ?, 1.0, NULL, ?, ?)",
                (json.dumps({"q": canary}), alias, mem_id),
            )
            conn.commit()

            assert conn.execute("SELECT COUNT(*) FROM memories_fts WHERE memories_fts MATCH ?", (canary,)).fetchone()[0] == 1
            # Add file_mtimes (relative path) and triggerless external-content derived FTS5 tables.
            conn.execute(
                "INSERT OR IGNORE INTO file_mtimes (path, mtime, content_hash) VALUES ('lessons/canary-note.md', 123.0, 'abc')"
            )
            conn.execute(
                "INSERT INTO kg_facts (subject, predicate, object, source_memory, tenant_id) "
                "VALUES ('CanarySubj', 'has', ?, ?, 'tenant-a')",
                (canary, mem_id),
            )
            conn.execute("DROP TRIGGER IF EXISTS kg_facts_fts_ad")
            conn.execute(
                "INSERT INTO kg_facts_fts(kg_facts_fts) VALUES('rebuild')"
            )
            conn.execute(
                "INSERT INTO memory_chunks (parent_id, chunk_idx, start_offset, end_offset, content) "
                "VALUES (?, 0, 0, 10, ?)",
                (mem_id, canary),
            )
            conn.execute("DROP TRIGGER IF EXISTS memory_chunks_ad")
            conn.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS memory_chunks_fts "
                "USING fts5(content, content='memory_chunks', content_rowid='rowid')"
            )
            conn.execute("INSERT INTO memory_chunks_fts(memory_chunks_fts) VALUES('rebuild')")
            conn.commit()
            assert conn.execute("SELECT COUNT(*) FROM file_mtimes WHERE path = 'lessons/canary-note.md'").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM kg_facts_fts WHERE kg_facts_fts MATCH ?", (canary,)).fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM memory_chunks_fts WHERE memory_chunks_fts MATCH ?", (canary,)).fetchone()[0] == 1

            # Rule 9: assert flock acquired STRICTLY BEFORE first SQL mutation.
            events: list[str] = []
            orig_flock = gdpr._flock_ctx_for_db

            def _trace(stmt: str) -> None:
                up = stmt.lstrip().upper()
                if up.startswith(("DELETE ", "UPDATE ", "INSERT ")):
                    events.append("sql_write")

            @contextmanager
            def _tracked_flock(p):
                events.append("flock_enter")
                conn.set_trace_callback(_trace)
                try:
                    with orig_flock(p):
                        yield
                finally:
                    conn.set_trace_callback(None)

            with patch.object(gdpr, "_flock_ctx_for_db", side_effect=_tracked_flock):
                cert = gdpr.gdpr_erase(
                    conn, "admin", sub, tenant_id="tenant-a",
                    db_path=db_path, journal_path=journal_path,
                )

            assert events[0] == "flock_enter"
            assert "sql_write" in events[1:]
            assert cert["status"] == "completed"
            assert cert["md_files_deleted"] == 1
            # Returned certificate MUST verify even though journal.db rows were purged post-commit!
            key_path = tmp_path / ".gdpr_signing_key"
            assert gdpr.verify_certificate(cert, key_path=key_path) is True
            # Wrong Ed25519 key MUST fail verification.
            _other_priv, other_pub = generate_ed25519_keypair()
            assert gdpr.verify_certificate(cert, public_pem=other_pub) is False

            # Zero canaries in ALL SQL tables, journal.db, FTS5, and disk.
            for tbl in (
                "memories", "memory_events", "memory_revision_log", "colbert_tokens",
                "splade_tokens", "task_queue", "shared_memories", "belief_assertions",
                "sessions", "backlinks", "memory_vec_idx", "file_mtimes", "kg_facts",
                "memory_chunks",
            ):
                assert conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0] == 0, f"{tbl} leaked rows"
            assert conn.execute(
                "SELECT COUNT(*) FROM memories_fts WHERE memories_fts MATCH ?", (canary,)
            ).fetchone()[0] == 0
            assert conn.execute(
                "SELECT COUNT(*) FROM kg_facts_fts WHERE kg_facts_fts MATCH ?", (canary,)
            ).fetchone()[0] == 0
            assert conn.execute(
                "SELECT COUNT(*) FROM memory_chunks_fts WHERE memory_chunks_fts MATCH ?", (canary,)
            ).fetchone()[0] == 0
            audit_rows = conn.execute("SELECT principal_id, args, top1_id FROM memory_audit_log").fetchall()
            assert len(audit_rows) == 1
            assert canary not in json.dumps(audit_rows)
            assert audit_rows[0][0].startswith("erased-subject-")
            assert audit_rows[0][2] is None
            assert jconn.execute("SELECT COUNT(*) FROM write_journal").fetchone()[0] == 0
            assert jconn.execute("SELECT COUNT(*) FROM journal_failed").fetchone()[0] == 0
            assert not md_file.exists()
            assert not usearch_file.exists()
        finally:
            conn.close()


class TestR2RegressionGuards:
    """Targeted non-vacuous regression tests for Wave 1 R1 P0/P1/P2 findings."""

    def test_p0_3_hash_subject_fails_closed_on_crypto_error(self, tmp_path: Path, monkeypatch) -> None:
        from infra.crypto import CryptoError
        from infra.gdpr import _hash_subject

        monkeypatch.delenv("MEMORY_GDPR_SIGNING_KEY", raising=False)
        key_path = tmp_path / ".gdpr_signing_key"
        key_path.write_text("not-an-encrypted-envelope", encoding="utf-8")
        key_path.chmod(0o600)
        with pytest.raises(CryptoError):
            _hash_subject("alice@test", "tenant-a", key_path=key_path)

    def test_p1_1_env_signing_key_wins_even_with_explicit_key_path(self, tmp_path: Path, monkeypatch) -> None:
        from infra.crypto import ed25519_key_id, generate_ed25519_keypair, load_or_create_ed25519_signing_key

        env_priv, env_pub = generate_ed25519_keypair()
        key_path = tmp_path / ".gdpr_signing_key"
        monkeypatch.setenv("MEMORY_GDPR_SIGNING_KEY", env_priv.decode("ascii"))

        _p, pub_env, kid_env = load_or_create_ed25519_signing_key(key_path=key_path, create=True)
        assert kid_env == ed25519_key_id(env_pub)
        assert pub_env == env_pub
        assert not key_path.exists()

        _p2, _pub2, kid_file = load_or_create_ed25519_signing_key(
            key_path=key_path, create=True, ignore_env=True
        )
        assert kid_file != kid_env
        assert key_path.exists()

    def test_p1_3_all_gdpr_ops_routed_via_memory_maintenance(self, tmp_path: Path, monkeypatch) -> None:
        from infra.crypto import generate_ed25519_keypair
        from mcp_surface.mcp_maintenance import memory_maintenance

        db_path = tmp_path / "memory.db"
        conn = _bootstrap_db(db_path)
        _grant_gdpr_role(conn, "admin-a", "tenant-a")
        conn.execute(
            "INSERT INTO memories (id, content, tenant_id, data_subject_sub) "
            "VALUES ('m1', 'secret note', 'tenant-a', 'alice')"
        )
        conn.commit()
        conn.close()
        monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
        fake_ctx = SimpleNamespace(principal_id="admin-a", tenant_id="tenant-a", agent_id="admin-a")
        with patch("agent_context.get_agent", return_value=fake_ctx):
            hold_res = json.loads(
                memory_maintenance(
                    "gdpr_hold_place", data_subject_sub="alice", reason="litigation"
                )
            )
            assert hold_res["status"] == "active"

            list_res = json.loads(memory_maintenance("gdpr_hold_list"))
            assert len(list_res["holds"]) == 1

            bad_lim = memory_maintenance("gdpr_hold_list", limit=True)
            assert "INVALID_PARAMS" in bad_lim

            exp_res = json.loads(memory_maintenance("gdpr_export", data_subject_sub="alice"))
            assert exp_res["counts"]["memories"] == 1

            _other_priv, other_pub = generate_ed25519_keypair()
            bad_pub = memory_maintenance(
                "gdpr_verify_certificate",
                certificate=exp_res["manifest"],
                public_pem=other_pub.decode("ascii"),
            )
            assert "INVALID_PARAMS" in bad_pub

            xtenant_verify = memory_maintenance(
                "gdpr_verify_certificate",
                certificate={**exp_res["manifest"], "tenant_id": "tenant-b"},
            )
            assert "AUTHORIZATION_DENIED" in xtenant_verify

            ok_verify = json.loads(
                memory_maintenance("gdpr_verify_certificate", certificate=exp_res["manifest"])
            )
            assert ok_verify == {"valid": True}

            rel_res = json.loads(memory_maintenance("gdpr_hold_release", hold_id=hold_res["id"]))
            assert rel_res["status"] == "released"

            erase_res = json.loads(
                memory_maintenance("gdpr_erase", data_subject_sub="alice", confirm=True)
            )
            assert erase_res["status"] == "completed"
            assert erase_res["rows_deleted"]["memories"] == 1

    def test_p1_6_control_chars_rejected_and_yaml_quoted(self) -> None:
        from infra.gdpr import validate_data_subject_sub, validate_tenant_id
        from okf_export import _memory_to_okf
        from save.pipeline import _build_memory_file

        for bad in ("alice\npinned: true", "alice\r\n---", "alice\x7f", "alice\x00bob"):
            with pytest.raises(ValueError):
                validate_data_subject_sub(bad)
            with pytest.raises(ValueError):
                validate_tenant_id(bad)

        okf = _memory_to_okf(
            {
                "id": "lessons/test",
                "content": "hello",
                "tenant_id": "t:1 # comment",
                "data_subject_sub": "alice: [admin]",
            }
        )
        assert 'tenant_id: "t:1 # comment"' in okf
        assert 'data_subject_sub: "alice: [admin]"' in okf

        with pytest.raises(ValueError):
            _build_memory_file(
                content="hi",
                category="lessons",
                title_slug="t",
                tags_list=[],
                pinned=False,
                tenant_id="tenant-a",
                data_subject_sub="alice\npinned: true",
            )

    def test_p1_7_savepoint_and_stage_rename_restore_on_rollback(self, tmp_path: Path) -> None:
        from infra import gdpr

        db_path = tmp_path / "memory.db"
        md_file = tmp_path / "lessons" / "sp.md"
        md_file.parent.mkdir(parents=True)
        md_file.write_text("keep me on rollback", encoding="utf-8")

        conn = _bootstrap_db(db_path)
        try:
            conn.execute(
                "INSERT INTO memories (id, content, source_file, tenant_id, data_subject_sub) "
                "VALUES ('lessons/sp', 'body', 'lessons/sp.md', 'tenant-a', 'alice')"
            )
            conn.commit()

            # Pre-open caller transaction stays intact after failure rollback.
            conn.execute(
                "INSERT INTO memories (id, content, tenant_id, data_subject_sub) "
                "VALUES ('lessons/outer', 'outer', 'tenant-a', 'bob')"
            )
            assert conn.in_transaction is True
            with patch.object(gdpr, "_record_request", side_effect=RuntimeError("boom")):
                with pytest.raises(RuntimeError):
                    gdpr.gdpr_erase(conn, "admin", "alice", tenant_id="tenant-a", db_path=db_path)

            assert conn.in_transaction is True
            assert md_file.exists(), "staged file must be restored on SQL rollback"
            assert conn.execute("SELECT COUNT(*) FROM memories WHERE id='lessons/sp'").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM memories WHERE id='lessons/outer'").fetchone()[0] == 1
            conn.commit()
        finally:
            conn.close()

    def test_p2_3_anonymize_audit_clears_admin_top1_id(self, tmp_path: Path) -> None:
        from infra.gdpr import gdpr_erase

        db_path = tmp_path / "memory.db"
        conn = _bootstrap_db(db_path)
        try:
            conn.execute(
                "INSERT INTO memories (id, content, tenant_id, data_subject_sub) "
                "VALUES ('m-alice', 'secret', 'tenant-a', 'alice')"
            )
            conn.execute(
                "INSERT INTO memory_audit_log (ts, tool, args, latency_ms, tenant_id, principal_id, top1_id) "
                "VALUES (1.0, 'search', '{}', 1.0, 'tenant-a', 'admin-viewer', 'm-alice')"
            )
            conn.execute(
                "INSERT INTO memory_audit_log (ts, tool, args, latency_ms, tenant_id, principal_id, top1_id) "
                "VALUES (2.0, 'search', '{}', 1.0, 'tenant-b', 'other-admin', 'm-alice')"
            )
            conn.commit()
            gdpr_erase(conn, "admin", "alice", tenant_id="tenant-a", db_path=db_path)
            a_top1 = conn.execute(
                "SELECT top1_id FROM memory_audit_log WHERE principal_id='admin-viewer'"
            ).fetchone()[0]
            b_top1 = conn.execute(
                "SELECT top1_id FROM memory_audit_log WHERE principal_id='other-admin'"
            ).fetchone()[0]
            assert a_top1 is None
            assert b_top1 == "m-alice"
        finally:
            conn.close()

    def test_p2_4_resolve_safe_source_path_rejects_windows_relative_and_backslash(self, tmp_path: Path) -> None:
        from infra.gdpr import resolve_safe_source_path

        assert resolve_safe_source_path("C:foo\\bar.md", tmp_path) is None
        assert resolve_safe_source_path("lessons\\a.md", tmp_path) is None
        assert resolve_safe_source_path("C:\\temp\\a.md", tmp_path) is None
        assert resolve_safe_source_path("lessons/ok.md", tmp_path) is not None

    def test_p2_6_pii_dict_keys_nested_jwk_and_dlq_audit(self, tmp_path: Path) -> None:
        from coordination.messaging import ensure_dead_letter_table, process_dead_letters
        from infra.pii import redact_payload, redact_pii

        nested_jwk = '{"private_jwk": {"kty": "RSA", "meta": {"kid": "1"}, "d": "SECRET_D_VAL"}, "ok": true}'
        redacted_jwk = redact_pii(nested_jwk)
        assert "SECRET_D_VAL" not in redacted_jwk
        assert "[REDACTED:PRIVATE_JWK]" in redacted_jwk

        d = redact_payload({"alice@example.com": "value", "normal": "sk-proj-" + "1234567890abcdefghij"})
        assert "alice@example.com" not in json.dumps(d)
        assert ("sk-proj-" + "1234567890abcdefghij") not in json.dumps(d)

        conn = sqlite3.connect(str(tmp_path / "dlq.db"))
        try:
            conn.execute(
                "CREATE TABLE agent_messages (id INTEGER PRIMARY KEY, from_agent TEXT, to_agent TEXT, "
                "message_type TEXT, payload TEXT, status TEXT, created_at REAL)"
            )
            ensure_dead_letter_table(conn)
            conn.execute(
                "INSERT INTO agent_messages (from_agent, to_agent, message_type, payload, status, created_at) "
                "VALUES ('a', 'b', 'msg', ?, 'pending', 1.0)",
                (json.dumps({"email": "bob@secret.org", "note": "sk-ant-" + "1234567890abcdefghijkl"}),),
            )
            conn.commit()
            assert process_dead_letters(conn, max_age_days=1) == 1
            dlq_payload = conn.execute("SELECT payload FROM dead_letter_messages").fetchone()[0]
            assert "bob@secret.org" not in dlq_payload
            assert ("sk-ant-" + "1234567890abcdefghijkl") not in dlq_payload
        finally:
            conn.close()

    def test_p1_8_replay_erasure_tombstones_subject_only_and_cleanup(self, tmp_path: Path) -> None:
        from contextlib import contextmanager
        from infra import gdpr
        from infra.write_journal import _get_journal_conn, init_journal_db

        db_path = tmp_path / "memory.db"
        journal_path = tmp_path / "journal.db"
        md_file = tmp_path / "lessons" / "replay.md"
        md_file.parent.mkdir(parents=True)
        md_file.write_text("canary replay", encoding="utf-8")
        usearch_file = tmp_path / "memory.usearch"
        usearch_file.write_bytes(b"vec")

        init_journal_db(journal_path)
        jconn = _get_journal_conn(journal_path)
        jconn.execute(
            "INSERT INTO write_journal (note_id, agent_id, category, title_slug, content, tenant_id, data_subject_sub) "
            "VALUES ('lessons/replay', 'ag', 'lessons', 'replay', 'c', 'tenant-a', 'alice')"
        )
        jconn.commit()
        jconn.close()

        conn = _bootstrap_db(db_path)
        try:
            conn.execute(
                "INSERT INTO memories (id, content, source_file, tenant_id, data_subject_sub) "
                "VALUES ('lessons/replay', 'body', 'lessons/replay.md', 'tenant-a', 'alice')"
            )
            conn.execute(
                "INSERT INTO memory_embeddings (memory_id, content_hash, embedding, model_revision, dim, updated_at, tenant_id) "
                "VALUES ('lessons/replay', 'h', X'00', 'r', 1, '2026-01-01', 'tenant-a')"
            )
            conn.commit()
            sub_hash = gdpr._hash_subject("alice", "tenant-a", conn=conn, db_path=db_path)
            events: list[str] = []
            orig_flock = gdpr._flock_ctx_for_db

            @contextmanager
            def _tracked(p):
                events.append("flock")
                with orig_flock(p):
                    yield

            with patch.object(gdpr, "_flock_ctx_for_db", side_effect=_tracked):
                res = gdpr.replay_erasure_tombstones(
                    conn,
                    [{"tenant_id": "tenant-a", "note_id": None, "data_subject_hash": sub_hash}],
                    tenant_id="tenant-a",
                    db_path=db_path,
                    journal_path=journal_path,
                )
            assert events == ["flock"]
            assert res["memories_deleted"] == 1
            assert not md_file.exists()
            assert not usearch_file.exists()
            assert conn.execute("SELECT COUNT(*) FROM memory_events WHERE note_id='lessons/replay'").fetchone()[0] == 0
            jconn = _get_journal_conn(journal_path)
            assert jconn.execute("SELECT COUNT(*) FROM write_journal").fetchone()[0] == 0
            jconn.close()
        finally:
            conn.close()

    def test_nit_sweep_wave1_regressions(self, tmp_path: Path) -> None:
        from infra import gdpr
        from infra.write_journal import _get_journal_conn, init_journal_db
        from save.cleanup import purge_subject_derived_rows

        # #6: long request_id with slashes still removes .md file cleanly.
        db6 = tmp_path / "nit6.db"
        md6 = tmp_path / "lessons" / "slash.md"
        md6.parent.mkdir(parents=True)
        md6.write_text("slash canary", encoding="utf-8")
        c6 = _bootstrap_db(db6)
        try:
            _grant_gdpr_role(c6, "actor", "tenant-a")
            c6.execute(
                "INSERT INTO memories (id, content, source_file, tenant_id, data_subject_sub) "
                "VALUES ('lessons/slash', 'slash body', 'lessons/slash.md', 'tenant-a', 'alice')"
            )
            c6.commit()
            long_req = "req/with/slashes-" + "x" * 230
            cert = gdpr.gdpr_erase(
                c6,
                principal_id="actor",
                data_subject_sub="alice",
                tenant_id="tenant-a",
                request_id=long_req,
                db_path=db6,
            )
            assert cert["status"] == "completed"
            assert cert["md_files_deleted"] >= 1
            assert not md6.exists()
        finally:
            c6.close()

        # #7: triggerless memories_fts with forced needs_rebuild defers rebuild until post-delete.
        db7 = tmp_path / "nit7.db"
        c7 = _bootstrap_db(db7)
        try:
            _grant_gdpr_role(c7, "actor", "tenant-a")
            c7.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts "
                "USING fts5(content, content='memories', content_rowid='rowid')"
            )
            c7.execute(
                "INSERT INTO memories (id, content, source_file, tenant_id, data_subject_sub) "
                "VALUES ('lessons/fts-del', 'UNIQERASETOKEN777', 'lessons/fts-del.md', 'tenant-a', 'bob')"
            )
            c7.execute(
                "INSERT INTO memories (id, content, source_file, tenant_id, data_subject_sub) "
                "VALUES ('lessons/fts-keep', 'KEEPTOKEN777', 'lessons/fts-keep.md', 'tenant-a', 'carol')"
            )
            for tr_name, in c7.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='memories' "
                "AND sql LIKE '%DELETE%' AND sql LIKE '%memories_fts%'"
            ).fetchall():
                c7.execute(f"DROP TRIGGER IF EXISTS {tr_name}")
            c7.execute("INSERT INTO memories_fts(memories_fts) VALUES('rebuild')")
            c7.commit()
            assert (
                c7.execute(
                    "SELECT COUNT(*) FROM memories_fts WHERE memories_fts MATCH 'UNIQERASETOKEN777'"
                ).fetchone()[0]
                == 1
            )
            with patch(
                "save.cleanup._delete_external_fts_pre_delete",
                return_value=(0, True),
            ):
                gdpr.gdpr_erase(
                    c7,
                    principal_id="actor",
                    data_subject_sub="bob",
                    tenant_id="tenant-a",
                    db_path=db7,
                )
            assert (
                c7.execute(
                    "SELECT COUNT(*) FROM memories_fts WHERE memories_fts MATCH 'UNIQERASETOKEN777'"
                ).fetchone()[0]
                == 0
            )
            assert (
                c7.execute(
                    "SELECT COUNT(*) FROM memories_fts WHERE memories_fts MATCH 'KEEPTOKEN777'"
                ).fetchone()[0]
                == 1
            )
        finally:
            c7.close()

        # #8: dead_letter_messages without tenant_id must not delete tenant-b's matching sub.
        c8 = sqlite3.connect(":memory:")
        try:
            c8.execute(
                "CREATE TABLE dead_letter_messages (id INTEGER PRIMARY KEY, from_agent TEXT, to_agent TEXT, payload TEXT)"
            )
            c8.execute(
                "INSERT INTO dead_letter_messages (from_agent, to_agent, payload) VALUES (?, ?, ?)",
                ("alice", "bot", json.dumps({"tenant_id": "tenant-a", "data_subject_sub": "alice", "note": "a"})),
            )
            c8.execute(
                "INSERT INTO dead_letter_messages (from_agent, to_agent, payload) VALUES (?, ?, ?)",
                ("alice", "bot", json.dumps({"tenant_id": "tenant-b", "data_subject_sub": "alice", "note": "b"})),
            )
            c8.commit()
            purge_subject_derived_rows(c8, [], "tenant-a", data_subject_sub="alice")
            rows = c8.execute("SELECT payload FROM dead_letter_messages").fetchall()
            assert len(rows) == 1
            assert json.loads(rows[0][0])["tenant_id"] == "tenant-b"
        finally:
            c8.close()

        # #9: replay_erasure_tombstones and sync _handle_gdpr_tombstones purge journal-only note_id.
        db9 = tmp_path / "nit9.db"
        j9 = tmp_path / "journal.db"
        init_journal_db(j9)
        jc = _get_journal_conn(j9)
        jc.execute(
            "INSERT INTO write_journal (note_id, agent_id, category, title_slug, content, tenant_id, data_subject_sub) "
            "VALUES ('lessons/j-only-replay', 'ag', 'lessons', 'j', 'c', 'tenant-a', 'alice')"
        )
        jc.execute(
            "INSERT INTO write_journal (note_id, agent_id, category, title_slug, content, tenant_id, data_subject_sub) "
            "VALUES ('lessons/j-only-sync', 'ag', 'lessons', 'j2', 'c', 'tenant-a', 'alice')"
        )
        jc.commit()
        jc.close()

        c9 = _bootstrap_db(db9)
        try:
            gdpr.replay_erasure_tombstones(
                c9,
                [{"tenant_id": "tenant-a", "note_id": "lessons/j-only-replay", "data_subject_hash": "h"}],
                tenant_id="tenant-a",
                db_path=db9,
                journal_path=j9,
            )
            jc = _get_journal_conn(j9)
            remaining = [r[0] for r in jc.execute("SELECT note_id FROM write_journal").fetchall()]
            jc.close()
            assert remaining == ["lessons/j-only-sync"]
        finally:
            c9.close()

        from infra.sync_server import _SyncHandler

        handler = object.__new__(_SyncHandler)
        handler.db_path = db9
        handler.server_tenant_id = "tenant-a"
        handler._authorize_push_request = lambda: {
            "agent_id": "peer-a",
            "tombstones": [
                {
                    "id": "t-sync-1",
                    "tenant_id": "tenant-a",
                    "note_id": "lessons/j-only-sync",
                    "data_subject_hash": "h",
                    "request_id": "r1",
                    "erased_at": "2026-01-01T00:00:00Z",
                }
            ],
        }
        captured: list[dict] = []
        handler._json_response = lambda body, status=200: captured.append(body)
        handler._error = lambda msg, status=500: captured.append({"error": msg, "status": status})
        handler._handle_gdpr_tombstones()
        assert captured and "error" not in captured[0], captured
        jc = _get_journal_conn(j9)
        assert jc.execute("SELECT COUNT(*) FROM write_journal").fetchone()[0] == 0
        jc.close()

        # #9 mixed batch: in-DB memory + journal-only note_id without matching sub both purge from journal.
        c9 = _bootstrap_db(db9)
        try:
            c9.execute(
                "INSERT INTO memories (id, content, source_file, tenant_id, data_subject_sub) "
                "VALUES ('lessons/mixed-in-db', 'mixed body', 'lessons/mixed-in-db.md', 'tenant-a', 'bob')"
            )
            c9.commit()
            jc = _get_journal_conn(j9)
            jc.execute(
                "INSERT INTO write_journal (note_id, agent_id, category, title_slug, content, tenant_id, data_subject_sub) "
                "VALUES ('lessons/mixed-in-db', 'ag', 'lessons', 'm1', 'c', 'tenant-a', 'bob')"
            )
            jc.execute(
                "INSERT INTO write_journal (note_id, agent_id, category, title_slug, content, tenant_id, data_subject_sub) "
                "VALUES ('lessons/mixed-j-only', 'ag', 'lessons', 'm2', 'c', 'tenant-a', NULL)"
            )
            jc.commit()
            jc.close()
            gdpr.replay_erasure_tombstones(
                c9,
                [
                    {"tenant_id": "tenant-a", "note_id": "lessons/mixed-in-db", "data_subject_hash": "h"},
                    {"tenant_id": "tenant-a", "note_id": "lessons/mixed-j-only", "data_subject_hash": "h"},
                ],
                tenant_id="tenant-a",
                db_path=db9,
                journal_path=j9,
            )
            assert (
                c9.execute("SELECT COUNT(*) FROM memories WHERE id = 'lessons/mixed-in-db'").fetchone()[0]
                == 0
            )
            jc = _get_journal_conn(j9)
            assert jc.execute("SELECT COUNT(*) FROM write_journal").fetchone()[0] == 0
            jc.close()
        finally:
            c9.close()
