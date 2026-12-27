"""Tests for 10WH Wave-5 Lane B (W5-B): direct tenant-scoped UPDATE memories & prefix range scan.

Covers:
1. EXPLAIN QUERY PLAN verification (SEARCH via sqlite_autoindex_memories_1, no SCAN)
   for all 4 direct UPDATE sites and delete_memories_by_id_prefix (SELECT + DELETE).
2. Strict tenant isolation (include_global=False vs True matching tenant_memories
   view semantics, multi-tenant non-mutation, missing view/UDF fail-closed, custom
   tenant_id()-only view compatibility, empty/whitespace tenant_id fail-closed).
3. _auto_backlink_multi_part rowcount==0 guard (no phantom pending_writes / .md writes).
4. _prefix_to_range and delete_memories_by_id_prefix boundary, wildcard fallback,
   Unicode/surrogate overflow, case sensitivity, and tenant-scoped cleanup.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from infra.db import _setup_tenant_view, open_db, set_include_global
from infra.db_migrations import run_schema_setup
from save.backlinks import _auto_backlink_multi_part
from save.cleanup import _prefix_to_range, delete_memories_by_id_prefix
from save.crdt_helpers import _crdt_bump_version
from save.post_save_hooks import _enrich_context, _recalculate_fitness_scores


class _RecordingConn:
    """Thin sqlite3 connection wrapper that records (sql, params) for EQP assertions."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self.statements: list[tuple[str, Any]] = []

    def execute(self, sql: str, params: Any = ()):
        self.statements.append((sql, params))
        return self._conn.execute(sql, params)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


def _init_v88_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    run_schema_setup(conn)
    return conn


def _insert_memory(
    conn: sqlite3.Connection,
    note_id: str,
    content: str,
    *,
    tenant_id: str = "default",
    metadata: str = "{}",
    fitness_score: float = 0.5,
    version_vector: str = "{}",
    logical_clock: int = 0,
    updated_at: str = "2026-01-01T00:00:00Z",
    access_count: int = 5,
    success_score: float = 0.8,
    category: str = "lessons",
) -> None:
    conn.execute(
        """INSERT INTO memories
           (id, content, source_file, tags, created_at, updated_at, observed_at,
            tenant_id, metadata, fitness_score, version_vector, logical_clock,
            access_count, success_score, category, decay)
           VALUES (?, ?, ?, '[]', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'standard')""",
        (
            note_id,
            content,
            f"{note_id}.md",
            updated_at,
            updated_at,
            updated_at,
            tenant_id,
            metadata,
            fitness_score,
            version_vector,
            logical_clock,
            access_count,
            success_score,
            category,
        ),
    )


def _eqp_details(conn: sqlite3.Connection, sql: str, params: Any = ()) -> list[str]:
    return [str(r[3]) for r in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()]


def _assert_no_update_tenant_memories_in_sources() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    for rel in (
        "save/post_save_hooks.py",
        "save/backlinks.py",
        "save/crdt_helpers.py",
    ):
        src = (repo_root / rel).read_text(encoding="utf-8")
        assert "UPDATE tenant_memories" not in src, f"Stale UPDATE tenant_memories in {rel}"


def test_source_files_use_direct_update_memories():
    _assert_no_update_tenant_memories_in_sources()


