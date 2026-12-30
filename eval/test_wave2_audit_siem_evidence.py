"""Wave 2 Lane A Red-Team & Contract Verification Suite.

Covers Red-Team Spec Vectors #1-#6 and #10 with non-vacuous pre-conditions:
  - Vector #1: Audit DB hash-chain tamper & FileAuditSink line-swap detection
  - Vector #2: Cross-tenant isolation, non-null tenant_id, genesis hijack
  - Vector #3: Concurrent multi-tenant writers & GDPR anonymization invariance
  - Vector #4: Immutability triggers vs authorized purge & metrics.py --reset refusal
  - Vector #5: HttpAuditSink SSRF/redirect/CRLF/HTTPS/URL-masking/429/400/isolation
  - Vector #6: Queue overflow redaction, drop counters, DLQ replay & Prom escaping
  - Vector #10: Ed25519 checkpoint/evidence-pack forgery & Migration 094 round-trip
"""

from __future__ import annotations

import json
import logging
import os
import queue
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

PROJ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJ))

from eval._fixtures import bootstrap_temp_db_clean
import infra.audit as audit
import infra.audit_sink as audit_sink
from infra.audit_sink_file import FileAuditSink, verify_audit_sink_file
from infra.audit_sink_http import HttpAuditSink
from infra.audit_sink_prom import PrometheusAuditSink
from infra.crypto import generate_ed25519_keypair
from infra.evidence_pack import build_evidence_pack, verify_evidence_pack
from infra.gdpr import _anonymize_audit_log
from infra.migration_runner import SCHEMA_VERSION, migrate_down, run_migrations
from infra.ssrf import SSRFBlocked


