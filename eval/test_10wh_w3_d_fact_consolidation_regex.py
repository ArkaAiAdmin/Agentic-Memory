"""10WH AM Wave-3 Lane D tests: fact extraction & consolidation regex/dedup hoisting."""

from __future__ import annotations

import cProfile
import json
import pstats
import re
import sqlite3
from collections.abc import Sequence
from typing import Any
from unittest.mock import patch

import pytest

import consolidation
from fact import fact_extract


_REF_PUNCT_RE = re.compile(r"[^\w\s]")
_REF_WS_RE = re.compile(r"\s+")


def _ref_normalize(text: str) -> str:
    return _REF_WS_RE.sub(" ", _REF_PUNCT_RE.sub(" ", text.lower())).strip()


def _make_mem_db(
    rows: Sequence[tuple[str, str | None, str | None, float | None]],
) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT, tags TEXT, deleted_at REAL)"
    )
    conn.executemany("INSERT INTO memories VALUES (?, ?, ?, ?)", rows)
    return conn


class TestFactExtractHoistedRegex:
    def test_module_level_compiled_patterns_exist(self) -> None:
        for name in (
            "_SECTION_SPLIT_RE",
            "_SUBJ_LEADING_CONJ_RE",
            "_OBJ_TRAILING_STOP_RE",
            "_CODE_ACTION_RE",
            "_FUNC_DEF_RE",
            "_COPULA_RE",
            "_COPULA_SUBJ_CONJ_RE",
            "_NUMERIC_ONLY_RE",
            "_COLON_DEF_RE",
            "_PLAIN_DASH_RE",
            "_SVO_RE",
            "_TRAILING_COLON_WS_RE",
            "_DESC_TRIVIAL_RE",
            "_DESC_NUMERIC_RE",
        ):
            pat = getattr(fact_extract, name)
            assert isinstance(pat, re.Pattern), f"{name} must be compiled re.Pattern"

    def test_extract_facts_all_layers_and_filters(self) -> None:
        text = (
            "## Search Engine\n\n"
            "**Query Parser:** Handles boolean operators and phrase matching.\n"
            "**Feature Flag:** yes\n"
            "**Count:** 123-456\n"
            "- Cache Layer — Stores hot query plans for fast lookup.\n"
            "AgenticMemory is a cognitive memory engine for coding agents.\n"
            "router.py calls handler.py to dispatch tasks. def dispatch_job(req):\n"
            "The Gateway is a stateless proxy for incoming traffic.\n"
            "Owner Team: Platform engineering group\n"
            "Port Number: 12345\n"
            "The Scheduler builds background jobs and validates schema metadata.\n"
            "- Indexer warms local read pools before peak traffic\n"
        )
        facts = fact_extract.extract_facts(text)
        triples = {(s, p, o) for s, p, o, *_ in facts}

        assert ("Query Parser:", "has_description", "Handles boolean operators and phrase matching") in triples
        assert ("Cache Layer", "has_description", "Stores hot query plans for fast lookup") in triples
        assert ("AgenticMemory", "is_a", "cognitive memory engine") in triples
        assert ("AgenticMemory", "is_a", "cognitive memory engine for coding agents") in triples
        assert ("router.py", "calls", "handler.py") in triples
        assert ("router.py", "defines", "dispatch_job") in triples
        assert ("Owner Team", "has_value", "Platform engineering group") in triples
        assert ("Indexer warms local", "has_description", "Indexer warms local read pools before peak traffic") in triples
        assert ("Scheduler builds background jobs", "validates", "schema metadata") in triples

        # Filters must still drop trivial/numeric-only descriptions & colon values
        assert not any(s.rstrip(":") == "Feature Flag" and o.lower() == "yes" for s, _, o in triples)
        assert not any(s.rstrip(":") == "Count" and o == "123-456" for s, _, o in triples)
        assert not any(s.rstrip(":") == "Port Number" and o == "12345" for s, _, o in triples)

        # Short or empty inputs return []
        assert fact_extract.extract_facts("") == []
        assert fact_extract.extract_facts("too short") == []

    def test_extract_facts_no_runtime_re_escape_or_compile(self) -> None:
        samples = [
            (
                f"Service{i} processes incoming requests and stores metadata in SQLite. "
                f"The Indexer builds inverted indexes and validates schema v{i % 5}."
            )
            for i in range(50)
        ]
        pr = cProfile.Profile()
        pr.enable()
        for s in samples:
            fact_extract.extract_facts(s)
        pr.disable()
        ps = pstats.Stats(pr)
        stats_map: dict[Any, Any] = getattr(ps, "stats")
        re_escape_calls = sum(v[0] for k, v in stats_map.items() if k[2] == "escape")
        re_compile_calls = sum(v[0] for k, v in stats_map.items() if k[2] == "compile")
        assert re_escape_calls == 0
        assert re_compile_calls == 0

    def test_svo_direct_layer_matches_verbs(self) -> None:
        captured: list[tuple[Any, ...]] = []
        fact_extract._layer5d_subject_verb_object(
            "The Worker processes incoming payloads and stores results in Postgres.",
            lambda *args: captured.append(args),
        )
        preds = {(s, p, o) for s, p, o, _ in captured}
        assert ("Worker", "processes", "incoming payloads") in preds


