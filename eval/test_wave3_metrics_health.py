"""Wave 3 Lane W3-A adversarial tests: unified metrics registry, API observability,
standalone port 9464 exporter, mcp_metrics, and mcp_health.

Covers Vectors 1-8 from /tmp/wave-3-redteam-spec.md with a strict Prometheus
0.0.4 parser and non-vacuous assertions.
"""

from __future__ import annotations

import http.client
import json
import math
import os
import re
import socket
import sqlite3
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from infra import audit_sink_prom, metrics, metrics_server
from infra.api_server import APIServer
from infra.observability import (
    MAX_ROUTE_GROUP_LABELS,
    MAX_TOOL_LABELS,
    OTHER_LABEL,
    MetricsRegistry,
    get_registry,
    probe_readiness,
    render_prometheus_metrics,
)

_METRIC_NAME_RE = re.compile(r"^[a-zA-Z_:][a-zA-Z0-9_:]*$")
_LABEL_NAME_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
_SAMPLE_RE = re.compile(
    r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{((?:[a-zA-Z_][a-zA-Z0-9_]*=\"(?:\\.|[^\"\\])*\"(?:,)?)*)\})?\s+(\S+)$"
)
_LABEL_PAIR_RE = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:\\.|[^"\\])*)"')

_TEST_TOKEN = "w3_test_token_" + "a" * 32


def parse_prometheus_004(text: str) -> dict[str, dict]:
    """Strict Prometheus 0.0.4 exposition parser.

    Enforces:
      - No ``# EOF`` footer (OpenMetrics-only)
      - No ``\\r`` characters
      - Each metric family has at most one ``# HELP`` and one ``# TYPE``
      - ``# HELP``/``# TYPE`` appear immediately above their family's samples
      - Valid RFC-escaped quoted label values
      - Finite numeric values (no NaN/Inf/+Inf/-Inf)
    """
    assert "\r" not in text, "CR character forbidden in Prometheus 0.0.4 output"
    families: dict[str, dict] = {}
    seen_help: set[str] = set()
    seen_type: set[str] = set()
    current_header_family: str | None = None
    active_sample_family: str | None = None

    for lineno, line in enumerate(text.splitlines(), 1):
        assert line.strip() != "# EOF", f"Line {lineno}: # EOF forbidden in 0.0.4"
        if not line.strip():
            current_header_family = None
            active_sample_family = None
            continue
        if line.startswith("# HELP "):
            parts = line.split(" ", 3)
            assert len(parts) >= 3, f"Line {lineno}: malformed # HELP"
            fam = parts[2]
            assert _METRIC_NAME_RE.match(fam), f"Line {lineno}: bad metric name {fam!r}"
            assert fam not in seen_help, f"Line {lineno}: duplicate # HELP for {fam}"
            seen_help.add(fam)
            families.setdefault(fam, {"type": None, "samples": []})
            current_header_family = fam
            active_sample_family = fam
            continue
        if line.startswith("# TYPE "):
            parts = line.split(" ", 3)
            assert len(parts) == 4, f"Line {lineno}: malformed # TYPE"
            fam, mtype = parts[2], parts[3]
            assert mtype in ("counter", "gauge", "histogram", "summary", "untyped")
            assert fam not in seen_type, f"Line {lineno}: duplicate # TYPE for {fam}"
            assert current_header_family in (None, fam), (
                f"Line {lineno}: # TYPE {fam} out of order after {current_header_family}"
            )
            seen_type.add(fam)
            families.setdefault(fam, {"type": None, "samples": []})["type"] = mtype
            current_header_family = fam
            active_sample_family = fam
            continue
        assert not line.startswith("#"), f"Line {lineno}: unexpected comment line {line!r}"

        m = _SAMPLE_RE.match(line)
        assert m is not None, f"Line {lineno}: invalid sample syntax: {line!r}"
        metric_name, raw_labels, raw_val = m.group(1), m.group(2) or "", m.group(3)
        fval = float(raw_val)
        assert math.isfinite(fval), f"Line {lineno}: non-finite value {raw_val!r} for {metric_name}"

        labels: dict[str, str] = {}
        if raw_labels:
            pos = 0
            for lm in _LABEL_PAIR_RE.finditer(raw_labels):
                assert lm.start() == pos, f"Line {lineno}: bad label framing in {raw_labels!r}"
                lk, lv = lm.group(1), lm.group(2)
                assert _LABEL_NAME_RE.match(lk), f"Line {lineno}: invalid label name {lk!r}"
                labels[lk] = lv
                pos = lm.end()
                if pos < len(raw_labels):
                    assert raw_labels[pos] == ",", f"Line {lineno}: missing comma in {raw_labels!r}"
                    pos += 1
            assert pos == len(raw_labels), f"Line {lineno}: trailing garbage in {raw_labels!r}"

        # Resolve family name for histogram suffixes
        fam = metric_name
        if fam not in seen_type:
            for sfx in ("_bucket", "_sum", "_count"):
                if metric_name.endswith(sfx) and metric_name[: -len(sfx)] in seen_type:
                    fam = metric_name[: -len(sfx)]
                    break
        assert fam in seen_help and fam in seen_type, (
            f"Line {lineno}: sample {metric_name} missing preceding # HELP/# TYPE"
        )
        assert active_sample_family == fam, (
            f"Line {lineno}: sample {metric_name} ungrouped (active={active_sample_family}, fam={fam})"
        )
        if families[fam]["type"] == "counter":
            assert fval >= 0, f"Line {lineno}: negative counter {metric_name}={fval}"
        families[fam]["samples"].append((metric_name, labels, fval))

    assert families, "Expected non-empty Prometheus exposition"
    return families


def _create_healthy_db(db_path: Path) -> None:
    from infra.db import open_db

    with open_db(db_path, write=True) as conn:
        conn.execute(
            "INSERT INTO memories (id, content, category, tier, source_file) "
            "VALUES ('m1', 'hello', 'lessons', 'hot', 'lessons/m1.md')"
        )
        conn.execute("INSERT INTO kg_entities (name, entity_type) VALUES ('a', 'concept'), ('b', 'concept')")
        ids = [r[0] for r in conn.execute("SELECT id FROM kg_entities ORDER BY id").fetchall()]
        conn.execute(
            "INSERT INTO kg_edges (source_id, target_id, relation) VALUES (?, ?, 'related')",
            (ids[0], ids[1]),
        )
        conn.execute(
            "INSERT INTO memory_audit_log (ts, tool, latency_ms, error) VALUES (?, 'memory_search', 12.5, NULL)",
            (time.time(),),
        )
        conn.execute(
            "INSERT OR REPLACE INTO agent_heartbeats (agent_id, last_heartbeat) VALUES ('worker', ?)",
            (time.time(),),
        )
        conn.commit()


def _create_journal_db(db_dir: Path, *, failed: int = 0, pending: int = 0) -> Path:
    jpath = db_dir / "journal.db"
    conn = sqlite3.connect(str(jpath))
    conn.execute(
        "CREATE TABLE IF NOT EXISTS write_journal ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, status TEXT NOT NULL, created_at TEXT DEFAULT (datetime('now')))"
    )
    for _ in range(pending):
        conn.execute("INSERT INTO write_journal (status) VALUES ('pending')")
    for _ in range(failed):
        conn.execute("INSERT INTO write_journal (status) VALUES ('failed')")
    conn.commit()
    conn.close()
    return jpath


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _http_req(port: int, method: str, path: str, headers: dict[str, str] | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
    try:
        conn.request(method, path, headers=headers or {})
        resp = conn.getresponse()
        body = resp.read()
        return resp.status, dict(resp.getheaders()), body
    finally:
        conn.close()


def _http_req_non_ascii_auth(port: int, path: str, raw_header_bytes: bytes) -> tuple[int, bytes]:
    with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
        req = (
            f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n".encode("ascii")
            + b"Authorization: "
            + raw_header_bytes
            + b"\r\nConnection: close\r\n\r\n"
        )
        sock.sendall(req)
        chunks = []
        while True:
            data = sock.recv(4096)
            if not data:
                break
            chunks.append(data)
    raw = b"".join(chunks)
    head, _, body = raw.partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n", 1)[0].decode("latin-1", errors="replace")
    code = int(status_line.split(" ")[1])
    return code, body


class TestVector1LabelInjectionAnd004:
    def test_label_injection_escaped_and_strict_004(self, tmp_path: Path, monkeypatch):
        db = tmp_path / "memory.db"
        _create_healthy_db(db)
        reg = MetricsRegistry()
        evil = 'tool"\nfake_metric 999\\end\r'
        reg.record_runtime_event(evil, latency_ms=1.5)
        reg.record_http_request(evil, 200, 0.01)
        reg.record_runtime_event("bad_nan", latency_ms=float("nan"))
        reg.record_runtime_event("bad_inf", latency_ms=float("inf"))

        sink = audit_sink_prom.PrometheusAuditSink()
        sink.emit({"tool": 'sink"\ninjected_metric 1\\ok\r', "error": None})
        monkeypatch.setattr(audit_sink_prom, "PROM_AUDIT_SINK_TEXT", sink.render())

        text = reg.render(db_path=db)
        assert "fake_metric" not in [ln.split()[0] for ln in text.splitlines() if ln and not ln.startswith("#")]
        assert "injected_metric" not in [ln.split()[0] for ln in text.splitlines() if ln and not ln.startswith("#")]
        fams = parse_prometheus_004(text)
        assert "fake_metric" not in fams
        assert "injected_metric" not in fams
        assert "agentic_memory_up" in fams
        assert "agentic_memory_audit_drops_total" in fams
        assert "memory_audit_sink_events_total" in fams
        # Ensure escaped value appears intact inside single label
        rt_labels = [lbl["event"] for _, lbl, _ in fams["memory_runtime_events_total"]["samples"]]
        assert any(r'\"' in lv and r"\n" in lv and r"\\" in lv for lv in rt_labels)


class TestVector2CardinalityDoS:
    def test_5000_unique_labels_capped_via_other(self, tmp_path: Path):
        db = tmp_path / "memory.db"
        _create_healthy_db(db)
        reg = MetricsRegistry()
        for i in range(5000):
            reg.record_runtime_event(f"tool_{i}", latency_ms=0.5)
            reg.record_http_request(f"route_{i}", 200, 0.01)

        text = reg.render(db_path=db)
        fams = parse_prometheus_004(text)
        # Runtime events include events_total/events_<tool>/_total -> filter to *_total per-tool entries
        tool_labels = {
            lbl["event"]
            for _, lbl, _ in fams["memory_runtime_events_total"]["samples"]
            if lbl["event"].startswith("tool_") or lbl["event"] == OTHER_LABEL
        }
        assert OTHER_LABEL in tool_labels
        assert len(tool_labels) <= MAX_TOOL_LABELS + 1

        route_labels = {
            lbl["route_group"]
            for _, lbl, _ in fams["agentic_memory_http_requests_total"]["samples"]
        }
        assert OTHER_LABEL in route_labels
        assert len(route_labels) <= MAX_ROUTE_GROUP_LABELS + 1


class TestVector3ApiServerAuthAndXffSpoof:
    def test_apiserver_metrics_auth_xff_head_healthz_readyz(self, tmp_path: Path):
        db = tmp_path / "memory.db"
        _create_healthy_db(db)
        _create_journal_db(tmp_path, failed=0, pending=0)
        get_registry().reset()

        srv = APIServer(
            db_path=db,
            agent_id="tester",
            host="127.0.0.1",
            port=_free_port(),
            token=_TEST_TOKEN,
            auth_mode="closed",
            trust_proxy=False,
        )
        srv.start()
        try:
            # Positive pre-condition: /healthz and /readyz work unauthenticated
            st, hdrs, body = _http_req(srv.port, "GET", "/healthz")
            assert st == 200
            assert json.loads(body) == {"status": "alive"}
            assert str(db) not in body.decode()

            st_h, _, body_h = _http_req(srv.port, "HEAD", "/healthz")
            assert st_h == 200
            assert body_h == b""

            st_r, _, body_r = _http_req(srv.port, "GET", "/readyz")
            assert st_r == 200
            assert json.loads(body_r)["status"] == "ready"
            assert str(db) not in body_r.decode()

            # Legacy /health still returns 200 with required kernel v1 keys
            st_leg, _, body_leg = _http_req(srv.port, "GET", "/health")
            assert st_leg == 200
            assert json.loads(body_leg)["db_ok"] is True

            # Unauthenticated /metrics rejected (even with spoofed X-Forwarded-For!)
            st1, _, b1 = _http_req(srv.port, "GET", "/metrics")
            assert st1 == 401
            assert b"agentic_memory_up" not in b1

            st2, _, b2 = _http_req(
                srv.port, "GET", "/metrics", headers={"X-Forwarded-For": "127.0.0.1"}
            )
            assert st2 == 401
            assert b"agentic_memory_up" not in b2

            # Non-ASCII Authorization header -> 401 (never 500)
            st_na, b_na = _http_req_non_ascii_auth(
                srv.port, "/metrics", "Bearer café".encode("utf-8")
            )
            assert st_na == 401
            assert b"agentic_memory_up" not in b_na

            # Authorized /metrics with query string -> 200 valid 0.0.4
            st_ok, h_ok, b_ok = _http_req(
                srv.port,
                "GET",
                "/metrics?foo=bar",
                headers={"Authorization": f"Bearer {_TEST_TOKEN}"},
            )
            assert st_ok == 200
            ctype = {k.lower(): v for k, v in h_ok.items()}["content-type"]
            assert ctype == "text/plain; version=0.0.4; charset=utf-8"
            fams = parse_prometheus_004(b_ok.decode("utf-8"))
            assert "agentic_memory_up" in fams
            assert "agentic_memory_auth_decisions_total" in fams
            assert "agentic_memory_http_requests_total" in fams

            # HEAD /metrics returns headers only
            st_hm, h_hm, b_hm = _http_req(
                srv.port,
                "HEAD",
                "/metrics",
                headers={"Authorization": f"Bearer {_TEST_TOKEN}"},
            )
            assert st_hm == 200
            assert b_hm == b""
            assert "0.0.4" in {k.lower(): v for k, v in h_hm.items()}["content-type"]
        finally:
            srv.stop()


class TestVector4ReadyzDegradationMatrix:
    def test_healthy_precondition_then_all_faults(self, tmp_path: Path):
        db = tmp_path / "memory.db"
        _create_healthy_db(db)
        _create_journal_db(tmp_path, failed=0)
        st, p = probe_readiness(db_path=db, worker_max_age_seconds=300, dlq_critical_threshold=10)
        assert st == 200 and p["status"] == "ready"
        assert set(p.keys()) == {"status", "checks"}

        # 1. Missing DB
        st, p = probe_readiness(db_path=tmp_path / "missing.db")
        assert st == 503 and p["checks"]["db"] == "unhealthy"

        # 2. Corrupt DB
        bad_db = tmp_path / "corrupt.db"
        bad_db.write_bytes(b"not a sqlite database" * 20)
        st, p = probe_readiness(db_path=bad_db)
        assert st == 503 and p["checks"]["db"] == "unhealthy"

        # 3. Locked/failing DB
        with patch("infra.observability.metrics_registry._open_readonly", side_effect=sqlite3.OperationalError("database is locked")):
            st, p = probe_readiness(db_path=db)
            assert st == 503 and p["checks"]["db"] == "unhealthy"

        # 4. Failed journal entry
        _create_journal_db(tmp_path, failed=2)
        st, p = probe_readiness(db_path=db)
        assert st == 503 and p["status"] == "degraded" and p["checks"]["journal"] == "failed"
        _create_journal_db(tmp_path, failed=0)

        # 5. Critical audit DLQ
        dlq = tmp_path / "audit_sink_dead_letter.jsonl"
        dlq.write_text("\n".join('{"event":"x"}' for _ in range(15)) + "\n", encoding="utf-8")
        st, p = probe_readiness(db_path=db, dead_letter_path=dlq, dlq_critical_threshold=10)
        assert st == 503 and p["checks"]["audit_dlq"] == "critical"
        dlq.unlink()

        # 6. Stale worker heartbeat
        conn = sqlite3.connect(str(db))
        conn.execute("UPDATE agent_heartbeats SET last_heartbeat = ?", (time.time() - 9999,))
        conn.commit()
        conn.close()
        st, p = probe_readiness(db_path=db, worker_max_age_seconds=60)
        assert st == 503 and p["checks"]["worker"] == "stale"

        # Verify enum-only payload (no paths, counts, or exceptions)
        raw = json.dumps(p)
        assert str(tmp_path) not in raw
        assert "9999" not in raw


class TestVector5Rule18NoPathOrSecretLeak:
    def test_no_secret_or_path_on_db_error(self, tmp_path: Path):
        secret_path = "/secret/path/memory.db"
        secret_tok = "sk-test-1234567890"
        exc = RuntimeError(f"failed opening {secret_path} with {secret_tok}")

        with patch("infra.observability.metrics_registry._open_readonly", side_effect=exc):
            st, payload = probe_readiness(db_path=tmp_path / "missing.db")
            assert st == 503
            p_raw = json.dumps(payload)
            assert secret_path not in p_raw and secret_tok not in p_raw and "Traceback" not in p_raw

            prom = render_prometheus_metrics(db_path=tmp_path / "missing.db")
            assert secret_path not in prom and secret_tok not in prom and "# error:" not in prom
            assert "agentic_memory_up 0" in prom
            parse_prometheus_004(prom)

        # mcp_health sanitizes exceptions
        from mcp_surface import mcp_health

        with patch("mcp_surface.mcp_health._open_readonly", side_effect=exc):
            db = tmp_path / "memory.db"
            db.write_bytes(b"")
            res = mcp_health._check_database(db)
            assert res["status"] == "red"
            assert secret_path not in res["details"] and secret_tok not in res["details"]
            s_res = mcp_health._check_search(db)
            assert secret_path not in s_res["details"] and secret_tok not in s_res["details"]


class TestVector6ConcurrencyStress:
    def test_8_writers_4_readers_monotonic_and_valid_004(self, tmp_path: Path):
        db = tmp_path / "memory.db"
        _create_healthy_db(db)
        reg = MetricsRegistry()
        errors: list[Exception] = []
        stop_evt = threading.Event()
        per_writer = 200

        def writer(idx: int) -> None:
            try:
                for _ in range(per_writer):
                    reg.record_auth_decision("allow")
                    reg.record_http_request("memories", 200, 0.005)
                    reg.record_runtime_event(f"op_{idx % 4}", latency_ms=2.0)
            except Exception as e:
                errors.append(e)

        def reader() -> None:
            try:
                last_allow = -1
                while not stop_evt.is_set():
                    text = reg.render(db_path=db)
                    fams = parse_prometheus_004(text)
                    allow_vals = [
                        v
                        for _, lbl, v in fams["agentic_memory_auth_decisions_total"]["samples"]
                        if lbl["decision"] == "allow"
                    ]
                    assert len(allow_vals) == 1
                    assert allow_vals[0] >= last_allow
                    last_allow = allow_vals[0]
            except Exception as e:
                errors.append(e)

        readers = [threading.Thread(target=reader) for _ in range(4)]
        writers = [threading.Thread(target=writer, args=(i,)) for i in range(8)]
        for t in readers + writers:
            t.start()
        for t in writers:
            t.join(timeout=10.0)
        stop_evt.set()
        for t in readers:
            t.join(timeout=10.0)

        assert not errors, f"Concurrency errors: {errors}"
        final_fams = parse_prometheus_004(reg.render(db_path=db))
        allow_total = [
            v
            for _, lbl, v in final_fams["agentic_memory_auth_decisions_total"]["samples"]
            if lbl["decision"] == "allow"
        ][0]
        assert allow_total == 8 * per_writer


class TestVector7Port9464AndMetricsPy:
    def test_metrics_server_auth_head_query_bad_inputs(self, tmp_path: Path):
        db = tmp_path / "memory.db"
        _create_healthy_db(db)

        for bad_port in (True, False, 0, -1, 70000, "9464"):
            with pytest.raises(ValueError):
                metrics_server.validate_port(bad_port)

        with pytest.raises(ValueError):
            metrics_server.create_metrics_server(host="0.0.0.0", port=_free_port(), db_path=db, token="")

        sym = tmp_path / "tok_link"
        real = tmp_path / "tok_real"
        real.write_text(_TEST_TOKEN, encoding="utf-8")
        sym.symlink_to(real)
        with pytest.raises(ValueError):
            metrics_server._read_token_file(str(sym))

        srv = metrics_server.create_metrics_server(
            host="127.0.0.1", port=_free_port(), db_path=db, token=_TEST_TOKEN
        )
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            st, _, body = _http_req(
                port,
                "GET",
                "/metrics?foo=bar",
                headers={"Authorization": f"Bearer {_TEST_TOKEN}"},
            )
            assert st == 200
            fams = parse_prometheus_004(body.decode("utf-8"))
            assert "agentic_memory_db_size_bytes" in fams

            st_h, _, body_h = _http_req(
                port,
                "HEAD",
                "/metrics",
                headers={"Authorization": f"Bearer {_TEST_TOKEN}"},
            )
            assert st_h == 200 and body_h == b""

            st_na, _ = _http_req_non_ascii_auth(port, "/metrics", "Bearer café".encode("utf-8"))
            assert st_na == 401

            st_big, _, _ = _http_req(port, "GET", "/" + "a" * 5000)
            assert st_big == 400
        finally:
            srv.shutdown()
            srv.server_close()

    def test_metrics_py_zero_latency_and_no_negative_one_poisoning(self, tmp_path: Path):
        db = tmp_path / "memory.db"
        _create_healthy_db(db)
        metrics._runtime.reset()
        get_registry().reset()
        metrics.record_event("foo_total_bar", latency_ms=0, error=False)
        snap = metrics._runtime.snapshot()
        assert snap["histograms"]["foo_total_bar"]["count"] == 1

        stats = metrics.get_stats(db_path=db)
        assert stats["_db_up"] == 1
        assert all(v >= 0 for v in stats["_db"].values())

        # Direct format_prometheus check guarantees negative counts are stripped too
        stats_bad = dict(stats)
        stats_bad["_db"] = {"memories": 1, "kg_edges": -1}
        prom = metrics.format_prometheus(stats_bad, db_path=db)
        fams = parse_prometheus_004(prom)
        ev_labels = {lbl["event"] for _, lbl, _ in fams["memory_runtime_events_total"]["samples"]}
        assert "foo_total_bar" in ev_labels
        mc_tables = {lbl["table"]: v for _, lbl, v in fams["memory_count"]["samples"]}
        assert mc_tables == {"memories": 1.0}


class TestVector8McpMetricsAndMcpHealth:
    def test_mcp_metrics_auth_validation_and_no_started_lie(self, monkeypatch):
        from mcp_surface import mcp_metrics

        assert mcp_metrics._resolve_metrics_script().exists()
        assert mcp_metrics._resolve_metrics_script() == Path(__file__).resolve().parent.parent / "metrics_server.py"

        # Invalid action & hostile ports (_err returns "Error [CODE]: message")
        monkeypatch.setenv("MEMORY_AUTH_MODE", "open")
        res_act = mcp_metrics.memory_metrics_server(action="rm", port=9464)
        assert res_act.startswith("Error [INVALID_ARGUMENT]:")

        for bad_port in (True, 0, 70000):
            res_p = mcp_metrics.memory_metrics_server(action="status", port=bad_port)
            assert res_p.startswith("Error [INVALID_ARGUMENT]:")

        # Closed mode unauthorized denied
        monkeypatch.setenv("MEMORY_AUTH_MODE", "closed")
        with patch("infra.authorizer.mcp_authorize", return_value=False):
            res_auth = mcp_metrics.memory_metrics_server(action="start", port=9464)
            assert res_auth.startswith("Error [AUTHORIZATION_DENIED]:")

        # Failing startup must not lie "started"
        dead_proc = MagicMock()
        dead_proc.poll.return_value = 1
        dead_proc.pid = 99999
        monkeypatch.setenv("MEMORY_AUTH_MODE", "open")
        with patch("infra.authorizer.mcp_authorize", return_value=True), patch(
            "mcp_surface.mcp_metrics.subprocess.Popen", return_value=dead_proc
        ):
            res_fail = mcp_metrics.memory_metrics_server(action="start", port=_free_port())
            assert res_fail.startswith("Error [DB_ERROR]:")
            assert "readiness probe" in res_fail
            assert "started" not in res_fail.lower()
            assert "metrics_server.py" not in res_fail

        # Dead PID on status/stop
        mcp_metrics._METRICS_PROCESS = dead_proc
        with patch("infra.authorizer.mcp_authorize", return_value=True):
            res_st = json.loads(mcp_metrics.memory_metrics_server(action="status", port=9464))
        assert res_st["status"] == "not_running"

    def test_mcp_health_readonly_and_auto_save_keys(self, tmp_path: Path):
        from mcp_surface import mcp_health

        db = tmp_path / "memory.db"
        _create_healthy_db(db)
        conn = mcp_health._open_readonly(db, timeout_s=2.0)
        try:
            # Must be strictly read-only (PRAGMA journal_mode=WAL must NOT run)
            with pytest.raises(sqlite3.OperationalError):
                conn.execute("CREATE TABLE should_fail (x INT)")
        finally:
            conn.close()

        # Reconciled auto_save keys
        with patch(
            "background.auto_save.health_check",
            return_value={"healthy": True, "auto_save_recent": 4, "db_writable": True, "db_error": None},
        ):
            r_ok = mcp_health._check_auto_save()
            assert r_ok["status"] == "green" and "4 saves" in r_ok["details"]

        with patch(
            "background.auto_save.health_check",
            return_value={
                "healthy": False,
                "auto_save_recent": 0,
                "db_writable": False,
                "db_error": "/secret/path/memory.db locked",
            },
        ):
            r_err = mcp_health._check_auto_save()
            assert r_err["status"] == "red"
            assert "/secret/path" not in r_err["details"]


class TestR2RemediationsLive:
    """Live, unmocked regression tests for Wave 3 R1 P0/P1/P2/NIT fixes."""

    def test_p0_1_root_metrics_server_cli_help_and_sigterm(self, tmp_path: Path):
        import signal
        import subprocess
        import sys

        root = Path(__file__).resolve().parent.parent
        entry = root / "metrics_server.py"
        # --help exits 0 with non-empty usage output
        help_proc = subprocess.run(
            [sys.executable, str(entry), "--help"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert help_proc.returncode == 0
        assert "Agentic Memory Prometheus exporter" in help_proc.stdout

        # P2-4: real subprocess rejects symlink token file with exit code 2
        db = tmp_path / "memory.db"
        _create_healthy_db(db)
        real_tok = tmp_path / "real.tok"
        real_tok.write_text(_TEST_TOKEN, encoding="utf-8")
        sym_tok = tmp_path / "sym.tok"
        sym_tok.symlink_to(real_tok)
        sym_proc = subprocess.run(
            [sys.executable, str(entry), "--port", str(_free_port()), "--db", str(db), "--token-file", str(sym_tok)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert sym_proc.returncode == 2
        assert "symlink" in sym_proc.stderr.lower()

        # Real subprocess binds ephemeral port, serves /healthz and fails closed on /metrics, exits 0 on SIGTERM
        port = _free_port()
        proc = subprocess.Popen(
            [
                sys.executable,
                str(entry),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--db",
                str(db),
                "--token-file",
                str(real_tok),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 5.0
            alive = False
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    break
                try:
                    st, _, body = _http_req(port, "GET", "/healthz")
                    if st == 200 and json.loads(body) == {"status": "alive"}:
                        alive = True
                        break
                except Exception:
                    time.sleep(0.05)
            assert alive, f"metrics_server failed to bind port {port}"

            st_unauth, _, _ = _http_req(port, "GET", "/metrics")
            assert st_unauth == 401
            st_auth, _, body_auth = _http_req(
                port, "GET", "/metrics", headers={"Authorization": f"Bearer {_TEST_TOKEN}"}
            )
            assert st_auth == 200
            assert "agentic_memory_up" in parse_prometheus_004(body_auth.decode("utf-8"))

            proc.send_signal(signal.SIGTERM)
            rc = proc.wait(timeout=5)
            assert rc == 0
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

    def test_p0_2_metrics_server_default_closed_and_whitespace_token(self, tmp_path: Path, monkeypatch):
        db = tmp_path / "memory.db"
        _create_healthy_db(db)
        monkeypatch.delenv("MEMORY_API_TOKEN", raising=False)
        monkeypatch.delenv("MEMORY_API_TOKEN_FILE", raising=False)
        monkeypatch.delenv("MEMORY_AUTH_MODE", raising=False)

        with pytest.raises(ValueError):
            metrics_server.create_metrics_server(
                host="127.0.0.1", port=_free_port(), db_path=db, auth_mode="bogus"
            )
        with pytest.raises(ValueError):
            metrics_server.create_metrics_server(
                host="0.0.0.0", port=_free_port(), db_path=db, token="   "
            )
        with pytest.raises(ValueError):
            metrics_server.create_metrics_server(
                host="127.0.0.1", port=_free_port(), db_path=db, token="abc\ndef"
            )

        # Default closed mode with blank token on loopback MUST fail closed (401)
        srv = metrics_server.create_metrics_server(
            host="127.0.0.1", port=_free_port(), db_path=db, token=""
        )
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            st, _, body = _http_req(port, "GET", "/metrics")
            assert st == 401
            assert b"agentic_memory_up" not in body
        finally:
            srv.shutdown()
            srv.server_close()

    def test_p0_3_real_sync_server_healthz_and_readyz(self, tmp_path: Path, monkeypatch):
        from docker import healthcheck
        from infra.sync_server import SyncServer

        db = tmp_path / "memory.db"
        _create_healthy_db(db)
        _create_journal_db(tmp_path, failed=0)
        monkeypatch.setenv("MEMORY_SYNC_TOKEN", _TEST_TOKEN)
        srv = SyncServer(
            db_path=str(db),
            agent_id="sync-test",
            host="127.0.0.1",
            port=_free_port(),
        )
        srv.start()
        try:
            st_z, _, body_z = _http_req(srv.port, "GET", "/healthz")
            assert st_z == 200 and json.loads(body_z) == {"status": "alive"}
            st_hz, _, body_hz = _http_req(srv.port, "HEAD", "/healthz")
            assert st_hz == 200 and body_hz == b""
            st_r, _, body_r = _http_req(srv.port, "GET", "/readyz")
            assert st_r == 200 and json.loads(body_r)["status"] == "ready"
            assert healthcheck.check_http_readyz(f"http://127.0.0.1:{srv.port}/readyz") is True

            _create_journal_db(tmp_path, failed=2)
            st_deg, _, body_deg = _http_req(srv.port, "GET", "/readyz")
            assert st_deg == 503 and json.loads(body_deg)["status"] == "degraded"
            assert healthcheck.check_http_readyz(f"http://127.0.0.1:{srv.port}/readyz") is False
        finally:
            srv.stop()

    def test_p1_1_no_xff_loopback_bypass_and_no_dns(self, tmp_path: Path):
        from infra.api_observability import ObservabilityMixin

        db = tmp_path / "memory.db"
        _create_healthy_db(db)
        with patch("socket.getaddrinfo", side_effect=AssertionError("DNS must not be called")):
            # Non-loopback peer spoofing X-Forwarded-For: 127.0.0.1 with trust_proxy=True
            h = object.__new__(ObservabilityMixin)
            h.server = type(
                "S",
                (),
                {"auth_mode": "open", "host": "127.0.0.1", "token": "", "trust_proxy": True, "insecure_loopback": False},
            )()
            h.client_address = ("203.0.113.5", 12345)
            h.headers = {"X-Forwarded-For": "127.0.0.1"}
            assert h._obs_authorize_metrics() is False

            # Loopback proxy forwarding non-loopback client (rightmost IP wins)
            h.client_address = ("127.0.0.1", 12345)
            h.headers = {"X-Forwarded-For": "127.0.0.1, 203.0.113.5"}
            assert h._obs_authorize_metrics() is False

            # Standalone MetricsHandler rejects spoofed XFF from non-loopback peer
            mh = object.__new__(metrics_server.MetricsHandler)
            mh.server = type(
                "S",
                (),
                {
                    "auth_mode": "open",
                    "bind_host": "127.0.0.1",
                    "auth_token": "",
                    "trust_proxy": True,
                    "allow_unauth_non_loopback": False,
                },
            )()
            mh.client_address = ("203.0.113.5", 12345)
            mh.headers = {"X-Forwarded-For": "127.0.0.1"}
            assert mh._authorized_for_metrics() is False

    def test_p1_2_metrics_py_cardinality_and_reserved_names(self, tmp_path: Path):
        db = tmp_path / "memory.db"
        _create_healthy_db(db)
        metrics._runtime.reset()
        get_registry().reset()
        for i in range(250):
            metrics.record_event(f"tool_{i}", latency_ms=1.0)
        metrics.record_event("events", latency_ms=2.0)
        metrics.record_event("errors", latency_ms=3.0, error=True)

        stats = metrics.get_stats(db_path=db)
        prom = metrics.format_prometheus(stats, db_path=db)
        fams = parse_prometheus_004(prom)
        ev_labels = {lbl["event"] for _, lbl, _ in fams["memory_runtime_events_total"]["samples"]}
        assert OTHER_LABEL in ev_labels
        assert len(ev_labels) <= MAX_TOOL_LABELS + 1
        agg = {lbl["kind"]: v for _, lbl, v in fams["memory_runtime_events_aggregate_total"]["samples"]}
        assert agg["events"] == 252.0
        assert agg["errors"] == 1.0
        # Per-event "events" / "errors" must not collide with aggregate 252 / 1
        ev_vals = {lbl["event"]: v for _, lbl, v in fams["memory_runtime_events_total"]["samples"]}
        if "events" in ev_vals:
            assert ev_vals["events"] == 1.0
        if "errors" in ev_vals:
            assert ev_vals["errors"] == 1.0

    def test_p1_3_ami_heartbeat_does_not_mask_dead_worker(self, tmp_path: Path):
        db = tmp_path / "memory.db"
        _create_healthy_db(db)
        conn = sqlite3.connect(str(db))
        conn.execute("DELETE FROM agent_heartbeats")
        conn.execute(
            "INSERT INTO agent_heartbeats (agent_id, last_heartbeat) VALUES ('ami', ?)",
            (time.time(),),
        )
        conn.execute(
            "INSERT INTO agent_heartbeats (agent_id, last_heartbeat) VALUES ('worker', ?)",
            (time.time() - 3600,),
        )
        conn.commit()
        conn.close()

        st, payload = probe_readiness(db_path=db, worker_max_age_seconds=300)
        assert st == 503 and payload["checks"]["worker"] == "stale"

        # Fallback to fresh cron_runs background_worker when worker heartbeat row is absent
        from datetime import datetime, timezone

        conn = sqlite3.connect(str(db))
        conn.execute("DELETE FROM agent_heartbeats WHERE agent_id = 'worker'")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS cron_runs (job_name TEXT, started_at TEXT, status TEXT, duration_ms INT)"
        )
        conn.execute(
            "INSERT INTO cron_runs (job_name, started_at, status, duration_ms) VALUES ('background_worker', ?, 'completed', 100)",
            (datetime.now(timezone.utc).isoformat(),),
        )
        conn.commit()
        conn.close()
        st2, payload2 = probe_readiness(db_path=db, worker_max_age_seconds=300)
        assert st2 == 200 and payload2["checks"]["worker"] == "ok"

    def test_p1_4_token_file_loader_and_config_consumption(self, tmp_path: Path, monkeypatch):
        from infra import config as cfg_mod
        from infra.api_token import read_token_file, resolve_api_token_from_env

        tok_file = tmp_path / ".api_token"
        tok_file.write_text(_TEST_TOKEN + "\n", encoding="utf-8")
        sym = tmp_path / "sym_tok"
        sym.symlink_to(tok_file)
        bad = tmp_path / "bad_tok"
        bad.write_text("line1\nline2", encoding="utf-8")

        assert read_token_file(tok_file) == _TEST_TOKEN
        with pytest.raises(ValueError):
            read_token_file(sym)
        with pytest.raises(ValueError):
            read_token_file(bad)

        monkeypatch.delenv("MEMORY_API_TOKEN", raising=False)
        monkeypatch.setenv("MEMORY_API_TOKEN_FILE", str(tok_file))
        assert resolve_api_token_from_env() == _TEST_TOKEN
        cfg_mod.reset_config()
        try:
            assert cfg_mod.get_config().api_token == _TEST_TOKEN
        finally:
            cfg_mod.reset_config()

    def test_p2_1_p2_2_nit_2_all_routes_auth_gdpr_and_health_503(self, tmp_path: Path):
        db = tmp_path / "memory.db"
        _create_healthy_db(db)
        _create_journal_db(tmp_path, failed=0)
        get_registry().reset()

        # P2-2: GDPR export/restrict, audit_events += collision, __other__ normalization
        conn = sqlite3.connect(str(db))
        conn.execute(
            "INSERT INTO gdpr_requests (id, principal_id, data_subject_hash, request_type, status) "
            "VALUES ('g1', 'p1', 'h1', 'export', 'completed')"
        )
        conn.execute(
            "INSERT INTO gdpr_requests (id, principal_id, data_subject_hash, request_type, status) "
            "VALUES ('g2', 'p2', 'h2', 'restrict', 'pending')"
        )
        prefix = "x" * 128
        conn.execute(
            "INSERT INTO memory_audit_log (ts, tool, latency_ms, error) VALUES (?, ?, 1.0, NULL)",
            (time.time(), prefix + "_a"),
        )
        conn.execute(
            "INSERT INTO memory_audit_log (ts, tool, latency_ms, error) VALUES (?, ?, 1.0, NULL)",
            (time.time(), prefix + "_b"),
        )
        conn.commit()
        conn.close()

        with patch.object(
            audit_sink_prom,
            "PROM_AUDIT_SINK_TEXT",
            'memory_audit_sink_events_total{tool="__other__",status="ok"} 7\n',
        ):
            text = render_prometheus_metrics(db_path=db)
        fams = parse_prometheus_004(text)
        gdpr_types = {lbl["type"] for _, lbl, _ in fams["agentic_memory_gdpr_requests_total"]["samples"]}
        assert {"export", "restrict"}.issubset(gdpr_types)
        audit_vals = {
            lbl["tool"]: v for _, lbl, v in fams["agentic_memory_audit_events_total"]["samples"]
        }
        assert audit_vals[prefix] == 2.0
        sink_vals = {
            lbl["tool"]: v for _, lbl, v in fams["memory_audit_sink_events_total"]["samples"]
        }
        assert sink_vals[OTHER_LABEL] == 7.0

        # P2-1 + NIT-2: APIServer records /api/v1/* routes, auth decisions, and 503 health status_class
        srv = APIServer(
            db_path=db,
            agent_id="tester",
            host="127.0.0.1",
            port=_free_port(),
            token=_TEST_TOKEN,
            auth_mode="closed",
        )
        srv.start()
        try:
            st_bad, _, _ = _http_req(
                srv.port,
                "GET",
                "/api/v1/memories/stats",
                headers={"Authorization": "Bearer wrong_token"},
            )
            assert st_bad == 401
            # Valid static token passes authn (allow recorded) and fails closed RBAC (403)
            # since 'tester' has no seeded principal role in closed mode.
            st_ok, _, _ = _http_req(
                srv.port,
                "GET",
                "/api/v1/memories/stats",
                headers={"Authorization": f"Bearer {_TEST_TOKEN}"},
            )
            assert st_ok == 403
            snap = get_registry().snapshot_in_process()
            assert snap["http_requests"].get(("memories_stats", "4xx"), 0) >= 2
            assert snap["auth_decisions"]["allow"] >= 1
            assert snap["auth_decisions"]["deny"] >= 1

            # Force /health 503 -> must record status_class="5xx", not "2xx"
            with patch("infra.api_server.MemoryClient", side_effect=RuntimeError("db down")):
                st_h, _, _ = _http_req(srv.port, "GET", "/health")
            assert st_h == 503
            snap2 = get_registry().snapshot_in_process()
            assert snap2["http_requests"].get(("health", "5xx"), 0) >= 1
            assert snap2["http_requests"].get(("health", "2xx"), 0) == 0
        finally:
            srv.stop()

    def test_p2_5_mcp_metrics_rejects_preoccupied_port_and_live_start_stop(self, tmp_path: Path, monkeypatch):
        from mcp_surface import mcp_metrics

        # Pre-occupied port must be rejected instead of attaching to foreign server
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        busy_port = int(sock.getsockname()[1])
        try:
            with patch("infra.authorizer.mcp_authorize", return_value=True):
                res = mcp_metrics.memory_metrics_server(action="start", port=busy_port)
            assert res.startswith("Error [DB_ERROR]:")
            assert "already in use" in res
        finally:
            sock.close()

        # Live unmocked start/status/stop roundtrip against root metrics_server.py
        db = tmp_path / "memory.db"
        _create_healthy_db(db)
        port = _free_port()
        monkeypatch.setenv("MEMORY_DB_PATH", str(db))
        monkeypatch.setenv("MEMORY_AUTH_MODE", "closed")
        monkeypatch.setenv("MEMORY_API_TOKEN", _TEST_TOKEN)
        mcp_metrics._METRICS_PROCESS = None
        mcp_metrics._METRICS_PORT = None
        try:
            with patch("infra.authorizer.mcp_authorize", return_value=True):
                started = json.loads(mcp_metrics.memory_metrics_server(action="start", port=port))
                assert started["ok"] is True and started["status"] == "started"
                st_m, _, _ = _http_req(
                    port, "GET", "/metrics", headers={"Authorization": f"Bearer {_TEST_TOKEN}"}
                )
                assert st_m == 200
                stopped = json.loads(mcp_metrics.memory_metrics_server(action="stop", port=port))
                assert stopped["ok"] is True and stopped["status"] == "stopped"
        finally:
            if mcp_metrics._METRICS_PROCESS is not None and mcp_metrics._METRICS_PROCESS.poll() is None:
                mcp_metrics._METRICS_PROCESS.kill()
                mcp_metrics._METRICS_PROCESS.wait(timeout=5)
            mcp_metrics._METRICS_PROCESS = None
            mcp_metrics._METRICS_PORT = None
