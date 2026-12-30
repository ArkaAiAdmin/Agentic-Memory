#!/usr/bin/env python3
"""10WH AM W7-A tests: Migration 090 non-partial FK indexes.

Verifies:
  1. SQL files satisfy Rule 19 (strictly additive, non-partial CREATE INDEX IF NOT EXISTS,
     matching DROP INDEX IF EXISTS in .down.sql).
  2. Forward migration (89->90), idempotency, rollback (90->89), re-apply, and row
     preservation all pass.
  3. Zero unindexed FOREIGN KEY columns remain in the v90 schema (every FK column has a
     non-partial index whose leading column matches the FK column).
  4. With PRAGMA foreign_keys = ON, EXPLAIN QUERY PLAN DELETE FROM <parent> WHERE id = ?
     for memories, kg_facts, belief_assertions, sessions, decision_threads, and
     shared_tasks shows zero SCAN lines on any table and uses the new indexes.
  5. FK enforcement remains active and bulk INSERT overhead stays bounded.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import time
from pathlib import Path

import pytest

PROJ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJ))

from infra import db_migrations, migration_runner
from infra.migration_runner import SCHEMA_VERSION, migrate_down, run_migrations

EXPECTED_FK_INDEXES: dict[str, tuple[str, str]] = {
    "idx_belief_assertions_superseded_by": ("belief_assertions", "superseded_by"),
    "idx_belief_assertions_supersedes": ("belief_assertions", "supersedes"),
    "idx_belief_review_queue_belief_id": ("belief_review_queue", "belief_id"),
    "idx_decision_threads_superseded_by": ("decision_threads", "superseded_by"),
    "idx_kg_facts_supersedes": ("kg_facts", "supersedes"),
    "idx_session_compaction_log_summary_note_id": (
        "session_compaction_log",
        "summary_note_id",
    ),
    "idx_sessions_summary_note_id": ("sessions", "summary_note_id"),
    "idx_sessions_parent_session_id": ("sessions", "parent_session_id"),
    "idx_shared_tasks_depends_on": ("shared_tasks", "depends_on"),
    "idx_thread_events_memory_id": ("thread_events", "memory_id"),
    "idx_thread_events_session_id": ("thread_events", "session_id"),
}

EXPECTED_091_FK_INDEXES: dict[str, tuple[str, str]] = {
    "idx_shared_memories_source_note_id": ("shared_memories", "source_note_id"),
}

ALL_EXPECTED_FK_INDEXES: dict[str, tuple[str, str]] = {
    **EXPECTED_FK_INDEXES,
    **EXPECTED_091_FK_INDEXES,
}

# SHA256 of merged origin/main migrations/090_fk_indexes.sql (commit ff7cbb17).
ORIGIN_MAIN_090_SHA256 = (
    "130442c0db1eb6a0a675be42690d6b9a7f7b8218fc30f6d176ad7e64d784b76c"
)

TARGET_TABLES = (
    "belief_assertions",
    "belief_review_queue",
    "decision_threads",
    "kg_facts",
    "session_compaction_log",
    "sessions",
    "shared_memories",
    "shared_tasks",
    "thread_events",
)


def _get_schema_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT version FROM schema_version WHERE id=1").fetchone()
    return int(row[0]) if row else 0


def _get_indexes(conn: sqlite3.Connection) -> dict[str, str]:
    return {
        row[0]: (row[1] or "")
        for row in conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='index'"
        ).fetchall()
    }


def _find_unindexed_fks(conn: sqlite3.Connection) -> list[tuple[str, str, str, str]]:
    tables = [
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    ]
    missing: list[tuple[str, str, str, str]] = []
    for tbl in tables:
        fks = conn.execute(f"PRAGMA foreign_key_list('{tbl}')").fetchall()
        if not fks:
            continue
        leading_nonpartial: set[str] = set()
        for idx_row in conn.execute(f"PRAGMA index_list('{tbl}')").fetchall():
            idx_name = idx_row[1]
            is_partial = bool(idx_row[4]) if len(idx_row) > 4 else False
            if is_partial:
                continue
            cols = [
                c[2]
                for c in conn.execute(f"PRAGMA index_info('{idx_name}')").fetchall()
            ]
            if cols and cols[0] is not None:
                leading_nonpartial.add(cols[0])
        for fk in fks:
            ref_tbl, from_col, to_col = fk[2], fk[3], fk[4]
            if from_col not in leading_nonpartial:
                missing.append((tbl, from_col, ref_tbl, to_col))
    return missing


def _seed_fk_graph(conn: sqlite3.Connection, n: int = 200) -> None:
    now = 1700000000.0
    conn.executemany(
        "INSERT INTO memories "
        "(id, content, source_file, created_at, updated_at, observed_at, tenant_id) "
        "VALUES (?, ?, ?, '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', "
        "'2026-12-01T00:00:00Z', 'default')",
        [(f"m/{i}", f"body {i}", f"m/{i}.md") for i in range(n)],
    )
    conn.executemany(
        "INSERT INTO kg_facts "
        "(id, subject, predicate, object, confidence, first_seen, last_seen, "
        "source_memory, supersedes, tenant_id) "
        "VALUES (?, ?, 'p', 'o', 0.9, ?, ?, ?, ?, 'default')",
        [
            (i, f"s{i}", now, now, f"m/{i - 1}", i - 1 if i > 1 else None)
            for i in range(1, n + 1)
        ],
    )
    conn.executemany(
        "UPDATE kg_facts SET superseded_by = ? WHERE id = ?",
        [(i + 1, i) for i in range(1, n)],
    )
    conn.executemany(
        "INSERT INTO belief_assertions "
        "(id, fact_id, memory_id, belief_status, confidence, epistemic_source, "
        "rationale, created_at, updated_at, supersedes, superseded_by, tenant_id) "
        "VALUES (?, ?, ?, 'active', 0.8, 'agent', 'r', ?, ?, ?, NULL, 'default')",
        [
            (
                i,
                i,
                f"m/{i - 1}",
                now,
                now,
                i - 1 if i > 1 else None,
            )
            for i in range(1, n + 1)
        ],
    )
    conn.executemany(
        "UPDATE belief_assertions SET superseded_by = ? WHERE id = ?",
        [(i + 1, i) for i in range(1, n)],
    )
    conn.executemany(
        "INSERT INTO belief_review_queue "
        "(belief_id, reason, status, created_at, tenant_id) "
        "VALUES (?, 'stale', 'pending', ?, 'default')",
        [(i, now) for i in range(1, n + 1)],
    )
    conn.executemany(
        "INSERT INTO sessions "
        "(id, agent_id, project_root, started_at, status, parent_session_id, "
        "summary_note_id, tenant_id) "
        "VALUES (?, 'agent-a', '/tmp/proj', ?, 'ended', ?, ?, 'default')",
        [
            (
                f"s-{i}",
                f"2026-12-01T00:00:{i % 60:02d}Z",
                f"s-{i - 1}" if i > 0 else None,
                f"m/{i}",
            )
            for i in range(n)
        ],
    )
    conn.executemany(
        "INSERT INTO session_compaction_log "
        "(id, session_id, compacted_at, summary_note_id, recovered_note_ids, tenant_id) "
        "VALUES (?, ?, ?, ?, '[]', 'default')",
        [(f"c-{i}", f"s-{i}", f"2026-12-01T00:00:{i % 60:02d}Z", f"m/{i}") for i in range(n)],
    )
    conn.executemany(
        "INSERT INTO decision_threads "
        "(id, session_id, title, status, created_at, superseded_by, tenant_id) "
        "VALUES (?, ?, ?, 'open', ?, ?, 'default')",
        [
            (
                f"dt-{i}",
                f"s-{i}",
                f"topic-{i}",
                f"2026-12-01T00:00:{i % 60:02d}Z",
                f"dt-{i - 1}" if i > 0 else None,
            )
            for i in range(n)
        ],
    )
    conn.executemany(
        "INSERT INTO thread_events "
        "(id, thread_id, session_id, seq, event_type, content, memory_id, created_at, tenant_id) "
        "VALUES (?, ?, ?, ?, 'claim', ?, ?, ?, 'default')",
        [
            (
                f"te-{i}",
                f"dt-{i}",
                f"s-{i}",
                1,
                f"event-{i}",
                f"m/{i}",
                f"2026-12-01T00:00:{i % 60:02d}Z",
            )
            for i in range(n)
        ],
    )
    conn.executemany(
        "INSERT INTO shared_memories "
        "(id, agent_id, content, shared_at, source_note_id, tenant_id) "
        "VALUES (?, 'agent-a', ?, ?, ?, 'default')",
        [(f"sm-{i}", f"shared {i}", now + i, f"m/{i}") for i in range(n)],
    )
    conn.executemany(
        "INSERT INTO shared_tasks "
        "(id, project_id, task_type, description, status, created_by, created_at, updated_at, depends_on, tenant_id) "
        "VALUES (?, 'proj-a', 'work', ?, 'pending', 'agent-a', ?, ?, ?, 'default')",
        [
            (i, f"task-{i}", now + i, now + i, i - 1 if i > 1 else None)
            for i in range(1, n + 1)
        ],
    )
    conn.commit()


class TestMigration090FKIndexes:
    def test_loaded_modules_from_worktree(self) -> None:
        assert Path(migration_runner.__file__).resolve().parent.parent == PROJ

    def test_schema_version_at_least_91(self) -> None:
        assert SCHEMA_VERSION >= 91

    def test_migration_090_unchanged_from_origin_main_and_rule_19(self) -> None:
        mig_090 = PROJ / "migrations" / "090_fk_indexes.sql"
        mig_090_down = PROJ / "migrations" / "090_fk_indexes.down.sql"
        assert hashlib.sha256(mig_090.read_bytes()).hexdigest() == ORIGIN_MAIN_090_SHA256

        up_sql = mig_090.read_text(encoding="utf-8")
        down_sql = mig_090_down.read_text(encoding="utf-8")
        upper_up = up_sql.upper()
        for forbidden in ("DROP TABLE", "DELETE FROM", "ALTER TABLE", "TRUNCATE "):
            assert forbidden not in upper_up
        assert upper_up.count("CREATE INDEX IF NOT EXISTS") == len(EXPECTED_FK_INDEXES)
        assert "idx_shared_memories_source_note_id" not in up_sql
        assert "idx_shared_memories_source_note_id" not in down_sql

        up_stmts = migration_runner._parse_sql_file(mig_090)
        assert len(up_stmts) == len(EXPECTED_FK_INDEXES)
        for stmt in up_stmts:
            assert " WHERE " not in stmt.upper(), (
                f"FK index must be non-partial: {stmt!r}"
            )

        for idx, (tbl, col) in EXPECTED_FK_INDEXES.items():
            assert "idx_" in idx
            assert idx in up_sql
            assert f"ON {tbl}({col})" in up_sql
            assert f"DROP INDEX IF EXISTS {idx};" in down_sql

        assert down_sql.upper().count("DROP INDEX IF EXISTS") == len(
            EXPECTED_FK_INDEXES
        )

    def test_migration_091_sql_files_rule_19_and_non_partial(self) -> None:
        mig_091 = PROJ / "migrations" / "091_shared_memories_fk_index.sql"
        mig_091_down = PROJ / "migrations" / "091_shared_memories_fk_index.down.sql"
        up_sql = mig_091.read_text(encoding="utf-8")
        down_sql = mig_091_down.read_text(encoding="utf-8")
        upper_up = up_sql.upper()
        for forbidden in (
            "DROP TABLE",
            "DELETE FROM",
            "TRUNCATE ",
            "DROP COLUMN",
            "RENAME ",
        ):
            assert forbidden not in upper_up
        assert upper_up.count("CREATE INDEX IF NOT EXISTS") == len(
            EXPECTED_091_FK_INDEXES
        )

        up_stmts = migration_runner._parse_sql_file(mig_091)
        assert len(up_stmts) == 2
        assert up_stmts[0] == "ALTER TABLE shared_memories ADD COLUMN source_note_id TEXT"
        idx_stmts = [
            s for s in up_stmts if s.upper().startswith("CREATE INDEX IF NOT EXISTS")
        ]
        assert len(idx_stmts) == len(EXPECTED_091_FK_INDEXES)
        for stmt in idx_stmts:
            assert " WHERE " not in stmt.upper(), (
                f"FK index must be non-partial: {stmt!r}"
            )

        for idx, (tbl, col) in EXPECTED_091_FK_INDEXES.items():
            assert idx in up_sql
            assert f"ON {tbl}({col})" in up_sql
            assert f"DROP INDEX IF EXISTS {idx};" in down_sql

        assert down_sql.upper().count("DROP INDEX IF EXISTS") == len(
            EXPECTED_091_FK_INDEXES
        )

    def test_forward_rollback_reapply_idempotency_and_row_preservation(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            run_migrations(conn)
            assert _get_schema_version(conn) == SCHEMA_VERSION
            indexes = _get_indexes(conn)
            for idx in ALL_EXPECTED_FK_INDEXES:
                assert idx in indexes, f"missing index {idx}"
                assert " WHERE " not in indexes[idx].upper(), (
                    f"index {idx} must be non-partial: {indexes[idx]!r}"
                )

            _seed_fk_graph(conn, n=50)
            counts_before = {
                tbl: conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
                for tbl in TARGET_TABLES
            }

            # Roll back 91 -> 90: only 091's index drops; all 11 of 090 remain
            migrate_down(conn, 90)
            assert _get_schema_version(conn) == 90
            after_down_90 = _get_indexes(conn)
            for idx in EXPECTED_091_FK_INDEXES:
                assert idx not in after_down_90, f"index {idx} survived rollback to 90"
            for idx in EXPECTED_FK_INDEXES:
                assert idx in after_down_90, f"index {idx} dropped on rollback to 90"

            # Roll back 90 -> 89 and confirm all 11 FK indexes are dropped
            migrate_down(conn, 89)
            assert _get_schema_version(conn) == 89
            after_down = _get_indexes(conn)
            for idx in ALL_EXPECTED_FK_INDEXES:
                assert idx not in after_down, f"index {idx} survived rollback"

            # Re-apply 89 -> SCHEMA_VERSION
            run_migrations(conn)
            assert _get_schema_version(conn) == SCHEMA_VERSION
            after_reapply = _get_indexes(conn)
            for idx in ALL_EXPECTED_FK_INDEXES:
                assert idx in after_reapply, f"index {idx} missing after reapply"

            # Second run is a clean idempotent no-op
            run_migrations(conn)
            assert _get_schema_version(conn) == SCHEMA_VERSION

            # Direct raw SQL idempotency checks (IF NOT EXISTS / IF EXISTS)
            for up_name, down_name, expected in (
                (
                    "090_fk_indexes.sql",
                    "090_fk_indexes.down.sql",
                    EXPECTED_FK_INDEXES,
                ),
                (
                    "091_shared_memories_fk_index.sql",
                    "091_shared_memories_fk_index.down.sql",
                    EXPECTED_091_FK_INDEXES,
                ),
            ):
                up_path = PROJ / "migrations" / up_name
                down_path = PROJ / "migrations" / down_name
                for stmt in migration_runner._parse_sql_file(down_path):
                    conn.execute(stmt)
                assert not (set(expected) & set(_get_indexes(conn)))
                for stmt in migration_runner._parse_sql_file(up_path):
                    add_col = migration_runner._ADD_COLUMN_RE.match(stmt)
                    if add_col and migration_runner._column_exists(
                        conn, add_col.group(1), add_col.group(2)
                    ):
                        continue
                    conn.execute(stmt)
                for stmt in migration_runner._parse_sql_file(up_path):
                    add_col = migration_runner._ADD_COLUMN_RE.match(stmt)
                    if add_col and migration_runner._column_exists(
                        conn, add_col.group(1), add_col.group(2)
                    ):
                        continue
                    conn.execute(stmt)
                final_indexes = _get_indexes(conn)
                for idx in expected:
                    assert idx in final_indexes

            counts_after = {
                tbl: conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
                for tbl in TARGET_TABLES
            }
            assert counts_after == counts_before
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        finally:
            conn.close()

    def test_v90_to_v91_upgrade_via_run_schema_setup(self) -> None:
        """Simulated v90 DB with origin/main's 090 checksum upgrades cleanly to v91."""
        conn = sqlite3.connect(":memory:")
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            db_migrations.run_schema_setup(conn)
            row = conn.execute(
                "SELECT checksums FROM schema_version WHERE id=1"
            ).fetchone()
            checksums = json.loads(row[0])
            checksums.pop("91", None)
            checksums["90"] = ORIGIN_MAIN_090_SHA256
            conn.execute("DROP INDEX IF EXISTS idx_shared_memories_source_note_id")
            conn.execute(
                "UPDATE schema_version SET version = 90, checksums = ? WHERE id = 1",
                (json.dumps(checksums),),
            )
            conn.commit()

            assert _get_schema_version(conn) == 90
            assert "idx_shared_memories_source_note_id" not in _get_indexes(conn)

            # Must NOT raise checksum RuntimeError and must apply migration 091.
            db_migrations.run_schema_setup(conn)

            assert _get_schema_version(conn) == SCHEMA_VERSION
            indexes = _get_indexes(conn)
            assert "idx_shared_memories_source_note_id" in indexes
            assert " WHERE " not in indexes["idx_shared_memories_source_note_id"].upper()
            assert _find_unindexed_fks(conn) == []

            upgraded_checksums = json.loads(
                conn.execute(
                    "SELECT checksums FROM schema_version WHERE id=1"
                ).fetchone()[0]
            )
            assert upgraded_checksums["90"] == ORIGIN_MAIN_090_SHA256
            assert "91" in upgraded_checksums

            # Subsequent startup call is a clean no-op.
            db_migrations.run_schema_setup(conn)
            assert _get_schema_version(conn) == SCHEMA_VERSION
        finally:
            conn.close()

    def test_zero_unindexed_fk_columns_in_v90_schema(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            run_migrations(conn)
            missing = _find_unindexed_fks(conn)
            assert missing == [], f"Found unindexed FK columns: {missing}"
        finally:
            conn.close()

    @pytest.mark.parametrize("run_analyze", [False, True])
    def test_eqp_delete_parent_zero_scans_on_fk_children(
        self, run_analyze: bool
    ) -> None:
        conn = sqlite3.connect(":memory:")
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            db_migrations.run_schema_setup(conn)
            _seed_fk_graph(conn, n=200)
            if run_analyze:
                conn.execute("ANALYZE")

            cases = [
                (
                    "memories",
                    "m/1",
                    (
                        "idx_session_compaction_log_summary_note_id",
                        "idx_shared_memories_source_note_id",
                        "idx_thread_events_memory_id",
                        "idx_sessions_summary_note_id",
                    ),
                ),
                (
                    "kg_facts",
                    1,
                    ("idx_kg_facts_supersedes",),
                ),
                (
                    "belief_assertions",
                    1,
                    (
                        "idx_belief_assertions_superseded_by",
                        "idx_belief_assertions_supersedes",
                        "idx_belief_review_queue_belief_id",
                    ),
                ),
                (
                    "sessions",
                    "s-1",
                    (
                        "idx_thread_events_session_id",
                        "idx_sessions_parent_session_id",
                    ),
                ),
                (
                    "decision_threads",
                    "dt-1",
                    ("idx_decision_threads_superseded_by",),
                ),
                (
                    "shared_tasks",
                    1,
                    ("idx_shared_tasks_depends_on",),
                ),
            ]

            for parent, pk_val, expected_idxs in cases:
                eqp_rows = conn.execute(
                    f"EXPLAIN QUERY PLAN DELETE FROM {parent} WHERE id = ?",
                    (pk_val,),
                ).fetchall()
                details = [str(r[3]) for r in eqp_rows]
                plan = " | ".join(details)
                scans = [d for d in details if d.startswith("SCAN ")]
                assert scans == [], (
                    f"DELETE FROM {parent} (analyze={run_analyze}) had SCANs: "
                    f"{scans} | full plan: {plan}"
                )
                for idx in expected_idxs:
                    assert idx in plan, (
                        f"DELETE FROM {parent} (analyze={run_analyze}) did not use "
                        f"{idx}: {plan}"
                    )
        finally:
            conn.close()

    def test_fk_enforcement_and_insert_overhead_sanity(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            run_migrations(conn)
            _seed_fk_graph(conn, n=50)

            # FK constraint still actively enforced on indexed child column
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO belief_review_queue "
                    "(belief_id, reason, status, created_at, tenant_id) "
                    "VALUES (999999, 'bad', 'pending', 1700000000.0, 'default')"
                )

            # Sanity check insert throughput with all 12 FK indexes maintained
            t0 = time.perf_counter()
            conn.executemany(
                "INSERT INTO thread_events "
                "(id, thread_id, session_id, seq, event_type, content, memory_id, created_at, tenant_id) "
                "VALUES (?, 'dt-0', 's-0', ?, 'claim', 'bench', 'm/0', '2026-12-01T00:00:00Z', 'default')",
                [(f"te-bench-{i}", i + 10) for i in range(500)],
            )
            conn.commit()
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            assert elapsed_ms < 2000.0, f"500 inserts took {elapsed_ms:.1f}ms"
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        finally:
            conn.close()

    def test_run_schema_setup_zero_unindexed_fks_and_legacy_rebuild_indexes(
        self,
    ) -> None:
        conn = sqlite3.connect(":memory:")
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            db_migrations.run_schema_setup(conn)
            assert "idx_shared_memories_source_note_id" in _get_indexes(conn)
            assert _find_unindexed_fks(conn) == []

            _seed_fk_graph(conn, n=10)
            # Simulate a legacy kg_facts table lacking the source_memory FK so
            # _migrate_add_fk_constraints executes its rebuild path.
            conn.execute("PRAGMA foreign_keys = OFF")
            cols = [
                r[1] for r in conn.execute("PRAGMA table_info(kg_facts)").fetchall()
            ]
            col_list = ", ".join(cols)
            conn.execute("CREATE TABLE kg_facts_tmp AS SELECT * FROM kg_facts")
            conn.execute("DROP TABLE kg_facts")
            conn.execute(
                "CREATE TABLE kg_facts ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "subject TEXT NOT NULL, predicate TEXT NOT NULL, object TEXT NOT NULL, "
                "confidence REAL DEFAULT 1.0, locked INTEGER DEFAULT 0, "
                "first_seen REAL, last_seen REAL, mention_count INTEGER DEFAULT 1, "
                "source_memory TEXT, context TEXT, "
                "subject_entity_id INTEGER, object_entity_id INTEGER, "
                "event_time REAL, event_time_granularity TEXT, transaction_time REAL, "
                "valid_at REAL, invalid_at REAL, superseded_by INTEGER, supersedes INTEGER, "
                "contradiction_score REAL DEFAULT 0.0, invalidation_reason TEXT, "
                "belief_status TEXT DEFAULT 'active', epistemic_source TEXT DEFAULT 'agent', "
                "asserting_agent_id TEXT, evidence_chain TEXT, embedding BLOB, "
                "fact_type TEXT DEFAULT 'observation', is_entailed BOOLEAN DEFAULT 0, "
                "tenant_id TEXT NOT NULL DEFAULT 'default', "
                "UNIQUE(subject, predicate, object))"
            )
            conn.execute(
                f"INSERT INTO kg_facts ({col_list}) SELECT {col_list} FROM kg_facts_tmp"
            )
            conn.execute("DROP TABLE kg_facts_tmp")

            db_migrations._migrate_add_fk_constraints(conn)
            conn.execute("PRAGMA foreign_keys = ON")

            rebuilt_idxs = _get_indexes(conn)
            expected_kg_fact_idxs = {
                "idx_kg_facts_tenant",
                "idx_kg_facts_active_conf_mentions",
                "idx_kg_facts_source_memory",
                "idx_kg_facts_txn_time",
                "idx_kg_facts_invalid_at",
                "idx_kg_facts_tenant_conf_active",
                "idx_kg_facts_supersedes",
            }
            missing_kg = sorted(expected_kg_fact_idxs - set(rebuilt_idxs))
            assert missing_kg == [], (
                f"kg_facts rebuild dropped indexes: {missing_kg}"
            )
            trigger_row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='kg_facts_fts_au'"
            ).fetchone()
            assert trigger_row is not None
            assert (
                "AFTER UPDATE OF id, subject, predicate, object, context ON kg_facts"
                in trigger_row[0]
            ), f"kg_facts_fts_au trigger lost column scope: {trigger_row[0]!r}"
            assert _find_unindexed_fks(conn) == []
            assert conn.execute("SELECT COUNT(*) FROM kg_facts").fetchone()[0] == 10
        finally:
            conn.close()
