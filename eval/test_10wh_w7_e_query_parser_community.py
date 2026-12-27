"""W7-E tests: _graph_rag_expand batched community lookup parity & query count."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

import knowledge_graph
import search_pipeline
from search.query_parser import _graph_rag_expand


def _make_kg_db(
    rows: list[tuple[int, str, str, int | str | None, str]],
    *,
    tenant_id: str | None = None,
    with_mig086_index: bool = True,
) -> sqlite3.Connection:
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
    if with_mig086_index:
        conn.execute(
            "CREATE INDEX idx_kg_entities_tenant_lower_name_type "
            "ON kg_entities(tenant_id, LOWER(name), LOWER(entity_type))"
        )
    if tenant_id is not None:
        conn.create_function("tenant_id", 0, lambda: tenant_id)
    conn.executemany(
        "INSERT INTO kg_entities (id, name, entity_type, community_id, tenant_id) "
        "VALUES (?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    return conn


def _kg_sql_only(stmts: list[str]) -> list[str]:
    return [s for s in stmts if "kg_entities" in s]


def _legacy_graph_rag_expand(
    conn: sqlite3.Connection,
    query_entities: list[tuple[str, str]],
    result_entities: list[dict],
    max_expansions: int = 5,
    tenant_id: str = "default",
) -> list[str]:
    """Reference implementation matching tenant-scoped pre-W7-E SQL logic."""
    query_entity_ids: set[int] = set()
    for name, _ in query_entities[:3]:
        rows = conn.execute(
            "SELECT id, community_id FROM kg_entities "
            "WHERE tenant_id = ? AND lower(name) = ? AND community_id IS NOT NULL "
            "AND community_id != 0 LIMIT 1",
            (tenant_id, name.lower()),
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
                    "SELECT 1 FROM kg_entities WHERE tenant_id = ? AND id = ? "
                    "AND community_id = (SELECT community_id FROM kg_entities "
                    "WHERE tenant_id = ? AND id = ? LIMIT 1)",
                    (tenant_id, eid_int, tenant_id, qid),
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
    kg_stmts = _kg_sql_only(stmts)
    assert actual == expected == ["Eve", "Carol", "Dave", "Frank", "Grace"]
    assert len(kg_stmts) == 2
    assert "tenant_id = 'default'" in kg_stmts[0]
    assert "lower(name) IN" in kg_stmts[0]
    assert "tenant_id = 'default'" in kg_stmts[1]
    assert "id IN" in kg_stmts[1]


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
    assert len(_kg_sql_only(stmts)) == 1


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
    # With idx_kg_entities_tenant_lower_name_type(tenant_id, LOWER(name), LOWER(entity_type)),
    # 'org' sorts before 'person'; seen_query_names picks the first row for 'alice'.
    assert actual == expected
    assert len(_kg_sql_only(stmts)) == 2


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
    assert len(_kg_sql_only(stmts)) == 2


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
    assert len(_kg_sql_only(stmts)) == 2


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
    assert len(_kg_sql_only(stmts)) == 2


def test_multi_tenant_pooled_udf_colliding_community_ids() -> None:
    # No TEMP VIEW kg_entities (matches real pooled search connections).
    # Colliding sequential community_id = 1 across tenants must NOT cross-match.
    conn = _make_kg_db(
        [
            (1, "Alice", "person", 1, "tenant_a"),
            (2, "Alice", "person", 1, "tenant_b"),
            (3, "TeamA", "group", 1, "tenant_a"),
            (4, "TeamB", "group", 1, "tenant_b"),
            (5, "Other", "group", 99, "tenant_b"),
            (6, "StaleCached", "group", 50, "tenant_b"),
        ],
        tenant_id="tenant_b",
    )
    query_entities = [("Alice", "person")]
    result_entities = [
        {"id": 5, "name": "Other", "community_id": 99},
        {"id": 3, "name": "TeamA", "community_id": 1},
        {"id": 999, "name": "Deleted", "community_id": 1},
        {"id": 6, "name": "StaleCached", "community_id": 1},
        {"id": 4, "name": "TeamB", "community_id": 1},
    ]
    expected = _legacy_graph_rag_expand(
        conn, query_entities, result_entities, tenant_id="tenant_b"
    )
    actual, stmts = _run_expand(conn, query_entities, result_entities)
    assert actual == expected == ["TeamB", "Other", "TeamA", "Deleted", "StaleCached"]
    kg_stmts = _kg_sql_only(stmts)
    assert len(kg_stmts) == 2
    assert all("tenant_id = 'tenant_b'" in s for s in kg_stmts)


def test_multi_tenant_shadowing_earlier_rowid_isolated() -> None:
    # tenant_a sits at lower rowid with community 10; tenant_b has community 20.
    conn = _make_kg_db(
        [
            (1, "Alice", "person", 10, "tenant_a"),
            (2, "Alice", "person", 20, "tenant_b"),
            (3, "TeamA", "group", 10, "tenant_a"),
            (4, "TeamB", "group", 20, "tenant_b"),
            (5, "Other", "group", 99, "tenant_b"),
        ],
        tenant_id="tenant_b",
    )
    query_entities = [("Alice", "person")]
    result_entities = [
        {"id": 5, "name": "Other", "community_id": 99},
        {"id": 3, "name": "TeamA", "community_id": 10},
        {"id": 4, "name": "TeamB", "community_id": 20},
    ]
    expected = _legacy_graph_rag_expand(
        conn, query_entities, result_entities, tenant_id="tenant_b"
    )
    actual, stmts = _run_expand(conn, query_entities, result_entities)
    assert actual == expected == ["TeamB", "Other", "TeamA"]
    assert len(_kg_sql_only(stmts)) == 2


def test_malformed_and_boolean_community_ids_isolated() -> None:
    # SQLite dynamic typing allows non-numeric text ("", "bad", "0") that passes
    # IS NOT NULL AND community_id != 0. One malformed query row must not drop
    # later valid query entities, and bool/malformed result dicts must never
    # match community 1.
    conn = _make_kg_db(
        [
            (1, "BadText", "concept", "bad", "default"),
            (2, "EmptyText", "concept", "", "default"),
            (3, "ValidOne", "concept", 1, "default"),
            (4, "BoolTrueMatch", "concept", 1, "default"),
            (5, "BoolFalseMatch", "concept", 1, "default"),
            (6, "BadDictMatch", "concept", 1, "default"),
            (7, "EmptyDictMatch", "concept", 1, "default"),
            (8, "ZeroStrDictMatch", "concept", 1, "default"),
            (9, "RealMatch", "concept", 1, "default"),
        ],
        tenant_id="default",
    )
    query_entities = [
        ("BadText", "concept"),
        ("EmptyText", "concept"),
        ("ValidOne", "concept"),
    ]
    result_entities = [
        {"id": 4, "name": "BoolTrueMatch", "community_id": True},
        {"id": 5, "name": "BoolFalseMatch", "community_id": False},
        {"id": 6, "name": "BadDictMatch", "community_id": "bad"},
        {"id": 7, "name": "EmptyDictMatch", "community_id": ""},
        {"id": 8, "name": "ZeroStrDictMatch", "community_id": "0"},
        {"id": 9, "name": "RealMatch", "community_id": 1},
    ]
    actual, stmts = _run_expand(
        conn, query_entities, result_entities, max_expansions=10
    )
    assert actual == [
        "RealMatch",
        "BoolTrueMatch",
        "BoolFalseMatch",
        "BadDictMatch",
        "EmptyDictMatch",
        "ZeroStrDictMatch",
    ]
    assert len(_kg_sql_only(stmts)) == 2


def test_boolean_row_community_id_rejected_in_lookup() -> None:
    class _FakeCursor:
        def __init__(self, rows):
            self._rows = rows

        def fetchall(self):
            return self._rows

        def fetchone(self):
            return self._rows[0] if self._rows else None

    class _FakeConn:
        def __init__(self):
            self.queries: list[str] = []

        def execute(self, sql: str, params=()):
            self.queries.append(sql)
            if "SELECT tenant_id()" in sql:
                return _FakeCursor([("default",)])
            if "lower(name) IN" in sql:
                return _FakeCursor([("boolq", True), ("zeroq", "0"), ("validq", 7)])
            if "id IN" in sql:
                return _FakeCursor([(10, True), (11, 1), (12, 7)])
            raise AssertionError(f"Unexpected SQL: {sql}")

    conn = _FakeConn()
    query_entities = [("BoolQ", "c"), ("ZeroQ", "c"), ("ValidQ", "c")]
    result_entities = [
        {"id": 10, "name": "BoolRow", "community_id": 1},
        {"id": 11, "name": "CommOne", "community_id": 1},
        {"id": 12, "name": "CommSeven", "community_id": 7},
    ]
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
        actual = _graph_rag_expand("dummy", Path("unused.db"), conn=conn)
    assert actual == ["CommSeven", "BoolRow", "CommOne"]
    assert len(_kg_sql_only(conn.queries)) == 2


def test_closed_auth_mode_propagates_permission_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MEMORY_AUTH_MODE", "closed")

    class _NoTenantConn:
        def execute(self, sql: str, params=()):
            if "tenant_id()" in sql:
                raise sqlite3.OperationalError("no such function: tenant_id")
            raise AssertionError(f"Should not query before tenant verification: {sql}")

    with (
        patch.object(search_pipeline, "_GRAPH_RAG_ENABLED", True),
        patch.object(knowledge_graph, "KG_ENABLED", True),
        patch.object(
            knowledge_graph, "extract_entities", return_value=[("Alice", "person")]
        ),
        patch("agent_context.get_agent", return_value=None),
    ):
        with pytest.raises(PermissionError):
            _graph_rag_expand("dummy", Path("unused.db"), conn=_NoTenantConn())


def test_production_path_without_entity_community_id_runs_single_kg_query() -> None:
    conn = _make_kg_db(
        [
            (1, "Q1", "concept", 100, "default"),
            (2, "Q2", "concept", 200, "default"),
            (3, "Q3", "concept", 300, "default"),
            (4, "R1", "concept", 100, "default"),
            (5, "R2", "concept", 200, "default"),
        ],
        tenant_id="default",
    )
    query_entities = [("Q1", "concept"), ("Q2", "concept"), ("Q3", "concept")]
    # Matches knowledge_graph/kg_search.py:_row_to_entity_dict (no community_id).
    result_entities = [
        {"id": 4, "name": "R1", "entity_type": "concept", "mentions": 1},
        {"id": 5, "name": "R2", "entity_type": "concept", "mentions": 1},
    ]
    actual, stmts = _run_expand(conn, query_entities, result_entities)
    assert actual == ["R1", "R2"]
    kg_stmts = _kg_sql_only(stmts)
    assert len(kg_stmts) == 1
    assert "tenant_id = 'default'" in kg_stmts[0]
    assert "lower(name) IN" in kg_stmts[0]


def test_explain_query_plan_uses_mig086_index() -> None:
    conn = _make_kg_db(
        [
            (1, "Alice", "person", 10, "default"),
            (2, "Bob", "person", 20, "default"),
        ],
        tenant_id="default",
        with_mig086_index=True,
    )
    plan_lookup = conn.execute(
        "EXPLAIN QUERY PLAN "
        "SELECT lower(name), community_id FROM kg_entities "
        "WHERE tenant_id = ? AND lower(name) IN (?, ?, ?) "
        "AND community_id IS NOT NULL AND community_id != 0",
        ("default", "alice", "bob", "carol"),
    ).fetchall()
    plan_text = " ".join(str(r[3]) for r in plan_lookup)
    assert "USING INDEX idx_kg_entities_tenant_lower_name_type" in plan_text
    assert "SCAN kg_entities" not in plan_text

    eids_25 = tuple(range(1, 26))
    ph_25 = ",".join("?" * len(eids_25))
    plan_verify = conn.execute(
        f"EXPLAIN QUERY PLAN "
        f"SELECT id, community_id FROM kg_entities "
        f"WHERE id IN ({ph_25}) AND +tenant_id = ? "
        f"AND community_id IS NOT NULL AND community_id != 0",
        (*eids_25, "default"),
    ).fetchall()
    verify_text = " ".join(str(r[3]) for r in plan_verify)
    assert "INTEGER PRIMARY KEY" in verify_text
    assert "SCAN kg_entities" not in verify_text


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
    conn = _make_kg_db(rows, tenant_id="default")
    query_entities = [("Q1", "concept"), ("Q2", "concept"), ("Q3", "concept")]

    expected = _legacy_graph_rag_expand(
        conn, query_entities, result_entities, max_expansions=25
    )
    actual, stmts = _run_expand(
        conn, query_entities, result_entities, max_expansions=25
    )
    assert actual == expected
    assert len(_kg_sql_only(stmts)) == 2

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
    raw_conn.execute(
        "INSERT INTO kg_entities (id, name, entity_type) VALUES (1, 'Alice', 'person')"
    )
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
    kg_calls = _kg_sql_only(spy.calls)
    assert len(kg_calls) == 1
    assert "tenant_id = ?" in kg_calls[0]
    assert "lower(name) IN" in kg_calls[0]
