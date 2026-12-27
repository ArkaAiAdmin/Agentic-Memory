"""Regression tests for 10WH W6-C: lazy imports in mcp_auth and mcp_memory.

Verifies that importing ``mcp_surface.mcp_auth`` and ``mcp_surface.mcp_memory``
(and calling ``memory_mcp._ensure_tools_registered()``) does not eagerly pull
in ``infra.authlib_sso`` or ``save_pipeline``, while preserving handler
dispatch, error codes, PEP 562 re-exports, and tool registrations.
"""

from __future__ import annotations

import json
import subprocess
import sys
import types
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _run_probe(code: str) -> dict:
    """Execute *code* in a fresh Python subprocess and parse its last JSON line."""
    out = subprocess.check_output(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        text=True,
        timeout=30,
    )
    return json.loads(out.strip().splitlines()[-1])


def test_mcp_auth_import_does_not_load_authlib_sso() -> None:
    """Importing mcp_surface.mcp_auth must leave infra.authlib_sso unloaded."""
    probe = _run_probe(
        "import json, sys; "
        f"sys.path.insert(0, {str(REPO_ROOT)!r}); "
        "import mcp_surface.mcp_auth as m; "
        "print(json.dumps({"
        f"'in_wt': m.__file__.startswith({str(REPO_ROOT)!r}), "
        "'loaded': [k for k in ('infra.authlib_sso', 'requests', 'joserfc', 'joserfc.jwk') if k in sys.modules]"
        "}))"
    )
    assert probe["in_wt"] is True
    assert probe["loaded"] == [], f"mcp_auth eagerly imported: {probe['loaded']}"


def test_mcp_memory_import_does_not_load_save_pipeline() -> None:
    """Importing mcp_surface.mcp_memory must leave save_pipeline unloaded."""
    probe = _run_probe(
        "import json, sys; "
        f"sys.path.insert(0, {str(REPO_ROOT)!r}); "
        "import mcp_surface.mcp_memory as m; "
        "print(json.dumps({"
        f"'in_wt': m.__file__.startswith({str(REPO_ROOT)!r}), "
        "'save_pipeline': 'save_pipeline' in sys.modules"
        "}))"
    )
    assert probe["in_wt"] is True
    assert probe["save_pipeline"] is False


def test_ensure_tools_registered_leaves_heavy_deps_unloaded() -> None:
    """Full MCP tool registration must not pull in infra.authlib_sso or save_pipeline."""
    probe = _run_probe(
        "import json, sys; "
        f"sys.path.insert(0, {str(REPO_ROOT)!r}); "
        "import memory_mcp; "
        f"sys.path.insert(0, {str(REPO_ROOT)!r}); "
        "memory_mcp._ensure_tools_registered(); "
        "a = sys.modules['mcp_surface.mcp_auth']; "
        "m = sys.modules['mcp_surface.mcp_memory']; "
        "print(json.dumps({"
        f"'auth_in_wt': a.__file__.startswith({str(REPO_ROOT)!r}), "
        f"'mem_in_wt': m.__file__.startswith({str(REPO_ROOT)!r}), "
        "'authlib_sso': 'infra.authlib_sso' in sys.modules, "
        "'save_pipeline': 'save_pipeline' in sys.modules, "
        "'requests': 'requests' in sys.modules, "
        "'joserfc': 'joserfc' in sys.modules"
        "}))"
    )
    assert probe["auth_in_wt"] is True
    assert probe["mem_in_wt"] is True
    assert probe["authlib_sso"] is False
    assert probe["save_pipeline"] is False
    assert probe["requests"] is False
    assert probe["joserfc"] is False


def test_mcp_auth_lazy_reexports_via_getattr() -> None:
    """PEP 562 __getattr__ resolves SSO exports lazily and matches infra.authlib_sso."""
    probe = _run_probe(
        f"""
import json, sys
sys.path.insert(0, {str(REPO_ROOT)!r})
import mcp_surface.mcp_auth as m
before = 'infra.authlib_sso' in sys.modules
err_cls = m.SsoError
cfg_cls = m.SsoProviderConfig
after = 'infra.authlib_sso' in sys.modules
import infra.authlib_sso as real
try:
    _ = m.NON_EXISTENT_SYMBOL
    missing_raised = False
except AttributeError:
    missing_raised = True
print(json.dumps({{
    'before': before,
    'after': after,
    'err_match': err_cls is real.SsoError,
    'cfg_match': cfg_cls is real.SsoProviderConfig,
    'missing_raised': missing_raised,
}}))
"""
    )
    assert probe == {
        "before": False,
        "after": True,
        "err_match": True,
        "cfg_match": True,
        "missing_raised": True,
    }


