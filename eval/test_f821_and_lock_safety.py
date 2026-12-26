"""Regression tests for F-021 (B-003 thread-local lock state, B-004 live F821 NameErrors)."""

from __future__ import annotations

import sys
import threading
import types
import typing
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def test_soft_delete_note_without_agent_context_succeeds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """soft_delete_note() must not fail closed via NameError(os) when no agent context is active."""
    from eval._fixtures import bootstrap_temp_db_clean
    from memory_delete import is_soft_deleted, soft_delete_note
    from save_pipeline import save_memory

    import agent_context

    db_path = tmp_path / "memory.db"
    bootstrap_temp_db_clean(db_path)
    monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
    monkeypatch.setenv("MEMORY_AUTH_MODE", "open")
    monkeypatch.delenv("MEMORY_AGENT_ID", raising=False)

    note_id = "lessons/f821-soft-delete-no-ctx"
    save_memory(
        content="Note to soft-delete without active agent context",
        category="lessons",
        title_slug="f821-soft-delete-no-ctx",
        safety_wiring=False,
        db_path=db_path,
        defer_expensive=True,
    )

    monkeypatch.setattr(agent_context, "get_agent", lambda: None)
    monkeypatch.setattr(agent_context, "_AGENT_CONTEXT", None)

    deleted = soft_delete_note(db_path, note_id, deleted_by="tester")
    assert deleted is True
    assert is_soft_deleted(db_path, note_id) is True


def test_session_manager_without_db_path_uses_env_var(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """SessionManager(db_path=None) must resolve MEMORY_DB_PATH without raising NameError(os)."""
    from session_manager import SessionManager

    env_db = tmp_path / "env_sessions.db"
    monkeypatch.setenv("MEMORY_DB_PATH", str(env_db))

    mgr = SessionManager(db_path=None)
    assert mgr._pool_path() == str(env_db)


def test_coord_lock_context_is_thread_local(monkeypatch: pytest.MonkeyPatch) -> None:
    """Concurrent _coordination_* calls must isolate fencing lock state per thread."""
    from save import pipeline

    versions = {"/tmp/lock-a.md": 11, "/tmp/lock-b.md": 22}
    verified: list[tuple[str, int]] = []
    released: list[str] = []
    verified_lock = threading.Lock()

    def _verify(file_path: str, version: int, db_path=None) -> bool:
        with verified_lock:
            verified.append((file_path, version))
        return True

    fake_hooks = types.SimpleNamespace(
        acquire_save_lock=lambda file_path, block=True, timeout=30.0, db_path=None: {
            "acquired": True,
            "version": versions[file_path],
            "holder": threading.current_thread().name,
        },
        verify_save_lock=_verify,
        release_save_lock=lambda file_path, db_path=None: released.append(file_path),
    )
    monkeypatch.setitem(sys.modules, "coordination.hooks", fake_hooks)

    b_done = threading.Event()
    a_acquired = threading.Event()
    errors: list[BaseException] = []
    results: dict[str, bool] = {}

    def thread_a() -> None:
        try:
            pipeline._coordination_acquire_lock("/tmp/lock-a.md")
            a_acquired.set()
            assert b_done.wait(timeout=5.0), "timed out waiting for thread B"
            results["a"] = pipeline._coordination_verify_fence("/tmp/lock-a.md")
            pipeline._coordination_release_lock("/tmp/lock-a.md")
        except BaseException as exc:  # pragma: no cover - surfaced by assertion below
            errors.append(exc)

    def thread_b() -> None:
        try:
            assert a_acquired.wait(timeout=5.0), "timed out waiting for thread A"
            pipeline._coordination_acquire_lock("/tmp/lock-b.md")
            results["b"] = pipeline._coordination_verify_fence("/tmp/lock-b.md")
            pipeline._coordination_release_lock("/tmp/lock-b.md")
        except BaseException as exc:  # pragma: no cover - surfaced by assertion below
            errors.append(exc)
        finally:
            b_done.set()

    ta = threading.Thread(target=thread_a, name="coord-thread-a")
    tb = threading.Thread(target=thread_b, name="coord-thread-b")
    ta.start()
    tb.start()
    ta.join(timeout=5.0)
    tb.join(timeout=5.0)

    assert not errors, f"unexpected thread errors: {errors}"
    assert results == {"a": True, "b": True}
    assert ("/tmp/lock-a.md", 11) in verified
    assert ("/tmp/lock-b.md", 22) in verified
    assert set(released) == {"/tmp/lock-a.md", "/tmp/lock-b.md"}


def test_mcp_memory_save_type_hints_resolve() -> None:
    """memory_save annotations must resolve without NameError(Any)."""
    from mcp_surface import mcp_memory

    hints = typing.get_type_hints(mcp_memory.memory_save)
    assert "kwargs" in hints
    assert hints["kwargs"] is typing.Any


def test_math_aggregator_rare_items_no_name_error() -> None:
    """Rare-items aggregation must not raise NameError(_get_item_id)."""
    from search.phases.math_aggregator import extract_and_aggregate_quantities

    candidates = [
        {"id": "mem-1", "content": "I have 3 rare stamps"},
        {"id": "mem-2", "content": "I have 4 rare posters"},
    ]
    result = extract_and_aggregate_quantities("How many total rare collectibles do I have?", candidates)
    assert result == "7"


def test_bench_metrics_type_hints_resolve() -> None:
    """eval/bench/metrics.py annotations must resolve without NameError(Any)."""
    from eval.bench import metrics

    hints = typing.get_type_hints(metrics.compute_text_metrics)
    assert hints["expected"] is typing.Any
