"""LLM provider abstraction for local model inference.

S3 (Local SLM Support): enables running fact extraction and
contradiction scoring against local Small Language Models served by
Ollama, Llama.cpp, or HuggingFace transformers. The previous
implementation only supported HuggingFace, which requires ~5GB of
dependencies and a GPU/MPS device. The new abstraction makes it
trivial to add a new provider.

Providers
---------
- ``OllamaProvider``: HTTP API to a local Ollama server (default
  ``http://localhost:11434``). Zero Python deps beyond ``urllib``.
  Recommended for most users — Ollama is a one-line install and
  handles model download/quantization.
- ``LlamaCppProvider``: HTTP API to a local llama.cpp ``server``
  binary. Same JSON schema as Ollama's ``/completion`` endpoint.
  Use when you want to run a specific GGUF model without Ollama.
- ``OpenAICompatibleProvider``: HTTP client for any OpenAI-compatible
  local server (LM Studio, llama.cpp OpenAI-compat mode, vLLM, TGI).
  Uses the ``/v1/chat/completions`` endpoint.
- ``HuggingFaceProvider``: in-process transformers (the original
  implementation). Requires ``transformers`` + ``torch``. Best when
  you already have the deps installed and want to avoid a separate
  server process.

Configuration
--------------
- ``MEMORY_LLM_PROVIDER`` (default: ``huggingface``): which provider
  to use. One of ``ollama``, ``llama_cpp``, ``openai_compatible``, ``huggingface``.
- ``MEMORY_OLLAMA_HOST`` (default: ``http://localhost:11434``):
  Ollama server URL.
- ``MEMORY_LLAMA_CPP_HOST`` (default: ``http://localhost:8080``):
  llama.cpp server URL.
- ``MEMORY_OLLAMA_MODEL`` / ``MEMORY_LLAMA_CPP_MODEL``: model name to
  request. Defaults to ``qwen2.5:3b`` for Ollama and the server's
  default for llama.cpp.

API contract
------------
Each provider exposes:

  ``is_available() -> bool``
      True if the provider can be used right now (server reachable,
      model loaded, etc). Cheap to call; cached per-process.

  ``generate(prompt: str, max_tokens: int = 256, temperature: float = 0.0) -> str``
      Run a single prompt completion. Returns the generated text, or
      ``""`` on failure. Implementations must enforce a timeout
      (``timeout_s`` config) and surface failures as empty strings
      (not exceptions) so callers can fall back gracefully.

Provider selection
-------------------
``get_provider()`` returns the configured provider singleton. If
the requested provider is unavailable, it falls back through the
chain: ``ollama`` -> ``llama_cpp`` -> ``huggingface`` -> ``None``
(regex-only fallback). This is the "graceful degradation" path —
users can install Ollama later and the system will pick it up
automatically.
"""

from __future__ import annotations

import logging

import http.client
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

# Pinned to an explicit commit hash (OWASP LLM03-001): never load a HuggingFace
# model from a moving branch ref like "main". SHA is the current HEAD of the
# model repo (verified via the HuggingFace Hub API "sha" field). The model id
# itself is configurable via MEMORY_LLM_EXTRACTION_MODEL_ID, but the revision
# must always be an immutable commit hash, not a branch name.
EXTRACTION_REVISION = "aa8e72537993ba99e69dfaafa59ed015b17504d1"

# Environment/config override for the pinned revision, in case an operator
# needs to pin to a different immutable commit. Empty = use EXTRACTION_REVISION.
EXTRACTION_REVISION_ENV = "MEMORY_LLM_EXTRACTION_REVISION"


def _extraction_revision() -> str:
    """Return the pinned commit hash to load the extraction model from."""
    return os.environ.get(EXTRACTION_REVISION_ENV, "") or EXTRACTION_REVISION


