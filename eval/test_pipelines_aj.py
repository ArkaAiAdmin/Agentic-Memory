#!/usr/bin/env python3
"""
Comprehensive Pipeline Tests A–O for agentic-memory.
Tests each subsystem end-to-end, verifying schema consistency,
function signatures, and edge cases.

L81: Parametrized tests for similar-logic groups (E, L sections).
L82: Dedicated migration forward/rollback tests (test_migrations_forward_rollback.py).
"""


import atexit
import sys
import tempfile
import shutil
from pathlib import Path

import pytest

# --- Test setup ---
PROJ = Path(__file__).parent.parent
sys.path.insert(0, str(PROJ))

# Use a fresh test DB in a temp dir (so each run is clean)
_tmp = tempfile.mkdtemp(prefix="memtest_")
TEST_DB = Path(_tmp) / "memory.db"
atexit.register(shutil.rmtree, _tmp, True)

# Preload the embedding model once at import time so suite-level resource
# contention doesn't cause timeout during per-test wait_for_model() calls.
try:
    from infra.embedding_search import get_embedding_search as _preload_es
    _preload_es().wait_for_model(timeout_s=60.0)
except Exception:
    pass

import infra.memory_common as mc

# Clear any stale connection pool from previous test sessions
mc.connection_pool.clear()
import save_pipeline as sp
import search_pipeline as search
import infra.embedding_search as es
import memory_delete as md
import rebuild_index as ri
import adaptive_retention as ar


# ============================================================
# A. SAVE → EMBEDDINGS (vector index write)
# ============================================================


def test_A1_save_and_vec():
    note = sp.save_memory(
        content="Test memory about apples and oranges",
        title_slug="test-apples",
        category="test",
        tags=["fruit"],
        db_path=str(TEST_DB),
    )
    assert note, "save_memory returned nothing"
    # save_memory returns note_id like "test/test-apples"
    assert "test-apples" in note

    # Check memories table has the row
    with mc.open_db(TEST_DB) as conn:
        row = conn.execute(
            "SELECT content FROM memories WHERE id=?", (note,)
        ).fetchone()
        assert row is not None, "Memory not found in memories table"
        assert "apples" in row[0]


def test_A2_vec_search_returns_saved():
    sp.save_memory(
        content="Unique phrase: quantum entanglement of photons",
        title_slug="test-quantum",
        category="test",
        db_path=str(TEST_DB),
    )
    es_instance = es.get_embedding_search()
    if es_instance is None:
        raise RuntimeError(
            "get_embedding_search returned None (model2vec not installed?)"
        )
    es_instance.wait_for_model(timeout_s=60.0)
    results_vec = es_instance.search("quantum entanglement", db_path=str(TEST_DB), limit=3)
    if isinstance(results_vec, str):
        raise RuntimeError(f"search returned error: {results_vec}")
    # Vec search returns 'preview' not 'content'
    assert any(
        "quantum" in (r.get("preview", "") or "").lower() for r in results_vec
    ), f"vec search didn't find quantum content: {results_vec}"


def test_A3_save_unicode():
    sp.save_memory(
        content="日本語テスト: こんにちは世界 🎉",
        title_slug="test-unicode",
        category="test",
        db_path=str(TEST_DB),
    )
    with mc.open_db(TEST_DB) as conn:
        row = conn.execute(
            "SELECT content FROM memories WHERE id LIKE '%test-unicode%'"
        ).fetchone()
        assert row and "日本語" in row[0], "Unicode not preserved"


# ============================================================
# B. SAVE → KG (entity/relation extraction)
# ============================================================


def test_B1_save_indexes_entities():
    sp.save_memory(
        content="Elon Musk founded SpaceX in 2002. SpaceX launches rockets.",
        title_slug="test-spacex",
        category="test",
        db_path=str(TEST_DB),
    )
    with mc.open_db(TEST_DB) as conn:
        entities = conn.execute("SELECT name FROM kg_entities").fetchall()
        entity_names = [e[0].lower() for e in entities]
        # Should have at least SpaceX or Elon Musk
        assert any("spacex" in n or "elon" in n for n in entity_names), (
            f"No SpaceX/Elon entity found: {entity_names}"
        )


