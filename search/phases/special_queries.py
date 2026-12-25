"""Special query modes extracted from ``search/orchestrator.py`` (SIMP-009).

Houses the three self-contained analytical retrieval modes
(``_counting_phase``, ``_temporal_compare``, ``_conjoint_entity_phase``)
plus the typed ``SearchState`` dataclass shared across pipeline phases.
Read-only: zero SQL writes.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Optional

from infra.db import AnyConnection

logger = logging.getLogger(__name__)


@dataclass
class SearchState:
    """Typed mutable state threaded across search orchestrator phases."""

    query: str
    effective_query: str
    limit: int = 10
    include_global: bool = True
    tenant_id: str = "default"
    scope: Optional[str] = None
    category: Optional[str] = None
    fts_results: list[dict[str, Any]] = field(default_factory=list)
    vec_results: list[dict[str, Any]] = field(default_factory=list)
    kg_results: list[dict[str, Any]] = field(default_factory=list)
    fused_results: list[dict[str, Any]] = field(default_factory=list)
    phase_timings: dict[str, float] = field(default_factory=dict)
    early_return: Optional[dict[str, Any]] = None


def _counting_phase(
    db: AnyConnection,
    results: list,
    query: str,
    limit: int,
    repo_filter: str = "",
    tenant_id: str | None = None,
    project: str | None = None,
    include_global: bool = False,
) -> list:
    """Counting phase: for 'how many times/how often/how many distinct' queries,
    count distinct values across matching sessions and return both the aggregate
    count and matching provenance notes.
    """
    import json as _json
    import re as _re

    _COUNT_PATTERNS = [
        r"how\s+many\s+(?:distinct|different)?\s*values",
        r"how\s+many\s+distinct",
        r"how\s+many\s+(?:updates|changes|transitions|switches)",
        r"how\s+(?:many\s+times|often)\s+.*?\b(?:change|changed|update|updated|switch|switched|transition|modified)\b",
        r"number\s+of\s+times\s+.*?\b(?:change|changed|update|updated|switch|switched|transition|modified)\b",
    ]
    is_count = any(_re.search(p, query, _re.IGNORECASE) for p in _COUNT_PATTERNS)
    if not is_count:
        return results

    # Stopwords specific to counting questions (auxiliary verbs, question frames, pronouns, and action verbs)
    _STOP = {
        "the", "a", "an", "is", "are", "was", "were", "how", "many",
        "times", "often", "has", "been", "updated", "changed", "modified",
        "distinct", "different", "values", "value", "had", "have", "what",
        "does", "did", "do", "doing", "done", "count", "number", "total", "of", "for", "each",
        "since", "beginning", "ever", "in", "history", "all", "switch", "switched",
        "see", "sees", "saw", "seen", "seeing", "meet", "meets", "met", "meeting",
        "play", "plays", "played", "playing", "go", "goes", "went", "gone", "going",
        "get", "gets", "got", "getting", "gotten", "make", "makes", "made", "making",
        "take", "takes", "took", "taken", "taking", "visit", "visits", "visited", "visiting",
        "attend", "attends", "attended", "attending", "talk", "talks", "talked", "talking",
        "work", "works", "worked", "working", "live", "lives", "lived", "living",
        "buy", "buys", "bought", "buying", "spend", "spends", "spent", "spending",
        "with", "and", "or", "to", "my", "your", "his", "her", "their", "our", "me", "you", "them", "us",
        "up", "down", "out", "on", "off", "over", "under", "from", "about", "into", "around", "through", "after", "before", "between", "by", "at",
    }
    keywords = [
        w.lower() for w in _re.findall(r"[a-z0-9_\-\$]{2,}", query.lower())
        if w.lower() not in _STOP
    ]

    if not keywords:
        return results

    # Build search phrases: try full multi-word phrase first, then bigrams, then individual terms
    search_phrases = []
    if len(keywords) >= 2:
        search_phrases.append(" ".join(keywords))
        search_phrases.append(" ".join(keywords[:2]))
    search_phrases.extend(keywords[:3])

    for target in search_phrases:
        # Structured KG State Ledger check first (Option B; skip when project-scoped since ledger has no project filter)
        if not project:
            try:
                from search.temporal_facts import query_state_count_from_ledger
                ledger_state = query_state_count_from_ledger(db, target, tenant_id=tenant_id or "default")
                if ledger_state and ledger_state["count"] > 0:
                    count = ledger_state["count"]
                    sorted_vals = ", ".join(ledger_state["values"])
                    count_content = (
                        f"The {target} has had {count} distinct values in history: {sorted_vals}. "
                        f"Total distinct count: {count}."
                    )
                    synthetic = (
                        f"count_{target}",
                        count_content,
                        "eval://aggregate",
                        "[]",
                        "",
                        0, 1.0, 1.0, 5, 0, None, "{}", None,
                    )
                    new_results: list[tuple] = [synthetic]
                    existing_ids = {synthetic[0]}
                    effective_tenant = tenant_id or "default"
                    if include_global and effective_tenant != "default":
                        t_sql = "(tenant_id = ? OR tenant_id = 'default')"
                    else:
                        t_sql = "tenant_id = ?"
                    for mem_id in ledger_state.get("source_memories", []):
                        m_row = db.execute(
                            "SELECT id, content, source_file, tags, created_at, observed_at, metadata "
                            f"FROM memories WHERE id = ? AND {t_sql}",
                            (mem_id, effective_tenant),
                        ).fetchone()
                        if m_row and m_row[0] not in existing_ids:
                            existing_ids.add(m_row[0])
                            new_results.append((
                                m_row[0], m_row[1], m_row[2], m_row[3], m_row[4], 0, 0.8,
                                1.0, 3, 0, None, (m_row[6] or "{}") if len(m_row) > 6 else "{}", None,
                            ))
                    for r in results:
                        if r[0] not in existing_ids:
                            existing_ids.add(r[0])
                            new_results.append(r)
                    return new_results[:limit]
            except Exception as exc:
                logger.debug("counting ledger lookup failed: %s", exc)

        safe_target = target.replace('"', '""')
        try:
            effective_tenant = tenant_id or "default"
            if include_global and effective_tenant != "default":
                clause = " AND (m.tenant_id = ? OR m.tenant_id = 'default')"
            else:
                clause = " AND m.tenant_id = ?"
            params_list: list[Any] = [f'"{safe_target}"', effective_tenant]
            if project:
                clause += " AND m.metadata IS NOT NULL AND json_valid(m.metadata) AND json_extract(m.metadata, '$.project') = ?"
                params_list.append(project)
            # Query all sessions matching the target
            rows = db.execute(
                "SELECT m.id, m.content, m.source_file, m.tags, m.created_at, m.observed_at, m.metadata "
                "FROM memories_fts fts "
                "JOIN memories m ON m.rowid = fts.rowid "
                f"WHERE memories_fts MATCH ? AND m.deleted_at IS NULL{clause} "
                "AND m.category = 'sessions' "
                "ORDER BY m.observed_at ASC",
                tuple(params_list),
            ).fetchall()

            if not rows:
                continue

            values = set()
            val_rows = []
            for row in rows:
                content = row[1] or ""
                summary_line = content.split("\n\n")[0]

                p_multi = rf"\b{_re.escape(target)}\s+(?:is|was|became|changed\s+to|updated\s+to|set\s+to)\s+(?:now\s+)?([^\n.;,]+)"
                p_single = rf"\b([a-z0-9_\-\$]+)\s+{_re.escape(target)}\s+(?:is|was|became|changed\s+to|updated\s+to|set\s+to)\s+(?:now\s+)?([^\n.;,]+)"

                extracted = False
                if " " in target:
                    for m in _re.finditer(p_multi, summary_line, _re.IGNORECASE):
                        val = m.group(1).strip().strip(".'\"")
                        val = _re.split(r'\s+(?:will|blockers|also|good|ready|this|and|but|addition|additional|next|standup|meeting|recap|eod|end)\b', val, flags=_re.IGNORECASE)[0].strip()
                        if val and len(val) > 1:
                            values.add(val.lower())
                            extracted = True
                            break
                else:
                    for m in _re.finditer(p_single, summary_line, _re.IGNORECASE):
                        prefix_word = m.group(1).lower()
                        if prefix_word in {"gift", "travel", "holiday", "birthday", "side", "furniture", "reading"}:
                            continue
                        val = m.group(2).strip().strip(".'\"")
                        val = _re.split(r'\s+(?:will|blockers|also|good|ready|this|and|but|addition|additional|next|standup|meeting|recap|eod|end)\b', val, flags=_re.IGNORECASE)[0].strip()
                        if val and len(val) > 1:
                            values.add(val.lower())
                            extracted = True
                            break
                    if not extracted:
                        for m in _re.finditer(p_multi, summary_line, _re.IGNORECASE):
                            val = m.group(1).strip().strip(".'\"")
                            val = _re.split(r'\s+(?:will|blockers|also|good|ready|this|and|but|addition|additional|next|standup|meeting|recap|eod|end)\b', val, flags=_re.IGNORECASE)[0].strip()
                            if val and len(val) > 1:
                                values.add(val.lower())
                                extracted = True
                                break

                if extracted:
                    val_rows.append(row)

            if values:
                count = len(values)
                sorted_vals = ", ".join(sorted(values))
                count_content = (
                    f"The {target} has had {count} distinct values in history: {sorted_vals}. "
                    f"Total distinct count: {count}."
                )
                synthetic = (
                    f"count_{target}",
                    count_content,
                    "eval://aggregate",
                    "[]",
                    rows[-1][4] if rows else "",
                    0,  # rank
                    1.0,  # final_score (highest priority)
                    1.0,  # fitness
                    5,    # importance
                    0,    # pinned
                    None, # last_accessed
                    _json.dumps({"project": project}) if project else "{}", # metadata
                    None, # supersedes
                )
                count_results: list[tuple] = [synthetic]
                existing_ids = {synthetic[0]}
                for r in val_rows:
                    if r[0] not in existing_ids:
                        existing_ids.add(r[0])
                        count_results.append((
                            r[0], r[1], r[2], r[3], r[4], 0, 0.8,
                            1.0, 3, 0, None, (r[6] or "{}") if len(r) > 6 else "{}", None,
                        ))
                for r in results:
                    if r[0] not in existing_ids:
                        existing_ids.add(r[0])
                        count_results.append(r)
                return count_results[:limit]
        except Exception as exc:
            logger.debug("counting_phase target %s error: %s", target, exc)
            continue

    return results


def _extract_query_date_range(query: str) -> tuple[str | None, str | None]:
    """Extract chronological date range (start, end) in ISO-8601 format from natural language query."""
    import re as _re
    from datetime import datetime, timezone

    def _parse_d(d_str: str) -> str | None:
        d_str = d_str.strip().rstrip(",")
        for fmt in ("%Y-%m-%d", "%B %d %Y", "%B %d, %Y", "%b %d %Y", "%b %d, %Y", "%m/%d/%Y", "%d/%m/%Y"):
            try:
                dt = datetime.strptime(d_str, fmt).replace(tzinfo=timezone.utc)
                return dt.isoformat()
            except ValueError:
                pass
        return None

    # 1. ISO format: 2024-08-01 to 2024-10-22
    m1 = _re.search(r"(\d{4}-\d{2}-\d{2})\s+(?:to|until|through|and|-)\s+(\d{4}-\d{2}-\d{2})", query, _re.IGNORECASE)
    if m1:
        d1 = _parse_d(m1.group(1))
        d2 = _parse_d(m1.group(2))
        if d1 and d2:
            return (d1, d2)

    # 2. Textual format: April 8, 2023 to April 25, 2023
    m2 = _re.search(r"(?:from|between)?\s*([A-Za-z]+\s+\d{1,2},?\s+\d{4})\s+(?:to|until|through|and|-)\s+([A-Za-z]+\s+\d{1,2},?\s+\d{4})", query, _re.IGNORECASE)
    if m2:
        d1 = _parse_d(m2.group(1))
        d2 = _parse_d(m2.group(2))
        if d1 and d2:
            return (d1, d2)

    return (None, None)


def _temporal_compare(
    db: AnyConnection,
    results: list,
    query: str,
    limit: int,
    repo_filter: str = "",
    as_of: float | str | None = None,
    tenant_id: str | None = None,
    project: str | None = None,
    include_global: bool = False,
) -> list:
    """Phase 10.5: Temporal comparison for ordering, recency, and conflicting queries.

    For queries like "Which changed first: X or Y?", "Which was changed most recently: A, B, C?",
    "Has X changed since the beginning? What is it now?", or bounded date-range summaries,
    find matching sessions, compare timestamps, and prioritize the winning/stratified sessions.
    """
    from search.config import get_search_config
    _temporal_compare_boost_cached = get_search_config().temporal_compare_boost
    import re as _re
    from datetime import datetime, timezone, timedelta

    # Relative past date anchor check (e.g. "What did I buy 10 days ago?", "milestone 4 weeks ago")
    if as_of is not None:
        as_of_dt = None
        try:
            if isinstance(as_of, (int, float)):
                as_of_dt = datetime.fromtimestamp(as_of, tz=timezone.utc)
            elif isinstance(as_of, str):
                as_of_dt = datetime.fromisoformat(as_of.replace("Z", "+00:00"))
        except Exception:
            pass

        if as_of_dt:
            m_num_days = _re.search(r"(\d+)\s+days?\s+ago", query, _re.I)
            m_num_weeks = _re.search(r"(\d+)\s+weeks?\s+ago", query, _re.I)
            m_num_months = _re.search(r"(\d+)\s+months?\s+ago", query, _re.I)
            target_dt = None
            tolerance = 2

            if m_num_days:
                target_dt = as_of_dt - timedelta(days=int(m_num_days.group(1)))
                tolerance = 2
            elif m_num_weeks:
                target_dt = as_of_dt - timedelta(days=int(m_num_weeks.group(1)) * 7)
                tolerance = 3
            elif m_num_months:
                target_dt = as_of_dt - timedelta(days=int(m_num_months.group(1)) * 30)
                tolerance = 8
            else:
                word_to_num = {"a": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "couple of": 2, "couple": 2}
                for word, n in word_to_num.items():
                    if f"{word} months ago" in query.lower() or f"{word} month ago" in query.lower():
                        target_dt = as_of_dt - timedelta(days=n * 30)
                        tolerance = 8
                        break
                    if f"{word} weeks ago" in query.lower() or f"{word} week ago" in query.lower():
                        target_dt = as_of_dt - timedelta(days=n * 7)
                        tolerance = 3
                        break
                    if f"{word} days ago" in query.lower() or f"{word} day ago" in query.lower():
                        target_dt = as_of_dt - timedelta(days=n)
                        tolerance = 2
                        break

            if target_dt:
                d_start = (target_dt - timedelta(days=tolerance)).strftime("%Y-%m-%d")
                d_end = (target_dt + timedelta(days=tolerance)).strftime("%Y-%m-%d")
                effective_tenant = tenant_id or "default"
                sql_params: list[Any] = [d_start, d_end, effective_tenant]
                if include_global and effective_tenant != "default":
                    tenant_clause = "AND (m.tenant_id = ? OR m.tenant_id = 'default') "
                else:
                    tenant_clause = "AND m.tenant_id = ? "
                project_clause = ""
                if project:
                    project_clause = "AND m.metadata IS NOT NULL AND json_valid(m.metadata) AND json_extract(m.metadata, '$.project') = ? "
                    sql_params.append(project)

                try:
                    time_rows = db.execute(
                        f"SELECT m.id, m.content, m.source_file, m.tags, m.created_at, m.observed_at, m.metadata "
                        f"FROM memories m "
                        f"WHERE m.deleted_at IS NULL AND m.category = 'sessions' "
                        f"AND DATE(m.created_at) BETWEEN ? AND ? {tenant_clause}{project_clause}"
                        f"ORDER BY m.created_at DESC LIMIT 10",
                        tuple(sql_params),
                    ).fetchall()
                    if time_rows:
                        new_res = []
                        for tr in time_rows:
                            new_res.append((
                                tr[0], tr[1], tr[2], tr[3], tr[4],
                                0, 1.0, 1.0, 5, 0, None, (tr[6] or "{}") if len(tr) > 6 else "{}", None,
                            ))
                        for r in results:
                            if not any(r[0] == nr[0] for nr in new_res):
                                new_res.append(r)
                        return new_res[:limit]
                except Exception as exc:
                    logger.debug("temporal relative-date lookup failed: %s", exc)

    # Detect temporal comparison / ordering / recency patterns
    _TC_ORDERING_PATTERNS = [
        r"which\s+(?:was\s+)?(changed|updated|modified)\s+(first|last|earliest|most\s+recent|most\s+recently|latest)",
        r"which\s+was\s+changed\s+most\s+recently",
        r"in\s+what\s+order",
        r"before\s+or\s+after",
        r"list\s+(?:the\s+)?order",
        r"walk\s+me\s+through\s+(?:the\s+)?order",
        r"order\s+in\s+which",
        r"in\s+order",
    ]
    _TC_RECENCY_PATTERNS = [
        r"has\s+.*\s+(changed|updated)\s+since",
        r"what\s+is\s+(?:the\s+)?.*\s+now",
        r"what\s+was\s+.*\s+when\s+",
        r"what\s+was\s+.*\s+(before|after)\s+",
        r"most\s+recently",
        r"latest\s+.*",
        r"is\s+the\s+current\s+",
        r"\b(currently|right\s+now|these\s+days|at\s+the\s+moment|presently)\b",
        r"what\s+.*\s+(?:doing|listening|using|going|wearing|reading|eating|working|learning|watching)",
        r"where\s+is\s+(?:the\s+)?next\s+",
        r"when\s+is\s+(?:the\s+)?.*\s+(?:scheduled|happening|taking\s+place)",
        r"when\s+(?:was|is|did)\s+.*\s+(?:last\s+updated|last\s+changed|updated|changed)",
        r"changed\s+several\s+times",
        r"current\s+value",
        r"summarize\s+.*from\s+",
        r"summary\s+of\s+.*from\s+",
        r"progress\s+.*from\s+",
        r"evolved\s+from\s+",
        r"have\s+i\s+.*before",
        r"have\s+i\s+ever\s+",
        r"did\s+i\s+ever\s+",
        r"has\s+.*ever\s+",
    ]

    is_ordering = any(_re.search(p, query, _re.IGNORECASE) for p in _TC_ORDERING_PATTERNS)
    is_recency = any(_re.search(p, query, _re.IGNORECASE) for p in _TC_RECENCY_PATTERNS)

    if not (is_ordering or is_recency):
        return results

    _STOP = {
        "the", "a", "an", "is", "are", "was", "were", "which", "what",
        "when", "how", "changed", "first", "last", "before", "after",
        "or", "and", "in", "order", "most", "recently", "updated",
        "modified", "since", "beginning", "if", "so", "now", "it", "to",
        "has", "been", "earliest", "latest", "doing", "listening", "using",
        "going", "wearing", "reading", "eating", "working", "learning",
        "watching", "currently", "right", "these", "days", "at", "moment",
        "presently", "where", "next", "scheduled", "for", "current", "value",
        "several", "times", "ever", "before", "have", "did", "list", "walk",
        "through", "different", "aspects", "mention", "only", "items",
    }

    # 1. Ordering queries with multiple candidate entities
    if is_ordering:
        candidate_phrases = []
        colon_match = _re.search(r":\s*(?:the\s+)?(.*)", query, _re.IGNORECASE)
        if colon_match:
            raw_candidates = colon_match.group(1).rstrip("?.,")
            parts = _re.split(r",\s*|\s+or\s+|\s+and\s+", raw_candidates)
            candidate_phrases = [
                _re.sub(r"^(?:the|a|an)\s+", "", p.strip(), flags=_re.IGNORECASE).lower()
                for p in parts if p.strip()
            ]

        if not candidate_phrases:
            raw_kw = [
                w.lower() for w in _re.findall(r"[a-z0-9_\-\$]{3,}", query.lower())
                if w.lower() not in _STOP
            ]
            candidate_phrases = raw_kw[:5]

        candidate_records = []
        for cand in candidate_phrases:
            if not cand or cand in _STOP:
                continue
            safe_cand = cand.replace('"', '""')
            try:
                effective_tenant = tenant_id or "default"
                if include_global and effective_tenant != "default":
                    clause = " AND (m.tenant_id = ? OR m.tenant_id = 'default')"
                else:
                    clause = " AND m.tenant_id = ?"
                ord_params: list[Any] = [f'"{safe_cand}"', effective_tenant]
                if project:
                    clause += " AND m.metadata IS NOT NULL AND json_valid(m.metadata) AND json_extract(m.metadata, '$.project') = ?"
                    ord_params.append(project)
                rows = db.execute(
                    "SELECT m.id, m.content, m.source_file, m.tags, m.created_at, m.observed_at, m.metadata "
                    "FROM memories_fts fts "
                    "JOIN memories m ON m.rowid = fts.rowid "
                    f"WHERE memories_fts MATCH ? AND m.deleted_at IS NULL{clause} "
                    "AND m.category = 'sessions' "
                    "ORDER BY m.observed_at DESC LIMIT 1",
                    tuple(ord_params),
                ).fetchall()
                if rows:
                    candidate_records.append((cand, rows[0]))
            except Exception:
                continue

        if candidate_records:
            has_earliest = bool(_re.search(r"\b(first|earliest)\b", query, _re.IGNORECASE))
            has_exclusion = bool(_re.search(r"\b(first\s+of\s+all|at\s+first\s+glance|first-class|first-aid|first\s+aid)\b", query, _re.IGNORECASE))
            reverse_sort = not (has_earliest and not has_exclusion)
            candidate_records.sort(
                key=lambda item: str(item[1][5] or item[1][4] or ""),
                reverse=reverse_sort,
            )
            winner_cand, winner_row = candidate_records[0]

            existing_ids = set()
            new_results = []

            # Winner at Rank 1 with top score
            winner_tuple = (
                winner_row[0], winner_row[1], winner_row[2], winner_row[3],
                winner_row[4], 0, 1.0, 1.0, 5, 0, None, (winner_row[6] or "{}") if len(winner_row) > 6 else "{}", None,
            )
            new_results.append(winner_tuple)
            existing_ids.add(winner_row[0])

            # Other candidates in chronological order
            for cand, row in candidate_records[1:]:
                if row[0] not in existing_ids:
                    existing_ids.add(row[0])
                    new_results.append((
                        row[0], row[1], row[2], row[3], row[4],
                        0, 0.9, 1.0, 3, 0, None, (row[6] or "{}") if len(row) > 6 else "{}", None,
                    ))

            # Existing results
            for r in results:
                if r[0] not in existing_ids:
                    existing_ids.add(r[0])
                    new_results.append(r)

            return new_results[:limit]

    # 4. Recency / conflicting fact / contradiction queries
    if is_recency:
        keywords = [
            w.lower() for w in _re.findall(r"[a-z0-9_\-\$]{3,}", query.lower())
            if w.lower() not in _STOP
        ]
        if not keywords:
            return results

        is_contradiction = bool(_re.search(r"\b(contradict|have I ever|did I ever|was changed several times|has .* ever)\b", query, _re.IGNORECASE))

        search_targets = []
        if len(keywords) >= 3:
            search_targets.append(" ".join(keywords[:3]))
        if len(keywords) >= 2:
            search_targets.append(" ".join(keywords[:2]))
        search_targets.extend(keywords[:3])

        for target in search_targets:
            # Structured KG State Ledger check first (Option B)
            try:
                from search.temporal_facts import query_latest_fact_from_ledger
                ledger_fact = query_latest_fact_from_ledger(db, target, tenant_id=tenant_id or "default")
                if ledger_fact and ledger_fact.get("source_memory"):
                    effective_tenant = tenant_id or "default"
                    if include_global and effective_tenant != "default":
                        m_clause = " AND (tenant_id = ? OR tenant_id = 'default')"
                    else:
                        m_clause = " AND tenant_id = ?"
                    m_params_list: list[Any] = [ledger_fact["source_memory"], effective_tenant]
                    if project:
                        m_clause += " AND metadata IS NOT NULL AND json_valid(metadata) AND json_extract(metadata, '$.project') = ?"
                        m_params_list.append(project)
                    m_row = db.execute(
                        f"SELECT id, content, source_file, tags, created_at, observed_at, metadata FROM memories WHERE id = ?{m_clause}",
                        tuple(m_params_list),
                    ).fetchone()
                    if m_row:
                        new_results = [(
                            m_row[0], m_row[1], m_row[2], m_row[3],
                            m_row[4], 0, 1.0, 1.0, 5, 0, None, (m_row[6] or "{}") if len(m_row) > 6 else "{}", None,
                        )]
                        for r in results:
                            if r[0] != m_row[0]:
                                new_results.append(r)
                        return new_results[:limit]
            except Exception as exc:
                logger.debug("temporal ledger lookup failed: %s", exc)

            safe_target = target.replace('"', '""')
            try:
                effective_tenant = tenant_id or "default"
                if include_global and effective_tenant != "default":
                    rec_clause = " AND (m.tenant_id = ? OR m.tenant_id = 'default')"
                else:
                    rec_clause = " AND m.tenant_id = ?"
                rec_params: list[Any] = [f'"{safe_target}"', effective_tenant]
                if project:
                    rec_clause += " AND m.metadata IS NOT NULL AND json_valid(m.metadata) AND json_extract(m.metadata, '$.project') = ?"
                    rec_params.append(project)
                rows = db.execute(
                    "SELECT m.id, m.content, m.source_file, m.tags, m.created_at, m.observed_at, m.metadata "
                    "FROM memories_fts fts "
                    "JOIN memories m ON m.rowid = fts.rowid "
                    f"WHERE memories_fts MATCH ? AND m.deleted_at IS NULL{rec_clause} "
                    "AND m.category = 'sessions' "
                    "ORDER BY m.observed_at DESC LIMIT 2",
                    tuple(rec_params),
                ).fetchall()
                if rows:
                    recent_row = rows[0]
                    new_results = []
                    recent_tuple = (
                        recent_row[0], recent_row[1], recent_row[2], recent_row[3],
                        recent_row[4], 0, 1.0, 1.0, 5, 0, None, (recent_row[6] or "{}") if len(recent_row) > 6 else "{}", None,
                    )
                    new_results.append(recent_tuple)

                    # For contradiction queries, also pair the prior historical assertion
                    if is_contradiction and len(rows) > 1:
                        prior_row = rows[-1]
                        if prior_row[0] != recent_row[0]:
                            new_results.append((
                                prior_row[0], prior_row[1], prior_row[2], prior_row[3],
                                prior_row[4], 0, 0.95, 1.0, 4, 0, None, (prior_row[6] or "{}") if len(prior_row) > 6 else "{}", None,
                            ))

                    for r in results:
                        if not any(r[0] == nr[0] for nr in new_results):
                            new_results.append(r)
                    return new_results[:limit]
            except Exception:
                continue

    return results


def _conjoint_entity_phase(
    db: AnyConnection,
    results: list,
    query: str,
    limit: int,
    tenant_id: str | None = None,
    project: str | None = None,
    include_global: bool = False,
) -> list:
    """Phase 11.4: Conjoint Entity Retrieval for compound multi-entity queries.

    When a query asks for multiple distinct items (e.g. "What are the current X and Y?"
    or "combining X and Y" or "cost of the X and Y"), a single blended search can let the
    entity with higher term frequency dominate all top candidate slots. This phase extracts
    the conjuncts, retrieves the most recent / best matching session for each entity
    independently, and ensures all entities are interleaved into the top positions.
    """
    import re as _re

    conjuncts = []

    # Pattern 0: Quoted entity titles: 'X' and 'Y' or "X" and "Y"
    quoted_matches = _re.findall(r"['\"]([^'\"]+)['\"]", query)
    if len(quoted_matches) >= 2:
        conjuncts = [quoted_matches[0].strip(), quoted_matches[1].strip()]

    # Pattern 1: "What are the current X and Y?", "What is the X and Y?"
    if not conjuncts:
        m1 = _re.search(
            r"what\s+(?:is|are|was|were)\s+(?:the\s+)?(?:current\s+)?(.+?)\s+and\s+(?:the\s+)?(.+?)\s*\??$",
            query,
            _re.IGNORECASE,
        )
        if m1:
            raw_e1, raw_e2 = m1.group(1).strip(), m1.group(2).strip()
            _STOP = {"the", "a", "an", "current", "latest", "now", "is", "are", "were", "was"}
            e1_words = [w for w in raw_e1.split() if w.lower() not in _STOP]
            e2_words = [w for w in raw_e2.split() if w.lower() not in _STOP]
            if e1_words and e2_words:
                conjuncts = [" ".join(e1_words), " ".join(e2_words)]

    # Pattern 2: "combining my X and Y projects/data/work"
    if not conjuncts:
        m2 = _re.search(
            r"combining\s+(?:my\s+)?([a-zA-Z0-9_\-\$ ]+?)\s+and\s+([a-zA-Z0-9_\-\$ ]+?)\s+(?:projects|tasks|work|efforts|data|systems)",
            query,
            _re.IGNORECASE,
        )
        if m2:
            conjuncts = [m2.group(1).strip(), m2.group(2).strip()]

    # Pattern 3: "across the X, Y, and Z"
    if not conjuncts:
        m3 = _re.search(
            r"across\s+(?:the\s+)?([a-zA-Z0-9_\-\$ ]+?),\s+([a-zA-Z0-9_\-\$ ]+?),\s+and\s+([a-zA-Z0-9_\-\$ ]+)",
            query,
            _re.IGNORECASE,
        )
        if m3:
            conjuncts = [m3.group(1).strip(), m3.group(2).strip(), m3.group(3).strip()]

    # Pattern 4: Generic compound noun/item conjunctions (cost/spent/total/views of X and Y)
    if not conjuncts:
        m4 = _re.search(
            r"(?:total|sum|combined|cost|spend|spent|distance|views|comments|episodes|number\s+of\s+[\w\s]+|minimum\s+amount|between|difference|more\s+than|compared\s+to|sold\s+the)\s+(?:of|for|on|from|in|between)?\s+(?:the\s+|my\s+)?([A-Za-z0-9_\-\$ ]{2,35}?)\s+and\s+(?:the\s+|my\s+)?([A-Za-z0-9_\-\$ ]{2,35}?)(?:\s+(?:i\s+(?:purchased|bought|attended|visited|listened|watched|spent|did)|combined|in\s+total|\?|$))",
            query,
            _re.IGNORECASE,
        )
        if m4:
            raw_c1, raw_c2 = m4.group(1).strip(), m4.group(2).strip()
            _STOP_C = {"the", "a", "an", "my", "our", "all", "what", "how", "is", "of", "total"}
            c1_words = [w for w in raw_c1.split() if w.lower() not in _STOP_C]
            c2_words = [w for w in raw_c2.split() if w.lower() not in _STOP_C]
            if c1_words and c2_words:
                conjuncts = [" ".join(c1_words), " ".join(c2_words)]

    # Pattern 5: Generalized "A and B" conjunction split
    if not conjuncts and " and " in query.lower():
        cleaned_q = query.rstrip("?. ").strip()
        parts = _re.split(r"\s+and\s+", cleaned_q, flags=_re.IGNORECASE)
        if len(parts) == 2:
            p1, p2 = parts[0].strip(), parts[1].strip()
            _LEADING_STOP = r"^(?:what|how|which|can|could|is|are|was|were|total|number|amount|cost|weight|time|minimum|average|distance|page\s+count|difference|more|less|gpa|did|do|have|i|spend|spent|get|got|if|sold|bought|purchased|finish|finished|take|takes|in|on|of|from|between|for|the|my|a|an|two|three|all|items?|meals?|novels?|comments?|feed|trip|trips?|events?|days?|weeks?|months?|years?|lunch\s+meals?\s+i\s+got\s+from|comments\s+on\s+my\s+recent|novels\s+i\s+finished\s+in|days\s+i\s+spent\s+in|it\s+takes\s+i\s+to|money\s+i\s+spent\s+on)\s+"
            p1_clean = p1
            for _ in range(5):
                next_p1 = _re.sub(_LEADING_STOP, "", p1_clean, flags=_re.IGNORECASE).strip()
                if next_p1 == p1_clean:
                    break
                p1_clean = next_p1

            p2_clean = _re.sub(r"\s+(?:i\s+(?:purchased|bought|attended|visited|listened|watched|spent|got|finished|inherited|read)|combined|in\s+total|studies|last\s+year|this\s+year|together)$", "", p2, flags=_re.IGNORECASE).strip()
            p2_clean = _re.sub(r"^(?:the\s+|my\s+|a\s+|an\s+)", "", p2_clean, flags=_re.IGNORECASE).strip()

            if len(p1_clean) >= 2 and len(p2_clean) >= 2:
                conjuncts = [p1_clean, p2_clean]

    # Pattern 6: "X than Y" comparative queries
    if not conjuncts:
        m_than = _re.search(
            r"\b(?:more|less|greater|higher)\s+(?:was|did|is|have)?\s+(?:the\s+)?([A-Za-z0-9_\-\$ ]+?)\s+than\s+(?:the\s+)?([A-Za-z0-9_\-\$ ]+?)(?:\?|$)",
            query,
            _re.IGNORECASE
        )
        if m_than:
            conjuncts = [m_than.group(1).strip(), m_than.group(2).strip()]

    if not conjuncts:
        return results

    _STOP_WORDS = {"the", "a", "an", "my", "our", "all", "in", "to", "for", "of", "and", "from", "on", "with", "by", "at", "is", "was", "were", "are", "i", "did", "do", "what", "how", "total", "amount", "number"}
    conjoint_rows = []
    for conj in conjuncts:
        clean_conj = " ".join(w for w in conj.split() if w.lower() not in _STOP_WORDS)
        if not clean_conj:
            continue
        safe_conj = clean_conj.replace('"', '""')
        try:
            effective_tenant = tenant_id or "default"
            if include_global and effective_tenant != "default":
                t_where = "(m.tenant_id = ? OR m.tenant_id = 'default')"
            else:
                t_where = "m.tenant_id = ?"
            where_sql = f"memories_fts MATCH ? AND m.deleted_at IS NULL AND {t_where}"
            params: list[Any] = [f'"{safe_conj}"', effective_tenant]
            if project:
                where_sql += " AND m.metadata IS NOT NULL AND json_valid(m.metadata) AND json_extract(m.metadata, '$.project') = ?"
                params.append(project)

            rows = db.execute(
                f"SELECT m.id, m.content, m.source_file, m.tags, m.created_at, m.observed_at, m.metadata "
                f"FROM memories_fts fts "
                f"JOIN memories m ON m.rowid = fts.rowid "
                f"WHERE {where_sql} "
                f"ORDER BY fts.rank LIMIT 2",
                tuple(params)
            ).fetchall()
            if rows:
                conjoint_rows.extend(rows)
            else:
                kw_terms = [f'"{w}"' for w in clean_conj.split() if w.lower() not in _STOP_WORDS and len(w) >= 3]
                if kw_terms:
                    kw_where = f"memories_fts MATCH ? AND m.deleted_at IS NULL AND {t_where}"
                    kw_params: list[Any] = [" AND ".join(kw_terms), effective_tenant]
                    if project:
                        kw_where += " AND m.metadata IS NOT NULL AND json_valid(m.metadata) AND json_extract(m.metadata, '$.project') = ?"
                        kw_params.append(project)
                    rows_kw = db.execute(
                        f"SELECT m.id, m.content, m.source_file, m.tags, m.created_at, m.observed_at, m.metadata "
                        f"FROM memories_fts fts "
                        f"JOIN memories m ON m.rowid = fts.rowid "
                        f"WHERE {kw_where} "
                        f"ORDER BY fts.rank LIMIT 2",
                        tuple(kw_params)
                    ).fetchall()
                    if not rows_kw:
                        kw_params_or: list[Any] = [" OR ".join(kw_terms), effective_tenant]
                        if project:
                            kw_params_or.append(project)
                        rows_kw = db.execute(
                            f"SELECT m.id, m.content, m.source_file, m.tags, m.created_at, m.observed_at, m.metadata "
                            f"FROM memories_fts fts "
                            f"JOIN memories m ON m.rowid = fts.rowid "
                            f"WHERE {kw_where} "
                            f"ORDER BY fts.rank LIMIT 2",
                            tuple(kw_params_or)
                        ).fetchall()
                    if rows_kw:
                        conjoint_rows.extend(rows_kw)
        except Exception:
            continue

    if conjoint_rows:
        existing_ids = set()
        new_results = []
        for idx, row in enumerate(conjoint_rows):
            if row[0] not in existing_ids:
                existing_ids.add(row[0])
                new_results.append((
                    row[0], row[1], row[2], row[3], row[4],
                    0, 1.0 - (idx * 0.05), 1.0, 5, 0, None, (row[6] or "{}") if len(row) > 6 else "{}", None,
                ))
        for r in results:
            if r[0] not in existing_ids:
                existing_ids.add(r[0])
                new_results.append(r)
        return new_results[:limit]

    return results
