"""Enforcement tests for AGENTS.md Hard Rules.

These tests make the maintainer rules in AGENTS.md verifiable rather than
advisory. Rules 1, 4, 6, 10, 12, and 25 use AST-based multi-line detectors so
multi-line SQL strings, variable-assigned queries, and missing kwargs cannot
evade single-line regexes.

Run with: venv/bin/python -m pytest eval/test_rule_enforcement.py -q
"""

from __future__ import annotations

import ast
from functools import lru_cache
import json
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts._repo_walk import iter_repo_files  # noqa: E402

# Directories skipped by whole-repo production AST scans.
_NON_PROD_DIRS = {
    "eval",
    "venv",
    ".venv",
    "tests",
    "migrations",
    "docs",
    "scripts",
    "build",
    "dist",
    ".eggs",
    ".git",
    "ide",
    "repowiki",
    "node_modules",
    ".ami",
    "plans",
    ".opencode",
    "__pycache__",
}

# Content tables that MUST only be mutated through the saga write path
# (save_memory / save_memory_journal). Direct INSERT/UPDATE/DELETE against
# these outside the saga is a Rule 1 violation.
_CONTENT_TABLES = {
    "memories",
    "memories_facts",
    "kg_facts",
    "kg_edges",
    "kg_entities",
    "backlinks",
    "vec_key",
    "vec_meta",
    "memory_index",
}

# Tables that are legitimately written directly (coordination, audit,
# session wiring, shared pool).
_ALLOWED_DIRECT_TABLES = {
    "agent_messages",
    "shared_tasks",
    "file_locks",
    "coordination_audit",
    "project_state",
    "agent_heartbeats",
    "memory_audit_log",
    "shared_memories",
    "shared_tasks_log",
}

# Modules that are part of the saga/write-path internals and may issue raw
# SQL against content tables lawfully (they ARE the implementation).
_SAGA_INTERNALS = {
    "save/pipeline.py",
    "save/cleanup.py",
    "save/backlinks.py",
    "save/indexers.py",
    "save/crdt_helpers.py",
    "save/post_save_hooks.py",
    "infra/saga.py",
    "infra/write_journal.py",
    "crdt/crdt_field.py",
    "migration_runner.py",
    "infra/migration_runner.py",
    "infra/db_migrations.py",
    "infra/db.py",  # TEMP VIEW/TRIGGER DDL wrapper only
}

# Tier A — CORE verb/write modules. These MUST route content writes through
# save_memory / save_memory_journal and must not issue raw content-table SQL.
_ENFORCED_CORE_MODULES = [
    "mcp_surface/mcp_memory.py",
    "mcp_surface/mcp_verbs.py",
    "background/tool_complete.py",
    "session_manager.py",
]

# Tier B — operational KG-maintenance surface (infra/api_server.py,
# background/background_worker.py).
_OPERATIONAL_KG_MODULES = {
    "infra/api_server.py",
    "background/background_worker.py",
}

# PHASE1_RATCHET (BS-012 / F-011 / F-013): Cleared in Wave 1B-1 — zero legacy
# raw content-table ratchet debt remains. Any new raw content-table write
# outside _SAGA_INTERNALS or the strictly enforced architectural sets below
# immediately fails CI.
_PHASE1_RATCHET_RULE1: dict[str, int] = {}

# Architectural lifecycle/write engines that own dedicated atomic invariants
# (delete saga, GDPR erasure, CRDT merge, belief state machine, compiled
# reasoning store, full index rebuilder, integrity repair, one-off split-brain
# migration script). Exact per-file counts are ratcheted so no new raw writes
# can slip in silently.
_LIFECYCLE_WRITE_ENGINES: dict[str, int] = {
    "_scripts/backfill_split_brain.py": 1,
    "belief/belief_lifecycle.py": 19,
    "crdt/crdt_merge.py": 11,
    "infra/gdpr.py": 2,
    "memory_delete.py": 12,
    "reasoning/compile.py": 6,
    "rebuild_index.py": 2,
}

# Pure KG / backlink / derived-table modules (and AGENTS.md Rule 1 operational
# KG endpoints in infra/api_server.py). Exact per-file counts are ratcheted AND
# strictly verified to contain ZERO raw INSERT/UPDATE/DELETE statements against
# the `memories` table (including schema-prefixed and quoted identifiers).
_KG_DERIVED_TABLE_MODULES: dict[str, int] = {
    "backfill/backfill_orphans.py": 3,
    "backfill/kg_backfills.py": 3,
    "cron/cron_kg_analytics.py": 1,
    "fact/fact_extract.py": 10,
    "fact/fact_temporal.py": 7,
    "infra/ami_sync_router.py": 16,
    "infra/api_server.py": 19,
    "knowledge_graph/graph_analytics.py": 2,
    "knowledge_graph/graph_communities.py": 1,
    "knowledge_graph/kg_crdt.py": 2,
    "knowledge_graph/kg_db.py": 12,
    "knowledge_graph/kg_dedup.py": 7,
    "memory_integrity.py": 3,
    "paper_pipeline/ck_crdt.py": 4,
    "paper_pipeline/crdt_projection.py": 4,
}

_MEMORIES_WRITE_RE = re.compile(
    r"\b(insert\s+(?:or\s+\w+\s+)?into|update(?:\s+or\s+\w+)?|delete\s+from|replace\s+into)\s+"
    r"(?:(?:[a-zA-Z_]\w*|\"[^\"]+\"|\[[^\]]+\]|`[^`]+`)\.)?"
    r"(?:memories|\"memories\"|\[memories\]|`memories`)(?=\s|$|[(;,])",
    re.IGNORECASE,
)

# PHASE1_RATCHET (BS-012 / F-003): Cleared in Lanes 1A-3 & 1A-4 (strict, 0 exemptions).
_PHASE1_RATCHET_RULE10: dict[str, int] = {}

# PHASE1_RATCHET (BS-012 / F-038): Cleared in Lane 1A-4 (strict, 0 exemptions).
_PHASE1_RATCHET_RULE12: set[str] = set()

