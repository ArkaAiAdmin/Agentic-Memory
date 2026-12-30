"""Phase 13: Postprocessing passes.

Applied in a FIXED, explicit order:
  13.1 Safety demoting — strip untrusted content
  13.2 Quality gates — drop low-quality results
  13.3 User profiling — rerank per stored profile
  13.4 Strong match boost — hoist high-confidence hit
  13.5 Save hint floater — surface very-recent saves

Every pass mutates ``state.result_items``, ``state.output``, and
``state.results_to_display`` in place.  Do NOT reorder without
updating the documented order contract.
"""

from __future__ import annotations

import json
import logging
import math
import sqlite3
from typing import TYPE_CHECKING

from infra.error_counter import increment as _phase_inc
from search.query_parser import _escape_fts_query

if TYPE_CHECKING:
    from search.state import PipelineState

logger = logging.getLogger(__name__)

DEFAULT_MAX_CONTENT_CHARS = 1200
MIN_MAX_CONTENT_CHARS = 64
MAX_MAX_CONTENT_CHARS = 50_000
DEFAULT_MAX_TOTAL_OUTPUT_CHARS = 8000
_MAX_QUERY_PREVIEW_CHARS = 256

_TRUNC_MARKER_FULL = (
    "[... truncated {n} chars; fetch full note via memory_note or pass full_content=True]"
)
_TRUNC_MARKER_COMPACT = "[... truncated {n} chars]"
_OMITTED_MARKER_FULL = (
    "[... truncated {n} more result(s); fetch full note via memory_note or pass full_content=True]"
)
_OMITTED_MARKER_COMPACT = "[... truncated {n} more result(s)]"


def _normalize_full_content(full_content: object) -> bool:
    """Validate full_content strictly as bool (fail-closed on non-bool)."""
    if not isinstance(full_content, bool):
        raise ValueError(
            f"full_content must be a bool, got {type(full_content).__name__}"
        )
    return full_content


def _normalize_max_content_chars(max_content_chars: object) -> int:
    """Validate and clamp max_content_chars to [MIN_MAX_CONTENT_CHARS, MAX_MAX_CONTENT_CHARS]."""
    if max_content_chars is None:
        return DEFAULT_MAX_CONTENT_CHARS
    if isinstance(max_content_chars, bool) or not isinstance(max_content_chars, int):
        raise ValueError(
            f"max_content_chars must be an int (not bool), got {type(max_content_chars).__name__}"
        )
    return max(MIN_MAX_CONTENT_CHARS, min(MAX_MAX_CONTENT_CHARS, max_content_chars))


def _normalize_max_total_chars(max_total_chars: object) -> int:
    """Validate and clamp max_total_chars to a safe positive bound."""
    if max_total_chars is None:
        return DEFAULT_MAX_TOTAL_OUTPUT_CHARS
    if isinstance(max_total_chars, bool) or not isinstance(max_total_chars, int):
        raise ValueError(
            f"max_total_chars must be an int (not bool), got {type(max_total_chars).__name__}"
        )
    return max(MIN_MAX_CONTENT_CHARS, min(MAX_MAX_CONTENT_CHARS * 10, max_total_chars))


def _coerce_content_text(content: object, *, strip_nul: bool) -> str:
    """Coerce row content to a stripped str without raising on bytes/None/surrogates."""
    if content is None:
        return ""
    if isinstance(content, (bytes, bytearray)):
        text = content.decode("utf-8", errors="replace")
    elif isinstance(content, str):
        text = content
    else:
        text = str(content)
    if strip_nul:
        text = text.replace("\x00", "")
    return text.strip()


