#!/usr/bin/env python3
# Agentic Memory — Local Agent Memory Dashboard.
#
# Run:
#     cd ~/.config/agentic-memory
#     venv/bin/streamlit run dashboard.py
import logging
import os

from dashboard.login import is_auth_enabled

if is_auth_enabled():
    os.environ.pop("DASHBOARD_ALLOW_LOCAL_FALLBACK", None)
# Legacy fallback is no longer forced on; operators must explicitly set
# DASHBOARD_ALLOW_LOCAL_FALLBACK=1 when running offline without the REST API.

import streamlit as st

from dashboard import CSS, resolve_db
from dashboard.sidebar import render_sidebar
from dashboard.tab_dashboard import render_dashboard
from dashboard.tab_memories import render_memories
from dashboard.tab_knowledge import render_knowledge
from dashboard.tab_quality import render_quality
from dashboard.tab_operations import render_operations
from dashboard.tab_compliance import render_compliance
from dashboard.tab_coordination import render_coordination
from dashboard.tab_audit import render_audit
from dashboard.tab_billing import render_billing
from dashboard.tab_settings import render_settings

logger = logging.getLogger(__name__)

# ── Page config ──────────────────────────────────────────────────────────
st.set_page_config(
    page_title="Agentic Memory",
    page_icon="\U0001f9e0",
    layout="wide",
    initial_sidebar_state="expanded",
)

# ── Theme CSS ────────────────────────────────────────────────────────────
st.html(CSS)

# ── DB init ──────────────────────────────────────────────────────────────
import dashboard as _dk

_dk.DB = resolve_db()
if not _dk.DB.exists():
    st.error(f"Database not found: {_dk.DB}")
    st.stop()

_dk.MEM_DIR = _dk.DB.parent

# ── API Client ────────────────────────────────────────────────────────────
from dashboard.api_client import ApiClient

# Default the dashboard to the configured REST API endpoint. MEMORY_API_BASE
# (or MEMORY_API_LISTEN_HOST/PORT) override the [api] section in memory.toml,
# so the dashboard and API server stay in sync without manual env wiring.
def _resolve_api_base() -> str:
    env_base = os.environ.get("MEMORY_API_BASE")
    if env_base:
        return env_base.rstrip("/")
    try:
        from infra.config import get_config
        cfg = get_config()
        host = os.environ.get("MEMORY_API_LISTEN_HOST", cfg.api_listen_host)
        port = os.environ.get("MEMORY_API_LISTEN_PORT", str(cfg.api_listen_port))
        return f"http://{host}:{port}"
    except Exception:
        return "http://127.0.0.1:9876"

base_url = _resolve_api_base()
token = os.environ.get("MEMORY_API_TOKEN", "")

if "api_client" not in st.session_state:
    st.session_state.api_client = ApiClient(base_url=base_url, token=token)

# ── Phase 2: login gate (opt-in via MEMORY_DASHBOARD_AUTH_ENABLED) ────────
# Default off preserves local single-operator ergonomics. When enabled,
# operators without a valid API token or JWT session cookie must sign in via
# dashboard.login before any sidebar or tab content renders.
from dashboard.login import enforce_auth_gate

if not enforce_auth_gate(base_url, str(_dk.DB.parent)):
    st.stop()

# ── Sidebar ──────────────────────────────────────────────────────────────
render_sidebar()

# Billing tab is always available (useful for local testing of billing flows).
# In production, plan enforcement in the gateway gates actual usage.
has_cloud = True

if has_cloud:
    actual_tabs = _dk.TABS[:-1] + ["Billing"] + [_dk.TABS[-1]]
    (
        dashboard_tab,
        memories_tab,
        knowledge_tab,
        quality_tab,
        operations_tab,
        compliance_tab,
        coordination_tab,
        audit_tab,
        billing_tab,
        settings_tab,
    ) = st.tabs(actual_tabs)
else:
    (
        dashboard_tab,
        memories_tab,
        knowledge_tab,
        quality_tab,
        operations_tab,
        compliance_tab,
        coordination_tab,
        audit_tab,
        settings_tab,
    ) = st.tabs(_dk.TABS)
    billing_tab = None

with dashboard_tab:
    render_dashboard()
with memories_tab:
    render_memories()
with knowledge_tab:
    render_knowledge()
with quality_tab:
    render_quality()
with operations_tab:
    render_operations()
with compliance_tab:
    render_compliance()
with coordination_tab:
    render_coordination()
with audit_tab:
    render_audit()
if billing_tab is not None:
    with billing_tab:
        render_billing()
with settings_tab:
    render_settings()
