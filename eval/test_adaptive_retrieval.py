"""Tests for Adaptive Tiered Retrieval — automatic deep_rerank triggering."""

from __future__ import annotations

from search.orchestrator import _COMPLEX_REASONING_RE, _LIST_ENUMERATION_RE


class TestAdaptiveTieredRetrieval:
    """Verify the regex patterns that trigger adaptive tiered retrieval."""

    def test_compare_triggers_complex(self):
        assert _COMPLEX_REASONING_RE.search("Compare the memory systems")

    def test_contrast_triggers_complex(self):
        assert _COMPLEX_REASONING_RE.search("Contrast approaches to caching")

    def test_why_triggers_complex(self):
        assert _COMPLEX_REASONING_RE.search("Why did the system fail?")

    def test_how_does_triggers_complex(self):
        assert _COMPLEX_REASONING_RE.search("How does the search work?")

    def test_explain_triggers_complex(self):
        assert _COMPLEX_REASONING_RE.search("Explain the architecture")

    def test_audit_triggers_complex(self):
        assert _COMPLEX_REASONING_RE.search("Audit the security posture")

    def test_analyze_triggers_complex(self):
        assert _COMPLEX_REASONING_RE.search("Analyze performance bottlenecks")

    def test_summarize_all_triggers_complex(self):
        assert _COMPLEX_REASONING_RE.search("Summarize all sessions this week")

    def test_reconstruct_triggers_complex(self):
        assert _COMPLEX_REASONING_RE.search("Reconstruct the timeline")

    def test_simple_query_does_not_trigger(self):
        assert not _COMPLEX_REASONING_RE.search("find my notes about python")

    def test_list_query_does_not_trigger(self):
        assert not _COMPLEX_REASONING_RE.search("list memories")

    def test_list_enumeration_expands_limit(self):
        """List/sequence queries should expand the retrieval limit to 30."""
        assert _LIST_ENUMERATION_RE.search("list all sessions")
        assert _LIST_ENUMERATION_RE.search("sequence of events")
        assert _LIST_ENUMERATION_RE.search("steps in the process")
        assert _LIST_ENUMERATION_RE.search("phases of the project")
        assert _LIST_ENUMERATION_RE.search("chronological order")

    def test_non_list_query_does_not_expand(self):
        assert not _LIST_ENUMERATION_RE.search("what is the database password")

    def test_reconstruct_in_list_pattern(self):
        assert _LIST_ENUMERATION_RE.search("reconstruct the conversation")

    def test_mention_only_pattern(self):
        assert _LIST_ENUMERATION_RE.search("mention only the key decisions")

    def test_how_did_pattern(self):
        assert _LIST_ENUMERATION_RE.search("how did the incident unfold")

    def test_light_mode_does_not_expand_list_limit_to_30(self, tmp_path):
        """Lightweight hook searches (light=True) must respect their small limit."""
        import sqlite3
        from eval._fixtures import bootstrap_temp_db_clean
        from search.orchestrator import search_memories

        db_path = tmp_path / "memory.db"
        bootstrap_temp_db_clean(db_path)
        topics = [
            "alpha authentication oauth token refresh workflow",
            "beta sqlite wal checkpoint compaction tuning",
            "gamma react fiber reconciliation render scheduling",
            "delta rust tokio async runtime cancellation",
            "epsilon webpack esbuild tree shaking bundle",
            "zeta docker container network bridge isolation",
            "eta kubernetes pod autoscaling memory limits",
            "theta postgres btree index vacuum bloat",
        ]
        conn = sqlite3.connect(str(db_path))
        try:
            for i, topic in enumerate(topics):
                conn.execute(
                    "INSERT INTO memories (id, content, source_file, tags, created_at, updated_at, observed_at, tenant_id) "
                    "VALUES (?, ?, ?, '[]', datetime('now'), datetime('now'), datetime('now'), 'default')",
                    (
                        f"lessons/session-event-{i}",
                        f"Session event {i}: {topic}",
                        f"lessons/session-event-{i}.md",
                    ),
                )
            conn.commit()
        finally:
            conn.close()

        light_res = search_memories(
            db_path=db_path,
            query="list all session events",
            limit=3,
            include_global=False,
            light=True,
        )
        full_res = search_memories(
            db_path=db_path,
            query="list all session events",
            limit=3,
            include_global=False,
            light=False,
        )
        assert len(light_res["results"]) == 3
        assert len(full_res["results"]) > 3