def _truncate_with_marker(text: str, budget: int) -> str:
    """Truncate *text* to fit within *budget* chars with an exact remaining-count marker."""
    if len(text) <= budget:
        return text
    if budget <= 0:
        return ""
    sep = "\n    "
    for template in (_TRUNC_MARKER_FULL, _TRUNC_MARKER_COMPACT):
        marker = template.format(n=len(text))
        prefix_budget = budget - len(sep) - len(marker)
        if prefix_budget <= 0:
            if template is _TRUNC_MARKER_COMPACT and len(marker) <= budget:
                return marker
            continue
        for _ in range(4):
            n_rem = len(text) - prefix_budget
            marker = template.format(n=n_rem)
            new_prefix_budget = budget - len(sep) - len(marker)
            if new_prefix_budget == prefix_budget:
                break
            prefix_budget = max(0, new_prefix_budget)
        if prefix_budget <= 0 and template is _TRUNC_MARKER_FULL:
            continue
        while prefix_budget >= 0:
            if prefix_budget == 0 and template is _TRUNC_MARKER_FULL:
                break
            n_rem = len(text) - prefix_budget
            marker = template.format(n=n_rem)
            result = (
                f"{text[:prefix_budget]}{sep}{marker}" if prefix_budget > 0 else marker
            )
            if len(result) <= budget:
                return result
            prefix_budget -= 1
    fallback = _TRUNC_MARKER_COMPACT.format(n=len(text))
    return fallback[:budget]


def _cap_formatted_output(text: str, max_total_chars: int | None = None) -> str:
    """Enforce total response cap on an already-joined formatted output string."""
    total_cap = _normalize_max_total_chars(max_total_chars)
    clean_text = text.replace("\x00", "")
    if len(clean_text) <= total_cap:
        return clean_text
    return _truncate_with_marker(clean_text, total_cap)


def _format_search_results(
    results_to_display: list,
    query: str,
    rerank: bool,
    result_items: list,
    backlinks_map: dict,
    *,
    full_content: bool = False,
    max_content_chars: int | None = None,
    max_total_chars: int | None = None,
) -> list[str]:
    """Build human-readable output lines from ranked results.

    T10 note: the "Related facts" section is no longer built here — it
    is appended in ``_build_search_result_envelope`` AFTER all post-Phase-10
    regeneration passes, so it survives the safety demoting, quality gates,
    user profiling, strong-match boost, and save-hint floater passes which
    each call ``_format_search_results`` without T10 context.

    CW-R1-K1: when ``full_content`` is False (the default), each hit's content
    is capped to ``max_content_chars`` (clamped to [64, 50000], default 1200) and
    the joined output is capped to ``max_total_chars`` (default 8000) with an
    exact remaining-char truncation marker. Inputs are never mutated.
    """
    use_full = _normalize_full_content(full_content)
    per_hit_cap = _normalize_max_content_chars(max_content_chars)
    total_cap = _normalize_max_total_chars(max_total_chars)

    query_display = query
    if not use_full:
        query_display = str(query).replace("\x00", "")
        if len(query_display) > _MAX_QUERY_PREVIEW_CHARS:
            query_display = query_display[: _MAX_QUERY_PREVIEW_CHARS - 3] + "..."
    header = (
        f"Search results for: '{query_display}' (Re-ranked)"
        if rerank
        else f"Search results for: '{query_display}'"
    )
    if not use_full:
        if len(header) > total_cap:
            header = _truncate_with_marker(header, total_cap)
    output = [header]
    total_len = len(header)

    for i, r in enumerate(results_to_display, 1):
        (
            note_id,
            content,
            source_file,
            tags_json,
            created,
            rank,
            final_score,
            fitness_score,
            importance_val,
            pinned,
        ) = r[:10]
        metadata_json = r[11] if len(r) > 11 else None
        try:
            tags = json.loads(tags_json) if tags_json else []
        except (json.JSONDecodeError, TypeError):
            tags = []
        tags_str = ", ".join(tags) if tags else "none"
        backlinks = backlinks_map.get(note_id, [])
        backlinks_str = (
            ", ".join((f"[[{b}]]" for b in backlinks)) if backlinks else "none"
        )
        score_info = (
            f"(Relevance: {final_score:.2f})" if rerank else f"(Rank: {-rank:.2f})"
        )
        if fitness_score is not None:
            score_info += f" | Fitness: {fitness_score:.2f} | Importance: {importance_val} | Pinned: {('yes' if pinned else 'no')}"
        summary_line = ""
        if metadata_json:
            try:
                meta = (
                    json.loads(metadata_json)
                    if isinstance(metadata_json, str)
                    else metadata_json
                )
                if meta and meta.get("auto_summary"):
                    auto_sum = str(meta["auto_summary"])
                    if not use_full:
                        auto_sum = auto_sum.replace("\x00", "")
                    summary_line = f"\n    Summary: {auto_sum[:300]}"
            except (json.JSONDecodeError, TypeError, AttributeError):
                pass
        entry_header = (
            f"[{i}] {note_id} {score_info}\n"
            f"    Source: memory/{source_file}\n"
            f"    Tags: {tags_str}\n"
            f"    Backlinks: {backlinks_str}\n"
            f"    Created: {created}{summary_line}\n"
            f"    Content:\n    "
        )
        clean_content = _coerce_content_text(content, strip_nul=not use_full)
        if use_full:
            output.append(f"{entry_header}{clean_content}")
            continue

        entry_header = entry_header.replace("\x00", "")
        joiner_len = 2  # "\n\n" used by _build_search_result_envelope
        remaining_total = total_cap - total_len - joiner_len
        if remaining_total <= 0:
            break

        has_more = i < len(results_to_display)
        reserve_after = (
            joiner_len + len(_OMITTED_MARKER_COMPACT.format(n=len(results_to_display) - i))
            if has_more
            else 0
        )
        avail_for_content = remaining_total - len(entry_header) - reserve_after
        if avail_for_content < 0 or (
            i > 1 and avail_for_content < 32 and len(clean_content) > avail_for_content
        ):
            omitted = len(results_to_display) - i + 1
            for omitted_tmpl in (_OMITTED_MARKER_FULL, _OMITTED_MARKER_COMPACT):
                omitted_msg = omitted_tmpl.format(n=omitted)
                if len(omitted_msg) <= remaining_total:
                    output.append(omitted_msg)
                    total_len += joiner_len + len(omitted_msg)
                    break
            break

        if i == 1 and avail_for_content < 32 and len(clean_content) > avail_for_content:
            # Extremely tight total budget: still keep total output <= total_cap.
            entry_budget = max(0, remaining_total - reserve_after)
            entry = _truncate_with_marker(f"{entry_header}{clean_content}", entry_budget)
            output.append(entry)
            total_len += joiner_len + len(entry)
            if has_more:
                omitted_msg = _OMITTED_MARKER_COMPACT.format(n=len(results_to_display) - i)
                rem_after = total_cap - total_len - joiner_len
                if len(omitted_msg) <= rem_after:
                    output.append(omitted_msg)
                    total_len += joiner_len + len(omitted_msg)
            break

        content_budget = min(per_hit_cap, avail_for_content)
        display_content = _truncate_with_marker(clean_content, content_budget)
        entry = f"{entry_header}{display_content}"
        output.append(entry)
        total_len += joiner_len + len(entry)
    return output


