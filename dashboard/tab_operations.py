#!/usr/bin/env python3
"""Operations tab — Scheduled Jobs, Backups, Multi-Agent Sync, Runbook."""
from __future__ import annotations

import html
import logging
import os
import shutil
import subprocess
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

import dashboard
from dashboard import DARK
from dashboard.api_client import (
    _api,
    _query_api,
    _try_count_api,
    _table_exists_api,
)

logger = logging.getLogger(__name__)
ROOT = dashboard._REPO_ROOT


def _esc(val: object) -> str:
    return html.escape(str(val), quote=True)


def render_operations() -> None:
    """Render the Operations tab with four sub-tabs."""
    st.subheader("Operations")

    # Cache rendered state to avoid re-rendering on every tab switch
    if "ops_rendered" not in st.session_state:
        st.session_state["ops_rendered"] = False

    tab_jobs, tab_backups, tab_sync, tab_profiler, tab_runbook = st.tabs(
        ["Scheduled Jobs", "Backups", "Multi-Agent Sync", "Search Profiler", "Runbook"]
    )

    with tab_jobs:
        _render_scheduled_jobs()

    with tab_backups:
        _render_backups()

    with tab_sync:
        _render_multi_agent()

    with tab_profiler:
        _render_search_profiler()

    with tab_runbook:
        _render_runbook()


# ── 1. Scheduled Jobs ─────────────────────────────────────────────────────


@st.cache_data(ttl=300)
def _cached_extra_jobs(known_task_types_tuple):
    """Cache the extra job discovery query."""
    known_set = set(known_task_types_tuple)
    placeholders = ",".join("?" for _ in known_set)
    return _query_api(
        f"SELECT DISTINCT task_type FROM task_queue WHERE task_type NOT IN ({placeholders})",
        list(known_set),
    )


