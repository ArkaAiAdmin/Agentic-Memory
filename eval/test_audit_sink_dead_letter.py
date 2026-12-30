"""Tests for SOC2 CC7.2 dead-letter record: failed audit-sink deliveries
are persisted to a JSONL file so the failure itself is auditable.

Run:
    venv/bin/python -m pytest eval/test_audit_sink_dead_letter.py -v
"""

import json
import queue
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

_project_root = str(Path(__file__).resolve().parent.parent)
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)

from infra.audit_sink import dispatch_to_sinks, record_dead_letter
from infra.audit_sink_http import HttpAuditSink

EVENT = {
    "ts": 1234567890.0,
    "tool": "memory_search",
    "args": '{"query": "test"}',
    "results_count": 3,
    "latency_ms": 1.5,
    "error": None,
}


def _http_sink(**overrides):
    cfg = {
        "url": "https://sink.example.com/event",
        "timeout_s": 0.5,
        "max_retries": 2,
        "backoff_base_s": 0.005,
        "backoff_cap_s": 0.02,
        "payload_format": "raw",
    }
    cfg.update(overrides)
    return HttpAuditSink(cfg)


class TestHttpSinkDeadLetter:
    """HttpAuditSink writes a dead-letter entry when all retries are exhausted."""

    @staticmethod
    def _resp(status: int) -> MagicMock:
        m = MagicMock(status=status)
        m.__enter__.return_value = m
        m.__exit__.return_value = None
        return m

    def test_dead_letter_on_sustained_5xx(self, tmp_path: Path):
        sink = _http_sink()
        with patch(
            "infra.ssrf.ssrf_safe_urlopen", return_value=self._resp(500)
        ), patch(
            "infra.audit_sink._DEAD_LETTER_PATH",
            tmp_path / "audit_sink_dead_letter.jsonl",
        ):
            sink.emit(EVENT)
        entries = _read_dead_letters(tmp_path / "audit_sink_dead_letter.jsonl")
        assert len(entries) == 1
        assert entries[0]["sink"] == "HttpAuditSink"
        assert "HTTP 500" in entries[0]["error"]
        assert entries[0]["event"]["tool"] == "memory_search"

    def test_no_dead_letter_on_success(self, tmp_path: Path):
        sink = _http_sink()
        dead_letter_path = tmp_path / "audit_sink_dead_letter.jsonl"
        with patch(
            "infra.ssrf.ssrf_safe_urlopen", return_value=self._resp(200)
        ), patch(
            "infra.audit_sink._DEAD_LETTER_PATH",
            dead_letter_path,
        ):
            sink.emit(EVENT)
        entries = _read_dead_letters(dead_letter_path)
        assert entries == [], f"expected no dead-letter entries on HTTP 200, got {entries}"
        assert not dead_letter_path.exists()

    def test_dead_letter_redacts_secrets_on_5xx(self, tmp_path: Path):
        sink = _http_sink(
            url="https://sink.example.com/event?hec_token=super-secret-query-val"
        )
        dead_letter_path = tmp_path / "audit_sink_dead_letter.jsonl"
        secret_event = {
            "ts": 1234567890.0,
            "tool": "memory_save",
            "args": json.dumps({
                "content": "note body",
                "api_key": "sk-" + "proj-AAAABBBBCCCCDDDDEEEE1111",
                "password": "s3cr3t-password-value",
            }),
            "error": "auth failed with Bearer topsecretbearertoken12345",
        }
        with patch(
            "infra.ssrf.ssrf_safe_urlopen", return_value=self._resp(503)
        ), patch(
            "infra.audit_sink._DEAD_LETTER_PATH",
            dead_letter_path,
        ):
            sink.emit(secret_event)
        raw_text = dead_letter_path.read_text(encoding="utf-8")
        for leaked in (
            "sk-" + "proj-AAAABBBBCCCCDDDDEEEE1111",
            "s3cr3t-password-value",
            "topsecretbearertoken12345",
            "super-secret-query-val",
        ):
            assert leaked not in raw_text, f"secret leaked into 5xx dead letter: {leaked}"
        entries = _read_dead_letters(dead_letter_path)
        assert len(entries) == 1
        assert "HTTP 503" in entries[0]["error"]
        assert "***REDACTED***" in entries[0]["event"]["args"]
        assert "***REDACTED***" in entries[0]["event"]["error"]

    def test_dead_letter_redacts_secrets_on_4xx_without_retry(self, tmp_path: Path):
        sink = _http_sink(max_retries=3)
        dead_letter_path = tmp_path / "audit_sink_dead_letter.jsonl"
        jwt_tok = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyMSJ9.signature12345678"
        secret_event = {
            "ts": 1234567890.0,
            "tool": "memory_search",
            "args": json.dumps({
                "query": f"leak {jwt_tok}",
                "client_secret": "sk-" + "ant-ZZZZYYYYXXXXWWWW9999",
            }),
            "error": None,
        }
        with patch(
            "infra.ssrf.ssrf_safe_urlopen", return_value=self._resp(400)
        ) as mock_open, patch(
            "infra.audit_sink._DEAD_LETTER_PATH",
            dead_letter_path,
        ):
            sink.emit(secret_event)
        assert mock_open.call_count == 1, "HTTP 400 must not be retried"
        raw_text = dead_letter_path.read_text(encoding="utf-8")
        assert jwt_tok not in raw_text
        assert ("sk-" + "ant-ZZZZYYYYXXXXWWWW9999") not in raw_text
        entries = _read_dead_letters(dead_letter_path)
        assert len(entries) == 1
        assert entries[0]["sink"] == "HttpAuditSink"
        assert entries[0]["error"] == "HTTP 400"
        assert "***REDACTED***" in entries[0]["event"]["args"]

    def test_dead_letter_on_network_error(self, tmp_path: Path):
        sink = _http_sink()
        with patch(
            "infra.ssrf.ssrf_safe_urlopen", side_effect=OSError("connection lost")
        ), patch(
            "infra.audit_sink._DEAD_LETTER_PATH",
            tmp_path / "audit_sink_dead_letter.jsonl",
        ):
            sink.emit(EVENT)
        entries = _read_dead_letters(tmp_path / "audit_sink_dead_letter.jsonl")
        assert len(entries) == 1
        assert "connection lost" in entries[0]["error"]


