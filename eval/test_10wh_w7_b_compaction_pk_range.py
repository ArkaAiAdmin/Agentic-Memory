"""Tests for W7-B: PK range seek for compaction-save queries in context_monitor.py."""

from __future__ import annotations

import ast
import sqlite3
import time
from pathlib import Path

import context_monitor
import infra.memory_common as memory_common
from infra.db import open_db

REPO_ROOT = Path(__file__).resolve().parent.parent
CONTEXT_MONITOR_PATH = REPO_ROOT / "context_monitor.py"

PREFIX = "sessions/compaction-save-"
PREFIX_END = "sessions/compaction-save."


def _extract_compaction_queries() -> list[str]:
    """Extract all SQL string literals passed to conn.execute in _enforce_compaction_pin_limit."""
    tree = ast.parse(CONTEXT_MONITOR_PATH.read_text(encoding="utf-8"))
    queries: list[str] = []

    def _eval_str(node: ast.AST) -> str | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left = _eval_str(node.left)
            right = _eval_str(node.right)
            if left is not None and right is not None:
                return left + right
        return None

    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_enforce_compaction_pin_limit":
            for inner in ast.walk(node):
                if (
                    isinstance(inner, ast.Call)
                    and isinstance(inner.func, ast.Attribute)
                    and inner.func.attr == "execute"
                    and inner.args
                ):
                    sql = _eval_str(inner.args[0])
                    if sql and "sessions/compaction-save-" in sql:
                        queries.append(sql)
            break
    return queries


