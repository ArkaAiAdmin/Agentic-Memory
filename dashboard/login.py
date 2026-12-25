"""Streamlit login page for the Agentic Memory dashboard (Phase 2).

The dashboard is an operator console. When the REST API enforces auth (no
static MEMORY_API_TOKEN configured, or the deployment requires a session),
the operator logs in with an API token; the token is exchanged for a JWT
session cookie that the ApiClient keeps for the session. The raw token is
never persisted in the browser session state.
"""

from __future__ import annotations

import logging
import os

import streamlit as st

from dashboard.api_client import ApiClient, resolve_api_token

logger = logging.getLogger(__name__)

_TRUTHY = frozenset({"1", "true", "yes", "on"})


def is_auth_enabled() -> bool:
    """Return True when opt-in dashboard authentication is enabled."""
    return os.environ.get("MEMORY_DASHBOARD_AUTH_ENABLED", "").strip().lower() in _TRUTHY


def render_login(base_url: str, *, set_page_config: bool = True) -> None:
    """Render the login form and perform the token -> cookie exchange."""
    if set_page_config:
        st.set_page_config(page_title="Agentic Memory — Sign in", page_icon="\U0001f9e0")
    st.title("Agentic Memory")
    st.caption("Operator console — sign in to continue")

    with st.form("login_form"):
        token = st.text_input(
            "API token",
            type="password",
            help="Your MEMORY_API_TOKEN or a [api.principals] mapped token.",
        )
        submitted = st.form_submit_button("Sign in", type="primary")

    if submitted:
        if not token:
            st.error("Enter your API token to continue.")
            return
        client = ApiClient(base_url=base_url)
        try:
            client.login(token)
        except Exception as exc:  # network / 403 / 503
            logger.warning("Dashboard login failed: %s", exc)
            st.error("Login failed. Check your API token and server connectivity.")
            return
        if not client.authenticated:
            st.error("Login failed: no session returned.")
            return
        st.session_state.api_client = client
        st.session_state.authenticated = True
        st.rerun()


def requires_login() -> bool:
    """Return True if the dashboard must gate behind login.

    Auth is opt-in via ``MEMORY_DASHBOARD_AUTH_ENABLED`` (default off for
    local single-operator backwards compatibility). When enabled and no static
    ``MEMORY_API_TOKEN`` is configured, operators must sign in via session
    cookie flow.
    """
    return is_auth_enabled() and not bool(os.environ.get("MEMORY_API_TOKEN", "").strip())


def enforce_auth_gate(base_url: str, db_parent: str) -> bool:
    """Enforce the dashboard auth gate. Returns True when rendering may proceed."""
    client = st.session_state.get("api_client")
    if st.session_state.get("authenticated"):
        if not is_auth_enabled() or (client is not None and client.authenticated):
            return True
        st.session_state.authenticated = False

    if not requires_login():
        auth_on = is_auth_enabled()
        resolved_token = (
            os.environ.get("MEMORY_API_TOKEN", "").strip()
            if auth_on
            else resolve_api_token(db_parent)
        )
        if resolved_token and client is not None:
            try:
                client.login(resolved_token)
                if not auth_on or client.authenticated:
                    st.session_state.authenticated = True
                    return True
            except Exception as exc:
                logger.warning("Dashboard API login failed: %s", exc)
        if not auth_on:
            st.session_state.authenticated = True
            return True

    render_login(base_url, set_page_config=False)
    return False