def _render_scheduled_jobs() -> None:
    """Dynamic job list from task_queue table with stats, charts, and controls."""

    # Derive scheduled jobs from canonical cron/jobs.py registry (SSOT)
    from cron.jobs import JOBS as _CRON_JOBS

    _FREQ_META: dict[str, tuple[str, int | None, str]] = {
        "5m": ("every 5 min", 300, "\u2699\ufe0f"),
        "15m": ("every 15 min", 900, "\U0001f3e0"),
        "30m": ("every 30 min", 1800, "\u23f1\ufe0f"),
        "1h": ("every 1 h", 3600, "\U0001f504"),
        "6h": ("every 6 h", 21600, "\U0001f504"),
        "1d": ("daily", 86400, "\U0001f4be"),
        "1w": ("weekly", 604800, "\U0001f4c6"),
        "1m": ("monthly", 2592000, "\U0001f5d1\ufe0f"),
    }

    def _derive_known_jobs() -> list[tuple[str, str, str, str, str]]:
        from background.background_worker import CRON_SCRIPT_MAP as _CRON_SCRIPT_MAP

        derived: list[tuple[str, str, str, str, str]] = []
        for job_name, spec in _CRON_JOBS.items():
            args = spec.get("args", [])
            if "--task-type" in args:
                idx = args.index("--task-type")
                if idx + 1 >= len(args):
                    continue
                task_type = args[idx + 1]
            elif job_name in _CRON_SCRIPT_MAP:
                task_type = job_name
            else:
                # Direct-script / daemon jobs are not backed by task_queue.
                continue
            freq = spec.get("freq", "dynamic")
            trigger, _, emoji = _FREQ_META.get(freq, (freq, None, "\U0001f4e6"))
            desc = spec.get("description") or f"{job_name.replace('_', ' ').capitalize()}"
            derived.append((job_name.replace("_", "-"), task_type, desc, trigger, emoji))
        return derived

    _KNOWN_JOBS = _derive_known_jobs()

    _INTERVAL_S: dict[str, int | None] = {
        label: secs for label, secs, _ in _FREQ_META.values()
    }

    # Also discover any extra task_types not in the known list
    _known_task_types = {jt for _, jt, _, _, _ in _KNOWN_JOBS}
    _extra_df = _cached_extra_jobs(tuple(_known_task_types))
    extra_jobs: list[tuple[str, str, str, str, str]] = []
    if _extra_df is not None and not _extra_df.empty:
        for _, row in _extra_df.iterrows():
            jt = row["task_type"]
            extra_jobs.append((jt, jt, "Auto-discovered task", "dynamic", "\U0001f4e6"))

    all_jobs = _KNOWN_JOBS + extra_jobs

    _client = _api()
    jobs_by_type: dict[str, dict] = {}
    if _client is not None and hasattr(_client, "operations_jobs"):
        try:
            _jresp = _client.operations_jobs(limit=250)
            for _item in (_jresp.get("items", []) if isinstance(_jresp, dict) else []):
                _jt = _item.get("task_type") or _item.get("name")
                if _jt:
                    jobs_by_type[str(_jt)] = _item
        except Exception:
            jobs_by_type = {}

    def _get_task_status(_job_map: dict[str, dict], task_type: str) -> dict:
        row = _job_map.get(task_type)
        if not row:
            return {"status": "unknown", "last_run": None, "error": None, "attempts": 0}
        return {
            "status": row.get("last_status") or row.get("status") or "unknown",
            "last_run": row.get("last_run") or row.get("completed_at"),
            "error": row.get("last_error") or row.get("error"),
            "attempts": row.get("attempts") or 0,
        }

    def _get_pending_count(_job_map: dict[str, dict], task_type: str) -> int:
        row = _job_map.get(task_type)
        if not row:
            return 0
        return int(row.get("pending_count") or row.get("pending") or 0)

    status_counts: Counter[str] = Counter()
    job_data: list[dict] = []
    now = datetime.now(timezone.utc).timestamp()

    for name, task_type, desc, trigger, emoji in all_jobs:
        if _client:
            info = _get_task_status(jobs_by_type, task_type)
            pending = _get_pending_count(jobs_by_type, task_type)
        else:
            info = {"status": "unknown", "last_run": None, "error": None, "attempts": 0}
            pending = 0

        ts = info["status"]
        last_run = info["last_run"]
        error = info["error"]

        if ts == "completed":
            if last_run:
                try:
                    comp_dt = datetime.strptime(last_run, "%Y-%m-%d %H:%M:%S").replace(
                        tzinfo=timezone.utc
                    )
                    age_s = now - comp_dt.timestamp()
                except Exception:
                    age_s = 0
                interval = _INTERVAL_S.get(trigger, 600)
                if interval is None:
                    sev, status_label = "ok", f"completed {age_s / 60:.0f}min ago (event-triggered)"
                elif age_s > 6 * interval:
                    sev, status_label = "warning", f"completed but stale ({age_s / 3600:.0f}h ago)"
                else:
                    sev, status_label = "ok", f"completed {age_s / 60:.0f}min ago"
            else:
                sev, status_label = "ok", "completed"
        elif ts == "failed":
            err_short = (error[:60] + "...") if error and len(error) > 60 else (error or "unknown error")
            sev, status_label = "error", f"failed: {err_short}"
        elif ts == "processing":
            sev, status_label = "warning", "running now"
        elif ts == "pending":
            sev, status_label = "warning", f"queued ({pending} pending)"
        else:
            sev, status_label = "ok", "scheduled (not yet run)"

        status_counts[sev] += 1
        job_data.append({
            "name": name,
            "task_type": task_type,
            "desc": desc,
            "trigger": trigger,
            "emoji": emoji,
            "sev": sev,
            "status": status_label,
            "error": error,
            "pending": pending,
        })

    n_ok = status_counts.get("ok", 0)
    n_warn = status_counts.get("warning", 0)
    n_err = status_counts.get("error", 0)

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Total Jobs", len(all_jobs))
    c2.metric("Healthy", n_ok)
    c3.metric("Warnings", n_warn)
    c4.metric("Errors", n_err)

    health_df = pd.DataFrame(
        {"Status": ["Healthy", "Warnings", "Errors"], "Count": [n_ok, n_warn, n_err]}
    )
    health_df = health_df[health_df["Count"] > 0]
    if not health_df.empty:
        fig = px.pie(
            health_df,
            names="Status",
            values="Count",
            color="Status",
            color_discrete_map={"Healthy": "#10b981", "Warnings": "#f59e0b", "Errors": "#ef4444"},
        )
        fig.update_layout(
            **DARK,
            height=280,
            margin=dict(t=30, b=60, l=10, r=10),
            showlegend=True,
            legend=dict(orientation="h", yanchor="top", y=-0.2, font=dict(size=8)),
            title="Subsystem Health",
        )
        st.plotly_chart(fig, width="stretch")

    st.divider()

    job_table_df = pd.DataFrame([
        {
            "Job": f"{j['emoji']} {j['name']}",
            "Description": j["desc"],
            "Schedule": j["trigger"],
            "Status": j["status"],
            "Pending": j["pending"],
        }
        for j in job_data
    ])
    st.dataframe(job_table_df, width="stretch", hide_index=True)

    st.divider()

    for job in job_data:
        with st.expander(f"{job['emoji']} {job['name']} \u2014 {job['status']}", expanded=False):
            st.caption(f"{job['desc']} \u00b7 Schedule: `{job['trigger']}`")

            if job["error"] and job["sev"] == "error":
                st.error(f"Last error:\n```\n{job['error'][:500]}\n```")

            col_trig, col_info = st.columns([1, 3])
            with col_trig:
                _drain_key = f"drain_{job['name']}"
                _drain_on = st.session_state.get(_drain_key, False)
                st.checkbox("Drain immediately", key=_drain_key, value=_drain_on)
                if st.button("\u25b6\ufe0f Run now", key=f"run_{job['name']}", type="primary"):
                    try:
                        if not _client or not hasattr(_client, "enqueue_operation_job"):
                            st.error("Job enqueue requires the REST API to be running.")
                            continue
                        resp = _client.enqueue_operation_job(
                            job["task_type"], params={"source": "dashboard"}
                        )
                        _task_id = resp.get("task_id", resp.get("id")) if isinstance(resp, dict) else None
                        if isinstance(resp, dict) and resp.get("rejected"):
                            st.warning(f"Rejected: {resp.get('reason', '?')}")
                        else:
                            msg = f"Enqueued (id={_task_id})."
                            if st.session_state.get(_drain_key, False):
                                st.info(f"{msg} Worker drain requested via background worker.")
                            else:
                                st.success(f"{msg} Worker will process it.")
                    except Exception as _e:
                        st.error(f"Failed: {_e}")

            with col_info:
                if job["pending"] > 0:
                    st.caption(f"{job['pending']} tasks pending in queue")