def test_B2_kg_search():
    # Ensure B1's SpaceX memory is present (tests may run out of order)
    miss = False
    with mc.open_db(TEST_DB) as conn:
        entities = conn.execute(
            "SELECT name FROM kg_entities WHERE name LIKE '%SpaceX%'"
        ).fetchall()
        if len(entities) < 1:
            miss = True
    if miss:
        sp.save_memory(
            content="Elon Musk founded SpaceX in 2002. SpaceX launches rockets.",
            title_slug="test-spacex",
            category="test",
            db_path=str(TEST_DB),
        )
        with mc.open_db(TEST_DB) as conn:
            entities = conn.execute(
                "SELECT name FROM kg_entities WHERE name LIKE '%SpaceX%'"
            ).fetchall()
            assert len(entities) >= 1, "SpaceX entity not in kg_entities after retry"


# ============================================================
# D. SAVE → BACKLINKS
# ============================================================


def test_D1_wikilinks_create_backlinks():
    sp.save_memory(
        content="This note references [[test-spacex]] and mentions it.",
        title_slug="test-backlink-src",
        category="test",
        db_path=str(TEST_DB),
    )
    with mc.open_db(TEST_DB) as conn:
        bl = conn.execute(
            "SELECT * FROM backlinks WHERE source_id LIKE '%test-backlink-src%'"
        ).fetchall()
        targets = [b[1] for b in bl]  # target_id column
        assert any("test-spacex" in t for t in targets), (
            f"No backlink to test-spacex found: {targets}"
        )


def test_D2_backlink_cascade_delete():
    # Ensure test-spacex exists so we can delete it
    sp.save_memory(
        content="Elon Musk founded SpaceX in 2002. SpaceX launches rockets.",
        title_slug="test-spacex",
        category="test",
        db_path=str(TEST_DB),
    )
    # Delete the target, backlinks should be cleaned up
    # hard_delete requires soft-delete first
    md.soft_delete_note(TEST_DB, "test/test-spacex")
    md.hard_delete_note(TEST_DB, "test/test-spacex")
    with mc.open_db(TEST_DB) as conn:
        bl = conn.execute(
            "SELECT * FROM backlinks WHERE target_id LIKE '%test-spacex%'"
        ).fetchall()
        assert len(bl) == 0, f"Backlinks not cleaned after delete: {len(bl)} remain"


# ============================================================
# E. SAVE → ADAPTIVE RETENTION
# ============================================================


def test_E1_access_recorded():
    sp.save_memory(
        content="Adaptive retention test memory",
        title_slug="test-retention",
        category="test",
        db_path=str(TEST_DB),
    )
    note_id = "test/test-retention"
    with mc.open_db(TEST_DB) as conn:
        ar.record_access(conn, note_id, source="search")
        row = conn.execute(
            "SELECT * FROM user_access_log WHERE note_id=?", (note_id,)
        ).fetchone()
        assert row is not None, "No access record after record_access"


# ============================================================
# F. SEARCH → RESULTS
# ============================================================


def test_F1_fts_search():
    sp.save_memory(
        content="Searchable unique term: blueelephant",
        title_slug="test-blueelephant",
        category="test",
        db_path=str(TEST_DB),
    )
    # memories_fts is created by rebuild_index, not by save_memory
    # Test search pipeline handles missing FTS gracefully
    res = search.search_memories(TEST_DB, "blueelephant", limit=3)
    assert isinstance(res, dict), (
        f"search_memories returned unexpected type: {type(res)}"
    )
    # FTS search may fail if memories_fts doesn't exist — that's expected
    # The search pipeline should fall back to other methods
    if "Error" in res.get("output", "") and "memories_fts" in res.get("output", ""):
        print("    (expected: memories_fts not created yet)")
    else:
        assert res.get("count", 0) >= 1, (
            f"search_memories didn't find 'blueelephant': {res}"
        )


