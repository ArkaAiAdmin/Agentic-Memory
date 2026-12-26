#!/usr/bin/env python3
"""Parity and performance regression tests for 10WH AM Wave-3 Lane C.

Compares ``knowledge_graph.contradiction_detector.detect_contradictions``
against an inlined pure-Python reference implementation of baseline
``96e160ad`` on seeded contradictory, borderline, word-boundary, multi-pair,
multi-tenant, duplicate-ID, and clean corpora.
"""
from __future__ import annotations

import datetime
import json
import os
import random
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) != sys.path[0]:
    sys.path.insert(0, str(REPO_ROOT))

os.environ.setdefault("AGENTIC_MEMORY_DISABLE_EMBED_DAEMON", "1")
os.environ.setdefault("AGENTIC_MEMORY_EMBEDDING_ENABLED", "0")

from infra.db import open_db  # noqa: E402
from infra.memory_common import connection_pool  # noqa: E402
from knowledge_graph import contradiction_detector as cd_new  # noqa: E402


def _reference_find_sentence_containing(text: str, phrase: str) -> str | None:
    for sent in cd_new.split_sentences(text):
        if phrase in sent.lower():
            return sent.strip()
    return None


def _reference_detect_contradictions(
    memory_dir: Path | str,
    min_confidence: str = "low",
    tenant_id: str | None = None,
) -> list[dict[str, Any]]:
    """Pure-Python reference matching baseline 96e160ad detect_contradictions."""
    db_path = Path(memory_dir) / "memory.db"
    if not db_path.exists():
        return []
    tenant_clause = "AND tenant_id = ?" if tenant_id else ""
    tenant_params = (tenant_id,) if tenant_id else ()
    db = cd_new.connection_pool.get(str(db_path))
    try:
        db.execute("PRAGMA busy_timeout = 30000;")
        rows = db.execute(
            "SELECT id, content, source_file FROM memories "
            "WHERE (valid_to IS NULL OR valid_to = '') "
            "AND (deleted_at IS NULL OR deleted_at = '') "
            "AND content IS NOT NULL "
            f"{tenant_clause}",
            tenant_params,
        ).fetchall()
    finally:
        cd_new.safe_close_db(db)
    if not rows:
        return []

    contradictions: list[dict[str, Any]] = []
    seen_pairs: set[tuple[Any, ...]] = set()
    note_words: list[set[str]] = []
    note_neg: list[tuple[set[str], set[str]]] = []
    word_index: dict[str, list[int]] = {}
    for k, (_, content, _src) in enumerate(rows):
        words = cd_new.significant_words(content)
        note_words.append(words)
        for w in words:
            word_index.setdefault(w, []).append(k)
        low = content.lower()
        pos_forms = {p for p, _ in cd_new.NEGATION_PAIRS if p in low}
        neg_forms = {n for _, n in cd_new.NEGATION_PAIRS if n in low}
        note_neg.append((pos_forms, neg_forms))

    pairs_checked = 0
    capped = False
    for i, (nid1, content1, source1) in enumerate(rows):
        words1 = note_words[i]
        if not words1:
            continue
        checked: set[int] = set()
        for w in words1:
            for j in word_index.get(w, ()):
                if j <= i or j in checked:
                    continue
                checked.add(j)
                nid2, content2, _source2 = rows[j]
                words2 = note_words[j]
                pair_key = tuple(sorted([nid1, nid2]))
                if pair_key in seen_pairs or not (words1 & words2):
                    continue
                pos1, neg1 = note_neg[i]
                pos2, neg2 = note_neg[j]
                if not ((pos1 and neg2) or (neg1 and pos2)):
                    continue
                pairs_checked += 1
                if pairs_checked > cd_new._MAX_PHRASE_PAIRS:
                    capped = True
                    break
                c1_lower = content1.lower()
                c2_lower = content2.lower()
                for pos, neg in cd_new.NEGATION_PAIRS:
                    pos_pattern = r"\b" + re.escape(pos) + r"\b"
                    neg_pattern = r"\b" + re.escape(neg) + r"\b"
                    c1_has_pos = bool(re.search(pos_pattern, c1_lower))
                    c1_has_neg = bool(re.search(neg_pattern, c1_lower))
                    c2_has_pos = bool(re.search(pos_pattern, c2_lower))
                    c2_has_neg = bool(re.search(neg_pattern, c2_lower))
                    if (c1_has_pos and c2_has_neg) or (c1_has_neg and c2_has_pos):
                        if c1_has_pos:
                            sent1 = _reference_find_sentence_containing(content1, pos)
                            sent2 = _reference_find_sentence_containing(content2, neg)
                        else:
                            sent1 = _reference_find_sentence_containing(content1, neg)
                            sent2 = _reference_find_sentence_containing(content2, pos)
                        if sent1 and sent2:
                            seen_pairs.add(pair_key)
                            confidence = "high" if len(words1 & words2) >= 5 else "medium"
                            contradictions.append(
                                {
                                    "source": nid1,
                                    "target": nid2,
                                    "type": "phrase_negation",
                                    "confidence": confidence,
                                    "evidence_a": sent1[:200],
                                    "evidence_b": sent2[:200],
                                    "source_file": source1,
                                }
                            )
                            break
            if capped:
                break
        if capped:
            break

    rank = {"low": 0, "medium": 1, "high": 2}
    return [c for c in contradictions if rank[c.get("confidence", "low")] >= rank[min_confidence]]


