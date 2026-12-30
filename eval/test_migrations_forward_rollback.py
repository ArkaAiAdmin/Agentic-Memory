#!/usr/bin/env python3
"""L82: Migration forward/rollback tests.

Verifies that each migration (000-087):
  1. Applies cleanly on a fresh DB (and legacy pre-000 / altered v81 DBs)
  2. Creates expected tables and columns matching Rust v5 schema parity
  3. Preserves seeded rows across migration and rollback (Rule 19)
  4. Rolls back cleanly via .down.sql files with zero orphan tables
  5. Enforces fail-closed locking, per-migration atomicity, fast-path checksum
     verification, and quote/CASE-aware SQL parsing (Wave 3 hardening)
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
    84: [],  # repair backlinks recovery/FK/tenant_id, kg_entities, idx_memories_project
    85: ["kg_fact_extraction_state"],  # incremental KG backfill watermark table
    86: [],  # covering/partial/expression indexes + scoped FTS trigger
    87: [],  # Wave-2 partial/covering indexes + scoped kg_facts FTS trigger
    88: [],  # Wave-4 tenant-scoped covering/partial indexes
    89: [],  # Wave-5 covering/partial/expression indexes
    90: [],  # Wave-7 non-partial FK indexes
    92: ["memory_archive", "sso_oidc_states"],  # auth/RBAC hardening + formalized archive/SSO cache/OIDC state
    93: ["gdpr_legal_holds", "gdpr_erasure_tombstones"],  # GDPR lifecycle, holds, tombstones, redacted outbox trigger
    94: ["audit_chain_checkpoints", "audit_retention_control"],  # Audit hash chain, checkpoints, immutability triggers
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
    84: ("kg_entities", "centrality"),
    93: ("gdpr_requests", "request_type"),
    94: ("memory_audit_log", "entry_hash"),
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
        """All migrations 000-094 apply cleanly on a fresh DB."""
        version = _get_schema_version(migrated_conn)
        assert SCHEMA_VERSION == 94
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
                assert tables == {"schema_version", "memory_archive"}, (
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

        migrate_down(conn, target_version=83)
        assert _get_schema_version(conn) == 83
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


class TestWave1Migration084Regressions:
    """Wave 1 Stream A regression tests for P0-M1, P0-M2, P0-M3, P1-M1, P1-M6."""

    def test_v77_upgrade_via_run_schema_setup_preserves_backlinks(self, tmp_path: Path):
        """P0-M1: run_schema_setup() upgrading v77->v84 keeps backlinks rows, tenant_id, FK, and drops backup."""
        from infra.db_migrations import run_schema_setup

        db_path = tmp_path / "v77_upgrade.db"
        conn = sqlite3.connect(str(db_path))
        try:
            run_migrations(conn)
            migrate_down(conn, target_version=77)
            assert _get_schema_version(conn) == 77
            conn.execute(
                "INSERT INTO memories (id, content, source_file, created_at, updated_at, observed_at, tenant_id) "
                "VALUES ('m/src', 'source note', 'm/src.md', '2026-12-01T00:00:00Z', "
                "'2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', 'tenant-a')"
            )
            conn.execute(
                "INSERT INTO backlinks (source_id, target_id) VALUES ('m/src', 'm/red-link')"
            )
            conn.commit()

            run_schema_setup(conn)
            assert _get_schema_version(conn) == SCHEMA_VERSION
            assert "backlinks_backup" not in _get_tables(conn)
            assert conn.execute(
                "SELECT source_id, target_id, tenant_id FROM backlinks"
            ).fetchall() == [("m/src", "m/red-link", "default")]
            fks = conn.execute("PRAGMA foreign_key_list(backlinks)").fetchall()
            assert any(fk[2] == "memories" and fk[3] == "source_id" and fk[6] == "CASCADE" for fk in fks)
            indexes = {
                r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
            }
            assert "idx_backlinks_tenant" in indexes
            assert "idx_backlinks_target_id" in indexes
            assert "backlinks_backup" not in _get_tables(conn)
        finally:
            conn.close()

    def test_084_recovers_stranded_backlinks_backup_and_cleans_orphans(self, migrated_db_copy):
        """P0-M1: damaged v83 DB with 2-col backlinks + populated backlinks_backup recovers valid rows."""
        conn, _ = migrated_db_copy
        migrate_down(conn, target_version=83)
        conn.execute(
            "INSERT INTO memories (id, content, source_file, created_at, updated_at, observed_at, tenant_id) "
            "VALUES ('m/live', 'live note', 'm/live.md', '2026-12-01T00:00:00Z', "
            "'2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', 'tenant-a')"
        )
        # Simulate the damaged state created by the deleted _migrate_add_fk_constraints() block.
        conn.execute("DROP TABLE backlinks")
        conn.execute("CREATE TABLE backlinks (source_id TEXT, target_id TEXT, PRIMARY KEY (source_id, target_id))")
        conn.execute("CREATE TABLE backlinks_backup (source_id TEXT, target_id TEXT, tenant_id TEXT)")
        conn.execute(
            "INSERT INTO backlinks_backup (source_id, target_id, tenant_id) VALUES "
            "('m/live', 'm/target-a', 'tenant-a'), "
            "('m/live', 'm/target-b', ''), "
            "('m/deleted-orphan', 'm/target-c', 'tenant-a')"
        )
        conn.commit()

        run_migrations(conn)
        assert _get_schema_version(conn) == SCHEMA_VERSION
        assert "backlinks_backup" not in _get_tables(conn)
        assert conn.execute(
            "SELECT source_id, target_id, tenant_id FROM backlinks ORDER BY target_id"
        ).fetchall() == [
            ("m/live", "m/target-a", "tenant-a"),
            ("m/live", "m/target-b", "default"),
        ]
        fks = conn.execute("PRAGMA foreign_key_list(backlinks)").fetchall()
        assert any(fk[2] == "memories" and fk[3] == "source_id" and fk[6] == "CASCADE" for fk in fks)

    def test_084_merges_non_empty_backlinks_with_backlinks_backup(self, migrated_db_copy):
        """R1-P0: non-empty 2-col backlinks still merges stranded backlinks_backup rows and prefers non-default tenant_id."""
        conn, _ = migrated_db_copy
        migrate_down(conn, target_version=83)
        conn.execute(
            "INSERT INTO memories (id, content, source_file, created_at, updated_at, observed_at, tenant_id) "
            "VALUES ('m/live', 'live note', 'm/live.md', '2026-12-01T00:00:00Z', "
            "'2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', 'tenant-a')"
        )
        conn.execute("DROP TABLE backlinks")
        conn.execute("CREATE TABLE backlinks (source_id TEXT, target_id TEXT, PRIMARY KEY (source_id, target_id))")
        # Post-wipe row + colliding row (gets 'default' from ALTER TABLE on 2-col backlinks)
        conn.execute(
            "INSERT INTO backlinks (source_id, target_id) VALUES "
            "('m/live', 'm/post-wipe'), "
            "('m/live', 'm/colliding')"
        )
        conn.execute("CREATE TABLE backlinks_backup (source_id TEXT, target_id TEXT, tenant_id TEXT)")
        conn.execute(
            "INSERT INTO backlinks_backup (source_id, target_id, tenant_id) VALUES "
            "('m/live', 'm/stranded', 'tenant-a'), "
            "('m/live', 'm/colliding', 'tenant-b'), "
            "('m/orphan', 'm/dropped', 'tenant-a')"
        )
        conn.commit()

        run_migrations(conn)
        assert _get_schema_version(conn) == SCHEMA_VERSION
        assert "backlinks_backup" not in _get_tables(conn)
        assert conn.execute(
            "SELECT source_id, target_id, tenant_id FROM backlinks ORDER BY target_id"
        ).fetchall() == [
            ("m/live", "m/colliding", "tenant-b"),
            ("m/live", "m/post-wipe", "default"),
            ("m/live", "m/stranded", "tenant-a"),
        ]

    def test_084_handles_2col_backlinks_backup(self, migrated_db_copy):
        """R1-P2: pre-078 damaged DB with 2-col backlinks_backup (no tenant_id) upgrades cleanly."""
        conn, _ = migrated_db_copy
        migrate_down(conn, target_version=83)
        conn.execute(
            "INSERT INTO memories (id, content, source_file, created_at, updated_at, observed_at, tenant_id) "
            "VALUES ('m/live', 'live note', 'm/live.md', '2026-12-01T00:00:00Z', "
            "'2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', 'default')"
        )
        conn.execute("DROP TABLE backlinks")
        conn.execute("CREATE TABLE backlinks (source_id TEXT, target_id TEXT, PRIMARY KEY (source_id, target_id))")
        conn.execute("INSERT INTO backlinks (source_id, target_id) VALUES ('m/live', 'm/new-link')")
        conn.execute("CREATE TABLE backlinks_backup (source_id TEXT, target_id TEXT)")
        conn.execute(
            "INSERT INTO backlinks_backup (source_id, target_id) VALUES "
            "('m/live', 'm/old-link'), ('m/missing', 'm/orphan')"
        )
        conn.commit()

        run_migrations(conn)
        assert _get_schema_version(conn) == SCHEMA_VERSION
        assert "backlinks_backup" not in _get_tables(conn)
        assert conn.execute(
            "SELECT source_id, target_id, tenant_id FROM backlinks ORDER BY target_id"
        ).fetchall() == [
            ("m/live", "m/new-link", "default"),
            ("m/live", "m/old-link", "default"),
        ]

    def test_084_rebuilds_kg_entities_fts_and_passes_integrity_check(self, migrated_db_copy):
        """R1-P1: kg_entities inserted/updated while v83 triggers are absent are searchable and mutable at v84."""
        conn, _ = migrated_db_copy
        migrate_down(conn, target_version=83)
        conn.execute(
            "INSERT INTO kg_entities (id, name, entity_type) VALUES "
            "(501, 'V83InsertedToken', 'concept'), "
            "(502, 'V83OriginalToken', 'concept')"
        )
        conn.execute("UPDATE kg_entities SET name = 'V83UpdatedToken' WHERE id = 502")
        conn.commit()

        run_migrations(conn)
        assert _get_schema_version(conn) == SCHEMA_VERSION

        # Both v83-inserted and v83-updated rows are indexed in kg_entities_fts.
        assert conn.execute(
            "SELECT rowid FROM kg_entities_fts WHERE kg_entities_fts MATCH 'V83InsertedToken'"
        ).fetchall() == [(501,)]
        assert conn.execute(
            "SELECT rowid FROM kg_entities_fts WHERE kg_entities_fts MATCH 'V83UpdatedToken'"
        ).fetchall() == [(502,)]
        assert conn.execute(
            "SELECT rowid FROM kg_entities_fts WHERE kg_entities_fts MATCH 'V83OriginalToken'"
        ).fetchall() == []

        # Subsequent UPDATE and DELETE work cleanly without FTS5 desync.
        conn.execute("UPDATE kg_entities SET name = 'V84RenamedToken' WHERE id = 501")
        conn.execute("DELETE FROM kg_entities WHERE id = 502")
        conn.commit()

        assert conn.execute(
            "SELECT rowid FROM kg_entities_fts WHERE kg_entities_fts MATCH 'V84RenamedToken'"
        ).fetchall() == [(501,)]
        assert conn.execute(
            "SELECT rowid FROM kg_entities_fts WHERE kg_entities_fts MATCH 'V83InsertedToken'"
        ).fetchall() == []
        assert conn.execute(
            "SELECT rowid FROM kg_entities_fts WHERE kg_entities_fts MATCH 'V83UpdatedToken'"
        ).fetchall() == []

        # FTS5 integrity-check succeeds with zero corruption/mismatch.
        conn.execute("INSERT INTO kg_entities_fts(kg_entities_fts) VALUES('integrity-check')")

    def test_084_handles_empty_and_malformed_json_metadata(self, migrated_db_copy):
        """P0-M2: metadata='' and malformed JSON upgrade cleanly and allow subsequent writes."""
        conn, _ = migrated_db_copy
        # Simulate a v83 DB where idx_memories_project was dropped/absent while
        # active rows already contain empty and malformed JSON metadata.
        migrate_down(conn, target_version=83)
        conn.execute("DROP INDEX IF EXISTS idx_memories_project")
        conn.execute(
            "INSERT INTO memories (id, content, source_file, created_at, updated_at, observed_at, tenant_id, metadata) VALUES "
            "('m/empty', 'e', 'm/empty.md', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', 't1', ''), "
            "('m/bad', 'b', 'm/bad.md', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', 't1', 'not-json'), "
            "('m/ok', 'o', 'm/ok.md', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', 't1', '{\"project\":\"alpha\"}')"
        )
        conn.commit()

        # Upgrading through 084 normalizes '' -> NULL, preserves 'not-json', and creates a safe index.
        run_migrations(conn)
        assert _get_schema_version(conn) == SCHEMA_VERSION
        assert conn.execute("SELECT metadata FROM memories WHERE id='m/empty'").fetchone() == (None,)
        assert conn.execute("SELECT metadata FROM memories WHERE id='m/bad'").fetchone() == ("not-json",)

        # Subsequent writes with empty or malformed JSON metadata succeed without OperationalError.
        conn.execute(
            "INSERT INTO memories (id, content, source_file, created_at, updated_at, observed_at, tenant_id, metadata) VALUES "
            "('m/empty2', 'e', 'm/empty2.md', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', 't1', ''), "
            "('m/bad2', 'b', 'm/bad2.md', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', 't1', 'not-json')"
        )
        conn.commit()

        eqp = " | ".join(
            str(r[3])
            for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT id FROM memories "
                "WHERE tenant_id = 't1' AND deleted_at IS NULL AND json_valid(metadata) "
                "AND json_extract(metadata, '$.project') = 'alpha'"
            ).fetchall()
        )
        assert "idx_memories_project" in eqp

    def test_084_restores_kg_entities_centrality_indexes_and_fts_triggers(self, migrated_conn):
        """P0-M3: kg_entities has centrality, all 6 restored indexes, and 3 FTS triggers."""
        assert "centrality" in _get_columns(migrated_conn, "kg_entities")
        indexes = {
            r[0]
            for r in migrated_conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='kg_entities'"
            ).fetchall()
        }
        expected_indexes = {
            "idx_kg_entities_name",
            "idx_kg_entities_type",
            "idx_kg_entities_community_id",
            "idx_kg_entities_betweenness",
            "idx_kg_entities_fingerprint",
            "idx_kg_entities_centrality",
        }
        assert expected_indexes.issubset(indexes), f"Missing: {expected_indexes - indexes}"
        triggers = {
            r[0]
            for r in migrated_conn.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='kg_entities'"
            ).fetchall()
        }
        assert {"kg_entities_fts_ai", "kg_entities_fts_ad", "kg_entities_fts_au"}.issubset(triggers)

    def test_084_roundtrip_84_to_83_to_84(self, migrated_db_copy):
        """Migration 084 down/up roundtrip preserves rows (including malformed JSON) and restores indexes and triggers."""
        conn, _ = migrated_db_copy
        _seed_core_rows(conn)
        conn.execute("UPDATE kg_entities SET centrality = 0.75 WHERE id = 101")
        conn.execute("INSERT INTO backlinks (source_id, target_id, tenant_id) VALUES ('seed/m1', 'seed/m2', 'tenant-a')")
        conn.execute(
            "INSERT INTO memories (id, content, source_file, created_at, updated_at, observed_at, tenant_id, metadata) "
            "VALUES ('seed/badjson', 'bad meta', 'seed/badjson.md', '2026-12-01T00:00:00Z', "
            "'2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', 'default', '{bad json')"
        )
        conn.commit()

        migrate_down(conn, target_version=83)
        assert _get_schema_version(conn) == 83
        assert conn.execute("SELECT centrality FROM kg_entities WHERE id = 101").fetchone() == (0.75,)
        assert conn.execute("SELECT metadata FROM memories WHERE id = 'seed/badjson'").fetchone() == ("{bad json",)

        run_migrations(conn)
        assert _get_schema_version(conn) == SCHEMA_VERSION
        assert conn.execute("SELECT centrality FROM kg_entities WHERE id = 101").fetchone() == (0.75,)
        assert conn.execute("SELECT metadata FROM memories WHERE id = 'seed/badjson'").fetchone() == ("{bad json",)
        assert conn.execute(
            "SELECT source_id, target_id, tenant_id FROM backlinks WHERE source_id='seed/m1'"
        ).fetchall() == [("seed/m1", "seed/m2", "tenant-a")]
        fts_hits = conn.execute(
            "SELECT rowid FROM kg_entities_fts WHERE kg_entities_fts MATCH 'SeedAlpha'"
        ).fetchall()
        assert fts_hits == [(101,)]

    def test_085_kg_fact_extraction_state_roundtrip_and_fk_cascade(self, migrated_db_copy):
        """Migration 085 enforces ON DELETE CASCADE and roundtrips cleanly 85->84->85."""
        conn, _ = migrated_db_copy
        conn.execute("PRAGMA foreign_keys=ON")
        _seed_core_rows(conn)
        conn.execute(
            "INSERT OR IGNORE INTO memories "
            "(id, content, source_file, created_at, updated_at, observed_at, tenant_id) "
            "VALUES ('seed/m2', 'second seeded memory', 'seed/m2.md', "
            "'2026-12-26T00:00:00Z', '2026-12-26T00:00:00Z', '2026-12-26T00:00:00Z', 'default')"
        )
        conn.execute(
            "INSERT INTO kg_fact_extraction_state "
            "(memory_id, content_hash, updated_at, facts_count, fact_triples, extraction_mode, extracted_at) "
            "VALUES ('seed/m1', 'hash-m1', '2026-12-26T00:00:00Z', 1, "
            "'[[\"a\",\"b\",\"c\"]]', 'regex', 1234.5)"
        )
        conn.execute(
            "INSERT INTO kg_fact_extraction_state "
            "(memory_id, content_hash, updated_at, facts_count, fact_triples, extraction_mode, extracted_at) "
            "VALUES ('seed/m2', 'hash-m2', '2026-12-26T00:00:00Z', 0, '[]', 'regex', 1234.5)"
        )
        conn.commit()

        # Hard-deleting seed/m1 cascades to kg_fact_extraction_state
        conn.execute("DELETE FROM memories WHERE id = 'seed/m1'")
        conn.commit()
        remaining = [
            r[0]
            for r in conn.execute(
                "SELECT memory_id FROM kg_fact_extraction_state ORDER BY memory_id"
            ).fetchall()
        ]
        assert remaining == ["seed/m2"]

        # Down to 84 drops the table; up to 85 recreates it cleanly
        migrate_down(conn, target_version=84)
        assert _get_schema_version(conn) == 84
        assert "kg_fact_extraction_state" not in _get_tables(conn)

        run_migrations(conn)
        assert _get_schema_version(conn) == SCHEMA_VERSION
        assert "kg_fact_extraction_state" in _get_tables(conn)

    def test_086_perf_indexes_trigger_normalization_roundtrip(self, migrated_db_copy):
        """Migration 086 adds 7 indexes, normalizes invalid_at='', scopes FTS trigger, and roundtrips 86->85->86."""
        conn, _ = migrated_db_copy
        expected_indexes = {
            "idx_memories_concepts_active",
            "idx_kg_facts_active_conf_mentions",
            "idx_kg_facts_source_memory",
            "idx_kg_entities_tenant_lower_name_type",
            "idx_belief_due_review",
            "idx_kg_facts_txn_time",
            "idx_kg_facts_invalid_at",
        }
        actual_indexes = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        assert expected_indexes.issubset(actual_indexes)

        trig_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='kg_entities_fts_au'"
        ).fetchone()[0]
        assert "UPDATE OF id, name, entity_type ON kg_entities" in trig_sql

        # Verify composite index column coverage for findings #1/#5.
        concepts_cols = [
            r[2] for r in conn.execute("PRAGMA index_info('idx_memories_concepts_active')").fetchall()
        ]
        assert concepts_cols == ["tenant_id", "id", "metadata"]
        txn_cols = [
            r[2] for r in conn.execute("PRAGMA index_info('idx_kg_facts_txn_time')").fetchall()
        ]
        assert txn_cols == ["transaction_time", "invalid_at"]

        # Seed entity and verify centrality update does NOT fire kg_entities_fts_au,
        # while id/name updates DO fire it.
        conn.execute(
            "INSERT INTO kg_entities (id, name, entity_type, fingerprint, tenant_id, centrality) "
            "VALUES (8601, 'V86Alpha', 'concept', 'fp-8601', 'default', 0.1)"
        )
        assert conn.execute(
            "SELECT rowid FROM kg_entities_fts WHERE kg_entities_fts MATCH 'V86Alpha'"
        ).fetchall() == [(8601,)]
        # Temporarily remove the FTS entry: an unscoped trigger would re-insert it
        # on centrality UPDATE, whereas the scoped trigger must leave it absent.
        conn.execute(
            "INSERT INTO kg_entities_fts(kg_entities_fts, rowid, name, entity_type) "
            "VALUES ('delete', 8601, 'V86Alpha', 'concept')"
        )
        conn.execute("UPDATE kg_entities SET centrality = 0.9 WHERE id = 8601")
        assert conn.execute(
            "SELECT rowid FROM kg_entities_fts WHERE kg_entities_fts MATCH 'V86Alpha'"
        ).fetchall() == []
        # Restore FTS row, then verify id change and rename both update FTS.
        conn.execute(
            "INSERT INTO kg_entities_fts(rowid, name, entity_type) "
            "VALUES (8601, 'V86Alpha', 'concept')"
        )
        conn.execute("UPDATE kg_entities SET id = 8602 WHERE id = 8601")
        assert conn.execute(
            "SELECT rowid FROM kg_entities_fts WHERE kg_entities_fts MATCH 'V86Alpha'"
        ).fetchall() == [(8602,)]
        conn.execute("UPDATE kg_entities SET name = 'V86Beta' WHERE id = 8602")
        assert conn.execute(
            "SELECT rowid FROM kg_entities_fts WHERE kg_entities_fts MATCH 'V86Beta'"
        ).fetchall() == [(8602,)]

        # Roll back to 85, inject legacy invalid_at='', verify unscoped trigger restored.
        migrate_down(conn, target_version=85)
        assert _get_schema_version(conn) == 85
        after_down_indexes = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        assert expected_indexes.isdisjoint(after_down_indexes)
        down_trig = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='kg_entities_fts_au'"
        ).fetchone()[0]
        assert "UPDATE OF" not in down_trig

        conn.execute(
            "INSERT INTO kg_facts (id, subject, predicate, object, invalid_at, tenant_id) "
            "VALUES (86001, 's86', 'p86', 'o86', '', 'default')"
        )
        conn.commit()

        # Re-apply 86: normalizes invalid_at='' -> NULL, restores indexes and scoped trigger.
        run_migrations(conn)
        assert _get_schema_version(conn) == SCHEMA_VERSION
        assert conn.execute(
            "SELECT invalid_at FROM kg_facts WHERE id = 86001"
        ).fetchone() == (None,)
        reup_indexes = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        assert expected_indexes.issubset(reup_indexes)
        reup_trig = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='kg_entities_fts_au'"
        ).fetchone()[0]
        assert "UPDATE OF id, name, entity_type ON kg_entities" in reup_trig

        # Seed skewed active vs superseded rows and ANALYZE, then verify facts_list
        # emits INDEXED BY without probing sqlite_master and plans without temp sort.
        conn.executemany(
            "INSERT INTO kg_facts (id, subject, predicate, object, confidence, mention_count, "
            "superseded_by, invalid_at, tenant_id) VALUES (?, ?, 'p', 'o', ?, ?, ?, NULL, 'default')",
            [
                (86100 + i, f"sa{i}", 0.5 + (i % 5) * 0.1, i, None if i < 20 else 86001)
                for i in range(25)
            ],
        )
        conn.execute("ANALYZE")

        class _CaptureConn:
            def __init__(self, real):
                self._real = real
                self.queries = []

            def execute(self, sql, params=()):
                self.queries.append((sql, params))
                return self._real.execute(sql, params)

        from fact.fact_search import facts_list
        cap = _CaptureConn(conn)
        fl = facts_list(cap, limit=10, tenant_id="default")
        assert any(r["id"] == 86001 for r in fl)
        assert not any("sqlite_master" in q for q, _ in cap.queries)
        hinted = [(q, p) for q, p in cap.queries if "INDEXED BY idx_kg_facts_active_conf_mentions" in q]
        assert len(hinted) == 1
        plan_details = " | ".join(
            r[3] for r in conn.execute(f"EXPLAIN QUERY PLAN {hinted[0][0]}", hinted[0][1]).fetchall()
        )
        assert "idx_kg_facts_active_conf_mentions" in plan_details
        assert "USE TEMP B-TREE FOR ORDER BY" not in plan_details

        # Verify facts_list falls back cleanly when a TEMP VIEW shadows kg_facts.
        conn.execute(
            "CREATE TEMP VIEW kg_facts AS SELECT * FROM main.kg_facts WHERE tenant_id = 'default'"
        )
        try:
            fl_view = facts_list(conn, limit=10, tenant_id="default")
            assert any(r["id"] == 86001 for r in fl_view)
        finally:
            conn.execute("DROP VIEW temp.kg_facts")

    def test_fts_repair_recreates_scoped_kg_entities_fts_au(self):
        """Finding #4/#6: infra.fts._migrate_ensure_fts_triggers scopes kg_entities_fts_au to id, name, entity_type."""
        from infra.fts import _migrate_ensure_fts_triggers

        mem_conn = sqlite3.connect(":memory:")
        try:
            mem_conn.execute("CREATE TABLE memories(id TEXT, content TEXT)")
            mem_conn.execute("CREATE VIRTUAL TABLE memories_fts USING fts5(content)")
            mem_conn.execute(
                "CREATE TABLE kg_entities(id INTEGER PRIMARY KEY, name TEXT, entity_type TEXT)"
            )
            mem_conn.execute(
                "CREATE VIRTUAL TABLE kg_entities_fts USING fts5("
                "name, entity_type, content='kg_entities', content_rowid='id')"
            )
            _migrate_ensure_fts_triggers(mem_conn)
            trig_sql = mem_conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='kg_entities_fts_au'"
            ).fetchone()[0]
            assert "UPDATE OF id, name, entity_type ON kg_entities" in trig_sql
        finally:
            mem_conn.close()

    def test_migrate_fix_kg_edges_fk_uses_column_names(self):
        """P1-M6: _migrate_fix_kg_edges_fk() uses d[1] (name), preserves rows, and recreates tenant index."""
        from infra.db_migrations import _migrate_fix_kg_edges_fk

        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("CREATE TABLE kg_entities (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT)")
            conn.execute("INSERT INTO kg_entities (id, name) VALUES (1, 'A'), (2, 'B')")
            conn.execute(
                "CREATE TABLE kg_edges ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "source_id INTEGER NOT NULL REFERENCES kg_entities(id), "
                "target_id INTEGER NOT NULL REFERENCES kg_entities(id), "
                "relation TEXT NOT NULL DEFAULT 'related_to', "
                "weight REAL DEFAULT 1.0, created_at TEXT, valid_at TEXT, invalid_at TEXT, "
                "tenant_id TEXT DEFAULT 'default', UNIQUE(source_id, target_id, relation))"
            )
            conn.execute(
                "INSERT INTO kg_edges (id, source_id, target_id, relation, tenant_id) "
                "VALUES (10, 1, 2, 'uses', 'tenant-z')"
            )
            conn.commit()

            _migrate_fix_kg_edges_fk(conn)
            assert conn.execute(
                "SELECT id, source_id, target_id, relation, tenant_id FROM kg_edges"
            ).fetchall() == [(10, 1, 2, "uses", "tenant-z")]
            fks = conn.execute("PRAGMA foreign_key_list(kg_edges)").fetchall()
            assert all(fk[6] == "SET NULL" for fk in fks)
            indexes = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='kg_edges'"
                ).fetchall()
            }
            assert "idx_kg_edges_tenant_id" in indexes
        finally:
            conn.close()

    def test_ensure_schema_helpers_do_not_resurrect_083_dropped_indexes(self, migrated_db_copy):
        """P1-M1: runtime ensure_*_schema() helpers must not recreate the 7 indexes dropped by 083."""
        from belief.belief_schema import ensure_beliefs_schema
        from fact.fact_schema import ensure_facts_schema
        from knowledge_graph.kg_schema import ensure_kg_schema

        conn, _ = migrated_db_copy
        ensure_beliefs_schema(conn)
        ensure_kg_schema(conn)
        ensure_facts_schema(conn)
        indexes = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        dropped_083 = {
            "idx_belief_assertions_fact",
            "idx_belief_assertions_tenant",
            "idx_belief_assertions_status",
            "idx_kg_edges_source",
            "idx_kg_entities_tenant",
            "idx_kg_facts_spo",
            "idx_kg_facts_subject",
        }
        resurrected = dropped_083 & indexes
        assert not resurrected, f"Runtime ensure_*_schema resurrected 083-dropped indexes: {sorted(resurrected)}"