def test_mcp_auth_idp_list_and_add_stay_lazy(tmp_path: Path) -> None:
    """memory_sso_idp_list and memory_sso_idp_add work without importing authlib_sso."""
    cfg_path = tmp_path / "memory.toml"
    cfg_path.write_text(
        '[memory.auth.sso.idps.okta]\nkind = "oidc"\nissuer = "https://idp.example"\n',
        encoding="utf-8",
    )
    add_cfg_path = tmp_path / "added.toml"
    probe = _run_probe(
        "import json, os, sys; "
        f"os.environ['MEMORY_CONFIG_PATH'] = {str(cfg_path)!r}; "
        f"sys.path.insert(0, {str(REPO_ROOT)!r}); "
        "import mcp_surface.mcp_auth as m; "
        "list_res = json.loads(m.memory_sso_idp_list()); "
        f"os.environ['MEMORY_CONFIG_PATH'] = {str(add_cfg_path)!r}; "
        "add_res = json.loads(m.memory_sso_idp_add(name='acme', kind='oidc', issuer='https://acme.example')); "
        "print(json.dumps({"
        "'add_res': add_res, "
        "'list_res': list_res, "
        "'authlib_loaded': 'infra.authlib_sso' in sys.modules"
        "}))"
    )
    assert probe["authlib_loaded"] is False
    assert probe["add_res"] == {"added": True, "name": "acme", "kind": "oidc"}
    assert probe["list_res"] == {"idps": [{"name": "okta", "kind": "oidc"}], "count": 1}
    assert add_cfg_path.exists()
    assert "acme" in add_cfg_path.read_text(encoding="utf-8")