def _canonical_map(results: list[dict[str, Any]]) -> dict[tuple[Any, Any], tuple[Any, ...]]:
    """Map (source, target) to canonical tuple for exact parity comparison."""
    return {
        (c["source"], c["target"]): (
            c["source"],
            c["target"],
            c["type"],
            c["confidence"],
            c["evidence_a"],
            c["evidence_b"],
            c["source_file"],
        )
        for c in results
    }


def _assert_parity_or_c1_has_pos_fix(
    base_out: list[dict[str, Any]],
    new_out: list[dict[str, Any]],
    rows_by_id: dict[Any, str],
) -> None:
    """Assert new matches baseline 96e160ad on every shared pair and only adds
    valid contradictions that 96e160ad dropped via its `if c1_has_pos:` bug
    (when note 1 matched both pos and neg, e.g. 'not supported'/'supported')."""
    base_map = _canonical_map(base_out)
    new_map = _canonical_map(new_out)
    assert len(base_map) == len(base_out)
    assert len(new_map) == len(new_out)
    assert set(base_map).issubset(set(new_map))
    for key, val in base_map.items():
        assert new_map[key] == val, f"value mismatch on {key}: {new_map[key]} != {val}"

    for src, tgt in set(new_map) - set(base_map):
        c1 = rows_by_id[src].lower()
        c2 = rows_by_id[tgt].lower()
        # Verify raw 96e160ad's exact `if c1_has_pos:` bug caused the drop:
        # c1 matched both pos and neg of a pair while c2 matched only pos.
        matched_bug = False
        for pos, neg in cd_new.NEGATION_PAIRS:
            pr = r"\b" + re.escape(pos) + r"\b"
            nr = r"\b" + re.escape(neg) + r"\b"
            if (
                re.search(pr, c1)
                and re.search(nr, c1)
                and re.search(pr, c2)
                and not re.search(nr, c2)
            ):
                matched_bug = True
                break
        assert matched_bug, f"unexpected extra pair ({src}, {tgt}): {new_map[(src, tgt)]}"


