"""Integration tests for memory search performance and phrase relaxation."""

import time
import pytest

from search.orchestrator import search_memories
from agentic_memory.client import MemoryClient


@pytest.fixture
def memory_db_path(tmp_path):
    seeded_db = tmp_path / "memory.db"
    from eval._fixtures import bootstrap_temp_db_clean
    bootstrap_temp_db_clean(seeded_db)
    from save.pipeline import save_memory, SaveRequest
    save_memory(SaveRequest(category="lessons", title_slug="agentic-memory-ide", content="Agentic Memory IDE search and tools", db_path=seeded_db))
    return seeded_db


def test_light_hybrid_search_perf(memory_db_path):
    """Light hybrid search (mode=hybrid, light=True) finds matching memories."""
    res = search_memories(memory_db_path, "Agentic Memory IDE", limit=5, mode="hybrid", light=True)
    assert res["count"] > 0, "Light hybrid search should find matching memories"


def test_fts_fast_path_perf(memory_db_path):
    """FTS fast path search (mode=fts) finds matching memories."""
    res = search_memories(memory_db_path, "Agentic Memory IDE", limit=5, mode="fts")
    assert res["count"] > 0, "FTS fast path should find matching memories"


def test_memory_client_light_parameter(memory_db_path):
    """MemoryClient.search(..., light=True) should accept light parameter cleanly."""
    mc = MemoryClient(db_path=memory_db_path)
    res = mc.search("Agentic Memory IDE", limit=5, light=True)
    assert len(res) > 0
