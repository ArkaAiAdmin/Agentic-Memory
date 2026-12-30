"""Unit tests for reranker.py — lazy-loaded cross-encoder singleton.

Tests get_reranker() singleton behavior, reset_for_tests helper,
and the score normalization function. Does NOT load actual models
(those are heavy tests) — tests module-level invariants instead.
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


os_chdir_done = False


# Wait for tests below without unused spawn worker.


class TestRerankerSingleton(unittest.TestCase):
    def test_get_reranker_returns_instance(self):
        from infra.reranker import get_reranker, reset_reranker_for_tests

        reset_reranker_for_tests()
        r = get_reranker()
        self.assertIsNotNone(r)

    def test_get_reranker_returns_same_instance(self):
        from infra.reranker import get_reranker, reset_reranker_for_tests

        reset_reranker_for_tests()
        r1 = get_reranker()
        r2 = get_reranker()
        self.assertIs(r1, r2)

    def test_reranker_not_loaded_initially(self):
        from infra.reranker import get_reranker, reset_reranker_for_tests

        reset_reranker_for_tests()
        r = get_reranker()
        self.assertFalse(r.is_loaded())

    def test_reranker_load_error_is_none_initially(self):
        from infra.reranker import get_reranker, reset_reranker_for_tests

        reset_reranker_for_tests()
        r = get_reranker()
        self.assertIsNone(r.load_error())

    def test_reranker_backend_is_empty_initially(self):
        from infra.reranker import get_reranker, reset_reranker_for_tests

        reset_reranker_for_tests()
        r = get_reranker()
        self.assertEqual(r.backend(), "")

    def test_reset_creates_new_instance(self):
        from infra.reranker import get_reranker, reset_reranker_for_tests

        reset_reranker_for_tests()
        r1 = get_reranker()
        reset_reranker_for_tests()
        r2 = get_reranker()
        self.assertIsNot(r1, r2)

    def test_normalize_rerank_score_clamps(self):
        from infra.reranker import normalize_rerank_score

        self.assertAlmostEqual(normalize_rerank_score(1.0), 0.731, places=2)
        self.assertAlmostEqual(normalize_rerank_score(-1.0), 0.269, places=2)

    def test_model_ids_are_set(self):
        import infra.reranker as reranker

        self.assertTrue(len(reranker.PRIMARY_MODEL_ID) > 0)
        self.assertTrue(len(reranker.FALLBACK_MODEL_ID) > 0)
        self.assertNotEqual(reranker.PRIMARY_MODEL_ID, reranker.FALLBACK_MODEL_ID)


class TestRerankerScoreTimeout(unittest.TestCase):
    """Tests for the hung-kernel insurance: _score_with_timeout() and the
    new ``timeout`` parameter on Reranker.score(). These tests must not
    actually load the model (that would be slow and require torch) — they
    verify the API contract: empty docs short-circuits, an unloaded
    reranker returns None, and the timeout wrapper is plumbed.
    """

    def test_score_with_empty_docs_returns_empty_list(self):
        """Empty docs list must short-circuit before any model work."""
        from infra.reranker import Reranker

        r = Reranker()
        # Don't call load() — empty docs should return [] before load.
        result = r.score("any query", [], timeout=15.0)
        self.assertEqual(result, [])
        # Also without timeout
        result = r.score("any query", [])
        self.assertEqual(result, [])

    def test_score_without_load_returns_none(self):
        """If load() returns False (sets _load_error), score() must return
        None and not raise. We simulate a load failure by setting the
        internal state directly without actually loading the model."""
        from infra.reranker import Reranker

        r = Reranker()
        # Simulate a failed load without actually trying to load the model.
        r._load_attempted = True
        r._load_error = "simulated load failure"
        # is_loaded() returns False, so score() must short-circuit.
        result = r.score("query", ["doc 1"], timeout=15.0)
        self.assertIsNone(result)
        # Also without timeout
        result = r.score("query", ["doc 1"])
        self.assertIsNone(result)


class TestConfigDeepRerankTimeout(unittest.TestCase):
    """Tests for the new deep_rerank_timeout config field."""

    def test_default_deep_rerank_timeout_is_30_seconds(self):
        """The default timeout must be 30s — long enough for a normal
        deep-rerank call (1-5s) but short enough to bound a hang."""
        from config import get_config

        cfg = get_config()
        self.assertEqual(cfg.deep_rerank_timeout, 30.0)

    def test_deep_rerank_timeout_is_float(self):
        from config import get_config

        cfg = get_config()
        self.assertIsInstance(cfg.deep_rerank_timeout, float)

    def test_deep_rerank_timeout_env_override(self):
        """MEMORY_DEEP_RERANK_TIMEOUT env var must override the default."""
        import os
        from config import reset_config, get_config

        old = os.environ.get("MEMORY_DEEP_RERANK_TIMEOUT")
        try:
            os.environ["MEMORY_DEEP_RERANK_TIMEOUT"] = "5.0"
            reset_config()
            cfg = get_config()
            self.assertEqual(cfg.deep_rerank_timeout, 5.0)
        finally:
            if old is None:
                os.environ.pop("MEMORY_DEEP_RERANK_TIMEOUT", None)
            else:
                os.environ["MEMORY_DEEP_RERANK_TIMEOUT"] = old
            reset_config()


class TestMpsAutoFallback(unittest.TestCase):
    """2026-06-19 MPS hang insurance: on Apple Silicon the deep reranker
    must refuse to load by default (a PyTorch MPS kernel can hang the
    process indefinitely) unless MEMORY_RERANKER_MPS_ENABLED is truthy."""

    OPT_IN_ENV = "MEMORY_RERANKER_MPS_ENABLED"

    def _make_mps_reranker(self):
        from infra.reranker import Reranker

        r = Reranker()
        r._resolve_device = lambda: "mps"  # type: ignore[method-assign]
        return r

    def _stub_backends(self, r, outcome=True):
        r._load_qwen3 = lambda device: outcome  # type: ignore[method-assign]
        r._load_bge = lambda device: outcome  # type: ignore[method-assign]

    def _assert_never_called(self, r):
        called = []

        def boom(*args, **kwargs):
            called.append(True)
            return True

        r._load_qwen3 = boom  # type: ignore[method-assign]
        r._load_bge = boom  # type: ignore[method-assign]
        return called

    def tearDown(self):
        import os

        os.environ.pop(self.OPT_IN_ENV, None)
        if self._prev_disabled is None:
            os.environ.pop("MEMORY_RERANKER_DISABLED", None)
        else:
            os.environ["MEMORY_RERANKER_DISABLED"] = self._prev_disabled

    def setUp(self):
        import os

        self._prev_disabled = os.environ.pop("MEMORY_RERANKER_DISABLED", None)

    def test_mps_refuses_load_by_default(self):
        import os

        os.environ.pop(self.OPT_IN_ENV, None)
        r = self._make_mps_reranker()
        called = self._assert_never_called(r)
        self.assertFalse(r.load())
        self.assertFalse(r.is_loaded())
        self.assertEqual(called, [])
        err = r.load_error() or ""
        self.assertIn("MEMORY_RERANKER_MPS_ENABLED", err)

    def test_mps_falsy_env_also_refuses(self):
        import os

        for value in ("0", "false", "no", "off", ""):
            os.environ[self.OPT_IN_ENV] = value
            r = self._make_mps_reranker()
            self.assertFalse(r.load())
            self.assertIn("MEMORY_RERANKER_MPS_ENABLED", r.load_error() or "")

    def test_mps_loads_when_env_opt_in(self):
        import os

        os.environ[self.OPT_IN_ENV] = "1"
        r = self._make_mps_reranker()
        self._stub_backends(r)
        self.assertTrue(r.load())
        self.assertIsNone(r.load_error())

    def test_mps_truthy_values_opt_in(self):
        import os

        for value in ("1", "true", "yes", "on", " TRUE "):
            os.environ[self.OPT_IN_ENV] = value
            r = self._make_mps_reranker()
            self._stub_backends(r)
            self.assertTrue(r.load(), f"MPS opt-in value rejected: {value!r}")

    def test_cpu_unaffected_without_env(self):
        from infra.reranker import Reranker

        r = Reranker()
        r._resolve_device = lambda: "cpu"  # type: ignore[method-assign]
        self._stub_backends(r)
        self.assertTrue(r.load())
        self.assertIsNone(r.load_error())


if __name__ == "__main__":
    unittest.main()