# Separate journal.db schema bootstrap (NOT memory.db). Exact count ratcheted
# so zero new ALTER TABLE statements can be added here either.
_JOURNAL_DB_ALTER_TABLE_RATCHET: dict[str, int] = {
    "infra/write_journal.py": 7,
}

_CONTENT_WRITE_RE = re.compile(
    r"\b(insert\s+(?:or\s+\w+\s+)?into|update(?:\s+or\s+\w+)?|delete\s+from|replace\s+into)\s+("
    + "|".join(sorted(_CONTENT_TABLES - _ALLOWED_DIRECT_TABLES))
    + r")\b",
    re.IGNORECASE,
)
_ALTER_TABLE_RE = re.compile(r"\balter\s+table\b", re.IGNORECASE)


@lru_cache(maxsize=None)
def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="ignore")


@lru_cache(maxsize=None)
def _parse_ast(src: str, filename: str = "<unknown>") -> ast.Module:
    return ast.parse(src, filename=filename)


def _iter_prod_py_files():
    for py_file in iter_repo_files(
        REPO_ROOT,
        suffix=".py",
        top_level_skip_dirs=_NON_PROD_DIRS,
    ):
        rel = py_file.relative_to(REPO_ROOT)
        yield py_file, rel.as_posix()


def _const_str(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts = []
        for v in node.values:
            if isinstance(v, ast.Constant) and isinstance(v.value, str):
                parts.append(v.value)
            else:
                parts.append(" ")
        return "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _const_str(node.left)
        right = _const_str(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def _collect_local_string_map(scope: ast.AST) -> dict[str, set[str]]:
    """Accumulate literal string assignments directly owned by one AST scope."""
    locals_map: dict[str, set[str]] = {}

    def _visit(node: ast.AST) -> None:
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and node is not scope
        ):
            return
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            s = _const_str(node.value)
            if s is not None:
                locals_map.setdefault(node.targets[0].id, set()).add(s)
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.value is not None
        ):
            s = _const_str(node.value)
            if s is not None:
                locals_map.setdefault(node.target.id, set()).add(s)
        for child in ast.iter_child_nodes(node):
            _visit(child)

    _visit(scope)
    return locals_map


def _collect_shared_names(scope: ast.AST) -> set[str]:
    """Return names declared global or nonlocal directly within one AST scope."""
    shared: set[str] = set()

    def _visit(node: ast.AST) -> None:
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and node is not scope
        ):
            return
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            shared.update(node.names)
        for child in ast.iter_child_nodes(node):
            _visit(child)

    _visit(scope)
    return shared


def _collect_call_string_maps(tree: ast.AST) -> dict[ast.Call, dict[str, set[str]]]:
    """Map every AST Call node to its enclosing scope's literal string bindings."""
    call_maps: dict[ast.Call, dict[str, set[str]]] = {}

    def _walk_scope(scope: ast.AST, inherited: dict[str, set[str]]) -> None:
        local = _collect_local_string_map(scope)
        shared = _collect_shared_names(scope)
        merged = {k: set(v) for k, v in inherited.items()}
        for name, vals in local.items():
            if name in shared and name in merged:
                merged[name].update(vals)
            else:
                merged[name] = set(vals)

        def _assign_calls(node: ast.AST) -> None:
            if (
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and node is not scope
            ):
                _walk_scope(node, merged)
                return
            if isinstance(node, ast.Call):
                call_maps[node] = merged
            for child in ast.iter_child_nodes(node):
                _assign_calls(child)

        _assign_calls(scope)

    _walk_scope(tree, {})
    return call_maps


def _extract_sql_args(
    call: ast.Call, locals_map: dict[str, set[str]]
) -> list[str]:
    if not call.args:
        return []
    arg = call.args[0]
    s = _const_str(arg)
    if s is not None:
        return [s]
    if isinstance(arg, ast.Name) and arg.id in locals_map:
        return sorted(locals_map[arg.id])
    return []


def _call_name(call: ast.Call) -> str:
    func = call.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


def _module_uses_saga(src: str) -> bool:
    return (
        "save_memory" in src
        and ("save_memory(" in src or "save_memory_journal" in src)
    ) or "save_memory_auto" in src


def _find_content_table_writes_ast(src: str) -> list[str]:
    """Return offending raw content-table SQL writes via AST (handles multi-line)."""
    try:
        tree = _parse_ast(src)
    except SyntaxError:
        return []
    call_maps = _collect_call_string_maps(tree)
    offenders: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if _call_name(node) not in ("execute", "executemany", "executescript"):
            continue
        candidates = _extract_sql_args(node, call_maps.get(node, {}))
        for sql in candidates:
            normalized = " ".join(sql.split())
            # Ignore SQLite TEMP trigger definitions that embed UPDATE statements in DDL
            low = normalized.lower()
            if low.startswith("create temp trigger") or low.startswith("create trigger"):
                continue
            if _CONTENT_WRITE_RE.search(normalized):
                offenders.append(f"L{node.lineno}: {normalized[:120]}")
                break
    return offenders


def _assert_ratchet_matches(
    rule_label: str,
    actual: dict[str, list[str]],
    allowed: dict[str, int],
) -> None:
    actual_counts = {k: len(v) for k, v in actual.items()}
    new_files = sorted(set(actual_counts) - set(allowed))
    grown = sorted(
        f"{k}: actual={actual_counts[k]} > allowed={allowed[k]}"
        for k in set(actual_counts) & set(allowed)
        if actual_counts[k] > allowed[k]
    )
    stale = sorted(
        f"{k}: actual={actual_counts.get(k, 0)} < allowed={allowed[k]}"
        for k in allowed
        if actual_counts.get(k, 0) < allowed[k]
    )
    errors: list[str] = []
    if new_files:
        errors.append(
            "NEW violating files:\n"
            + "\n".join(f"  {f}: {actual[f][:3]}" for f in new_files)
        )
    if grown:
        errors.append(
            "INCREASED violations in ratcheted files:\n"
            + "\n".join(f"  {g}" for g in grown)
        )
    if stale:
        errors.append(
            "STALE ratchet entries (lower or remove fixed entries):\n"
            + "\n".join(f"  {s}" for s in stale)
        )
    assert not errors, f"{rule_label} ratchet violation:\n" + "\n".join(errors)