def _maybe_reformat_output(state: PipelineState) -> None:
    if getattr(state, "_defer_format", False):
        state._output_dirty = True
        return
    state.output = _format_search_results(
        state.results_to_display,
        state.query,
        state.rerank,
        state.result_items,
        state.backlinks_map,
        full_content=getattr(state, "full_content", False),
        max_content_chars=getattr(state, "max_content_chars", DEFAULT_MAX_CONTENT_CHARS),
        max_total_chars=getattr(state, "max_total_chars", DEFAULT_MAX_TOTAL_OUTPUT_CHARS),
    )


def apply_safety_demoting(state: PipelineState) -> None:
    """Phase 13.1: apply injection-detection safety demoting to results.

    Persists demoted scores into ``item["final_score"]`` (and ``item["score"]``
    when present), ensures injection-flagged items rank strictly below clean
    items, updates ``results_to_display`` tuple score slot 6, and then sorts
    by ``final_score`` descending so the rank-first lock preserves demotion.
    """
    try:
        import memory_injection

        if not isinstance(state.result_items, list):
            raise TypeError("result_items must be a list")
        _rtd_by_id = {r[0]: r for r in state.results_to_display}
        _demote_input = [
            {
                "id": item["id"],
                "content": _rtd_by_id.get(item["id"], (None, ""))[1] or "",
                "score": float(item.get("final_score") or 0.0),
            }
            for item in state.result_items
        ]
        _demoted = memory_injection.demote_results_by_injection(_demote_input)
        _demoted_by_id = {_d["id"]: _d for _d in _demoted}
        _orig_score_by_id = {d["id"]: float(d["score"]) for d in _demote_input}

        _clean_scores: list[float] = []
        _flagged_ids: set = set()
        _new_scores: dict = {}
        _risks: dict = {}

        for item in state.result_items:
            _iid = item["id"]
            _d = _demoted_by_id.get(_iid)
            if _d is None:
                continue
            _orig = _orig_score_by_id.get(_iid, 0.0)
            _risk = float(_d.get("_injection_risk") or 0.0)
            _risks[_iid] = _risk
            _demoted_score = float(_d.get("score") or 0.0)
            if _risk > 0.0:
                if _orig <= 0.0:
                    _demoted_score = _orig - 0.5 * _risk
                _flagged_ids.add(_iid)
            else:
                _clean_scores.append(_demoted_score)
            _new_scores[_iid] = _demoted_score

        if _clean_scores and _flagged_ids:
            _min_clean = min(_clean_scores)
            _ceiling = _min_clean - max(1e-6, abs(_min_clean) * 0.01)
            for _fid in _flagged_ids:
                if _new_scores[_fid] >= _min_clean:
                    _r = _risks.get(_fid, 0.25)
                    if _ceiling > 0.0:
                        _new_scores[_fid] = _ceiling * (1.0 - 0.5 * _r)
                    else:
                        _new_scores[_fid] = _ceiling - 0.5 * _r

        for item in state.result_items:
            _iid = item["id"]
            if _iid in _risks and _risks[_iid] > 0.0:
                item["_injection_risk"] = _risks[_iid]
            if _iid in _new_scores:
                _ns = _new_scores[_iid]
                item["final_score"] = _ns
                if "score" in item:
                    item["score"] = _ns

        _new_rtd = []
        for _row in state.results_to_display:
            _rid = _row[0]
            if _rid in _new_scores and len(_row) > 6:
                _rlist = list(_row)
                _rlist[6] = _new_scores[_rid]
                _new_rtd.append(tuple(_rlist))
            else:
                _new_rtd.append(_row)
        state.results_to_display = _new_rtd

        _id_to_idx = {item["id"]: i for i, item in enumerate(state.result_items)}
        _new_order = []
        for _d in _demoted:
            if _d["id"] in _id_to_idx:
                _new_order.append(_id_to_idx[_d["id"]])
        _seen = set(_new_order)
        for _i in range(len(state.result_items)):
            if _i not in _seen:
                _new_order.append(_i)
        state.result_items = [state.result_items[_i] for _i in _new_order]
        _new_output = [state.output[0]] if state.output else []
        if not getattr(state, "_defer_format", False) and len(state.output) > len(_new_order):
            for _old_idx in _new_order:
                _new_output.append(state.output[_old_idx + 1])
            state.output = _new_output
        else:
            state._output_dirty = True
        state.results_to_display = [state.results_to_display[_i] for _i in _new_order]
    except Exception as e:
        _phase_inc("search.safety_demoting", e)
        logger.warning("safety_demoting failed: %s", e)
        return

    # RANK-FIRST LOCK: sort by the updated final_score descending so the
    # persisted injection demotion scores govern final ordering cleanly.
    try:
        _ri_order = sorted(
            range(len(state.result_items)),
            key=lambda i: float(state.result_items[i].get("final_score") or 0.0),
            reverse=True,
        )
        state.result_items = [state.result_items[i] for i in _ri_order]
        if not getattr(state, "_defer_format", False) and len(state.output) > len(_ri_order):
            _new_output = [state.output[0]]
            for _ri in _ri_order:
                _new_output.append(state.output[_ri + 1])
            state.output = _new_output
        else:
            state._output_dirty = True
        state.results_to_display = [state.results_to_display[_ri] for _ri in _ri_order]
        if _flagged_ids:
            _maybe_reformat_output(state)
    except Exception as e:
        _phase_inc("search.safety_demoting_rank", e)
        logger.warning("safety_demoting rank lock failed: %s", e)


