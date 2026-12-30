"""Unit tests for deterministic PII and secret detection/redaction (infra/pii.py)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from infra.pii import detect_pii, has_pii, redact_payload, redact_pii


def _fake_sk(prefix: str) -> str:
    return prefix + ("A1b2C3d4" * 3)


def _fake_aws() -> str:
    return "AK" + "IA" + "IOSFODNN7EXAMPLE"


def _fake_jwt() -> str:
    return "eyJhbGciOiJIUzI1NiJ9" + "." + "eyJzdWIiOiJ1c2VyMSJ9" + "." + "sig1234567890"


class TestPIIDetectionAndRedaction:
    def test_detects_and_redacts_common_pii(self) -> None:
        raw = (
            "Contact alice@example.com or 555-867-5309, SSN 123-45-6789, "
            "IP 192.168.10.20, card 4111-1111-1111-1111."
        )
        assert has_pii(raw)
        kinds = {item["kind"] for item in detect_pii(raw)}
        assert {"email", "phone", "ssn", "ipv4", "credit_card"}.issubset(kinds)
        out = redact_pii(raw)
        for leak in ("alice@example.com", "555-867-5309", "123-45-6789", "192.168.10.20", "4111-1111-1111-1111"):
            assert leak not in out

    def test_luhn_rejects_invalid_card_number(self) -> None:
        bad_card = "order 4111-1111-1111-1112 confirmed"
        assert not any(f["kind"] == "credit_card" for f in detect_pii(bad_card))
        assert "4111-1111-1111-1112" in redact_pii(bad_card)

    def test_redacts_api_keys_jwt_aws_headers_and_jwk(self) -> None:
        sk_proj = _fake_sk("sk-proj-")
        sk_ant = _fake_sk("sk-ant-")
        sk_gen = _fake_sk("sk-")
        aws = _fake_aws()
        jwt = _fake_jwt()
        text = (
            f"keys={sk_proj},{sk_ant},{sk_gen} aws={aws} jwt={jwt} "
            f"Authorization: Bearer {jwt} "
            "Cookie: session=abc123; theme=dark "
            '"private_jwk": {"kty": "RSA", "d": "supersecret"}'
        )
        out = redact_pii(text)
        for secret in (sk_proj, sk_ant, sk_gen, aws, jwt, "session=abc123", "supersecret"):
            assert secret not in out
        assert "Authorization: [REDACTED:AUTH_HEADER]" in out
        assert "Cookie: [REDACTED:COOKIE]" in out

    def test_recursive_redact_payload_handles_nested_and_json_strings(self) -> None:
        sk = _fake_sk("sk-proj-")
        jwt = _fake_jwt()
        nested = {
            "user": "bob@example.org",
            "args": json.dumps({
                "note": f"leaked {sk} and {jwt}",
                "private_jwk": {"kty": "EC", "d": "topsecret"},
                "items": [{"cookie": "sid=xyz"}],
            }),
            "clean": 42,
        }
        redacted = redact_payload(nested)
        assert redacted["clean"] == 42
        assert "bob@example.org" not in redacted["user"]
        inner = json.loads(redacted["args"])
        assert sk not in inner["note"]
        assert jwt not in inner["note"]
        assert "topsecret" not in json.dumps(inner["private_jwk"])
        assert "sid=xyz" not in json.dumps(inner["items"])

    def test_findings_never_contain_raw_secret(self) -> None:
        sk = _fake_sk("sk-proj-")
        findings = detect_pii(f"secret={sk}")
        assert len(findings) == 1
        assert sk not in json.dumps(findings)
        assert set(findings[0].keys()) == {"kind", "start", "end", "length"}
