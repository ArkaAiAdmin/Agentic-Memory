"""Knowledge-graph backfill functions for the backfill pipeline.

Extracted from backfill_all.py (2026-06-20) as part of the god-module
decomposition. Contains:

- _is_stopword: noise-word filter
- _is_valid_entity: entity quality filter (P3.2)
- _backfill_kg_facts: extract facts from memories into kg_facts
- _backfill_kg_graph: derive kg_entities + kg_edges from kg_facts

Behavior is identical to the inline versions. Re-exported from
backfill_all for backward compat.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import logging

import os
import time

logger = logging.getLogger(__name__)


# English stopwords + technical noise that the regex extraction
# pulls out as "entities" but are useless for knowledge graph queries.
_ENTITY_STOPWORDS = frozenset(
    {
        # English articles, pronouns, demonstratives
        "a",
        "an",
        "the",
        "this",
        "that",
        "these",
        "those",
        "it",
        "its",
        "i",
        "you",
        "he",
        "she",
        "we",
        "they",
        "them",
        "his",
        "her",
        "my",
        "your",
        "our",
        "their",
        "me",
        "us",
        "him",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "being",
        "have",
        "has",
        "had",
        "do",
        "does",
        "did",
        "will",
        "would",
        "should",
        "could",
        "can",
        "may",
        "might",
        "must",
        "shall",
        "ought",
        # Common prepositions / conjunctions
        "of",
        "in",
        "on",
        "at",
        "to",
        "for",
        "with",
        "by",
        "from",
        "as",
        "into",
        "about",
        "between",
        "through",
        "during",
        "before",
        "after",
        "above",
        "below",
        "up",
        "down",
        "out",
        "off",
        "over",
        "under",
        "again",
        "further",
        "and",
        "or",
        "but",
        "if",
        "while",
        "so",
        "than",
        "that",
        "because",
        "although",
        "since",
        "unless",
        "until",
        # Common adverbs / determiners
        "not",
        "no",
        "yes",
        "all",
        "any",
        "some",
        "most",
        "more",
        "less",
        "much",
        "many",
        "few",
        "several",
        "other",
        "such",
        "only",
        "own",
        "same",
        "very",
        "too",
        "also",
        # Markdown / formatting tokens that the regex catches
        "section",
        "header",
        "footer",
        "title",
        "subtitle",
        "code",
        "codeblock",
        "pre",
        "blockquote",
        "table",
        "row",
        "col",
        "item",
        "items",
        "list",
        "note",
        "notes",
        "see",
        "also",
        "example",
        "examples",
        "todo",
        "fixme",
        "xxx",
        "tbd",
        # Common verb forms (less useful as entities on their own)
        "use",
        "used",
        "uses",
        "using",
        "make",
        "makes",
        "made",
        "create",
        "creates",
        "created",
        "creating",
        "have",
        "has",
        "having",
        "include",
        "includes",
        "including",
        "included",
        "set",
        "sets",
        "setting",
        "get",
        "gets",
        "getting",
        "run",
        "runs",
        "running",
        "ran",
        "go",
        "goes",
        "going",
        "went",
        "gone",
        "add",
        "adds",
        "adding",
        "added",
        "remove",
        "removes",
        "removing",
        "removed",
        "delete",
        "deletes",
        "deleting",
        "deleted",
        "update",
        "updates",
        "updating",
        "updated",
        "check",
        "checks",
        "checking",
        "checked",
        "test",
        "tests",
        "testing",
        "tested",
        "find",
        "finds",
        "finding",
        "found",
        "give",
        "gives",
        "giving",
        "gave",
        "given",
        "call",
        "calls",
        "calling",
        "called",
        "try",
        "tries",
        "trying",
        "tried",
        "ask",
        "asks",
        "asking",
        "asked",
        "need",
        "needs",
        "needing",
        "needed",
        "feel",
        "feels",
        "feeling",
        "felt",
        "leave",
        "leaves",
        "leaving",
        "left",
        "put",
        "puts",
        "putting",
        "mean",
        "means",
        "meaning",
        "meant",
        "keep",
        "keeps",
        "keeping",
        "kept",
        "let",
        "lets",
        "letting",
        "begin",
        "begins",
        "beginning",
        "began",
        "begun",
        "help",
        "helps",
        "helping",
        "helped",
        "turn",
        "turns",
        "turning",
        "turned",
        "start",
        "starts",
        "starting",
        "started",
        "show",
        "shows",
        "showing",
        "showed",
        "shown",
        "hear",
        "hears",
        "hearing",
        "heard",
        "play",
        "plays",
        "playing",
        "played",
        "move",
        "moves",
        "moving",
        "moved",
        "live",
        "lives",
        "living",
        "lived",
        "believe",
        "believes",
        "believing",
        "believed",
        "bring",
        "brings",
        "bringing",
        "brought",
        "happen",
        "happens",
        "happening",
        "happened",
        "write",
        "writes",
        "writing",
        "wrote",
        "written",
        "provide",
        "provides",
        "providing",
        "provided",
        "sit",
        "sits",
        "sitting",
        "sat",
        "lose",
        "loses",
        "losing",
        "lost",
        "pay",
        "pays",
        "paying",
        "paid",
        "meet",
        "meets",
        "meeting",
        "met",
        "continue",
        "continues",
        "continuing",
        "continued",
        "learn",
        "learns",
        "learning",
        "learned",
        "learnt",
        "change",
        "changes",
        "changing",
        "changed",
        "lead",
        "leads",
        "leading",
        "led",
        "understand",
        "understands",
        "understanding",
        "understood",
        "watch",
        "watches",
        "watching",
        "watched",
        "follow",
        "follows",
        "following",
        "followed",
        "stop",
        "stops",
        "stopping",
        "stopped",
        "speak",
        "speaks",
        "speaking",
        "spoke",
        "spoken",
        "read",
        "reads",
        "reading",
        "allow",
        "allows",
        "allowing",
        "allowed",
        "spend",
        "spends",
        "spending",
        "spent",
        "grow",
        "grows",
        "growing",
        "grew",
        "grown",
        "open",
        "opens",
        "opening",
        "opened",
        "walk",
        "walks",
        "walking",
        "walked",
        "win",
        "wins",
        "winning",
        "won",
        "offer",
        "offers",
        "offering",
        "offered",
        "remember",
        "remembers",
        "remembering",
        "remembered",
        "consider",
        "considers",
        "considering",
        "considered",
        "appear",
        "appears",
        "appearing",
        "appeared",
        "buy",
        "buys",
        "buying",
        "bought",
        "wait",
        "waits",
        "waiting",
        "waited",
        "serve",
        "serves",
        "serving",
        "served",
        "die",
        "dies",
        "dying",
        "died",
        "send",
        "sends",
        "sending",
        "sent",
        "expect",
        "expects",
        "expecting",
        "expected",
        "build",
        "builds",
        "building",
        "built",
        "stay",
        "stays",
        "staying",
        "stayed",
        "fall",
        "falls",
        "falling",
        "fell",
        "fallen",
        "cut",
        "cuts",
        "cutting",
        "reach",
        "reaches",
        "reaching",
        "reached",
        "kill",
        "kills",
        "killing",
        "killed",
        "remain",
        "remains",
        "remaining",
        "remained",
    }
)


def _is_stopword(name: str) -> bool:
    """Return True if `name` is a noise word that should not be an entity."""
    return name.lower() in _ENTITY_STOPWORDS

def _is_valid_entity(name: str, min_len: int = 3) -> bool:
    """Return True if `name` is a useful entity (not noise).

    Filters:
      - too short (< min_len chars)
      - punctuation-only (no alphanumeric chars)
      - stopword (in _ENTITY_STOPWORDS)
      - starts/ends with non-alphanumeric
      - pure-numeric
    """
    if not name:
        return False
    n = name.strip()
    if len(n) < min_len:
        return False
    if not any(c.isalnum() for c in n):
        return False
    if n.isdigit():
        return False
    if not n[0].isalnum() or not n[-1].isalnum():
        return False
    if _is_stopword(n):
        return False
    return True


def _has_table(conn, name: str) -> bool:
    """Return True if *name* exists in sqlite_master."""
    try:
        return (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
                (name,),
            ).fetchone()
            is not None
        )
    except Exception:
        return False


def _is_kg_extraction_enabled() -> bool:
    """Return False when KG extraction is disabled via env var or config."""
    if os.environ.get("MEMORY_KNOWLEDGE_GRAPH") == "0":
        return False
    try:
        from infra._lazy_imports import get_config

        cfg = get_config()
        if cfg is not None and not bool(getattr(cfg, "knowledge_graph", True)):
            return False
    except Exception:
        pass
    return True


def _current_extraction_mode() -> str:
    """Return the active KG extraction policy string without loading models."""
    llm_enabled = os.environ.get("MEMORY_LLM_EXTRACTION") == "1"
    if not llm_enabled:
        try:
            from infra._lazy_imports import get_config

            cfg = get_config()
            if cfg is not None and bool(getattr(cfg, "llm_extraction", False)):
                llm_enabled = True
        except Exception:
            pass
    if llm_enabled:
        if os.environ.get("MEMORY_LLM_FORCE") == "1":
            base = "llm_force"
        elif os.environ.get("MEMORY_LLM_HYBRID") == "0":
            base = "regex"
        else:
            base = "llm_hybrid"
    else:
        base = "regex"
    include_ops = os.environ.get("MEMORY_FACT_EXTRACTION_INCLUDE_OPERATIONAL") == "1"
    return f"{base}:op1" if include_ops else base


def _content_sha256(content: str) -> str:
    """Return deterministic SHA-256 hex digest for memory content."""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _parse_fact_triples(raw: str | None) -> list[tuple[str, str, str]] | None:
    """Parse serialized JSON triple list from kg_fact_extraction_state."""
    if raw is None:
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(parsed, list):
        return None
    out: list[tuple[str, str, str]] = []
    for item in parsed:
        if not isinstance(item, (list, tuple)) or len(item) != 3:
            return None
        out.append((str(item[0]).lower(), str(item[1]), str(item[2]).lower()))
    return out


def _memories_has_updated_at(conn) -> bool:
    """Return True if the memories table exposes an updated_at column."""
    try:
        cols = {
            r[1] for r in conn.execute("PRAGMA table_info(memories)").fetchall()
        }
        return "updated_at" in cols
    except Exception:
        return False


def _backfill_kg_facts(
    conn,
    commit_every: int = 50,
    progress_every: int = 100,
    *,
    full: bool = False,
):
    """Extract facts from memories into kg_facts.

    2026-06-19 fix: per-batch commits + progress markers.
    PR-7 incremental watermark: in default incremental mode (``full=False``),
    memories whose ``(content_hash, updated_at, extraction_mode)`` already
    match the recorded extraction watermark in ``kg_fact_extraction_state``
    (created by migration 085) are skipped provided all extracted triples (or
    per-memory fact count when triple membership is absent) remain present in
    ``kg_facts``. Disabled or filtered skips are never stamped. Passing
    ``full=True`` re-extracts all eligible memories and refreshes watermarks.
    """
    if not _is_kg_extraction_enabled():
        logger.info("KG backfill skipped (KG extraction disabled)")
        return 0

    try:
        from fact import ensure_facts_schema, index_facts_for_memory

        ensure_facts_schema(conn)
    except Exception as e:
        logger.warning("Cannot initialize KG schema: %s", e)
        return 0

    try:
        _sig = inspect.signature(index_facts_for_memory)
        _accepts_meta = "include_meta" in _sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD
            for p in _sig.parameters.values()
        )
    except (TypeError, ValueError):
        _accepts_meta = False

    has_state_table = _has_table(conn, "kg_fact_extraction_state")
    if not has_state_table:
        logger.warning(
            "kg_fact_extraction_state table missing (run migration 085); "
            "running KG backfill without incremental watermarks"
        )

    current_mode = _current_extraction_mode()
    has_updated_at = _memories_has_updated_at(conn)
    if has_updated_at:
        rows = conn.execute(
            "SELECT id, content, updated_at FROM memories "
            "WHERE deleted_at IS NULL ORDER BY id"
        ).fetchall()
    else:
        rows = [
            (mid, content, None)
            for mid, content in conn.execute(
                "SELECT id, content FROM memories WHERE deleted_at IS NULL ORDER BY id"
            ).fetchall()
        ]

    # state_by_id: memory_id -> (hash, updated_at, facts_count, triples_or_none, mode)
    state_by_id: dict[
        str, tuple[str, str | None, int, list[tuple[str, str, str]] | None, str]
    ] = {}
    existing_fact_counts: dict[str, int] = {}
    existing_triples: set[tuple[str, str, str]] = set()
    if not full and has_state_table:
        try:
            for mid, chash, upd_at, fcount, ftriples, emode in conn.execute(
                "SELECT memory_id, content_hash, updated_at, facts_count, "
                "fact_triples, extraction_mode FROM kg_fact_extraction_state"
            ).fetchall():
                state_by_id[mid] = (
                    chash,
                    upd_at,
                    int(fcount or 0),
                    _parse_fact_triples(ftriples),
                    str(emode or "regex"),
                )
            for src_mid, cnt in conn.execute(
                "SELECT source_memory, COUNT(*) FROM kg_facts "
                "WHERE source_memory IS NOT NULL GROUP BY source_memory"
            ).fetchall():
                existing_fact_counts[str(src_mid)] = int(cnt or 0)
            for subj, pred, obj in conn.execute(
                "SELECT subject, predicate, object FROM kg_facts"
            ).fetchall():
                existing_triples.add(
                    (str(subj).lower(), str(pred), str(obj).lower())
                )
        except Exception as e:
            logger.debug("KG watermark load failed; falling back to full pass: %s", e)
            state_by_id.clear()
            existing_fact_counts.clear()
            existing_triples.clear()

    total = len(rows)
    total_facts = 0
    batch_facts = 0
    batch_processed = 0
    skipped = 0
    processed = 0
    errors = 0
    pending_watermarks: list[
        tuple[str, str, str | None, int, str | None, str, float]
    ] = []
    batch_count_deltas: list[tuple[str, int]] = []
    batch_new_triples: list[tuple[str, str, str]] = []
    t_start = time.time()
    logger.info(
        "KG facts backfill: starting on %d memories (mode=%s, policy=%s, commit_every=%d, progress_every=%d)",
        total,
        "full" if full else "incremental",
        current_mode,
        commit_every,
        progress_every,
    )

    def _commit_batch(stage: str) -> None:
        nonlocal total_facts, batch_facts, batch_processed, errors
        try:
            if pending_watermarks and has_state_table:
                conn.executemany(
                    "INSERT OR REPLACE INTO kg_fact_extraction_state "
                    "(memory_id, content_hash, updated_at, facts_count, "
                    "fact_triples, extraction_mode, extracted_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    pending_watermarks,
                )
            conn.commit()
            # Clear pending watermarks and promote counters strictly after commit succeeds.
            pending_watermarks.clear()
            total_facts += batch_facts
            for mid_d, cnt_d in batch_count_deltas:
                existing_fact_counts[mid_d] = max(
                    existing_fact_counts.get(mid_d, 0), cnt_d
                )
            existing_triples.update(batch_new_triples)
        except Exception as e:
            logger.warning("%s commit failed: %s", stage, e)
            try:
                conn.rollback()
            except Exception as rb_err:
                logger.debug("KG batch rollback failed: %s", rb_err)
            errors += batch_processed
            # Facts for this batch were rolled back; drop their watermarks so
            # the next run retries them rather than stamping unpersisted facts.
            pending_watermarks.clear()
        finally:
            batch_facts = 0
            batch_processed = 0
            batch_count_deltas.clear()
            batch_new_triples.clear()

    for i, (mem_id, content, updated_at) in enumerate(rows, start=1):
        if not content or len(content) < 20:
            continue
        norm_updated_at = None if updated_at is None else str(updated_at)
        chash = _content_sha256(content)
        if not full and has_state_table:
            prev = state_by_id.get(mem_id)
            if prev is not None:
                prev_hash, prev_updated_at, prev_facts_count, prev_triples, prev_mode = prev
                if prev_triples is not None:
                    if not prev_triples:
                        facts_present = prev_facts_count == 0
                    else:
                        facts_present = all(
                            triple in existing_triples for triple in prev_triples
                        )
                else:
                    facts_present = (
                        prev_facts_count == 0
                        or existing_fact_counts.get(mem_id, 0) >= prev_facts_count
                    )
                if (
                    prev_hash == chash
                    and prev_updated_at == norm_updated_at
                    and prev_mode == current_mode
                    and facts_present
                ):
                    skipped += 1
                    continue

        sp_name = "kg_mem_sp"
        sp_active = False
        try:
            # Ensure an outer transaction is open so RELEASE SAVEPOINT merges
            # into the batch instead of auto-committing each memory standalone.
            if not getattr(conn, "in_transaction", True):
                conn.execute("BEGIN")
            conn.execute(f"SAVEPOINT {sp_name}")
            sp_active = True
            if _accepts_meta:
                try:
                    result = index_facts_for_memory(
                        conn, mem_id, content, include_meta=True
                    )
                except TypeError as te:
                    if "include_meta" not in str(te):
                        raise
                    result = index_facts_for_memory(conn, mem_id, content)
            else:
                result = index_facts_for_memory(conn, mem_id, content)
            conn.execute(f"RELEASE SAVEPOINT {sp_name}")
            sp_active = False
        except Exception as e:
            if sp_active:
                try:
                    conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                    conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                except Exception as rb_err:
                    logger.debug("KG savepoint rollback failed for %s: %s", mem_id, rb_err)
            errors += 1
            logger.debug("Fact extraction failed for %s: %s", mem_id, e)
            # Do not trigger batch commit on error step.
            if i % progress_every == 0 or i == total:
                elapsed = time.time() - t_start
                rate = i / elapsed if elapsed > 0 else 0
                eta = (total - i) / rate if rate > 0 else 0
                logger.info(
                    "KG facts backfill: %d/%d checked (processed=%d, skipped=%d, %.1f/s, "
                    "%.0fs elapsed, ETA %.0fs, %d facts so far, %d errors)",
                    i, total, processed, skipped, rate, elapsed, eta, total_facts + batch_facts, errors,
                )
            continue

        if isinstance(result, dict) and result.get("skipped"):
            skipped += 1
            if i % progress_every == 0 or i == total:
                elapsed = time.time() - t_start
                rate = i / elapsed if elapsed > 0 else 0
                eta = (total - i) / rate if rate > 0 else 0
                logger.info(
                    "KG facts backfill: %d/%d checked (processed=%d, skipped=%d, %.1f/s, "
                    "%.0fs elapsed, ETA %.0fs, %d facts so far, %d errors)",
                    i, total, processed, skipped, rate, elapsed, eta, total_facts + batch_facts, errors,
                )
            continue

        mem_facts = int(result.get("facts", 0) or 0) if isinstance(result, dict) else 0
        raw_triples = result.get("triples") if isinstance(result, dict) else None
        norm_triples: list[tuple[str, str, str]] | None = None
        triples_json: str | None = None
        if isinstance(raw_triples, (list, tuple)):
            norm_triples = sorted(
                {
                    (str(t[0]).lower(), str(t[1]), str(t[2]).lower())
                    for t in raw_triples
                    if isinstance(t, (list, tuple)) and len(t) == 3
                }
            )
            triples_json = json.dumps(norm_triples, separators=(",", ":"))

        batch_facts += mem_facts
        batch_processed += 1
        processed += 1
        if has_state_table:
            pending_watermarks.append(
                (
                    mem_id,
                    chash,
                    norm_updated_at,
                    mem_facts,
                    triples_json,
                    current_mode,
                    time.time(),
                )
            )
        if mem_facts > 0:
            batch_count_deltas.append((mem_id, mem_facts))
        if norm_triples:
            batch_new_triples.extend(norm_triples)

        # Per-batch commit runs strictly on steps where processed advanced.
        if processed > 0 and processed % commit_every == 0:
            _commit_batch(f"Batch at i={i}")

        # Progress marker
        if i % progress_every == 0 or i == total:
            elapsed = time.time() - t_start
            rate = i / elapsed if elapsed > 0 else 0
            eta = (total - i) / rate if rate > 0 else 0
            logger.info(
                "KG facts backfill: %d/%d checked (processed=%d, skipped=%d, %.1f/s, "
                "%.0fs elapsed, ETA %.0fs, %d facts so far, %d errors)",
                i,
                total,
                processed,
                skipped,
                rate,
                elapsed,
                eta,
                total_facts + batch_facts,
                errors,
            )

    # Final commit
    if pending_watermarks or batch_processed > 0 or batch_facts > 0:
        _commit_batch("Final")
    logger.info(
        "KG facts backfilled: %d facts from %d processed (%d skipped, %d total, %d errors, %.1fs total)",
        total_facts,
        processed,
        skipped,
        total,
        errors,
        time.time() - t_start,
    )
    return total_facts


def _backfill_kg_graph(conn):
    """Derive kg_entities + kg_edges from kg_facts."""
    try:
        has_facts = conn.execute("SELECT COUNT(*) FROM kg_facts").fetchone()[0]
    except Exception as e:
        logger.warning("_backfill_kg_graph failed: %s", e)
        return
    if has_facts == 0:
        return

    # Ensure tables exist
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS kg_entities (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                entity_type TEXT,
                mentions INTEGER DEFAULT 1,
                created_at TEXT,
                updated_at TEXT,
                UNIQUE(name, entity_type)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS kg_edges (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_id INTEGER NOT NULL REFERENCES kg_entities(id),
                target_id INTEGER NOT NULL REFERENCES kg_entities(id),
                relation TEXT NOT NULL DEFAULT 'related_to',
                weight REAL DEFAULT 1.0,
                created_at TEXT,
                valid_at TEXT,
                invalid_at TEXT,
                UNIQUE(source_id, target_id, relation)
            )
        """)
    except Exception as e:
        logger.warning("Cannot create KG tables: %s", e)
        return

    existing_entities = conn.execute("SELECT COUNT(*) FROM kg_entities").fetchone()[0]
    existing_edges = conn.execute("SELECT COUNT(*) FROM kg_edges").fetchone()[0]
    if existing_entities > 0 and existing_edges > 0:
        return

    # 2026-06-19 (P3.2): filter low-quality entities. With ~1,800 facts
    # we were producing ~3,250 entities, most of them noise — single
    # letters, English stopwords, markdown tokens. Add:
    #   1. min_entity_length (default 3 chars)
    #   2. min_entity_mentions (default 2 — must appear in ≥2 facts)
    #   3. stopword list (English + technical noise)
    #   4. punctuation-only filter
    #   5. compute real mention counts (was hardcoded to 1)
    min_len = int(os.environ.get("MEMORY_KG_MIN_ENTITY_LENGTH", "3"))
    # 2026-06-19 P3.2: default to 1 (was 2) — most entities in this corpus
    # are unique to one fact. Raise via MEMORY_KG_MIN_ENTITY_MENTIONS=2
    # for a stricter graph.
    min_mentions = int(os.environ.get("MEMORY_KG_MIN_ENTITY_MENTIONS", "1"))
    # Predicates like "has_description" / "has_value" create long descriptive
    # strings as their object — these are NOT real entities. Default
    # exclusion list keeps the entity graph focused on real concepts.
    # Override with MEMORY_KG_INCLUDE_ALL_PREDICATES=1 to include them.
    exclude_predicates: set[str] = set()
    if os.environ.get("MEMORY_KG_INCLUDE_ALL_PREDICATES") != "1":
        exclude_predicates = {"has_description", "has_value", "deletes", "checks"}

    # Build entities from unique subjects + objects + count mentions.
    # Predicate filter applies to OBJECTS only: a fact like
    # "X has_description Y" has Y as a long descriptive string (not an
    # entity), but X is still a valid subject entity.
    all_facts = conn.execute(
        "SELECT subject, predicate, object, confidence, source_memory FROM kg_facts"
    ).fetchall()
    mention_counts: dict[str, int] = {}
    for subj, pred, obj, _, _ in all_facts:
        # Subject is always a candidate entity
        mention_counts[subj.lower()] = mention_counts.get(subj.lower(), 0) + 1
        # Object is a candidate only if the predicate is structural
        if pred not in exclude_predicates:
            mention_counts[obj.lower()] = mention_counts.get(obj.lower(), 0) + 1

    # Run pattern-based NER over each memory's content to get the
    # correct entity_type for each entity name.  Without this step
    # every entity would be tagged "concept", losing the person/org/
    # place/technology diversity that extract_entities() produces.
    from knowledge_graph.kg_extract import extract_entities

    type_map: dict[str, str] = {}
    source_ids = {row[0] for row in conn.execute(
        "SELECT DISTINCT source_memory FROM kg_facts WHERE source_memory IS NOT NULL"
    ).fetchall()}
    for sid in source_ids:
        row = conn.execute(
            "SELECT content FROM memories WHERE id = ?", (sid,)
        ).fetchone()
        if not row or not row[0]:
            continue
        for name, etype in extract_entities(row[0], min_occurrences=1):
            type_map[name.lower().strip()] = etype

    kept_count = 0
    dropped = {"too_short": 0, "stopword": 0, "punctuation": 0, "low_mentions": 0}
    for name, count in mention_counts.items():
        if not _is_valid_entity(name, min_len=min_len):
            if len(name) < min_len:
                dropped["too_short"] += 1
            elif _is_stopword(name):
                dropped["stopword"] += 1
            else:
                dropped["punctuation"] += 1
            continue
        if count < min_mentions:
            dropped["low_mentions"] += 1
            continue
        try:
            etype = type_map.get(name, "concept")
            conn.execute(
                "INSERT OR IGNORE INTO kg_entities (name, entity_type, mentions, created_at, updated_at) "
                "VALUES (?, ?, ?, datetime('now'), datetime('now'))",
                (name, etype, count),
            )
            kept_count += 1
        except Exception as e:
            logger.warning("_backfill_kg_graph failed: %s", e)

    logger.info(
        "KG entity filter: %d kept, %d dropped (too_short=%d, stopword=%d, "
        "punctuation=%d, low_mentions=%d, min_len=%d, min_mentions=%d, "
        "excluded_object_predicates=%d)",
        kept_count,
        sum(dropped.values()),
        dropped["too_short"],
        dropped["stopword"],
        dropped["punctuation"],
        dropped["low_mentions"],
        min_len,
        min_mentions,
        len(exclude_predicates),
    )

    # Build edges from SPO triples.
    # Predicate filter applies to OBJECTS (matches entity-creation logic).
    entity_ids = {}
    for row in conn.execute("SELECT id, name FROM kg_entities").fetchall():
        entity_ids[row[1].lower()] = row[0]

    seen_edges = set()
    for subj, pred, obj, conf, _ in all_facts:
        # Subject is always a real entity; object is too unless its
        # predicate is in the description-exclude list
        if pred in exclude_predicates:
            continue
        src = entity_ids.get(subj.lower())
        tgt = entity_ids.get(obj.lower())
        if src and tgt and src != tgt:
            edge_key = (src, tgt, pred)  # use real predicate, not "relates_to"
            if edge_key not in seen_edges:
                seen_edges.add(edge_key)
                try:
                    conn.execute(
                        "INSERT OR IGNORE INTO kg_edges "
                        "(source_id, target_id, relation, weight, created_at) "
                        "VALUES (?, ?, ?, ?, datetime('now'))",
                        (src, tgt, pred, conf),
                    )
                except Exception as e:
                    logger.warning("_backfill_kg_graph failed: %s", e)

    # Co-occurrence edges: entities that appear together in the same note
    # get a lightweight "co_occurs" edge so multi-hop traversal can bridge
    # gaps that SPO facts alone miss (e.g. "database" → "postgresql").
    _cooccur_inserted = 0
    _cooccur_seen: set[tuple[int, int, str]] = set()
    for sid in source_ids:
        row = conn.execute(
            "SELECT content FROM memories WHERE id = ?", (sid,)
        ).fetchone()
        if not row or not row[0]:
            continue
        note_entities = []
        for name, _etype in extract_entities(row[0], min_occurrences=1):
            eid = entity_ids.get(name.lower().strip())
            if eid is not None:
                note_entities.append(eid)
        note_entities = list(set(note_entities))
        if len(note_entities) < 2:
            continue
        for i in range(len(note_entities)):
            for j in range(i + 1, len(note_entities)):
                a, b = note_entities[i], note_entities[j]
                for src, tgt in ((a, b), (b, a)):
                    if src == tgt:
                        continue
                    key = (src, tgt, "co_occurs")
                    if key in _cooccur_seen:
                        continue
                    _cooccur_seen.add(key)
                    try:
                        conn.execute(
                            "INSERT OR IGNORE INTO kg_edges "
                            "(source_id, target_id, relation, weight, created_at) "
                            "VALUES (?, ?, ?, ?, datetime('now'))",
                            (src, tgt, "co_occurs", 0.7),
                        )
                        _cooccur_inserted += 1
                    except Exception as e:
                        logger.warning("_backfill_kg_graph co-occur failed: %s", e)

    logger.info(
        "KG graph backfilled: %d entities, %d edges (SPO=%d, co_occurs=%d)",
        kept_count,
        len(seen_edges) + _cooccur_inserted,
        len(seen_edges),
        _cooccur_inserted,
    )