def apply_quality_gates(state: PipelineState) -> None:
    """Phase 13.2: drop low-quality results via the quality_gates filter.

    Only acts when ``quality_gates.QUALITY_GATES_ENABLED`` is true
    and the result set is non-empty.  When the filter removes any
    rows, the human-readable output is regenerated to match.

    All exceptions are swallowed — quality gates are advisory; a
    failure here must never block a successful search.
    """
    try:
        import quality_gates as qg

        if getattr(qg, "QUALITY_GATES_ENABLED", False) and state.result_items:
            state.result_items, qg_stats = qg.filter_results(state.result_items)
            if qg_stats.get("filtered", 0) > 0:
                kept_ids = {ri["id"] for ri in state.result_items}
                state.results_to_display[:] = [
                    r for r in state.results_to_display if r[0] in kept_ids
                ]
                _maybe_reformat_output(state)
    except Exception as e:
        _phase_inc("search.quality_gates", e)
        logger.warning("quality_gates failed: %s", e)


def apply_user_profiling(state: PipelineState) -> None:
    """Phase 13.3: rerank result list per the user's stored profile.

    Only acts when ``user_profile.PROFILE_ENABLED`` is true and the
    result set is non-empty.  Pulls the active profile from the DB
    and reorders results to match.

    All exceptions are swallowed — personalization is a UX
    optimization; a failure here must never block a successful search.
    """
    try:
        import user_profile as up

        if getattr(up, "PROFILE_ENABLED", False) and state.result_items:
            profile = up.get_user_profile(
                db_path=str(state.db_path),
                tenant_id=state.tenant_id,
            )
            state.result_items = up.personalize_results(state.result_items, profile=profile)
            _rtd_by_id = {r[0]: r for r in state.results_to_display}
            state.results_to_display[:] = [
                _rtd_by_id[ri["id"]] for ri in state.result_items if ri["id"] in _rtd_by_id
            ]
            _maybe_reformat_output(state)
    except Exception as e:
        _phase_inc("search.user_profiling", e)
        logger.warning("user_profiling failed: %s", e)


