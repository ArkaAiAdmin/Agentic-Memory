#!/usr/bin/env python3
"""Tests for 10WH AM Wave-5 Lane E (W5-E).

Covers:
  1. Migration 089 forward (88->89), rollback (89->88), re-apply idempotency,
     and Rule 19 row preservation across all 5 affected tables.
  2. EXPLAIN QUERY PLAN verification that SQLite picks each of the 6 new
     covering/partial/expression indexes for the live queries (with and
     without ANALYZE).
  3. tier_migration.py iterative os.scandir traversal parity (nested dirs,
     deterministic ordering, MEMORY.md skip, archive/global skip reasons,
     symlink loop & file symlink exclusion) and single binary open/read
     behavior in archive_cold_files (null-byte skip, header early-exit,
     non-utf8 decode, OSError handling) plus prune_superseded parity.
"""

from __future__ import annotations

import builtins
import datetime
import gzip
import os
import sqlite3
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

PROJ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJ))

from infra import migration_runner  # noqa: E402
from infra.migration_runner import SCHEMA_VERSION, migrate_down, run_migrations  # noqa: E402

import tier_migration  # noqa: E402

# Guard against tier_migration's top-level sys.path.insert redirecting later imports.
sys.path.insert(0, str(PROJ))

EXPECTED_INDEXES = (
    "idx_kg_entities_lower_type",
    "idx_kg_entities_mentions_pos",
    "idx_file_locks_expires",
    "idx_memory_skills_content_hash",
    "idx_review_schedule_next_review",
    "idx_sessions_active",
)


def _get_indexes(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
    return {str(r[0]) for r in rows}


def _get_schema_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT version FROM schema_version WHERE id=1").fetchone()
    return int(row[0]) if row else -1


def _seed_target_tables(
    conn: sqlite3.Connection,
    *,
    n_entities: int = 1200,
    n_locks: int = 600,
    n_skills: int = 600,
    n_reviews: int = 1200,
    n_sessions: int = 600,
) -> float:
    now = time.time()
    conn.executemany(
        "INSERT INTO kg_entities(name, entity_type, mentions, fingerprint, tenant_id) "
        "VALUES (?, ?, ?, ?, ?)",
        [
            (
                f"Entity {i}",
                ("person", "project", "concept", "tool", "org")[i % 5],
                0 if i % 10 else (i % 20) + 1,
                f"fp_{i}",
                "default",
            )
            for i in range(n_entities)
        ],
    )
    conn.executemany(
        "INSERT INTO file_locks(file_path, locked_by, locked_at, expires_at, tenant_id) "
        "VALUES (?, ?, ?, ?, ?)",
        [
            (
                f"/tmp/file_{i}.py",
                f"agent_{i % 10}",
                now - 1000,
                now - 100 if i % 50 else now + 600,
                "default",
            )
            for i in range(n_locks)
        ],
    )
    conn.executemany(
        "INSERT INTO memory_skills(name, topic, content_hash, created_at, updated_at, tenant_id) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        [
            (
                f"skill_{i}",
                f"topic_{i % 20}",
                None if i % 20 else f"hash_{i}",
                float(now),
                float(now),
                "default",
            )
            for i in range(n_skills)
        ],
    )
    conn.executemany(
        "INSERT INTO review_schedule(memory_id, next_review, tenant_id) VALUES (?, ?, ?)",
        [
            (
                f"mem_{i}",
                f"2027-0{(i % 9) + 1}-15" if i % 50 else "2026-12-01",
                "default",
            )
            for i in range(n_reviews)
        ],
    )
    conn.executemany(
        "INSERT INTO sessions(id, started_at, agent_id, status, tenant_id) VALUES (?, ?, ?, ?, ?)",
        [
            (
                f"sess_{i}",
                f"2026-12-{(i % 28) + 1:02d}T10:00:00",
                f"agent_{i % 10}",
                "active" if i % 100 == 0 else "ended",
                "default",
            )
            for i in range(n_sessions)
        ],
    )
    conn.commit()
    return now


