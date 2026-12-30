"""CW-R1-K1 tests: bounded memory_search formatting and fail-closed validation."""

from __future__ import annotations

import copy
import inspect
import json
import re
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from eval._fixtures import bootstrap_temp_db_clean
from infra.cache import _search_cache
from mcp_surface import mcp_search
from search.orchestrator import search_memories
from search.phases.postprocess import (
    DEFAULT_MAX_CONTENT_CHARS,
    DEFAULT_MAX_TOTAL_OUTPUT_CHARS,
    MAX_MAX_CONTENT_CHARS,
    MIN_MAX_CONTENT_CHARS,
    _format_search_results,
    _maybe_reformat_output,
    _normalize_max_content_chars,
)
from search.state import PipelineState
import tool_registry

_MARKER_RE = re.compile(r"\[\.\.\. truncated (\d+) chars(?:;[^\]]*)?\]")
_BIG_LEN = 516_689


def _make_row(note_id: str, content: object, *, summary: str | None = None) -> tuple:
    meta = json.dumps({"auto_summary": summary}) if summary else "{}"
    return (note_id, content, f"{note_id}.md", '["t"]', "2026-01-01T00:00:00Z", -1.0, 0.9, 0.5, 3, 0, None, meta)


def _extract_content_block(entry: str) -> str:
    return entry.split("    Content:\n    ", 1)[1]


class TestContractAndValidation:
    def test_signature_and_core_tools_preserved(self):
        assert "memory_search" in tool_registry.CORE_TOOLS
        sig = inspect.signature(mcp_search.memory_search)
        params = sig.parameters
        assert params["query"].default is inspect.Parameter.empty
        assert params["limit"].default == 5
        assert params["full_content"].default is False
        assert params["max_content_chars"].default is None

    @pytest.mark.parametrize("bad_fc", ["true", "1", "yes", 1, 2, [1], None, object()])
    def test_strict_full_content_validation(self, bad_fc):
        row = _make_row("n1", "A" * _BIG_LEN)
        with pytest.raises(ValueError, match="full_content must be a bool"):
            _format_search_results([row], "q", False, [{"id": "n1"}], {}, full_content=bad_fc)
        with patch.object(mcp_search, "search_memories") as mock_sm:
            resp = mcp_search.memory_search(query="q", full_content=bad_fc)
            assert resp.startswith("Error [INVALID_PARAMS]:")
            assert "full_content must be a bool" in resp
            mock_sm.assert_not_called()

    @pytest.mark.parametrize("bad_mcc", [True, False, "100", 12.5, [100], {"a": 1}])
    def test_invalid_max_content_chars_rejected(self, bad_mcc):
        row = _make_row("n1", "A" * _BIG_LEN)
        with pytest.raises(ValueError, match="max_content_chars must be an int"):
            _format_search_results([row], "q", False, [{"id": "n1"}], {}, max_content_chars=bad_mcc)
        with patch.object(mcp_search, "search_memories") as mock_sm:
            resp = mcp_search.memory_search(query="q", max_content_chars=bad_mcc)
            assert resp.startswith("Error [INVALID_PARAMS]:")
            assert "max_content_chars must be an int" in resp
            mock_sm.assert_not_called()

    @pytest.mark.parametrize(
        "raw,expected",
        [
            (None, DEFAULT_MAX_CONTENT_CHARS),
            (0, MIN_MAX_CONTENT_CHARS),
            (-1, MIN_MAX_CONTENT_CHARS),
            (-5000, MIN_MAX_CONTENT_CHARS),
            (10, MIN_MAX_CONTENT_CHARS),
            (500, 500),
            (999_999, MAX_MAX_CONTENT_CHARS),
        ],
    )
    def test_max_content_chars_clamping(self, raw, expected):
        assert _normalize_max_content_chars(raw) == expected


