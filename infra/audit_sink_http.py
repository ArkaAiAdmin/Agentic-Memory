"""HTTP/HTTPS POST audit sink for Splunk HEC / Elasticsearch / Datadog.

One flexible config (``[audit.sinks.http]`` in memory.toml):

    [audit.sinks.http]
    url = "https://splunk.example.com/services/collector/event"
    headers = { "Authorization" = "Splunk XXXX" }   # or use auth = "..."
    auth = "Splunk XXXX"                              # alias for Authorization
    timeout_s = 5.0
    max_retries = 5
    backoff_base_s = 1.0
    backoff_cap_s = 30.0
    payload_format = "splunk"   # "splunk" -> {"event":..., "time":...}

Behavior:
  * Best-effort delivery. Retries on network error and on 5xx with
    exponential backoff. 4xx responses are NOT retried (logged, dropped).
  * After ``max_retries`` failures the event is dropped — the caller is
    never blocked and never sees the failure.
  * All sends happen from the dispatch thread (off the audit hot path), so
    the backoff sleeps never delay a tool call.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.request


logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_S = 5.0
DEFAULT_MAX_RETRIES = 5
DEFAULT_BACKOFF_BASE_S = 1.0
DEFAULT_BACKOFF_CAP_S = 30.0


class HttpAuditSink:
    """POST each audit event as JSON to a SIEM HTTP intake endpoint."""

    def __init__(self, cfg: dict) -> None:
        self.url = cfg["url"]
        self.headers = dict(cfg.get("headers") or {})
        # ``auth`` is a convenience alias for the Authorization header.
        auth = cfg.get("auth")
        if auth and "Authorization" not in self.headers:
            self.headers["Authorization"] = auth
        self.timeout = float(cfg.get("timeout_s", DEFAULT_TIMEOUT_S))
        self.max_retries = int(cfg.get("max_retries", DEFAULT_MAX_RETRIES))
        self.backoff_base = float(cfg.get("backoff_base_s", DEFAULT_BACKOFF_BASE_S))
        self.backoff_cap = float(cfg.get("backoff_cap_s", DEFAULT_BACKOFF_CAP_S))
        fmt = (cfg.get("payload_format") or "splunk").lower()
        self.payload_format = fmt
        self._lock = threading.Lock()

    def _build_body(self, event: dict) -> bytes:
        if self.payload_format == "raw":
            return json.dumps(event, default=str).encode("utf-8")
        # Default "splunk" HEC shape: {event, time}. Compatible enough with
        # ES/Datadog which also accept a JSON body containing an "event" key.
        return json.dumps(
            {"event": event, "time": event.get("ts")},
            default=str,
        ).encode("utf-8")

    def emit(self, event: dict) -> None:
        from infra.ssrf import SSRFBlocked, ssrf_safe_urlopen

        body = self._build_body(event)
        req = urllib.request.Request(
            self.url,
            data=body,
            headers=dict(self.headers),
            method="POST",
        )
        last_exc: Exception | None = None
        with self._lock:
            for attempt in range(self.max_retries + 1):
                try:
                    with ssrf_safe_urlopen(
                        req,
                        timeout=self.timeout,
                        max_redirects=0,
                        max_bytes=65536,
                    ) as resp:
                        status = int(getattr(resp, "status", 200))
                    if 300 <= status < 400:
                        last_exc = SSRFBlocked(
                            f"audit http sink refused redirect HTTP {status}"
                        )
                        logger.warning(
                            "audit http sink refused redirect HTTP %s from %s",
                            status,
                            self.url,
                        )
                        break
                    if status < 500:
                        if status >= 400:
                            logger.warning(
                                "audit http sink got HTTP %s from %s (not retried)",
                                status,
                                self.url,
                            )
                        return
                    last_exc = RuntimeError(f"HTTP {status}")
                except urllib.error.HTTPError as exc:
                    if 300 <= exc.code < 400:
                        last_exc = SSRFBlocked(
                            f"audit http sink refused redirect HTTP {exc.code}"
                        )
                        logger.warning(
                            "audit http sink refused redirect HTTP %s from %s",
                            exc.code,
                            self.url,
                        )
                        break
                    if exc.code < 500:
                        logger.warning(
                            "audit http sink got HTTP %s from %s (not retried)",
                            exc.code,
                            self.url,
                        )
                        return
                    last_exc = RuntimeError(f"HTTP {exc.code}")
                except SSRFBlocked as exc:
                    last_exc = exc
                    logger.warning(
                        "audit http sink blocked URL by SSRF policy (url=%s): %s",
                        self.url,
                        exc,
                    )
                    break
                except Exception as exc:  # network error / timeout
                    last_exc = exc
                if attempt < self.max_retries:
                    sleep_s = min(self.backoff_base * (2 ** attempt), self.backoff_cap)
                    time.sleep(sleep_s)
        logger.warning(
            "audit http sink dropped event after %d retries (url=%s): %s",
            self.max_retries,
            self.url,
            last_exc,
        )
        from infra.audit_sink import record_dead_letter
        record_dead_letter(event, str(last_exc), "HttpAuditSink")

    def flush(self) -> None:
        return None
