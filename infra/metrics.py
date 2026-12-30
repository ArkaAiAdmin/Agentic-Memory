#!/usr/bin/env python3
"""Metrics collection and Prometheus export for Agentic Memory.

Tracks: save/search/delete latency, error rates, throughput.
Data sources:
  - memory_audit_log table (historical, from MCP tools)
  - In-process counters (live session counters)

Usage:
    # View stats
    venv/bin/python metrics.py

    # Export Prometheus format
    venv/bin/python metrics.py --prometheus

    # Reset counters
    venv/bin/python metrics.py --reset
"""
from __future__ import annotations

import logging
import math
import sys
import threading
import time
from collections import defaultdict
from pathlib import Path

logger = logging.getLogger(__name__)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from infra.memory_common import open_db


class _RuntimeCounters:
    """Thread-safe cardinality-bounded in-process counters for live metrics."""

    def __init__(self, max_labels: int = 100) -> None:
        self._lock = threading.Lock()
        self._max_labels = max(1, int(max_labels))
        self._known_labels: set[str] = set()
        self._counters: dict[str, int] = defaultdict(int)
        self._latencies: dict[str, list[float]] = defaultdict(list)
        self._start_time = time.time()

    def _bound_label_locked(self, name: str) -> str:
        s = str(name)[:128] if name is not None else "_other"
        if not s or s == "_other":
            return "_other"
        if s in self._known_labels:
            return s
        if len(self._known_labels) >= self._max_labels:
            return "_other"
        self._known_labels.add(s)
        return s

    def bound_label(self, name: str) -> str:
        with self._lock:
            return self._bound_label_locked(name)

    def inc(self, name: str, n: int = 1) -> None:
        with self._lock:
            self._counters[name] += n

    def record(self, name: str, latency_ms: float) -> None:
        if isinstance(latency_ms, bool) or not isinstance(latency_ms, (int, float)):
            return
        lat = float(latency_ms)
        if not math.isfinite(lat) or lat < 0.0:
            return
        with self._lock:
            bounded = self._bound_label_locked(name)
            self._counters[f"{bounded}_total"] += 1
            self._latencies[bounded].append(lat)
            if len(self._latencies[bounded]) > 1000:
                self._latencies[bounded] = self._latencies[bounded][-1000:]

    def snapshot(self) -> dict:
        with self._lock:
            uptime = time.time() - self._start_time
            counters = dict(self._counters)
            histograms = {}
            for name, lats in self._latencies.items():
                if lats:
                    sorted_lats = sorted(lats)
                    n = len(sorted_lats)
                    histograms[name] = {
                        "count": n,
                        "avg_ms": round(sum(lats) / n, 2),
                        "p50_ms": round(sorted_lats[n // 2], 2),
                        "p95_ms": round(sorted_lats[min(n - 1, int(n * 0.95))], 2),
                        "p99_ms": round(sorted_lats[min(n - 1, int(n * 0.99))], 2),
                        "max_ms": round(max(lats), 2),
                    }
            return {
                "uptime_seconds": round(uptime, 1),
                "counters": counters,
                "histograms": histograms,
            }

    def reset(self) -> None:
        with self._lock:
            self._known_labels.clear()
            self._counters.clear()
            self._latencies.clear()
            self._start_time = time.time()


_runtime = _RuntimeCounters()


def record_event(name: str, latency_ms: float | None = 0, error: bool = False) -> None:
    """Record a runtime event. Called from MCP tools / search / save.

    Records ``latency_ms == 0`` samples (only skips ``None``, negative,
    ``bool``, or non-finite values). Caps label cardinality consistently with
    ``MetricsRegistry``.
    """
    bounded = _runtime.bound_label(name)
    _runtime.inc("events_total")
    _runtime.inc(f"events_{bounded}")
    if error:
        _runtime.inc("errors_total")
        _runtime.inc(f"errors_{bounded}")
    if (
        latency_ms is not None
        and not isinstance(latency_ms, bool)
        and isinstance(latency_ms, (int, float))
        and math.isfinite(float(latency_ms))
        and float(latency_ms) >= 0.0
    ):
        _runtime.record(bounded, float(latency_ms))
        try:
            from infra.observability import get_registry

            get_registry().record_runtime_event(name, latency_ms=float(latency_ms), error=error)
            norm = str(name).lower()
            if "search" in norm:
                mode = "fts" if "fts" in norm else ("vector" if "vec" in norm else "hybrid")
                get_registry().record_search_duration(mode, float(latency_ms) / 1000.0)
        except Exception:
            pass
    else:
        try:
            from infra.observability import get_registry

            get_registry().record_runtime_event(name, latency_ms=None, error=error)
        except Exception:
            pass


def get_stats(db_path: Path | None = None) -> dict:
    """Aggregate metrics from audit log without poisoning DB counts with -1."""
    if db_path is None:
        from infra.infrastructure import resolve_active_memory_dir

        db_path = resolve_active_memory_dir() / "memory.db"

    with open_db(db_path, timeout=10.0) as conn:
        stats: dict = {}

        rows = conn.execute("""
            SELECT tool,
                   COUNT(*) as total,
                   AVG(latency_ms) as avg_latency,
                   MAX(latency_ms) as max_latency,
                   MIN(latency_ms) as min_latency,
                   SUM(CASE WHEN error IS NOT NULL THEN 1 ELSE 0 END) as errors
            FROM memory_audit_log
            GROUP BY tool
        """).fetchall()

        for tool, total, avg_lat, max_lat, min_lat, errors in rows:
            stats[tool] = {
                "total": total,
                "avg_latency_ms": round(avg_lat, 2) if avg_lat else 0,
                "max_latency_ms": round(max_lat, 2) if max_lat else 0,
                "min_latency_ms": round(min_lat, 2) if min_lat else 0,
                "errors": errors,
                "error_rate": round(errors / total * 100, 2) if total > 0 else 0,
            }

        time_range_row = conn.execute("""
            SELECT MIN(ts), MAX(ts) FROM memory_audit_log
        """).fetchone()

        if time_range_row is not None and time_range_row[0] and time_range_row[1]:
            window_seconds = time_range_row[1] - time_range_row[0]
            total_ops = sum(s["total"] for s in stats.values())
            stats["_summary"] = {
                "total_operations": total_ops,
                "window_seconds": round(window_seconds, 1),
                "throughput_ops_per_sec": round(total_ops / window_seconds, 4) if window_seconds > 0 else 0,
                "total_errors": sum(s["errors"] for s in stats.values()),
                "overall_error_rate": round(
                    sum(s["errors"] for s in stats.values()) / total_ops * 100, 2
                ) if total_ops > 0 else 0,
                "first_event": time_range_row[0],
                "last_event": time_range_row[1],
            }
        else:
            stats["_summary"] = {"total_operations": 0, "total_errors": 0}

        db_stats: dict[str, int] = {}
        db_errors: list[str] = []
        for table in ["memories", "memories_fts", "memory_embeddings", "kg_entities", "kg_edges"]:
            try:
                count_row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
                if count_row is not None:
                    db_stats[table] = int(count_row[0])
            except Exception as e:
                logger.warning("get_stats table %s unavailable: %s", table, e)
                db_errors.append(table)
        stats["_db"] = db_stats
        if db_errors:
            stats["_db_up"] = 0
            stats["_db_unavailable_tables"] = db_errors
        else:
            stats["_db_up"] = 1

        return stats


def format_prometheus(stats: dict, db_path: Path | None = None) -> str:
    """Export stats in strict Prometheus 0.0.4 text format via unified registry."""
    from infra.observability import escape_prom_label, get_registry

    rt = _runtime.snapshot()
    reg_snap = get_registry().snapshot_in_process()
    reg_event_totals = reg_snap.get("runtime_event_totals", {})
    # Avoid double-counting runtime counters already recorded into the registry.
    extra_counters = {
        k: v
        for k, v in rt["counters"].items()
        if k not in ("events_total", "errors_total")
        and k.endswith("_total")
        and k.removesuffix("_total") not in reg_event_totals
    }
    extra_hist = {
        k: v
        for k, v in rt["histograms"].items()
        if k not in reg_snap["runtime_latencies"]
    }
    blocks: list[str] = []
    base = get_registry().render(
        db_path=db_path,
        runtime_snapshot={"counters": extra_counters, "histograms": extra_hist},
        audit_stats=stats,
    ).strip()
    if base:
        blocks.append(base)

    # Preserve table-level gauge family from explicit stats["_db"] without -1 poisoning.
    db = stats.get("_db", {})
    if db:
        lines = [
            "# HELP memory_count Number of records by table.",
            "# TYPE memory_count gauge",
        ]
        for table, count in sorted(db.items()):
            if isinstance(count, bool) or not isinstance(count, (int, float)):
                continue
            if count < 0 or not math.isfinite(float(count)):
                continue
            lines.append(f'memory_count{{table="{escape_prom_label(table)}"}} {int(count)}')
        if len(lines) > 2:
            blocks.append("\n".join(lines))

    return ("\n\n".join(blocks) + "\n") if blocks else ""


def format_text(stats: dict) -> str:
    """Format stats as human-readable text."""
    lines = []
    lines.append("=== Agentic Memory Metrics ===\n")

    rt = _runtime.snapshot()
    lines.append(f"Uptime: {rt['uptime_seconds']}s")
    if rt["counters"]:
        lines.append("\n--- Runtime Counters ---")
        for k, v in sorted(rt["counters"].items()):
            lines.append(f"  {k}: {v}")
    if rt["histograms"]:
        lines.append("\n--- Runtime Latency ---")
        for name, h in sorted(rt["histograms"].items()):
            lines.append(
                f"  {name}: avg={h['avg_ms']}ms p50={h['p50_ms']}ms "
                f"p95={h['p95_ms']}ms p99={h['p99_ms']}ms max={h['max_ms']}ms (n={h['count']})"
            )

    summary = stats.get("_summary", {})
    lines.append("\n--- Audit Log Stats ---")
    lines.append(f"Total operations: {summary.get('total_operations', 0)}")
    lines.append(f"Total errors: {summary.get('total_errors', 0)}")
    lines.append(f"Overall error rate: {summary.get('overall_error_rate', 0)}%")
    lines.append(f"Throughput: {summary.get('throughput_ops_per_sec', 0)} ops/sec")

    lines.append("\n--- Per-Tool Stats ---")
    for tool, data in sorted(stats.items()):
        if tool.startswith("_"):
            continue
        lines.append(f"\n  {tool}:")
        lines.append(f"    Total:      {data['total']}")
        lines.append(f"    Avg Latency: {data['avg_latency_ms']}ms")
        lines.append(f"    Max Latency: {data['max_latency_ms']}ms")
        lines.append(f"    Errors:     {data['errors']} ({data['error_rate']}%)")

    db = stats.get("_db", {})
    lines.append("\n--- Database Stats ---")
    for table, count in db.items():
        lines.append(f"  {table}: {count:,}")

    return "\n".join(lines)


def main() -> None:
    if "--prometheus" in sys.argv:
        stats = get_stats()
        print(format_prometheus(stats), end="")
    elif "--runtime" in sys.argv:
        rt = _runtime.snapshot()
        print(f"Uptime: {rt['uptime_seconds']}s")
        for k, v in sorted(rt["counters"].items()):
            print(f"  {k}: {v}")
        for name, h in sorted(rt["histograms"].items()):
            print(f"  {name}: avg={h['avg_ms']}ms p50={h['p50_ms']}ms p95={h['p95_ms']}ms p99={h['p99_ms']}ms")
    elif "--reset" in sys.argv:
        _runtime.reset()
        try:
            from infra.observability import get_registry

            get_registry().reset()
        except Exception:
            pass
        print(
            "ERROR: Refusing to delete memory_audit_log rows (append-only SOC 2 audit log). "
            "In-process runtime counters were reset only.",
            file=sys.stderr,
        )
        sys.exit(2)
    else:
        stats = get_stats()
        print(format_text(stats))


if __name__ == "__main__":
    main()