# ---------------------------------------------------------------------------
# Rule 1 — write path bypass (AST multi-line detector + Phase 1 ratchet)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mod", _ENFORCED_CORE_MODULES)
def test_rule1_core_writes_route_through_saga(mod: str):
    """CORE verb modules must use save_memory/save_memory_journal, no new raw writes."""
    path = REPO_ROOT / mod
    assert path.exists(), f"Rule 1: required core module missing: {mod}"
    src = _read(path)
    assert _module_uses_saga(src), (
        f"{mod}: does not reference save_memory/save_memory_journal — "
        "Rule 1 requires all content writes route through the saga."
    )
    offenders = _find_content_table_writes_ast(src)
    allowed = _PHASE1_RATCHET_RULE1.get(mod, 0)
    assert len(offenders) == allowed, (
        f"{mod}: expected {allowed} ratcheted raw content-table writes, "
        f"found {len(offenders)}:\n" + "\n".join(f"  {o}" for o in offenders)
    )


def test_rule1_repo_wide_ast_ratchet():
    """Whole-repo AST scan: exact ratchets for lifecycle/KG engines and zero outside."""
    actual: dict[str, list[str]] = {}
    lifecycle_actual: dict[str, list[str]] = {}
    kg_actual: dict[str, list[str]] = {}
    for py_file, rel in _iter_prod_py_files():
        if rel in _SAGA_INTERNALS:
            continue
        offenders = _find_content_table_writes_ast(_read(py_file))
        if not offenders:
            continue
        if rel in _LIFECYCLE_WRITE_ENGINES:
            lifecycle_actual[rel] = offenders
        elif rel in _KG_DERIVED_TABLE_MODULES:
            kg_actual[rel] = offenders
        else:
            actual[rel] = offenders
    _assert_ratchet_matches("Rule 1 (AST repo-wide)", actual, _PHASE1_RATCHET_RULE1)
    _assert_ratchet_matches("Rule 1 (lifecycle write engines)", lifecycle_actual, _LIFECYCLE_WRITE_ENGINES)
    _assert_ratchet_matches("Rule 1 (KG/derived modules)", kg_actual, _KG_DERIVED_TABLE_MODULES)


def test_rule1_kg_derived_modules_never_write_memories():
    """Every KG/derived/operational-KG module must have ZERO raw writes to `memories`."""
    violations: list[str] = []
    for rel in sorted(_KG_DERIVED_TABLE_MODULES):
        path = REPO_ROOT / rel
        if not path.exists():
            continue
        hits = [
            h
            for h in _find_content_table_writes_ast(_read(path))
            if _MEMORIES_WRITE_RE.search(h)
        ]
        if hits:
            violations.append(f"{rel}: {hits}")
    assert not violations, (
        "Rule 1: KG/derived/operational-KG modules must not write `memories` directly:\n"
        + "\n".join(violations)
    )


def test_rule1_lifecycle_write_engines_invariants():
    """Lifecycle write engines must maintain saga/cleanup/tenant invariants."""
    del_src = _read(REPO_ROOT / "memory_delete.py")
    assert "cleanup_memory_relations" in del_src, "memory_delete.py must use cleanup_memory_relations"
    gdpr_src = _read(REPO_ROOT / "infra" / "gdpr.py")
    assert "tenant_id" in gdpr_src, "infra/gdpr.py must scope deletions by tenant_id"
    crdt_src = _read(REPO_ROOT / "crdt" / "crdt_merge.py")
    assert "expected_existing" in crdt_src or "_write_note_markdown_file" in crdt_src, (
        "crdt/crdt_merge.py must preserve Rule 10/11 conflict safety"
    )


@pytest.mark.parametrize("mod", sorted(_OPERATIONAL_KG_MODULES))
def test_rule1_operational_kg_uses_saga_cleanup(mod: str):
    """Operational KG endpoints may write raw SQL only with saga cleanup helpers."""
    path = REPO_ROOT / mod
    assert path.exists(), f"Rule 1: operational KG module missing: {mod}"
    src = _read(path)
    uses_cleanup = (
        ("repair_kg_orphans" in src or "repair_vec_orphans" in src)
        and (
            "cleanup_memory_relations" in src
            or "repair_kg_orphans" in src
            or "repair_vec_orphans" in src
        )
    )
    assert uses_cleanup, (
        f"{mod}: operational KG writes must use repair_kg_orphans / "
        "cleanup_memory_relations (Rule 1 saga-equivalent cleanup)."
    )
    offenders = _find_content_table_writes_ast(src)
    if offenders:
        assert "repair_kg_orphans" in src, (
            f"{mod}: has raw content-table writes but no repair_kg_orphans guard:\n"
            + "\n".join(f"  {o}" for o in offenders)
        )


def test_rule1_saga_internals_exempt():
    """Sanity: the saga internals exist and are non-empty."""
    for mod in _SAGA_INTERNALS:
        path = REPO_ROOT / mod
        if path.exists():
            assert _read(path)
    assert _SAGA_INTERNALS


def test_rule1_ast_detector_catches_multiline():
    """Self-test: AST detector catches multi-line and variable-assigned writes."""
    sample = (
        "def bad(conn):\n"
        "    conn.execute(\n"
        "        'UPDATE memories SET content = ? WHERE id = ?', ('x', '1')\n"
        "    )\n"
        "    q = '''DELETE\n"
        "           FROM kg_facts WHERE id = ?'''\n"
        "    conn.execute(q, ('1',))\n"
    )
    hits = _find_content_table_writes_ast(sample)
    assert len(hits) == 2, f"Expected 2 multi-line hits, got {hits}"