def test_mcp_auth_handlers_dispatch_and_error_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SSO handlers dispatch through infra.authlib_sso and preserve error codes."""
    from infra import authlib_sso
    from mcp_surface import mcp_auth

    cfg_path = tmp_path / "memory.toml"
    monkeypatch.setenv("MEMORY_CONFIG_PATH", str(cfg_path))
    db_path = tmp_path / "memory.db"
    db_path.touch()

    # Unknown provider raises SsoConfigError -> AUTHORIZATION_DENIED
    unknown = mcp_auth.memory_login_url(provider="missing")
    assert "Error [AUTHORIZATION_DENIED]" in unknown

    # memory_sso_idp_add maps SsoError -> AUTHORIZATION_DENIED, generic error -> INVALID_PARAMS
    with mock.patch.object(mcp_auth, "_add_idp_to_toml", side_effect=authlib_sso.SsoError("bad sso")):
        res_sso = mcp_auth.memory_sso_idp_add(name="bad")
    assert "Error [AUTHORIZATION_DENIED]" in res_sso
    with mock.patch.object(mcp_auth, "_add_idp_to_toml", side_effect=OSError("disk full")):
        res_os = mcp_auth.memory_sso_idp_add(name="bad")
    assert "Error [INVALID_PARAMS]" in res_os

    # Configured provider dispatches through SsoSession
    cfg_path.write_text(
        "[memory.auth.sso.idps.acme]\n"
        'kind = "oidc"\n'
        'client_id = "cid"\n'
        'authorize_url = "https://idp.example/auth"\n'
        'token_url = "https://idp.example/token"\n'
        'issuer = "https://idp.example"\n',
        encoding="utf-8",
    )

    fake_session = types.SimpleNamespace(
        authorization_url=lambda redirect_uri, state="": f"https://idp.example/auth?state={state}&r={redirect_uri}",
        parse_callback=lambda **kw: types.SimpleNamespace(external_sub="alice@acme.example"),
    )
    fake_conn = mock.MagicMock()
    fake_cm = mock.MagicMock()
    fake_cm.__enter__.return_value = fake_conn
    fake_cm.__exit__.return_value = False

    with (
        mock.patch.object(authlib_sso, "SsoSession", return_value=fake_session),
        mock.patch.object(mcp_auth, "open_db", return_value=fake_cm),
        mock.patch.object(mcp_auth, "enqueue_audit"),
        mock.patch.object(authlib_sso, "resolve_or_create_principal", return_value="p-1"),
        mock.patch.object(authlib_sso, "sign_token", return_value=("tok-123", "kid-1")),
        mock.patch.object(authlib_sso, "verify_token", return_value={"sub": "alice@acme.example"}),
        mock.patch.object(authlib_sso.KeyManager, "get_active", return_value={"kid": "kid-old"}),
        mock.patch.object(authlib_sso.KeyManager, "revoke") as mock_revoke,
        mock.patch.object(authlib_sso.KeyManager, "generate", return_value="kid-new"),
    ):
        login = json.loads(mcp_auth.memory_login_url(provider="acme", redirect_uri="https://app/cb"))
        assert login["provider"] == "acme"
        assert "state=acme" in login["login_url"]

        cb = json.loads(mcp_auth.memory_callback(provider="acme", code="abc", db_path=str(db_path)))
        assert cb == {
            "principal_id": "p-1",
            "external_sub": "alice@acme.example",
            "provider": "acme",
            "token": "tok-123",
            "kid": "kid-1",
        }

        who = json.loads(mcp_auth.memory_whoami(token="tok-123", db_path=str(db_path)))
        assert who == {"valid": True, "claims": {"sub": "alice@acme.example"}}

        rot = json.loads(mcp_auth.memory_rotate_key(db_path=str(db_path)))
        assert rot["previous_kid"] == "kid-old"
        assert rot["new_kid"] == "kid-new"
        mock_revoke.assert_called_once_with(fake_conn, "kid-old")


def test_memory_sso_idp_add_handles_negative_cached_authlib_sso(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Negative-cached sys.modules['infra.authlib_sso'] = None must not crash."""
    from mcp_surface import mcp_auth

    monkeypatch.setenv("MEMORY_CONFIG_PATH", str(tmp_path / "memory.toml"))
    monkeypatch.setitem(sys.modules, "infra.authlib_sso", None)
    with mock.patch.object(mcp_auth, "_add_idp_to_toml", side_effect=OSError("disk full")):
        res = mcp_auth.memory_sso_idp_add(name="bad")
    assert "Error [INVALID_PARAMS]" in res
    assert "disk full" in res


