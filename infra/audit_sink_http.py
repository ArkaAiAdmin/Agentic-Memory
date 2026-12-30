"""HTTP/HTTPS POST audit sink for Splunk HEC / Elasticsearch / Datadog.

Wave 2 hardening:
  - Rejects non-HTTPS URLs when auth headers are configured (unless explicit
    ``allow_insecure_http_loopback=True`` on a loopback host).
  - Rejects CRLF/NUL characters in header names or values.
  - Masks URL userinfo and query-string values in all logs and dead-letter errors.
  - Retries 429 and 5xx with bounded exponential backoff; dead-letters redacted
    4xx, 3xx/SSRF, and exhausted retry events.
  - Keeps ``ssrf_safe_urlopen(max_redirects=0)``.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_S = 5.0
DEFAULT_MAX_RETRIES = 5
DEFAULT_BACKOFF_BASE_S = 1.0
DEFAULT_BACKOFF_CAP_S = 30.0

_AUTH_HEADERS = frozenset(
    {"authorization", "proxy-authorization", "x-api-key", "cookie", "x-auth-token"}
)
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def _mask_url(url: str) -> str:
    """Mask userinfo, query-string values, and fragment in a URL for safe logging."""
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return "<invalid-url>"
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = host
    if parsed.port is not None:
        netloc = f"{netloc}:{parsed.port}"
    query = ""
    if parsed.query:
        pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        query = "&".join(f"{k}=***" for k, _ in pairs)
    return urllib.parse.urlunsplit((parsed.scheme, netloc, parsed.path, query, ""))


def _validate_headers(headers: dict[str, str]) -> dict[str, str]:
    clean: dict[str, str] = {}
    for raw_k, raw_v in headers.items():
        k = str(raw_k)
        v = str(raw_v)
        if any(ch in k for ch in ("\r", "\n", "\x00")) or any(ch in v for ch in ("\r", "\n", "\x00")):
            raise ValueError(f"Invalid CRLF or NUL character in HTTP audit sink header {k!r}")
        if not k.strip():
            raise ValueError("HTTP audit sink header name cannot be empty")
        clean[k] = v
    return clean


class HttpAuditSink:
    """POST each audit event as JSON to a SIEM HTTP intake endpoint."""

    IS_SLOW_SINK = True

    def __init__(self, cfg: dict) -> None:
        raw_url = str(cfg["url"])
        if any(ch in raw_url for ch in ("\r", "\n", "\x00")):
            raise ValueError("Invalid CRLF or NUL character in HttpAuditSink URL")
        self.url = raw_url
        parsed = urllib.parse.urlsplit(self.url)
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("HttpAuditSink URL must not contain embedded userinfo credentials")
        raw_headers = dict(cfg.get("headers") or {})
        auth = cfg.get("auth")
        if auth and not any(str(k).lower() == "authorization" for k in raw_headers):
            raw_headers["Authorization"] = str(auth)
        self.headers = _validate_headers(raw_headers)
        self._safe_url = _mask_url(self.url)

        has_auth = any(k.lower() in _AUTH_HEADERS for k in self.headers)
        allow_loopback = cfg.get("allow_insecure_http_loopback") is True
        self.allow_insecure_http_loopback = allow_loopback
        host_lower = (parsed.hostname or "").lower()
        if has_auth and parsed.scheme.lower() != "https":
            if not (allow_loopback and parsed.scheme.lower() == "http" and host_lower in _LOOPBACK_HOSTS):
                raise ValueError(
                    f"HttpAuditSink requires HTTPS when auth headers are configured (got {self._safe_url})"
                )

        raw_timeout = cfg.get("timeout_s", DEFAULT_TIMEOUT_S)
        raw_retries = cfg.get("max_retries", DEFAULT_MAX_RETRIES)
        raw_base = cfg.get("backoff_base_s", DEFAULT_BACKOFF_BASE_S)
        raw_cap = cfg.get("backoff_cap_s", DEFAULT_BACKOFF_CAP_S)
        if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
            raise ValueError("timeout_s must be a number")
        if isinstance(raw_retries, bool) or not isinstance(raw_retries, int) or raw_retries < 0:
            raise ValueError("max_retries must be a non-negative integer")
        if isinstance(raw_base, bool) or not isinstance(raw_base, (int, float)):
            raise ValueError("backoff_base_s must be a number")
        if isinstance(raw_cap, bool) or not isinstance(raw_cap, (int, float)):
            raise ValueError("backoff_cap_s must be a number")

        self.timeout = float(raw_timeout)
        self.max_retries = int(raw_retries)
        self.backoff_base = float(raw_base)
        self.backoff_cap = float(raw_cap)
        fmt = (cfg.get("payload_format") or "splunk").lower()
        self.payload_format = fmt
        self._lock = threading.Lock()
        self._last_emit_failed = False

    def _sanitize_error(self, err_text: str) -> str:
        from infra.audit_sink import redact_audit_value

        masked = str(err_text).replace(self.url, self._safe_url)
        return str(redact_audit_value(masked))

    def _build_body(self, event: dict) -> bytes:
        if self.payload_format == "raw":
            return json.dumps(event, default=str).encode("utf-8")
        return json.dumps(
            {"event": event, "time": event.get("ts")},
            default=str,
        ).encode("utf-8")

    def emit(self, event: dict) -> None:
        from infra.audit_sink import record_dead_letter, redact_event
        from infra.ssrf import SSRFBlocked, ssrf_safe_urlopen

        safe_event = redact_event(event)
        body = self._build_body(safe_event)
        req = urllib.request.Request(
            self.url,
            data=body,
            headers=dict(self.headers),
            method="POST",
        )
        last_exc: Exception | None = None
        last_err_label = ""
        self._last_emit_failed = False
        with self._lock:
            for attempt in range(self.max_retries + 1):
                try:
                    with ssrf_safe_urlopen(
                        req,
                        timeout=self.timeout,
                        max_redirects=0,
                        max_bytes=65536,
                        allow_local=self.allow_insecure_http_loopback,
                    ) as resp:
                        status = int(getattr(resp, "status", 200))
                    if 300 <= status < 400:
                        last_exc = SSRFBlocked(
                            f"audit http sink refused redirect HTTP {status}"
                        )
                        last_err_label = f"HTTP {status} redirect refused"
                        break
                    if status == 429:
                        last_exc = RuntimeError("HTTP 429")
                        last_err_label = "HTTP 429"
                    elif status >= 400 and status < 500:
                        self._last_emit_failed = True
                        logger.warning(
                            "audit http sink dropped event HTTP %s (url=%s, not retried)",
                            status,
                            self._safe_url,
                        )
                        record_dead_letter(safe_event, f"HTTP {status}", "HttpAuditSink")
                        return
                    elif status < 400:
                        return
                    else:
                        last_exc = RuntimeError(f"HTTP {status}")
                        last_err_label = f"HTTP {status}"
                except urllib.error.HTTPError as exc:
                    if 300 <= exc.code < 400:
                        last_exc = SSRFBlocked(
                            f"audit http sink refused redirect HTTP {exc.code}"
                        )
                        last_err_label = f"HTTP {exc.code} redirect refused"
                        break
                    if exc.code == 429:
                        last_exc = RuntimeError("HTTP 429")
                        last_err_label = "HTTP 429"
                    elif exc.code < 500:
                        self._last_emit_failed = True
                        logger.warning(
                            "audit http sink dropped event HTTP %s (url=%s, not retried)",
                            exc.code,
                            self._safe_url,
                        )
                        record_dead_letter(safe_event, f"HTTP {exc.code}", "HttpAuditSink")
                        return
                    else:
                        last_exc = RuntimeError(f"HTTP {exc.code}")
                        last_err_label = f"HTTP {exc.code}"
                except SSRFBlocked as exc:
                    last_exc = exc
                    last_err_label = self._sanitize_error(str(exc))
                    break
                except Exception as exc:
                    last_exc = exc
                    last_err_label = self._sanitize_error(str(exc))
                if attempt < self.max_retries:
                    sleep_s = min(self.backoff_base * (2 ** attempt), self.backoff_cap)
                    time.sleep(sleep_s)
        self._last_emit_failed = True
        safe_err = self._sanitize_error(last_err_label or str(last_exc))
        logger.warning(
            "audit http sink dropped event after %d retries (url=%s): %s",
            self.max_retries,
            self._safe_url,
            safe_err,
        )
        record_dead_letter(safe_event, safe_err, "HttpAuditSink")

    def flush(self) -> None:
        return None