def _allow_remote_code() -> bool:
    """Return whether trust_remote_code is permitted for local HF models.

    OWASP LLM03-001: enabling remote code execution runs arbitrary code from
    the model repo at load time. It is OFF by default and must be explicitly
    opted in via the ``llm_allow_remote_code`` config key (env
    MEMORY_LLM_ALLOW_REMOTE_CODE / config features.llm_allow_remote_code).
    """
    env = os.environ.get("MEMORY_LLM_ALLOW_REMOTE_CODE", "").strip().lower()
    if env in ("1", "true", "yes", "on"):
        return True
    if env in ("0", "false", "no", "off", ""):
        if env == "":
            # Fall back to the system config flag if present.
            try:
                from config import get_config

                return bool(get_config().llm_allow_remote_code)
            except Exception as e:
                logger.warning("_allow_remote_code failed: %s", e)
                return False
        return False
    return False


# ---------------------------------------------------------------------------
# Base interface
# ---------------------------------------------------------------------------


class BaseLLMProvider(ABC):
    """Abstract base for all LLM providers.

    Subclasses must implement ``is_available`` and ``generate``.
    Implementations should be thread-safe and idempotent — the
    singleton pattern in ``get_provider`` will call them from
    multiple threads concurrently.
    """

    name: str = "base"

    @abstractmethod
    def is_available(self) -> bool:
        """Return True if this provider can serve requests right now.

        Should be cheap (cached). False means the caller should
        fall back to the next provider in the chain.
        """

    @abstractmethod
    def generate(
        self, prompt: str, max_tokens: int = 256, temperature: float = 0.0
    ) -> str:
        """Run a single prompt completion.

        Args:
            prompt: The full prompt to send to the model.
            max_tokens: Maximum tokens to generate. Provider should
                respect this (or fail gracefully if it can't).
            temperature: Sampling temperature. 0.0 = deterministic.

        Returns:
            The generated text. Empty string on failure (timeout,
            connection error, bad response, etc). Implementations
            should NOT raise — call sites fall back to regex-only
            extraction when the LLM is unavailable.
        """


# ---------------------------------------------------------------------------
# Ollama
# ---------------------------------------------------------------------------


class OllamaProvider(BaseLLMProvider):
    """HTTP client for a local Ollama server.

    Ollama's API: ``POST /api/generate`` with JSON
    ``{"model": ..., "prompt": ..., "stream": false, "options": {...}}``.
    Response: ``{"response": "...", "done": true, ...}``.

    Zero Python dependencies — uses only ``urllib.request`` from the
    stdlib so this works on a minimal install.
    """

    name = "ollama"

    def __init__(self, host: str, model: str, timeout_s: float = 30.0):
        self.host = host.rstrip("/")
        self.model = model
        self.timeout_s = timeout_s
        self._available_cache: Optional[bool] = None
        self._available_cache_ts: float = 0.0
        self._lock = threading.Lock()

    def is_available(self) -> bool:
        # Cache for 30s to avoid hammering the server on every
        # extraction call (extraction is in the hot path for
        # fact_temporal.py).
        with self._lock:
            now = time.time()
            if (
                self._available_cache is not None
                and (now - self._available_cache_ts) < 30.0
            ):
                return bool(self._available_cache)
        cached: bool = False
        try:
            url = f"{self.host}/api/tags"
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                cached = resp.status == 200
        except Exception as e:
            logger.warning("is_available failed: %s", e)
            cached = False
        with self._lock:
            self._available_cache = cached
            self._available_cache_ts = time.time()
        return cached

    def generate(
        self, prompt: str, max_tokens: int = 256, temperature: float = 0.0
    ) -> str:
        url = f"{self.host}/api/generate"
        payload = {
            "model": self.model,
            "prompt": prompt,
            "stream": False,
            "options": {
                "num_predict": max_tokens,
                "temperature": temperature,
            },
        }
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                raw = resp.read().decode("utf-8")
            data = json.loads(raw)
            return str(data.get("response", ""))
        except (
            urllib.error.URLError,
            urllib.error.HTTPError,
            json.JSONDecodeError,
            OSError,
        ) as e:
            logger.debug("OllamaProvider: generate failed: %s", e)
            # Invalidate the availability cache on failure — server
            # may have been restarted.
            with self._lock:
                self._available_cache = None
            return ""
        except Exception as e:
            logger.warning("OllamaProvider: unexpected generate error: %s", e)
            return ""


