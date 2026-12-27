"""Tests for 10WH Wave-5 Lane D (W5-D):
- Precompiled regexes in search/phases/math_aggregator.py
- Precompiled regexes in consolidation.py
- Batched edge redirects & single-transaction atomicity in knowledge_graph/kg_dedup.py
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest

import knowledge_graph.kg_dedup as kg_dedup_mod
from consolidation import compact_episodic_traces
from knowledge_graph.kg_dedup import (
    dedup_entities,
    dedup_entities_semantic,
    merge_entities,
)
from search.phases.math_aggregator import (
    _get_unit_conj_patterns,
    _get_unit_diff_re,
    extract_and_aggregate_quantities,
    extract_query_unit,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_kg_db(
    path: Path | None = None,
    *,
    unique_edges: bool = True,
    foreign_keys: bool = True,
) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path) if path is not None else ":memory:")
    conn.execute(f"PRAGMA foreign_keys = {'ON' if foreign_keys else 'OFF'}")
    conn.execute(
        """
        CREATE TABLE kg_entities (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT,
            entity_type TEXT,
            observations TEXT DEFAULT '[]',
            mentions INTEGER DEFAULT 1,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
        )
        """
    )
    unique_clause = ", UNIQUE(source_id, target_id, relation)" if unique_edges else ""
    conn.execute(
        f"""
        CREATE TABLE kg_edges (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_id INTEGER REFERENCES kg_entities(id) ON DELETE SET NULL,
            target_id INTEGER REFERENCES kg_entities(id) ON DELETE SET NULL,
            relation TEXT NOT NULL DEFAULT 'related_to',
            weight REAL DEFAULT 1.0,
            created_at TEXT,
            valid_at TEXT,
            invalid_at TEXT,
            tenant_id TEXT DEFAULT 'default'
            {unique_clause}
        )
        """
    )
    conn.execute("CREATE INDEX idx_kg_edges_target ON kg_edges(target_id)")
    conn.commit()
    return conn


def _insert_entity(
    conn: sqlite3.Connection,
    name: str | None,
    etype: str | None,
    mentions: int | None = 1,
) -> int:
    cur = conn.execute(
        "INSERT INTO kg_entities (name, entity_type, mentions) VALUES (?, ?, ?)",
        (name, etype, mentions),
    )
    assert cur.lastrowid is not None
    return int(cur.lastrowid)


def _insert_edge(
    conn: sqlite3.Connection,
    src: int | None,
    tgt: int | None,
    relation: str,
    weight: float = 1.0,
) -> int:
    cur = conn.execute(
        "INSERT INTO kg_edges (source_id, target_id, relation, weight) VALUES (?, ?, ?, ?)",
        (src, tgt, relation, weight),
    )
    assert cur.lastrowid is not None
    return int(cur.lastrowid)


def _make_episodic_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute(
        """
        CREATE TABLE memories (
            id TEXT PRIMARY KEY,
            source_file TEXT,
            content TEXT,
            created_at TEXT,
            category TEXT,
            tags TEXT,
            deleted_at TEXT
        )
        """
    )
    conn.commit()
    return conn


class _CountingConn:
    """Thin sqlite3.Connection wrapper counting execute/executemany calls."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self.execute_calls = 0
        self.executemany_calls = 0
        self.commits = 0
        self.rollbacks = 0
        self.begins = 0
        self.fail_on_executemany_substring: str | None = None

    def execute(self, sql: str, *args, **kwargs):
        self.execute_calls += 1
        if sql.strip().upper().startswith("BEGIN"):
            self.begins += 1
        return self._conn.execute(sql, *args, **kwargs)

    def executemany(self, sql: str, params, *args, **kwargs):
        self.executemany_calls += 1
        if (
            self.fail_on_executemany_substring
            and self.fail_on_executemany_substring in sql
        ):
            raise sqlite3.IntegrityError("injected batch failure")
        return self._conn.executemany(sql, params, *args, **kwargs)

    def commit(self) -> None:
        self.commits += 1
        self._conn.commit()

    def rollback(self) -> None:
        self.rollbacks += 1
        self._conn.rollback()

    @property
    def in_transaction(self) -> bool:
        return self._conn.in_transaction


# ---------------------------------------------------------------------------
# 1. math_aggregator precompiled regex parity & cache checks
# ---------------------------------------------------------------------------


