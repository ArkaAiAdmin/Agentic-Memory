"""Unified, thread-safe Prometheus 0.0.4 metrics registry and readiness probe.

Serves identical output across both ``APIServer`` (``/metrics``) and standalone
``infra/metrics_server.py`` (port 9464).

Hardening guarantees (Wave 3 / Rule 18):
  - Strict Prometheus text exposition ``0.0.4``: each family emits a single
    ``# HELP`` + ``# TYPE`` block immediately above its samples; NO ``# EOF``.
  - RFC label escaping (``\\`` -> ``\\\\``, ``"`` -> ``\\"``, ``\\n`` -> ``\\n``,
    strip ``\\r``).
  - Finite numeric values only (rejects ``bool``, ``NaN``, and ``±Inf``).
  - Bounded label cardinality (``tools <= 100``, ``route_groups <= 32``),
    folding overflow and unknown values into ``"_other"``.
  - Non-blocking read-only SQLite probes (``?mode=ro``, ``<=2s`` timeout,
    never runs ``PRAGMA journal_mode=WAL``, never mutates DB, never emits ``-1``
    counts on error).
  - Zero filesystem paths, raw exceptions, stack traces, secrets, or tenant
    counts in ``probe_readiness()`` or Prometheus exposition output.
"""

from __future__ import annotations

import logging
import math
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

logger = logging.getLogger(__name__)

MAX_TOOL_LABELS = 100
MAX_ROUTE_GROUP_LABELS = 32
OTHER_LABEL = "_other"
_MAX_RAW_LABEL_LEN = 128
_DEFAULT_PROBE_TIMEOUT_S = 2.0
_DEFAULT_WORKER_MAX_AGE_S = 300.0
_DEFAULT_DLQ_CRITICAL_THRESHOLD = 100

DEFAULT_HTTP_BUCKETS: tuple[float, ...] = (
    0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0,
)
DEFAULT_SEARCH_BUCKETS: tuple[float, ...] = (
    0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0,
)

_ALLOWED_SEARCH_MODES = frozenset({"fts", "vector", "hybrid"})
_ALLOWED_AUDIT_STATUSES = frozenset({"ok", "error"})
_ALLOWED_AUTH_DECISIONS = frozenset({"allow", "deny", "unauthenticated"})
_ALLOWED_RATE_LIMIT_SURFACES = frozenset({"http", "mcp", "ws"})
_ALLOWED_STATUS_CLASSES = frozenset({"2xx", "3xx", "4xx", "5xx"})
_ALLOWED_TIERS = frozenset({"hot", "warm", "cold", "unassigned"})
_ALLOWED_GDPR_TYPES = frozenset(
    {"erase", "erasure", "access", "portability", "export", "restrict", "hold", "rectify"}
)
_ALLOWED_GDPR_STATUSES = frozenset({"pending", "completed", "held", "failed"})

_PROM_SINK_LINE_RE = re.compile(
    r'^memory_audit_sink_events_total\{tool="((?:\\.|[^"\\])*)",status="((?:\\.|[^"\\])*)"\}\s+(\d+)\s*$'
)


def escape_prom_label(value: Any) -> str:
    """Escape a value for Prometheus 0.0.4 quoted label strings."""
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "")
    )


def _unescape_prom_label(value: str) -> str:
    out: list[str] = []
    i = 0
    n = len(value)
    while i < n:
        ch = value[i]
        if ch == "\\" and i + 1 < n:
            nxt = value[i + 1]
            if nxt == "n":
                out.append("\n")
            elif nxt == '"':
                out.append('"')
            elif nxt == "\\":
                out.append("\\")
            else:
                out.append(nxt)
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def _format_number(value: int | float) -> str:
    if isinstance(value, bool):
        return "0"
    if isinstance(value, int):
        return str(value)
    fval = float(value)
    if not math.isfinite(fval):
        return "0"
    if fval == 0.0:
        return "0"
    text = f"{fval:.6f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _format_labels(labels: dict[str, str] | None) -> str:
    if not labels:
        return ""
    parts = [f'{k}="{escape_prom_label(v)}"' for k, v in sorted(labels.items())]
    return "{" + ",".join(parts) + "}"


def _sanitize_raw_label(value: Any) -> str:
    if value is None:
        return OTHER_LABEL
    s = str(value)[:_MAX_RAW_LABEL_LEN]
    return s if s else OTHER_LABEL


def classify_route_group(path: str) -> str:
    """Map an arbitrary HTTP path to a bounded route_group label."""
    p = (path or "").split("?", 1)[0].rstrip("/")
    if p in ("", "/health"):
        return "health"
    if p == "/healthz":
        return "healthz"
    if p == "/readyz":
        return "readyz"
    if p == "/metrics":
        return "metrics"
    if p == "/api/v1/memories/search":
        return "memories_search"
    if p == "/api/v1/memories/stats":
        return "memories_stats"
    if p == "/api/v1/memories/categories":
        return "memories_categories"
    if p == "/api/v1/memories" or p.startswith("/api/v1/memories/"):
        return "memories"
    if p.startswith("/api/v1/beliefs"):
        return "beliefs"
    if p.startswith("/api/v1/kg"):
        return "kg"
    if p.startswith("/api/v1/compliance/gdpr"):
        return "compliance_gdpr"
    if p.startswith("/api/v1/compliance"):
        return "compliance"
    if p.startswith("/api/v1/audit"):
        return "audit"
    if p.startswith("/api/v1/auth"):
        return "auth"
    if p.startswith("/api/v1/rbac"):
        return "rbac"
    if p.startswith("/api/v1/acl"):
        return "acl"
    if p.startswith("/api/v1/cloud"):
        return "cloud"
    if p.startswith("/api/v1/tools"):
        return "tools"
    if p.startswith("/gateway"):
        return "gateway"
    if p in ("/ws", "/api/v1/streaming"):
        return "ws"
    if p == "/internal/embed":
        return "internal_embed"
    return OTHER_LABEL


def _status_class(status_code: int) -> str:
    if isinstance(status_code, bool) or not isinstance(status_code, int):
        return OTHER_LABEL
    if 200 <= status_code < 300:
        return "2xx"
    if 300 <= status_code < 400:
        return "3xx"
    if 400 <= status_code < 500:
        return "4xx"
    if 500 <= status_code < 600:
        return "5xx"
    return OTHER_LABEL


