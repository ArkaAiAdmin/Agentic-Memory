#!/usr/bin/env python3
"""Parity, edge-case, and performance tests for 10WH AM Wave-4 Lane C.

Verifies ``knowledge_graph.contradiction_detector.detect_contradictions_semantic``
against a pure-Python reference matching baseline ``26600f4b`` across:
  * Seeded antonym, negation, sarcasm, multi-antonym, and clean corpora
  * Asymmetric TECHNICAL_ANTONYMS entries (e.g. start/stop, approve/deny)
  * Asymmetric ANN neighbor hits (both i < j and i > j directions)
  * Dynamic mutation invalidation for TECHNICAL_ANTONYMS cache
  * Contiguous float32 conversion of non-contiguous float64 embeddings
  * Both deterministic usearch (threads=1) and numpy sliding-window fallback
  * Empty, single-item, missing-DB, model-unavailable, tenant-scoped, and
    multi-claim-per-note edge cases
  * Live 1,000-memory overlapping-corpus speedup check
"""
from __future__ import annotations

import datetime
import os
import random
import re
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import numpy as np
import pytest
from usearch.index import Index as OrigUsearchIndex

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) != sys.path[0]:
    sys.path.insert(0, str(REPO_ROOT))

os.environ.setdefault("AGENTIC_MEMORY_DISABLE_EMBED_DAEMON", "1")
os.environ.setdefault("AGENTIC_MEMORY_EMBEDDING_ENABLED", "0")

from infra.db import open_db  # noqa: E402
from infra.memory_common import connection_pool  # noqa: E402
from knowledge_graph import contradiction_detector as cd  # noqa: E402


_BASELINE_POSITIVE_INDICATORS: tuple[str, ...] = (
    "blazing fast",
    "lightning fast",
    "incredibly fast",
    "so stable",
    "super stable",
    "highly stable",
    "perfectly stable",
    "works perfectly",
    "works fine",
    "works great",
    "perfectly fine",
    "amazing",
    "wonderful",
)

_BASELINE_NEGATIVE_INDICATORS: tuple[str, ...] = (
    "crashed",
    "crashes",
    "hung",
    "hangs",
    "failed",
    "fails",
    "broke",
    "breaks",
    "timed out",
    "timeout",
    "garbage",
    "useless",
    "terrible",
    "took 10 seconds",
    "took forever",
    "took a long time",
    "slow as",
)


class _FakeModel:
    def __init__(self, emb: np.ndarray, *, fail: bool = False) -> None:
        self._emb = emb
        self._fail = fail
        self.encode_calls = 0

    def encode(self, texts: list[str], show_progress_bar: bool = False) -> np.ndarray:
        self.encode_calls += 1
        if self._fail:
            raise RuntimeError("synthetic encode failure")
        return self._emb[: len(texts)]


class _FakeSearch:
    def __init__(self, model: _FakeModel | None, *, ready: bool = True) -> None:
        self.model = model
        self._ready = ready

    def wait_for_model(self, timeout_s: float = 60.0) -> bool:
        return self._ready


class _DeterministicUsearchIndex(OrigUsearchIndex):
    """Single-threaded HNSW index for reproducible parity assertions."""

    def add(self, keys: Any, vectors: Any, **kwargs: Any) -> Any:
        kwargs["threads"] = 1
        return super().add(keys, vectors, **kwargs)