def _seed_memories_db(conn: sqlite3.Connection, row_count: int = 2000) -> None:
    """Create a minimal memories table matching production PK/index/collation."""
    conn.execute(
        """
        CREATE TABLE memories (
            id TEXT PRIMARY KEY,
            content TEXT NOT NULL DEFAULT '',
            source_file TEXT NOT NULL DEFAULT '',
            tags TEXT DEFAULT '[]',
            created_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT '',
            observed_at TEXT NOT NULL DEFAULT '',
            pinned INTEGER DEFAULT 0,
            category TEXT,
            tenant_id TEXT NOT NULL DEFAULT 'default'
        )
        """
    )
    conn.execute("CREATE INDEX idx_memories_pinned ON memories(pinned)")
    conn.execute("CREATE INDEX idx_memories_created_at ON memories(created_at)")
    conn.execute("CREATE INDEX idx_memories_tenant_id ON memories(tenant_id)")

    rows = [
        (
            f"lessons/note-{i:06d}",
            "body",
            f"lessons/note-{i:06d}.md",
            "[]",
            f"2026-01-{(i % 28) + 1:02d}T00:00:00Z",
            f"2026-01-{(i % 28) + 1:02d}T00:00:00Z",
            f"2026-01-{(i % 28) + 1:02d}T00:00:00Z",
            1 if i % 10 == 0 else 0,
            "lessons",
            "default",
        )
        for i in range(row_count)
    ]
    rows.extend(
        (
            f"sessions/compaction-save-2026-06-{(i % 28) + 1:02d}_12-00-00",
            "compaction body",
            f"sessions/compaction-save-2026-06-{(i % 28) + 1:02d}_12-00-00.md",
            "[]",
            f"2026-06-{(i % 28) + 1:02d}T12:00:00Z",
            f"2026-06-{(i % 28) + 1:02d}T12:00:00Z",
            f"2026-06-{(i % 28) + 1:02d}T12:00:00Z",
            1,
            "sessions",
            "default",
        )
        for i in range(15)
    )
    conn.executemany(
        "INSERT INTO memories (id, content, source_file, tags, created_at, updated_at, "
        "observed_at, pinned, category, tenant_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.execute("ANALYZE")


def test_no_compaction_like_remains_in_context_monitor():
    source = CONTEXT_MONITOR_PATH.read_text(encoding="utf-8")
    assert "LIKE 'sessions/compaction-save-%'" not in source
    assert "like 'sessions/compaction-save-%'" not in source.lower()
    queries = _extract_compaction_queries()
    assert len(queries) == 3, f"Expected 3 compaction queries, found {len(queries)}: {queries}"


def test_explain_query_plan_uses_pk_range_seek(tmp_path):
    assert ord(".") == ord("-") + 1

    queries = _extract_compaction_queries()
    assert len(queries) == 3

    db_path = tmp_path / "eqp.db"
    conn = sqlite3.connect(db_path)
    try:
        _seed_memories_db(conn, row_count=5000)
        _assert_pk_range_plans(conn, queries, "seeded DB")
    finally:
        conn.close()


def test_explain_query_plan_on_full_migrated_db(tmp_path):
    db_path = tmp_path / "migrated.db"
    queries = _extract_compaction_queries()
    assert len(queries) == 3

    with open_db(db_path, write=True) as conn:
        rows = [
            (
                f"lessons/note-{i:06d}",
                "body",
                f"lessons/note-{i:06d}.md",
                "[]",
                f"2026-01-{(i % 28) + 1:02d}T00:00:00Z",
                f"2026-01-{(i % 28) + 1:02d}T00:00:00Z",
                f"2026-01-{(i % 28) + 1:02d}T00:00:00Z",
                1 if i % 10 == 0 else 0,
                "lessons",
                "default",
            )
            for i in range(1000)
        ]
        conn.executemany(
            "INSERT INTO memories (id, content, source_file, tags, created_at, updated_at, "
            "observed_at, pinned, category, tenant_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        conn.execute("ANALYZE")
        _assert_pk_range_plans(conn, queries, "analyzed migrated DB")


def _bulk_memory_rows(row_count: int, *, include_null_pinned: bool = False) -> list[tuple]:
    rows = [
        (
            f"lessons/note-{i:06d}",
            "body",
            f"lessons/note-{i:06d}.md",
            "[]",
            f"2026-01-{(i % 28) + 1:02d}T00:00:00Z",
            f"2026-01-{(i % 28) + 1:02d}T00:00:00Z",
            f"2026-01-{(i % 28) + 1:02d}T00:00:00Z",
            1 if i % 100 == 0 else 0,
            "lessons",
            "default",
        )
        for i in range(row_count)
    ]
    rows.extend(
        (
            f"sessions/compaction-save-2026-06-{(i % 28) + 1:02d}_12-00-00",
            "compaction body",
            f"sessions/compaction-save-2026-06-{(i % 28) + 1:02d}_12-00-00.md",
            "[]",
            f"2026-06-{(i % 28) + 1:02d}T12:00:00Z",
            f"2026-06-{(i % 28) + 1:02d}T12:00:00Z",
            f"2026-06-{(i % 28) + 1:02d}T12:00:00Z",
            1,
            "sessions",
            "default",
        )
        for i in range(15)
    )
    if include_null_pinned:
        rows.append(
            (
                "lessons/note-null-pinned",
                "body",
                "lessons/note-null-pinned.md",
                "[]",
                "2026-01-01T00:00:00Z",
                "2026-01-01T00:00:00Z",
                "2026-01-01T00:00:00Z",
                None,
                "lessons",
                "default",
            )
        )
    return rows


def _assert_pk_range_plans(conn: sqlite3.Connection, queries: list[str], label: str) -> None:
    for sql in queries:
        plan_rows = conn.execute(f"EXPLAIN QUERY PLAN {sql}").fetchall()
        details = [row[3] for row in plan_rows]
        joined = " | ".join(details)
        assert not any(
            d.startswith("SCAN memories") for d in details
        ), f"Unexpected full scan ({label}) for {sql!r}: {joined}"
        assert "idx_memories_pinned" not in joined, (
            f"Unexpected idx_memories_pinned fallback ({label}) for {sql!r}: {joined}"
        )
        assert any(
            "SEARCH memories USING" in d and "sqlite_autoindex_memories_1" in d
            for d in details
        ), f"Expected PK range seek ({label}) for {sql!r}: {joined}"


def test_explain_query_plan_unanalyzed_migrated_db(tmp_path):
    """Real hook subprocesses hit unanalyzed DBs; all 3 queries must still PK-seek."""
    db_path = tmp_path / "unanalyzed.db"
    queries = _extract_compaction_queries()
    assert len(queries) == 3

    with open_db(db_path, write=True) as conn:
        conn.executemany(
            "INSERT INTO memories (id, content, source_file, tags, created_at, updated_at, "
            "observed_at, pinned, category, tenant_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            _bulk_memory_rows(20000),
        )
        # Intentionally omit ANALYZE.
        _assert_pk_range_plans(conn, queries, "unanalyzed migrated DB")


def test_explain_query_plan_with_null_pinned_and_analyze(tmp_path):
    """With analysis_limit=400 and a NULL pinned row, ANALYZE must not flip Q1 to idx_memories_pinned."""
    db_path = tmp_path / "null_pinned.db"
    queries = _extract_compaction_queries()
    assert len(queries) == 3

    with open_db(db_path, write=True) as conn:
        conn.executemany(
            "INSERT INTO memories (id, content, source_file, tags, created_at, updated_at, "
            "observed_at, pinned, category, tenant_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            _bulk_memory_rows(20000, include_null_pinned=True),
        )
        conn.execute("ANALYZE")
        _assert_pk_range_plans(conn, queries, "null-pinned analyzed migrated DB")


def test_prefix_bounds_exact_parity_and_boundaries():
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE memories (id TEXT PRIMARY KEY, category TEXT, tenant_id TEXT)")
        # Confirm default BINARY collation
        info = conn.execute("PRAGMA table_info(memories)").fetchall()
        assert info[0][1] == "id"

        matching_ids = [
            "sessions/compaction-save-",
            "sessions/compaction-save-0",
            "sessions/compaction-save-2026-06-25_18-55-02",
            "sessions/compaction-save-zzz",
            "sessions/compaction-save-\uffff",
        ]
        excluded_ids = [
            "sessions/compaction-save",
            "sessions/compaction-save,",  # ord(',') == 44 < 45
            "sessions/compaction-save.",  # ord('.') == 46 == upper bound (exclusive)
            "sessions/compaction-save.0",
            "sessions/compaction-save/",  # ord('/') == 47
            "sessions/compaction-save_",  # ord('_') == 95
            "sessions/compaction-saveX",
            "sessions/other-1",
            "lessons/compaction-save-2026-06-25_18-55-02",
        ]
        uppercase_id = "sessions/Compaction-Save-2026-06-25_18-55-02"

        all_ids = matching_ids + excluded_ids + [uppercase_id]
        conn.executemany(
            "INSERT INTO memories (id, category, tenant_id) VALUES (?, 'sessions', 'default')",
            [(i,) for i in all_ids],
        )

        range_rows = {
            r[0]
            for r in conn.execute(
                "SELECT id FROM memories "
                f"WHERE id >= '{PREFIX}' AND id < '{PREFIX_END}'"
            ).fetchall()
        }
        assert range_rows == set(matching_ids)

        # Case-sensitive LIKE parity matches 100% on all lowercase & boundary IDs.
        like_lower_rows = {
            r[0]
            for r in conn.execute(
                "SELECT id FROM memories "
                "WHERE id != ? AND id LIKE 'sessions/compaction-save-%'",
                (uppercase_id,),
            ).fetchall()
        }
        assert range_rows == like_lower_rows

        # Explicitly verify BINARY range excludes uppercase (matching generator & startswith).
        assert uppercase_id not in range_rows
        assert range_rows == {i for i in all_ids if i.startswith(PREFIX)}
    finally:
        conn.close()


def test_tenant_memories_view_pushes_down_pk_range(tmp_path):
    db_path = tmp_path / "mt.db"
    with open_db(db_path, write=True, tenant_id="tenant_a") as conn:
        bulk_rows = [
            (
                f"lessons/a-{i:04d}",
                "body",
                f"lessons/a-{i:04d}.md",
                "2026-06-01",
                "2026-06-01",
                "2026-06-01",
                "lessons",
                0,
                "tenant_a",
            )
            for i in range(200)
        ] + [
            (
                f"lessons/b-{i:04d}",
                "body",
                f"lessons/b-{i:04d}.md",
                "2026-06-01",
                "2026-06-01",
                "2026-06-01",
                "lessons",
                0,
                "tenant_b",
            )
            for i in range(200)
        ]
        conn.executemany(
            "INSERT INTO memories (id, content, source_file, created_at, updated_at, observed_at, "
            "category, pinned, tenant_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            bulk_rows,
        )
        conn.execute(
            "INSERT INTO memories (id, content, source_file, created_at, updated_at, observed_at, "
            "category, pinned, tenant_id) VALUES (?, 'a', 'a.md', '2026-06-25', '2026-06-25', "
            "'2026-06-25', 'sessions', 1, 'tenant_a')",
            ("sessions/compaction-save-2026-06-25_10-00-00",),
        )
        conn.execute(
            "INSERT INTO memories (id, content, source_file, created_at, updated_at, observed_at, "
            "category, pinned, tenant_id) VALUES (?, 'b', 'b.md', '2026-06-25', '2026-06-25', "
            "'2026-06-25', 'sessions', 1, 'tenant_b')",
            ("sessions/compaction-save-2026-06-25_11-00-00",),
        )
        conn.execute(
            "INSERT INTO memories (id, content, source_file, created_at, updated_at, observed_at, "
            "category, pinned, tenant_id) VALUES (?, 'other', 'o.md', '2026-06-25', '2026-06-25', "
            "'2026-06-25', 'sessions', 1, 'tenant_a')",
            ("sessions/compaction-save.",),
        )
        conn.execute("ANALYZE")

        # tenant_memories TEMP VIEW enforces tenant isolation AND still uses PK range seek.
        scoped_sql = (
            "SELECT id FROM tenant_memories "
            "WHERE id >= 'sessions/compaction-save-' AND id < 'sessions/compaction-save.'"
        )
        scoped_ids = [r[0] for r in conn.execute(scoped_sql).fetchall()]
        assert scoped_ids == ["sessions/compaction-save-2026-06-25_10-00-00"]

        details = [r[3] for r in conn.execute(f"EXPLAIN QUERY PLAN {scoped_sql}").fetchall()]
        assert not any(d.startswith("SCAN memories") for d in details), details
        assert any("sqlite_autoindex_memories_1" in d for d in details), details


def test_enforce_compaction_pin_limit_end_to_end(tmp_path, monkeypatch):
    local_mem = tmp_path / "memory"
    sessions_dir = local_mem / "sessions"
    sessions_dir.mkdir(parents=True)
    db_path = local_mem / "memory.db"

    monkeypatch.setattr(context_monitor, "MEMORY_DIR", sessions_dir)
    monkeypatch.setattr(context_monitor, "SESSIONS_DIR", sessions_dir)
    monkeypatch.setattr(
        memory_common,
        "get_memory_paths",
        lambda: (tmp_path, local_mem, tmp_path / "global"),
    )

    now = time.time()
    recent_ids = []
    recent_md_paths = []
    for idx in range(context_monitor.COMPACTION_PIN_LIMIT + 2):
        ts = time.strftime("%Y-%m-%d_%H-%M-%S", time.gmtime(now - idx * 3600))
        nid = f"sessions/compaction-save-{ts}"
        recent_ids.append((nid, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - idx * 3600))))
        md_path = sessions_dir / f"compaction-save-{ts}.md"
        md_path.write_text(f"# {idx}")
        recent_md_paths.append(md_path)

    old_ts = time.strftime(
        "%Y-%m-%d_%H-%M-%S",
        time.gmtime(now - (context_monitor.COMPACTION_RETENTION_DAYS + 10) * 86400),
    )
    old_id = f"sessions/compaction-save-{old_ts}"
    # context_monitor._enforce_compaction_pin_limit() resolves DB note files as
    # MEMORY_DIR / f"{note_id}.md" (pre-existing layout quirk, unchanged by W7-B).
    old_md_dir = sessions_dir / "sessions"
    old_md_dir.mkdir(parents=True, exist_ok=True)
    old_md = old_md_dir / f"compaction-save-{old_ts}.md"
    old_md.write_text("# expired")

    # Boundary & non-compaction rows that must stay pinned and untouched.
    untouched_ids = [
        "sessions/compaction-save",
        "sessions/compaction-save.",
        "sessions/compaction-save_",
        "sessions/regular-session-note",
        "lessons/compaction-save-2020-01-01_00-00-00",
    ]
    # Orphan .md with no DB row (should be removed).
    orphan_md = sessions_dir / "compaction-save-2026-06-01_00-00-00.md"
    orphan_md.write_text("# orphan")
    # Non-compaction .md with no DB row (should be kept).
    non_compaction_md = sessions_dir / "compaction-save.md"
    non_compaction_md.write_text("# boundary")

    with open_db(db_path, write=True) as conn:
        for nid, created_at in recent_ids:
            conn.execute(
                "INSERT INTO memories (id, content, source_file, created_at, updated_at, "
                "observed_at, category, pinned, tenant_id) "
                "VALUES (?, 'body', ?, ?, ?, ?, 'sessions', 1, 'default')",
                (nid, f"{nid}.md", created_at, created_at, created_at),
            )
        conn.execute(
            "INSERT INTO memories (id, content, source_file, created_at, updated_at, "
            "observed_at, category, pinned, tenant_id) "
            "VALUES (?, 'old', ?, '2020-01-01T00:00:00Z', '2020-01-01T00:00:00Z', "
            "'2020-01-01T00:00:00Z', 'sessions', 1, 'default')",
            (old_id, f"{old_id}.md"),
        )
        # Exact prefix row: matches range predicate, unparseable age -> retained in valid_ids.
        conn.execute(
            "INSERT INTO memories (id, content, source_file, created_at, updated_at, "
            "observed_at, category, pinned, tenant_id) "
            "VALUES ('sessions/compaction-save-', 'exact', 'sessions/compaction-save-.md', "
            "'2026-06-01T00:00:00Z', '2026-06-01T00:00:00Z', '2026-06-01T00:00:00Z', "
            "'sessions', 0, 'default')"
        )
        for uid in untouched_ids:
            cat = uid.split("/", 1)[0]
            conn.execute(
                "INSERT INTO memories (id, content, source_file, created_at, updated_at, "
                "observed_at, category, pinned, tenant_id) "
                "VALUES (?, 'keep', ?, '2020-01-01T00:00:00Z', '2020-01-01T00:00:00Z', "
                "'2020-01-01T00:00:00Z', ?, 1, 'default')",
                (uid, f"{uid}.md", cat),
            )

    context_monitor._enforce_compaction_pin_limit()

    with open_db(db_path, write=False) as conn:
        pinned_map = dict(conn.execute("SELECT id, pinned FROM memories").fetchall())

    # Old compaction note deleted from DB and disk.
    assert old_id not in pinned_map
    assert not old_md.exists()

    # Exact newest COMPACTION_PIN_LIMIT remain pinned; excess unpinned.
    for nid, _ in recent_ids[: context_monitor.COMPACTION_PIN_LIMIT]:
        assert pinned_map[nid] == 1, f"Expected {nid} to stay pinned"
    for nid, _ in recent_ids[context_monitor.COMPACTION_PIN_LIMIT :]:
        assert pinned_map[nid] == 0, f"Expected {nid} to be unpinned"

    # Boundary and non-compaction rows stayed pinned and untouched.
    for uid in untouched_ids:
        assert pinned_map[uid] == 1, f"Expected boundary/non-compaction {uid} untouched"

    # Live compaction .md files and exact-prefix DB row must survive Query 3's orphan sweep.
    assert all(p.exists() for p in recent_md_paths), (
        f"Missing live compaction .md files: {[str(p) for p in recent_md_paths if not p.exists()]}"
    )
    assert "sessions/compaction-save-" in pinned_map

    # Orphan .md removed; boundary .md kept.
    assert not orphan_md.exists()
    assert non_compaction_md.exists()