class TestConsolidationNormalizationAndDedup:
    @pytest.mark.parametrize(
        "text",
        [
            "",
            "   \t\n\r\x0b\x0c  ",
            "Hello, World! v2.0 — test: [ok]",
            "ASCII\x1c\x1d\x1e\x1fcontrol\twhitespace\nbreaks",
            "Café naïve résumé — 🚀 emoji! 中文测试 Привет мир",
            "!!!...---___123_abc___",
            "multiple     spaces   and   punctuation;;;:::",
            "UPPER_CASE and lower_case_123",
        ],
    )
    def test_normalize_text_matches_reference(self, text: str) -> None:
        assert consolidation._normalize_text(text) == _ref_normalize(text)

    def test_normalize_text_all_ascii_chars(self) -> None:
        for cp in range(128):
            ch = chr(cp)
            for sample in (ch, f"a{ch}b", f"a {ch} b", f"{ch}a", f"a{ch}"):
                assert consolidation._normalize_text(sample) == _ref_normalize(sample)

    def test_detect_duplicates_exact_and_near_and_unicode(self) -> None:
        rows = [
            ("m2", "Architecture note #1: Fast, reliable indexing — v2.0! 🚀", "[]", None),
            ("m1", "architecture note 1 fast reliable indexing v2 0 🚀", "[]", None),
            ("m3", "the quick brown fox jumps over the lazy dog café", "[]", None),
            ("m4", "the quick brown fox jumps over the lazy dog naïve", "[]", None),
            ("m5", "", "[]", None),
            ("m6", "   !!!   ", "[]", None),
            ("m7", "completely unrelated memory about database migrations", "[]", None),
            ("m8", "architecture note 1 fast reliable indexing v2 0 🚀", "[]", 1234.0),  # deleted
        ]
        conn = _make_mem_db(rows)
        dupes = consolidation.detect_duplicates(conn, threshold=0.80, limit=50)
        by_pair = {(d["id_a"], d["id_b"]): d for d in dupes}

        assert by_pair[("m1", "m2")] == {
            "id_a": "m1",
            "id_b": "m2",
            "similarity": 1.0,
            "type": "exact",
        }
        # Empty + punctuation-only normalize identically
        assert by_pair[("m5", "m6")] == {
            "id_a": "m5",
            "id_b": "m6",
            "similarity": 1.0,
            "type": "exact",
        }
        # 8 shared unique tokens out of 10 unique union tokens => 8/10 = 0.8
        assert by_pair[("m3", "m4")]["type"] == "near"
        assert by_pair[("m3", "m4")]["similarity"] == 0.8
        # Deleted row excluded
        assert not any("m8" in pair for pair in by_pair)

    def test_detect_duplicates_zero_threshold_and_empty_tokens(self) -> None:
        rows = [
            ("a", "alpha beta", None, None),
            ("b", "gamma delta", None, None),
            ("c", "!!!", None, None),
        ]
        conn = _make_mem_db(rows)
        dupes = consolidation.detect_duplicates(conn, threshold=0.0, limit=10)
        assert len(dupes) == 3
        assert all(d["similarity"] == 0.0 and d["type"] == "near" for d in dupes)

    def test_detect_duplicates_over_cap_normalizes_once_and_skips_near(self) -> None:
        rows: list[tuple[str, str | None, str | None, float | None]] = [
            (f"m-{i:04d}", f"Unique note {i} with shared words alpha beta gamma", "[]", None)
            for i in range(501)
        ]
        # Make one exact duplicate pair and one near-duplicate pair (within 1 token)
        rows[0] = ("m-0000", "alpha beta gamma delta epsilon zeta eta theta iota kappa", "[]", None)
        rows[1] = ("m-0001", "Alpha, Beta Gamma Delta Epsilon Zeta Eta Theta Iota Kappa!", "[]", None)
        rows[2] = ("m-0002", "alpha beta gamma delta epsilon zeta eta theta iota lambda", "[]", None)
        conn = _make_mem_db(rows)

        norm_calls = 0
        orig_norm = consolidation._normalize_text

        def counting_norm(text: str) -> str:
            nonlocal norm_calls
            norm_calls += 1
            return orig_norm(text)

        with patch.object(consolidation, "_normalize_text", side_effect=counting_norm):
            dupes = consolidation.detect_duplicates(conn, threshold=0.80, limit=500)

        # Must normalize each row exactly once (501, not 1002)
        assert norm_calls == 501
        # Over 500-row cap: exact dup found, near dup skipped
        assert dupes == [
            {"id_a": "m-0000", "id_b": "m-0001", "similarity": 1.0, "type": "exact"}
        ]

    def test_detect_duplicates_asymmetric_length_exact_threshold(self) -> None:
        rows = [
            ("n4", "alpha beta gamma delta", "[]", None),
            ("n5", "alpha beta gamma delta epsilon", "[]", None),
            ("n3", "alpha beta gamma", "[]", None),
        ]
        conn = _make_mem_db(rows)
        dupes = consolidation.detect_duplicates(conn, threshold=0.80, limit=50)
        # 4/5 = 0.80 exact boundary included; 3/5 = 0.60 and 3/4 = 0.75 excluded
        assert dupes == [
            {
                "id_a": "n4",
                "id_b": "n5",
                "similarity": 0.8,
                "type": "near",
            }
        ]

    def test_consolidation_stats_repeated_unhashable_tags(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setenv("MEMORY_CONSOLIDATION", "1")
        rows: list[tuple[str, str | None, str | None, float | None]] = [
            ("u1", "note one", json.dumps([["nested"]]), None),
            ("u2", "note two", json.dumps([["nested"]]), None),
            ("u3", "note three", json.dumps([{"k": "v"}]), None),
            ("u4", "note four", json.dumps([{"k": "v"}]), None),
            ("u5", "note five", json.dumps(["valid"]), None),
            ("u6", "note six", json.dumps(["valid"]), None),
        ]
        conn = _make_mem_db(rows)

        with caplog.at_level("WARNING", logger=consolidation.logger.name):
            stats = consolidation.consolidation_stats(conn)

        assert stats == {
            "enabled": True,
            "total_notes": 6,
            "exact_duplicate_groups": 0,
            "exact_duplicate_count": 0,
            "unique_tags": 1,
        }
        warn_msgs = [
            r.message
            for r in caplog.records
            if "failed to parse tags for stats" in r.message
        ]
        assert len(warn_msgs) == 4

    def test_consolidation_stats_parity_and_tag_cache(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MEMORY_CONSOLIDATION", "1")
        rows: list[tuple[str, str | None, str | None, float | None]] = [
            ("m1", "Hello, world!", json.dumps(["a", "b"]), None),
            ("m2", "hello world", json.dumps(["a", "b"]), None),  # exact dup + cached tag
            ("m3", "Hello — World!!", json.dumps(["b", "c"]), None),  # 3rd copy in same group
            ("m4", "Second note", "not-json", None),  # malformed tags ignored
            ("m5", "Second, note!", json.dumps(["d"]), None),  # 2nd dup group
            ("m6", "Unique note", None, None),
            ("m7", "Deleted dup", json.dumps(["deleted"]), 999.0),
        ]
        conn = _make_mem_db(rows)

        norm_calls = 0
        orig_norm = consolidation._normalize_text

        def counting_norm(text: str) -> str:
            nonlocal norm_calls
            norm_calls += 1
            return orig_norm(text)

        with patch.object(consolidation, "_normalize_text", side_effect=counting_norm):
            stats = consolidation.consolidation_stats(conn)

        assert norm_calls == 6
        assert stats == {
            "enabled": True,
            "total_notes": 6,
            "exact_duplicate_groups": 2,
            "exact_duplicate_count": 3,  # (3-1) + (2-1)
            "unique_tags": 4,  # a, b, c, d
        }
