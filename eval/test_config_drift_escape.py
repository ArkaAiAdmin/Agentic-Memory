"""Tests for infra/config_drift_escape.py — time-bounded escape hatch.

Subprocess-isolated per Hard Rule 20. Each test runs as a subprocess
so the conftest autouse fixture doesn't trigger the config deadlock.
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


def _run(code: str) -> subprocess.CompletedProcess:
    import tempfile
    import shutil
    tmp_root = tempfile.mkdtemp()
    env = {k: v for k, v in os.environ.items() if not k.startswith("MEMORY_")}
    env["PYTHONPATH"] = str(WORKTREE)
    env["MEMORY_INSTALL_ROOT"] = tmp_root
    try:
        return subprocess.run(
            [str(VENV_PYTHON), "-c", code],
            capture_output=True, text=True, timeout=30, env=env,
            cwd=str(WORKTREE),
        )
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


SETUP = """
import os, sys
sys.path.insert(0, {WORKTREE!r})
from unittest.mock import patch
from infra.config_drift_escape import register_escape_hatch, reset_escape_hatch

class _MockPolicy:
    escape_hatch_enabled = True
    escape_hatch_max_secs = 14400
    escape_hatch_audit_every_secs = 60
    scope = "test"
    audit_path = "/tmp/test_drift_audit.jsonl"
    def policy_hash(self):
        return "testhash"

reset_escape_hatch()
""".format(WORKTREE=str(WORKTREE))


class TestConfigDriftEscape(unittest.TestCase):
    """Exercises the escape hatch lifecycle via subprocess isolation."""

    # ------------------------------------------------------------------
    # Test 1: Valid hatch parses and is active
    # ------------------------------------------------------------------

    def test_valid_hatch(self) -> None:
        code = SETUP + """
with patch("infra.config_drift_escape.time.time", return_value=1000.0):
    policy = _MockPolicy()
    hatch = register_escape_hatch(policy, env_value="ignore-integrity;reason;op;300;60")
assert hatch is not None, "Expected non-None hatch"
assert hatch.scope == "ignore-integrity", f"scope={hatch.scope!r}"
assert hatch.reason == "reason", f"reason={hatch.reason!r}"
assert hatch.operator_id == "op", f"operator_id={hatch.operator_id!r}"
assert hatch.duration_secs == 300, f"duration={hatch.duration_secs}"
assert hatch.issued_at == 1000.0, f"issued_at={hatch.issued_at}"
assert hatch.is_active(now=1000.0) is True
print("OK: valid_hatch")
"""
        result = _run(code)
        self.assertEqual(result.returncode, 0, msg=result.stderr)

    # ------------------------------------------------------------------
    # Test 2: Empty reason -> rejected, None
    # ------------------------------------------------------------------

    def test_empty_reason(self) -> None:
        code = SETUP + """
with patch("infra.config_drift_escape.time.time", return_value=1000.0):
    policy = _MockPolicy()
    hatch = register_escape_hatch(policy, env_value="ignore-integrity;;op;300;60")
assert hatch is None, f"Expected None, got {hatch}"
print("OK: empty_reason")
"""
        result = _run(code)
        self.assertEqual(result.returncode, 0, msg=result.stderr)

    # ------------------------------------------------------------------
    # Test 3: Empty operator -> rejected, None
    # ------------------------------------------------------------------

    def test_empty_operator(self) -> None:
        code = SETUP + """
with patch("infra.config_drift_escape.time.time", return_value=1000.0):
    policy = _MockPolicy()
    hatch = register_escape_hatch(policy, env_value="ignore-integrity;reason;;300;60")
assert hatch is None, f"Expected None, got {hatch}"
print("OK: empty_operator")
"""
        result = _run(code)
        self.assertEqual(result.returncode, 0, msg=result.stderr)

    # ------------------------------------------------------------------
    # Test 4: Duration > max -> clamped to max
    # ------------------------------------------------------------------

    def test_duration_clamping(self) -> None:
        code = SETUP + """
