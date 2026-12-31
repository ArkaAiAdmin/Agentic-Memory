"""Skill Extraction — automatic conversion of memories into reusable skills.

Implements the "skill agent" principle from the brain-model approach:
when a memory contains a reusable procedure, extract it as a skill
that can be cached and retrieved without re-running expensive RAG.

A skill is a structured representation of:
  - topic: the skill's name (e.g., "install-ubuntu-proxmox")
  - source_memory_id: which memory the skill was extracted from
  - triggers: keywords that activate the skill
  - steps: ordered list of actions to perform
  - hit_count: how many times the skill has been used
  - created_at / last_used_at: temporal metadata

This is the brain's "I figured this out once, I'll never figure it out
again" pattern. RAG gets us close; skills get us exact.

P0 fix #5: lowered the skill_worthy threshold from 2 procedural
signals to 1 strong signal (code block, numbered steps, command,
or action-verb header), and added a positive/negative signal model
that mirrors the user's spec (code blocks, numbered steps,
imperative verbs, procedure category tag). 1 strong signal is
sufficient as long as the content is not a pure observation/decision
note.

Zero dependencies on other memory modules. Pure Python.
"""

from __future__ import annotations

import logging
logger = logging.getLogger(__name__)

import importlib
import json
import os
import re
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from infra.db import AnyConnection


# Use the config system for feature flags
try:
    from infra._lazy_imports import get_config
except ImportError:
    get_config = None

__all__ = [
    "ensure_skill_schema",
    "clear_skill_schema_cache",
    "extract_skill_from_memory",
    "save_skill",
    "search_skills",
    "record_skill_hit",
    "list_skills",
    "is_skill_worthy",
    "verify_skill_contract",
    "reset_onnx_sessions",
    "unload_idle_onnx_sessions",
]

# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

_SKILL_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS "memory_skills" (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL UNIQUE,
    source_memory_id TEXT,
    topic           TEXT,
    description     TEXT,
    triggers        TEXT DEFAULT '[]',
    steps           TEXT DEFAULT '[]',
    content_hash    TEXT,
    hit_count       INTEGER DEFAULT 0,
    fitness_score   REAL DEFAULT 1.0,
    last_used_at    REAL,
    created_at      REAL NOT NULL,
    updated_at      REAL NOT NULL
)""",
    'CREATE INDEX IF NOT EXISTS idx_memory_skills_topic ON "memory_skills"(topic)',
    'CREATE INDEX IF NOT EXISTS idx_memory_skills_hit ON "memory_skills"(hit_count DESC)',
)

_SKILL_SCHEMA_SQL = ";\n".join(_SKILL_SCHEMA_STATEMENTS) + ";\n"

from knowledge_graph.kg_schema import (
    DbKey as _DbKey,
    _SchemaInitGuard,
    _current_schema_version,
)

_SKILL_SCHEMA_GUARD = _SchemaInitGuard(
    ("memory_skills", "idx_memory_skills_topic", "idx_memory_skills_hit")
)


def clear_skill_schema_cache() -> None:
    """Clear the thread-safe memory_skills schema-init cache."""
    _SKILL_SCHEMA_GUARD.clear()


def _resolve_and_validate_skill_db_key(conn: AnyConnection) -> _DbKey | None:
    """Validate *conn* and return ``(resolved_path, st_dev, st_ino, schema_version)`` or ``None``."""
    if conn is None or isinstance(conn, (str, Path)):
        raise ValueError(
            f"Refusing to initialize memory_skills schema for invalid db_path/connection: {conn!r}"
        )
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
    except Exception as exc:
        raise ValueError(f"Refusing to initialize memory_skills schema on invalid connection: {exc}") from exc
    main_file = ""
    for row in rows:
        if len(row) >= 3 and row[1] == "main":
            main_file = str(row[2] or "")
            break
    if not main_file and rows and len(rows[0]) >= 3:
        main_file = str(rows[0][2] or "")
    if main_file and (
        main_file.strip() == "None" or Path(main_file).name == "None"
    ):
        raise ValueError(
            f"Refusing to initialize memory_skills schema on invalid database path: {main_file!r}"
        )
    if not main_file or main_file == ":memory:":
        return None
    try:
        resolved = os.path.realpath(main_file)
        st = os.stat(resolved)
    except OSError:
        return None
    return (resolved, int(st.st_dev), int(st.st_ino), _current_schema_version())


def _reject_invalid_skill_db_conn(conn: AnyConnection) -> None:
    """Refuse None / literal 'None' db paths so no orphan 'None' SQLite DB is created."""
    _resolve_and_validate_skill_db_key(conn)


def ensure_skill_schema(conn: AnyConnection) -> None:
    """Create the memory_skills table if it doesn't exist. Idempotent and guarded."""
    db_key = _resolve_and_validate_skill_db_key(conn)
    outer_txn = bool(getattr(conn, "in_transaction", False))

    def _init_skill_schema(target_conn: AnyConnection) -> bool:
        for stmt in _SKILL_SCHEMA_STATEMENTS:
            target_conn.execute(stmt)
        if not outer_txn:
            target_conn.commit()
        return True

    _SKILL_SCHEMA_GUARD.run(conn, _init_skill_schema, db_key=db_key, in_outer=outer_txn)


# ---------------------------------------------------------------------------
# Heuristics for skill detection
# ---------------------------------------------------------------------------
# P0 fix #5: split the procedural signal patterns into STRONG vs WEAK
# tiers. A single STRONG signal (code block, numbered step, or shell
# command) is now enough to qualify a memory as skill-worthy, mirroring
# the user's spec ("1 signal OR more lenient detection"). WEAK signals
# (action-verb header, bullet-with-bold) contribute to a sum-of-signals
# path so a lessons note that doesn't have literal code but does have
# two structural markers still qualifies.

# STRONG procedural signals — any one of these makes the memory
# skill-worthy (subject to the non-skill veto below).
_STRONG_PROCEDURAL_PATTERNS = [
    re.compile(
        r"```(?:bash|sh|shell|python|py|sql|yaml|json|js|ts|go|rust|java|c|cpp|html|css|diff|patch|toml|ini|env)\b",
        re.IGNORECASE,
    ),  # any fenced code block — these are extremely strong procedural markers
    re.compile(
        r"^#{1,4}\s*(?:step\s+)?\d+[\.\):]",
        re.MULTILINE | re.IGNORECASE,
    ),  # "## 1.", "### Step 1:"
    re.compile(
        r"^#{1,4}\s*step\s+\d+",
        re.MULTILINE | re.IGNORECASE,
    ),
    re.compile(r"^\s*\$\s+\S+", re.MULTILINE),  # shell command "$ cmd"
    re.compile(r"^\s*sudo\s+\S+", re.MULTILINE),  # sudo commands
    re.compile(
        r"^\s*\d+[\.\)]\s+[A-Z]", re.MULTILINE
    ),  # plain numbered list: "1. First..."
]