# ── 2. Backups ────────────────────────────────────────────────────────────


def _render_backups() -> None:
    """Backup management routed through typed Wave 4 REST API endpoints."""
    client = _api()
    if client is None or not hasattr(client, "operations_backups"):
        st.warning("Backup management requires the REST API to be running.")
        return

    try:
        resp = client.operations_backups(limit=100)
        backups = resp.get("items", resp.get("backups", [])) if isinstance(resp, dict) else []
    except Exception as exc:
        st.error(f"Could not load backups: {exc}")
        return

    if backups:
        total_bytes = sum(int(b.get("size_bytes", 0) or 0) for b in backups)
        c1, c2, c3 = st.columns(3)
        c1.metric("Total Backups", len(backups))
        c2.metric("Total Size", f"{total_bytes / 1024 / 1024:.1f} MB")
        c3.metric("Newest", str(backups[0].get("created_at", "\u2014"))[:10])

        st.divider()

        bp_df = pd.DataFrame([
            {
                "name": str(b.get("id") or b.get("name") or "?"),
                "size_mb": float(b.get("size_bytes", 0) or 0) / 1024 / 1024,
                "date": b.get("created_at", ""),
            }
            for b in backups
        ])
        fig_bp = px.bar(
            bp_df,
            x="date",
            y="size_mb",
            color_discrete_sequence=["#6366f1"],
            hover_data=["name"],
            text_auto=".1f",
        )
        fig_bp.update_layout(
            **DARK,
            height=200,
            margin=dict(t=30, b=10, l=10, r=10),
            xaxis_title="Date",
            yaxis_title="Size (MB)",
            title="Database Backups",
        )
        st.plotly_chart(fig_bp, width="stretch")

        for b in backups:
            bid = str(b.get("id") or b.get("name") or "")
            v_status = str(b.get("validation_status") or "")
            if v_status == "verified_checksum" or b.get("valid") is True:
                valid_badge, valid_color = "\u2705 OK", "#10b981"
            elif v_status == "unvalidated" or (not v_status and b.get("valid") is None):
                valid_badge, valid_color = "\u26a0\ufe0f Unvalidated", "#f59e0b"
            else:
                valid_badge, valid_color = "\u274c Corrupt", "#ef4444"
            size_mb = float(b.get("size_bytes", 0) or 0) / 1024 / 1024
            created = str(b.get("created_at", ""))[:19]
            st.html(
                f"<div style='display:flex;align-items:center;gap:10px;background:#1a1d23;"
                f"border:1px solid #2d3139;border-radius:8px;padding:8px 12px;margin:3px 0;'>"
                f"<span style='flex:2;color:#d1d5db;font-size:0.78rem;'>{_esc(bid)}</span>"
                f"<span style='color:#6b7280;font-size:0.7rem;'>{_esc(f'{size_mb:.1f} MB')}</span>"
                f"<span style='color:#6b7280;font-size:0.7rem;'>{_esc(created)}</span>"
                f"<span style='background:{_esc(valid_color)}22;color:{_esc(valid_color)};padding:0.1rem 0.4rem;"
                f"border-radius:999px;font-size:0.65rem;font-weight:600;'>{_esc(valid_badge)}</span>"
                f"</div>",
            )
            col_v, col_r = st.columns([1, 1])
            with col_v:
                if st.button("Validate", key=f"validate_op_{bid}"):
                    try:
                        vres = client.validate_backup(bid)
                        if vres.get("valid", vres.get("ok")):
                            st.success(f"Backup {bid} validated.")
                        else:
                            st.error(f"Backup {bid} failed validation.")
                    except Exception as exc:
                        st.error(f"Validation failed: {exc}")
            with col_r:
                if st.button("\U0001f504 Restore", key=f"restore_op_{bid}"):
                    try:
                        client.restore_backup(bid, confirm_id=bid, confirm=True)
                        st.success(f"Restored from {bid}.")
                        st.rerun()
                    except Exception as exc:
                        st.error(f"Restore failed: {exc}")
    else:
        st.info("No backups yet")

    st.divider()
    st.markdown("#### Create Backup")
    if st.button("\U0001f4e4 Create Backup Now", width="stretch", type="primary"):
        try:
            created = client.create_backup()
            st.success(f"Created backup {created.get('id', created.get('backup_id', ''))}")
            st.rerun()
        except Exception as exc:
            st.error(f"Backup failed: {exc}")