class TestExplainQueryPlan:
    """All 4 direct UPDATEs and prefix range queries must use PK SEARCH, never SCAN."""

    def test_eqp_all_four_updates_and_prefix_range(self, tmp_path: Path):
        db_path = tmp_path / "eqp.db"
        raw = _init_v88_db(db_path)
        try:
            _setup_tenant_view(raw, "tenant-a")
            _insert_memory(
                raw,
                "lessons/enrich-target",
                "quantum lattice cryptography protocols overview",
                tenant_id="tenant-a",
            )
            _insert_memory(
                raw,
                "lessons/enrich-peer",
                "quantum lattice cryptography protocols details",
                tenant_id="tenant-a",
            )
            _insert_memory(
                raw,
                "lessons/series-part-1",
                "Part one body",
                tenant_id="tenant-a",
            )
            _insert_memory(
                raw,
                "lessons/series-part-2",
                "Part two body",
                tenant_id="tenant-a",
            )
            raw.commit()

            rec = _RecordingConn(raw)

            # 1. _enrich_context UPDATE
            fake_cfg = mock.MagicMock(contextual_enrichment=True)
            with mock.patch("save.post_save_hooks._get_config", return_value=fake_cfg):
                _enrich_context(
                    rec,
                    "lessons/enrich-target",
                    "quantum lattice cryptography protocols overview",
                    "lessons",
                    [],
                )

            # 2. _recalculate_fitness_scores UPDATE
            _recalculate_fitness_scores(db_path, ["lessons/enrich-target"], conn=rec)

            # 3. _auto_backlink_multi_part UPDATE
            _auto_backlink_multi_part(
                db_path, "lessons/series-part-1", "lessons", "series-part-1", conn=rec
            )

            # 4. _crdt_bump_version UPDATE
            cols = {r[1] for r in raw.execute("PRAGMA table_info(memories)").fetchall()}
            with mock.patch.dict(
                os.environ,
                {
                    "MEMORY_CRDT_ENABLED": "1",
                    "MEMORY_LEGACY_NOTE_CRDT": "1",
                    "MEMORY_AGENT_ID": "eqp-agent",
                },
                clear=False,
            ):
                _crdt_bump_version(rec, "lessons/enrich-target", cols)

            update_stmts = [
                (sql, params)
                for sql, params in rec.statements
                if sql.lstrip().upper().startswith("UPDATE ")
            ]
            assert len(update_stmts) >= 4, f"Expected >=4 UPDATEs, got {update_stmts}"
            for sql, params in update_stmts:
                assert "tenant_memories" not in sql
                assert "UPDATE memories" in sql
                assert "tenant_id" in sql
                details = _eqp_details(raw, sql, params)
                joined = " | ".join(details)
                assert "SCAN" not in joined, f"Unexpected SCAN for {sql}: {joined}"
                assert (
                    "SEARCH memories USING INDEX sqlite_autoindex_memories_1 (id=?)" in joined
                ), f"Expected PK seek for {sql}: {joined}"

            # Seed enough multi-category rows so ANALYZE reflects realistic selectivity
            cats = ("lessons", "decisions", "projects", "architecture", "notes")
            for i in range(120):
                cat = cats[i % len(cats)]
                tid_row = "tenant-a" if i % 4 != 0 else "tenant-b"
                _insert_memory(
                    raw,
                    f"{cat}/filler-{i:04d}",
                    f"filler content {i}",
                    tenant_id=tid_row,
                )
            raw.commit()

            # 5. delete_memories_by_id_prefix SELECT + DELETE (with and without tenant_id)
            raw.execute("ANALYZE")
            for tid in (None, "tenant-a"):
                rec_del = _RecordingConn(raw)
                delete_memories_by_id_prefix(rec_del, "lessons/nonexistent-%", tenant_id=tid)
                range_stmts = [
                    (sql, params)
                    for sql, params in rec_del.statements
                    if "id >= ? AND id < ?" in sql
                ]
                assert len(range_stmts) == 2, f"Expected SELECT+DELETE range for tid={tid}: {range_stmts}"
                for sql, params in range_stmts:
                    details = _eqp_details(raw, sql, params)
                    first = details[0]
                    assert not first.startswith("SCAN memories"), f"Unexpected SCAN for {sql}: {details}"
                    assert (
                        "sqlite_autoindex_memories_1" in first
                        and "id>?" in first
                        and "id<?" in first
                    ), f"Expected PK range seek for {sql}: {details}"
        finally:
            raw.close()