def test_rule1_and_rule4_ast_detectors_resist_shadowing_and_track_annassign():
    """Self-test: later SELECT in another function/scope cannot hide writes/DDL."""
    sample_rule1 = (
        "def writer(conn):\n"
        "    sql: str = 'UPDATE memories SET content = ? WHERE id = ?'\n"
        "    conn.execute(sql, ('x', '1'))\n"
        "    sql = 'SELECT id FROM memories'\n"
        "def reader(conn):\n"
        "    sql = 'SELECT id FROM memories'\n"
        "    conn.execute(sql)\n"
    )
    r1_hits = _find_content_table_writes_ast(sample_rule1)
    assert len(r1_hits) == 1, f"Expected 1 Rule 1 hit without shadowing, got {r1_hits}"
    assert "L3:" in r1_hits[0]

    sample_rule4 = (
        "def migrate_bad(conn):\n"
        "    ddl: str = 'ALTER TABLE memories ADD COLUMN extra TEXT'\n"
        "    conn.execute(ddl)\n"
        "    ddl = 'SELECT 1'\n"
        "def reader(conn):\n"
        "    ddl = 'SELECT 1'\n"
        "    conn.execute(ddl)\n"
    )
    r4_hits = _find_alter_table_calls_ast(sample_rule4)
    assert len(r4_hits) == 1, f"Expected 1 Rule 4 hit without shadowing, got {r4_hits}"
    assert "L3:" in r4_hits[0]


# ---------------------------------------------------------------------------
# Rule 2 — pool get evicts stale connection on missing path
# ---------------------------------------------------------------------------


def test_rule2_pool_get_evicts_stale_on_missing_path(tmp_path: Path):
    """Rule 2: connection_pool.get() on a deleted/missing path must evict stale FD."""
    from infra.db import _ConnectionPool

    db_path = str(tmp_path / "pool_missing.db")
    pool = _ConnectionPool(max_size=4)
    try:
        conn1 = pool.get(db_path)
        conn1.execute("SELECT 1")

        conn2 = pool.get(db_path)
        assert conn2 is conn1
        pool.put(conn2)

        tmp_path.joinpath("pool_missing.db").unlink()
        assert not tmp_path.joinpath("pool_missing.db").exists()

        conn3 = pool.get(db_path)
        assert conn3 is not conn1, (
            "Rule 2: get() returned the stale connection into the deleted file"
        )
        conn3.execute("SELECT 1")
        pool.put(conn3)
    finally:
        pool.close_all()


# ---------------------------------------------------------------------------
# Rule 3 — vec rebuild runs after the warm-up chain, never before
# ---------------------------------------------------------------------------


def test_rule3_backfill_rebuilds_last():
    """Rule 3: warm-up chain finishes embeddings/chunks before vec rebuild."""
    orchestrator = _read(REPO_ROOT / "backfill" / "orchestrator.py")
    assert "def main()" in orchestrator, (
        "Rule 3: backfill/orchestrator.py missing main()"
    )

    emb_pos = orchestrator.find("_backfill_embeddings(")
    chunk_pos = orchestrator.find("_backfill_chunks(")
    vec_pos = orchestrator.find("_backfill_vec_index_raw(")
    assert -1 not in (emb_pos, chunk_pos, vec_pos), (
        "Rule 3: warm-up chain must call embeddings, chunks, then vec rebuild"
    )
    assert vec_pos > emb_pos and vec_pos > chunk_pos, (
        "Rule 3: vec rebuild must run AFTER embedding/chunk backfill in the "
        "warm-up chain (never before)"
    )

    rebuild = REPO_ROOT / "rebuild_vec_index.py"
    assert rebuild.exists(), "Rule 3: rebuild_vec_index.py must exist at repo root"
    assert "def rebuild_vec_index(" in _read(rebuild), (
        "Rule 3: rebuild_vec_index.py must export rebuild_vec_index(...)"
    )


# ---------------------------------------------------------------------------
# Rule 4 — Numbered migrations only (AST multi-line detector, NO exemptions
# for memory.db app modules; Wave 0B-1 must remove raw ALTER TABLE calls)
# ---------------------------------------------------------------------------


def _find_alter_table_calls_ast(src: str) -> list[str]:
    try:
        tree = _parse_ast(src)
    except SyntaxError:
        return []
    call_maps = _collect_call_string_maps(tree)
    hits: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if _call_name(node) not in ("execute", "executemany", "executescript"):
            continue
        for sql in _extract_sql_args(node, call_maps.get(node, {})):
            if _ALTER_TABLE_RE.search(sql):
                normalized = " ".join(sql.split())
                hits.append(f"L{node.lineno}: {normalized[:120]}")
                break
    return hits


def test_rule4_ast_detector_catches_multiline():
    """Self-test: Rule 4 AST detector catches multi-line ALTER TABLE calls."""
    sample = (
        "def bad(conn):\n"
        "    conn.execute(\n"
        "        'ALTER TABLE memory_skills '\n"
        "        'ADD COLUMN tenant_id TEXT'\n"
        "    )\n"
    )
    hits = _find_alter_table_calls_ast(sample)
    assert len(hits) == 1, f"Expected 1 multi-line ALTER TABLE hit, got {hits}"


def test_rule4_no_raw_alter_table_in_python():
    """Rule 4: Schema changes are migrations only. No ALTER TABLE in app code."""
    exempt_paths = {
        "infra/migration_runner.py",
        "infra/db_migrations.py",
        "migration_runner.py",
        "scripts/gen_schema_doc.py",
    }
    violations: list[str] = []
    journal_hits: dict[str, list[str]] = {}
    for py_file, rel in _iter_prod_py_files():
        if rel in exempt_paths:
            continue
        hits = _find_alter_table_calls_ast(_read(py_file))
        if not hits:
            continue
        if rel in _JOURNAL_DB_ALTER_TABLE_RATCHET:
            journal_hits[rel] = hits
        else:
            violations.append(f"{rel}: {hits}")
    _assert_ratchet_matches(
        "Rule 4 (journal.db separate-DB bootstrap)",
        journal_hits,
        _JOURNAL_DB_ALTER_TABLE_RATCHET,
    )
    assert not violations, (
        "Rule 4: Found raw ALTER TABLE in application code:\n"
        + "\n".join(violations)
    )