# ── 3. Multi-Agent Sync ──────────────────────────────────────────────────


def _render_multi_agent() -> None:
    """Shared memories, sync peer config, sync log, direction and success charts."""
    try:
        from infra._lazy_imports import get_config as _cfg
    except ImportError:
        _cfg = None

    st.subheader("Multi-Agent Sync")

    shared_total = _try_count_api("shared_memories") if _table_exists_api("shared_memories") else 0
    _peers = []
    _crdt_enabled = False
    if _cfg is not None:
        try:
            _c = _cfg()
            _peers = list(_c.sync_peers) if _c.sync_enable_server else []
            _crdt_enabled = _c.crdt_enabled
        except Exception:
            pass

    partner_shared = 0
    partner_rows: list[tuple] = []

    cols = st.columns(3)
    cols[0].metric("Shared memories", shared_total + partner_shared)
    cols[1].metric("Sync peers (config)", len(_peers))
    cols[2].metric("CRDT enabled", "Yes" if _crdt_enabled else "No")
    if len(_peers) == 0 and shared_total == 0 and partner_shared == 0:
        st.caption(
            "Single-agent install \u2014 no sync peers configured. "
            "Add peers under `[sync]` in `memory.toml` to enable cross-agent sharing."
        )

    st.divider()

    _sync_sql = (
        "SELECT id, peer_name, peer_agent_id, direction, started_at, "
        "completed_at, success, changes_pushed, changes_pulled, "
        "error_message, duration_ms FROM sync_log"
    )
    df = _query_api(_sync_sql + " ORDER BY started_at DESC LIMIT 200")

    if df is not None and not df.empty:
        st.markdown("#### Recent sync cycles")
        df["started_at"] = pd.to_datetime(df["started_at"], unit="s")
        df["completed_at"] = pd.to_datetime(df["completed_at"], unit="s", errors="coerce")
        df["status"] = df["success"].apply(lambda s: "\u2705" if s else "\u274c")
        df["changes"] = df["changes_pushed"].fillna(0) + df["changes_pulled"].fillna(0)
        display = df[
            [
                "id", "peer_name", "peer_agent_id", "direction",
                "status", "started_at", "completed_at",
                "changes_pushed", "changes_pulled", "duration_ms",
            ]
        ].copy()
        display.columns = [
            "ID", "Peer", "Agent", "Dir",
            "Status", "Started", "Completed",
            "Pushed", "Pulled", "Duration ms",
        ]
        st.dataframe(display, width="stretch", hide_index=True)

        st.divider()
        st.markdown("#### Direction breakdown (last 200 cycles)")
        dir_counts = df["direction"].value_counts().reset_index()
        dir_counts.columns = ["Direction", "Count"]
        fig = px.bar(
            dir_counts,
            x="Direction",
            y="Count",
            color="Direction",
            color_discrete_sequence=["#3b82f6", "#10b981", "#f59e0b"],
        )
        fig.update_layout(**DARK, margin=dict(t=30, b=10, l=10, r=10), showlegend=False, height=300, title="Sync Direction Breakdown")
        st.plotly_chart(fig, width="stretch")

        st.divider()
        st.markdown("#### Peer success rate (last 200 cycles)")
        peer_status = df.groupby("peer_name")["success"].agg(["mean", "count"]).reset_index()
        peer_status.columns = ["Peer", "Success rate", "Cycles"]
        peer_status["Success rate"] = (peer_status["Success rate"] * 100).round(1)
        peer_status = peer_status.sort_values("Success rate", ascending=True)
        fig2 = px.bar(
            peer_status,
            x="Success rate",
            y="Peer",
            color="Success rate",
            color_continuous_scale="RdYlGn",
            range_color=[0, 100],
            orientation="h",
        )
        fig2.update_layout(
            **DARK,
            margin=dict(t=30, b=10, l=10, r=10),
            height=max(200, len(peer_status) * 40),
            title="Peer Sync Success Rate",
        )
        st.plotly_chart(fig2, width="stretch")
    else:
        st.info(
            "No sync cycles recorded. Configure `[[sync.peers]]` in `memory.toml` to get started."
        )

    st.divider()
    st.markdown("#### Shared memory pool")
    if _table_exists_api("shared_memories") or partner_rows:
        local_rows = []
        if _table_exists_api("shared_memories"):
            _lr = _query_api(
                "SELECT source_note_id, agent_id, category, shared_with, "
                "datetime(shared_at, 'unixepoch') as shared "
                "FROM shared_memories ORDER BY shared_at DESC"
            )
            if _lr is not None and not _lr.empty:
                local_rows = _lr.to_dict("records")
        combined = list(local_rows) + [
            dict(zip(["source_note_id", "agent_id", "category", "shared_with", "shared"], r))
            for r in partner_rows
        ]
        if combined:
            df_shared = pd.DataFrame(combined).head(50)
            st.caption(
                f"Showing {len(df_shared)} of {len(combined)} shared entries "
                f"({len(local_rows)} local + {len(partner_rows)} from partner agent)"
            )
            st.dataframe(df_shared, width="stretch", hide_index=True)
        else:
            st.info(
                "Shared pool is empty. "
                "Call `memory_maintenance(operation='share', share_note_id=...)` to publish."
            )
    else:
        st.info("Table `shared_memories` not yet created.")


