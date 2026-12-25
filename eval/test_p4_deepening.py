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


def test_kg_root_shims_cli_entrypoint_smoke() -> None:
    """Root FP-002 KG shims run via __main__ pointing into knowledge_graph/."""
    import subprocess
    import sys

    for shim in ("contradiction_detector.py", "kg_dedup.py"):
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / shim), "--help"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 0, f"{shim} failed: {proc.stdout}\n{proc.stderr}"
        assert "FileNotFoundError" not in proc.stderr


def test_knowledge_graph_package_export_hygiene() -> None:
    """knowledge_graph drops bare 'main' from __all__ and exports auto_resolve_contradiction_pair."""
    import knowledge_graph
    from knowledge_graph import kg_dedup

    assert "main" not in knowledge_graph.__all__
    assert "auto_resolve_contradiction_pair" in knowledge_graph.__all__
    assert callable(knowledge_graph.auto_resolve_contradiction_pair)
    assert callable(kg_dedup.main)


def test_audit_writer_retry_deque_and_generation_reset(tmp_path: pathlib.Path) -> None:
    """Audit retry uses non-blocking deque, classifies permanent errors, and guards _PENDING."""
    import queue
    from unittest.mock import MagicMock

    import infra.audit as audit_mod

    assert "unresolved forward-reference" in audit_mod._PERMANENT_AUDIT_ERRORS
    assert "database disk image is malformed" in audit_mod._PERMANENT_AUDIT_ERRORS

    audit_mod.reset_audit_state_for_tests()
    try:
        # Stale generation decrement must be ignored and _PENDING clamped >= 0.
        stale_gen = audit_mod._AUDIT_GENERATION
        with audit_mod._PENDING_COND:
            audit_mod._PENDING = 1
        audit_mod.reset_audit_state_for_tests()
        audit_mod._mark_rows_processed(5, generation=stale_gen)
        assert audit_mod._PENDING == 0
        audit_mod._mark_rows_processed(5)
        assert audit_mod._PENDING == 0

        # _requeue_audit_rows must never block even if _AUDIT_QUEUE is full.
        gen = audit_mod._AUDIT_GENERATION
        with audit_mod._PENDING_COND:
            audit_mod._PENDING = 1
        row = {"db_path": str(tmp_path / "m.db"), "tool": "memory_search", "_retry_count": 1, "_gen": gen}
        fake_q = MagicMock()
        fake_q.put.side_effect = AssertionError("blocking put() must not be called")
        with patch.object(audit_mod, "_AUDIT_QUEUE", fake_q):
            audit_mod._requeue_audit_rows([row], generation=gen)
        fake_q.put.assert_not_called()
        assert len(audit_mod._RETRY_DEQUE) == 1
        # Verify non-blocking queue.Full path in retry stays isolated
        with audit_mod._RETRY_LOCK:
            audit_mod._RETRY_DEQUE.clear()
        assert not isinstance(audit_mod._RETRY_DEQUE, queue.Queue)

        # Temp/test DB paths must never touch live memory/cloud_state.db.
        assert audit_mod._is_temp_or_test_db(str(tmp_path / "memory.db")) is True
        with patch("infra_cloud.store.CloudStateStore") as mock_store:
            audit_mod._try_increment_cloud_usage(5, str(tmp_path / "memory.db"))
            mock_store.assert_not_called()
    finally:
        audit_mod.reset_audit_state_for_tests()


def test_audit_cloud_usage_only_meters_succeeded_matching_deployment(tmp_path: pathlib.Path) -> None:
    """_flush_audit_rows meters only succeeded rows and never broadcasts across deployments."""
    from unittest.mock import MagicMock

    import infra.audit as audit_mod

    ok_db = tmp_path / "ok.db"
    missing_db = tmp_path / "missing.db"
    ok_db.write_bytes(b"")

    rows = [
        {
            "db_path": str(missing_db),
            "tool": "memory_search",
            "args": "{}",
            "results_count": 0,
            "top1_id": None,
            "latency_ms": 1.0,
            "error": None,
            "request_id": None,
            "principal_id": None,
            "tenant_id": "default",
        },
        {
            "db_path": str(ok_db),
            "ts": 1.0,
            "tool": "memory_search",
            "args": "{}",
            "results_count": 1,
            "top1_id": "m1",
            "latency_ms": 2.0,
            "error": None,
            "request_id": None,
            "principal_id": None,
            "tenant_id": "default",
        },
    ]
    fake_conn = MagicMock()
    fake_conn.__enter__.return_value = fake_conn
    fake_conn.__exit__.return_value = False
    with (
        patch("infra._lazy_imports.open_db", return_value=fake_conn),
        patch.object(audit_mod, "_try_increment_cloud_usage") as mock_meter,
    ):
        written = audit_mod._flush_audit_rows(rows)
    assert written == 2
    mock_meter.assert_called_once_with(1, str(ok_db))


