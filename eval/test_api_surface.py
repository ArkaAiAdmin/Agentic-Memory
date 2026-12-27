"""Tests for REST API surface — routing, authentication, and key endpoint behaviors."""

from __future__ import annotations

import os
import sys


sys.path.insert(0, os.path.expanduser("~/.config/agentic-memory"))


class TestAPIRouting:
    """Test that the API router dispatches to correct handlers."""

    def test_is_loopback_localhost(self):
        from infra.api_server import _is_loopback
        assert _is_loopback("localhost") is True

    def test_is_loopback_127(self):
        from infra.api_server import _is_loopback
        assert _is_loopback("127.0.0.1") is True

    def test_is_loopback_ipv6(self):
        from infra.api_server import _is_loopback
        assert _is_loopback("::1") is True

    def test_is_loopback_remote(self):
        from infra.api_server import _is_loopback
        assert _is_loopback("192.168.1.100") is False

    def test_memory_update_fields_defined(self):
        from infra.api_server import _MEMORY_UPDATE_FIELDS
        assert "content" in _MEMORY_UPDATE_FIELDS
        assert "category" in _MEMORY_UPDATE_FIELDS
        assert "tags" in _MEMORY_UPDATE_FIELDS
        assert "importance" in _MEMORY_UPDATE_FIELDS


