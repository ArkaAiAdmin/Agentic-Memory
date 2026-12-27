"""YAML frontmatter parsing for memory notes.

Extracted from memory_common.py during the 6-module refactor.

Provides:
  * ``parse_frontmatter(content)``: returns (metadata, body).
  * ``_coerce(val)``: best-effort string-to-type coercion (private).
"""
from __future__ import annotations

import json
import re

__all__ = ['parse_frontmatter']

_FRONTMATTER_RE = re.compile(
    r'\A---\s*\r?\n(.*?)\r?\n---\s*(?:\r?\n|\Z)(.*)',
    re.DOTALL,
)
_BOOL_TRUE = frozenset(('true', '1', 'yes', 'on'))
_BOOL_FALSE = frozenset(('false', '0', 'no', 'off'))
_FLOAT_WORDS = frozenset(('nan', 'inf', 'infinity'))
_NON_WS_NUMERIC_START = frozenset('0123456789+-.')
_WS_CHARS = frozenset(' \t\r\n\f\v\x1c\x1d\x1e\x1f')
_HWS_CHARS = frozenset(' \t\r\f\v\x1c\x1d\x1e\x1f')


def _coerce(val):
    """Coerce a string value to its most likely type."""
    if not val:
        return ''
    ch = val[0]
    if ch == '[' and val[-1] == ']':
        try:
            return [str(it) for it in json.loads(val)]
        except (json.JSONDecodeError, ValueError):
            inner = val[1:-1]
            return [it.strip().strip('"').strip("'") for it in inner.split(',') if it.strip()]
    if ch == '{' and val[-1] == '}':
        try:
            return json.loads(val)
        except (json.JSONDecodeError, ValueError):
            inner = val[1:-1]
            result = {}
            for pair in inner.split(','):
                pair = pair.strip()
                if ':' in pair:
                    k, _, v = pair.partition(':')
                    result[k.strip().strip('"').strip("'")] = v.strip().strip('"').strip("'")
            return result
    n = len(val)
    if n <= 5:
        low = val.lower()
        if low in _BOOL_TRUE:
            return True
        if low in _BOOL_FALSE:
            return False
        if low in _FLOAT_WORDS:
            return float(val)
    elif n == 8 and (ch == 'i' or ch == 'I'):
        if val.lower() == 'infinity':
            return float(val)
    if (ch == 'n' or ch == 'N' or ch == 'i' or ch == 'I') and val[-1].isspace():
        if val.rstrip().lower() in _FLOAT_WORDS:
            try:
                return float(val)
            except ValueError:
                pass
    if ch in _NON_WS_NUMERIC_START:
        if n <= 640 and val.isdigit() and val.isascii():
            return int(val)
        if ':' not in val and ('-' not in val[1:] or 'e' in val or 'E' in val):
            try:
                return int(val)
            except ValueError:
                pass
            try:
                return float(val)
            except ValueError:
                pass
    elif ch > '\x7f' or ch.isspace():
        try:
            return int(val)
        except ValueError:
            pass
        try:
            return float(val)
        except ValueError:
            pass
    return val.strip('"').strip("'")


def _split_frontmatter_fast(content: str) -> tuple[str, str] | None:
    """Zero-regex O(header) split for standard ``---\\n...\\n---`` frontmatter.

    Returns ``(yaml_text, body)`` when cleanly matched, or ``None`` if the
    caller should fall back to ``_FRONTMATTER_RE`` (BOM, leading whitespace,
    blank line immediately after opening ``---``, non-ASCII whitespace, etc.).
    """
    if content.startswith('---\n'):
        start = 4
    elif content.startswith('---\r\n'):
        start = 5
    else:
        return None
    n = len(content)
    if start >= n:
        return None
    c0 = content[start]
    if c0 in _WS_CHARS or (c0 > '\x7f' and c0.isspace()):
        return None
    search_from = start
    while True:
        idx = content.find('\n---', search_from)
        if idx == -1:
            return None
        after = idx + 4
        j = after
        last_nl = -1
        while j < n:
            c = content[j]
            if c == '\n':
                last_nl = j
                j += 1
            elif c in _HWS_CHARS or (c > '\x7f' and c.isspace()):
                j += 1
            else:
                break
        if j == n:
            yaml_end = idx - 1 if idx > start and content[idx - 1] == '\r' else idx
            return (content[start:yaml_end], '')
        if last_nl != -1:
            yaml_end = idx - 1 if idx > start and content[idx - 1] == '\r' else idx
            return (content[start:yaml_end], content[last_nl + 1:])
        search_from = after


