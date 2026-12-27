"""Parity, edge-case, mutation, and benchmark tests for AM W6-A _extract_concepts.

Verifies that ``knowledge_graph.kg_extract._extract_concepts`` matches the
verbatim pre-W6-A ``re.search(rf"\\b{re.escape(c)}\\b", text.lower())`` loop
exactly (value, type, deduplication, and iteration order) while achieving
>=10x speedup on a 500-document corpus.
"""

from __future__ import annotations

import re
import statistics
import time
from pathlib import Path
from typing import Iterable

import pytest

from knowledge_graph import kg_extract


def _reference_extract_concepts(
    text: str, keywords: Iterable[str] | None = None
) -> list[tuple[str, str]]:
    """Verbatim pre-W6-A concept extractor used as independent parity oracle."""
    source = kg_extract._CONCEPT_KEYWORDS if keywords is None else keywords
    entities: list[tuple[str, str]] = []
    text_lower = text.lower()
    for concept in source:
        if re.search(rf"\b{re.escape(concept)}\b", text_lower):
            entities.append((concept, "concept"))
    return entities


EDGE_CASES = [
    "",
    "   \n\t  ",
    "No technical words appear in this sentence at all.",
    "Use C++ and Next.js with embedding vector, CI/CD, and node.js API/REST, fine-tuning, zero-shot!",
    "c++17 vs c++ 20 vs C++!",
    "pythonic python3 __python__ python_3 python-3 python.py python/rest PYTHON",
    "cafépython pythoné über-docker docker—kubernetes (k8s) [bm25]",
    "İ Python İSTANBUL",  # Unicode lowercasing expansion (İ -> i\u0307)
    "embedding vector search pipeline hybrid search semantic search mcp server mcp tool",
    "prompt engineering prompt injection retrieval augmented generation agent harness",
    "fly.io next.js ci/cd sm-2 auto-healing last-writer-wins self-directed bi-encoder cross-encoder",
    "a.b.c fly.io.example notfly.io next.js.bak ci/cd/deploy sm-20 sm-2!",
    "PYTHON python Python PyThOn",
    "git github gitlab graphql grpc websocket http tcp udp",
    "machine learning, deep learning, neural network, transformer, attention, bert, gpt, claude, gemini",
    "spo triple; named entity recognition (ner), entity linking, contradiction detection, fact extraction.",
]


def test_module_loaded_from_expected_source() -> None:
    """Guard against accidentally testing an installed copy from another checkout."""
    expected_root = Path(__file__).resolve().parent.parent
    actual_file = Path(kg_extract.__file__).resolve()
    assert expected_root in actual_file.parents, (
        f"kg_extract loaded from {actual_file}, expected under {expected_root}"
    )


def test_default_curated_partition_has_no_overlapping_specials() -> None:
    """Confirm the fast lookahead regex handles every curated special keyword."""
    single, special_re, overlap_patterns = kg_extract._get_concept_partition(
        kg_extract._CONCEPT_KEYWORDS
    )
    expected_single = {
        k for k in kg_extract._CONCEPT_KEYWORDS if re.fullmatch(r"[a-z0-9_]+", k)
    }
    assert single == expected_single
    assert len(single) < len(kg_extract._CONCEPT_KEYWORDS)
    assert special_re is not None
    assert overlap_patterns is None


@pytest.mark.parametrize("text", EDGE_CASES)
def test_exact_parity_edge_cases(text: str) -> None:
    """Optimized extractor must match reference output, types, dedup, and order."""
    expected = _reference_extract_concepts(text)
    actual = kg_extract._extract_concepts(text)
    assert actual == expected
    assert all(isinstance(pair, tuple) and len(pair) == 2 for pair in actual)
    assert len(actual) == len(set(actual))


def test_substring_non_matches_and_overlaps() -> None:
    """Verify word-boundary rejection and non-swallowing overlapping hits."""
    names = {c for c, _ in kg_extract._extract_concepts("pythonic python3 _python")}
    assert "python" not in names

    overlap_names = {
        c
        for c, _ in kg_extract._extract_concepts(
            "embedding vector search pipeline with prompt engineering and mcp tool"
        )
    }
    assert {
        "embedding",
        "vector",
        "embedding vector",
        "search",
        "vector search",
        "pipeline",
        "search pipeline",
        "prompt",
        "prompt engineering",
        "mcp",
        "tool",
        "mcp tool",
    }.issubset(overlap_names)


def test_c_plus_plus_boundary_parity() -> None:
    """Preserve exact regex \\b parity on punctuation-ending keyword 'c++'."""
    assert ("c++", "concept") not in kg_extract._extract_concepts("Use C++ and Rust")
    assert ("c++", "concept") in kg_extract._extract_concepts("Use C++17 and Rust")
    assert kg_extract._extract_concepts(
        "Use C++ and Rust"
    ) == _reference_extract_concepts("Use C++ and Rust")
    assert kg_extract._extract_concepts(
        "Use C++17 and Rust"
    ) == _reference_extract_concepts("Use C++17 and Rust")