# ---------------------------------------------------------------------------
# Llama.cpp
# ---------------------------------------------------------------------------


class LlamaCppProvider(BaseLLMProvider):
    """HTTP client for a local llama.cpp ``server`` binary.

    llama.cpp's server uses the same JSON schema as Ollama for the
    ``/completion`` endpoint (the older non-OpenAI-compatible API).
    Newer llama.cpp builds also support ``/v1/chat/completions``
    (OpenAI-compatible) — we use ``/completion`` for max compat.

    Endpoints used:
      - ``GET  /health``           — liveness check
      - ``POST /completion``       — single-prompt completion
    """

    name = "llama_cpp"

    def __init__(self, host: str, model: str, timeout_s: float = 30.0):
        self.host = host.rstrip("/")
        self.model = model  # llama.cpp's /completion ignores this if no model is set
        self.timeout_s = timeout_s
        self._available_cache: Optional[bool] = None
        self._available_cache_ts: float = 0.0
        self._lock = threading.Lock()

    def is_available(self) -> bool:
        with self._lock:
            now = time.time()
            if (
                self._available_cache is not None
                and (now - self._available_cache_ts) < 30.0
            ):
                return bool(self._available_cache)
        cached: bool = False
        try:
            url = f"{self.host}/health"
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                cached = resp.status == 200
        except Exception as e:
            logger.warning("is_available failed: %s", e)
            cached = False
        with self._lock:
            self._available_cache = cached
            self._available_cache_ts = time.time()
        return cached

    def generate(
        self, prompt: str, max_tokens: int = 256, temperature: float = 0.0
    ) -> str:
        url = f"{self.host}/completion"
        payload = {
            "prompt": prompt,
            "n_predict": max_tokens,
            "temperature": temperature,
            "stream": False,
        }
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                raw = resp.read().decode("utf-8")
            data = json.loads(raw)
            return str(data.get("content", ""))
        except Exception as e:
            logger.debug("LlamaCppProvider: generate failed: %s", e)
            with self._lock:
                self._available_cache = None
            return ""


_CB_REGISTRY_MAX = 128


@dataclass
class _CircuitBreakerEntry:
    open_until: Optional[float] = None
    half_open_in_flight: bool = False
    available_cache: Optional[bool] = None
    available_cache_ts: float = 0.0


_cb_registry_lock = threading.Lock()
_cb_registry: OrderedDict[tuple[str, str, int, str], _CircuitBreakerEntry] = OrderedDict()


def _normalize_endpoint_key(host: str) -> tuple[str, str, int, str]:
    """Normalize *host* into ``(scheme, hostname, port, base_path)``."""
    parsed = urllib.parse.urlsplit(host.rstrip("/"))
    scheme = parsed.scheme.lower()
    base_path = parsed.path.rstrip("/")
    try:
        parsed_port = parsed.port
    except ValueError:
        return (scheme, parsed.netloc.lower(), 0, base_path)
    hostname = (parsed.hostname or "").lower()
    if parsed_port is not None:
        port = parsed_port
    elif scheme == "https":
        port = 443
    elif scheme == "http":
        port = 80
    else:
        port = 0
    return (scheme, hostname, port, base_path)


def _get_or_create_registry_entry(key: tuple[str, str, int, str]) -> _CircuitBreakerEntry:
    with _cb_registry_lock:
        entry = _cb_registry.get(key)
        if entry is not None:
            _cb_registry.move_to_end(key)
            return entry
        entry = _CircuitBreakerEntry()
        _cb_registry[key] = entry
        while len(_cb_registry) > _CB_REGISTRY_MAX:
            _cb_registry.popitem(last=False)
        return entry