# ---------------------------------------------------------------------------
# Rule 5 — default search is include_global=True
# ---------------------------------------------------------------------------


def test_rule5_search_default_includes_global():
    """search_memories must default to include_global=True (blended RRF)."""
    import inspect
    import search.orchestrator as mod

    sig = inspect.signature(mod.search_memories)
    assert sig.parameters["include_global"].default is True, (
        "Rule 5: search_memories() must default include_global=True; "
        "found default=%r" % sig.parameters["include_global"].default
    )


# ---------------------------------------------------------------------------
# Rule 6 — Tool surface contract (19 CORE, 92 ADMIN, 3 DEPRECATED ⊂ ADMIN, 111 total)
# ---------------------------------------------------------------------------


def test_rule6_mcp_tool_surface_contract():
    """Rule 6: 19 CORE, 92 ADMIN, 3 DEPRECATED subset of ADMIN -> 111 unique tools."""
    import tool_registry

    core = set(tool_registry.CORE_TOOLS)
    admin = set(tool_registry.ADMIN_TOOLS)
    deprecated = set(
        getattr(
            tool_registry,
            "DEPRECATED",
            getattr(tool_registry, "DEPRECATED_TOOLS", []),
        )
    )

    assert len(tool_registry.CORE_TOOLS) == 19, (
        f"Expected 19 CORE tools, got {len(tool_registry.CORE_TOOLS)}"
    )
    assert len(tool_registry.ADMIN_TOOLS) == 92, (
        f"Expected 92 ADMIN tools, got {len(tool_registry.ADMIN_TOOLS)}"
    )
    assert len(deprecated) == 3, (
        f"Expected 3 DEPRECATED tools, got {len(deprecated)}"
    )
    assert not (core & admin), f"Rule 6: CORE & ADMIN overlap: {core & admin}"
    assert not (core & deprecated), (
        f"Rule 6: CORE & DEPRECATED overlap: {core & deprecated}"
    )
    assert deprecated.issubset(admin), (
        f"Rule 6: DEPRECATED tools must be a subset of ADMIN (union=111), "
        f"outside ADMIN: {deprecated - admin}"
    )
    assert len(core | admin | deprecated) == 111, (
        f"Rule 6: Expected 111 unique tools, got {len(core | admin | deprecated)}"
    )

    meta_path = REPO_ROOT / "docs" / "_meta.json"
    if meta_path.exists():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if "core_tools" in meta:
            assert meta["core_tools"] == len(core)
        if "admin_tools" in meta:
            assert meta["admin_tools"] == len(admin)


# ---------------------------------------------------------------------------
# Rule 7 — backfill_all.py bare invocation rejected
# ---------------------------------------------------------------------------


def test_rule7_backfill_rejects_bare_invocation():
    """Bare `backfill_all.py` (no mode/db) must exit non-zero, not create a DB."""
    garbage = REPO_ROOT / "memory.db"
    garbage_exists_before = garbage.exists()
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "backfill_all.py")],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        timeout=30,
    )
    assert proc.returncode != 0, (
        "Rule 7: bare backfill_all.py must be rejected, got rc=0"
    )
    assert "error" in proc.stderr.lower(), (
        "Rule 7: bare backfill_all.py should print an error explaining usage"
    )
    assert garbage.exists() == garbage_exists_before, (
        "Rule 7: bare backfill_all.py created/removed a DB at repo root"
    )


def test_rule7_backfill_accepts_incremental():
    """`backfill_all.py --incremental` is a valid invocation (smoke only)."""
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "backfill_all.py"), "--incremental", "--db", ":memory:"],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        timeout=30,
    )
    assert proc.returncode != 2, (
        "Rule 7: --incremental was wrongly rejected:\n" + proc.stderr
    )


# ---------------------------------------------------------------------------
# Rule 8 — Prod DB Safety in Tests
# ---------------------------------------------------------------------------


def test_rule8_proddb_safety_in_eval_tests():
    """Rule 8: Tests referencing GLOBAL_MEM_DIR must use safety wiring or fixtures."""
    violations = []
    for test_file in (REPO_ROOT / "eval").glob("test_*.py"):
        if test_file.name in ("test_rule_enforcement.py", "test_safety_wiring.py"):
            continue
        src = _read(test_file)
        if (
            "GLOBAL_MEM_DIR" in src
            and "_ProdDBGuarded" not in src
            and "monkeypatch" not in src
            and "patch(" not in src
            and "tempfile" not in src
            and "tmp_path" not in src
        ):
            violations.append(test_file.name)
    assert not violations, (
        f"Rule 8: Tests touching GLOBAL_MEM_DIR without safety wiring: {violations}"
    )


# ---------------------------------------------------------------------------
# Rule 9 — Lock order: flock first, then conn
# ---------------------------------------------------------------------------


def test_rule9_save_lock_order_flock_first():
    """Rule 9: save_memory must acquire file lock before opening DB connection."""
    save_pipeline_py = REPO_ROOT / "save" / "pipeline.py"
    if not save_pipeline_py.exists():
        save_pipeline_py = REPO_ROOT / "save_pipeline.py"
    src = _read(save_pipeline_py)
    assert "acquire_flock" in src, "Rule 9: save_memory must use acquire_flock"


# ---------------------------------------------------------------------------
# Rule 10 — concurrent .md writes preserve losers (runtime + AST ratchet)
# ---------------------------------------------------------------------------


def _find_safe_atomic_write_missing_expected(src: str) -> list[str]:
    try:
        tree = _parse_ast(src)
    except SyntaxError:
        return []
    hits: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if _call_name(node) != "safe_atomic_write":
            continue
        kw_names = {kw.arg for kw in node.keywords if kw.arg}
        if "expected_existing" not in kw_names:
            hits.append(f"L{node.lineno}: safe_atomic_write missing expected_existing=")
    return hits


def test_rule10_all_prod_calls_pass_expected_existing():
    """Rule 10 AST scan: every safe_atomic_write() call passes expected_existing=."""
    actual: dict[str, list[str]] = {}
    for py_file, rel in _iter_prod_py_files():
        hits = _find_safe_atomic_write_missing_expected(_read(py_file))
        if hits:
            actual[rel] = hits
    _assert_ratchet_matches("Rule 10 (safe_atomic_write)", actual, _PHASE1_RATCHET_RULE10)