with patch("infra.config_drift_escape.time.time", return_value=1000.0):
    policy = _MockPolicy()
    hatch = register_escape_hatch(policy, env_value="ignore-integrity;reason;op;99999;60")
assert hatch is not None, "Expected non-None hatch"
assert hatch.duration_secs == policy.escape_hatch_max_secs, \
    f"duration={hatch.duration_secs} != max={policy.escape_hatch_max_secs}"
assert hatch.max_duration_secs == policy.escape_hatch_max_secs
print("OK: duration_clamping")
"""
        result = _run(code)
        self.assertEqual(result.returncode, 0, msg=result.stderr)

    # ------------------------------------------------------------------
    # Test 5: Reaffirm < 30s -> clamped to 30
    # ------------------------------------------------------------------

    def test_reaffirm_clamping(self) -> None:
        code = SETUP + """
with patch("infra.config_drift_escape.time.time", return_value=1000.0):
    policy = _MockPolicy()
    hatch = register_escape_hatch(policy, env_value="ignore-integrity;reason;op;300;5")
assert hatch is not None, "Expected non-None hatch"
assert hatch.affirmation_interval_secs == 30, \
    f"affirmation_interval={hatch.affirmation_interval_secs}"
print("OK: reaffirm_clamping")
"""
        result = _run(code)
        self.assertEqual(result.returncode, 0, msg=result.stderr)

    # ------------------------------------------------------------------
    # Test 6: Hatch expiry - active_escape_hatch pins issued_at and expires
    # ------------------------------------------------------------------

    def test_hatch_expiry(self) -> None:
        code = SETUP + """
from infra.config_drift_escape import active_escape_hatch
policy = _MockPolicy()
os.environ["MEMORY_ESCAPE_HATCH"] = "ignore-integrity;reason;op;300;60"
t0 = 1000.0
with patch("infra.config_drift_escape.time.time", return_value=t0):
    h0 = active_escape_hatch(policy=policy)
assert h0 is not None, "Expected non-None hatch at t0"
assert h0.issued_at == t0, f"expected issued_at={t0}, got {h0.issued_at}"
assert h0.is_active(now=t0) is True, "should be active at t0"

# Repeated call mid-window must NOT refresh issued_at.
with patch("infra.config_drift_escape.time.time", return_value=t0 + 31.0):
    h1 = active_escape_hatch(policy=policy)
assert h1 is not None, "Expected non-None hatch at t0+31"
assert h1.issued_at == t0, f"issued_at reset! expected {t0}, got {h1.issued_at}"
assert h1.age_secs(now=t0 + 31.0) == 31

# Past TTL, active_escape_hatch must expire fail-closed and stay None.
with patch("infra.config_drift_escape.time.time", return_value=t0 + 301.0):
    h2 = active_escape_hatch(policy=policy)
assert h2 is None, f"Expected None at t0+301 (fail-closed expiry), got {h2}"
assert h0.is_active(now=t0 + 301.0) is False, "should NOT be active at t0+301"

# Subsequent call with unchanged env must NOT re-arm an expired hatch.
with patch("infra.config_drift_escape.time.time", return_value=t0 + 400.0):
    assert active_escape_hatch(policy=policy) is None
print("OK: hatch_expiry")
"""
        result = _run(code)
        self.assertEqual(result.returncode, 0, msg=result.stderr)

    # ------------------------------------------------------------------
    # Test 7: Unknown scope -> rejected, None
    # ------------------------------------------------------------------

    def test_unknown_scope(self) -> None:
        code = SETUP + """
with patch("infra.config_drift_escape.time.time", return_value=1000.0):
    policy = _MockPolicy()
    hatch = register_escape_hatch(policy, env_value="ignore-unknown;reason;op;300;60")
assert hatch is None, f"Expected None, got {hatch}"
print("OK: unknown_scope")
"""
        result = _run(code)
        self.assertEqual(result.returncode, 0, msg=result.stderr)