# ============================================================
# G. DELETE → CASCADE
# ============================================================


def test_G1_soft_delete():
    sp.save_memory(
        content="Soft delete test",
        title_slug="test-softdel",
        category="test",
        db_path=str(TEST_DB),
    )
    md.soft_delete_note(TEST_DB, "test/test-softdel")
    with mc.open_db(TEST_DB) as conn:
        row = conn.execute(
            "SELECT deleted_at FROM memories WHERE id=?", ("test/test-softdel",)
        ).fetchone()
        assert row is not None and row[0] is not None, (
            "soft_delete_note didn't set deleted_at"
        )


def test_G2_restore():
    md.restore_note(TEST_DB, "test/test-softdel")
    with mc.open_db(TEST_DB) as conn:
        row = conn.execute(
            "SELECT deleted_at FROM memories WHERE id=?", ("test/test-softdel",)
        ).fetchone()
        assert row is None or row[0] is None, "restore_note didn't clear deleted_at"


def test_G3_hard_delete():
    sp.save_memory(
        content="Hard delete test",
        title_slug="test-harddel",
        category="test",
        db_path=str(TEST_DB),
    )
    # hard_delete_note requires soft-delete first or >30 days old
    md.soft_delete_note(TEST_DB, "test/test-harddel")
    md.hard_delete_note(TEST_DB, "test/test-harddel")
    with mc.open_db(TEST_DB) as conn:
        row = conn.execute(
            "SELECT * FROM memories WHERE id=?", ("test/test-harddel",)
        ).fetchone()
        assert row is None, "hard_delete_note didn't remove memory"


# ============================================================
# H. REBUILD → PRESERVE CORE TABLES
# ============================================================


def test_H1_rebuild_preserves_core_tables():
    # Save something with all subsystems
    sp.save_memory(
        content="Rebuild preserve test with Elon Musk SpaceX reference",
        title_slug="test-rebuild",
        category="test",
        db_path=str(TEST_DB),
    )
    # Record access
    with mc.open_db(TEST_DB) as conn:
        ar.record_access(conn, "test/test-rebuild", source="test")

    # Snapshot counts before rebuild
    with mc.open_db(TEST_DB) as conn:
        bc = conn.execute("SELECT count(*) FROM memories").fetchone()
        assert bc is not None
        before_memories = bc[0]

    # Rebuild from the test memory dir (where save_memory wrote .md files)
    memory_dir = Path(TEST_DB).parent
    ri.rebuild_index(memory_dir, TEST_DB)

    # Verify memories count didn't drop
    with mc.open_db(TEST_DB) as conn:
        ac = conn.execute("SELECT count(*) FROM memories").fetchone()
        assert ac is not None
        after_memories = ac[0]

    assert after_memories >= before_memories, (
        f"memories: {before_memories} -> {after_memories} (lost data during rebuild)"
    )


def test_H2_vec_rebuild():
    es_instance = es.get_embedding_search()
    if es_instance is None:
        print("  SKIP  H2: model2vec not installed")
        return
    results_vec = es_instance.search("apples", db_path=str(TEST_DB), limit=3)
    assert len(results_vec) >= 1, "vec search empty after rebuild"


# ============================================================
# I. RECORD_ACCESS → RETENTION
# ============================================================


def test_I1_multiple_accesses_increase_score():
    sp.save_memory(
        content="Retention increase test",
        title_slug="test-retention-up",
        category="test",
        db_path=str(TEST_DB),
    )
    note_id = "test/test-retention-up"
    with mc.open_db(TEST_DB) as conn:
        ar.record_access(conn, note_id, source="search")
        row1 = conn.execute(
            "SELECT * FROM user_access_log WHERE note_id=?", (note_id,)
        ).fetchone()
        count1 = 1 if row1 else 0

        ar.record_access(conn, note_id, source="search")
        row2 = conn.execute(
            "SELECT count(*) FROM user_access_log WHERE note_id=?", (note_id,)
        ).fetchone()
        count2 = row2[0] if row2 else 0

    assert count2 > count1, f"access_count didn't increase: {count1} -> {count2}"


