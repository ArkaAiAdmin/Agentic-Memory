"""Tests for opt-in dashboard authentication via dashboard.login."""

from __future__ import annotations

import os
import sys
from unittest.mock import MagicMock, patch

import pytest


class _SessionState(dict):
    """Minimal dict with attribute access matching Streamlit session_state."""

    def __getattr__(self, key: str):
        try:
            return self[key]
        except KeyError as exc:
            raise AttributeError(key) from exc

    def __setattr__(self, key: str, value) -> None:
        self[key] = value


def _make_fake_st(session_state: _SessionState | None = None) -> MagicMock:
    st = MagicMock()
    st.session_state = session_state if session_state is not None else _SessionState()
    form_cm = MagicMock()
    form_cm.__enter__ = MagicMock(return_value=form_cm)
    form_cm.__exit__ = MagicMock(return_value=None)
    st.form = MagicMock(return_value=form_cm)
    st.text_input = MagicMock(return_value="")
    st.form_submit_button = MagicMock(return_value=False)
    return st


def _import_login(fake_st: MagicMock):
    real_st = sys.modules.get("streamlit")
    sys.modules["streamlit"] = fake_st
    sys.modules.pop("dashboard.login", None)
    try:
        import dashboard.login as login_mod
        return login_mod
    finally:
        if real_st is not None:
            sys.modules["streamlit"] = real_st
        else:
            sys.modules.pop("streamlit", None)


class TestDashboardAuthToggle:
    def test_auth_disabled_by_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("MEMORY_DASHBOARD_AUTH_ENABLED", raising=False)
        monkeypatch.delenv("MEMORY_API_TOKEN", raising=False)
        login_mod = _import_login(_make_fake_st())
        assert login_mod.is_auth_enabled() is False
        assert login_mod.requires_login() is False

    @pytest.mark.parametrize("val", ["1", "true", "TRUE", "yes", "on"])
    def test_auth_enabled_truthy_values(
        self, monkeypatch: pytest.MonkeyPatch, val: str
    ) -> None:
        monkeypatch.setenv("MEMORY_DASHBOARD_AUTH_ENABLED", val)
        monkeypatch.delenv("MEMORY_API_TOKEN", raising=False)
        login_mod = _import_login(_make_fake_st())
        assert login_mod.is_auth_enabled() is True
        assert login_mod.requires_login() is True

    def test_auth_enabled_with_static_token_skips_login_requirement(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMORY_DASHBOARD_AUTH_ENABLED", "1")
        monkeypatch.setenv("MEMORY_API_TOKEN", "static-secret-value")
        login_mod = _import_login(_make_fake_st())
        assert login_mod.is_auth_enabled() is True
        assert login_mod.requires_login() is False


class TestEnforceAuthGate:
    def test_disabled_mode_allows_local_fallback(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("MEMORY_DASHBOARD_AUTH_ENABLED", raising=False)
        monkeypatch.delenv("MEMORY_API_TOKEN", raising=False)
        client = MagicMock()
        client.authenticated = False
        fake_st = _make_fake_st(_SessionState(api_client=client))
        login_mod = _import_login(fake_st)

        with patch("dashboard.login.resolve_api_token", return_value=""):
            allowed = login_mod.enforce_auth_gate("http://127.0.0.1:9879", "/tmp/mem")

        assert allowed is True
        assert fake_st.session_state["authenticated"] is True
        fake_st.form.assert_not_called()

    def test_enabled_mode_without_token_renders_login_and_blocks(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMORY_DASHBOARD_AUTH_ENABLED", "1")
        monkeypatch.delenv("MEMORY_API_TOKEN", raising=False)
        client = MagicMock()
        client.authenticated = False
        fake_st = _make_fake_st(_SessionState(api_client=client))
        login_mod = _import_login(fake_st)

        with patch("dashboard.login.resolve_api_token", return_value=""):
            allowed = login_mod.enforce_auth_gate("http://127.0.0.1:9879", "/tmp/mem")

        assert allowed is False
        assert fake_st.session_state.get("authenticated") is not True
        client.login.assert_not_called()
        fake_st.form.assert_called_once_with("login_form")
        fake_st.set_page_config.assert_not_called()

    def test_enabled_mode_failed_token_login_does_not_authenticate(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMORY_DASHBOARD_AUTH_ENABLED", "1")
        monkeypatch.delenv("MEMORY_API_TOKEN", raising=False)
        client = MagicMock()
        client.login.side_effect = RuntimeError("403 forbidden")
        client.authenticated = False
        fake_st = _make_fake_st(_SessionState(api_client=client))
        login_mod = _import_login(fake_st)

        with patch("dashboard.login.resolve_api_token", return_value="bad-tok"):
            allowed = login_mod.enforce_auth_gate("http://127.0.0.1:9879", "/tmp/mem")

        assert allowed is False
        assert fake_st.session_state.get("authenticated") is not True
        client.login.assert_called_once_with("bad-tok")
        fake_st.form.assert_called_once_with("login_form")

    def test_enabled_mode_valid_token_authenticates(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMORY_DASHBOARD_AUTH_ENABLED", "1")
        monkeypatch.delenv("MEMORY_API_TOKEN", raising=False)
        client = MagicMock()
        client.authenticated = True
        fake_st = _make_fake_st(_SessionState(api_client=client))
        login_mod = _import_login(fake_st)

        with patch("dashboard.login.resolve_api_token", return_value="good-tok"):
            allowed = login_mod.enforce_auth_gate("http://127.0.0.1:9879", "/tmp/mem")

        assert allowed is True
        assert fake_st.session_state["authenticated"] is True
        client.login.assert_called_once_with("good-tok")
        fake_st.form.assert_not_called()

    def test_dashboard_entrypoint_wires_enforce_auth_gate(self) -> None:
        src = os.path.join(os.path.dirname(os.path.dirname(__file__)), "dashboard.py")
        with open(src, encoding="utf-8") as fh:
            text = fh.read()
        assert "enforce_auth_gate" in text
        assert "st.stop()" in text
        assert "st.session_state.authenticated = True" not in text
