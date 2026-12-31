#!/usr/bin/env python3
"""Tests for the pre-push compliance score rate limiter.

Covers memory_common.should_complain_about_score:
  * first call always complains
  * identical score within window does not re-warn
  * score drift beyond threshold re-warns
  * window expiry re-warns
"""

import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

# 2026-06-29 fix: resolve from the test file location, not the user's
# home dir. On CI runners ~/.config/agentic-memory does not exist and
# the test would fail at import time.
INSTALL_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(INSTALL_DIR))

from infra.memory_common import should_complain_about_score, _compliance_last_warn_path

# 2026-06-29 fix: redirect the compliance state file to a per-worker
# temp dir on CI (and on any machine that doesn't have a writable
# ~/.config/agentic-memory). Each xdist worker gets its own subdir
# so tests don't trample each other's state file. Patch the real
# module that defines the function (infra.memory_common), not the
# root-level re-export shim, so patches actually take effect.
import socket  # noqa: E402

_WORKER_ID = os.environ.get("PYTEST_XDIST_WORKER", socket.gethostname())
_STATE_OVERRIDE = (
    Path(os.environ.get("TMPDIR", "/tmp"))
    / f"compliance_state_test_{_WORKER_ID}"
)
_STATE_OVERRIDE.mkdir(parents=True, exist_ok=True)
import infra.memory_common as _mc  # noqa: E402

_mc._STATE_DIR = _STATE_OVERRIDE  # type: ignore[attr-defined]


class TestShouldComplainAboutScore(unittest.TestCase):
    """Unit tests for the rate-limiter state function."""

    def setUp(self):
        self._p = _compliance_last_warn_path()
        self._p.unlink(missing_ok=True)

    def tearDown(self):
        self._p.unlink(missing_ok=True)

    def test_first_call_returns_true(self):
        self.assertTrue(should_complain_about_score(70.0))

    def test_first_call_saves_state(self):
        should_complain_about_score(70.0)
        self.assertTrue(self._p.exists())
        data = json.loads(self._p.read_text())
        self.assertEqual(data["score"], 70.0)
        self.assertIn("ts", data)

    def test_same_score_within_window_returns_false(self):
        with patch("infra.memory_common.time.time", return_value=1000.0):
            should_complain_about_score(70.0)
        with patch(
            "infra.memory_common.time.time", return_value=1000.0 + 3600
        ):
            self.assertFalse(should_complain_about_score(70.0))

    def test_score_drift_exceeds_threshold(self):
        with patch("infra.memory_common.time.time", return_value=1000.0):
            should_complain_about_score(70.0)
        with patch(
            "infra.memory_common.time.time", return_value=2000.0 + 3600
        ):
            # 70 -> 85 = drift 15 > 10 threshold
            self.assertTrue(should_complain_about_score(85.0))

    def test_window_expiry_allows_re_warn(self):
        with patch("infra.memory_common.time.time", return_value=1000.0):
            should_complain_about_score(70.0)
        # Advance 25 hours (> 86400s window)
        with patch(
            "infra.memory_common.time.time", return_value=1000.0 + 25 * 3600
        ):
            self.assertTrue(should_complain_about_score(70.0))

    def test_score_drift_within_threshold_suppressed(self):
        with patch("infra.memory_common.time.time", return_value=1000.0):
            should_complain_about_score(70.0)
        # Advance time but score only drifts by 5 (< 10 threshold)
        with patch("infra.memory_common.time.time", return_value=3600.0):
            self.assertFalse(should_complain_about_score(75.0))

    def test_corrupt_state_file_treated_as_no_prior(self):
        self._p.write_text("not json{{{\n")
        self.assertTrue(should_complain_about_score(70.0))

    def test_short_window_parameter(self):
        with patch("infra.memory_common.time.time", return_value=1000.0):
            should_complain_about_score(70.0)
        # 30-second window: advance 31s
        with patch("infra.memory_common.time.time", return_value=1031.0):
            self.assertTrue(
                should_complain_about_score(70.0, window_seconds=30.0)
            )

    def test_large_score_change_above_100(self):
        with patch("infra.memory_common.time.time", return_value=1000.0):
            should_complain_about_score(20.0)
        with patch(
            "infra.memory_common.time.time", return_value=2000.0 + 3600
        ):
            self.assertTrue(
                should_complain_about_score(95.0, change_threshold=50.0)
            )


