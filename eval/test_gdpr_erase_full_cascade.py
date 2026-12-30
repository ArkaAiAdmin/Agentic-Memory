"""GDPR Right-to-Be-Forgotten: full cascade deletion test.

Verifies that gdpr_erase wipes all tenant-scoped data:
  - memories
  - kg_facts, kg_entities, kg_edges (reachable via source_memory)
  - backlinks
  - memory_audit_log
  - gdpr_requests tracking entry
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path
from typing import Generator

import pytest

sys.path.insert(
    0,
    str(os.environ.get("MEMORY_INSTALL_ROOT", os.path.expanduser("~/.config/agentic-memory"))),
)
from infra.memory_config import install_root
sys.path.insert(0, str(install_root()))


def _bootstrap_db(p: Path) -> None:
    from infra.db import open_db
    from infra.migration_runner import run_migrations
    from fact.fact_schema import ensure_facts_schema
    with open_db(p, timeout=10.0) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA foreign_keys=ON")
        run_migrations(db)
        ensure_facts_schema(db)
        db.commit()


@pytest.fixture
def db_path() -> Generator[Path, None, None]:
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    p = Path(tmp.name)
    try:
        _bootstrap_db(p)
        yield p
    finally:
        p.unlink(missing_ok=True)


def _seed_tenant_data(conn: sqlite3.Connection, tenant_id: str = "tenant-a", prefix: str = "a",
                      data_subject_sub: str = "user@a.com") -> None:
    """Insert memories + KG rows for a tenant."""
    mem_id = f"{prefix}-mem-1"
    conn.execute(
        "INSERT INTO memories (id, content, source_file, tags, created_at, tenant_id, data_subject_sub) "
        "VALUES (?, ?, ?, ?, datetime('now'), ?, ?)",
        (mem_id, f"{prefix} memory content", f"/tmp/{prefix}_memory.md", "tag1", tenant_id, data_subject_sub),
    )
    conn.execute(
        "INSERT INTO kg_entities (name, entity_type, created_at, tenant_id) VALUES (?, ?, datetime('now'), ?)",
        (f"{prefix} Entity", "person", tenant_id),
    )
    ent_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute(
        "INSERT INTO kg_facts (subject, predicate, object, source_memory, "
        "subject_entity_id, object_entity_id, fact_type, tenant_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (f"{prefix} Subject", "works_at", f"{prefix} Corp",
         mem_id, ent_id, ent_id, "observation", tenant_id),
    )


@pytest.mark.gdpr
class TestGDPREraseFullCascade:
    """Verify all known table types are wiped for a tenant."""

    def test_deletes_memories(self, db_path: Path):
        from infra.gdpr import gdpr_erase
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys=ON")
        _seed_tenant_data(conn, tenant_id="tenant-a", prefix="a")
        _seed_tenant_data(conn, tenant_id="tenant-b", prefix="b")
        conn.commit()
        result = gdpr_erase(conn, principal_id="p1", data_subject_sub="user@a.com", tenant_id="tenant-a")
        conn.close()
        assert result["status"] == "completed"
        assert result["rows_deleted"]["memories"] >= 1

    def test_deletes_kg_facts(self, db_path: Path):
        from infra.gdpr import gdpr_erase
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys=ON")
        _seed_tenant_data(conn, tenant_id="tenant-a", prefix="a")
        conn.commit()
        result = gdpr_erase(conn, principal_id="p1", data_subject_sub="user@a.com", tenant_id="tenant-a")
        remaining = conn.execute("SELECT COUNT(*) FROM kg_facts").fetchone()[0]
        conn.close()
        assert result["status"] == "completed"
        assert result["rows_deleted"]["kg_facts"] >= 1
        assert remaining == 0

    def test_preserves_other_tenant(self, db_path: Path):
        from infra.gdpr import gdpr_erase
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys=ON")
        _seed_tenant_data(conn, tenant_id="tenant-a", prefix="a")
        _seed_tenant_data(conn, tenant_id="tenant-b", prefix="b")
        conn.commit()
        result = gdpr_erase(conn, principal_id="p1", data_subject_sub="user@a.com", tenant_id="tenant-a")
        other_mems = conn.execute(
            "SELECT COUNT(*) FROM memories WHERE tenant_id='tenant-b'"
        ).fetchone()[0]
        conn.close()
        assert result["status"] == "completed"
        assert other_mems == 1

    def test_records_gdpr_request(self, db_path: Path):
        from infra.gdpr import gdpr_erase
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys=ON")
        _seed_tenant_data(conn, tenant_id="tenant-a", prefix="a")
        conn.commit()
        result = gdpr_erase(conn, principal_id="p1", data_subject_sub="user@a.com", tenant_id="tenant-a")
        row = conn.execute(
            "SELECT id, status, deletion_certificate_json FROM gdpr_requests WHERE id=?",
            (result["request_id"],),
        ).fetchone()
        conn.close()
        assert row is not None
        assert row[1] == "completed"
        cert = json.loads(row[2])
        assert cert["data_subject_hash"] == result["data_subject_hash"]
        assert cert["certificate_hash"] != ""

    def test_deletes_backlinks(self, db_path: Path):
        from infra.gdpr import gdpr_erase
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys=ON")
        _seed_tenant_data(conn, tenant_id="tenant-a", prefix="a")
        mem_id = "a-mem-1"
        conn.execute(
            "INSERT INTO backlinks (source_id, target_id) VALUES (?, ?)",
            (mem_id, "other-note"),
        )
        conn.commit()
        result = gdpr_erase(conn, principal_id="p1", data_subject_sub="user@a.com", tenant_id="tenant-a")
        remaining = conn.execute("SELECT COUNT(*) FROM backlinks").fetchone()[0]
        conn.close()
        assert result["status"] == "completed"
        assert remaining == 0

    def test_anonymizes_memory_audit_log(self, db_path: Path):
        from infra.gdpr import gdpr_erase
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute(
            "INSERT INTO memories (id, content, tenant_id, data_subject_sub) VALUES (?, ?, ?, ?)",
            ("audit-mem", "test", "tenant-a", "user@a.com"),
        )
        conn.execute(
            "INSERT INTO memory_audit_log (ts, tool, args, latency_ms, tenant_id, principal_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (1712345678.0, "gdpr_test", "{}", 0.0, "tenant-a", "user@a.com"),
        )
        conn.commit()
        result = gdpr_erase(conn, principal_id="p1", data_subject_sub="user@a.com", tenant_id="tenant-a")
        rows = conn.execute(
            "SELECT principal_id, args FROM memory_audit_log WHERE tenant_id='tenant-a'"
        ).fetchall()
        conn.close()
        assert result["status"] == "completed"
        assert len(rows) == 1, "audit row must be preserved (anonymized, not deleted)"
        assert rows[0][0].startswith("erased-subject-"), (
            f"principal_id must be tombstone: {rows[0][0]}"
        )
        assert rows[0][1] == '{"redacted": true}', (
            f"args must be redacted: {rows[0][1]}"
        )

    def test_multi_store_canary_erased_and_tenant_b_survives(self, tmp_path: Path):
        """Canary seeded across DB, KG, memory_events, journal.db, .md + .conflict-* is purged for Tenant A only."""
        from infra.gdpr import gdpr_erase, verify_certificate
        from infra.write_journal import _get_journal_conn, init_journal_db

        canary = "CANARY_W6_A2B_MULTISTORE_77412"
        keep_marker = "TENANT_B_SURVIVOR_MARKER_88123"
        db_path = tmp_path / "memory.db"
        journal_path = tmp_path / "journal.db"
        key_path = tmp_path / "gdpr_signing.pem"
        notes_dir = tmp_path / "notes"
        notes_dir.mkdir()

        a_md = notes_dir / "alice-canary.md"
        a_conflict = notes_dir / "alice-canary.md.conflict-999-1700000000"
        b_md = notes_dir / "bob-keep.md"
        a_md.write_text(f"# Alice\n{canary}\n", encoding="utf-8")
        a_conflict.write_text(f"# Conflict\n{canary}\n", encoding="utf-8")
        b_md.write_text(f"# Bob\n{keep_marker}\n", encoding="utf-8")

        _bootstrap_db(db_path)
        init_journal_db(journal_path)
        jconn = _get_journal_conn(journal_path)
        try:
            jconn.execute(
                "INSERT INTO write_journal (note_id, agent_id, category, title_slug, content, tenant_id, data_subject_sub) "
                "VALUES (?, 'ag', 'notes', 'alice-canary', ?, 'tenant-a', 'alice@a.com')",
                ("a-mem-1", canary),
            )
            jconn.execute(
                "INSERT INTO journal_failed (note_id, agent_id, category, title_slug, content, tenant_id, data_subject_sub, error) "
                "VALUES (?, 'ag', 'notes', 'alice-canary', ?, 'tenant-a', 'alice@a.com', 'boom')",
                ("a-mem-1", canary),
            )
            jconn.execute(
                "INSERT INTO write_journal (note_id, agent_id, category, title_slug, content, tenant_id, data_subject_sub) "
                "VALUES (?, 'ag', 'notes', 'bob-keep', ?, 'tenant-b', 'bob@b.com')",
                ("b-mem-1", keep_marker),
            )
            jconn.commit()

            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute("PRAGMA foreign_keys=ON")
                conn.execute(
                    "INSERT INTO memories (id, content, source_file, tags, created_at, tenant_id, data_subject_sub) "
                    "VALUES (?, ?, ?, 'tag1', datetime('now'), 'tenant-a', 'alice@a.com')",
                    ("a-mem-1", f"mem {canary}", "notes/alice-canary.md"),
                )
                conn.execute(
                    "INSERT INTO memories (id, content, source_file, tags, created_at, tenant_id, data_subject_sub) "
                    "VALUES (?, ?, ?, 'tag1', datetime('now'), 'tenant-b', 'bob@b.com')",
                    ("b-mem-1", f"mem {keep_marker}", "notes/bob-keep.md"),
                )
                conn.execute(
                    "INSERT INTO kg_entities (name, entity_type, created_at, tenant_id) VALUES (?, 'person', datetime('now'), 'tenant-a')",
                    (f"Entity {canary}",),
                )
                a_ent_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
                conn.execute(
                    "INSERT INTO kg_entities (name, entity_type, created_at, tenant_id) VALUES (?, 'person', datetime('now'), 'tenant-b')",
                    (f"Entity {keep_marker}",),
                )
                b_ent_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
                conn.execute(
                    "INSERT INTO kg_facts (subject, predicate, object, source_memory, subject_entity_id, object_entity_id, fact_type, tenant_id) "
                    "VALUES (?, 'knows', ?, 'a-mem-1', ?, ?, 'observation', 'tenant-a')",
                    (f"Sub {canary}", canary, a_ent_id, a_ent_id),
                )
                conn.execute(
                    "INSERT INTO kg_facts (subject, predicate, object, source_memory, subject_entity_id, object_entity_id, fact_type, tenant_id) "
                    "VALUES (?, 'knows', ?, 'b-mem-1', ?, ?, 'observation', 'tenant-b')",
                    (f"Sub {keep_marker}", keep_marker, b_ent_id, b_ent_id),
                )
                conn.execute(
                    "INSERT INTO kg_edges (source_id, target_id, relation, weight, tenant_id) VALUES (?, ?, ?, 1.0, 'tenant-a')",
                    (a_ent_id, a_ent_id, f"rel_{canary}"),
                )
                conn.execute(
                    "INSERT INTO kg_edges (source_id, target_id, relation, weight, tenant_id) VALUES (?, ?, ?, 1.0, 'tenant-b')",
                    (b_ent_id, b_ent_id, f"rel_{keep_marker}"),
                )
                conn.execute(
                    "INSERT INTO memory_events (event_type, note_id, payload) VALUES ('saved', 'a-mem-1', ?)",
                    (json.dumps({"content": canary}),),
                )
                conn.execute(
                    "INSERT INTO memory_events (event_type, note_id, payload) VALUES ('saved', 'b-mem-1', ?)",
                    (json.dumps({"content": keep_marker}),),
                )
                conn.commit()

                # Positive pre-condition: canary present in every store before erase.
                assert a_md.exists() and a_conflict.exists() and b_md.exists()
                assert conn.execute("SELECT COUNT(*) FROM memories WHERE content LIKE ?", (f"%{canary}%",)).fetchone()[0] == 1
                assert conn.execute("SELECT COUNT(*) FROM kg_facts WHERE object LIKE ?", (f"%{canary}%",)).fetchone()[0] == 1
                assert conn.execute("SELECT COUNT(*) FROM kg_entities WHERE name LIKE ?", (f"%{canary}%",)).fetchone()[0] == 1
                assert conn.execute("SELECT COUNT(*) FROM kg_edges WHERE relation LIKE ?", (f"%{canary}%",)).fetchone()[0] == 1
                assert conn.execute("SELECT COUNT(*) FROM memory_events WHERE payload LIKE ?", (f"%{canary}%",)).fetchone()[0] >= 1
                assert jconn.execute("SELECT COUNT(*) FROM write_journal WHERE content LIKE ?", (f"%{canary}%",)).fetchone()[0] == 1
                assert jconn.execute("SELECT COUNT(*) FROM journal_failed WHERE content LIKE ?", (f"%{canary}%",)).fetchone()[0] == 1

                result = gdpr_erase(
                    conn,
                    principal_id="dpo-1",
                    data_subject_sub="alice@a.com",
                    tenant_id="tenant-a",
                    db_path=db_path,
                    journal_path=journal_path,
                    key_path=key_path,
                )
                assert result["status"] == "completed"
                assert verify_certificate(result, key_path=key_path) is True
                assert result["md_files_deleted"] >= 2

                # Zero canary hits across every store post-erase.
                assert not a_md.exists(), "Tenant A .md file must be deleted"
                assert not a_conflict.exists(), "Tenant A .conflict-* file must be deleted"
                assert conn.execute("SELECT COUNT(*) FROM memories WHERE content LIKE ?", (f"%{canary}%",)).fetchone()[0] == 0
                assert conn.execute("SELECT COUNT(*) FROM kg_facts WHERE object LIKE ? OR subject LIKE ?", (f"%{canary}%", f"%{canary}%")).fetchone()[0] == 0
                assert conn.execute("SELECT COUNT(*) FROM kg_entities WHERE name LIKE ?", (f"%{canary}%",)).fetchone()[0] == 0
                assert conn.execute("SELECT COUNT(*) FROM kg_edges WHERE relation LIKE ?", (f"%{canary}%",)).fetchone()[0] == 0
                assert conn.execute("SELECT COUNT(*) FROM memory_events WHERE payload LIKE ?", (f"%{canary}%",)).fetchone()[0] == 0
                assert jconn.execute("SELECT COUNT(*) FROM write_journal WHERE content LIKE ?", (f"%{canary}%",)).fetchone()[0] == 0
                assert jconn.execute("SELECT COUNT(*) FROM journal_failed WHERE content LIKE ?", (f"%{canary}%",)).fetchone()[0] == 0

                # Tenant B survives intact across every store.
                assert b_md.exists(), "Tenant B .md file must survive"
                assert conn.execute("SELECT COUNT(*) FROM memories WHERE content LIKE ?", (f"%{keep_marker}%",)).fetchone()[0] == 1
                assert conn.execute("SELECT COUNT(*) FROM kg_facts WHERE object LIKE ?", (f"%{keep_marker}%",)).fetchone()[0] == 1
                assert conn.execute("SELECT COUNT(*) FROM kg_entities WHERE name LIKE ?", (f"%{keep_marker}%",)).fetchone()[0] == 1
                assert conn.execute("SELECT COUNT(*) FROM kg_edges WHERE relation LIKE ?", (f"%{keep_marker}%",)).fetchone()[0] == 1
                assert conn.execute("SELECT COUNT(*) FROM memory_events WHERE payload LIKE ?", (f"%{keep_marker}%",)).fetchone()[0] >= 1
                assert jconn.execute("SELECT COUNT(*) FROM write_journal WHERE content LIKE ?", (f"%{keep_marker}%",)).fetchone()[0] == 1
            finally:
                conn.close()
        finally:
            jconn.close()
