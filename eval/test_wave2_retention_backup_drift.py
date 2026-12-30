"""Wave 2 Lane B tests — Retention 365d/90d, Encrypted Backups + DP-6 Replay, Drift & Policy-Hash."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import sqlite3
import stat
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


_FROZEN_M094_AUDIT_DDL = """
CREATE TABLE IF NOT EXISTS memory_audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    tool TEXT NOT NULL,
    args TEXT,
    results_count INTEGER,
    top1_id TEXT,
    latency_ms REAL,
    error TEXT,
    request_id TEXT,
    principal_id TEXT,
    tenant_id TEXT NOT NULL DEFAULT 'default',
    seq_no INTEGER,
    prev_hash TEXT,
    entry_hash TEXT,
    key_id TEXT,
    args_sha256 TEXT
);

CREATE TABLE IF NOT EXISTS audit_retention_control (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    allow_delete INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT
);
INSERT OR IGNORE INTO audit_retention_control (id, allow_delete, updated_at)
VALUES (1, 0, datetime('now'));

CREATE TRIGGER IF NOT EXISTS trg_memory_audit_log_no_delete
BEFORE DELETE ON memory_audit_log
WHEN NOT EXISTS (
    SELECT 1 FROM audit_retention_control WHERE id = 1 AND allow_delete = 1
)
BEGIN
    SELECT RAISE(ABORT, 'memory_audit_log is append-only');