class TestFormatterBoundsAndSafety:
    def test_500kb_default_cap_and_full_content_oracle(self):
        body = "X" * _BIG_LEN
        assert len(body) > DEFAULT_MAX_CONTENT_CHARS
        assert len(body) > DEFAULT_MAX_TOTAL_OUTPUT_CHARS
        row = _make_row("big", body)
        items = [{"id": "big", "content": body, "tenant_id": "t1"}]
        backlinks = {"big": ["ref"]}
        items_before = copy.deepcopy(items)
        bl_before = copy.deepcopy(backlinks)

        lines = _format_search_results([row], "big", False, items, backlinks)
        joined = "\n\n".join(lines)
        block = _extract_content_block(lines[1])
        assert len(joined) <= DEFAULT_MAX_TOTAL_OUTPUT_CHARS
        assert len(block) <= DEFAULT_MAX_CONTENT_CHARS
        m = _MARKER_RE.search(block)
        assert m is not None
        assert "memory_note" in block and "full_content=True" in block
        prefix = block.split("\n    [... truncated", 1)[0]
        assert len(prefix) + int(m.group(1)) == len(body)
        assert items == items_before
        assert backlinks == bl_before

        full_lines = _format_search_results([row], "big", False, items, backlinks, full_content=True)
        assert _extract_content_block(full_lines[1]) == body

    def test_multi_hit_and_huge_query_respect_total_cap(self):
        rows = [_make_row(f"n{i}", f"H{i}-" + "Z" * _BIG_LEN) for i in range(10)]
        lines = _format_search_results(rows, "Q" * 12_000, True, [{"id": f"n{i}"} for i in range(10)], {})
        joined = "\n\n".join(lines)
        assert len(joined) <= DEFAULT_MAX_TOTAL_OUTPUT_CHARS

    def test_boundary_caps_0_negative_and_tiny_total(self):
        body = "B" * 5000
        row = _make_row("b", body)
        for bad_bound in (0, -1, -999, 12):
            lines = _format_search_results([row], "q", False, [{"id": "b"}], {}, max_content_chars=bad_bound)
            block = _extract_content_block(lines[1])
            assert len(block) <= MIN_MAX_CONTENT_CHARS
            m = _MARKER_RE.search(block)
            assert m is not None
            prefix = block.split("\n    [... truncated", 1)[0]
            assert len(prefix) + int(m.group(1)) == len(body)

        tiny_lines = _format_search_results([row], "q", False, [{"id": "b"}], {}, max_total_chars=64)
        assert len("\n\n".join(tiny_lines)) <= 64

    def test_empty_unicode_surrogate_nul_and_bytes(self):
        rows = [
            _make_row("empty", ""),
            _make_row("ws", "   \n\t  "),
            _make_row("uni", "😀日本語\ud800" * 1000),
            _make_row("nul", "ab\x00cd" * 1000, summary="sum\x00ok"),
            _make_row("bin", b"ok\xff\xfe" * 1000),
        ]
        lines = _format_search_results(rows, "q\x00", False, [{"id": r[0]} for r in rows], {})
        joined = "\n\n".join(lines)
        assert "\x00" not in joined
        assert len(joined) <= DEFAULT_MAX_TOTAL_OUTPUT_CHARS
        assert "[... truncated" not in _extract_content_block(lines[1])
        assert "[... truncated" not in _extract_content_block(lines[2])
        m_nul = _MARKER_RE.search(_extract_content_block(lines[4]))
        assert m_nul is not None
        nul_clean = ("ab\x00cd" * 1000).replace("\x00", "").strip()
        nul_prefix = _extract_content_block(lines[4]).split("\n    [... truncated", 1)[0]
        assert len(nul_prefix) + int(m_nul.group(1)) == len(nul_clean)

    def test_maybe_reformat_honors_state_caps(self):
        body = "M" * 4000
        state = PipelineState(
            db_path=Path("/tmp/unused.db"),
            query="q",
            limit=5,
            rerank=False,
            boost_pinned=True,
            recency_weight=0.1,
            include_invalid=True,
            hybrid=False,
            deep_rerank=False,
            safety_wiring=False,
            light=True,
            as_of=None,
            tenant_id="default",
            category="",
            shared_with_me=False,
            results_to_display=[_make_row("m1", body)],
            result_items=[{"id": "m1", "content": body}],
            full_content=False,
            max_content_chars=200,
            max_total_chars=800,
        )
        _maybe_reformat_output(state)
        assert len(_extract_content_block(state.output[1])) <= 200
        state.full_content = True
        _maybe_reformat_output(state)
        assert _extract_content_block(state.output[1]) == body