def _write_note(
    path: Path,
    *,
    age_days: int = 120,
    pinned: bool = False,
    extra_fm: str = "",
    body: str = "Sample body content.",
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    created = (datetime.date.today() - datetime.timedelta(days=age_days)).isoformat()
    fm = (
        f"---\n"
        f"created: {created}\n"
        f"tags: [test]\n"
        f"pinned: {'true' if pinned else 'false'}\n"
        f"{extra_fm}"
        f"---\n\n"
        f"# {path.stem}\n\n{body}\n"
    )
    path.write_text(fm, encoding="utf-8")


class TestMigration089:
    def test_loaded_modules_from_worktree(self) -> None:
        assert Path(migration_runner.__file__).resolve().parent.parent == PROJ
        assert Path(tier_migration.__file__).resolve().parent == PROJ

    def test_schema_version_at_least_89(self) -> None:
        assert SCHEMA_VERSION >= 89

    def test_sql_files_rule_19_safety(self) -> None:
        up_sql = (PROJ / "migrations" / "089_w5_covering_indexes.sql").read_text(
            encoding="utf-8"
        )
        down_sql = (
            PROJ / "migrations" / "089_w5_covering_indexes.down.sql"
        ).read_text(encoding="utf-8")
        upper_up = up_sql.upper()
        for forbidden in ("DROP TABLE", "DELETE FROM", "ALTER TABLE", "TRUNCATE "):
            assert forbidden not in upper_up
        assert upper_up.count("CREATE INDEX IF NOT EXISTS") == len(EXPECTED_INDEXES)
        for idx in EXPECTED_INDEXES:
            assert idx in up_sql
            assert f"DROP INDEX IF EXISTS {idx};" in down_sql

    def test_forward_rollback_reapply_and_row_preservation(self) -> None:
        conn = sqlite3.connect(":memory:")
        try:
            run_migrations(conn)
            assert _get_schema_version(conn) == SCHEMA_VERSION
            indexes = _get_indexes(conn)
            for idx in EXPECTED_INDEXES:
                assert idx in indexes, f"missing index {idx}"

            _seed_target_tables(
                conn, n_entities=50, n_locks=20, n_skills=20, n_reviews=30, n_sessions=20
            )
            counts_before = {
                tbl: conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
                for tbl in (
                    "kg_entities",
                    "file_locks",
                    "memory_skills",
                    "review_schedule",
                    "sessions",
                )
            }

            # Roll back 89 -> 88 and re-apply 88 -> SCHEMA_VERSION
            migrate_down(conn, 88)
            assert _get_schema_version(conn) == 88
            after_down = _get_indexes(conn)
            for idx in EXPECTED_INDEXES:
                assert idx not in after_down, f"index {idx} survived rollback"

            run_migrations(conn)
            assert _get_schema_version(conn) == SCHEMA_VERSION
            after_reapply = _get_indexes(conn)
            for idx in EXPECTED_INDEXES:
                assert idx in after_reapply, f"index {idx} missing after reapply"

            # Second run is a clean idempotent no-op
            run_migrations(conn)
            assert _get_schema_version(conn) == SCHEMA_VERSION

            # Direct raw SQL idempotency checks (IF NOT EXISTS / IF EXISTS)
            up_path = PROJ / "migrations" / "089_w5_covering_indexes.sql"
            down_path = PROJ / "migrations" / "089_w5_covering_indexes.down.sql"
            for stmt in migration_runner._parse_sql_file(down_path):
                conn.execute(stmt)
            assert not (set(EXPECTED_INDEXES) & _get_indexes(conn))
            for stmt in migration_runner._parse_sql_file(up_path):
                conn.execute(stmt)
            for stmt in migration_runner._parse_sql_file(up_path):
                conn.execute(stmt)
            for idx in EXPECTED_INDEXES:
                assert idx in _get_indexes(conn)

            counts_after = {
                tbl: conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
                for tbl in counts_before
            }
            assert counts_after == counts_before
        finally:
            conn.close()

    @pytest.mark.parametrize("run_analyze", [False, True])
    def test_eqp_uses_all_six_indexes(self, run_analyze: bool) -> None:
        conn = sqlite3.connect(":memory:")
        try:
            run_migrations(conn)
            now = _seed_target_tables(conn)
            if run_analyze:
                conn.execute("ANALYZE")

            cases = [
                (
                    "idx_kg_entities_lower_type",
                    "SELECT id, name FROM kg_entities "
                    "WHERE LOWER(entity_type) = ? AND tenant_id = ? "
                    "ORDER BY mentions DESC LIMIT 500",
                    ("person", "default"),
                    # Newer SQLite marks expression+rowid indexes COVERING; older
                    # Ubuntu SQLite emits USING INDEX while still avoiding sorts.
                    ("USING COVERING INDEX idx_kg_entities_lower_type", "USING INDEX idx_kg_entities_lower_type"),
                    True,
                ),
                (
                    "idx_kg_entities_mentions_pos",
                    "SELECT id, name, entity_type FROM kg_entities WHERE mentions > 0",
                    (),
                    # Newer SQLite marks partial+rowid indexes COVERING; older
                    # Ubuntu/macOS SQLite emits USING INDEX while covering via rowid.
                    ("USING COVERING INDEX idx_kg_entities_mentions_pos", "USING INDEX idx_kg_entities_mentions_pos"),
                    False,
                ),
                (
                    "idx_file_locks_expires",
                    "SELECT file_path, locked_by, expires_at FROM file_locks "
                    "WHERE locked_by != ? AND expires_at > ?",
                    ("agent_0", now),
                    "USING COVERING INDEX idx_file_locks_expires",
                    False,
                ),
                (
                    "idx_memory_skills_content_hash",
                    "SELECT id, content_hash FROM memory_skills WHERE content_hash = ?",
                    ("hash_200",),
                    "USING COVERING INDEX idx_memory_skills_content_hash",
                    False,
                ),
                (
                    "idx_review_schedule_next_review (count)",
                    "SELECT COUNT(*) FROM review_schedule WHERE next_review <= ?",
                    ("2026-12-27",),
                    "USING COVERING INDEX idx_review_schedule_next_review",
                    False,
                ),
                (
                    "idx_review_schedule_next_review (list)",
                    "SELECT memory_id, next_review, interval_days, ease_factor "
                    "FROM review_schedule WHERE next_review <= ? "
                    "ORDER BY next_review LIMIT ?",
                    ("2026-12-27", 10),
                    "USING INDEX idx_review_schedule_next_review",
                    True,
                ),
                (
                    "idx_sessions_active (agent set)",
                    "SELECT id FROM sessions WHERE status='active' "
                    "AND (?='' OR agent_id=?) ORDER BY started_at DESC LIMIT 1",
                    ("agent_0", "agent_0"),
                    "USING COVERING INDEX idx_sessions_active",
                    True,
                ),
                (
                    "idx_sessions_active (agent empty)",
                    "SELECT id FROM sessions WHERE status='active' "
                    "AND (?='' OR agent_id=?) ORDER BY started_at DESC LIMIT 1",
                    ("", ""),
                    "USING COVERING INDEX idx_sessions_active",
                    True,
                ),
            ]
            for label, sql, params, expected_frag, forbid_temp_btree in cases:
                eqp_rows = conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
                plan = " | ".join(str(r[3]) for r in eqp_rows)
                if isinstance(expected_frag, tuple):
                    assert any(frag in plan for frag in expected_frag), (
                        f"{label} (analyze={run_analyze}): expected one of {expected_frag!r} in {plan!r}"
                    )
                else:
                    assert expected_frag in plan, (
                        f"{label} (analyze={run_analyze}): expected {expected_frag!r} in {plan!r}"
                    )
                if forbid_temp_btree:
                    assert "TEMP B-TREE" not in plan, (
                        f"{label} (analyze={run_analyze}): unexpected TEMP B-TREE in {plan!r}"
                    )
        finally:
            conn.close()


class TestTierMigrationScandirAndSingleRead:
    def test_iter_markdown_files_deterministic_and_excludes_symlinks(
        self, tmp_path: Path
    ) -> None:
        memdir = tmp_path / "memory"
        external = tmp_path / "external"
        external.mkdir()
        ext_note = external / "outside.md"
        _write_note(ext_note, age_days=200)

        _write_note(memdir / "MEMORY.md", age_days=200)
        _write_note(memdir / "z_top.md", age_days=200)
        _write_note(memdir / "a_dir" / "b.md", age_days=200)
        _write_note(memdir / "a_dir" / "a.md", age_days=200)
        _write_note(memdir / "a_dir" / "nested" / "deep.md", age_days=200)
        (memdir / "a_dir" / "ignore.txt").write_text("not md", encoding="utf-8")
        _write_note(memdir / "archive" / "old.md", age_days=300)
        _write_note(memdir / "global" / "g.md", age_days=300)

        # File symlink pointing outside memory_dir
        os.symlink(ext_note, memdir / "a_dir" / "link_outside.md")
        # Directory symlink cycle back to memdir
        os.symlink(memdir, memdir / "a_dir" / "loop_dir")

        found = [
            p.relative_to(memdir).as_posix()
            for p in tier_migration._iter_markdown_files(memdir)
        ]
        assert found == [
            "z_top.md",
            "a_dir/a.md",
            "a_dir/b.md",
            "a_dir/nested/deep.md",
            "archive/old.md",
            "global/g.md",
        ]

    def test_archive_cold_files_single_binary_read(self, tmp_path: Path) -> None:
        memdir = tmp_path / "memory"
        small = memdir / "lessons" / "small.md"
        large = memdir / "lessons" / "large.md"
        _write_note(small, age_days=150, body="Small body.")
        _write_note(large, age_days=150, body="Large body. " * 200)

        # Excluded dirs must never be opened
        archived_note = memdir / "archive" / "already.md"
        global_note = memdir / "global" / "shared.md"
        _write_note(archived_note, age_days=300)
        _write_note(global_note, age_days=300)

        real_open = builtins.open
        open_counts: dict[str, int] = {}

        def counting_open(file, mode="r", *args, **kwargs):
            p = str(file)
            if p.endswith(".md") and "r" in mode:
                open_counts[p] = open_counts.get(p, 0) + 1
            return real_open(file, mode, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=counting_open):
            stats = tier_migration.archive_cold_files(memdir, dry_run=False)

        assert stats["archived"] == 2
        assert stats["skip_reasons"]["archive_or_global"] == 2
        assert open_counts.get(str(small)) == 1
        assert open_counts.get(str(large)) == 1
        assert str(archived_note) not in open_counts
        assert str(global_note) not in open_counts

        bundles = list((memdir / "archive").glob("lessons_*.md.gz"))
        assert len(bundles) == 1
        with gzip.open(bundles[0], "rt", encoding="utf-8") as gz:
            text = gz.read()
        assert "Small body." in text
        assert "Large body." in text

    def test_archive_cold_files_binary_non_utf8_symlinks_and_errors(
        self, tmp_path: Path
    ) -> None:
        memdir = tmp_path / "memory"
        external = tmp_path / "ext"
        external.mkdir()
        ext_md = external / "do_not_touch.md"
        _write_note(ext_md, age_days=300, body="External secret.")

        # Binary file > 2048 bytes with null byte in header
        bin_md = memdir / "lessons" / "binary.md"
        bin_md.parent.mkdir(parents=True, exist_ok=True)
        bin_md.write_bytes(b"hdr\x00" + b"X" * 4096)

        # Cold file with invalid UTF-8 bytes
        bad_utf8 = memdir / "lessons" / "non_utf8.md"
        created = (datetime.date.today() - datetime.timedelta(days=150)).isoformat()
        bad_utf8.write_bytes(
            f"---\ncreated: {created}\ntags: [utf8]\n---\n\n# Bad\n\nValid ".encode()
            + b"\xff\xfe"
            + b" tail.\n"
        )

        # Unreadable/erroring file simulated via open() raising OSError
        err_md = memdir / "lessons" / "perm_err.md"
        _write_note(err_md, age_days=150)

        # Symlinks (file + directory loop)
        os.symlink(ext_md, memdir / "lessons" / "link.md")
        os.symlink(memdir, memdir / "lessons" / "loop")

        real_open = builtins.open
        bin_reads: list[int] = []

        class TrackingFile:
            def __init__(self, inner):
                self._inner = inner

            def read(self, size: int = -1):
                bin_reads.append(size)
                return self._inner.read(size)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return self._inner.__exit__(*exc)

        def patched_open(file, mode="r", *args, **kwargs):
            if str(file) == str(err_md):
                raise PermissionError("simulated permission denied")
            fh = real_open(file, mode, *args, **kwargs)
            if str(file) == str(bin_md):
                return TrackingFile(fh)
            return fh

        with mock.patch("builtins.open", side_effect=patched_open):
            stats = tier_migration.archive_cold_files(memdir, dry_run=False)

        assert stats["archived"] == 1
        assert stats["skip_reasons"]["binary"] == 1
        assert stats["skipped"] == 2  # binary + perm_err
        assert bin_reads == [1024], f"expected single 1024B header read, got {bin_reads}"
        assert "External secret." in ext_md.read_text(encoding="utf-8")
        assert "archived: true" in bad_utf8.read_text(encoding="utf-8")

    def test_archive_cold_files_normalizes_crlf_and_cr_newlines(
        self, tmp_path: Path
    ) -> None:
        memdir = tmp_path / "memory"
        created = (datetime.date.today() - datetime.timedelta(days=150)).isoformat()
        crlf_note = memdir / "lessons" / "crlf.md"
        cr_note = memdir / "lessons" / "cr_only.md"
        crlf_note.parent.mkdir(parents=True, exist_ok=True)
        crlf_note.write_bytes(
            (
                f"---\r\ncreated: {created}\r\ntags: [nl]\r\n---\r\n\r\n"
                "# CRLF\r\n\r\nLine one.\r\nLine two.\r\n"
            ).encode("utf-8")
        )
        cr_note.write_bytes(
            (
                f"---\rcreated: {created}\rtags: [nl]\r---\r\r"
                "# CR\r\rLine alpha.\rLine beta.\r"
            ).encode("utf-8")
        )

        stats = tier_migration.archive_cold_files(memdir, dry_run=False)
        assert stats["archived"] == 2
        bundles = list((memdir / "archive").glob("lessons_*.md.gz"))
        assert len(bundles) == 1
        raw_bundle = gzip.decompress(bundles[0].read_bytes())
        assert b"\r" not in raw_bundle, f"raw CR survived in gzip bundle: {raw_bundle!r}"
        text = raw_bundle.decode("utf-8")
        assert "Line one.\nLine two." in text
        assert "Line alpha.\nLine beta." in text

    def test_prune_superseded_parity_and_symlinks(self, tmp_path: Path) -> None:
        memdir = tmp_path / "memory"
        external = tmp_path / "ext"
        external.mkdir()
        ext_sup = external / "ext_sup.md"
        old_date = (datetime.date.today() - datetime.timedelta(days=60)).isoformat()
        fresh_date = (datetime.date.today() - datetime.timedelta(days=5)).isoformat()

        _write_note(
            ext_sup,
            age_days=90,
            extra_fm=f"valid_to: {old_date}\nsuperseded_by: lessons/new.md\n",
        )
        target = memdir / "lessons" / "nested" / "sup.md"
        _write_note(
            target,
            age_days=90,
            extra_fm=f"valid_to: {old_date}\nsuperseded_by: lessons/new.md\n",
            body="Old superseded lesson.",
        )
        _write_note(
            memdir / "lessons" / "fresh_sup.md",
            age_days=40,
            extra_fm=f"valid_to: {fresh_date}\nsuperseded_by: lessons/new.md\n",
        )
        _write_note(
            memdir / "lessons" / "pinned_sup.md",
            age_days=90,
            pinned=True,
            extra_fm=f"valid_to: {old_date}\nsuperseded_by: lessons/new.md\n",
        )
        _write_note(memdir / "MEMORY.md", age_days=90)
        _write_note(
            memdir / "archive" / "a.md",
            age_days=90,
            extra_fm=f"valid_to: {old_date}\nsuperseded_by: lessons/new.md\n",
        )
        _write_note(
            memdir / "global" / "g.md",
            age_days=90,
            extra_fm=f"valid_to: {old_date}\nsuperseded_by: lessons/new.md\n",
        )
        os.symlink(ext_sup, memdir / "lessons" / "link_sup.md")
        os.symlink(memdir, memdir / "lessons" / "loop_dir")

        stats = tier_migration.prune_superseded(memdir, older_than_days=30, dry_run=False)
        assert stats["pruned"] == 1
        assert stats["pinned_protected"] == 1
        assert stats["skip_reasons"]["not_old_enough"] == 1
        assert stats["skip_reasons"]["not_superseded"] == 1
        assert stats["skipped"] == 4  # archive, global, fresh_sup, pinned_sup
        assert "pruned: true" in target.read_text(encoding="utf-8")
        assert "pruned: true" not in ext_sup.read_text(encoding="utf-8")
