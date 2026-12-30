"""Wave 5 security tests for /ui static SPA host, CSRF/cookie hardening, /auth/me, and observability parity.

Validates Red-Team Vectors 1-6 and 10 against a live APIServer and live
render_prometheus_metrics() output.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import secrets
import socket as _socket
import tempfile
import time
import unittest
from pathlib import Path

from eval._fixtures import bootstrap_temp_db
from infra.api_server import APIServer
from infra.observability.metrics_registry import get_registry, render_prometheus_metrics

INSTALL_DIR = Path(__file__).resolve().parent.parent

_METRIC_LINE_RE = re.compile(
    r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{([^}]*)\})?\s+\S+"
)
_LABEL_PAIR_RE = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="(?:\\.|[^"\\])*"')
_PROMQL_SELECTOR_RE = re.compile(
    r"\b((?:agentic_memory|memory)_[a-zA-Z0-9_:]+)\s*(?:\{([^}]*)\})?"
)
_PROMQL_MATCHER_KEY_RE = re.compile(r"([a-zA-Z_][a-zA-Z0-9_]*)\s*(?:=~|!=|!~|=)")
_PROMQL_BY_CLAUSE_RE = re.compile(
    r"\b(?:by|without)\s*\(([^)]*)\)\s*\(([^;]*?)\)"
)
_GRAFANA_TEMPLATE_LABEL_RE = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}")
_ALERT_TEMPLATE_LABEL_RE = re.compile(r"\{\{\s*\$labels\.([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}")


def _free_port() -> int:
    s = _socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _wait(host: str, port: int, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            c = _socket.create_connection((host, port), timeout=0.5)
            c.close()
            return
        except OSError:
            time.sleep(0.05)
    raise RuntimeError("server did not start")


def _parse_prometheus_catalog(prom_text: str) -> dict[str, set[str]]:
    """Extract {metric_name: set(label_keys)} from Prometheus 0.0.4 text."""
    catalog: dict[str, set[str]] = {}
    for raw_line in prom_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        m = _METRIC_LINE_RE.match(line)
        if not m:
            continue
        name = m.group(1)
        labels_raw = m.group(2) or ""
        keys = catalog.setdefault(name, set())
        if labels_raw:
            for lm in _LABEL_PAIR_RE.finditer(labels_raw):
                keys.add(lm.group(1))
    return catalog


def _extract_promql_refs(expr: str, template_labels: set[str] | None = None) -> list[tuple[str, set[str]]]:
    """Extract (metric_name, set(label_keys_used)) from a PromQL expression."""
    by_labels_by_metric: dict[str, set[str]] = {}
    for bm in _PROMQL_BY_CLAUSE_RE.finditer(expr):
        raw_labels = [lbl.strip() for lbl in bm.group(1).split(",") if lbl.strip()]
        inner = bm.group(2)
        for sm in _PROMQL_SELECTOR_RE.finditer(inner):
            by_labels_by_metric.setdefault(sm.group(1), set()).update(raw_labels)

    refs: list[tuple[str, set[str]]] = []
    metric_names: list[str] = []
    for m in _PROMQL_SELECTOR_RE.finditer(expr):
        name = m.group(1)
        metric_names.append(name)
        matcher_blob = m.group(2) or ""
        keys: set[str] = set()
        if matcher_blob:
            for km in _PROMQL_MATCHER_KEY_RE.finditer(matcher_blob):
                keys.add(km.group(1))
        if name in by_labels_by_metric:
            keys.update(by_labels_by_metric[name])
        refs.append((name, keys))

    if template_labels and len(metric_names) == 1:
        refs[0][1].update(template_labels)
    return refs


def _validate_promql_against_catalog(
    exprs: list[tuple[str, str]] | list[tuple[str, str, set[str]]],
    catalog: dict[str, set[str]],
    *,
    optional_catalog: dict[str, set[str]] | None = None,
) -> list[str]:
    """Return list of drift errors for any metric or label missing from catalog."""
    errors: list[str] = []
    opt = optional_catalog or {}
    for entry in exprs:
        if len(entry) == 3:
            source, expr, tmpl_labels = entry
        else:
            source, expr = entry
            tmpl_labels = set()
        refs = _extract_promql_refs(expr, tmpl_labels)
        union_allowed: set[str] = set()
        for name, label_keys in refs:
            if name in catalog:
                allowed_labels = catalog[name] | opt.get(name, set())
            elif name in opt:
                allowed_labels = opt[name]
            else:
                errors.append(f"{source}: unknown metric {name!r} in {expr!r}")
                continue
            union_allowed.update(allowed_labels)
            unknown_labels = label_keys - allowed_labels
            if unknown_labels:
                errors.append(
                    f"{source}: metric {name!r} uses unknown label(s) "
                    f"{sorted(unknown_labels)} (allowed: {sorted(allowed_labels)})"
                )
        if tmpl_labels and refs and len(refs) > 1:
            missing_tmpl = tmpl_labels - union_allowed
            if missing_tmpl:
                errors.append(
                    f"{source}: template references unknown label(s) {sorted(missing_tmpl)} "
                    f"(allowed across expression: {sorted(union_allowed)})"
                )
    return errors


class TestWave5UiSecurity(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory(prefix="wave5_ui_sec_")
        cls.tmp_root = Path(cls._tmp.name)
        cls.db_path = cls.tmp_root / "memory.db"
        bootstrap_temp_db(cls.db_path)

        # Build dist dir + sibling-prefix evil dir
        cls.ui_dist = cls.tmp_root / "dashboard_ui" / "dist"
        (cls.ui_dist / "assets").mkdir(parents=True)
        (cls.ui_dist / "index.html").write_text(
            "<!doctype html><html><body>OK_SPA</body></html>",
            encoding="utf-8",
        )
        (cls.ui_dist / "assets" / "app-abc123.js").write_text(
            "console.log('wave5');",
            encoding="utf-8",
        )
        evil_sibling = cls.tmp_root / "dashboard_ui" / "dist_evil"
        evil_sibling.mkdir(parents=True)
        (evil_sibling / "secret.js").write_text("SECRET_SIBLING", encoding="utf-8")

        # Symlink escape + intermediate symlink dir
        os.symlink("/etc/hosts", cls.ui_dist / "leak.txt")
        os.symlink(str(evil_sibling), cls.ui_dist / "symdir")

        # Real FIFO inside dist
        cls.fifo_path = cls.ui_dist / "pipe.js"
        try:
            os.mkfifo(cls.fifo_path)
            cls.has_fifo = True
        except OSError:
            cls.has_fifo = False

        cls.host = "127.0.0.1"
        cls.port = _free_port()
        cls.token = secrets.token_hex(16)
        cls._saved_env = {
            "MEMORY_DB_PATH": os.environ.get("MEMORY_DB_PATH"),
            "MEMORY_API_RATE_LIMIT": os.environ.get("MEMORY_API_RATE_LIMIT"),
        }
        os.environ["MEMORY_DB_PATH"] = str(cls.db_path)
        os.environ["MEMORY_API_RATE_LIMIT"] = "0"

        cls.server = APIServer(
            db_path=cls.db_path,
            agent_id="wave5-agent",
            host=cls.host,
            port=cls.port,
            token=cls.token,
        )
        setattr(cls.server, "ui_dist_dir", str(cls.ui_dist))
        cls.server.start()
        _wait(cls.host, cls.port)

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            cls.server.stop()
        except Exception:
            pass
        for k, v in cls._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        cls._tmp.cleanup()

    def _raw_req(
        self,
        method: str,
        target: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], list[str], bytes]:
        conn = http.client.HTTPConnection(self.host, self.port, timeout=5)
        try:
            req_headers = dict(headers or {})
            if body is not None and "Content-Length" not in req_headers:
                req_headers["Content-Length"] = str(len(body))
            conn.request(method, target, body=body, headers=req_headers)
            resp = conn.getresponse()
            data = resp.read()
            hdr_map = {k.lower(): v for k, v in resp.getheaders()}
            set_cookies = [v for k, v in resp.getheaders() if k.lower() == "set-cookie"]
            return resp.status, hdr_map, set_cookies, data
        finally:
            conn.close()

    def _assert_security_headers(self, hdrs: dict[str, str]) -> None:
        csp = hdrs.get("content-security-policy", "")
        self.assertIn("default-src 'self'", csp)
        self.assertIn("script-src 'self'", csp)
        self.assertIn("object-src 'none'", csp)
        self.assertIn("base-uri 'none'", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertIn("form-action 'self'", csp)
        self.assertEqual(hdrs.get("cross-origin-opener-policy"), "same-origin")
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        self.assertEqual(hdrs.get("x-frame-options"), "DENY")
        self.assertEqual(hdrs.get("referrer-policy"), "no-referrer")

    # ── Vector 1: Path traversal & sibling-prefix ─────────────────────────
    def test_vector1_traversal_and_sibling_prefix(self) -> None:
        for bad_target in (
            "/ui/../../etc/passwd",
            "/ui/../dist_evil/secret.js",
            "/ui/../dashboard_ui_evil/secret.js",
            "/ui/assets/../../etc/hosts",
        ):
            st, hdrs, _ck, body = self._raw_req("GET", bad_target)
            self.assertIn(st, (400, 404), f"{bad_target} returned {st}")
            self._assert_security_headers(hdrs)
            self.assertEqual(hdrs.get("cache-control"), "no-store")
            text = body.decode("utf-8", errors="replace")
            self.assertNotIn("SECRET_SIBLING", text)
            self.assertNotIn("root:", text)
            json.loads(text)

    # ── Vector 2: Encoded / double-encoded / backslash / null-byte ────────
    def test_vector2_encoding_backslash_null_byte(self) -> None:
        for bad_target in (
            "/ui/%2e%2e%2fetc/passwd",
            "/ui/%252e%252e/x",
            "/ui/assets%5c..%5cx",
            "/ui/index.html%00.js",
            "/ui/assets/app%2f..%2findex.html",
        ):
            st, hdrs, _ck, body = self._raw_req("GET", bad_target)
            self.assertIn(st, (400, 404), f"{bad_target} returned {st}")
            self._assert_security_headers(hdrs)
            self.assertEqual(hdrs.get("cache-control"), "no-store")
            json.loads(body.decode("utf-8"))

    # ── Vector 3: Symlink & FIFO escape ───────────────────────────────────
    def test_vector3_symlink_and_fifo_rejected(self) -> None:
        for target in ("/ui/leak.txt", "/ui/symdir/secret.js"):
            st, hdrs, _ck, body = self._raw_req("GET", target)
            self.assertEqual(st, 404, f"{target} returned {st}")
            self._assert_security_headers(hdrs)
            self.assertNotIn(b"SECRET_SIBLING", body)
            self.assertNotIn(b"localhost", body)
            json.loads(body.decode("utf-8"))

        if self.has_fifo:
            st, hdrs, _ck, body = self._raw_req("GET", "/ui/pipe.js")
            self.assertEqual(st, 404)
            self._assert_security_headers(hdrs)
            json.loads(body.decode("utf-8"))

    # ── Vector 4: SPA fallback, missing asset 404, headers, HEAD, 503 ─────
    def test_vector4_spa_fallback_headers_and_head(self) -> None:
        for route in ("/ui", "/ui/", "/ui/memories", "/ui/compliance/gdpr"):
            st, hdrs, _ck, body = self._raw_req("GET", route)
            self.assertEqual(st, 200, route)
            self.assertIn("text/html", hdrs.get("content-type", ""))
            self.assertEqual(hdrs.get("cache-control"), "no-store")
            self._assert_security_headers(hdrs)
            self.assertIn(b"OK_SPA", body)

        st_h, hdrs_h, _ck, body_h = self._raw_req("HEAD", "/ui/")
        self.assertEqual(st_h, 200)
        self._assert_security_headers(hdrs_h)
        self.assertGreater(int(hdrs_h.get("content-length", "0")), 0)
        self.assertEqual(body_h, b"")

        st_a, hdrs_a, _ck, body_a = self._raw_req("GET", "/ui/assets/app-abc123.js")
        self.assertEqual(st_a, 200)
        self.assertIn("immutable", hdrs_a.get("cache-control", ""))
        self._assert_security_headers(hdrs_a)
        self.assertIn(b"wave5", body_a)

        for missing in ("/ui/assets/missing.js", "/ui/styles.css", "/ui/app.map", "/ui/logo.svg"):
            st_m, hdrs_m, _ck, body_m = self._raw_req("GET", missing)
            self.assertEqual(st_m, 404, missing)
            self._assert_security_headers(hdrs_m)
            self.assertNotIn(b"OK_SPA", body_m)
            json.loads(body_m.decode("utf-8"))

        st_sib, _hdrs_sib, _ck, _body_sib = self._raw_req("GET", "/ui-evil")
        self.assertNotEqual(st_sib, 200)

        orig_dir = getattr(self.server, "ui_dist_dir")
        empty_dist = self.tmp_root / "empty_dist"
        empty_dist.mkdir()
        setattr(self.server, "ui_dist_dir", str(empty_dist))
        try:
            st_503, hdrs_503, _ck, body_503 = self._raw_req("GET", "/ui/")
            self.assertEqual(st_503, 503)
            self._assert_security_headers(hdrs_503)
            payload = json.loads(body_503.decode("utf-8"))
            self.assertEqual(payload["error"]["code"], "UI_NOT_BUILT")
        finally:
            setattr(self.server, "ui_dist_dir", orig_dir)

    # ── Vectors 5 & 6: Cookie hardening, CSRF, Origin spoof, /auth/me ─────
    def test_vectors5_and_6_cookie_csrf_and_auth_me(self) -> None:
        st_unauth, _hdrs, _ck, _body = self._raw_req("GET", "/api/v1/auth/me")
        self.assertEqual(st_unauth, 401)

        login_payload = json.dumps({"token": self.token}).encode("utf-8")
        st_login, _hdrs, set_cookies, login_body = self._raw_req(
            "POST",
            "/api/v1/auth/login",
            body=login_payload,
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(st_login, 200)
        auth_ck = [c for c in set_cookies if c.startswith("am_token=")]
        csrf_ck = [c for c in set_cookies if c.startswith("am_csrf=")]
        self.assertEqual(len(auth_ck), 1)
        self.assertEqual(len(csrf_ck), 1)
        self.assertIn("HttpOnly", auth_ck[0])
        self.assertIn("SameSite=Strict", auth_ck[0])
        self.assertNotIn("HttpOnly", csrf_ck[0])
        self.assertIn("SameSite=Strict", csrf_ck[0])

        login_json = json.loads(login_body.decode("utf-8"))
        self.assertEqual(login_json["status"], "ok")
        for key in ("principal_id", "tenant_id", "roles", "is_global_admin", "auth_kind", "csrf_token"):
            self.assertIn(key, login_json)
        self.assertNotIn(self.token, json.dumps(login_json))
        self.assertNotIn(auth_ck[0].split(";", 1)[0].split("=", 1)[1], json.dumps(login_json))

        token_pair = auth_ck[0].split(";", 1)[0]
        csrf_pair = csrf_ck[0].split(";", 1)[0]
        csrf_val = csrf_pair.split("=", 1)[1]
        self.assertEqual(csrf_val, login_json["csrf_token"])
        cookie_hdr = f"{token_pair}; {csrf_pair}"

        st_me, _hdrs, _ck_me, body_me = self._raw_req(
            "GET",
            "/api/v1/auth/me",
            headers={"Cookie": cookie_hdr},
        )
        self.assertEqual(st_me, 200)
        me_json = json.loads(body_me.decode("utf-8"))
        for key in ("principal_id", "tenant_id", "roles", "is_global_admin", "auth_kind", "csrf_token"):
            self.assertIn(key, me_json)
        self.assertEqual(me_json["csrf_token"], csrf_val)
        self.assertNotIn(self.token, json.dumps(me_json))

        valid_origin = f"http://127.0.0.1:{self.port}"
        mem_body = json.dumps({"content": "csrf test", "category": "lessons"}).encode("utf-8")
        # (a) Missing X-CSRF-Token -> 403
        st_a, _h, _c, _b = self._raw_req(
            "POST",
            "/api/v1/memories",
            body=mem_body,
            headers={
                "Content-Type": "application/json",
                "Cookie": cookie_hdr,
                "Origin": valid_origin,
            },
        )
        self.assertEqual(st_a, 403)
        # (b) Wrong X-CSRF-Token -> 403
        st_b, _h, _c, _b = self._raw_req(
            "POST",
            "/api/v1/memories",
            body=mem_body,
            headers={
                "Content-Type": "application/json",
                "Cookie": cookie_hdr,
                "Origin": valid_origin,
                "X-CSRF-Token": "forged-token",
            },
        )
        self.assertEqual(st_b, 403)
        # (c) Spoofed Origin https://127.0.0.1.evil.com -> 403
        st_c, _h, _c, _b = self._raw_req(
            "POST",
            "/api/v1/memories",
            body=mem_body,
            headers={
                "Content-Type": "application/json",
                "Cookie": cookie_hdr,
                "Origin": "https://127.0.0.1.evil.com",
                "X-CSRF-Token": csrf_val,
            },
        )
        self.assertEqual(st_c, 403)
        # (d) Origin: null -> 403
        st_d, _h, _c, _b = self._raw_req(
            "POST",
            "/api/v1/memories",
            body=mem_body,
            headers={
                "Content-Type": "application/json",
                "Cookie": cookie_hdr,
                "Origin": "null",
                "X-CSRF-Token": csrf_val,
            },
        )
        self.assertEqual(st_d, 403)

        # (e) Matching Origin + X-CSRF-Token passes CSRF check (does not fail CSRF 403)
        st_ok, _h, _c, body_ok = self._raw_req(
            "POST",
            "/api/v1/memories",
            body=mem_body,
            headers={
                "Content-Type": "application/json",
                "Cookie": cookie_hdr,
                "Origin": valid_origin,
                "X-CSRF-Token": csrf_val,
            },
        )
        self.assertNotIn("CSRF", body_ok.decode("utf-8", errors="replace"))
        self.assertNotEqual(st_ok, 401)

        # CORS preflight exposes X-CSRF-Token in Allow-Headers
        st_opt, hdrs_opt, _c, _b = self._raw_req(
            "OPTIONS",
            "/api/v1/memories",
            headers={"Origin": valid_origin},
        )
        self.assertEqual(st_opt, 204)
        self.assertIn("X-CSRF-Token", hdrs_opt.get("access-control-allow-headers", ""))

        # Bearer token client stays unaffected (no Origin or X-CSRF-Token required)
        # and does NOT emit Set-Cookie: am_csrf.
        st_bearer, _h, bearer_cookies, _b = self._raw_req(
            "GET",
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        self.assertEqual(st_bearer, 200)
        self.assertFalse(
            any(c.startswith("am_csrf=") for c in bearer_cookies),
            f"Bearer /auth/me must not emit am_csrf cookie: {bearer_cookies}",
        )

        # Logout without cookie clears both cookies
        st_out, _h, out_cookies, _b = self._raw_req("POST", "/api/v1/auth/logout", body=b"{}")
        self.assertEqual(st_out, 200)
        self.assertTrue(any(c.startswith("am_token=") and "Max-Age=0" in c for c in out_cookies))
        self.assertTrue(any(c.startswith("am_csrf=") and "Max-Age=0" in c for c in out_cookies))

    def test_vector5_forged_unbound_csrf_logout_and_login_hardening(self) -> None:
        valid_origin = f"http://127.0.0.1:{self.port}"
        # Disallowed Origin on login -> 403
        st_bad_origin, _h, _c, _b = self._raw_req(
            "POST",
            "/api/v1/auth/login",
            body=json.dumps({"token": self.token}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Origin": "https://evil.example"},
        )
        self.assertEqual(st_bad_origin, 403)

        # Valid login returns non-null legacy principal_id matching /api/v1/auth/me
        st_login, _lh, set_cookies, login_body = self._raw_req(
            "POST",
            "/api/v1/auth/login",
            body=json.dumps({"token": self.token}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Origin": valid_origin},
        )
        self.assertEqual(st_login, 200)
        login_json = json.loads(login_body.decode("utf-8"))
        self.assertTrue(login_json.get("principal_id"))

        auth_ck = [c for c in set_cookies if c.startswith("am_token=")][0].split(";", 1)[0]
        csrf_ck = [c for c in set_cookies if c.startswith("am_csrf=")][0].split(";", 1)[0]
        csrf_val = login_json["csrf_token"]
        cookie_hdr = f"{auth_ck}; {csrf_ck}"

        st_me, _mh, _mc, body_me = self._raw_req(
            "GET", "/api/v1/auth/me", headers={"Cookie": cookie_hdr}
        )
        self.assertEqual(st_me, 200)
        self.assertEqual(json.loads(body_me.decode("utf-8"))["principal_id"], login_json["principal_id"])

        # Forged unbound am_csrf cookie == X-CSRF-Token header (not bound to am_token) -> 403
        forged_csrf = "attacker-chosen-unbound-csrf-value"
        st_forged, _fh, _fc, _fb = self._raw_req(
            "POST",
            "/api/v1/memories",
            body=json.dumps({"content": "forged csrf attempt"}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Cookie": f"{auth_ck}; am_csrf={forged_csrf}",
                "Origin": valid_origin,
                "X-CSRF-Token": forged_csrf,
            },
        )
        self.assertEqual(st_forged, 403)

        # Cookie-authed logout without X-CSRF-Token -> 403
        st_lo_nocsrf, _h, _c, _b = self._raw_req(
            "POST",
            "/api/v1/auth/logout",
            body=b"{}",
            headers={"Cookie": cookie_hdr, "Origin": valid_origin},
        )
        self.assertEqual(st_lo_nocsrf, 403)

        # Cookie-authed logout with spoofed Origin -> 403
        st_lo_badorigin, _h, _c, _b = self._raw_req(
            "POST",
            "/api/v1/auth/logout",
            body=b"{}",
            headers={
                "Cookie": cookie_hdr,
                "Origin": "https://evil.example",
                "X-CSRF-Token": csrf_val,
            },
        )
        self.assertEqual(st_lo_badorigin, 403)

        # Cookie-authed logout with valid Origin + session-bound X-CSRF-Token -> 200
        st_lo_ok, _h, lo_cookies, _b = self._raw_req(
            "POST",
            "/api/v1/auth/logout",
            body=b"{}",
            headers={
                "Cookie": cookie_hdr,
                "Origin": valid_origin,
                "X-CSRF-Token": csrf_val,
            },
        )
        self.assertEqual(st_lo_ok, 200)
        self.assertTrue(any(c.startswith("am_token=") and "Max-Age=0" in c for c in lo_cookies))
        self.assertTrue(any(c.startswith("am_csrf=") and "Max-Age=0" in c for c in lo_cookies))

    def test_ui_trailing_slash_on_dotted_asset_returns_404(self) -> None:
        st, _h, _c, _b = self._raw_req("GET", "/ui/assets/app-abc123.js/")
        self.assertEqual(st, 404)

    def test_mcp_dashboard_input_validation(self) -> None:
        from typing import Any
        from mcp_surface.mcp_dashboard import memory_dashboard

        bad_ports: list[Any] = [True, False, 0, -1, 65536, 70000]
        for bad_port in bad_ports:
            res = memory_dashboard(action="status", port=bad_port, mode="ui")
            self.assertIn("INVALID_PARAMS", res, f"port={bad_port!r}: {res}")
        res_act = memory_dashboard(action="nuke", port=9876, mode="ui")
        self.assertIn("INVALID_PARAMS", res_act, str(res_act))
        res_mode = memory_dashboard(action="status", port=9876, mode="bogus")
        self.assertIn("INVALID_PARAMS", res_mode, str(res_mode))
        # #23: normalized action hits start/stop branches instead of falling through to status.
        from unittest.mock import patch

        with patch("mcp_surface.mcp_dashboard.subprocess.Popen") as mock_popen:
            mock_proc = mock_popen.return_value
            mock_proc.pid = 4242
            mock_proc.poll.return_value = None
            res_start = json.loads(memory_dashboard(action=" START ", port=9876, mode="streamlit"))
            self.assertEqual(res_start["status"], "started")
            res_stop = json.loads(memory_dashboard(action=" STOP ", port=9876, mode="streamlit"))
            self.assertIn(res_stop["status"], ("stopped", "killed"))

    # ── Vector 10: Prometheus metric/label parity for deploy/observability ──
    def test_vector10_observability_promql_parity(self) -> None:
        import sqlite3

        reg = get_registry()
        reg.record_http_request("memories", 200, 0.025)
        reg.record_search_duration("hybrid", 0.04)
        reg.set_cached_audit_chain_valid(True)
        reg.set_cached_drift_flags(
            {"integrity": 0, "stability": 0, "compliance": 0, "operational": 0}
        )

        # Seed a temporary DB + journal.db + backup manifest so ALL metrics are
        # emitted live by render_prometheus_metrics() with ZERO hardcoded optional_catalog.
        with tempfile.TemporaryDirectory(prefix="wave5_metrics_seed_") as seed_dir_s:
            seed_dir = Path(seed_dir_s)
            seed_db = seed_dir / "memory.db"
            bootstrap_temp_db(seed_db)
            conn = sqlite3.connect(str(seed_db))
            try:
                now_ts = time.time()
                conn.execute(
                    "INSERT INTO memories (id, content, tier, tenant_id) VALUES (?, ?, ?, ?)",
                    ("m-seed-1", "metrics seed memory", "hot", "default"),
                )
                conn.execute(
                    "INSERT INTO memory_audit_log (ts, tool, latency_ms, tenant_id) VALUES (?, ?, ?, ?)",
                    (now_ts, "memory_save", 12.5, "default"),
                )
                conn.execute(
                    "INSERT INTO gdpr_requests (id, principal_id, data_subject_hash, request_type, status, tenant_id) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    ("g-seed-1", "op", "hash1", "erase", "pending", "default"),
                )
                conn.execute(
                    "INSERT INTO agent_heartbeats (agent_id, last_heartbeat) VALUES (?, ?)",
                    ("worker", now_ts),
                )
                conn.commit()
            finally:
                conn.close()

            j_db = seed_dir / "journal.db"
            j_conn = sqlite3.connect(str(j_db))
            try:
                j_conn.execute(
                    "CREATE TABLE write_journal (id INTEGER PRIMARY KEY, status TEXT, created_at REAL)"
                )
                j_conn.execute(
                    "INSERT INTO write_journal (status, created_at) VALUES (?, ?)",
                    ("pending", time.time() - 10.0),
                )
                j_conn.commit()
            finally:
                j_conn.close()

            b_dir = seed_dir / "backups"
            b_dir.mkdir(parents=True, exist_ok=True)
            (b_dir / "latest_manifest.json").write_text(
                json.dumps({"validated_ok": True, "completed_at": time.time()}),
                encoding="utf-8",
            )

            prom_text = render_prometheus_metrics(db_path=seed_db)
        catalog = _parse_prometheus_catalog(prom_text)

        obs_dir = INSTALL_DIR / "deploy" / "observability"
        dashboard = json.loads((obs_dir / "grafana-dashboard.json").read_text(encoding="utf-8"))
        self.assertEqual(dashboard.get("schemaVersion"), 39)

        exprs: list[tuple[str, str, set[str]]] = []
        for panel in dashboard.get("panels", []):
            title = panel.get("title", f"panel-{panel.get('id')}")
            for target in panel.get("targets", []):
                expr = target.get("expr", "")
                legend = str(target.get("legendFormat", "") or "")
                tmpl_labels = set(_GRAFANA_TEMPLATE_LABEL_RE.findall(legend))
                if expr:
                    exprs.append((f"grafana:{title}", expr, tmpl_labels))

        import yaml

        alerts = yaml.safe_load((obs_dir / "prometheus-alerts.yml").read_text(encoding="utf-8"))
        for group in alerts.get("groups", []):
            for rule in group.get("rules", []):
                expr = str(rule.get("expr", ""))
                ann_blob = json.dumps(rule.get("annotations", {}) or {})
                tmpl_labels = set(_ALERT_TEMPLATE_LABEL_RE.findall(ann_blob))
                if expr:
                    exprs.append((f"alert:{rule.get('alert')}", expr, tmpl_labels))

        self.assertGreater(len(exprs), 20)
        drift_errors = _validate_promql_against_catalog(exprs, catalog)
        self.assertEqual(drift_errors, [], f"PromQL drift detected: {drift_errors}")

        neg_metric = _validate_promql_against_catalog(
            [("neg", "agentic_memory_does_not_exist_total > 0")],
            catalog,
        )
        self.assertTrue(neg_metric, "checker must reject unknown metric names")

        neg_label = _validate_promql_against_catalog(
            [("neg", 'agentic_memory_http_requests_total{invented_label="x"}')],
            catalog,
        )
        self.assertTrue(neg_label, "checker must reject unknown label keys")

        neg_by = _validate_promql_against_catalog(
            [("neg", "sum by (invented_by_label) (agentic_memory_http_requests_total)")],
            catalog,
        )
        self.assertTrue(neg_by, "checker must reject unknown by(...) label keys")

        neg_tmpl = _validate_promql_against_catalog(
            [("neg", "agentic_memory_http_requests_total", {"invented_tmpl"})],
            catalog,
        )
        self.assertTrue(neg_tmpl, "checker must reject unknown template label keys")

    # ── Live built-dist integration smoke ─────────────────────────────────
    def test_live_built_dist_and_auth_memory_smoke(self) -> None:
        real_dist = INSTALL_DIR / "dashboard_ui" / "dist"
        self.assertTrue(
            (real_dist / "index.html").is_file(),
            f"Built dashboard not found at {real_dist / 'index.html'}; run `make build-dashboard`",
        )
        orig_dir = getattr(self.server, "ui_dist_dir")
        setattr(self.server, "ui_dist_dir", str(real_dist))
        try:
            st, hdrs, _ck, body = self._raw_req("GET", "/ui/")
            self.assertEqual(st, 200)
            self.assertIn("text/html", hdrs.get("content-type", ""))
            self.assertEqual(hdrs.get("cache-control"), "no-store")
            self._assert_security_headers(hdrs)
            html = body.decode("utf-8")

            assets = sorted(
                set(re.findall(r"""/ui/assets/[^"'\s>]+\.(?:js|css)""", html))
            )
            js_assets = [a for a in assets if a.endswith(".js")]
            css_assets = [a for a in assets if a.endswith(".css")]
            self.assertTrue(js_assets, f"No /ui/assets/*.js found in index.html: {html!r}")
            self.assertTrue(css_assets, f"No /ui/assets/*.css found in index.html: {html!r}")

            for asset_path in assets:
                st_a, hdrs_a, _ck_a, body_a = self._raw_req("GET", asset_path)
                self.assertEqual(st_a, 200, asset_path)
                self.assertIn("immutable", hdrs_a.get("cache-control", ""), asset_path)
                self._assert_security_headers(hdrs_a)
                ctype = hdrs_a.get("content-type", "").lower()
                if asset_path.endswith(".js"):
                    self.assertIn("javascript", ctype, asset_path)
                else:
                    self.assertIn("text/css", ctype, asset_path)
                self.assertGreater(len(body_a), 0, asset_path)

            # Login -> /auth/me -> cookie+CSRF POST /api/v1/memories (201) vs missing CSRF (403)
            login_payload = json.dumps({"token": self.token}).encode("utf-8")
            st_login, _lh, set_cookies, login_body = self._raw_req(
                "POST",
                "/api/v1/auth/login",
                body=login_payload,
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(st_login, 200)
            auth_ck = [c for c in set_cookies if c.startswith("am_token=")]
            csrf_ck = [c for c in set_cookies if c.startswith("am_csrf=")]
            self.assertEqual(len(auth_ck), 1)
            self.assertEqual(len(csrf_ck), 1)
            token_pair = auth_ck[0].split(";", 1)[0]
            csrf_pair = csrf_ck[0].split(";", 1)[0]
            csrf_val = json.loads(login_body.decode("utf-8"))["csrf_token"]
            cookie_hdr = f"{token_pair}; {csrf_pair}"

            st_me, _mh, _mc, body_me = self._raw_req(
                "GET",
                "/api/v1/auth/me",
                headers={"Cookie": cookie_hdr},
            )
            self.assertEqual(st_me, 200)
            me_json = json.loads(body_me.decode("utf-8"))
            self.assertEqual(me_json["csrf_token"], csrf_val)
            self.assertNotIn(self.token, json.dumps(me_json))

            valid_origin = f"http://127.0.0.1:{self.port}"
            mem_body = json.dumps(
                {"content": "wave5 built-dist smoke memory", "category": "lessons"}
            ).encode("utf-8")

            st_no_csrf, _nh, _nc, _nb = self._raw_req(
                "POST",
                "/api/v1/memories",
                body=mem_body,
                headers={
                    "Content-Type": "application/json",
                    "Cookie": cookie_hdr,
                    "Origin": valid_origin,
                },
            )
            self.assertEqual(st_no_csrf, 403)

            st_ok, _oh, _oc, body_ok = self._raw_req(
                "POST",
                "/api/v1/memories",
                body=mem_body,
                headers={
                    "Content-Type": "application/json",
                    "Cookie": cookie_hdr,
                    "Origin": valid_origin,
                    "X-CSRF-Token": csrf_val,
                },
            )
            self.assertEqual(
                st_ok,
                201,
                f"Expected 201 for CSRF-protected POST /api/v1/memories, got {st_ok}: {body_ok!r}",
            )
        finally:
            setattr(self.server, "ui_dist_dir", orig_dir)


if __name__ == "__main__":
    unittest.main()
