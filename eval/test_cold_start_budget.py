"""Cold-start latency, RSS, and lazy-import budget guard for memory_mcp (F-046 / P-020)."""

from __future__ import annotations

import json
import subprocess
import sys
import statistics
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# Cold-start budget targets from docs/PERF_LEDGER.md (with modest CI headroom
# on wall-clock latency for shared/loaded hosts while keeping heavy modules
# strictly out of the eager import graph).
COLD_START_MEDIAN_MS_BUDGET = 200.0
COLD_START_RSS_MB_BUDGET = 35.0
FORBIDDEN_EAGER_MODULES = (
    "numpy",
    "torch",
    "transformers",
    "sentence_transformers",
    "mcp.server.fastmcp",
)


def _spawn_import_probe(code: str) -> dict:
    out = subprocess.check_output(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        text=True,
        timeout=30,
    )
    return json.loads(out.strip().splitlines()[-1])


def test_memory_mcp_does_not_eagerly_import_heavy_modules() -> None:
    """Importing memory_mcp must not pull in numpy, ML stacks, or FastMCP."""
    probe = _spawn_import_probe(
        "import json, sys, memory_mcp; "
        f"forbidden = {FORBIDDEN_EAGER_MODULES!r}; "
        "loaded = [m for m in forbidden if m in sys.modules]; "
        "print(json.dumps({'loaded': loaded, 'module_count': len(sys.modules)}))"
    )
    assert probe["loaded"] == [], (
        f"memory_mcp eagerly imported heavy modules: {probe['loaded']}"
    )


def test_memory_mcp_cold_start_latency_and_rss_budget() -> None:
    """Fresh subprocess import of memory_mcp stays within latency and RSS budgets."""
    code = (
        "import json, resource, time; "
        "t0 = time.perf_counter(); "
        "import memory_mcp; "
        "dt_ms = (time.perf_counter() - t0) * 1000.0; "
        "rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss; "
        # macOS reports ru_maxrss in bytes; Linux reports KiB.
        "import sys; "
        "rss_mb = rss / (1024 * 1024) if sys.platform == 'darwin' else rss / 1024; "
        "print(json.dumps({'ms': dt_ms, 'rss_mb': rss_mb, 'mods': len(sys.modules)}))"
    )
    # 1 warmup to prime OS page cache, then 5 timed samples.
    _spawn_import_probe(code)
    samples = [_spawn_import_probe(code) for _ in range(5)]
    median_ms = statistics.median(s["ms"] for s in samples)
    median_rss_mb = statistics.median(s["rss_mb"] for s in samples)

    assert median_ms <= COLD_START_MEDIAN_MS_BUDGET, (
        f"memory_mcp cold-start median {median_ms:.2f} ms exceeds "
        f"{COLD_START_MEDIAN_MS_BUDGET:.1f} ms budget"
    )
    assert median_rss_mb <= COLD_START_RSS_MB_BUDGET, (
        f"memory_mcp cold-start median RSS {median_rss_mb:.2f} MB exceeds "
        f"{COLD_START_RSS_MB_BUDGET:.1f} MB budget"
    )


def test_memory_mcp_lazy_exports_preserve_identity_and_core_tools() -> None:
    """Lazy attribute resolution preserves object identity and FP-001 19 CORE tools."""
    probe = _spawn_import_probe(
        "import asyncio, json, memory_mcp, search_pipeline, save_pipeline, tool_registry; "
        "assert memory_mcp.search_memories is search_pipeline.search_memories; "
        "assert memory_mcp.save_memory is save_pipeline.save_memory; "
        "mcp_obj = memory_mcp.mcp; "
        "tools = asyncio.run(mcp_obj.list_tools()); "
        "names = {t.name for t in tools}; "
        "core = set(tool_registry.CORE_TOOLS); "
        "admin = set(tool_registry.ADMIN_TOOLS); "
        "deprecated = set(tool_registry.DEPRECATED); "
        "print(json.dumps({"
        "'count': len(names), "
        "'missing_core': sorted(core - names), "
        "'leaked_admin': sorted(names & admin), "
        "'leaked_deprecated': sorted(names & deprecated)"
        "}))"
    )
    assert probe["missing_core"] == [], f"Missing CORE tools: {probe['missing_core']}"
    assert probe["leaked_admin"] == [], f"ADMIN tools leaked onto MCP surface: {probe['leaked_admin']}"
    assert probe["leaked_deprecated"] == [], (
        f"DEPRECATED tools leaked onto MCP surface: {probe['leaked_deprecated']}"
    )
    assert probe["count"] == 19, f"Expected 19 CORE tools, got {probe['count']}"