def reset_circuit_breaker(host: Optional[str] = None) -> None:
    """Clear shared circuit-breaker state for *host*, or all endpoints if ``None``."""
    with _cb_registry_lock:
        if host is None:
            _cb_registry.clear()
        else:
            _cb_registry.pop(_normalize_endpoint_key(host), None)


class OpenAICompatibleProvider(BaseLLMProvider):
    """HTTP client for any OpenAI-compatible local server (LM Studio, etc).

    Uses the standard ``/v1/chat/completions`` endpoint. This covers
    LM Studio, llama.cpp in OpenAI-compat mode, vLLM, TGI, and any
    server that speaks the OpenAI chat schema.

    Enforces a fast-fail TCP connect timeout (default 250 ms for ``http://``;
    2.0 s for ``https://`` to cover TLS handshakes) separate from the read
    timeout (``timeout_s``), plus a 60 s endpoint-scoped circuit breaker with
    half-open probe recovery so an unreachable local server never stalls
    request paths repeatedly across fresh ``get_provider()`` calls.
    """

    name = "openai_compatible"
    DEFAULT_CONNECT_TIMEOUT_S = 0.25
    DEFAULT_HTTPS_CONNECT_TIMEOUT_S = 2.0
    DEFAULT_CIRCUIT_BREAKER_COOLDOWN_S = 60.0
    _HEALTH_READ_TIMEOUT_S = 2.0
    _MAX_RESPONSE_BYTES = 4 * 1024 * 1024

    def __init__(
        self,
        host: str,
        model: str,
        timeout_s: float = 30.0,
        *,
        connect_timeout_s: Optional[float] = None,
        circuit_breaker_cooldown_s: Optional[float] = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.host = host.rstrip("/")
        self.model = model
        self.timeout_s = timeout_s
        raw_ct = os.environ.get("MEMORY_OPENAI_COMPATIBLE_CONNECT_TIMEOUT_S", "").strip()
        self._explicit_connect_timeout = connect_timeout_s is not None or bool(raw_ct)
        if connect_timeout_s is None:
            try:
                connect_timeout_s = float(raw_ct) if raw_ct else self.DEFAULT_CONNECT_TIMEOUT_S
            except ValueError:
                self._explicit_connect_timeout = False
                connect_timeout_s = self.DEFAULT_CONNECT_TIMEOUT_S
        if circuit_breaker_cooldown_s is None:
            raw_cd = os.environ.get("MEMORY_OPENAI_COMPATIBLE_CB_COOLDOWN_S", "").strip()
            try:
                circuit_breaker_cooldown_s = (
                    float(raw_cd) if raw_cd else self.DEFAULT_CIRCUIT_BREAKER_COOLDOWN_S
                )
            except ValueError:
                circuit_breaker_cooldown_s = self.DEFAULT_CIRCUIT_BREAKER_COOLDOWN_S
        self.connect_timeout_s = max(0.01, min(30.0, float(connect_timeout_s)))
        self.circuit_breaker_cooldown_s = max(0.0, float(circuit_breaker_cooldown_s))
        self._clock = clock
        self._use_shared_cb = clock is time.monotonic
        self._lock = threading.Lock()
        self._local_cb_entries: OrderedDict[tuple[str, str, int, str], _CircuitBreakerEntry] = (
            OrderedDict()
        )

    def _cb_lock(self) -> threading.Lock:
        return _cb_registry_lock if self._use_shared_cb else self._lock

    def _cb_entry(self) -> _CircuitBreakerEntry:
        key = _normalize_endpoint_key(self.host)
        if self._use_shared_cb:
            return _get_or_create_registry_entry(key)
        with self._lock:
            entry = self._local_cb_entries.get(key)
            if entry is not None:
                self._local_cb_entries.move_to_end(key)
                return entry
            entry = _CircuitBreakerEntry()
            self._local_cb_entries[key] = entry
            while len(self._local_cb_entries) > _CB_REGISTRY_MAX:
                self._local_cb_entries.popitem(last=False)
            return entry

    @property
    def circuit_breaker_state(self) -> str:
        """Return ``'closed'``, ``'open'``, or ``'half_open'``."""
        entry = self._cb_entry()
        with self._cb_lock():
            if entry.open_until is None:
                return "closed"
            if entry.half_open_in_flight or self._clock() >= entry.open_until:
                return "half_open"
            return "open"

    def reset_circuit_breaker(self) -> None:
        """Reset circuit-breaker and availability cache state (for tests/recovery)."""
        key = _normalize_endpoint_key(self.host)
        if self._use_shared_cb:
            with _cb_registry_lock:
                _cb_registry.pop(key, None)
        else:
            with self._lock:
                self._local_cb_entries.pop(key, None)

    def _acquire_request(self, entry: _CircuitBreakerEntry) -> tuple[bool, bool]:
        """Check circuit breaker; return ``(allowed, is_half_open_probe)``."""
        with self._cb_lock():
            if entry.open_until is None:
                return True, False
            now = self._clock()
            if now < entry.open_until:
                return False, False
            if entry.half_open_in_flight:
                return False, False
            entry.half_open_in_flight = True
            return True, True

    def _allow_request(self, entry: Optional[_CircuitBreakerEntry] = None) -> bool:
        """Check circuit breaker; admit a single probe when cooldown elapses."""
        target = self._cb_entry() if entry is None else entry
        allowed, _ = self._acquire_request(target)
        return allowed

    def _release_half_open(self, entry: _CircuitBreakerEntry) -> None:
        with self._cb_lock():
            entry.half_open_in_flight = False

    def _record_success(self, entry: Optional[_CircuitBreakerEntry] = None) -> None:
        target = self._cb_entry() if entry is None else entry
        with self._cb_lock():
            target.open_until = None
            target.half_open_in_flight = False
            target.available_cache = True
            target.available_cache_ts = self._clock()

    def _record_failure(self, entry: Optional[_CircuitBreakerEntry] = None) -> None:
        target = self._cb_entry() if entry is None else entry
        with self._cb_lock():
            now = self._clock()
            target.half_open_in_flight = False
            if self.circuit_breaker_cooldown_s > 0.0:
                target.open_until = now + self.circuit_breaker_cooldown_s
            else:
                target.open_until = None
            target.available_cache = False
            target.available_cache_ts = now

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: Optional[bytes] = None,
        headers: Optional[dict[str, str]] = None,
        read_timeout_s: float,
    ) -> tuple[int, bytes]:
        """Issue HTTP/HTTPS request with distinct connect timeout and read timeout."""
        parsed = urllib.parse.urlsplit(self.host)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(f"Unsupported OpenAI-compatible host URL: {self.host!r}")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        base_path = parsed.path.rstrip("/")
        full_path = f"{base_path}{path}"
        if parsed.query:
            full_path = f"{full_path}?{parsed.query}"

        if parsed.scheme == "https":
            conn_cls: type[http.client.HTTPConnection] = http.client.HTTPSConnection
            effective_connect_timeout = (
                self.connect_timeout_s
                if self._explicit_connect_timeout
                else max(self.connect_timeout_s, self.DEFAULT_HTTPS_CONNECT_TIMEOUT_S)
            )
        else:
            conn_cls = http.client.HTTPConnection
            effective_connect_timeout = self.connect_timeout_s

        conn = conn_cls(parsed.hostname, port, timeout=effective_connect_timeout)
        try:
            conn.connect()
            if conn.sock is not None:
                conn.sock.settimeout(read_timeout_s)
            conn.request(method, full_path, body=body, headers=headers or {})
            resp = conn.getresponse()
            raw = resp.read(self._MAX_RESPONSE_BYTES + 1)
            if len(raw) > self._MAX_RESPONSE_BYTES:
                raise ValueError("response exceeded maximum allowed size")
            return resp.status, raw
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def is_available(self) -> bool:
        entry = self._cb_entry()
        with self._cb_lock():
            now = self._clock()
            if (
                entry.available_cache is True
                and entry.open_until is None
                and (now - entry.available_cache_ts) < 30.0
            ):
                return True
            if entry.open_until is not None and now < entry.open_until:
                return False
        allowed, is_probe = self._acquire_request(entry)
        if not allowed:
            return False
        completed = False
        try:
            status, _ = self._request(
                "GET",
                "/v1/models",
                read_timeout_s=self._HEALTH_READ_TIMEOUT_S,
            )
            if status == 200:
                self._record_success(entry)
                completed = True
                return True
            self._record_failure(entry)
            completed = True
            return False
        except Exception as e:
            logger.debug("OpenAICompatibleProvider: is_available failed: %s", e)
            self._record_failure(entry)
            completed = True
            return False
        finally:
            if is_probe and not completed:
                self._release_half_open(entry)

    def generate(
        self, prompt: str, max_tokens: int = 256, temperature: float = 0.0
    ) -> str:
        entry = self._cb_entry()
        allowed, is_probe = self._acquire_request(entry)
        if not allowed:
            return ""
        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens,
            "temperature": temperature,
            "reasoning_effort": "none",
        }
        body = json.dumps(payload).encode("utf-8")
        completed = False
        try:
            status, raw = self._request(
                "POST",
                "/v1/chat/completions",
                body=body,
                headers={"Content-Type": "application/json"},
                read_timeout_s=self.timeout_s,
            )
            if 400 <= status < 500:
                self._release_half_open(entry)
                completed = True
                return ""
            if status != 200:
                self._record_failure(entry)
                completed = True
                return ""
            data = json.loads(raw.decode("utf-8"))
            self._record_success(entry)
            completed = True
            choices = data.get("choices") or []
            if choices:
                content = str(choices[0].get("message", {}).get("content", "")).strip()
                if content.startswith("```"):
                    lines = content.split("\n", 1)
                    if len(lines) > 1:
                        content = lines[1]
                    content = content.rsplit("```", 1)[0].strip()
                return content
            return ""
        except Exception as e:
            logger.debug("OpenAICompatibleProvider: generate failed: %s", e)
            self._record_failure(entry)
            completed = True
            return ""
        finally:
            if is_probe and not completed:
                self._release_half_open(entry)


