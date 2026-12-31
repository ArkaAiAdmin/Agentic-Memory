"""Tests for integrations.crewai.tool (AgenticMemorySearchTool + SaveTool)."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentic_memory.integrations.crewai.tool import (
    AgenticMemorySaveInput,
    AgenticMemorySaveTool,
    AgenticMemorySearchInput,
    AgenticMemorySearchTool,
)

def _fresh_db(name: str) -> Path:
    return Path(tempfile.mkdtemp(prefix=f"crewai_{name}_")) / "memory.db"


class TestAgenticMemorySearchTool(unittest.TestCase):
    def test_name(self):
        assert AgenticMemorySearchTool.name == "agentic_memory_search"

    def test_run_returns_string(self):
        db = _fresh_db("search")
        with mock.patch.dict(
            os.environ,
            {"MEMORY_DB_PATH": str(db), "AGENTIC_MEMORY_DB_PATH": str(db)},
        ):
            from agentic_memory import MemoryClient

            mc = MemoryClient(db_path=str(db))
            mc.save("CrewAI test memory", tags=["crew"], category="sdk")

            t = AgenticMemorySearchTool(db_path=str(db))
            result = t._run("CrewAI test")
            assert isinstance(result, str)
            assert "CrewAI test memory" in result

    def test_run_no_results(self):
        db = _fresh_db("search_empty")
        with mock.patch.dict(
            os.environ,
            {"MEMORY_DB_PATH": str(db), "AGENTIC_MEMORY_DB_PATH": str(db)},
        ):
            t = AgenticMemorySearchTool(db_path=str(db))
            result = t._run("nothing_here_zzz")
            assert "[memory search: 0 results" in result


class TestAgenticMemorySaveTool(unittest.TestCase):
    def test_name(self):
        assert AgenticMemorySaveTool.name == "agentic_memory_save"

    def test_run_returns_note_id(self):
        db = _fresh_db("save")
        with mock.patch.dict(
            os.environ,
            {"MEMORY_DB_PATH": str(db), "AGENTIC_MEMORY_DB_PATH": str(db)},
        ):
            t = AgenticMemorySaveTool(db_path=str(db))
            result = t._run("Save this fact", tags=["fact"], category="decisions")
            assert isinstance(result, str)
            assert "Saved as sdk/" in result or "/" in result


class TestInputSchemas(unittest.TestCase):
    def test_search_input_default_limit(self):
        s = AgenticMemorySearchInput(query="test")
        assert s.limit == 5

    def test_save_input_defaults(self):
        s = AgenticMemorySaveInput(content="x")
        assert s.category == "sdk"
        assert s.tags == []


if __name__ == "__main__":
    unittest.main()
