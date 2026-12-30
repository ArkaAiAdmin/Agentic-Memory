"""Deterministic PII and secret detector/redactor (Wave 1 P2-01).

Covers emails, phone numbers, SSNs, Luhn-checked credit cards, IPv4 addresses,
OpenAI/Anthropic/generic ``sk-`` API keys, JWTs (``eyJ...``), AWS access keys
(``AKIA``/``ASIA``), PEM private keys, ``private_jwk`` material, and
``Authorization`` / ``Cookie`` / ``Set-Cookie`` headers.

Zero external dependencies. Recursive payload helper redacts nested dicts,
lists, tuples, and JSON-encoded strings safely with bounded recursion depth.
"""

from __future__ import annotations

import json
import re
from typing import Any

_MAX_RECURSION_DEPTH = 16

_SENSITIVE_DICT_KEYS = frozenset({
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    "private_jwk",
    "private_key",
    "privkey",
    "client_secret",
    "password",
    "passwd",
    "secret",
    "api_key",
    "apikey",
    "access_token",
    "refresh_token",
    "id_token",
    "session_token",
    "ssn",
    "credit_card",
    "card_number",
    "cvv",
    "d",  # JWK private exponent (checked only inside JWK-like dicts)
})

# High-specificity secrets MUST run before generic PII patterns so structured
# tokens are masked as a whole instead of being partially shredded.
_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "private_key_pem",
        re.compile(
            r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"
            r"[\s\S]*?"
            r"-----END (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"
        ),
    ),
    (
        "auth_header",
        re.compile(
            r"(?i)\b(Authorization|Proxy-Authorization)(\s*[:=]\s*)"
            r"(?:Bearer|Basic|Token)\s+[A-Za-z0-9\-._~+/]+=*"
        ),
    ),
    (
        "cookie_header",
        re.compile(
            r"(?i)\b(Set-Cookie|Cookie)(\s*[:=]\s*)([^\r\n]+)"
        ),
    ),
    (
        "jwt",
        re.compile(r"\beyJ[A-Za-z0-9_\-]{5,}\.eyJ[A-Za-z0-9_\-]{5,}\.[A-Za-z0-9_\-]+\b"),
    ),
    (
        "aws_access_key",
        re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    ),
    (
        "api_key",
        re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_\-]{16,}\b"),
    ),
    (
        "email",
        re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b"),
    ),
    (
        "ssn",
        re.compile(r"\b(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}\b"),
    ),
    (
        "credit_card",
        re.compile(r"(?<!\d)(?:\d[ \-]?){12,18}\d(?!\d)"),
    ),
    (
        "phone",
        re.compile(
            r"(?<!\w)(?:\+\d{1,3}[\s.\-]?)?(?:\(\d{3}\)|\d{3})[\s.\-]\d{3}[\s.\-]\d{4}\b"
        ),
    ),
    (
        "ipv4",
        re.compile(
            r"\b(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}"
            r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\b"
        ),
    ),
)

_PRIVATE_JWK_KEY_RE = re.compile(r'(?i)"private_jwk"\s*:\s*')
_JWK_MARKER_KEYS = frozenset({"kty", "crv", "n", "e", "x", "y"})


def _find_balanced_jwk_spans(text: str) -> list[tuple[int, int]]:
    """Find ``"private_jwk": ...`` spans with balanced nested ``{...}`` support."""
    spans: list[tuple[int, int]] = []
    pos = 0
    while True:
        match = _PRIVATE_JWK_KEY_RE.search(text, pos)
        if not match:
            break
        start = match.start()
        val_start = match.end()
        if val_start >= len(text):
            break
        ch = text[val_start]
        if ch == "{":
            depth = 0
            in_str = False
            escape = False
            end = -1
            for i in range(val_start, len(text)):
                c = text[i]
                if in_str:
                    if escape:
                        escape = False
                    elif c == "\\":
                        escape = True
                    elif c == '"':
                        in_str = False
                    continue
                if c == '"':
                    in_str = True
                elif c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
                    if depth == 0:
                        end = i + 1
                        break
            if end == -1:
                end = len(text)
            spans.append((start, end))
            pos = end
        elif ch == '"':
            escape = False
            end = -1
            for i in range(val_start + 1, len(text)):
                c = text[i]
                if escape:
                    escape = False
                elif c == "\\":
                    escape = True
                elif c == '"':
                    end = i + 1
                    break
            if end == -1:
                end = len(text)
            spans.append((start, end))
            pos = end
        else:
            pos = val_start + 1
    return spans


def _redact_private_jwk_text(text: str) -> str:
    spans = _find_balanced_jwk_spans(text)
    if not spans:
        return text
    parts: list[str] = []
    cursor = 0
    for start, end in spans:
        parts.append(text[cursor:start])
        parts.append('"private_jwk": "[REDACTED:PRIVATE_JWK]"')
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


