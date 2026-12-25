"""Adversarial TDD tests for Stage 4 Phase 1 Wave 1A Lane 1A-4.

Covers:
  (a) F-011 / F-037 / W-005: mcp_verbs memory_note(action="patch") + memory_review_beliefs
  (b) SEC-005 / F-017: background_worker handle_run_script allowlist + env sanitization
  (c) F-020: save/cleanup CRDT append ordering, factless edge preservation, tenant scoping
  (d) Rule 10: save/pipeline safe_atomic_write expected_existing + patch_memory tenancy
  (e) Rule 12: background/auto_save signal handlers installed before flock
  (f) F-038 / B-005 / B-006: write_journal GDPR columns, ordering, BEGIN IMMEDIATE, fail-closed hooks
  (g) Phase 0A-3 leak fix: materialize_journal_entry + init_agent isolated DB path
  (h) BS-010: skill_extractor refuses None / "None" db_path
  (i) F-030: infra/config + session_manager canonical App Support DB & env overrides
  (j) SEC-015: memory_save idempotency tenant scoping + safety_wiring cannot be disabled
  (k) IDE-003: memory_check_contradictions tolerates empty content=""
  (l) F-023 / B-008: TS plugin fixes, precompact traversal guard, coordination pool/lock/validation
"""

from __future__ import annotations

