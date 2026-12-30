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

    def test_resolve_active_memory_dir_honors_memory_data_dir_over_cwd(
        self, tmp_path, monkeypatch
    ):
        from infra.infrastructure import resolve_active_memory_dir

        target = tmp_path / "isolated_data"
        monkeypatch.delenv("MEMORY_DB_PATH", raising=False)
        monkeypatch.setenv("MEMORY_DATA_DIR", str(target))
        # Even when CWD is the repo root, MEMORY_DATA_DIR must win when
        # MEMORY_DB_PATH is unset so hook-errors.jsonl never routes to prod.
        monkeypatch.chdir(Path(__file__).resolve().parent.parent)
        assert resolve_active_memory_dir() == target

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
        with patch.object(
            sink._session, "post", return_value=MagicMock(status_code=503)
        ):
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


class TestHookErrorsIsolation:
    def test_tool_complete_writes_hook_errors_to_memory_data_dir(
        self, tmp_path, monkeypatch
    ):
        import background.auto_save as auto_save
        import background.tool_complete as tc

        data_dir = tmp_path / "hook_data"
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
        rows = [json.loads(line) for line in err_log.read_text().splitlines() if line]
        assert len(rows) == 1
        assert "isolated boom" in rows[0]["error"]

    def test_auto_save_health_check_uses_memory_data_dir_hook_errors(
        self, tmp_path, monkeypatch
    ):
        import background.auto_save as auto_save

        data_dir = tmp_path / "health_data"
        data_dir.mkdir(parents=True, exist_ok=True)
        err_log = data_dir / "hook-errors.jsonl"
        err_log.write_text('{"ts":1,"error":"e1"}\n{"ts":2,"error":"e2"}\n')
        monkeypatch.setenv("MEMORY_DATA_DIR", str(data_dir))
        monkeypatch.setattr(auto_save, "GLOBAL_MEM_DIR", auto_save._IMPORT_GLOBAL_MEM_DIR)

        assert auto_save._resolve_hook_errors_log() == err_log


class TestProdWriteGuard:
    def test_guard_blocks_write_and_append_to_live_prod_data(self):
        prod_file = LIVE_PROD_DATA_DIR / "hook-errors.jsonl"
        with pytest.raises(RuntimeError, match="CW-R1-T8"):
            open(prod_file, "a")
        with pytest.raises(RuntimeError, match="CW-R1-T8"):
            prod_file.open("w")

    def test_guard_blocks_write_through_legacy_symlink_to_live_prod(self):
        legacy_link = LIVE_PROD_LEGACY_MEM_DIR / "hook-errors.jsonl"
        if not legacy_link.exists():
            pytest.skip("legacy symlink not present on this host")
        with pytest.raises(RuntimeError, match="CW-R1-T8"):
            open(legacy_link, "a")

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
