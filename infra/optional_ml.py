"""Memoized optional ML dependency imports with one-shot fail-fast sentinel.

Prevents repeated ``ImportError`` lookups for optional heavy ML stacks
(``sentence_transformers``, ``torch``) from re-walking ``sys.path`` on every
search or rerank call. Pure stdlib — safe to import anywhere.
"""

from __future__ import annotations

import importlib
import logging
import sys
import threading
from typing import Any

logger = logging.getLogger(__name__)

_UNSET = object()
_cache_lock = threading.Lock()
_missing_modules: set[str] = set()


def try_import_optional(module_name: str) -> Any | None:
    """Import *module_name* once, honoring live ``sys.modules`` entries first.

    Returns the imported module object (or any patched ``sys.modules`` value,
    including explicit ``None``), or ``None`` if unavailable. Repeated calls
    after an ``ImportError`` miss return ``None`` immediately without touching
    ``sys.path``.
    """
    existing = sys.modules.get(module_name, _UNSET)
    if existing is not _UNSET:
        return existing
    if module_name in _missing_modules:
        return None

    with _cache_lock:
        existing = sys.modules.get(module_name, _UNSET)
        if existing is not _UNSET:
            return existing
        if module_name in _missing_modules:
            return None
        try:
            return importlib.import_module(module_name)
        except ImportError:
            _missing_modules.add(module_name)
            logger.debug("optional_ml: %s unavailable (memoized miss)", module_name)
            return None


def get_torch() -> Any | None:
    """Return the cached ``torch`` module, or ``None`` if not installed."""
    return try_import_optional("torch")


def get_sentence_transformers() -> Any | None:
    """Return the cached ``sentence_transformers`` module, or ``None`` if not installed."""
    return try_import_optional("sentence_transformers")


def is_torch_available() -> bool:
    """Return True if ``torch`` is importable (memoized)."""
    return get_torch() is not None


def is_sentence_transformers_available() -> bool:
    """Return True if ``sentence_transformers`` is importable (memoized)."""
    return get_sentence_transformers() is not None


def is_memoized_missing(module_name: str) -> bool:
    """Return True if *module_name* is currently cached as missing."""
    return module_name in _missing_modules


def reset_optional_ml_cache(module_name: str | None = None) -> None:
    """Clear memoized missing optional ML import entries (for tests or env changes)."""
    with _cache_lock:
        if module_name is None:
            _missing_modules.clear()
        else:
            _missing_modules.discard(module_name)


reset_cache = reset_optional_ml_cache