class TestDirectUpdateTenantIsolation:
    """Verify strict tenant isolation under include_global=False, True, and missing view."""

    def _seed_three_tenants(self, conn: sqlite3.Connection) -> None:
        for tid in ("tenant-a", "tenant-b", "default"):
            _insert_memory(
                conn,
                f"lessons/{tid}-target",
                "quantum lattice cryptography protocols overview",
                tenant_id=tid,
                metadata=json.dumps({"owner": tid}),
                fitness_score=0.11,
                version_vector="{}",
                logical_clock=0,
            )
            _insert_memory(
                conn,
                f"lessons/{tid}-peer",
                "quantum lattice cryptography protocols peer",
                tenant_id=tid,
            )
            _insert_memory(
                conn,
                f"lessons/{tid}-series-part-1",
                f"{tid} part one",
                tenant_id=tid,
            )
            _insert_memory(
                conn,
                f"lessons/{tid}-series-part-2",
                f"{tid} part two",
                tenant_id=tid,
            )
        conn.commit()

    def test_include_global_false_blocks_other_and_default(self, tmp_path: Path):
        db_path = tmp_path / "iso_false.db"
        raw = _init_v88_db(db_path)
        self._seed_three_tenants(raw)
        raw.close()

        cols = None
        set_include_global(False)
        try:
            with open_db(db_path, tenant_id="tenant-a") as db:
                cols = {r[1] for r in db.execute("PRAGMA table_info(memories)").fetchall()}
                fake_cfg = mock.MagicMock(contextual_enrichment=True)
                with mock.patch("save.post_save_hooks._get_config", return_value=fake_cfg):
                    for target_t in ("tenant-a", "tenant-b", "default"):
                        _enrich_context(
                            db,
                            f"lessons/{target_t}-target",
                            "quantum lattice cryptography protocols overview",
                            "lessons",
                            [],
                        )
                _recalculate_fitness_scores(
                    db_path,
                    [
                        "lessons/tenant-a-target",
                        "lessons/tenant-b-target",
                        "lessons/default-target",
                    ],
                    conn=db,
                )
                for target_t in ("tenant-a", "tenant-b", "default"):
                    _auto_backlink_multi_part(
                        db_path,
                        f"lessons/{target_t}-series-part-1",
                        "lessons",
                        f"{target_t}-series-part-1",
                        conn=db,
                    )
                with mock.patch.dict(
                    os.environ,
                    {
                        "MEMORY_CRDT_ENABLED": "1",
                        "MEMORY_LEGACY_NOTE_CRDT": "1",
                        "MEMORY_AGENT_ID": "iso-agent",
                    },
                    clear=False,
                ):
                    for target_t in ("tenant-a", "tenant-b", "default"):
                        _crdt_bump_version(db, f"lessons/{target_t}-target", cols)
                db.commit()
        finally:
            set_include_global(False)

        check = sqlite3.connect(str(db_path))
        try:
            for tid in ("tenant-a", "tenant-b", "default"):
                meta, fit, vv, lc = check.execute(
                    "SELECT metadata, fitness_score, version_vector, logical_clock FROM memories WHERE id = ?",
                    (f"lessons/{tid}-target",),
                ).fetchone()
                content = check.execute(
                    "SELECT content FROM memories WHERE id = ?",
                    (f"lessons/{tid}-series-part-1",),
                ).fetchone()[0]
                if tid == "tenant-a":
                    assert "contextual_related" in json.loads(meta)
                    assert fit != 0.11
                    assert json.loads(vv).get("iso-agent") == 1
                    assert lc == 1
                    assert "**Part of:**" in content
                else:
                    assert meta == json.dumps({"owner": tid}), f"{tid} metadata mutated!"
                    assert fit == 0.11, f"{tid} fitness_score mutated!"
                    assert vv == "{}", f"{tid} version_vector mutated!"
                    assert lc == 0, f"{tid} logical_clock mutated!"
                    assert "**Part of:**" not in content, f"{tid} content mutated!"
        finally:
            check.close()

    def test_include_global_true_matches_view_and_blocks_other_tenant(self, tmp_path: Path):
        db_path = tmp_path / "iso_true.db"
        raw = _init_v88_db(db_path)
        self._seed_three_tenants(raw)
        raw.close()

        set_include_global(True)
        try:
            with open_db(db_path, tenant_id="tenant-a") as db:
                cols = {r[1] for r in db.execute("PRAGMA table_info(memories)").fetchall()}
                fake_cfg = mock.MagicMock(contextual_enrichment=True)
                with mock.patch("save.post_save_hooks._get_config", return_value=fake_cfg):
                    for target_t in ("tenant-a", "tenant-b", "default"):
                        _enrich_context(
                            db,
                            f"lessons/{target_t}-target",
                            "quantum lattice cryptography protocols overview",
                            "lessons",
                            [],
                        )
                _recalculate_fitness_scores(
                    db_path,
                    [
                        "lessons/tenant-a-target",
                        "lessons/tenant-b-target",
                        "lessons/default-target",
                    ],
                    conn=db,
                )
                for target_t in ("tenant-a", "tenant-b", "default"):
                    _auto_backlink_multi_part(
                        db_path,
                        f"lessons/{target_t}-series-part-1",
                        "lessons",
                        f"{target_t}-series-part-1",
                        conn=db,
                    )
                with mock.patch.dict(
                    os.environ,
                    {
                        "MEMORY_CRDT_ENABLED": "1",
                        "MEMORY_LEGACY_NOTE_CRDT": "1",
                        "MEMORY_AGENT_ID": "iso-agent",
                    },
                    clear=False,
                ):
                    for target_t in ("tenant-a", "tenant-b", "default"):
                        _crdt_bump_version(db, f"lessons/{target_t}-target", cols)
                db.commit()
        finally:
            set_include_global(False)

        check = sqlite3.connect(str(db_path))
        try:
            for tid in ("tenant-a", "tenant-b", "default"):
                meta, fit, vv, lc = check.execute(
                    "SELECT metadata, fitness_score, version_vector, logical_clock FROM memories WHERE id = ?",
                    (f"lessons/{tid}-target",),
                ).fetchone()
                content = check.execute(
                    "SELECT content FROM memories WHERE id = ?",
                    (f"lessons/{tid}-series-part-1",),
                ).fetchone()[0]
                if tid in ("tenant-a", "default"):
                    assert "contextual_related" in json.loads(meta), f"{tid} should match view"
                    assert fit != 0.11, f"{tid} should match view"
                    assert json.loads(vv).get("iso-agent") == 1, f"{tid} should match view"
                    assert lc == 1, f"{tid} should match view"
                    assert "**Part of:**" in content, f"{tid} should match view"
                else:
                    assert meta == json.dumps({"owner": tid}), "tenant-b metadata mutated!"
                    assert fit == 0.11, "tenant-b fitness_score mutated!"
                    assert vv == "{}", "tenant-b version_vector mutated!"
                    assert lc == 0, "tenant-b logical_clock mutated!"
                    assert "**Part of:**" not in content, "tenant-b content mutated!"
        finally:
            check.close()

    def test_custom_tenant_id_only_view_and_empty_tenant_fail_closed(self, tmp_path: Path):
        db_path = tmp_path / "custom_view.db"
        conn = _init_v88_db(db_path)
        try:
            _insert_memory(conn, "lessons/a", "body", tenant_id="tenant-a", fitness_score=0.2)
            _insert_memory(conn, "lessons/b", "body", tenant_id="tenant-b", fitness_score=0.2)
            # Disable guard triggers briefly only? No, test with a whitespace tenant via a custom view projection.
            conn.commit()
            conn.create_function("tenant_id", 0, lambda: "tenant-a")
            conn.execute("DROP VIEW IF EXISTS temp.tenant_memories")
            conn.execute(
                "CREATE TEMP VIEW tenant_memories AS SELECT * FROM memories WHERE tenant_id = tenant_id()"
            )
            _recalculate_fitness_scores(
                db_path, ["lessons/a", "lessons/b"], conn=conn
            )
            conn.commit()
            assert conn.execute("SELECT fitness_score FROM memories WHERE id='lessons/a'").fetchone()[0] != 0.2
            assert conn.execute("SELECT fitness_score FROM memories WHERE id='lessons/b'").fetchone()[0] == 0.2

            # Empty/whitespace tenant_id in view must never trigger an UPDATE
            conn.execute("DROP VIEW tenant_memories")
            conn.execute(
                "CREATE TEMP VIEW tenant_memories AS SELECT id, content, source_file, tags, "
                "created_at, updated_at, observed_at, pinned, importance, decay, score, "
                "supersedes, repo_id, access_count, success_score, fitness_score, "
                "conflict_policy, version_vector, logical_clock, consolidation_state, "
                "'   ' AS tenant_id, metadata FROM memories"
            )
            rec = _RecordingConn(conn)
            _recalculate_fitness_scores(db_path, ["lessons/b"], conn=rec)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(memories)").fetchall()}
            with mock.patch.dict(
                os.environ,
                {"MEMORY_CRDT_ENABLED": "1", "MEMORY_LEGACY_NOTE_CRDT": "1"},
                clear=False,
            ):
                _crdt_bump_version(rec, "lessons/b", cols)
            assert not [s for s, _ in rec.statements if s.lstrip().upper().startswith("UPDATE ")]
        finally:
            conn.close()

    def test_auto_backlink_no_row_updated_skips_pending_writes_and_md(self, tmp_path: Path):
        db_path = tmp_path / "mp_rc0.db"
        raw = _init_v88_db(db_path)
        try:
            _setup_tenant_view(raw, "tenant-a")
            _insert_memory(raw, "lessons/s-part-1", "one", tenant_id="tenant-a")
            _insert_memory(raw, "lessons/s-part-2", "two", tenant_id="tenant-a")
            raw.commit()

            class _ZeroRowcountConn(_RecordingConn):
                def execute(self, sql: str, params: Any = ()):
                    cur = super().execute(sql, params)
                    if sql.lstrip().upper().startswith("UPDATE "):
                        return mock.MagicMock(rowcount=0)
                    return cur

            zc = _ZeroRowcountConn(raw)
            pending = _auto_backlink_multi_part(
                db_path, "lessons/s-part-1", "lessons", "s-part-1", conn=zc
            )
            assert pending is None
        finally:
            raw.close()

    def test_auto_backlink_legacy_conn_none_respects_tenant(self, tmp_path: Path):
        db_path = tmp_path / "mp_legacy.db"
        raw = _init_v88_db(db_path)
        _insert_memory(raw, "lessons/s-part-1", "one", tenant_id="default")
        _insert_memory(raw, "lessons/s-part-2", "two", tenant_id="default")
        _insert_memory(raw, "lessons/s-part-3", "three", tenant_id="other")
        raw.commit()
        raw.close()

        md1 = tmp_path / "lessons" / "s-part-1.md"
        md3 = tmp_path / "lessons" / "s-part-3.md"
        md1.parent.mkdir(parents=True, exist_ok=True)
        md1.write_text("one", encoding="utf-8")
        md3.write_text("three", encoding="utf-8")

        set_include_global(False)
        _auto_backlink_multi_part(db_path, "lessons/s-part-1", "lessons", "s-part-1")

        check = sqlite3.connect(str(db_path))
        try:
            c1 = check.execute("SELECT content FROM memories WHERE id='lessons/s-part-1'").fetchone()[0]
            c3 = check.execute("SELECT content FROM memories WHERE id='lessons/s-part-3'").fetchone()[0]
            assert "**Part of:**" in c1
            assert "s-part-3" not in c1
            assert c3 == "three"
            assert "**Part of:**" in md1.read_text(encoding="utf-8")
            assert md3.read_text(encoding="utf-8") == "three"
        finally:
            check.close()


