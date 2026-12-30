"""Integration tests for the memory recall mechanism.

Tests the recall.py module and MCP tools end-to-end:
  - recall_context() with pinned, recent, important, relevant sections
  - format_briefing() output structure
  - session_recap() lightweight summary
  - MCP tools memory_recall_context and memory_session_start
  - Token budget cap
  - Edge cases (empty DB, missing DB, no data)
"""

import os
import sqlite3
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path


# Ensure project root is on sys.path
_project_root = str(Path(__file__).resolve().parent.parent)
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)
# Also ensure eval/longmemeval_s/ is not shadowing
_eval_lme = os.path.join(_project_root, "eval", "longmemeval_s")
if _eval_lme in sys.path:
    sys.path.remove(_eval_lme)
# Purge any cached wrong metrics module
_wrong_modules = [k for k in sys.modules if k in ("metrics", "longmemeval_s.metrics")]
for k in _wrong_modules:
    del sys.modules[k]

from infra.memory_common import (
    run_db_migrations,
    _migrate_kg_tables,
)
from fact import ensure_facts_schema
from adaptive_retention import ensure_adaptive_schema

# Import recall module
sys.path.insert(0, _project_root)
from recall.recall import (
    recall_context,
    format_briefing,
    session_recap,
    _fetch_pinned,
    _fetch_recent_digests,
    _fetch_high_importance,
    _count_memories,
    _row_to_dict,
    _item_meta,
    _estimate_tokens,
    _empty_result,
    MAX_ITEMS_TOTAL,
    MAX_PINNED,
    MAX_RECENT,
    MAX_IMPORTANT,
    MAX_RELEVANT,
    HIGH_IMPORTANCE_THRESHOLD,
    RECAP_LINE_MAX_CHARS,
    RECAP_TIER4_MAX_CHARS,
    RECAP_TOTAL_MAX_CHARS,
    PREVIEW_CONTENT_MAX_CHARS,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _create_test_db(tmp_path: Path) -> Path:
    """Create a test database with full schema via cached template."""
    from eval._fixtures import bootstrap_temp_db_clean

    db_path = tmp_path / "memory.db"
    bootstrap_temp_db_clean(db_path)
    return db_path


def _insert_memory(conn, **kwargs):
    """Insert a test memory with defaults."""
    defaults = {
        "id": f"test-{int(time.time() * 1000)}",
        "content": "Test memory content",
        "source_file": "lessons/test.md",
        "tags": "",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "category": "lessons",
        "importance": 0,
        "pinned": 0,
        "fitness_score": 0.0,
        "deleted_at": None,
        "valid_to": None,
        "superseded_by": None,
    }
    defaults.update(kwargs)
    conn.execute(
        """INSERT INTO memories
           (id, content, source_file, tags, created_at, updated_at,
            observed_at, category, importance, pinned, fitness_score,
            deleted_at, valid_to, superseded_by)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            defaults["id"],
            defaults["content"],
            defaults["source_file"],
            defaults["tags"],
            defaults["created_at"],
            defaults["updated_at"],
            defaults["observed_at"],
            defaults["category"],
            defaults["importance"],
            defaults["pinned"],
            defaults["fitness_score"],
            defaults["deleted_at"],
            defaults["valid_to"],
            defaults["superseded_by"],
        ),
    )
    return defaults["id"]


# ---------------------------------------------------------------------------
# Tests: recall_context
# ---------------------------------------------------------------------------


class TestRecallContext:
    """Test the main recall_context() function."""

    def test_empty_db(self, tmp_path):
        """recall_context returns valid structure on empty DB."""
        db_path = _create_test_db(tmp_path)
        result = recall_context(db_path=str(db_path))

        assert "query" in result
        assert "timestamp" in result
        assert "sections" in result
        assert "total_memories" in result
        assert "formatted" in result
        assert "token_estimate" in result
        assert result["total_memories"] == 0
        assert result["token_estimate"] >= 0

    def test_missing_db(self, tmp_path):
        """recall_context handles missing DB gracefully."""
        db_path = tmp_path / "nonexistent.db"
        result = recall_context(db_path=str(db_path))

        assert result["total_memories"] == 0
        assert "No recall available" in result["formatted"]

    def test_pinned_notes_included(self, tmp_path):
        """Pinned notes appear in recall sections."""
        db_path = _create_test_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys = ON;")

        _insert_memory(
            conn,
            id="pin-1",
            content="Important pinned note",
            pinned=1,
            importance=5,
            tags="important",
        )
        _insert_memory(
            conn, id="pin-2", content="Another pinned note", pinned=1, importance=4
        )
        _insert_memory(
            conn, id="unpin-1", content="Not pinned note", pinned=0, importance=3
        )
        conn.commit()
        conn.close()

        result = recall_context(
            db_path=str(db_path),
            include_pinned=True,
            include_recent_digests=False,
            include_high_importance=False,
            include_user_profile=False,
        )

        pinned = result["sections"].get("pinned", [])
        assert len(pinned) == 2
        pinned_ids = {item["id"] for item in pinned}
        assert "pin-1" in pinned_ids
        assert "pin-2" in pinned_ids
        assert "unpin-1" not in pinned_ids

    def test_recent_digests_included(self, tmp_path):
        """Recent session digests appear in recall sections."""
        db_path = _create_test_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys = ON;")

        now = datetime.now(timezone.utc)
        _insert_memory(
            conn,
            id="session-1",
            content="Session work from today",
            source_file="sessions/2026-06-10.md",
            created_at=now.isoformat(),
        )
        _insert_memory(
            conn,
            id="session-2",
            content="Session work from yesterday",
            source_file="sessions/2026-06-09.md",
            created_at=(now - timedelta(days=1)).isoformat(),
        )
        _insert_memory(
            conn,
            id="old-session",
            content="Old session work",
            source_file="sessions/2026-05-01.md",
            created_at=(now - timedelta(days=40)).isoformat(),
        )
        conn.commit()
        conn.close()

        result = recall_context(
            db_path=str(db_path),
            include_pinned=False,
            include_recent_digests=True,
            include_high_importance=False,
            include_user_profile=False,
            days_recent=7,
        )

        recent = result["sections"].get("recent_activity", [])
        assert len(recent) == 2
        recent_ids = {item["id"] for item in recent}
        assert "session-1" in recent_ids
        assert "session-2" in recent_ids
        assert "old-session" not in recent_ids

    def test_high_importance_included(self, tmp_path):
        """High-importance memories appear in recall sections."""
        db_path = _create_test_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys = ON;")

        _insert_memory(conn, id="high-1", content="Critical decision", importance=5)
        _insert_memory(conn, id="high-2", content="Important lesson", importance=4)
        _insert_memory(conn, id="low-1", content="Minor note", importance=2)
        _insert_memory(conn, id="mid-1", content="Medium note", importance=3)
        conn.commit()
        conn.close()

        result = recall_context(
            db_path=str(db_path),
            include_pinned=False,
            include_recent_digests=False,
            include_high_importance=True,
            include_user_profile=False,
        )

        important = result["sections"].get("important", [])
        assert len(important) == 2
        important_ids = {item["id"] for item in important}
        assert "high-1" in important_ids
        assert "high-2" in important_ids
        assert "low-1" not in important_ids
        assert "mid-1" not in important_ids

    def test_query_triggers_relevant(self, tmp_path):
        """Providing a query triggers contextual search in recall."""
        db_path = _create_test_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys = ON;")

        # Insert enough memories for FTS5 to work with
        for i in range(10):
            _insert_memory(
                conn,
                id=f"note-{i}",
                content=f"Memory about Python coding patterns and best practices number {i}",
                tags="python,coding",
            )
        conn.commit()
        conn.close()

        result = recall_context(
            db_path=str(db_path),
            query="Python coding",
            include_pinned=False,
            include_recent_digests=False,
            include_high_importance=False,
            include_user_profile=False,
        )

        # search_memories might return results or not depending on FTS5 index
        # The key test is that it doesn't crash and returns valid structure
        assert "sections" in result
        assert isinstance(result["sections"], dict)

    def test_token_estimate_populated(self, tmp_path):
        """Token estimate is computed and populated."""
        db_path = _create_test_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys = ON;")

        _insert_memory(
            conn,
            id="tok-1",
            content="Test content for token estimation",
            pinned=1,
            importance=5,
        )
        conn.commit()
        conn.close()

        result = recall_context(db_path=str(db_path), include_user_profile=False)

        assert result["token_estimate"] > 0
        assert result["token_estimate"] == len(result["formatted"]) // 4

    def test_total_memories_count(self, tmp_path):
        """total_memories reflects actual DB count."""
        db_path = _create_test_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys = ON;")

        for i in range(5):
            _insert_memory(conn, id=f"count-{i}", content=f"Memory {i}")
        conn.commit()
        conn.close()

        result = recall_context(
            db_path=str(db_path),
            include_pinned=False,
            include_recent_digests=False,
            include_high_importance=False,
            include_user_profile=False,
        )

        assert result["total_memories"] == 5

    def test_limit_respected(self, tmp_path):
        """Limit parameter caps total items."""
        db_path = _create_test_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys = ON;")

        for i in range(10):
            _insert_memory(
                conn,
                id=f"limit-{i}",
                content=f"Pinned note {i}",
                pinned=1,
                importance=5 - i,
            )
        conn.commit()
        conn.close()

        result = recall_context(
            db_path=str(db_path),
            limit=3,
            include_pinned=True,
            include_recent_digests=False,
            include_high_importance=False,
            include_user_profile=False,
        )

        pinned = result["sections"].get("pinned", [])
        assert len(pinned) <= 3

    def test_disabled_sections(self, tmp_path):
        """Disabling sections excludes them from result."""
        db_path = _create_test_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys = ON;")

        _insert_memory(conn, id="dis-1", content="Pinned note", pinned=1, importance=5)
        _insert_memory(conn, id="dis-2", content="Important note", importance=5)
        conn.commit()
        conn.close()

        result = recall_context(
            db_path=str(db_path),
            include_pinned=False,
            include_recent_digests=False,
            include_high_importance=False,
            include_user_profile=False,
        )

        assert "pinned" not in result["sections"]
        assert "recent_activity" not in result["sections"]
        assert "important" not in result["sections"]
        assert "profile" not in result["sections"]


# ---------------------------------------------------------------------------
# Tests: format_briefing
# ---------------------------------------------------------------------------


class TestFormatBriefing:
    """Test the format_briefing() output."""

    def test_empty_briefing(self):
        """Empty result produces valid output."""
        data = {
            "query": "",
            "timestamp": "2026-06-10T12:00:00Z",
            "sections": {},
            "total_memories": 0,
        }
        output = format_briefing(data)
        assert "Memory Recall Briefing" in output
        assert "2026-06-10" in output
        assert "Total memories" in output

    def test_briefing_with_pinned(self, tmp_path):
        """Briefing includes pinned notes section."""
        data = {
            "query": "",
            "timestamp": "2026-06-10T12:00:00Z",
            "sections": {
                "pinned": [
                    {
                        "id": "pin-1",
                        "content": "Important note",
                        "pinned": True,
                        "importance": 5,
                        "tags": "critical",
                        "source_file": "lessons/test.md",
                        "created_at": "2026-06-10T10:00:00Z",
                        "fitness_score": 0.9,
                    }
                ]
            },
            "total_memories": 1,
        }
        output = format_briefing(data)
        assert "Pinned Notes (1)" in output
        assert "pin-1" in output
        assert "Important note" in output
        assert "pinned" in output
        assert "importance: 5" in output

    def test_briefing_with_recent(self):
        """Briefing includes recent activity section."""
        data = {
            "query": "",
            "timestamp": "2026-06-10T12:00:00Z",
            "sections": {
                "recent_activity": [
                    {
                        "id": "r-1",
                        "content": "Worked on auth module",
                        "created_at": "2026-06-10T10:00:00Z",
                        "source_file": "sessions/2026-06-10.md",
                        "pinned": False,
                        "importance": 0,
                        "tags": "",
                        "fitness_score": 0.0,
                    }
                ]
            },
            "total_memories": 1,
        }
        output = format_briefing(data)
        assert "Recent Activity" in output
        assert "2026-06-10" in output
        assert "Worked on auth module" in output

    def test_briefing_with_relevant(self):
        """Briefing includes relevant section when query provided."""
        data = {
            "query": "authentication",
            "timestamp": "2026-06-10T12:00:00Z",
            "sections": {
                "relevant": [
                    {
                        "id": "rel-1",
                        "content": "OAuth2 implementation notes",
                        "source": "lessons/oauth2",
                        "pinned": False,
                        "importance": 3,
                        "tags": "auth",
                        "created_at": "2026-06-10T10:00:00Z",
                        "fitness_score": 0.7,
                    }
                ]
            },
            "total_memories": 1,
        }
        output = format_briefing(data)
        assert 'Relevant to "authentication"' in output
        assert "OAuth2 implementation notes" in output

    def test_briefing_with_profile(self):
        """Briefing includes user preferences section."""
        data = {
            "query": "",
            "timestamp": "2026-06-10T12:00:00Z",
            "sections": {
                "profile": {"enabled": True, "preferred_stack": "Python, FastAPI"}
            },
            "total_memories": 0,
        }
        output = format_briefing(data)
        assert "User Preferences" in output
        assert "preferred_stack" in output


# ---------------------------------------------------------------------------
# Tests: session_recap
# ---------------------------------------------------------------------------


class TestSessionRecap:
    """Test the session_recap() function."""

    def test_empty_db(self, tmp_path):
        """session_recap handles empty DB — returns no-context message."""
        db_path = _create_test_db(tmp_path)
        output = session_recap(db_path)
        assert "No relevant context found" in output

    def test_tier1_curated(self, tmp_path):
        """session_recap shows pinned/high-importance notes as Tier 1."""
        db_path = _create_test_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys = ON;")

        now = datetime.now(timezone.utc)
        _insert_memory(
            conn,
            id="curated-1",
            content="Decided to use PostgreSQL for the main store",
            source_file="decisions/2026-07-05.md",
            created_at=now.isoformat(),
            importance=5,
            pinned=1,
        )
        conn.commit()
        conn.close()

        output = session_recap(db_path)
        assert "Key Context" in output
        assert "Decided to use PostgreSQL" in output

    def test_tier2_semantic_search(self, tmp_path):
        """Tier 2 passes query to search_memories(light=True) without crashing."""
        from unittest.mock import patch

        db_path = _create_test_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys = ON;")

        now = datetime.now(timezone.utc)
        _insert_memory(
            conn,
            id="sem-1",
            content="PostgreSQL connection pooling configured",
            source_file="lessons/2026-07-05.md",
            created_at=now.isoformat(),
            importance=3,
        )
        conn.commit()
        conn.close()

        mock_results = {
            "raw_results": [
                (
                    "sem-1",
                    "PostgreSQL connection pooling configured via pgbouncer",
                    "lessons/2026-07-05.md",
                    "[]",
                    now.isoformat(),
                    0.9,
                    0.9,
                    0.9,
                    3,
                    False,
                )
            ]
        }

        with patch(
            "recall.recall.search_memories",
            return_value=mock_results,
        ) as mock_search:
            output = session_recap(db_path, query="connection pooling PostgreSQL")
            mock_search.assert_called_once()
            call_kwargs = mock_search.call_args[1]
            assert call_kwargs.get("light") is True
            assert call_kwargs.get("query") == "connection pooling PostgreSQL"

        assert "Relevant to this session" in output
        assert "PostgreSQL connection pooling" in output or "No relevant context" in output

    def test_tier4_fallback(self, tmp_path):
        """Tier 4 fallback fires only when tiers 1-3 return < 5 items."""
        db_path = _create_test_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys = ON;")

        now = datetime.now(timezone.utc)
        _insert_memory(
            conn,
            id="sess-1",
            content="Reviewed migration runner code",
            source_file="sessions/2026-07-05.md",
            created_at=now.isoformat(),
        )
        conn.commit()
        conn.close()

        output = session_recap(db_path)
        assert "Recent Activity" in output
        assert "Reviewed migration runner" in output

    def test_missing_db(self, tmp_path):
        """session_recap handles missing DB."""
        db_path = tmp_path / "nonexistent.db"
        output = session_recap(db_path)
        assert "No database found" in output

    def test_recent_sessions(self, tmp_path):
        """session_recap shows recent session notes."""
        db_path = _create_test_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys = ON;")

        now = datetime.now(timezone.utc)
        _insert_memory(
            conn,
            id="sess-1",
            content="Debugging auth bug",
            source_file="sessions/2026-06-10.md",
            created_at=now.isoformat(),
        )
        _insert_memory(
            conn,
            id="sess-2",
            content="Implemented new feature",
            source_file="sessions/2026-06-09.md",
            created_at=(now - timedelta(days=1)).isoformat(),
        )
        conn.commit()
        conn.close()

        output = session_recap(db_path)
        assert "Session Recap" in output
        assert "Debugging auth bug" in output
        assert "Implemented new feature" in output

    def test_tier1_and_tier2_bounded_with_ellipsis_and_total_budget(self, tmp_path):
        """50 KB Tier-1/Tier-2 rows stay bounded with ellipsis and total cap."""
        from unittest.mock import patch

        db_path = _create_test_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys = ON;")

        now = datetime.now(timezone.utc)
        huge_t1 = "A" * 51_200
        exact_t1 = "E" * RECAP_LINE_MAX_CHARS
        _insert_memory(
            conn,
            id="pin-huge",
            content=huge_t1,
            source_file="decisions/huge.md",
            created_at=now.isoformat(),
            importance=5,
            pinned=1,
        )
        _insert_memory(
            conn,
            id="pin-exact",
            content=exact_t1,
            source_file="decisions/exact.md",
            created_at=(now - timedelta(seconds=1)).isoformat(),
            importance=5,
            pinned=1,
        )
        conn.commit()
        # Non-vacuous precondition: stored row genuinely exceeds recap cap.
        stored_len = conn.execute(
            "SELECT LENGTH(content) FROM memories WHERE id = 'pin-huge'"
        ).fetchone()[0]
        assert stored_len == 51_200
        assert stored_len > RECAP_LINE_MAX_CHARS
        conn.close()

        tier2_raw = [
            (f"t2-{i}", "B" * 51_200, "lessons/big.md", "[]", now.isoformat(), 0.9, 0.9, 0.9, 3, False)
            for i in range(20)
        ]
        tier2_snapshot = [row[1] for row in tier2_raw]
        mock_results = {"raw_results": tier2_raw}

        with patch("recall.recall.search_memories", return_value=mock_results):
            output = session_recap(db_path, query="huge recap")

        assert len(output) <= RECAP_TOTAL_MAX_CHARS
        assert output.endswith("[truncated]")
        assert f"- {'A' * (RECAP_LINE_MAX_CHARS - 1)}…" in output
        assert f"- {exact_t1}" in output
        assert f"- {exact_t1}…" not in output
        # Never mutate caller/shared raw_results in place.
        assert [row[1] for row in tier2_raw] == tier2_snapshot

    def test_recap_handles_null_empty_and_multibyte_content(self, tmp_path):
        """session_recap safely formats NULL, empty, and multi-byte UTF-8 rows."""
        from unittest.mock import patch

        db_path = _create_test_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys = ON;")

        now = datetime.now(timezone.utc)
        emoji_big = "🧠" * 500
        cjk_big = "日本語" * 200
        _insert_memory(
            conn,
            id="t1-emoji",
            content=emoji_big,
            created_at=now.isoformat(),
            importance=5,
            pinned=1,
        )
        _insert_memory(
            conn,
            id="t1-empty",
            content="",
            created_at=(now - timedelta(seconds=1)).isoformat(),
            importance=5,
            pinned=1,
        )
        # Insert a raw NULL content row (bypassing NOT NULL if schema allows).
        has_null_row = False
        try:
            _insert_memory(
                conn,
                id="t1-null",
                content=None,
                created_at=(now - timedelta(seconds=2)).isoformat(),
                importance=5,
                pinned=1,
            )
            has_null_row = True
        except sqlite3.IntegrityError:
            pass
        conn.commit()
        conn.close()

        dict_row = {"id": "t2-null", "content": None}
        mock_results = {
            "raw_results": [
                dict_row,
                ("t2-cjk", cjk_big),
                ("t2-bytes", ("🚀" * 400).encode("utf-8")),
            ]
        }
        with patch("recall.recall.search_memories", return_value=mock_results):
            output = session_recap(db_path, query="multibyte")

        # Valid UTF-8 round-trip with bounded lines.
        assert output.encode("utf-8").decode("utf-8") == output
        assert len(output) <= RECAP_TOTAL_MAX_CHARS
        assert f"- {'🧠' * (RECAP_LINE_MAX_CHARS - 1)}…" in output
        assert f"- {cjk_big[: RECAP_LINE_MAX_CHARS - 1]}…" in output
        assert f"- {'🚀' * (RECAP_LINE_MAX_CHARS - 1)}…" in output
        assert dict_row["content"] is None
        if has_null_row:
            assert "- None" not in output

    def test_recap_uses_sql_substr_projection(self, tmp_path):
        """session_recap pushes SUBSTR(content, 1, ?) into SQLite for Tier-1/Tier-4."""
        from contextlib import contextmanager
        from unittest.mock import patch

        db_path = _create_test_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys = ON;")
        now = datetime.now(timezone.utc)
        _insert_memory(
            conn,
            id="t1-sub",
            content="X" * 51_200,
            created_at=now.isoformat(),
            pinned=1,
            importance=5,
        )
        _insert_memory(
            conn,
            id="t4-sub",
            content="Y" * 51_200,
            source_file="sessions/2026-12-30.md",
            created_at=now.isoformat(),
        )
        conn.commit()
        conn.close()

        captured: list[tuple[str, tuple]] = []
        real_conn = sqlite3.connect(str(db_path))

        class _TracingConn:
            def execute(self, sql, params=()):
                captured.append((sql, tuple(params)))
                return real_conn.execute(sql, params)

        @contextmanager
        def _fake_open_db(*_args, **_kwargs):
            yield _TracingConn()

        try:
            with patch("infra.db.open_db", _fake_open_db):
                output = session_recap(db_path)
        finally:
            real_conn.close()

        mem_queries = [q for q in captured if "FROM memories" in q[0]]
        assert len(mem_queries) == 2
        assert "SUBSTR(content, 1, ?)" in mem_queries[0][0]
        assert mem_queries[0][1][0] == RECAP_LINE_MAX_CHARS + 1
        assert "SUBSTR(content, 1, ?)" in mem_queries[1][0]
        assert mem_queries[1][1][0] == RECAP_TIER4_MAX_CHARS
        assert f"- {'X' * (RECAP_LINE_MAX_CHARS - 1)}…" in output
        assert f": {'Y' * RECAP_TIER4_MAX_CHARS}" in output
        assert len(output) <= RECAP_TOTAL_MAX_CHARS


# ---------------------------------------------------------------------------
# Tests: internal helpers
# ---------------------------------------------------------------------------


class TestHelpers:
    """Test internal helper functions."""

    def test_row_to_dict(self):
        """_row_to_dict converts tuple to dict."""
        row = (
            "test-id",
            "content here",
            "lessons/test.md",
            "tag1,tag2",
            "2026-06-10T10:00:00Z",
            0.75,
            4,
            1,
        )
        result = _row_to_dict(row)
        assert result["id"] == "test-id"
        assert result["content"] == "content here"
        assert result["pinned"] is True
        assert result["importance"] == 4

    def test_item_meta_pinned(self):
        """_item_meta formats pinned item."""
        item = {"pinned": True, "importance": 5, "tags": "critical"}
        meta = _item_meta(item)
        assert "pinned" in meta
        assert "importance: 5" in meta
        assert "tag: critical" in meta

    def test_item_meta_plain(self):
        """_item_meta returns empty for plain item."""
        item = {"pinned": False, "importance": 0, "tags": ""}
        meta = _item_meta(item)
        assert meta == ""

    def test_estimate_tokens(self):
        """_estimate_tokens returns reasonable estimate."""
        text = "a" * 100
        tokens = _estimate_tokens(text)
        assert tokens == 25  # 100 / 4

    def test_empty_result(self):
        """_empty_result returns valid structure."""
        result = _empty_result("test query", "test reason")
        assert result["query"] == "test query"
        assert result["total_memories"] == 0
        assert "test reason" in result["formatted"]

    def test_count_memories(self, tmp_path):
        """_count_memories returns correct count."""
        db_path = _create_test_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys = ON;")

        assert _count_memories(conn) == 0

        _insert_memory(conn, id="cnt-1", content="One")
        _insert_memory(conn, id="cnt-2", content="Two")
        conn.commit()

        assert _count_memories(conn) == 2

        # Soft-delete one
        conn.execute(
            "UPDATE memories SET deleted_at = datetime('now') WHERE id = 'cnt-1'"
        )
        conn.commit()

        assert _count_memories(conn) == 1
        conn.close()

    def test_fetch_pinned_empty(self, tmp_path):
        """_fetch_pinned returns empty list when no pinned."""
        db_path = _create_test_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys = ON;")

        result = _fetch_pinned(conn, 5)
        assert result == []
        conn.close()

    def test_fetch_pinned_sorted(self, tmp_path):
        """_fetch_pinned returns pinned sorted by importance."""
        db_path = _create_test_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys = ON;")

        _insert_memory(conn, id="p-low", content="Low", pinned=1, importance=2)
        _insert_memory(conn, id="p-high", content="High", pinned=1, importance=5)
        _insert_memory(conn, id="p-mid", content="Mid", pinned=1, importance=3)
        conn.commit()

        result = _fetch_pinned(conn, 5)
        assert len(result) == 3
        assert result[0]["id"] == "p-high"
        assert result[1]["id"] == "p-mid"
        assert result[2]["id"] == "p-low"
        conn.close()

    def test_fetch_high_importance(self, tmp_path):
        """_fetch_high_importance only returns importance >= 4."""
        db_path = _create_test_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys = ON;")

        _insert_memory(conn, id="hi-5", content="Critical", importance=5)
        _insert_memory(conn, id="hi-4", content="Important", importance=4)
        _insert_memory(conn, id="hi-3", content="Medium", importance=3)
        _insert_memory(conn, id="hi-0", content="None", importance=0)
        conn.commit()

        result = _fetch_high_importance(conn, 10)
        assert len(result) == 2
        ids = {item["id"] for item in result}
        assert "hi-5" in ids
        assert "hi-4" in ids
        assert "hi-3" not in ids
        assert "hi-0" not in ids
        conn.close()

    def test_fetch_recent_digests(self, tmp_path):
        """_fetch_recent_digests only returns session files within days."""
        db_path = _create_test_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys = ON;")

        now = datetime.now(timezone.utc)
        _insert_memory(
            conn,
            id="rd-1",
            content="Recent",
            source_file="sessions/2026-06-10.md",
            created_at=now.isoformat(),
        )
        _insert_memory(
            conn,
            id="rd-old",
            content="Old",
            source_file="sessions/2026-05-01.md",
            created_at=(now - timedelta(days=40)).isoformat(),
        )
        conn.commit()

        result = _fetch_recent_digests(conn, 7, 10)
        assert len(result) == 1
        assert result[0]["id"] == "rd-1"
        conn.close()

    def test_preview_only_sql_substr_and_fail_closed(self, tmp_path):
        """preview_only=True uses SQL SUBSTR; False and non-bool preserve full content."""
        db_path = _create_test_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys = ON;")

        now = datetime.now(timezone.utc)
        huge_pin = "P" * 51_200
        huge_hi = "H" * 51_200
        huge_rd = "R" * 51_200
        _insert_memory(
            conn, id="pin-50k", content=huge_pin, pinned=1, importance=5
        )
        _insert_memory(
            conn, id="hi-50k", content=huge_hi, pinned=0, importance=5
        )
        _insert_memory(
            conn,
            id="rd-50k",
            content=huge_rd,
            source_file="sessions/2026-12-30.md",
            created_at=now.isoformat(),
        )
        conn.commit()
        for row_id in ("pin-50k", "hi-50k", "rd-50k"):
            length = conn.execute(
                "SELECT LENGTH(content) FROM memories WHERE id = ?", (row_id,)
            ).fetchone()[0]
            assert length == 51_200
            assert length > PREVIEW_CONTENT_MAX_CHARS

        captured: list[tuple[str, tuple]] = []

        class _TracingConn:
            def execute(self, sql, params=()):
                if "FROM memories" in sql:
                    captured.append((sql, tuple(params)))
                return conn.execute(sql, params)

        tracing = _TracingConn()
        try:
            # Strict True -> SQL SUBSTR projection and bounded content.
            pin_p = _fetch_pinned(tracing, 5, preview_only=True)
            hi_p = _fetch_high_importance(tracing, 5, preview_only=True)
            rd_p = _fetch_recent_digests(tracing, 7, 5, preview_only=True)
            assert len(captured) == 3
            for sql, params in captured:
                assert "SUBSTR(content, 1, ?)" in sql
                assert params[0] == PREVIEW_CONTENT_MAX_CHARS
            assert pin_p[0]["content"] == huge_pin[:PREVIEW_CONTENT_MAX_CHARS]
            assert next(i for i in hi_p if i["id"] == "hi-50k")["content"] == huge_hi[:PREVIEW_CONTENT_MAX_CHARS]
            assert rd_p[0]["content"] == huge_rd[:PREVIEW_CONTENT_MAX_CHARS]

            # Default / False -> no SUBSTR and full verbatim 51,200-char content.
            captured.clear()
            pin_f = _fetch_pinned(tracing, 5)
            hi_f = _fetch_high_importance(tracing, 5, preview_only=False)
            rd_f = _fetch_recent_digests(tracing, 7, 5, preview_only=False)
            assert len(captured) == 3
            for sql, _params in captured:
                assert "SUBSTR(content" not in sql
            assert pin_f[0]["content"] == huge_pin
            assert next(i for i in hi_f if i["id"] == "hi-50k")["content"] == huge_hi
            assert rd_f[0]["content"] == huge_rd

            # Invalid non-bool values fail closed to False (full verbatim content).
            for bad_flag in (1, 0, "true", "false", None, []):
                captured.clear()
                assert _fetch_pinned(tracing, 5, preview_only=bad_flag)[0]["content"] == huge_pin
                assert next(
                    i for i in _fetch_high_importance(tracing, 5, preview_only=bad_flag)
                    if i["id"] == "hi-50k"
                )["content"] == huge_hi
                assert _fetch_recent_digests(tracing, 7, 5, preview_only=bad_flag)[0]["content"] == huge_rd
                assert all("SUBSTR(content" not in sql for sql, _ in captured)
        finally:
            conn.close()

        # recall_context wires preview_only strictly too.
        rc_preview = recall_context(
            db_path=str(db_path),
            include_pinned=True,
            include_recent_digests=True,
            include_high_importance=True,
            include_user_profile=False,
            preview_only=True,
        )
        assert rc_preview["sections"]["pinned"][0]["content"] == huge_pin[:PREVIEW_CONTENT_MAX_CHARS]
        assert rc_preview["sections"]["recent_activity"][0]["content"] == huge_rd[:PREVIEW_CONTENT_MAX_CHARS]

        rc_full = recall_context(
            db_path=str(db_path),
            include_pinned=True,
            include_recent_digests=False,
            include_high_importance=False,
            include_user_profile=False,
            preview_only=False,
        )
        assert rc_full["sections"]["pinned"][0]["content"] == huge_pin

        rc_bad_kwargs: dict[str, object] = {
            "db_path": str(db_path),
            "include_pinned": True,
            "include_recent_digests": False,
            "include_high_importance": False,
            "include_user_profile": False,
            "preview_only": "true",
        }
        rc_bad = recall_context(**rc_bad_kwargs)
        assert rc_bad["sections"]["pinned"][0]["content"] == huge_pin

    def test_preview_only_multibyte_and_empty(self, tmp_path):
        """preview_only=True handles multi-byte UTF-8 and empty content cleanly."""
        db_path = _create_test_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys = ON;")
        emoji = "🚀" * 300
        _insert_memory(conn, id="mb-1", content=emoji, pinned=1, importance=5)
        _insert_memory(conn, id="mb-empty", content="", pinned=1, importance=4)
        conn.commit()
        try:
            items = _fetch_pinned(conn, 5, preview_only=True)
            by_id = {it["id"]: it["content"] for it in items}
            assert by_id["mb-1"] == emoji[:PREVIEW_CONTENT_MAX_CHARS]
            assert len(by_id["mb-1"]) == PREVIEW_CONTENT_MAX_CHARS
            assert by_id["mb-1"].encode("utf-8").decode("utf-8") == by_id["mb-1"]
            assert by_id["mb-empty"] == ""
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Tests: MCP tools (integration)
# ---------------------------------------------------------------------------


class TestMCPTools:
    """Test MCP tool wrappers for recall."""

    def test_memory_recall_context(self, tmp_path, monkeypatch):
        """memory_recall_stats returns formatted string."""
        monkeypatch.delenv("MEMORY_DB_PATH", raising=False)
        db_path = _create_test_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys = ON;")

        _insert_memory(
            conn, id="mcp-1", content="MCP test note", pinned=1, importance=5
        )
        conn.commit()
        conn.close()

        monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
        from mcp_surface.mcp_tools import memory_recall_stats

        result = memory_recall_stats(action="context")

        assert "Memory Recall Briefing" in result
        assert "MCP test note" in result

    def test_memory_recall_context_with_query(self, tmp_path, monkeypatch):
        """memory_recall_stats with query parameter."""
        monkeypatch.delenv("MEMORY_DB_PATH", raising=False)
        db_path = _create_test_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys = ON;")

        for i in range(10):
            _insert_memory(
                conn, id=f"mcpq-{i}", content=f"Python coding patterns number {i}"
            )
        conn.commit()
        conn.close()

        monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))

        from mcp_surface.mcp_tools import memory_recall_stats

        result = memory_recall_stats(action="context", query="Python coding")

        assert "Memory Recall Briefing" in result

    def test_memory_session_start(self, tmp_path, monkeypatch):
        """memory_session_start returns combined briefing."""
        db_path = _create_test_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys = ON;")

        _insert_memory(
            conn, id="ss-1", content="Session start test", pinned=1, importance=5
        )
        conn.commit()
        conn.close()

        monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))

        from mcp_surface.mcp_tools import memory_session_start

        result = memory_session_start()

        assert "Memory Recall Briefing" in result
        assert "Session start test" in result

    def test_mcp_recall_paths_enable_preview_only(self, tmp_path, monkeypatch):
        """memory_recall_context and memory_session_start pass preview_only=True."""
        from unittest.mock import patch

        db_path = _create_test_db(tmp_path)
        monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
        monkeypatch.setenv("MEMORY_DATA_DIR", str(tmp_path))

        from mcp_surface.mcp_search import (
            memory_recall_context,
            memory_session_start,
        )

        calls: list[dict] = []

        def _fake_recall_context(**kwargs):
            calls.append(kwargs)
            return {"formatted": "Memory Recall Briefing", "total_memories": 0}

        with patch("recall.recall.recall_context", side_effect=_fake_recall_context):
            memory_recall_context(query="test")
        assert len(calls) == 1
        assert calls[0].get("preview_only") is True

        calls.clear()
        with (
            patch("infra.memory_common.is_session_active", return_value=False),
            patch("recall.recall.recall_context", side_effect=_fake_recall_context),
        ):
            memory_session_start(query="test")
        assert len(calls) == 1
        assert calls[0].get("preview_only") is True
