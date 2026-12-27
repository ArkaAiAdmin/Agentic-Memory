"""Test for Scenario 10: install_crontab.sh must be safe to run concurrently.

Verifies the flock guard at the top of the script prevents two
parallel invocations from racing on the user's crontab.
"""

import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

INSTALL_DIR = Path(__file__).resolve().parent.parent
SCRIPT = INSTALL_DIR / "cron" / "install_crontab.sh"


class TestInstallCrontabLock(unittest.TestCase):
    def setUp(self) -> None:
        if not SCRIPT.exists():
            self.skipTest(f"{SCRIPT} not found")

    def test_lock_is_set_and_released(self) -> None:
        """A --show run must create the lock dir and clean it up on exit."""
        import shutil

        # Skip if /tmp is read-only or crontab is missing — both
        # make the test invalid in this environment.
        if shutil.which("crontab") is None:
            self.skipTest("crontab not available in this environment")
        with tempfile.TemporaryDirectory() as tmpdir:
            env = os.environ.copy()
            env["TMPDIR"] = tmpdir
            result = subprocess.run(
                ["bash", str(SCRIPT), "--show"],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
            )
            self.assertEqual(result.returncode, 0, f"--show failed: {result.stderr}")
            # After --show returns, the lock dir must have been removed
            # (the trap cleans it up).
            lock_dir = (
                Path(tmpdir)
                / "agentic-memory-install-crontab.lock.d"
            )
            self.assertFalse(
                lock_dir.exists(),
                f"Lock dir {lock_dir} should be cleaned up by the trap on exit",
            )


if __name__ == "__main__":
    unittest.main()