class TestMathAggregatorPrecompiledParity:
    @pytest.mark.parametrize(
        "query",
        [
            "What was the issue with the database?",
            "Why did the deployment fail?",
            "Did I go to the conference or not?",
            "What activity did I try last week?",
            "What did I buy at the mall?",
            "How many problems were reported?",
        ],
    )
    def test_non_numeric_intents_return_none(self, query: str) -> None:
        candidates = [("m1", "I bought 3 items for $50."), ("m2", "Spent $20 more.")]
        assert extract_and_aggregate_quantities(query, candidates) is None

    def test_currency_queries_skip_unit_regex_caches(self) -> None:
        _get_unit_diff_re.cache_clear()
        _get_unit_conj_patterns.cache_clear()

        price_cands = [
            ("m1", "My winter jacket cost $180."),
            ("m2", "My hiking boots cost $115."),
        ]
        assert (
            extract_and_aggregate_quantities(
                "What is the price difference between my jacket and boots?",
                price_cands,
            )
            == "$65"
        )
        assert (
            extract_and_aggregate_quantities(
                "What is the total cost of 'jacket' and 'boots'?",
                price_cands,
            )
            == "$295"
        )
        dur_cands = [
            ("m1", "I finished reading Dune in 2 weeks."),
            ("m2", "I finished reading Foundation in 3 weeks."),
        ]
        extract_and_aggregate_quantities(
            "How long did 'Dune' and 'Foundation' take?",
            dur_cands,
        )
        assert _get_unit_diff_re.cache_info().currsize == 0
        assert _get_unit_conj_patterns.cache_info().currsize == 0

    def test_extract_query_unit_variants(self) -> None:
        assert extract_query_unit("How many miles did I run?") == ("miles", False)
        assert extract_query_unit("Total miles run this week?") == ("mile", False)
        assert extract_query_unit("How many different books did I read?") == ("books", False)
        assert extract_query_unit("How much money did I spend?") == ("$", True)
        assert extract_query_unit("Total cost of repairs?") == ("$", True)
        assert extract_query_unit("How many weeks did I train?") == ("week", False)
        assert extract_query_unit("Total weeks remaining?") == ("week", False)
        assert extract_query_unit("How many people attended?") == ("people", False)
        assert extract_query_unit("Who wrote this?") == ("", False)

    def test_unit_price_division(self) -> None:
        candidates = [("m1", "I bought 5 coffee mugs for $45 at the shop.")]
        assert (
            extract_and_aggregate_quantities(
                "How much did I spend on each coffee mug?", candidates
            )
            == "$9"
        )

    def test_pages_remaining_subtraction(self) -> None:
        candidates = [
            ("m1", "Dune is a long novel with 412 pages."),
            ("m2", "I am currently on page 150 of Dune."),
        ]
        assert (
            extract_and_aggregate_quantities(
                "How many pages left to read in 'Dune'?", candidates
            )
            == "262"
        )

    def test_average_gpa_and_age(self) -> None:
        gpa_cands = [
            ("m1", "My GPA was 3.80 last term."),
            ("m2", "My GPA is 3.60 this term."),
            ("m3", "Minimum target GPA of 3.00 or higher required."),
        ]
        assert extract_and_aggregate_quantities("What is my average GPA?", gpa_cands) == "3.70"

        age_cands = [
            ("m1", "Alex is 20 years old."),
            ("m2", "Sam turned 30."),
        ]
        assert extract_and_aggregate_quantities("What is the average age?", age_cands) == "25"

    def test_difference_price_and_age_math(self) -> None:
        price_cands = [
            ("m1", "My winter jacket cost $180."),
            ("m2", "My hiking boots cost $115."),
        ]
        assert (
            extract_and_aggregate_quantities(
                "What is the price difference between my jacket and boots?",
                price_cands,
            )
            == "$65"
        )

        age_cands = [
            ("m1", "I'm a 32-year-old engineer."),
            ("m2", "I've been living in Seattle for the past 5 years."),
        ]
        assert (
            extract_and_aggregate_quantities(
                "How old was I when I moved to Seattle?", age_cands
            )
            == "27"
        )

        older_cands = [
            ("m1", "I am 30 years old."),
            ("m2", "My grandma celebrated her 80th birthday."),
        ]
        assert (
            extract_and_aggregate_quantities(
                "How many years older is grandma than me?", older_cands
            )
            == "50"
        )

        future_cands = [
            ("m1", "I'm 29 years old."),
            ("m2", "My graduation is in 3 years."),
        ]
        assert (
            extract_and_aggregate_quantities(
                "How old will I be when I graduate?", future_cands
            )
            == "32"
        )

    def test_category_dollars_spend_earn_raise_workshop_and_disallowed(self) -> None:
        spend_cands = [
            ("m1", "I spent $120 on a camping tent."),
            ("m2", "Paid $45 for a camping stove."),
            ("m3", "Stock market retail MSRP range from $100 to $500."),
        ]
        assert (
            extract_and_aggregate_quantities(
                "How much money did I spend on camping gear?", spend_cands
            )
            == "$165"
        )

        earn_cands = [
            ("m1", "I sold 4 prints for $25 each at the art fair."),
        ]
        assert (
            extract_and_aggregate_quantities(
                "How much did I earn selling art prints?", earn_cands
            )
            == "$100"
        )

        raise_cands = [
            ("m1", "Our team raised $200 for charity."),
            ("m2", "The bake sale fundraiser raised $150."),
        ]
        assert (
            extract_and_aggregate_quantities(
                "How much money did I raise for charity?", raise_cands
            )
            == "$350"
        )

        ws_cands = [
            ("m1", "I paid $75 for the pottery workshop."),
            ("m2", "Spent $50 to attend the painting workshop."),
        ]
        assert (
            extract_and_aggregate_quantities(
                "How much did I spend on workshops?", ws_cands
            )
            == "$125"
        )

    def test_conjunction_rare_gaming_festival_and_subcategory(self) -> None:
        conj_cands = [
            ("m1", "I finished reading 'Dune' which has 412 pages."),
            ("m2", "'Foundation' had 255 pages."),
        ]
        assert (
            extract_and_aggregate_quantities(
                "What is the total number of pages for 'Dune' and 'Foundation'?",
                conj_cands,
            )
            == "667 pages"
        )

        rare_cands = [
            ("m1", "I have 4 rare records."),
            ("m2", "I have a collection of 6 rare coins."),
        ]
        assert (
            extract_and_aggregate_quantities(
                "How many rare items do I have?", rare_cands
            )
            == "10"
        )

        gaming_cands = [
            ("m1", "I spent 12 hours playing Elden Ring."),
            ("m2", "Logged 8 hours on Hollow Knight."),
        ]
        assert (
            extract_and_aggregate_quantities(
                "How many hours did I spend playing games?", gaming_cands
            )
            == "20 hours"
        )

        sub_cands = [
            ("m1", "I wrote 3 poems last month."),
            ("m2", "I finished 2 essays yesterday."),
        ]
        assert (
            extract_and_aggregate_quantities(
                "How many pieces total including poems and essays?", sub_cands
            )
            == "5"
        )

        fest_cands = [
            ("m1", "Attended Sundance Film Festival last year."),
            ("m2", "Also visited Toronto International Film Festival."),
        ]
        assert (
            extract_and_aggregate_quantities(
                "How many festivals did I attend in total?", fest_cands
            )
            == "2"
        )

    def test_zero_re_compile_on_warm_calls(self, monkeypatch: pytest.MonkeyPatch) -> None:
        cases = [
            (
                "How many documents in total?",
                [
                    ("m1", "Elasticsearch has 500,000 documents"),
                    ("m2", "Solr has 300,000 documents"),
                ],
            ),
            (
                "How much money did I spend on camping gear in total?",
                [
                    ("m1", "I spent $120 on a camping tent."),
                    ("m2", "Paid $45 for a camping stove."),
                ],
            ),
            (
                "What is the price difference between my jacket and boots?",
                [
                    ("m1", "My jacket cost $180."),
                    ("m2", "My boots cost $115."),
                ],
            ),
            (
                "What is the total number of pages for 'Dune' and 'Foundation'?",
                [
                    ("m1", "Dune has 412 pages."),
                    ("m2", "Foundation had 255 pages."),
                ],
            ),
            (
                "How many miles did I run in total?",
                [
                    ("m1", "Ran 5 miles on Monday."),
                    ("m2", "Ran 7 miles on Wednesday."),
                ],
            ),
            (
                "What was the issue with the printer?",
                [("m1", "The printer had 3 paper jams.")],
            ),
        ]
        # Warm dynamic caches once
        for q, c in cases:
            extract_and_aggregate_quantities(q, c)

        compile_calls = 0
        orig_compile = re._compile  # type: ignore[attr-defined]

        def counting_compile(pattern, flags):
            nonlocal compile_calls
            compile_calls += 1
            return orig_compile(pattern, flags)

        monkeypatch.setattr(re, "_compile", counting_compile)
        for _ in range(50):
            for q, c in cases:
                extract_and_aggregate_quantities(q, c)
        assert compile_calls == 0