def _parse_yaml_lines(yaml_text: str) -> dict:
    """Parse simplified YAML frontmatter lines into a metadata dict."""
    metadata: dict[str, object] = {}
    pending_key: str | None = None
    pending_val: str | None = None
    pending_val_parts: list[str] | None = None
    pending_list: list | None = None
    pending_dict: dict[str, str] | None = None
    coerce = _coerce
    for raw in yaml_text.splitlines():
        if not raw:
            continue
        raw0 = raw[0]
        if '!' <= raw0 <= '~' and raw0 != '-' and raw0 != '#':
            # Fast path for top-level key: value lines.
            raw_last = raw[-1]
            stripped = raw if ('!' <= raw_last <= '~') else raw.strip()
            if not stripped:
                continue
            if pending_key is not None:
                if pending_list is not None:
                    metadata[pending_key] = pending_list
                elif pending_dict is not None:
                    metadata[pending_key] = pending_dict
                elif pending_val_parts is not None:
                    metadata[pending_key] = coerce(' '.join(pending_val_parts).strip())
                else:
                    metadata[pending_key] = coerce(pending_val) if pending_val is not None else ''
                pending_list = None
                pending_dict = None
                pending_val_parts = None
                pending_val = None
            if ':' not in stripped:
                continue
            key, _, val = stripped.partition(':')
            if key and (key[0] <= ' ' or key[-1] <= ' ' or key[0] > '~' or key[-1] > '~'):
                key = key.strip()
            if not key:
                continue
            if val and (val[0] <= ' ' or val[-1] <= ' ' or val[0] > '~' or val[-1] > '~'):
                val = val.strip()
            pending_key = key
            pending_val = val if val else ''
            continue

        stripped = raw.strip()
        if not stripped or stripped[0] == '#':
            continue
        if '#' in stripped:
            has_colon_before_hash = ':' in stripped.split('#', 1)[0]
        else:
            has_colon_before_hash = ':' in stripped
        if (
            pending_list is not None
            and raw0 == ' '
            and has_colon_before_hash
            and not stripped.startswith('- ')
        ):
            k, _, v = stripped.partition(':')
            k = k.strip()
            v = coerce(v.strip().strip('"').strip("'"))
            if pending_list and isinstance(pending_list[-1], dict):
                pending_list[-1][k] = v
            continue
        if (
            pending_key is not None
            and (raw.startswith('  ') or raw0 == '\t' or raw.startswith('- '))
            and stripped.startswith('- ')
        ):
            item_text = stripped[2:].strip()
            if item_text:
                if pending_list is None:
                    pending_list = []
                if ':' in item_text:
                    item_dict = {}
                    k, _, v = item_text.partition(':')
                    item_dict[k.strip()] = coerce(v.strip().strip('"').strip("'"))
                    pending_list.append(item_dict)
                else:
                    pending_list.append(coerce(item_text))
            continue
        if (
            pending_key is not None
            and raw0 == ' '
            and has_colon_before_hash
        ):
            k, _, v = stripped.partition(':')
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if pending_dict is None:
                pending_dict = {}
            pending_dict[k] = v
            continue
        if (
            pending_key is not None
            and (raw0 == ' ' or raw0 == '\t')
            and not has_colon_before_hash
        ):
            if pending_val_parts is None:
                pending_val_parts = [pending_val] if pending_val else []
                pending_val = None
            pending_val_parts.append(stripped)
            continue
        if pending_key is not None:
            if pending_list is not None:
                metadata[pending_key] = pending_list
            elif pending_dict is not None:
                metadata[pending_key] = pending_dict
            elif pending_val_parts is not None:
                metadata[pending_key] = coerce(' '.join(pending_val_parts).strip())
            else:
                metadata[pending_key] = coerce(pending_val) if pending_val is not None else ''
            pending_list = None
            pending_dict = None
            pending_val_parts = None
            pending_val = None
        if ':' not in stripped:
            continue
        key, _, val = stripped.partition(':')
        key = key.strip()
        val = val.strip()
        if not key:
            continue
        pending_key = key
        pending_val = val if val else ''
    if pending_key is not None:
        if pending_list is not None:
            metadata[pending_key] = pending_list
        elif pending_dict is not None:
            metadata[pending_key] = pending_dict
        elif pending_val_parts is not None:
            metadata[pending_key] = coerce(' '.join(pending_val_parts).strip())
        else:
            metadata[pending_key] = coerce(pending_val) if pending_val is not None else ''
    return metadata


def parse_frontmatter(content):
    """Parse YAML frontmatter from markdown content.

    Returns (metadata, body). Handles:
    - Optional leading whitespace before opening `---`.
    - CRLF or LF line endings.
    - Multi-line continuation values (indented lines fold into the previous key).
    - Inline `[a, b, c]` and JSON-style `["a", "b"]` tag lists.
    - Booleans (`true`/`false`/`yes`/`no`/`on`/`off`).

    Uses an O(header) string-slice fast path for standard ``---\\n...\\n---``
    documents and falls back to the exact legacy regex for edge cases (BOM,
    leading whitespace, blank line right after opening ``---``, etc.).
    """
    fast = _split_frontmatter_fast(content)
    if fast is not None:
        yaml_text, body = fast
    else:
        content_stripped = content.lstrip('\ufeff').lstrip()
        if not content_stripped.startswith('---'):
            return ({}, content)
        m = _FRONTMATTER_RE.match(content_stripped)
        if not m:
            return ({}, content)
        yaml_text = m.group(1)
        body = m.group(2)
    return (_parse_yaml_lines(yaml_text), body)