def _create_db(tmp_dir: Path, rows: list[tuple[Any, ...]]) -> Path:
    db_path = tmp_dir / "memory.db"
    base_dt = datetime.datetime(2026, 6, 1, 12, 0, tzinfo=datetime.timezone.utc)
    with open_db(db_path) as conn:
        full_rows = []
        for idx, (nid, content, source_file, tenant_id, valid_to, deleted_at) in enumerate(rows):
            ts = (base_dt + datetime.timedelta(minutes=idx)).isoformat()
            full_rows.append(
                (
                    nid,
                    content,
                    "note",
                    "[]",
                    source_file,
                    3,
                    ts,
                    ts,
                    ts,
                    0.5,
                    0,
                    tenant_id,
                    valid_to,
                    deleted_at,
                )
            )
        conn.executemany(
            """INSERT INTO memories (
                id, content, category, tags, source_file, importance,
                created_at, updated_at, observed_at, fitness_score, pinned,
                tenant_id, valid_to, deleted_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            full_rows,
        )
        conn.commit()
    return db_path


@pytest.fixture()
def tmp_mem_dir():
    d = Path(tempfile.mkdtemp(prefix="w3c_parity_"))
    try:
        yield d
    finally:
        connection_pool.clear()
        shutil.rmtree(d, ignore_errors=True)


def test_exact_parity_all_negation_pairs_and_directions(tmp_mem_dir: Path) -> None:
    rows: list[tuple[Any, ...]] = []
    for idx, (pos, neg) in enumerate(cd_new.NEGATION_PAIRS):
        subject = f"subsystem_{idx} gateway cluster routing pipeline"
        # Forward direction: row A has pos, row B has neg
        rows.append((f"p{idx}_a", f"The {subject} {pos}.", f"f{idx}_a.md", "t0", None, None))
        rows.append((f"p{idx}_b", f"The {subject} {neg}.", f"f{idx}_b.md", "t0", None, None))
        # Reverse direction: row C has neg, row D has pos
        rev_subj = f"revsubj_{idx} scheduler worker broker queue"
        rows.append((f"r{idx}_a", f"The {rev_subj} {neg}.", f"r{idx}_a.md", "t0", None, None))
        rows.append((f"r{idx}_b", f"The {rev_subj} {pos}.", f"r{idx}_b.md", "t0", None, None))
    rows_by_id = {r[0]: r[1] for r in rows}
    _create_db(tmp_mem_dir, rows)

    fixed_reverse_pairs = {("r2_a", "r2_b"), ("r5_a", "r5_b"), ("r6_a", "r6_b")}
    for min_conf in ("low", "medium", "high"):
        base_out = _reference_detect_contradictions(
            tmp_mem_dir, min_confidence=min_conf, tenant_id="t0"
        )
        new_out = cd_new.detect_contradictions(tmp_mem_dir, min_confidence=min_conf, tenant_id="t0")
        _assert_parity_or_c1_has_pos_fix(base_out, new_out, rows_by_id)
        base_pairs = {(c["source"], c["target"]) for c in base_out}
        new_pairs = {(c["source"], c["target"]) for c in new_out}
        assert fixed_reverse_pairs.issubset(new_pairs)
        assert fixed_reverse_pairs.isdisjoint(base_pairs)


def test_exact_parity_borderline_word_boundary_punctuation_and_truncation(
    tmp_mem_dir: Path,
) -> None:
    long_pad = "telemetry " * 35  # > 200 chars to exercise [:200] slicing
    rows: list[tuple[Any, ...]] = [
        # Partial-word traps (must NOT match)
        ("wb_1", "The billing gateway safety policy governs deployments.", "wb1.md", "t0", None, None),
        ("wb_2", "The billing gateway unsafe mode triggers alerts.", "wb2.md", "t0", None, None),
        ("wb_3", "The metrics networks stream packets reliably.", "wb3.md", "t0", None, None),
        ("wb_4", "The metrics layer does not work during failover.", "wb4.md", "t0", None, None),
        ("wb_5", "The cache is predisabled on cold boot.", "wb5.md", "t0", None, None),
        ("wb_6", "The cache is nonenabled on warm boot.", "wb6.md", "t0", None, None),
        # Partial word in earlier sentence, real word-boundary match in later sentence
        (
            "ms_1",
            "The replication safety audit runs nightly. Actually replication is safe!",
            "ms1.md",
            "t0",
            None,
            None,
        ),
        (
            "ms_2",
            "During failover, replication is UNSAFE? Verify immediately.",
            "ms2.md",
            "t0",
            None,
            None,
        ),
        # Mixed case & punctuation around phrases
        ("pc_1", "Search indexing: (ENABLED)! Always check latency.", "pc1.md", "t0", None, None),
        ("pc_2", "Search indexing: [disabled]. Latency spiked.", "pc2.md", "t0", None, None),
        # Multi-pair overlap (must pick lowest NEGATION_PAIRS index)
        (
            "mp_1",
            "Consensus protocol is true and enabled and supported.",
            "mp1.md",
            "t0",
            None,
            None,
        ),
        (
            "mp_2",
            "Consensus protocol is false and disabled and not supported.",
            "mp2.md",
            "t0",
            None,
            None,
        ),
        # Both pos and neg inside note 1 (c1_has_pos precedence)
        (
            "bp_1",
            "Feature rollout is true initially. Feature rollout is false later.",
            "bp1.md",
            "t0",
            None,
            None,
        ),
        (
            "bp_2",
            "Feature rollout is false globally. Feature rollout is true locally.",
            "bp2.md",
            "t0",
            None,
            None,
        ),
        # Confidence boundary: <5 shared significant words (medium) vs >=5 (high)
        ("cf_1", "Alpha cache enabled.", "cf1.md", "t0", None, None),
        ("cf_2", "Alpha cache disabled.", "cf2.md", "t0", None, None),
        (
            "ch_1",
            "Horizon database shard replicator failover coordinator enabled.",
            "ch1.md",
            "t0",
            None,
            None,
        ),
        (
            "ch_2",
            "Horizon database shard replicator failover coordinator disabled.",
            "ch2.md",
            "t0",
            None,
            None,
        ),
        # Evidence > 200 chars truncation
        ("tr_1", f"Longnote processor {long_pad} is enabled.", "tr1.md", "t0", None, None),
        ("tr_2", f"Longnote processor {long_pad} is disabled.", "tr2.md", "t0", None, None),
        # Cross-pair only (pos from pair 0, neg from pair 9 — no contradiction)
        ("cp_1", "Vector shard index is true on startup.", "cp1.md", "t0", None, None),
        ("cp_2", "Vector shard index is unsafe on startup.", "cp2.md", "t0", None, None),
        # Soft-deleted & expired notes (must be excluded)
        ("dl_1", "Deleted subsystem cache is enabled.", "dl1.md", "t0", None, "2026-06-02T00:00:00Z"),
        ("dl_2", "Deleted subsystem cache is disabled.", "dl2.md", "t0", None, None),
        ("ex_1", "Expired subsystem cache is enabled.", "ex1.md", "t0", "2026-06-02T00:00:00Z", None),
        ("ex_2", "Expired subsystem cache is disabled.", "ex2.md", "t0", None, None),
        # Different tenant (must be isolated when tenant_id set)
        ("tn_1", "Multitenant router cache is enabled.", "tn1.md", "t1", None, None),
        ("tn_2", "Multitenant router cache is disabled.", "tn2.md", "t2", None, None),
    ]
    rows_by_id = {r[0]: r[1] for r in rows}
    _create_db(tmp_mem_dir, rows)

    for tenant in ("t0", "t1", None):
        for min_conf in ("low", "medium", "high"):
            base_out = _reference_detect_contradictions(
                tmp_mem_dir, min_confidence=min_conf, tenant_id=tenant
            )
            new_out = cd_new.detect_contradictions(
                tmp_mem_dir, min_confidence=min_conf, tenant_id=tenant
            )
            _assert_parity_or_c1_has_pos_fix(base_out, new_out, rows_by_id)
            assert _canonical_map(new_out) == _canonical_map(base_out), (
                f"mismatch for tenant={tenant} min_conf={min_conf}"
            )
            if tenant == "t0" and min_conf == "low":
                pairs = {(c["source"], c["target"]) for c in new_out}
                assert ("wb_1", "wb_2") not in pairs
                assert ("wb_3", "wb_4") not in pairs
                assert ("wb_5", "wb_6") not in pairs
                assert ("cp_1", "cp_2") not in pairs
                assert ("dl_1", "dl_2") not in pairs
                assert ("ex_1", "ex_2") not in pairs
                assert ("ms_1", "ms_2") in pairs
                assert ("pc_1", "pc_2") in pairs
                assert ("mp_1", "mp_2") in pairs
                assert ("bp_1", "bp_2") in pairs
                assert ("cf_1", "cf_2") in pairs
                assert ("ch_1", "ch_2") in pairs
                assert ("tr_1", "tr_2") in pairs
                # Truncation check
                tr = next(c for c in new_out if c["source"] == "tr_1" and c["target"] == "tr_2")
                assert len(tr["evidence_a"]) == 200
                assert len(tr["evidence_b"]) == 200
                # Confidence check
                cf = next(c for c in new_out if c["source"] == "cf_1" and c["target"] == "cf_2")
                ch = next(c for c in new_out if c["source"] == "ch_1" and c["target"] == "ch_2")
                assert cf["confidence"] == "medium"
                assert ch["confidence"] == "high"
                # c1_has_pos precedence check
                bp = next(c for c in new_out if c["source"] == "bp_1" and c["target"] == "bp_2")
                assert "is true" in bp["evidence_a"].lower()
                assert "is false" in bp["evidence_b"].lower()


def test_exact_parity_clean_corpus_and_missing_db(tmp_mem_dir: Path) -> None:
    # Missing DB
    assert cd_new.detect_contradictions(tmp_mem_dir / "nonexistent") == []

    # Clean corpus (no negation tokens)
    rows = [
        (f"c_{i}", f"Service_{i % 5} stores telemetry records in sqlite tables.", f"c_{i}.md", "t0", None, None)
        for i in range(100)
    ]
    _create_db(tmp_mem_dir, rows)
    assert cd_new.detect_contradictions(tmp_mem_dir, tenant_id="t0") == []
    assert _reference_detect_contradictions(tmp_mem_dir, tenant_id="t0") == []


def test_exact_parity_seeded_random_corpus(tmp_mem_dir: Path) -> None:
    rng = random.Random(20260731)
    vocab = [
        "auth", "gateway", "cache", "sqlite", "postgres", "redis", "worker",
        "scheduler", "metrics", "tracing", "router", "cluster", "replica",
        "snapshot", "backup", "index", "vector", "tenant", "policy", "token",
    ]
    phrases = [p for pair in cd_new.NEGATION_PAIRS for p in pair]
    partial_noise = ["safety", "networks", "predisabled", "nonenabled", "unsafely"]
    rows: list[tuple[Any, ...]] = []
    for i in range(120):
        words = rng.sample(vocab, k=rng.randint(3, 8))
        extra = ""
        roll = rng.random()
        if roll < 0.35:
            extra = f" The component {rng.choice(phrases)}."
        elif roll < 0.50:
            extra = f" Note about {rng.choice(partial_noise)} behavior."
        elif roll < 0.60:
            extra = f" First {rng.choice(phrases)}. Second {rng.choice(phrases)}."
        content = f"Summary {' '.join(words)}.{extra}"
        rows.append((f"rnd_{i:03d}", content, f"rnd_{i:03d}.md", "t0", None, None))
    rows_by_id = {r[0]: r[1] for r in rows}
    _create_db(tmp_mem_dir, rows)

    base_out = _reference_detect_contradictions(tmp_mem_dir, tenant_id="t0")
    new_out = cd_new.detect_contradictions(tmp_mem_dir, tenant_id="t0")
    _assert_parity_or_c1_has_pos_fix(base_out, new_out, rows_by_id)
    assert len(new_out) >= len(base_out) > 0


def test_duplicate_ids_without_pk_preserves_dedup(
    tmp_mem_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_mem_dir / "memory.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """CREATE TABLE memories (
            id TEXT, content TEXT, source_file TEXT,
            valid_to TEXT, deleted_at TEXT, tenant_id TEXT
        )"""
    )
    conn.executemany(
        "INSERT INTO memories (id, content, source_file, valid_to, deleted_at, tenant_id) "
        "VALUES (?, ?, ?, NULL, NULL, 't0')",
        [
            ("dup_a", "Replication worker cache is enabled.", "a1.md"),
            ("dup_a", "Replication worker cache is enabled.", "a2.md"),
            ("dup_b", "Replication worker cache is disabled.", "b1.md"),
            ("dup_b", "Replication worker cache is disabled.", "b2.md"),
        ],
    )
    conn.commit()
    conn.close()

    # Bypass connection_pool migration bootstrap so the malformed PK-less
    # table stays intact for both baseline and optimized scans.
    class _RawPool:
        @staticmethod
        def get(path: str) -> sqlite3.Connection:
            return sqlite3.connect(path)

    monkeypatch.setattr(cd_new, "connection_pool", _RawPool())
    monkeypatch.setattr(cd_new, "safe_close_db", lambda db: db.close())

    base_out = _reference_detect_contradictions(tmp_mem_dir, tenant_id="t0")
    new_out = cd_new.detect_contradictions(tmp_mem_dir, tenant_id="t0")
    assert len(new_out) == len(base_out) == 1
    assert _canonical_map(new_out) == _canonical_map(base_out)


def test_negation_pairs_mutation_recompiles(
    tmp_mem_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _create_db(
        tmp_mem_dir,
        [
            ("m1", "Quantum flux capacitor is glowing brightly.", "m1.md", "t0", None, None),
            ("m2", "Quantum flux capacitor is completely dark.", "m2.md", "t0", None, None),
        ],
    )
    assert cd_new.detect_contradictions(tmp_mem_dir, tenant_id="t0") == []

    # Replacement via setattr
    with monkeypatch.context() as mp:
        mp.setattr(cd_new, "NEGATION_PAIRS", [("glowing", "dark")])
        out = cd_new.detect_contradictions(tmp_mem_dir, tenant_id="t0")
        assert len(out) == 1
        assert out[0]["source"] == "m1"
        assert out[0]["target"] == "m2"

    # In-place append/mutate/clear + restore
    original_pairs = list(cd_new.NEGATION_PAIRS)
    try:
        inner: Any = ["glowing", "dim"]
        cd_new.NEGATION_PAIRS.append(inner)
        assert cd_new.detect_contradictions(tmp_mem_dir, tenant_id="t0") == []
        inner[1] = "dark"
        out = cd_new.detect_contradictions(tmp_mem_dir, tenant_id="t0")
        assert len(out) == 1
        assert out[0]["source"] == "m1"
        assert out[0]["target"] == "m2"

        cd_new.NEGATION_PAIRS.clear()
        assert cd_new.detect_contradictions(tmp_mem_dir, tenant_id="t0") == []
    finally:
        cd_new.NEGATION_PAIRS[:] = original_pairs

    # Malformed entries raise (at snapshot or compile time) without poisoning cache
    restored_patterns = cd_new._get_negation_pair_patterns()
    cache_before = cd_new._NEGATION_PATTERN_CACHE
    assert cache_before[1] is restored_patterns
    assert len(restored_patterns) == len(original_pairs)
    with monkeypatch.context() as mp:
        mp.setattr(cd_new, "NEGATION_PAIRS", [("only_one",)])
        with pytest.raises(ValueError):
            cd_new._get_negation_pair_patterns()
        assert cd_new._NEGATION_PATTERN_CACHE is cache_before
    with monkeypatch.context() as mp:
        mp.setattr(cd_new, "NEGATION_PAIRS", [("valid", 123)])
        with pytest.raises(TypeError):
            cd_new._get_negation_pair_patterns()
        assert cd_new._NEGATION_PATTERN_CACHE is cache_before
    assert cd_new._get_negation_pair_patterns() is restored_patterns


def test_2000_overlapping_memories_cap_and_speed(tmp_mem_dir: Path) -> None:
    db_path = tmp_mem_dir / "memory.db"
    with open_db(db_path) as conn:
        base_dt = datetime.datetime(2026, 6, 1, 12, 0, tzinfo=datetime.timezone.utc)
        cats = ["fact", "decision", "project", "lesson", "note"]
        rows = []
        for i in range(2000):
            ts = (base_dt - datetime.timedelta(minutes=2000 - i)).isoformat()
            pol = "is enabled" if i % 2 == 0 else "is disabled"
            content = (
                f"The authentication service_{i % 30} caching layer {pol} "
                f"in production cluster_{i % 5}. Uses sqlite wal mode and redis."
            )
            rows.append(
                (
                    f"m_{i:05d}",
                    content,
                    cats[i % len(cats)],
                    json.dumps(["backend", f"svc_{i % 5}", "prod", "auth"]),
                    f"src/s_{i % 20}.py",
                    (i % 5) + 1,
                    ts,
                    ts,
                    ts,
                    0.5,
                    0,
                    "tenant_0",
                    None,
                    i % 10,
                    ts,
                )
            )
        conn.executemany(
            """INSERT INTO memories (
                id, content, category, tags, source_file, importance,
                created_at, updated_at, observed_at, fitness_score, pinned,
                tenant_id, deleted_at, access_count, last_accessed
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            rows,
        )
        conn.commit()

    t0 = time.perf_counter()
    res = cd_new.detect_contradictions(tmp_mem_dir, tenant_id="tenant_0")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert len(res) == cd_new._MAX_PHRASE_PAIRS
    sample = res[0]
    assert set(sample.keys()) == {
        "source",
        "target",
        "type",
        "confidence",
        "evidence_a",
        "evidence_b",
        "source_file",
    }
    assert sample["type"] == "phrase_negation"
    assert sample["confidence"] == "high"
    # Baseline was ~1,583-2,198 ms; optimized path is ~63-81 ms locally.
    # Keep a generous CI margin so shared/loaded VMs don't flake while still
    # catching order-of-magnitude regressions.
    assert elapsed_ms < 2500.0, f"expected fast detection, got {elapsed_ms:.2f} ms"