# WEAK procedural signals — accumulate; 2+ weak signals also qualify.
_WEAK_PROCEDURAL_PATTERNS = [
    re.compile(
        r"^#{1,4}\s+(install|setup|configure|build|deploy|create|run|execute|test|verify|check|fix|add|remove|update|delete|migrate|setup|enable|disable|start|stop|restart|connect|install|clone|build|publish|release|tag|init|scaffold|bootstrap|provision|wire|register|configure)\b",
        re.MULTILINE | re.IGNORECASE,
    ),
    re.compile(
        r"^[-*]\s+\*\*[^*]+\*\*\s*:", re.MULTILINE
    ),  # "- **Action**: description" — strict colon form
    re.compile(
        r"^\s*```[a-zA-Z]+",
        re.MULTILINE,
    ),  # any other code block (no language tag)
    re.compile(
        r"\b(create|add|fix|install|configure|deploy|build|setup|run|execute|test|verify|check|remove|update|delete|migrate|enable|disable)\s+\w+",
        re.IGNORECASE,
    ),  # imperative verb in body
]

# Patterns that suggest a fact / observation (not a skill) — these VETO
# the positive signal even when a STRONG signal is present, because
# observations can contain code (e.g. "the system returned this error")
# without being a reusable procedure.
NON_SKILL_PATTERNS = [
    re.compile(
        r"^#{1,3}\s+(decision|rationale|note|todo|summary|background|context|observation|findings?)\b",
        re.MULTILINE | re.IGNORECASE,
    ),
    re.compile(
        r"^#{1,3}\s+what\s+(?:is|are|was|were)\b",
        re.MULTILINE | re.IGNORECASE,
    ),
    re.compile(
        r"^#{1,3}\s+why\b",
        re.MULTILINE | re.IGNORECASE,
    ),
]

# Auto-save session markers — these are raw session dumps from the
# auto_save hook. They contain JSON code blocks but no actual
# procedure. Filter them out so the extractor doesn't churn through
# thousands of identical "Auto-save: bash" entries.
_AUTO_SAVE_MARKER_RE = re.compile(
    r"^\*\*Auto-save\*\*\s*:", re.MULTILINE | re.IGNORECASE
)
_AUTO_SAVE_HEADER_RE = re.compile(
    r"^#\s+Auto-save:\s+\w+\s+@", re.MULTILINE | re.IGNORECASE
)

# Tool-echo / harness-log markers. Raw captures of a tool call or a
# sub-agent report (about-to-execute, tool-result, sub-agent-spawned/
# completed, discovery-by-agent-subtask, tool-failure-lesson,
# applied-change-set, modified-file) are NOT reusable procedures even
# when they contain a code block or JSON payload. Auto-save routinely
# records these as memories; without this veto they flood ~/.agents/skills
# with hundreds of near-identical no-signal skills (observed 2026-08-06:
# 758 junk dirs vs 74 junk DB rows because write_skill_md leaked).
_JUNK_TOOL_ECHO_MARKERS = re.compile(
    r"(About to execute[:\s]|Tool result:|Sub-agent (spawned|completed):"
    r"|\[Discovery by Agent subtask|\[Discovery by Agent|\[Tool Failure Lesson\]"
    r"|Applied change-set:|Modified file:|Actual output of (the|above))",
    re.MULTILINE | re.IGNORECASE,
)

# Veto by memory ID — eval/fixture residue that leaks into the prod DB
# must never compile into user-facing skills. Anchored on the ID itself
# (not content) so legitimate lessons *about* testing still pass.
# Deliberately PRECISE: no broad `^test` prefixes — those collide with
# legitimate ids like `test/skill`. Junk families are enumerated.
_JUNK_MEMORY_ID_RE = re.compile(
    r"("
    r"^eval/"                       # eval fixture notes
    r"|^search-note-\d+$"
    r"|^stress-test-memory-\d+"
    r"|^test-memory-number-\d+"
    r"|^marker-tok-"
    r"|^category-lessons-title-slug-"
    r"|^mcp-smoke-test"
    r"|^smoke-test-note"
    r"|^live-mcp-integration-test-note"
    r"|^note-to-delete"
    r"|^memory-to-delete"
    r"|^scope-test-memory"
    r"|^idempotent-guard-test-content$"
    r"|^include-invalid-test-content$"
    r"|^access-tracking-test-content"
    r"|^deep-reranking-cross-encoder-test-content"
    r"|^full-cycle-memory-\d+"
    r"|^consolidated-session-traj-"
    r"|^the-deploy-service-configuration-"
    r"|^this-is-a-test-memory-"
    r"|^session-summary-auto-"
    r"|^summary-overview$"
    r"|^recent-commit-report$"
    r"|^comprehensive-git-commit-"
    r")",
    re.IGNORECASE,
)

_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\n(?:.*?\n)?---[ \t]*\n?", re.DOTALL)


def strip_frontmatter(content: str) -> str:
    """Remove leading YAML frontmatter so it never becomes topic/description.

    Without this, memories whose body starts with ``---`` produce skills
    with literal ``---`` topics and empty descriptions.
    """
    if not content:
        return content
    return _FRONTMATTER_RE.sub("", content, count=1)


def is_junk_memory_id(memory_id: str) -> bool:
    """True if this memory id is eval/test residue and must never compile."""
    if not memory_id:
        return False
    return bool(_JUNK_MEMORY_ID_RE.search(memory_id))



# Backwards-compat alias for callers (and tests) that imported the
# old name.
PROCEDURAL_PATTERNS = _STRONG_PROCEDURAL_PATTERNS + _WEAK_PROCEDURAL_PATTERNS
_CODE_BLOCK_RE = _STRONG_PROCEDURAL_PATTERNS[0]


def _compile_combined_pattern(patterns: list[re.Pattern[str]]) -> re.Pattern[str]:
    """Compile multiple patterns into one alternation while preserving per-pattern flags."""
    parts: list[str] = []
    for p in patterns:
        flags = ""
        if p.flags & re.ASCII:
            flags += "a"
        if p.flags & re.IGNORECASE:
            flags += "i"
        if p.flags & re.MULTILINE:
            flags += "m"
        if p.flags & re.DOTALL:
            flags += "s"
        if p.flags & re.VERBOSE:
            flags += "x"
        if flags:
            body = (
                f"{p.pattern}\n"
                if "x" in flags and not p.pattern.endswith("\n")
                else p.pattern
            )
            parts.append(f"(?{flags}:{body})")
        else:
            parts.append(f"(?:{p.pattern})")
    return re.compile("|".join(parts))


_STRONG_COMBINED_RE = _compile_combined_pattern(_STRONG_PROCEDURAL_PATTERNS)
_NON_SKILL_COMBINED_RE = _compile_combined_pattern(NON_SKILL_PATTERNS)

_MISSING_MODULE = object()
# Replaced atomically as an immutable frozenset under _MISSING_OPTIONAL_IMPORTS_LOCK
# so lock-free membership checks on the hot path always observe a consistent snapshot.
_MISSING_OPTIONAL_IMPORTS: frozenset[str] = frozenset()
_MISSING_OPTIONAL_IMPORTS_LOCK = threading.Lock()