# ---------------------------------------------------------------------------
# HuggingFace (in-process, the original implementation)
# ---------------------------------------------------------------------------


class HuggingFaceProvider(BaseLLMProvider):
    """In-process HuggingFace transformers model.

    This is the original implementation extracted from
    ``llm_extraction.LLMExtractor``. Kept here so the abstraction
    is complete and the original code path still works for users
    who have the heavy transformers + torch deps installed.
    """

    name = "huggingface"

    def __init__(self, model_id: str, device: str = ""):
        self.model_id = model_id
        self.device = device
        self._model: Optional[Any] = None
        self._tokenizer: Optional[Any] = None
        self._resolved_device: str = ""
        self._load_lock = threading.Lock()
        self._load_attempted = False
        self._load_error: Optional[str] = None
        self._max_input_chars: int = 8000

    def is_available(self) -> bool:
        # Try to import transformers; if it fails, we're not available.
        try:
            import transformers  # noqa: F401
            import torch  # noqa: F401
        except ImportError:
            return False
        if self._model is not None:
            return True
        # Lazy-load on first call.
        return self._ensure_loaded()

    def _ensure_loaded(self) -> bool:
        if self._model is not None:
            return True
        with self._load_lock:
            if self._model is not None:
                return True
            if self._load_attempted:
                return False
            self._load_attempted = True
            try:
                import torch
                from transformers import AutoModelForCausalLM, AutoTokenizer

                if not self.device:
                    if (
                        hasattr(torch.backends, "mps")
                        and torch.backends.mps.is_available()
                    ):
                        self.device = "mps"
                    else:
                        self.device = "cpu"
                self._tokenizer = AutoTokenizer.from_pretrained(
                    self.model_id,
                    revision=_extraction_revision(),
                )
                model_kwargs: dict[str, Any] = {
                    "dtype": torch.float16,
                    "revision": _extraction_revision(),
                }
                # trust_remote_code executes arbitrary code from the model
                # repo; only enable it when explicitly opted in (OWASP
                # LLM03-001). Default is False.
                if _allow_remote_code():
                    model_kwargs["trust_remote_code"] = True
                model_loaded: Any = AutoModelForCausalLM.from_pretrained(
                    self.model_id, **model_kwargs
                )
                self._model = model_loaded.to(self.device).eval()
                self._resolved_device = self.device
                return True
            except Exception as e:
                logger.warning("_ensure_loaded failed: %s", e)
                self._load_error = str(e)[:200]
                self._model = None
                self._tokenizer = None
                return False

    def generate(
        self, prompt: str, max_tokens: int = 256, temperature: float = 0.0
    ) -> str:
        if not self._ensure_loaded():
            return ""
        assert self._model is not None and self._tokenizer is not None
        try:
            import torch

            text = prompt
            if len(text) > self._max_input_chars:
                text = text[: self._max_input_chars] + "\n...<truncated>"
            messages = [{"role": "user", "content": text}]
            formatted = self._tokenizer.apply_chat_template(
                messages, tokenize=False, add_generation_prompt=True
            )
            inputs = self._tokenizer(
                formatted,
                return_tensors="pt",
                truncation=True,
                max_length=4096,
            )
            if self._resolved_device:
                inputs = {k: v.to(self._resolved_device) for k, v in inputs.items()}
            with torch.no_grad():
                outputs = self._model.generate(
                    **inputs,
                    max_new_tokens=max_tokens,
                    do_sample=False,
                    temperature=None,
                    top_p=None,
                    pad_token_id=self._tokenizer.eos_token_id,
                )
            input_len = inputs["input_ids"].shape[1]
            generated_ids = outputs[0][input_len:]
            return str(self._tokenizer.decode(generated_ids, skip_special_tokens=True))
        except Exception as e:
            logger.debug("HuggingFaceProvider: generate failed: %s", e)
            return ""