def test_every_keyword_standalone_and_delimited_parity() -> None:
    """Check every single keyword against the reference extractor."""
    for kw in kg_extract._CONCEPT_KEYWORDS:
        for sample in (kw, f"prefix {kw} suffix", f"({kw})!", f"{kw}1"):
            assert kg_extract._extract_concepts(
                sample
            ) == _reference_extract_concepts(sample), f"Mismatch for {kw!r} in {sample!r}"


def test_dynamic_concept_keywords_mutation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify cache invalidates on replace, in-place add/remove, same-len swap, and nesting."""
    # Replace global set with overlapping multi-word concepts (nested prefix case).
    nested = {"foo bar", "foo bar baz", "foo", "zero-shot"}
    monkeypatch.setattr(kg_extract, "_CONCEPT_KEYWORDS", nested)
    sample = "Testing foo bar baz with zero-shot learning"
    assert kg_extract._extract_concepts(sample) == _reference_extract_concepts(
        sample, nested
    )
    assert {c for c, _ in kg_extract._extract_concepts(sample)} == {
        "foo",
        "foo bar",
        "foo bar baz",
        "zero-shot",
    }

    # In-place add.
    nested.add("alpha_99")
    sample2 = "alpha_99 and foo bar"
    assert kg_extract._extract_concepts(sample2) == _reference_extract_concepts(
        sample2, nested
    )
    assert ("alpha_99", "concept") in kg_extract._extract_concepts(sample2)

    # Same-length in-place swap (remove 1, add 1).
    nested.remove("alpha_99")
    nested.add("beta_88")
    sample3 = "alpha_99 and beta_88"
    assert kg_extract._extract_concepts(sample3) == _reference_extract_concepts(
        sample3, nested
    )
    assert {c for c, _ in kg_extract._extract_concepts(sample3)} == {"beta_88"}

    # Empty set.
    empty: set[str] = set()
    monkeypatch.setattr(kg_extract, "_CONCEPT_KEYWORDS", empty)
    assert kg_extract._extract_concepts("python rust docker") == []

    # Restore original partition explicitly after monkeypatch tears down.
    monkeypatch.undo()
    assert kg_extract._extract_concepts(
        "Use Python and embedding vector"
    ) == _reference_extract_concepts("Use Python and embedding vector")


def test_speedup_benchmark_500_docs(tmp_path: Path) -> None:
    """Confirm >=10x speedup on a 500-document workload and write benchmark log."""
    corpus = [
        (
            f"Doc {i}: We built a Python and TypeScript microservice using FastAPI, "
            "PostgreSQL, Redis, and Docker on Kubernetes with CI/CD pipelines. "
            "It implements hybrid search using BM25, FTS5, and vector search with "
            "embedding vector cosine similarity for RAG and agent harness observability. "
            "Check C++ and Next.js, fine-tuning, and prompt engineering."
        )
        for i in range(500)
    ]
    # Warm up cache and verify parity on corpus sample.
    for doc in corpus[:5]:
        assert kg_extract._extract_concepts(doc) == _reference_extract_concepts(doc)

    # Also verify full extract_entities matches expectations.
    full_entities = kg_extract.extract_entities(corpus[0])
    full_names = {name for name, etype in full_entities if etype == "concept"}
    assert "python" in full_names
    assert "embedding vector" in full_names
    assert "embedding" in full_names

    before_runs: list[float] = []
    after_runs: list[float] = []
    for _ in range(5):
        t0 = time.perf_counter()
        for doc in corpus:
            _reference_extract_concepts(doc)
        before_runs.append((time.perf_counter() - t0) * 1000.0)

        t0 = time.perf_counter()
        for doc in corpus:
            kg_extract._extract_concepts(doc)
        after_runs.append((time.perf_counter() - t0) * 1000.0)

    before_med = statistics.median(before_runs)
    after_med = statistics.median(after_runs)
    speedup = before_med / after_med

    log_path = tmp_path / "10wh-w6-am-a-bench.log"
    log_path.write_text(
        "\n".join(
            [
                f"kg_extract_file={Path(kg_extract.__file__).resolve()}",
                f"corpus_docs={len(corpus)}",
                f"keywords_total={len(kg_extract._CONCEPT_KEYWORDS)}",
                f"before_ms_runs={[round(x, 2) for x in before_runs]}",
                f"after_ms_runs={[round(x, 2) for x in after_runs]}",
                f"before_median_ms={before_med:.2f}",
                f"after_median_ms={after_med:.2f}",
                f"speedup={speedup:.2f}x",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    assert speedup >= 10.0, (
        f"Expected >=10x speedup, got {speedup:.2f}x "
        f"(before={before_med:.2f}ms, after={after_med:.2f}ms)"
    )