# ---------------------------------------------------------------------------
# 2. consolidation.compact_episodic_traces precompiled regex parity
# ---------------------------------------------------------------------------


class TestConsolidationPrecompiledParity:
    def test_header_goal_status_outcome_obs_and_skip_consolidated(self) -> None:
        conn = _make_episodic_db()
        try:
            long_obs = "Observed detailed telemetry metric " + ("x" * 160)
            rows = [
                # Trajectory 1: explicit [Trajectory ...] + [STATUS: ...] + [OUTCOME: ...]
                (
                    "a1",
                    "sessions/traj_alpha.md",
                    "[Trajectory alpha] goal: Build cache layer. [STATUS: RUNNING]",
                    "2026-01-01T00:00:00Z",
                    "sessions",
                    "[]",
                ),
                (
                    "a2",
                    "steps/alpha_1.md",
                    "[alpha] Step 1 Observation: Initialized LRU dict. Second sentence ignored.",
                    "2026-01-01T00:01:00Z",
                    "steps",
                    "[]",
                ),
                (
                    "a3",
                    "steps/alpha_2.md",
                    f"[alpha] Step 2 Observation: {long_obs}",
                    "2026-01-01T00:02:00Z",
                    "steps",
                    "[]",
                ),
                (
                    "a4",
                    "steps/alpha_3.md",
                    "[alpha] Step 3 Observation: Verified hit rate [OUTCOME: COMPLETED]",
                    "2026-01-01T00:03:00Z",
                    "steps",
                    "[]",
                ),
                # Already-consolidated session (should be skipped)
                (
                    "c1",
                    "sessions/consolidated_traj_done.md",
                    "[Consolidated Session traj_done]",
                    "2026-01-01T00:00:00Z",
                    "sessions",
                    '["consolidated","session:traj_done"]',
                ),
                (
                    "d1",
                    "steps/traj_done_1.md",
                    "[Session done] Step 1 Observation: one.",
                    "2026-01-01T00:01:00Z",
                    "steps",
                    "[]",
                ),
                (
                    "d2",
                    "steps/traj_done_2.md",
                    "[Session done] Step 2 Observation: two.",
                    "2026-01-01T00:02:00Z",
                    "steps",
                    "[]",
                ),
                (
                    "d3",
                    "steps/traj_done_3.md",
                    "[Session done] Step 3 Observation: three.",
                    "2026-01-01T00:03:00Z",
                    "steps",
                    "[]",
                ),
                (
                    "d4",
                    "steps/traj_done_4.md",
                    "[Session done] Step 4 Observation: four.",
                    "2026-01-01T00:04:00Z",
                    "steps",
                    "[]",
                ),
                # Filename fallback with session_ prefix (4 steps)
                (
                    "f1",
                    "steps/session_beta_1.md",
                    "Step 1 Observation: booted service",
                    "2026-01-01T00:01:00Z",
                    "steps",
                    "[]",
                ),
                (
                    "f2",
                    "steps/session_beta_2.md",
                    "Step 2 Observation: ran smoke checks",
                    "2026-01-01T00:02:00Z",
                    "steps",
                    "[]",
                ),
                (
                    "f3",
                    "steps/session_beta_3.md",
                    "Step 3 Observation: drained queue",
                    "2026-01-01T00:03:00Z",
                    "steps",
                    "[]",
                ),
                (
                    "f4",
                    "steps/session_beta_4.md",
                    "Step 4 Observation: clean shutdown [STATUS: SUCCESS]",
                    "2026-01-01T00:04:00Z",
                    "steps",
                    "[]",
                ),
            ]
            conn.executemany(
                "INSERT INTO memories (id, source_file, content, created_at, category, tags) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                rows,
            )
            conn.commit()

            results = compact_episodic_traces(conn, min_steps=4, save_to_db=False)
            assert len(results) == 2
            by_key = {r["session_key"]: r for r in results}
            assert "traj_alpha" in by_key
            assert "session_beta" in by_key
            assert "traj_done" not in by_key

            alpha = by_key["traj_alpha"]
            assert alpha["goal"] == "Build cache layer."
            assert alpha["status"] == "COMPLETED"
            assert alpha["step_count"] == 4
            assert "Initialized LRU dict." in alpha["content"]
            assert "Second sentence ignored." not in alpha["content"]
            assert "..." in alpha["content"]

            beta = by_key["session_beta"]
            assert beta["goal"] is None
            assert beta["status"] == "SUCCESS"
            assert beta["step_count"] == 4
        finally:
            conn.close()

    def test_zero_re_compile_calls_on_5k_rows(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        conn = _make_episodic_db()
        try:
            rows = []
            for i in range(5000):
                sess = i // 10
                step = i % 10
                if step == 0:
                    content = f"[Trajectory t{sess:04d}] Goal: Stage {sess}. [STATUS: RUNNING]"
                    src = f"sessions/traj_{sess:04d}.md"
                    cat = "sessions"
                else:
                    content = f"[t{sess:04d}] Step {step} Observation: Processed item {step}."
                    src = f"steps/traj_{sess:04d}_s{step}.md"
                    cat = "steps"
                rows.append((f"m{i}", src, content, f"2026-01-01T00:00:{i % 60:02d}Z", cat, "[]"))
            conn.executemany(
                "INSERT INTO memories (id, source_file, content, created_at, category, tags) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                rows,
            )
            conn.commit()

            compile_calls = 0
            orig_compile = re._compile  # type: ignore[attr-defined]

            def counting_compile(pattern, flags):
                nonlocal compile_calls
                compile_calls += 1
                return orig_compile(pattern, flags)

            re.purge()
            monkeypatch.setattr(re, "_compile", counting_compile)
            out = compact_episodic_traces(conn, min_steps=4, save_to_db=False)
            assert len(out) == 500
            assert compile_calls == 0
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# 3. kg_dedup batched merge & transaction atomicity
# ---------------------------------------------------------------------------


class TestKgDedupBatched:
    def test_bidirectional_edges_merge_into_single_self_loop(self) -> None:
        conn = _make_kg_db(unique_edges=True)
        try:
            keep = _insert_entity(conn, "Node", "thing", mentions=4)
            merge = _insert_entity(conn, "Node", "thing", mentions=2)
            _insert_edge(conn, merge, keep, "links", weight=1.0)
            _insert_edge(conn, keep, merge, "links", weight=2.0)
            conn.commit()

            stats = merge_entities(conn, keep, merge)
            assert stats["edges_redirected"] == 2
            edges = conn.execute(
                "SELECT source_id, target_id, relation, weight FROM kg_edges"
            ).fetchall()
            assert len(edges) == 1
            assert edges[0][:3] == (keep, keep, "links")
            assert abs(edges[0][3] - 1.1) < 1e-9
            assert conn.execute("SELECT mentions FROM kg_entities WHERE id = ?", (keep,)).fetchone()[0] == 6
            assert conn.execute("SELECT COUNT(*) FROM kg_entities").fetchone()[0] == 1
        finally:
            conn.close()

    def test_self_loop_on_merge_dropped_and_not_counted(self) -> None:
        conn = _make_kg_db(unique_edges=True)
        try:
            keep = _insert_entity(conn, "A", "t", mentions=1)
            merge = _insert_entity(conn, "A", "t", mentions=1)
            other = _insert_entity(conn, "B", "t", mentions=1)
            _insert_edge(conn, merge, merge, "self_rel", weight=5.0)
            _insert_edge(conn, merge, other, "out_rel", weight=1.0)
            conn.commit()

            stats = merge_entities(conn, keep, merge)
            assert stats["edges_redirected"] == 1
            edges = conn.execute(
                "SELECT source_id, target_id, relation FROM kg_edges"
            ).fetchall()
            assert edges == [(keep, other, "out_rel")]
        finally:
            conn.close()

    def test_same_id_merge_is_noop(self) -> None:
        conn = _make_kg_db()
        try:
            eid = _insert_entity(conn, "Solo", "t", mentions=3)
            conn.commit()
            assert merge_entities(conn, eid, eid) == {"edges_redirected": 0}
            assert conn.execute("SELECT mentions FROM kg_entities WHERE id = ?", (eid,)).fetchone()[0] == 3
        finally:
            conn.close()

    def test_cross_group_colliding_edges_and_multiple_weight_bumps(self) -> None:
        conn = _make_kg_db(unique_edges=True)
        try:
            a1 = _insert_entity(conn, "Alpha", "org", mentions=5)
            a2 = _insert_entity(conn, "Alpha", "org", mentions=2)
            a3 = _insert_entity(conn, "Alpha", "org", mentions=1)
            b1 = _insert_entity(conn, "Beta", "org", mentions=4)
            b2 = _insert_entity(conn, "Beta", "org", mentions=1)
            # Edges spanning both duplicate groups with collisions
            _insert_edge(conn, a1, b1, "partner", weight=1.0)
            _insert_edge(conn, a2, b2, "partner", weight=1.0)
            _insert_edge(conn, a3, b1, "partner", weight=1.0)
            _insert_edge(conn, b2, a2, "supplies", weight=1.0)
            conn.commit()

            stats = dedup_entities(conn)
            assert stats == {
                "groups_found": 2,
                "entities_merged": 3,
                "edges_redirected": 5,  # (a2,b2) and (b2,a2) redirect across both groups
                "dry_run": False,
            }
            entities = conn.execute(
                "SELECT id, name, mentions FROM kg_entities ORDER BY name"
            ).fetchall()
            assert entities == [(a1, "Alpha", 8), (b1, "Beta", 5)]

            edges = conn.execute(
                "SELECT source_id, target_id, relation, weight FROM kg_edges ORDER BY relation"
            ).fetchall()
            assert len(edges) == 2
            assert edges[0][:3] == (a1, b1, "partner")
            assert abs(edges[0][3] - 1.2) < 1e-9  # two colliding merges (+0.1 each)
            assert edges[1][:3] == (b1, a1, "supplies")
            assert abs(edges[1][3] - 1.0) < 1e-9

            # Idempotency: second run finds nothing and changes nothing
            stats2 = dedup_entities(conn)
            assert stats2 == {
                "groups_found": 0,
                "entities_merged": 0,
                "edges_redirected": 0,
                "dry_run": False,
            }
        finally:
            conn.close()

    def test_null_name_and_mentions_handled_cleanly(self) -> None:
        conn = _make_kg_db()
        try:
            k = _insert_entity(conn, None, "misc", mentions=None)
            m = _insert_entity(conn, None, "misc", mentions=3)
            conn.commit()
            stats = dedup_entities(conn)
            assert stats["groups_found"] == 1
            assert stats["entities_merged"] == 1
            row = conn.execute("SELECT id, mentions FROM kg_entities").fetchone()
            assert row == (m, 3)  # mentions=3 beats NULL (0)
            assert m != k
        finally:
            conn.close()

    def test_standalone_rollback_on_error_is_atomic(self) -> None:
        conn = _make_kg_db(unique_edges=True)
        try:
            a1 = _insert_entity(conn, "Alpha", "org", mentions=5)
            a2 = _insert_entity(conn, "Alpha", "org", mentions=2)
            c = _insert_entity(conn, "Gamma", "org", mentions=1)
            _insert_edge(conn, a2, c, "knows", weight=1.0)
            conn.commit()

            wrapped = _CountingConn(conn)
            wrapped.fail_on_executemany_substring = "DELETE FROM kg_entities"
            with pytest.raises(sqlite3.IntegrityError, match="injected batch failure"):
                dedup_entities(wrapped)

            assert wrapped.begins == 1
            assert wrapped.rollbacks == 1
            assert wrapped.commits == 0
            # Verify zero partial state persisted
            assert conn.execute("SELECT COUNT(*) FROM kg_entities").fetchone()[0] == 3
            assert conn.execute("SELECT mentions FROM kg_entities WHERE id = ?", (a1,)).fetchone()[0] == 5
            assert conn.execute("SELECT source_id, target_id FROM kg_edges").fetchone() == (a2, c)
        finally:
            conn.close()

    def test_respects_existing_outer_transaction(self) -> None:
        conn = _make_kg_db(unique_edges=True)
        try:
            a1 = _insert_entity(conn, "Alpha", "org", mentions=5)
            a2 = _insert_entity(conn, "Alpha", "org", mentions=2)
            c = _insert_entity(conn, "Gamma", "org", mentions=1)
            _insert_edge(conn, a2, c, "knows", weight=1.0)
            conn.commit()

            conn.execute("BEGIN IMMEDIATE")
            wrapped = _CountingConn(conn)
            stats = dedup_entities(wrapped)
            assert stats["entities_merged"] == 1
            assert wrapped.begins == 0
            assert wrapped.commits == 0
            assert wrapped.rollbacks == 0
            assert conn.in_transaction is True

            # Outer caller rolls back -> dedup changes vanish cleanly
            conn.rollback()
            assert conn.execute("SELECT COUNT(*) FROM kg_entities").fetchone()[0] == 3
            assert conn.execute("SELECT mentions FROM kg_entities WHERE id = ?", (a1,)).fetchone()[0] == 5
        finally:
            conn.close()

    def test_batched_query_count_150_groups(self, tmp_path: Path) -> None:
        conn = _make_kg_db(tmp_path / "kg150.db", unique_edges=True)
        try:
            anchors = [
                _insert_entity(conn, f"Anchor_{i}", "concept", 1) for i in range(30)
            ]
            for g in range(150):
                keep = _insert_entity(conn, f"Ent_{g}", "person", 5)
                merge = _insert_entity(conn, f"Ent_{g}", "person", 2)
                a0, a1, a2 = anchors[g % 30], anchors[(g + 1) % 30], anchors[(g + 2) % 30]
                _insert_edge(conn, keep, a0, "knows", 1.0)
                _insert_edge(conn, merge, a0, "knows", 1.0)
                _insert_edge(conn, merge, a1, "works_with", 1.0)
                _insert_edge(conn, a2, keep, "mentions", 1.0)
                _insert_edge(conn, a2, merge, "mentions", 1.0)
            conn.commit()

            wrapped = _CountingConn(conn)
            stats = dedup_entities(wrapped)
            assert stats == {
                "groups_found": 150,
                "entities_merged": 150,
                "edges_redirected": 450,
                "dry_run": False,
            }
            assert wrapped.begins == 1
            assert wrapped.commits == 1
            assert wrapped.execute_calls <= 10
            assert wrapped.executemany_calls >= 1
        finally:
            conn.close()

    def test_nullable_half_null_edges_deleted_without_redirect(self) -> None:
        conn = _make_kg_db(unique_edges=True)
        try:
            keep = _insert_entity(conn, "Node", "thing", mentions=5)
            merge = _insert_entity(conn, "Node", "thing", mentions=2)
            other = _insert_entity(conn, "Other", "thing", mentions=1)
            # Surviving half-NULL edges on keep_id must not collide or bump weight
            _insert_edge(conn, keep, None, "dangling_out", weight=1.0)
            _insert_edge(conn, None, keep, "dangling_in", weight=1.0)
            # Half-NULL edges on merge_id must be deleted without incrementing count
            _insert_edge(conn, merge, None, "dangling_out", weight=3.0)
            _insert_edge(conn, None, merge, "dangling_in", weight=4.0)
            # Non-NULL edge should still redirect cleanly and count as 1
            _insert_edge(conn, merge, other, "links", weight=1.5)
            conn.commit()

            stats = dedup_entities(conn)
            assert stats == {
                "groups_found": 1,
                "entities_merged": 1,
                "edges_redirected": 1,
                "dry_run": False,
            }
            edges = conn.execute(
                "SELECT source_id, target_id, relation, weight "
                "FROM kg_edges ORDER BY relation, source_id, target_id"
            ).fetchall()
            assert edges == [
                (None, keep, "dangling_in", 1.0),
                (keep, None, "dangling_out", 1.0),
                (keep, other, "links", 1.5),
            ]
        finally:
            conn.close()

    def test_nullable_half_null_only_merge_entities_returns_zero(self) -> None:
        conn = _make_kg_db(unique_edges=True)
        try:
            keep = _insert_entity(conn, "Node", "thing", mentions=4)
            merge = _insert_entity(conn, "Node", "thing", mentions=1)
            _insert_edge(conn, merge, None, "r", weight=1.0)
            _insert_edge(conn, None, merge, "r", weight=1.0)
            conn.commit()

            stats = merge_entities(conn, keep, merge)
            assert stats == {"edges_redirected": 0}
            assert conn.execute("SELECT COUNT(*) FROM kg_edges").fetchone()[0] == 0
        finally:
            conn.close()

    def test_load_incident_edges_multi_chunk_boundary(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(kg_dedup_mod, "_IN_CHUNK_SIZE", 4)
        conn = _make_kg_db(unique_edges=True)
        try:
            keeps: list[int] = []
            merges: list[int] = []
            for g in range(10):
                keeps.append(_insert_entity(conn, f"ChunkEnt_{g}", "org", mentions=5))
                merges.append(_insert_entity(conn, f"ChunkEnt_{g}", "org", mentions=2))
            # Cross-chunk edges: merge[0] -> merge[9] and keep[0] -> keep[9] (collides),
            # plus ring edges linking adjacent chunks.
            _insert_edge(conn, keeps[0], keeps[9], "cross", weight=1.0)
            _insert_edge(conn, merges[0], merges[9], "cross", weight=1.0)
            for g in range(10):
                nxt = (g + 1) % 10
                _insert_edge(conn, merges[g], keeps[nxt], "next", weight=1.0)
            conn.commit()

            stats = dedup_entities(conn)
            # (merges[0], merges[9]) redirects twice across groups 0 and 9; 10 ring edges redirect once
            assert stats == {
                "groups_found": 10,
                "entities_merged": 10,
                "edges_redirected": 12,
                "dry_run": False,
            }
            assert conn.execute("SELECT COUNT(*) FROM kg_entities").fetchone()[0] == 10
            cross = conn.execute(
                "SELECT source_id, target_id, weight FROM kg_edges WHERE relation = 'cross'"
            ).fetchall()
            assert len(cross) == 1
            assert cross[0][:2] == (keeps[0], keeps[9])
            assert abs(cross[0][2] - 1.1) < 1e-9
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM kg_edges WHERE relation = 'next'"
                ).fetchone()[0]
                == 10
            )
        finally:
            conn.close()

    def test_semantic_dedup_commit_rollback_and_outer_tx(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _setup_db():
            conn = _make_kg_db(unique_edges=True)
            k = _insert_entity(conn, "OpenAI", "org", mentions=5)
            m = _insert_entity(conn, "Open AI", "org", mentions=2)
            o = _insert_entity(conn, "Anchor", "org", mentions=1)
            _insert_edge(conn, m, o, "builds", weight=1.0)
            conn.commit()
            return conn, k, m, o

        # 1. Standalone commit
        conn, k, m, o = _setup_db()
        try:
            monkeypatch.setattr(
                kg_dedup_mod,
                "compute_semantic_merge_candidates",
                lambda *_a, **_kw: [{"keep_id": k, "merge_id": m}],
            )
            wrapped = _CountingConn(conn)
            stats = dedup_entities_semantic(wrapped)
            assert stats == {
                "semantic_groups_found": 1,
                "semantic_entities_merged": 1,
                "semantic_edges_redirected": 1,
                "dry_run": False,
            }
            assert wrapped.begins == 1
            assert wrapped.commits == 1
            assert wrapped.rollbacks == 0
            assert conn.execute("SELECT COUNT(*) FROM kg_entities").fetchone()[0] == 2
        finally:
            conn.close()

        # 2. Standalone rollback on error leaves zero partial state
        conn, k, m, o = _setup_db()
        try:
            monkeypatch.setattr(
                kg_dedup_mod,
                "compute_semantic_merge_candidates",
                lambda *_a, **_kw: [{"keep_id": k, "merge_id": m}],
            )
            wrapped = _CountingConn(conn)
            wrapped.fail_on_executemany_substring = "UPDATE kg_edges"
            with pytest.raises(sqlite3.IntegrityError, match="injected batch failure"):
                dedup_entities_semantic(wrapped)
            assert wrapped.begins == 1
            assert wrapped.rollbacks == 1
            assert wrapped.commits == 0
            assert conn.execute("SELECT COUNT(*) FROM kg_entities").fetchone()[0] == 3
            assert conn.execute("SELECT mentions FROM kg_entities WHERE id = ?", (k,)).fetchone()[0] == 5
            assert conn.execute("SELECT source_id, target_id FROM kg_edges").fetchone() == (m, o)
        finally:
            conn.close()

        # 3. Respects caller-owned outer transaction
        conn, k, m, o = _setup_db()
        try:
            monkeypatch.setattr(
                kg_dedup_mod,
                "compute_semantic_merge_candidates",
                lambda *_a, **_kw: [{"keep_id": k, "merge_id": m}],
            )
            conn.execute("BEGIN IMMEDIATE")
            wrapped = _CountingConn(conn)
            stats = dedup_entities_semantic(wrapped)
            assert stats["semantic_entities_merged"] == 1
            assert wrapped.begins == 0
            assert wrapped.commits == 0
            assert wrapped.rollbacks == 0
            assert conn.in_transaction is True
            conn.rollback()
            assert conn.execute("SELECT COUNT(*) FROM kg_entities").fetchone()[0] == 3
            assert conn.execute("SELECT mentions FROM kg_entities WHERE id = ?", (k,)).fetchone()[0] == 5
        finally:
            conn.close()