# ---------------------------------------------------------------------------
# Provider selection + fallback chain
# ---------------------------------------------------------------------------


# Module-level singleton. Protected by _singleton_lock for thread
# safety; the provider itself is also thread-safe via its own locks.
_provider_singleton: Optional[BaseLLMProvider] = None
_provider_singleton_name: Optional[str] = None
_singleton_lock = threading.Lock()


def _resolve_provider_name() -> str:
    """Resolve the LLM provider name from env var or MemoryConfig.

    Priority:
      1. ``MEMORY_LLM_PROVIDER`` env var (highest — allows per-run override)
      2. ``MemoryConfig.llm.provider`` (TOML config; ``"none"`` means unset)
      3. ``"huggingface"`` (hard fallback)

    Accepted values: ``ollama``, ``llama_cpp``, ``openai_compatible`` (LM Studio,
    llama.cpp OpenAI-compat mode, vLLM, TGI, etc.), ``huggingface``.
    """
    env_name = os.environ.get("MEMORY_LLM_PROVIDER")
    if env_name:
        name = env_name.strip().lower()
        if name not in ("ollama", "llama_cpp", "openai_compatible", "huggingface"):
            logger.warning("Unknown LLM provider %r, falling back to huggingface", name)
            return "huggingface"
        return name

    try:
        from infra.config import get_config  # lazy — avoids circular imports
        cfg = get_config()
        config_name = getattr(cfg, "provider", "none")
        if config_name and config_name != "none":
            name = config_name.strip().lower()
            if name in ("ollama", "llama_cpp", "openai_compatible", "huggingface"):
                return name
            logger.warning("Unknown LLM provider %r from config, falling back to huggingface", name)
    except Exception:
        pass

    return "huggingface"