def apply_strong_match_boost(state: PipelineState) -> None:
    """Phase 13.4: hoist a high-confidence match to position 0.

    If any row's FTS5 rank converts (via the standard ``1/(1+exp(r))``
    sigmoid) to a confidence >= 0.95, that row is moved to the top of
    both ``result_items`` and ``results_to_display``, and the
    human-readable ``output`` is regenerated to reflect the new
    order.

    No-op if no row crosses the 0.95 threshold or if the strong row
    is already at index 0.  All exceptions are swallowed because this
    pass is a UX optimization — a failure here must never break a
    successful search.
    """
    try:
        if not state.result_items:
            return
        _ri_by_id = {ri.get("id"): ri for ri in state.result_items}
        strong_id = None
        for r in state.results_to_display or []:
            try:
                rv = float(r[5]) if len(r) > 5 else 0.0
            except (TypeError, ValueError):
                rv = 0.0
            rv = max(-60.0, min(60.0, rv))
            bm = 1.0 / (1.0 + math.exp(rv))
            if bm >= 0.95:
                _cand_ri = _ri_by_id.get(r[0])
                if _cand_ri is not None and float(_cand_ri.get("_injection_risk") or 0.0) > 0.0:
                    continue
                strong_id = r[0]
                break
        if strong_id is None:
            return
        hit_idx = next(
            (i for i, ri in enumerate(state.result_items) if ri.get("id") == strong_id),
            None,
        )
        if hit_idx is None or hit_idx == 0:
            return
        max_score = max(float(ri.get("final_score") or 0.0) for ri in state.result_items)
        strong = state.result_items.pop(hit_idx)
        current_score = float(strong.get("final_score") or 0.0)
        if current_score <= max_score:
            boosted_score = max_score + max(1e-4, abs(max_score) * 1e-3)
            strong["final_score"] = boosted_score
            if "score" in strong:
                strong["score"] = boosted_score
        else:
            boosted_score = current_score
        state.result_items.insert(0, strong)
        disp_idx = next(
            (i for i, rr in enumerate(state.results_to_display) if rr[0] == strong_id),
            None,
        )
        if disp_idx is not None:
            disp_row = state.results_to_display.pop(disp_idx)
            if len(disp_row) > 6:
                _dlist = list(disp_row)
                _dlist[6] = boosted_score
                disp_row = tuple(_dlist)
            state.results_to_display.insert(0, disp_row)
        # RANK-FIRST LOCK: sort by final_score descending so the persisted
        # boost governs final ordering while keeping result_items and
        # results_to_display synchronized.
        state.result_items.sort(
            key=lambda _ri: (float(_ri.get("final_score") or 0.0), str(_ri.get("id") or "")),
            reverse=True,
        )
        _new_order_ids = [ri["id"] for ri in state.result_items]
        _rtd_by_id = {r[0]: r for r in state.results_to_display}
        state.results_to_display = [_rtd_by_id[i] for i in _new_order_ids if i in _rtd_by_id]
        try:
            _maybe_reformat_output(state)
        except Exception as _oe:
            logger.warning("_format_search_results failed: %s", _oe)
    except Exception as e:
        _phase_inc("search.strong_match_boost", e)
        logger.warning("_apply_strong_match_boost failed: %s", e)


