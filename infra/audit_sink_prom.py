"""Prometheus-style audit sink, reusing the metrics_server.py shape.

Wave 2 hardening:
  - Escapes Prometheus label values (``\\``, ``\\"``, ``\\n``).
  - Bounds label cardinality (``MAX_TOOL_LABELS``) by folding overflow into
    ``tool="__other__"``.
"""

from __future__ import annotations

import logging
import threading

logger = logging.getLogger(__name__)

PROM_AUDIT_SINK_TEXT: str = ""
MAX_TOOL_LABELS = 100
_OTHER_TOOL_LABEL = "__other__"


def _escape_prom_label(value: str) -> str:
    """Escape a Prometheus text-exposition label value."""
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "")
    )


class PrometheusAuditSink:
    """Accumulate per-tool / per-status counters in Prometheus format."""

    def __init__(self, max_tool_labels: int = MAX_TOOL_LABELS) -> None:
        if isinstance(max_tool_labels, bool) or not isinstance(max_tool_labels, int):
            raise ValueError("max_tool_labels must be an integer")
        self._counters: dict[tuple[str, str], int] = {}
        self._known_tools: set[str] = set()
        self._max_tool_labels = max(1, max_tool_labels)
        self._lock = threading.Lock()

    def emit(self, event: dict) -> None:
        raw_tool = str(event.get("tool", "unknown"))[:128]
        status = "error" if event.get("error") else "ok"
        with self._lock:
            if raw_tool not in self._known_tools:
                if len(self._known_tools) >= self._max_tool_labels:
                    tool = _OTHER_TOOL_LABEL
                else:
                    self._known_tools.add(raw_tool)
                    tool = raw_tool
            else:
                tool = raw_tool
            key = (tool, status)
            self._counters[key] = self._counters.get(key, 0) + 1
        global PROM_AUDIT_SINK_TEXT
        PROM_AUDIT_SINK_TEXT = self.render()

    def render(self) -> str:
        lines = [
            "# HELP memory_audit_sink_events_total Audit events forwarded to sinks.",
            "# TYPE memory_audit_sink_events_total counter",
        ]
        with self._lock:
            for (tool, status), count in sorted(self._counters.items()):
                esc_tool = _escape_prom_label(tool)
                esc_status = _escape_prom_label(status)
                lines.append(
                    f'memory_audit_sink_events_total{{tool="{esc_tool}",status="{esc_status}"}} {count}'
                )
        return "\n".join(lines) + "\n"

    def flush(self) -> None:
        return

    def snapshot(self) -> dict[tuple[str, str], int]:
        """Test/dev helper: return a copy of the current counters."""
        with self._lock:
            return dict(self._counters)
