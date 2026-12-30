"""Cold-start latency, RSS, and lazy-import budget guard for memory_mcp (F-046 / P-020)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import statistics
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# Cold-start budget targets from docs/PERF_LEDGER.md.
# Split honestly between the bare PEP 562 import stub (`import memory_mcp`)
# and real MCP server readiness (`import memory_mcp; memory_mcp.mcp`).
STUB_IMPORT_MEDIAN_MS_BUDGET = 25.0
STUB_IMPORT_RSS_MB_BUDGET = 35.0
def _is_truthy_env(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


# Measured on feat/audit-p3-ssot-contracts after numpy deferral + full FP-001
# tool registration; headroom absorbs loaded CI hosts while catching real regressions.
SERVER_BOOT_MEDIAN_MS_BUDGET = (
    1500.0 if _is_truthy_env("CI") or _is_truthy_env("GITHUB_ACTIONS") else 600.0
)
SERVER_BOOT_RSS_MB_BUDGET = 120.0
FORBIDDEN_EAGER_MODULES = (
    "numpy",
    "torch",
    "transformers",
    "sentence_transformers",
    "mcp.server.fastmcp",
)

_RSS_HELPER = (
    "def _current_rss_mb():\n"
    "    if sys.platform.startswith('linux'):\n"
    "        try:\n"
    "            _vm_rss_kb = None\n"
    "            with open('/proc/self/status', 'r', encoding='utf-8') as _f:\n"
    "                for _line in _f:\n"
    "                    if _line.startswith('VmHWM:'):\n"
    "                        return int(_line.split()[1]) / 1024.0\n"
    "                    if _line.startswith('VmRSS:'):\n"
    "                        _vm_rss_kb = int(_line.split()[1])\n"
    "            if _vm_rss_kb is not None:\n"
    "                return _vm_rss_kb / 1024.0\n"
    "        except OSError:\n"
    "            pass\n"
    "    _rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss\n"
    "    return _rss / (1024 * 1024) if sys.platform == 'darwin' else _rss / 1024.0\n"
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


def test_memory_mcp_import_stub_latency_and_rss_budget() -> None:
    """Bare PEP 562 import of memory_mcp stays lightweight."""
    code = (
        "import json, resource, sys, time;\n"
        f"{_RSS_HELPER}"
        "t0 = time.perf_counter(); "
        "import memory_mcp; "
        "dt_ms = (time.perf_counter() - t0) * 1000.0; "
        "rss_mb = _current_rss_mb(); "
        "print(json.dumps({'ms': dt_ms, 'rss_mb': rss_mb, 'mods': len(sys.modules)}))"
    )
    _spawn_import_probe(code)
    samples = [_spawn_import_probe(code) for _ in range(5)]
    median_ms = statistics.median(s["ms"] for s in samples)
    median_rss_mb = statistics.median(s["rss_mb"] for s in samples)

    assert median_ms <= STUB_IMPORT_MEDIAN_MS_BUDGET, (
        f"memory_mcp import_stub median {median_ms:.2f} ms exceeds "
        f"{STUB_IMPORT_MEDIAN_MS_BUDGET:.1f} ms budget"
    )
    assert median_rss_mb <= STUB_IMPORT_RSS_MB_BUDGET, (
        f"memory_mcp import_stub median RSS {median_rss_mb:.2f} MB exceeds "
        f"{STUB_IMPORT_RSS_MB_BUDGET:.1f} MB budget"
    )


def test_memory_mcp_server_boot_latency_and_rss_budget() -> None:
    """Real MCP server boot (import memory_mcp; memory_mcp.mcp) stays within regression budget."""
    code = (
        "import json, resource, sys, time;\n"
        f"{_RSS_HELPER}"
        "t0 = time.perf_counter(); "
        "import memory_mcp; "
        "_ = memory_mcp.mcp; "
        "dt_ms = (time.perf_counter() - t0) * 1000.0; "
        "rss_mb = _current_rss_mb(); "
        "print(json.dumps({'ms': dt_ms, 'rss_mb': rss_mb, 'mods': len(sys.modules)}))"
    )
    _spawn_import_probe(code)
    samples = [_spawn_import_probe(code) for _ in range(5)]
    median_ms = statistics.median(s["ms"] for s in samples)
    median_rss_mb = statistics.median(s["rss_mb"] for s in samples)

    assert median_ms <= SERVER_BOOT_MEDIAN_MS_BUDGET, (
        f"memory_mcp server_boot median {median_ms:.2f} ms exceeds "
        f"{SERVER_BOOT_MEDIAN_MS_BUDGET:.1f} ms budget"
    )
    assert median_rss_mb <= SERVER_BOOT_RSS_MB_BUDGET, (
        f"memory_mcp server_boot median RSS {median_rss_mb:.2f} MB exceeds "
        f"{SERVER_BOOT_RSS_MB_BUDGET:.1f} MB budget"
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


def test_cli_server_main_registers_only_core_tools_and_configures_server(tmp_path: Path) -> None:
    """cli.server_main() must configure logging/rate-limits and strip all ADMIN/DEPRECATED tools."""
    fake_db = tmp_path / "memory" / "memory.db"
    fake_db.parent.mkdir(parents=True, exist_ok=True)
    fake_db.touch()
    code = (
        "import asyncio, json\n"
        "from pathlib import Path\n"
        "import config\n"
        f"config.GLOBAL_SCRIPTS_DIR = Path({str(tmp_path)!r})\n"
        "import infra.sync_server as ss\n"
        "ss.start_server_from_config = lambda *_a, **_kw: None\n"
        "from mcp_surface.mcp_instance import mcp as _inst\n"
        "captured = {}\n"
        "def _fake_run(self=None):\n"
        "    captured['called'] = True\n"
        "type(_inst).run = _fake_run\n"
        "import cli, memory_mcp, tool_registry\n"
        "cli.server_main()\n"
        "tools = asyncio.run(_inst.list_tools())\n"
        "names = {t.name for t in tools}\n"
        "core = set(tool_registry.CORE_TOOLS)\n"
        "admin = set(tool_registry.ADMIN_TOOLS)\n"
        "deprecated = set(tool_registry.DEPRECATED)\n"
        "print(json.dumps({\n"
        "    'run_called': captured.get('called', False),\n"
        "    'configured': memory_mcp._configured,\n"
        "    'tools_registered': memory_mcp._tools_registered,\n"
        "    'count': len(names),\n"
        "    'missing_core': sorted(core - names),\n"
        "    'leaked_admin': sorted(names & admin),\n"
        "    'leaked_deprecated': sorted(names & deprecated),\n"
        "    'has_rate_limit_export': hasattr(memory_mcp, 'configure_rate_limits'),\n"
        "}))\n"
    )
    probe = _spawn_import_probe(code)
    assert probe["run_called"] is True
    assert probe["configured"] is True
    assert probe["tools_registered"] is True
    assert probe["has_rate_limit_export"] is True
    assert probe["missing_core"] == [], f"Missing CORE tools: {probe['missing_core']}"
    assert probe["leaked_admin"] == [], (
        f"ADMIN tools leaked via cli.server_main: {probe['leaked_admin']}"
    )
    assert probe["leaked_deprecated"] == [], (
        f"DEPRECATED tools leaked via cli.server_main: {probe['leaked_deprecated']}"
    )
    assert probe["count"] == 19, f"Expected 19 CORE tools, got {probe['count']}"


def test_post_boot_admin_module_imports_do_not_leak_tools() -> None:
    """Accessing lazy ADMIN exports post-boot must not leak tools onto memory_mcp.mcp."""
    code = (
        "import asyncio, importlib, json, sys, memory_mcp, tool_registry; "
        "mcp_obj = memory_mcp.mcp; "
        "pre_loaded = {"
        "'mcp_summarization': 'mcp_surface.mcp_summarization' in sys.modules, "
        "'mcp_retention': 'mcp_surface.mcp_retention' in sys.modules, "
        "'mcp_audit': 'mcp_surface.mcp_audit' in sys.modules, "
        "'mcp_memory': 'mcp_surface.mcp_memory' in sys.modules, "
        "'mcp_search': 'mcp_surface.mcp_search' in sys.modules, "
        "'mcp_rebuild': 'mcp_surface.mcp_rebuild' in sys.modules"
        "}; "
        "importlib.import_module('mcp_surface.mcp_summarization'); "
        "importlib.import_module('mcp_surface.mcp_retention'); "
        "_ = memory_mcp.memory_summarize; "
        "_ = memory_mcp.memory_adaptive_retention; "
        "tools = asyncio.run(mcp_obj.list_tools()); "
        "names = {t.name for t in tools}; "
        "admin = set(tool_registry.ADMIN_TOOLS); "
        "deprecated = set(tool_registry.DEPRECATED); "
        "print(json.dumps({"
        "'pre_loaded': pre_loaded, "
        "'count': len(names), "
        "'leaked_admin': sorted(names & admin), "
        "'leaked_deprecated': sorted(names & deprecated)"
        "}))"
    )
    probe = _spawn_import_probe(code)
    assert all(probe["pre_loaded"].values()), (
        f"Tool modules missing before strip: {probe['pre_loaded']}"
    )
    assert probe["leaked_admin"] == [], (
        f"ADMIN tools leaked post-boot: {probe['leaked_admin']}"
    )
    assert probe["leaked_deprecated"] == [], (
        f"DEPRECATED tools leaked post-boot: {probe['leaked_deprecated']}"
    )
    assert probe["count"] == 19, f"Expected 19 CORE tools, got {probe['count']}"


def test_scoring_get_numpy_respects_has_numpy_false() -> None:
    """_get_numpy() must return None when HAS_NUMPY is False even after caching numpy."""
    probe = _spawn_import_probe(
        "import json, search.scoring as sc; "
        "first = sc._get_numpy(); "
        "sc.HAS_NUMPY = False; "
        "second = sc._get_numpy(); "
        "print(json.dumps({'first_is_none': first is None, 'second_is_none': second is None}))"
    )
    assert probe["second_is_none"] is True, (
        "_get_numpy() ignored HAS_NUMPY=False and returned cached numpy module"
    )
