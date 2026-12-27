#!/usr/bin/env python3
"""Phase 1 validation tests for tech-debt fixes (TD-06, TD-19, TD-17).

Covers:
- TD-06: datetime.utcnow() replaced with datetime.now(timezone.utc)
- TD-19: Stale M4 fix comment removed from arc_cache.py
- TD-17: Logging variable names standardized to 'logger'
"""
import datetime
import sys
import pathlib


sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))


# ---------------------------------------------------------------------------
# TD-06: datetime.utcnow() → datetime.now(timezone.utc)
# ---------------------------------------------------------------------------

class TestDatetimeUtcnowFix:
    """memory_delete._now_iso and _now_dt must use timezone-aware UTC."""

    def test_now_iso_returns_aware_utc(self):
        from memory_delete import _now_iso
        ts = _now_iso()
        dt = datetime.datetime.fromisoformat(ts)
        # Must be timezone-aware (not naive)
        assert dt.tzinfo is not None, f"_now_iso() returned naive datetime: {ts}"
        # Must be UTC
        assert dt.tzinfo == datetime.timezone.utc, (
            f"_now_iso() tzinfo is {dt.tzinfo}, expected UTC"
        )

    def test_now_dt_returns_aware_utc(self):
        from memory_delete import _now_dt
        dt = _now_dt()
        assert dt.tzinfo is not None, "_now_dt() returned naive datetime"
        assert dt.tzinfo == datetime.timezone.utc
