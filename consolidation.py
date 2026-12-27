"""Auto-Consolidation for agentic-memory.

Detects near-duplicate notes, clusters related notes, and provides
merge suggestions. LLM-free: uses content similarity and tag overlap.

Opt-in via MEMORY_CONSOLIDATION=1.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
from typing import Any, cast

logger = logging.getLogger(__name__)

__all__ = [
    "CONSOLIDATION_ENABLED",  # noqa: F822 — dynamically resolved via __getattr__
    "detect_duplicates",
    "cluster_related",
    "merge_suggestions",
    "consolidation_stats",
    "compact_episodic_traces",
    "VALID_CONSOLIDATION_STATES",
    "ALLOWED_CONSOLIDATION_TRANSITIONS",
    "transition_consolidation_state",
    "archive_memories_via_consolidation",
]

VALID_CONSOLIDATION_STATES: tuple[str, ...] = ("working", "consolidated", "archived")
ALLOWED_CONSOLIDATION_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "working": ("consolidated", "archived"),
    "consolidated": ("archived",),
    "archived": (),
}

# CONSOLIDATION_ENABLED is dynamically resolved via __getattr__

# ---------------------------------------------------------------------------
# Similarity Helpers
# ---------------------------------------------------------------------------


_NON_WORD_RE = re.compile(r"\W+")
_ASCII_NON_WORD_TABLE = str.maketrans(
    {chr(i): " " for i in range(128) if not re.match(r"\w", chr(i))}
)

# Precompiled regexes for compact_episodic_traces
_TRAJ_SESSION_TAG_RE = re.compile(
    r"\[(?:Trajectory|Session)\s+([a-zA-Z0-9_-]+)\]", re.IGNORECASE
)
_STEP_HEADER_RE = re.compile(r"^\[([a-zA-Z0-9_-]+)\]\s+Step\s+")
_GOAL_RE = re.compile(r"Goal:\s*([^\n]+)", re.IGNORECASE)
_GOAL_SUFFIX_RE = re.compile(r"\s*\[(?:STATUS|OUTCOME):[^\]]+\]\s*$")
_STATUS_RE = re.compile(r"\[STATUS:\s*([A-Z_]+)\]")
_OUTCOME_RE = re.compile(r"\[OUTCOME:\s*([A-Z_]+)\]")
_STEP_OBS_RE = re.compile(r"Step\s+\d+\s+Observation:\s*([^\n]+)")


def _normalize_text(text: str) -> str:
    """Lowercase, strip punctuation, normalize whitespace."""
    lowered = text.lower()
    if lowered.isascii():
        return " ".join(lowered.translate(_ASCII_NON_WORD_TABLE).split())
    return _NON_WORD_RE.sub(" ", lowered).strip()


def _tokenize(text: str) -> set[str]:
    """Split normalized text into word tokens."""
    return set(_normalize_text(text).split())


def _jaccard_similarity(a: set, b: set) -> float:
    """Jaccard index between two token sets."""
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    inter = len(a & b)
    return inter / (len(a) + len(b) - inter)


def _content_hash(text: str) -> str:
    """SHA-256 of normalized content for fast duplicate check."""
    return hashlib.sha256(_normalize_text(text).encode()).hexdigest()


# ---------------------------------------------------------------------------
# Near-Duplicate Detection
# ---------------------------------------------------------------------------


def detect_duplicates(
    conn: AnyConnection, threshold: float = 0.85, limit: int = 50
) -> list[dict]:
    """Find pairs of notes with Jaccard similarity above threshold.

    Returns list of {id_a, id_b, similarity, content_a_preview, content_b_preview}.
    """
    rows = conn.execute(
        "SELECT id, content FROM memories WHERE deleted_at IS NULL"
    ).fetchall()

    if len(rows) < 2:
        return []

    # Normalize each memory once; only build token sets when the near-dup pass runs.
    # Safety: cap at 500 notes to avoid O(N²) blowup on large corpora.
    check_near = len(rows) <= min(limit * 2, 500)
    token_cache: dict[Any, set[str]] = {}
    hash_cache: dict[Any, bytes] = {}
    norm_fn = _normalize_text
    sha256 = hashlib.sha256
    for mid, content in rows:
        norm = norm_fn(content or "")
        if check_near:
            token_cache[mid] = set(norm.split())
        hash_cache[mid] = sha256(norm.encode()).digest()

    # Exact hash matches first
    exact_dupes: dict[bytes, list[str]] = {}
    for mid, h in hash_cache.items():
        exact_dupes.setdefault(h, []).append(mid)

    duplicates = []
    seen_pairs = set()

    # Exact duplicates
    for h, mids in exact_dupes.items():
        n_mids = len(mids)
        if n_mids > 1:
            for i in range(n_mids):
                a = mids[i]
                for j in range(i + 1, n_mids):
                    b = mids[j]
                    pair = (a, b) if a <= b else (b, a)
                    if pair not in seen_pairs:
                        seen_pairs.add(pair)
                        duplicates.append(
                            {
                                "id_a": pair[0],
                                "id_b": pair[1],
                                "similarity": 1.0,
                                "type": "exact",
                            }
                        )

    # Near-duplicates (only check if under limit)
    if check_near:
        ids = list(token_cache.keys())
        tokens = [token_cache[mid] for mid in ids]
        lengths = [len(t) for t in tokens]
        n_ids = len(ids)
        for i in range(n_ids):
            id_i = ids[i]
            tok_i = tokens[i]
            len_i = lengths[i]
            for j in range(i + 1, n_ids):
                id_j = ids[j]
                pair = (id_i, id_j) if id_i <= id_j else (id_j, id_i)
                if pair in seen_pairs:
                    continue
                len_j = lengths[j]
                if not len_i and not len_j:
                    sim = 1.0
                elif not len_i or not len_j:
                    sim = 0.0
                else:
                    min_len = len_i if len_i <= len_j else len_j
                    max_len = len_j if len_i <= len_j else len_i
                    if threshold > 0.0 and min_len < max_len * (threshold - 1e-12):
                        continue
                    inter = len(tok_i & tokens[j])
                    sim = inter / (len_i + len_j - inter)
                if sim >= threshold:
                    seen_pairs.add(pair)
                    duplicates.append(
                        {
                            "id_a": pair[0],
                            "id_b": pair[1],
                            "similarity": round(sim, 4),
                            "type": "near",
                        }
                    )

    duplicates.sort(key=lambda x: cast(float, x["similarity"]), reverse=True)
    return duplicates[:limit]


# ---------------------------------------------------------------------------
# Related-Note Clustering
# ---------------------------------------------------------------------------


def cluster_related(
    conn: AnyConnection, tag_threshold: float = 0.3, limit: int = 50
) -> list[dict]:
    """Find clusters of related notes based on tag overlap.

    Returns list of clusters: {centroid, members: [id], shared_tags}.
    """
    rows = conn.execute(
        "SELECT id, tags FROM memories WHERE deleted_at IS NULL AND tags IS NOT NULL"
    ).fetchall()

    if not rows:
        return []

    # Parse tags for each note (preserve insertion order for exact member ordering).
    tag_sets: dict[Any, frozenset[Any]] = {}
    empty_fset: frozenset[Any] = frozenset()
    for mid, tags_str in rows:
        try:
            if tags_str:
                tags = json.loads(tags_str) if isinstance(tags_str, str) else tags_str
                tag_sets[mid] = frozenset(tags) if isinstance(tags, list) else empty_fset
            else:
                tag_sets[mid] = empty_fset
        except (json.JSONDecodeError, TypeError):
            logger.warning(
                "consolidation: failed to parse tags for %s, defaulting to empty set",
                mid,
            )
            tag_sets[mid] = empty_fset

    if not (tag_threshold <= 1.0):
        return []

    # Fallback for non-positive threshold where empty-tag notes can match.
    if tag_threshold <= 0.0:
        clusters = []
        assigned = set()
        for mid, tags in sorted(tag_sets.items()):
            if mid in assigned or not tags:
                continue
            members = [mid]
            shared = set(tags)
            for other_mid, other_tags in tag_sets.items():
                if other_mid == mid or other_mid in assigned:
                    continue
                overlap = len(tags & other_tags) / max(len(tags | other_tags), 1)
                if overlap >= tag_threshold:
                    members.append(other_mid)
                    shared &= other_tags
                    assigned.add(other_mid)
            if len(members) > 1:
                assigned.update(members)
                clusters.append(
                    {
                        "centroid": mid,
                        "members": members,
                        "shared_tags": list(shared),
                        "size": len(members),
                    }
                )
        clusters.sort(key=lambda x: x["size"], reverse=True)
        return clusters[:limit]

    # Group non-empty tag sets into distinct buckets and index tags -> bucket indices.
    bucket_idx_by_tags: dict[frozenset[Any], int] = {}
    bucket_tags: list[frozenset[Any]] = []
    bucket_lens: list[int] = []
    bucket_entries: list[list[tuple[int, Any]]] = []
    inverted: dict[Any, list[int]] = {}

    for pos, (mid, tags) in enumerate(tag_sets.items()):
        if not tags:
            continue
        b_idx = bucket_idx_by_tags.get(tags)
        if b_idx is None:
            b_idx = len(bucket_tags)
            bucket_idx_by_tags[tags] = b_idx
            bucket_tags.append(tags)
            bucket_lens.append(len(tags))
            bucket_entries.append([(pos, mid)])
            for t in tags:
                postings = inverted.get(t)
                if postings is None:
                    inverted[t] = [b_idx]
                else:
                    postings.append(b_idx)
        else:
            bucket_entries[b_idx].append((pos, mid))

    if not bucket_tags:
        return []

    n_buckets = len(bucket_tags)
    active = [True] * n_buckets
    # Order buckets by their smallest member ID to match sorted(tag_sets.items()).
    bucket_min_mids = [min(m for _, m in entries) for entries in bucket_entries]
    bucket_order = sorted(range(n_buckets), key=bucket_min_mids.__getitem__)
    safe_thresh = tag_threshold - 1e-12
    use_len_bound = safe_thresh > 0.0

    clusters = []
    for b_idx in bucket_order:
        if not active[b_idx]:
            continue
        active[b_idx] = False
        tags = bucket_tags[b_idx]
        len_t = bucket_lens[b_idx]
        min_len_bound = len_t * safe_thresh if use_len_bound else 0.0
        max_len_bound = len_t / safe_thresh if use_len_bound else float("inf")

        inter_counts: dict[int, int] = {}
        for t in tags:
            postings = inverted[t]
            live: list[int] | None = None
            for idx, ob_idx in enumerate(postings):
                if not active[ob_idx]:
                    if live is None:
                        live = postings[:idx]
                    continue
                if live is not None:
                    live.append(ob_idx)
                ob_len = bucket_lens[ob_idx]
                if ob_len < min_len_bound or ob_len > max_len_bound:
                    continue
                prev = inter_counts.get(ob_idx)
                if prev is None:
                    inter_counts[ob_idx] = 1
                else:
                    inter_counts[ob_idx] = prev + 1
            if live is not None:
                inverted[t] = live

        matched_buckets: list[int] = []
        for ob_idx, inter in inter_counts.items():
            union_len = len_t + bucket_lens[ob_idx] - inter
            if inter / union_len >= tag_threshold:
                matched_buckets.append(ob_idx)

        own_entries = bucket_entries[b_idx]
        if not matched_buckets and len(own_entries) < 2:
            # Singleton bucket with no active neighbors can never join any future cluster.
            continue

        centroid = bucket_min_mids[b_idx]
        if not matched_buckets:
            members = [centroid]
            members.extend(m for _, m in own_entries if m != centroid)
            clusters.append(
                {
                    "centroid": centroid,
                    "members": members,
                    "shared_tags": list(tags),
                    "size": len(members),
                }
            )
            continue

        shared = set(tags)
        matched_entries: list[tuple[int, Any]] = [
            entry for entry in own_entries if entry[1] != centroid
        ]
        for ob_idx in matched_buckets:
            active[ob_idx] = False
            shared &= bucket_tags[ob_idx]
            matched_entries.extend(bucket_entries[ob_idx])

        matched_entries.sort(key=lambda entry: entry[0])
        members = [centroid]
        members.extend(m for _, m in matched_entries)
        clusters.append(
            {
                "centroid": centroid,
                "members": members,
                "shared_tags": list(shared),
                "size": len(members),
            }
        )

    clusters.sort(key=lambda x: x["size"], reverse=True)
    return clusters[:limit]


# ---------------------------------------------------------------------------
# Merge Suggestions
# ---------------------------------------------------------------------------


def merge_suggestions(
    conn: AnyConnection, duplicate_threshold: float = 0.90, limit: int = 20
) -> list[dict]:
    """Suggest merges for near-duplicate notes.

    Returns list of {keep, merge, similarity, reason}.
    """
    dupes = detect_duplicates(conn, threshold=duplicate_threshold, limit=limit)
    if not dupes:
        return []

    # Batch-fetch metadata for all unique candidate IDs (chunked for SQLite variable limits)
    unique_ids = list(
        dict.fromkeys(mid for d in dupes for mid in (d["id_a"], d["id_b"]))
    )
    meta_by_id: dict[Any, tuple[Any, Any, Any]] = {}
    chunk_size = 500
    for start in range(0, len(unique_ids), chunk_size):
        chunk = unique_ids[start : start + chunk_size]
        placeholders = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"SELECT id, access_count, pinned, tier FROM memories WHERE id IN ({placeholders})",
            chunk,
        ).fetchall()
        for r in rows:
            meta_by_id[r[0]] = (r[1], r[2], r[3])

    suggestions = []
    for d in dupes:
        # Determine which to keep: pinned wins, then higher access_count
        row_a = meta_by_id.get(d["id_a"])
        row_b = meta_by_id.get(d["id_b"])

        if not row_a or not row_b:
            continue

        acc_a, pinned_a, tier_a = row_a
        acc_b, pinned_b, tier_b = row_b

        # Pinned always wins
        if pinned_a and not pinned_b:
            keep, merge = d["id_a"], d["id_b"]
        elif pinned_b and not pinned_a:
            keep, merge = d["id_b"], d["id_a"]
        # Higher access wins
        elif (acc_a or 0) >= (acc_b or 0):
            keep, merge = d["id_a"], d["id_b"]
        else:
            keep, merge = d["id_b"], d["id_a"]

        suggestions.append(
            {
                "keep": keep,
                "merge": merge,
                "similarity": d["similarity"],
                "type": d["type"],
            }
        )

    return suggestions


# ---------------------------------------------------------------------------
# Stats
# ---------------------------------------------------------------------------


def consolidation_stats(conn: AnyConnection) -> dict:
    """Return consolidation-related statistics."""
    import sys

    if not sys.modules[__name__].CONSOLIDATION_ENABLED:
        return {"enabled": False}

    try:
        # Single full-table scan for count, content hash distribution, and tags
        rows = conn.execute(
            "SELECT content, tags FROM memories WHERE deleted_at IS NULL"
        ).fetchall()
        total = len(rows)

        hashes: dict[bytes, int] = {}
        norm_fn = _normalize_text
        sha256 = hashlib.sha256
        all_tags = set()
        seen_valid_tag_strs: set[str] = set()
        for content, tags_str in rows:
            h = sha256(norm_fn(content or "").encode()).digest()
            hashes[h] = hashes.get(h, 0) + 1
            if not isinstance(tags_str, str):
                continue
            if tags_str in seen_valid_tag_strs:
                continue
            try:
                tags = json.loads(tags_str)
                if isinstance(tags, list):
                    all_tags.update(tags)
                    seen_valid_tag_strs.add(tags_str)
            except (json.JSONDecodeError, TypeError):
                logger.warning("consolidation: failed to parse tags for stats, skipping entry")

        exact_groups = 0
        exact_dupes = 0
        for cnt in hashes.values():
            if cnt > 1:
                exact_groups += 1
                exact_dupes += cnt - 1

        return {
            "enabled": True,
            "total_notes": total,
            "exact_duplicate_groups": exact_groups,
            "exact_duplicate_count": exact_dupes,
            "unique_tags": len(all_tags),
        }
    except sqlite3.OperationalError:
        return {"enabled": True, "error": "consolidation stats unavailable"}


# ---------------------------------------------------------------------------
# Consolidation State Transitions (Rule 1 & Rule 19 compliant)
# ---------------------------------------------------------------------------


def transition_consolidation_state(
    conn: AnyConnection,
    memory_ids: list[str],
    new_state: str,
    *,
    dry_run: bool = True,
    max_batch: int = 500,
    tenant_id: str | None = None,
) -> dict[str, Any]:
    """Transition ``memories.consolidation_state`` in bounded batches without deleting content.

    Valid transitions:
      - ``'working'`` -> ``'consolidated'``
      - ``'working'`` -> ``'archived'`` (only when explicitly archived)
      - ``'consolidated'`` -> ``'archived'`` (only when explicitly archived)

    Routes all writes strictly through ``save.pipeline.update_memory_columns_batch``
    (Rule 1) and preserves memory content/rows intact (Rule 19). Dry-run mode is
    strictly read-only and reports how many memories would transition.
    """
    if new_state not in ("consolidated", "archived"):
        raise ValueError(
            f"Invalid target consolidation_state {new_state!r}; "
            "expected 'consolidated' or 'archived'"
        )
    safe_batch = max(0, int(max_batch))
    # Deduplicate deterministically preserving first-seen order
    seen: set[str] = set()
    unique_ids: list[str] = []
    for mid in memory_ids:
        if mid and mid not in seen:
            seen.add(mid)
            unique_ids.append(mid)

    result: dict[str, Any] = {
        "target_state": new_state,
        "dry_run": bool(dry_run),
        "requested": len(unique_ids),
        "eligible": 0,
        "would_transition": 0,
        "updated": 0,
        "capped": False,
        "max_batch": safe_batch,
    }
    if not unique_ids or safe_batch == 0:
        return result

    cols = {row[1] for row in conn.execute("PRAGMA table_info(memories)").fetchall()}
    if "consolidation_state" not in cols:
        result["skipped_reason"] = "missing_consolidation_state_column"
        return result

    has_deleted = "deleted_at" in cols
    has_tenant = "tenant_id" in cols and tenant_id is not None

    eligible_ids: list[str] = []
    chunk_size = 900
    for start in range(0, len(unique_ids), chunk_size):
        chunk = unique_ids[start : start + chunk_size]
        ph = ",".join("?" for _ in chunk)
        where_parts = [f"id IN ({ph})"]
        params: list[Any] = list(chunk)
        if has_deleted:
            where_parts.append("deleted_at IS NULL")
        if has_tenant:
            where_parts.append("tenant_id = ?")
            params.append(tenant_id)
        rows = conn.execute(
            f"SELECT id, consolidation_state FROM memories "
            f"WHERE {' AND '.join(where_parts)}",
            params,
        ).fetchall()
        for mid, cur_state in rows:
            effective_state = cur_state if cur_state in VALID_CONSOLIDATION_STATES else "working"
            if new_state in ALLOWED_CONSOLIDATION_TRANSITIONS.get(effective_state, ()):
                eligible_ids.append(mid)

    eligible_ids.sort()
    if len(eligible_ids) > safe_batch:
        result["capped"] = True
        target_ids = eligible_ids[:safe_batch]
    else:
        target_ids = eligible_ids

    result["eligible"] = len(eligible_ids)
    result["would_transition"] = len(target_ids)
    if dry_run or not target_ids:
        return result

    from save.pipeline import _UPDATABLE_MEMORY_COLUMNS, update_memory_columns_batch

    if "consolidation_state" not in _UPDATABLE_MEMORY_COLUMNS:
        msg = (
            "consolidation_state is not allowlisted in "
            "save.pipeline._UPDATABLE_MEMORY_COLUMNS; refusing raw UPDATE "
            "to preserve Rule 1 compliance"
        )
        logger.error(msg)
        result["blocked_reason"] = msg
        return result

    updated = update_memory_columns_batch(
        conn,
        target_ids,
        {"consolidation_state": new_state},
        tenant_id=tenant_id if has_tenant else None,
        require_not_deleted=has_deleted,
    )
    conn.commit()
    result["updated"] = updated
    return result


def archive_memories_via_consolidation(
    conn: AnyConnection,
    memory_ids: list[str],
    *,
    dry_run: bool = True,
    max_batch: int = 500,
    tenant_id: str | None = None,
) -> dict[str, Any]:
    """Explicitly mark memories as ``consolidation_state='archived'`` without deleting content."""
    return transition_consolidation_state(
        conn,
        memory_ids,
        "archived",
        dry_run=dry_run,
        max_batch=max_batch,
        tenant_id=tenant_id,
    )


# ---------------------------------------------------------------------------
# Episodic-to-Semantic Compaction (Sleep-Time Consolidation)
# ---------------------------------------------------------------------------


def compact_episodic_traces(
    conn: AnyConnection,
    min_steps: int = 4,
    db_path: str | None = None,
    tenant_id: str = "default",
    save_to_db: bool = False,
) -> list[dict]:
    """Sleep-time consolidation: clusters granular episodic steps into high-density semantic notes.

    1. Groups episodic memory records by session_id / trajectory_id / title_slug.
    2. Identifies key goals, observations, state transitions, and outcomes.
    3. Synthesizes a structured consolidation summary with provenance tracking (derived_from_ids).
    4. Routes writes through save_memory (Rule 1) while preserving raw episodic traces (Rule 19).
    5. Returns list of synthesized consolidation notes.
    """
    try:
        rows = conn.execute(
            """SELECT id, source_file, content, created_at, category, tags
               FROM memories
               WHERE deleted_at IS NULL
                 AND (
                     category IN ('sessions', 'events', 'steps')
                     OR content LIKE '%[Trajectory %'
                     OR content LIKE '%Step % Observation:%'
                     OR source_file LIKE '%traj_%'
                     OR source_file LIKE '%session_%'
                 )
               ORDER BY created_at ASC"""
        ).fetchall()
        if not rows:
            return []

        session_groups: dict[str, list[dict]] = {}
        for r in rows:
            mid, s_file, content, created_at, cat, tags_raw = r
            sess_key = None

            # 1. Prefer explicit session/trajectory tag in content header
            if content:
                m = _TRAJ_SESSION_TAG_RE.search(content)
                if m:
                    sess_key = f"traj_{m.group(1)}"
                elif content.startswith("["):
                    m2 = _STEP_HEADER_RE.search(content)
                    if m2:
                        tok = m2.group(1)
                        sess_key = tok if (tok.startswith("traj_") or tok.startswith("session_")) else f"traj_{tok}"

            # 2. Fall back to structured filename prefixes
            if not sess_key and s_file:
                base_name = s_file.split("/")[-1].replace(".md", "")
                parts = base_name.split("_")
                if base_name.startswith("step_") and len(parts) >= 3:
                    sess_key = f"{parts[1]}_{parts[2]}"
                elif any(base_name.startswith(p) for p in ("traj_", "session_", "fact_")):
                    if len(parts) >= 2:
                        sess_key = f"{parts[0]}_{parts[1]}"

            if not sess_key:
                sess_key = s_file or "general_session"

            session_groups.setdefault(sess_key, []).append({
                "id": mid,
                "source_file": s_file,
                "content": content or "",
                "created_at": created_at,
                "category": cat,
            })

        consolidated_results = []
        # Pre-fetch existing consolidated sessions in a single query (O(1) lookup per group)
        existing_consolidated_sessions: set[str] = set()
        try:
            for (c_sfile, c_tags_raw) in conn.execute(
                """SELECT source_file, tags FROM memories
                   WHERE deleted_at IS NULL
                     AND (source_file LIKE '%consolidated_%' OR tags LIKE '%session:%')"""
            ).fetchall():
                if c_sfile:
                    base = c_sfile.split("/")[-1].replace(".md", "")
                    if base.startswith("consolidated_"):
                        existing_consolidated_sessions.add(base[len("consolidated_"):])
                if c_tags_raw:
                    try:
                        t_list = json.loads(c_tags_raw) if c_tags_raw.startswith("[") else [t.strip() for t in c_tags_raw.split(",")]
                        for tag in t_list:
                            if tag.startswith("session:"):
                                existing_consolidated_sessions.add(tag[len("session:"):])
                    except Exception:
                        pass
        except Exception as _e:
            logger.debug("Failed to pre-fetch existing consolidated sessions: %s", _e)

        for sess_key, steps in session_groups.items():
            if len(steps) < min_steps:
                continue

            if sess_key in existing_consolidated_sessions:
                continue

            derived_from_ids = [s["id"] for s in steps]
            goal = None
            status = "UNKNOWN"
            key_facts = []

            for s in steps:
                text = s["content"]
                if not goal:
                    gm = _GOAL_RE.search(text)
                    if gm:
                        g_str = gm.group(1).strip()
                        g_str = _GOAL_SUFFIX_RE.sub("", g_str).strip()
                        goal = g_str
                if "[STATUS:" in text:
                    sm = _STATUS_RE.search(text)
                    if sm:
                        status = sm.group(1).strip()
                elif "[OUTCOME:" in text:
                    sm = _OUTCOME_RE.search(text)
                    if sm:
                        status = sm.group(1).strip()

                obs_m = _STEP_OBS_RE.search(text) if "Observation:" in text else None
                if obs_m:
                    obs_raw = obs_m.group(1).strip()
                    # Extract primary sentence / informative summary (up to 150 chars)
                    first_sent = obs_raw.split(". ")[0].strip()
                    if not first_sent.endswith("."):
                        first_sent += "."
                    obs_text = first_sent if len(first_sent) <= 150 else first_sent[:147] + "..."
                    if obs_text and obs_text not in key_facts:
                        key_facts.append(obs_text)

            summary_lines = [
                f"[Consolidated Session {sess_key}]",
                f"Goal: {goal or 'Unspecified task objective'}",
                f"Outcome Status: {status}",
                f"Total Episodic Steps Consolidated: {len(steps)}",
                "",
                "Key State Transitions & Observations:",
            ]
            for i, f in enumerate(key_facts[:10], 1):
                summary_lines.append(f"{i}. {f}")

            summary_lines.append("")
            summary_lines.append(f"Derived From: {', '.join(derived_from_ids[:20])}")
            consolidated_content = "\n".join(summary_lines)

            consolidated_entry: dict[str, Any] = {
                "session_key": sess_key,
                "goal": goal,
                "status": status,
                "step_count": len(steps),
                "derived_from_ids": derived_from_ids,
                "content": consolidated_content,
            }

            if save_to_db:
                try:
                    from save.pipeline import save_memory
                    saved_id = save_memory(
                        content=consolidated_content,
                        category="sessions",
                        title_slug=f"consolidated_{sess_key}",
                        tags=["consolidated", "sleep-time", f"session:{sess_key}"],
                        importance=4,
                        db_path=db_path,
                        tenant_id=tenant_id,
                        evidence_chain=derived_from_ids,
                        fact_type="derived",
                        epistemic_source="cron",
                    )
                    consolidated_entry["saved_id"] = saved_id
                    if saved_id:
                        consolidated_entry["consolidation_state_transition"] = (
                            transition_consolidation_state(
                                conn,
                                derived_from_ids,
                                "consolidated",
                                dry_run=False,
                                max_batch=max(500, len(derived_from_ids)),
                                tenant_id=tenant_id,
                            )
                        )
                except Exception as e:
                    logger.warning("Failed to save consolidated memory for %s: %s", sess_key, e)

            consolidated_results.append(consolidated_entry)

        return consolidated_results
    except Exception as e:
        logger.error("compact_episodic_traces failed: %s", e, exc_info=True)
        return []


from infra.memory_common import make_lazy_getattr
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from infra.db import AnyConnection


__getattr__ = make_lazy_getattr({"CONSOLIDATION_ENABLED": "consolidation"})