class TestWave3MigrationHardening:
    """Wave 3 Lane B tests: locking, atomicity, checksum gate, 078/050 down, parser."""

    def test_migration_lock_fails_closed_on_timeout(self, tmp_path: Path, monkeypatch):
        """_migration_lock() must propagate TimeoutError instead of yielding unlocked."""
        import contextlib
        import infra.migration_runner as mr
        import infra.db_path_flock as dpf

        db_path = tmp_path / "locked.db"
        conn = sqlite3.connect(str(db_path))
        try:
            @contextlib.contextmanager
            def _boom_flock(_path):
                raise TimeoutError(
                    f"Could not acquire db_path_flock for {_path} within 30.0s"
                )
                yield  # pragma: no cover

            monkeypatch.setattr(dpf, "db_path_flock", _boom_flock)
            entered = False
            with pytest.raises(TimeoutError, match="db_path_flock"):
                with mr._migration_lock(conn):
                    entered = True
            assert not entered
        finally:
            conn.close()

    def test_migration_lock_noops_for_memory_and_uri_memory(self, monkeypatch):
        """Non-file DBs (:memory:, URI mode=memory) bypass filesystem locking."""
        import contextlib
        import infra.migration_runner as mr
        import infra.db_path_flock as dpf

        called = False

        @contextlib.contextmanager
        def _fail_if_called(_path):
            nonlocal called
            called = True
            raise AssertionError("db_path_flock must not be called for non-file DBs")
            yield  # pragma: no cover

        monkeypatch.setattr(dpf, "db_path_flock", _fail_if_called)
        assert not mr._is_file_db_path(":memory:")
        assert not mr._is_file_db_path("")
        assert not mr._is_file_db_path(None)
        assert not mr._is_file_db_path("file::memory:?cache=shared")
        assert not mr._is_file_db_path("file:memdb1?mode=memory&cache=shared")

        for dsn, uri in ((":memory:", False), ("file:w3mem?mode=memory&cache=shared", True)):
            conn = sqlite3.connect(dsn, uri=uri)
            try:
                with mr._migration_lock(conn):
                    pass
            finally:
                conn.close()
        assert not called

    def test_migrate_down_acquires_lock_and_fails_closed(self, migrated_db_copy, monkeypatch):
        """migrate_down() acquires _migration_lock and aborts without changing version on lock timeout."""
        import contextlib
        import infra.db_path_flock as dpf

        conn, _ = migrated_db_copy

        @contextlib.contextmanager
        def _boom_flock(_path):
            raise TimeoutError(f"Could not acquire db_path_flock for {_path} within 30.0s")
            yield  # pragma: no cover

        monkeypatch.setattr(dpf, "db_path_flock", _boom_flock)
        with pytest.raises(TimeoutError, match="db_path_flock"):
            migrate_down(conn, target_version=83)
        assert _get_schema_version(conn) == SCHEMA_VERSION

    def test_migrate_down_detects_fk_violations(self, migrated_db_copy):
        """migrate_down() runs post-rollback PRAGMA foreign_key_check and raises RuntimeError on violations."""
        conn, _ = migrated_db_copy
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute(
            "INSERT INTO kg_edges (id, source_id, target_id, relation, tenant_id) "
            "VALUES (901, 99999, 99998, 'orphan', 't1')"
        )
        conn.commit()
        conn.execute("PRAGMA foreign_keys = ON")

        with pytest.raises(RuntimeError, match="Post-rollback integrity check FAILED"):
            migrate_down(conn, target_version=83)

    def test_mid_chain_migration_failure_is_atomic_per_migration(self, tmp_path: Path, monkeypatch):
        """If migration N fails after M < N succeeded, schema_version=M and checksums=..M."""
        import json
        import infra.migration_runner as mr

        mig_dir = tmp_path / "migs"
        mig_dir.mkdir()
        (mig_dir / "000_init.sql").write_text(
            "CREATE TABLE t0 (id INTEGER PRIMARY KEY);\n", encoding="utf-8"
        )
        (mig_dir / "001_add_t1.sql").write_text(
            "CREATE TABLE t1 (id INTEGER PRIMARY KEY, val TEXT);\n"
            "INSERT INTO t1 (id, val) VALUES (1, 'once');\n",
            encoding="utf-8",
        )
        (mig_dir / "002_broken.sql").write_text(
            "CREATE TABLE t2_partial (id INTEGER PRIMARY KEY);\n"
            "INVALID SQL SYNTAX BOOM;\n",
            encoding="utf-8",
        )

        monkeypatch.setattr(mr, "MIGRATIONS_DIR", mig_dir)
        monkeypatch.setattr(mr, "SCHEMA_VERSION", 2)
        monkeypatch.setattr(mr, "SCHEMA_STABLE", True)

        conn = sqlite3.connect(str(tmp_path / "mid_fail.db"))
        try:
            with pytest.raises(sqlite3.OperationalError):
                mr.run_migrations(conn)

            # 000 and 001 are committed WITH schema_version=1 and checksums {"0", "1"}.
            # 002 rolled back completely (no t2_partial, no checksum "2").
            assert _get_schema_version(conn) == 1
            raw_cs = conn.execute("SELECT checksums FROM schema_version WHERE id=1").fetchone()[0]
            cs = json.loads(raw_cs)
            assert set(cs.keys()) == {"0", "1"}
            tables = _get_tables(conn)
            assert {"t0", "t1"}.issubset(tables)
            assert "t2_partial" not in tables

            # Fix 002 and retry: 001 must NOT re-run (t1 still has 1 row, no duplicate insert error).
            (mig_dir / "002_broken.sql").write_text(
                "CREATE TABLE t2_ok (id INTEGER PRIMARY KEY);\n", encoding="utf-8"
            )
            mr.run_migrations(conn)
            assert _get_schema_version(conn) == 2
            assert conn.execute("SELECT COUNT(*) FROM t1").fetchone()[0] == 1
            assert "t2_ok" in _get_tables(conn)
            cs_after = json.loads(
                conn.execute("SELECT checksums FROM schema_version WHERE id=1").fetchone()[0]
            )
            assert set(cs_after.keys()) == {"0", "1", "2"}
        finally:
            conn.close()

    def test_run_schema_setup_fast_path_detects_tampered_checksum(self, tmp_path: Path):
        """OWASP A08-002: run_schema_setup() fast-path detects tampered schema_version.checksums."""
        import json
        from infra.db_migrations import run_schema_setup

        db_path = tmp_path / "tamper.db"
        conn = sqlite3.connect(str(db_path))
        try:
            run_schema_setup(conn)
            assert _get_schema_version(conn) == SCHEMA_VERSION

            cs = json.loads(
                conn.execute("SELECT checksums FROM schema_version WHERE id=1").fetchone()[0]
            )
            cs["0"] = "0" * 64
            conn.execute(
                "UPDATE schema_version SET checksums = ? WHERE id = 1", (json.dumps(cs),)
            )
            conn.commit()

            with pytest.raises(RuntimeError, match="checksum verification FAILED"):
                run_schema_setup(conn)
        finally:
            conn.close()

    def test_run_schema_setup_fast_path_query_only_safe(self, tmp_path: Path):
        """Fast-path run_schema_setup() performs no write DDL on a PRAGMA query_only=ON connection."""
        from infra.db_migrations import run_schema_setup

        db_path = tmp_path / "ro_fast.db"
        conn = sqlite3.connect(str(db_path))
        try:
            run_schema_setup(conn)
            conn.execute("PRAGMA query_only = ON")
            run_schema_setup(conn)
            assert _get_schema_version(conn) == SCHEMA_VERSION
        finally:
            conn.close()

    def test_run_schema_setup_never_mutates_global_schema_stable(self, tmp_path: Path):
        """run_schema_setup() uses a contextvar bypass instead of flipping global SCHEMA_STABLE."""
        import infra.migration_runner as mr
        from infra.db_migrations import run_schema_setup

        observed: list[bool] = []
        orig_run = mr.run_migrations

        def _spy_run(c, dry_run=False):
            observed.append(mr.SCHEMA_STABLE)
            return orig_run(c, dry_run=dry_run)

        from unittest import mock

        with mock.patch.object(mr, "run_migrations", side_effect=_spy_run):
            conn = sqlite3.connect(str(tmp_path / "fresh_stable.db"))
            try:
                run_schema_setup(conn)
            finally:
                conn.close()
        assert observed == [True]
        assert mr.SCHEMA_STABLE is True

    def test_078_down_preserves_multitenant_entities_and_fks_from_v84(self, migrated_db_copy):
        """Rolling back v84->v77 preserves multi-tenant same-name entities, FKs, centrality, and 6 indexes."""
        conn, _ = migrated_db_copy
        conn.execute(
            "INSERT INTO kg_entities (id, name, entity_type, fingerprint, tenant_id, centrality) VALUES "
            "(701, 'Redis', 'technology', 'fp-redis-t1', 't1', 0.4), "
            "(702, 'Redis', 'technology', 'fp-redis-t2', 't2', 0.8)"
        )
        conn.execute(
            "INSERT INTO kg_edges (id, source_id, target_id, relation, tenant_id) "
            "VALUES (801, 701, 702, 'replicates', 't1')"
        )
        conn.commit()

        migrate_down(conn, target_version=77)
        assert _get_schema_version(conn) == 77
        rows = conn.execute(
            "SELECT id, name, entity_type, fingerprint, tenant_id FROM kg_entities ORDER BY id"
        ).fetchall()
        assert rows == [
            (701, "Redis", "technology", "fp-redis-t1", "t1"),
            (702, "Redis", "technology", "fp-redis-t2", "t2"),
        ]
        assert "centrality" in _get_columns(conn, "kg_entities")
        indexes = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='kg_entities'"
            ).fetchall()
        }
        assert {
            "idx_kg_entities_name",
            "idx_kg_entities_type",
            "idx_kg_entities_community_id",
            "idx_kg_entities_betweenness",
            "idx_kg_entities_fingerprint",
            "idx_kg_entities_centrality",
        }.issubset(indexes)
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

        # Re-upgrade v77 -> v84 succeeds cleanly with both entities and FK intact.
        run_migrations(conn)
        assert _get_schema_version(conn) == SCHEMA_VERSION
        assert conn.execute("SELECT COUNT(*) FROM kg_entities WHERE id IN (701, 702)").fetchone()[0] == 2
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

    def test_078_down_from_exact_v78_preserves_multitenant_entities(self, migrated_db_copy):
        """Rolling back exact v78 (no centrality column) -> v77 restores UNIQUE(fingerprint), centrality, and 6 indexes."""
        import json
        import hashlib
        import infra.migration_runner as mr

        conn, _ = migrated_db_copy
        migrate_down(conn, target_version=77)
        assert _get_schema_version(conn) == 77

        # Apply ONLY migration 078 SQL (simulating an exact v78 DB where centrality was dropped).
        path_078 = mr.MIGRATIONS_DIR / "078_end_to_end_tenant_scoping.sql"
        conn.execute("PRAGMA foreign_keys = OFF")
        with conn:
            for stmt in mr._parse_sql_file(path_078):
                m = mr._ADD_COLUMN_RE.match(stmt)
                if m and mr._column_exists(conn, m.group(1), m.group(2)):
                    continue
                conn.execute(stmt)
            cs = json.loads(
                conn.execute("SELECT checksums FROM schema_version WHERE id=1").fetchone()[0]
            )
            cs["78"] = hashlib.sha256(path_078.read_bytes()).hexdigest()
            conn.execute(
                "UPDATE schema_version SET version = 78, checksums = ? WHERE id = 1",
                (json.dumps(cs),),
            )
        conn.execute("PRAGMA foreign_keys = ON")
        assert "centrality" not in _get_columns(conn, "kg_entities")

        conn.execute(
            "INSERT INTO kg_entities (id, name, entity_type, fingerprint, tenant_id) VALUES "
            "(711, 'Redis', 'technology', 'fp-v78-t1', 't1'), "
            "(712, 'Redis', 'technology', 'fp-v78-t2', 't2')"
        )
        conn.execute(
            "INSERT INTO kg_edges (id, source_id, target_id, relation, tenant_id) "
            "VALUES (811, 711, 712, 'peers_with', 't1')"
        )
        conn.commit()

        migrate_down(conn, target_version=77)
        assert _get_schema_version(conn) == 77
        assert conn.execute("SELECT COUNT(*) FROM kg_entities WHERE id IN (711, 712)").fetchone()[0] == 2
        assert "centrality" in _get_columns(conn, "kg_entities")
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        # UNIQUE(fingerprint) is enforced: duplicate fingerprint fails even with different name.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO kg_entities (name, entity_type, fingerprint, tenant_id) "
                "VALUES ('Other', 'technology', 'fp-v78-t1', 't3')"
            )

    def test_050_down_preserves_kg_entities_fts_and_triggers(self, migrated_db_copy):
        """050.down.sql recreates kg_entities_fts, repopulates rows, and restores all 3 sync triggers."""
        conn, _ = migrated_db_copy
        migrate_down(conn, target_version=50)
        assert _get_schema_version(conn) == 50

        conn.execute(
            "INSERT INTO kg_entities (id, name, entity_type, fingerprint, tenant_id) "
            "VALUES (551, 'PostgresAlpha', 'database', 'fp-pg-551', 'default')"
        )
        conn.commit()

        migrate_down(conn, target_version=49)
        assert _get_schema_version(conn) == 49
        assert "tenant_id" not in _get_columns(conn, "kg_entities")
        assert "tenant_id" not in _get_columns(conn, "kg_facts")
        assert "kg_entities_fts" in _get_tables(conn)

        triggers = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='kg_entities'"
            ).fetchall()
        }
        assert {"kg_entities_fts_ai", "kg_entities_fts_ad", "kg_entities_fts_au"}.issubset(triggers)
        assert conn.execute(
            "SELECT rowid FROM kg_entities_fts WHERE kg_entities_fts MATCH 'PostgresAlpha'"
        ).fetchall() == [(551,)]

        # Triggers stay synced on INSERT, UPDATE, and DELETE after rollback.
        conn.execute(
            "INSERT INTO kg_entities (id, name, entity_type, fingerprint) "
            "VALUES (552, 'ValkeyBeta', 'cache', 'fp-vk-552')"
        )
        conn.execute("UPDATE kg_entities SET name = 'PostgresGamma' WHERE id = 551")
        conn.execute("DELETE FROM kg_entities WHERE id = 552")
        conn.commit()
        assert conn.execute(
            "SELECT rowid FROM kg_entities_fts WHERE kg_entities_fts MATCH 'PostgresGamma'"
        ).fetchall() == [(551,)]
        assert conn.execute(
            "SELECT rowid FROM kg_entities_fts WHERE kg_entities_fts MATCH 'ValkeyBeta'"
        ).fetchall() == []
        conn.execute("INSERT INTO kg_entities_fts(kg_entities_fts) VALUES('integrity-check')")

    def test_run_schema_setup_upgrade_handles_non_json_metadata(self, migrated_db_copy):
        """run_schema_setup() upgrades v83 DBs containing '' and malformed JSON metadata cleanly."""
        from infra.db_migrations import run_schema_setup

        conn, _ = migrated_db_copy
        migrate_down(conn, target_version=83)
        conn.execute("DROP INDEX IF EXISTS idx_memories_project")
        conn.execute(
            "INSERT INTO memories (id, content, source_file, created_at, updated_at, observed_at, tenant_id, metadata) VALUES "
            "('m/w3-empty', 'e', 'm/w3-empty.md', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', 't1', ''), "
            "('m/w3-bad', 'b', 'm/w3-bad.md', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', 't1', 'not-json')"
        )
        conn.commit()

        run_schema_setup(conn)
        assert _get_schema_version(conn) == SCHEMA_VERSION
        assert conn.execute("SELECT metadata FROM memories WHERE id='m/w3-empty'").fetchone() == (None,)
        assert conn.execute("SELECT metadata FROM memories WHERE id='m/w3-bad'").fetchone() == ("not-json",)

    def test_parse_sql_file_quotes_comments_and_case_in_trigger(self, tmp_path: Path):
        """_parse_sql_file() preserves '--' and '/* */' inside quotes and handles CASE...END in triggers."""
        from infra.migration_runner import _parse_sql_file

        sql_file = tmp_path / "sample.sql"
        sql_file.write_text(
            "-- header comment\n"
            "/* block\n"
            "   comment */\n"
            "INSERT INTO t (\"col--name\", v) VALUES ('a--b', '/* keep */');\n"
            "INSERT INTO t (v) VALUES ('it''s--ok'); -- trailing comment\n"
            "CREATE TRIGGER trg AFTER INSERT ON t BEGIN\n"
            "  UPDATE t SET v = CASE WHEN NEW.v = 'x;y' THEN 'yes' ELSE 'no' END WHERE id = NEW.id;\n"
            "  INSERT INTO log (msg) VALUES ('done--1');\n"
            "END;\n",
            encoding="utf-8",
        )
        stmts = _parse_sql_file(sql_file)
        assert len(stmts) == 3
        assert "'a--b'" in stmts[0]
        assert "'/* keep */'" in stmts[0]
        assert '"col--name"' in stmts[0]
        assert "'it''s--ok'" in stmts[1]
        assert "trailing comment" not in stmts[1]
        assert stmts[2].startswith("CREATE TRIGGER trg")
        assert "CASE WHEN NEW.v = 'x;y' THEN 'yes' ELSE 'no' END" in stmts[2]
        assert "'done--1'" in stmts[2]
        assert stmts[2].endswith("END")

    def test_078_down_duplicate_fingerprint_fails_loudly_and_rolls_back_intact(self, migrated_db_copy):
        """078.down.sql raises IntegrityError on duplicate fingerprints and leaves v78 intact."""
        conn, _ = migrated_db_copy
        migrate_down(conn, target_version=78)
        assert _get_schema_version(conn) == 78

        conn.execute(
            "INSERT INTO kg_entities (id, name, entity_type, fingerprint, tenant_id) "
            "VALUES (721, 'SharedA', 'tech', 'fp-dup-78', 't1')"
        )
        conn.execute(
            "INSERT INTO kg_entities (id, name, entity_type, fingerprint, tenant_id) "
            "VALUES (722, 'SharedB', 'tech', 'fp-dup-78', 't2')"
        )
        conn.commit()

        with pytest.raises(sqlite3.IntegrityError):
            migrate_down(conn, target_version=77)

        assert _get_schema_version(conn) == 78
        assert conn.execute("PRAGMA foreign_keys").fetchone() == (1,)
        rows = conn.execute(
            "SELECT id, tenant_id FROM kg_entities WHERE fingerprint = 'fp-dup-78' ORDER BY id"
        ).fetchall()
        assert rows == [(721, "t1"), (722, "t2")]

    def test_078_down_restores_tenant_index_and_fts_triggers(self, migrated_db_copy):
        """078.down.sql restores idx_kg_entities_tenant and kg_entities_fts_{ai,ad,au} triggers."""
        conn, _ = migrated_db_copy
        migrate_down(conn, target_version=77)
        assert _get_schema_version(conn) == 77

        indexes = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='kg_entities'"
            ).fetchall()
        }
        assert "idx_kg_entities_tenant" in indexes

        triggers = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='kg_entities'"
            ).fetchall()
        }
        assert {"kg_entities_fts_ai", "kg_entities_fts_ad", "kg_entities_fts_au"}.issubset(triggers)

        conn.execute(
            "INSERT INTO kg_entities (id, name, entity_type, fingerprint, tenant_id) "
            "VALUES (731, 'RollbackAlpha', 'service', 'fp-rb-731', 't1')"
        )
        conn.execute("UPDATE kg_entities SET name = 'RollbackBeta' WHERE id = 731")
        conn.commit()
        assert conn.execute(
            "SELECT rowid FROM kg_entities_fts WHERE kg_entities_fts MATCH 'RollbackBeta'"
        ).fetchall() == [(731,)]
        conn.execute("DELETE FROM kg_entities WHERE id = 731")
        conn.commit()
        assert conn.execute(
            "SELECT rowid FROM kg_entities_fts WHERE kg_entities_fts MATCH 'RollbackBeta'"
        ).fetchall() == []

    def test_parse_sql_file_preserves_whitespace_newlines_begin_and_identifiers(self, tmp_path: Path):
        """_parse_sql_file() preserves spaces/newlines inside quotes and splits standalone BEGIN;."""
        from infra.migration_runner import _parse_sql_file

        sql_file = tmp_path / "ws.sql"
        sql_file.write_text(
            "BEGIN;\n"
            "INSERT INTO `my  table` ([my  col], \"dbl  col\", v)\n"
            "VALUES ('a   b\nc\t\td', 'x  y', 1);\n"
            "COMMIT;\n",
            encoding="utf-8",
        )
        stmts = _parse_sql_file(sql_file)
        assert len(stmts) == 3
        assert stmts[0] == "BEGIN"
        assert "`my  table`" in stmts[1]
        assert "[my  col]" in stmts[1]
        assert '"dbl  col"' in stmts[1]
        assert "'a   b\nc\t\td'" in stmts[1]
        assert "'x  y'" in stmts[1]
        assert stmts[2] == "COMMIT"

    def test_run_migrations_computes_pending_under_lock(self, tmp_path: Path, monkeypatch):
        """run_migrations() acquires _migration_lock before backfill, checksum gate, and pending calc."""
        import contextlib
        import infra.migration_runner as mr

        db_path = tmp_path / "lock_order.db"
        conn = sqlite3.connect(str(db_path))
        events: list[str] = []

        @contextlib.contextmanager
        def _trace_lock(_c):
            events.append("lock_enter")
            yield
            events.append("lock_exit")

        orig_backfill = mr._backfill_empty_checksums
        orig_enforce = mr._enforce_checksum_integrity
        orig_applied = mr._get_applied_migrations

        def _trace_backfill(c):
            events.append("backfill")
            return orig_backfill(c)

        def _trace_enforce(c):
            events.append("enforce")
            return orig_enforce(c)

        def _trace_applied(c):
            events.append("applied")
            return orig_applied(c)

        monkeypatch.setattr(mr, "_migration_lock", _trace_lock)
        monkeypatch.setattr(mr, "_backfill_empty_checksums", _trace_backfill)
        monkeypatch.setattr(mr, "_enforce_checksum_integrity", _trace_enforce)
        monkeypatch.setattr(mr, "_get_applied_migrations", _trace_applied)
        try:
            mr.run_migrations(conn)
        finally:
            conn.close()

        assert events[0] == "lock_enter"
        assert events.index("backfill") > 0
        assert events.index("enforce") > 0
        assert events.index("applied") > 0
        assert events[-1] == "lock_exit"

    def test_migration_094_unique_index_watermark_and_down_index(self, tmp_path: Path):
        """Migration 094 enforces unique (tenant_id, seq_no), creates watermarks, and restores idx_audit_tenant_ts on down."""
        from infra.migration_runner import migrate_down, run_migrations

        db_path = tmp_path / "m94_idx.db"
        conn = sqlite3.connect(str(db_path))
        try:
            run_migrations(conn)

            idx_rows = conn.execute("PRAGMA index_list(memory_audit_log)").fetchall()
            idx_map = {str(r[1]): int(r[2]) for r in idx_rows}
            assert idx_map.get("idx_memory_audit_log_tenant_seq") == 1

            wm_tbl = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='audit_chain_watermarks'"
            ).fetchone()
            assert wm_tbl is not None

            migrate_down(conn, target_version=93)
            wm_after_down = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='audit_chain_watermarks'"
            ).fetchone()
            assert wm_after_down is None
            idx_93 = {str(r[1]) for r in conn.execute("PRAGMA index_list(memory_audit_log)").fetchall()}
            assert "idx_audit_tenant_ts" in idx_93

            run_migrations(conn)
            idx_94 = {str(r[1]) for r in conn.execute("PRAGMA index_list(memory_audit_log)").fetchall()}
            assert "idx_audit_tenant_ts" in idx_94
        finally:
            conn.close()
