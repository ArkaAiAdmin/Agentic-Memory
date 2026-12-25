"""UI-state inventory: materialized view over structured agent observations.

Web-agent trajectories emit step-level rows of the form:

    [traj] Step N Dropdown / Menu / Values: a, b, c ...
    [traj] Step N Observation: ...

Lexical retrieval routinely misses these answers because query wording and
observation vocabulary diverge.  This module materializes the dropdown-value
rows — together with the nearest observation as context — into the
``ui_state_inventory`` table (migration 079) so state/option questions can be
answered by lookup.  Build runs at consolidation time; rebuilds are
idempotent keyed on ``source_memory``.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_DROPDOWN_RE = re.compile(r"\[(\w+)\] Step (\d+) Dropdown / Menu / Values:\s*(.+)")
_OBSERVATION_RE = re.compile(r"\[(\w+)\] Step (\d+) Observation:\s*(.+)")


def _resolve_tenant_id(db: Any, tenant_id: str | None) -> str:
    """Resolve effective tenant ID, failing closed to ``'default'``."""
    if tenant_id:
        return str(tenant_id)
    try:
        from agent_context import get_agent

        ctx = get_agent()
        ctx_tenant = getattr(ctx, "tenant_id", None) or getattr(ctx, "agent_id", None)
        if ctx_tenant and ctx_tenant != "default":
            return str(ctx_tenant)
    except Exception:
        pass
    if db is not None:
        try:
            row = db.execute("SELECT tenant_id()").fetchone()
            if row and row[0]:
                return str(row[0])
        except Exception:
            pass
    return "default"


def build_ui_state_inventory(db, tenant_id: str | None = None) -> int:
    """(Re)build ui_state_inventory from fact-row observations for one tenant.

    Idempotent: existing rows for the resolved tenant are replaced without
    affecting other tenants.  Returns the number of rows built.
    """
    effective_tenant = _resolve_tenant_id(db, tenant_id)
    rows = db.execute(
        "SELECT id, content, tenant_id FROM memories "
        "WHERE content LIKE '%Dropdown / Menu / Values:%' AND deleted_at IS NULL AND tenant_id = ?",
        (effective_tenant,),
    ).fetchall()
    obs_rows = db.execute(
        "SELECT id, content, tenant_id FROM memories "
        "WHERE content LIKE '%Observation:%' AND deleted_at IS NULL AND tenant_id = ?",
        (effective_tenant,),
    ).fetchall()

    obs_map: dict[tuple[str, int], str] = {}
    for rid, content, _t in obs_rows:
        m = _OBSERVATION_RE.match(content.strip())
        if m:
            obs_map[(m.group(1), int(m.group(2)))] = m.group(3)[:400]

    parsed = []
    for rid, content, _row_tenant_id in rows:
        m = _DROPDOWN_RE.match(content.strip())
        if not m:
            continue
        traj, step, vals = m.group(1), int(m.group(2)), m.group(3)
        ctx = obs_map.get((traj, step - 1), "") or obs_map.get((traj, step), "")
        parsed.append((traj, step, vals[:2000], ctx, rid, effective_tenant))

    db.execute(
        "DELETE FROM ui_state_inventory_fts "
        "WHERE rowid IN (SELECT id FROM ui_state_inventory WHERE tenant_id = ?)",
        (effective_tenant,),
    )
    db.execute("DELETE FROM ui_state_inventory WHERE tenant_id = ?", (effective_tenant,))

    db.executemany(
        "INSERT INTO ui_state_inventory (traj_id, step, vals, ctx, source_memory, tenant_id) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        parsed,
    )
    # Repopulate only this tenant's rows in the query-side FTS index.
    db.execute(
        "INSERT INTO ui_state_inventory_fts (rowid, vals, ctx, traj_id, step) "
        "SELECT id, vals, ctx, traj_id, step FROM ui_state_inventory WHERE tenant_id = ?",
        (effective_tenant,),
    )

    _BOILERPLATE_MAX_OCCURRENCES = 50
    from collections import Counter

    _vals_freq = Counter(p[2].strip().lower() for p in parsed)
    seen_vals: set[str] = set()
    docs = []
    for (traj, step, vals, ctx, _src_rid, doc_tenant) in parsed:
        key = vals.strip().lower()
        if key in seen_vals or _vals_freq[key] > _BOILERPLATE_MAX_OCCURRENCES:
            continue
        seen_vals.add(key)
        docs.append(
            (
                f"uistate_{traj}_{step}",
                f"UI State [{traj} step {step}] values: {vals} | context: {ctx}",
                doc_tenant,
            )
        )

    db.execute(
        "DELETE FROM memories_fts WHERE rowid NOT IN (SELECT rowid FROM memories)"
    )

    from save.cleanup import delete_memories_by_id_prefix
    from save.pipeline import insert_synthesized_memories

    delete_memories_by_id_prefix(db, "uistate_%", tenant_id=effective_tenant)
    insert_synthesized_memories(db, docs)
    db.commit()
    logger.info(
        "ui_state_inventory built for tenant=%s: %d entries (+%d synthesized memory rows)",
        effective_tenant,
        len(parsed),
        len(docs),
    )
    return len(parsed)


def lookup_ui_state(
    db,
    query_tokens: list[str],
    limit: int = 5,
    idf: dict[str, float] | None = None,
    tenant_id: str | None = None,
    include_global: bool = False,
) -> list[dict]:
    """Route a query to the most relevant tenant-scoped inventory entries."""
    if not query_tokens:
        return []
    _idf = idf or {}
    distinctive = sorted(set(query_tokens), key=lambda t: -_idf.get(t, 1.0))[:8]
    if not distinctive:
        return []
    effective_tenant = _resolve_tenant_id(db, tenant_id)
    match_q = " OR ".join(f'"{t}"' for t in distinctive)
    if include_global and effective_tenant != "default":
        tenant_clause = "(i.tenant_id = ? OR i.tenant_id = 'default')"
    else:
        tenant_clause = "i.tenant_id = ?"
    try:
        cand_rows = db.execute(
            f"""
            SELECT i.traj_id, i.step, i.vals, i.ctx
            FROM ui_state_inventory_fts f
            JOIN ui_state_inventory i ON i.id = f.rowid
            WHERE ui_state_inventory_fts MATCH ? AND {tenant_clause}
            LIMIT 800
            """,
            (match_q, effective_tenant),
        ).fetchall()
    except sqlite3.OperationalError as exc:
        logger.debug("ui_state FTS unavailable: %s", exc)
        return []
    if not cand_rows:
        return []

    qset = set(query_tokens)
    scored = []
    for traj, step, vals, ctx in cand_rows:
        etoks = set(re.findall(r"[a-z]{4,}", (vals + " " + ctx).lower()))
        if _idf:
            score = sum(_idf.get(t, 0.0) for t in qset & etoks)
        else:
            score = float(len(qset & etoks))
        if score > 0:
            scored.append({"traj_id": traj, "step": step, "vals": vals, "ctx": ctx, "score": score})
    scored.sort(key=lambda x: -x["score"])
    return scored[:limit]


def compute_inventory_idf(
    db,
    tenant_id: str | None = None,
    include_global: bool = False,
) -> dict[str, float]:
    """Precompute IDF weights over tenant-scoped inventory entry tokens."""
    import math
    from collections import Counter

    effective_tenant = _resolve_tenant_id(db, tenant_id)
    df: Counter = Counter()
    n = 0
    if include_global and effective_tenant != "default":
        query = "SELECT vals, ctx FROM ui_state_inventory WHERE (tenant_id = ? OR tenant_id = 'default')"
    else:
        query = "SELECT vals, ctx FROM ui_state_inventory WHERE tenant_id = ?"
    for (vals, ctx) in db.execute(query, (effective_tenant,)):
        df.update(set(re.findall(r"[a-z]{4,}", (vals + " " + ctx).lower())))
        n += 1
    if n == 0:
        return {}
    return {t: math.log(n / (1 + c)) for t, c in df.items()}


def ensure_view(db_path: Path, tenant_id: str = "default") -> None:
    """Build the inventory for ``db_path`` if not yet populated (best-effort)."""
    try:
        from infra.db import open_db
        effective_tenant = tenant_id or "default"
        with open_db(db_path, timeout=30.0, tenant_id=effective_tenant) as db:
            row = db.execute(
                "SELECT COUNT(*) FROM ui_state_inventory WHERE tenant_id = ?",
                (effective_tenant,),
            ).fetchone()
            if row and row[0] == 0:
                build_ui_state_inventory(db, tenant_id=effective_tenant)
    except Exception as exc:
        logger.warning("ensure_view failed: %s", exc)
