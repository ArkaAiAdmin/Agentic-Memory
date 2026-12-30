"""Regression tests for CW-R1-T8: isolate test writers from live AgenticMemory/data/.

Proves all three runtime JSONL writers:
  1. hook-errors.jsonl (background/tool_complete.py, background/auto_save.py)
  2. audit_sink_dead_letter.jsonl (infra/audit_sink.py, infra/audit_sink_http.py)
  3. config_drift_audit.jsonl (infra/config_drift_audit.py)
write strictly inside MEMORY_DATA_DIR / tmp_path and never touch the user's
live ~/Library/Application Support/AgenticMemory/data/ directory.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

LIVE_PROD_DATA_DIR = (
    Path.home() / "Library" / "Application Support" / "AgenticMemory" / "data"
)
LIVE_PROD_LEGACY_MEM_DIR = Path.home() / ".config" / "agentic-memory" / "memory"


def _stat_snapshot(paths: list[Path]) -> dict[Path, tuple[int, int] | None]:
    snap: dict[Path, tuple[int, int] | None] = {}
    for p in paths:
        try:
            st = p.stat()
            snap[p] = (st.st_mtime_ns, st.st_size)
        except OSError:
            snap[p] = None
    return snap


class TestMemoryDataDirResolvers:
    def test_get_global_memory_dir_honors_memory_data_dir(self, tmp_path, monkeypatch):
        from infra.memory_config import get_global_memory_dir

        target = tmp_path / "custom_data"
        monkeypatch.delenv("GLOBAL_MEM_DIR", raising=False)
        monkeypatch.setenv("MEMORY_DATA_DIR", f"  {target}  ")
        assert get_global_memory_dir() == target

    def test_get_global_memory_dir_ignores_blank_memory_data_dir(
        self, tmp_path, monkeypatch
    ):
        from infra.memory_config import get_global_memory_dir

        home = tmp_path / "home"
        monkeypatch.delenv("GLOBAL_MEM_DIR", raising=False)
        monkeypatch.setenv("MEMORY_DATA_DIR", "   ")
        monkeypatch.setenv("MEMORY_HOME", str(home))
        assert get_global_memory_dir() == home / "data"

    def test_get_global_memory_dir_honors_explicit_memory_home_over_memory_data_dir(
        self, tmp_path, monkeypatch
    ):
        from infra.memory_config import get_global_memory_dir

        home = tmp_path / "explicit_home"
        other_data = tmp_path / "other_data"
        monkeypatch.delenv("GLOBAL_MEM_DIR", raising=False)
        monkeypatch.setenv("MEMORY_HOME", str(home))
        monkeypatch.setenv("MEMORY_DATA_DIR", str(other_data))
        assert get_global_memory_dir() == home / "data"

    def test_resolve_active_memory_dir_preserves_local_first_and_falls_back_to_data_dir(
        self, tmp_path, monkeypatch
    ):
        from infra.infrastructure import resolve_active_memory_dir

        target = tmp_path / "isolated_data"
        monkeypatch.delenv("MEMORY_DB_PATH", raising=False)
        monkeypatch.delenv("MEMORY_HOME", raising=False)
        monkeypatch.delenv("GLOBAL_MEM_DIR", raising=False)
        monkeypatch.setenv("MEMORY_DATA_DIR", str(target))

        # Project with local memory/memory.db must win (local-first contract).
        proj_with_db = tmp_path / "proj_with_db"
        local_mem = proj_with_db / "memory"
        local_mem.mkdir(parents=True, exist_ok=True)
        (local_mem / "memory.db").write_text("")
        monkeypatch.chdir(proj_with_db)
        assert resolve_active_memory_dir() == local_mem

        # Project without local memory/memory.db falls back to MEMORY_DATA_DIR.
        proj_empty = tmp_path / "proj_empty"
        proj_empty.mkdir(parents=True, exist_ok=True)
        monkeypatch.chdir(proj_empty)
        assert resolve_active_memory_dir() == target

    def test_import_time_global_mem_dir_is_isolated_from_live_prod(self):
        from infra.memory_config import GLOBAL_MEM_DIR

        assert GLOBAL_MEM_DIR.name == "data"
        assert not GLOBAL_MEM_DIR.resolve().is_relative_to(LIVE_PROD_DATA_DIR.resolve())

    def test_conftest_autouse_sets_temp_memory_data_dir(self, tmp_path):
        env_dir = Path(os.environ["MEMORY_DATA_DIR"]).resolve()
        assert env_dir.is_relative_to(tmp_path.resolve())
        assert not env_dir.is_relative_to(LIVE_PROD_DATA_DIR.resolve())


class TestDeadLetterIsolation:
    def test_record_dead_letter_writes_to_memory_data_dir(self, tmp_path, monkeypatch):
        from infra import audit_sink

        data_dir = tmp_path / "dl_data"
        monkeypatch.setenv("MEMORY_DATA_DIR", str(data_dir))
        monkeypatch.delenv("MEMORY_AUDIT_DEAD_LETTER_PATH", raising=False)
        monkeypatch.setattr(
            audit_sink, "_DEAD_LETTER_PATH", audit_sink._DEFAULT_DEAD_LETTER_PATH
        )

        audit_sink.record_dead_letter({"tool": "memory_search"}, "boom", "FakeSink")

        expected = data_dir / "audit_sink_dead_letter.jsonl"
        assert expected.exists()
        rows = [json.loads(line) for line in expected.read_text().splitlines() if line]
        assert len(rows) == 1
        assert rows[0]["sink"] == "FakeSink"
        assert rows[0]["error"] == "boom"

    def test_http_sink_5xx_writes_dead_letter_inside_memory_data_dir(
        self, tmp_path, monkeypatch
    ):
        from infra import audit_sink
        from infra.audit_sink_http import HttpAuditSink

        data_dir = tmp_path / "http_dl"
        monkeypatch.setenv("MEMORY_DATA_DIR", str(data_dir))
        monkeypatch.delenv("MEMORY_AUDIT_DEAD_LETTER_PATH", raising=False)
        monkeypatch.setattr(
            audit_sink, "_DEAD_LETTER_PATH", audit_sink._DEFAULT_DEAD_LETTER_PATH
        )

        sink = HttpAuditSink(
            {
                "url": "https://example.invalid/events",
                "max_retries": 0,
                "backoff_base_s": 0.0,
                "backoff_cap_s": 0.0,
            }
        )
        mock_resp = MagicMock(status=503)
        mock_resp.__enter__.return_value = mock_resp
        mock_resp.__exit__.return_value = None
        with patch("infra.ssrf.ssrf_safe_urlopen", return_value=mock_resp):
            sink.emit({"ts": 1.0, "tool": "memory_save"})

        expected = data_dir / "audit_sink_dead_letter.jsonl"
        assert expected.exists()
        rows = [json.loads(line) for line in expected.read_text().splitlines() if line]
        assert len(rows) == 1
        assert rows[0]["sink"] == "HttpAuditSink"
        assert "HTTP 503" in rows[0]["error"]

    def test_explicit_dead_letter_override_and_module_patch_work(
        self, tmp_path, monkeypatch
    ):
        from infra import audit_sink

        override_file = tmp_path / "override.jsonl"
        monkeypatch.setenv("MEMORY_AUDIT_DEAD_LETTER_PATH", str(override_file))
        monkeypatch.setattr(
            audit_sink, "_DEAD_LETTER_PATH", audit_sink._DEFAULT_DEAD_LETTER_PATH
        )
        assert audit_sink.resolve_dead_letter_path() == override_file

        patched_file = tmp_path / "patched.jsonl"
        monkeypatch.setattr(audit_sink, "_DEAD_LETTER_PATH", patched_file)
        assert audit_sink.resolve_dead_letter_path() == patched_file


class TestConfigDriftAuditIsolation:
    def test_relative_audit_path_writes_to_memory_data_dir(
        self, tmp_path, monkeypatch
    ):
        from infra.config_drift_audit import (
            AuditEvent,
            append_audit_event,
            read_audit_events,
        )

        data_dir = tmp_path / "drift_data"
        monkeypatch.setenv("MEMORY_DATA_DIR", str(data_dir))
        monkeypatch.delenv("MEMORY_DRIFT_AUDIT_PATH", raising=False)
        monkeypatch.delenv("MEMORY_INSTALL_ROOT", raising=False)

        evt = AuditEvent(
            timestamp=123.0,
            scope="test",
            decision="warn",
            tier="integrity",
            flag="MEMORY_SAGA_ENABLED",
            mode="warn",
        )
        append_audit_event(evt, audit_path="memory/config_drift_audit.jsonl")

        expected = data_dir / "config_drift_audit.jsonl"
        assert expected.exists()
        events = read_audit_events(audit_path="memory/config_drift_audit.jsonl")
        assert len(events) == 1
        assert events[0].flag == "MEMORY_SAGA_ENABLED"

    @pytest.mark.parametrize(
        "bad_path",
        [
            "../escape.jsonl",
            "memory/../../escape.jsonl",
            "bad\x00name.jsonl",
        ],
    )
    def test_relative_audit_path_rejects_traversal_and_null_byte(
        self, tmp_path, monkeypatch, bad_path
    ):
        from infra.config_drift_audit import _resolve_audit_path

        monkeypatch.setenv("MEMORY_DATA_DIR", str(tmp_path / "drift_data"))
        with pytest.raises(ValueError):
            _resolve_audit_path(bad_path)

    def test_relative_audit_path_rejects_symlink_escape_from_memory_data_dir(
        self, tmp_path, monkeypatch
    ):
        from infra.config_drift_audit import _resolve_audit_path

        data_dir = tmp_path / "drift_data"
        data_dir.mkdir(parents=True, exist_ok=True)
        outside = tmp_path / "outside.jsonl"
        outside.write_text("")
        escape_link = data_dir / "config_drift_audit.jsonl"
        escape_link.symlink_to(outside)

        monkeypatch.setenv("MEMORY_DATA_DIR", str(data_dir))
        with pytest.raises(ValueError, match="symlink"):
            _resolve_audit_path("memory/config_drift_audit.jsonl")

    def test_relative_audit_path_strips_blank_and_blocks_symlinks_for_global_and_home(
        self, tmp_path, monkeypatch
    ):
        from infra.config_drift_audit import _resolve_audit_path

        data_dir = tmp_path / "blank_cfg_data"
        monkeypatch.setenv("MEMORY_DATA_DIR", str(data_dir))
        monkeypatch.delenv("MEMORY_INSTALL_ROOT", raising=False)
        monkeypatch.delenv("GLOBAL_MEM_DIR", raising=False)
        monkeypatch.delenv("MEMORY_HOME", raising=False)
        assert _resolve_audit_path("   ") == (
            data_dir.resolve() / "config_drift_audit.jsonl"
        )

        outside = tmp_path / "outside_escape.jsonl"
        outside.write_text("")

        global_dir = tmp_path / "global_drift"
        global_dir.mkdir(parents=True, exist_ok=True)
        (global_dir / "config_drift_audit.jsonl").symlink_to(outside)
        monkeypatch.delenv("MEMORY_DATA_DIR", raising=False)
        monkeypatch.setenv("GLOBAL_MEM_DIR", str(global_dir))
        with pytest.raises(ValueError, match="GLOBAL_MEM_DIR"):
            _resolve_audit_path("memory/config_drift_audit.jsonl")

        home_dir = tmp_path / "home_drift"
        (home_dir / "data").mkdir(parents=True, exist_ok=True)
        (home_dir / "data" / "config_drift_audit.jsonl").symlink_to(outside)
        monkeypatch.delenv("GLOBAL_MEM_DIR", raising=False)
        monkeypatch.setenv("MEMORY_HOME", str(home_dir))
        with pytest.raises(ValueError, match="MEMORY_HOME"):
            _resolve_audit_path("memory/config_drift_audit.jsonl")

    def test_relative_audit_path_blocks_symlinks_for_install_root_and_default(
        self, tmp_path, monkeypatch
    ):
        from infra.config_drift_audit import _resolve_audit_path

        outside = tmp_path / "outside_install.jsonl"
        outside.write_text("")

        install_root = tmp_path / "install_root"
        install_root.mkdir(parents=True, exist_ok=True)
        (install_root / "audit.jsonl").symlink_to(outside)
        monkeypatch.delenv("MEMORY_DATA_DIR", raising=False)
        monkeypatch.delenv("GLOBAL_MEM_DIR", raising=False)
        monkeypatch.delenv("MEMORY_HOME", raising=False)
        monkeypatch.setenv("MEMORY_INSTALL_ROOT", str(install_root))
        with pytest.raises(ValueError, match="MEMORY_INSTALL_ROOT"):
            _resolve_audit_path("audit.jsonl")

        fake_home = tmp_path / "fake_home"
        default_root = fake_home / ".config" / "agentic-memory"
        default_root.mkdir(parents=True, exist_ok=True)
        (default_root / "audit.jsonl").symlink_to(outside)
        monkeypatch.delenv("MEMORY_INSTALL_ROOT", raising=False)
        monkeypatch.setenv("HOME", str(fake_home))
        with pytest.raises(ValueError, match="default install root"):
            _resolve_audit_path("audit.jsonl")

    def test_resolve_active_db_path_ignores_blank_memory_db_path(
        self, tmp_path, monkeypatch
    ):
        from infra.infrastructure import _resolve_active_db_path

        target = tmp_path / "fallback_data"
        monkeypatch.setenv("MEMORY_DB_PATH", "   ")
        monkeypatch.setenv("MEMORY_DATA_DIR", str(target))
        monkeypatch.delenv("MEMORY_HOME", raising=False)
        monkeypatch.delenv("GLOBAL_MEM_DIR", raising=False)
        empty_cwd = tmp_path / "empty_cwd"
        empty_cwd.mkdir()
        monkeypatch.chdir(empty_cwd)
        resolved = _resolve_active_db_path()
        assert resolved != ""
        assert Path(resolved) == target / "memory.db"


class TestHookErrorsIsolation:
    def test_tool_complete_writes_hook_errors_to_memory_data_dir_even_with_local_db(
        self, tmp_path, monkeypatch
    ):
        import background.auto_save as auto_save
        import background.tool_complete as tc

        data_dir = tmp_path / "hook_data"
        local_proj = tmp_path / "local_proj"
        (local_proj / "memory").mkdir(parents=True, exist_ok=True)
        (local_proj / "memory" / "memory.db").write_text("")
        monkeypatch.chdir(local_proj)
        monkeypatch.delenv("MEMORY_DB_PATH", raising=False)
        monkeypatch.setenv("MEMORY_DATA_DIR", str(data_dir))
        monkeypatch.setenv("MEMORY_ASYNC_AUTOSAVE", "0")

        with patch.object(
            auto_save,
            "_tool_complete_inner",
            side_effect=RuntimeError("isolated boom"),
        ):
            res = tc.tool_complete("memory_save", '{"content":"x"}', "preview")

        assert res["saved"] is False
        assert "isolated boom" in res["error"]
        err_log = data_dir / "hook-errors.jsonl"
        assert err_log.exists()
        assert not (local_proj / "memory" / "hook-errors.jsonl").exists()
        rows = [json.loads(line) for line in err_log.read_text().splitlines() if line]
        assert len(rows) == 1
        assert "isolated boom" in rows[0]["error"]

    def test_auto_save_health_check_uses_memory_data_dir_hook_errors(
        self, tmp_path, monkeypatch
    ):
        import sqlite3
        import background.auto_save as auto_save

        data_dir = tmp_path / "health_data"
        sessions_dir = data_dir / "sessions"
        sessions_dir.mkdir(parents=True, exist_ok=True)
        err_log = data_dir / "hook-errors.jsonl"
        err_log.write_text('{"ts":1,"error":"e1"}\n{"ts":2,"error":"e2"}\n')
        db_path = data_dir / "memory.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE IF NOT EXISTS t (id INTEGER PRIMARY KEY)")
        conn.commit()
        conn.close()

        monkeypatch.setenv("MEMORY_DATA_DIR", str(data_dir))
        monkeypatch.setattr(auto_save, "GLOBAL_MEM_DIR", auto_save._IMPORT_GLOBAL_MEM_DIR)
        monkeypatch.setattr(auto_save, "_get_sessions_dir", lambda: sessions_dir)
        monkeypatch.setattr(auto_save, "get_db_path", lambda: db_path)

        assert auto_save._resolve_hook_errors_log() == err_log
        report = auto_save.health_check()
        assert report["hook_failure_count"] == 2
        assert report["db_writable"] is True

    def test_resolve_hook_errors_log_falls_back_to_dynamic_global_memory_dir(
        self, tmp_path, monkeypatch
    ):
        import background.auto_save as auto_save

        home = tmp_path / "dyn_home"
        monkeypatch.delenv("MEMORY_DATA_DIR", raising=False)
        monkeypatch.delenv("GLOBAL_MEM_DIR", raising=False)
        monkeypatch.setenv("MEMORY_HOME", str(home))
        monkeypatch.setattr(auto_save, "GLOBAL_MEM_DIR", auto_save._IMPORT_GLOBAL_MEM_DIR)

        assert auto_save._resolve_hook_errors_log() == home / "data" / "hook-errors.jsonl"


class TestProdWriteGuard:
    def test_guard_blocks_write_and_append_to_live_prod_data(self):
        prod_file = LIVE_PROD_DATA_DIR / "hook-errors.jsonl"
        with pytest.raises(RuntimeError, match="CW-R1-T8"):
            open(prod_file, "a")
        with pytest.raises(RuntimeError, match="CW-R1-T8"):
            prod_file.open("w")

    def test_guard_blocks_write_through_neutral_symlinks_and_os_ops(self, tmp_path):
        neutral_dir = tmp_path / "neutral_link"
        neutral_dir.symlink_to(LIVE_PROD_DATA_DIR)
        src_file = tmp_path / "src.tmp"
        src_file.write_text("ok")

        # Both .jsonl and non-.jsonl names through a neutral symlink must fail.
        for name in ("hook-errors.jsonl", "config_drift_audit.jsonl.1", "hooks.log"):
            with pytest.raises(RuntimeError, match="CW-R1-T8"):
                open(neutral_dir / name, "a")
            with pytest.raises(RuntimeError, match="CW-R1-T8"):
                (neutral_dir / name).open("w")

        # Direct file symlink with a neutral name targeting a non-.jsonl file.
        neutral_file = tmp_path / "innocent.log"
        neutral_file.symlink_to(LIVE_PROD_DATA_DIR / "notes.log")
        with pytest.raises(RuntimeError, match="CW-R1-T8"):
            open(neutral_file, "w")

        # os.open write flags and destructive os operations through neutral symlink.
        for flags in (
            os.O_WRONLY | os.O_CREAT,
            os.O_RDWR | os.O_CREAT,
            os.O_WRONLY | os.O_TRUNC,
            os.O_WRONLY | os.O_APPEND,
        ):
            with pytest.raises(RuntimeError, match="CW-R1-T8"):
                os.open(str(neutral_dir / "raw.log"), flags)

        with pytest.raises(RuntimeError, match="CW-R1-T8"):
            os.unlink(neutral_dir / "hook-errors.jsonl")
        with pytest.raises(RuntimeError, match="CW-R1-T8"):
            os.remove(neutral_dir / "hooks.log")
        with pytest.raises(RuntimeError, match="CW-R1-T8"):
            os.rename(src_file, neutral_dir / "moved.log")
        with pytest.raises(RuntimeError, match="CW-R1-T8"):
            os.replace(src_file, neutral_dir / "replaced.log")

        # Mixed-case APFS path must also be blocked on macOS, while sibling
        # prefixes like .../data2 must NOT match.
        if sys.platform == "darwin":
            mixed_case = (
                Path.home()
                / "Library"
                / "Application Support"
                / "agenticmemory"
                / "Data"
                / "hooks.log"
            )
            with pytest.raises(RuntimeError, match="CW-R1-T8"):
                open(mixed_case, "a")
            with pytest.raises(RuntimeError, match="CW-R1-T8"):
                os.open(str(mixed_case), os.O_WRONLY | os.O_CREAT)

        import conftest as _conftest

        assert not _conftest._is_prod_data_write_target(
            LIVE_PROD_DATA_DIR.parent / "data2" / "allowed.log"
        )
        assert _conftest._is_prod_data_write_target(
            _conftest._REPO_ROOT_RESOLVED / "memory" / "hook-errors.jsonl"
        )
        assert _conftest._is_prod_data_write_target(
            _conftest._REPO_ROOT_RESOLVED / "data" / "hooks.log"
        )

    def test_guard_allows_read_only_open_and_all_writers_leave_prod_untouched(
        self, tmp_path, monkeypatch
    ):
        targets = [
            LIVE_PROD_DATA_DIR / "hook-errors.jsonl",
            LIVE_PROD_DATA_DIR / "audit_sink_dead_letter.jsonl",
            LIVE_PROD_DATA_DIR / "config_drift_audit.jsonl",
        ]
        before = _stat_snapshot(targets)

        # Read-only open must remain allowed (if present).
        for t in targets:
            if t.exists():
                with open(t, "r", encoding="utf-8") as fh:
                    fh.read(1)

        data_dir = tmp_path / "all_writers"
        monkeypatch.delenv("MEMORY_DB_PATH", raising=False)
        monkeypatch.setenv("MEMORY_DATA_DIR", str(data_dir))
        monkeypatch.setenv("MEMORY_ASYNC_AUTOSAVE", "0")

        import background.auto_save as auto_save
        import background.tool_complete as tc
        from infra.audit_sink import record_dead_letter
        from infra.config_drift_audit import AuditEvent, append_audit_event

        record_dead_letter({"tool": "x"}, "err", "Sink")
        append_audit_event(
            AuditEvent(1.0, "test", "warn", "integrity", "F", "warn"),
            audit_path="memory/config_drift_audit.jsonl",
        )
        with patch.object(
            auto_save, "_tool_complete_inner", side_effect=RuntimeError("boom")
        ):
            res = tc.tool_complete("memory_save", '{"content":"x"}', "preview")

        assert res["saved"] is False
        assert "boom" in res["error"]
        assert (data_dir / "audit_sink_dead_letter.jsonl").exists()
        assert (data_dir / "config_drift_audit.jsonl").exists()
        assert (data_dir / "hook-errors.jsonl").exists()

        after = _stat_snapshot(targets)
        assert after == before


class TestDbResolversMemoryDataDirIsolation:
    def test_resolve_canonical_db_path_honors_only_memory_data_dir(
        self, tmp_path, monkeypatch
    ):
        from infra.config import resolve_canonical_db_path

        data_dir = tmp_path / "canonical_data"
        monkeypatch.delenv("MEMORY_DB_PATH", raising=False)
        monkeypatch.delenv("AGENTIC_MEMORY_BASE", raising=False)
        monkeypatch.delenv("GLOBAL_MEM_DIR", raising=False)
        monkeypatch.delenv("MEMORY_HOME", raising=False)
        monkeypatch.setenv("MEMORY_DATA_DIR", f"  {data_dir}  ")

        resolved = resolve_canonical_db_path()
        assert resolved == (data_dir / "memory.db").resolve()
        assert not resolved.is_relative_to(LIVE_PROD_DATA_DIR.resolve())

    def test_journal_reconciler_resolve_paths_honors_only_memory_data_dir(
        self, tmp_path, monkeypatch
    ):
        from background.journal_reconciler import _resolve_paths

        data_dir = tmp_path / "reconciler_data"
        data_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.delenv("MEMORY_DB_PATH", raising=False)
        monkeypatch.delenv("GLOBAL_MEM_DIR", raising=False)
        monkeypatch.delenv("MEMORY_HOME", raising=False)
        monkeypatch.setenv("MEMORY_DATA_DIR", str(data_dir))

        # Missing DB inside MEMORY_DATA_DIR must fail closed at data_dir, not leak to live prod.
        with pytest.raises(FileNotFoundError) as exc_info:
            _resolve_paths()
        assert str((data_dir / "memory.db").resolve()) in str(exc_info.value)
        assert str(LIVE_PROD_DATA_DIR) not in str(exc_info.value)

        # Existing DB inside MEMORY_DATA_DIR resolves cleanly inside MEMORY_DATA_DIR.
        (data_dir / "memory.db").touch()
        target_base, journal_path = _resolve_paths()
        assert target_base == data_dir.resolve()
        assert journal_path == data_dir.resolve() / "journal.db"
        assert not target_base.is_relative_to(LIVE_PROD_DATA_DIR.resolve())