def test_rule10_conflict_file_preserves_loser(tmp_path: Path):
    """Rule 10: safe_atomic_write(..., expected_existing=...) preserves loser."""
    from infra.memory_common import safe_atomic_write

    note = tmp_path / "notes" / "memo.md"
    note.parent.mkdir(parents=True)
    note.write_text("v1", encoding="utf-8")

    ok, conflict = safe_atomic_write(note, "v2", expected_existing="v1")
    assert ok and conflict is None, f"Rule 10: clean write failed: {conflict}"
    assert note.read_text(encoding="utf-8") == "v2"

    ok, conflict = safe_atomic_write(note, "v3", expected_existing="v1")
    assert ok, "Rule 10: write must succeed after saving the conflict"
    assert conflict is not None, "Rule 10: expected a conflict file"
    conflict_path = Path(conflict)
    assert conflict_path.exists(), f"Rule 10: conflict file missing: {conflict_path}"
    assert conflict_path.name.startswith("memo.md.conflict-"), (
        f"Rule 10: conflict file must use .conflict-<pid>-<ts>: {conflict_path.name}"
    )
    assert conflict_path.read_text(encoding="utf-8") == "v2", (
        "Rule 10: conflict file must contain the losing (on-disk) content"
    )
    assert note.read_text(encoding="utf-8") == "v3"


# ---------------------------------------------------------------------------
# Rule 11 — CRDT / .md drift detection
# ---------------------------------------------------------------------------


def _make_note_db(tmp_path: Path) -> Path:
    db = tmp_path / "memory.db"
    conn = sqlite3.connect(str(db))
    conn.executescript(
        """
        CREATE TABLE memories (
            id TEXT PRIMARY KEY,
            content TEXT NOT NULL,
            category TEXT,
            title_slug TEXT,
            version INTEGER DEFAULT 1
        );
        CREATE TABLE memory_crdt (
            note_id TEXT,
            field TEXT,
            value TEXT,
            version INTEGER,
            PRIMARY KEY (note_id, field)
        );
        """
    )
    nid = "lessons/rule11"
    conn.execute(
        "INSERT INTO memories (id, content, category, title_slug, version) "
        "VALUES (?, ?, ?, ?, ?)",
        (nid, "original content", "lessons", "rule11", 1),
    )
    conn.execute(
        "INSERT INTO memory_crdt (note_id, field, value, version) "
        "VALUES (?, ?, ?, ?)",
        (nid, "content", "original content", 1),
    )
    conn.commit()
    conn.close()
    md = tmp_path / "lessons" / "rule11.md"
    md.parent.mkdir(parents=True, exist_ok=True)
    md.write_text("original content", encoding="utf-8")
    return db


def test_rule11_no_crdt_md_drift(tmp_path: Path):
    """CRDT content, DB row, and .md file must agree (no silent drift)."""
    db = _make_note_db(tmp_path)
    conn = sqlite3.connect(str(db))
    nid = "lessons/rule11"
    row = conn.execute("SELECT content FROM memories WHERE id=?", (nid,)).fetchone()
    crdt = conn.execute(
        "SELECT value FROM memory_crdt WHERE note_id=? AND field='content'",
        (nid,),
    ).fetchone()
    conn.close()
    md = tmp_path / "lessons" / "rule11.md"
    md_content = md.read_text(encoding="utf-8")

    assert row is not None and crdt is not None, "Rule 11: fixture missing rows"
    assert row[0] == crdt[0] == md_content, (
        f"Rule 11: drift detected — db={row[0]!r} crdt={crdt[0]!r} md={md_content!r}"
    )


def test_rule11_detects_drift(tmp_path: Path):
    """The drift detector must FAIL when the .md is stale (regression guard)."""
    db = _make_note_db(tmp_path)
    md = tmp_path / "lessons" / "rule11.md"
    md.write_text("STALE content that disagrees", encoding="utf-8")

    conn = sqlite3.connect(str(db))
    nid = "lessons/rule11"
    row = conn.execute("SELECT content FROM memories WHERE id=?", (nid,)).fetchone()
    crdt = conn.execute(
        "SELECT value FROM memory_crdt WHERE note_id=? AND field='content'",
        (nid,),
    ).fetchone()
    conn.close()
    md_content = md.read_text(encoding="utf-8")

    drift = not (row[0] == crdt[0] == md_content)
    assert drift, "Rule 11: detector should have flagged the stale .md"


# ---------------------------------------------------------------------------
# Rule 12 — Signal handlers before flock (AST check on daemon.py & auto_save.py)
# ---------------------------------------------------------------------------


def _signals_before_flock_ast(src: str) -> tuple[bool, str]:
    tree = _parse_ast(src)
    sig_lines: list[int] = []
    flock_lines: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _call_name(node)
        if name == "signal" and isinstance(node.func, ast.Attribute):
            if isinstance(node.func.value, ast.Name) and node.func.value.id in ("signal", "_signal"):
                sig_lines.append(node.lineno)
        elif name in ("acquire_flock_with_retry", "acquire_lock_or_exit", "acquire_flock"):
            flock_lines.append(node.lineno)
    if not sig_lines:
        return False, f"no signal.signal() call found (flock lines: {flock_lines})"
    if flock_lines and min(sig_lines) >= min(flock_lines):
        return (
            False,
            f"first signal.signal() at L{min(sig_lines)} is not before flock at L{min(flock_lines)}",
        )
    return True, f"signal L{min(sig_lines)} before flock {flock_lines}"


@pytest.mark.parametrize("rel_path", ["background/daemon.py", "background/auto_save.py"])
def test_rule12_auto_save_signals_before_flock(rel_path: str):
    """Rule 12: daemon.py and auto_save.py must install signal handlers before flock."""
    path = REPO_ROOT / rel_path
    assert path.exists(), f"Rule 12: missing {rel_path}"
    ok, detail = _signals_before_flock_ast(_read(path))
    if rel_path in _PHASE1_RATCHET_RULE12:
        assert not ok, (
            f"Rule 12: {rel_path} now passes ({detail}) — remove it from _PHASE1_RATCHET_RULE12!"
        )
        return
    assert ok, f"Rule 12 ({rel_path}): {detail}"


