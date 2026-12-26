"""Optional spaCy-based NER augmentation.

Gated behind MEMORY_NER_SPACY (default off). When enabled, augments the
regex-based entity list from kg_extract.py with spaCy-detected PERSON,
ORG, GPE, PRODUCT, and FAC entities.

Requires: pip install agentic-memory[ner] && python -m spacy download en_core_web_trf
"""

from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)

_SPACY_TYPE_MAP = {
    "PERSON": "person",
    "ORG": "organization",
    "GPE": "place",
    "PRODUCT": "product",
    "FAC": "place",
}

# Same garbage filter as kg_extract._GARBAGE_RE — ISO dates, UUIDs,
# timestamps, pure numbers, etc.  Must stay in sync.
_GARBAGE_RE = re.compile(
    r"^(?:"
    r"\d{4}[-/]\d{2}[-/]\d{2}"  # ISO dates
    r"|\d+:\d+:\d+"  # timestamps
    r"|\d+:\d+"  # short time
    r"|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"  # UUID
    r"|\d+$"  # pure numbers
    r"|[a-z]{2,5}-\d+$"  # short-prefix-number (ms-123, px-456)
    r"|\d{4}-\d{2}-\d{2}T\d{2}:\d{2}"  # ISO datetime
    r"|\w+:\d{2,4}$"  # word:number (tx:1234)
    r")$"
)


_SPACY_MODEL: Any = None
_SPACY_LOCK = threading.Lock()
_SPACY_LAST_USED_AT: float = 0.0
_SPACY_IN_FLIGHT: int = 0


def _start_sweeper_best_effort() -> None:
    try:
        from infra.embedding_search import _start_idle_model_sweeper_if_needed

        _start_idle_model_sweeper_if_needed()
    except Exception:
        pass


def _get_spacy_model() -> Any:
    global _SPACY_MODEL, _SPACY_LAST_USED_AT
    loaded_new = False
    with _SPACY_LOCK:
        if _SPACY_MODEL is not None:
            _SPACY_LAST_USED_AT = time.monotonic()
            return _SPACY_MODEL
        try:
            import spacy
            _SPACY_MODEL = spacy.load("en_core_web_trf")
            _SPACY_LAST_USED_AT = time.monotonic()
            loaded_new = True
        except Exception as e:
            logger.warning("spaCy NER unavailable: %s", e)
            return None
        model = _SPACY_MODEL
    if loaded_new:
        _start_sweeper_best_effort()
    return model


def _unload_spacy_locked() -> bool:
    global _SPACY_MODEL, _SPACY_LAST_USED_AT
    if _SPACY_MODEL is None:
        return False
    _SPACY_MODEL = None
    _SPACY_LAST_USED_AT = 0.0
    return True


def unload_spacy_model() -> bool:
    """Release the cached spaCy NER model and run GC/cache cleanup."""
    with _SPACY_LOCK:
        unloaded = _unload_spacy_locked()
    if not unloaded:
        return False
    try:
        from infra.embedding_search import _release_accelerator_memory

        _release_accelerator_memory()
    except Exception:
        pass
    logger.info("spaCy NER model unloaded")
    return True


def unload_idle_spacy_model(
    idle_seconds: float | None = None,
    now: float | None = None,
) -> bool:
    """Unload the spaCy model when idle for at least ``idle_seconds``."""
    if idle_seconds is None:
        try:
            from infra.embedding_search import _resolve_idle_unload_seconds

            idle_seconds = _resolve_idle_unload_seconds()
        except Exception:
            idle_seconds = 600.0
    if idle_seconds <= 0:
        return False
    current = time.monotonic() if now is None else now
    with _SPACY_LOCK:
        if _SPACY_IN_FLIGHT > 0 or _SPACY_MODEL is None or _SPACY_LAST_USED_AT <= 0.0:
            return False
        if (current - _SPACY_LAST_USED_AT) < idle_seconds:
            return False
        unloaded = _unload_spacy_locked()
    if not unloaded:
        return False
    try:
        from infra.embedding_search import _release_accelerator_memory

        _release_accelerator_memory()
    except Exception:
        pass
    logger.info("spaCy NER model unloaded")
    return True


def augment_entities(text: str, existing: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Run spaCy NER on *text*, return additional (entity_text, entity_type) pairs.

    Entries that already exist in *existing* (case-insensitive match on
    entity text) are deduplicated so regex-extracted entities take
    precedence.  Garbage patterns (ISO dates, UUIDs, pure numbers) are
    filtered to match the regex pipeline's garbage filter.
    """
    global _SPACY_IN_FLIGHT, _SPACY_LAST_USED_AT
    model = _get_spacy_model()
    if model is None:
        return []
    with _SPACY_LOCK:
        _SPACY_IN_FLIGHT += 1
        _SPACY_LAST_USED_AT = time.monotonic()
    try:
        doc = model(text[:100_000])
    finally:
        with _SPACY_LOCK:
            _SPACY_IN_FLIGHT = max(0, _SPACY_IN_FLIGHT - 1)
            _SPACY_LAST_USED_AT = time.monotonic()
    existing_texts = {e[0].lower() for e in existing}
    new: list[tuple[str, str]] = []
    for ent in doc.ents:
        label = ent.label_
        if not isinstance(label, str) or not label:
            continue
        mapped = _SPACY_TYPE_MAP.get(label)
        if mapped is None:
            mapped = label.lower()
        name_lower = ent.text.lower().strip()
        if not name_lower or len(name_lower) < 2:
            continue
        if _GARBAGE_RE.match(name_lower):
            continue
        if name_lower not in existing_texts:
            new.append((ent.text, mapped))
            existing_texts.add(name_lower)
    return new