def _make_provider(name: str) -> BaseLLMProvider:
    """Construct the requested provider from env vars."""
    if name == "ollama":
        host = os.environ.get("MEMORY_OLLAMA_HOST", "http://localhost:11434")
        model = os.environ.get("MEMORY_OLLAMA_MODEL", "qwen2.5:3b")
        timeout = float(os.environ.get("MEMORY_OLLAMA_TIMEOUT_S", "30"))
        return OllamaProvider(host=host, model=model, timeout_s=timeout)
    if name == "llama_cpp":
        host = os.environ.get("MEMORY_LLAMA_CPP_HOST", "http://localhost:8080")
        model = os.environ.get("MEMORY_LLAMA_CPP_MODEL", "")
        timeout = float(os.environ.get("MEMORY_LLAMA_CPP_TIMEOUT_S", "30"))
        return LlamaCppProvider(host=host, model=model, timeout_s=timeout)
    if name == "openai_compatible":
        host = os.environ.get(
            "MEMORY_OPENAI_COMPATIBLE_HOST",
            os.environ.get("MEMORY_LLAMA_CPP_HOST", "http://127.0.0.1:1234"),
        )
        model = os.environ.get(
            "MEMORY_OPENAI_COMPATIBLE_MODEL",
            os.environ.get("MEMORY_LLM_EXTRACTION_MODEL_ID", "qwen/qwen3.5-9b"),
        )
        timeout = float(os.environ.get("MEMORY_OPENAI_COMPATIBLE_TIMEOUT_S", "120"))
        return OpenAICompatibleProvider(host=host, model=model, timeout_s=timeout)
    # huggingface (default)
    model_id = os.environ.get(
        "MEMORY_LLM_EXTRACTION_MODEL_ID", "Qwen/Qwen2.5-3B-Instruct"
    )
    return HuggingFaceProvider(model_id=model_id)