class TestInfraRateLimiter(unittest.TestCase):
    """Real tests against infra/rate_limiter.py and per-key RateLimiter."""

    def test_token_bucket_burst_rejection_and_refill(self):
        from infra.rate_limiter import TokenBucket

        now = [100.0]
        with patch("infra.rate_limiter.time.monotonic", side_effect=lambda: now[0]):
            bucket = TokenBucket(rate=2.0, burst=3)
            self.assertTrue(bucket.allow())
            self.assertTrue(bucket.allow())
            self.assertTrue(bucket.allow())
            self.assertFalse(bucket.allow())
            self.assertAlmostEqual(bucket.wait_time(), 0.5, places=3)

            now[0] += 0.5
            self.assertTrue(bucket.allow())
            self.assertFalse(bucket.allow())

            # Prolonged idle must cap tokens at burst size.
            now[0] += 60.0
            self.assertEqual(bucket.wait_time(), 0.0)
            self.assertEqual([bucket.allow() for _ in range(4)], [True, True, True, False])

    def test_check_rate_limit_per_tool_isolation_and_retry_after(self):
        from infra.rate_limiter import (
            check_rate_limit,
            configure_rate_limits,
            get_retry_after,
            reset_rate_limiter,
        )

        try:
            with patch.dict(
                os.environ,
                {
                    "MEMORY_RATE_LIMIT_MEMORY_MAINTENANCE": "60,2",
                    "MEMORY_RATE_LIMIT_MEMORY_SAVE": "60,2",
                },
                clear=False,
            ):
                configure_rate_limits()
                self.assertTrue(check_rate_limit("memory_maintenance"))
                self.assertTrue(check_rate_limit("memory_maintenance"))
                self.assertFalse(check_rate_limit("memory_maintenance"))
                self.assertGreater(get_retry_after("memory_maintenance"), 0.0)

                # Separate tool bucket must remain unaffected.
                self.assertTrue(check_rate_limit("memory_save"))
                self.assertEqual(get_retry_after("memory_save"), 0.0)

                reset_rate_limiter("memory_maintenance")
                self.assertTrue(check_rate_limit("memory_maintenance"))
        finally:
            configure_rate_limits()

    def test_per_tenant_key_isolation_in_rate_limiter(self):
        from infra.memory_common import RateLimiter

        now = [500.0]
        with patch("infra.memory_common.time.monotonic", side_effect=lambda: now[0]):
            limiter = RateLimiter(max_calls=2, window_seconds=10.0)
            self.assertTrue(limiter.check("tenant-a"))
            self.assertTrue(limiter.check("tenant-a"))
            self.assertFalse(limiter.check("tenant-a"))

            # Tenant B must have an independent bucket.
            self.assertTrue(limiter.check("tenant-b"))
            self.assertTrue(limiter.check("tenant-b"))
            self.assertFalse(limiter.check("tenant-b"))

            limiter.reset("tenant-a")
            self.assertTrue(limiter.check("tenant-a"))
            self.assertFalse(limiter.check("tenant-b"))


class TestApiSlidingWindowRateLimit(unittest.TestCase):
    """Tests AuthCloudMixin._rate_limited (drives HTTP 429 RATE_LIMITED)."""

    def _make_handler(self, *, limit: int, window: int = 60):
        import threading
        from types import SimpleNamespace
        from infra.api_cloud_auth import AuthCloudMixin

        class _Handler(AuthCloudMixin):
            pass

        h = _Handler()
        h.server = SimpleNamespace(
            rate_limit=limit,
            rate_window=window,
            _rate_buckets={},
            _rate_lock=threading.Lock(),
        )
        h.client_address = ("127.0.0.1", 12345)
        h.headers = {}
        return h

    def test_enforces_limit_prunes_window_and_isolates_tenants(self):
        h = self._make_handler(limit=2, window=10)
        with patch("infra.api_cloud_auth.time.time", return_value=1000.0):
            self.assertFalse(h._rate_limited(key="tenant-a:alice"))
            self.assertFalse(h._rate_limited(key="tenant-a:alice"))
            self.assertTrue(h._rate_limited(key="tenant-a:alice"))
            # Different tenant/principal is isolated.
            self.assertFalse(h._rate_limited(key="tenant-b:bob"))

        # Advance past window: expired timestamps are pruned and tenant-a recovers.
        with patch("infra.api_cloud_auth.time.time", return_value=1011.0):
            self.assertFalse(h._rate_limited(key="tenant-a:alice"))
            self.assertEqual(len(h.server._rate_buckets["tenant-a:alice"]), 1)

    def test_disabled_when_limit_non_positive(self):
        h = self._make_handler(limit=0, window=60)
        self.assertFalse(h._rate_limited(key="tenant-a:alice"))
        self.assertFalse(h._rate_limited(key="tenant-a:alice"))
        self.assertEqual(h.server._rate_buckets, {})


if __name__ == "__main__":
    unittest.main()
