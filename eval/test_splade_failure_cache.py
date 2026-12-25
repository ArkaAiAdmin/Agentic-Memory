"""CHANGE 1: SPLADE load-failure cache must be retryable + have an offline fallback.

Verifies:
1. A transient load failure is NOT permanently cached: with MEMORY_SPLADE_RETRY
   (default on), the loader re-attempts on a later call, and encode_sparse does
   not return None forever due to a one-time failure.
2. When the model cannot be loaded, encode_sparse returns a NON-EMPTY deterministic
   fallback sparse vector (so the sparse/FTS-hybrid stage stays alive offline).
"""

from __future__ import annotations

import sys
import types

import pytest

import infra.splade_encoder as se


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch):
    """Reset module-level load state + stub torch/transformers cleanly without [ml] extras."""
    fake_torch = types.ModuleType("torch")
    fake_backends = types.SimpleNamespace(mps=types.SimpleNamespace(is_available=lambda: False))
    fake_torch.backends = fake_backends
    monkeypatch.setattr(se, "torch", fake_torch)
    monkeypatch.setattr(se, "_splade_import_error", False)
    monkeypatch.setattr(se, "_splade_load_attempted", False)
    monkeypatch.setattr(se, "_splade_failure_count", 0)
    monkeypatch.setattr(se, "_splade_cooldown_until", 0.0)
    monkeypatch.setattr(se, "_splade_model", None)
    monkeypatch.setattr(se, "_splade_tokenizer", None)
    monkeypatch.setattr(se, "_splade_max_failures", 2)
    monkeypatch.setenv("MEMORY_SPLADE_RETRY", "1")
    monkeypatch.setenv("MEMORY_SPLADE_FALLBACK", "1")
    monkeypatch.setenv("MEMORY_SPLADE_MAX_FAILURES", "2")
    monkeypatch.setenv("MEMORY_SPLADE_BACKOFF_S", "0")
    monkeypatch.setenv("MEMORY_TEST_SPLADE", "1")
    yield
    # restore
    monkeypatch.setattr(se, "_splade_load_attempted", False)
    monkeypatch.setattr(se, "_splade_failure_count", 0)
    monkeypatch.setattr(se, "_splade_cooldown_until", 0.0)


def _install_failing_transformers(monkeypatch, attempts=None):
    """Install a stub transformers module whose from_pretrained always raises."""

    class _Boom:
        def from_pretrained(self, *a, **k):
            if attempts is not None:
                attempts["n"] += 1
            raise RuntimeError("simulated offline load failure")

    fake_cls = _Boom()
    fake_transformers = types.ModuleType("transformers")
    fake_transformers.AutoModelForMaskedLM = fake_cls
    fake_transformers.AutoTokenizer = fake_cls
    monkeypatch.setitem(sys.modules, "transformers", fake_transformers)


def test_fallback_produces_nonempty_tokens(monkeypatch):
    """When the model cannot load, encode_sparse returns a non-empty fallback."""
    _install_failing_transformers(monkeypatch)

    vec = se.encode_sparse("alpha relates to beta")
    assert vec is not None, "sparse stage must not be dead when model unavailable"
    assert len(vec) > 0, "fallback must produce non-empty splade_tokens"
    # Each entry is a (vocab_id, weight) tuple with positive weight.
    assert all(isinstance(v, tuple) and len(v) == 2 and v[1] > 0 for v in vec)
    # Deterministic: same input -> same tokens.
    vec2 = se.encode_sparse("alpha relates to beta")
    assert vec2 == vec, "fallback encoder must be deterministic"


def test_load_failure_not_permanently_cached_with_retry(monkeypatch):
    """With MEMORY_SPLADE_RETRY=1 and MEMORY_SPLADE_BACKOFF_S=0, failures retry immediately."""
    attempts = {"n": 0}
    _install_failing_transformers(monkeypatch, attempts=attempts)

    # First call: attempts once, fails -> fallback (non-empty).
    v1 = se.encode_sparse("hello world")
    assert v1 is not None and len(v1) > 0
    assert attempts["n"] >= 1

    # Drive the bounded retry budget to exhaustion (max_failures=2).
    se.encode_sparse("another text")
    assert attempts["n"] >= 2

    # Now a subsequent call must RE-ATTEMPT (backoff=0, budget reset).
    before = attempts["n"]
    se.encode_sparse("yet another text")
    assert attempts["n"] > before, (
        "load failure was permanently cached; retry did not re-attempt"
    )


def test_positive_backoff_enforces_cooldown(monkeypatch):
    """With MEMORY_SPLADE_BACKOFF_S>0, exhausting retries enters a cooldown window."""
    attempts = {"n": 0}
    monkeypatch.setenv("MEMORY_SPLADE_BACKOFF_S", "60")
    _install_failing_transformers(monkeypatch, attempts=attempts)

    se.encode_sparse("first attempt")
    se.encode_sparse("second attempt")
    assert attempts["n"] == 2
    assert se._splade_cooldown_until > 0.0

    # Within cooldown window, loader must skip reloading and use fallback.
    v = se.encode_sparse("during cooldown")
    assert v is not None and len(v) > 0
    assert attempts["n"] == 2


def test_no_fallback_when_disabled(monkeypatch):
    """If MEMORY_SPLADE_FALLBACK=0, encode_sparse returns None on load failure."""
    monkeypatch.setenv("MEMORY_SPLADE_FALLBACK", "0")
    _install_failing_transformers(monkeypatch)

    assert se.encode_sparse("alpha beta") is None
