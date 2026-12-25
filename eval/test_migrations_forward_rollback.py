#!/usr/bin/env python3
"""L82: Migration forward/rollback tests.

Verifies that each migration (000-082):
  1. Applies cleanly on a fresh DB (and legacy pre-000 / altered v81 DBs)
  2. Creates expected tables and columns matching Rust v5 schema parity
  3. Preserves seeded rows across migration and rollback (Rule 19)
  4. Rolls back cleanly via .down.sql files with zero orphan tables
"""

from __future__ import annotations

import shutil
import sqlite3
import sys
from pathlib import Path

import pytest

PROJ = Path(__file__).parent.parent
sys.path.insert(0, str(PROJ))

from infra.migration_runner import (
    SCHEMA_VERSION,
    run_migrations,
    migrate_down,
)

# ---------------------------------------------------------------------------
# Table-per-migration mapping: which tables each migration creates (or
# renames into existence).  Migrations that only add columns or indexes
# are listed with an empty table list.
# ---------------------------------------------------------------------------
TABLES_BY_MIGRATION: dict[int, list[str]] = {
    0: ["memories", "kg_entities", "kg_edges", "kg_facts"],
    1: ["schema_version"],
    2: ["memory_embeddings"],
    3: ["memory_audit_log"],
    4: ["memory_vec_idx", "memory_vec_keys"],
    5: ["memory_chunks"],
    6: [],  # check constraints + indexes only
    7: ["memory_skills"],
    8: ["sync_log"],
    9: [],  # FK fix only
    10: [],  # index only
    11: [],  # index only
    12: ["kg_extraction_stats"],
    13: ["memory_field_crdt"],
    14: ["arc_ghosts", "arc_stats"],
    15: ["drift_alarms"],
    16: ["concept_drift"],
    17: [],  # recreates kg_edges + backlinks (existing tables)
    18: [],  # adds columns to kg_facts
    19: [],  # FK fix only
    20: [],  # FTS5 virtual table + triggers
    21: ["kg_entity_crdt", "kg_edge_crdt"],
    22: ["sessions", "decision_threads", "thread_events", "session_compaction_log"],
    23: [],  # column additions
    24: ["memory_chunk_embeddings", "memory_chunk_vec_idx", "memory_chunk_vec_keys"],
    25: [],  # column additions
    26: ["belief_assertions"],
    27: ["memory_revision_log"],
    28: ["entailment_chains"],
    29: ["graph_snapshots"],
    30: [],  # adds columns to kg_entities
    31: ["memory_events"],
    32: [],  # scoped outbox trigger
    33: [],  # column additions
    34: [],  # column additions
    35: [],  # adds columns to shared_memories
    36: [],  # adds column to memory_vec_idx
    37: ["cron_runs"],
    38: [],  # adds columns to kg_entities
    39: [],  # column additions
    40: ["belief_review_queue"],
    41: [],  # constraint change on kg_entities
    42: [],  # recreates memories table
    43: ["principals", "principal_identities"],
    44: [],  # recreates memory_audit_log
    45: ["roles", "role_bindings", "policies", "acl_overrides", "principal_roles_audit"],
    46: [],  # seed data only
    47: ["idem_token_key", "sso_idp_cache"],
    48: [],  # recreates principal_identities
    49: ["gdpr_requests"],
    50: [],  # adds columns to kg_entities + kg_facts
    51: [],  # adds column to memory_field_crdt
    52: [],  # backfill data only
    53: [],  # column additions
    54: [],  # column additions
    55: [],  # column additions
    56: [],  # column additions
    57: ["memory_search_interaction", "memory_query_type_stats", "memory_temporal_priors"],
    58: ["colbert_tokens"],
    59: ["splade_tokens"],
    60: [],  # index + trigger
    61: [],  # recreates memory_ctr_feedback
    62: [],  # adds column to memories
    63: ["cron_task_timeouts"],
    64: [],  # column additions
    65: ["kg_entity_crdt_append", "kg_edge_crdt_append"],
    66: [],  # adds columns to kg_*_crdt tables
    67: ["kg_entity_redirect"],
    68: ["saga_audit_log"],
    69: ["shared_tasks", "project_state", "agent_messages", "file_locks"],
    70: ["coordination_audit", "agent_heartbeats"],
    71: ["agent_registry_crdt"],
    72: ["system_locks"],
    73: [],  # bookkeeping / checksum re-write
    74: [],  # recreates destroyed indexes (additive only)
    75: [],  # file_locks lock_version and tenant_id
    76: [],  # add missing columns
    77: [],  # saga_log indexes
    78: [],  # end_to_end tenant scoping
    79: ["ui_state_inventory"],
    80: [],  # belief_review tenancy indexes
    81: [],  # ui_state_inventory tenancy column and index
    82: [],  # IDE schema parity (belief_assertions + memory_skills)
    83: [],  # drop redundant indexes + add covering/partial/expression indexes
}

