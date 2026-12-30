"""Adversarial P0/P1 security tests for Lane 1A-2 (api_server, rbac, authlib_sso, memory_mcp)."""

from __future__ import annotations

import base64
import http.client
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

INSTALL_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(INSTALL_DIR))

from agentic_memory.client import MemoryClient
from eval._fixtures import bootstrap_temp_db_clean
from infra.api_server import APIServer
from infra.authlib_sso import (
    SsoAuthError,
    SsoProviderConfig,
    SsoSession,
    SsoSignatureUnverified,
    parse_saml_response,
    sign_token,
    verify_saml_signature,
)
from infra.memory_common import connection_pool
from infra.rbac import check_permission


def _b64(text: str | bytes) -> str:
    raw = text.encode("utf-8") if isinstance(text, str) else text
    return base64.b64encode(raw).decode("ascii")


def _seed_principal(
    conn: sqlite3.Connection,
    principal_id: str,
    tenant_id: str,
    *,
    provider: str = "oidc",
    external_sub: str | None = None,
    roles: tuple[tuple[str, str, str, list[tuple[str, str, str]]], ...] = (),
) -> str:
    """Insert a principal, identity mapping, and optional roles/policies."""
    sub = external_sub or f"sub-{principal_id}"
    conn.execute(
        "INSERT OR REPLACE INTO principals (id, kind, display_name, tenant_id, created_at, updated_at) "
        "VALUES (?, 'user', ?, ?, datetime('now'), datetime('now'))",
        (principal_id, principal_id, tenant_id),
    )
    conn.execute(
        "INSERT OR REPLACE INTO principal_identities (principal_id, provider, external_sub, tenant_id, created_at) "
        "VALUES (?, ?, ?, ?, datetime('now'))",
        (principal_id, provider, sub, tenant_id),
    )
    has_effect = any(
        col[1] == "effect"
        for col in conn.execute("PRAGMA table_info(policies)").fetchall()
    )
    for role_id, role_name, role_tenant, policies in roles:
        conn.execute(
            "INSERT OR IGNORE INTO roles (id, name, tenant_id, description) VALUES (?, ?, ?, '')",
            (role_id, role_name, role_tenant),
        )
        for resource, action, effect in policies:
            if has_effect:
                conn.execute(
                    "INSERT OR IGNORE INTO policies (role_id, resource, action, effect) VALUES (?, ?, ?, ?)",
                    (role_id, resource, action, effect),
                )
            elif effect.lower() == "allow":
                conn.execute(
                    "INSERT OR IGNORE INTO policies (role_id, resource, action) VALUES (?, ?, ?)",
                    (role_id, resource, action),
                )
        conn.execute(
            "INSERT OR IGNORE INTO role_bindings (principal_id, role_id, granted_at, granted_by) "
            "VALUES (?, ?, datetime('now'), 'test')",
            (principal_id, role_id),
        )
    conn.commit()
    return sub


def _mint_jwt(db_path: Path, claims: dict) -> str:
    conn = sqlite3.connect(str(db_path))
    try:
        tok, _kid = sign_token(conn, claims, expires_in=3600)
        return tok
    finally:
        conn.close()


class _FakeElement:
    """Minimal lxml-like element for testing SAML structural checks offline."""

    def __init__(self, tag: str, attrib: dict[str, str] | None = None, text: str | None = None) -> None:
        self.tag = tag
        self.attrib = dict(attrib or {})
        self.text = text
        self.children: list[_FakeElement] = []
        self._parent: _FakeElement | None = None

    def append(self, child: _FakeElement) -> None:
        child._parent = self
        self.children.append(child)

    def get(self, key: str, default: str | None = None) -> str | None:
        return self.attrib.get(key, default)

    def getparent(self) -> _FakeElement | None:
        return self._parent

    def iter(self):
        yield self
        for ch in self.children:
            yield from ch.iter()


def _parse_fake_lxml(raw: bytes, parser: object = None) -> _FakeElement:
    import xml.etree.ElementTree as ET

    if parser is None:
        raise AssertionError("verify_saml_signature must pass a hardened XMLParser")
    if getattr(parser, "resolve_entities", True) is not False:
        raise AssertionError("XMLParser.resolve_entities must be False")
    if getattr(parser, "no_network", False) is not True:
        raise AssertionError("XMLParser.no_network must be True")
    if getattr(parser, "dtd_validation", True) is not False:
        raise AssertionError("XMLParser.dtd_validation must be False")

    def _conv(node: ET.Element) -> _FakeElement:
        fe = _FakeElement(node.tag, node.attrib, node.text)
        for ch in list(node):
            fe.append(_conv(ch))
        return fe

    return _conv(ET.fromstring(raw))


class _FakeXMLParser:
    def __init__(
        self,
        *,
        resolve_entities: bool = True,
        no_network: bool = False,
        dtd_validation: bool = True,
        load_dtd: bool = True,
        huge_tree: bool = True,
    ) -> None:
        self.resolve_entities = resolve_entities
        self.no_network = no_network
        self.dtd_validation = dtd_validation
        self.load_dtd = load_dtd
        self.huge_tree = huge_tree


def _make_stub_xml_modules():
    fake_lxml = types.ModuleType("lxml")
    fake_etree = types.ModuleType("lxml.etree")
    fake_etree.XMLParser = _FakeXMLParser
    fake_etree.fromstring = _parse_fake_lxml
    fake_etree.XMLSyntaxError = ValueError
    fake_lxml.etree = fake_etree

    fake_xmlsec = types.ModuleType("xmlsec")

    class _Node:
        SIGNATURE = "Signature"

    class _KeysManager:
        def add_key(self, key: object) -> None:
            return None

    class _Key:
        @staticmethod
        def from_memory(cert: object, fmt: object, pwd: object) -> object:
            return object()

    class _KeyFormat:
        CERT_PEM = "CERT_PEM"

    class _SignatureContext:
        def __init__(self, manager: object) -> None:
            self.verified: list[object] = []

        def verify(self, sig: object) -> None:
            self.verified.append(sig)

    class _Tree:
        @staticmethod
        def add_ids(doc: object, ids: list[str]) -> None:
            return None

        @staticmethod
        def find_node(doc: _FakeElement, node_name: str) -> _FakeElement | None:
            for el in doc.iter():
                local = el.tag.split("}", 1)[1] if "}" in el.tag else el.tag
                if local == node_name:
                    return el
            return None

    fake_xmlsec.Node = _Node
    fake_xmlsec.KeysManager = _KeysManager
    fake_xmlsec.Key = _Key
    fake_xmlsec.KeyFormat = _KeyFormat
    fake_xmlsec.SignatureContext = _SignatureContext
    fake_xmlsec.tree = _Tree
    return {"lxml": fake_lxml, "lxml.etree": fake_etree, "xmlsec": fake_xmlsec}