class TestOrchestratorAndMcpCacheIsolation:
    def test_search_memories_cache_isolation_and_no_mutation(self, tmp_path):
        import sqlite3

        db_path = tmp_path / "memory.db"
        bootstrap_temp_db_clean(db_path)
        body = "uniquetoken " + ("K" * _BIG_LEN)
        # Insert directly to mirror legacy/live 500 KB rows (save_memory enforces 48 KB on new writes).
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                "INSERT INTO memories (id, content, source_file, tags, created_at, updated_at, "
                "observed_at, fitness_score, importance, pinned, tenant_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "lessons/huge-note",
                    body,
                    "lessons/huge-note.md",
                    '["t"]',
                    "2026-01-01T00:00:00Z",
                    "2026-01-01T00:00:00Z",
                    "2026-01-01T00:00:00Z",
                    0.8,
                    3,
                    0,
                    "default",
                ),
            )
            conn.commit()
        finally:
            conn.close()
        _search_cache.clear()

        capped = search_memories(db_path, "uniquetoken", limit=5, include_global=False, hybrid=False, rerank=False)
        assert len(capped["output"]) <= DEFAULT_MAX_TOTAL_OUTPUT_CHARS
        assert "[... truncated" in capped["output"]
        assert capped["results"][0]["content"] == body

        # Mutate returned dict and verify cached copy stays intact.
        capped["results"][0]["content"] = "MUTATED"
        cached_hit = search_memories(db_path, "uniquetoken", limit=5, include_global=False, hybrid=False, rerank=False)
        assert cached_hit["results"][0]["content"] == body

        # full_content=True must not be poisoned by capped cache entry, and vice versa.
        full = search_memories(
            db_path, "uniquetoken", limit=5, include_global=False, hybrid=False, rerank=False, full_content=True
        )
        assert len(full["output"]) > _BIG_LEN
        assert body in full["output"]

        capped_after_full = search_memories(
            db_path, "uniquetoken", limit=5, include_global=False, hybrid=False, rerank=False, full_content=False
        )
        assert len(capped_after_full["output"]) <= DEFAULT_MAX_TOTAL_OUTPUT_CHARS
        assert "[... truncated" in capped_after_full["output"]

    def test_mcp_search_caps_merged_local_and_global(self, tmp_path, monkeypatch):
        local_dir = tmp_path / "local"
        global_dir = tmp_path / "global"
        local_dir.mkdir()
        global_dir.mkdir()
        (local_dir / "memory.db").touch()
        (global_dir / "memory.db").touch()
        monkeypatch.setenv("GLOBAL_MEM_DIR", str(global_dir))
        monkeypatch.setattr(mcp_search, "_resolve_memory_dir", lambda: local_dir)

        def _fake_search(db_p, *args, **kwargs):
            fc = kwargs.get("full_content", False)
            out = ("L" if "local" in str(db_p) else "G") * (20_000 if fc else 5_000)
            return {"results": [{"id": str(db_p)}], "count": 1, "output": out, "raw_results": []}

        monkeypatch.setattr(mcp_search, "search_memories", _fake_search)
        monkeypatch.setattr(mcp_search, "_bb2_record_turn", lambda *a, **kw: None)
        monkeypatch.setattr(mcp_search, "_record_spaced_repetition", lambda *a, **kw: None)

        merged_capped = mcp_search.memory_search(query="test", include_global=True)
        assert len(merged_capped) <= DEFAULT_MAX_TOTAL_OUTPUT_CHARS
        assert "[... truncated" in merged_capped

        merged_full = mcp_search.memory_search(query="test", include_global=True, full_content=True)
        assert len(merged_full) > 40_000
