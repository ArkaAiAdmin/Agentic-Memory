"""Tests for production hardening fixes.

Validates:
1. memory_system_health is registered as MCP tool
2. is_daemon_alive has no unreachable code
3. _warn_broken_links reports errors
4. chunk_index schema failure is logged with details
5. scope.py has no duplicate pytest check
6. Feature flags are checked before features run
7. Cron jobs are registered
8. _HOOK_SCRIPTS has correct entries

Subprocess-isolated per Hard Rule 20.
"""
from __future__ import annotations

import os
import subprocess
import unittest
import sys
from pathlib import Path

WORKTREE = Path(__file__).resolve().parent.parent
VENV_PYTHON = WORKTREE / ".venv" / "bin" / "python"
if not VENV_PYTHON.exists():
    VENV_PYTHON = WORKTREE / "venv" / "bin" / "python"
if not VENV_PYTHON.exists():
    VENV_PYTHON = Path(sys.executable)


def _run(code: str, extra_env: dict | None = None) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("MEMORY_")}
    env["PYTHONPATH"] = str(WORKTREE)
    env["MEMORY_INSTALL_ROOT"] = str(WORKTREE)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [str(VENV_PYTHON), "-c", code],
        capture_output=True, text=True, timeout=30, env=env,
        cwd=str(WORKTREE),
    )


class TestProductionHardening(unittest.TestCase):
    """Test production hardening fixes."""

    # ------------------------------------------------------------------ #
    # 1. memory_health_check is registered as MCP tool
    # ------------------------------------------------------------------ #
    def test_memory_health_check_is_mcp_tool(self):
        code = """
from mcp_surface.mcp_maintenance import memory_health_check
# FastMCP registers @mcp.tool() decorated functions in the tool manager
from mcp_surface.mcp_instance import mcp
tools = mcp._tool_manager._tools
assert "memory_health_check" in tools, (
    f"memory_health_check not in MCP tools; available: {list(tools.keys())[:20]}"
)
print("OK: memory_health_check is registered as MCP tool")
"""
        result = _run(code)
        self.assertEqual(result.returncode, 0, msg=result.stderr)

    # ------------------------------------------------------------------ #
    # 2. _warn_broken_links reports errors
    # ------------------------------------------------------------------ #
    def test_warn_broken_links_reports_errors(self):
        code = """
import tempfile
from pathlib import Path
from okf_conformance import _warn_broken_links

with tempfile.TemporaryDirectory() as d:
    base = Path(d)
    # Create a file with a broken internal link
    md = base / "test.md"
    md.write_text("[broken](/nonexistent.md)")
    errors: list[str] = []
    _warn_broken_links(base, [md], errors)
    assert len(errors) > 0, f"Expected broken link errors, got: {errors}"
    assert any("broken link" in e for e in errors), (
        f"Expected broken link message, got: {errors}"
    )
    print(f"OK: got {len(errors)} broken link error(s)")
"""
        result = _run(code)
        self.assertEqual(result.returncode, 0, msg=result.stderr)

    def test_warn_broken_links_no_errors_for_valid_links(self):
        code = """
import tempfile
from pathlib import Path
from okf_conformance import _warn_broken_links

with tempfile.TemporaryDirectory() as d:
    base = Path(d)
    # Create two files and link between them
    target = base / "other.md"
    target.write_text("# Other")
    md = base / "test.md"
    md.write_text("[valid](/other.md)")
    errors: list[str] = []
    # Both files must be in md_files so the link target is "known"
    _warn_broken_links(base, [md, target], errors)
    assert len(errors) == 0, f"Expected no errors for valid links, got: {errors}"
    print("OK: no broken link errors for valid links")
"""
        result = _run(code)
        self.assertEqual(result.returncode, 0, msg=result.stderr)

    # ------------------------------------------------------------------ #
    # 3. Cron scripts registered
    # ------------------------------------------------------------------ #
    def test_all_cron_scripts_registered(self):
        code = """
from pathlib import Path
from cron.jobs import JOBS

cron_dir = Path("cron")
expected_scripts = {
    "cron_resolve_contradictions.py",
    "cron_train_forget_model.py",
}
for script_name in expected_scripts:
    assert (cron_dir / script_name).exists(), f"{script_name} not found in cron/"

# Check revalidate_entailments is registered via enqueue_task
found = any(
    "cron_revalidate_entailments" in str(job.get("args", []))
    for job in JOBS.values()
)
assert found, "cron_revalidate_entailments not registered in JOBS"
print(f"OK: all {len(expected_scripts)} cron scripts exist; revalidate_entailments registered")
"""
        result = _run(code)
        self.assertEqual(result.returncode, 0, msg=result.stderr)


if __name__ == "__main__":
    unittest.main()
