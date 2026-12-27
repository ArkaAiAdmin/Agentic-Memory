"""Tests for integrations.langchain.tool — _format_as_llm_readable + schema."""

from __future__ import annotations

import unittest

import pytest

try:
    from langchain_core.tools import StructuredTool  # noqa: F401
    from agentic_memory.integrations.langchain.tool import (
        _format_as_llm_readable,
        SearchMemoryInput,
        SaveMemoryInput,
        search_tool,
        save_tool,
    )

    HAS_LANGCHAIN = True
except ImportError:
    HAS_LANGCHAIN = False

pytestmark = pytest.mark.skipif(
    not HAS_LANGCHAIN,
    reason="langchain-core not installed — pip install agentic-memory[langchain]",
)


# ── Stubs ─────────────────────────────────────────────────────────────────────


class _FakeResult:
    def __init__(self, content, score=0.5, tags=None, category=""):
        self.content = content
        self.score = score
        self.tags = tags or []
        self.category = category


class _FakeSearchResults:
    def __init__(self, results, total=0, query="", synthesis=""):
        self.results = results
        self.total = total if total else len(results)
        self.query = query
        self.synthesis = synthesis


# ── Input schemas ─────────────────────────────────────────────────────────────


class TestSearchMemoryInput(unittest.TestCase):
    def test_limit_max(self):
        s = SearchMemoryInput(query="test", limit=50)
        assert s.limit == 50

    def test_limit_above_max_raises(self):
        with pytest.raises(Exception):
            SearchMemoryInput(query="test", limit=51)


if __name__ == "__main__":
    unittest.main()