def apply_save_hint_floater(state: PipelineState) -> None:
    """Phase 13.5: surface a very-recent save even if FTS hasn't seen it.

    Reads the ``recent_save_hint`` table (set by the post-save hook
    on a prior save) and, if the hinted note is in the FTS5 index but
    not yet in the result set, prepends it to the result list.

    The hint covers the small window between a save committing and
    the FTS5 trigger / search-cache catching up.  Without this pass,
    a save-then-immediate-search call could return a result set
    missing the just-saved note.  All exceptions are swallowed —
    a missing or stale hint is non-fatal.
    """
    try:
        from recent_save_hint import recent_save_for

        hint = recent_save_for(str(state.db_path))
    except (ImportError, AttributeError) as _e:
        _phase_inc("search.save_hint_floater", _e)
        return
    if hint is None:
        return
    hint_id, _hint_ts = hint
    try:
        escaped_match = f'"{_escape_fts_query(hint_id)}"'
        hint_in_fts = (
            state.db.execute(
                "SELECT 1 FROM memories_fts fts "
                "JOIN memories m ON m.rowid = fts.rowid "
                "WHERE memories_fts MATCH ? AND m.id = ? AND m.deleted_at IS NULL",
                (escaped_match, hint_id),
            ).fetchone()
            is not None
        )
    except sqlite3.Error as _fts_e:
        _phase_inc("search.save_hint_floater", _fts_e)
        return
    if not (hint_in_fts and state.result_items):
        return
    if any(ri.get("id") == hint_id for ri in state.result_items):
        return
    try:
        floater_row = state.db.execute(
            "SELECT id, content, source_file, tags, created_at, "
            "fitness_score, importance, pinned, last_accessed, "
            "metadata, valid_to, 0 AS rank, 0.5 AS final_score "
            "FROM tenant_memories WHERE id = ? AND deleted_at IS NULL",
            (hint_id,),
        ).fetchone()
    except sqlite3.Error as _fl_e:
        _phase_inc("search.save_hint_floater", _fl_e)
        return
    if floater_row is None:
        return
    floater_item = {
        "id": floater_row[0],
        "source_file": floater_row[2],
        "tags": json.loads(floater_row[3]) if floater_row[3] else [],
        "created": floater_row[4],
        "rank": 0,
        "final_score": 1.0,
        "fitness_score": floater_row[5] or 0.5,
        "importance": floater_row[6] or 3,
        "pinned": floater_row[7] or 0,
        "backlinks": [],
        "summary": None,
    }
    state.result_items.insert(0, floater_item)
    # Build floater tuple in the canonical results_to_display column
    # order: (id, content, source_file, tags, created, rank,
    #  final_score, fitness, importance, pinned, last_accessed,
    #  metadata, access_count, avg_dist)
    floater_tuple = (
        floater_row[0],
        floater_row[1],
        floater_row[2],
        floater_row[3],
        floater_row[4],
        0.0,
        1.0,
        floater_row[5],
        floater_row[6],
        floater_row[7],
        floater_row[8],
        floater_row[9],
        1,
        None,
    )
    state.results_to_display.insert(0, floater_tuple)
    try:
        state.output = _format_search_results(
            state.results_to_display,
            state.query,
            state.rerank,
            state.result_items,
            state.backlinks_map,
            full_content=getattr(state, "full_content", False),
            max_content_chars=getattr(state, "max_content_chars", DEFAULT_MAX_CONTENT_CHARS),
            max_total_chars=getattr(state, "max_total_chars", DEFAULT_MAX_TOTAL_OUTPUT_CHARS),
        )
    except Exception as _oe:
        logger.warning("_format_search_results (fallback) failed: %s", _oe)