def _luhn_check(digits: str) -> bool:
    """Return True if *digits* (13..19 ASCII digits) passes the Luhn checksum."""
    if not (13 <= len(digits) <= 19) or not digits.isdigit():
        return False
    # Reject trivial repeated digits (e.g. all zeros)
    if len(set(digits)) == 1:
        return False
    total = 0
    alt = False
    for ch in reversed(digits):
        n = ord(ch) - 48
        if alt:
            n *= 2
            if n > 9:
                n -= 9
        total += n
        alt = not alt
    return total % 10 == 0


def _valid_match(kind: str, match: re.Match[str]) -> bool:
    if kind == "credit_card":
        raw = match.group(0)
        digits = re.sub(r"[ \-]", "", raw)
        return _luhn_check(digits)
    if kind == "cookie_header":
        val = match.group(3).strip()
        return bool(val) and not val.startswith("[REDACTED:")
    return True


def _redact_match(kind: str, match: re.Match[str]) -> str:
    if not _valid_match(kind, match):
        return match.group(0)
    if kind == "private_jwk":
        return '"private_jwk": "[REDACTED:PRIVATE_JWK]"'
    if kind == "auth_header":
        return f"{match.group(1)}{match.group(2)}[REDACTED:AUTH_HEADER]"
    if kind == "cookie_header":
        return f"{match.group(1)}{match.group(2)}[REDACTED:COOKIE]"
    return f"[REDACTED:{kind.upper()}]"


def detect_pii(text: str) -> list[dict[str, Any]]:
    """Return metadata for detected PII/secret spans in *text*.

    Never returns the raw matched secret value — only ``kind``, ``start``,
    ``end``, and ``length``.
    """
    if not isinstance(text, str) or not text:
        return []
    findings: list[dict[str, Any]] = []
    occupied: list[tuple[int, int]] = []
    for start, end in _find_balanced_jwk_spans(text):
        occupied.append((start, end))
        findings.append({
            "kind": "private_jwk",
            "start": start,
            "end": end,
            "length": end - start,
        })
    for kind, pattern in _PATTERNS:
        for match in pattern.finditer(text):
            if not _valid_match(kind, match):
                continue
            start, end = match.span()
            if any(start < o_end and end > o_start for o_start, o_end in occupied):
                continue
            occupied.append((start, end))
            findings.append({
                "kind": kind,
                "start": start,
                "end": end,
                "length": end - start,
            })
    findings.sort(key=lambda item: item["start"])
    return findings


def has_pii(text: str) -> bool:
    """Return True if *text* contains any detectable PII or secret pattern."""
    return bool(detect_pii(text))


def redact_pii(text: str) -> str:
    """Deterministically redact PII and secret patterns from *text*."""
    if not isinstance(text, str) or not text:
        return text
    result = _redact_private_jwk_text(text)
    for kind, pattern in _PATTERNS:
        result = pattern.sub(lambda m, k=kind: _redact_match(k, m), result)
    return result


def _is_sensitive_key(key: Any, parent_keys: set[str]) -> bool:
    if not isinstance(key, str):
        return False
    low = key.strip().lower()
    if low == "d":
        return bool(parent_keys & _JWK_MARKER_KEYS)
    return low in _SENSITIVE_DICT_KEYS


def redact_payload(obj: Any, *, _depth: int = 0) -> Any:
    """Recursively redact PII and secrets inside dicts, lists, and JSON strings."""
    if _depth > _MAX_RECURSION_DEPTH:
        return "[REDACTED:MAX_DEPTH]"
    if isinstance(obj, str):
        stripped = obj.strip()
        if (stripped.startswith("{") and stripped.endswith("}")) or (
            stripped.startswith("[") and stripped.endswith("]")
        ):
            try:
                parsed = json.loads(stripped)
            except (ValueError, TypeError):
                return redact_pii(obj)
            redacted = redact_payload(parsed, _depth=_depth + 1)
            return json.dumps(redacted, separators=(",", ":"), sort_keys=False, default=str)
        return redact_pii(obj)
    if isinstance(obj, dict):
        parent_keys = {k.strip().lower() for k in obj if isinstance(k, str)}
        out: dict[Any, Any] = {}
        for k, v in obj.items():
            safe_k = redact_pii(k) if isinstance(k, str) else k
            if _is_sensitive_key(k, parent_keys):
                label = str(k).strip().upper().replace("-", "_")
                out[safe_k] = f"[REDACTED:{label}]"
            else:
                out[safe_k] = redact_payload(v, _depth=_depth + 1)
        return out
    if isinstance(obj, list):
        return [redact_payload(item, _depth=_depth + 1) for item in obj]
    if isinstance(obj, tuple):
        return tuple(redact_payload(item, _depth=_depth + 1) for item in obj)
    return obj


__all__ = ["detect_pii", "has_pii", "redact_pii", "redact_payload"]