def test_api_server_namespace_parity_and_ws_bits_clear() -> None:
    """infra.api_server re-exports MemoryClient, SCHEMA_VERSION, ValidationError & clears _ws_sock_bits."""
    from agentic_memory.client import MemoryClient
    from agentic_memory.exceptions import ValidationError
    from infra import api_server
    from infra.db_migrations import SCHEMA_VERSION

    assert api_server.MemoryClient is MemoryClient
    assert api_server.SCHEMA_VERSION == SCHEMA_VERSION
    assert api_server.ValidationError is ValidationError

    src = (REPO_ROOT / "infra" / "api_server.py").read_text(encoding="utf-8")
    assert "self._ws_sock_bits.clear()" in src


def test_cron_jobs_all_have_descriptions_and_ops_filters_direct_jobs() -> None:
    """All cron/jobs.py entries carry descriptions; tab_operations filters to task_queue jobs."""
    from background.background_worker import CRON_SCRIPT_MAP
    from cron.jobs import JOBS

    missing = [name for name, spec in JOBS.items() if not (spec.get("description") or "").strip()]
    assert not missing, f"cron/jobs.py missing descriptions: {missing}"

    task_backed = {
        name
        for name, spec in JOBS.items()
        if "--task-type" in spec.get("args", []) or name in CRON_SCRIPT_MAP
    }
    direct_only = set(JOBS.keys()) - task_backed
    assert "background_worker" in direct_only
    assert "journal_reconciler" in direct_only
    assert "health_check" in task_backed

    ops_src = (REPO_ROOT / "dashboard" / "tab_operations.py").read_text(encoding="utf-8")
    assert "CRON_SCRIPT_MAP" in ops_src


def test_paper_pipeline_2_canonical_module_identity() -> None:
    """paper_pipeline_2 shims reuse canonical paper_pipeline classes without duplicate execution."""
    import paper_pipeline.ck_crdt as canon_crdt
    import paper_pipeline.crdt_projection as canon_proj
    import paper_pipeline_2.ck_crdt as shim_crdt
    import paper_pipeline_2.crdt_projection as shim_proj

    assert canon_crdt.EntityLWWSet is shim_crdt.EntityLWWSet if hasattr(canon_crdt, "EntityLWWSet") else True
    canon_classes = {
        k: v for k, v in vars(canon_crdt).items() if isinstance(v, type) and not k.startswith("_")
    }
    assert canon_classes
    for name, cls in canon_classes.items():
        assert getattr(shim_crdt, name) is cls
    proj_classes = {
        k: v for k, v in vars(canon_proj).items() if isinstance(v, type) and not k.startswith("_")
    }
    assert proj_classes
    for name, cls in proj_classes.items():
        assert getattr(shim_proj, name) is cls