def test_mcp_auth_module_level_patch_not_frozen_by_getattr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """mock.patch('mcp_surface.mcp_auth.<Name>') intercepts handlers without stale globals."""
    from mcp_surface import mcp_auth

    cfg_path = tmp_path / "memory.toml"
    cfg_path.write_text(
        "[memory.auth.sso.idps.acme]\n"
        'kind = "oidc"\n'
        'client_id = "cid"\n'
        'authorize_url = "https://idp.example/auth"\n'
        'token_url = "https://idp.example/token"\n'
        'issuer = "https://idp.example"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("MEMORY_CONFIG_PATH", str(cfg_path))
    monkeypatch.delitem(mcp_auth.__dict__, "SsoSession", raising=False)

    # Reading via PEP 562 __getattr__ must not freeze SsoSession in module globals.
    _ = mcp_auth.SsoSession
    assert "SsoSession" not in mcp_auth.__dict__

    fake_session = types.SimpleNamespace(
        authorization_url=lambda redirect_uri, state="": f"https://patched.example/auth?state={state}"
    )
    with mock.patch("mcp_surface.mcp_auth.SsoSession", return_value=fake_session):
        login = json.loads(mcp_auth.memory_login_url(provider="acme", redirect_uri="https://app/cb"))
    assert login == {"provider": "acme", "login_url": "https://patched.example/auth?state=acme"}
    assert "SsoSession" not in mcp_auth.__dict__


def test_memory_save_handles_save_validation_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """memory_save catches lazily-imported SaveValidationError and returns its message."""
    import coordination.hooks as coord_hooks
    import save.pipeline as real_save_pipeline
    import save_pipeline
    from infra import audit, authorizer, infrastructure
    from infra.infrastructure import ErrorCode
    from mcp_surface import mcp_memory, mcp_verbs

    db_path = tmp_path / "memory.db"
    monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
    monkeypatch.setattr(infrastructure, "resolve_active_memory_dir", lambda: tmp_path)
    monkeypatch.setattr(coord_hooks, "acquire_save_lock", lambda *a, **kw: {"acquired": True})
    monkeypatch.setattr(coord_hooks, "update_project_activity", lambda *a, **kw: None)
    monkeypatch.setattr(coord_hooks, "release_save_lock", lambda *a, **kw: None)
    monkeypatch.setattr(coord_hooks, "clear_project_activity", lambda *a, **kw: None)
    mock_audit = mock.Mock()
    monkeypatch.setattr(audit, "enqueue_audit", mock_audit)
    monkeypatch.setattr(mcp_memory, "_resolve_principal_for_rbac", lambda: ("tester", "default"))
    monkeypatch.setattr(authorizer, "mcp_authorize", lambda *a, **kw: True)
    monkeypatch.setattr(mcp_verbs, "_resolve_tenant_for_verb", lambda tid: ("default", None))
    exc = save_pipeline.SaveValidationError(ErrorCode.INVALID_PARAMS, "validation rejected")
    # Patch the backing module: save_pipeline is a _ShimModule whose __dict__ lacks
    # save_memory_auto, so monkeypatch.setattr(save_pipeline, ...) sees notset and
    # delattrs it from save.pipeline during teardown.
    monkeypatch.setattr(real_save_pipeline, "save_memory_auto", mock.Mock(side_effect=exc))

    result = mcp_memory.memory_save(content="hello world", category="lessons", title_slug="w6c_test")
    assert result == str(exc)
    assert mock_audit.called
    assert all(
        call.kwargs.get("db_path") == str(db_path) or (call.args and call.args[0] == str(db_path))
        for call in mock_audit.call_args_list
    )


def test_mcp_auth_and_memory_tool_registrations_preserved() -> None:
    """All expected @mcp.tool() functions remain registered with intact metadata."""
    probe = _run_probe(
        f"""
import asyncio, inspect, json, sys
sys.path.insert(0, {str(REPO_ROOT)!r})
from mcp_surface import mcp_auth, mcp_memory
from mcp_surface.mcp_instance import mcp

expected_auth = (
    "memory_login_url",
    "memory_callback",
    "memory_whoami",
    "memory_rotate_key",
    "memory_sso_sync_metadata",
    "memory_sso_idp_list",
    "memory_sso_idp_add",
)
expected_mem = ("memory_supersede", "memory_reinforce", "memory_restore", "memory_trash")
registered = {{t.name for t in asyncio.run(mcp.list_tools())}}
auth_ok = {{
    name: {{
        "callable": callable(getattr(mcp_auth, name)),
        "has_doc": bool(getattr(mcp_auth, name).__doc__),
        "has_params": bool(inspect.signature(getattr(mcp_auth, name)).parameters),
        "registered": name in registered,
    }}
    for name in expected_auth
}}
mem_ok = {{
    name: {{
        "callable": callable(getattr(mcp_memory, name)),
        "has_doc": bool(getattr(mcp_memory, name).__doc__),
        "registered": name in registered,
    }}
    for name in expected_mem
}}
print(json.dumps({{
    "auth_in_wt": mcp_auth.__file__.startswith({str(REPO_ROOT)!r}),
    "mem_in_wt": mcp_memory.__file__.startswith({str(REPO_ROOT)!r}),
    "auth": auth_ok,
    "mem": mem_ok,
}}))
"""
    )
    assert probe["auth_in_wt"] is True
    assert probe["mem_in_wt"] is True
    for name, info in probe["auth"].items():
        assert info == {
            "callable": True,
            "has_doc": True,
            "has_params": True,
            "registered": True,
        }, f"auth tool {name} failed: {info}"
    for name, info in probe["mem"].items():
        assert info == {
            "callable": True,
            "has_doc": True,
            "registered": True,
        }, f"memory tool {name} failed: {info}"