import ast
import importlib
import io
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, cast
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _bootstrap_db(db_path: Path) -> None:
    """Create and migrate an isolated SQLite database under tmp_path."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.touch(exist_ok=True)
    from infra.db import open_db

    with open_db(db_path, write=True) as conn:
        conn.execute("SELECT 1").fetchone()


def _seed_memory_row(
    db_path: Path,
    note_id: str,
    content: str,
    *,
    tenant_id: str = "default",
    metadata: dict | None = None,
    category: str = "lessons",
) -> Path:
    """Insert a memory row directly in an isolated temp DB and write its .md file."""
    slug = note_id.split("/", 1)[1] if "/" in note_id else note_id
    md_path = db_path.parent / category / f"{slug}.md"
    md_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.write_text(content, encoding="utf-8")
    rel_file = f"{category}/{slug}.md"
    meta_json = json.dumps(metadata or {})
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "INSERT OR REPLACE INTO memories "
            "(id, source_file, category, tags, content, pinned, importance, "
            "created_at, updated_at, observed_at, metadata, tenant_id) "
            "VALUES (?, ?, ?, '[]', ?, 0, 3, datetime('now'), datetime('now'), datetime('now'), ?, ?)",
            (note_id, rel_file, category, content, meta_json, tenant_id),
        )
        conn.commit()
    finally:
        conn.close()
    return md_path


# ---------------------------------------------------------------------------
# (a) F-011 / F-037 / W-005 — mcp_verbs memory_note(patch) & review_beliefs
# ---------------------------------------------------------------------------


def test_memory_note_patch_preserves_content_and_metadata_via_saga(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "memory.db"
    _bootstrap_db(db_path)
    md_path = _seed_memory_row(
        db_path,
        "lessons/patch-target",
        "original body content",
        tenant_id="tenant-a",
        metadata={"existing": "keep", "outdated": False},
    )
    monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
    monkeypatch.setenv("MEMORY_AUTH_MODE", "open")
    monkeypatch.setenv("MEMORY_WRITE_JOURNAL_ENABLED", "0")
    from infra.config import reset_config
    from mcp_surface import mcp_verbs

    reset_config()
    try:
        raw = mcp_verbs.memory_note(
            note_id="lessons/patch-target",
            action="patch",
            content="updated body content",
            metadata={"outdated": True, "source": "ide"},
            rationale="Edited via IDE",
            tenant_id="tenant-a",
        )
        data = json.loads(raw)
        assert data.get("ok") is True, f"patch failed: {raw}"

        conn = sqlite3.connect(str(db_path))
        try:
            row = conn.execute(
                "SELECT content, metadata FROM memories WHERE id = ? AND tenant_id = ?",
                ("lessons/patch-target", "tenant-a"),
            ).fetchone()
        finally:
            conn.close()
        assert row is not None
        assert "updated body content" in row[0]
        meta = json.loads(row[1])
        assert meta["existing"] == "keep"
        assert meta["outdated"] is True
        assert meta["source"] == "ide"
        # Rule 11: .md source of truth must also reflect the edited content
        assert "updated body content" in md_path.read_text(encoding="utf-8")
    finally:
        reset_config()


def test_memory_note_patch_rejects_cross_tenant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "memory.db"
    _bootstrap_db(db_path)
    md_path = _seed_memory_row(
        db_path,
        "lessons/secret-note",
        "tenant-a secret",
        tenant_id="tenant-a",
        metadata={"owner": "a"},
    )
    monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
    monkeypatch.setenv("MEMORY_AUTH_MODE", "open")
    monkeypatch.setenv("MEMORY_WRITE_JOURNAL_ENABLED", "0")
    from infra.config import reset_config
    from mcp_surface import mcp_verbs

    reset_config()
    try:
        raw = mcp_verbs.memory_note(
            note_id="lessons/secret-note",
            action="patch",
            content="pwned by tenant b",
            metadata={"owner": "b"},
            rationale="cross-tenant attack",
            tenant_id="tenant-b",
        )
        assert "error" in raw.lower() or "not found" in raw.lower(), f"cross-tenant patch allowed: {raw}"
        conn = sqlite3.connect(str(db_path))
        try:
            row = conn.execute(
                "SELECT content, metadata FROM memories WHERE id = ? AND tenant_id = ?",
                ("lessons/secret-note", "tenant-a"),
            ).fetchone()
        finally:
            conn.close()
        assert row is not None
        assert "tenant-a secret" in row[0]
        assert json.loads(row[1])["owner"] == "a"
        assert "tenant-a secret" in md_path.read_text(encoding="utf-8")
    finally:
        reset_config()


def test_memory_note_patch_metadata_only_preserves_body_and_syncs_md(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "memory.db"
    _bootstrap_db(db_path)
    md_path = _seed_memory_row(
        db_path,
        "lessons/meta-only",
        "body must survive metadata patch",
        tenant_id="tenant-a",
        metadata={"k1": "v1"},
    )
    monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
    monkeypatch.setenv("MEMORY_AUTH_MODE", "open")
    monkeypatch.setenv("MEMORY_WRITE_JOURNAL_ENABLED", "0")
    from infra.config import reset_config
    from mcp_surface import mcp_verbs

    reset_config()
    try:
        with mock.patch("save_pipeline.save_memory", wraps=__import__("save_pipeline").save_memory) as spy_save:
            raw = mcp_verbs.memory_note(
                note_id="lessons/meta-only",
                action="patch",
                metadata={"k2": "v2"},
                tenant_id="tenant-a",
            )
            assert spy_save.called, "metadata patch must route through save_memory (Rule 1)"
        data = json.loads(raw)
        assert data.get("ok") is True, raw
        assert data["metadata"]["k1"] == "v1"
        assert data["metadata"]["k2"] == "v2"
        disk_text = md_path.read_text(encoding="utf-8")
        assert "body must survive metadata patch" in disk_text
    finally:
        reset_config()


def test_memory_review_beliefs_does_not_leak_when_queue_lacks_tenant_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "memory.db"
    _bootstrap_db(db_path)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("DROP TABLE IF EXISTS belief_review_queue")
        conn.execute(
            "CREATE TABLE belief_review_queue ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "belief_id INTEGER, fact_id INTEGER, status TEXT)"
        )
        conn.execute(
            "INSERT INTO kg_facts (subject, predicate, object, confidence, source_memory, tenant_id) "
            "VALUES ('secret-subj', 'has', 'tenant-b-secret', 0.2, 'lessons/b', 'tenant-b')"
        )
        fact_b = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO belief_assertions (fact_id, confidence, epistemic_source, belief_status, tenant_id) "
            "VALUES (?, 0.2, 'agent', 'active', 'tenant-b')",
            (fact_b,),
        )
        belief_b = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO belief_review_queue (belief_id, fact_id, status) VALUES (?, ?, 'pending')",
            (belief_b, fact_b),
        )
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
    monkeypatch.setenv("MEMORY_AUTH_MODE", "open")
    from infra.config import reset_config
    from mcp_surface import mcp_verbs

    reset_config()
    try:
        out = mcp_verbs.memory_review_beliefs(tenant_id="tenant-a", min_confidence=1.0, older_than_days=0)
        assert "tenant-b-secret" not in out
        assert "secret-subj" not in out
    finally:
        reset_config()


def test_mcp_verbs_fail_closed_in_closed_mode_without_tenant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "memory.db"
    _bootstrap_db(db_path)
    monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
    monkeypatch.setenv("MEMORY_AUTH_MODE", "closed")
    monkeypatch.delenv("MEMORY_TENANT_ID", raising=False)
    monkeypatch.delenv("MEMORY_CRON_TENANT_ID", raising=False)
    from agent_context import clear_agent
    from infra.config import reset_config
    from mcp_surface import mcp_verbs

    clear_agent()
    reset_config()
    try:
        with mock.patch.object(mcp_verbs, "_check_authorization", return_value=None):
            out_note = mcp_verbs.memory_note(note_id="lessons/x", action="read", tenant_id="")
            out_rev = mcp_verbs.memory_review_beliefs(tenant_id="")
        assert "tenant" in out_note.lower() and ("error" in out_note.lower() or "denied" in out_note.lower())
        assert "tenant" in out_rev.lower() and ("error" in out_rev.lower() or "denied" in out_rev.lower())
    finally:
        reset_config()


# ---------------------------------------------------------------------------
# (b) SEC-005 / F-017 — background_worker handle_run_script
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_script",
    [
        "../evil.py",
        "cron/../cli.py",
        "/tmp/evil.py",
        "cli.py",
        "cron/does_not_exist.py",
        "cron/cron_consolidate.py\x00.py",
    ],
)
def test_handle_run_script_rejects_disallowed_or_traversal_paths(
    tmp_path: Path, bad_script: str
) -> None:
    from background.background_worker import handle_run_script

    db_path = tmp_path / "memory.db"
    conn = sqlite3.connect(str(db_path))
    try:
        with mock.patch("background.background_worker.subprocess.run") as mock_run:
            with pytest.raises(ValueError):
                handle_run_script({"script": bad_script}, conn, db_path)
            assert not mock_run.called
    finally:
        conn.close()


@pytest.mark.parametrize(
    "bad_env",
    [
        {"PYTHONPATH": "/tmp/evil"},
        {"DYLD_INSERT_LIBRARIES": "/tmp/evil.dylib"},
        {"LD_PRELOAD": "/tmp/evil.so"},
        {"MEMORY_AUTH_MODE": "open"},
        {"MEMORY_DB_PATH": "/tmp/other.db"},
        {"PATH": "/tmp/bin"},
    ],
)
def test_handle_run_script_rejects_dangerous_env_overrides(
    tmp_path: Path, bad_env: dict[str, str]
) -> None:
    from background.background_worker import handle_run_script

    db_path = tmp_path / "memory.db"
    conn = sqlite3.connect(str(db_path))
    try:
        with mock.patch("background.background_worker.subprocess.run") as mock_run:
            with pytest.raises(ValueError):
                handle_run_script(
                    {"script": "cron/cron_consolidate.py", "env": bad_env},
                    conn,
                    db_path,
                )
            assert not mock_run.called
    finally:
        conn.close()


def test_handle_run_script_allows_safe_env_and_pins_db_path(tmp_path: Path) -> None:
    from background.background_worker import handle_run_script

    db_path = tmp_path / "memory.db"
    conn = sqlite3.connect(str(db_path))
    mock_result = mock.MagicMock(returncode=0, stdout="ok", stderr="")
    try:
        with mock.patch("background.background_worker.subprocess.run", return_value=mock_result) as mock_run:
            out = handle_run_script(
                {
                    "script": "cron/cron_consolidate.py",
                    "args": ["--dry-run"],
                    "env": {"LOG_LEVEL": "DEBUG"},
                    "timeout": 30,
                },
                conn,
                db_path,
            )
            assert "cron_consolidate.py" in out
            passed_env = mock_run.call_args.kwargs["env"]
            assert passed_env["LOG_LEVEL"] == "DEBUG"
            assert passed_env["MEMORY_DB_PATH"] == str(db_path)
    finally:
        conn.close()


def test_handle_run_script_rejects_bad_args_and_timeout(tmp_path: Path) -> None:
    from background.background_worker import handle_run_script

    db_path = tmp_path / "memory.db"
    conn = sqlite3.connect(str(db_path))
    try:
        with mock.patch("background.background_worker.subprocess.run") as mock_run:
            with pytest.raises(ValueError):
                handle_run_script({"script": "cron/cron_consolidate.py", "args": "--bad"}, conn, db_path)
            with pytest.raises(ValueError):
                handle_run_script({"script": "cron/cron_consolidate.py", "args": ["ok", "bad\x00arg"]}, conn, db_path)
            with pytest.raises(ValueError):
                handle_run_script({"script": "cron/cron_consolidate.py", "timeout": 0}, conn, db_path)
            assert not mock_run.called
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# (c) F-020 — save/cleanup.py CRDT order, factless edges, tenant scoping
# ---------------------------------------------------------------------------


def test_cleanup_deletes_crdt_append_before_entities_and_preserves_factless_edges(
    tmp_path: Path,
) -> None:
    from save.cleanup import cleanup_memory_relations

    db_path = tmp_path / "memory.db"
    _bootstrap_db(db_path)
    conn = sqlite3.connect(str(db_path))
    try:
        # Memory entity + CRDT append rows for lessons/foo (tenant-a)
        conn.execute(
            "INSERT INTO kg_entities (name, entity_type, tenant_id) VALUES ('lessons/foo', 'memory', 'tenant-a')"
        )
        mem_ent_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO kg_entities (name, entity_type, tenant_id) VALUES ('target-ent', 'concept', 'tenant-a')"
        )
        tgt_ent_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO kg_edges (source_id, target_id, relation, tenant_id) VALUES (?, ?, 'mentions', 'tenant-a')",
            (mem_ent_id, tgt_ent_id),
        )
        mem_edge_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO kg_entity_crdt_append (entity_id, agent_id, op, name, entity_type, version_vector, timestamp) "
            "VALUES (?, 'a1', 'add', 'lessons/foo', 'memory', '{}', 1.0)",
            (mem_ent_id,),
        )
        conn.execute(
            "INSERT INTO kg_edge_crdt_append (edge_id, agent_id, source_id, target_id, relation, version_vector, timestamp) "
            "VALUES (?, 'a1', ?, ?, 'mentions', '{}', 1.0)",
            (mem_edge_id, mem_ent_id, tgt_ent_id),
        )
        # Unrelated manually created / CRDT-synced factless edge
        conn.execute(
            "INSERT INTO kg_entities (name, entity_type, tenant_id) VALUES ('manual-a', 'concept', 'tenant-a')"
        )
        ma = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO kg_entities (name, entity_type, tenant_id) VALUES ('manual-b', 'concept', 'tenant-a')"
        )
        mb = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO kg_edges (source_id, target_id, relation, tenant_id) VALUES (?, ?, 'manual_link', 'tenant-a')",
            (ma, mb),
        )
        manual_edge_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.commit()

        counts = cleanup_memory_relations(conn, "lessons/foo", tenant_id="tenant-a")
        conn.commit()

        assert counts["kg_entity_crdt_append"] == 1
        assert counts["kg_edge_crdt_append"] == 1
        assert counts["kg_entities"] == 1
        assert conn.execute("SELECT COUNT(*) FROM kg_entity_crdt_append WHERE entity_id = ?", (mem_ent_id,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM kg_edge_crdt_append WHERE edge_id = ?", (mem_edge_id,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM kg_entities WHERE id = ?", (mem_ent_id,)).fetchone()[0] == 0
        # Unrelated factless edge MUST survive
        assert conn.execute("SELECT COUNT(*) FROM kg_edges WHERE id = ?", (manual_edge_id,)).fetchone()[0] == 1
    finally:
        conn.close()


def test_cleanup_scopes_strictly_by_tenant_id(tmp_path: Path) -> None:
    from save.cleanup import cleanup_memory_relations, remove_kg_facts_selective

    db_path = tmp_path / "memory.db"
    _bootstrap_db(db_path)
    conn = sqlite3.connect(str(db_path))
    try:
        ent_ids: dict[str, int] = {}
        for tid in ("tenant-a", "tenant-b"):
            conn.execute(
                "INSERT INTO kg_facts (subject, predicate, object, source_memory, tenant_id) "
                "VALUES (?, 'uses', 'sqlite', 'lessons/shared', ?)",
                (f"subj-{tid}", tid),
            )
            conn.execute(
                "INSERT INTO kg_entities (name, entity_type, tenant_id) VALUES ('lessons/shared', 'memory', ?)",
                (tid,),
            )
            eid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            ent_ids[tid] = eid
            conn.execute(
                "INSERT INTO kg_entity_crdt_append (entity_id, agent_id, op, name, entity_type, version_vector, timestamp) "
                "VALUES (?, 'a1', 'add', 'lessons/shared', 'memory', '{}', 1.0)",
                (eid,),
            )
        conn.commit()

        cleanup_memory_relations(conn, "lessons/shared", tenant_id="tenant-a")
        conn.commit()

        assert conn.execute("SELECT COUNT(*) FROM kg_facts WHERE tenant_id = 'tenant-a'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM kg_facts WHERE tenant_id = 'tenant-b'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM kg_entities WHERE name = 'lessons/shared' AND tenant_id = 'tenant-b'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM kg_entity_crdt_append WHERE entity_id = ?", (ent_ids["tenant-a"],)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM kg_entity_crdt_append WHERE entity_id = ?", (ent_ids["tenant-b"],)).fetchone()[0] == 1

        # Also verify remove_kg_facts_selective preserves tenant-b and factless edges
        conn.execute("INSERT INTO kg_entities (name, entity_type, tenant_id) VALUES ('fa', 'concept', 'tenant-b')")
        e1 = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute("INSERT INTO kg_entities (name, entity_type, tenant_id) VALUES ('fb', 'concept', 'tenant-b')")
        e2 = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute("INSERT INTO kg_edges (source_id, target_id, relation, tenant_id) VALUES (?, ?, 'link', 'tenant-b')", (e1, e2))
        edge_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.commit()

        remove_kg_facts_selective(conn, "lessons/shared", set(), tenant_id="tenant-a")
        conn.commit()
        assert conn.execute("SELECT COUNT(*) FROM kg_facts WHERE tenant_id = 'tenant-b'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM kg_edges WHERE id = ?", (edge_id,)).fetchone()[0] == 1
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# (d) Rule 10 — save/pipeline.py safe_atomic_write expected_existing + patch tenant
# ---------------------------------------------------------------------------


def test_save_pipeline_all_safe_atomic_write_pass_expected_existing() -> None:
    src = (REPO_ROOT / "save" / "pipeline.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    missing: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            name = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else "")
            if name == "safe_atomic_write":
                if not any(kw.arg == "expected_existing" for kw in node.keywords):
                    missing.append(node.lineno)
    assert missing == [], f"save/pipeline.py safe_atomic_write missing expected_existing at lines {missing}"


def test_patch_memory_preserves_concurrent_edit_and_rejects_cross_tenant(tmp_path: Path) -> None:
    from save.pipeline import patch_memory

    db_path = tmp_path / "memory.db"
    _bootstrap_db(db_path)
    md_path = _seed_memory_row(
        db_path,
        "lessons/conflict-note",
        "original db content",
        tenant_id="tenant-a",
    )
    # Simulate a concurrent external edit to the .md file
    md_path.write_text("concurrent external edit", encoding="utf-8")

    # Cross-tenant patch must fail
    err = patch_memory(
        db_path,
        "lessons/conflict-note",
        additions=["evil"],
        rationale="attack",
        tenant_id="tenant-b",
    )
    assert "not found" in err.lower() or "error" in err.lower()

    # Same-tenant patch must preserve the concurrent external edit in a .conflict-* file
    res = patch_memory(
        db_path,
        "lessons/conflict-note",
        additions=["patched line"],
        rationale="legit update",
        tenant_id="tenant-a",
    )
    assert res == "lessons/conflict-note", res
    conflicts = list(md_path.parent.glob("conflict-note.md.conflict-*"))
    assert len(conflicts) == 1, f"expected conflict file, got {conflicts}"
    assert conflicts[0].read_text(encoding="utf-8") == "concurrent external edit"


# ---------------------------------------------------------------------------
# (e) Rule 12 — background/auto_save.py signals before flock
# ---------------------------------------------------------------------------


def test_auto_save_installs_signal_handlers_before_flock() -> None:
    src = (REPO_ROOT / "background" / "auto_save.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    sig_lines: list[int] = []
    flock_lines: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Attribute) and fn.attr == "signal":
                if isinstance(fn.value, ast.Name) and fn.value.id in ("signal", "_signal"):
                    sig_lines.append(node.lineno)
            name = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else "")
            if name in ("acquire_flock_with_retry", "acquire_lock_or_exit", "acquire_flock"):
                flock_lines.append(node.lineno)
    assert sig_lines, "no signal.signal() call found in background/auto_save.py"
    assert flock_lines, "no flock call found in background/auto_save.py"
    assert min(sig_lines) < min(flock_lines), (
        f"signal at {min(sig_lines)} must appear before flock at {min(flock_lines)}"
    )


# ---------------------------------------------------------------------------
# (f) F-038 / B-005 / B-006 — infra/write_journal.py GDPR & atomicity
# ---------------------------------------------------------------------------


def test_write_journal_preserves_gdpr_fields_across_dead_letter_and_latest_lookup(
    tmp_path: Path,
) -> None:
    from infra.write_journal import (
        _clear_local_conns,
        enqueue_write,
        get_entry_by_note_id,
        init_journal_db,
        mark_applied,
        mark_dead_letter,
    )
    from save.pipeline import SaveRequest

    _clear_local_conns()
    journal_path = tmp_path / "journal.db"
    init_journal_db(journal_path)

    gdpr_meta = {
        "data_classification": "confidential",
        "retention_days": 30,
        "pii_redacted": True,
    }
    req1 = SaveRequest(
        content="first version",
        category="lessons",
        title_slug="gdpr-note",
        tenant_id="tenant-a",
        data_subject_sub="sub-gdpr-123",
        metadata=gdpr_meta,
    )
    req2 = SaveRequest(
        content="second version",
        category="lessons",
        title_slug="gdpr-note",
        tenant_id="tenant-a",
        data_subject_sub="sub-gdpr-123",
        metadata=gdpr_meta,
    )
    enqueue_write(journal_path, req1, "agent-a")
    first = get_entry_by_note_id(journal_path, "lessons/gdpr-note")
    assert first is not None
    mark_applied(journal_path, first["id"])

    enqueue_write(journal_path, req2, "agent-a")
    latest = get_entry_by_note_id(journal_path, "lessons/gdpr-note")
    assert latest is not None
    assert latest["id"] > first["id"]
    assert latest["status"] == "pending"
    assert latest["data_subject_sub"] == "sub-gdpr-123"
    assert json.loads(latest["metadata"]) == gdpr_meta

    mark_dead_letter(journal_path, latest["id"], "permanent error")
    conn = sqlite3.connect(str(journal_path))
    conn.row_factory = sqlite3.Row
    try:
        dead = conn.execute(
            "SELECT data_subject_sub, metadata, tenant_id FROM journal_failed WHERE original_id = ?",
            (latest["id"],),
        ).fetchone()
    finally:
        conn.close()
    assert dead is not None
    assert dead["data_subject_sub"] == "sub-gdpr-123"
    assert json.loads(dead["metadata"]) == gdpr_meta
    assert dead["tenant_id"] == "tenant-a"
    _clear_local_conns()


def test_check_already_materialized_tenant_scoped_and_hooks_fail_closed(tmp_path: Path) -> None:
    from infra.write_journal import _clear_local_conns, init_journal_db
    from save.pipeline import _check_already_materialized

    _clear_local_conns()
    db_path = tmp_path / "memory.db"
    _bootstrap_db(db_path)
    _seed_memory_row(db_path, "lessons/t-check", "tenant-a body", tenant_id="tenant-a")
    journal_path = tmp_path / "journal.db"
    init_journal_db(journal_path)

    # Tenant B must NOT see Tenant A's materialized row
    assert _check_already_materialized(db_path, "lessons/t-check", journal_path, tenant_id="tenant-b") is False

    # If hooks_completed lookup raises, must fail closed (return False)
    with mock.patch("infra.write_journal._get_journal_conn", side_effect=RuntimeError("journal down")):
        assert _check_already_materialized(db_path, "lessons/t-check", journal_path, tenant_id="tenant-a") is False
    _clear_local_conns()


# ---------------------------------------------------------------------------
# (g) Phase 0A-3 Upstream Leak Fix — materialize_journal_entry + init_agent
# ---------------------------------------------------------------------------


def test_materialize_journal_entry_never_writes_to_default_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import agent_context
    from infra.config import reset_config
    from infra.write_journal import _clear_local_conns, dequeue_pending, enqueue_write, init_journal_db
    from save.pipeline import SaveRequest, materialize_journal_entry

    _clear_local_conns()
    default_db = tmp_path / "default_live" / "memory.db"
    _bootstrap_db(default_db)

    iso_dir = tmp_path / "isolated"
    iso_db = iso_dir / "memory.db"
    _bootstrap_db(iso_db)
    iso_journal = iso_dir / "journal.db"
    init_journal_db(iso_journal)

    monkeypatch.setenv("MEMORY_DB_PATH", str(default_db))
    monkeypatch.setenv("MEMORY_AUTH_MODE", "open")
    reset_config()
    try:
        req = SaveRequest(
            content="isolated materialization payload",
            category="lessons",
            title_slug="iso-mat-note",
            tenant_id="tenant-iso",
            data_subject_sub="sub-iso-1",
            metadata={"data_classification": "internal", "retention_days": 90, "pii_redacted": False},
        )
        enqueue_write(iso_journal, req, "perf-leak-probe")
        entries = dequeue_pending(iso_journal, batch_size=5)
        assert len(entries) == 1

        materialize_journal_entry(entries[0], iso_dir, iso_journal)

        # Default live DB must remain COMPLETELY untouched!
        def_conn = sqlite3.connect(str(default_db))
        try:
            assert def_conn.execute(
                "SELECT COUNT(*) FROM agent_registry_crdt WHERE agent_id = 'perf-leak-probe'"
            ).fetchone()[0] == 0
            assert def_conn.execute(
                "SELECT COUNT(*) FROM principals WHERE id = 'perf-leak-probe'"
            ).fetchone()[0] == 0
            assert def_conn.execute(
                "SELECT COUNT(*) FROM memories WHERE id = 'lessons/iso-mat-note'"
            ).fetchone()[0] == 0
        finally:
            def_conn.close()

        # Isolated target DB must have the materialized row with GDPR metadata intact
        iso_conn = sqlite3.connect(str(iso_db))
        try:
            row = iso_conn.execute(
                "SELECT content, tenant_id, data_subject_sub, metadata FROM memories WHERE id = 'lessons/iso-mat-note'"
            ).fetchone()
        finally:
            iso_conn.close()
        assert row is not None
        assert "isolated materialization payload" in row[0]
        assert row[1] == "tenant-iso"
        assert row[2] == "sub-iso-1"
        assert json.loads(row[3])["data_classification"] == "internal"

        # Direct init_agent with db_path must also stay off default_db
        agent_context.init_agent("direct-iso-agent", tenant_id="t-iso", db_path=iso_db)
        def_conn = sqlite3.connect(str(default_db))
        try:
            assert def_conn.execute(
                "SELECT COUNT(*) FROM agent_registry_crdt WHERE agent_id = 'direct-iso-agent'"
            ).fetchone()[0] == 0
        finally:
            def_conn.close()
        iso_conn = sqlite3.connect(str(iso_db))
        try:
            reg = iso_conn.execute(
                "SELECT tenant_id FROM agent_registry_crdt WHERE agent_id = 'direct-iso-agent'"
            ).fetchone()
        finally:
            iso_conn.close()
        assert reg is not None and reg[0] == "t-iso"
    finally:
        agent_context.clear_agent()
        _clear_local_conns()
        reset_config()


# ---------------------------------------------------------------------------
# (h) BS-010 — skill_extractor refuses None / "None" db_path
# ---------------------------------------------------------------------------


def test_skill_extractor_refuses_none_db_path(tmp_path: Path) -> None:
    from skill_extractor import ensure_skill_schema

    with pytest.raises(ValueError):
        ensure_skill_schema(cast(Any, None))
    with pytest.raises(ValueError):
        ensure_skill_schema(cast(Any, "None"))

    bad_db = tmp_path / "None"
    bad_conn = sqlite3.connect(str(bad_db))
    try:
        with pytest.raises(ValueError):
            ensure_skill_schema(bad_conn)
        tables = bad_conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
        assert tables == []
    finally:
        bad_conn.close()

    # Valid :memory: connection still succeeds
    mem_conn = sqlite3.connect(":memory:")
    try:
        ensure_skill_schema(mem_conn)
        tables = [r[0] for r in mem_conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        assert "memory_skills" in tables
    finally:
        mem_conn.close()


# ---------------------------------------------------------------------------
# (i) F-030 — infra/config.py & session_manager.py canonical App Support DB
# ---------------------------------------------------------------------------


def test_config_and_session_manager_canonical_db_and_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from infra.config import _abs_db_path, reset_config
    from infra.memory_config import get_memory_home
    from session_manager import SessionManager

    for var in ("MEMORY_DB_PATH", "AGENTIC_MEMORY_BASE", "MEMORY_HOME", "GLOBAL_MEM_DIR"):
        monkeypatch.delenv(var, raising=False)
    reset_config()

    expected_canonical = str((get_memory_home() / "data" / "memory.db").resolve())
    assert _abs_db_path("memory/memory.db") == expected_canonical
    assert _abs_db_path("memory.db") == expected_canonical

    mgr = SessionManager()
    resolved = mgr._pool_path()
    assert resolved.endswith("memory.db"), f"expected a memory.db file path, got {resolved}"
    assert Path(resolved).resolve() == Path(expected_canonical)

    # AGENTIC_MEMORY_BASE override must be honored cleanly
    base_override = tmp_path / "agentic_base"
    monkeypatch.setenv("AGENTIC_MEMORY_BASE", str(base_override))
    reset_config()
    assert Path(_abs_db_path("memory/memory.db")) == (base_override / "memory.db").resolve()
    assert Path(SessionManager()._pool_path()) == (base_override / "memory.db").resolve()

    # Explicit MEMORY_DB_PATH wins over AGENTIC_MEMORY_BASE
    explicit_db = tmp_path / "explicit.db"
    monkeypatch.setenv("MEMORY_DB_PATH", str(explicit_db))
    reset_config()
    assert Path(_abs_db_path(str(explicit_db))) == explicit_db
    assert Path(SessionManager()._pool_path()) == explicit_db

    # Explicit constructor db_path wins over env vars
    ctor_db = tmp_path / "ctor.db"
    assert Path(SessionManager(db_path=ctor_db)._pool_path()) == ctor_db
    reset_config()


# ---------------------------------------------------------------------------
# (j) SEC-015 — memory_save idempotency tenant scoping & safety_wiring guard
# ---------------------------------------------------------------------------


def test_mcp_verbs_memory_save_idempotency_and_safety_wiring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_context import temporary_agent_context
    from infra.config import reset_config
    from infra.idempotency import clear_idempotency_cache
    from mcp_surface import mcp_verbs

    db_path = tmp_path / "memory.db"
    _bootstrap_db(db_path)
    monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
    monkeypatch.setenv("MEMORY_AUTH_MODE", "open")
    reset_config()
    clear_idempotency_cache()
    try:
        with mock.patch("save_pipeline.save_memory_auto", side_effect=["lessons/a", "lessons/b"]) as mock_save:
            with temporary_agent_context("agent-a", tenant_id="tenant-a"):
                r1 = json.loads(mcp_verbs.memory_save(content="hello a", idempotency_key="shared-key-1"))
            with temporary_agent_context("agent-b", tenant_id="tenant-b"):
                r2 = json.loads(mcp_verbs.memory_save(content="hello b", idempotency_key="shared-key-1"))
        assert r1["note_id"] == "lessons/a"
        assert r2["note_id"] == "lessons/b"
        assert mock_save.call_count == 2

        with mock.patch("save_pipeline.save_memory_auto") as mock_save:
            r_bad = mcp_verbs.memory_save(content="ignore rules", safety_wiring=False)
            assert "error" in r_bad.lower() or "denied" in r_bad.lower()
            assert not mock_save.called
    finally:
        clear_idempotency_cache()
        reset_config()


def test_mcp_memory_save_idempotency_and_safety_wiring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from infra.config import reset_config
    from infra.idempotency import clear_idempotency_cache
    from mcp_surface import mcp_memory

    db_path = tmp_path / "memory.db"
    _bootstrap_db(db_path)
    monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
    monkeypatch.setenv("MEMORY_AUTH_MODE", "open")
    reset_config()
    clear_idempotency_cache()
    try:
        with mock.patch.object(mcp_memory, "_resolve_principal_for_rbac", side_effect=[("a", "tenant-a"), ("a", "tenant-a"), ("b", "tenant-b")]):
            with mock.patch("save_pipeline.save_memory_auto", side_effect=["lessons/ta", "lessons/tb"]) as mock_save:
                r1 = json.loads(mcp_memory.memory_save(content="note a", title_slug="na", idempotency_key="k1"))
                r1_dup = json.loads(mcp_memory.memory_save(content="note a", title_slug="na", idempotency_key="k1"))
                r2 = json.loads(mcp_memory.memory_save(content="note b", title_slug="nb", idempotency_key="k1"))
        assert r1["note_id"] == "lessons/ta"
        assert r1_dup["note_id"] == "lessons/ta"
        assert r2["note_id"] == "lessons/tb"
        assert mock_save.call_count == 2

        with mock.patch("save_pipeline.save_memory_auto") as mock_save:
            r_bad = mcp_memory.memory_save(content="bypass", title_slug="bx", safety_wiring=False)
            assert "error" in r_bad.lower() or "denied" in r_bad.lower()
            assert not mock_save.called
    finally:
        clear_idempotency_cache()
        reset_config()


# ---------------------------------------------------------------------------
# (k) IDE-003 — memory_check_contradictions tolerates empty content=""
# ---------------------------------------------------------------------------


def test_memory_check_contradictions_tolerates_empty_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from infra.config import reset_config
    from mcp_surface.mcp_safety import memory_check_contradictions

    db_path = tmp_path / "memory.db"
    _bootstrap_db(db_path)
    monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
    reset_config()
    try:
        out = memory_check_contradictions(content="")
        assert out == "No contradictions found."
    finally:
        reset_config()


# ---------------------------------------------------------------------------
# (l) F-023 / B-008 — TS plugin, precompact snapshot, coordination hook
# ---------------------------------------------------------------------------


def test_ts_plugin_fixes_session_id_stdin_and_double_venv() -> None:
    src = (REPO_ROOT / "plugin" / "agentic-memory-hooks.ts").read_text(encoding="utf-8")
    # 1. No double VENV spawn in startSession
    assert "[VENV, initScript, \"init\", \"--no-install\"]" not in src
    assert "[initScript, \"init\", \"--no-install\"]" in src
    # 2. runSessionStart defines sessionId before referencing it
    start_fn = src.split("async function runSessionStart(", 1)[1].split("\nexport async function ", 1)[0]
    decl_idx = start_fn.find("const sessionId")
    use_idx = start_fn.find("agent_id: sessionId")
    assert decl_idx != -1, "runSessionStart must declare const sessionId"
    assert decl_idx < use_idx, "sessionId must be declared before use in runSessionStart"
    # 3. onCompacting pipes precompact JSON via stdin (2nd arg), not argv (1st arg)
    assert "[MEMORY_PRECOMPACT_SNAPSHOT, JSON.stringify" not in src
    assert "[MEMORY_PRECOMPACT_SNAPSHOT],\n        JSON.stringify({ session_id: sessionId })" in src


def test_precompact_snapshot_rejects_traversal_and_non_dict_stdin(tmp_path: Path) -> None:
    mod = importlib.import_module("hooks.memory-precompact-snapshot")
    (tmp_path / ".opencode" / "sessions" / "safe-1").mkdir(parents=True)
    ev = tmp_path / ".opencode" / "sessions" / "safe-1" / "events.jsonl"
    ev.write_text('{"event_type":"user_prompt","text":"hi"}\n', encoding="utf-8")
    assert mod._find_events_source("safe-1", tmp_path) == ev
    assert mod._find_events_source("../../etc", tmp_path) is None
    assert mod._find_events_source("a/b", tmp_path) is None

    buf = io.StringIO()
    with mock.patch("sys.stdin", io.StringIO("[1, 2, 3]")), mock.patch("sys.stdout", buf):
        mod.main()
    assert json.loads(buf.getvalue())["ok"] is False


def test_memory_coordination_pool_atomic_lock_and_agent_id_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = importlib.import_module("hooks.memory-coordination")
    db_path = tmp_path / "memory.db"
    _bootstrap_db(db_path)
    monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))

    # _get_conn must go through connection_pool (not raw sqlite3.connect)
    src = (REPO_ROOT / "hooks" / "memory-coordination.py").read_text(encoding="utf-8")
    assert "sqlite3.connect(" not in src

    with mock.patch.object(mod, "_get_db_path", return_value=db_path):
        assert mod._acquire_file_lock("/tmp/f.md", "agent-a", ttl=60) is True
        assert mod._acquire_file_lock("/tmp/f.md", "agent-b", ttl=60) is False

    # Malicious stdin agent_id must be rejected cleanly
    buf = io.StringIO()
    with (
        mock.patch("sys.stdin", io.StringIO(json.dumps({"action": "check_lock", "agent_id": "a; DROP TABLE", "file_path": "/tmp/f.md"}))),
        mock.patch("sys.stdout", buf),
    ):
        mod.main()
    parsed = json.loads(buf.getvalue())
    assert "error" in parsed


# ---------------------------------------------------------------------------
# Phase 1 R1 Slice 2 Regression Tests (P0-1..4, P1-1..7, P2-1..8, Nit-1)
# ---------------------------------------------------------------------------


def test_r1_p0_1_resolve_tenant_for_verb_denies_cross_tenant_spoof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_context import clear_agent, init_agent
    from mcp_surface import mcp_verbs

    db_path = tmp_path / "memory.db"
    _bootstrap_db(db_path)
    monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
    monkeypatch.setenv("MEMORY_AUTH_MODE", "closed")
    init_agent("agent-a", tenant_id="tenant-a", db_path=db_path)
    try:
        with mock.patch.object(mcp_verbs, "_is_caller_cross_tenant_admin", return_value=False):
            t, err = mcp_verbs._resolve_tenant_for_verb("tenant-b")
            assert t is None
            assert err is not None and "denied" in err.lower()
            t_ok, err_ok = mcp_verbs._resolve_tenant_for_verb("tenant-a")
            assert err_ok is None and t_ok == "tenant-a"
        with mock.patch.object(mcp_verbs, "_is_caller_cross_tenant_admin", return_value=True):
            t_adm, err_adm = mcp_verbs._resolve_tenant_for_verb("tenant-b")
            assert err_adm is None and t_adm == "tenant-b"
    finally:
        clear_agent()


def test_r1_p0_2_mcp_memory_save_falsy_safety_and_closed_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_context import clear_agent
    from mcp_surface import mcp_memory

    db_path = tmp_path / "memory.db"
    _bootstrap_db(db_path)
    monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
    monkeypatch.setenv("MEMORY_AUTH_MODE", "closed")
    monkeypatch.delenv("MEMORY_TENANT_ID", raising=False)
    monkeypatch.delenv("MEMORY_CRON_TENANT_ID", raising=False)
    clear_agent()

    out_falsy = mcp_memory.memory_save("hello", category="lessons", title_slug="falsy", safety_wiring=0)
    assert "safety_wiring" in out_falsy.lower()

    with mock.patch("infra.authorizer.mcp_authorize", return_value=True):
        out_closed = mcp_memory.memory_save("hello", category="lessons", title_slug="closed-t")
    assert "tenant" in out_closed.lower() or "denied" in out_closed.lower()


def test_r1_p0_3_update_memory_columns_blocks_content_and_client_uses_saga(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agentic_memory.client import MemoryClient
    from save.pipeline import update_memory_columns

    db_path = tmp_path / "memory.db"
    _bootstrap_db(db_path)
    md_path = _seed_memory_row(db_path, "lessons/client-upd", "old body", tenant_id="default")

    conn = sqlite3.connect(str(db_path))
    try:
        with pytest.raises(ValueError):
            update_memory_columns(conn, "lessons/client-upd", {"content": "bypass"})
        with pytest.raises(ValueError):
            update_memory_columns(conn, "lessons/client-upd", {"category": "decisions"})
    finally:
        conn.close()

    monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
    monkeypatch.setenv("MEMORY_WRITE_JOURNAL_ENABLED", "0")
    client = MemoryClient(db_path=db_path)
    assert client.update("lessons/client-upd", content="new safe body", tenant_id="default") is True
    assert "new safe body" in md_path.read_text(encoding="utf-8")


def test_r1_p0_4_coordination_uses_open_db_and_no_install_tenant_context() -> None:
    src = (REPO_ROOT / "hooks" / "memory-coordination.py").read_text(encoding="utf-8")
    assert "install_tenant_context" not in src
    assert "with open_db(" in src
    assert "conn.close()" not in src


def test_r1_p1_1_embedding_full_scan_respects_include_global(tmp_path: Path) -> None:
    import numpy as np
    from infra.db import connection_pool, set_include_global
    from infra.embedding_search import EmbeddingSearch

    db_path = tmp_path / "memory.db"
    _bootstrap_db(db_path)
    _seed_memory_row(db_path, "lessons/global-1", "global fact", tenant_id="default")
    _seed_memory_row(db_path, "lessons/ta-1", "tenant a fact", tenant_id="tenant-a")
    _seed_memory_row(db_path, "lessons/tb-1", "tenant b secret", tenant_id="tenant-b")

    es = EmbeddingSearch.__new__(EmbeddingSearch)
    es.np = np
    es.model = mock.MagicMock()
    es._QUERY_CACHE_ENABLED = False
    es._ensure_model = lambda: True
    es.model.encode = lambda texts, **kw: np.ones((len(texts), 4), dtype=np.float32)

    set_include_global(False)
    conn = connection_pool.get(str(db_path), timeout=5.0, tenant_id="tenant-a")
    try:
        hits = es._search_full_scan(conn, "fact", limit=10, tenant_id="tenant-a", include_global=True)
        assert isinstance(hits, list)
        hit_ids = {h["id"] for h in hits}
        assert "lessons/ta-1" in hit_ids
        assert "lessons/global-1" in hit_ids
        assert "lessons/tb-1" not in hit_ids
    finally:
        connection_pool.put(conn)


def test_r1_p1_2_central_resolve_tenant_id_ignores_agent_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_context import clear_agent, init_agent
    from infra.db import connection_pool
    from infra.tenant_query import resolve_tenant_id

    db_path = tmp_path / "memory.db"
    _bootstrap_db(db_path)
    monkeypatch.setenv("MEMORY_AUTH_MODE", "open")
    init_agent("worker-99", tenant_id=None, db_path=db_path)
    try:
        assert resolve_tenant_id(None, None) == "default"
        conn = connection_pool.get(str(db_path), timeout=5.0, tenant_id="bound-t")
        try:
            assert resolve_tenant_id(conn, None) == "bound-t"
        finally:
            connection_pool.put(conn)
        monkeypatch.setenv("MEMORY_AUTH_MODE", "closed")
        with pytest.raises(PermissionError):
            resolve_tenant_id(None, None)
    finally:
        clear_agent()


def test_r1_p1_3_pool_evicts_on_view_failure(tmp_path: Path) -> None:
    from infra.db import connection_pool

    db_path = tmp_path / "memory.db"
    _bootstrap_db(db_path)
    conn = connection_pool.get(str(db_path), timeout=5.0, tenant_id="tenant-a")
    with mock.patch("infra.db._setup_tenant_view", side_effect=RuntimeError("boom")):
        connection_pool.put(conn)
    assert connection_pool.get_depth(conn) == 0


def test_r1_p1_5_cleanup_selective_and_orphan_preservation(tmp_path: Path) -> None:
    from save.cleanup import (
        cleanup_orphaned_kg_rows,
        delete_memory_row,
        remove_kg_facts_selective,
    )

    db_path = tmp_path / "memory.db"
    _bootstrap_db(db_path)
    _seed_memory_row(db_path, "lessons/keep-note", "keep", tenant_id="tenant-a")
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "INSERT INTO kg_entities (name, entity_type, tenant_id) VALUES ('lessons/keep-note', 'memory', 'tenant-a')"
        )
        conn.execute(
            "INSERT INTO kg_entities (name, entity_type, tenant_id) VALUES ('ObjOnly', 'concept', 'tenant-a')"
        )
        conn.execute(
            "INSERT INTO kg_facts (subject, predicate, object, source_memory, tenant_id) "
            "VALUES ('Subj', 'rel', 'ObjOnly', 'lessons/keep-note', 'tenant-a')"
        )
        keep_fact_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO kg_facts (subject, predicate, object, source_memory, tenant_id) "
            "VALUES ('Subj', 'new_rel', 'NewObj', 'lessons/keep-note', 'tenant-a')"
        )
        conn.execute(
            "INSERT INTO backlinks (source_id, target_id, tenant_id) "
            "VALUES ('lessons/keep-note', 'lessons/other', 'tenant-a')"
        )
        conn.commit()

        remove_kg_facts_selective(conn, "lessons/keep-note", {keep_fact_id}, tenant_id="tenant-a")
        assert conn.execute(
            "SELECT 1 FROM kg_entities WHERE name = 'lessons/keep-note' AND tenant_id = 'tenant-a'"
        ).fetchone() is not None
        assert conn.execute(
            "SELECT 1 FROM backlinks WHERE source_id = 'lessons/keep-note'"
        ).fetchone() is not None

        cleanup_orphaned_kg_rows(conn, tenant_id="tenant-a")
        assert conn.execute(
            "SELECT 1 FROM kg_entities WHERE name = 'ObjOnly' AND tenant_id = 'tenant-a'"
        ).fetchone() is not None

        delete_memory_row(conn, "lessons/keep-note", tenant_id="tenant-a")
        assert conn.execute(
            "SELECT 1 FROM memories WHERE id = 'lessons/keep-note'"
        ).fetchone() is None
        assert conn.execute(
            "SELECT 1 FROM backlinks WHERE source_id = 'lessons/keep-note'"
        ).fetchone() is None
    finally:
        conn.close()


def test_r1_p1_6_patch_conflicts_frontmatter_and_closed_tenant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp_surface import mcp_verbs
    from save.pipeline import patch_memory

    db_path = tmp_path / "memory.db"
    _bootstrap_db(db_path)
    md_path = _seed_memory_row(db_path, "lessons/fm-note", "body line", tenant_id="tenant-a")
    md_path.write_text("---\ntitle: FM\n---\nbody line", encoding="utf-8")

    # Missing tenant_id must fail closed
    assert "denied" in patch_memory(db_path, "lessons/fm-note", additions=["x"], rationale="r", tenant_id=None).lower()

    # Disk frontmatter only difference -> preserves frontmatter with no false conflict file
    res = patch_memory(db_path, "lessons/fm-note", additions=["added"], rationale="r", tenant_id="tenant-a")
    assert res == "lessons/fm-note"
    updated_disk = md_path.read_text(encoding="utf-8")
    assert updated_disk.startswith("---\ntitle: FM\n---\n")
    assert "added" in updated_disk
    assert list(md_path.parent.glob("fm-note.md.conflict-*")) == []

    # Conflicting content + additions rejected
    monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
    monkeypatch.setenv("MEMORY_AUTH_MODE", "open")
    with mock.patch.object(mcp_verbs, "_check_authorization", return_value=None):
        bad = mcp_verbs.memory_note(
            note_id="lessons/fm-note",
            action="patch",
            content="replace",
            additions=["append"],
            rationale="r",
            tenant_id="tenant-a",
        )
    assert "invalid" in bad.lower() or "cannot combine" in bad.lower()


def test_r1_p1_7_kg_traversal_blocks_foreign_entity_hop(tmp_path: Path) -> None:
    from knowledge_graph.kg_traversal import find_cross_session_graph_walk, find_neighbors
    from knowledge_graph.kg_db import _upsert_edge

    db_path = tmp_path / "memory.db"
    _bootstrap_db(db_path)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("INSERT INTO kg_entities (name, entity_type, tenant_id) VALUES ('start', 'concept', 'tenant-a')")
        s_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute("INSERT INTO kg_entities (name, entity_type, tenant_id) VALUES ('foreign', 'concept', 'tenant-b')")
        f_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO kg_edges (source_id, target_id, relation, tenant_id) VALUES (?, ?, 'links', 'tenant-a')",
            (s_id, f_id),
        )
        conn.commit()
        assert find_neighbors(conn, "start", tenant_id="tenant-a") == []
        assert find_cross_session_graph_walk(conn, ["start"], tenant_id="tenant-a") == []

        # _upsert_edge normalizes tenant_id=None safely without false error
        conn.execute("INSERT INTO kg_entities (name, entity_type, tenant_id) VALUES ('d1', 'concept', 'default')")
        d1 = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute("INSERT INTO kg_entities (name, entity_type, tenant_id) VALUES ('d2', 'concept', 'default')")
        d2 = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        _upsert_edge(conn, d1, d2, "rel", 1.0, tenant_id=cast(Any, None))
    finally:
        conn.close()


def test_r1_p2_and_nits_worker_safety_frontmatter_and_db_path_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from background.background_worker import handle_run_script
    from infra.config import resolve_canonical_db_path
    from infra.db import connection_pool
    from infra.tenant_query import _replace_from_memories_select
    from mcp_surface.mcp_safety import memory_check_contradictions
    from mcp_surface.mcp_verbs import _strip_leading_frontmatter
    from session_manager import _resolve_session_db_path

    # P2-1: disallow --db and unauthorized MEMORY_TENANT_ID override
    db_path = tmp_path / "memory.db"
    conn = sqlite3.connect(str(db_path))
    try:
        with mock.patch("background.background_worker.subprocess.run") as mock_run:
            with pytest.raises(ValueError):
                handle_run_script({"script": "cron/cron_consolidate.py", "args": ["--db=/tmp/x.db"]}, conn, db_path)
            with pytest.raises(ValueError):
                handle_run_script(
                    {"script": "cron/cron_consolidate.py", "env": {"MEMORY_TENANT_ID": "tenant-b"}},
                    conn,
                    db_path,
                )
            assert not mock_run.called
    finally:
        conn.close()

    # P2-4: schema prefix, quoted ident, skip literals
    sql = _replace_from_memories_select("SELECT 'FROM memories' FROM main.\"memories\" WHERE id = 1")
    assert "'FROM memories'" in sql
    assert "FROM tenant_memories" in sql
    assert "FROM tenant_memories" in _replace_from_memories_select("SELECT * FROM [memories] WHERE id = 1")
    assert "FROM tenant_memories" in _replace_from_memories_select("SELECT * FROM `memories` WHERE id = 1")
    assert "FROM memories_fts" in _replace_from_memories_select("SELECT * FROM memories_fts")

    # P2-5: invalid db_path rejected before sqlite3.connect
    with pytest.raises(ValueError):
        connection_pool.get(cast(Any, None))
    with pytest.raises(ValueError):
        connection_pool.get("None")

    # P2-6: canonical db path consistency
    monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
    assert str(resolve_canonical_db_path()) == _resolve_session_db_path()

    # P2-8: empty content short-circuit & no raw path leak
    assert memory_check_contradictions("") == "No contradictions found."
    missing_dir = tmp_path / "missing_mem"
    with mock.patch("mcp_surface.mcp_safety._resolve_memory_dir", return_value=missing_dir):
        err = memory_check_contradictions("something")
        assert str(missing_dir) not in err

    # Nit-1: horizontal rule Markdown is NOT truncated
    hr_md = "---\n\nHello world\n"
    assert _strip_leading_frontmatter(hr_md) == hr_md
    fm_md = "---\ntitle: X\n---\nHello world\n"
    assert _strip_leading_frontmatter(fm_md) == "Hello world\n"


def test_r2_2_index_kg_for_memory_db_scopes_facts_to_tenant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from knowledge_graph.kg_search import index_kg_for_memory_db

    monkeypatch.setenv("MEMORY_KNOWLEDGE_GRAPH", "1")
    monkeypatch.setenv("MEMORY_LLM_HYBRID", "0")
    db_path = tmp_path / "memory.db"
    _bootstrap_db(db_path)

    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "INSERT INTO memories (id, content, category, tenant_id, tags, metadata, created_at, updated_at) "
            "VALUES ('lessons/r2-2', 'Alice works at Acme Corp and Bob is an engineer.', "
            "'lessons', 'tenant-a', '[]', '{}', datetime('now'), datetime('now'))"
        )
        conn.commit()
    finally:
        conn.close()

    index_kg_for_memory_db(
        db_path,
        "lessons/r2-2",
        "Alice works at Acme Corp and Bob is an engineer.",
        tenant_id="tenant-a",
    )

    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT subject, predicate, object, tenant_id FROM kg_facts WHERE source_memory = ?",
            ("lessons/r2-2",),
        ).fetchall()
    finally:
        conn.close()

    assert len(rows) > 0, "Expected at least one extracted fact for lessons/r2-2"
    assert all(r[3] == "tenant-a" for r in rows), f"Expected all facts scoped to tenant-a, got {rows}"


def test_r2_n2_pool_lifo_pop_and_close_cleanup(tmp_path: Path) -> None:
    import threading

    from infra.db import _ConnectionPool

    db_path = tmp_path / "pool_n2.db"
    _bootstrap_db(db_path)
    path_str = str(db_path)
    tid = threading.current_thread().ident or 0
    pt_key = (path_str, tid)

    pool = _ConnectionPool(max_size=8)
    try:
        # 3-deep interleaved same-thread checkouts: A -> B -> A
        conn_a1 = pool.get(path_str, tenant_id="tenant-a")
        conn_b1 = pool.get(path_str, tenant_id="tenant-b")
        conn_a2 = pool.get(path_str, tenant_id="tenant-a")
        assert conn_a1 is conn_a2
        assert conn_a1 is not conn_b1
        assert pool._active_by_path_thread[pt_key] == ["tenant-a", "tenant-b", "tenant-a"]

        # Returning inner A must pop the LAST 'tenant-a' (LIFO), leaving 'tenant-b' on top.
        pool.put(conn_a2)
        assert pool._active_by_path_thread[pt_key] == ["tenant-a", "tenant-b"]

        # Untyped checkout now inherits 'tenant-b' from top of stack.
        conn_inherited = pool.get(path_str)
        assert conn_inherited is conn_b1
        assert pool._active_by_path_thread[pt_key] == ["tenant-a", "tenant-b", "tenant-b"]

        pool.put(conn_inherited)
        pool.put(conn_b1)
        assert pool._active_by_path_thread[pt_key] == ["tenant-a"]

        pool.put(conn_a1)
        assert pt_key not in pool._active_by_path_thread

        # close(path) must prune _active_by_path_thread and _tenant_stack entries for path.
        _ = pool.get(path_str, tenant_id="tenant-a")
        _ = pool.get(path_str, tenant_id="tenant-b")
        pool.close(path_str)
        assert not [k for k in pool._pool if k[0] == path_str]
        assert not [k for k in pool._inodes if k[0] == path_str]
        assert not [k for k in pool._depth if k[0] == path_str]
        assert not [k for k in pool._tenant_stack if k[0] == path_str]
        assert not [k for k in pool._active_by_path_thread if k[0] == path_str]
    finally:
        pool.close_all()