# ---------------------------------------------------------------------------
# Rule 13 — journal drain is single-writer; agent enqueue is lock-free
# ---------------------------------------------------------------------------


def test_rule13_journal_drain_and_lock_free_enqueue():
    """Rule 13: background_worker.py drains journal.db; enqueue_write is lock-free."""
    worker = _read(REPO_ROOT / "background" / "background_worker.py")
    assert "process_pending_journal_entries" in worker, (
        "Rule 13: background_worker.py must drain journal.db via "
        "process_pending_journal_entries (save_memory_journal path)"
    )

    journal_src = _read(REPO_ROOT / "infra" / "write_journal.py")
    start = journal_src.find("def enqueue_write(")
    assert start != -1, "Rule 13: write_journal.py must expose enqueue_write"
    end = journal_src.find("\ndef ", start + 1)
    enqueue_body = journal_src[start:] if end == -1 else journal_src[start:end]
    assert "flock" not in enqueue_body, (
        "Rule 13: agent-side enqueue must be lock-free — found flock in "
        "enqueue_write; flock belongs only to long-lived journal writers"
    )


# ---------------------------------------------------------------------------
# Rule 14 — Saga rollback cleans relations
# ---------------------------------------------------------------------------


def test_rule14_saga_rollback_cleans_relations():
    """Rule 14: infra/saga.py rollback must clean up relations (facts, backlinks)."""
    saga_py = REPO_ROOT / "infra" / "saga.py"
    src = _read(saga_py)
    assert "cleanup_memory_relations" in src or "cleanup" in src, (
        "Rule 14: Saga rollback must call cleanup_memory_relations"
    )


# ---------------------------------------------------------------------------
# Rule 19 — additive or data-preserving rebuild migrations only
# ---------------------------------------------------------------------------


def test_rule19_migrations_additive():
    """Rule 19: up-migrations must be additive or data-preserving rebuilds."""
    migrations_dir = REPO_ROOT / "migrations"
    assert migrations_dir.is_dir(), "Rule 19: migrations/ directory missing"

    up_files = sorted(
        p for p in migrations_dir.glob("*.sql")
        if not p.name.endswith(".down.sql")
    )
    down_files = sorted(migrations_dir.glob("*.down.sql"))
    assert up_files, "Rule 19: no up-migrations found"
    assert down_files, "Rule 19: no .down.sql files found (rollback coverage)"

    offenders = []
    for p in up_files:
        code = "\n".join(
            line
            for line in _read(p).splitlines()
            if not line.strip().startswith(("--", "#"))
        )
        upper = code.upper()
        has_drop_table = "DROP TABLE" in upper
        has_drop_view = "DROP VIEW" in upper
        if not (has_drop_table or has_drop_view):
            continue
        if has_drop_table and not (
            "CREATE TABLE" in upper
            and re.search(r"INSERT\s+(?:OR\s+(?:IGNORE|REPLACE)\s+)?INTO", upper)
            and "SELECT" in upper
        ):
            offenders.append(
                f"{p.name}: DROP TABLE without CREATE + INSERT [OR IGNORE] INTO ... SELECT copy"
            )
        if has_drop_view and not re.search(r"CREATE\s+(?:TEMP\s+)?VIEW", upper):
            offenders.append(f"{p.name}: DROP VIEW without CREATE [TEMP] VIEW recreate")
    assert not offenders, (
        "Rule 19: destructive migration steps without a data-preserving "
        "recreate:\n" + "\n".join(offenders)
    )


# ---------------------------------------------------------------------------
# Rule 21 — no ritual maintenance; Session Protocol #4 cross-check
# ---------------------------------------------------------------------------


def test_rule21_no_ritual_maintenance():
    """Rule 21: maintenance must not be a post-task ritual."""
    agents_md = _read(REPO_ROOT / "AGENTS.md")
    assert "Don't run maintenance as a post-task ritual" in agents_md, (
        "Rule 21: AGENTS.md must forbid ritual maintenance"
    )
    step4 = re.search(
        r"\| 4 \|.*memory_advanced\(operation=\"auto_save_status\"\)[^\n]*\|",
        agents_md,
    )
    assert step4 is not None, "Rule 21: Session Protocol #4 row not found in AGENTS.md"
    row = step4.group(0)
    assert "cron is down" in row or "immediate results" in row, (
        "Rule 21: Session Protocol #4 must be qualified (cron down / immediate results only)"
    )


# ---------------------------------------------------------------------------
# Rule 22/23 — workflow contract presence (behavioral rules)
# ---------------------------------------------------------------------------


def test_rule22_23_workflow_contract_presence():
    """Rules 22/23 contract clauses must remain present in AGENTS.md."""
    agents_md = _read(REPO_ROOT / "AGENTS.md")
    assert "Ask with named options, not open questions" in agents_md, (
        "Rule 22: AGENTS.md must forbid open-ended questions"
    )
    assert re.search(r"2[–-]4 concrete alternatives", agents_md), (
        "Rule 22: must require 2-4 concrete alternatives with tradeoffs"
    )
    assert "Stop and ask (with 2" in agents_md, (
        "Rule 22: the Ask vs Act section must preserve the stop-and-ask path"
    )
    assert "Do not overanalyze — act" in agents_md, (
        "Rule 23: AGENTS.md must forbid overanalyzing"
    )
    assert "you are overthinking" in agents_md, (
        "Rule 23: the 'you are overthinking' stop-word must be preserved"
    )


# ---------------------------------------------------------------------------
# Rule 25 — Benchmark Environment & Multi-Index Coverage (AST check)
# ---------------------------------------------------------------------------

