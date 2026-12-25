"""Focused verification tests for Phase 4 Wave 4A Lane 4A-2 deepening."""

from __future__ import annotations

import pathlib
from unittest.mock import patch

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_memory_compact_dry_run_skips_mutating_subprocesses(tmp_path: pathlib.Path) -> None:
    """When dry_run=True, memory_compact must not invoke consolidate_facts or rebuild_index."""
    from mcp_surface import mcp_rebuild

    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    for name in ("tier_migration.py", "consolidate_facts.py", "rebuild_index.py"):
        (scripts_dir / name).write_text("# stub\n", encoding="utf-8")
    (tmp_path / "memory.db").write_bytes(b"")

    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs):
        calls.append(cmd)
        return "dry-run output", 0

    with (
        patch.object(mcp_rebuild, "GLOBAL_SCRIPTS_DIR", scripts_dir),
        patch.object(mcp_rebuild, "_resolve_memory_dir", return_value=tmp_path),
        patch.object(mcp_rebuild, "_run_subprocess_output", side_effect=fake_run),
        patch("infra.memory_common.wal_checkpoint_idle") as mock_wal,
    ):
        output = mcp_rebuild.memory_compact(dry_run=True)

    # Only tier_migration.py may execute, and it must receive --dry-run.
    assert len(calls) == 1
    assert "tier_migration.py" in calls[0][1]
    assert "--dry-run" in calls[0]
    assert "[DRY RUN] Would run Fact Consolidation" in output
    assert "[DRY RUN] Would run Index Rebuild" in output
    assert "[DRY RUN] Would run WAL Checkpoint" in output
    mock_wal.assert_not_called()


def test_api_server_split_size_and_reexports() -> None:
    """infra/api_server.py stays <= 1,500 LOC and exposes all cohesive mixins."""
    api_lines = (REPO_ROOT / "infra" / "api_server.py").read_text(encoding="utf-8").splitlines()
    assert len(api_lines) <= 1500, f"api_server.py is {len(api_lines)}L (> 1500)"

    from infra import api_server
    from infra.api_cloud_auth import AuthCloudMixin
    from infra.api_kg_beliefs import KGBeliefsMixin
    from infra.api_memories import MemoriesMixin
    from infra.ws_transport import WebSocketHandlerMixin, WebSocketServerMixin

    assert issubclass(api_server.APIRequestHandler, WebSocketHandlerMixin)
    assert issubclass(api_server.APIRequestHandler, AuthCloudMixin)
    assert issubclass(api_server.APIRequestHandler, KGBeliefsMixin)
    assert issubclass(api_server.APIRequestHandler, MemoriesMixin)
    assert issubclass(api_server.APIServer, WebSocketServerMixin)
    assert api_server._IDE_ADMIN_TOOL_ALLOWLIST == frozenset({
        "memory_graph_traverse",
        "memory_compact",
        "memory_check_contradictions",
        "memory_maintenance",
    })


def test_config_declarative_table_preserves_gate7_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """Declarative _CONFIG_FIELD_SPECS keeps Gate 7 keys and env overrides intact."""
    from infra.config import _CONFIG_FIELD_SPECS, get_config, reset_config

    keys = {(s, a) for s, a, *_ in _CONFIG_FIELD_SPECS}
    assert ("auto_save", "async_enabled") in keys
    assert ("hybrid", "chunk_fts_weight") in keys

    monkeypatch.setenv("MEMORY_HYBRID_CHUNK_FTS_WEIGHT", "0.42")
    monkeypatch.setenv("MEMORY_ASYNC_AUTOSAVE", "0")
    reset_config()
    try:
        cfg = get_config()
        assert cfg.hybrid.chunk_fts_weight == pytest.approx(0.42)
        assert cfg.auto_save.async_enabled is False
    finally:
        reset_config()


def test_save_journal_and_search_special_queries_reexports() -> None:
    """Split modules re-export public symbols cleanly through original paths."""
    from save import journal, pipeline
    from search import orchestrator
    from search.phases import special_queries

    assert pipeline.save_memory_journal is journal.save_memory_journal
    assert pipeline.materialize_journal_entry is journal.materialize_journal_entry
    assert orchestrator._temporal_compare is special_queries._temporal_compare
    assert orchestrator._counting_phase is special_queries._counting_phase
    assert orchestrator._conjoint_entity_phase is special_queries._conjoint_entity_phase
    assert orchestrator.SearchState is special_queries.SearchState

    state = special_queries.SearchState(query="hello", effective_query="hello")
    assert state.include_global is True


def test_memory_integrity_repair_split_reexports() -> None:
    """Diagnostics stay in memory_integrity; repairs are separated & re-exported."""
    import memory_integrity
    import memory_integrity_repair

    assert memory_integrity.repair_fts_drift is memory_integrity_repair.repair_fts_drift
    assert memory_integrity.recover_orphan_files is memory_integrity_repair.recover_orphan_files
    assert memory_integrity.repair_vec_orphans is memory_integrity_repair.repair_vec_orphans
    assert callable(memory_integrity.check_index_integrity)
    assert callable(memory_integrity.repair_kg_orphans)


def test_dashboard_tab_operations_uses_cron_jobs_ssot() -> None:
    """tab_operations.py derives scheduled jobs from cron/jobs.py instead of hardcoding."""
    src = (REPO_ROOT / "dashboard" / "tab_operations.py").read_text(encoding="utf-8")
    assert "from cron.jobs import JOBS" in src
    assert ' ("health-check", "cron_health_check"' not in src


def test_sync_server_unified_framing_helpers() -> None:
    """_SyncHandler exposes unified pull/push authorization & tenant-collision helpers."""
    from infra.sync_server import _SyncHandler

    for method in (
        "_authorize_changes_request",
        "_authorize_push_request",
        "_validate_tenant_claims",
        "_has_tenant_pk_collision",
    ):
        assert callable(getattr(_SyncHandler, method))


def test_mcp_maintenance_ops_declarative_registry_and_counts() -> None:
    """tool_registry counts stay 19 CORE + 92 ADMIN (3 DEPRECATED subset) = 111 unique."""
    from mcp_surface import mcp_maintenance_ops
    from tool_registry import ADMIN_TOOLS, CORE_TOOLS, DEPRECATED

    assert len(CORE_TOOLS) == 19
    assert len(ADMIN_TOOLS) == 92
    assert len(DEPRECATED) == 3
    assert set(DEPRECATED).issubset(set(ADMIN_TOOLS))
    assert len(set(CORE_TOOLS) | set(ADMIN_TOOLS)) == 111
    assert hasattr(mcp_maintenance_ops, "_LOCAL_TOOL_SPECS")
    assert hasattr(mcp_maintenance_ops, "_DOMAIN_TOOL_SPECS")