def _reference_detect_contradictions_semantic(
    memory_dir: Path | str,
    emb: np.ndarray,
    threshold: float = cd.SEMANTIC_THRESHOLD,
    tenant_id: str | None = None,
    index_cls: type[Any] | None = _DeterministicUsearchIndex,
) -> list[dict[str, Any]]:
    """Pure-Python oracle matching baseline 26600f4b logic."""
    db_path = Path(memory_dir) / "memory.db"
    if not db_path.exists():
        return []
    db = cd.connection_pool.get(str(db_path))
    try:
        db.execute("PRAGMA busy_timeout = 30000;")
        tenant_clause = "AND tenant_id = ?" if tenant_id else ""
        tenant_params = (tenant_id,) if tenant_id else ()
        rows = db.execute(
            "SELECT id, content FROM memories "
            "WHERE (valid_to IS NULL OR valid_to = '') "
            "AND (deleted_at IS NULL OR deleted_at = '') "
            "AND content IS NOT NULL "
            f"{tenant_clause}",
            tenant_params,
        ).fetchall()
    finally:
        cd.safe_close_db(db)

    if not rows:
        return []

    note_claims: list[tuple[Any, str, int]] = []
    claim_texts: list[str] = []
    for nid, content in rows:
        for i, c in enumerate(cd._extract_claims(content)):
            note_claims.append((nid, c, i))
            claim_texts.append(c)
    if not claim_texts:
        return []

    embeddings = np.ascontiguousarray(emb[: len(claim_texts)], dtype=np.float32)
    contradictions: list[dict[str, Any]] = []
    n = len(claim_texts)
    seen_pairs: set[tuple[Any, ...]] = set()

    def _ref_polarity(claim: str) -> tuple[int, int]:
        words = set(re.findall(r"\b[\w']+\b", claim.lower()))
        neg = len(cd.NEGATION_CUES & words)
        aff = len(cd.AFFIRMATION_CUES & words)
        low = claim.lower()
        has_pos = any(p in low for p in _BASELINE_POSITIVE_INDICATORS)
        has_neg = any(p in low for p in _BASELINE_NEGATIVE_INDICATORS)
        if has_pos and has_neg:
            neg += 1
        return neg, aff

    def _ref_check_pair(
        i: int, j: int, sim: float
    ) -> None:
        nid_a, claim_a, _ = note_claims[i]
        nid_b, claim_b, _ = note_claims[j]
        if nid_a == nid_b:
            return
        pair_key = tuple(sorted([nid_a, nid_b]))
        if pair_key in seen_pairs:
            return
        neg_a, aff_a = _ref_polarity(claim_a)
        neg_b, aff_b = _ref_polarity(claim_b)
        polarity_flipped = (neg_a > 0 and neg_b == 0) or (neg_b > 0 and neg_a == 0)
        has_antonym, antonym_evidence = cd._check_antonym_polarity(claim_a, claim_b)
        if not polarity_flipped and not has_antonym:
            return
        seen_pairs.add(pair_key)
        confidence = "high" if sim >= cd.SEMANTIC_HIGH_THRESHOLD else "medium"
        if has_antonym:
            antonym_str = ", ".join(f"{e[0]}<->{e[1]}" for e in antonym_evidence)
            contradictions.append(
                {
                    "source": nid_a,
                    "target": nid_b,
                    "type": "semantic_antonym",
                    "confidence": confidence,
                    "evidence_a": claim_a[:200],
                    "evidence_b": claim_b[:200],
                    "cosine": round(sim, 3),
                    "polarity": f"antonyms=[{antonym_str}] a_neg={neg_a} a_aff={aff_a} | b_neg={neg_b} b_aff={aff_b}",
                }
            )
        else:
            contradictions.append(
                {
                    "source": nid_a,
                    "target": nid_b,
                    "type": "semantic_negation",
                    "confidence": confidence,
                    "evidence_a": claim_a[:200],
                    "evidence_b": claim_b[:200],
                    "cosine": round(sim, 3),
                    "polarity": f"a_neg={neg_a} a_aff={aff_a} | b_neg={neg_b} b_aff={aff_b}",
                }
            )

    if index_cls is not None:
        dim = embeddings.shape[1]
        index = index_cls(ndim=dim, metric="cos")
        index.add(np.arange(n), embeddings)
        for i in range(n):
            res = index.search(embeddings[i], 50)
            for j, dist in zip(res.keys, res.distances):
                j_int = int(j)
                if i == j_int:
                    continue
                sim = 1.0 - float(dist)
                if sim < threshold:
                    continue
                _ref_check_pair(i, j_int, sim)
    else:
        if n > cd.SLIDING_WINDOW_SIZE:
            mat = embeddings - embeddings.mean(axis=0)
            _, _, vt = np.linalg.svd(mat, full_matrices=False)
            sort_key = embeddings @ vt[0]
        else:
            sort_key = np.arange(n, dtype=np.float64)
        sorted_idx = np.argsort(sort_key).tolist()
        window = min(cd.SLIDING_WINDOW_SIZE, n)
        norms = np.linalg.norm(embeddings, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        normed = embeddings / norms
        for i_pos in range(n):
            end = min(i_pos + window, n)
            if end <= i_pos + 1:
                continue
            i = sorted_idx[i_pos]
            js = sorted_idx[i_pos + 1 : end]
            sims = normed[js] @ normed[i]
            for j_local, j in enumerate(js):
                sim = float(sims[j_local])
                if sim < threshold:
                    continue
                _ref_check_pair(i, j, sim)

    return contradictions


def _create_db(tmp_dir: Path, rows: list[tuple[Any, ...]]) -> Path:
    db_path = tmp_dir / "memory.db"
    base_dt = datetime.datetime(2026, 6, 1, 12, 0, tzinfo=datetime.timezone.utc)
    with open_db(db_path) as conn:
        if rows:
            full_rows = []
            for idx, (nid, content, tenant_id, valid_to, deleted_at) in enumerate(rows):
                ts = (base_dt + datetime.timedelta(minutes=idx)).isoformat()
                full_rows.append(
                    (
                        nid,
                        content,
                        "note",
                        "[]",
                        f"{nid}.md",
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


def _make_clustered_embeddings(
    n: int, dim: int = 32, clusters: int = 3, scale: float = 0.03, seed: int = 7
) -> np.ndarray:
    rng = np.random.default_rng(seed)
    centroids = rng.normal(size=(clusters, dim)).astype(np.float32)
    centroids /= np.linalg.norm(centroids, axis=1, keepdims=True)
    emb = np.empty((n, dim), dtype=np.float32)
    for i in range(n):
        v = centroids[i % clusters] + rng.normal(scale=scale, size=dim).astype(np.float32)
        v /= np.linalg.norm(v)
        emb[i] = v
    return emb


@pytest.fixture()
def tmp_mem_dir() -> Any:
    d = Path(tempfile.mkdtemp(prefix="w4c_semantic_"))
    try:
        yield d
    finally:
        connection_pool.clear()
        shutil.rmtree(d, ignore_errors=True)


def test_exact_parity_antonyms_negation_sarcasm_and_clean(tmp_mem_dir: Path) -> None:
    long_pad = "telemetry " * 30  # > 200 chars to verify evidence_a/b truncation
    rows: list[tuple[Any, ...]] = [
        # Direct symmetric antonyms + multi-antonym pair
        ("a0", "The database query execution is fast and remains enabled.", "t0", None, None),
        ("a1", "The database query execution is sluggish and remains disabled.", "t0", None, None),
        # Asymmetric TECHNICAL_ANTONYMS entries (start->end, stop->start; approve->deny)
        ("as0", "The worker scheduler process should start on boot now.", "t0", None, None),
        ("as1", "The worker scheduler process should stop on boot now.", "t0", None, None),
        ("ap0", "The policy engine will approve the incoming request token.", "t0", None, None),
        ("ap1", "The policy engine will deny the incoming request token.", "t0", None, None),
        # Negation polarity flip (including contractions)
        ("ng0", "The replication cluster works reliably under peak traffic.", "t0", None, None),
        ("ng1", "The replication cluster does not work under peak traffic.", "t0", None, None),
        ("ct0", "The ingestion worker is ready for backfill jobs now.", "t0", None, None),
        ("ct1", "The ingestion worker isn't ready for backfill jobs now.", "t0", None, None),
        ("ct2", "The telemetry agent doesn't drop metrics during bursts.", "t0", None, None),
        # Mixed-case / uppercase antonyms
        ("uc0", "The storage engine path is FAST under heavy write load.", "t0", None, None),
        ("uc1", "The storage engine path is SLOW under heavy write load.", "t0", None, None),
        # Sarcasm inversion (positive indicator + negative indicator)
        ("sr0", "The compilation script works perfectly during nightly builds.", "t0", None, None),
        ("sr1", "The compilation script works perfectly but crashed during nightly builds.", "t0", None, None),
        # Multi-claim note (same nid must be skipped; pair dedup across claims)
        (
            "mc0",
            "The primary cache layer is active in production.\n\nThe primary cache layer is inactive in staging.",
            "t0",
            None,
            None,
        ),
        ("mc1", "The primary cache layer is inactive in production.", "t0", None, None),
        # Long claim truncation (>200 chars)
        ("lg0", f"The archive worker {long_pad} is online today.", "t0", None, None),
        ("lg1", f"The archive worker {long_pad} is offline today.", "t0", None, None),
        # Clean identical-polarity notes (must NOT contradict)
        ("cl0", "The metrics collector emits counters every ten seconds.", "t0", None, None),
        ("cl1", "The metrics collector emits histograms every ten seconds.", "t0", None, None),
        # Deleted / expired / other tenant
        ("dl0", "Deleted service is fast right now.", "t0", None, "2026-06-02T00:00:00Z"),
        ("ex0", "Expired service is slow right now.", "t0", "2026-06-02T00:00:00Z", None),
        ("tn1", "Tenant one gateway is allow mode.", "t1", None, None),
        ("tn2", "Tenant two gateway is block mode.", "t2", None, None),
    ]
    _create_db(tmp_mem_dir, rows)
    emb = _make_clustered_embeddings(32, dim=32, clusters=1, scale=0.01, seed=11)
    fake_search = _FakeSearch(_FakeModel(emb))

    for tenant in ("t0", None):
        with patch("infra.embedding_search.get_embedding_search", return_value=fake_search):
            # Deterministic usearch path
            with patch("usearch.index.Index", _DeterministicUsearchIndex):
                oracle = _reference_detect_contradictions_semantic(
                    tmp_mem_dir, emb, threshold=0.65, tenant_id=tenant
                )
                actual = cd.detect_contradictions_semantic(
                    tmp_mem_dir, threshold=0.65, tenant_id=tenant
                )
            assert actual == oracle
            assert len(actual) > 0
            types = {r["type"] for r in actual}
            assert "semantic_antonym" in types
            assert "semantic_negation" in types
            # Ensure same-note pair never emitted
            assert all(r["source"] != r["target"] for r in actual)
            # Ensure asymmetric start/stop and approve/deny were caught
            pairs = {tuple(sorted((r["source"], r["target"]))) for r in actual}
            assert ("as0", "as1") in pairs
            assert ("ap0", "ap1") in pairs
            assert ("sr0", "sr1") in pairs
            assert ("ct0", "ct1") in pairs
            assert ("uc0", "uc1") in pairs
            assert ("cl0", "cl1") not in pairs

            # Sliding-window fallback path
            with patch.dict(sys.modules, {"usearch.index": None}):
                sw_oracle = _reference_detect_contradictions_semantic(
                    tmp_mem_dir, emb, threshold=0.65, tenant_id=tenant, index_cls=None
                )
                sw_actual = cd.detect_contradictions_semantic(
                    tmp_mem_dir, threshold=0.65, tenant_id=tenant
                )
            assert sw_actual == sw_oracle


def test_asymmetric_ann_neighbors_are_not_dropped(tmp_mem_dir: Path) -> None:
    """When j is in i's neighbor list but i is NOT in j's, both i < j and i > j must fire."""
    rows = [
        ("n0", "The gateway cache layer is enabled in production.", "t0", None, None),
        ("n1", "The gateway cache layer is disabled in production.", "t0", None, None),
        ("n2", "The scheduler queue runs in synchronous mode now.", "t0", None, None),
        ("n3", "The scheduler queue runs in asynchronous mode now.", "t0", None, None),
        ("n4", "The metrics pipeline collects telemetry samples cleanly.", "t0", None, None),
    ]
    _create_db(tmp_mem_dir, rows)
    emb = _make_clustered_embeddings(5, dim=16, clusters=1, scale=0.01, seed=3)

    # Directed asymmetric graph:
    # - 0 -> [1] (forward: i < j; 1 does NOT list 0)
    # - 3 -> [2] (reverse: i > j; 2 does NOT list 3)
    # - 4 -> [4] (self only)
    directed = {
        0: ([1, 0], [0.10, 0.0]),
        1: ([1, 4], [0.0, 0.15]),
        2: ([2, 4], [0.0, 0.20]),
        3: ([2, 3], [0.08, 0.0]),
        4: ([4, 1], [0.0, 0.15]),
    }

    class _AsymmetricIndex:
        def __init__(self, ndim: int, metric: str = "cos") -> None:
            self.ndim = ndim
            self.metric = metric
            self.seen_dtype: Any = None
            self.seen_contiguous: bool = False

        def add(self, keys: Any, vectors: np.ndarray) -> None:
            self.seen_dtype = vectors.dtype
            self.seen_contiguous = bool(vectors.flags["C_CONTIGUOUS"])

        def search(self, queries: np.ndarray, k: int) -> SimpleNamespace:
            if queries.ndim == 2:
                ks = [directed[i][0] for i in range(queries.shape[0])]
                ds = [directed[i][1] for i in range(queries.shape[0])]
                return SimpleNamespace(
                    keys=np.asarray(ks, dtype=np.uint64),
                    distances=np.asarray(ds, dtype=np.float32),
                )
            # 1D fallback for reference oracle: identify query row by equality
            for i in range(emb.shape[0]):
                if np.allclose(queries, emb[i]):
                    return SimpleNamespace(
                        keys=np.asarray(directed[i][0], dtype=np.uint64),
                        distances=np.asarray(directed[i][1], dtype=np.float32),
                    )
            raise AssertionError("unexpected query vector")

    # Pass non-contiguous float64 slice to verify contiguous float32 conversion.
    non_contig_f64 = np.asfortranarray(emb.astype(np.float64))
    assert not non_contig_f64.flags["C_CONTIGUOUS"]
    captured: list[_AsymmetricIndex] = []

    def _make_idx(ndim: int, metric: str = "cos") -> _AsymmetricIndex:
        inst = _AsymmetricIndex(ndim, metric)
        captured.append(inst)
        return inst

    fake_search = _FakeSearch(_FakeModel(non_contig_f64))
    with patch("infra.embedding_search.get_embedding_search", return_value=fake_search):
        with patch("usearch.index.Index", _make_idx):
            actual = cd.detect_contradictions_semantic(tmp_mem_dir, threshold=0.65)
        oracle = _reference_detect_contradictions_semantic(
            tmp_mem_dir, emb, threshold=0.65, index_cls=_AsymmetricIndex
        )

    assert actual == oracle
    assert len(actual) == 3
    assert [(r["source"], r["target"], r["type"]) for r in actual] == [
        ("n0", "n1", "semantic_antonym"),
        ("n1", "n4", "semantic_negation"),
        ("n3", "n2", "semantic_antonym"),
    ]
    assert captured[0].seen_dtype == np.float32
    assert captured[0].seen_contiguous is True


def test_edge_cases_empty_single_missing_db_and_model_failures(tmp_mem_dir: Path) -> None:
    # Missing memory.db
    missing_dir = tmp_mem_dir / "does_not_exist"
    fake_search = _FakeSearch(_FakeModel(np.zeros((2, 8), dtype=np.float32)))
    with patch("infra.embedding_search.get_embedding_search", return_value=fake_search):
        assert cd.detect_contradictions_semantic(missing_dir) == []

    # Empty memories table
    _create_db(tmp_mem_dir, [])
    with patch("infra.embedding_search.get_embedding_search", return_value=fake_search):
        assert cd.detect_contradictions_semantic(tmp_mem_dir) == []

    # Single claim (n=1): must return [] without calling model.encode()
    single_dir = tmp_mem_dir / "single"
    single_dir.mkdir()
    _create_db(single_dir, [("s0", "The database server is running smoothly right now.", "t0", None, None)])
    single_model = _FakeModel(np.zeros((2, 8), dtype=np.float32))
    with patch("infra.embedding_search.get_embedding_search", return_value=_FakeSearch(single_model)):
        assert cd.detect_contradictions_semantic(single_dir) == []
    assert single_model.encode_calls == 0

    # Only short unextractable text (no claims)
    short_dir = tmp_mem_dir / "short"
    short_dir.mkdir()
    _create_db(short_dir, [("sh0", "Too short.", "t0", None, None)])
    with patch("infra.embedding_search.get_embedding_search", return_value=fake_search):
        assert cd.detect_contradictions_semantic(short_dir) == []

    # Model not ready / encode raises
    two_dir = tmp_mem_dir / "two"
    two_dir.mkdir()
    _create_db(
        two_dir,
        [
            ("t1", "The worker queue is enabled on node alpha.", "t0", None, None),
            ("t2", "The worker queue is disabled on node alpha.", "t0", None, None),
        ],
    )
    not_ready = _FakeSearch(None, ready=False)
    with patch("infra.embedding_search.get_embedding_search", return_value=not_ready):
        assert cd.detect_contradictions_semantic(two_dir) == []

    failing = _FakeSearch(_FakeModel(np.zeros((2, 8), dtype=np.float32), fail=True))
    with patch("infra.embedding_search.get_embedding_search", return_value=failing):
        assert cd.detect_contradictions_semantic(two_dir) == []


def test_batch_matches_counts_truncation_and_sentinels(tmp_mem_dir: Path) -> None:
    """P1: slice BatchMatches by counts, drop out-of-range keys, and reject NaN distances."""
    rows = [
        ("b0", "The gateway cache layer is enabled in production.", "t0", None, None),
        ("b1", "The gateway cache layer is disabled in production.", "t0", None, None),
        ("b2", "The metrics pipeline collects telemetry samples cleanly.", "t0", None, None),
        ("b3", "The scheduler queue is running in synchronous mode.", "t0", None, None),
    ]
    _create_db(tmp_mem_dir, rows)
    emb = _make_clustered_embeddings(4, dim=16, clusters=1, scale=0.01, seed=19)
    fake_search = _FakeSearch(_FakeModel(emb))

    uint64_max = np.iinfo(np.uint64).max

    class _PaddedBatchIndex:
        def __init__(self, ndim: int, metric: str = "cos") -> None:
            self.ndim = ndim
            self.metric = metric

        def add(self, keys: Any, vectors: np.ndarray) -> None:
            return None

        def search(self, queries: np.ndarray, k: int) -> SimpleNamespace:
            # Row 0: only 1 valid hit (self), tail holds sentinel (1, 0.0) and (999999, nan).
            # Row 1: count=0, tail holds bogus (0, 0.0) that would falsely hit b0.
            # Row 2: count=3 with out-of-range uint64_max and NaN distance inside active slice.
            # Row 3: count=2 with valid hit to b0? No, distance NaN -> must be skipped.
            return SimpleNamespace(
                keys=np.asarray(
                    [
                        [0, 1, 999999, 0],
                        [0, 999999, 0, 0],
                        [2, uint64_max, 1, 0],
                        [3, 0, 1, 0],
                    ],
                    dtype=np.uint64,
                ),
                distances=np.asarray(
                    [
                        [0.0, 0.0, np.nan, 0.0],
                        [0.0, np.nan, 0.0, 0.0],
                        [0.0, 0.0, np.nan, 0.0],
                        [0.0, np.nan, 0.0, 0.0],
                    ],
                    dtype=np.float32,
                ),
                counts=np.asarray([1, 0, 3, 2], dtype=np.int64),
            )

    with patch("infra.embedding_search.get_embedding_search", return_value=fake_search):
        with patch("usearch.index.Index", _PaddedBatchIndex):
            actual = cd.detect_contradictions_semantic(tmp_mem_dir, threshold=0.65)
    assert actual == []


def test_zero_norm_and_nan_embeddings_do_not_emit_nan_contradictions(
    tmp_mem_dir: Path,
) -> None:
    """Zero-norm / NaN embeddings must not emit NaN-cosine contradictions on either path."""
    rows = [
        ("z0", "The database query execution is fast in production.", "t0", None, None),
        ("z1", "The database query execution is slow in production.", "t0", None, None),
        ("z2", "The replication cluster is enabled on cluster alpha.", "t0", None, None),
        ("z3", "The replication cluster is disabled on cluster alpha.", "t0", None, None),
    ]
    _create_db(tmp_mem_dir, rows)
    emb = np.array(
        [
            [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            [np.nan, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            [1.0, 0.01, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        ],
        dtype=np.float32,
    )
    fake_search = _FakeSearch(_FakeModel(emb))

    with patch("infra.embedding_search.get_embedding_search", return_value=fake_search):
        with patch("usearch.index.Index", _DeterministicUsearchIndex):
            actual_ann = cd.detect_contradictions_semantic(tmp_mem_dir, threshold=0.65)
        with patch.dict(sys.modules, {"usearch.index": None}):
            actual_sw = cd.detect_contradictions_semantic(tmp_mem_dir, threshold=0.65)

    for results in (actual_ann, actual_sw):
        assert len(results) == 1
        pair = tuple(sorted((results[0]["source"], results[0]["target"])))
        assert pair == ("z2", "z3")
        assert np.isfinite(results[0]["cosine"])


def test_technical_antonyms_mutation_invalidates_cache(tmp_mem_dir: Path) -> None:
    rows = [
        ("m0", "The renderer output appears crisp during preview.", "t0", None, None),
        ("m1", "The renderer output appears blurry during preview.", "t0", None, None),
    ]
    _create_db(tmp_mem_dir, rows)
    emb = _make_clustered_embeddings(2, dim=16, clusters=1, scale=0.01, seed=5)
    fake_search = _FakeSearch(_FakeModel(emb))

    with patch("infra.embedding_search.get_embedding_search", return_value=fake_search):
        before = cd.detect_contradictions_semantic(tmp_mem_dir)
        assert before == []

        cd.TECHNICAL_ANTONYMS["crisp"] = {"blurry"}
        try:
            after = cd.detect_contradictions_semantic(tmp_mem_dir)
            assert len(after) == 1
            assert after[0]["type"] == "semantic_antonym"
            assert "crisp<->blurry" in after[0]["polarity"]
        finally:
            cd.TECHNICAL_ANTONYMS.pop("crisp", None)

        restored = cd.detect_contradictions_semantic(tmp_mem_dir)
        assert restored == []


def test_technical_antonyms_inplace_set_mutation_readonly_and_lowercase(
    tmp_mem_dir: Path,
) -> None:
    """P2/P3: in-place set mutation invalidates cache, cached maps are read-only, non-lowercase skipped."""
    rows = [
        ("ip0", "The database query execution is fast during peak traffic.", "t0", None, None),
        ("ip1", "The database query execution is gelatinous during peak traffic.", "t0", None, None),
    ]
    _create_db(tmp_mem_dir, rows)
    emb = _make_clustered_embeddings(2, dim=16, clusters=1, scale=0.01, seed=23)
    fake_search = _FakeSearch(_FakeModel(emb))

    with patch("infra.embedding_search.get_embedding_search", return_value=fake_search):
        assert cd.detect_contradictions_semantic(tmp_mem_dir) == []

        cd.TECHNICAL_ANTONYMS["fast"].add("gelatinous")
        try:
            hit = cd.detect_contradictions_semantic(tmp_mem_dir)
            assert len(hit) == 1
            assert "fast<->gelatinous" in hit[0]["polarity"]
        finally:
            cd.TECHNICAL_ANTONYMS["fast"].discard("gelatinous")

        assert cd.detect_contradictions_semantic(tmp_mem_dir) == []

    # Cached dicts must be immutable MappingProxyType instances.
    word_bits, antonym_masks, antonym_tuples = cd._get_antonym_index()
    with pytest.raises(TypeError):
        word_bits["injected"] = 1  # type: ignore[index]
    with pytest.raises(TypeError):
        antonym_masks["injected"] = 1  # type: ignore[index]
    with pytest.raises(TypeError):
        antonym_tuples["injected"] = ("nope",)  # type: ignore[index]

    # Non-lowercase keys/values must not allocate dead bits.
    cd.TECHNICAL_ANTONYMS["MixedKey"] = {"MixedVal"}
    cd.TECHNICAL_ANTONYMS["loweronlytest"] = {"UpperValTest"}
    try:
        wb, am, _ = cd._get_antonym_index()
        assert "mixedkey" not in wb
        assert "MixedKey" not in wb
        assert "mixedval" not in wb
        assert "MixedVal" not in wb
        assert "loweronlytest" in wb
        assert "uppervaltest" not in wb
        assert "UpperValTest" not in wb
        assert am["loweronlytest"] == 0
    finally:
        cd.TECHNICAL_ANTONYMS.pop("MixedKey", None)
        cd.TECHNICAL_ANTONYMS.pop("loweronlytest", None)


def test_get_antonym_index_concurrent_mutations() -> None:
    """P2: concurrent mutation and cache reads must not raise RuntimeError/KeyError."""
    stop = threading.Event()
    errors: list[BaseException] = []

    def _mutator() -> None:
        idx = 0
        try:
            while not stop.is_set():
                key = f"racekey{idx % 4}"
                val = f"raceval{idx % 4}"
                cd.TECHNICAL_ANTONYMS[key] = {val}
                cd.TECHNICAL_ANTONYMS[key].add(f"{val}x")
                cd.TECHNICAL_ANTONYMS.pop(key, None)
                idx += 1
        except BaseException as exc:  # pragma: no cover - asserted empty below
            errors.append(exc)

    def _reader() -> None:
        try:
            for _ in range(200):
                wb, am, at = cd._get_antonym_index()
                assert set(am.keys()) == set(at.keys())
                assert len(wb) > 0
        except BaseException as exc:  # pragma: no cover - asserted empty below
            errors.append(exc)

    threads = [threading.Thread(target=_mutator), threading.Thread(target=_reader), threading.Thread(target=_reader)]
    for t in threads:
        t.start()
    for t in threads[1:]:
        t.join(timeout=10.0)
    stop.set()
    threads[0].join(timeout=10.0)
    for k in [f"racekey{i}" for i in range(4)]:
        cd.TECHNICAL_ANTONYMS.pop(k, None)
    assert errors == []


def test_sliding_window_preserves_float64_precision(tmp_mem_dir: Path) -> None:
    """P3: numpy sliding-window fallback keeps float64 embeddings instead of truncating to float32."""
    rows = [
        ("f0", "The database query execution is fast in production.", "t0", None, None),
        ("f1", "The database query execution is slow in production.", "t0", None, None),
    ]
    _create_db(tmp_mem_dir, rows)
    # Cosine in float64 is ~0.6500000000000001; check that float64 threshold passes cleanly.
    v0 = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float64)
    c = 0.65
    v1 = np.array([c, np.sqrt(1.0 - c * c), 0.0, 0.0], dtype=np.float64)
    emb = np.vstack([v0, v1])
    fake_search = _FakeSearch(_FakeModel(emb))
    expected_f64 = float((v1 / np.linalg.norm(v1)) @ (v0 / np.linalg.norm(v0)))
    assert expected_f64 >= c

    with patch("infra.embedding_search.get_embedding_search", return_value=fake_search):
        with patch.dict(sys.modules, {"usearch.index": None}):
            actual = cd.detect_contradictions_semantic(tmp_mem_dir, threshold=expected_f64)
    assert len(actual) == 1


def test_sliding_window_large_svd_branch_parity(tmp_mem_dir: Path) -> None:
    """Exercise n > SLIDING_WINDOW_SIZE SVD sorting path with exact oracle parity."""
    rng = random.Random(123)
    n = 550
    topics = [
        ("database query execution", "fast", "slow", "enabled", "disabled"),
        ("cache replication layer", "active", "inactive", "online", "offline"),
    ]
    rows: list[tuple[Any, ...]] = []
    for i in range(n):
        topic, w1a, w1b, w2a, _ = topics[i % len(topics)]
        pick = rng.randint(0, 2)
        if pick == 0:
            content = f"The {topic} subsystem is {w1a} and remains {w2a} on cluster node {i % 5}."
        elif pick == 1:
            content = f"The {topic} subsystem is {w1b} and is not {w2a} on cluster node {i % 5}."
        else:
            content = f"The {topic} subsystem handles steady load metrics on cluster node {i % 5}."
        rows.append((f"sw{i}", content, "t0", None, None))
    _create_db(tmp_mem_dir, rows)
    emb = _make_clustered_embeddings(n, dim=32, clusters=2, scale=0.05, seed=123)
    fake_search = _FakeSearch(_FakeModel(emb))

    with patch("infra.embedding_search.get_embedding_search", return_value=fake_search):
        with patch.dict(sys.modules, {"usearch.index": None}):
            actual = cd.detect_contradictions_semantic(tmp_mem_dir, threshold=0.65)
            oracle = _reference_detect_contradictions_semantic(
                tmp_mem_dir, emb, threshold=0.65, index_cls=None
            )
    assert actual == oracle
    assert len(actual) > 0


def test_1k_overlapping_parity_and_speed(tmp_mem_dir: Path) -> None:
    rng = random.Random(42)
    n = 1000
    topics = [
        ("database query execution", "fast", "slow", "enabled", "disabled"),
        ("cache replication layer", "active", "inactive", "online", "offline"),
        ("worker scheduler queue", "synchronous", "asynchronous", "blocking", "nonblocking"),
        ("gateway routing policy", "allow", "block", "open", "closed"),
        ("storage encryption module", "valid", "invalid", "safe", "unsafe"),
    ]
    rows: list[tuple[Any, ...]] = []
    for i in range(n):
        topic, w1a, w1b, w2a, _ = topics[i % len(topics)]
        pick = rng.randint(0, 3)
        if pick == 0:
            content = f"The {topic} subsystem is {w1a} and remains {w2a} in production cluster node {i % 10}."
        elif pick == 1:
            content = f"The {topic} subsystem is {w1b} and is not {w2a} in production cluster node {i % 10}."
        elif pick == 2:
            content = f"The {topic} subsystem works fine but crashed during failover on node {i % 10}."
        else:
            content = f"The {topic} subsystem handles steady throughput metrics reliably on node {i % 10}."
        rows.append((f"n{i}", content, "t0", None, None))
    _create_db(tmp_mem_dir, rows)
    emb = _make_clustered_embeddings(n, dim=64, clusters=5, scale=0.04, seed=42)
    fake_search = _FakeSearch(_FakeModel(emb))

    with patch("infra.embedding_search.get_embedding_search", return_value=fake_search):
        with patch("usearch.index.Index", _DeterministicUsearchIndex):
            # Warmup run to avoid cold-cache jitter on CI runners.
            actual = cd.detect_contradictions_semantic(tmp_mem_dir)
            oracle = _reference_detect_contradictions_semantic(tmp_mem_dir, emb)

            new_times: list[float] = []
            ref_times: list[float] = []
            for _ in range(3):
                t0 = time.perf_counter()
                cd.detect_contradictions_semantic(tmp_mem_dir)
                new_times.append((time.perf_counter() - t0) * 1000)

                t1 = time.perf_counter()
                _reference_detect_contradictions_semantic(tmp_mem_dir, emb)
                ref_times.append((time.perf_counter() - t1) * 1000)

    new_ms = sorted(new_times)[1]
    ref_ms = sorted(ref_times)[1]
    assert actual == oracle
    assert len(actual) > 10_000
    assert new_ms < 2500.0, f"expected fast semantic scan, got {new_ms:.2f} ms"
    assert ref_ms > new_ms * 3.0, (
        f"expected >=3x speedup over reference ({ref_ms:.2f} ms vs {new_ms:.2f} ms)"
    )
