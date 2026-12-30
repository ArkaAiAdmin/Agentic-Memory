"""Tests that HttpAuditSink drops events after exhausting retries without crash.

Run:
    cd /Users/arka/.config/agentic-memory-audit
    /Users/arka/.config/agentic-memory/venv/bin/python -m pytest eval/test_audit_sink_drops_on_5xx.py -v
"""

import logging
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

_project_root = str(Path(__file__).resolve().parent.parent)
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)

from infra.audit_sink_http import HttpAuditSink

EVENT = {
    "ts": 1234567890.0,
    "tool": "memory_search",
    "args": '{"query": "test"}',
    "results_count": 3,
    "latency_ms": 1.5,
    "error": None,
}


def _sink(**overrides) -> HttpAuditSink:
    cfg = {
        "url": "https://sink.example.com/event",
        "timeout_s": 1.0,
        "max_retries": 3,
        "backoff_base_s": 0.005,
        "backoff_cap_s": 0.02,
        "payload_format": "raw",
    }
    cfg.update(overrides)
    return HttpAuditSink(cfg)


class TestDropOn5xx:
    @staticmethod
    def _resp(status: int) -> MagicMock:
        m = MagicMock(status=status)
        m.__enter__.return_value = m
        m.__exit__.return_value = None
        return m

    def test_drops_after_all_retries_exhausted(self, tmp_path: Path, monkeypatch):
        """emit never raises even when every attempt returns 500."""
        monkeypatch.setenv("MEMORY_DATA_DIR", str(tmp_path))
        monkeypatch.delenv("MEMORY_AUDIT_DEAD_LETTER_PATH", raising=False)
        sink = _sink(max_retries=3)
        with patch("infra.ssrf.ssrf_safe_urlopen", return_value=self._resp(500)) as mock_open:
            sink.emit(EVENT)
        assert mock_open.call_count == 4  # initial + 3 retries

    def test_logs_warning_on_drop(self, tmp_path: Path, monkeypatch):
        """A warning is logged when an event is dropped after retries."""
        monkeypatch.setenv("MEMORY_DATA_DIR", str(tmp_path))
        monkeypatch.delenv("MEMORY_AUDIT_DEAD_LETTER_PATH", raising=False)
        sink = _sink(max_retries=1)
        logger = logging.getLogger("infra.audit_sink_http")
        with patch.object(logger, "warning") as mock_warn:
            with patch("infra.ssrf.ssrf_safe_urlopen", return_value=self._resp(500)):
                sink.emit(EVENT)
        mock_warn.assert_called_once()
        assert "dropped event" in mock_warn.call_args[0][0]

    def test_sustained_5xx_never_blocks_caller(self, tmp_path: Path, monkeypatch):
        """A burst of sustained 5xx responses drops every event without ever
        blocking the caller (GAP 7).

        NOTE: a dropped audit event is only logged, not re-emitted to a
        separate meta-audit channel. That meta-audit channel is a known
        follow-up item and is intentionally out of scope here.
        """
        monkeypatch.setenv("MEMORY_DATA_DIR", str(tmp_path))
        monkeypatch.delenv("MEMORY_AUDIT_DEAD_LETTER_PATH", raising=False)
        sink = _sink(max_retries=1, backoff_base_s=0.001, backoff_cap_s=0.002)
        with patch("infra.ssrf.ssrf_safe_urlopen", return_value=self._resp(500)) as mp:
            for _ in range(20):
                sink.emit(EVENT)
        # 20 events * (1 initial + 1 retry) == 40 posts, none raised.
        assert mp.call_count == 40
