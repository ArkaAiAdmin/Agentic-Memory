"""W7-E tests: _graph_rag_expand batched community lookup parity & query count."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

import knowledge_graph
import search_pipeline
from search.query_parser import _graph_rag_expand


def _make_kg_db(rows: list[tuple[int, str, str, int | None, str]]) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute(
        """
        CREATE TABLE kg_entities (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            entity_type TEXT NOT NULL,
            community_id INTEGER,
            tenant_id TEXT NOT NULL DEFAULT 'default'
        )
        """
    )
    conn.executemany(
        "INSERT INTO kg_entities (id, name, entity_type, community_id, tenant_id) "
        "VALUES (?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    return conn


def _legacy_graph_rag_expand(
    conn: sqlite3.Connection,
    query_entities: list[tuple[str, str]],
    result_entities: list[dict],
    max_expansions: int = 5,
) -> list[str]:
    """Reference implementation matching the pre-W7-E SQL logic verbatim."""
    query_entity_ids: set[int] = set()
    for name, _ in query_entities[:3]:
        rows = conn.execute(
            "SELECT id, community_id FROM kg_entities "
            "WHERE lower(name) = ? AND community_id IS NOT NULL "
            "AND community_id != 0 LIMIT 1",
            (name.lower(),),
        ).fetchall()
        if rows:
            query_entity_ids.add(int(rows[0][0]))

    same_community_terms: list[str] = []
    other_terms: list[str] = []
    for entity in result_entities:
        display = entity.get("name", "")
        if not display or display.lower() in {n.lower() for n, _ in query_entities}:
            continue
        eid = entity.get("id")
        comm = entity.get("community_id")
        if query_entity_ids and eid is not None and comm:
            eid_int = int(eid)
            in_same_community = any(
                conn.execute(
                    "SELECT 1 FROM kg_entities WHERE id = ? "
                    "AND community_id = (SELECT community_id FROM kg_entities WHERE id = ? LIMIT 1)",
                    (eid_int, qid),
                ).fetchone()
                for qid in query_entity_ids
            )
            if in_same_community:
                same_community_terms.append(display)
                continue
        other_terms.append(display)

    combined = same_community_terms + other_terms
    seen: set[str] = set()
    expanded: list[str] = []
    for name in combined:
        key = name.lower()
        if key not in seen:
            seen.add(key)
            expanded.append(name)
        if len(expanded) >= max_expansions:
            break
    return expanded


def _run_expand(
    conn: sqlite3.Connection,
    query_entities: list[tuple[str, str]],
    result_entities: list[dict],
    max_expansions: int = 5,
) -> tuple[list[str], list[str]]:
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    try:
        with (
            patch.object(search_pipeline, "_GRAPH_RAG_ENABLED", True),
            patch.object(search_pipeline, "_GRAPH_RAG_MAX_EXPANSIONS", max_expansions),
            patch.object(knowledge_graph, "KG_ENABLED", True),
            patch.object(knowledge_graph, "extract_entities", return_value=query_entities),
            patch.object(
                knowledge_graph,
                "graph_search",
                return_value={"entities": result_entities, "edges": []},
            ),
        ):
            out = _graph_rag_expand("dummy query", Path("unused.db"), conn=conn)
    finally:
        conn.set_trace_callback(None)
    return out, statements


def test_matching_and_non_matching_communities_parity() -> None:
    conn = _make_kg_db(
        [
            (1, "Alice", "person", 10, "default"),
            (2, "Bob", "person", 20, "default"),
            (3, "Carol", "person", 10, "default"),
            (4, "Dave", "person", 99, "default"),
            (5, "Eve", "person", 20, "default"),
            (6, "Frank", "person", 0, "default"),
            (7, "Grace", "person", None, "default"),
        ]
    )
    query_entities = [("Alice", "person"), ("Bob", "person")]
    result_entities = [
        {"id": 4, "name": "Dave", "community_id": 99},
        {"id": 6, "name": "Frank", "community_id": 0},
        {"id": 7, "name": "Grace", "community_id": None},
        {"id": 5, "name": "Eve", "community_id": 20},
        {"id": 3, "name": "Carol", "community_id": 10},
    ]
    expected = _legacy_graph_rag_expand(conn, query_entities, result_entities)
    actual, stmts = _run_expand(conn, query_entities, result_entities)
    assert actual == expected == ["Eve", "Carol", "Dave", "Frank", "Grace"]
    assert len(stmts) == 1
    assert "lower(name) IN" in stmts[0]


def test_community_zero_and_none_excluded() -> None:
    conn = _make_kg_db(
        [
            (1, "ZeroQ", "person", 0, "default"),
            (2, "NullQ", "person", None, "default"),
            (3, "ZeroR", "person", 0, "default"),
            (4, "NullR", "person", None, "default"),
            (5, "OtherR", "person", 7, "default"),
        ]
    )
    query_entities = [("ZeroQ", "person"), ("NullQ", "person")]
    result_entities = [
        {"id": 3, "name": "ZeroR", "community_id": 0},
        {"id": 4, "name": "NullR", "community_id": None},
        {"id": 5, "name": "OtherR", "community_id": 7},
    ]
    expected = _legacy_graph_rag_expand(conn, query_entities, result_entities)
    actual, stmts = _run_expand(conn, query_entities, result_entities)
    assert actual == expected == ["ZeroR", "NullR", "OtherR"]
    assert len(stmts) == 1


def test_mixed_case_and_duplicate_names_match_limit_one() -> None:
    conn = _make_kg_db(
        [
            (1, "AlIcE", "person", 5, "default"),
            (2, "alice", "org", 9, "default"),
            (3, "MatchFirst", "person", 5, "default"),
            (4, "MatchSecond", "person", 9, "default"),
            (5, "Unrelated", "person", 42, "default"),
        ]
    )
    query_entities = [("aLiCe", "person"), ("ALICE", "org")]
    result_entities = [
        {"id": 5, "name": "Unrelated", "community_id": 42},
        {"id": 4, "name": "MatchSecond", "community_id": 9},
        {"id": 3, "name": "MatchFirst", "community_id": 5},
        {"id": 1, "name": "Alice", "community_id": 5},
    ]
    expected = _legacy_graph_rag_expand(conn, query_entities, result_entities)
    actual, stmts = _run_expand(conn, query_entities, result_entities)
    assert actual == expected == ["MatchFirst", "Unrelated", "MatchSecond"]
    assert len(stmts) == 1


def test_negative_community_id_and_string_numeric_id() -> None:
    conn = _make_kg_db(
        [
            (1, "NegQ", "concept", -3, "default"),
            (2, "NegMatch", "concept", -3, "default"),
            (3, "Other", "concept", 1, "default"),
        ]
    )
    query_entities = [("NegQ", "concept")]
    result_entities = [
        {"id": 3, "name": "Other", "community_id": 1},
        {"id": 2, "name": "NegMatch", "community_id": "-3"},
    ]
    actual, stmts = _run_expand(conn, query_entities, result_entities)
    assert actual == ["NegMatch", "Other"]
    assert len(stmts) == 1


def test_self_match_with_different_name_parity() -> None:
    conn = _make_kg_db(
        [
            (1, "Alice", "person", 11, "default"),
            (2, "Other", "person", 22, "default"),
        ]
    )
    query_entities = [("Alice", "person")]
    result_entities = [
        {"id": 2, "name": "Other", "community_id": 22},
        {"id": 1, "name": "AliceAlias", "community_id": 11},
    ]
    expected = _legacy_graph_rag_expand(conn, query_entities, result_entities)
    actual, stmts = _run_expand(conn, query_entities, result_entities)
    assert actual == expected == ["AliceAlias", "Other"]
    assert len(stmts) == 1


def test_empty_query_entities_returns_empty_without_sql() -> None:
    conn = _make_kg_db([(1, "Alice", "person", 5, "default")])
    actual, stmts = _run_expand(conn, [], [{"id": 1, "name": "Alice", "community_id": 5}])
    assert actual == []
    assert stmts == []


def test_truncates_query_entities_to_first_three() -> None:
    conn = _make_kg_db(
        [
            (1, "One", "person", 1, "default"),
            (2, "Two", "person", 2, "default"),
            (3, "Three", "person", 3, "default"),
            (4, "Four", "person", 4, "default"),
            (5, "MatchFour", "person", 4, "default"),
            (6, "MatchThree", "person", 3, "default"),
            (7, "Other", "person", 99, "default"),
        ]
    )
    query_entities = [
        ("One", "person"),
        ("Two", "person"),
        ("Three", "person"),
        ("Four", "person"),
    ]
    result_entities = [
        {"id": 7, "name": "Other", "community_id": 99},
        {"id": 5, "name": "MatchFour", "community_id": 4},
        {"id": 6, "name": "MatchThree", "community_id": 3},
    ]
    expected = _legacy_graph_rag_expand(conn, query_entities, result_entities)
    actual, stmts = _run_expand(conn, query_entities, result_entities)
    assert actual == expected == ["MatchThree", "Other", "MatchFour"]
    assert len(stmts) == 1


def test_multi_tenant_temp_view_isolation() -> None:
    conn = _make_kg_db(
        [
            (1, "Alice", "person", 10, "tenant_a"),
            (2, "Alice", "person", 20, "tenant_b"),
            (3, "TeamA", "group", 10, "tenant_a"),
            (4, "TeamB", "group", 20, "tenant_b"),
            (5, "Other", "group", 99, "tenant_b"),
        ]
    )
    conn.execute(
        "CREATE TEMP VIEW kg_entities AS "
        "SELECT * FROM main.kg_entities WHERE tenant_id = 'tenant_b'"
    )
    query_entities = [("Alice", "person")]
    result_entities = [
        {"id": 5, "name": "Other", "community_id": 99},
        {"id": 3, "name": "TeamA", "community_id": 10},
        {"id": 4, "name": "TeamB", "community_id": 20},
    ]
    expected = _legacy_graph_rag_expand(conn, query_entities, result_entities)
    actual, stmts = _run_expand(conn, query_entities, result_entities)
    assert actual == expected == ["TeamB", "Other", "TeamA"]
    assert len(stmts) == 1


def test_sql_query_count_is_o_1_not_o_e_times_q() -> None:
    rows = [
        (1, "Q1", "concept", 100, "default"),
        (2, "Q2", "concept", 200, "default"),
        (3, "Q3", "concept", 300, "default"),
    ]
    result_entities = []
    for i in range(4, 29):
        comm = 100 if i % 5 == 0 else (200 if i % 7 == 0 else i)
        rows.append((i, f"R{i}", "concept", comm, "default"))
        result_entities.append({"id": i, "name": f"R{i}", "community_id": comm})
    conn = _make_kg_db(rows)
    query_entities = [("Q1", "concept"), ("Q2", "concept"), ("Q3", "concept")]

    expected = _legacy_graph_rag_expand(
        conn, query_entities, result_entities, max_expansions=25
    )
    actual, stmts = _run_expand(
        conn, query_entities, result_entities, max_expansions=25
    )
    assert actual == expected
    assert len(stmts) == 1

    # Verify the legacy implementation executes O(|entities| * |query_entities|) queries.
    legacy_stmts: list[str] = []
    conn.set_trace_callback(legacy_stmts.append)
    try:
        _legacy_graph_rag_expand(
            conn, query_entities, result_entities, max_expansions=25
        )
    finally:
        conn.set_trace_callback(None)
    expected_legacy_queries = 3 + sum(
        1 if e["community_id"] == 100 else (2 if e["community_id"] == 200 else 3)
        for e in result_entities
    )
    assert len(legacy_stmts) == expected_legacy_queries
    assert len(legacy_stmts) > 50


def test_missing_community_id_column_fails_soft() -> None:
    class _SpyConn:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner
            self.calls: list[str] = []

        def execute(self, sql: str, params=()):
            self.calls.append(sql)
            return self._inner.execute(sql, params)

    raw_conn = sqlite3.connect(":memory:")
    raw_conn.execute(
        "CREATE TABLE kg_entities (id INTEGER PRIMARY KEY, name TEXT, entity_type TEXT)"
    )
    raw_conn.execute("INSERT INTO kg_entities (id, name, entity_type) VALUES (1, 'Alice', 'person')")
    raw_conn.commit()
    spy = _SpyConn(raw_conn)
    query_entities = [("Alice", "person")]
    result_entities = [{"id": 2, "name": "Bob", "community_id": 5}]
    with (
        patch.object(search_pipeline, "_GRAPH_RAG_ENABLED", True),
        patch.object(search_pipeline, "_GRAPH_RAG_MAX_EXPANSIONS", 5),
        patch.object(knowledge_graph, "KG_ENABLED", True),
        patch.object(knowledge_graph, "extract_entities", return_value=query_entities),
        patch.object(
            knowledge_graph,
            "graph_search",
            return_value={"entities": result_entities, "edges": []},
        ),
    ):
        actual = _graph_rag_expand("dummy query", Path("unused.db"), conn=spy)
    assert actual == ["Bob"]
    assert len(spy.calls) == 1
    assert "lower(name) IN" in spy.calls[0]