def _open_rw(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _mock_resp(status: int) -> MagicMock:
    m = MagicMock(status=status)
    m.__enter__.return_value = m
    m.__exit__.return_value = None
    return m


@pytest.fixture
def temp_env(tmp_path: Path, monkeypatch):
    mem_dir = tmp_path / "memory"
    mem_dir.mkdir(parents=True)
    db_path = mem_dir / "memory.db"
    dlq_path = mem_dir / "audit_sink_dead_letter.jsonl"
    bootstrap_temp_db_clean(db_path)
    monkeypatch.setenv("MEMORY_DATA_DIR", str(mem_dir))
    monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
    monkeypatch.setenv("MEMORY_AUDIT_DEAD_LETTER_PATH", str(dlq_path))
    monkeypatch.delenv("MEMORY_MASTER_KEY", raising=False)
    monkeypatch.delenv("MEMORY_GDPR_SIGNING_KEY", raising=False)
    audit.reset_audit_state_for_tests()
    audit_sink.reload_sinks()
    yield {"dir": mem_dir, "db": db_path, "dlq": dlq_path}
    audit.flush_audit(timeout=2.0)
    audit_sink.reload_sinks()


class TestVector1ChainTamperAndReorder:
    def test_db_middle_row_tamper_detected(self, temp_env):
        db = temp_env["db"]
        for i in range(4):
            audit.enqueue_audit(
                db_path=str(db),
                tool=f"tool_{i}",
                args={"idx": i},
                tenant_id="tenant-a",
                latency_ms=1.0,
            )
        assert audit.flush_audit(timeout=3.0)
        with _open_rw(db) as conn:
            pre = audit.verify_audit_chain(conn, tenant_id="tenant-a")
            assert pre["valid"] is True
            assert pre["checked"] == 4

            # Simulate attacker dropping update trigger to mutate middle row
            conn.execute("DROP TRIGGER trg_memory_audit_log_no_update")
            conn.execute(
                "UPDATE memory_audit_log SET tool = 'tampered_tool' WHERE tenant_id = 'tenant-a' AND seq_no = 2"
            )
            conn.commit()
            post = audit.verify_audit_chain(conn, tenant_id="tenant-a")
            assert post["valid"] is False
            assert post["first_broken_seq_no"] == 2

    def test_file_sink_line_swap_detected(self, tmp_path: Path):
        sink_path = tmp_path / "audit_sink.jsonl"
        sink = FileAuditSink(path=str(sink_path))
        for i in range(3):
            sink.emit({"ts": 100.0 + i, "tool": f"t{i}", "args": {"i": i}})
        assert verify_audit_sink_file(sink_path)["valid"] is True
        assert verify_audit_sink_file(sink_path)["checked"] == 3

        lines = sink_path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 3
        sink_path.write_text("\n".join([lines[1], lines[0], lines[2]]) + "\n", encoding="utf-8")
        bad = verify_audit_sink_file(sink_path)
        assert bad["valid"] is False
        assert bad["first_broken_seq_no"] == 1


class TestVector2TenantIsolationAndGenesis:
    def test_interleaved_tenants_isolated_and_non_null(self, temp_env):
        db = temp_env["db"]
        audit.enqueue_audit(db_path=str(db), tool="t", args={}, tenant_id="tenant-a", principal_id="u1")
        audit.enqueue_audit(db_path=str(db), tool="t", args={}, tenant_id="tenant-b", principal_id="u2")
        audit.enqueue_audit(db_path=str(db), tool="t", args={}, principal_id="explicit-no-tenant")
        audit.enqueue_audit(db_path=str(db), tool="t", args={}, tenant_id="tenant-a", principal_id="u1")
        assert audit.flush_audit(timeout=3.0)

        with _open_rw(db) as conn:
            null_rows = conn.execute(
                "SELECT COUNT(*) FROM memory_audit_log WHERE tenant_id IS NULL OR trim(tenant_id) = ''"
            ).fetchone()[0]
            assert null_rows == 0
            res = audit.verify_audit_chain(conn)
            assert res["valid"] is True
            assert res["tenants"]["tenant-a"]["head_seq_no"] == 2
            assert res["tenants"]["tenant-b"]["head_seq_no"] == 1

            # Forged genesis with non-empty prev_hash fails verification
            conn.execute(
                "INSERT INTO memory_audit_log "
                "(ts, tool, args, results_count, top1_id, latency_ms, error, request_id, principal_id, tenant_id, "
                "seq_no, prev_hash, entry_hash, key_id, args_sha256) "
                "VALUES (1.0, 'evil', '{}', 0, NULL, 0.0, NULL, NULL, 'x', 'tenant-c', "
                "1, 'deadbeef', 'cafebabe', 'sha256-v1', '00')"
            )
            conn.commit()
            hijack = audit.verify_audit_chain(conn, tenant_id="tenant-c")
            assert hijack["valid"] is False
            assert hijack["first_broken_seq_no"] == 1


class TestVector3ConcurrencyAndGdprInvariance:
    def test_concurrent_writers_and_gdpr_anonymization_preserves_chain(self, temp_env):
        db = temp_env["db"]
        errors: list[Exception] = []

        def writer(tenant: str, count: int) -> None:
            try:
                for i in range(count):
                    audit.enqueue_audit(
                        db_path=str(db),
                        tool="memory_search",
                        args={"q": f"secret-{tenant}-{i}"},
                        top1_id="note-123" if tenant == "tenant-a" and i == 0 else None,
                        error="RuntimeError('pii-detail')" if tenant == "tenant-a" and i == 1 else None,
                        principal_id="alice" if tenant == "tenant-a" else "bob",
                        tenant_id=tenant,
                    )
            except Exception as exc:
                errors.append(exc)

        threads = [
            threading.Thread(target=writer, args=("tenant-a", 25)),
            threading.Thread(target=writer, args=("tenant-b", 25)),
            threading.Thread(target=writer, args=("tenant-a", 25)),
            threading.Thread(target=writer, args=("tenant-b", 25)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errors
        assert audit.flush_audit(timeout=5.0)

        with _open_rw(db) as conn:
            pre = audit.verify_audit_chain(conn)
            assert pre["valid"] is True
            assert pre["tenants"]["tenant-a"]["head_seq_no"] == 50
            assert pre["tenants"]["tenant-b"]["head_seq_no"] == 50

            # Run GDPR anonymization on Tenant A (subject 'alice')
            affected = _anonymize_audit_log(
                conn,
                tenant_id="tenant-a",
                data_subject_sub="alice",
                data_subject_hash="hashalice",
                memory_ids=["note-123"],
            )
            conn.commit()
            assert affected > 0

            # Positive pre-condition: verify anonymization actually changed rows
            erased_cnt = conn.execute(
                "SELECT COUNT(*) FROM memory_audit_log WHERE tenant_id='tenant-a' AND principal_id='erased-subject-hashalice'"
            ).fetchone()[0]
            assert erased_cnt == 50
            redacted_err = conn.execute(
                "SELECT COUNT(*) FROM memory_audit_log WHERE tenant_id='tenant-a' AND error='[REDACTED]'"
            ).fetchone()[0]
            assert redacted_err == 2
            remaining_top1 = conn.execute(
                "SELECT COUNT(*) FROM memory_audit_log WHERE tenant_id='tenant-a' AND top1_id='note-123'"
            ).fetchone()[0]
            assert remaining_top1 == 0

            # Invariance: chain MUST remain valid after GDPR anonymization
            post = audit.verify_audit_chain(conn)
            assert post["valid"] is True
            assert post["checked"] == 100


class TestVector4ImmutabilityTriggersAndMetricsReset:
    def test_triggers_abort_delete_and_immutable_update_but_allow_control_gate(self, temp_env):
        db = temp_env["db"]
        audit.enqueue_audit(db_path=str(db), tool="t", args={"k": "v"}, tenant_id="default")
        assert audit.flush_audit(timeout=3.0)

        with _open_rw(db) as conn:
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                conn.execute("DELETE FROM memory_audit_log")
            with pytest.raises(sqlite3.IntegrityError, match="immutable columns"):
                conn.execute("UPDATE memory_audit_log SET entry_hash = 'x'")
            with pytest.raises(sqlite3.IntegrityError, match="immutable columns"):
                conn.execute("UPDATE memory_audit_log SET results_count = 999")
            assert conn.execute("SELECT COUNT(*) FROM memory_audit_log").fetchone()[0] == 1

            # Authorized purge transaction resets allow_delete=0 in finally even on error
            try:
                conn.execute("UPDATE audit_retention_control SET allow_delete = 1 WHERE id = 1")
                conn.execute("DELETE FROM memory_audit_log")
                raise RuntimeError("injected failure")
            except RuntimeError:
                conn.rollback()
            finally:
                conn.execute("UPDATE audit_retention_control SET allow_delete = 0 WHERE id = 1")
                conn.commit()
            assert conn.execute("SELECT allow_delete FROM audit_retention_control WHERE id = 1").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM memory_audit_log").fetchone()[0] == 1

    def test_metrics_reset_refuses_delete(self, temp_env):
        db = temp_env["db"]
        audit.enqueue_audit(db_path=str(db), tool="t", args={}, tenant_id="default")
        assert audit.flush_audit(timeout=3.0)
        env = dict(os.environ)
        env["MEMORY_DATA_DIR"] = str(temp_env["dir"])
        proc = subprocess.run(
            [sys.executable, str(PROJ / "infra" / "metrics.py"), "--reset"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode != 0
        assert "Refusing to delete memory_audit_log" in proc.stderr
        with _open_rw(db) as conn:
            assert conn.execute("SELECT COUNT(*) FROM memory_audit_log").fetchone()[0] == 1


class TestVector5SiemHttpHardening:
    def test_rejects_crlf_and_non_https_with_auth(self):
        with pytest.raises(ValueError, match="CRLF"):
            HttpAuditSink({"url": "https://siem.example/hec", "headers": {"Authorization": "Splunk abc\r\nX-Evil: 1"}})
        with pytest.raises(ValueError, match="HTTPS"):
            HttpAuditSink({"url": "http://siem.example/hec", "auth": "Splunk abc"})
        # Explicit loopback opt-in allowed
        ok_sink = HttpAuditSink(
            {"url": "http://127.0.0.1:8088/hec", "auth": "Splunk abc", "allow_insecure_http_loopback": True}
        )
        assert ok_sink.url.startswith("http://127.0.0.1")

    def test_ssrf_redirect_400_429_and_masked_query_log(self, temp_env, caplog):
        secret = "sk-" + "proj-SECRET123456789012345"
        sink_q = HttpAuditSink(
            {
                "url": f"http://siem.example/?api_key={secret}",
                "max_retries": 0,
                "backoff_base_s": 0.001,
            }
        )
        event = {"ts": 1.0, "tool": "t", "args": {"api_key": secret}, "error": f"boom {secret}"}
        with caplog.at_level(logging.WARNING, logger="infra.audit_sink_http"):
            with patch("infra.ssrf.ssrf_safe_urlopen", side_effect=SSRFBlocked("blocked")):
                sink_q.emit(event)
            with patch("infra.ssrf.ssrf_safe_urlopen", return_value=_mock_resp(302)):
                sink_q.emit(event)
            with patch("infra.ssrf.ssrf_safe_urlopen", return_value=_mock_resp(400)):
                sink_q.emit(event)
            with patch(
                "infra.ssrf.ssrf_safe_urlopen",
                side_effect=[_mock_resp(429), _mock_resp(200)],
            ) as mp429:
                sink_429 = HttpAuditSink({"url": "https://siem.example/hec", "max_retries": 2, "backoff_base_s": 0.001})
                sink_429.emit(event)
                assert mp429.call_count == 2

        assert secret not in caplog.text
        dlq_text = temp_env["dlq"].read_text(encoding="utf-8")
        assert secret not in dlq_text
        assert audit_sink.REDACTED_MASK in dlq_text
        lines = [json.loads(ln) for ln in dlq_text.splitlines() if ln.strip()]
        assert len(lines) == 3  # SSRF + 302 + 400

    def test_hanging_http_sink_does_not_block_file_sink(self, temp_env):
        sink_path = temp_env["dir"] / "fast_file.jsonl"
        file_sink = FileAuditSink(path=str(sink_path))

        class HangingHttpSink:
            IS_SLOW_SINK = True

            def emit(self, event: dict) -> None:
                time.sleep(1.5)

            def flush(self) -> None:
                return

        with patch.object(audit_sink, "_SINKS", [HangingHttpSink(), file_sink]):
            t0 = time.monotonic()
            audit_sink.dispatch_to_sinks({"ts": 1.0, "tool": "fast_check", "args": {"ok": True}})
            deadline = t0 + 0.5
            while not sink_path.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            elapsed = time.monotonic() - t0
        assert sink_path.exists()
        assert elapsed < 0.5


class TestVector6OverflowRedactionReplayAndProm:
    def test_queue_full_redacts_secrets_increments_drops_and_replays(self, temp_env):
        secrets = [
            "sk-" + "proj-AAAABBBBCCCCDDDDEEEE1234",
            "sk-" + "ant-AAAABBBBCCCCDDDDEEEE5678",
            "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
            "AKIA" + "IOSFODNN7EXAMPLE",
        ]
        event = {
            "ts": 10.0,
            "tool": "memory_save",
            "args": json.dumps(
                {
                    "private_jwk": {"d": "supersecret"},
                    "cookie": "sid=abc",
                    "nested": secrets[0],
                    "note": secrets[3],
                }
            ),
            "error": f"failed with {secrets[1]} and {secrets[2]}",
        }
        before = audit_sink.get_sink_drop_metrics()["dispatch_queue_full"]
        with patch("infra.audit_sink._SINK_QUEUE.put_nowait", side_effect=queue.Full):
            audit_sink.dispatch_to_sinks(event)
        after = audit_sink.get_sink_drop_metrics()["dispatch_queue_full"]
        assert after == before + 1

        dlq_text = temp_env["dlq"].read_text(encoding="utf-8")
        for s in secrets:
            assert s not in dlq_text
        assert "supersecret" not in dlq_text
        assert "sid=abc" not in dlq_text
        assert audit_sink.REDACTED_MASK in dlq_text

        bad_max: Any = True
        with pytest.raises(ValueError, match="integer"):
            audit_sink.replay_audit_dead_letter(max_events=bad_max)

        with patch.object(audit_sink, "dispatch_to_sinks") as mock_disp:
            rep = audit_sink.replay_audit_dead_letter(max_events=10)
        assert rep["replayed"] == 1
        assert rep["remaining"] == 0
        mock_disp.assert_called_once()

    def test_prom_escapes_labels_and_bounds_cardinality(self):
        prom = PrometheusAuditSink(max_tool_labels=2)
        prom.emit({"tool": 'weird"tool\\name\nline'})
        prom.emit({"tool": "tool_2"})
        prom.emit({"tool": "tool_3"})
        prom.emit({"tool": "tool_4"})
        rendered = prom.render()
        assert 'tool="weird\\"tool\\\\name\\nline"' in rendered
        assert 'tool="__other__"' in rendered
        assert "tool_3" not in rendered


class TestVector10CryptoForgeryAndMigrationRoundTrip:
    def test_checkpoint_and_evidence_pack_verify_and_reject_tamper(self, temp_env):
        db = temp_env["db"]
        key_path = temp_env["dir"] / ".gdpr_signing_key"
        audit.enqueue_audit(db_path=str(db), tool="memory_save", args={"a": 1}, tenant_id="tenant-a")
        audit.enqueue_audit(db_path=str(db), tool="memory_search", args={"q": "hi"}, tenant_id="tenant-a")
        assert audit.flush_audit(timeout=3.0)

        with _open_rw(db) as conn:
            chk = audit.create_audit_checkpoint(conn, tenant_id="tenant-a", key_path=key_path)
            assert audit.verify_audit_checkpoint(conn, chk["id"], key_path=key_path)["valid"] is True

            # Untrusted public key fails closed
            _other_priv, other_pub = generate_ed25519_keypair()
            assert audit.verify_audit_checkpoint(conn, chk["id"], public_pem=other_pub)["valid"] is False

            # Tamper checkpoint root_hash
            conn.execute("UPDATE audit_chain_checkpoints SET root_hash = 'tampered' WHERE id = ?", (chk["id"],))
            conn.commit()
            assert audit.verify_audit_checkpoint(conn, chk["id"], key_path=key_path)["valid"] is False

            # Evidence pack build + verify + tamper + untrusted key
            pack = build_evidence_pack(conn, tenant_id="tenant-a", key_path=key_path)
            assert verify_evidence_pack(pack, key_path=key_path)["valid"] is True
            assert verify_evidence_pack(pack, public_pem=other_pub)["valid"] is False

            tampered_pack = json.loads(json.dumps(pack))
            tampered_pack["payload"]["tenant_id"] = "tenant-evil"
            assert verify_evidence_pack(tampered_pack, key_path=key_path)["valid"] is False

    def test_migration_094_round_trip_preserves_all_rows(self, tmp_path: Path):
        db = tmp_path / "m94.db"
        with _open_rw(db) as conn:
            run_migrations(conn)
            assert SCHEMA_VERSION == 94
            conn.execute(
                "INSERT INTO memory_audit_log "
                "(ts, tool, args, results_count, top1_id, latency_ms, error, request_id, principal_id, tenant_id, "
                "seq_no, prev_hash, entry_hash, key_id, args_sha256) "
                "VALUES (100.0, 't1', '{}', 1, NULL, 1.0, NULL, NULL, 'p1', 'tenant-a', 1, '', 'h1', 'k1', 'a1')"
            )
            conn.execute(
                "INSERT INTO memory_audit_log "
                "(ts, tool, args, results_count, top1_id, latency_ms, error, request_id, principal_id, tenant_id, "
                "seq_no, prev_hash, entry_hash, key_id, args_sha256) "
                "VALUES (101.0, 't2', '{}', 2, NULL, 2.0, NULL, NULL, 'p2', 'tenant-b', 1, '', 'h2', 'k1', 'a2')"
            )
            conn.commit()
            assert conn.execute("SELECT COUNT(*) FROM memory_audit_log").fetchone()[0] == 2

            migrate_down(conn, target_version=93)
            cols_93 = {r[1] for r in conn.execute("PRAGMA table_info(memory_audit_log)").fetchall()}
            assert "entry_hash" not in cols_93
            assert conn.execute("SELECT COUNT(*) FROM memory_audit_log").fetchone()[0] == 2

            run_migrations(conn)
            cols_94 = {r[1] for r in conn.execute("PRAGMA table_info(memory_audit_log)").fetchall()}
            assert "entry_hash" in cols_94
            assert conn.execute("SELECT COUNT(*) FROM memory_audit_log").fetchone()[0] == 2

    def test_temporal_fact_audit_and_compliance_check_fail_closed(self, temp_env, tmp_path: Path):
        from fact.fact_temporal import audit_fact_temporal_event
        import mcp_surface.mcp_audit as mcp_audit

        db = temp_env["db"]
        with _open_rw(db) as conn:
            audit_fact_temporal_event(
                conn,
                event="superseded",
                fact_id=1,
                reason="newer fact",
                subject="alice",
                predicate="likes",
                obj="tea",
            )
        assert audit.flush_audit(timeout=3.0)
        with _open_rw(db) as conn:
            row = conn.execute(
                "SELECT tool, entry_hash FROM memory_audit_log WHERE tool='kg_fact_temporal'"
            ).fetchone()
            assert row is not None
            assert row[1] is not None

        # Missing DB/files must fail closed (never return 1.0)
        empty_dir = tmp_path / "empty_mem"
        empty_dir.mkdir()
        with patch.object(mcp_audit, "GLOBAL_MEM_DIR", empty_dir):
            out = json.loads(mcp_audit.memory_compliance_check())
        assert out["ok"] is False
        assert out["compliance_score"] < 1.0


class TestWave2RemediationLaneA:
    def test_p0_1_retention_watermark_continuity_and_no_watermark_fail_closed(self, temp_env):
        db = temp_env["db"]
        key_path = temp_env["dir"] / ".gdpr_signing_key"
        for i in range(4):
            audit.enqueue_audit(db_path=str(db), tool=f"ev_{i}", args={"i": i}, tenant_id="tenant-a")
        assert audit.flush_audit(timeout=3.0)

        with _open_rw(db) as conn:
            chk = audit.create_audit_checkpoint(conn, tenant_id="tenant-a", key_path=key_path)
            h2 = conn.execute(
                "SELECT entry_hash FROM memory_audit_log WHERE tenant_id='tenant-a' AND seq_no=2"
            ).fetchone()[0]
            h4 = conn.execute(
                "SELECT entry_hash FROM memory_audit_log WHERE tenant_id='tenant-a' AND seq_no=4"
            ).fetchone()[0]

            # Authorized purge of seq 1..2 with watermark
            conn.execute("UPDATE audit_retention_control SET allow_delete = 1 WHERE id = 1")
            conn.execute("DELETE FROM memory_audit_log WHERE tenant_id='tenant-a' AND seq_no <= 2")
            conn.execute(
                "INSERT INTO audit_chain_watermarks (tenant_id, pruned_up_to_seq_no, pruned_tail_hash, updated_at) "
                "VALUES ('tenant-a', 2, ?, '2026-01-01T00:00:00Z')",
                (h2,),
            )
            conn.execute("UPDATE audit_retention_control SET allow_delete = 0 WHERE id = 1")
            conn.commit()

            ver = audit.verify_audit_chain(conn, tenant_id="tenant-a")
            assert ver["valid"] is True
            assert ver["checked"] == 2
            assert ver["tenants"]["tenant-a"]["watermark"]["pruned_up_to_seq_no"] == 2

            # Checkpoint at seq 4 still matches hot row; now purge ALL hot rows and update watermark to seq 4
            conn.execute("UPDATE audit_retention_control SET allow_delete = 1 WHERE id = 1")
            conn.execute("DELETE FROM memory_audit_log WHERE tenant_id='tenant-a'")
            conn.execute(
                "UPDATE audit_chain_watermarks SET pruned_up_to_seq_no = 4, pruned_tail_hash = ? "
                "WHERE tenant_id = 'tenant-a'",
                (h4,),
            )
            conn.execute("UPDATE audit_retention_control SET allow_delete = 0 WHERE id = 1")
            conn.commit()

            ver_empty = audit.verify_audit_chain(conn, tenant_id="tenant-a")
            assert ver_empty["valid"] is True
            assert ver_empty["checked"] == 0
            assert ver_empty["tenants"]["tenant-a"]["head_seq_no"] == 4
            assert ver_empty["tenants"]["tenant-a"]["head_hash"] == h4

            chk_ver = audit.verify_audit_checkpoint(conn, chk["id"], key_path=key_path)
            assert chk_ver["valid"] is True
            assert chk_ver["archived_under_watermark"] is True

        # Next write MUST continue at seq_no=5 with prev_hash=h4
        audit.enqueue_audit(db_path=str(db), tool="ev_5", args={"i": 5}, tenant_id="tenant-a")
        assert audit.flush_audit(timeout=3.0)
        with _open_rw(db) as conn:
            row5 = conn.execute(
                "SELECT seq_no, prev_hash FROM memory_audit_log WHERE tenant_id='tenant-a'"
            ).fetchone()
            assert row5 == (5, h4)
            assert audit.verify_audit_chain(conn, tenant_id="tenant-a")["valid"] is True

            # Without a watermark, missing seq 1 MUST fail closed
            conn.execute("DELETE FROM audit_chain_watermarks WHERE tenant_id='tenant-a'")
            conn.commit()
            assert audit.verify_audit_chain(conn, tenant_id="tenant-a")["valid"] is False

    def test_p0_3_auth_mode_env_var_in_compliance_and_evidence_pack(self, temp_env, monkeypatch):
        import mcp_surface.mcp_audit as mcp_audit

        db = temp_env["db"]
        key_path = temp_env["dir"] / ".gdpr_signing_key"
        audit.enqueue_audit(db_path=str(db), tool="t", args={}, tenant_id="default")
        assert audit.flush_audit(timeout=3.0)

        for bad_mode in ("open", "totally_invalid"):
            expected = "open" if bad_mode == "open" else "unknown"
            monkeypatch.setenv("MEMORY_AUTH_MODE", bad_mode)
            monkeypatch.delenv("MEMORY_NETWORK_AUTH_MODE", raising=False)
            out = json.loads(mcp_audit._run_compliance_check(db_path=db, tenant_id="default"))
            auth_chk = next(c for c in out["checks"] if c["name"] == "auth_posture")
            assert auth_chk["status"] == "fail"
            assert f"mode={expected}" in auth_chk["detail"]
            assert out["ok"] is False

            with _open_rw(db) as conn:
                pack = build_evidence_pack(conn, tenant_id="default", key_path=key_path)
            assert pack["payload"]["security_posture"]["auth_mode"] == expected

    def test_p0_5_file_sink_multi_writer_large_line_fail_closed_and_bool_seq(self, tmp_path: Path):
        sink_path = tmp_path / "audit_sink.jsonl"
        s1 = FileAuditSink(path=str(sink_path))
        s2 = FileAuditSink(path=str(sink_path))
        s1.emit({"ts": 1.0, "tool": "a"})
        s2.emit({"ts": 2.0, "tool": "b"})
        s1.emit({"ts": 3.0, "tool": "c"})
        s2.emit({"ts": 4.0, "tool": "d"})
        ver = verify_audit_sink_file(sink_path)
        assert ver["valid"] is True
        assert ver["checked"] == 4
        assert audit_sink.get_jsonl_lock_path(sink_path) == Path(f"{sink_path}.lock")

        # >64 KiB trailing line followed by new writer instance
        big_path = tmp_path / "big_sink.jsonl"
        b1 = FileAuditSink(path=str(big_path))
        b1.emit({"ts": 1.0, "tool": "big", "args": {"blob": "x" * 75_000}})
        b2 = FileAuditSink(path=str(big_path))
        b2.emit({"ts": 2.0, "tool": "after_big"})
        assert verify_audit_sink_file(big_path)["valid"] is True
        assert verify_audit_sink_file(big_path)["checked"] == 2

        # Non-empty unparseable file fails closed (no seq_no=1 overwrite)
        corrupt_path = tmp_path / "corrupt_sink.jsonl"
        corrupt_path.write_text("{not valid json\n", encoding="utf-8")
        c_sink = FileAuditSink(path=str(corrupt_path))
        c_sink.emit({"ts": 1.0, "tool": "should_fail"})
        assert corrupt_path.read_text(encoding="utf-8") == "{not valid json\n"

        # Boolean seq_no rejected
        bool_path = tmp_path / "bool_sink.jsonl"
        bool_path.write_text(
            json.dumps({"file_seq_no": True, "file_prev_hash": "", "file_entry_hash": "abc"}) + "\n",
            encoding="utf-8",
        )
        assert verify_audit_sink_file(bool_path)["valid"] is False

    def test_p1_1_circuit_breaker_and_fact_temporal_memory_chained(self, temp_env):
        import background.circuit_breaker as cb
        from fact.fact_temporal import audit_fact_temporal_event

        db = temp_env["db"]
        audit.enqueue_audit(db_path=str(db), tool="seed", args={}, tenant_id="default")
        assert audit.flush_audit(timeout=3.0)
        cb._persist_circuit_state("open", details={"reason": "test"})
        cb._record_circuit_skip({"id": "skip-1"})
        assert audit.flush_audit(timeout=3.0)
        with _open_rw(db) as conn:
            ver = audit.verify_audit_chain(conn, tenant_id="default")
            assert ver["valid"] is True
            assert ver["checked"] == 3

        # In-memory DB with Migration 094 applied
        mem_conn = sqlite3.connect(":memory:")
        try:
            run_migrations(mem_conn)
            audit_fact_temporal_event(
                mem_conn, event="superseded", fact_id=7, reason="updated", subject="s", predicate="p", obj="o"
            )
            audit_fact_temporal_event(
                mem_conn, event="invalidated", fact_id=8, reason="expired", subject="s", predicate="p", obj="o"
            )
            ver_mem = audit.verify_audit_chain(mem_conn, tenant_id="default")
            assert ver_mem["valid"] is True
            assert ver_mem["checked"] == 2
        finally:
            mem_conn.close()

    def test_p1_3_agent_context_tenant_id_honored(self, temp_env):
        from agent_context import temporary_agent_context

        db = str(temp_env["db"])
        with temporary_agent_context("ami", principal_id="ami", tenant_id="default"):
            assert audit._resolve_audit_principal_and_tenant(db_path=db) == ("ami", "default")
        with temporary_agent_context("ami", principal_id="ami", tenant_id="tenant-ctx"):
            assert audit._resolve_audit_principal_and_tenant(db_path=db) == ("ami", "tenant-ctx")

    def test_p1_4_http_sink_loopback_drop_counter_and_sanitization(self, temp_env, caplog):
        secret = "sk-" + "proj-LOOPBACKSECRET123456"
        sink = HttpAuditSink(
            {
                "url": f"http://127.0.0.1:8088/hec?token={secret}",
                "auth": "Splunk secret123",
                "headers": {"authorization": "Splunk existing"},
                "allow_insecure_http_loopback": True,
                "max_retries": 0,
                "backoff_base_s": 0.001,
            }
        )
        assert sink.allow_insecure_http_loopback is True
        assert list(k.lower() for k in sink.headers).count("authorization") == 1

        with pytest.raises(ValueError, match="userinfo"):
            HttpAuditSink({"url": "https://user:pass@siem.example/hec"})
        with pytest.raises(ValueError, match="CRLF"):
            HttpAuditSink({"url": "https://siem.example/hec\r\nX-Inject: 1"})
        with pytest.raises(ValueError, match="integer"):
            HttpAuditSink({"url": "https://siem.example/hec", "max_retries": True})
        with pytest.raises(ValueError, match="number"):
            HttpAuditSink({"url": "https://siem.example/hec", "timeout_s": False})

        with patch("infra.ssrf.ssrf_safe_urlopen", return_value=_mock_resp(200)) as mock_open:
            sink.emit({"ts": 1.0, "tool": "ok"})
            assert mock_open.call_args.kwargs.get("allow_local") is True

        # Raw exception echoing URL + secret is masked in logs and DLQ
        with caplog.at_level(logging.WARNING, logger="infra.audit_sink_http"):
            with patch(
                "infra.ssrf.ssrf_safe_urlopen",
                side_effect=RuntimeError(f"failed connecting to {sink.url}"),
            ):
                sink.emit({"ts": 2.0, "tool": "fail"})
        assert secret not in caplog.text
        assert secret not in temp_env["dlq"].read_text(encoding="utf-8")

        # Worker counts silent _last_emit_failed drops
        class SoftFailSink:
            IS_SLOW_SINK = True
            _last_emit_failed = True

            def emit(self, event: dict) -> None:
                self._last_emit_failed = True

            def flush(self) -> None:
                return

        before = audit_sink.get_sink_drop_metrics()["sink_emit_error"]
        worker = audit_sink._IsolatedSinkWorker(SoftFailSink())
        worker.submit({"ts": 3.0, "tool": "soft_fail"})
        worker.flush(timeout=1.0)
        worker.shutdown(timeout=1.0)
        after = audit_sink.get_sink_drop_metrics()["sink_emit_error"]
        assert after == before + 1

    def test_p1_5_redaction_and_targeted_dlq_replay(self, temp_env):
        pem = "-----BEGIN PRIVATE KEY-----\nMIIBSECRETKEY\n-----END PRIVATE KEY-----"
        raw = {
            "ts": 1.0,
            "tool": "t",
            "entry_hash": "a" * 64,
            "api_key": "top-level-secret",
            "note": f"bearer lowercasetoken123456 email=alice@example.com ssn=123-45-6789 {pem}",
            "headers": "Cookie: sid=xyz789",
        }
        red = audit_sink.redact_event(raw)
        assert red["entry_hash"] == "a" * 64
        assert red["api_key"] == audit_sink.REDACTED_MASK
        assert "lowercasetoken123456" not in json.dumps(red)
        assert "alice@example.com" not in json.dumps(red)
        assert "123-45-6789" not in json.dumps(red)
        assert "MIIBSECRETKEY" not in json.dumps(red)
        assert "sid=xyz789" not in json.dumps(red)

        # Targeted replay writes ONLY to matching sink and preserves failed entries
        audit_sink.record_dead_letter(
            {"ts": 1.0, "tool": "t1", "tenant_id": "tenant-a"}, "err", "TargetSink"
        )

        class TargetSink:
            _last_emit_failed = True

            def __init__(self):
                self.seen: list[dict] = []

            def emit(self, ev: dict) -> None:
                self.seen.append(ev)

            def flush(self) -> None:
                return

        class OtherSink:
            def __init__(self):
                self.seen: list[dict] = []

            def emit(self, ev: dict) -> None:
                self.seen.append(ev)

            def flush(self) -> None:
                return

        tsink = TargetSink()
        osink = OtherSink()
        with patch.object(audit_sink, "_SINKS", [tsink, osink]):
            fail_rep = audit_sink.replay_audit_dead_letter(max_events=10)
            assert fail_rep["replayed"] == 0
            assert fail_rep["remaining"] == 1
            assert len(osink.seen) == 0

            tsink._last_emit_failed = False
            ok_rep = audit_sink.replay_audit_dead_letter(max_events=10)
            assert ok_rep["replayed"] == 1
            assert ok_rep["remaining"] == 0
            assert len(tsink.seen) == 2
            assert len(osink.seen) == 0

    def test_p2_evidence_pack_key_id_cache_and_prom_bool(self, temp_env, monkeypatch):
        from types import SimpleNamespace

        db = temp_env["db"]
        key_path = temp_env["dir"] / ".gdpr_signing_key"
        audit.enqueue_audit(db_path=str(db), tool="t", args={}, tenant_id="tenant-a")
        assert audit.flush_audit(timeout=3.0)

        fake_cfg = SimpleNamespace(retention=SimpleNamespace(audit_retention_days=730))
        with patch("infra.config.get_config", return_value=fake_cfg):
            with _open_rw(db) as conn:
                pack = build_evidence_pack(conn, tenant_id="tenant-a", key_path=key_path)
        assert pack["payload"]["retention_policy"]["audit_archive_days"] == 730

        tampered_ts = json.loads(json.dumps(pack))
        tampered_ts["generated_at"] = "2099-01-01T00:00:00+00:00"
        assert verify_evidence_pack(tampered_ts, key_path=key_path)["valid"] is False

        tampered_t = json.loads(json.dumps(pack))
        tampered_t["tenant_id"] = "tenant-evil"
        assert verify_evidence_pack(tampered_t, key_path=key_path)["valid"] is False

        # _cached_audit_key_id must not cache fallback sha256-v1 and honors MEMORY_GDPR_SIGNING_KEY
        audit._KEY_ID_CACHE.clear()
        empty_dir = temp_env["dir"] / "nokey"
        empty_dir.mkdir()
        assert audit._cached_audit_key_id(empty_dir / "memory.db") == "sha256-v1"
        assert str(empty_dir) not in audit._KEY_ID_CACHE

        priv_pem, _pub_pem = generate_ed25519_keypair()
        monkeypatch.setenv("MEMORY_GDPR_SIGNING_KEY", priv_pem.decode("utf-8"))
        kid = audit._cached_audit_key_id(empty_dir / "memory.db")
        assert kid != "sha256-v1"

        # PrometheusAuditSink rejects bool
        with pytest.raises(ValueError, match="integer"):
            PrometheusAuditSink(max_tool_labels=True)

    def test_p0_2_p0_4_p1_6_closed_mode_http_and_mcp_contracts(self, temp_env, monkeypatch):
        from agent_context import temporary_agent_context
        from infra.api_compliance import ComplianceMixin
        from infra.rbac import grant_role, seed_default_roles
        import mcp_surface.mcp_maintenance_ops as mops

        monkeypatch.setenv("MEMORY_AUTH_MODE", "closed")
        db = temp_env["db"]
        key_path = temp_env["dir"] / ".gdpr_signing_key"

        with _open_rw(db) as conn:
            seed_default_roles(conn, tenant_id="default")
            # Also ensure global ops:admin role exists for cross-tenant admin tests
            conn.execute(
                "INSERT OR IGNORE INTO roles (id, name, tenant_id, description) "
                "VALUES ('role:ops:admin:global', 'ops:admin', 'global', 'Global ops admin')"
            )
            global_role_id = conn.execute(
                "SELECT id FROM roles WHERE name = 'ops:admin' AND tenant_id = 'global'"
            ).fetchone()[0]
            conn.execute(
                "INSERT OR IGNORE INTO policies (role_id, resource, action) "
                "VALUES (?, 'ops', 'admin')",
                (global_role_id,),
            )
            for pid, tid in [
                ("reader_a", "tenant-a"),
                ("admin_a", "tenant-a"),
                ("admin_b", "tenant-b"),
                ("global_adm", "tenant-a"),
            ]:
                conn.execute(
                    "INSERT OR REPLACE INTO principals (id, kind, tenant_id, display_name) "
                    "VALUES (?, 'human', ?, ?)",
                    (pid, tid, pid),
                )
            grant_role(conn, "reader_a", "role:ops:read:default")
            grant_role(conn, "admin_a", "role:ops:admin:default")
            grant_role(conn, "admin_b", "role:ops:admin:default")
            grant_role(conn, "global_adm", global_role_id)
            conn.commit()

        # Seed audit rows for tenant-a and tenant-b, plus a checkpoint for tenant-b only
        audit.enqueue_audit(db_path=str(db), tool="ta", args={}, tenant_id="tenant-a")
        audit.enqueue_audit(db_path=str(db), tool="tb", args={}, tenant_id="tenant-b")
        assert audit.flush_audit(timeout=3.0)
        with _open_rw(db) as conn:
            chk_b = audit.create_audit_checkpoint(conn, tenant_id="tenant-b", key_path=key_path)
        # Remove key file temporarily to verify GET /evidence-pack doesn't silently create it
        key_bytes = key_path.read_bytes()
        key_path.unlink()

        class _Harness(ComplianceMixin):
            def __init__(self, principal_id: str, tenant_id: str, body: Any = None, raw_exc: Exception | None = None):
                self.server = type("Srv", (), {"db_path": db})()
                self._principal_id = principal_id
                self._tenant_id = tenant_id
                self._body = {} if body is None else body
                self._raw_exc = raw_exc
                self.status = 0
                self.payload: dict[str, Any] = {}

            def _authorize(self, principal_id, action, resource, db_path, *, tenant_id=None):
                from infra.authorizer import mcp_authorize

                return mcp_authorize(
                    principal_id=principal_id,
                    action=action,
                    resource=resource,
                    db_path=db_path,
                    tenant_id=tenant_id,
                )

            def _read_optional_json_body(self):
                if self._raw_exc is not None:
                    raise self._raw_exc
                return self._body

            def _write_json(self, data, status=200):
                self.status = status
                self.payload = data

            def _error(self, msg, status):
                self.status = status
                self.payload = {"error": msg}

        # 1. GET /posture scoped to tenant-a: does not leak tenant-b checkpoint
        h_posture = _Harness("reader_a", "tenant-a")
        h_posture._handle_compliance_posture({})
        assert h_posture.status == 200
        assert chk_b["id"] not in json.dumps(h_posture.payload)

        # Cross-tenant override rejected
        h_override = _Harness("reader_a", "tenant-a")
        h_override._handle_compliance_posture({"tenant_id": ["tenant-b"]})
        assert h_override.status == 403

        # 2. GET /evidence-pack does not create signing key silently
        h_get_ep = _Harness("reader_a", "tenant-a")
        h_get_ep._handle_evidence_pack_get({})
        assert h_get_ep.status == 409
        assert not key_path.exists()

        # Restore key for signed operations
        key_path.write_bytes(key_bytes)
        os.chmod(key_path, 0o600)

        # 3. POST /evidence-pack authorizes ops:read BEFORE parsing invalid JSON body
        h_unauth = _Harness("unknown_user", "tenant-a", raw_exc=ValueError("bad json"))
        h_unauth._handle_evidence_pack_post()
        assert h_unauth.status == 403

        # ops:read cannot pass create_checkpoint=True
        h_reader_chk = _Harness("reader_a", "tenant-a", body={"create_checkpoint": True})
        h_reader_chk._handle_evidence_pack_post()
        assert h_reader_chk.status == 403

        # 4. POST /audit-chain/checkpoint: reader 403, ops:admin 201
        h_r_chk = _Harness("reader_a", "tenant-a")
        h_r_chk._handle_audit_chain_checkpoint()
        assert h_r_chk.status == 403
        h_a_chk = _Harness("admin_a", "tenant-a")
        h_a_chk._handle_audit_chain_checkpoint()
        assert h_a_chk.status == 201
        assert h_a_chk.payload["tenant_id"] == "tenant-a"

        # 5. Error sanitization: raw ValueError message never leaked
        with patch("infra.audit.create_audit_checkpoint", side_effect=ValueError("INTERNAL_SECRET_DETAIL")):
            h_err = _Harness("admin_a", "tenant-a")
            h_err._handle_audit_chain_checkpoint()
            assert h_err.status == 400
            assert "INTERNAL_SECRET_DETAIL" not in json.dumps(h_err.payload)

        # 6. DLQ replay RBAC, tenant isolation, bool rejection, clamping
        audit_sink.record_dead_letter({"ts": 1.0, "tool": "ta", "tenant_id": "tenant-a"}, "e", "dispatch-queue")
        audit_sink.record_dead_letter({"ts": 2.0, "tool": "tb", "tenant_id": "tenant-b"}, "e", "dispatch-queue")

        h_dlq_spoof = _Harness("admin_a", "tenant-a", body={"tenant_id": "tenant-b"})
        h_dlq_spoof._handle_audit_dead_letter_replay()
        assert h_dlq_spoof.status == 403

        h_dlq_bool = _Harness("admin_a", "tenant-a", body={"max_events": True})
        h_dlq_bool._handle_audit_dead_letter_replay()
        assert h_dlq_bool.status == 400

        with patch.object(audit_sink, "dispatch_to_sinks"):
            h_dlq_a = _Harness("admin_a", "tenant-a", body={"max_events": 999_999})
            h_dlq_a._handle_audit_dead_letter_replay()
            assert h_dlq_a.status == 200
            assert h_dlq_a.payload["replayed"] == 1
            assert h_dlq_a.payload["remaining"] == 1

            # Global ops:admin replays remaining tenant-b entry
            h_dlq_g = _Harness("global_adm", "tenant-a", body={"max_events": 10})
            h_dlq_g._handle_audit_dead_letter_replay()
            assert h_dlq_g.status == 200
            assert h_dlq_g.payload["replayed"] == 1
            assert h_dlq_g.payload["remaining"] == 0

        # 7. MCP compliance ops closed-mode RBAC & sanitization
        with temporary_agent_context("reader_a", principal_id="reader_a", tenant_id="tenant-a"):
            assert json.loads(mops._op_audit_chain_verify())["valid"] is True
            assert "AUTHORIZATION_DENIED" in mops._op_audit_chain_checkpoint()
            assert "AUTHORIZATION_DENIED" in mops._op_audit_dead_letter_replay()
            assert "AUTHORIZATION_DENIED" in mops._op_compliance_evidence_pack(create_checkpoint=True)
            assert json.loads(mops._op_compliance_evidence_pack(create_checkpoint=False))["version"] == "1.0"

        with temporary_agent_context("admin_a", principal_id="admin_a", tenant_id="tenant-a"):
            assert json.loads(mops._op_audit_chain_checkpoint())["tenant_id"] == "tenant-a"
            assert "INVALID_PARAMS" in mops._op_audit_dead_letter_replay(max_events=True)
            assert json.loads(mops._op_audit_dead_letter_replay(dry_run=True))["dry_run"] is True
            with patch("infra.audit.create_audit_checkpoint", side_effect=ValueError("MCP_SECRET_LEAK")):
                err_mcp = mops._op_audit_chain_checkpoint()
                assert "INVALID_PARAMS" in err_mcp
                assert "MCP_SECRET_LEAK" not in err_mcp

    def test_cross_lane_run_telemetry_retention_watermark_checkpoint_and_continuation(
        self, temp_env, monkeypatch
    ):
        """End-to-end Rem-A + Rem-B: run_telemetry_retention() purge preserves chain, checkpoint, and seq continuation."""
        from infra import telemetry_retention as tr

        db = temp_env["db"]
        archive_dir = temp_env["dir"] / "audit-archive"
        key_path = temp_env["dir"] / ".gdpr_signing_key"
        base_ts = 1_760_000_000.0

        # Seed old (>365d) rows for tenant-a (seq 1..3) and tenant-b (seq 1)
        monkeypatch.setattr(audit.time, "time", lambda: base_ts - 400 * 86400)
        for i in range(3):
            audit.enqueue_audit(db_path=str(db), tool=f"old_a_{i}", args={"i": i}, tenant_id="tenant-a")
        audit.enqueue_audit(db_path=str(db), tool="old_b_0", args={"i": 0}, tenant_id="tenant-b")
        assert audit.flush_audit(timeout=3.0)

        with _open_rw(db) as conn:
            chk_pre_a = audit.create_audit_checkpoint(conn, tenant_id="tenant-a", key_path=key_path)
            chk_pre_b = audit.create_audit_checkpoint(conn, tenant_id="tenant-b", key_path=key_path)
            h3_a = conn.execute(
                "SELECT entry_hash FROM memory_audit_log WHERE tenant_id='tenant-a' AND seq_no=3"
            ).fetchone()[0]
            h1_b = conn.execute(
                "SELECT entry_hash FROM memory_audit_log WHERE tenant_id='tenant-b' AND seq_no=1"
            ).fetchone()[0]

        # Seed fresh (10d) rows for tenant-a (seq 4..5) and tenant-b (seq 2)
        monkeypatch.setattr(audit.time, "time", lambda: base_ts - 10 * 86400)
        for i in range(2):
            audit.enqueue_audit(db_path=str(db), tool=f"new_a_{i}", args={"i": i}, tenant_id="tenant-a")
        audit.enqueue_audit(db_path=str(db), tool="new_b_0", args={"i": 0}, tenant_id="tenant-b")
        assert audit.flush_audit(timeout=3.0)

        # Phase 1: Partial purge via run_telemetry_retention() deletes >365d rows only
        rep1 = tr.run_telemetry_retention(
            db,
            now_ts=base_ts,
            archive_dir=archive_dir,
            signing_key_path=key_path,
            optimize=False,
        )
        assert rep1["total_deleted"] == 4

        with _open_rw(db) as conn:
            wms = dict(
                conn.execute(
                    "SELECT tenant_id, pruned_up_to_seq_no FROM audit_chain_watermarks"
                ).fetchall()
            )
            assert wms == {"tenant-a": 3, "tenant-b": 1}
            wm_a_hash = conn.execute(
                "SELECT pruned_tail_hash FROM audit_chain_watermarks WHERE tenant_id='tenant-a'"
            ).fetchone()[0]
            wm_b_hash = conn.execute(
                "SELECT pruned_tail_hash FROM audit_chain_watermarks WHERE tenant_id='tenant-b'"
            ).fetchone()[0]
            assert wm_a_hash == h3_a
            assert wm_b_hash == h1_b

            ver1 = audit.verify_audit_chain(conn)
            assert ver1["valid"] is True
            assert ver1["tenants"]["tenant-a"]["checked"] == 2
            assert ver1["tenants"]["tenant-b"]["checked"] == 1
            assert ver1["tenants"]["tenant-a"]["watermark"]["pruned_up_to_seq_no"] == 3
            assert ver1["tenants"]["tenant-b"]["watermark"]["pruned_up_to_seq_no"] == 1

            chk_ver_a1 = audit.verify_audit_checkpoint(conn, chk_pre_a["id"], key_path=key_path)
            chk_ver_b1 = audit.verify_audit_checkpoint(conn, chk_pre_b["id"], key_path=key_path)
            assert chk_ver_a1["valid"] is True
            assert chk_ver_a1["archived_under_watermark"] is True
            assert chk_ver_b1["valid"] is True
            assert chk_ver_b1["archived_under_watermark"] is True

        # Phase 2: Full purge of remaining hot rows via run_telemetry_retention()
        with _open_rw(db) as conn:
            h5_a = conn.execute(
                "SELECT entry_hash FROM memory_audit_log WHERE tenant_id='tenant-a' AND seq_no=5"
            ).fetchone()[0]
            h2_b = conn.execute(
                "SELECT entry_hash FROM memory_audit_log WHERE tenant_id='tenant-b' AND seq_no=2"
            ).fetchone()[0]

        rep2 = tr.run_telemetry_retention(
            db,
            now_ts=base_ts + 400 * 86400,
            archive_dir=archive_dir,
            signing_key_path=key_path,
            optimize=False,
        )
        assert rep2["total_deleted"] == 3

        with _open_rw(db) as conn:
            assert conn.execute("SELECT COUNT(*) FROM memory_audit_log").fetchone()[0] == 0
            ver2 = audit.verify_audit_chain(conn)
            assert ver2["valid"] is True
            assert ver2["checked"] == 0
            assert ver2["tenants"]["tenant-a"]["head_seq_no"] == 5
            assert ver2["tenants"]["tenant-a"]["head_hash"] == h5_a
            assert ver2["tenants"]["tenant-b"]["head_seq_no"] == 2
            assert ver2["tenants"]["tenant-b"]["head_hash"] == h2_b

            # Pre-purge checkpoints MUST remain valid even after ALL hot rows are purged
            assert audit.verify_audit_checkpoint(conn, chk_pre_a["id"], key_path=key_path)["valid"] is True
            assert audit.verify_audit_checkpoint(conn, chk_pre_b["id"], key_path=key_path)["valid"] is True

        # Phase 3: Subsequent enqueue_audit() MUST continue monotonically from W_seq + 1
        monkeypatch.setattr(audit.time, "time", lambda: base_ts + 401 * 86400)
        audit.enqueue_audit(db_path=str(db), tool="post_purge_a", args={"ok": True}, tenant_id="tenant-a")
        audit.enqueue_audit(db_path=str(db), tool="post_purge_b", args={"ok": True}, tenant_id="tenant-b")
        assert audit.flush_audit(timeout=3.0)

        with _open_rw(db) as conn:
            row_a = conn.execute(
                "SELECT seq_no, prev_hash FROM memory_audit_log WHERE tenant_id='tenant-a'"
            ).fetchone()
            row_b = conn.execute(
                "SELECT seq_no, prev_hash FROM memory_audit_log WHERE tenant_id='tenant-b'"
            ).fetchone()
            assert row_a == (6, h5_a)
            assert row_b == (3, h2_b)
            assert audit.verify_audit_chain(conn)["valid"] is True

    def test_nit_12_watermark_hash_validation_and_post_watermark_null_row(self, temp_env):
        db = temp_env["db"]
        valid_hash = "a" * 64
        with _open_rw(db) as conn:
            conn.execute(
                "INSERT INTO audit_chain_watermarks (tenant_id, pruned_up_to_seq_no, pruned_tail_hash, updated_at) "
                "VALUES ('bad-t', 5, 'not-a-sha256', datetime('now'))"
            )
            conn.commit()
            assert audit._read_audit_chain_watermark(conn, "bad-t") is None

            conn.execute(
                "INSERT INTO audit_chain_watermarks (tenant_id, pruned_up_to_seq_no, pruned_tail_hash, updated_at) "
                "VALUES ('good-t', 5, ?, datetime('now'))",
                (valid_hash,),
            )
            conn.execute(
                "INSERT INTO memory_audit_log (ts, tool, latency_ms, tenant_id, seq_no, prev_hash, entry_hash, args_sha256) "
                "VALUES (100.0, 'injected_null', 1.0, 'good-t', NULL, NULL, NULL, NULL)"
            )
            conn.commit()
            assert audit._read_audit_chain_watermark(conn, "good-t") == (5, valid_hash)
            res = audit.verify_audit_chain(conn, tenant_id="good-t")
            assert res["valid"] is False
            assert any("unchained gap" in e["reason"] for e in res["errors"])