class TestDispatchDeadLetter:
    """dispatch_to_sinks records dead letters on queue-full and sink raise."""

    def test_dead_letter_on_queue_full(self, tmp_path: Path):
        # Force put_nowait to raise queue.Full regardless of queue state.
        with patch("infra.audit_sink._SINK_QUEUE.put_nowait", side_effect=queue.Full), patch(
            "infra.audit_sink._DEAD_LETTER_PATH",
            tmp_path / "audit_sink_dead_letter.jsonl",
        ):
            dispatch_to_sinks(EVENT)
        entries = _read_dead_letters(tmp_path / "audit_sink_dead_letter.jsonl")
        assert len(entries) == 1
        assert entries[0]["sink"] == "dispatch-queue"
        assert entries[0]["error"] == "dispatch queue full"

    def test_dead_letter_on_sink_emit_raise(self, tmp_path: Path):
        """If a sink.emit() raises, dispatch_to_sinks records it.

        The dispatch loop runs in a background thread, so we keep the
        RaisingSink installed until the dead-letter file proves it was used.
        """

        class RaisingSink:
            def emit(self, event: dict) -> None:
                raise RuntimeError("sink exploded")

            def flush(self) -> None:
                pass

        import infra.audit_sink as mod

        dead_letter_path = tmp_path / "audit_sink_dead_letter.jsonl"
        old_sinks = mod._SINKS
        old_path = record_dead_letter.__globals__["_DEAD_LETTER_PATH"]
        record_dead_letter.__globals__["_DEAD_LETTER_PATH"] = dead_letter_path
        mod._SINKS = [RaisingSink()]
        try:
            mod.dispatch_to_sinks(EVENT)
            # Poll for the dead-letter file (dispatch thread is async).
            import time as _time
            deadline = _time.time() + 3.0
            entries = []
            while _time.time() < deadline and not entries:
                _time.sleep(0.05)
                entries = _read_dead_letters(dead_letter_path)
        finally:
            record_dead_letter.__globals__["_DEAD_LETTER_PATH"] = old_path
            mod._SINKS = old_sinks
        assert len(entries) == 1, f"expected 1 dead-letter entry, got {len(entries)}"
        assert entries[0]["sink"] == "RaisingSink"
        assert "sink exploded" in entries[0]["error"]


def _read_dead_letters(path: Path) -> list[dict]:
    if not path.exists():
        return []
    lines = path.read_text().splitlines()
    return [json.loads(line) for line in lines if line.strip()]


class TestReplayDeadLetterNits:
    """#10: failed HTTP DLQ replay does not append duplicates; #15: FileAuditSink tracks failure."""

    def test_failed_http_replay_does_not_duplicate_dlq_line(self, tmp_path: Path):
        import infra.audit_sink as mod

        dlq_path = tmp_path / "audit_sink_dead_letter.jsonl"
        sink = _http_sink()
        resp_500 = MagicMock(status=500)
        resp_500.__enter__.return_value = resp_500
        resp_500.__exit__.return_value = None
        old_sinks = mod._SINKS
        old_path = record_dead_letter.__globals__["_DEAD_LETTER_PATH"]
        record_dead_letter.__globals__["_DEAD_LETTER_PATH"] = dlq_path
        mod._SINKS = [sink]
        try:
            with patch("infra.ssrf.ssrf_safe_urlopen", return_value=resp_500):
                sink.emit(EVENT)
            assert len(_read_dead_letters(dlq_path)) == 1
            with patch("infra.ssrf.ssrf_safe_urlopen", return_value=resp_500):
                res = mod.replay_audit_dead_letter(max_events=10, sink_filter="HttpAuditSink")
            assert res["replayed"] == 0
            assert len(_read_dead_letters(dlq_path)) == 1
        finally:
            record_dead_letter.__globals__["_DEAD_LETTER_PATH"] = old_path
            mod._SINKS = old_sinks

    def test_file_sink_sets_last_emit_failed_and_preserves_dlq(self, tmp_path: Path):
        import infra.audit_sink as mod
        from infra.audit_sink_file import FileAuditSink

        dlq_path = tmp_path / "audit_sink_dead_letter.jsonl"
        sink = FileAuditSink(path=str(tmp_path / "sink.jsonl"))
        old_sinks = mod._SINKS
        old_path = record_dead_letter.__globals__["_DEAD_LETTER_PATH"]
        record_dead_letter.__globals__["_DEAD_LETTER_PATH"] = dlq_path
        mod._SINKS = [sink]
        try:
            record_dead_letter(EVENT, "disk full", "FileAuditSink")
            assert len(_read_dead_letters(dlq_path)) == 1
            with patch.object(sink, "_open_lock_fd", side_effect=OSError("disk full")):
                res = mod.replay_audit_dead_letter(max_events=10, sink_filter="FileAuditSink")
            assert sink._last_emit_failed is True
            assert res["replayed"] == 0
            assert len(_read_dead_letters(dlq_path)) == 1
        finally:
            record_dead_letter.__globals__["_DEAD_LETTER_PATH"] = old_path
            mod._SINKS = old_sinks