def test_audit_live_writer_survives_reset_mid_drain(tmp_path: pathlib.Path) -> None:
    """R2-P1-1: live writer must not drop post-reset rows or strand _PENDING."""
    import sqlite3
    import time

    from eval._fixtures import bootstrap_temp_db_clean
    import infra.audit as audit_mod

    db_path = tmp_path / "memory.db"
    bootstrap_temp_db_clean(db_path)

    audit_mod.reset_audit_state_for_tests()
    try:
        for i in range(5):
            audit_mod.enqueue_audit(
                db_path=str(db_path),
                tool="memory_search",
                args='{"phase": "pre"}',
                request_id=f"pre-{i}",
            )
            assert audit_mod.flush_audit(timeout=1.0) is True
            # Let the writer loop back around and block inside _drain_queue().
            time.sleep(0.005)
            audit_mod.reset_audit_state_for_tests()
            audit_mod.enqueue_audit(
                db_path=str(db_path),
                tool="memory_save",
                args='{"phase": "post"}',
                request_id=f"post-{i}",
            )
            assert audit_mod.flush_audit(timeout=1.0) is True, (
                f"post-reset flush_audit timed out on iteration {i} "
                f"(pending={audit_mod._PENDING}, gen={audit_mod._AUDIT_GENERATION})"
            )
            assert audit_mod._PENDING == 0

        with sqlite3.connect(str(db_path)) as conn:
            post_ids = {
                row[0]
                for row in conn.execute(
                    "SELECT request_id FROM memory_audit_log WHERE tool = 'memory_save'"
                ).fetchall()
            }
        assert post_ids == {f"post-{i}" for i in range(5)}
    finally:
        audit_mod.reset_audit_state_for_tests()


def test_audit_writer_loop_exception_decrements_only_current_rows() -> None:
    """R2-P1-1: writer exception decrements len(current_rows), never stale or pre-filter rows."""
    import threading

    import infra.audit as audit_mod

    audit_mod._shutdown_audit_thread()
    audit_mod.reset_audit_state_for_tests()
    try:
        cur_gen = audit_mod._AUDIT_GENERATION
        stale_row = {"_gen": cur_gen - 1, "tool": "memory_search"}
        current_row = {"_gen": cur_gen, "tool": "memory_save"}

        # Case 1: main-loop exception after current_rows is computed decrements only current_rows.
        with audit_mod._PENDING_COND:
            audit_mod._PENDING = 2
        shutdown_calls = {"n": 0}

        def fake_is_set() -> bool:
            shutdown_calls["n"] += 1
            return shutdown_calls["n"] > 1

        fake_shutdown = threading.Event()
        with (
            patch.object(audit_mod, "_AUDIT_SHUTDOWN", fake_shutdown),
            patch.object(fake_shutdown, "is_set", side_effect=fake_is_set),
            patch.object(audit_mod, "_drain_due_retries", side_effect=[[stale_row], []]),
            patch.object(audit_mod, "_drain_queue", side_effect=[[current_row], []]),
            patch.object(audit_mod, "_flush_audit_rows", side_effect=RuntimeError("boom")),
        ):
            audit_mod._audit_writer_loop()
        assert audit_mod._PENDING == 1

        # Case 2: exception before current_rows is computed leaves _PENDING untouched.
        with audit_mod._PENDING_COND:
            audit_mod._PENDING = 1
        shutdown_calls["n"] = 0
        with (
            patch.object(audit_mod, "_AUDIT_SHUTDOWN", fake_shutdown),
            patch.object(fake_shutdown, "is_set", side_effect=fake_is_set),
            patch.object(audit_mod, "_drain_due_retries", side_effect=[[stale_row], []]),
            patch.object(audit_mod, "_drain_queue", side_effect=[RuntimeError("drain boom"), []]),
        ):
            audit_mod._audit_writer_loop()
        assert audit_mod._PENDING == 1

        # Case 3: final shutdown drain captures gen after draining and decrements only current_final.
        with audit_mod._PENDING_COND:
            audit_mod._PENDING = 2
        always_set = threading.Event()
        always_set.set()

        def bump_then_return(*_args, **_kwargs):
            with audit_mod._PENDING_COND:
                audit_mod._AUDIT_GENERATION += 1
                new_gen = audit_mod._AUDIT_GENERATION
            return [{"_gen": new_gen, "tool": "memory_save"}]

        with (
            patch.object(audit_mod, "_AUDIT_SHUTDOWN", always_set),
            patch.object(audit_mod, "_drain_due_retries", return_value=[stale_row]),
            patch.object(audit_mod, "_drain_queue", side_effect=bump_then_return),
            patch.object(audit_mod, "_flush_audit_rows", side_effect=RuntimeError("final boom")),
        ):
            audit_mod._audit_writer_loop()
        assert audit_mod._PENDING == 1
    finally:
        audit_mod._AUDIT_SHUTDOWN.clear()
        audit_mod.reset_audit_state_for_tests()
