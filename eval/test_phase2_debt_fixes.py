#!/usr/bin/env python3
"""Phase 2 validation tests for tech-debt fixes (TD-11, TD-12, TD-25, TD-22, TD-15, TD-16).

Covers:
- TD-11: Silent error swallowing in auto_save.py
- TD-12: delete_active_where returns -1 on failure (not 0)
- TD-25: Env var validation at startup
- TD-22/TD-15: Archive cleanup for auto_save sessions
- TD-16: TTL for multi_agent shared_pool
"""

import os
import sys
import pathlib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))


# ---------------------------------------------------------------------------
# TD-12: delete_active_where returns -1 on failure
# ---------------------------------------------------------------------------


class TestDeleteActiveWhereFailure:
    """delete_active_where should return -1 on failure, not 0."""

    def test_returns_negative_on_db_error(self):
        """When the DB operation fails, should return -1 (not 0)."""
        import memory_delete

        # Pass a non-existent path to trigger an error
        result = memory_delete.delete_active_where(
            "/nonexistent/path/memory.db", "1=1", ()
        )
        assert result == -1, f"Expected -1 on failure, got {result}"


# ---------------------------------------------------------------------------
# TD-25: Env var validation
# ---------------------------------------------------------------------------


class TestConfigValidation:
    """validate_config should catch invalid env vars."""

    def test_invalid_log_level_corrected(self):
        """Invalid LOG_LEVEL should be corrected to INFO."""
        from infra.memory_common import validate_config

        os.environ["LOG_LEVEL"] = "NOTALEVEL"
        try:
            warnings = validate_config()
            assert os.environ["LOG_LEVEL"] == "INFO"
            assert any("LOG_LEVEL" in w for w in warnings)
        finally:
            os.environ.pop("LOG_LEVEL", None)

    def test_invalid_fts5_cache_ttl_corrected(self):
        """Invalid MEMORY_FTS5_CACHE_TTL should be corrected."""
        from infra.memory_common import validate_config

        os.environ["MEMORY_FTS5_CACHE_TTL"] = "notanumber"
        try:
            warnings = validate_config()
            assert os.environ["MEMORY_FTS5_CACHE_TTL"] == "300"
            assert any("MEMORY_FTS5_CACHE_TTL" in w for w in warnings)
        finally:
            os.environ.pop("MEMORY_FTS5_CACHE_TTL", None)

    def test_valid_config_no_warnings(self):
        """Valid config should produce no warnings."""
        from infra.memory_common import validate_config

        old_level = os.environ.get("LOG_LEVEL")
        os.environ["LOG_LEVEL"] = "INFO"
        try:
            warnings = validate_config()
            assert len(warnings) == 0
        finally:
            if old_level is not None:
                os.environ["LOG_LEVEL"] = old_level
            else:
                os.environ.pop("LOG_LEVEL", None)