# Fallback chain order. If the requested provider is unavailable,
# try these in order before giving up.
_FALLBACK_CHAIN: list[str] = ["ollama", "llama_cpp", "openai_compatible", "huggingface"]


def get_provider() -> Optional[BaseLLMProvider]:
    """Return the configured LLM provider, or None if none are available.

    The selection logic:
      1. If MEMORY_LLM_PROVIDER is set, try that provider first.
      2. If that provider is not available, walk the fallback chain
         (ollama -> llama_cpp -> openai_compatible -> huggingface) until one works.
      3. If all providers fail, return None — callers should fall
         back to regex-only extraction.

    The result is memoized per-process: the first call to
    ``get_provider`` performs the health checks; subsequent calls
    return the same instance until the process exits.
    """
    global _provider_singleton, _provider_singleton_name
    with _singleton_lock:
        if _provider_singleton is not None:
            return _provider_singleton
        preferred = _resolve_provider_name()
        # Try the preferred provider first, then the fallback chain.
        candidates = [preferred] + [p for p in _FALLBACK_CHAIN if p != preferred]
        for name in candidates:
            try:
                provider = _make_provider(name)
            except Exception as e:
                logger.debug("Failed to construct %s provider: %s", name, e)
                continue
            if provider.is_available():
                _provider_singleton = provider
                _provider_singleton_name = name
                logger.info(
                    "LLM provider selected: %s (preferred was %s)",
                    name,
                    preferred,
                )
                return _provider_singleton
        logger.info(
            "No LLM provider available; extraction will fall back to regex-only"
        )
        return None


def reset_provider_cache() -> None:
    """Drop the cached provider and shared circuit-breaker state."""
    global _provider_singleton, _provider_singleton_name
    with _singleton_lock:
        _provider_singleton = None
        _provider_singleton_name = None
    reset_circuit_breaker()


def get_provider_name() -> Optional[str]:
    """Return the name of the active provider, or None."""
    if _provider_singleton_name is not None:
        return _provider_singleton_name
    # If the singleton hasn't been constructed yet, peek at the
    # preferred name without forcing a connection.
    return _resolve_provider_name()