def _import_optional_module(name: str) -> Any | None:
    """Import an optional dependency without repeated failing importlib/stat calls.

    Checks ``sys.modules`` first so test overrides (including
    ``monkeypatch.setitem(sys.modules, name, fake_mod)`` and
    ``sys.modules[name] = None``) take effect immediately even after a prior
    ``ImportError`` recorded *name* in ``_MISSING_OPTIONAL_IMPORTS``. Modules
    still initializing on another thread (``__spec__._initializing is True``)
    fall through to ``importlib.import_module`` so they wait on Python's import
    lock instead of exposing a half-initialized module.
    """
    global _MISSING_OPTIONAL_IMPORTS
    mod = sys.modules.get(name, _MISSING_MODULE)
    if mod is not _MISSING_MODULE:
        spec = getattr(mod, "__spec__", None)
        if spec is None or getattr(spec, "_initializing", False) is not True:
            return mod
    elif name in _MISSING_OPTIONAL_IMPORTS:
        return None
    try:
        return importlib.import_module(name)
    except ImportError as exc:
        failed_name = getattr(exc, "name", None)
        if not (
            isinstance(exc, ModuleNotFoundError)
            and failed_name
            and sys.modules.get(failed_name, _MISSING_MODULE) is None
        ):
            with _MISSING_OPTIONAL_IMPORTS_LOCK:
                if name not in _MISSING_OPTIONAL_IMPORTS:
                    _MISSING_OPTIONAL_IMPORTS = _MISSING_OPTIONAL_IMPORTS | {name}
        return None


def _is_skill_worthy_ast(content: str) -> Optional[bool]:
    """AST-based check using tree-sitter-markdown.

    Returns True if strong structural match found, False if non-skill structure,
    or None if tree-sitter is unavailable or match is ambiguous.
    """
    tree_sitter = _import_optional_module("tree_sitter")
    if tree_sitter is None:
        return None
    tree_sitter_markdown = _import_optional_module("tree_sitter_markdown")
    if tree_sitter_markdown is None:
        return None

    try:
        lang = tree_sitter.Language(tree_sitter_markdown.language())
        parser = tree_sitter.Parser(lang)
        tree = parser.parse(content.encode("utf-8"))

        def traverse(node) -> tuple[int, int]:
            cb_count = 1 if node.type == "fenced_code_block" else 0
            li_count = 1 if node.type == "list_item" else 0
            for child in node.children:
                c_cb, c_li = traverse(child)
                cb_count += c_cb
                li_count += c_li
            return cb_count, li_count

        code_blocks, list_items = traverse(tree.root_node)
        if code_blocks >= 1 or list_items >= 2:
            return True
    except Exception as exc:
        logger.debug("skill_extractor: AST classification failed: %s", exc)
    return None


_ONNX_SKILL_VOCAB: dict[str, int] = {
    "run": 2,
    "install": 3,
    "setup": 4,
    "configure": 5,
    "git": 6,
    "make": 7,
    "docker": 8,
    "build": 9,
    "deploy": 10,
}

_ONNX_VOCAB_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(w) for w in _ONNX_SKILL_VOCAB) + r")\b"
)


from collections import OrderedDict as _OrderedDict

_ONNX_SESSIONS_MAX = max(1, int(os.environ.get("MEMORY_ONNX_CACHE_MAX", "8") or "8"))
_ONNX_SESSIONS: _OrderedDict[tuple[str, int, int, int, int], Any] = _OrderedDict()
_ONNX_SESSION_LAST_USED: dict[tuple[str, int, int, int, int], float] = {}
_ONNX_SESSION_LOCK = threading.Lock()
_ONNX_LAST_USED_AT: float = 0.0