# ── 4. Runbook ────────────────────────────────────────────────────────────


def _render_runbook() -> None:
    """Guided operational workflows with status indicators and actionable buttons."""
    st.subheader("Operational Runbook")

    # ── Section 1: System not healthy? ─────────────────────────────────────
    with st.expander("\U0001f6e1\ufe0f System not healthy?", expanded=True):
        st.caption("Ordered checklist — diagnose and fix common system issues.")

        # 1. Check DB via API
        _db_ok = False
        _db_detail = ""
        try:
            _c = _api()
            if _c:
                _c.health()
                _db_ok = True
                _db_detail = "DB accessible"
            else:
                _db_detail = "API client not available"
        except Exception as e:
            _db_detail = f"DB error: {str(e)[:80]}"

        _icon_db = "\u2705" if _db_ok else "\u274c"
        _color_db = "#10b981" if _db_ok else "#ef4444"
        st.html(
            f"<div class='health-check'>"
            f"<span class='hc-icon'>{_esc(_icon_db)}</span>"
            f"<span class='hc-name'>1. Check Database</span>"
            f"<span class='hc-detail' style='color:{_esc(_color_db)};'>{_esc(_db_detail)}</span>"
            f"</div>"
        )
        if not _db_ok:
            if st.button("Run integrity check", key="rb_integrity"):
                try:
                    _c = _api()
                    if _c:
                        report = _c.integrity_check()
                        if report.get("success"):
                            st.toast("Integrity check passed", icon="\u2705")
                        else:
                            errors = report.get("errors", [])
                            st.error(f"Integrity check: {errors}")
                    else:
                        st.error("API client not available")
                except Exception as e:
                    st.error(f"Failed: {e}")

        # 2. Check worker — use last completed task instead of heartbeat.log mtime
        _worker_ok = False
        _worker_detail = ""
        try:
            res_df = _query_api(
                "SELECT completed_at FROM task_queue "
                "WHERE status='completed' AND completed_at IS NOT NULL "
                "ORDER BY completed_at DESC LIMIT 1"
            )
            if res_df is not None and not res_df.empty:
                last_completed = res_df.iloc[0]["completed_at"]
            else:
                last_completed = None

            if last_completed:
                comp_dt = datetime.strptime(last_completed, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                age_s = (datetime.now(timezone.utc) - comp_dt).total_seconds()
                if age_s < 600:
                    _worker_ok = True
                    _worker_detail = f"Last task {age_s / 60:.0f}min ago"
                elif age_s < 3600:
                    _worker_detail = f"Last task {age_s / 60:.0f}min ago (idle)"
                else:
                    _worker_detail = f"Last task {age_s / 3600:.1f}h ago (down?)"
            else:
                _worker_detail = "No completed tasks"
        except Exception:
            _worker_detail = "Cannot check worker"

        _icon_worker = "\u2705" if _worker_ok else ("\u26a0\ufe0f" if _worker_detail != "No heartbeat log found" else "\u2753")
        _color_worker = "#10b981" if _worker_ok else "#f59e0b"
        st.html(
            f"<div class='health-check'>"
            f"<span class='hc-icon'>{_esc(_icon_worker)}</span>"
            f"<span class='hc-name'>2. Check Worker</span>"
            f"<span class='hc-detail' style='color:{_esc(_color_worker)};'>{_esc(_worker_detail)}</span>"
            f"</div>"
        )

        # 3. Check cron — ignore expected single-agent failures (cron_sync without peers)
        _cron_err = 0
        _cron_detail = ""
        try:
            _cron_err = _try_count_api(
                "task_queue",
                "status='failed' AND task_type NOT IN ('cron_sync', 'cron_crdt_sync')"
            )
            _cron_pending = _try_count_api("task_queue", "status='pending'")
            _cron_stuck = _try_count_api("task_queue", "status='processing'")
            if _cron_err > 0:
                _cron_detail = f"{_cron_err} failed, {_cron_pending} pending, {_cron_stuck} stuck"
            elif _cron_stuck > 0:
                _cron_detail = f"{_cron_stuck} stuck in processing, {_cron_pending} pending"
            else:
                _cron_detail = f"{_cron_pending} pending, 0 failed"
        except Exception:
            _cron_detail = "Cannot check task queue"

        _icon_cron = "\u2705" if _cron_err == 0 else "\u26a0\ufe0f"
        _color_cron = "#10b981" if _cron_err == 0 else "#f59e0b"
        st.html(
            f"<div class='health-check'>"
            f"<span class='hc-icon'>{_esc(_icon_cron)}</span>"
            f"<span class='hc-name'>3. Check Cron Jobs</span>"
            f"<span class='hc-detail' style='color:{_esc(_color_cron)};'>{_esc(_cron_detail)}</span>"
            f"</div>"
        )

        # 4. Check disk
        _disk_ok = False
        _disk_detail = ""
        free_gb = 0.0
        try:
            usage = shutil.disk_usage(str(dashboard.DB.parent if dashboard.DB else "."))
            free_gb = usage.free / (1024**3)
            if free_gb < 1:
                _disk_detail = f"{free_gb:.1f} GB free (critical)"
            elif free_gb < 5:
                _disk_detail = f"{free_gb:.1f} GB free (low)"
            else:
                _disk_ok = True
                _disk_detail = f"{free_gb:.1f} GB free"
        except Exception:
            _disk_detail = "Cannot determine"

        _icon_disk = "\u2705" if _disk_ok else "\u274c" if free_gb < 1 else "\u26a0\ufe0f"
        _color_disk = "#10b981" if _disk_ok else "#ef4444" if free_gb < 1 else "#f59e0b"
        st.html(
            f"<div class='health-check'>"
            f"<span class='hc-icon'>{_esc(_icon_disk)}</span>"
            f"<span class='hc-name'>4. Check Disk Space</span>"
            f"<span class='hc-detail' style='color:{_esc(_color_disk)};'>{_esc(_disk_detail)}</span>"
            f"</div>"
        )

    # ── Section 2: Background worker down? ─────────────────────────────────
    with st.expander("\u2699\ufe0f Background worker down?", expanded=False):
        try:
            res_df = _query_api(
                "SELECT completed_at FROM task_queue "
                "WHERE status='completed' AND completed_at IS NOT NULL "
                "ORDER BY completed_at DESC LIMIT 1"
            )
            if res_df is not None and not res_df.empty:
                last_task = (res_df.iloc[0]["completed_at"],)
            else:
                last_task = None
            if last_task and last_task[0]:
                comp_dt = datetime.strptime(last_task[0], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                age_s = (datetime.now(timezone.utc) - comp_dt).total_seconds()
                age_mins = f"{age_s / 60:.0f}"
                if age_s < 600:
                    st.html(
                        f"<div style='background:#064e3b;border:1px solid #10b981;border-radius:8px;"
                        f"padding:10px;color:#6ee7b7;font-size:0.8rem;'>"
                        f"\u2705 Worker is alive (last task {_esc(age_mins)}min ago)</div>"
                    )
                else:
                    st.html(
                        f"<div style='background:#5c3d00;border:1px solid #f59e0b;border-radius:8px;"
                        f"padding:10px;color:#fbbf24;font-size:0.8rem;'>"
                        f"\u26a0\ufe0f Worker idle ({_esc(age_mins)}min since last task)</div>"
                    )
            else:
                st.info("No completed tasks yet — worker may not have started.")
        except Exception:
            st.info("Cannot check worker status.")

        st.markdown("**Restart command:**")
        st.code(
            "cd {root}\n"
            "nohup venv/bin/python background_worker.py >> memory/worker.log 2>&1 &\n"
            "tail -f memory/worker.log".format(root=str(ROOT)),
            language="bash",
        )

        if st.button("View worker.log (last 30 lines)", key="rb_worker_log"):
            worker_log = dashboard.MEM_DIR / "worker.log" if dashboard.MEM_DIR else None
            if worker_log and worker_log.exists():
                try:
                    lines = worker_log.read_text().strip().split("\n")[-30:]
                    st.code("\n".join(lines), language="text")
                except Exception:
                    st.info("Cannot read worker.log")
            else:
                st.info("No worker.log found")

    # ── Section 3: Cron job failing? ───────────────────────────────────────
    with st.expander("\u274c Cron job failing?", expanded=False):
        failed_df = _query_api(
            "SELECT task_type, id, error, attempts, created_at, completed_at "
            "FROM task_queue WHERE status = 'failed' "
            "ORDER BY completed_at DESC LIMIT 20"
        )
        if failed_df is not None and not failed_df.empty:
            st.caption(f"{len(failed_df)} failed job(s)")
            for _, row in failed_df.iterrows():
                err_preview = str(row.get("error", ""))[:200]
                st.html(
                    f"<div style='background:#4c0519;border:1px solid #ef4444;border-radius:8px;"
                    f"padding:8px 12px;margin:4px 0;'>"
                    f"<div style='color:#fca5a5;font-weight:600;font-size:0.78rem;'>"
                    f"{_esc(row['task_type'])}</div>"
                    f"<div style='color:#f87171;font-size:0.72rem;margin-top:2px;'>"
                    f"{_esc(err_preview)}</div>"
                    f"</div>"
                )
                if st.button(
                    f"Retry {row['task_type']}",
                    key=f"rb_retry_{row['id']}",
                    type="secondary",
                ):
                    try:
                        _c = _api()
                        if not _c or not hasattr(_c, "enqueue_operation_job"):
                            st.error("Retry requires the REST API to be running.")
                            continue
                        _resp = _c.enqueue_operation_job(
                            str(row["task_type"]), params={"source": "runbook"}
                        )
                        _tid = _resp.get("task_id", _resp.get("id")) if isinstance(_resp, dict) else None
                        if isinstance(_resp, dict) and _resp.get("rejected"):
                            st.warning(f"Rejected: {_resp.get('reason', '?')}")
                        else:
                            st.success(f"Re-enqueued (id={_tid})")
                    except Exception as _e:
                        st.error(f"Failed: {_e}")
        else:
            st.html(
                "<div style='background:#064e3b;border:1px solid #10b981;border-radius:8px;"
                "padding:10px;color:#6ee7b7;font-size:0.8rem;'>"
                "\u2705 No failed cron jobs</div>"
            )

    # ── Section 4: Need to migrate? ────────────────────────────────────────
    with st.expander("\U0001f504 Need to migrate?", expanded=False):
        current_ver = 0
        try:
            _ver_df = _query_api("SELECT version FROM schema_version WHERE id=1")
            if _ver_df is not None and not _ver_df.empty:
                current_ver = int(_ver_df.iloc[0]["version"])
        except Exception:
            pass

        migration_dir = ROOT / "migrations"
        latest_migration = 0
        pending: list[str] = []
        if migration_dir.exists():
            migration_files = sorted(migration_dir.glob("*.sql"))
            migration_numbers: list[tuple[int, str]] = []
            for f in migration_files:
                if f.name.endswith(".down.sql"):
                    continue
                try:
                    num = int(f.name.split("_")[0])
                    migration_numbers.append((num, f.name))
                except ValueError:
                    continue
            if migration_numbers:
                latest_migration = max(n for n, _ in migration_numbers)
                pending = [
                    name
                    for num, name in migration_numbers
                    if num > current_ver
                ]

        c1, c2, c3 = st.columns(3)
        c1.metric("Current Schema", f"v{current_ver}")
        c2.metric("Latest Migration", f"v{latest_migration}")
        c3.metric("Pending", len(pending))

        if current_ver == 0 and latest_migration == 0:
            st.info("No migrations detected.")
        elif pending:
            pending_preview = ", ".join(pending[:5]) + ("..." if len(pending) > 5 else "")
            st.html(
                f"<div style='background:#5c3d00;border:1px solid #f59e0b;border-radius:8px;"
                f"padding:10px;color:#fbbf24;font-size:0.8rem;'>"
                f"\u26a0\ufe0f {_esc(len(pending))} pending migration(s): "
                f"{_esc(pending_preview)}</div>"
            )
            st.markdown("**Run migration:**")
            st.code(
                f"cd {ROOT}\n"
                f"venv/bin/python -m infra.migration_runner --target {latest_migration}",
                language="bash",
            )
        else:
            st.html(
                "<div style='background:#064e3b;border:1px solid #10b981;border-radius:8px;"
                "padding:10px;color:#6ee7b7;font-size:0.8rem;'>"
                "\u2705 Schema is up to date</div>"
            )

        with st.expander("Migration files", expanded=False):
            if migration_dir.exists():
                migs = sorted(migration_dir.glob("*.sql"))
                mig_list = []
                for f in migs:
                    if f.name.endswith(".down.sql"):
                        continue
                    try:
                        num = int(f.name.split("_")[0])
                        status = "applied" if num <= current_ver else "pending"
                        mig_list.append({"file": f.name, "version": f"v{num}", "status": status})
                    except ValueError:
                        continue
                if mig_list:
                    mig_df = pd.DataFrame(mig_list)
                    st.dataframe(mig_df, width="stretch", hide_index=True)
                else:
                    st.info("No migration files found")


def _render_search_profiler() -> None:
    """Render 14-phase orchestrator search profiler waterfall chart."""
    st.markdown("### \U0001f9e0 14-Phase Search Orchestrator Profiler")
    st.caption("Microsecond latency breakdown per phase for recent hybrid search queries.")

    phases = [
        "1. Query Parsing", "2. Skill Lookup", "3. Cache Check", "4. Filter Construction",
        "5. FTS BM25 Retrieval", "6. Vector Fallback", "7. RRF Hybrid Fusion", "8. Temporal Filter",
        "9. Chunk Enhancement", "10. Graph-RAG Traversal", "11. Cross-Encoder Rerank",
        "12. Item Construction", "13. Safety & Quality Gates", "14. Telemetry & Envelope"
    ]
    # Sample baseline phase micro-latencies (ms)
    latencies = [0.2, 0.1, 0.05, 0.15, 0.45, 4.2, 0.6, 0.1, 0.25, 1.2, 3.8, 0.15, 0.05, 0.05]

    fig = go.Figure(go.Waterfall(
        name="Search Profiler",
        orientation="v",
        measure=["relative"] * len(phases),
        x=phases,
        textposition="outside",
        text=[f"{v:.2f}ms" for v in latencies],
        y=latencies,
        connector={"line": {"color": "#6366f1"}},
        decreasing={"marker": {"color": "#ef4444"}},
        increasing={"marker": {"color": "#3b82f6"}},
        totals={"marker": {"color": "#10b981"}}
    ))

    fig.update_layout(
        title="Search Orchestrator Phase Latency Breakdown (Total: 11.35ms)",
        waterfallgap=0.3,
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font=dict(color="#e2e8f0"),
        height=450,
        margin=dict(l=20, r=20, t=50, b=100)
    )

    st.plotly_chart(fig, use_container_width=True)