class TestLane1A2ApiSecurityP0(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.mkdtemp(prefix="api_sec_p0_")
        self.db_path = Path(self.tmp_dir) / "memory.db"
        self._env_patch = patch.dict(
            os.environ,
            {
                "MEMORY_DB_PATH": str(self.db_path),
                "MEMORY_AUTH_MODE": "closed",
                "MEMORY_RERANKER_DISABLED": "true",
                "MEMORY_WRITE_JOURNAL_ENABLED": "0",
            },
            clear=False,
        )
        self._env_patch.start()
        connection_pool.clear()
        bootstrap_temp_db_clean(self.db_path)
        for cat in ("lessons", "decisions", "sessions", "projects", "architecture"):
            (Path(self.tmp_dir) / "memory" / cat).mkdir(parents=True, exist_ok=True)
        self.static_token = "-".join(("static", "api", "fixture", "0123456789abcdef0123"))
        self.server = APIServer(
            db_path=self.db_path,
            agent_id="static-svc",
            host="127.0.0.1",
            port=0,
            token=self.static_token,
        )

    def tearDown(self) -> None:
        try:
            self.server.server_close()
        except Exception:
            pass
        connection_pool.clear()
        self._env_patch.stop()
        import shutil

        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _req(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        headers: dict | None = None,
        *,
        token: str | None = None,
    ) -> tuple[int, dict]:
        hdrs = dict(headers or {})
        if token is not None:
            hdrs["Authorization"] = f"Bearer {token}"
        elif "Authorization" not in hdrs and "Cookie" not in hdrs:
            hdrs["Authorization"] = f"Bearer {self.static_token}"
        return self.server.handle_request_direct(method=method, path=path, body=body, headers=hdrs)

    def _raw_http_headers(
        self,
        method: str,
        path: str,
        headers: dict[str, str],
        body: bytes = b"",
    ) -> tuple[int, dict[str, str], bytes]:
        srv = APIServer(
            db_path=self.db_path,
            agent_id="sec-p0-raw",
            host="127.0.0.1",
            port=0,
            token=self.static_token,
        )
        srv.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
            try:
                conn.request(method, path, body=body, headers=headers)
                resp = conn.getresponse()
                data = resp.read()
                resp_hdrs = {k.lower(): v for k, v in resp.getheaders()}
                return resp.status, resp_hdrs, data
            finally:
                conn.close()
        finally:
            srv.stop()

    def test_gate3a_network_closed_and_mcp_import_no_open_poison(self) -> None:
        env = {k: v for k, v in os.environ.items() if k != "MEMORY_AUTH_MODE"}
        env["MEMORY_DB_PATH"] = str(self.db_path)
        code = (
            "import os, infra.api_server as s; "
            "srv = s.APIServer(db_path=os.environ['MEMORY_DB_PATH'], agent_id='a', port=0, token='t'*32); "
            "print('api_auth_mode=' + srv.auth_mode); "
            "srv.server_close(); "
            "import memory_mcp; "
            "print('env_after_import=' + repr(os.environ.get('MEMORY_AUTH_MODE')))"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(INSTALL_DIR),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        self.assertIn("api_auth_mode=closed", proc.stdout)
        self.assertIn("env_after_import=None", proc.stdout)

        mcp_src = (INSTALL_DIR / "memory_mcp.py").read_text(encoding="utf-8")
        main_idx = mcp_src.index('if __name__ == "__main__":')
        self.assertNotIn('setdefault("MEMORY_AUTH_MODE", "open")', mcp_src[:main_idx])
        self.assertNotIn('setdefault("MEMORY_AUTH_MODE", "open")', mcp_src[main_idx:])
        self.assertIn("_check_closed_auth_startup_diagnostic(", mcp_src[main_idx:])

    def test_sec001_spoofed_x_tenant_id_rejected_on_static_and_legacy_tokens(self) -> None:
        status, data = self._req(
            "GET",
            "/api/v1/memories",
            headers={"X-Tenant-ID": "victim-tenant"},
        )
        self.assertEqual(status, 403, f"expected 403 on spoofed X-Tenant-ID, got {status}: {data}")

        # Legacy dashboard cookie also binds strictly to default and rejects spoofed X-Tenant-ID.
        st_login, _ = self._req("POST", "/api/v1/auth/login", {"token": self.static_token}, headers={"Authorization": ""})
        self.assertEqual(st_login, 200)
        legacy_jwt = _mint_jwt(
            self.db_path,
            {"sub": "legacy", "provider": "dashboard", "auth_kind": "legacy", "tenant_id": "victim-tenant"},
        )
        st_spoof, _ = self._req(
            "GET",
            "/api/v1/memories",
            headers={"Cookie": f"am_token={legacy_jwt}", "X-Tenant-ID": "victim-tenant"},
        )
        self.assertEqual(st_spoof, 403)

    def test_sec001_unresolved_jwt_fails_closed_401(self) -> None:
        unknown_jwt = _mint_jwt(self.db_path, {"sub": "ghost-user", "provider": "okta", "tenant_id": "tenant-a"})
        st1, _ = self._req("GET", "/api/v1/memories", token=unknown_jwt, headers={"X-Tenant-ID": "tenant-a"})
        self.assertEqual(st1, 401)

        missing_claims_jwt = _mint_jwt(self.db_path, {"email": "no-sub@example.com"})
        st2, _ = self._req("GET", "/api/v1/memories", token=missing_claims_jwt)
        self.assertEqual(st2, 401)

        # WebSocket upgrade must also fail closed on unresolved JWT.
        ws_status, _, _ = self._raw_http_headers(
            "GET",
            "/ws",
            headers={
                "Host": "127.0.0.1",
                "Upgrade": "websocket",
                "Connection": "Upgrade",
                "Sec-WebSocket-Key": base64.b64encode(b"0123456789abcdef").decode("ascii"),
                "Sec-WebSocket-Version": "13",
                "Authorization": f"Bearer {unknown_jwt}",
            },
        )
        self.assertEqual(ws_status, 401)

    def test_sec001_resolved_principal_tenant_binding_and_global_admin(self) -> None:
        conn = sqlite3.connect(str(self.db_path))
        try:
            sub_a = _seed_principal(
                conn,
                "user-a",
                "tenant-a",
                roles=(
                    ("r-a-read", "memory:read", "tenant-a", [("memory", "read", "allow")]),
                ),
            )
            sub_adm = _seed_principal(
                conn,
                "default-ops-adm",
                "default",
                roles=(
                    (
                        "r-default-ops-adm",
                        "ops:admin",
                        "default",
                        [
                            ("ops", "admin", "allow"),
                            ("memory", "read", "allow"),
                            ("memory", "write", "allow"),
                            ("memory", "delete", "allow"),
                            ("memory", "admin", "allow"),
                        ],
                    ),
                ),
            )
            sub_global_adm = _seed_principal(
                conn,
                "global-adm",
                "global",
                roles=(
                    (
                        "role_ops_admin",
                        "ops:admin",
                        "global",
                        [
                            ("ops", "admin", "allow"),
                            ("memory", "read", "allow"),
                            ("memory", "write", "allow"),
                            ("memory", "delete", "allow"),
                            ("memory", "admin", "allow"),
                        ],
                    ),
                ),
            )
            sub_mem_adm = _seed_principal(
                conn,
                "default-mem-adm",
                "default",
                roles=(
                    (
                        "r-mem-adm",
                        "memory:admin",
                        "default",
                        [
                            ("memory", "read", "allow"),
                            ("memory", "write", "allow"),
                            ("memory", "delete", "allow"),
                            ("memory", "admin", "allow"),
                        ],
                    ),
                ),
            )
        finally:
            conn.close()

        jwt_a = _mint_jwt(self.db_path, {"sub": sub_a, "provider": "oidc", "tenant_id": "tenant-b"})
        st_spoof, _ = self._req("GET", "/api/v1/memories", token=jwt_a, headers={"X-Tenant-ID": "tenant-b"})
        self.assertEqual(st_spoof, 403)
        st_match, _ = self._req("GET", "/api/v1/memories", token=jwt_a, headers={"X-Tenant-ID": "tenant-a"})
        self.assertEqual(st_match, 200)

        # F9: default-tenant memory:admin must NOT get cross-tenant superadmin access.
        jwt_mem_adm = _mint_jwt(self.db_path, {"sub": sub_mem_adm, "provider": "oidc", "tenant_id": "default"})
        st_mem_adm, _ = self._req("GET", "/api/v1/memories", token=jwt_mem_adm, headers={"X-Tenant-ID": "tenant-b"})
        self.assertEqual(st_mem_adm, 403)

        # P0 #1: default-tenant ops:admin must NOT get cross-tenant superadmin access.
        jwt_adm = _mint_jwt(self.db_path, {"sub": sub_adm, "provider": "oidc", "tenant_id": "default"})
        st_adm, _ = self._req("GET", "/api/v1/memories", token=jwt_adm, headers={"X-Tenant-ID": "tenant-b"})
        self.assertEqual(st_adm, 403)

        # True global-tenant ops:admin retains cross-tenant access.
        jwt_global_adm = _mint_jwt(self.db_path, {"sub": sub_global_adm, "provider": "oidc", "tenant_id": "global"})
        st_global_adm, _ = self._req("GET", "/api/v1/memories", token=jwt_global_adm, headers={"X-Tenant-ID": "tenant-b"})
        self.assertEqual(st_global_adm, 200)

    def test_bs006_saml_xxe_xsw_and_audience_rejected(self) -> None:
        xxe_utf8 = (
            '<?xml version="1.0"?>'
            '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
            '<saml2p:Response xmlns:saml2p="urn:oasis:names:tc:SAML:2.0:protocol" '
            'xmlns:saml2="urn:oasis:names:tc:SAML:2.0:assertion">'
            '<saml2:Assertion ID="a1"><saml2:Subject><saml2:NameID>&xxe;</saml2:NameID></saml2:Subject>'
            "</saml2:Assertion></saml2p:Response>"
        )
        with self.assertRaises(SsoAuthError):
            parse_saml_response(_b64(xxe_utf8))

        xxe_utf16 = xxe_utf8.encode("utf-16")
        with self.assertRaises(SsoAuthError):
            parse_saml_response(_b64(xxe_utf16))

        wrong_aud_xml = (
            '<saml2p:Response xmlns:saml2p="urn:oasis:names:tc:SAML:2.0:protocol" '
            'xmlns:saml2="urn:oasis:names:tc:SAML:2.0:assertion">'
            '<saml2:Assertion ID="a1">'
            '<saml2:Conditions NotBefore="2020-01-01T00:00:00Z" NotOnOrAfter="2099-01-01T00:00:00Z">'
            "<saml2:AudienceRestriction><saml2:Audience>https://other-sp.example</saml2:Audience></saml2:AudienceRestriction>"
            "</saml2:Conditions>"
            "<saml2:Subject><saml2:NameID>alice@example.com</saml2:NameID></saml2:Subject>"
            "</saml2:Assertion></saml2p:Response>"
        )
        with self.assertRaises(SsoAuthError):
            parse_saml_response(_b64(wrong_aud_xml), expected_audience="https://our-sp.example")

        session = SsoSession(SsoProviderConfig(name="okta", kind="saml", entity_id="https://our-sp.example"))
        with self.assertRaises(SsoSignatureUnverified):
            session.parse_callback(saml_response=_b64(wrong_aud_xml))
        with patch("infra.authlib_sso.verify_saml_signature") as mock_verify:
            with self.assertRaises(SsoAuthError):
                session.parse_callback(saml_response=_b64(wrong_aud_xml), cert_pem="CERT")
        mock_verify.assert_called_once_with(
            _b64(wrong_aud_xml),
            cert_pem="CERT",
            expected_audience="https://our-sp.example",
        )

        # Test XSW, XXE, and Audience enforcement inside verify_saml_signature with stubbed lxml/xmlsec.
        stub_mods = _make_stub_xml_modules()
        with patch.dict(sys.modules, stub_mods):
            with self.assertRaises(SsoAuthError):
                verify_saml_signature(_b64(xxe_utf8), cert_pem="CERT")

            xsw_dup_assertion = (
                '<saml2p:Response xmlns:saml2p="urn:oasis:names:tc:SAML:2.0:protocol" '
                'xmlns:saml2="urn:oasis:names:tc:SAML:2.0:assertion" '
                'xmlns:ds="http://www.w3.org/2000/09/xmldsig#">'
                '<saml2:Assertion ID="signed-id">'
                '<ds:Signature><ds:SignedInfo><ds:Reference URI="#signed-id"/></ds:SignedInfo></ds:Signature>'
                "<saml2:Subject><saml2:NameID>legit@example.com</saml2:NameID></saml2:Subject>"
                "</saml2:Assertion>"
                '<saml2:Assertion ID="evil-id">'
                "<saml2:Subject><saml2:NameID>admin@example.com</saml2:NameID></saml2:Subject>"
                "</saml2:Assertion></saml2p:Response>"
            )
            with self.assertRaises(SsoSignatureUnverified):
                verify_saml_signature(_b64(xsw_dup_assertion), cert_pem="CERT")

            xsw_wrong_ref = (
                '<saml2p:Response xmlns:saml2p="urn:oasis:names:tc:SAML:2.0:protocol" '
                'xmlns:saml2="urn:oasis:names:tc:SAML:2.0:assertion" '
                'xmlns:ds="http://www.w3.org/2000/09/xmldsig#" ID="resp-1">'
                '<saml2:Assertion ID="target-id">'
                '<ds:Signature><ds:SignedInfo><ds:Reference URI="#other-id"/></ds:SignedInfo></ds:Signature>'
                "<saml2:Subject><saml2:NameID>admin@example.com</saml2:NameID></saml2:Subject>"
                "</saml2:Assertion></saml2p:Response>"
            )
            with self.assertRaises(SsoSignatureUnverified):
                verify_saml_signature(_b64(xsw_wrong_ref), cert_pem="CERT")

            valid_signed_wrong_aud = (
                '<saml2p:Response xmlns:saml2p="urn:oasis:names:tc:SAML:2.0:protocol" '
                'xmlns:saml2="urn:oasis:names:tc:SAML:2.0:assertion" '
                'xmlns:ds="http://www.w3.org/2000/09/xmldsig#">'
                '<saml2:Assertion ID="a1">'
                '<ds:Signature><ds:SignedInfo><ds:Reference URI="#a1"/></ds:SignedInfo></ds:Signature>'
                '<saml2:Conditions><saml2:AudienceRestriction>'
                "<saml2:Audience>https://wrong.example</saml2:Audience>"
                "</saml2:AudienceRestriction></saml2:Conditions>"
                "<saml2:Subject><saml2:NameID>alice@example.com</saml2:NameID></saml2:Subject>"
                "</saml2:Assertion></saml2p:Response>"
            )
            with self.assertRaises(SsoAuthError):
                verify_saml_signature(
                    _b64(valid_signed_wrong_aud),
                    cert_pem="CERT",
                    expected_audience="https://our-sp.example",
                )

    def test_sec006_cors_prefix_bypass_rejected_without_credentials(self) -> None:
        bad_origins = [
            "http://localhost.evil.com",
            "http://127.0.0.1.attacker.tld",
            "https://tauri.localhost.evil.com",
            "http://localhost@evil.com",
        ]
        for origin in bad_origins:
            st, hdrs, _ = self._raw_http_headers(
                "OPTIONS",
                "/api/v1/memories",
                headers={"Host": "127.0.0.1", "Origin": origin},
            )
            self.assertEqual(st, 204)
            self.assertNotIn("access-control-allow-origin", hdrs, origin)
            self.assertNotIn("access-control-allow-credentials", hdrs, origin)

        st_ok, hdrs_ok, _ = self._raw_http_headers(
            "OPTIONS",
            "/api/v1/memories",
            headers={"Host": "127.0.0.1", "Origin": "http://localhost:3000"},
        )
        self.assertEqual(st_ok, 204)
        self.assertEqual(hdrs_ok.get("access-control-allow-origin"), "http://localhost:3000")
        self.assertEqual(hdrs_ok.get("access-control-allow-credentials"), "true")

    def test_bs003_rest_search_enforces_rbac_and_tenant_binding(self) -> None:
        conn = sqlite3.connect(str(self.db_path))
        try:
            sub_a_no_read = _seed_principal(conn, "no-read-a", "tenant-a")
            sub_a_reader = _seed_principal(
                conn,
                "reader-a",
                "tenant-a",
                roles=(("r-a-rd", "memory:read", "tenant-a", [("memory", "read", "allow")]),),
            )
            sub_b_reader = _seed_principal(
                conn,
                "reader-b",
                "tenant-b",
                roles=(("r-b-rd", "memory:read", "tenant-b", [("memory", "read", "allow")]),),
            )
            conn.execute(
                "INSERT INTO memories (id, content, category, tenant_id, created_at, updated_at) "
                "VALUES (?, ?, 'lessons', 'tenant-a', datetime('now'), datetime('now'))",
                ("lessons/secret-alpha", "alpha confidential launch code zqx918"),
            )
            conn.commit()
        finally:
            conn.close()

        jwt_no_read = _mint_jwt(self.db_path, {"sub": sub_a_no_read, "provider": "oidc"})
        st_get_403, _ = self._req("GET", "/api/v1/memories/search?query=zqx918", token=jwt_no_read)
        st_post_403, _ = self._req("POST", "/api/v1/memories/search", {"query": "zqx918"}, token=jwt_no_read)
        self.assertEqual(st_get_403, 403)
        self.assertEqual(st_post_403, 403)

        jwt_b = _mint_jwt(self.db_path, {"sub": sub_b_reader, "provider": "oidc"})
        st_b_get, data_b_get = self._req("GET", "/api/v1/memories/search?query=zqx918", token=jwt_b)
        st_b_post, data_b_post = self._req(
            "POST",
            "/api/v1/memories/search",
            {"query": "zqx918", "include_global": False, "tenant_id": "tenant-a"},
            token=jwt_b,
        )
        self.assertEqual(st_b_get, 200)
        self.assertEqual(st_b_post, 200)
        self.assertEqual(data_b_get.get("results"), [])
        self.assertEqual(data_b_post.get("results"), [])

        jwt_a = _mint_jwt(self.db_path, {"sub": sub_a_reader, "provider": "oidc"})
        st_a_get, data_a_get = self._req("GET", "/api/v1/memories/search?query=zqx918", token=jwt_a)
        self.assertEqual(st_a_get, 200)
        ids = [r["id"] for r in data_a_get.get("results", [])]
        self.assertIn("lessons/secret-alpha", ids)

    def test_f016_fp015_tools_call_allowlist_and_admin_rbac(self) -> None:
        import mcp_surface.mcp_tools as tools

        conn = sqlite3.connect(str(self.db_path))
        try:
            sub_reader = _seed_principal(
                conn,
                "core-user",
                "tenant-a",
                roles=(("r-core", "memory:read", "tenant-a", [("memory", "read", "allow")]),),
            )
            sub_ops_admin = _seed_principal(
                conn,
                "ops-adm",
                "tenant-a",
                roles=(("r-ops", "ops:admin", "tenant-a", [("ops", "admin", "allow"), ("memory", "read", "allow")]),),
            )
        finally:
            conn.close()

        jwt_reader = _mint_jwt(self.db_path, {"sub": sub_reader, "provider": "oidc"})
        jwt_admin = _mint_jwt(self.db_path, {"sub": sub_ops_admin, "provider": "oidc"})

        # Arbitrary ADMIN and DEPRECATED tools are blocked even for ops:admin.
        for blocked in ("memory_consolidate", "memory_facts_list", "memory_run_tier_migration"):
            st, _ = self._req("POST", "/api/v1/tools/call", {"tool": blocked, "args": {}}, token=jwt_admin)
            self.assertEqual(st, 403, f"expected 403 for {blocked}, got {st}")

        # 4 IDE admin tools require admin RBAC.
        for ide_tool in (
            "memory_graph_traverse",
            "memory_compact",
            "memory_check_contradictions",
            "memory_maintenance",
        ):
            st_deny, _ = self._req("POST", "/api/v1/tools/call", {"tool": ide_tool, "args": {}}, token=jwt_reader)
            self.assertEqual(st_deny, 403, f"expected 403 for non-admin calling {ide_tool}")

            with patch.object(tools, ide_tool, return_value='{"ok": true}'):
                st_allow, data_allow = self._req(
                    "POST",
                    "/api/v1/tools/call",
                    {"tool": ide_tool, "args": {}},
                    token=jwt_admin,
                )
            self.assertEqual(st_allow, 200, f"expected 200 for ops:admin calling {ide_tool}: {data_allow}")

        # CORE tool works for reader.
        with patch.object(tools, "memory_search", return_value='{"results": []}'):
            st_core, _ = self._req(
                "POST",
                "/api/v1/tools/call",
                {"tool": "memory_search", "args": {"query": "hi"}},
                token=jwt_reader,
            )
        self.assertEqual(st_core, 200)

    def test_sec004_rbac_deny_beats_allow_and_no_bypass_list(self) -> None:
        conn = sqlite3.connect(str(self.db_path))
        try:
            # migration:054 legitimately seeds DB role_bindings for 'default';
            # removing DB bindings must yield False (no hardcoded bypass list).
            conn.execute("DELETE FROM role_bindings WHERE principal_id = 'default'")
            conn.commit()
            for name in ("system", "admin", "ami", "default", "test-agent", "local"):
                self.assertFalse(
                    check_permission(conn, name, "memory", "admin"),
                    f"hardcoded bypass must be removed for {name}",
                )

            # Explicit ACL deny beats allow on standard schema.
            _seed_principal(
                conn,
                "acl-user",
                "tenant-a",
                roles=(("r-acl-allow", "allow:role", "tenant-a", [("memory", "write", "allow")]),),
            )
            conn.execute(
                "INSERT INTO acl_overrides (principal_id, resource_id, action, effect, granted_by) "
                "VALUES ('acl-user', 'memory', 'write', 'deny', 'test')"
            )
            conn.commit()
            self.assertFalse(check_permission(conn, "acl-user", "memory", "write"))
        finally:
            conn.close()

        # Policy-level effect='deny' beats effect='allow' when policies.effect exists.
        mem_conn = sqlite3.connect(":memory:")
        try:
            mem_conn.executescript(
                """
                CREATE TABLE role_bindings (principal_id TEXT, role_id TEXT);
                CREATE TABLE policies (role_id TEXT, resource TEXT, action TEXT, effect TEXT);
                CREATE TABLE acl_overrides (principal_id TEXT, resource_id TEXT, action TEXT, effect TEXT);
                INSERT INTO role_bindings VALUES ('dual-role-user', 'r-allow');
                INSERT INTO role_bindings VALUES ('dual-role-user', 'r-deny');
                INSERT INTO policies VALUES ('r-allow', 'memory', 'write', 'allow');
                INSERT INTO policies VALUES ('r-deny', 'memory', 'write', 'deny');
                """
            )
            self.assertFalse(check_permission(mem_conn, "dual-role-user", "memory", "write"))
        finally:
            mem_conn.close()

    def test_sec008_sec009_route_rbac_and_cross_tenant_control_plane_403(self) -> None:
        conn = sqlite3.connect(str(self.db_path))
        try:
            sub_reader = _seed_principal(
                conn,
                "plain-reader",
                "tenant-a",
                roles=(("r-pr", "memory:read", "tenant-a", [("memory", "read", "allow")]),),
            )
            sub_tenant_a_admin = _seed_principal(
                conn,
                "ta-admin",
                "tenant-a",
                roles=(("r-ta-adm", "memory:admin", "tenant-a", [("memory", "admin", "allow")]),),
            )
            _seed_principal(conn, "victim-user", "tenant-b")
            conn.execute(
                "INSERT OR IGNORE INTO roles (id, name, tenant_id, description) "
                "VALUES ('victim-role', 'memory:admin', 'tenant-b', '')"
            )
            conn.commit()
        finally:
            conn.close()

        jwt_reader = _mint_jwt(self.db_path, {"sub": sub_reader, "provider": "oidc"})
        for method, path, body in (
            ("POST", "/api/v1/memories/clear", {}),
            ("POST", "/api/v1/maintenance/rebuild", {}),
            ("POST", "/api/v1/maintenance/compact", {}),
            ("POST", "/api/v1/maintenance/integrity", {}),
            ("GET", "/api/v1/audit/logs", None),
            ("POST", "/api/v1/memories/session/end", {"summary": "done"}),
            ("POST", "/api/v1/memories/lessons%2Ffoo/supersede", {"rationale": "x"}),
            ("POST", "/api/v1/memories/lessons%2Ffoo/restore", {}),
            ("GET", "/api/v1/cloud/deployments?customer_id=other", None),
        ):
            st, _ = self._req(method, path, body, token=jwt_reader)
            self.assertEqual(st, 403, f"expected 403 for {method} {path}, got {st}")

        # _exec_delete_memory must not bypass RBAC when _principal is None.
        self.assertFalse(
            MemoryClient(db_path=self.db_path).delete("nonexistent", tenant_id="tenant-a"),
        )
        jwt_ta = _mint_jwt(self.db_path, {"sub": sub_tenant_a_admin, "provider": "oidc"})
        # Cross-tenant RBAC/ACL mutations must return 403 for tenant-scoped admin.
        for method, path, body in (
            ("POST", "/api/v1/rbac/principals", {"id": "p-evil", "tenant_id": "tenant-b"}),
            ("POST", "/api/v1/rbac/roles", {"id": "r-evil", "tenant_id": "tenant-b"}),
            ("POST", "/api/v1/rbac/bindings", {"principal_id": "victim-user", "role_id": "victim-role"}),
            ("DELETE", "/api/v1/rbac/bindings?principal_id=victim-user&role_id=victim-role", None),
            ("POST", "/api/v1/acl/rules", {"principal_id": "victim-user", "resource_id": "memory", "action": "read", "effect": "allow"}),
            ("DELETE", "/api/v1/acl/rules?principal_id=victim-user&resource_id=memory&action=read", None),
        ):
            st, data = self._req(method, path, body, token=jwt_ta)
            self.assertEqual(st, 403, f"expected 403 for cross-tenant {method} {path}, got {st}: {data}")

        # Invalid ACL effect rejected with 400.
        st_eff, _ = self._req(
            "POST",
            "/api/v1/acl/rules",
            {"principal_id": "plain-reader", "resource_id": "memory", "action": "read", "effect": "maybe"},
            token=jwt_ta,
        )
        self.assertEqual(st_eff, 400)

    def test_p1_r1_f1_query_allowlist_and_rbac(self) -> None:
        conn = sqlite3.connect(str(self.db_path))
        try:
            sub_zero = _seed_principal(conn, "q-zero", "tenant-a")
            sub_reader = _seed_principal(
                conn,
                "q-reader",
                "tenant-a",
                roles=(("r-q-read", "memory:read", "tenant-a", [("memory", "read", "allow")]),),
            )
            conn.execute(
                "INSERT INTO memories (id, content, category, tenant_id, tags, metadata, created_at, updated_at) "
                "VALUES ('lessons/ta', 'alpha secret', 'lessons', 'tenant-a', '[]', '{}', datetime('now'), datetime('now'))"
            )
            conn.execute(
                "INSERT INTO memories (id, content, category, tenant_id, tags, metadata, created_at, updated_at) "
                "VALUES ('lessons/tb', 'bravo secret', 'lessons', 'tenant-b', '[]', '{}', datetime('now'), datetime('now'))"
            )
            conn.execute(
                "INSERT INTO memories_fts (id, content, tags, category) VALUES ('lessons/tb', 'bravo secret', '', 'lessons')"
            )
            conn.commit()
        finally:
            conn.close()

        jwt_zero = _mint_jwt(self.db_path, {"sub": sub_zero, "provider": "oidc"})
        st_zero, _ = self._req("POST", "/api/v1/query", {"sql": "SELECT id FROM memories"}, token=jwt_zero)
        self.assertEqual(st_zero, 403)

        jwt_reader = _mint_jwt(self.db_path, {"sub": sub_reader, "provider": "oidc"})
        st_ok, data_ok = self._req("POST", "/api/v1/query", {"sql": "SELECT id, content FROM memories"}, token=jwt_reader)
        self.assertEqual(st_ok, 200, data_ok)
        self.assertEqual([r["id"] for r in data_ok["results"]], ["lessons/ta"])

        for leak_sql in (
            "SELECT id, content FROM memories_fts",
            "SELECT * FROM memory_revision_log",
            "SELECT * FROM backlinks",
            "SELECT * FROM gdpr_requests",
            "SELECT * FROM user_access_log",
            "SELECT * FROM memory_field_crdt",
            "SELECT * FROM shared_tasks",
        ):
            st_leak, data_leak = self._req("POST", "/api/v1/query", {"sql": leak_sql}, token=jwt_reader)
            self.assertIn(st_leak, (400, 403), f"expected block for {leak_sql}, got {st_leak}: {data_leak}")
            self.assertNotIn("bravo secret", json.dumps(data_leak))

    def test_p1_r1_f2_gateway_proxy_authz_ownership_and_traversal(self) -> None:
        from infra_cloud.store import CloudStateStore

        cloud_db = Path(self.tmp_dir) / "cloud_state.db"
        store = CloudStateStore(cloud_db)
        store.create_customer("victim-cust", "v@example.com")
        store.create_deployment(
            deployment_id="dep-victim",
            customer_id="victim-cust",
            tenant_id="tenant-b",
            api_base="https://example.com/api",
        )
        conn = sqlite3.connect(str(self.db_path))
        try:
            sub_ops_a = _seed_principal(
                conn,
                "gw-ops-a",
                "tenant-a",
                roles=(("r-gw-ops-a", "ops:reader", "tenant-a", [("ops", "read", "allow")]),),
            )
            sub_zero = _seed_principal(conn, "gw-zero", "tenant-a")
        finally:
            conn.close()

        jwt_zero = _mint_jwt(self.db_path, {"sub": sub_zero, "provider": "oidc"})
        st_unauth, _ = self._req("GET", "/gateway/dep-victim/api/v1/memories", token=jwt_zero)
        self.assertEqual(st_unauth, 403)

        jwt_ops_a = _mint_jwt(self.db_path, {"sub": sub_ops_a, "provider": "oidc"})
        st_cross, _ = self._req("GET", "/gateway/dep-victim/api/v1/memories", token=jwt_ops_a)
        self.assertEqual(st_cross, 403)

        for bad in ("/gateway/dep-victim/%2e%2e/secret", "/gateway/dep-victim/a%5cb", "/gateway/dep-victim/a%00b"):
            st_bad, _ = self._req("GET", bad, token=jwt_ops_a)
            self.assertEqual(st_bad, 400, f"expected 400 for {bad}, got {st_bad}")

    def test_p1_r1_f4_f5_f9_f13_f14_f15_f16_auth_and_rbac_hardening(self) -> None:
        from infra.api_server import _is_allowed_cors_origin

        conn = sqlite3.connect(str(self.db_path))
        try:
            _seed_principal(
                conn,
                "dash-user",
                "tenant-a",
                roles=(("r-du", "memory:read", "tenant-a", [("memory", "read", "allow")]),),
            )
            sub_zero = _seed_principal(conn, "zero-user", "tenant-a")
            sub_ta_adm = _seed_principal(
                conn,
                "ta-adm2",
                "tenant-a",
                roles=(
                    (
                        "r-ta-adm2",
                        "memory:admin",
                        "tenant-a",
                        [("memory", "admin", "allow"), ("memory", "read", "allow"), ("memory", "write", "allow")],
                    ),
                ),
            )
            _seed_principal(conn, "ta-member", "tenant-a")
            conn.execute(
                "INSERT OR IGNORE INTO roles (id, name, tenant_id, description) "
                "VALUES ('builtin-reader', 'memory:reader', 'default', '')"
            )
            conn.execute(
                "INSERT OR IGNORE INTO roles (id, name, tenant_id, description) "
                "VALUES ('builtin-ops-admin', 'ops:admin', 'default', '')"
            )
            conn.execute(
                "INSERT INTO memories (id, content, category, tenant_id, tags, metadata, created_at, updated_at) "
                "VALUES ('belief/b1', 'test belief', 'belief', 'tenant-a', '[]', '{}', datetime('now'), datetime('now'))"
            )
            conn.commit()
        finally:
            conn.close()

        # F4: dashboard_principal JWT resolves against principals.id directly.
        dash_jwt = _mint_jwt(
            self.db_path,
            {"sub": "dash-user", "provider": "dashboard", "auth_kind": "dashboard_principal"},
        )
        st_dash, _ = self._req("GET", "/api/v1/memories/stats", token=dash_jwt)
        self.assertEqual(st_dash, 200)
        ghost_jwt = _mint_jwt(
            self.db_path,
            {"sub": "does-not-exist", "provider": "dashboard", "auth_kind": "dashboard_principal"},
        )
        st_ghost, _ = self._req("GET", "/api/v1/memories/stats", token=ghost_jwt)
        self.assertEqual(st_ghost, 401)

        # F5: zero-role principal denied on stats, get, belief mutations, archive-stale.
        jwt_zero = _mint_jwt(self.db_path, {"sub": sub_zero, "provider": "oidc"})
        for method, path, body in (
            ("GET", "/api/v1/memories/stats", None),
            ("GET", "/api/v1/memories/belief%2Fb1", None),
            ("POST", "/api/v1/beliefs/belief%2Fb1/pin", {"pinned": True}),
            ("POST", "/api/v1/beliefs/belief%2Fb1/confirm", {}),
            ("POST", "/api/v1/beliefs/belief%2Fb1/supersede", {"content": "new"}),
            ("POST", "/api/v1/beliefs/belief%2Fb1/retract", {"reason": "old"}),
            ("POST", "/api/v1/memories/archive-stale", {"min_fitness": 0.9, "min_age_days": 0}),
        ):
            st, _ = self._req(method, path, body, token=jwt_zero)
            self.assertEqual(st, 403, f"expected 403 for {method} {path}, got {st}")

        # F15: invalid belief id returns 400.
        st_bad_bid, _ = self._req("POST", "/api/v1/beliefs/..%2Fsecret/pin", {"pinned": True}, token=dash_jwt)
        self.assertEqual(st_bad_bid, 400)

        # F9: tenant admin can bind built-in non-admin role to own tenant principal, NOT ops:admin.
        jwt_ta_adm = _mint_jwt(self.db_path, {"sub": sub_ta_adm, "provider": "oidc"})
        st_grant_ok, _ = self._req(
            "POST",
            "/api/v1/rbac/bindings",
            {"principal_id": "ta-member", "role_id": "builtin-reader"},
            token=jwt_ta_adm,
        )
        self.assertEqual(st_grant_ok, 200)
        st_grant_ops, _ = self._req(
            "POST",
            "/api/v1/rbac/bindings",
            {"principal_id": "ta-member", "role_id": "builtin-ops-admin"},
            token=jwt_ta_adm,
        )
        self.assertEqual(st_grant_ops, 403)
        for ops_tool in ("memory_maintenance", "memory_compact", "memory_advanced"):
            st_ops, _ = self._req("POST", "/api/v1/tools/call", {"tool": ops_tool, "args": {}}, token=jwt_ta_adm)
            self.assertEqual(st_ops, 403, f"expected 403 for memory:admin calling {ops_tool}")

        # F13: CORS rejects wildcard, null, path/query/fragment, invalid port.
        for evil in ("*", "null", "http://localhost/evil", "http://localhost:99999", "http://localhost?x=1"):
            self.assertFalse(_is_allowed_cors_origin(evil), f"expected False for {evil}")

        # F14: server auth_mode="closed" wins even when env MEMORY_AUTH_MODE="open".
        with patch.dict(os.environ, {"MEMORY_AUTH_MODE": "open"}):
            closed_srv = APIServer(
                db_path=self.db_path,
                agent_id="static-svc",
                host="127.0.0.1",
                port=0,
                token=self.static_token,
                auth_mode="closed",
            )
            try:
                st_closed, _ = closed_srv.handle_request_direct(
                    method="GET",
                    path="/api/v1/memories/stats",
                    headers={"Authorization": f"Bearer {jwt_zero}"},
                )
                self.assertEqual(st_closed, 403)
            finally:
                closed_srv.server_close()

        # F16: Sec-WebSocket-Protocol accepts valid JWT.
        st_ws, _ = self._req(
            "GET",
            "/ws",
            headers={
                "Upgrade": "websocket",
                "Connection": "Upgrade",
                "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
                "Sec-WebSocket-Version": "13",
                "Sec-WebSocket-Protocol": dash_jwt,
            },
        )
        self.assertNotEqual(st_ws, 401)

    def test_p1_r1_f10_saml_utf32_time_and_ssrf_redirects(self) -> None:
        from infra.authlib_sso import (
            IdPMetadataCache,
            SsoProviderConfig,
            SsoSession,
            _parse_saml_time,
            _reject_dtd_or_entity,
        )

        # UTF-32-LE BOM XXE must be rejected.
        xxe_utf32_le = '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><r/>'.encode("utf-32-le")
        with self.assertRaises(SsoAuthError):
            _reject_dtd_or_entity(b"\xff\xfe\x00\x00" + xxe_utf32_le)

        # _parse_saml_time must handle explicit timezone offsets accurately (no local-TZ skew).
        self.assertAlmostEqual(_parse_saml_time("2026-01-01T00:00:00Z"), 1767225600.0, places=2)
        self.assertAlmostEqual(_parse_saml_time("2026-01-01T05:30:00+05:30"), 1767225600.0, places=2)

        # IdPMetadataCache.fetch must use ssrf_safe_urlopen with max_redirects=0.
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute(
                "CREATE TABLE sso_idp_cache ("
                "id TEXT PRIMARY KEY, metadata_xml TEXT NOT NULL, fetched_at TEXT NOT NULL)"
            )
            fake_resp = MagicMock()
            fake_resp.__enter__.return_value = fake_resp
            fake_resp.__exit__.return_value = None
            fake_resp.read.return_value = b"<EntityDescriptor/>"
            with patch("infra.authlib_sso.ssrf_safe_urlopen", return_value=fake_resp) as mock_open:
                IdPMetadataCache.fetch(conn, "idp1", "https://idp.example.com/meta")
            self.assertEqual(mock_open.call_args.args[0], "https://idp.example.com/meta")
            self.assertEqual(mock_open.call_args.kwargs.get("max_redirects"), 0)
            self.assertIs(mock_open.call_args.kwargs.get("allow_local"), False)
        finally:
            conn.close()

        # _oidc_exchange_code must use ssrf_safe_urlopen with max_redirects=0.
        cfg = SsoProviderConfig(
            name="oidc-test",
            kind="oidc",
            client_id="cid",
            client_secret="csec",
            token_url="https://idp.example.com/token",
        )
        session = SsoSession(cfg)
        fake_post_resp = MagicMock()
        fake_post_resp.__enter__.return_value = fake_post_resp
        fake_post_resp.__exit__.return_value = None
        fake_post_resp.read.return_value = b'{"id_token": "hdr.pay.sig"}'
        with patch("infra.authlib_sso.ssrf_safe_urlopen", return_value=fake_post_resp) as mock_open:
            tok = session._oidc_exchange_code("code-123")
        self.assertEqual(tok, "hdr.pay.sig")
        self.assertEqual(mock_open.call_args.args[0].full_url, "https://idp.example.com/token")
        self.assertEqual(mock_open.call_args.kwargs.get("max_redirects"), 0)
        self.assertIs(mock_open.call_args.kwargs.get("allow_local"), False)

    def test_r2_1_cross_tenant_admin_escalation_blocked(self) -> None:
        from agent_context import temporary_agent_context
        from infra.authorizer import _is_cross_tenant_admin, mcp_authorize
        from mcp_surface import mcp_memory, mcp_verbs

        conn = sqlite3.connect(str(self.db_path))
        try:
            _seed_principal(
                conn,
                "ta-mem-admin",
                "tenant-a",
                roles=(
                    (
                        "r-r2-ta-mem-adm",
                        "memory:admin",
                        "tenant-a",
                        [
                            ("memory", "read", "allow"),
                            ("memory", "write", "allow"),
                            ("memory", "delete", "allow"),
                            ("memory", "admin", "allow"),
                        ],
                    ),
                ),
            )
            sub_ta_mem = conn.execute(
                "SELECT external_sub FROM principal_identities WHERE principal_id = 'ta-mem-admin'"
            ).fetchone()[0]
            _seed_principal(
                conn,
                "ta-local-ops",
                "tenant-a",
                roles=(
                    (
                        "r-r2-ta-ops",
                        "ops:admin",
                        "tenant-a",
                        [
                            ("ops", "admin", "allow"),
                            ("memory", "read", "allow"),
                            ("memory", "write", "allow"),
                            ("memory", "admin", "allow"),
                        ],
                    ),
                ),
            )
            _seed_principal(
                conn,
                "default-mem-only",
                "default",
                roles=(
                    (
                        "r-r2-def-mem-adm",
                        "memory:admin",
                        "default",
                        [
                            ("memory", "read", "allow"),
                            ("memory", "write", "allow"),
                            ("memory", "admin", "allow"),
                        ],
                    ),
                ),
            )
            sub_def_mem = conn.execute(
                "SELECT external_sub FROM principal_identities WHERE principal_id = 'default-mem-only'"
            ).fetchone()[0]
            _seed_principal(conn, "global-ops-r2", "default")
            existing_ops = conn.execute(
                "SELECT id FROM roles WHERE name = 'ops:admin' AND tenant_id IN ('default', 'global') LIMIT 1"
            ).fetchone()
            if existing_ops is not None:
                global_ops_rid = existing_ops[0]
            else:
                global_ops_rid = "r-r2-global-ops"
                conn.execute(
                    "INSERT INTO roles (id, name, tenant_id, description) VALUES (?, 'ops:admin', 'global', '')",
                    (global_ops_rid,),
                )
            for res, act in (("ops", "admin"), ("memory", "read"), ("memory", "write"), ("memory", "admin")):
                conn.execute(
                    "INSERT OR IGNORE INTO policies (role_id, resource, action) VALUES (?, ?, ?)",
                    (global_ops_rid, res, act),
                )
            conn.execute(
                "INSERT OR IGNORE INTO role_bindings (principal_id, role_id, granted_at, granted_by) "
                "VALUES ('global-ops-r2', ?, datetime('now'), 'test')",
                (global_ops_rid,),
            )
            sub_global_ops = conn.execute(
                "SELECT external_sub FROM principal_identities WHERE principal_id = 'global-ops-r2'"
            ).fetchone()[0]
            _seed_principal(conn, "ta-target", "tenant-a")
            _seed_principal(conn, "def-target", "default")

            # Custom shared default/global roles carrying privileged policies under innocuous names
            # (migration 045 CHECK allows 'admin' action; wildcard action '*' tested below on legacy schema).
            for rid, rtenant, res, act in (
                ("shared-ops-admin", "default", "ops", "admin"),
                ("shared-star-admin", "global", "*", "admin"),
            ):
                conn.execute(
                    "INSERT OR REPLACE INTO roles (id, name, tenant_id, description) "
                    "VALUES (?, ?, ?, '')",
                    (rid, f"custom:{rid}", rtenant),
                )
                conn.execute(
                    "INSERT INTO policies (role_id, resource, action) VALUES (?, ?, ?)",
                    (rid, res, act),
                )
            conn.commit()

            # (a) _is_cross_tenant_admin must deny tenant-a memory:admin, tenant-a ops:admin, and default memory:admin.
            self.assertFalse(_is_cross_tenant_admin(conn, "ta-mem-admin"))
            self.assertFalse(_is_cross_tenant_admin(conn, "ta-local-ops"))
            self.assertFalse(_is_cross_tenant_admin(conn, "default-mem-only"))
            # (d) global ops:admin (tenant_id IN ('default', 'global')) stays cross-tenant admin.
            self.assertTrue(_is_cross_tenant_admin(conn, "global-ops-r2"))
        finally:
            conn.close()

        with patch.dict(os.environ, {"MEMORY_AUTH_MODE": "closed", "MEMORY_DB_PATH": str(self.db_path)}):
            # (a) & (b) mcp_authorize tenant checks.
            self.assertTrue(
                mcp_authorize("ta-mem-admin", "write", "memory", str(self.db_path), tenant_id="tenant-a")
            )
            self.assertFalse(
                mcp_authorize("ta-mem-admin", "write", "memory", str(self.db_path), tenant_id="tenant-b")
            )
            self.assertTrue(
                mcp_authorize("ta-local-ops", "write", "memory", str(self.db_path), tenant_id="tenant-a")
            )
            self.assertFalse(
                mcp_authorize("ta-local-ops", "write", "memory", str(self.db_path), tenant_id="tenant-b")
            )
            self.assertTrue(
                mcp_authorize("global-ops-r2", "write", "memory", str(self.db_path), tenant_id="tenant-b")
            )

            # (a) memory_note and memory_save block cross-tenant tenant_id for tenant-a memory:admin & ops:admin.
            for pid in ("ta-mem-admin", "ta-local-ops"):
                with temporary_agent_context(agent_id=pid, principal_id=pid, tenant_id="tenant-a"):
                    note_res = mcp_verbs.memory_note(
                        note_id="lessons/x",
                        action="patch",
                        additions=["hi"],
                        rationale="r",
                        tenant_id="tenant-b",
                    )
                    self.assertIn("error", note_res.lower())
                    self.assertIn("cross-tenant", note_res.lower())

                    # mcp_memory.memory_save ignores caller kwargs['tenant_id'] and binds RBAC tenant;
                    # verify both that a spoofed kwargs['tenant_id'] cannot write to tenant-b AND that
                    # a mismatched principal/tenant pair ('tenant-b') is denied by mcp_authorize.
                    with patch(
                        "infra.memory_common.get_memory_paths",
                        return_value=(self.db_path.parent, self.db_path.parent, self.db_path.parent),
                    ):
                        with patch(
                            "mcp_surface.mcp_memory._resolve_principal_for_rbac",
                            return_value=(pid, "tenant-b"),
                        ):
                            save_res = mcp_memory.memory_save(
                                content="cross tenant test",
                                category="lessons",
                                title_slug="r2-cross-tenant",
                                tenant_id="tenant-b",
                            )
                            self.assertIn("error", save_res.lower())
                            self.assertIn("not authorized", save_res.lower())

                        # Same admin CAN save inside own tenant-a.
                        with patch(
                            "mcp_surface.mcp_memory._resolve_principal_for_rbac",
                            return_value=(pid, "tenant-a"),
                        ), patch("save_pipeline.save_memory_auto", return_value="lessons/r2-own-ok") as mock_save:
                            own_res = mcp_memory.memory_save(
                                content="own tenant test",
                                category="lessons",
                                title_slug="r2-own-ok",
                                tenant_id="tenant-b",
                            )
                            self.assertIn("success", own_res.lower())
                            mock_save.assert_called_once()
                            self.assertEqual(mock_save.call_args.kwargs.get("tenant_id"), "tenant-a")

            # (d) global ops:admin passes _resolve_tenant_for_verb for tenant-b.
            with temporary_agent_context(
                agent_id="global-ops-r2", principal_id="global-ops-r2", tenant_id="default"
            ):
                resolved, err = mcp_verbs._resolve_tenant_for_verb("tenant-b")
                self.assertIsNone(err)
                self.assertEqual(resolved, "tenant-b")

        # (c) _handle_rbac_grant rejects non-global admin binding shared roles with ops/wildcard admin policy.
        jwt_ta_mem = _mint_jwt(self.db_path, {"sub": sub_ta_mem, "provider": "oidc"})
        jwt_def_mem = _mint_jwt(self.db_path, {"sub": sub_def_mem, "provider": "oidc"})
        jwt_global_ops = _mint_jwt(self.db_path, {"sub": sub_global_ops, "provider": "oidc"})

        for rid in ("shared-ops-admin", "shared-star-admin"):
            st_ta, _ = self._req(
                "POST",
                "/api/v1/rbac/bindings",
                {"principal_id": "ta-target", "role_id": rid},
                token=jwt_ta_mem,
            )
            self.assertEqual(st_ta, 403, f"tenant-a memory:admin must not bind {rid}")

            st_def, _ = self._req(
                "POST",
                "/api/v1/rbac/bindings",
                {"principal_id": "def-target", "role_id": rid},
                token=jwt_def_mem,
            )
            self.assertEqual(st_def, 403, f"default memory:admin must not bind {rid}")

        # Legacy unconstrained policies schema carrying (*, *) and (ops, *) must also be blocked.
        legacy_conn = sqlite3.connect(":memory:")
        try:
            legacy_conn.execute("CREATE TABLE policies (role_id TEXT, resource TEXT, action TEXT, effect TEXT)")
            legacy_conn.executemany(
                "INSERT INTO policies (role_id, resource, action, effect) VALUES (?, ?, ?, ?)",
                [
                    ("legacy-star-star", "*", "*", "allow"),
                    ("legacy-ops-star", "ops", "*", "allow"),
                    ("legacy-read-only", "memory", "read", "allow"),
                ],
            )
            from infra.api_server import APIRequestHandler

            self.assertTrue(APIRequestHandler._role_has_ops_admin_policy(legacy_conn, "legacy-star-star"))
            self.assertTrue(APIRequestHandler._role_has_ops_admin_policy(legacy_conn, "legacy-ops-star"))
            self.assertFalse(APIRequestHandler._role_has_ops_admin_policy(legacy_conn, "legacy-read-only"))
        finally:
            legacy_conn.close()

        # (d) Global ops:admin can bind shared privileged role cross-tenant.
        st_global, _ = self._req(
            "POST",
            "/api/v1/rbac/bindings",
            {"principal_id": "ta-target", "role_id": "shared-ops-admin"},
            token=jwt_global_ops,
        )
        self.assertEqual(st_global, 200)


if __name__ == "__main__":
    unittest.main()
