"""Multi-channel alerting (Slack, email, Pushover)."""

from __future__ import annotations

import html
import json
import logging
import os
import re
import smtplib
import ssl
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from email.mime.text import MIMEText

from infra.ssrf import ssrf_safe_urlopen

logger = logging.getLogger(__name__)

_ENV_KEYS = (
    "SLACK_WEBHOOK_URL",
    "SMTP_HOST",
    "SMTP_PORT",
    "SMTP_TLS",
    "SMTP_STARTTLS",
    "SMTP_USER",
    "SMTP_PASS",
    "ALERT_FROM",
    "ALERT_TO",
    "PUSHOVER_USER_KEY",
    "PUSHOVER_API_TOKEN",
)


def _parse_bool_env(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "")
    norm = raw.strip().lower()
    if not norm:
        return default
    if norm in ("1", "true", "yes", "on"):
        return True
    if norm in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"invalid boolean value for {name}")


def _parse_port_env(name: str, default: int = 587) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    port = int(raw)
    if not (1 <= port <= 65535):
        raise ValueError(f"{name} out of range")
    return port


def _sanitize_header(value: str) -> str:
    return re.sub(r"[\r\n\x00]+", " ", str(value)).strip()


def _sanitize_error(exc: Exception) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        return f"http_{exc.code}"
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return "smtp_auth_error"
    if isinstance(exc, smtplib.SMTPException):
        return "smtp_error"
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, ValueError):
        return "validation_error"
    if isinstance(exc, (urllib.error.URLError, OSError)):
        return "network_error"
    return "delivery_error"


@dataclass
class AlertConfig:
    slack_webhook_url: str = ""
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_use_tls: bool = True
    smtp_user: str = ""
    smtp_pass: str = ""
    alert_from: str = ""
    alert_to: str = ""
    pushover_user_key: str = ""
    pushover_api_token: str = ""


_config: AlertConfig | None = None
_config_env_snapshot: tuple[str, ...] | None = None


def _env_snapshot() -> tuple[str, ...]:
    return tuple(os.environ.get(k, "") for k in _ENV_KEYS)


def reset_alert_config() -> None:
    """Clear cached AlertConfig so subsequent calls re-read environment vars."""
    global _config, _config_env_snapshot
    _config = None
    _config_env_snapshot = None


def get_alert_config() -> AlertConfig:
    global _config, _config_env_snapshot
    snap = _env_snapshot()
    if _config is None or snap != _config_env_snapshot:
        tls_env = "SMTP_TLS" if os.environ.get("SMTP_TLS", "").strip() else "SMTP_STARTTLS"
        _config = AlertConfig(
            slack_webhook_url=os.environ.get("SLACK_WEBHOOK_URL", ""),
            smtp_host=os.environ.get("SMTP_HOST", ""),
            smtp_port=_parse_port_env("SMTP_PORT", 587),
            smtp_use_tls=_parse_bool_env(tls_env, True),
            smtp_user=os.environ.get("SMTP_USER", ""),
            smtp_pass=os.environ.get("SMTP_PASS", ""),
            alert_from=os.environ.get("ALERT_FROM", ""),
            alert_to=os.environ.get("ALERT_TO", ""),
            pushover_user_key=os.environ.get("PUSHOVER_USER_KEY", ""),
            pushover_api_token=os.environ.get("PUSHOVER_API_TOKEN", ""),
        )
        _config_env_snapshot = snap
    return _config


SEVERITY_COLORS: dict[str, str] = {
    "info": "good",
    "warning": "warning",
    "error": "danger",
    "critical": "danger",
}


def _resolve_channels(config: AlertConfig, channel: str) -> list[str]:
    configured: list[str] = []
    if config.slack_webhook_url:
        configured.append("slack")
    if config.smtp_host and config.alert_to:
        configured.append("email")
    if config.pushover_user_key and config.pushover_api_token:
        configured.append("pushover")
    if channel in ("auto", "all"):
        return configured
    if channel in configured:
        return [channel]
    return []


def _alert_slack(webhook_url: str, severity: str, title: str, message: str) -> None:
    color = SEVERITY_COLORS.get(severity, "good")
    payload = {
        "attachments": [
            {
                "color": color,
                "title": title,
                "text": message,
                "fields": [
                    {"title": "Severity", "value": severity, "short": True},
                ],
            }
        ]
    }
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        webhook_url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    ssrf_safe_urlopen(req, timeout=10.0, max_bytes=65536)


def _alert_email(config: AlertConfig, severity: str, title: str, message: str) -> None:
    safe_title = html.escape(str(title), quote=True)
    safe_severity = html.escape(str(severity), quote=True)
    safe_message = html.escape(str(message), quote=True)
    body = f"""<html><body>
<h2>{safe_title}</h2>
<p><strong>Severity:</strong> {safe_severity}</p>
<pre>{safe_message}</pre>
</body></html>"""
    msg = MIMEText(body, "html", "utf-8")
    msg["Subject"] = f"[{_sanitize_header(severity).upper()}] {_sanitize_header(title)}"
    msg["From"] = _sanitize_header(config.alert_from)
    msg["To"] = _sanitize_header(config.alert_to)
    with smtplib.SMTP(config.smtp_host, config.smtp_port, timeout=15) as server:
        if config.smtp_use_tls:
            server.starttls(context=ssl.create_default_context())
        if config.smtp_user:
            server.login(config.smtp_user, config.smtp_pass)
        server.send_message(msg)


def _alert_pushover(user_key: str, api_token: str, severity: str, title: str, message: str) -> None:
    priority = 1 if severity in ("error", "critical") else 0
    payload = {
        "token": api_token,
        "user": user_key,
        "title": title,
        "message": message,
        "priority": priority,
    }
    data = urllib.parse.urlencode(payload).encode("utf-8")
    req = urllib.request.Request(
        "https://api.pushover.net/1/messages.json",
        data=data,
        method="POST",
    )
    ssrf_safe_urlopen(req, timeout=10.0, max_bytes=65536)


def alert(severity: str, title: str, message: str, channel: str = "auto") -> dict[str, list[str]]:
    sent: list[str] = []
    errors: list[str] = []
    config = get_alert_config()
    channels = _resolve_channels(config, channel)
    if not channels:
        logger.warning("No alert channels configured for severity=%s title=%s", severity, title)
        return {"sent": sent, "errors": errors}
    for ch in channels:
        try:
            if ch == "slack":
                _alert_slack(config.slack_webhook_url, severity, title, message)
            elif ch == "email":
                _alert_email(config, severity, title, message)
            elif ch == "pushover":
                _alert_pushover(config.pushover_user_key, config.pushover_api_token, severity, title, message)
            sent.append(ch)
        except Exception as e:
            err_code = _sanitize_error(e)
            logger.warning("alert channel %s failed: %s", ch, err_code)
            errors.append(f"{ch}:{err_code}")
    return {"sent": sent, "errors": errors}