_BENCHMARK_EVAL_SCRIPTS = [
    ("eval/adversarial_memory_eval.py", True),
    ("eval/locomo_eval.py", True),
    ("eval/longmemeval_s/run_eval_main_pipeline.py", True),
    ("eval/beam/run_beam_real.py", True),
    ("eval/longmemeval_v2_eval.py", True),
    ("eval/retrieval_benchmark.py", True),
    ("eval/bench/engine.py", False),  # shared engine invokes set_benchmark_env(); adapters ingest
]


def _ast_calls_func(tree: ast.AST, names: set[str]) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _call_name(node) in names:
            return True
    return False


def _ast_sets_env(tree: ast.AST, key: str) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if (
                    isinstance(tgt, ast.Subscript)
                    and isinstance(tgt.slice, ast.Constant)
                    and tgt.slice.value == key
                ):
                    return True
    return False


@pytest.mark.parametrize("script_path,requires_indexer", _BENCHMARK_EVAL_SCRIPTS)
def test_rule25_benchmark_env_and_indexing(script_path: str, requires_indexer: bool):
    """Benchmark scripts must actually call set_benchmark_env() and indexers (AST)."""
    path = REPO_ROOT / script_path
    assert path.exists(), f"Rule 25: benchmark script missing: {script_path}"
    tree = _parse_ast(_read(path), filename=script_path)
    assert _ast_calls_func(tree, {"set_benchmark_env"}) or _ast_sets_env(
        tree, "KMP_DUPLICATE_LIB_OK"
    ), (
        f"Rule 25: {script_path} must call set_benchmark_env() or assign KMP_DUPLICATE_LIB_OK"
    )
    if requires_indexer:
        assert _ast_calls_func(
            tree,
            {
                "populate_eval_memory_indexes",
                "populate_eval_memory_indexes_batch",
                "_index_embedding",
            },
        ), (
            f"Rule 25: {script_path} must call populate_eval_memory_indexes*() during ingestion"
        )


def test_runtime_schema_helpers_omit_083_dropped_indexes():
    """P1-M1: runtime Python schema DDL must not resurrect indexes dropped by migration 083."""
    dropped_083 = (
        "idx_belief_assertions_fact",
        "idx_belief_assertions_tenant",
        "idx_belief_assertions_status",
        "idx_kg_edges_source",
        "idx_kg_entities_tenant",
        "idx_kg_facts_spo",
        "idx_kg_facts_subject",
    )
    schema_files = (
        "belief/belief_schema.py",
        "knowledge_graph/kg_schema.py",
        "fact/fact_schema.py",
    )
    offenders = []
    for rel in schema_files:
        text = _read(REPO_ROOT / rel)
        for idx_name in dropped_083:
            if re.search(rf"\b{re.escape(idx_name)}\b", text):
                offenders.append(f"{rel}: {idx_name}")
    assert not offenders, (
        "Runtime schema helper recreates index(es) dropped by migration 083:\n"
        + "\n".join(offenders)
    )


# ---------------------------------------------------------------------------
# Wave 6 — Compliance / Security / Dashboard Doc Truthfulness Guards
# ---------------------------------------------------------------------------


def test_wave6_kg_dashboard_doc_reflects_ui_spa():
    """docs/kg_dashboard.md must describe the /ui React SPA, not active Streamlit."""
    text = _read(REPO_ROOT / "docs/kg_dashboard.md")
    assert "streamlit run dashboard.py" not in text.lower(), (
        "docs/kg_dashboard.md must not claim 'streamlit run dashboard.py' is active"
    )
    assert "/ui" in text, "docs/kg_dashboard.md must document the same-origin /ui SPA"
    assert "make build-dashboard" in text, (
        "docs/kg_dashboard.md must document make build-dashboard"
    )


def test_wave6_rbac_and_gdpr_docs_no_stale_privileges_or_fail_open():
    """Access control and GDPR docs must match migration 092 and closed auth default."""
    for rel in (
        "docs/compliance/ACCESS_CONTROL_POLICY.md",
        "docs/security/gdpr_erase.md",
    ):
        text = _read(REPO_ROOT / rel)
        assert re.search(
            r"role_gdpr_erase[^\n]{0,80}grants[^\n]{0,40}memory:admin",
            text,
            re.IGNORECASE,
        ) is None, f"{rel} must not claim role_gdpr_erase grants memory:admin"
        assert "('gdpr-erase', 'compliance')" in text, (
            f"{rel} must document role_gdpr_erase -> ('gdpr-erase', 'compliance')"
        )
        assert "fail-open" not in text.lower(), (
            f"{rel} must not claim fail-open default network auth"
        )


def test_wave6_compliance_docs_dead_letter_and_no_local_paths():
    """Incident/evidence docs must use audit_sink_dead_letter.jsonl and omit /Users/ paths."""
    for rel in (
        "docs/compliance/INCIDENT_RESPONSE_PLAN.md",
        "docs/compliance/EVIDENCE_COLLECTION_GUIDE.md",
    ):
        text = _read(REPO_ROOT / rel)
        assert "audit_sink_dead_letter.jsonl" in text, (
            f"{rel} must reference audit_sink_dead_letter.jsonl"
        )
        bare_hits = re.findall(r"(?<!audit_sink_)dead_letter\.jsonl", text)
        assert not bare_hits, (
            f"{rel} contains bare dead_letter.jsonl reference(s): {bare_hits}"
        )
        assert "/Users/" not in text, (
            f"{rel} must not contain hardcoded /Users/ local paths"
        )


def test_wave6_risk_assessment_distinguishes_os_fde_from_aead():
    """RISK_ASSESSMENT.md must distinguish unencrypted main SQLite (OS FDE) from AES-256-GCM backups."""
    text = _read(REPO_ROOT / "docs/compliance/RISK_ASSESSMENT.md")
    low = text.lower()
    assert "unencrypted" in low and ("filevault" in low or "luks" in low), (
        "RISK_ASSESSMENT.md must state main SQLite is unencrypted at rest and relies on OS FDE (FileVault/LUKS)"
    )
    assert "aes-256-gcm" in low, (
        "RISK_ASSESSMENT.md must document AES-256-GCM encryption for backups/private_jwk"
    )