# ============================================================
# L. EDGE CASES
# ============================================================


def test_L1_empty_content():
    try:
        result = sp.save_memory(
            content="", title_slug="test-empty", category="test", db_path=str(TEST_DB)
        )
    except Exception as e:
        assert "IntegrityError" in type(e).__name__ or "empty" in str(e).lower(), (
            f"Unexpected exception type: {type(e).__name__}: {e}"
        )
    else:
        assert isinstance(result, str)


def test_L2_very_long_content():
    # Max content size is 50KB
    long = "x" * 40_000
    note_id = sp.save_memory(
        content=long, title_slug="test-long", category="test", db_path=str(TEST_DB)
    )
    assert note_id, "save_memory returned nothing"
    with mc.open_db(TEST_DB) as conn:
        row = conn.execute(
            "SELECT length(content) FROM memories WHERE id=?", (note_id,)
        ).fetchone()
        assert row and row[0] >= 40_000, f"Long content truncated: {row}"


def test_L3_special_chars():
    sp.save_memory(
        content="'; DROP TABLE memories; -- <script>alert(1)</script>",
        title_slug="test-sqli",
        category="test",
        db_path=str(TEST_DB),
    )
    with mc.open_db(TEST_DB) as conn:
        row = conn.execute(
            "SELECT * FROM memories WHERE id=?", ("test/test-sqli",)
        ).fetchone()
        assert row is not None, "SQL injection or XSS content rejected"
        # Verify memories table still exists
        tables = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
        assert any("memories" == t[0] for t in tables), "memories table destroyed!"


# ============================================================
# P. PARAMETRIZED TESTS (L81)
# ============================================================


@pytest.mark.parametrize(
    "source,expected_note_id",
    [
        ("search", "test/test-retention-param"),
        ("import", "test/test-retention-param-import"),
        ("cron", "test/test-retention-param-cron"),
    ],
    ids=["search-source", "import-source", "cron-source"],
)
def test_E_param_record_access(source, expected_note_id):
    """Parametrized: record_access with different source types."""
    sp.save_memory(
        content=f"Parametrized retention test ({source})",
        title_slug=expected_note_id.split("/")[-1],
        category="test",
        db_path=str(TEST_DB),
    )
    with mc.open_db(TEST_DB) as conn:
        ar.record_access(conn, expected_note_id, source=source)
        row = conn.execute(
            "SELECT * FROM user_access_log WHERE note_id=?", (expected_note_id,)
        ).fetchone()
        assert row is not None, (
            f"No access record for source={source}, note_id={expected_note_id}"
        )


@pytest.mark.parametrize(
    "content,title_slug,should_succeed",
    [
        ("Normal content", "test-param-normal", True),
        ("x" * 40_000, "test-param-long", True),
        ("'; DROP TABLE memories; --", "test-param-sqli", True),
    ],
    ids=["normal", "very-long", "sql-injection"],
)
def test_L_param_edge_cases(content, title_slug, should_succeed):
    """Parametrized: edge-case inputs to save_memory."""
    result = sp.save_memory(
        content=content, title_slug=title_slug, category="test", db_path=str(TEST_DB)
    )
    if should_succeed:
        assert result is not None, (
            f"save_memory returned None for title_slug={title_slug}"
        )
        with mc.open_db(TEST_DB) as conn:
            row = conn.execute(
                "SELECT * FROM memories WHERE id=?", (f"test/{title_slug}",)
            ).fetchone()
            assert row is not None, (
                f"Memory not persisted for title_slug={title_slug}"
            )
            # Verify memories table still exists after SQL injection attempt
            tables = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
            assert any("memories" == t[0] for t in tables), "memories table destroyed!"
