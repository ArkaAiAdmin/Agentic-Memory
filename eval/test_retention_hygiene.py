"""Option 1 Wave 3 Lane 3A: retention config, TTL precedence, compliance floor,
answer_rerank_cache pruning, sibling journal maintenance, and WAL/auto_vacuum hygiene.

All tests run strictly against temporary databases (Rule 8).
"""

from __future__ import annotations

import json
import sqlite3
import sys
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


_MEMORIES_DDL = """
CREATE TABLE memories (
    id TEXT PRIMARY KEY,
    content TEXT NOT NULL DEFAULT '',
    source_file TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

_RERANK_CACHE_DDL = """
CREATE TABLE answer_rerank_cache (
    memory_id   TEXT NOT NULL,
    query_hash  TEXT NOT NULL,
    score       REAL NOT NULL,
    snippet     TEXT NOT NULL,
    created_at  REAL NOT NULL DEFAULT (unixepoch()),
    UNIQUE (memory_id, query_hash)
);
"""

_AUDIT_LOG_DDL = """
CREATE TABLE memory_audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    tool TEXT NOT NULL,
    args TEXT,
    results_count INTEGER,
    top1_id TEXT,
    latency_ms REAL NOT NULL,
    error TEXT
);
"""


def _create_journal(journal_path: Path) -> None:
    conn = sqlite3.connect(str(journal_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """
        CREATE TABLE write_journal (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            status TEXT NOT NULL DEFAULT 'pending',
            processed_at TEXT
        )
        """
    )
    conn.executemany(
        "INSERT INTO write_journal (status, processed_at) VALUES (?, ?)",
        [
            ("applied", "2020-01-01 00:00:00"),
            ("applied", "2020-01-02 00:00:00"),
            ("applied", "2999-01-01 00:00:00"),
            ("pending", None),
            ("failed", "2020-01-01 00:00:00"),
        ],
    )
    conn.commit()
    conn.close()


class TestRetentionConfigAndAlignment:
    def test_repo_toml_and_dataclass_defaults_match_g1(self) -> None:
        from infra import config as cfg_mod

        toml_data = tomllib.loads((REPO_ROOT / "memory.toml").read_text(encoding="utf-8"))
        ret_toml = toml_data["retention"]
        assert ret_toml == {
            "cron_runs_days": 14,
            "search_phase_stats_days": 14,
            "memory_events_days": 14,
            "answer_rerank_cache_days": 7,
            "memory_ctr_feedback_days": 30,
            "memory_search_interaction_days": 30,
            "user_access_log_days": 30,
            "user_profile_access_log_days": 30,
            "task_queue_days": 1,
            "saga_log_days": 1,
            "journal_applied_days": 7,
            "memory_audit_log_days": 90,
            "audit_log_min_days": 90,
            "memory_revision_log_days": 90,
            "audit_hot_days": 90,
            "audit_retention_days": 365,
            "audit_archive_days": 365,
            "dead_letter_days": 90,
            "audit_max_bytes": 50_331_648,
            "backup_retention_days": 30,
        }
        assert toml_data["search"]["ctr_data_window_days"] == 30
        assert toml_data["user_profile"]["window_days"] == 30

        cfg = cfg_mod.MemoryConfig()
        assert cfg.search.ctr_data_window_days == 30
        assert cfg.user_profile.ctr_data_window_days == 30
        assert cfg.user_profile.window_days == 30
        assert cfg.retention.cron_runs_days == 14
        assert cfg.retention.answer_rerank_cache_days == 7
        assert cfg.retention.task_queue_days == 1
        assert cfg.retention.saga_log_days == 1
        assert cfg.retention.journal_applied_days == 7
        assert cfg.retention.memory_audit_log_days == 90
        assert cfg.retention.audit_log_min_days == 90
        assert cfg.retention.audit_hot_days == 90
        assert cfg.retention.audit_retention_days == 365
        assert cfg.retention.audit_archive_days == 365
        assert cfg.retention.dead_letter_days == 90
        assert cfg.retention.audit_max_bytes == 50_331_648
        assert cfg.retention.backup_retention_days == 30

        built = cfg_mod._build_config_from_toml(toml_data)
        assert built.retention.cron_runs_days == 14
        assert built.retention.memory_revision_log_days == 90
        assert built.retention.audit_hot_days == 90
        assert built.retention.audit_retention_days == 365
        assert built.retention.audit_archive_days == 365
        assert built.retention.dead_letter_days == 90
        assert built.retention.audit_max_bytes == 50_331_648
        assert built.retention.backup_retention_days == 30
        assert built.search.ctr_data_window_days == 30
        assert built.user_profile.ctr_data_window_days == 30
        assert built.user_profile.window_days == 30

    def test_default_ttls_cover_eleven_tables_with_g1_values(self) -> None:
        from infra.telemetry_retention import DEFAULT_TTLS

        assert len(DEFAULT_TTLS) == 11
        assert DEFAULT_TTLS == {
            "cron_runs": 14,
            "memory_ctr_feedback": 30,
            "memory_search_interaction": 30,
            "search_phase_stats": 14,
            "user_access_log": 30,
            "task_queue": 1,
            "memory_events": 14,
            "answer_rerank_cache": 7,
            "memory_audit_log": 90,
            "memory_revision_log": 90,
            "kg_extraction_stats": 30,
        }


class TestTTLPrecedenceAndComplianceFloor:
    def test_ttl_precedence_arg_over_env_over_config_over_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from infra import config as cfg_mod
        from infra import telemetry_retention as tr

        monkeypatch.delenv("MEMORY_TTL_CRON_RUNS_DAYS", raising=False)
        monkeypatch.setattr(tr, "_get_retention_config", lambda: None)
        assert tr._resolve_ttls()["cron_runs"] == 14

        custom_ret = cfg_mod.RetentionConfig(cron_runs_days=21)
        monkeypatch.setattr(tr, "_get_retention_config", lambda: custom_ret)
        assert tr._resolve_ttls()["cron_runs"] == 21

        monkeypatch.setenv("MEMORY_TTL_CRON_RUNS_DAYS", "11")
        assert tr._resolve_ttls()["cron_runs"] == 11

        assert tr._resolve_ttls({"cron_runs": 5})["cron_runs"] == 5

    def test_audit_log_compliance_floor_blocks_all_sources_unless_overridden(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        from infra import config as cfg_mod
        from infra import telemetry_retention as tr

        caplog.set_level("WARNING")
        low_ret = cfg_mod.RetentionConfig(memory_audit_log_days=15, audit_log_min_days=90)
        monkeypatch.setattr(tr, "_get_retention_config", lambda: low_ret)
        assert tr._resolve_ttls()["memory_audit_log"] == 90

        monkeypatch.setenv("MEMORY_TTL_MEMORY_AUDIT_LOG_DAYS", "10")
        assert tr._resolve_ttls()["memory_audit_log"] == 90

        assert tr._resolve_ttls({"memory_audit_log": 7})["memory_audit_log"] == 90
        assert "compliance floor" in caplog.text.lower()

        # Higher configured floor is respected.
        strict_ret = cfg_mod.RetentionConfig(memory_audit_log_days=90, audit_log_min_days=120)
        monkeypatch.setattr(tr, "_get_retention_config", lambda: strict_ret)
        assert tr._resolve_ttls({"memory_audit_log": 90})["memory_audit_log"] == 120

        # Explicit override allows pruning below the floor.
        assert (
            tr._resolve_ttls({"memory_audit_log": 10}, allow_audit_floor_override=True)[
                "memory_audit_log"
            ]
            == 10
        )

        # End-to-end DB protection check (DP-4(A): 90d hot / 365d signed cold archive).
        monkeypatch.setattr(tr, "_get_retention_config", lambda: low_ret)
        db_path = tmp_path / "audit.db"
        now_ts = 1_760_000_000.0
        conn = sqlite3.connect(str(db_path))
        conn.executescript(_AUDIT_LOG_DDL)
        conn.executemany(
            "INSERT INTO memory_audit_log (ts, tool, args, results_count, latency_ms) "
            "VALUES (?, 'memory_search', '{}', 1, 5.0)",
            [
                (now_ts - 400 * 86400,),  # >365d -> archived & deleted
                (now_ts - 120 * 86400,),  # 90..365d -> archived, kept in DB
                (now_ts - 45 * 86400,),   # <90d -> kept unless overridden
                (now_ts - 2 * 86400,),    # fresh -> kept
            ],
        )
        conn.commit()
        conn.close()

        rep_default = tr.run_telemetry_retention(
            db_path, ttls={"memory_audit_log": 10}, now_ts=now_ts, optimize=False
        )
        assert rep_default["tables"]["memory_audit_log"]["ttl_days"] == 365
        assert rep_default["tables"]["memory_audit_log"]["hot_days"] == 90
        assert rep_default["tables"]["memory_audit_log"]["archived"] == 2
        assert rep_default["tables"]["memory_audit_log"]["deleted"] == 1

        rep_override = tr.run_telemetry_retention(
            db_path,
            ttls={"memory_audit_log": 10},
            allow_audit_floor_override=True,
            now_ts=now_ts,
            optimize=False,
        )
        assert rep_override["tables"]["memory_audit_log"]["ttl_days"] == 10
        assert rep_override["tables"]["memory_audit_log"]["deleted"] == 2


class TestAnswerRerankCacheRetention:
    def test_prunes_aged_and_orphan_rows_with_dry_run_and_rollup(self, tmp_path: Path) -> None:
        from infra.telemetry_retention import run_telemetry_retention

        db_path = tmp_path / "rerank.db"
        now_ts = 1_760_000_000.0
        conn = sqlite3.connect(str(db_path))
        conn.executescript(_MEMORIES_DDL + _RERANK_CACHE_DDL)
        conn.execute("INSERT INTO memories (id, content, source_file) VALUES ('m/live', 'hi', 'm/live.md')")
        conn.executemany(
            "INSERT INTO answer_rerank_cache (memory_id, query_hash, score, snippet, created_at) "
            "VALUES (?, ?, 0.5, 'snip', ?)",
            [
                ("m/live", "q_keep", now_ts - 2 * 86400),
                ("m/live", "q_aged", now_ts - 10 * 86400),
                ("m/orphan", "q_orphan_fresh", now_ts - 1 * 86400),
                ("m/orphan", "q_orphan_aged", now_ts - 12 * 86400),
            ],
        )
        conn.commit()
        conn.close()

        dry = run_telemetry_retention(db_path, dry_run=True, now_ts=now_ts, optimize=False)
        assert dry["tables"]["answer_rerank_cache"]["ttl_days"] == 7
        assert dry["tables"]["answer_rerank_cache"]["eligible"] == 3
        assert dry["tables"]["answer_rerank_cache"]["deleted"] == 0

        res = run_telemetry_retention(db_path, dry_run=False, batch_size=2, now_ts=now_ts, optimize=False)
        assert res["tables"]["answer_rerank_cache"]["deleted"] == 3
        assert res["tables"]["answer_rerank_cache"]["batches"] == 2

        check = sqlite3.connect(str(db_path))
        remaining = check.execute("SELECT memory_id, query_hash FROM answer_rerank_cache").fetchall()
        rollup_sum = check.execute(
            "SELECT SUM(total_count) FROM telemetry_daily_rollup WHERE source_table='answer_rerank_cache'"
        ).fetchone()[0]
        check.close()
        assert remaining == [("m/live", "q_keep")]
        assert rollup_sum == 3

    def test_missing_table_and_missing_memories_safety(self, tmp_path: Path) -> None:
        from infra.telemetry_retention import run_telemetry_retention

        empty_db = tmp_path / "empty.db"
        sqlite3.connect(str(empty_db)).close()
        rep_missing = run_telemetry_retention(empty_db, optimize=False)
        assert rep_missing["tables"]["answer_rerank_cache"]["skipped"] == "table_missing"

        # When memories table is absent, only age-TTL pruning runs (fresh rows kept).
        no_mem_db = tmp_path / "no_mem.db"
        now_ts = 1_760_000_000.0
        conn = sqlite3.connect(str(no_mem_db))
        conn.executescript(_RERANK_CACHE_DDL)
        conn.executemany(
            "INSERT INTO answer_rerank_cache (memory_id, query_hash, score, snippet, created_at) "
            "VALUES (?, ?, 0.5, 'snip', ?)",
            [
                ("m/x", "q_fresh", now_ts - 1 * 86400),
                ("m/x", "q_old", now_ts - 10 * 86400),
            ],
        )
        conn.commit()
        conn.close()

        rep = run_telemetry_retention(no_mem_db, now_ts=now_ts, optimize=False)
        assert rep["tables"]["answer_rerank_cache"]["eligible"] == 1
        assert rep["tables"]["answer_rerank_cache"]["deleted"] == 1


class TestCronLogRetentionAndJournalMaintenance:
    def test_auto_vacuum_zero_warning_in_telemetry_retention(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        from infra.telemetry_retention import run_telemetry_retention

        caplog.set_level("WARNING")
        db_path = tmp_path / "av0.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA auto_vacuum = NONE")
        conn.executescript(_AUDIT_LOG_DDL)
        conn.commit()
        conn.close()

        rep = run_telemetry_retention(db_path, incremental_vacuum_pages=100, optimize=False)
        assert rep["auto_vacuum_mode"] == 0
        assert rep["incremental_vacuum"] is False
        assert "PRAGMA auto_vacuum = INCREMENTAL; VACUUM;" in rep["auto_vacuum_warning"]
        assert "auto_vacuum=0" in caplog.text

    def test_sibling_journal_dry_run_apply_and_missing(self, tmp_path: Path) -> None:
        from cron.cron_log_retention import maintain_sibling_journal

        db_path = tmp_path / "memory.db"
        sqlite3.connect(str(db_path)).close()

        missing = maintain_sibling_journal(db_path, dry_run=False)
        assert missing["present"] is False
        assert missing["purged"] == 0

        journal_path = tmp_path / "journal.db"
        _create_journal(journal_path)

        dry = maintain_sibling_journal(db_path, max_age_days=7, dry_run=True)
        assert dry["present"] is True
        assert dry["eligible"] == 2
        assert dry["purged"] == 0

        live = maintain_sibling_journal(db_path, max_age_days=7, dry_run=False)
        assert live["purged"] == 2
        assert live["checkpointed"] is True

        check = sqlite3.connect(str(journal_path))
        rows = sorted(check.execute("SELECT status, processed_at FROM write_journal").fetchall())
        check.close()
        assert rows == [
            ("applied", "2999-01-01 00:00:00"),
            ("failed", "2020-01-01 00:00:00"),
            ("pending", None),
        ]

    def test_cli_enforces_audit_floor_and_reports_auto_vacuum_warning(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cron import cron_log_retention as clr

        db_path = tmp_path / "memory.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA auto_vacuum = NONE")
        conn.executescript(_AUDIT_LOG_DDL)
        conn.commit()
        conn.close()
        _create_journal(tmp_path / "journal.db")
        monkeypatch.setattr(clr, "acquire_lock_or_exit", lambda *_a, **_kw: None)

        rc_dry = clr.main(
            ["--dry-run", "--db-path", str(db_path), "--ttl", "memory_audit_log=10"]
        )
        assert rc_dry == 0
        out_dry = capsys.readouterr()
        assert "clamped to compliance floor 90d" in out_dry.err
        json_start = out_dry.out.index("{")
        payload = json.loads(out_dry.out[json_start:])
        assert payload["tables"]["memory_audit_log"]["ttl_days"] == 365
        assert payload["tables"]["memory_audit_log"]["hot_days"] == 90
        assert payload["journal"]["eligible"] == 2
        assert payload["journal"]["purged"] == 0

        rc_override = clr.main(
            [
                "--dry-run",
                "--db-path",
                str(db_path),
                "--ttl",
                "memory_audit_log=10",
                "--allow-audit-floor-override",
            ]
        )
        assert rc_override == 0
        out_ov = capsys.readouterr()
        payload_ov = json.loads(out_ov.out[out_ov.out.index("{") :])
        assert payload_ov["tables"]["memory_audit_log"]["ttl_days"] == 10

        rc_live = clr.main(["--db-path", str(db_path)])
        assert rc_live == 0
        out_live = capsys.readouterr()
        assert "PRAGMA auto_vacuum=0" in out_live.err
        assert "journal purged=2" in out_live.out

    def test_prune_ephemeral_tables_uses_config_retention_defaults(
        self, tmp_path: Path
    ) -> None:
        from cron.cron_log_retention import prune_ephemeral_tables
        from infra.migration_runner import run_migrations

        db_path = tmp_path / "eph.db"
        conn = sqlite3.connect(str(db_path))
        run_migrations(conn)
        now_ts = 1_760_000_000.0
        conn.execute(
            "INSERT INTO memories (id, content, source_file) VALUES ('m/1', 'c', 'm/1.md')"
        )
        conn.executemany(
            "INSERT INTO user_profile_access_log (note_id, source, category, tags, accessed_at) "
            "VALUES ('m/1', 'search', 'lessons', '[]', ?)",
            [(now_ts - 31 * 86400,), (now_ts - 10 * 86400,)],
        )
        conn.executemany(
            "INSERT INTO task_queue (task_type, payload, status, completed_at, created_at) "
            "VALUES ('embed', '{}', ?, datetime(?, 'unixepoch'), datetime(?, 'unixepoch'))",
            [
                ("completed", now_ts - 25 * 3600, now_ts - 25 * 3600),
                ("completed", now_ts - 12 * 3600, now_ts - 12 * 3600),
                ("pending", None, now_ts - 48 * 3600),
            ],
        )
        conn.executemany(
            "INSERT INTO saga_log (saga_id, saga_name, step_idx, step_name, status, ts) "
            "VALUES (?, 'save', 0, 'step', ?, ?)",
            [
                ("s-done-old", "intent", now_ts - 25 * 3600),
                ("s-done-old", "done", now_ts - 25 * 3600),
                ("s-open-old", "intent", now_ts - 25 * 3600),
                ("s-done-new", "intent", now_ts - 5 * 3600),
                ("s-done-new", "done", now_ts - 5 * 3600),
            ],
        )
        conn.commit()
        conn.close()

        stats = prune_ephemeral_tables(db_path, now_ts=now_ts)
        assert stats["user_profile_access_log"] == {"eligible": 1, "deleted": 1}
        assert stats["task_queue_24h"] == {"eligible": 1, "deleted": 1}
        assert stats["saga_log_done_24h"] == {"eligible": 2, "deleted": 2}

    def test_main_task_queue_rollup_ttl_override_and_no_dry_run_double_count(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from cron import cron_log_retention as clr
        from infra.migration_runner import run_migrations

        db_path = tmp_path / "tq.db"
        conn = sqlite3.connect(str(db_path))
        run_migrations(conn)
        conn.executemany(
            "INSERT INTO task_queue (task_type, payload, status, completed_at, created_at) "
            "VALUES ('embed', '{}', ?, datetime('now', ?), datetime('now', ?))",
            [
                ("completed", "-20 days", "-20 days"),
                ("failed", "-5 days", "-5 days"),
                ("completed", "-6 hours", "-6 hours"),
                ("pending", "-30 days", "-30 days"),
            ],
        )
        conn.commit()
        conn.close()
        monkeypatch.setattr(clr, "acquire_lock_or_exit", lambda *_a, **_kw: None)

        # Dry-run: task_queue counted solely under tables.task_queue (never ephemeral).
        rc_dry = clr.main(["--dry-run", "--db-path", str(db_path)])
        assert rc_dry == 0
        out_dry = capsys.readouterr().out
        payload = json.loads(out_dry[out_dry.index("{") :])
        assert payload["tables"]["task_queue"]["ttl_days"] == 1
        assert payload["tables"]["task_queue"]["eligible"] == 2
        assert "task_queue_24h" not in payload["ephemeral"]

        # --ttl task_queue=14: keeps 5d-old row, deletes 20d-old row, writes rollup.
        rc_ov = clr.main(
            ["--db-path", str(db_path), "--ttl", "task_queue=14"]
        )
        assert rc_ov == 0
        capsys.readouterr()

        check = sqlite3.connect(str(db_path))
        remaining = check.execute(
            "SELECT status FROM task_queue ORDER BY id"
        ).fetchall()
        rollup_cnt = check.execute(
            "SELECT SUM(total_count) FROM telemetry_daily_rollup WHERE source_table='task_queue'"
        ).fetchone()[0]
        check.close()
        assert remaining == [("failed",), ("completed",), ("pending",)]
        assert rollup_cnt == 1

        # Default 1d run rolls up and deletes the remaining 5d-old failed row.
        rc_def = clr.main(["--db-path", str(db_path)])
        assert rc_def == 0
        capsys.readouterr()

        check = sqlite3.connect(str(db_path))
        remaining_after = check.execute(
            "SELECT status FROM task_queue ORDER BY id"
        ).fetchall()
        rollup_after = check.execute(
            "SELECT SUM(total_count) FROM telemetry_daily_rollup WHERE source_table='task_queue'"
        ).fetchone()[0]
        check.close()
        assert remaining_after == [("completed",), ("pending",)]
        assert rollup_after == 2

    def test_dry_run_is_strictly_read_only_on_non_wal_dbs_and_restores_query_only(
        self, tmp_path: Path
    ) -> None:
        from cron.cron_log_retention import (
            maintain_sibling_journal,
            prune_ephemeral_tables,
        )
        from infra.telemetry_retention import run_telemetry_retention

        db_path = tmp_path / "memory.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.executescript(_AUDIT_LOG_DDL)
        conn.commit()
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
        conn.close()

        journal_path = tmp_path / "journal.db"
        jconn = sqlite3.connect(str(journal_path))
        jconn.execute("PRAGMA journal_mode=DELETE")
        jconn.execute(
            "CREATE TABLE write_journal (id INTEGER PRIMARY KEY, status TEXT, processed_at TEXT)"
        )
        jconn.execute(
            "INSERT INTO write_journal (status, processed_at) VALUES ('applied', '2020-01-01 00:00:00')"
        )
        jconn.commit()
        assert jconn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
        jconn.close()

        db_bytes_before = db_path.read_bytes()
        db_mtime_before = db_path.stat().st_mtime_ns
        j_bytes_before = journal_path.read_bytes()
        j_mtime_before = journal_path.stat().st_mtime_ns

        run_telemetry_retention(db_path, dry_run=True, optimize=True)
        prune_ephemeral_tables(db_path, dry_run=True)
        j_rep = maintain_sibling_journal(db_path, dry_run=True)
        assert j_rep["eligible"] == 1

        assert db_path.read_bytes() == db_bytes_before
        assert db_path.stat().st_mtime_ns == db_mtime_before
        assert journal_path.read_bytes() == j_bytes_before
        assert journal_path.stat().st_mtime_ns == j_mtime_before
        assert not (tmp_path / "memory.db-wal").exists()
        assert not (tmp_path / "memory.db-shm").exists()
        assert not (tmp_path / "journal.db-wal").exists()
        assert not (tmp_path / "journal.db-shm").exists()

        chk = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
        assert chk.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
        chk.close()
        jchk = sqlite3.connect(f"{journal_path.resolve().as_uri()}?mode=ro", uri=True)
        assert jchk.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
        jchk.close()

        # Caller-owned connection preserves PRAGMA query_only state across dry_run.
        owned = sqlite3.connect(str(db_path))
        owned.execute("PRAGMA query_only=OFF")
        run_telemetry_retention(owned, dry_run=True)
        assert owned.execute("PRAGMA query_only").fetchone()[0] == 0
        prune_ephemeral_tables(owned, dry_run=True)
        assert owned.execute("PRAGMA query_only").fetchone()[0] == 0
        owned.execute("PRAGMA query_only=ON")
        run_telemetry_retention(owned, dry_run=True)
        assert owned.execute("PRAGMA query_only").fetchone()[0] == 1
        prune_ephemeral_tables(owned, dry_run=True)
        assert owned.execute("PRAGMA query_only").fetchone()[0] == 1
        owned.close()

    def test_journal_and_ephemeral_age_validation_and_config_clamping(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cron import cron_log_retention as clr
        from infra import config as cfg_mod

        db_path = tmp_path / "memory.db"
        sqlite3.connect(str(db_path)).close()
        _create_journal(tmp_path / "journal.db")

        # Negative/zero config value is clamped to 1 day.
        monkeypatch.setattr(
            clr,
            "_get_retention_config",
            lambda: cfg_mod.RetentionConfig(journal_applied_days=-7),
        )
        rep = clr.maintain_sibling_journal(db_path, dry_run=True)
        assert rep["max_age_days"] == 1
        assert rep["eligible"] == 2

        for bad in (0, -7, True, False):
            with pytest.raises(ValueError, match="max_age_days"):
                clr.maintain_sibling_journal(db_path, max_age_days=bad, dry_run=True)
            with pytest.raises(ValueError, match="task_queue_hours"):
                clr.prune_ephemeral_tables(db_path, task_queue_hours=bad, dry_run=True)
            with pytest.raises(ValueError, match="saga_log_hours"):
                clr.prune_ephemeral_tables(db_path, saga_log_hours=bad, dry_run=True)
            with pytest.raises(ValueError, match="user_profile_days"):
                clr.prune_ephemeral_tables(db_path, user_profile_days=bad, dry_run=True)

    def test_main_surfaces_journal_error_as_nonzero_and_keeps_checkpoint_error_nonfatal(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from cron import cron_log_retention as clr

        db_path = tmp_path / "memory.db"
        sqlite3.connect(str(db_path)).close()
        monkeypatch.setattr(clr, "acquire_lock_or_exit", lambda *_a, **_kw: None)

        monkeypatch.setattr(
            clr,
            "maintain_sibling_journal",
            lambda *_a, **_kw: {
                "present": True,
                "eligible": 0,
                "purged": 0,
                "checkpointed": False,
                "error": "database is locked",
            },
        )
        rc_err = clr.main(["--db-path", str(db_path)])
        out_err = capsys.readouterr()
        assert rc_err == 1
        assert "Journal retention error: database is locked" in out_err.err

        monkeypatch.setattr(
            clr,
            "maintain_sibling_journal",
            lambda *_a, **_kw: {
                "present": True,
                "eligible": 1,
                "purged": 1,
                "checkpointed": False,
                "checkpoint_error": "busy",
            },
        )
        rc_ckpt = clr.main(["--db-path", str(db_path)])
        capsys.readouterr()
        assert rc_ckpt == 0

    def test_env_nonpositive_warns_and_floor_clamp_warns_for_env_and_config(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from cron import cron_log_retention as clr
        from infra import config as cfg_mod
        from infra import telemetry_retention as tr

        caplog.set_level("WARNING")
        for bad_env in ("0", "-5"):
            monkeypatch.setenv("MEMORY_TTL_CRON_RUNS_DAYS", bad_env)
            assert tr._resolve_ttls()["cron_runs"] == 14
        assert "Ignoring non-positive MEMORY_TTL_CRON_RUNS_DAYS='0'" in caplog.text
        assert "Ignoring non-positive MEMORY_TTL_CRON_RUNS_DAYS='-5'" in caplog.text
        monkeypatch.delenv("MEMORY_TTL_CRON_RUNS_DAYS", raising=False)

        db_path = tmp_path / "memory.db"
        conn = sqlite3.connect(str(db_path))
        conn.executescript(_AUDIT_LOG_DDL)
        conn.commit()
        conn.close()
        monkeypatch.setattr(clr, "acquire_lock_or_exit", lambda *_a, **_kw: None)

        # Env-sourced below-floor audit TTL -> warning printed on stderr & recorded in report.
        monkeypatch.setenv("MEMORY_TTL_MEMORY_AUDIT_LOG_DAYS", "12")
        rc_env = clr.main(["--dry-run", "--db-path", str(db_path)])
        assert rc_env == 0
        out_env = capsys.readouterr()
        assert "WARNING: memory_audit_log TTL 12d clamped to compliance floor 90d" in out_env.err
        payload_env = json.loads(out_env.out[out_env.out.index("{") :])
        assert payload_env["audit_floor_clamped"] == {
            "requested_days": 12,
            "effective_days": 90,
        }
        monkeypatch.delenv("MEMORY_TTL_MEMORY_AUDIT_LOG_DAYS", raising=False)

        # Config-sourced below-floor audit TTL -> same stderr warning & report field.
        monkeypatch.setattr(
            tr,
            "_get_retention_config",
            lambda: cfg_mod.RetentionConfig(memory_audit_log_days=30, audit_log_min_days=90),
        )
        rc_cfg = clr.main(["--dry-run", "--db-path", str(db_path)])
        assert rc_cfg == 0
        out_cfg = capsys.readouterr()
        assert "WARNING: memory_audit_log TTL 30d clamped to compliance floor 90d" in out_cfg.err
        payload_cfg = json.loads(out_cfg.out[out_cfg.out.index("{") :])
        assert payload_cfg["audit_floor_clamped"] == {
            "requested_days": 30,
            "effective_days": 90,
        }