END;
"""


def _make_full_gdpr_db(db_path: Path, *, schema_version: int = 93) -> None:
    """Create a realistic migrated test DB for backup/restore/GDPR replay tests."""
    from eval._fixtures import bootstrap_temp_db_clean

    bootstrap_temp_db_clean(db_path)
    conn = sqlite3.connect(str(db_path))
    try:
        cur_sv = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
        if cur_sv is None and schema_version:
            conn.execute("INSERT INTO schema_version (version) VALUES (?)", (schema_version,))
        conn.commit()
    finally:
        conn.close()


class TestRetentionConfigValidation:
    def test_defaults_and_toml_values(self) -> None:
        import tomllib
        from infra import config as cfg_mod

        toml_data = tomllib.loads((REPO_ROOT / "memory.toml").read_text(encoding="utf-8"))
        ret = toml_data["retention"]
        assert ret["audit_hot_days"] == 90
        assert ret["audit_retention_days"] == 365
        assert ret["audit_archive_days"] == 365
        assert ret["dead_letter_days"] == 90
        assert ret["audit_max_bytes"] == 50_331_648
        assert ret["backup_retention_days"] == 30
        assert toml_data["drift"]["audit_max_bytes"] == 50_331_648

        cfg = cfg_mod.RetentionConfig()
        assert cfg.audit_hot_days == 90
        assert cfg.audit_retention_days == 365
        assert cfg.audit_archive_days == 365
        assert cfg.dead_letter_days == 90
        assert cfg.audit_max_bytes == 50_331_648
        assert cfg.backup_retention_days == 30

    @pytest.mark.parametrize("bad_val", [True, False, 0, -1, -365, "90"])
    def test_rejects_bool_and_non_positive_values(self, bad_val: Any) -> None:
        from infra.config import RetentionConfig

        with pytest.raises(ValueError):
            RetentionConfig(audit_retention_days=bad_val)
        with pytest.raises(ValueError):
            RetentionConfig(dead_letter_days=bad_val)
        with pytest.raises(ValueError):
            RetentionConfig(audit_max_bytes=bad_val)

    def test_rejects_retention_less_than_hot_days(self) -> None:
        from infra.config import RetentionConfig

        with pytest.raises(ValueError):
            RetentionConfig(audit_hot_days=90, audit_retention_days=60)
        with pytest.raises(ValueError):
            RetentionConfig(audit_hot_days=90, audit_archive_days=30)
        with pytest.raises(ValueError):
            RetentionConfig(audit_hot_days=30, audit_retention_days=60, audit_log_min_days=90)
        bad_min: Any = True
        with pytest.raises(ValueError):
            RetentionConfig(audit_log_min_days=bad_min)


class TestVector4And7RetentionArchivalAndComplianceJsonl:
    def test_vector4_trigger_blocks_raw_delete_and_control_resets_even_on_exception(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from infra import telemetry_retention as tr

        db_path = tmp_path / "m094_audit.db"
        archive_dir = tmp_path / "audit-archive"
        key_path = tmp_path / ".gdpr_signing_key"
        now_ts = 1_760_000_000.0
        conn = sqlite3.connect(str(db_path))
        conn.executescript(_FROZEN_M094_AUDIT_DDL)
        conn.execute(
            "INSERT INTO memory_audit_log (ts, tool, args, results_count, latency_ms) "
            "VALUES (?, 'memory_search', '{}', 1, 2.0)",
            (now_ts - 370 * 86400,),
        )
        conn.commit()

        # Positive pre-condition: row exists and raw DELETE aborts via trigger.
        assert conn.execute("SELECT COUNT(*) FROM memory_audit_log").fetchone()[0] == 1
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM memory_audit_log")
        assert conn.execute("SELECT COUNT(*) FROM memory_audit_log").fetchone()[0] == 1
        conn.close()

        # Inject exception inside delete path and verify allow_delete resets to 0.
        def _boom(*_args: object, **_kwargs: object) -> tuple[int, int, int]:
            raise RuntimeError("injected delete failure")

        monkeypatch.setattr(tr, "_delete_archived_audit_rows", _boom)
        with pytest.raises(RuntimeError, match="injected delete failure"):
            tr.run_telemetry_retention(
                db_path,
                now_ts=now_ts,
                archive_dir=archive_dir,
                signing_key_path=key_path,
                optimize=False,
            )

        check = sqlite3.connect(str(db_path))
        try:
            allow_val = check.execute(
                "SELECT allow_delete FROM audit_retention_control WHERE id = 1"
            ).fetchone()[0]
            assert allow_val == 0
            assert check.execute("SELECT COUNT(*) FROM memory_audit_log").fetchone()[0] == 1
        finally:
            check.close()

    def test_vector7_audit_365d_signed_archive_and_dead_letter_90d_boundaries(
        self, tmp_path: Path
    ) -> None:
        from infra.telemetry_retention import (
            run_telemetry_retention,
            verify_audit_archive,
        )

        db_path = tmp_path / "retention.db"
        archive_dir = tmp_path / "audit-archive"
        key_path = tmp_path / ".gdpr_signing_key"
        dl_jsonl = tmp_path / "audit_sink_dead_letter.jsonl"
        now_ts = 1_760_000_000.0

        conn = sqlite3.connect(str(db_path))
        conn.executescript(_FROZEN_M094_AUDIT_DDL)
        conn.execute(
            "CREATE TABLE dead_letter_messages ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, dead_lettered_at REAL NOT NULL, payload TEXT)"
        )
        # Seed audit rows at 89d, 91d, 364d, 366d.
        conn.executemany(
            "INSERT INTO memory_audit_log (ts, tool, args, results_count, latency_ms) "
            "VALUES (?, 'memory_search', ?, 1, 1.0)",
            [
                (now_ts - 89 * 86400, '{"day": 89}'),
                (now_ts - 91 * 86400, '{"day": 91}'),
                (now_ts - 364 * 86400, '{"day": 364}'),
                (now_ts - 366 * 86400, '{"day": 366}'),
            ],
        )
        conn.executemany(
            "INSERT INTO dead_letter_messages (dead_lettered_at, payload) VALUES (?, ?)",
            [
                (now_ts - 89 * 86400, "keep-89"),
                (now_ts - 91 * 86400, "drop-91"),
            ],
        )
        conn.commit()
        conn.close()

        # Seed dead-letter JSONL at 89d and 91d.
        dl_jsonl.write_text(
            json.dumps({"ts": now_ts - 89 * 86400, "msg": "keep-89"}) + "\n"
            + json.dumps({"ts": now_ts - 91 * 86400, "msg": "drop-91"}) + "\n",
            encoding="utf-8",
        )

        bad_ttl: Any = True
        bad_hot: Any = True
        with pytest.raises(ValueError):
            run_telemetry_retention(db_path, ttls={"cron_runs": bad_ttl}, now_ts=now_ts)
        with pytest.raises(ValueError):
            run_telemetry_retention(db_path, ttls={"cron_runs": -1}, now_ts=now_ts)
        with pytest.raises(ValueError):
            run_telemetry_retention(db_path, audit_hot_days=bad_hot, now_ts=now_ts)
        with pytest.raises(ValueError):
            run_telemetry_retention(db_path, dead_letter_days=-5, now_ts=now_ts)

        report = run_telemetry_retention(
            db_path,
            now_ts=now_ts,
            archive_dir=archive_dir,
            dead_letter_jsonl_path=dl_jsonl,
            signing_key_path=key_path,
            optimize=False,
        )

        # Cold archive exists, is 0600, and passes Ed25519 signature verification.
        archives = report["audit_archives_created"]
        assert len(archives) == 1
        gz_path = Path(archives[0])
        assert gz_path.exists()
        assert stat.S_IMODE(gz_path.stat().st_mode) == 0o600
        assert verify_audit_archive(gz_path) is True
        archived_rows = [
            json.loads(ln)
            for ln in gzip.decompress(gz_path.read_bytes()).decode().splitlines()
            if ln.strip()
        ]
        archived_days = sorted(json.loads(r["args"])["day"] for r in archived_rows)
        assert archived_days == [91, 364, 366]

        # Tamper check on signed archive must fail closed.
        sig_path = gz_path.with_name(f"{gz_path.name}.sig.json")
        orig_sig = sig_path.read_text(encoding="utf-8")
        tampered = json.loads(orig_sig)
        tampered["row_count"] = 999
        sig_path.write_text(json.dumps(tampered), encoding="utf-8")
        assert verify_audit_archive(gz_path) is False
        sig_path.write_text(orig_sig, encoding="utf-8")

        # DB boundaries: 89d, 91d, 364d remain; ONLY 366d purged; allow_delete reset to 0.
        conn = sqlite3.connect(str(db_path))
        try:
            remaining_days = sorted(
                json.loads(r[0])["day"]
                for r in conn.execute("SELECT args FROM memory_audit_log").fetchall()
            )
            assert remaining_days == [89, 91, 364]
            assert conn.execute(
                "SELECT allow_delete FROM audit_retention_control WHERE id = 1"
            ).fetchone()[0] == 0

            dl_payloads = [
                r[0] for r in conn.execute("SELECT payload FROM dead_letter_messages").fetchall()
            ]
            assert dl_payloads == ["keep-89"]
        finally:
            conn.close()

        # Dead-letter JSONL: 89d kept, 91d dropped.
        dl_kept = [
            json.loads(ln)["msg"]
            for ln in dl_jsonl.read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        assert dl_kept == ["keep-89"]

    def test_vector7_compliance_jsonl_never_truncated_at_1mb(self, tmp_path: Path) -> None:
        from cron import cron_log_retention as clr
        from infra.audit_sink_file import FileAuditSink, verify_audit_sink_file
        from infra import config_drift_audit as cda
        from infra.telemetry_retention import verify_audit_archive

        now_ts = time.time()
        audit_log = tmp_path / "audit_sink.jsonl"
        drift_log = tmp_path / "config_drift_audit.jsonl"
        dl_log = tmp_path / "audit_sink_dead_letter.jsonl"
        normal_log = tmp_path / "worker.log"
        key_path = tmp_path / ".gdpr_signing_key"

        # Build a genuine hash-chained audit_sink.jsonl > 1MB with a mix of hot and cold entries.
        sink = FileAuditSink(path=str(audit_log))
        pad = "x" * 1024
        sink.emit({"ts": now_ts - 120 * 86400, "tool": "search", "pad": pad})
        for _ in range(1100):
            sink.emit({"ts": now_ts - 5 * 86400, "tool": "search", "pad": pad})
        assert audit_log.stat().st_size > clr.MAX_LOG_BYTES
        assert verify_audit_sink_file(audit_log)["valid"] is True

        # Build a genuine hash-chained config_drift_audit.jsonl with mixed aged + hot lines.
        for ts_off, flag in ((400, "F_OLD"), (100, "F_COLD"), (5, "F_HOT")):
            cda.append_audit_event(
                cda.AuditEvent(
                    timestamp=now_ts - ts_off * 86400,
                    scope="dev",
                    decision="warn",
                    tier="compliance",
                    flag=flag,
                    mode="warn",
                ),
                str(drift_log),
            )
        assert cda.verify_drift_audit_chain(str(drift_log))["valid"] is True

        # Rotated sealed segment (.1) that is wholly cold should be archived & signed intact.
        seg1 = tmp_path / "config_drift_audit.jsonl.1"
        seg1.write_text(
            json.dumps({"ts": now_ts - 120 * 86400, "flag": "SEG_OLD", "prev_hash": "0" * 64, "entry_hash": "a" * 64}) + "\n",
            encoding="utf-8",
        )

        dl_log.write_text(
            json.dumps({"ts": now_ts - 10 * 86400, "msg": "recent"}) + "\n"
            + json.dumps({"ts": now_ts - 120 * 86400, "msg": "old"}) + "\n",
            encoding="utf-8",
        )
        normal_log.write_text("n" * (clr.MAX_LOG_BYTES + 100), encoding="utf-8")

        # rotate_log MUST refuse compliance JSONL files.
        assert clr.rotate_log(audit_log) is False
        assert audit_log.stat().st_size > clr.MAX_LOG_BYTES

        with patch.object(clr, "ARCHIVE_DIR", tmp_path / "log-archive"):
            assert clr.rotate_log(normal_log) is True
            assert normal_log.stat().st_size == 0

        # Invalid retention < hot_days must fail closed.
        with pytest.raises(ValueError):
            clr.archive_compliance_jsonl_logs(tmp_path, hot_days=90, audit_retention_days=60, now_ts=now_ts)

        rep = clr.archive_compliance_jsonl_logs(tmp_path, now_ts=now_ts, signing_key_path=key_path)
        # Canonical lock paths used (never dot-prefixed).
        assert (tmp_path / "audit_sink.jsonl.lock").exists()
        assert (tmp_path / "config_drift_audit.jsonl.lock").exists()
        assert (tmp_path / "audit_sink_dead_letter.jsonl.lock").exists()
        assert not (tmp_path / ".audit_sink.lock").exists()
        assert not (tmp_path / ".audit_sink_dead_letter.jsonl.lock").exists()

        # Active hash-chained files MUST remain genesis-anchored and valid!
        assert verify_audit_sink_file(audit_log)["valid"] is True
        assert cda.verify_drift_audit_chain(str(drift_log))["valid"] is True
        assert len(audit_log.read_text(encoding="utf-8").splitlines()) == 1101
        assert len(drift_log.read_text(encoding="utf-8").splitlines()) == 3

        # Cold rotated segment was archived and Ed25519-signed.
        assert not seg1.exists()
        assert rep["archived_lines"] == 1
        assert len(rep["archives"]) == 1
        assert verify_audit_archive(rep["archives"][0], signing_key_path=key_path) is True

        # Dead-letter JSONL pruned 120d entry, kept 10d entry.
        assert rep["pruned_lines"] == 1
        assert [
            json.loads(ln)["msg"]
            for ln in dl_log.read_text(encoding="utf-8").splitlines()
        ] == ["recent"]

        # Cold archive expiry past audit_retention_days.
        stale_arch = tmp_path / "log-archive" / "compliance" / "stale-test.jsonl.gz"
        stale_sig = stale_arch.with_name(f"{stale_arch.name}.sig.json")
        stale_arch.write_bytes(gzip.compress(b'{"ts":1}\n'))
        stale_sig.write_text(json.dumps({"max_ts": now_ts - 400 * 86400}), encoding="utf-8")
        rep2 = clr.archive_compliance_jsonl_logs(tmp_path, now_ts=now_ts, signing_key_path=key_path)
        assert str(stale_arch) in rep2["pruned_archives"]
        assert not stale_arch.exists() and not stale_sig.exists()


class TestVector8And9EncryptedBackupAndDP6Replay:
    def test_vector8_encrypted_backup_tamper_aad_kek_expiry_and_validate_alerts(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cron import cron_backup as cb
        from cron import cron_backup_validate as cbv
        from infra.crypto import CryptoError

        mem_dir = tmp_path / "mem"
        mem_dir.mkdir()
        db_path = mem_dir / "memory.db"
        backup_dir = mem_dir / "backups"
        _make_full_gdpr_db(db_path)

        # Seed a memory row so validation row_counts check passes.
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "INSERT INTO memories (id, content, category, tenant_id, created_at, updated_at) "
            "VALUES ('m1', 'hello backup', 'notes', 'default', datetime('now'), datetime('now'))"
        )
        conn.commit()
        conn.close()

        # Companion journal.db and audit JSONL.
        j_conn = sqlite3.connect(str(mem_dir / "journal.db"))
        j_conn.execute("CREATE TABLE write_journal (id INTEGER PRIMARY KEY, payload TEXT)")
        j_conn.commit()
        j_conn.close()
        (mem_dir / "audit_sink.jsonl").write_text('{"event":"ok"}\n', encoding="utf-8")

        kek = os.urandom(32)
        wrong_kek = os.urandom(32)

        res1 = cb.do_backup(backup_dir, db_path=db_path, kek=kek)
        res2 = cb.do_backup(backup_dir, db_path=db_path, kek=kek)
        assert "error" not in res1 and "error" not in res2
        # Same-day runs must NOT overwrite each other.
        assert res1["backup_path"] != res2["backup_path"]
        enc_path = Path(res1["backup_path"])
        sha_path = Path(res1["checksum_path"])
        assert enc_path.name.endswith(".db.gz.enc")
        assert stat.S_IMODE(enc_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(sha_path.stat().st_mode) == 0o600
        assert any("journal.db.gz.enc" in c for c in res1["companions"])
        assert any("audit_sink.jsonl.gz.enc" in c for c in res1["companions"])

        # Validate happy path.
        v_ok = cbv.validate_backup(enc_path, kek=kek)
        assert v_ok["valid"] is True, v_ok

        # Live DB sentinel to prove failed restores never overwrite it.
        target_db = tmp_path / "live.db"
        target_db.write_bytes(b"LIVE_SENTINEL_UNTOUCHED")

        # 1) Wrong KEK -> fail closed.
        with pytest.raises(CryptoError):
            cb.restore_backup(enc_path, target_db, kek=wrong_kek)
        assert target_db.read_bytes() == b"LIVE_SENTINEL_UNTOUCHED"

        # 2) Bit flip -> fail closed (checksum & GCM).
        tampered = tmp_path / enc_path.name
        raw = bytearray(enc_path.read_bytes())
        raw[-1] ^= 0xFF
        tampered.write_bytes(bytes(raw))
        tampered.with_name(f"{tampered.name}.sha256").write_text(sha_path.read_text())
        with pytest.raises(CryptoError):
            cb.restore_backup(tampered, target_db, kek=kek)
        assert target_db.read_bytes() == b"LIVE_SENTINEL_UNTOUCHED"

        # 3) Filename / AAD swap -> fail closed even with freshly recomputed checksum!
        swapped = tmp_path / "memory-20990101T000000Z-swap00.db.gz.enc"
        swapped_bytes = enc_path.read_bytes()
        swapped.write_bytes(swapped_bytes)
        swapped_sha = hashlib.sha256(swapped_bytes).hexdigest()
        swapped.with_name(f"{swapped.name}.sha256").write_text(f"{swapped_sha}  {swapped.name}\n")
        with pytest.raises(CryptoError, match="filename/AAD"):
            cb.restore_backup(swapped, target_db, kek=kek)
        assert target_db.read_bytes() == b"LIVE_SENTINEL_UNTOUCHED"

        # 4) DP-6 rolling expiry removes old .db.gz.enc + sidecars.
        old_ts = time.time() - (35 * 86400)
        os.utime(enc_path, (old_ts, old_ts))
        exp = cb.enforce_backup_retention(backup_dir, max_age_days=30, min_keep=0)
        assert exp["removed"] == 1
        assert not enc_path.exists()
        assert not sha_path.exists()

        # 5) cron_backup_validate.main alerts & exits non-zero on 0 backups and stale RPO.
        empty_mem = tmp_path / "empty_mem"
        (empty_mem / "backups").mkdir(parents=True)
        alerts: list[tuple] = []
        monkeypatch.setattr(cbv, "_MEM_DIR", empty_mem)
        monkeypatch.setattr(cbv, "acquire_lock_or_exit", lambda *_a, **_k: None)
        with patch("infra.alert.alert", side_effect=lambda *a, **k: alerts.append(a)):
            with patch.object(sys, "argv", ["cron_backup_validate.py"]):
                rc = cbv.main()
        assert rc != 0
        assert len(alerts) >= 1

        # Stale (>24h) backup triggers RPO alert and non-zero exit.
        stale_ts = time.time() - (30 * 3600)
        os.utime(Path(res2["backup_path"]), (stale_ts, stale_ts))
        alerts.clear()
        monkeypatch.setattr(cbv, "_MEM_DIR", mem_dir)
        monkeypatch.setenv("MEMORY_MASTER_KEY", kek.hex())
        with patch("infra.alert.alert", side_effect=lambda *a, **k: alerts.append(a)):
            with patch.object(sys, "argv", ["cron_backup_validate.py"]):
                rc_rpo = cbv.main()
        assert rc_rpo != 0
        assert any("RPO" in str(a) for a in alerts)

    def test_vector9_dp6_restore_replays_gdpr_erasure_tombstones(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cron import cron_backup as cb
        from infra.gdpr import gdpr_erase

        kek = os.urandom(32)
        monkeypatch.setenv("MEMORY_MASTER_KEY", kek.hex())
        mem_dir = tmp_path / "mem"
        mem_dir.mkdir()
        db_path = mem_dir / "memory.db"
        backup_dir = mem_dir / "backups"
        _make_full_gdpr_db(db_path)

        md_x = mem_dir / "notes_x.md"
        md_y = mem_dir / "notes_y.md"
        md_x.write_text("Subject X secret", encoding="utf-8")
        md_y.write_text("Tenant B intact", encoding="utf-8")

        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "INSERT INTO memories (id, content, category, tenant_id, data_subject_sub, source_file, created_at, updated_at) "
            "VALUES ('note-x', 'Subject X secret', 'notes', 'tenant-a', 'sub-x', ?, datetime('now'), datetime('now'))",
            (str(md_x),),
        )
        conn.execute(
            "INSERT INTO memories (id, content, category, tenant_id, data_subject_sub, source_file, created_at, updated_at) "
            "VALUES ('note-y', 'Tenant B intact', 'notes', 'tenant-b', 'sub-y', ?, datetime('now'), datetime('now'))",
            (str(md_y),),
        )
        conn.commit()
        conn.close()

        # Backup contains BOTH Subject X and Tenant B.
        b_res = cb.do_backup(backup_dir, db_path=db_path, kek=kek)
        assert "error" not in b_res
        enc_path = Path(b_res["backup_path"])

        # Erase Subject X on live DB (records tombstone in gdpr_erasure_tombstones).
        erase_conn = sqlite3.connect(str(db_path))
        try:
            gdpr_erase(erase_conn, "admin-1", "sub-x", tenant_id="tenant-a", db_path=db_path)
            assert erase_conn.execute(
                "SELECT COUNT(*) FROM memories WHERE id = 'note-x'"
            ).fetchone()[0] == 0
            assert erase_conn.execute(
                "SELECT COUNT(*) FROM gdpr_erasure_tombstones WHERE tenant_id = 'tenant-a'"
            ).fetchone()[0] >= 1
        finally:
            erase_conn.close()

        # Restore backup over live DB — DP-6 MUST replay tombstones before returning success.
        restore_res = cb.restore_backup(enc_path, db_path, kek=kek)
        assert restore_res["tombstones_replayed"] >= 1
        assert restore_res["memories_deleted"] >= 1

        post = sqlite3.connect(str(db_path))
        try:
            assert post.execute("SELECT COUNT(*) FROM memories WHERE id = 'note-x'").fetchone()[0] == 0
            assert post.execute("SELECT COUNT(*) FROM memories WHERE id = 'note-y'").fetchone()[0] == 1
        finally:
            post.close()
        assert not md_x.exists()
        assert md_y.exists()


class TestDriftPolicyHashDurabilityPurgeAdaptive:
    def test_config_drift_cron_honors_compliance_floor_and_alerts(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cron import cron_check_config_drift as ccd
        from infra.config_drift import DriftReport

        fake_report = DriftReport(
            schema_version=1,
            generated_at="2026-01-01T00:00:00Z",
            host="test-host",
            agent_id="test-agent",
            total_flags=1,
            drift_count_by_severity={"compliance": 1},
            entries=[],
        )
        alerts: list[tuple] = []
        monkeypatch.setattr(ccd, "acquire_lock_or_exit", lambda *_a, **_k: None)
        with (
            patch("infra.config_drift.build_drift_report", return_value=fake_report),
            patch("infra.config_drift.load_last_drift_snapshot", return_value=None),
            patch("infra.config_drift.persist_drift_report"),
            patch("infra.config_drift.diff_reports", return_value=["+ [compliance] MEMORY_AUDIT_LOGGING"]),
            patch("infra.infrastructure.resolve_active_memory_dir", return_value=tmp_path),
            patch("infra.alert.alert", side_effect=lambda *a, **k: alerts.append(a)),
            patch.object(sys, "argv", ["cron_check_config_drift.py", "--severity-floor", "compliance"]),
        ):
            rc = ccd.main()
        assert rc == 0
        assert len(alerts) == 1
        assert "compliance" in alerts[0][1].lower()

    def test_policy_hash_status_cold_cache_counts_delta_and_agent_id(self) -> None:
        from mcp_surface import mcp_maintenance_policy_hash as mph

        class _FakeSync:
            def status(self):
                return {
                    "peers": [
                        {"name": "p-div", "url": "http://127.0.0.1:9001", "agent_id": "a1"},
                        {"name": "p-auth", "url": "http://127.0.0.1:9002", "agent_id": "a2"},
                        {"name": "p-bad", "url": "http://127.0.0.1:9003", "agent_id": "a3"},
                    ]
                }

        def _fake_fetch(peers, **_kwargs):
            # Cold-cache fix check: ALL 3 peers must be passed to fetcher!
            assert {p["name"] for p in peers} == {"p-div", "p-auth", "p-bad"}
            return {
                "p-div": ("ok", 0.01, {"policy_hash": "deadbeefdeadbeef", "scope": "production"}),
                "p-auth": ("auth_failed", 0.01, {}),
                "p-bad": ("bad_response", 0.01, {"code": 500}),
            }

        fake_sync_mod = type("sync", (), {"SyncManager": _FakeSync})()
        with (
            patch.dict(sys.modules, {"sync": fake_sync_mod}),
            patch.object(mph, "load_peer_cache", return_value={}),
            patch.object(mph, "persist_peer_cache"),
            patch.object(mph, "fetch_all_peer_hashes", side_effect=_fake_fetch),
        ):
            out = json.loads(mph.policy_hash_status())
        assert out["summary"]["divergent"] == 1
        assert out["summary"]["auth_failed"] == 1
        assert out["summary"]["bad_response"] == 1
        assert out["local"]["agent_id"] != ""
        # Should NOT report unrelated metadata keys like peer_url as delta_keys.
        assert "peer_url" not in out["divergent_peers"][0]["delta_keys"]

        admin_out = json.loads(mph.memory_admin_policy_hash())
        assert admin_out["agent_id"] != ""

    def test_cron_policy_hash_status_appends_and_alerts(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cron import cron_policy_hash_status as cph

        log_file = tmp_path / "fleet-policy-hash.log"
        payload = json.dumps({
            "summary": {
                "aligned": 0, "divergent": 1, "unreachable": 0,
                "pending": 0, "auth_failed": 1, "bad_response": 0,
            }
        })
        alerts: list[tuple] = []
        monkeypatch.setattr(cph, "acquire_lock_or_exit", lambda *_a, **_k: None)
        monkeypatch.setattr(cph, "_log_path", lambda: log_file)
        with (
            patch("mcp_surface.mcp_maintenance.memory_maintenance", return_value=payload),
            patch("infra.alert.alert", side_effect=lambda *a, **k: alerts.append(a)),
            patch.object(sys, "argv", ["cron_policy_hash_status.py"]),
        ):
            assert cph.main() == 0
            assert cph.main() == 0
        lines = [ln for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(lines) == 2
        assert len(alerts) == 2

    def test_config_drift_audit_48mib_multibackup_and_hash_chain(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from infra import config_drift_audit as cda

        assert cda._max_bytes == 50_331_648
        audit_file = tmp_path / "config_drift_audit.jsonl"
        for i in range(3):
            ev = cda.AuditEvent(
                timestamp=float(1000 + i), scope="dev", decision="warn",
                tier="compliance", flag=f"F{i}", mode="warn",
            )
            cda.append_audit_event(ev, str(audit_file))

        v = cda.verify_drift_audit_chain(str(audit_file))
        assert v["valid"] is True and v["checked"] == 3

        # Tamper line 2 and verify chain catches it.
        lines = audit_file.read_text(encoding="utf-8").splitlines()
        rec = json.loads(lines[1])
        rec["flag"] = "TAMPERED"
        lines[1] = json.dumps(rec)
        audit_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        v_bad = cda.verify_drift_audit_chain(str(audit_file))
        assert v_bad["valid"] is False and v_bad["broken_index"] == 2

        # Multi-backup retention (>1 backup preserved on rotation).
        monkeypatch.setattr(cda, "_max_bytes", 10)
        cda._rotate_if_needed(audit_file)
        audit_file.write_text("x" * 20, encoding="utf-8")
        cda._rotate_if_needed(audit_file)
        assert audit_file.with_name(f"{audit_file.name}.1").exists()
        assert audit_file.with_name(f"{audit_file.name}.2").exists()

    def test_durability_rejects_bool_and_uses_config_dead_letter_days(self) -> None:
        from coordination import durability as dur

        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE agent_messages (status TEXT, delivered_at REAL)")
        conn.execute("CREATE TABLE coordination_audit (timestamp REAL)")
        bad_bool: Any = True
        bad_false: Any = False
        with pytest.raises(ValueError):
            dur.cleanup_old_messages(conn, max_age_days=bad_bool)
        with pytest.raises(ValueError):
            dur.cleanup_old_audit_entries(conn, max_age_days=-1)
        with pytest.raises(ValueError):
            dur.run_durability_maintenance(conn, dead_letter_days=bad_false)
        conn.close()

    def test_adaptive_retention_queries_memory_audit_log(self) -> None:
        from background.adaptive_retention import _build_audit_hits_index

        conn = sqlite3.connect(":memory:")
        conn.execute(
            "CREATE TABLE memory_audit_log (tool TEXT, top1_id TEXT)"
        )
        conn.executemany(
            "INSERT INTO memory_audit_log (tool, top1_id) VALUES (?, ?)",
            [
                ("memory_search", "note-1"),
                ("memory_search", "note-1"),
                ("memory_search", "note-2"),
                ("memory_save", "note-3"),
            ],
        )
        hits = _build_audit_hits_index(conn)
        assert hits == {"note-1": 2, "note-2": 1}
        conn.close()

    def test_purge_auto_saves_is_tenant_scoped_and_audited(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from background import purge as purge_mod
        from infra._lazy_imports import connection_pool

        db_path = tmp_path / "purge.db"
        _make_full_gdpr_db(db_path)
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "INSERT INTO memories (id, content, category, tenant_id, created_at, updated_at) "
            "VALUES ('sessions/auto-a', 'a', 'auto_save', 'tenant-a', datetime('now'), datetime('now'))"
        )
        conn.execute(
            "INSERT INTO memories (id, content, category, tenant_id, created_at, updated_at) "
            "VALUES ('sessions/auto-b', 'b', 'auto_save', 'tenant-b', datetime('now'), datetime('now'))"
        )
        conn.commit()
        conn.close()

        audited: list[tuple] = []
        with (
            patch("background.auto_save.get_db_path", return_value=db_path),
            patch("background.auto_save._get_sessions_dir", return_value=tmp_path / "sessions"),
            patch("background.auto_save._get_memory_dir", return_value=tmp_path),
            patch("infra.audit.enqueue_audit", side_effect=lambda *a, **k: audited.append((a, k))),
        ):
            res = purge_mod.purge_auto_saves(tenant_id="tenant-a")
        connection_pool.close(str(db_path))

        assert res["deleted"] == 1
        assert res["tenant_id"] == "tenant-a"
        assert len(audited) == 1
        check = sqlite3.connect(str(db_path))
        try:
            a_del = check.execute("SELECT deleted_at FROM memories WHERE id = 'sessions/auto-a'").fetchone()[0]
            b_del = check.execute("SELECT deleted_at FROM memories WHERE id = 'sessions/auto-b'").fetchone()[0]
            assert a_del is not None
            assert b_del is None
        finally:
            check.close()


class TestWave2R1BRemediations:
    def test_p0_1_rogue_key_archive_forgery_and_index_traversal_rejected(
        self, tmp_path: Path
    ) -> None:
        from infra.crypto import ed25519_key_id, generate_ed25519_keypair, sign_ed25519
        from infra.telemetry_retention import (
            _archive_manifest_payload,
            run_telemetry_retention,
            verify_audit_archive,
        )

        db_path = tmp_path / "audit.db"
        archive_dir = tmp_path / "audit-archive"
        archive_dir.mkdir()
        key_path = tmp_path / ".gdpr_signing_key"
        now_ts = 1_760_000_000.0

        conn = sqlite3.connect(str(db_path))
        conn.executescript(_FROZEN_M094_AUDIT_DDL)
        conn.execute(
            "INSERT INTO memory_audit_log (id, ts, tool, args, results_count, latency_ms) "
            "VALUES (42, ?, 'memory_search', '{}', 1, 1.0)",
            (now_ts - 400 * 86400,),
        )
        conn.commit()
        conn.close()

        # First run creates trusted signing key and authentic archive.
        rep = run_telemetry_retention(
            db_path,
            now_ts=now_ts,
            archive_dir=archive_dir,
            signing_key_path=key_path,
            optimize=False,
        )
        assert rep["total_deleted"] == 1
        real_gz = Path(rep["audit_archives_created"][0])
        assert verify_audit_archive(real_gz, signing_key_path=key_path) is True

        # Rogue self-signed archive claiming attacker public_pem MUST fail closed.
        rogue_priv, rogue_pub = generate_ed25519_keypair()
        rogue_gz = archive_dir / "rogue.jsonl.gz"
        rogue_bytes = gzip.compress(b'{"id":99}\n')
        rogue_gz.write_bytes(rogue_bytes)
        rogue_manifest = {
            "archive_file": rogue_gz.name,
            "created_at": "2026-01-01T00:00:00Z",
            "key_id": ed25519_key_id(rogue_pub),
            "max_ts": now_ts - 400 * 86400,
            "min_ts": now_ts - 400 * 86400,
            "row_count": 1,
            "sha256": hashlib.sha256(rogue_bytes).hexdigest(),
            "signature_algorithm": "Ed25519",
        }
        rogue_manifest["signature"] = sign_ed25519(
            _archive_manifest_payload(rogue_manifest), rogue_priv
        )
        rogue_manifest["public_pem"] = rogue_pub.decode("ascii")
        rogue_gz.with_name(f"{rogue_gz.name}.sig.json").write_text(
            json.dumps(rogue_manifest), encoding="utf-8"
        )
        assert verify_audit_archive(rogue_gz, signing_key_path=key_path) is False
        # Missing trusted key MUST fail closed (never trust manifest public_pem).
        assert verify_audit_archive(rogue_gz, signing_key_path=tmp_path / "nonexistent_key") is False

        # archive_file mismatch MUST fail closed.
        renamed_gz = archive_dir / "renamed.jsonl.gz"
        renamed_gz.write_bytes(real_gz.read_bytes())
        renamed_gz.with_name(f"{renamed_gz.name}.sig.json").write_text(
            real_gz.with_name(f"{real_gz.name}.sig.json").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        assert verify_audit_archive(renamed_gz, signing_key_path=key_path) is False

        # Traversal in .archived_index.json must NOT trust outside file.
        outside_gz = tmp_path / "outside.jsonl.gz"
        outside_gz.write_bytes(real_gz.read_bytes())
        outside_gz.with_name(f"{outside_gz.name}.sig.json").write_text(
            real_gz.with_name(f"{real_gz.name}.sig.json").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        (archive_dir / ".archived_index.json").write_text(
            json.dumps({"id:99": "../outside.jsonl.gz", "id:100": str(outside_gz)}),
            encoding="utf-8",
        )
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "INSERT INTO memory_audit_log (id, ts, tool, args, results_count, latency_ms) "
            "VALUES (99, ?, 'memory_search', '{}', 1, 1.0)",
            (now_ts - 400 * 86400,),
        )
        conn.commit()
        conn.close()
        rep2 = run_telemetry_retention(
            db_path,
            now_ts=now_ts,
            archive_dir=archive_dir,
            signing_key_path=key_path,
            optimize=False,
        )
        # Traversal entry was NOT trusted; a fresh valid archive inside archive_dir was created.
        assert len(rep2["audit_archives_created"]) == 1
        assert Path(rep2["audit_archives_created"][0]).parent == archive_dir

    def test_p0_2_tombstones_survive_two_restores_and_corrupt_db_fails_closed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cron import cron_backup as cb
        from infra.crypto import CryptoError
        from infra.gdpr import gdpr_erase

        kek = os.urandom(32)
        monkeypatch.setenv("MEMORY_MASTER_KEY", kek.hex())
        mem_dir = tmp_path / "mem"
        mem_dir.mkdir()
        db_path = mem_dir / "memory.db"
        backup_dir = mem_dir / "backups"
        _make_full_gdpr_db(db_path)

        md_x = mem_dir / "x.md"
        md_x.write_text("erased secret", encoding="utf-8")
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "INSERT INTO memories (id, content, category, tenant_id, data_subject_sub, source_file, created_at, updated_at) "
            "VALUES ('note-x', 'erased secret', 'notes', 'tenant-a', 'sub-x', ?, datetime('now'), datetime('now'))",
            (str(md_x),),
        )
        conn.commit()
        conn.close()

        b_res = cb.do_backup(backup_dir, db_path=db_path, kek=kek)
        enc_path = Path(b_res["backup_path"])

        # Erase subject on live DB.
        ec = sqlite3.connect(str(db_path))
        gdpr_erase(ec, "admin-1", "sub-x", tenant_id="tenant-a", db_path=db_path)
        ec.close()

        # Restore #1 AND Restore #2 back-to-back — tombstones MUST persist!
        r1 = cb.restore_backup(enc_path, db_path, kek=kek)
        assert r1["tombstones_replayed"] >= 1
        assert r1["memories_deleted"] == 1
        r2 = cb.restore_backup(enc_path, db_path, kek=kek)
        assert r2["tombstones_replayed"] >= 1
        assert r2["memories_deleted"] == 1
        check = sqlite3.connect(str(db_path))
        try:
            assert check.execute("SELECT COUNT(*) FROM memories WHERE id = 'note-x'").fetchone()[0] == 0
            assert check.execute("SELECT COUNT(*) FROM gdpr_erasure_tombstones WHERE tenant_id = 'tenant-a'").fetchone()[0] >= 1
        finally:
            check.close()

        # Symlink target_db_path MUST fail closed.
        sym_dst = tmp_path / "sym.db"
        sym_dst.symlink_to(db_path)
        with pytest.raises(CryptoError, match="symlink"):
            cb.restore_backup(enc_path, sym_dst, kek=kek)

        # Corrupt existing target DB MUST fail closed instead of dropping tombstones.
        corrupt_db = tmp_path / "corrupt.db"
        corrupt_db.write_bytes(b"NOT_A_VALID_SQLITE_DB")
        with pytest.raises(CryptoError, match="failing closed"):
            cb.restore_backup(enc_path, corrupt_db, kek=kek)
        assert corrupt_db.read_bytes() == b"NOT_A_VALID_SQLITE_DB"

    def test_p1_1_floor_clamp_higher_ttl_autocommit_and_watermarks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from infra import telemetry_retention as tr

        db_path = tmp_path / "wm.db"
        archive_dir = tmp_path / "audit-archive"
        key_path = tmp_path / ".gdpr_signing_key"
        now_ts = 1_760_000_000.0

        conn = sqlite3.connect(str(db_path))
        conn.executescript(_FROZEN_M094_AUDIT_DDL)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS audit_chain_watermarks (
                tenant_id TEXT PRIMARY KEY,
                pruned_up_to_seq_no INTEGER NOT NULL,
                pruned_tail_hash TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.executemany(
            "INSERT INTO memory_audit_log (ts, tool, args, tenant_id, seq_no, entry_hash) "
            "VALUES (?, 'memory_search', '{}', 'tenant-a', ?, ?)",
            [
                (now_ts - 400 * 86400, 1, "h1" * 32),
                (now_ts - 390 * 86400, 2, "h2" * 32),
                (now_ts - 10 * 86400, 3, "h3" * 32),
            ],
        )
        conn.commit()
        conn.close()

        # Compliance floor clamp: audit_hot_days=1, audit_retention_days=1 cannot purge 10d or 390d under floor.
        hot, ret, _dl = tr._resolve_policy_days(audit_hot_days=1, audit_retention_days=1)
        assert hot >= 90 and ret >= 90
        # Higher operator TTL (730d) MUST be preserved.
        _, ret_high, _ = tr._resolve_policy_days(
            audit_hot_days=90,
            audit_retention_days=365,
            resolved_audit_ttl_days=730,
        )
        assert ret_high == 730

        # Autocommit caller-owned connection (isolation_level=None) infers db_path,
        # wraps allow_delete=1 in BEGIN IMMEDIATE, and resets on error.
        auto_conn = sqlite3.connect(str(db_path), isolation_level=None)
        try:
            def _boom(*_a: object, **_k: object) -> tuple[int, int, int]:
                raise RuntimeError("boom")

            with monkeypatch.context() as mp:
                mp.setattr(tr, "_delete_archived_audit_rows", _boom)
                with pytest.raises(RuntimeError, match="boom"):
                    tr.run_telemetry_retention(
                        auto_conn,
                        now_ts=now_ts,
                        signing_key_path=key_path,
                        optimize=False,
                    )
            assert auto_conn.execute(
                "SELECT allow_delete FROM audit_retention_control WHERE id = 1"
            ).fetchone()[0] == 0
            assert auto_conn.execute("SELECT COUNT(*) FROM audit_chain_watermarks").fetchone()[0] == 0

            # Successful purge advances watermark atomically to max deleted seq_no=2.
            rep = tr.run_telemetry_retention(
                auto_conn,
                now_ts=now_ts,
                signing_key_path=key_path,
                optimize=False,
            )
            assert rep["total_deleted"] == 2
            wm = auto_conn.execute(
                "SELECT tenant_id, pruned_up_to_seq_no, pruned_tail_hash FROM audit_chain_watermarks"
            ).fetchone()
            assert wm == ("tenant-a", 2, "h2" * 32)
            assert auto_conn.execute(
                "SELECT allow_delete FROM audit_retention_control WHERE id = 1"
            ).fetchone()[0] == 0
        finally:
            auto_conn.close()

        # audit_archive_days expires old cold archives and index entries.
        assert list(archive_dir.glob("*.jsonl.gz"))
        rep_exp = tr.run_telemetry_retention(
            db_path,
            now_ts=now_ts + 20 * 86400,
            archive_dir=archive_dir,
            audit_archive_days=400,
            signing_key_path=key_path,
            optimize=False,
        )
        assert len(rep_exp["audit_archives_expired"]) == 1
        assert not list(archive_dir.glob("*.jsonl.gz"))

    def test_p1_2_primary_backup_regex_and_dp6_expiry_with_journal(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cron import cron_backup as cb

        assert cb._PRIMARY_BACKUP_RE.match("memory-20260101T000000Z-abc123.db.gz.enc")
        assert not cb._PRIMARY_BACKUP_RE.match("memory-20260101T000000Z-abc123.journal.db.gz.enc")
        assert not cb._PRIMARY_BACKUP_RE.match("memory-latest.db.gz.enc")

        kek = os.urandom(32)
        monkeypatch.setenv("MEMORY_MASTER_KEY", kek.hex())
        mem_dir = tmp_path / "mem"
        mem_dir.mkdir()
        db_path = mem_dir / "memory.db"
        backup_dir = mem_dir / "backups"
        _make_full_gdpr_db(db_path)
        jc = sqlite3.connect(str(mem_dir / "journal.db"))
        jc.execute("CREATE TABLE j (id INTEGER PRIMARY KEY)")
        jc.commit()
        jc.close()

        old_res = cb.do_backup(backup_dir, db_path=db_path, kek=kek)
        old_enc = Path(old_res["backup_path"])
        old_ts = time.time() - 40 * 86400
        os.utime(old_enc, (old_ts, old_ts))

        # Running do_backup with retention_days=30 MUST expire old_enc even with <5 backups!
        new_res = cb.do_backup(backup_dir, db_path=db_path, kek=kek, retention_days=30)
        assert not old_enc.exists()
        assert new_res["removed"] == 1
        assert new_res["total_backups"] == 1

    def test_p1_3_purge_auto_saves_skips_legal_holds_and_rejects_traversal(
        self, tmp_path: Path
    ) -> None:
        from background import purge as purge_mod
        from infra._lazy_imports import connection_pool
        from infra.gdpr import place_legal_hold

        db_path = tmp_path / "purge_hold.db"
        _make_full_gdpr_db(db_path)
        outside = tmp_path / "outside.md"
        outside.write_text("do not move", encoding="utf-8")

        conn = sqlite3.connect(str(db_path))
        place_legal_hold(conn, "tenant-a", "sub-held", "litigation", "admin-1", db_path=db_path)
        conn.execute(
            "INSERT INTO memories (id, content, category, tenant_id, data_subject_sub, created_at, updated_at) "
            "VALUES ('sessions/auto-held', 'held', 'auto_save', 'tenant-a', 'sub-held', datetime('now'), datetime('now'))"
        )
        conn.execute(
            "INSERT INTO memories (id, content, category, tenant_id, data_subject_sub, source_file, created_at, updated_at) "
            "VALUES ('sessions/auto-free', 'free', 'auto_save', 'tenant-a', 'sub-free', '../outside.md', datetime('now'), datetime('now'))"
        )
        conn.commit()
        conn.close()

        mem_dir = tmp_path / "mem"
        mem_dir.mkdir()
        with pytest.raises(ValueError):
            purge_mod.purge_auto_saves(tenant_id="bad\x00tenant")
        with (
            patch("background.auto_save.get_db_path", return_value=db_path),
            patch("background.auto_save._get_sessions_dir", return_value=mem_dir / "sessions"),
            patch("background.auto_save._get_memory_dir", return_value=mem_dir),
            patch("infra.audit.enqueue_audit"),
        ):
            res = purge_mod.purge_auto_saves(tenant_id="tenant-a")
        connection_pool.close(str(db_path))

        assert res["deleted"] == 1
        assert res["skipped_legal_hold"] == 1
        assert outside.exists()
        check = sqlite3.connect(str(db_path))
        try:
            assert check.execute("SELECT deleted_at FROM memories WHERE id = 'sessions/auto-held'").fetchone()[0] is None
            assert check.execute("SELECT deleted_at FROM memories WHERE id = 'sessions/auto-free'").fetchone()[0] is not None
        finally:
            check.close()

    def test_p2_and_nits_policy_hash_drift_validate_and_log_mode(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cron import cron_backup_validate as cbv
        from cron import cron_policy_hash_status as cph
        from infra import config_drift_audit as cda
        from mcp_surface import mcp_maintenance_policy_hash as mph

        # mcp_maintenance_policy_hash: reject NaN/Inf and unify agent_id cache key lookup.
        nan_err = mph.policy_hash_status(peer_timeout_s=float("nan"))
        inf_err = mph.policy_hash_status(cache_ttl_s=float("inf"))
        assert "Error" in nan_err and "finite" in nan_err
        assert "Error" in inf_err and "finite" in inf_err

        class _FakeSync:
            def status(self):
                return {"peers": [{"name": "peer-one", "url": "http://127.0.0.1:9001", "agent_id": "aid-1"}]}

        cached_map = {"aid-1": {"status": "ok", "policy_hash": "deadbeef", "fetched_at": time.time()}}
        fake_sync_mod = type("sync", (), {"SyncManager": _FakeSync})()
        with (
            patch.dict(sys.modules, {"sync": fake_sync_mod}),
            patch.object(mph, "load_peer_cache", return_value=cached_map),
            patch.object(mph, "persist_peer_cache"),
            patch.object(mph, "filter_stale_entries", return_value=(cached_map, {})),
            patch.object(mph, "fetch_all_peer_hashes", side_effect=AssertionError("should hit cache")),
        ):
            out = json.loads(mph.policy_hash_status())
        assert out["summary"]["pending"] == 0
        assert out["summary"]["divergent"] == 1

        # config_drift_audit: >64 KiB tail line preserves hash chain; symlink rejected; canonical lock path.
        audit_file = tmp_path / "config_drift_audit.jsonl"
        big_ev = cda.AuditEvent(
            timestamp=1000.0,
            scope="dev",
            decision="warn",
            tier="compliance",
            flag="BIG",
            mode="warn",
            reason="R" * 80_000,
        )
        cda.append_audit_event(big_ev, str(audit_file))
        cda.append_audit_event(
            cda.AuditEvent(timestamp=1001.0, scope="dev", decision="warn", tier="compliance", flag="NEXT", mode="warn"),
            str(audit_file),
        )
        assert (tmp_path / "config_drift_audit.jsonl.lock").exists()
        assert cda.verify_drift_audit_chain(str(audit_file))["valid"] is True
        sym_audit = tmp_path / "sym_drift.jsonl"
        sym_audit.symlink_to(audit_file)
        assert cda.verify_drift_audit_chain(str(sym_audit))["valid"] is False

        # cron_policy_hash_status: 0o600 log mode.
        log_file = tmp_path / "fleet-policy-hash.log"
        monkeypatch.setattr(cph, "acquire_lock_or_exit", lambda *_a, **_k: None)
        monkeypatch.setattr(cph, "_log_path", lambda: log_file)
        with (
            patch("mcp_surface.mcp_maintenance.memory_maintenance", return_value=json.dumps({"summary": {}})),
            patch.object(sys, "argv", ["cron_policy_hash_status.py"]),
        ):
            assert cph.main() == 0
        assert stat.S_IMODE(log_file.stat().st_mode) == 0o600

        # cron_backup_validate: failing check names appear in alert detail.
        alerts: list[tuple] = []
        fake_fail = {
            "valid": False,
            "backup_path": str(tmp_path / "b.db.gz.enc"),
            "checks": [{"check": "tables_exist", "pass": False, "detail": "missing=['audit_retention_control']"}],
            "rpo_met": True,
        }
        monkeypatch.setattr(cbv, "acquire_lock_or_exit", lambda *_a, **_k: None)
        with (
            patch.object(cbv, "find_and_validate_latest", return_value=fake_fail),
            patch("infra.alert.alert", side_effect=lambda *a, **k: alerts.append(a)),
            patch.object(sys, "argv", ["cron_backup_validate.py"]),
        ):
            assert cbv.main() == 1
        assert any("tables_exist" in str(a) for a in alerts)

    def test_nit_11_and_13_live_archive_protection_and_m094_watermarks(self, tmp_path: Path) -> None:
        from cron import cron_backup_validate as cbv
        from infra import telemetry_retention as tr

        # #13: schema-94 backup missing audit_chain_watermarks fails table validation.
        assert "audit_chain_watermarks" in cbv._M094_TABLES
        b_db = tmp_path / "m94_missing_wm.db"
        _make_full_gdpr_db(b_db)
        c_b = sqlite3.connect(str(b_db))
        try:
            c_b.execute("DROP TABLE audit_chain_watermarks")
            c_b.commit()
        finally:
            c_b.close()
        gz_path = tmp_path / "memory-20261230.db.gz"
        with open(b_db, "rb") as fin, gzip.open(gz_path, "wb") as fout:
            fout.write(fin.read())
        v_res = cbv.validate_backup(gz_path)
        assert v_res["valid"] is False
        tbl_chk = next(c for c in v_res["checks"] if c["check"] == "tables_exist")
        assert tbl_chk["pass"] is False
        assert "audit_chain_watermarks" in tbl_chk["detail"]

        # #11: expired archive for purged row expires even while a 120d live hot row stays protected.
        db = tmp_path / "ret.db"
        arch_dir = tmp_path / "archives"
        key_path = tmp_path / ".gdpr_signing_key"
        _make_full_gdpr_db(db)
        base_ts = 1_800_000_000.0
        old_ts = base_ts - 400 * 86400
        live_ts = base_ts - 120 * 86400
        conn = sqlite3.connect(str(db))
        try:
            conn.execute(
                "INSERT INTO memory_audit_log (ts, tool, latency_ms, tenant_id) VALUES (?, 'old_ev', 1.0, 'default')",
                (old_ts,),
            )
            conn.commit()
            _, created_old, _ = tr._archive_audit_rows(
                conn, hot_cutoff=base_ts - 90 * 86400, archive_dir=arch_dir, signing_key_path=key_path
            )
            assert len(created_old) == 1
            old_arch = Path(created_old[0])
            old_mtime = base_ts - 500 * 86400
            os.utime(old_arch, (old_mtime, old_mtime))
            os.utime(Path(f"{old_arch}.sig.json"), (old_mtime, old_mtime))
            conn.execute("UPDATE audit_retention_control SET allow_delete = 1 WHERE id = 1")
            conn.execute("DELETE FROM memory_audit_log WHERE tool = 'old_ev'")
            conn.execute("UPDATE audit_retention_control SET allow_delete = 0 WHERE id = 1")
            conn.execute(
                "INSERT INTO memory_audit_log (ts, tool, latency_ms, tenant_id) VALUES (?, 'live_ev', 1.0, 'default')",
                (live_ts,),
            )
            conn.commit()
        finally:
            conn.close()

        tr.run_telemetry_retention(
            db,
            now_ts=base_ts,
            archive_dir=arch_dir,
            signing_key_path=key_path,
            optimize=False,
        )
        assert not old_arch.exists(), "expired archive for already-purged row must expire"
        remaining_gz = list(arch_dir.glob("*.jsonl.gz"))
        assert len(remaining_gz) == 1, "archive backing live 120d row must stay protected"
