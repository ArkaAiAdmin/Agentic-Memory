"""Unified observability and Prometheus 0.0.4 metrics package."""

from infra.observability.metrics_registry import (
    MAX_ROUTE_GROUP_LABELS,
    MAX_TOOL_LABELS,
    OTHER_LABEL,
    MetricsRegistry,
    classify_route_group,
    escape_prom_label,
    get_registry,
    probe_readiness,
    render_prometheus_metrics,
)

__all__ = [
    "MAX_ROUTE_GROUP_LABELS",
    "MAX_TOOL_LABELS",
    "OTHER_LABEL",
    "MetricsRegistry",
    "classify_route_group",
    "escape_prom_label",
    "get_registry",
    "probe_readiness",
    "render_prometheus_metrics",
]