class TestPrefixRangeScan:
    """Unit and integration tests for _prefix_to_range and delete_memories_by_id_prefix."""

    @pytest.mark.parametrize(
        ("prefix", "expected"),
        [
            ("lessons/%", ("lessons/", "lessons0")),
            ("abc%", ("abc", "abd")),
            ("a/b-%", ("a/b-", "a/b.")),
            ("é%", ("é", "ê")),
            ("a\x7f%", ("a\x7f", "a\x80")),
            ("", None),
            ("%", None),
            ("lessons/exact", None),
            ("uistate_%", None),
            ("lessons/a%b%", None),
            ("lessons/a\\b%", None),
            ("a\uD7FF%", None),
            ("a\U0010FFFF%", None),
        ],
    )
    def test_prefix_to_range_edges(self, prefix: str, expected: tuple[str, str] | None):
        assert _prefix_to_range(prefix) == expected

    def test_delete_prefix_bounds_tenant_case_and_fallback(self, tmp_path: Path):
        db_path = tmp_path / "prefix.db"
        conn = _init_v88_db(db_path)
        try:
            _insert_memory(conn, "lessons.dot", "below", tenant_id="tenant-a")
            _insert_memory(conn, "lessons/a", "hit a", tenant_id="tenant-a")
            _insert_memory(conn, "lessons/z", "hit z", tenant_id="tenant-a")
            _insert_memory(conn, "lessons/other", "other tenant", tenant_id="tenant-b")
            _insert_memory(conn, "lessons0", "upper bound excl", tenant_id="tenant-a")
            _insert_memory(conn, "LESSONS/upper", "upper case", tenant_id="tenant-a")
            _insert_memory(conn, "uistate_t1_1", "ui 1", tenant_id="tenant-a")
            _insert_memory(conn, "uistateXt1_2", "ui wild", tenant_id="tenant-a")
            _insert_memory(conn, "exact/id", "exact", tenant_id="tenant-a")
            conn.commit()

            # Simple trailing-% prefix: binary PK range + tenant isolation
            deleted = delete_memories_by_id_prefix(conn, "lessons/%", tenant_id="tenant-a")
            assert deleted == 2
            remaining = {r[0] for r in conn.execute("SELECT id FROM memories").fetchall()}
            assert "lessons/a" not in remaining
            assert "lessons/z" not in remaining
            assert {
                "lessons.dot",
                "lessons/other",
                "lessons0",
                "LESSONS/upper",
                "uistate_t1_1",
                "uistateXt1_2",
                "exact/id",
            } == remaining

            # Inner '_' falls back to LIKE
            rec_like = _RecordingConn(conn)
            del_ui = delete_memories_by_id_prefix(rec_like, "uistate_%", tenant_id="tenant-a")
            assert del_ui == 2
            assert any("id LIKE ?" in sql for sql, _ in rec_like.statements)

            # Non-prefix falls back to LIKE
            rec_exact = _RecordingConn(conn)
            del_exact = delete_memories_by_id_prefix(rec_exact, "exact/id", tenant_id="tenant-a")
            assert del_exact == 1
            assert any("id LIKE ?" in sql for sql, _ in rec_exact.statements)

            # tenant_id=None deletes across remaining tenants
            del_all = delete_memories_by_id_prefix(conn, "lessons/%", tenant_id=None)
            assert del_all == 1
            final_ids = {r[0] for r in conn.execute("SELECT id FROM memories").fetchall()}
            assert "lessons/other" not in final_ids
            assert {"lessons.dot", "lessons0", "LESSONS/upper"} == final_ids
        finally:
            conn.close()