# Column checks: for migrations that add specific columns, verify a
# representative one.  Format: {migration_num: (table, column)}.
COLUMN_CHECKS: dict[int, tuple[str, str]] = {
    18: ("kg_facts", "event_time"),
    30: ("kg_entities", "community_id"),
    49: ("gdpr_requests", "id"),
    62: ("memories", "data_subject_sub"),
    81: ("ui_state_inventory", "tenant_id"),
    82: ("belief_assertions", "superseded_by"),
}


def _get_tables(conn: sqlite3.Connection) -> set[str]:
    """Return the set of user tables in the database."""
    return {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }


def _get_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    """Return the set of column names for a table."""
    try:
        return {
            r[1]
            for r in conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
    except sqlite3.OperationalError:
        return set()


def _get_schema_version(conn: sqlite3.Connection) -> int:
    """Read the current schema version."""
    row = conn.execute("SELECT version FROM schema_version WHERE id=1").fetchone()
    return row[0] if row else 0


def _get_table_info(conn: sqlite3.Connection, table: str) -> dict[str, tuple[str, int, str | None]]:
    """Return {col_name: (type, notnull, dflt_value)} for a table."""
    return {
        r[1]: (r[2].upper(), int(r[3]), r[4])
        for r in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }


def _seed_core_rows(conn: sqlite3.Connection) -> None:
    """Seed representative rows across core tables for Rule 19 data-loss checks."""
    conn.execute(
        "INSERT INTO memories (id, content, source_file, tags, created_at, updated_at, observed_at, tenant_id) "
        "VALUES ('seed/m1', 'Seed memory content', 'seed/m1.md', '[\"seed\"]', "
        "'2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', 'tenant-a')"
    )
    conn.execute(
        "INSERT INTO kg_entities (id, name, entity_type, mentions, created_at, updated_at, fingerprint, tenant_id) "
        "VALUES (101, 'SeedAlpha', 'service', 2, '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', 'fp-seed-alpha', 'tenant-a'), "
        "(102, 'SeedBeta', 'db', 1, '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', 'fp-seed-beta', 'tenant-a')"
    )
    conn.execute(
        "INSERT INTO kg_edges (id, source_id, target_id, relation, weight, created_at, tenant_id) "
        "VALUES (201, 101, 102, 'uses', 1.0, '2026-12-01T00:00:00Z', 'tenant-a')"
    )
    conn.execute(
        "INSERT INTO kg_facts (id, subject, predicate, object, confidence, first_seen, last_seen, source_memory, tenant_id) "
        "VALUES (301, 'SeedAlpha', 'uses', 'SQLite', 0.9, 1700000000.0, 1700000000.0, 'seed/m1', 'tenant-a'), "
        "(302, 'SeedAlpha', 'uses', 'WAL', 1.0, 1700000001.0, 1700000001.0, 'seed/m1', 'tenant-a')"
    )
    conn.execute(
        "INSERT INTO belief_assertions "
        "(id, fact_id, memory_id, belief_status, confidence, epistemic_source, rationale, created_at, updated_at, tenant_id) "
        "VALUES (401, 301, 'seed/m1', 'deprecated', 0.7, 'agent', 'old belief', 1700000000.0, 1700000000.0, 'tenant-a'), "
        "(402, 302, 'seed/m1', 'active', 0.95, 'user', 'current belief', 1700000001.0, 1700000001.0, 'tenant-a')"
    )
    conn.execute(
        "INSERT INTO memory_skills "
        "(id, name, source_memory_id, topic, description, triggers, steps, content_hash, created_at, updated_at, tenant_id) "
        "VALUES (501, 'seed-skill', 'seed/m1', 'sqlite', 'WAL skill', '[\"wal\"]', '[\"enable wal\"]', "
        "'hash-501', 1700000000.0, 1700000000.0, 'tenant-a')"
    )
    conn.execute(
        "INSERT INTO shared_memories (id, agent_id, content, category, tags, shared_at, source_note_id, tenant_id) "
        "VALUES ('sh-1', 'agent-a', 'shared note', 'lessons', '[]', 1700000000.0, 'seed/m1', 'tenant-a')"
    )
    conn.execute(
        "INSERT INTO memory_ctr_feedback (query_id, id, returned_at, clicked_at, source) "
        "VALUES ('q-1', 'seed/m1', 1700000000.0, 1700000005.0, 'fts')"
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def migrated_template_db(tmp_path_factory) -> Path:
    """Apply all migrations once per module so individual tests copy a snapshot."""
    db_path = tmp_path_factory.mktemp("migrations_tpl") / "template.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        run_migrations(conn)
        assert _get_schema_version(conn) == SCHEMA_VERSION
    finally:
        conn.close()
    return db_path


@pytest.fixture(scope="module")
def migrated_conn(migrated_template_db: Path):
    """Read-only-style shared connection over a migrated DB (stepped forward once)."""
    conn = sqlite3.connect(str(migrated_template_db))
    conn.execute("PRAGMA foreign_keys=ON")
    yield conn
    conn.close()


@pytest.fixture
def migrated_db_copy(migrated_template_db: Path, tmp_path: Path):
    """Fast per-test copy of the fully migrated DB."""
    db_path = tmp_path / "test_migrations.db"
    shutil.copy2(migrated_template_db, db_path)
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys=ON")
    yield conn, db_path
    conn.close()


@pytest.fixture
def fresh_db(tmp_path: Path):
    """Create a fresh empty SQLite database with PRAGMA foreign_keys ON."""
    db_path = tmp_path / "test_fresh.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys=ON")
    yield conn, db_path
    conn.close()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestMigrationsForward:
    """Verify full forward migration state (migrated once per module)."""

    def test_run_all_migrations_forward(self, migrated_conn):
        """All migrations 000-083 apply cleanly on a fresh DB."""
        version = _get_schema_version(migrated_conn)
        assert SCHEMA_VERSION == 83
        assert version == SCHEMA_VERSION, (
            f"Expected schema_version={SCHEMA_VERSION} after full forward, got {version}"
        )

    @pytest.mark.parametrize(
        "migration_num,expected_tables",
        [
            (num, tbls)
            for num, tbls in sorted(TABLES_BY_MIGRATION.items())
            if tbls
        ],
        ids=[f"M{num:03d}" for num, tbls in sorted(TABLES_BY_MIGRATION.items()) if tbls],
    )
    def test_migration_creates_expected_tables(self, migrated_conn, migration_num, expected_tables):
        """After applying migrations through current, expected tables exist."""
        actual_tables = _get_tables(migrated_conn)
        for table in expected_tables:
            if table.endswith("_new") or table.endswith("_backup_019"):
                continue
            assert table in actual_tables, (
                f"Migration {migration_num:03d} should create table '{table}', "
                f"but it's missing. Found: {sorted(actual_tables)}"
            )

    @pytest.mark.parametrize(
        "migration_num,table,column",
        [
            (num, t, c)
            for num, (t, c) in COLUMN_CHECKS.items()
        ],
        ids=[f"M{num:03d}_{t}.{c}" for num, (t, c) in COLUMN_CHECKS.items()],
    )
    def test_migration_adds_expected_column(self, migrated_conn, migration_num, table, column):
        """After applying migration N, expected column exists."""
        columns = _get_columns(migrated_conn, table)
        assert column in columns, (
            f"Migration {migration_num:03d} should add column '{column}' to "
            f"'{table}', but columns are: {sorted(columns)}"
        )

    def test_rust_v5_schema_parity(self, migrated_conn):
        """Migration 082 aligns belief_assertions and memory_skills with Rust v5 schema."""
        ba_info = _get_table_info(migrated_conn, "belief_assertions")
        assert ba_info["content"][0] == "TEXT"
        assert ba_info["pinned"][0] == "INTEGER"
        assert ba_info["pinned"][1] == 1
        assert ba_info["pinned"][2] == "0"
        assert ba_info["superseded_by"][0] == "INTEGER"
        assert ba_info["supersedes"][0] == "INTEGER"

        ba_fks = {
            row[3]: (row[2], row[4], row[6])
            for row in migrated_conn.execute("PRAGMA foreign_key_list(belief_assertions)").fetchall()
        }
        assert ba_fks.get("superseded_by") == ("belief_assertions", "id", "SET NULL")
        assert ba_fks.get("supersedes") == ("belief_assertions", "id", "SET NULL")

        skill_info = _get_table_info(migrated_conn, "memory_skills")
        assert skill_info["epistemic_source"][0] == "TEXT"
        assert skill_info["epistemic_source"][1] == 1
        assert skill_info["epistemic_source"][2] == "'agent'"
        assert skill_info["fitness_score"][0] == "REAL"
        assert skill_info["tenant_id"][0] == "TEXT"
        assert skill_info["tenant_id"][1] == 1

    def test_schema_version_after_full_forward(self, migrated_conn):
        """schema_version equals SCHEMA_VERSION after all migrations."""
        assert _get_schema_version(migrated_conn) == SCHEMA_VERSION

    def test_no_pending_migrations_after_full_forward(self, migrated_db_copy):
        """Running run_migrations twice is idempotent (no-op second time)."""
        conn, _ = migrated_db_copy
        run_migrations(conn)
        assert _get_schema_version(conn) == SCHEMA_VERSION

    def test_migration_082_upgrades_legacy_text_superseded_by_without_data_loss(self, migrated_db_copy):
        """Rule 19: upgrading an already-altered v81 DB preserves rows and casts valid IDs to INTEGER."""
        conn, _ = migrated_db_copy
        migrate_down(conn, target_version=81)
        assert _get_schema_version(conn) == 81

        # Simulate legacy runtime ALTER TABLE columns from pre-082 belief_lifecycle.py.
        conn.execute("ALTER TABLE belief_assertions ADD COLUMN pinned INTEGER DEFAULT 0")
        conn.execute("ALTER TABLE belief_assertions ADD COLUMN superseded_by TEXT")
        conn.execute("ALTER TABLE belief_assertions ADD COLUMN content TEXT")
        conn.execute("ALTER TABLE belief_assertions ADD COLUMN source_sessions TEXT")
        conn.execute(
            "INSERT INTO memories (id, content, source_file, created_at, updated_at, observed_at, tenant_id) "
            "VALUES ('leg/m1', 'legacy note', 'leg/m1.md', '2026-12-01T00:00:00Z', "
            "'2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', 'default')"
        )
        conn.execute(
            "INSERT INTO kg_facts (id, subject, predicate, object, tenant_id) VALUES "
            "(1, 'A', 'p', '1', 'default'), (2, 'A', 'p', '2', 'default'), "
            "(3, 'A', 'p', '3', 'default'), (4, 'A', 'p', '4', 'default')"
        )
        conn.execute(
            "INSERT INTO belief_assertions "
            "(id, fact_id, memory_id, belief_status, confidence, epistemic_source, pinned, superseded_by, content, source_sessions, tenant_id) VALUES "
            "(1, 1, 'leg/m1', 'deprecated', 0.8, 'agent', 1, '2', 'first', '[\"s1\"]', 'default'), "
            "(2, 2, 'leg/m1', 'active', 1.0, 'user', NULL, 'legacy/non-numeric', 'second', '[\"s2\"]', 'default'), "
            "(3, 3, 'leg/m1', 'active', 0.6, 'agent', 0, '999999', 'third', NULL, 'default'), "
            "(4, 4, 'leg/m1', 'active', 0.5, 'agent', 0, '', 'fourth', '[]', 'default')"
        )
        conn.execute(
            "INSERT INTO memory_skills (id, name, topic, created_at, updated_at, tenant_id) "
            "VALUES (10, 'legacy-skill', 'ops', 1700000000.0, 1700000000.0, 'tenant-x')"
        )
        conn.commit()

        run_migrations(conn)
        assert _get_schema_version(conn) == SCHEMA_VERSION
        assert _get_table_info(conn, "belief_assertions")["superseded_by"][0] == "INTEGER"

        rows = conn.execute(
            "SELECT id, pinned, superseded_by, content, source_sessions "
            "FROM belief_assertions ORDER BY id"
        ).fetchall()
        assert rows == [
            (1, 1, 2, "first", '["s1"]'),
            (2, 0, None, "second", '["s2"]'),
            (3, 0, None, "third", None),
            (4, 0, None, "fourth", "[]"),
        ]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        skill_row = conn.execute(
            "SELECT name, tenant_id, epistemic_source, fitness_score FROM memory_skills WHERE id = 10"
        ).fetchone()
        assert skill_row == ("legacy-skill", "tenant-x", "agent", 1.0)

    def test_fp018_legacy_pre000_upgrade_compatibility(self, fresh_db):
        """FP-018: run_migrations handles both fresh DBs and pre-000 DBs lacking 005/035 columns."""
        conn, _ = fresh_db
        conn.execute(
            "CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT)"
        )
        conn.execute(
            "CREATE TABLE shared_memories (id TEXT PRIMARY KEY, agent_id TEXT NOT NULL, "
            "content TEXT NOT NULL, shared_at REAL NOT NULL)"
        )
        conn.execute("INSERT INTO memories (id, content) VALUES ('pre000/1', 'legacy body')")
        conn.execute(
            "INSERT INTO shared_memories (id, agent_id, content, shared_at) "
            "VALUES ('pre000/s1', 'agent-0', 'legacy share', 1700000000.0)"
        )
        conn.commit()

        run_migrations(conn)
        assert _get_schema_version(conn) == SCHEMA_VERSION
        assert conn.execute("SELECT content FROM memories WHERE id='pre000/1'").fetchone() == ("legacy body",)
        assert conn.execute(
            "SELECT content FROM shared_memories WHERE id='pre000/s1'"
        ).fetchone() == ("legacy share",)
        assert {"target_agent_id", "shared_with"}.issubset(_get_columns(conn, "shared_memories"))
        assert {"valid_from", "superseded_by", "deleted_at"}.issubset(_get_columns(conn, "memories"))


class TestMigrationsRollback:
    """Roll back migrations and verify schema state and Rule 19 data preservation."""

    def test_stepped_rollback_milestones_and_reapply(self, migrated_db_copy):
        """Step 082 -> 81 -> 70 -> ... -> 0 -> 82 once with seeded rows and zero orphan tables (BS-008)."""
        conn, _ = migrated_db_copy
        _seed_core_rows(conn)
        conn.execute(
            "UPDATE belief_assertions SET content = 'old belief', pinned = 1, superseded_by = 402 WHERE id = 401"
        )
        conn.execute(
            "UPDATE memory_skills SET epistemic_source = 'user', fitness_score = 0.85 WHERE id = 501"
        )
        conn.commit()

        # Verify 082 -> 81 preserves every core table row and round-trips cleanly back to 82.
        migrate_down(conn, target_version=81)
        assert _get_schema_version(conn) == 81
        assert conn.execute("SELECT content, tenant_id FROM memories WHERE id='seed/m1'").fetchone() == (
            "Seed memory content", "tenant-a"
        )
        assert conn.execute("SELECT name, tenant_id FROM kg_entities WHERE id=101").fetchone() == (
            "SeedAlpha", "tenant-a"
        )
        assert conn.execute("SELECT relation, tenant_id FROM kg_edges WHERE id=201").fetchone() == (
            "uses", "tenant-a"
        )
        assert conn.execute("SELECT COUNT(*) FROM kg_facts WHERE id IN (301, 302)").fetchone()[0] == 2
        assert conn.execute("SELECT rationale, tenant_id FROM belief_assertions WHERE id=401").fetchone() == (
            "old belief", "tenant-a"
        )
        assert conn.execute("SELECT name, tenant_id FROM memory_skills WHERE id=501").fetchone() == (
            "seed-skill", "tenant-a"
        )
        assert conn.execute("SELECT content FROM shared_memories WHERE id='sh-1'").fetchone() == ("shared note",)
        assert conn.execute("SELECT source FROM memory_ctr_feedback WHERE query_id='q-1'").fetchone() == ("fts",)

        # Re-apply 81 -> 82 and confirm zero data loss / clean FKs before walking to 0.
        run_migrations(conn)
        assert _get_schema_version(conn) == SCHEMA_VERSION
        assert conn.execute("SELECT COUNT(*) FROM memories WHERE id='seed/m1'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM belief_assertions WHERE id IN (401, 402)").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM memory_skills WHERE id=501").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

        for target in (81, 70, 60, 50, 40, 30, 20, 14, 10, 4, 1, 0):
            migrate_down(conn, target_version=target)
            assert _get_schema_version(conn) == target, (
                f"Expected schema_version={target} after rollback, got {_get_schema_version(conn)}"
            )
            if target == 40:
                assert conn.execute("SELECT content FROM memories WHERE id='seed/m1'").fetchone() == (
                    "Seed memory content",
                )
                assert conn.execute("SELECT COUNT(*) FROM kg_facts WHERE id IN (301, 302)").fetchone()[0] == 2
                assert conn.execute("SELECT COUNT(*) FROM belief_assertions WHERE id IN (401, 402)").fetchone()[0] == 2
                assert conn.execute("SELECT name FROM memory_skills WHERE id=501").fetchone() == ("seed-skill",)
            elif target == 14:
                tables = _get_tables(conn)
                assert "drift_alarms" not in tables, (
                    f"drift_alarms should not exist after rollback to v14, but found: {sorted(tables)}"
                )
                assert "arc_ghosts" in tables, "arc_ghosts should still exist after rollback to v14"
            elif target == 0:
                tables = _get_tables(conn)
                assert "memory_ctr_feedback" not in tables, (
                    f"memory_ctr_feedback leaked on full rollback: {sorted(tables)}"
                )
                assert tables == {"schema_version"}, (
                    f"Unexpected orphan tables after full rollback to 0: {sorted(tables)}"
                )

        # Full 000 -> SCHEMA_VERSION re-apply succeeds cleanly.
        run_migrations(conn)
        assert _get_schema_version(conn) == SCHEMA_VERSION
        assert "belief_assertions" in _get_tables(conn)
        assert "memory_ctr_feedback" in _get_tables(conn)

    def test_migration_083_roundtrip_preserves_rows_and_shrinks_indexes(self, migrated_db_copy):
        """Migration 083 up/down preserves populated rows and reduces total index count."""
        conn, _ = migrated_db_copy
        _seed_core_rows(conn)
        conn.execute(
            "INSERT INTO search_phase_stats (query_id, phase_name, latency_ms, created_at) "
            "VALUES ('q-083', 'fts', 1.25, 1700000000.0)"
        )
        conn.execute(
            "INSERT INTO user_profile_access_log (note_id, source, category, tags, accessed_at, tenant_id) "
            "VALUES ('seed/m1', 'search', 'lessons', '[]', 1700000000.0, 'tenant-a')"
        )
        conn.execute(
            "INSERT INTO saga_log (saga_id, saga_name, step_idx, step_name, status, ts) "
            "VALUES ('saga-083', 'save', 0, 'write', 'done', '2026-01-01T00:00:00Z')"
        )
        conn.commit()

        v83_indexes = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert "idx_search_phase_stats_created_phase_lat" in v83_indexes
        assert "idx_st_vocab_covering" in v83_indexes
        assert "idx_memories_project" in v83_indexes
        assert "idx_memories_tenant_updated" in v83_indexes
        assert "idx_belief_assertions_fact" not in v83_indexes
        assert "idx_audit_log_tenant_id" not in v83_indexes

        migrate_down(conn, target_version=82)
        assert _get_schema_version(conn) == 82
        v82_indexes = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert len(v83_indexes) < len(v82_indexes)
        assert "idx_belief_assertions_fact" in v82_indexes
        assert "idx_st_vocab_covering" not in v82_indexes
        assert conn.execute("SELECT COUNT(*) FROM memories WHERE id='seed/m1'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM search_phase_stats WHERE query_id='q-083'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM user_profile_access_log WHERE note_id='seed/m1'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM saga_log WHERE saga_id='saga-083'").fetchone()[0] == 1

        run_migrations(conn)
        assert _get_schema_version(conn) == SCHEMA_VERSION
        assert conn.execute("SELECT COUNT(*) FROM memories WHERE id='seed/m1'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM search_phase_stats WHERE query_id='q-083'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM saga_log WHERE saga_id='saga-083'").fetchone()[0] == 1

    def test_no_down_migration_is_noop(self, migrated_db_copy):
        """If target_version >= current, migrate_down is a no-op."""
        conn, _ = migrated_db_copy
        migrate_down(conn, target_version=SCHEMA_VERSION)
        assert _get_schema_version(conn) == SCHEMA_VERSION