def _normalize_enum(value: Any, allowed: frozenset[str]) -> str:
    if not isinstance(value, str):
        return OTHER_LABEL
    norm = value.strip().lower()
    return norm if norm in allowed else OTHER_LABEL


def _cap_value_map(items: list[tuple[str, Any]], cap: int) -> list[tuple[str, Any]]:
    """Bound distinct keys for dynamic collector labels, folding overflow into _other."""
    seen: set[str] = set()
    result: list[tuple[str, Any]] = []
    for key, val in items:
        skey = _sanitize_raw_label(key)
        if skey == OTHER_LABEL or skey in seen:
            result.append((skey, val))
        elif len(seen) < cap:
            seen.add(skey)
            result.append((skey, val))
        else:
            result.append((OTHER_LABEL, val))
    return result


class _HistogramState:
    __slots__ = ("buckets", "counts", "total_sum", "total_count")

    def __init__(self, buckets: tuple[float, ...]) -> None:
        self.buckets = buckets
        self.counts = [0] * len(buckets)
        self.total_sum = 0.0
        self.total_count = 0

    def observe(self, value: float) -> None:
        self.total_count += 1
        self.total_sum += value
        for i, upper in enumerate(self.buckets):
            if value <= upper:
                self.counts[i] += 1


class _ExpositionBuilder:
    """Builds strict Prometheus 0.0.4 output with grouped # HELP/# TYPE blocks."""

    def __init__(self) -> None:
        self._families: dict[str, tuple[str, str, list[str]]] = {}
        self._order: list[str] = []

    def add(
        self,
        name: str,
        help_text: str,
        metric_type: str,
        value: int | float,
        labels: dict[str, str] | None = None,
    ) -> None:
        if not _is_finite_number(value):
            return
        if name not in self._families:
            self._families[name] = (help_text, metric_type, [])
            self._order.append(name)
        sample = f"{name}{_format_labels(labels)} {_format_number(value)}"
        self._families[name][2].append(sample)

    def add_histogram(
        self,
        name: str,
        help_text: str,
        base_labels: dict[str, str],
        buckets: tuple[float, ...],
        counts: list[int],
        total_sum: float,
        total_count: int,
    ) -> None:
        if not _is_finite_number(total_sum) or not _is_finite_number(total_count):
            return
        if name not in self._families:
            self._families[name] = (help_text, "histogram", [])
            self._order.append(name)
        lines = self._families[name][2]
        for upper, cnt in zip(buckets, counts):
            lbl = dict(base_labels)
            lbl["le"] = _format_number(upper)
            lines.append(f"{name}_bucket{_format_labels(lbl)} {int(cnt)}")
        inf_lbl = dict(base_labels)
        inf_lbl["le"] = "+Inf"
        lines.append(f"{name}_bucket{_format_labels(inf_lbl)} {int(total_count)}")
        lines.append(f"{name}_sum{_format_labels(base_labels)} {_format_number(total_sum)}")
        lines.append(f"{name}_count{_format_labels(base_labels)} {int(total_count)}")

    def render(self) -> str:
        blocks: list[str] = []
        for name in self._order:
            help_text, metric_type, samples = self._families[name]
            if not samples:
                continue
            safe_help = help_text.replace("\\", "\\\\").replace("\n", " ").replace("\r", "")
            lines = [f"# HELP {name} {safe_help}", f"# TYPE {name} {metric_type}"]
            lines.extend(samples)
            blocks.append("\n".join(lines))
        return ("\n\n".join(blocks) + "\n") if blocks else ""


