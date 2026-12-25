"""Tests for opt-in dashboard authentication via dashboard.login."""

from __future__ import annotations

import logging
import os
import sys
from contextlib import contextmanager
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


@contextmanager
def _load_login(fake_st: MagicMock):
    real_st = sys.modules.get("streamlit")
    real_login = sys.modules.get("dashboard.login")
    sys.modules["streamlit"] = fake_st
    sys.modules.pop("dashboard.login", None)
    try:
        import dashboard.login as login_mod
        yield login_mod
    finally:
        if real_st is not None:
            sys.modules["streamlit"] = real_st
        else:
            sys.modules.pop("streamlit", None)
        if real_login is not None:
            sys.modules["dashboard.login"] = real_login
        else:
            sys.modules.pop("dashboard.login", None)


class TestDashboardAuthToggle:
    def test_auth_disabled_by_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("MEMORY_DASHBOARD_AUTH_ENABLED", raising=False)
        monkeypatch.delenv("MEMORY_API_TOKEN", raising=False)
        with _load_login(_make_fake_st()) as login_mod:
            assert login_mod.is_auth_enabled() is False
            assert login_mod.requires_login() is False

    @pytest.mark.parametrize("val", ["1", "true", "TRUE", "yes", "on"])
    def test_auth_enabled_truthy_values(
        self, monkeypatch: pytest.MonkeyPatch, val: str
    ) -> None:
        monkeypatch.setenv("MEMORY_DASHBOARD_AUTH_ENABLED", val)
        monkeypatch.delenv("MEMORY_API_TOKEN", raising=False)
        with _load_login(_make_fake_st()) as login_mod:
            assert login_mod.is_auth_enabled() is True
            assert login_mod.requires_login() is True

    def test_auth_enabled_with_static_token_skips_login_requirement(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMORY_DASHBOARD_AUTH_ENABLED", "1")
        monkeypatch.setenv("MEMORY_API_TOKEN", "static-secret-value")
        with _load_login(_make_fake_st()) as login_mod:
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
        with _load_login(fake_st) as login_mod:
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
        with _load_login(fake_st) as login_mod:
            with patch("dashboard.login.resolve_api_token", return_value=""):
                allowed = login_mod.enforce_auth_gate("http://127.0.0.1:9879", "/tmp/mem")

        assert allowed is False
        assert fake_st.session_state.get("authenticated") is not True
        client.login.assert_not_called()
        fake_st.form.assert_called_once_with("login_form")
        fake_st.set_page_config.assert_not_called()

    def test_enabled_mode_never_auto_authenticates_from_disk_api_token(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:
        monkeypatch.setenv("MEMORY_DASHBOARD_AUTH_ENABLED", "1")
        monkeypatch.delenv("MEMORY_API_TOKEN", raising=False)
        token_file = tmp_path / ".api_token"
        token_file.write_text("disk-secret-token", encoding="utf-8")
        client = MagicMock()
        client.authenticated = True
        fake_st = _make_fake_st(_SessionState(api_client=client))
        with _load_login(fake_st) as login_mod:
            with patch("dashboard.login.resolve_api_token") as mock_resolve:
                allowed = login_mod.enforce_auth_gate("http://127.0.0.1:9879", str(tmp_path))

        assert allowed is False
        assert fake_st.session_state.get("authenticated") is not True
        mock_resolve.assert_not_called()
        client.login.assert_not_called()
        fake_st.form.assert_called_once_with("login_form")

    def test_enabled_mode_reauths_when_client_authenticated_is_false(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMORY_DASHBOARD_AUTH_ENABLED", "1")
        monkeypatch.delenv("MEMORY_API_TOKEN", raising=False)
        client = MagicMock()
        client.authenticated = False
        fake_st = _make_fake_st(_SessionState(api_client=client, authenticated=True))
        with _load_login(fake_st) as login_mod:
            allowed = login_mod.enforce_auth_gate("http://127.0.0.1:9879", "/tmp/mem")

        assert allowed is False
        assert fake_st.session_state["authenticated"] is False
        fake_st.form.assert_called_once_with("login_form")

    def test_enabled_mode_failed_env_token_login_does_not_authenticate(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMORY_DASHBOARD_AUTH_ENABLED", "1")
        monkeypatch.setenv("MEMORY_API_TOKEN", "bad-tok")
        client = MagicMock()
        client.login.side_effect = RuntimeError("403 forbidden")
        client.authenticated = False
        fake_st = _make_fake_st(_SessionState(api_client=client))
        with _load_login(fake_st) as login_mod:
            with patch("dashboard.login.resolve_api_token") as mock_resolve:
                allowed = login_mod.enforce_auth_gate("http://127.0.0.1:9879", "/tmp/mem")

        assert allowed is False
        assert fake_st.session_state.get("authenticated") is not True
        mock_resolve.assert_not_called()
        client.login.assert_called_once_with("bad-tok")
        fake_st.form.assert_called_once_with("login_form")

    def test_enabled_mode_valid_env_token_authenticates(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMORY_DASHBOARD_AUTH_ENABLED", "1")
        monkeypatch.setenv("MEMORY_API_TOKEN", "good-tok")
        client = MagicMock()
        client.authenticated = True
        fake_st = _make_fake_st(_SessionState(api_client=client))
        with _load_login(fake_st) as login_mod:
            with patch("dashboard.login.resolve_api_token") as mock_resolve:
                allowed = login_mod.enforce_auth_gate("http://127.0.0.1:9879", "/tmp/mem")

        assert allowed is True
        assert fake_st.session_state["authenticated"] is True
        mock_resolve.assert_not_called()
        client.login.assert_called_once_with("good-tok")
        fake_st.form.assert_not_called()

    def test_dashboard_entrypoint_wires_enforce_auth_gate(self) -> None:
        src = os.path.join(os.path.dirname(os.path.dirname(__file__)), "dashboard.py")
        with open(src, encoding="utf-8") as fh:
            text = fh.read()
        assert "enforce_auth_gate" in text
        assert "st.stop()" in text
        assert "st.session_state.authenticated = True" not in text
        assert "is_auth_enabled()" in text
        assert 'os.environ.pop("DASHBOARD_ALLOW_LOCAL_FALLBACK", None)' in text


class TestRenderLogin:
    def test_empty_token_shows_error(self) -> None:
        fake_st = _make_fake_st()
        fake_st.text_input.return_value = ""
        fake_st.form_submit_button.return_value = True
        with _load_login(fake_st) as login_mod:
            login_mod.render_login("http://127.0.0.1:9879", set_page_config=False)

        fake_st.error.assert_called_once_with("Enter your API token to continue.")
        fake_st.rerun.assert_not_called()

    def test_exception_is_sanitized_and_logged(self, caplog: pytest.LogCaptureFixture) -> None:
        fake_st = _make_fake_st()
        fake_st.text_input.return_value = "secret-input-tok"
        fake_st.form_submit_button.return_value = True
        fake_client = MagicMock()
        fake_client.login.side_effect = RuntimeError("internal-host:9879 connection refused")
        with _load_login(fake_st) as login_mod:
            with patch("dashboard.login.ApiClient", return_value=fake_client):
                with caplog.at_level(logging.WARNING, logger="dashboard.login"):
                    login_mod.render_login("http://127.0.0.1:9879", set_page_config=False)

        fake_st.error.assert_called_once_with(
            "Login failed. Check your API token and server connectivity."
        )
        rendered_msg = fake_st.error.call_args.args[0]
        assert "internal-host" not in rendered_msg
        assert "9879" not in rendered_msg
        assert any("internal-host:9879" in rec.getMessage() for rec in caplog.records)
        fake_st.rerun.assert_not_called()

    def test_unauthenticated_response_shows_error(self) -> None:
        fake_st = _make_fake_st()
        fake_st.text_input.return_value = "some-tok"
        fake_st.form_submit_button.return_value = True
        fake_client = MagicMock()
        fake_client.authenticated = False
        with _load_login(fake_st) as login_mod:
            with patch("dashboard.login.ApiClient", return_value=fake_client):
                login_mod.render_login("http://127.0.0.1:9879", set_page_config=False)

        fake_st.error.assert_called_once_with("Login failed: no session returned.")
        fake_st.rerun.assert_not_called()

    def test_happy_path_sets_session_and_reruns(self) -> None:
        fake_st = _make_fake_st()
        fake_st.text_input.return_value = "valid-tok"
        fake_st.form_submit_button.return_value = True
        fake_client = MagicMock()
        fake_client.authenticated = True
        with _load_login(fake_st) as login_mod:
            with patch("dashboard.login.ApiClient", return_value=fake_client):
                login_mod.render_login("http://127.0.0.1:9879", set_page_config=False)

        assert fake_st.session_state["api_client"] is fake_client
        assert fake_st.session_state["authenticated"] is True
        fake_st.error.assert_not_called()
        fake_st.rerun.assert_called_once()


class TestDashboardLocalFallbackEnv:
    def test_local_fallback_cleared_when_auth_enabled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MEMORY_DASHBOARD_AUTH_ENABLED", "1")
        monkeypatch.setenv("DASHBOARD_ALLOW_LOCAL_FALLBACK", "1")
        with _load_login(_make_fake_st()) as login_mod:
            assert login_mod.is_auth_enabled() is True
            # Mirror dashboard.py top-level guard
            if login_mod.is_auth_enabled():
                os.environ.pop("DASHBOARD_ALLOW_LOCAL_FALLBACK", None)
            else:
                os.environ["DASHBOARD_ALLOW_LOCAL_FALLBACK"] = "1"
        assert "DASHBOARD_ALLOW_LOCAL_FALLBACK" not in os.environ

    def test_local_fallback_enabled_when_auth_disabled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("MEMORY_DASHBOARD_AUTH_ENABLED", raising=False)
        monkeypatch.delenv("DASHBOARD_ALLOW_LOCAL_FALLBACK", raising=False)
        with _load_login(_make_fake_st()) as login_mod:
            assert login_mod.is_auth_enabled() is False
            if login_mod.is_auth_enabled():
                os.environ.pop("DASHBOARD_ALLOW_LOCAL_FALLBACK", None)
            else:
                os.environ["DASHBOARD_ALLOW_LOCAL_FALLBACK"] = "1"
        assert os.environ.get("DASHBOARD_ALLOW_LOCAL_FALLBACK") == "1"
