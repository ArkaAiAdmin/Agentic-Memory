"""Tests for strict Wave 4 dashboard lint gate and typed ApiClient."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

LINT_SCRIPT = REPO_ROOT / "eval" / "lint_dashboard_db_access.py"
BASELINE_PATH = REPO_ROOT / "eval" / "lint_dashboard_baseline.json"


def _run_lint(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(LINT_SCRIPT), *args],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
    )


def _load_streamlit_stub():
    if "streamlit" not in sys.modules:
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "streamlit", str(REPO_ROOT / "eval" / "_stub_streamlit.py")
        )
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules["streamlit"] = mod
        spec.loader.exec_module(mod)
    return sys.modules["streamlit"]


def _api_client_module():
    _load_streamlit_stub()
    import dashboard.api_client as ac

    return ac


# ── 1. Hostile Input Vector #9: DB/TOML & /api/v1/query evasions ──────────

@pytest.mark.parametrize(
    ("name", "code", "expected_rule"),
    [
        ("literal_query_endpoint", 'URL = "/api/v1/query"\n', "API_QUERY_ENDPOINT"),
        ("concat_query_endpoint", 'URL = "/api/v1/" + "query"\n', "API_QUERY_ENDPOINT"),
        ("pct_query_endpoint", 'URL = "/api/v1/%s" % "query"\n', "API_QUERY_ENDPOINT"),
        ("format_query_endpoint", 'URL = "/api/v1/{}".format("query")\n', "API_QUERY_ENDPOINT"),
        ("join_query_endpoint", 'URL = "".join(["/api/v1/", "query"])\n', "API_QUERY_ENDPOINT"),
        ("fstring_const_query", 'ep = "query"\nURL = f"/api/v1/{ep}"\n', "API_QUERY_ENDPOINT"),
        ("fstring_dynamic_api", 'def f(ep):\n    return f"/api/v1/{ep}"\n', "API_QUERY_ENDPOINT"),
        ("js_template_literal", 'JS = "`/api/v1/${\'query\'}`"\n', "API_QUERY_ENDPOINT"),
        ("alias_sqlite_connect", 'import sqlite3\nfn = sqlite3.connect\nfn("x.db")\n', "DB_DIRECT_ACCESS"),
        ("import_alias_connect", 'from sqlite3 import connect as c\nc("x.db")\n', "DB_DIRECT_ACCESS"),
        ("alias_open_db", 'from infra.db import open_db as o\no("x.db")\n', "DB_DIRECT_ACCESS"),
        ("alias_write_queue", 'from infra.db_write_queue import sqlite_write_queue as wq\nwq.start_session("x.db")\n', "DB_DIRECT_ACCESS"),
        ("connection_pool_call", 'connection_pool.get("x.db")\n', "DB_DIRECT_ACCESS"),
        ("bare_get_db", '_get_db()\n', "DB_DIRECT_ACCESS"),
        ("bare_get_conn", 'get_conn()\n', "DB_DIRECT_ACCESS"),
        ("bare_query", 'query("SELECT 1")\n', "DB_DIRECT_ACCESS"),
        ("bare_try_count", 'try_count("memories")\n', "DB_DIRECT_ACCESS"),
        ("bare_table", 'table("memories")\n', "DB_DIRECT_ACCESS"),
        ("bare_search_memories", 'search_memories("hello")\n', "DB_DIRECT_ACCESS"),
        ("bare_ctr_feedback", 'record_ctr_feedback_db("id1")\n', "DB_DIRECT_ACCESS"),
        ("except_handler_hiding", 'try:\n    pass\nexcept Exception:\n    open_db("x.db")\n', "DB_DIRECT_ACCESS"),
        ("toml_write_text", 'from pathlib import Path\np = Path("memory.toml")\np.write_text("x = 1")\n', "TOML_DIRECT_WRITE"),
        ("toml_open_write", 'open("memory.toml", "w").write("x = 1")\n', "TOML_DIRECT_WRITE"),
        ("toml_path_open_write", 'from pathlib import Path\nPath("memory.toml").open("w")\n', "TOML_DIRECT_WRITE"),
        ("tuple_unpack_sqlite", 'import sqlite3\nfn, _ = sqlite3.connect, 1\nfn("x.db")\n', "DB_DIRECT_ACCESS"),
        ("walrus_sqlite", 'import sqlite3\n(fn := sqlite3.connect)("x.db")\n', "DB_DIRECT_ACCESS"),
        ("container_index_sqlite", 'import sqlite3\n[sqlite3.connect][0]("x.db")\n', "DB_DIRECT_ACCESS"),
        ("dunder_import_sqlite", '__import__("sqlite3").connect("x.db")\n', "DB_DIRECT_ACCESS"),
    ],
)
def test_vector9_evasions_fail(tmp_path: Path, name: str, code: str, expected_rule: str):
    fixture = tmp_path / f"{name}.py"
    fixture.write_text(code, encoding="utf-8")
    proc = _run_lint("--no-baseline", "--paths", str(fixture))
    assert proc.returncode == 1, f"expected failure for {name}, got rc={proc.returncode} out={proc.stdout}"
    assert expected_rule in proc.stdout, f"expected {expected_rule} in output: {proc.stdout}"
    assert f"{fixture.name}:" in proc.stdout


def test_fake_api_client_in_tmp_gets_no_exemption(tmp_path: Path):
    fixture = tmp_path / "api_client.py"
    fixture.write_text('def _get_db():\n    import sqlite3\n    return sqlite3.connect("x.db")\n', encoding="utf-8")
    proc = _run_lint("--no-baseline", "--paths", str(fixture))
    assert proc.returncode == 1
    assert "DB_DIRECT_ACCESS" in proc.stdout


# ── 2. Hostile Input Vector #10: XSS, code-exec & hardcoded secrets ───────

@pytest.mark.parametrize(
    ("name", "code", "expected_rule"),
    [
        ("unescaped_st_html", 'st.html(f"<div>{row[\'content\']}</div>")\n', "XSS_UNESCAPED_ST_HTML"),
        ("unescaped_st_html_body_kwarg", 'st.html(body=f"<div>{row[\'content\']}</div>")\n', "XSS_UNESCAPED_ST_HTML"),
        ("dom_inner_html", 'JS = "el.innerHTML = x"\n', "XSS_DOM_SINK"),
        ("dom_outer_html", 'JS = "el.outerHTML = x"\n', "XSS_DOM_SINK"),
        ("dom_dangerous_react", 'JS = "dangerouslySetInnerHTML"\n', "XSS_DOM_SINK"),
        ("inline_onclick", 'HTML = \'<button onclick="doIt()">Go</button>\'\n', "XSS_INLINE_HANDLER"),
        ("inline_onclick_split_fstring", 'def f(cls):\n    return f"<button {cls} onclick=\'doIt()\'>Go</button>"\n', "XSS_INLINE_HANDLER"),
        ("inline_onerror", 'HTML = "<img src=x onerror=alert(1)>"\n', "XSS_INLINE_HANDLER"),
        ("python_eval", 'eval("1+1")\n', "JS_CODE_EXEC"),
        ("js_new_function", 'JS = "new Function(s)"\n', "JS_CODE_EXEC"),
        ("secret_sk_ant", 'API_TOKEN = "sk-ant-1234567890"\n', "HARDCODED_SECRET"),
        ("secret_sk", 'API_TOKEN = "' + 'sk-' + '1234567890abcdef"\n', "HARDCODED_SECRET"),
        ("secret_akia", 'AWS_KEY = "' + 'AKIA' + '1234567890ABCDEF"\n', "HARDCODED_SECRET"),
        ("secret_bearer", 'AUTH = "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"\n', "HARDCODED_SECRET"),
    ],
)
def test_vector10_xss_exec_secrets_fail(tmp_path: Path, name: str, code: str, expected_rule: str):
    fixture = tmp_path / f"{name}.py"
    fixture.write_text(code, encoding="utf-8")
    proc = _run_lint("--no-baseline", "--paths", str(fixture))
    assert proc.returncode == 1, f"expected failure for {name}, got rc={proc.returncode} out={proc.stdout}"
    assert expected_rule in proc.stdout, f"expected {expected_rule} in output: {proc.stdout}"
    assert f"{fixture.name}:" in proc.stdout


# ── 3. Positive clean fixture passes (non-vacuous) ────────────────────────

def test_clean_fixture_passes(tmp_path: Path):
    fixture = tmp_path / "clean_tab.py"
    fixture.write_text(
        '''import html
import streamlit as st

def _esc(val):
    return html.escape(str(val), quote=True)

def render(client, row, score: float, encoded_id: str):
    summary = client.observability_summary()
    st.html("<div>Static safe markup</div>")
    st.html(f"<div>{_esc(row['content'])} {score:.1f}</div>")
    return f"/api/v1/memories/{encoded_id}", summary
''',
        encoding="utf-8",
    )
    proc = _run_lint("--no-baseline", "--paths", str(fixture))
    assert proc.returncode == 0, f"clean fixture failed: {proc.stdout}\n{proc.stderr}"


# ── 4. Live repo gate & baseline integrity ────────────────────────────────

def test_live_repo_lint_gate_passes():
    proc = _run_lint()
    assert proc.returncode == 0, f"lint gate failed:\n{proc.stdout}\n{proc.stderr}"
    assert "OK" in proc.stdout


def test_frozen_baseline_has_no_wave4_or_wildcard_entries():
    data = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    assert data["version"] == 1
    forbidden_files = {
        "dashboard/api_client.py",
        "dashboard/tab_compliance.py",
        "dashboard/tab_coordination.py",
        "dashboard/tab_operations.py",
    }
    forbidden_rules = {"HARDCODED_SECRET", "JS_CODE_EXEC", "XSS_DOM_SINK", "XSS_INLINE_HANDLER"}
    for entry in data["entries"]:
        assert entry["file"] not in forbidden_files
        assert entry["rule"] not in forbidden_rules
        assert "*" not in entry["file"] and "?" not in entry["file"]
        assert isinstance(entry["line"], int) and not isinstance(entry["line"], bool)
        assert len(entry["fingerprint"]) == 12


def test_baseline_rejects_wildcard_and_forbidden_entries(tmp_path: Path):
    import eval.lint_dashboard_db_access as linter

    bad_wildcard = tmp_path / "bad1.json"
    bad_wildcard.write_text(json.dumps({
        "version": 1,
        "entries": [{"file": "dashboard/*.py", "line": 1, "rule": "DB_DIRECT_ACCESS", "fingerprint": "000000000000"}],
    }))
    _, errs = linter._load_baseline(bad_wildcard)
    assert any("wildcard" in e for e in errs)

    bad_rule = tmp_path / "bad2.json"
    bad_rule.write_text(json.dumps({
        "version": 1,
        "entries": [{"file": "dashboard/tab_audit.py", "line": 1, "rule": "HARDCODED_SECRET", "fingerprint": "000000000000"}],
    }))
    _, errs2 = linter._load_baseline(bad_rule)
    assert any("forbidden rule" in e for e in errs2)

    bad_query_rule = tmp_path / "bad2b.json"
    bad_query_rule.write_text(json.dumps({
        "version": 1,
        "entries": [{"file": "dashboard/tab_audit.py", "line": 1, "rule": "API_QUERY_ENDPOINT", "fingerprint": "000000000000"}],
    }))
    _, errs2b = linter._load_baseline(bad_query_rule)
    assert any("forbidden rule" in e for e in errs2b)

    bad_file = tmp_path / "bad3.json"
    bad_file.write_text(json.dumps({
        "version": 1,
        "entries": [{"file": "dashboard/api_client.py", "line": 1, "rule": "DB_DIRECT_ACCESS", "fingerprint": "000000000000"}],
    }))
    _, errs3 = linter._load_baseline(bad_file)
    assert any("forbidden file" in e for e in errs3)


# ── 5. dashboard/api_client.py validation, encoding, auth & timeouts ──────

def test_api_client_rejects_bool_for_int_and_bad_inputs():
    ac = _api_client_module()
    client = ac.ApiClient()

    with pytest.raises(ValueError):
        client.create_memory("hello", importance=True)
    with pytest.raises(ValueError):
        client.list_memories(limit=True)
    with pytest.raises(ValueError):
        client.list_memories(offset=False)
    with pytest.raises(ValueError):
        client.list_memories(offset=-1)
    with pytest.raises(ValueError):
        client.reclaim_stale_tasks(stale_seconds=True)
    with pytest.raises(ValueError):
        client.reclaim_stale_tasks(stale_seconds=604801)
    with pytest.raises(ValueError):
        client.update_memory("lessons/1")
    with pytest.raises(ValueError):
        client.get_audit_logs(hours=True)
    with pytest.raises(ValueError):
        client.audit_replay_dead_letter(max_events=False)
    with pytest.raises(ValueError):
        client.acquire_lock("a.py", "agent-1", ttl=True)
    with pytest.raises(ValueError):
        client.kg_merge(keep_id=True, remove_id=2)
    with pytest.raises(ValueError):
        client.create_memory("   ")
    with pytest.raises(ValueError):
        client.get_memory("../secret")
    with pytest.raises(ValueError):
        client.gdpr_erase("alice\x00bob")
    with pytest.raises(ValueError):
        client.memory_feedback("lessons/1", signal="invalid")


def test_api_client_url_encodes_path_and_query_and_clamps_limits():
    ac = _api_client_module()
    client = ac.ApiClient(base_url="http://127.0.0.1:9999")
    calls: list[tuple[str, str, dict]] = []

    def fake_request(method: str):
        def _inner(url: str, **kwargs):
            calls.append((method, url, kwargs))
            resp = MagicMock()
            resp.raise_for_status.return_value = None
            resp.json.return_value = {"ok": True, "items": [], "tables": {}}
            return resp
        return _inner

    client._session.get = fake_request("GET")
    client._session.post = fake_request("POST")
    client._session.delete = fake_request("DELETE")
    client._session.patch = fake_request("PATCH")

    client.list_memories(limit=9999, offset=0)
    assert "limit=250" in calls[-1][1]
    assert calls[-1][2]["timeout"] == ac._TIMEOUT_READ == 10.0

    client.kg_embeddings_2d(limit=9999)
    assert "limit=500" in calls[-1][1]

    client.enqueue_operation_job("a/b c")
    assert "/api/v1/operations/jobs/a%2Fb%20c/enqueue" in calls[-1][1]
    assert calls[-1][2]["timeout"] == ac._TIMEOUT_OPS == 30.0

    client.validate_backup("../../memory.db")
    assert "/api/v1/operations/backups/..%2F..%2Fmemory.db/validate" in calls[-1][1]
    assert calls[-1][2]["timeout"] == ac._TIMEOUT_EXPORT == 60.0

    client.gdpr_erase("user@example.com")
    assert calls[-1][2]["timeout"] == ac._TIMEOUT_EXPORT == 60.0

    client.rbac_revoke("agent a", "role/b")
    assert "principal_id=agent+a" in calls[-1][1] and "role_id=role%2Fb" in calls[-1][1]

    client.create_memory("note", importance=4, tier="hot", data_subject_sub="sub-1")
    body = calls[-1][2]["json"]
    assert body["importance"] == 4
    assert body["tier"] == "hot"
    assert body["data_subject_sub"] == "sub-1"

    client.patch_config_flags({"temporal_kg": True})
    assert calls[-1][0] == "PATCH"
    assert calls[-1][1].endswith("/api/v1/config/flags")


def test_api_client_csv_export_returns_text():
    ac = _api_client_module()
    client = ac.ApiClient(base_url="http://127.0.0.1:9999")
    mock_resp = MagicMock()
    mock_resp.raise_for_status.return_value = None
    mock_resp.text = "id,subject\n1,Alpha\n"
    mock_resp.json.side_effect = ValueError("not json")
    client._session.get = MagicMock(return_value=mock_resp)

    out_kg = client.kg_facts(fmt="csv")
    assert out_kg == "id,subject\n1,Alpha\n"
    out_rbac = client.rbac_principals(fmt="csv")
    assert out_rbac == "id,subject\n1,Alpha\n"


def test_api_client_login_logout_clear_authorization_header():
    ac = _api_client_module()
    client = ac.ApiClient(base_url="http://127.0.0.1:9999", token="stale-bearer-token")
    assert "Authorization" in client._session.headers

    mock_resp = MagicMock()
    mock_resp.raise_for_status.return_value = None
    mock_resp.json.return_value = {"ok": True}
    client._session.post = MagicMock(return_value=mock_resp)

    client.login("fresh-login-token")
    assert "Authorization" not in client._session.headers
    assert client._token == ""

    client._session.headers["Authorization"] = "Bearer leaked"
    client.logout()
    assert "Authorization" not in client._session.headers
    assert client._token == ""


def test_table_exists_api_routes_to_schema_tables_not_query(monkeypatch):
    ac = _api_client_module()
    st = _load_streamlit_stub()
    monkeypatch.delenv("DASHBOARD_ALLOW_LOCAL_FALLBACK", raising=False)

    fake_client = MagicMock()
    fake_client.schema_tables.return_value = {"tables": {"memories": True}}
    st.session_state["api_client"] = fake_client
    try:
        assert ac._table_exists_api("memories") is True
        fake_client.schema_tables.assert_called_once_with(["memories"])
        fake_client.query.assert_not_called()
    finally:
        st.session_state.pop("api_client", None)


def test_table_exists_api_surfaces_auth_error(monkeypatch):
    import requests

    ac = _api_client_module()
    st = _load_streamlit_stub()
    monkeypatch.setenv("DASHBOARD_ALLOW_LOCAL_FALLBACK", "1")

    err_resp = MagicMock()
    err_resp.status_code = 403
    http_err = requests.HTTPError("forbidden")
    http_err.response = err_resp

    fake_client = MagicMock()
    fake_client.schema_tables.side_effect = http_err
    st.session_state["api_client"] = fake_client
    try:
        with pytest.raises(ac._AuthError):
            ac._table_exists_api("memories")
    finally:
        st.session_state.pop("api_client", None)