def _resolve_onnx_intra_threads() -> int:
    """Resolve bounded intra-op thread count honoring Wave 1 OMP/ORT env clamps."""
    for env_key in ("MEMORY_ONNX_THREADS", "OMP_NUM_THREADS"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            try:
                return max(1, int(raw))
            except ValueError:
                logger.debug("Invalid %s=%r; falling back to default", env_key, raw)
    return min(4, max(1, (os.cpu_count() or 4) // 3))


def _get_onnx_session(onnx_path: Path, onnxruntime_mod: Any) -> Any:
    """Return a cached thread-safe ORT InferenceSession keyed by path, threads, mtime, and size."""
    global _ONNX_LAST_USED_AT
    resolved_path = str(onnx_path.resolve())
    st = onnx_path.stat()
    intra_threads = _resolve_onnx_intra_threads()
    inter_threads = 1
    cache_key = (resolved_path, intra_threads, inter_threads, st.st_mtime_ns, st.st_size)
    with _ONNX_SESSION_LOCK:
        sess = _ONNX_SESSIONS.get(cache_key)
        if sess is not None:
            now_ts = time.monotonic()
            _ONNX_SESSIONS.move_to_end(cache_key)
            _ONNX_SESSION_LAST_USED[cache_key] = now_ts
            _ONNX_LAST_USED_AT = now_ts
            return sess
        opts = onnxruntime_mod.SessionOptions()
        opts.log_severity_level = 3
        opts.intra_op_num_threads = intra_threads
        opts.inter_op_num_threads = inter_threads
        exec_mode = getattr(onnxruntime_mod, "ExecutionMode", None)
        if exec_mode is not None and hasattr(exec_mode, "ORT_SEQUENTIAL"):
            opts.execution_mode = exec_mode.ORT_SEQUENTIAL
        opts.enable_mem_pattern = True
        opts.enable_cpu_mem_arena = False
        sess = onnxruntime_mod.InferenceSession(resolved_path, sess_options=opts)
        now_ts = time.monotonic()
        # Evict least-recently-used sessions if at capacity
        while len(_ONNX_SESSIONS) >= _ONNX_SESSIONS_MAX:
            old_key, _ = _ONNX_SESSIONS.popitem(last=False)
            _ONNX_SESSION_LAST_USED.pop(old_key, None)
        _ONNX_SESSIONS[cache_key] = sess
        _ONNX_SESSION_LAST_USED[cache_key] = now_ts
        _ONNX_LAST_USED_AT = now_ts
    try:
        from infra.embedding_search import _start_idle_model_sweeper_if_needed

        _start_idle_model_sweeper_if_needed()
    except Exception:
        pass
    return sess


def reset_onnx_sessions() -> int:
    """Drop all cached ONNX InferenceSession instances. Returns evicted count."""
    global _ONNX_LAST_USED_AT
    with _ONNX_SESSION_LOCK:
        evicted = len(_ONNX_SESSIONS)
        _ONNX_SESSIONS.clear()
        _ONNX_SESSION_LAST_USED.clear()
        _ONNX_LAST_USED_AT = 0.0
        return evicted


def unload_idle_onnx_sessions(
    idle_seconds: float | None = None,
    now: float | None = None,
) -> int:
    """Evict cached ONNX sessions individually idle for at least ``idle_seconds``."""
    global _ONNX_LAST_USED_AT
    if idle_seconds is None:
        try:
            from infra.embedding_search import _resolve_idle_unload_seconds

            idle_seconds = _resolve_idle_unload_seconds()
        except Exception:
            idle_seconds = 600.0
    if idle_seconds <= 0:
        return 0
    current = time.monotonic() if now is None else now
    with _ONNX_SESSION_LOCK:
        if not _ONNX_SESSIONS:
            return 0
        stale_keys = [
            k
            for k in list(_ONNX_SESSIONS.keys())
            if (ts := _ONNX_SESSION_LAST_USED.get(k, 0.0)) > 0.0
            and (current - ts) >= idle_seconds
        ]
        for k in stale_keys:
            _ONNX_SESSIONS.pop(k, None)
            _ONNX_SESSION_LAST_USED.pop(k, None)
        if _ONNX_SESSION_LAST_USED:
            _ONNX_LAST_USED_AT = max(_ONNX_SESSION_LAST_USED.values())
        else:
            _ONNX_LAST_USED_AT = 0.0
        return len(stale_keys)


def _is_skill_worthy_onnx(content: str) -> Optional[bool]:
    """1-Layer ONNX Classifier fallback check.

    Returns True if score > 0.85, False if score <= 0.85, or None if unavailable.
    """
    onnxruntime = _import_optional_module("onnxruntime")
    if onnxruntime is None:
        return None
    numpy = _import_optional_module("numpy")
    if numpy is None:
        return None

    onnx_path = Path(__file__).resolve().parent / "models" / "skill_classifier_v1.onnx"
    if not onnx_path.exists():
        onnx_path = Path(__file__).resolve().parent.parent / "models" / "skill_classifier_v1.onnx"
    if not onnx_path.exists():
        return None

    try:
        words = re.findall(r"\b\w+\b", content.lower())
        input_ids = [_ONNX_SKILL_VOCAB.get(w, 1) for w in words]
        max_len = 128
        if len(input_ids) < max_len:
            input_ids += [0] * (max_len - len(input_ids))
        else:
            input_ids = input_ids[:max_len]

        sess = _get_onnx_session(onnx_path, onnxruntime)
        inputs = numpy.array([input_ids], dtype=numpy.int64)
        output = sess.run(None, {"input_ids": inputs})[0]
        score = float(output[0][0])
        return score > 0.85
    except Exception as exc:
        logger.debug("ONNX classification failed: %s", exc)
        return None


def is_skill_worthy(content: str, category: str = "") -> bool:
    """Heuristic: should this memory be turned into a skill?

    Tries AST-based extraction first, then ONNX classification fallback,
    and falls back to regular expression heuristics if dependencies are missing.
    """
    if not content or len(content) < 25:
        return False
    # Filter out auto-save session dumps — they have code blocks but
    # no actual procedure. Without this filter, the 8,000+ session
    # entries would flood memory_skills with duplicates.
    if _AUTO_SAVE_MARKER_RE.search(content) or _AUTO_SAVE_HEADER_RE.search(content):
        return False
    # Veto tool-echo / harness-log noise (about-to-execute, tool-result,
    # sub-agent reports, applied change-set echoes). These are captures
    # of tool calls, not procedures — reject before any positive signal.
    if _JUNK_TOOL_ECHO_MARKERS.search(content):
        return False

    # 1. AST check (Tree-sitter)
    ast_res = _is_skill_worthy_ast(content)
    if ast_res is True:
        return True

    # 2. ONNX Classifier fallback
    onnx_res = _is_skill_worthy_onnx(content)
    if onnx_res is True:
        return True

    # 3. Regex Heuristics fallback
    # Category veto applies regardless of procedural signals once AST/ONNX
    # checks have not returned True.
    cat = (category or "").lower().strip()
    if cat in ("decisions",):
        # Decisions are observations about past calls, not skills.
        return False
    if cat in ("sessions", "auto_save") or cat.startswith("session"):
        return False

    if _STRONG_COMBINED_RE.search(content):
        # One strong signal is enough (non-skill veto only fires when strong == 0).
        return True

    # Category-based bias: lessons/ and projects/ are procedurally
    # skewed in this codebase, so they get a half-signal boost.
    weak = 1 if cat in ("lessons", "projects", "procedures", "howto", "how-to") else 0
    for p in _WEAK_PROCEDURAL_PATTERNS:
        if p.search(content):
            weak += 1
            if weak >= 2:
                return not _NON_SKILL_COMBINED_RE.search(content)

    # When ONNX runtime is unavailable, compensate by recognizing prose with
    # multiple distinct procedural keywords from the classifier vocabulary
    # (e.g., setup + run + docker + deploy) while keeping casual prose rejected.
    # Only evaluate when weak == 1 (if 0, even +1 cannot reach threshold 2).
    if weak == 1 and onnx_res is None:
        if len(set(_ONNX_VOCAB_RE.findall(content.lower()))) >= 3:
            return not _NON_SKILL_COMBINED_RE.search(content)

    return False


def _extract_topic_from_content(content: str) -> str:
    """Extract a topic slug from the first heading or first 60 chars."""
    # Try first markdown heading
    m = re.search(r"^#+\s+(.+?)[\n:]", content, re.MULTILINE)
    if m:
        heading = m.group(1).strip()
        # Slugify: lowercase, replace non-alphanumeric with -
        slug = re.sub(r"[^a-z0-9]+", "-", heading.lower()).strip("-")
        if len(slug) > 3 and len(slug) < 80:
            return slug[:80]
    # Fallback: first 60 chars
    slug = re.sub(r"[^a-z0-9]+", "-", content[:60].lower()).strip("-")
    return slug[:80] or "untitled-skill"


def _extract_triggers(content: str, topic: str) -> list[str]:
    """Extract trigger keywords from content. Used for skill-first lookup."""
    triggers = set()
    # Topic is always a trigger
    for word in re.split(r"[-_\s]+", topic):
        if len(word) >= 3:
            triggers.add(word)
    # Extract from headers
    for m in re.finditer(r"^#+\s+(.+?)[\n:]", content, re.MULTILINE):
        for word in re.findall(r"\b[a-zA-Z]{4,}\b", m.group(1)):
            triggers.add(word.lower())
    # Extract bold keywords (often important in procedural docs)
    for m in re.finditer(r"\*\*([^*]+)\*\*", content):
        for word in re.findall(r"\b[a-zA-Z]{4,}\b", m.group(1)):
            triggers.add(word.lower())
    return sorted(triggers)[:20]


def _extract_steps(content: str) -> list[str]:
    """Extract ordered steps from a procedural memory.

    Returns a list of step strings. If no clear steps, returns the
    raw paragraphs as a single-item list (skill is a single chunk of
    procedural knowledge).
    """
    # Try numbered steps first
    step_pattern = re.compile(
        r"^(?:##\s*(?:step\s+)?\d+[\.\):]\s*(.+)|[-*]\s+(?:\*\*[^*]+\*\*:?\s*)?(.+))$",
        re.MULTILINE | re.IGNORECASE,
    )
    steps = []
    for m in step_pattern.finditer(content):
        text = (m.group(1) or m.group(2) or "").strip()
        if text and len(text) > 5:
            steps.append(text)
    if steps:
        return steps
    # Fallback: split by paragraphs
    paragraphs = [
        p.strip() for p in content.split("\n\n") if p.strip() and len(p.strip()) > 20
    ]
    return paragraphs[:10] if paragraphs else [content[:500]]


def _content_hash(content: str) -> str:
    """Stable hash for deduplication of skill content."""
    import hashlib

    normalized = re.sub(r"\s+", " ", content.lower().strip())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def extract_skill_from_memory(
    memory_id: str, content: str, category: str = ""
) -> Optional[dict]:
    """If the memory is skill-worthy, return a dict describing the skill.

    Returns None if the memory isn't procedural. The dict contains:
      - name: slug-style unique identifier
      - topic: human-readable topic
      - description: short description (first sentence of content)
      - triggers: list of keyword strings
      - steps: list of step strings
      - content_hash: hash for dedup

    P0 fix #5: now accepts an optional ``category`` argument that is
    forwarded to ``is_skill_worthy`` so the lower-threshold detector
    can apply the per-category bias (lessons/ and projects/ get a
    half-signal boost).
    """
    # Derive a category fallback from the memory id prefix when not
    # supplied. Many older memories predate the category column.
    if not category and "/" in memory_id:
        category = memory_id.split("/", 1)[0]
    if is_junk_memory_id(memory_id):
        return None
    content = strip_frontmatter(content)
    if not is_skill_worthy(content, category=category):
        return None

    topic = _extract_topic_from_content(content)
    name = (
        re.sub(r"[^a-z0-9-]+", "-", topic.lower()).strip("-")
        or f"skill-{memory_id[:8]}"
    )
    triggers = _extract_triggers(content, topic)
    steps = _extract_steps(content)
    # First sentence as description (max 200 chars)
    description = re.split(r"[.\n]", content.strip())[0].strip()[:200]
    return {
        "name": name,
        "source_memory_id": memory_id,
        "topic": topic,
        "description": description,
        "triggers": triggers,
        "steps": steps,
        "content_hash": _content_hash(content),
    }


# ---------------------------------------------------------------------------
# Skill contract validation (Step 4a)
# ---------------------------------------------------------------------------

# Modules whose names suggest actionable code references
_CODE_MODULES = re.compile(
    r"(crdt/|save/|search/|infra/|knowledge_graph/|fact/|cron/|hooks/|background/"
    r"|mcp_[a-z]+\.py|memory_[a-z]+\.py|pipeline\.py|orchestrator\.py"
    r"|migration_runner\.py|rate_limiter\.py"
    r"|skill_extractor\.py|session_manager\.py"
    r"|rebuild_index\.py|rebuild_vec_index\.py|consolidate_facts\.py"
    r"|tier_migration\.py|rewrite_links\.py|spaced_repetition\.py"
    r"|neural_forget\.py|consolidation\.py|context_monitor\.py"
    r"|auto_save\.py|background_worker\.py"
    r"|embedding_search\.py)"
)


def verify_skill_contract(skill: dict) -> tuple[bool, str]:
    """Validate that an extracted skill has actionable content.

    A skill that is pure prose without actionable steps is discarded.
    This prevents "junk skills" from accumulating.

    Returns:
        (True, "") if the skill passes validation.
        (False, reason) if the skill should be rejected.
    """
    triggers = skill.get("triggers", [])
    steps = skill.get("steps", [])
    description = skill.get("description", "")
    topic = skill.get("topic", "")

    # Reject pure prose without actionable steps
    if not steps:
        return (False, "no_steps")

    # Reject skills with too few triggers (noise threshold)
    if len(triggers) < 1:
        return (False, "insufficient_triggers")

    # Check if steps contain actionable content (commands, code blocks,
    # numbered steps, shell commands, or code module references)
    all_text = " ".join(steps + [description, topic])
    has_action = (
        _CODE_MODULES.search(all_text)
        or re.search(r"^\$\s", all_text, re.MULTILINE)  # shell commands
        or re.search(r"^\d+\.\s", all_text, re.MULTILINE)  # numbered steps
        or re.search(r"```", all_text)  # code blocks
        or re.search(r"\b(install|create|run|set|configure|deploy|build|fix|update|add|remove|delete|enable|disable)\b", all_text, re.IGNORECASE)  # action verbs
    )
    if not has_action:
        return (False, "no_actionable_content")

    return (True, "")


def _emit_skill_rejected(skill: dict, reason: str) -> None:
    """Emit a skill_rejected event to the trace log."""
    logger.info(
        "skill_rejected: name=%s reason=%s source=%s",
        skill.get("name", "?"),
        reason,
        skill.get("source_memory_id", "?"),
    )


def write_skill_md(
    skill: dict,
    skills_dir: "Path | None" = None,
) -> "Path | None":
    """Write a compiled SKILL.md for *skill* to ~/.agents/skills/{name}/.

    Best-effort: silently skips on any error so the save path is never
    blocked by a filesystem failure.  Skips the write when the
    content_hash matches what's already on disk (idempotent).
    """
    try:
        from pathlib import Path
        from infra.memory_common import atomic_write

        name = skill.get("name", "")
        if not name:
            return None
        base = skills_dir or (Path.home() / ".agents" / "skills")
        target_dir = base / name
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / "SKILL.md"
        # Idempotent: skip write if content_hash matches existing file.
        if target.exists():
            existing = target.read_text(encoding="utf-8")
            if f"content_hash: {skill.get('content_hash', '')}" in existing:
                return Path(target)
        triggers = skill.get("triggers", [])
        primary = ", ".join(triggers[:5]) if triggers else "general"
        yaml_header = (
            f"---\n"
            f"name: {name}\n"
            f"description: '{skill.get('description', '')}'\n"
            f"when_to_use: 'Use when the task involves: {primary}'\n"
            f"disable-model-invocation: true\n"
            f"triggers:\n"
            f"  keywords:\n"
            f"    primary:\n"
            + "".join(f"      - {t}\n" for t in triggers[:10])
            + "    secondary: []\n"
            "---\n"
        )
        steps_md = "\n".join(
            f"{i+1}. {s}" for i, s in enumerate(skill.get("steps", [])[:20])
        )
        body = (
            f"# Skill: {skill.get('topic', name)}\n\n"
            f"> Auto-extracted from memory `{skill.get('source_memory_id', '')}`\n\n"
            f"{steps_md}\n"
        )
        content_hash = skill.get("content_hash", "")
        full = f"{yaml_header}\n{body}\n<!-- content_hash: {content_hash} -->\n"
        atomic_write(target, full, encoding="utf-8")
        return Path(target)
    except Exception as _md_exc:
        logger.debug("write_skill_md skipped for %s: %s", skill.get("name", "?"), _md_exc)
        return None


def _jaccard_triggers(set_a: set, set_b: set) -> float:
    if not set_a or not set_b:
        return 0.0
    return len(set_a & set_b) / len(set_a | set_b)


def save_skill(conn: AnyConnection, skill: dict) -> int:
    """Insert or update a skill in the memory_skills table. Returns the skill id.

    If a skill with the same name exists, updates it (idempotent re-extraction).
    Validates the skill contract before saving — rejects junk skills.
    Applies semantic deduplication (Jaccard > 0.85 on triggers) and handles
    name collisions by appending a counter.
    """
    import json

    # Step 4a: validate skill contract before persisting
    passed, reason = verify_skill_contract(skill)
    if not passed:
        _emit_skill_rejected(skill, reason)
        return -1

    now = time.time()
    skill_content_hash = skill.get("content_hash", "")

    # 1. Exact name match (update existing skill for same memory/name)
    existing = conn.execute(
        "SELECT id, content_hash, source_memory_id FROM memory_skills WHERE name = ?", (skill["name"],)
    ).fetchone()

    if existing:
        skill_id, prev_hash, prev_source = existing
        # If content didn't change, no-op
        if prev_hash == skill_content_hash:
            return int(skill_id)
        # If it's an update to the same memory / skill definition:
        if not prev_source or not skill.get("source_memory_id") or prev_source == skill.get("source_memory_id"):
            conn.execute(
                """UPDATE memory_skills
                   SET source_memory_id = ?, topic = ?, description = ?,
                       triggers = ?, steps = ?, content_hash = ?,
                       updated_at = ?
                   WHERE id = ?""",
                (
                    skill.get("source_memory_id"),
                    skill.get("topic"),
                    skill.get("description"),
                    json.dumps(skill.get("triggers", [])),
                    json.dumps(skill.get("steps", [])),
                    skill.get("content_hash"),
                    now,
                    skill_id,
                ),
            )
            conn.commit()
            return int(skill_id)

    # 2. Exact hash check across any existing skill
    if skill_content_hash:
        existing_hash = conn.execute(
            "SELECT id, content_hash FROM memory_skills WHERE content_hash = ?",
            (skill_content_hash,),
        ).fetchone()
        if existing_hash:
            skill_id = existing_hash[0]
            conn.execute(
                "UPDATE memory_skills SET hit_count = hit_count + 1, updated_at = ? WHERE id = ?",
                (now, skill_id),
            )
            conn.commit()
            return int(skill_id)

    # 3. Semantic deduplication on triggers and topic prefix (against other skills)
    new_triggers = set(skill.get("triggers", []))
    new_topic = (skill.get("topic") or "").lower().strip()
    new_topic_prefix = new_topic.split()[0] if new_topic else ""

    existing_rows = conn.execute(
        "SELECT id, name, topic, description, triggers, content_hash, hit_count, source_memory_id FROM memory_skills"
    ).fetchall()

    for row in existing_rows:
        r_id, _, r_topic, _, r_trig_json, _, _, r_src = (
            row[0], row[1], row[2], row[3], row[4], row[5], row[6], row[7]
        )
        if r_src and skill.get("source_memory_id") and r_src == skill.get("source_memory_id"):
            continue
        try:
            r_trig = set(json.loads(r_trig_json or "[]"))
        except Exception:
            r_trig = set()
        jaccard = _jaccard_triggers(new_triggers, r_trig)
        r_topic_str = (r_topic or "").lower().strip()
        r_topic_prefix = r_topic_str.split()[0] if r_topic_str else ""
        same_prefix = bool(new_topic_prefix and r_topic_prefix and new_topic_prefix == r_topic_prefix)
        if (jaccard > 0.85 and (same_prefix or not r_topic_str)) or jaccard > 0.95:
            # Treat as semantic duplicate: increment hit_count
            conn.execute(
                "UPDATE memory_skills SET hit_count = hit_count + 1, updated_at = ? WHERE id = ?",
                (now, r_id),
            )
            conn.commit()
            return int(r_id)

    # 4. If name collides with a different skill, append suffix counter
    if existing:
        base_name = skill["name"]
        counter = 2
        cand_name = f"{base_name}-{counter}"
        while conn.execute("SELECT id FROM memory_skills WHERE name = ?", (cand_name,)).fetchone():
            counter += 1
            cand_name = f"{base_name}-{counter}"
        skill["name"] = cand_name

    cur = conn.execute(
        """INSERT INTO memory_skills
           (name, source_memory_id, topic, description, triggers, steps,
            content_hash, hit_count, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)""",
        (
            skill["name"],
            skill.get("source_memory_id"),
            skill.get("topic"),
            skill.get("description"),
            json.dumps(skill.get("triggers", [])),
            json.dumps(skill.get("steps", [])),
            skill.get("content_hash"),
            now,
            now,
        ),
    )
    conn.commit()
    return int(cur.lastrowid) if cur.lastrowid is not None else 0


def search_skills(conn: AnyConnection, query: str, limit: int = 5) -> list[dict]:
    """Skill-first search: returns skills whose triggers match the query.

    This is the "indexed memory" path — the system has already figured
    this out, so we return the cached skill instead of running RAG.

    Matching: simple substring + token match against triggers.
    """
    import json

    if not query or not query.strip():
        return []
    # Tokenize query
    query_tokens = set(re.findall(r"\b[a-zA-Z]{3,}\b", query.lower()))
    if not query_tokens:
        return []
    rows = conn.execute(
        """SELECT id, name, topic, description, triggers, steps,
                  hit_count, last_used_at, created_at
           FROM memory_skills
           ORDER BY hit_count DESC, created_at DESC"""
    ).fetchall()
    results = []
    for row in rows:
        rid, name, topic, desc, triggers_json, steps_json, hits, last_used, created = (
            row
        )
        try:
            triggers = set(json.loads(triggers_json or "[]"))
        except (json.JSONDecodeError, TypeError):
            triggers = set()
        # Score: number of matching trigger tokens
        overlap = query_tokens & triggers
        if not overlap:
            # Fallback: topic or name substring
            if any(t in (topic or "").lower() for t in query_tokens):
                score = 1
            else:
                continue
        else:
            score = len(overlap)
        results.append(
            {
                "id": rid,
                "name": name,
                "topic": topic or "",
                "description": desc or "",
                "score": score,
                "matched_triggers": sorted(overlap),
                "hit_count": hits or 0,
                "last_used_at": last_used,
                "steps": json.loads(steps_json or "[]"),
            }
        )
    results.sort(key=lambda r: (r["score"], r["hit_count"]), reverse=True)
    return results[:limit]


def record_skill_hit(conn: AnyConnection, skill_id: int) -> None:
    """Record a skill hit using G-Counter on hit_vector and LWW on last_used_vector."""
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(memory_skills)").fetchall()}
    except Exception as e:
        logger.warning("record_skill_hit failed: %s", e)
        cols = set()
    if "hit_vector" not in cols or "last_used_vector" not in cols or "logical_clock" not in cols:
        conn.execute(
            "UPDATE memory_skills SET hit_count = hit_count + 1, last_used_at = ? WHERE id = ?",
            (time.time(), skill_id),
        )
        conn.commit()
        return

    now = time.time()
    row = conn.execute(
        "SELECT hit_vector, last_used_vector, logical_clock FROM memory_skills WHERE id = ?",
        (skill_id,),
    ).fetchone()
    if row is None:
        return
    hit_vector: dict[str, int]
    last_used_vector: dict[str, float]
    try:
        hit_vector = json.loads(row[0] or "{}")
        if not isinstance(hit_vector, dict):
            hit_vector = {}
    except (json.JSONDecodeError, TypeError):
        hit_vector = {}
    try:
        last_used_vector = json.loads(row[1] or "{}")
        if not isinstance(last_used_vector, dict):
            last_used_vector = {}
    except (json.JSONDecodeError, TypeError):
        last_used_vector = {}
    agent_id = _resolve_skill_agent_id()
    hit_vector[agent_id] = hit_vector.get(agent_id, 0) + 1
    last_used_vector[agent_id] = now
    hit_count = sum(hit_vector.values())
    last_used_at = max(last_used_vector.values()) if last_used_vector else now
    logical_clock = (row[2] or 0) + 1
    conn.execute(
        """UPDATE memory_skills
           SET hit_vector = ?, last_used_vector = ?, hit_count = ?,
               last_used_at = ?, logical_clock = ?
           WHERE id = ?""",
        (json.dumps(hit_vector), json.dumps(last_used_vector),
         hit_count, last_used_at, logical_clock, skill_id),
    )
    conn.commit()


def _resolve_skill_agent_id() -> str:
    """Resolve the local agent id for skill hit-vector keys."""
    import os
    agent_id = os.environ.get("MEMORY_AGENT_ID", "").strip()
    if not agent_id:
        try:
            import socket
            agent_id = socket.gethostname()
        except Exception as e:
            logger.warning("_resolve_skill_agent_id failed: %s", e)
            agent_id = "local"
    return agent_id or "local"


def merge_skills(a: dict, b: dict) -> dict:
    """Merge two skill records using G-Counter (hit_vector) + LWW (other fields).

    Both ``a`` and ``b`` are dicts with the same schema as ``memory_skills`` rows
    (including serialized ``hit_vector`` and ``last_used_vector`` JSON strings).
    Returns a single merged skill dict.
    """
    merged = dict(a)
    hv_a: dict[str, int] = {}
    hv_b: dict[str, int] = {}
    luv_a: dict[str, float] = {}
    luv_b: dict[str, float] = {}
    for key, raw in (("hit_vector", a.get("hit_vector")), ("last_used_vector", a.get("last_used_vector"))):
        try:
            parsed = json.loads(raw or "{}")
            if isinstance(parsed, dict):
                if key == "hit_vector":
                    hv_a = parsed
                else:
                    luv_a = parsed
        except (json.JSONDecodeError, TypeError):
            pass
    for key, raw in (("hit_vector", b.get("hit_vector")), ("last_used_vector", b.get("last_used_vector"))):
        try:
            parsed = json.loads(raw or "{}")
            if isinstance(parsed, dict):
                if key == "hit_vector":
                    hv_b = parsed
                else:
                    luv_b = parsed
        except (json.JSONDecodeError, TypeError):
            pass
    merged_hit_vector = {k: max(hv_a.get(k, 0), hv_b.get(k, 0)) for k in set(hv_a) | set(hv_b)}
    merged_luv = {k: max(luv_a.get(k, 0.0), luv_b.get(k, 0.0)) for k in set(luv_a) | set(luv_b)}
    merged["hit_vector"] = json.dumps(merged_hit_vector)
    merged["last_used_vector"] = json.dumps(merged_luv)
    merged["hit_count"] = sum(merged_hit_vector.values())
    merged["last_used_at"] = max(merged_luv.values()) if merged_luv else merged.get("last_used_at", time.time())
    cl_a = a.get("logical_clock") or 0
    cl_b = b.get("logical_clock") or 0
    merged["logical_clock"] = max(cl_a, cl_b) + 1
    ts_a = (a.get("updated_at") or 0)
    ts_b = (b.get("updated_at") or 0)
    winner = a if ts_a >= ts_b else b
    loser = b if winner is a else a
    for field in ("description", "triggers", "steps", "content_hash", "topic",
                  "source_memory_id", "name"):
        wv = winner.get(field)
        lv = loser.get(field)
        if wv in (None, "") and lv not in (None, ""):
            merged[field] = lv
        elif wv not in (None, ""):
            merged[field] = wv
    merged["updated_at"] = time.time()
    return merged


def merge_and_save_skill(conn: AnyConnection, incoming: dict) -> dict:
    """Merge an incoming skill from sync into the local database.

    Looks up the skill by ``name`` (scoped by ``tenant_id`` when the column
    exists); if found, merges with the existing same-tenant record; otherwise
    inserts the incoming record. Rejects cross-tenant ``name`` collisions when
    ``memory_skills.name`` carries a global UNIQUE constraint. Returns the
    merged skill dict, or ``{}`` when rejected.

    Validates the skill contract before persisting — rejects junk skills
    that lack actionable content.
    """
    ensure_skill_schema(conn)
    skill_data = dict(incoming)
    # Normalize triggers/steps: verify_skill_contract expects lists,
    # but incoming from sync may have them as JSON strings.
    check_skill = dict(skill_data)
    for _key in ("triggers", "steps"):
        if isinstance(check_skill.get(_key), str):
            try:
                check_skill[_key] = json.loads(check_skill[_key])
            except (json.JSONDecodeError, TypeError):
                check_skill[_key] = []
    passed, reason = verify_skill_contract(check_skill)
    if not passed:
        _emit_skill_rejected(skill_data, reason)
        return {}

    cols = [d[1] for d in conn.execute("PRAGMA table_info(memory_skills)").fetchall()]
    has_tenant = "tenant_id" in cols
    raw_tid = skill_data.get("tenant_id")
    if raw_tid is None:
        eff_tid = "default"
    elif isinstance(raw_tid, str):
        eff_tid = raw_tid.strip() or "default"
    else:
        _emit_skill_rejected(skill_data, "invalid tenant_id")
        return {}
    skill_data["tenant_id"] = eff_tid

    skill_name = skill_data.get("name")
    if has_tenant:
        row = conn.execute(
            "SELECT * FROM memory_skills WHERE name = ? AND tenant_id = ?",
            (skill_name, eff_tid),
        ).fetchone()
        if not row:
            other = conn.execute(
                "SELECT 1 FROM memory_skills WHERE name = ? AND tenant_id IS NOT ? LIMIT 1",
                (skill_name, eff_tid),
            ).fetchone()
            if other is not None:
                logger.warning(
                    "merge_and_save_skill: rejecting cross-tenant name collision for %r (tenant=%r)",
                    skill_name,
                    eff_tid,
                )
                _emit_skill_rejected(skill_data, "cross-tenant skill name collision")
                return {}
    else:
        row = conn.execute(
            "SELECT * FROM memory_skills WHERE name = ?",
            (skill_name,),
        ).fetchone()

    if row:
        existing = dict(zip(cols, row))
        merged = merge_skills(existing, skill_data)
        if has_tenant:
            merged["tenant_id"] = existing.get("tenant_id", eff_tid)
            conn.execute(
                """UPDATE memory_skills
                   SET topic = ?, description = ?, triggers = ?, steps = ?,
                       content_hash = ?, source_memory_id = ?,
                       hit_vector = ?, last_used_vector = ?,
                       hit_count = ?, last_used_at = ?, logical_clock = ?,
                       updated_at = ?
                   WHERE id = ? AND tenant_id = ?""",
                (
                    merged.get("topic"),
                    merged.get("description"),
                    merged.get("triggers"),
                    merged.get("steps"),
                    merged.get("content_hash"),
                    merged.get("source_memory_id"),
                    merged.get("hit_vector"),
                    merged.get("last_used_vector"),
                    merged.get("hit_count"),
                    merged.get("last_used_at"),
                    merged.get("logical_clock"),
                    time.time(),
                    merged.get("id"),
                    eff_tid,
                ),
            )
        else:
            conn.execute(
                """UPDATE memory_skills
                   SET topic = ?, description = ?, triggers = ?, steps = ?,
                       content_hash = ?, source_memory_id = ?,
                       hit_vector = ?, last_used_vector = ?,
                       hit_count = ?, last_used_at = ?, logical_clock = ?,
                       updated_at = ?
                   WHERE id = ?""",
                (
                    merged.get("topic"),
                    merged.get("description"),
                    merged.get("triggers"),
                    merged.get("steps"),
                    merged.get("content_hash"),
                    merged.get("source_memory_id"),
                    merged.get("hit_vector"),
                    merged.get("last_used_vector"),
                    merged.get("hit_count"),
                    merged.get("last_used_at"),
                    merged.get("logical_clock"),
                    time.time(),
                    merged.get("id"),
                ),
            )
        conn.commit()
        return merged

    now = time.time()
    if skill_data.get("created_at") is None:
        skill_data["created_at"] = now
    if skill_data.get("updated_at") is None:
        skill_data["updated_at"] = now
    if skill_data.get("hit_count") is None:
        skill_data["hit_count"] = 0
    if skill_data.get("logical_clock") is None:
        skill_data["logical_clock"] = 0
    skill_data["hit_vector"] = skill_data.get("hit_vector") or json.dumps({})
    skill_data["last_used_vector"] = skill_data.get("last_used_vector") or json.dumps({})
    if has_tenant:
        conn.execute(
            """INSERT INTO memory_skills
               (name, source_memory_id, topic, description, triggers, steps,
                content_hash, hit_count, last_used_at, created_at, updated_at,
                hit_vector, last_used_vector, logical_clock, tenant_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                skill_name,
                skill_data.get("source_memory_id"),
                skill_data.get("topic"),
                skill_data.get("description"),
                skill_data.get("triggers"),
                skill_data.get("steps"),
                skill_data.get("content_hash"),
                skill_data.get("hit_count", 0),
                skill_data.get("last_used_at"),
                skill_data.get("created_at", now),
                skill_data.get("updated_at", now),
                skill_data.get("hit_vector"),
                skill_data.get("last_used_vector"),
                skill_data.get("logical_clock", 0),
                eff_tid,
            ),
        )
        conn.commit()
        _row = conn.execute(
            "SELECT * FROM memory_skills WHERE name = ? AND tenant_id = ?",
            (skill_name, eff_tid),
        ).fetchone()
    else:
        conn.execute(
            """INSERT INTO memory_skills
               (name, source_memory_id, topic, description, triggers, steps,
                content_hash, hit_count, last_used_at, created_at, updated_at,
                hit_vector, last_used_vector, logical_clock)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                skill_name,
                skill_data.get("source_memory_id"),
                skill_data.get("topic"),
                skill_data.get("description"),
                skill_data.get("triggers"),
                skill_data.get("steps"),
                skill_data.get("content_hash"),
                skill_data.get("hit_count", 0),
                skill_data.get("last_used_at"),
                skill_data.get("created_at", now),
                skill_data.get("updated_at", now),
                skill_data.get("hit_vector"),
                skill_data.get("last_used_vector"),
                skill_data.get("logical_clock", 0),
            ),
        )
        conn.commit()
        _row = conn.execute(
            "SELECT * FROM memory_skills WHERE name = ?",
            (skill_name,),
        ).fetchone()
    populated = dict(zip(cols, _row)) if _row else {}
    return populated


def list_skills(conn: AnyConnection, limit: int = 50) -> list[dict]:
    """List all skills, ordered by hit_count desc (most-used first).

    Step 4b: suppresses skills with fitness_score < 0.2. Fitness decays
    when a skill is never used; skills below the threshold are hidden
    from the list but not deleted (they can recover if reinforced).
    """

    try:
        rows = conn.execute(
            """SELECT id, name, topic, description, hit_count, last_used_at,
                      created_at, fitness_score
               FROM memory_skills
               WHERE fitness_score >= 0.2 OR fitness_score IS NULL
               ORDER BY hit_count DESC, created_at DESC
               LIMIT ?""",
            (limit,),
        ).fetchall()
    except sqlite3.OperationalError as e:
        if "no such table" in str(e).lower():
            return []
        raise
    return [
        {
            "id": r[0],
            "name": r[1],
            "topic": r[2] or "",
            "description": r[3] or "",
            "hit_count": r[4] or 0,
            "last_used_at": r[5],
            "created_at": r[6],
            "fitness_score": r[7] if r[7] is not None else 1.0,
        }
        for r in rows
    ]


def decay_skill_fitness(conn: AnyConnection, decay_rate: float = 0.05) -> int:
    """Decay fitness_score for skills that haven't been used recently.

    Step 4b: skills with last_used_at older than 7 days lose
    ``decay_rate`` from their fitness_score per call. Skills that
    have never been used (last_used_at IS NULL) decay faster.

    Returns the number of skills affected.
    """
    import time as _time

    now = _time.time()
    seven_days = 7 * 86400

    # Decay skills not used in 7+ days
    cur = conn.execute(
        """UPDATE memory_skills
           SET fitness_score = MAX(0.0, fitness_score - ?),
               updated_at = ?
           WHERE last_used_at IS NOT NULL
             AND (? - last_used_at) > ?
             AND fitness_score > 0.0""",
        (decay_rate, now, now, seven_days),
    )
    affected = cur.rowcount or 0

    # Decay never-used skills faster (2x rate)
    cur2 = conn.execute(
        """UPDATE memory_skills
           SET fitness_score = MAX(0.0, fitness_score - ?),
               updated_at = ?
           WHERE last_used_at IS NULL
             AND fitness_score > 0.0""",
        (decay_rate * 2, now),
    )
    affected += cur2.rowcount or 0

    conn.commit()
    if affected:
        logger.info("decay_skill_fitness: decayed %d skills", affected)
    return affected


def extract_skill_for_memory(
    conn: AnyConnection,
    note_id: str,
    content: str,
    category: str = "",
) -> dict | None:
    """Best-effort skill extraction for a single memory (post-save hook helper).

    Ensures the skill schema exists, checks if the memory is skill-worthy,
    extracts the skill, and persists it (idempotent via content_hash).
    Returns the skill dict on success, None if not skill-worthy or on error.
    Swallows all exceptions so the save path never fails because of skill
    extraction.

    P0 fix #5: accepts a ``category`` argument that is forwarded to
    ``is_skill_worthy`` so the lower-threshold detector can apply its
    per-category bias.
    """
    try:
        ensure_skill_schema(conn)
        if not category and "/" in note_id:
            category = note_id.split("/", 1)[0]
        skill = extract_skill_from_memory(note_id, content, category=category)
        if skill is None:
            return None
        skill_id = save_skill(conn, skill)
        # Only materialize the .md when the DB accepted the skill
        # (save_skill returns -1 when verify_skill_contract rejects it).
        # Writing the file regardless caused DB/disk drift: hundreds of
        # junk skill dirs with no backing row (observed 2026-08-06).
        if skill_id is None or int(skill_id) <= 0:
            return None
        write_skill_md(skill)
        conn.commit()
        return skill
    except Exception as e:
        logger.warning("extract_skill_for_memory failed: %s", e)
        return None