class MetricsRegistry:
    """Thread-safe unified registry for Agentic Memory Prometheus metrics."""

    def __init__(
        self,
        *,
        max_tool_labels: int = MAX_TOOL_LABELS,
        max_route_group_labels: int = MAX_ROUTE_GROUP_LABELS,
    ) -> None:
        self._lock = threading.Lock()
        self._start_monotonic = time.monotonic()
        self._max_tool_labels = max(1, int(max_tool_labels))
        self._max_route_group_labels = max(1, int(max_route_group_labels))
        self._known_tools: set[str] = set()
        self._known_route_groups: set[str] = set()

        self._auth_decisions: dict[str, int] = {
            "allow": 0,
            "deny": 0,
            "unauthenticated": 0,
        }
        self._rate_limit_rejects: dict[str, int] = {
            "http": 0,
            "mcp": 0,
            "ws": 0,
        }
        self._http_requests: dict[tuple[str, str], int] = {}
        self._http_durations: dict[str, _HistogramState] = {}
        self._search_durations: dict[str, _HistogramState] = {}
        self._runtime_counters: dict[str, int] = {}
        self._runtime_event_totals: dict[str, int] = {}
        self._runtime_latencies: dict[str, list[float]] = {}
        self._cached_drift_flags: dict[str, int] = {}
        self._cached_audit_chain_valid: int | None = None

    def _bound_tool_locked(self, raw_tool: Any) -> str:
        tool = _sanitize_raw_label(raw_tool)
        if tool == OTHER_LABEL:
            return OTHER_LABEL
        if tool in self._known_tools:
            return tool
        if len(self._known_tools) >= self._max_tool_labels:
            return OTHER_LABEL
        self._known_tools.add(tool)
        return tool

    def _bound_route_group_locked(self, raw_group: Any) -> str:
        group = _sanitize_raw_label(raw_group)
        if group == OTHER_LABEL:
            return OTHER_LABEL
        if group in self._known_route_groups:
            return group
        if len(self._known_route_groups) >= self._max_route_group_labels:
            return OTHER_LABEL
        self._known_route_groups.add(group)
        return group

    def uptime_seconds(self) -> float:
        return max(0.0, time.monotonic() - self._start_monotonic)

    def reset(self) -> None:
        with self._lock:
            self._start_monotonic = time.monotonic()
            self._known_tools.clear()
            self._known_route_groups.clear()
            self._auth_decisions = {"allow": 0, "deny": 0, "unauthenticated": 0}
            self._rate_limit_rejects = {"http": 0, "mcp": 0, "ws": 0}
            self._http_requests.clear()
            self._http_durations.clear()
            self._search_durations.clear()
            self._runtime_counters.clear()
            self._runtime_event_totals.clear()
            self._runtime_latencies.clear()
            self._cached_drift_flags.clear()
            self._cached_audit_chain_valid = None

    def record_auth_decision(self, decision: str) -> None:
        label = _normalize_enum(decision, _ALLOWED_AUTH_DECISIONS)
        with self._lock:
            self._auth_decisions[label] = self._auth_decisions.get(label, 0) + 1

    def record_rate_limit_reject(self, surface: str = "http") -> None:
        label = _normalize_enum(surface, _ALLOWED_RATE_LIMIT_SURFACES)
        with self._lock:
            self._rate_limit_rejects[label] = self._rate_limit_rejects.get(label, 0) + 1

    def record_http_request(
        self,
        route_group: str,
        status_code: int,
        duration_seconds: float | None = None,
    ) -> None:
        sc = _status_class(status_code)
        with self._lock:
            rg = self._bound_route_group_locked(route_group)
            key = (rg, sc)
            self._http_requests[key] = self._http_requests.get(key, 0) + 1
            if (
                duration_seconds is not None
                and _is_finite_number(duration_seconds)
                and float(duration_seconds) >= 0.0
            ):
                hist = self._http_durations.get(rg)
                if hist is None:
                    hist = _HistogramState(DEFAULT_HTTP_BUCKETS)
                    self._http_durations[rg] = hist
                hist.observe(float(duration_seconds))

    def record_search_duration(self, mode: str, duration_seconds: float) -> None:
        if not _is_finite_number(duration_seconds) or float(duration_seconds) < 0.0:
            return
        m = _normalize_enum(mode, _ALLOWED_SEARCH_MODES)
        with self._lock:
            hist = self._search_durations.get(m)
            if hist is None:
                hist = _HistogramState(DEFAULT_SEARCH_BUCKETS)
                self._search_durations[m] = hist
            hist.observe(float(duration_seconds))

    def record_runtime_event(
        self,
        name: str,
        latency_ms: float | None = None,
        error: bool = False,
    ) -> None:
        with self._lock:
            ev = self._bound_tool_locked(name)
            self._runtime_counters["events_total"] = self._runtime_counters.get("events_total", 0) + 1
            self._runtime_counters[f"events_{ev}"] = self._runtime_counters.get(f"events_{ev}", 0) + 1
            if error:
                self._runtime_counters["errors_total"] = self._runtime_counters.get("errors_total", 0) + 1
                self._runtime_counters[f"errors_{ev}"] = self._runtime_counters.get(f"errors_{ev}", 0) + 1
            if latency_ms is not None and _is_finite_number(latency_ms) and float(latency_ms) >= 0.0:
                lat = float(latency_ms)
                self._runtime_event_totals[ev] = self._runtime_event_totals.get(ev, 0) + 1
                buf = self._runtime_latencies.setdefault(ev, [])
                buf.append(lat)
                if len(buf) > 1000:
                    del buf[:-1000]

    def set_cached_drift_flags(self, flags: dict[str, int]) -> None:
        allowed_tiers = ("integrity", "stability", "compliance", "operational")
        with self._lock:
            for tier in allowed_tiers:
                val = flags.get(tier)
                if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                    self._cached_drift_flags[tier] = val

    def set_cached_audit_chain_valid(self, valid: bool | None) -> None:
        with self._lock:
            if valid is None:
                self._cached_audit_chain_valid = None
            else:
                self._cached_audit_chain_valid = 1 if bool(valid) else 0

    def snapshot_in_process(self) -> dict[str, Any]:
        with self._lock:
            return {
                "uptime_seconds": max(0.0, time.monotonic() - self._start_monotonic),
                "auth_decisions": dict(self._auth_decisions),
                "rate_limit_rejects": dict(self._rate_limit_rejects),
                "http_requests": dict(self._http_requests),
                "http_durations": {
                    rg: (h.buckets, list(h.counts), h.total_sum, h.total_count)
                    for rg, h in self._http_durations.items()
                },
                "search_durations": {
                    m: (h.buckets, list(h.counts), h.total_sum, h.total_count)
                    for m, h in self._search_durations.items()
                },
                "runtime_counters": dict(self._runtime_counters),
                "runtime_event_totals": dict(self._runtime_event_totals),
                "runtime_latencies": {
                    op: list(vals) for op, vals in self._runtime_latencies.items()
                },
                "cached_drift_flags": dict(self._cached_drift_flags),
                "cached_audit_chain_valid": self._cached_audit_chain_valid,
            }

    def render(
        self,
        db_path: Path | str | None = None,
        *,
        runtime_snapshot: dict[str, Any] | None = None,
        audit_stats: dict[str, Any] | None = None,
        dead_letter_path: Path | str | None = None,
        timeout_s: float = _DEFAULT_PROBE_TIMEOUT_S,
    ) -> str:
        """Render complete unified Prometheus 0.0.4 exposition text."""
        bounded_timeout = max(0.1, min(float(timeout_s), _DEFAULT_PROBE_TIMEOUT_S))
        resolved_db = _resolve_db_path(db_path)
        builder = _ExpositionBuilder()

        # 1. Read-only DB probe & counts
        db_metrics = _collect_db_metrics(resolved_db, timeout_s=bounded_timeout)
        up = 1 if db_metrics["up"] else 0
        builder.add("agentic_memory_up", "1 if the memory database is reachable, else 0.", "gauge", up)
        builder.add("memory_up", "Legacy alias for agentic_memory_up.", "gauge", up)

        for (tier, state), count in sorted(db_metrics["notes"].items()):
            builder.add(
                "agentic_memory_notes_total",
                "Total memory notes partitioned by tier and state.",
                "gauge",
                count,
                {"tier": tier, "state": state},
            )

        for kind, count in sorted(db_metrics["kg_records"].items()):
            builder.add(
                "agentic_memory_kg_records_total",
                "Knowledge graph, beliefs, and skills record counts.",
                "gauge",
                count,
                {"kind": kind},
            )

        # 2. DB & sidecar sizes
        for comp, size in sorted(_collect_db_sizes(resolved_db).items()):
            builder.add(
                "agentic_memory_db_size_bytes",
                "SQLite database and sidecar file sizes in bytes.",
                "gauge",
                size,
                {"component": comp},
            )

        # 3. Index drift
        for idx_name, drift in sorted(db_metrics["index_drift"].items()):
            builder.add(
                "agentic_memory_index_drift_records",
                "Record count drift between memories and secondary indexes.",
                "gauge",
                drift,
                {"index": idx_name},
            )

        # 4. Audit events (DB + PROM_AUDIT_SINK_TEXT merged safely, capped & escaped)
        merged_audit: dict[tuple[str, str], int] = {}
        sink_events: dict[tuple[str, str], int] = {}
        tool_seen: set[str] = set()

        def _cap_tool(raw_tool: str) -> str:
            t = _sanitize_raw_label(raw_tool)
            if t == OTHER_LABEL or t in tool_seen:
                return t
            if len(tool_seen) < self._max_tool_labels:
                tool_seen.add(t)
                return t
            return OTHER_LABEL

        for (tool, status), count in sorted(db_metrics["audit_events"].items()):
            key = (_cap_tool(tool), _normalize_enum(status, _ALLOWED_AUDIT_STATUSES))
            merged_audit[key] = merged_audit.get(key, 0) + int(count)

        if audit_stats:
            for raw_tool, data in sorted(audit_stats.items()):
                if not isinstance(raw_tool, str) or raw_tool.startswith("_"):
                    continue
                if not isinstance(data, dict):
                    continue
                total = int(data.get("total", 0) or 0)
                errors = int(data.get("errors", 0) or 0)
                ok_cnt = max(0, total - errors)
                t_lbl = _cap_tool(raw_tool)
                if ok_cnt:
                    key = (t_lbl, "ok")
                    if key not in merged_audit:
                        merged_audit[key] = ok_cnt
                if errors:
                    key = (t_lbl, "error")
                    if key not in merged_audit:
                        merged_audit[key] = errors

        for (raw_tool, status), count in sorted(_parse_prom_audit_sink_text().items()):
            t_lbl = _cap_tool(raw_tool)
            s_lbl = _normalize_enum(status, _ALLOWED_AUDIT_STATUSES)
            sink_events[(t_lbl, s_lbl)] = sink_events.get((t_lbl, s_lbl), 0) + count
            if not db_metrics["audit_events"] and not audit_stats:
                merged_audit[(t_lbl, s_lbl)] = merged_audit.get((t_lbl, s_lbl), 0) + count

        for (tool, status), count in sorted(merged_audit.items()):
            builder.add(
                "agentic_memory_audit_events_total",
                "Total audit events by tool and status.",
                "counter",
                count,
                {"tool": tool, "status": status},
            )

        for (tool, status), count in sorted(sink_events.items()):
            builder.add(
                "memory_audit_sink_events_total",
                "Audit events forwarded to configured sinks.",
                "counter",
                count,
                {"tool": tool, "status": status},
            )

        # 5. Audit drops (Wave 2 counters)
        for target, count in sorted(_collect_audit_drops().items()):
            builder.add(
                "agentic_memory_audit_drops_total",
                "Dropped audit events by drop target.",
                "counter",
                count,
                {"target": target},
            )

        # 6. Audit queue depth
        for target, depth in sorted(_collect_audit_queue_depths().items()):
            builder.add(
                "agentic_memory_audit_queue_depth",
                "Current audit queue depth by target.",
                "gauge",
                depth,
                {"target": target},
            )

        # 7. Audit dead-letter entries
        dlq_path = _resolve_dlq_path_for_db(resolved_db, dead_letter_path)
        dlq_count = _count_file_lines_bounded(dlq_path)
        builder.add(
            "agentic_memory_audit_dead_letter_entries",
            "Number of entries in the audit dead-letter JSONL file.",
            "gauge",
            dlq_count,
        )

        # 8. Optional cached audit chain valid
        snap = self.snapshot_in_process()
        if snap["cached_audit_chain_valid"] is not None:
            builder.add(
                "agentic_memory_audit_chain_valid",
                "Cached audit hash-chain verification status (1 valid, 0 invalid).",
                "gauge",
                snap["cached_audit_chain_valid"],
            )

        # 9. Auth & rate-limit counters
        for decision, count in sorted(snap["auth_decisions"].items()):
            builder.add(
                "agentic_memory_auth_decisions_total",
                "Authentication and authorization decisions by outcome.",
                "counter",
                count,
                {"decision": decision},
            )
        for surface, count in sorted(snap["rate_limit_rejects"].items()):
            builder.add(
                "agentic_memory_rate_limit_rejects_total",
                "Requests rejected by rate limiting per surface.",
                "counter",
                count,
                {"surface": surface},
            )

        # 10. GDPR metrics
        for (req_type, status), count in sorted(db_metrics["gdpr_requests"].items()):
            builder.add(
                "agentic_memory_gdpr_requests_total",
                "GDPR requests by type and status.",
                "counter",
                count,
                {"type": req_type, "status": status},
            )
        builder.add(
            "agentic_memory_gdpr_overdue_requests",
            "Open GDPR requests past their due date.",
            "gauge",
            db_metrics["gdpr_overdue"],
        )

        # 11. Config drift & escape hatch
        for tier, count in sorted(snap["cached_drift_flags"].items()):
            builder.add(
                "agentic_memory_config_drift_flags",
                "Active configuration drift flags by tier.",
                "gauge",
                count,
                {"tier": tier},
            )
        builder.add(
            "agentic_memory_escape_hatch_active",
            "1 if a configuration drift escape hatch is active, else 0.",
            "gauge",
            _collect_escape_hatch_active(),
        )

        # 12. Write journal metrics
        j_metrics = _collect_journal_metrics(resolved_db, timeout_s=bounded_timeout)
        for status, count in sorted(j_metrics["entries"].items()):
            builder.add(
                "agentic_memory_journal_entries",
                "Write journal entries by status.",
                "gauge",
                count,
                {"status": status},
            )
        if j_metrics["oldest_pending_seconds"] is not None:
            builder.add(
                "agentic_memory_journal_oldest_pending_seconds",
                "Age in seconds of the oldest pending write journal entry.",
                "gauge",
                j_metrics["oldest_pending_seconds"],
            )

        # 13. Worker heartbeat age
        if db_metrics["worker_heartbeat_age_seconds"] is not None:
            builder.add(
                "agentic_memory_worker_heartbeat_age_seconds",
                "Seconds since the most recent worker heartbeat.",
                "gauge",
                db_metrics["worker_heartbeat_age_seconds"],
            )

        # 14. Backup manifest metrics
        b_metrics = _collect_backup_metrics(resolved_db)
        if b_metrics["last_success_ts"] is not None:
            builder.add(
                "agentic_memory_backup_last_success_timestamp_seconds",
                "Unix timestamp of the latest validated backup.",
                "gauge",
                b_metrics["last_success_ts"],
            )
        if b_metrics["last_validate_ok"] is not None:
            builder.add(
                "agentic_memory_backup_last_validate_ok",
                "1 if the latest backup validation passed, else 0.",
                "gauge",
                b_metrics["last_validate_ok"],
            )

        # 15. HTTP request counters & durations
        for (rg, sc), count in sorted(snap["http_requests"].items()):
            builder.add(
                "agentic_memory_http_requests_total",
                "HTTP requests handled by route group and status class.",
                "counter",
                count,
                {"route_group": rg, "status_class": sc},
            )
        for rg, (buckets, counts, total_sum, total_count) in sorted(snap["http_durations"].items()):
            builder.add_histogram(
                "agentic_memory_http_request_duration_seconds",
                "HTTP request duration in seconds by route group.",
                {"route_group": rg},
                buckets,
                counts,
                total_sum,
                total_count,
            )

        # 16. Search duration histogram
        for mode, (buckets, counts, total_sum, total_count) in sorted(snap["search_durations"].items()):
            builder.add_histogram(
                "agentic_memory_search_duration_seconds",
                "Search duration in seconds by mode.",
                {"mode": mode},
                buckets,
                counts,
                total_sum,
                total_count,
            )

        # 17. Runtime counters & legacy latencies (from infra/metrics.py callers)
        rt_counters = dict(snap["runtime_counters"])
        rt_event_totals = dict(snap["runtime_event_totals"])
        rt_latencies = dict(snap["runtime_latencies"])
        agg_events = int(rt_counters.get("events_total", 0))
        agg_errors = int(rt_counters.get("errors_total", 0))
        if runtime_snapshot:
            with self._lock:
                for k, v in (runtime_snapshot.get("counters") or {}).items():
                    if not _is_finite_number(v) or int(v) < 0:
                        continue
                    iv = int(v)
                    if k == "events_total":
                        agg_events += iv
                        continue
                    if k == "errors_total":
                        agg_errors += iv
                        continue
                    if k.endswith("_total"):
                        raw_ev = k.removesuffix("_total")
                        bounded_ev = self._bound_tool_locked(raw_ev)
                        if bounded_ev not in snap["runtime_event_totals"]:
                            rt_event_totals[bounded_ev] = rt_event_totals.get(bounded_ev, 0) + iv
        if agg_events or agg_errors:
            builder.add(
                "memory_runtime_events_aggregate_total",
                "Aggregate in-process runtime event and error counts.",
                "counter",
                agg_events,
                {"kind": "events"},
            )
            builder.add(
                "memory_runtime_events_aggregate_total",
                "Aggregate in-process runtime event and error counts.",
                "counter",
                agg_errors,
                {"kind": "errors"},
            )
        for ev, v in sorted(rt_event_totals.items()):
            builder.add(
                "memory_runtime_events_total",
                "In-process runtime event counters.",
                "counter",
                v,
                {"event": ev},
            )
        for op, lats in sorted(rt_latencies.items()):
            if not lats:
                continue
            s_lats = sorted(lats)
            n = len(s_lats)
            builder.add("memory_runtime_latency_ms", "Runtime latency percentiles in ms.", "gauge", round(sum(s_lats) / n, 2), {"op": op, "percentile": "avg"})
            builder.add("memory_runtime_latency_ms", "Runtime latency percentiles in ms.", "gauge", round(s_lats[n // 2], 2), {"op": op, "percentile": "p50"})
            builder.add("memory_runtime_latency_ms", "Runtime latency percentiles in ms.", "gauge", round(s_lats[min(n - 1, int(n * 0.95))], 2), {"op": op, "percentile": "p95"})
            builder.add("memory_runtime_latency_ms", "Runtime latency percentiles in ms.", "gauge", round(s_lats[min(n - 1, int(n * 0.99))], 2), {"op": op, "percentile": "p99"})
        if runtime_snapshot:
            seen_extra_ops: set[str] = set()
            with self._lock:
                bounded_hists: list[tuple[str, dict[str, Any]]] = []
                for op, h in sorted((runtime_snapshot.get("histograms") or {}).items()):
                    if not isinstance(h, dict):
                        continue
                    bounded_op = self._bound_tool_locked(op)
                    if bounded_op in rt_latencies or bounded_op in seen_extra_ops:
                        continue
                    seen_extra_ops.add(bounded_op)
                    bounded_hists.append((bounded_op, h))
            for bounded_op, h in bounded_hists:
                for pct, key in (("avg", "avg_ms"), ("p50", "p50_ms"), ("p95", "p95_ms"), ("p99", "p99_ms")):
                    if key in h and _is_finite_number(h[key]):
                        builder.add(
                            "memory_runtime_latency_ms",
                            "Runtime latency percentiles in ms.",
                            "gauge",
                            h[key],
                            {"op": bounded_op, "percentile": pct},
                        )

        # 18. Process uptime
        builder.add(
            "agentic_memory_process_uptime_seconds",
            "Process uptime in seconds.",
            "gauge",
            round(snap["uptime_seconds"], 3),
        )

        return builder.render()


def _resolve_db_path(db_path: Path | str | None) -> Path:
    if db_path is not None:
        return Path(db_path)
    from infra.infrastructure import resolve_active_memory_dir

    return resolve_active_memory_dir() / "memory.db"


def _open_readonly(db_path: Path, timeout_s: float = _DEFAULT_PROBE_TIMEOUT_S) -> sqlite3.Connection:
    bounded = max(0.1, min(float(timeout_s), _DEFAULT_PROBE_TIMEOUT_S))
    uri = f"file:{quote(str(db_path), safe='/:')}?mode=ro"
    conn = sqlite3.connect(uri, timeout=bounded, uri=True)
    conn.execute(f"PRAGMA busy_timeout = {int(bounded * 1000)}")
    conn.execute("PRAGMA query_only = ON")
    return conn


def _safe_scalar_int(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> int | None:
    try:
        row = conn.execute(sql, params).fetchone()
        if row is None or row[0] is None:
            return None
        val = int(row[0])
        return val if val >= 0 else None
    except Exception:
        return None


def _query_worker_last_ts(conn: sqlite3.Connection) -> Any:
    """Return latest timestamp for background worker only (never API server 'ami').

    Checks ``agent_heartbeats`` for ``agent_id IN ('worker', 'background_worker')``,
    falling back to the latest ``cron_runs`` row for ``job_name = 'background_worker'``.
    """
    try:
        hb_row = conn.execute(
            "SELECT MAX(last_heartbeat) FROM agent_heartbeats "
            "WHERE agent_id IN ('worker', 'background_worker')"
        ).fetchone()
        if hb_row is not None and hb_row[0] is not None:
            return hb_row[0]
    except sqlite3.OperationalError:
        pass
    try:
        cr_row = conn.execute(
            "SELECT started_at FROM cron_runs "
            "WHERE job_name = 'background_worker' "
            "ORDER BY started_at DESC LIMIT 1"
        ).fetchone()
        if cr_row is not None and cr_row[0] is not None:
            return cr_row[0]
    except sqlite3.OperationalError:
        pass
    return None


def _parse_ts_age_seconds(raw_ts: Any, now_ts: float) -> float | None:
    if raw_ts is None:
        return None
    if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool):
        fval = float(raw_ts)
        if not math.isfinite(fval):
            return None
        return max(0.0, now_ts - fval)
    if isinstance(raw_ts, str):
        text = raw_ts.strip()
        if not text:
            return None
        try:
            fval = float(text)
            if math.isfinite(fval):
                return max(0.0, now_ts - fval)
        except ValueError:
            pass
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return max(0.0, now_ts - dt.timestamp())
        except ValueError:
            return None
    return None


def _collect_db_sizes(db_path: Path) -> dict[str, int]:
    targets = {
        "main": db_path,
        "wal": Path(f"{db_path}-wal"),
        "shm": Path(f"{db_path}-shm"),
        "journal": db_path.parent / "journal.db",
    }
    sizes: dict[str, int] = {}
    for comp, path in targets.items():
        try:
            sizes[comp] = int(path.stat().st_size) if path.exists() else 0
        except OSError:
            sizes[comp] = 0
    return sizes


def _collect_db_metrics(db_path: Path, timeout_s: float = _DEFAULT_PROBE_TIMEOUT_S) -> dict[str, Any]:
    out: dict[str, Any] = {
        "up": False,
        "notes": {},
        "kg_records": {},
        "index_drift": {},
        "audit_events": {},
        "gdpr_requests": {},
        "gdpr_overdue": 0,
        "worker_heartbeat_age_seconds": None,
    }
    if not db_path.exists() or not db_path.is_file():
        return out
    conn: sqlite3.Connection | None = None
    try:
        conn = _open_readonly(db_path, timeout_s=timeout_s)
        conn.execute("SELECT 1").fetchone()
        conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
        out["up"] = True

        # Notes by tier and state
        try:
            cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(memories)").fetchall()}
            if cols:
                tier_expr = "COALESCE(NULLIF(LOWER(TRIM(tier)), ''), 'unassigned')" if "tier" in cols else "'unassigned'"
                del_expr = "CASE WHEN deleted_at IS NULL THEN 'active' ELSE 'deleted' END" if "deleted_at" in cols else "'active'"
                rows = conn.execute(
                    f"SELECT {tier_expr}, {del_expr}, COUNT(*) FROM memories GROUP BY 1, 2"
                ).fetchall()
                for raw_tier, state, cnt in rows:
                    t = str(raw_tier).replace("-", "_").lower()
                    if t not in _ALLOWED_TIERS:
                        t = "unassigned"
                    s = "deleted" if state == "deleted" else "active"
                    key = (t, s)
                    out["notes"][key] = out["notes"].get(key, 0) + int(cnt or 0)
        except Exception:
            pass

        # KG / beliefs / skills
        for kind, sql in (
            ("entities", "SELECT COUNT(*) FROM kg_entities"),
            ("edges", "SELECT COUNT(*) FROM kg_edges"),
            ("facts", "SELECT COUNT(*) FROM kg_facts"),
            ("beliefs", "SELECT COUNT(*) FROM belief_assertions"),
            ("skills", "SELECT COUNT(*) FROM memory_skills"),
        ):
            val = _safe_scalar_int(conn, sql)
            if val is not None:
                out["kg_records"][kind] = val

        # Index drift (non-blocking counts only)
        active_notes = _safe_scalar_int(conn, "SELECT COUNT(*) FROM memories WHERE deleted_at IS NULL")
        if active_notes is None:
            active_notes = _safe_scalar_int(conn, "SELECT COUNT(*) FROM memories")
        if active_notes is not None:
            fts_cnt = _safe_scalar_int(conn, "SELECT COUNT(*) FROM memories_fts")
            if fts_cnt is not None:
                out["index_drift"]["fts"] = abs(active_notes - fts_cnt)
            vec_cnt = _safe_scalar_int(conn, "SELECT COUNT(*) FROM memory_vec_keys")
            if vec_cnt is not None:
                out["index_drift"]["vec"] = abs(active_notes - vec_cnt)
        orphans = _safe_scalar_int(
            conn,
            "SELECT COUNT(*) FROM kg_edges e WHERE "
            "NOT EXISTS (SELECT 1 FROM kg_entities s WHERE s.id = e.source_id) "
            "OR NOT EXISTS (SELECT 1 FROM kg_entities t WHERE t.id = e.target_id)",
        )
        if orphans is not None:
            out["index_drift"]["kg_orphans"] = orphans

        # Audit log events
        try:
            rows = conn.execute(
                "SELECT tool, CASE WHEN error IS NOT NULL THEN 'error' ELSE 'ok' END, COUNT(*) "
                "FROM memory_audit_log GROUP BY 1, 2"
            ).fetchall()
            for tool, status, cnt in rows:
                t = _sanitize_raw_label(tool if tool is not None else "unknown")
                s = "error" if status == "error" else "ok"
                out["audit_events"][(t, s)] = out["audit_events"].get((t, s), 0) + int(cnt or 0)
        except Exception:
            pass

        # GDPR requests & overdue
        try:
            gcols = {str(r[1]) for r in conn.execute("PRAGMA table_info(gdpr_requests)").fetchall()}
            if gcols:
                type_expr = "LOWER(TRIM(COALESCE(request_type, 'erase')))" if "request_type" in gcols else "'erase'"
                status_expr = "LOWER(TRIM(COALESCE(status, 'pending')))" if "status" in gcols else "'pending'"
                for rtype, rstat, cnt in conn.execute(
                    f"SELECT {type_expr}, {status_expr}, COUNT(*) FROM gdpr_requests GROUP BY 1, 2"
                ).fetchall():
                    rt = rtype if rtype in _ALLOWED_GDPR_TYPES else OTHER_LABEL
                    rs = rstat if rstat in _ALLOWED_GDPR_STATUSES else OTHER_LABEL
                    out["gdpr_requests"][(rt, rs)] = out["gdpr_requests"].get((rt, rs), 0) + int(cnt or 0)
                if "due_at" in gcols:
                    overdue = _safe_scalar_int(
                        conn,
                        "SELECT COUNT(*) FROM gdpr_requests "
                        "WHERE status = 'pending' AND due_at IS NOT NULL AND due_at < datetime('now')",
                    )
                    if overdue is not None:
                        out["gdpr_overdue"] = overdue
        except Exception:
            pass

        # Worker heartbeat age (filter strictly to worker IDs, fallback to cron_runs)
        worker_ts = _query_worker_last_ts(conn)
        if worker_ts is not None:
            age = _parse_ts_age_seconds(worker_ts, time.time())
            if age is not None:
                out["worker_heartbeat_age_seconds"] = round(age, 3)
    except Exception:
        logger.debug("metrics DB probe failed")
        out["up"] = False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return out


def _collect_journal_metrics(db_path: Path, timeout_s: float = _DEFAULT_PROBE_TIMEOUT_S) -> dict[str, Any]:
    out: dict[str, Any] = {
        "entries": {"pending": 0, "processing": 0, "failed": 0},
        "oldest_pending_seconds": None,
    }
    journal_path = db_path.parent / "journal.db"
    if not journal_path.exists() or not journal_path.is_file():
        return out
    conn: sqlite3.Connection | None = None
    try:
        conn = _open_readonly(journal_path, timeout_s=timeout_s)
        rows = conn.execute(
            "SELECT status, COUNT(*) FROM write_journal GROUP BY status"
        ).fetchall()
        for status, cnt in rows:
            s = str(status or "").strip().lower()
            if s in out["entries"]:
                out["entries"][s] = int(cnt or 0)
        p_row = conn.execute(
            "SELECT MIN(created_at) FROM write_journal WHERE status = 'pending'"
        ).fetchone()
        if p_row is not None and p_row[0] is not None:
            age = _parse_ts_age_seconds(p_row[0], time.time())
            if age is not None:
                out["oldest_pending_seconds"] = round(age, 3)
    except Exception:
        logger.debug("metrics journal probe failed")
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return out


def _collect_audit_drops() -> dict[str, int]:
    drops = {
        "db_queue": 0,
        "db_backlog": 0,
        "db_flush": 0,
        "sink_dispatch": 0,
        "sink_emit": 0,
        "http_queue": 0,
        "http_circuit": 0,
    }
    try:
        from infra.audit import get_audit_drop_metrics

        data = get_audit_drop_metrics()
        db_d = data.get("db_drops") or {}
        sink_d = data.get("sink_drops") or {}
        drops["db_queue"] = int(db_d.get("audit_queue_full", 0) or 0)
        drops["db_backlog"] = int(db_d.get("audit_backlog_overflow", 0) or 0)
        drops["db_flush"] = int(db_d.get("audit_flush_dropped", 0) or 0)
        drops["sink_dispatch"] = int(sink_d.get("dispatch_queue_full", 0) or 0)
        drops["sink_emit"] = int(sink_d.get("sink_emit_error", 0) or 0)
        drops["http_queue"] = int(sink_d.get("http_queue_full", 0) or 0)
        drops["http_circuit"] = int(sink_d.get("http_circuit_open", 0) or 0)
    except Exception:
        pass
    return drops


def _collect_audit_queue_depths() -> dict[str, int]:
    depths = {"db": 0, "sink": 0}
    try:
        from infra.audit import audit_queue_size

        depths["db"] = max(0, int(audit_queue_size()))
    except Exception:
        pass
    try:
        from infra import audit_sink

        q = getattr(audit_sink, "_SINK_QUEUE", None)
        if q is not None:
            depths["sink"] = max(0, int(q.qsize()))
    except Exception:
        pass
    return depths


def _parse_prom_audit_sink_text() -> dict[tuple[str, str], int]:
    counts: dict[tuple[str, str], int] = {}
    try:
        from infra import audit_sink_prom

        text = getattr(audit_sink_prom, "PROM_AUDIT_SINK_TEXT", "") or ""
        if not text:
            return counts
        for line in text.splitlines():
            m = _PROM_SINK_LINE_RE.match(line.strip())
            if not m:
                continue
            raw_tool = _unescape_prom_label(m.group(1))
            if raw_tool == "__other__":
                raw_tool = OTHER_LABEL
            raw_status = _unescape_prom_label(m.group(2))
            cnt = int(m.group(3))
            if cnt < 0:
                continue
            key = (raw_tool, raw_status)
            counts[key] = counts.get(key, 0) + cnt
    except Exception:
        pass
    return counts


def _resolve_dlq_path_for_db(db_path: Path, explicit: Path | str | None) -> Path | None:
    if explicit is not None:
        return Path(explicit)
    sibling = db_path.parent / "audit_sink_dead_letter.jsonl"
    if sibling.exists():
        return sibling
    env_set = any(
        os.environ.get(k, "").strip()
        for k in ("MEMORY_AUDIT_DEAD_LETTER_PATH", "MEMORY_DATA_DIR", "GLOBAL_MEM_DIR", "MEMORY_HOME")
    )
    if env_set:
        try:
            from infra.audit_sink import resolve_dead_letter_path

            return resolve_dead_letter_path()
        except Exception:
            return None
    try:
        from infra.infrastructure import resolve_active_memory_dir

        if db_path.parent.resolve() == resolve_active_memory_dir().resolve():
            from infra.audit_sink import resolve_dead_letter_path

            return resolve_dead_letter_path()
    except Exception:
        pass
    return None


def _count_file_lines_bounded(path: Path | None, max_lines: int = 100_000) -> int:
    if path is None:
        return 0
    try:
        if not path.exists() or not path.is_file():
            return 0
        count = 0
        with path.open("rb") as fh:
            for raw in fh:
                if raw.strip():
                    count += 1
                    if count >= max_lines:
                        break
        return count
    except OSError:
        return 0


def _collect_escape_hatch_active() -> int:
    try:
        from infra.config_drift_escape import active_escape_hatch

        return 1 if active_escape_hatch() is not None else 0
    except Exception:
        return 0


def _collect_backup_metrics(db_path: Path) -> dict[str, Any]:
    out: dict[str, Any] = {"last_success_ts": None, "last_validate_ok": None}
    backups_dir = db_path.parent / "backups"
    if not backups_dir.exists() or not backups_dir.is_dir():
        return out
    try:
        import json

        manifests = sorted(
            backups_dir.glob("*manifest*.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if not manifests:
            return out
        latest = manifests[0]
        raw = json.loads(latest.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return out
        valid = raw.get("validated_ok", raw.get("valid", raw.get("ok")))
        if isinstance(valid, bool):
            out["last_validate_ok"] = 1 if valid else 0
        ts = raw.get("completed_at") or raw.get("created_at") or raw.get("timestamp")
        if ts is not None:
            age = _parse_ts_age_seconds(ts, time.time())
            if age is not None:
                out["last_success_ts"] = round(time.time() - age, 3)
        elif out["last_validate_ok"] == 1:
            out["last_success_ts"] = round(latest.stat().st_mtime, 3)
    except Exception:
        pass
    return out


_DEFAULT_REGISTRY = MetricsRegistry()


def get_registry() -> MetricsRegistry:
    """Return the process-wide unified MetricsRegistry singleton."""
    return _DEFAULT_REGISTRY


def render_prometheus_metrics(
    db_path: Path | str | None = None,
    *,
    runtime_snapshot: dict[str, Any] | None = None,
    audit_stats: dict[str, Any] | None = None,
    dead_letter_path: Path | str | None = None,
    timeout_s: float = _DEFAULT_PROBE_TIMEOUT_S,
) -> str:
    """Render unified Prometheus 0.0.4 metrics text."""
    return _DEFAULT_REGISTRY.render(
        db_path=db_path,
        runtime_snapshot=runtime_snapshot,
        audit_stats=audit_stats,
        dead_letter_path=dead_letter_path,
        timeout_s=timeout_s,
    )


def probe_readiness(
    db_path: Path | str | None = None,
    *,
    dead_letter_path: Path | str | None = None,
    worker_max_age_seconds: float | None = None,
    dlq_critical_threshold: int | None = None,
    timeout_s: float = _DEFAULT_PROBE_TIMEOUT_S,
) -> tuple[int, dict[str, Any]]:
    """Run non-blocking readiness checks and return ``(http_status, payload)``.

    Payload contains enum-only statuses with zero filesystem paths, exceptions,
    stack traces, secrets, or tenant counts (Rule 18).
    """
    bounded_timeout = max(0.1, min(float(timeout_s), _DEFAULT_PROBE_TIMEOUT_S))
    if worker_max_age_seconds is None:
        raw_max = os.environ.get("MEMORY_WORKER_MAX_AGE_SECONDS", "").strip()
        try:
            worker_max_age_seconds = float(raw_max) if raw_max else _DEFAULT_WORKER_MAX_AGE_S
        except ValueError:
            worker_max_age_seconds = _DEFAULT_WORKER_MAX_AGE_S
    if isinstance(worker_max_age_seconds, bool) or not _is_finite_number(worker_max_age_seconds) or worker_max_age_seconds <= 0:
        worker_max_age_seconds = _DEFAULT_WORKER_MAX_AGE_S

    if dlq_critical_threshold is None:
        raw_dlq = os.environ.get("MEMORY_AUDIT_DLQ_CRITICAL_THRESHOLD", "").strip()
        try:
            dlq_critical_threshold = int(raw_dlq) if raw_dlq else _DEFAULT_DLQ_CRITICAL_THRESHOLD
        except ValueError:
            dlq_critical_threshold = _DEFAULT_DLQ_CRITICAL_THRESHOLD
    if isinstance(dlq_critical_threshold, bool) or not isinstance(dlq_critical_threshold, int) or dlq_critical_threshold < 1:
        dlq_critical_threshold = _DEFAULT_DLQ_CRITICAL_THRESHOLD

    resolved_db = _resolve_db_path(db_path)
    checks: dict[str, str] = {
        "db": "unhealthy",
        "journal": "ok",
        "audit_dlq": "ok",
        "worker": "ok",
    }

    # 1. DB check (read-only, non-blocking)
    if resolved_db.exists() and resolved_db.is_file():
        conn: sqlite3.Connection | None = None
        try:
            conn = _open_readonly(resolved_db, timeout_s=bounded_timeout)
            conn.execute("SELECT 1").fetchone()
            conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
            checks["db"] = "ok"

            # 4. Worker heartbeat check (worker IDs only; fallback to cron_runs)
            try:
                hb_ts = _query_worker_last_ts(conn)
                if hb_ts is not None:
                    age = _parse_ts_age_seconds(hb_ts, time.time())
                    if age is None or age > float(worker_max_age_seconds):
                        checks["worker"] = "stale"
            except Exception:
                checks["worker"] = "stale"
        except Exception:
            checks["db"] = "unhealthy"
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    # 2. Journal check (failed == 0)
    journal_path = resolved_db.parent / "journal.db"
    if journal_path.exists():
        jconn: sqlite3.Connection | None = None
        try:
            jconn = _open_readonly(journal_path, timeout_s=bounded_timeout)
            f_row = jconn.execute(
                "SELECT COUNT(*) FROM write_journal WHERE status = 'failed'"
            ).fetchone()
            failed_count = int(f_row[0] or 0) if f_row is not None else 0
            if failed_count > 0:
                checks["journal"] = "failed"
        except sqlite3.OperationalError:
            checks["journal"] = "unhealthy"
        except Exception:
            checks["journal"] = "unhealthy"
        finally:
            if jconn is not None:
                try:
                    jconn.close()
                except Exception:
                    pass

    # 3. Audit dead-letter backlog check
    dlq_path = _resolve_dlq_path_for_db(resolved_db, dead_letter_path)
    dlq_count = _count_file_lines_bounded(dlq_path, max_lines=dlq_critical_threshold + 1)
    if dlq_count >= dlq_critical_threshold:
        checks["audit_dlq"] = "critical"

    statuses = set(checks.values())
    if "unhealthy" in statuses:
        return 503, {"status": "unhealthy", "checks": checks}
    if statuses & {"failed", "critical", "stale", "degraded"}:
        return 503, {"status": "degraded", "checks": checks}
    return 200, {"status": "ready", "checks": checks}


__all__ = [
    "DEFAULT_HTTP_BUCKETS",
    "DEFAULT_SEARCH_BUCKETS",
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
