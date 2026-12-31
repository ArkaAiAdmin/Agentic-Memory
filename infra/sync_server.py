"""Threaded HTTP sync server for auto multi-agent memory sync.

Serves three endpoints so peer agents can discover, pull, and push
CRDT-tracked memories over plain HTTP (stdlib only, no dependencies).

Endpoints
---------
``GET /health``
    Lightweight liveness probe. Returns agent id and note count.

``GET /crdt/changes?since=<unix_epoch>&agent=<agent_id>&limit=<N>``
    Return memories modified after ``since`` (an ISO-8601 timestamp).
    ``limit`` caps the response (default 200, max 1000).
    Response: ``{"changes": [{"id": ..., "content": ..., "source_file": ...,
    "logical_clock": ..., "version_vector": ..., "updated_at": ...}, ...]}``

``POST /crdt/push``
    Accept a batch of remote notes and merge them via CRDT.
    Body (JSON): ``{"agent_id": "...", "notes": {...}}``
    where ``notes`` has the same shape as ``crdt_sync_all`` expects:
    ``{note_id: [content, source_file, logical_clock, version_vector, sender_clock]}``
    Response: ``{"applied": N, "conflict": N, "rejected": N, "total": N}``

Threading
---------
The server runs in a daemon thread managed by ``SyncServer``. Call
``start()`` to launch and ``stop()`` to shut down (graceful via
``shutdown()`` on the underlying ``HTTPServer``).
"""

from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timedelta, timezone
import json
import logging
import os
import re
import socket
import sqlite3
import ssl
import stat
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Optional

from infra.http_server import NoFQDNThreadingHTTPServer

if TYPE_CHECKING:
    from infra.mdns_discovery import MDNSAdvertiser, MDNSBrowser
from urllib.parse import parse_qs, quote, unquote, urlparse

logger = logging.getLogger(__name__)

# Gate 3 = Option A: network listeners default fail-closed.
DEFAULT_AUTH_MODE = "closed"
os.environ.setdefault("MEMORY_AUTH_MODE", DEFAULT_AUTH_MODE)


def _sync_auth_mode() -> str:
    """Return effective auth mode via the central authorizer parser."""
    from infra.authorizer import _auth_mode
    return _auth_mode()


# B8 fix: require a bearer token for all mutating endpoints.
# Health is still unauthenticated; /crdt/changes and /crdt/push check.
# Falls back to MEMORY_API_TOKEN so the dashboard's Bearer token (same value
# it sends to OPENCODE's rest-api on 9879) also authorizes against the
# peer sync servers (OPENCODE on 9878, AMI on 9880) — read-only
# /api/v1/query included.
SYNC_AUTH_TOKEN = (
    os.environ.get("MEMORY_SYNC_TOKEN", "").strip()
    or os.environ.get("MEMORY_API_TOKEN", "").strip()
)

# SEC-1 / A9 hardening: require token authentication by default across all interfaces,
# including loopback. Unauthenticated loopback access requires explicit opt-out via
# MEMORY_SYNC_ALLOW_UNAUTHENTICATED_LOOPBACK=1.
_ALLOW_UNAUTH_LOOPBACK = os.environ.get(
    "MEMORY_SYNC_ALLOW_UNAUTHENTICATED_LOOPBACK", ""
).lower() in ("1", "true", "yes", "on")

_TOKEN_REQUIRED_ENV = os.environ.get("MEMORY_SYNC_TOKEN_REQUIRED", "")
if _TOKEN_REQUIRED_ENV:
    _TOKEN_REQUIRED = _TOKEN_REQUIRED_ENV.lower() in ("1", "true", "yes", "on")
else:
    _TOKEN_REQUIRED = not _ALLOW_UNAUTH_LOOPBACK


def _effective_sync_token() -> str:
    if (
        "MEMORY_SYNC_TOKEN" in os.environ
        or "MEMORY_API_TOKEN" in os.environ
        or "MEMORY_API_TOKEN_FILE" in os.environ
    ):
        sync_tok = os.environ.get("MEMORY_SYNC_TOKEN", "").strip()
        if sync_tok:
            return sync_tok
        try:
            from infra.api_token import resolve_api_token_from_env

            return resolve_api_token_from_env()
        except ValueError:
            return ""
    return SYNC_AUTH_TOKEN


def _token_required_for_host(host: str) -> bool:
    """Return True when sync auth token enforcement is required for *host*."""
    allow_unauth = _effective_allow_unauth_loopback()
    token_required_env = os.environ.get("MEMORY_SYNC_TOKEN_REQUIRED", "")
    if token_required_env:
        token_required = token_required_env.lower() in ("1", "true", "yes", "on")
    else:
        token_required = not allow_unauth
    # Non-loopback MUST ALWAYS require token authentication regardless of TOKEN_REQUIRED=0.
    if not _is_loopback(host):
        return True
    return token_required


def _effective_allow_unauth_loopback() -> bool:
    if "MEMORY_SYNC_ALLOW_UNAUTHENTICATED_LOOPBACK" in os.environ:
        return os.environ["MEMORY_SYNC_ALLOW_UNAUTHENTICATED_LOOPBACK"].lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
    return _ALLOW_UNAUTH_LOOPBACK


# Y1 fix: configurable CORS allowlist.  Default = no external CORS.
# Set MEMORY_SYNC_CORS_ORIGINS="https://a.example,https://b.example"
# to allow specific origins.  Never set "*" implicitly or match prefixes.
SYNC_CORS_ORIGINS = frozenset(
    o.strip()
    for o in os.environ.get("MEMORY_SYNC_CORS_ORIGINS", "").split(",")
    if o.strip() and o.strip() != "*"
)

_LOCAL_ORIGIN_HOSTS = {
    "http": frozenset({"localhost", "127.0.0.1", "::1", "tauri.localhost"}),
    "https": frozenset({"tauri.localhost"}),
    "tauri": frozenset({"localhost"}),
    "asset": frozenset({"localhost"}),
}


def _configured_cors_origins() -> frozenset[str]:
    if "MEMORY_SYNC_CORS_ORIGINS" in os.environ:
        return frozenset(
            o.strip()
            for o in os.environ["MEMORY_SYNC_CORS_ORIGINS"].split(",")
            if o.strip() and o.strip() != "*"
        )
    return SYNC_CORS_ORIGINS


def _is_allowed_origin(origin: str) -> bool:
    """Validate an Origin header via exact allowlist and parsed host match."""
    if not origin or origin in ("*", "null"):
        return False
    if any(ch in origin for ch in ("\r", "\n", " ", "\t", "@")):
        return False
    if origin in _configured_cors_origins():
        return True
    try:
        parsed = urlparse(origin)
        port = parsed.port
    except ValueError:
        return False
    if port is not None and not (1 <= port <= 65535):
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if parsed.path or parsed.params or parsed.query or parsed.fragment:
        return False
    allowed_hosts = _LOCAL_ORIGIN_HOSTS.get(parsed.scheme.lower())
    if not allowed_hosts:
        return False
    host = (parsed.hostname or "").lower()
    return host in allowed_hosts


# SEC-002 constants for /api/v1/query validation and SQLite authorizer.
_TENANT_ID_RE = re.compile(r"\A[a-zA-Z0-9_\-]+\Z")
_MAX_QUERY_SQL_LEN = 4096
_MAX_QUERY_PARAMS = 50
_QUERY_TIMEOUT_S = 2.0

_QUERY_TENANT_TABLES = frozenset(
    {
        "memories",
        "memory_chunks",
        "memory_embeddings",
        "chunks",
        "kg_entities",
        "kg_edges",
        "kg_facts",
        "facts",
        "kg_entity_crdt",
        "kg_edge_crdt",
        "kg_entity_crdt_append",
        "kg_edge_crdt_append",
        "memory_field_crdt",
        "agent_registry_crdt",
        "sessions",
        "decision_threads",
        "thread_events",
        "belief_assertions",
        "entailment_chains",
        "memory_skills",
        "shared_memories",
        "shared_tasks",
        "agent_messages",
    }
)

_QUERY_BLOCKED_TABLES = frozenset(
    {
        "sqlite_master",
        "sqlite_schema",
        "sqlite_temp_master",
        "sqlite_temp_schema",
        "principals",
        "principal_identities",
        "principal_roles_audit",
        "roles",
        "role_bindings",
        "policies",
        "acl_overrides",
        "api_tokens",
        "users",
        "tenants",
        "secrets",
        "idem_token_key",
        "sso_idp_cache",
        "saga_log",
        "saga_audit_log",
        "file_locks",
        "system_locks",
        "distributed_locks",
        "coordination_audit",
        "memory_audit_log",
        "sync_log",
        "agent_messages",
    }
)

_QUERY_BLOCKED_FUNCTIONS = frozenset(
    {
        "load_extension",
        "fts3_tokenizer",
        "fts5_source_id",
        "sqlite_version",
        "sqlite_source_id",
        "sqlite_compileoption_used",
        "sqlite_compileoption_get",
        "readfile",
        "writefile",
        "edit",
        "sqlar_compress",
        "sqlar_uncompress",
        "randomblob",
        "zeroblob",
    }
)

_QUERY_DISALLOWED_KEYWORDS = frozenset(
    {
        "INSERT",
        "UPDATE",
        "DELETE",
        "REPLACE",
        "DROP",
        "ALTER",
        "CREATE",
        "ATTACH",
        "DETACH",
        "PRAGMA",
        "VACUUM",
        "REINDEX",
        "ANALYZE",
        "BEGIN",
        "COMMIT",
        "ROLLBACK",
        "SAVEPOINT",
        "RELEASE",
    }
)

_TENANT_ALIAS_AS_RE = re.compile(
    r"(?:'__STR__'|\b\d+(?:\.\d+)?)\s+AS\s+[\"'`\[]?tenant_id[\"'`\]]?\b",
    re.IGNORECASE,
)
_TENANT_ALIAS_IMPLICIT_RE = re.compile(
    r"(?:'__STR__'|\b\d+(?:\.\d+)?)\s+[\"'`\[]?tenant_id[\"'`\]]?\b",
    re.IGNORECASE,
)


def _strip_sql_comments_and_mask_literals(sql: str) -> tuple[str | None, str | None]:
    """Return (comment_stripped_sql, literal_masked_sql) or (None, error)."""
    if "\x00" in sql:
        return None, "Forbidden: NUL byte in query"
    stripped_parts: list[str] = []
    masked_parts: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if ch == "'":
            stripped_parts.append("'")
            masked_parts.append("'__STR__'")
            i += 1
            closed = False
            while i < n:
                c = sql[i]
                stripped_parts.append(c)
                if c == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        stripped_parts.append("'")
                        i += 2
                        continue
                    closed = True
                    i += 1
                    break
                i += 1
            if not closed:
                return None, "Invalid SQL: unterminated string literal"
        elif ch == '"':
            stripped_parts.append('"')
            masked_parts.append('"')
            i += 1
            closed = False
            while i < n:
                c = sql[i]
                stripped_parts.append(c)
                if c == '"':
                    if i + 1 < n and sql[i + 1] == '"':
                        stripped_parts.append('"')
                        masked_parts.append('""')
                        i += 2
                        continue
                    masked_parts.append('"')
                    closed = True
                    i += 1
                    break
                if c == ";":
                    masked_parts.append(" ")
                elif c == "-" and i + 1 < n and sql[i + 1] == "-":
                    stripped_parts.append("-")
                    masked_parts.append("  ")
                    i += 2
                    continue
                elif c == "/" and i + 1 < n and sql[i + 1] == "*":
                    stripped_parts.append("*")
                    masked_parts.append("  ")
                    i += 2
                    continue
                elif c == "*" and i + 1 < n and sql[i + 1] == "/":
                    stripped_parts.append("/")
                    masked_parts.append("  ")
                    i += 2
                    continue
                else:
                    masked_parts.append(c)
                i += 1
            if not closed:
                return None, "Invalid SQL: unterminated quoted identifier"
        elif ch == "-" and nxt == "-":
            i += 2
            while i < n and sql[i] != "\n":
                i += 1
            stripped_parts.append(" ")
            masked_parts.append(" ")
        elif ch == "/" and nxt == "*":
            i += 2
            closed = False
            while i + 1 < n:
                if sql[i] == "*" and sql[i + 1] == "/":
                    i += 2
                    closed = True
                    break
                i += 1
            if not closed:
                return None, "Invalid SQL: unterminated block comment"
            stripped_parts.append(" ")
            masked_parts.append(" ")
        else:
            stripped_parts.append(ch)
            masked_parts.append(ch)
            i += 1
    return "".join(stripped_parts).strip(), "".join(masked_parts).strip()


def _validate_readonly_query(sql: str) -> tuple[str | None, str | None, int]:
    """Validate client SQL for read-only tenant-scoped execution.

    Returns ``(clean_sql, error_message, http_status)``.
    """
    if not isinstance(sql, str) or not sql.strip():
        return None, "sql (str) required", 400
    if len(sql) > _MAX_QUERY_SQL_LEN:
        return None, "Query exceeds maximum length", 400

    clean_sql, masked_sql = _strip_sql_comments_and_mask_literals(sql)
    if clean_sql is None or masked_sql is None:
        return None, masked_sql or "Invalid SQL", 403

    if ";" in masked_sql:
        before, after = masked_sql.split(";", 1)
        if after.strip() or ";" in after:
            return None, "Forbidden: multi-statement queries are not allowed", 403
        # Trim single trailing semicolon from clean_sql safely.
        clean_sql = clean_sql.rstrip().rstrip(";").rstrip()
        masked_sql = before.strip()

    head_candidate = masked_sql.lstrip("(").strip()
    head = head_candidate.split(None, 1)[0].upper() if head_candidate else ""
    if head not in ("SELECT", "WITH"):
        return None, "Forbidden: only SELECT/WITH queries are allowed", 403

    for kw in _QUERY_DISALLOWED_KEYWORDS:
        if re.search(rf"\b{kw}\b", masked_sql, re.IGNORECASE):
            return None, "Forbidden SQL keyword", 403

    if re.search(r"\bpragma_[a-zA-Z0-9_]+\b", masked_sql, re.IGNORECASE):
        return None, "Forbidden: PRAGMA functions are not allowed", 403

    for fn in _QUERY_BLOCKED_FUNCTIONS:
        if re.search(rf"\b{fn}\s*\(", masked_sql, re.IGNORECASE):
            return None, "Forbidden SQL function", 403

    if re.search(r"\bsqlite_[a-zA-Z0-9_]*\b", masked_sql, re.IGNORECASE):
        return None, "Forbidden: system tables are not allowed", 403

    for tbl in _QUERY_BLOCKED_TABLES:
        if re.search(rf"\b{tbl}\b", masked_sql, re.IGNORECASE):
            return None, "Forbidden: access to restricted table denied", 403

    if _TENANT_ALIAS_AS_RE.search(masked_sql) or _TENANT_ALIAS_IMPLICIT_RE.search(
        masked_sql
    ):
        return None, "Forbidden: overriding tenant_id is not allowed", 403

    return clean_sql, None, 200


def _build_query_authorizer(
    tenant_tables: frozenset[str],
    unmapped_tenant_tables: frozenset[str] = frozenset(),
) -> Callable[[int, Optional[str], Optional[str], Optional[str], Optional[str]], int]:
    """Build a strict SQLite authorizer blocking bypasses and writes."""

    def _authorize(
        action: int,
        arg1: Optional[str],
        arg2: Optional[str],
        dbname: Optional[str],
        source: Optional[str],
    ) -> int:
        if action not in (
            sqlite3.SQLITE_SELECT,
            sqlite3.SQLITE_READ,
            sqlite3.SQLITE_FUNCTION,
        ):
            return sqlite3.SQLITE_DENY

        if action == sqlite3.SQLITE_FUNCTION:
            fn_name = (arg2 or "").lower()
            if not fn_name or fn_name.startswith("pragma_") or fn_name in _QUERY_BLOCKED_FUNCTIONS:
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        if action == sqlite3.SQLITE_READ:
            table_name = (arg1 or "").lower()
            db_name = (dbname or "").lower()
            src_name = (source or "").lower()
            if (
                table_name.startswith("pragma_")
                or table_name.startswith("sqlite_")
                or table_name in unmapped_tenant_tables
            ):
                return sqlite3.SQLITE_DENY
            # Strict allowlist: permit only tenant-scoped TEMP VIEWs and their
            # backing main table reads (plus temp._sync_query_ctx read by those views).
            if db_name == "main" and table_name in tenant_tables and src_name == table_name:
                return sqlite3.SQLITE_OK
            if db_name == "temp" and table_name == "_sync_query_ctx" and src_name in tenant_tables:
                return sqlite3.SQLITE_OK
            if db_name == "temp" and table_name in tenant_tables:
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY

        return sqlite3.SQLITE_OK

    return _authorize


_MAX_QUERY_SCHEMA_CACHE_ENTRIES = 128
_QUERY_SCHEMA_CACHE_LOCK = threading.Lock()
_QUERY_SCHEMA_CACHE_GEN = 0
_DbIdentity = tuple[int, int, str, int, int, int]
_SchemaCacheKey = tuple[int, int, str, int, int, int, int]
_QUERY_SCHEMA_CACHE: (
    OrderedDict[_SchemaCacheKey, tuple[frozenset[str], frozenset[str]]]
) = OrderedDict()


def _clear_query_tenant_schema_cache() -> None:
    """Clear the bounded tenant-table schema probe cache."""
    global _QUERY_SCHEMA_CACHE_GEN
    with _QUERY_SCHEMA_CACHE_LOCK:
        _QUERY_SCHEMA_CACHE_GEN += 1
        _QUERY_SCHEMA_CACHE.clear()


def _stat_db_identity(raw_path: str) -> Optional[_DbIdentity]:
    """Return ``(st_dev, st_ino, resolved_path, st_ctime_ns, st_mtime_ns, st_size)``."""
    try:
        resolved_path = os.path.realpath(raw_path)
        st = os.stat(resolved_path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    return (
        int(st.st_dev),
        int(st.st_ino),
        resolved_path,
        int(st.st_ctime_ns),
        int(st.st_mtime_ns),
        int(st.st_size),
    )


def _get_main_db_identity(conn: sqlite3.Connection) -> Optional[_DbIdentity]:
    """Return full stat fingerprint for persistent ``main`` DB, or ``None``.

    Tuple layout: ``(st_dev, st_ino, resolved_path, st_ctime_ns, st_mtime_ns, st_size)``.
    ``resolved_path`` stays at index 2 for compatibility. Rejects empty paths,
    in-memory DBs (``:memory:``, ``file::memory:``, ``mode=memory``),
    non-regular files, and un-stat-able paths so callers bypass caching and
    probe fresh.
    """
    rows = conn.execute("PRAGMA database_list").fetchall()
    raw_path = ""
    for row in rows:
        if len(row) >= 3 and str(row[1]).lower() == "main":
            raw_path = str(row[2] or "")
            break
    if not raw_path:
        return None
    lowered = raw_path.lower()
    if raw_path == ":memory:" or ":memory:" in lowered or "mode=memory" in lowered:
        return None
    if lowered.startswith("file:"):
        parsed = urlparse(raw_path)
        qs = parse_qs(parsed.query)
        if any(v.lower() == "memory" for v in qs.get("mode", [])):
            return None
        candidate = unquote(parsed.path)
        if not candidate or ":memory:" in candidate.lower():
            return None
        raw_path = candidate
    return _stat_db_identity(raw_path)


def _read_main_schema_version(conn: sqlite3.Connection) -> Optional[int]:
    """Return ``PRAGMA main.schema_version`` as an int, or ``None`` if unavailable."""
    row = conn.execute("PRAGMA main.schema_version").fetchone()
    if row is None or row[0] is None:
        return None
    return int(row[0])


def _probe_query_tenant_tables(
    conn: sqlite3.Connection,
) -> tuple[frozenset[str], frozenset[str]]:
    """Inspect persistent ``main`` tables for ``tenant_id`` column presence."""
    existing_tables = {
        r[0].lower()
        for r in conn.execute(
            "SELECT name FROM main.sqlite_master WHERE type='table'"
        ).fetchall()
    }
    scoped_tables: set[str] = set()
    unmapped_tenant_tables: set[str] = set()
    for tbl in sorted(_QUERY_TENANT_TABLES & existing_tables):
        cols = {
            r[1].lower()
            for r in conn.execute(f"PRAGMA main.table_info({tbl})").fetchall()
        }
        if "tenant_id" in cols:
            scoped_tables.add(tbl)
        else:
            unmapped_tenant_tables.add(tbl)
    return (frozenset(scoped_tables), frozenset(unmapped_tenant_tables))


def _resolve_query_tenant_tables(
    conn: sqlite3.Connection,
    *,
    expected_identity: Optional[_DbIdentity] = None,
) -> tuple[frozenset[str], frozenset[str]]:
    """Return ``(scoped_tables, unmapped_tenant_tables)`` for ``main`` DB.

    Caches persistent ``main`` table metadata in a thread-safe bounded LRU
    dict keyed by ``(st_dev, st_ino, resolved_path, st_ctime_ns, st_mtime_ns,
    st_size, schema_version)``. Bypasses caching for in-memory/un-stat-able
    DBs, when ``conn.in_transaction`` is true or unavailable (fail-closed
    against uncommitted/rolled-back DDL), and when ``expected_identity`` does
    not match the current file identity (preventing ``connect()``-vs-``stat()``
    TOCTOU cache poisoning).

    Callers that omit ``expected_identity`` must pass freshly opened
    connections so the path stat matches the open file descriptor.
    """
    if bool(getattr(conn, "in_transaction", True)):
        return _probe_query_tenant_tables(conn)

    identity = _get_main_db_identity(conn)
    if identity is None:
        return _probe_query_tenant_tables(conn)
    if expected_identity is not None and identity != expected_identity:
        return _probe_query_tenant_tables(conn)

    sv_before = _read_main_schema_version(conn)
    if sv_before is None:
        return _probe_query_tenant_tables(conn)

    key: _SchemaCacheKey = (*identity, sv_before)
    with _QUERY_SCHEMA_CACHE_LOCK:
        gen = _QUERY_SCHEMA_CACHE_GEN
        cached = _QUERY_SCHEMA_CACHE.get(key)
        if cached is not None:
            _QUERY_SCHEMA_CACHE.move_to_end(key)
            return cached

    result = _probe_query_tenant_tables(conn)

    if not bool(getattr(conn, "in_transaction", True)):
        sv_after = _read_main_schema_version(conn)
        identity_after = _get_main_db_identity(conn)
        if sv_after == sv_before and identity_after == identity:
            with _QUERY_SCHEMA_CACHE_LOCK:
                if _QUERY_SCHEMA_CACHE_GEN != gen:
                    return result
                _QUERY_SCHEMA_CACHE[key] = result
                _QUERY_SCHEMA_CACHE.move_to_end(key)
                while len(_QUERY_SCHEMA_CACHE) > _MAX_QUERY_SCHEMA_CACHE_ENTRIES:
                    _QUERY_SCHEMA_CACHE.popitem(last=False)
    return result


class _BodyReadError(Exception):
    """Typed HTTP body read failure mapping cleanly to 400 or 413."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def _epoch_to_utc_iso(epoch: int) -> str:
    """Format a unix epoch integer as canonical UTC ISO-8601."""
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds")


def _parse_ts_utc(value: object) -> Optional[float]:
    """Parse SQLite datetime('now') or ISO-8601 timestamps to UTC epoch seconds."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    elif len(text) > 10 and text[10] == " ":
        text = text[:10] + "T" + text[11:]
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).timestamp()

# Y2 fix: optional HMAC secret for payload integrity.  When set, every
# mutating request must include X-Sync-Signature: sha256=<hex>.  The HMAC
# is computed over the raw request body using this shared secret.
SYNC_HMAC_SECRET = os.environ.get("MEMORY_SYNC_HMAC_SECRET", "")

# Y3 fix: replay protection.  When set, mutating requests must include
# X-Sync-Timestamp (unix epoch seconds); requests older than this many
# seconds are rejected.  Set to 0 to disable.
# NOTE (M22): The replay timestamp (X-Sync-Timestamp) is supplied by the
# client.  A malicious peer can fabricate a fresh timestamp to bypass the
# age check.  For stronger protection, use HMAC (SYNC_HMAC_SECRET) which
# binds the timestamp into the signed payload.
SYNC_MAX_REQUEST_AGE = int(os.environ.get("MEMORY_SYNC_MAX_AGE", "300"))

# Y4 fix: maximum request body size.  Reject anything larger to avoid
# DoS via large payloads.
SYNC_MAX_BODY_SIZE = int(os.environ.get("MEMORY_SYNC_MAX_BODY", str(10 * 1024 * 1024)))

# ---------------------------------------------------------------------------
# Request handler
# ---------------------------------------------------------------------------


from infra.db import AnyConnection as _AnyConnection


def _open_server_db(db_path: str, write: bool = True, tenant_id: str = "default") -> _AnyConnection:
    """Open a SQLite connection for a sync-server request.

    When *write* is True (default), uses the project's write-queue
    session for serialized mutating access.  When *write* is False,
    uses a read-only pooled connection that does NOT compete with
    MCP tool calls for the single writer thread.

    The connection lifetime is the lifetime of the request — the
    caller must close it.
    """
    from infra.tenant_query import install_tenant_context
    # Imported lazily to avoid a hard dependency on db.py at
    # import time (some test runners use sync_server without the
    # full DB stack).
    from infra.db_migrations import run_schema_setup

    if not write:
        # Read-only path: use the connection pool instead of the
        # write queue.  This eliminates in-process competition
        # between read-only sync requests (pull endpoints) and
        # MCP tool calls for the SQLiteWriteQueue thread.
        from infra.db import connection_pool
        conn: _AnyConnection = connection_pool.get(str(db_path), timeout=10.0)
        install_tenant_context(conn, tenant_id)
        return conn

    from infra.db_write_queue import sqlite_write_queue

    conn = sqlite_write_queue.start_session(Path(db_path))
    try:
        if not hasattr(conn, "create_function"):
            # ProxyConnection cannot host the tenant_id() UDF required for
            # fail-closed install_tenant_context(); use the flock-guarded
            # direct SQLite connection instead.
            raise TypeError(
                f"{type(conn).__name__} does not support create_function"
            )
        run_schema_setup(conn)
        conn.execute("PRAGMA busy_timeout = 30000;")
    except Exception as _wp_exc:
        logger.debug("_open_server_db: falling back to flock-guarded conn: %s", _wp_exc)
        try:
            conn.close()
        except Exception as close_exc:
            logger.debug("_open_server_db: session close failed: %s", close_exc)
        from infra.db_path_flock import acquire_db_path_flock, release_db_path_flock

        db_p = Path(db_path)

        class _FlockSQLiteConnection(sqlite3.Connection):
            _flock_released: bool = False

            def close(self) -> None:
                try:
                    super().close()
                finally:
                    if not self._flock_released:
                        self._flock_released = True
                        try:
                            release_db_path_flock(db_p)
                        except Exception as rel_exc:
                            logger.debug(
                                "_open_server_db: flock release failed: %s", rel_exc
                            )

        acquire_db_path_flock(db_p)
        try:
            fallback = sqlite3.connect(
                str(db_p), timeout=5.0, factory=_FlockSQLiteConnection
            )
        except Exception:
            release_db_path_flock(db_p)
            raise
        try:
            fallback.execute("PRAGMA journal_mode=WAL")
            fallback.execute("PRAGMA busy_timeout=5000")
            fallback.execute("PRAGMA foreign_keys = ON")
            install_tenant_context(fallback, tenant_id)
        except Exception:
            fallback.close()
            raise
        return fallback
    install_tenant_context(conn, tenant_id)
    return conn


class _SyncHandler(BaseHTTPRequestHandler):
    """Single-request handler injected with the DB path and agent id."""

    # Set by SyncServer before passing to HTTPServer.
    db_path: str = ""
    server_agent_id: str = ""
    server_tenant_id: str = "default"
    server_version: str = "agentic-memory-sync"
    sys_version: str = ""

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _send_security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Vary", "Origin")

    def _json_response(self, data: object, status: int = 200, *, head_only: bool = False) -> None:
        if (
            status >= 400
            and getattr(self, "command", "") == "POST"
            and not getattr(self, "_body_consumed", False)
        ):
            self._body_consumed = True
            self.close_connection = True
            cl_headers = self.headers.get_all("Content-Length") or []
            if len(cl_headers) == 1:
                raw_cl = cl_headers[0].strip()
                if re.fullmatch(r"[0-9]+", raw_cl):
                    cl_len = int(raw_cl)
                    if 0 < cl_len <= 4096:
                        try:
                            _ = self.rfile.read(cl_len)
                        except OSError as drain_exc:
                            logger.debug("sync_server: drain on error failed: %s", drain_exc)
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self._send_security_headers()
        if status == 413 or (status >= 400 and getattr(self, "close_connection", False)):
            self.send_header("Connection", "close")
            self.close_connection = True
        # Y1 fix: only echo origin if it matches the exact allowlist.
        origin = self.headers.get("Origin", "")
        if _is_allowed_origin(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
        self.end_headers()
        if not head_only:
            self.wfile.write(body)
        self.wfile.flush()

    def _error(self, message: str, status: int = 400) -> None:
        self._json_response({"error": message}, status)

    def _check_request_tenant(
        self,
        query: Optional[dict] = None,
        payload: Optional[dict] = None,
    ) -> bool:
        """Reject requests explicitly targeting another tenant with 403."""
        hdr_tid = self.headers.get("X-Tenant-ID", "").strip()
        if hdr_tid and hdr_tid != self.server_tenant_id:
            self._error("Cross-tenant access forbidden", 403)
            return False
        if query:
            q_tid = (query.get("tenant_id", [""])[0] or "").strip()
            if q_tid and q_tid != self.server_tenant_id:
                self._error("Cross-tenant access forbidden", 403)
                return False
        if payload is not None and "tenant_id" in payload:
            raw_tid = payload.get("tenant_id")
            if raw_tid is not None and (
                not isinstance(raw_tid, str)
                or (raw_tid.strip() and raw_tid.strip() != self.server_tenant_id)
            ):
                self._error("Cross-tenant access forbidden", 403)
                return False
        return True

    def _read_body(self) -> str:
        # F-036 / Y4: reject Transfer-Encoding, conflicting/invalid/negative
        # Content-Length (400), and oversized bodies (413).
        if self.headers.get("Transfer-Encoding"):
            raise _BodyReadError(400, "Unsupported Transfer-Encoding header")
        cl_headers = self.headers.get_all("Content-Length")
        if not cl_headers:
            return ""
        normalized = [h.strip() for h in cl_headers]
        if len(set(normalized)) != 1:
            raise _BodyReadError(400, "Conflicting Content-Length headers")
        raw_cl = normalized[0]
        if not re.fullmatch(r"[0-9]+", raw_cl):
            raise _BodyReadError(400, "Invalid Content-Length header")
        length = int(raw_cl)
        if length > SYNC_MAX_BODY_SIZE:
            # Drain tiny rejected payloads (<= 4 KiB) so peers read the 413
            # instead of seeing a TCP RST, without buffering large bodies.
            self._body_consumed = True
            if length <= 4096:
                _ = self.rfile.read(length)
            raise _BodyReadError(413, "Request body too large")
        if length == 0:
            self._body_consumed = True
            return ""
        self._body_consumed = True
        raw_bytes = self.rfile.read(length)
        try:
            return raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            raise _BodyReadError(400, "Invalid UTF-8 request body")

    def _read_json_object(self) -> Optional[dict]:
        """Read and parse a JSON object body, sending 400/413 on failure."""
        try:
            body = self._read_body()
        except _BodyReadError as exc:
            self._error(exc.message, exc.status)
            return None
        if not body:
            self._error("Empty request body", 400)
            return None
        if not self._check_hmac(body):
            return None
        try:
            data = json.loads(body)
        except json.JSONDecodeError as exc:
            logger.debug("sync_server: invalid JSON body: %s", exc)
            self._error("Invalid JSON payload", 400)
            return None
        if not isinstance(data, dict):
            self._error("JSON body must be an object", 400)
            return None
        return data

    def log_message(self, format: str, *args) -> None:
        logger.debug("sync_server: " + format, *args)

    def _require_auth(self) -> bool:
        """Bearer token check for mutating endpoints.

        SEC-1 / A9 hardening: token authentication is required by default
        across all interfaces, including loopback (127.0.0.1:9877). Local
        loopback unauthenticated access is only permitted when explicitly opted
        into via MEMORY_SYNC_ALLOW_UNAUTHENTICATED_LOOPBACK=1.
        """
        peer = getattr(self, "host", None) or getattr(self, "client_address", ("127.0.0.1",))[0]
        auth_mode = _sync_auth_mode()
        effective_token = _effective_sync_token()
        allow_unauth = _effective_allow_unauth_loopback()
        if not effective_token:
            if not (_is_loopback(peer) and allow_unauth):
                logger.warning(
                    "sync_server: auth rejected (no token configured, peer=%s, mode=%s): "
                    "401",
                    peer,
                    auth_mode,
                )
                self._error(
                    "Auth required: set MEMORY_SYNC_TOKEN or MEMORY_API_TOKEN",
                    401,
                )
                return False
            return True
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            logger.warning(
                "sync_server: auth rejected (missing Bearer scheme, peer=%s): 401",
                peer,
            )
            self._error("Authorization required: Bearer <token>", 401)
            return False
        token = auth[7:]
        from infra.authorizer import timing_safe_compare
        if not timing_safe_compare(token or '', effective_token or ''):
            logger.warning(
                "sync_server: auth rejected (invalid token, peer=%s): 403",
                peer,
            )
            self._error("Invalid token", 403)
            return False
        return True

    def _check_replay(self) -> bool:
        """Y3 fix: reject requests with stale timestamps (replay protection).

        Only active when SYNC_MAX_REQUEST_AGE > 0.  Requires the request
        to include ``X-Sync-Timestamp`` (unix epoch seconds).  A captured
        request cannot be replayed after the configured window expires.
        """
        if SYNC_MAX_REQUEST_AGE <= 0:
            return True
        ts_str = self.headers.get("X-Sync-Timestamp", "")
        try:
            ts = int(ts_str)
        except (ValueError, TypeError):
            self._error("X-Sync-Timestamp header required", 401)
            return False
        import time

        age = abs(int(time.time()) - ts)
        if age > SYNC_MAX_REQUEST_AGE:
            self._error(
                f"Request too old or in future: age={age}s > max={SYNC_MAX_REQUEST_AGE}s",
                401,
            )
            return False
        return True

    def _check_hmac(self, body: str) -> bool:
        """Y2 fix: validate HMAC signature of the body (payload integrity).

        Only active when SYNC_HMAC_SECRET is set.  Uses constant-time
        comparison to avoid timing attacks.
        """
        if not SYNC_HMAC_SECRET:
            return True
        sig_header = self.headers.get("X-Sync-Signature", "")
        if not sig_header.startswith("sha256="):
            self._error("X-Sync-Signature: sha256=<hex> required", 401)
            return False
        import hashlib
        import hmac

        expected = hmac.new(
            SYNC_HMAC_SECRET.encode("utf-8"),
            body.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        got = sig_header[7:]
        if not hmac.compare_digest(expected, got):
            self._error("Invalid signature", 403)
            return False
        return True

    # ------------------------------------------------------------------
    # Routes
    # ------------------------------------------------------------------

    def _handle_readyz(self, *, head_only: bool = False) -> None:
        from infra.observability import probe_readiness

        status, payload = probe_readiness(db_path=self.db_path)
        self._json_response(payload, status=status, head_only=head_only)

    def do_HEAD(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")
        if path == "/healthz":
            self._json_response({"status": "alive"}, status=200, head_only=True)
        elif path == "/readyz":
            self._handle_readyz(head_only=True)
        elif path == "/health" or path == "":
            self._handle_health(head_only=True)
        else:
            self._json_response({"error": "Not found"}, status=404, head_only=True)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")

        if path == "/healthz":
            self._json_response({"status": "alive"}, status=200)
        elif path == "/readyz":
            self._handle_readyz()
        elif path == "/health" or path == "":
            self._handle_health()
        elif path == "/crdt/changes":
            self._handle_changes(parse_qs(parsed.query))
        elif path == "/crdt/kg/changes":
            # S2 (2026-06-23): sync KG CRDT ops to peers.
            self._handle_kg_changes(parse_qs(parsed.query))
        elif path == "/skills/changes":
            # Next-frontier: sync skills CRDT state to peers.
            self._handle_skill_changes(parse_qs(parsed.query))
        elif path == "/agents/changes":
            self._handle_agent_changes(parse_qs(parsed.query))
        elif path == "/sync/peers":
            self._handle_get_peers()
        elif path == "/crdt/policy_hash":
            self._handle_policy_hash(parse_qs(parsed.query))
        elif path == "/api/v1/query":
            self._handle_query(parse_qs(parsed.query), body=None)
        else:
            self._error("Not found", 404)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")

        if path == "/crdt/push":
            self._handle_push()
        elif path == "/crdt/gdpr-tombstones":
            self._handle_gdpr_tombstones()
        elif path == "/crdt/kg/push":
            # S2 (2026-06-23): receive KG CRDT ops from peers.
            self._handle_kg_push()
        elif path == "/sync/peers/gossip":
            self._handle_gossip_peers()
        elif path == "/skills/changes":
            self._handle_skill_changes(parse_qs(parsed.query))
        elif path == "/skills/push":
            self._handle_skill_push()
        elif path == "/agents/changes":
            self._handle_agent_changes(parse_qs(parsed.query))
        elif path == "/agents/push":
            self._handle_agent_push()
        elif path == "/api/v1/query":
            try:
                body = self._read_body()
            except _BodyReadError as exc:
                self._error(exc.message, exc.status)
                return
            self._handle_query({}, body=body)
        else:
            self._error("Not found", 404)

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._send_security_headers()
        origin = self.headers.get("Origin", "")
        if _is_allowed_origin(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header(
                "Access-Control-Allow-Headers",
                "Authorization, Content-Type, X-Sync-Timestamp, X-Sync-Signature, X-Tenant-ID",
            )
        self.end_headers()

    # ------------------------------------------------------------------
    # /health
    # ------------------------------------------------------------------

    def _handle_health(self, *, head_only: bool = False) -> None:
        note_count = 0
        try:
            db = Path(self.db_path)
            if db.exists():
                import sqlite3

                conn = sqlite3.connect(str(db), timeout=5)
                conn.execute("PRAGMA foreign_keys=ON")
                try:
                    # SEC fix: scope count to this server's tenant to
                    # avoid leaking cross-tenant memory counts.
                    row = conn.execute(
                        "SELECT COUNT(*) FROM memories WHERE deleted_at IS NULL AND tenant_id = ?",
                        (self.server_tenant_id,),
                    ).fetchone()
                    if row:
                        note_count = row[0]
                finally:
                    conn.close()
        except Exception as e:
            logger.debug("sync_server: health count failed: %s", e)

        self._json_response(
            {
                "status": "ok",
                # SEC: no agent_id/version for unauth callers (LOW-2);
                # note_count stays (tenant-scoped).
                "note_count": note_count,
            },
            head_only=head_only,
        )

    def _handle_get_peers(self) -> None:
        # SEC (LOW-3): peer directory is network topology metadata —
        # same auth gate as every other sync endpoint.
        if not self._require_auth():
            return
        from infra.pex_protocol import peer_directory

        active = peer_directory.get_active_peers(max_age_s=60.0)
        self._json_response({"peers": active})

    def _handle_gossip_peers(self) -> None:
        if not self._require_auth():
            return
        from infra.pex_protocol import peer_directory

        try:
            body = self._read_body()
        except _BodyReadError as exc:
            self._error(exc.message, exc.status)
            return
        try:
            data = json.loads(body)
            if not isinstance(data, dict):
                self._error("JSON body must be an object", 400)
                return
            peers = data.get("peers") or []
            if not isinstance(peers, list):
                self._error("'peers' must be a list", 400)
                return
            added = peer_directory.merge_peers(peers, source="gossip")
            self._json_response({"status": "ok", "added": added})
        except Exception as e:
            logger.warning("_handle_gossip_peers failed: %s", e)
            self._error("Gossip processing failed", 400)

    # ------------------------------------------------------------------
    # GET /crdt/policy_hash[?include_full=1]
    #     Peer-facing fleet drift endpoint: returns the local process's
    #     drift-policy hash (and optionally the full policy) so other nodes
    #     can diff their posture. Mirrors memory_admin_policy_hash.
    # ------------------------------------------------------------------

    def _handle_policy_hash(self, query: dict) -> None:
        if not self._require_auth():
            return
        include_full = query.get("include_full", ["0"])[0] in ("1", "true", "yes")
        try:
            from infra.config_drift_policy import resolve_policy

            p = resolve_policy()
            body = {
                "policy_hash": p.policy_hash(),
                "scope": p.scope,
                "schema_version": 1,
            }
            if include_full:
                body["full_policy"] = p.to_dict()
            self._json_response(body)
        except Exception as e:
            logger.warning("_handle_policy_hash failed: %s", e)
            self._error("Policy hash unavailable", 500)

    # ------------------------------------------------------------------
    # GET /crdt/changes?since=...&agent=...&limit=...
    # ------------------------------------------------------------------

    def _handle_query(self, query: dict, body: str | None) -> None:
        """Read-only SELECT proxy for the dashboard (display-only view of this agent).

        Enforces Bearer auth, replay/HMAC checks, strict structured SQL
        validation, tenant-scoped TEMP VIEWs on a read-only SQLite URI
        connection, and a SQLite authorizer blocking writes, PRAGMAs, ATTACH,
        system/secret tables, dangerous functions, and direct ``main.*`` reads.
        """
        if not self._require_auth():
            return
        if not self._check_replay():
            return
        if not self._check_request_tenant(query=query):
            return
        if body is not None and not self._check_hmac(body):
            return
        if body is not None:
            try:
                payload = json.loads(body or "{}")
            except json.JSONDecodeError as exc:
                logger.debug("sync_server: invalid query JSON: %s", exc)
                self._error("Invalid JSON payload", 400)
                return
            if not isinstance(payload, dict):
                self._error("JSON body must be an object", 400)
                return
            if not self._check_request_tenant(payload=payload):
                return
            sql = payload.get("sql")
            raw_params = payload.get("params")
            if raw_params is None:
                params: list = []
            elif isinstance(raw_params, list):
                params = raw_params
            else:
                self._error("'params' must be a list", 400)
                return
        else:
            sql = query.get("sql", [""])[0]
            raw_params_str = query.get("params", [""])[0]
            if raw_params_str:
                try:
                    parsed_params = json.loads(raw_params_str)
                except json.JSONDecodeError:
                    self._error("Invalid JSON in params", 400)
                    return
                if not isinstance(parsed_params, list):
                    self._error("'params' must be a list", 400)
                    return
                params = parsed_params
            else:
                params = []

        if len(params) > _MAX_QUERY_PARAMS or any(
            not isinstance(p, (str, int, float, bytes, type(None))) for p in params
        ):
            self._error("Invalid query parameters", 400)
            return

        single_sql, err_msg, err_status = _validate_readonly_query(
            sql if isinstance(sql, str) else ""
        )
        if single_sql is None:
            self._error(err_msg or "Forbidden query", err_status)
            return

        if not _TENANT_ID_RE.match(self.server_tenant_id):
            self._error("Invalid tenant configuration", 403)
            return

        db = Path(self.db_path)
        if not db.exists():
            self._error("Service storage unavailable", 500)
            return

        conn: Optional[sqlite3.Connection] = None
        try:
            resolved_db = os.path.realpath(str(db.resolve()))
            pre_identity = _stat_db_identity(resolved_db)
            db_uri = f"file:{quote(resolved_db, safe='/:')}?mode=ro"
            conn = sqlite3.connect(db_uri, uri=True, timeout=10.0)
            if pre_identity is None:
                scoped_tables, unmapped_tenant_tables = _probe_query_tenant_tables(conn)
            else:
                scoped_tables, unmapped_tenant_tables = _resolve_query_tenant_tables(
                    conn, expected_identity=pre_identity
                )
            conn.execute("DROP TABLE IF EXISTS temp._sync_query_ctx")
            conn.execute("CREATE TEMP TABLE _sync_query_ctx (tenant_id TEXT NOT NULL)")
            conn.execute(
                "INSERT INTO temp._sync_query_ctx (tenant_id) VALUES (?)",
                (self.server_tenant_id,),
            )
            for tbl in sorted(scoped_tables):
                conn.execute(
                    f"CREATE TEMP VIEW {tbl} AS "
                    f"SELECT * FROM main.{tbl} "
                    "WHERE tenant_id = (SELECT tenant_id FROM temp._sync_query_ctx LIMIT 1)"
                )

            deadline = time.monotonic() + _QUERY_TIMEOUT_S

            def _progress() -> int:
                return 1 if time.monotonic() > deadline else 0

            conn.set_progress_handler(_progress, 1000)
            conn.set_authorizer(
                _build_query_authorizer(
                    scoped_tables,
                    unmapped_tenant_tables,
                )
            )
            cur = conn.execute(single_sql, params)
            rows = cur.fetchall()
            result_cols = [d[0] for d in cur.description] if cur.description else []
            results = [dict(zip(result_cols, row)) for row in rows]
            self._json_response({"results": results})
        except sqlite3.DatabaseError as exc:
            logger.warning("sync_server: query rejected/failed: %s", exc)
            msg = str(exc).lower()
            if (
                "not authorized" in msg
                or "is prohibited" in msg
                or "authorization denied" in msg
            ):
                self._error("Query forbidden", 403)
            elif "interrupted" in msg:
                self._error("Query timed out", 408)
            else:
                self._error("Query execution failed", 400)
        except Exception as exc:
            logger.error("sync_server: unexpected query error: %s", exc)
            self._error("Query execution failed", 500)
        finally:
            if conn is not None:
                try:
                    conn.set_authorizer(None)
                    conn.set_progress_handler(None, 0)
                except Exception as reset_exc:
                    logger.debug("sync_server: authorizer reset failed: %s", reset_exc)
                try:
                    conn.close()
                except Exception as close_exc:
                    logger.debug("sync_server: query conn close failed: %s", close_exc)

    def _authorize_changes_request(
        self,
        query: dict,
        *,
        default_limit: int = 500,
        max_limit: int = 5000,
        require_since: bool = False,
        allow_float_since: bool = False,
    ) -> Optional[tuple[Optional[int | float], int]]:
        """Shared auth/replay/tenant/pagination framing for all */changes pulls."""
        if not self._require_auth():
            return None
        if not self._check_replay():
            return None
        if not self._check_request_tenant(query=query):
            return None

        raw_since = (query.get("since", [""])[0] or "").strip()
        if require_since and not raw_since:
            self._error("'since' query parameter is required (ISO-8601 or unix epoch)")
            return None
        since: Optional[int | float] = None
        if raw_since:
            if allow_float_since:
                since = self._parse_since_float(raw_since)
            else:
                since = self._parse_since(raw_since)
            if since is None:
                self._error(
                    "Invalid 'since' parameter. Use ISO-8601 or unix epoch."
                    if allow_float_since
                    else "Invalid 'since' parameter. Use ISO-8601 or unix epoch integer."
                )
                return None

        limit = default_limit
        raw_limit = query.get("limit", [None])[0]
        if raw_limit:
            try:
                limit = max(1, min(int(raw_limit), max_limit))
            except (TypeError, ValueError):
                limit = default_limit
        return since, limit

    def _authorize_push_request(self) -> Optional[dict]:
        """Shared auth/replay/tenant/JSON-object framing for all */push handlers."""
        if not self._require_auth():
            return None
        if not self._check_replay():
            return None
        if not self._check_request_tenant():
            return None
        data = self._read_json_object()
        if data is None:
            return None
        if not self._check_request_tenant(payload=data):
            return None
        return data

    def _validate_tenant_claims(self, entries: Any, label: str) -> bool:
        """Validate list entries are dicts with matching tenant_id if present."""
        for entry in entries:
            if not isinstance(entry, dict):
                self._error(f"{label} must be objects", 400)
                return False
            if "tenant_id" in entry and entry["tenant_id"] is not None:
                e_tid = entry["tenant_id"]
                if not isinstance(e_tid, str) or (
                    e_tid.strip() and e_tid.strip() != self.server_tenant_id
                ):
                    self._error("Cross-tenant push forbidden", 403)
                    return False
        return True

    def _has_tenant_pk_collision(
        self,
        conn: Any,
        table: str,
        key_col: str,
        keys: list[Any],
    ) -> bool:
        """SEC-010: return True and send 403 if any key belongs to another tenant."""
        if not keys:
            return False
        placeholders = ",".join("?" for _ in keys)
        conflict = conn.execute(
            f"SELECT 1 FROM {table} WHERE {key_col} IN ({placeholders}) AND tenant_id != ? LIMIT 1",
            (*keys, self.server_tenant_id),
        ).fetchone()
        if conflict is not None:
            self._error("Cross-tenant push forbidden", 403)
            return True
        return False

    def _handle_changes(self, query: dict):
        parsed = self._authorize_changes_request(
            query, default_limit=200, max_limit=1000, require_since=True
        )
        if parsed is None:
            return
        since_epoch, limit = parsed
        if since_epoch is None:
            self._error("'since' query parameter is required (ISO-8601 or unix epoch)")
            return
        try:
            _epoch_to_utc_iso(since_epoch)
            since_lower = (
                datetime.fromtimestamp(since_epoch, timezone.utc) - timedelta(days=1)
            ).date().isoformat()
        except (OSError, OverflowError, ValueError):
            self._error(
                "Invalid 'since' parameter. Use ISO-8601 or unix epoch integer."
            )
            return

        try:
            db = Path(self.db_path)
            if not db.exists():
                self._error("Service storage unavailable", 500)
                return

            conn = sqlite3.connect(str(db), timeout=10)
            conn.execute("PRAGMA foreign_keys=ON")
            try:
                # Use an index-friendly date floor covering all timestamp formats
                # (space vs 'T', '.fffZ', non-UTC offsets), then filter strictly
                # by canonical UTC epoch so same-day rows never drop and
                # exact-second rows never loop re-syncs.
                candidate_rows = conn.execute(
                    """SELECT id, content, source_file, logical_clock,
                              version_vector, updated_at, tenant_id
                       FROM memories
                       WHERE deleted_at IS NULL
                         AND tenant_id = ?
                         AND updated_at >= ?
                       ORDER BY updated_at ASC""",
                    (self.server_tenant_id, since_lower),
                ).fetchall()
                dated_rows: list[tuple[float, tuple]] = []
                for r in candidate_rows:
                    row_ts = _parse_ts_utc(r[5])
                    if row_ts is not None and row_ts > since_epoch:
                        dated_rows.append((row_ts, r))
                dated_rows.sort(key=lambda item: (item[0], str(item[1][0])))
                rows = [item[1] for item in dated_rows[:limit]]
                note_ids = [r[0] for r in rows]

                # 2026-06-20 (v13): also pull the per-field CRDT
                # state for each note.
                field_crdt: dict = {}
                if note_ids:
                    placeholders = ",".join("?" for _ in note_ids)
                    field_rows = conn.execute(
                        f"""SELECT memory_id, field_name, value,
                                   version_vector, logical_clock,
                                   last_writer_agent, is_deleted, updated_at
                            FROM memory_field_crdt
                            WHERE memory_id IN ({placeholders})
                              AND tenant_id = ?
                              AND updated_at >= ?""",
                        (*note_ids, self.server_tenant_id, since_lower),
                    ).fetchall()
                    for fr in field_rows:
                        fr_ts = _parse_ts_utc(fr[7])
                        if fr_ts is None or fr_ts <= since_epoch:
                            continue
                        field_crdt.setdefault(fr[0], []).append(
                            {
                                "field": fr[1],
                                "value": fr[2],
                                "version_vector": fr[3] or "{}",
                                "logical_clock": int(fr[4] or 0),
                                "last_writer_agent": fr[5] or "",
                                "is_deleted": bool(fr[6]),
                            }
                        )
            finally:
                conn.close()

            changes = []
            for row in rows:
                changes.append(
                    {
                        "id": row[0],
                        "content": row[1],
                        "source_file": row[2] or "",
                        "logical_clock": row[3] or 0,
                        "version_vector": row[4] or "{}",
                        "updated_at": row[5] or "",
                        "field_crdt": field_crdt.get(row[0], []),
                    }
                )

            self._json_response({"changes": changes, "count": len(changes)})

        except Exception as e:
            logger.error("sync_server: changes query failed: %s", e)
            self._error("Failed to fetch changes", 500)

    @staticmethod
    def _parse_since(value: str) -> Optional[int]:
        """Parse ``since`` as canonical UTC ISO-8601 string or unix epoch."""
        value = value.strip()
        if not value:
            return None
        try:
            epoch = int(value)
            _epoch_to_utc_iso(epoch)
            return epoch
        except (ValueError, OSError, OverflowError):
            pass
        try:
            dt = datetime.fromisoformat(value)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            epoch = int(dt.astimezone(timezone.utc).timestamp())
            _epoch_to_utc_iso(epoch)
            return epoch
        except (ValueError, TypeError, OSError, OverflowError):
            return None

    @staticmethod
    def _parse_since_float(value: str) -> Optional[float]:
        """Parse ``since`` as finite unix epoch (int/float) or UTC ISO-8601 string."""
        import math

        value = value.strip()
        if not value:
            return None
        try:
            epoch = float(value)
            if not math.isfinite(epoch) or epoch < 0:
                return None
            _epoch_to_utc_iso(int(epoch))
            return epoch
        except (ValueError, OSError, OverflowError):
            pass
        try:
            dt = datetime.fromisoformat(value)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            epoch = float(dt.astimezone(timezone.utc).timestamp())
            if not math.isfinite(epoch) or epoch < 0:
                return None
            _epoch_to_utc_iso(int(epoch))
            return epoch
        except (ValueError, TypeError, OSError, OverflowError):
            return None

    # ------------------------------------------------------------------
    # POST /crdt/push
    # ------------------------------------------------------------------

    def _handle_push(self) -> None:
        data = self._authorize_push_request()
        if data is None:
            return

        # SECURITY (M22): agent_id is self-asserted by the client.
        remote_agent = data.get("agent_id", "")
        remote_notes = data.get("notes", {})
        if not isinstance(remote_agent, str) or not remote_agent:
            self._error("'agent_id' is required")
            return
        if not isinstance(remote_notes, dict) or not remote_notes:
            self._error("'notes' must be a non-empty dict")
            return

        # SEC-010: reject per-note cross-tenant claims.
        for note_id, entry in remote_notes.items():
            if not isinstance(note_id, str) or not note_id:
                self._error("Invalid note id", 400)
                return
            if isinstance(entry, dict) and "tenant_id" in entry:
                note_tid = entry.get("tenant_id")
                if note_tid is not None and (
                    not isinstance(note_tid, str)
                    or (note_tid.strip() and note_tid.strip() != self.server_tenant_id)
                ):
                    self._error("Cross-tenant push forbidden", 403)
                    return

        # SEC-003: validate every synced source_file (or fallback note_id)
        # stays strictly inside memory_root before touching the DB.
        from crdt.crdt_common import resolve_safe_source_path

        memory_root = Path(self.db_path).parent
        for note_id, entry in remote_notes.items():
            raw_source: object
            if isinstance(entry, dict):
                raw_source = entry.get("source_file", note_id)
                if raw_source == "" or raw_source is None:
                    raw_source = note_id
            elif isinstance(entry, (list, tuple)) and len(entry) >= 5:
                raw_source = entry[1] if entry[1] else note_id
            else:
                self._error("Invalid note entry format", 400)
                return
            if not isinstance(raw_source, str):
                self._error("Invalid source_file path", 400)
                return
            try:
                resolve_safe_source_path(memory_root, raw_source, ensure_md=True)
            except ValueError as path_exc:
                logger.warning(
                    "sync_server: rejected unsafe source_file for %s: %s",
                    note_id,
                    path_exc,
                )
                self._error("Invalid source_file path", 400)
                return

        try:
            notes, field_crdt_map = self._normalize_notes(remote_notes)
        except (ValueError, TypeError) as norm_exc:
            logger.debug("sync_server: invalid push payload fields: %s", norm_exc)
            self._error("Invalid note entry format", 400)
            return

        # SEC-010: block PK collision overwrites against another tenant's rows.
        tombstoned_ids: set[str] = set()
        if notes and Path(self.db_path).exists():
            try:
                _tconn = sqlite3.connect(str(self.db_path), timeout=10.0)
                try:
                    if self._has_tenant_pk_collision(
                        _tconn, "memories", "id", list(notes.keys())
                    ):
                        return
                    tombstoned_ids = self._find_tombstoned_notes(
                        _tconn, remote_notes, list(notes.keys())
                    )
                finally:
                    _tconn.close()
            except sqlite3.OperationalError as _texc:
                if "no such table" in str(_texc).lower():
                    logger.debug("sync_server: memories table absent, skipping tenant check: %s", _texc)
                else:
                    logger.warning("sync_server: failing closed on tenant ownership check error: %s", _texc)
                    self._error("Tenant ownership check unavailable", 503)
                    return
            except Exception as _texc:
                logger.warning("sync_server: failing closed on unexpected tenant ownership check error: %s", _texc)
                self._error("Tenant ownership check unavailable", 503)
                return

        if tombstoned_ids:
            for tid_note in tombstoned_ids:
                notes.pop(tid_note, None)
                field_crdt_map.pop(tid_note, None)
            if not notes:
                self._json_response(
                    {
                        "applied": 0,
                        "conflict": 0,
                        "rejected": len(tombstoned_ids),
                        "rejected_tombstones": sorted(tombstoned_ids),
                        "total": len(tombstoned_ids),
                        "field_crdt_applied": 0,
                        "field_crdt_skipped": 0,
                    }
                )
                return

        try:
            from crdt.crdt_merge import crdt_sync_all

            result = crdt_sync_all(
                self.db_path,
                remote_agent,
                self.server_agent_id,
                notes,
                tenant_id=self.server_tenant_id,
            )

            field_applied = 0
            field_skipped = 0
            for note_id, field_entries in field_crdt_map.items():
                if note_id in notes:
                    # Verify note exists for THIS tenant before applying field_crdt.
                    try:
                        _vconn = _open_server_db(
                            self.db_path,
                            write=False,
                            tenant_id=self.server_tenant_id,
                        )
                        try:
                            _exists = _vconn.execute(
                                "SELECT 1 FROM memories WHERE id = ? AND deleted_at IS NULL AND tenant_id = ?",
                                (note_id, self.server_tenant_id),
                            ).fetchone()
                        finally:
                            _vconn.close()
                    except Exception as _vexc:
                        logger.warning(
                            "sync_server: field_crdt existence check failed for %s: %s",
                            note_id,
                            _vexc,
                        )
                        field_skipped += len(field_entries)
                        continue
                    if not _exists:
                        logger.warning(
                            "sync_server: skipping field_crdt for %s — "
                            "note not found for tenant",
                            note_id,
                        )
                        field_skipped += len(field_entries)
                        continue

                    for field_entry in field_entries:
                        try:
                            from crdt.crdt_field import (
                                FieldUpdate,
                                apply_field_updates_to_db,
                                merge_field_updates,
                            )

                            _raw_vv = field_entry.get("version_vector") or "{}"
                            if isinstance(_raw_vv, dict):
                                _vv: dict = _raw_vv
                            else:
                                try:
                                    _vv = json.loads(_raw_vv)
                                except (TypeError, ValueError):
                                    _vv = {}
                            upd = FieldUpdate(
                                memory_id=note_id,
                                field_name=field_entry.get("field_name")
                                or field_entry.get("field", ""),
                                value=str(field_entry.get("value", "")),
                                version_vector=_vv,
                                logical_clock=int(field_entry.get("logical_clock", 0)),
                                last_writer_agent=field_entry.get("last_writer_agent", "")
                                or remote_agent,
                            )
                            winners = merge_field_updates([upd])
                            _fconn = _open_server_db(self.db_path, tenant_id=self.server_tenant_id)
                            try:
                                apply_field_updates_to_db(
                                    _fconn, winners, self.server_tenant_id
                                )
                                _fconn.commit()
                            finally:
                                _fconn.close()
                            field_applied += 1
                        except Exception as field_exc:
                            logger.warning("sync_server: field_crdt apply failed for %s: %s", note_id, field_exc)

            result["field_crdt_applied"] = field_applied
            result["field_crdt_skipped"] = field_skipped
            if tombstoned_ids:
                result["rejected_tombstones"] = sorted(tombstoned_ids)
                result["rejected"] = int(result.get("rejected", 0)) + len(tombstoned_ids)
            self._json_response(result)
        except Exception as e:
            logger.error("sync_server: push merge failed: %s", e)
            self._error("Push merge failed", 500)

    def _find_tombstoned_notes(
        self,
        conn: sqlite3.Connection,
        remote_notes: dict[str, Any],
        note_ids: list[str],
    ) -> set[str]:
        """Return any *note_ids* blocked by ``gdpr_erasure_tombstones`` (DP-6)."""
        import hashlib

        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='gdpr_erasure_tombstones'"
        ).fetchone()
        if not exists:
            return set()
        tombstoned: set[str] = set()
        for i in range(0, len(note_ids), 900):
            chunk = note_ids[i : i + 900]
            ph = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"SELECT note_id FROM gdpr_erasure_tombstones "
                f"WHERE tenant_id = ? AND note_id IN ({ph})",
                (self.server_tenant_id, *chunk),
            ).fetchall()
            for (nid,) in rows:
                if nid:
                    tombstoned.add(str(nid))

        # Check optional subject hash/sub carried by incoming entries.
        entry_hashes: dict[str, set[str]] = {}
        all_hashes: set[str] = set()
        for nid in note_ids:
            if nid in tombstoned:
                continue
            entry = remote_notes.get(nid)
            if not isinstance(entry, dict):
                continue
            hs: set[str] = set()
            raw_h = entry.get("data_subject_hash")
            if isinstance(raw_h, str) and raw_h.strip():
                hs.add(raw_h.strip())
            raw_sub = entry.get("data_subject_sub")
            if isinstance(raw_sub, str) and raw_sub.strip():
                sub = raw_sub.strip()
                hs.add(hashlib.sha256(sub.encode("utf-8")).hexdigest())
                hs.add(hashlib.sha256(f"{self.server_tenant_id}:{sub}".encode("utf-8")).hexdigest())
                try:
                    from infra.gdpr import subject_hash_if_key_exists

                    hmac_h = subject_hash_if_key_exists(sub, self.server_tenant_id, db_path=self.db_path)
                    if hmac_h:
                        hs.add(hmac_h)
                except Exception:
                    pass
            if hs:
                entry_hashes[nid] = hs
                all_hashes.update(hs)

        if all_hashes:
            matched_hashes: set[str] = set()
            hash_list = list(all_hashes)
            for i in range(0, len(hash_list), 900):
                chunk = hash_list[i : i + 900]
                ph = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT data_subject_hash FROM gdpr_erasure_tombstones "
                    f"WHERE tenant_id = ? AND data_subject_hash IN ({ph})",
                    (self.server_tenant_id, *chunk),
                ).fetchall()
                for (dh,) in rows:
                    if dh:
                        matched_hashes.add(str(dh))
            for nid, hs in entry_hashes.items():
                if hs & matched_hashes:
                    tombstoned.add(nid)
        return tombstoned

    def _handle_gdpr_tombstones(self) -> None:
        """POST /crdt/gdpr-tombstones — persist erasure tombstones & hard-delete local notes."""
        import hashlib
        import uuid

        data = self._authorize_push_request()
        if data is None:
            return
        tombstones = data.get("tombstones")
        if not isinstance(tombstones, list) or not tombstones:
            self._error("'tombstones' must be a non-empty list", 400)
            return
        if not self._validate_tenant_claims(tombstones, "tombstones"):
            return

        origin_agent = str(data.get("agent_id") or "")
        conn = _open_server_db(self.db_path, tenant_id=self.server_tenant_id)
        try:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='gdpr_erasure_tombstones'"
            ).fetchone()
            if not exists:
                self._error("gdpr_erasure_tombstones table unavailable", 503)
                return

            persisted = 0
            note_ids: set[str] = set()
            subject_hashes: set[str] = set()
            now_iso = datetime.now(timezone.utc).isoformat()
            for entry in tombstones:
                if not isinstance(entry, dict):
                    self._error("Each tombstone entry must be a JSON object", 400)
                    return
                for str_field in (
                    "id",
                    "note_id",
                    "data_subject_hash",
                    "data_subject_sub",
                    "request_id",
                    "erased_at",
                    "origin_agent_id",
                ):
                    if str_field in entry and entry[str_field] is not None:
                        if not isinstance(entry[str_field], str):
                            self._error(f"Tombstone field '{str_field}' must be a string", 400)
                            return

                raw_tid = entry.get("id")
                t_id = raw_tid.strip() if isinstance(raw_tid, str) and raw_tid.strip() else uuid.uuid4().hex
                note_id = entry.get("note_id")
                note_id_str = note_id.strip() if isinstance(note_id, str) and note_id.strip() else None
                sub_hash = entry.get("data_subject_hash")
                if not isinstance(sub_hash, str) or not sub_hash.strip():
                    raw_sub = entry.get("data_subject_sub")
                    if isinstance(raw_sub, str) and raw_sub.strip():
                        sub_hash = hashlib.sha256(
                            f"{self.server_tenant_id}:{raw_sub.strip()}".encode("utf-8")
                        ).hexdigest()
                    else:
                        self._error("Each tombstone requires data_subject_hash or data_subject_sub", 400)
                        return
                sub_hash = sub_hash.strip()
                raw_req_id = entry.get("request_id")
                req_id = raw_req_id.strip() if isinstance(raw_req_id, str) and raw_req_id.strip() else "sync"
                raw_erased_at = entry.get("erased_at")
                erased_at = raw_erased_at.strip() if isinstance(raw_erased_at, str) and raw_erased_at.strip() else now_iso
                raw_origin = entry.get("origin_agent_id")
                origin_val = raw_origin.strip() if isinstance(raw_origin, str) and raw_origin.strip() else origin_agent
                origin = origin_val.strip() or None

                cur = conn.execute(
                    """INSERT OR IGNORE INTO gdpr_erasure_tombstones
                       (id, tenant_id, note_id, data_subject_hash, request_id, erased_at, origin_agent_id)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (t_id, self.server_tenant_id, note_id_str, sub_hash, req_id, erased_at, origin),
                )
                if cur.rowcount and cur.rowcount > 0:
                    persisted += int(cur.rowcount)
                if note_id_str:
                    note_ids.add(note_id_str)
                subject_hashes.add(sub_hash)

            # Find local matching memories to hard-delete.
            local_ids: list[str] = []
            matched_subs: set[str] = set()
            md_paths: list[str] = []
            seen: set[str] = set()
            should_invalidate_usearch = False
            mem_exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'"
            ).fetchone()
            if mem_exists:
                mem_cols = {
                    r[1] for r in conn.execute("PRAGMA table_info(memories)").fetchall()
                }
                has_src = "source_file" in mem_cols
                has_sub = "data_subject_sub" in mem_cols
                if note_ids:
                    nid_list = sorted(note_ids)
                    sel_parts = ["id"]
                    if has_src:
                        sel_parts.append("source_file")
                    if has_sub:
                        sel_parts.append("data_subject_sub")
                    sel = ", ".join(sel_parts)
                    for i in range(0, len(nid_list), 900):
                        chunk = nid_list[i : i + 900]
                        ph = ",".join("?" for _ in chunk)
                        rows = conn.execute(
                            f"SELECT {sel} FROM memories WHERE tenant_id = ? AND id IN ({ph})",
                            (self.server_tenant_id, *chunk),
                        ).fetchall()
                        for r in rows:
                            mid = str(r[0])
                            if mid not in seen:
                                seen.add(mid)
                                local_ids.append(mid)
                                col_idx = 1
                                if has_src:
                                    if r[col_idx]:
                                        md_paths.append(str(r[col_idx]))
                                    col_idx += 1
                                if has_sub and r[col_idx]:
                                    matched_subs.add(str(r[col_idx]).strip())
                if subject_hashes and has_sub:
                    sel = "id, data_subject_sub, source_file" if has_src else "id, data_subject_sub"
                    rows = conn.execute(
                        f"SELECT {sel} FROM memories WHERE tenant_id = ? AND data_subject_sub IS NOT NULL",
                        (self.server_tenant_id,),
                    ).fetchall()
                    for r in rows:
                        mid = str(r[0])
                        sub_val = str(r[1]).strip() if r[1] else ""
                        if not sub_val or mid in seen:
                            continue
                        raw_h = hashlib.sha256(sub_val.encode("utf-8")).hexdigest()
                        salted_h = hashlib.sha256(
                            f"{self.server_tenant_id}:{sub_val}".encode("utf-8")
                        ).hexdigest()
                        hmac_h: str | None = None
                        try:
                            from infra.gdpr import subject_hash_if_key_exists

                            hmac_h = subject_hash_if_key_exists(
                                sub_val, self.server_tenant_id, db_path=self.db_path
                            )
                        except Exception:
                            pass
                        if (
                            raw_h in subject_hashes
                            or salted_h in subject_hashes
                            or (hmac_h and hmac_h in subject_hashes)
                        ):
                            seen.add(mid)
                            local_ids.append(mid)
                            matched_subs.add(sub_val)
                            if has_src and r[2]:
                                md_paths.append(str(r[2]))

                if local_ids:
                    from save.cleanup import (
                        collect_affected_kg_ids,
                        delete_memories_by_ids,
                        purge_fts5_if_no_trigger,
                        purge_subject_derived_rows,
                        rebuild_triggerless_fts5_after_delete,
                    )

                    for emb_tbl, col in (
                        ("memory_embeddings", "memory_id"),
                        ("memory_chunk_embeddings", "parent_id"),
                    ):
                        has_emb = conn.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                            (emb_tbl,),
                        ).fetchone()
                        if has_emb:
                            for i in range(0, len(local_ids), 900):
                                chunk = local_ids[i : i + 900]
                                ph = ",".join("?" for _ in chunk)
                                try:
                                    hit = conn.execute(
                                        f"SELECT 1 FROM {emb_tbl} WHERE {col} IN ({ph}) LIMIT 1",
                                        chunk,
                                    ).fetchone()
                                    if hit is not None:
                                        should_invalidate_usearch = True
                                        break
                                except sqlite3.OperationalError:
                                    pass
                        if should_invalidate_usearch:
                            break

                    kg_ids = collect_affected_kg_ids(conn, local_ids, self.server_tenant_id)
                    deferred_fts: set[str] = set()
                    purge_fts5_if_no_trigger(
                        conn,
                        local_ids,
                        rebuild_derived=False,
                        deferred_fts=deferred_fts,
                    )
                    derived_counts = purge_subject_derived_rows(
                        conn,
                        local_ids,
                        self.server_tenant_id,
                        md_paths=md_paths or None,
                        kg_ids=kg_ids,
                    )
                    delete_memories_by_ids(conn, local_ids, self.server_tenant_id)
                    rebuild_triggerless_fts5_after_delete(
                        conn, derived_counts, force_tables=deferred_fts or None
                    )
                    has_ev = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_events'"
                    ).fetchone()
                    if has_ev:
                        for i in range(0, len(local_ids), 900):
                            chunk = local_ids[i : i + 900]
                            ph = ",".join("?" for _ in chunk)
                            conn.execute(
                                f"DELETE FROM memory_events WHERE note_id IN ({ph})",
                                chunk,
                            )
                    if should_invalidate_usearch:
                        from infra.gdpr import _invalidate_usearch_db_rows

                        _invalidate_usearch_db_rows(conn)

            conn.commit()
        except Exception as exc:
            try:
                conn.rollback()
            except Exception:
                pass
            logger.error("sync_server: gdpr-tombstones failed: %s", exc)
            self._error("Failed to process GDPR tombstones", 500)
            return
        finally:
            conn.close()

        if local_ids and md_paths:
            try:
                from memory_delete import _unlink_contained_memory_files

                _unlink_contained_memory_files(self.db_path, md_paths)
            except Exception as exc:
                logger.warning("sync_server: tombstone file unlink failed: %s", exc)
        if local_ids:
            try:
                from infra.gdpr import _invalidate_usearch_files_and_cache

                _invalidate_usearch_files_and_cache(Path(str(self.db_path)).resolve())
            except Exception as exc:
                logger.warning("sync_server: tombstone usearch invalidation failed: %s", exc)
        if local_ids or note_ids:
            try:
                from infra.write_journal import purge_journal_for_subject

                jpath = Path(str(self.db_path)).resolve().parent / "journal.db"
                if jpath.exists():
                    target_ids = sorted(note_ids | set(local_ids))
                    subs_list = sorted(s for s in matched_subs if s)
                    if subs_list:
                        for s_val in subs_list:
                            purge_journal_for_subject(
                                jpath, self.server_tenant_id, s_val, memory_ids=target_ids
                            )
                    else:
                        purge_journal_for_subject(
                            jpath, self.server_tenant_id, "", memory_ids=target_ids
                        )
            except Exception as exc:
                logger.warning("sync_server: tombstone journal purge failed: %s", exc)

        self._json_response(
            {
                "persisted": persisted,
                "erased_local": len(local_ids),
                "tenant_id": self.server_tenant_id,
            }
        )

    # ------------------------------------------------------------------
    # S2 (2026-06-23): KG CRDT endpoints
    # ------------------------------------------------------------------
    # GET  /crdt/kg/changes?since=<unix_epoch>&limit=<N>
    # POST /crdt/kg/push         body: {"ops": [<EntityOp>, ...]}
    #
    # The "ops" array contains serialized EntityOp / EdgeOp dicts.
    # The server inserts them into kg_entity_crdt / kg_edge_crdt
    # using INSERT OR REPLACE (idempotent on (entity_id, op) /
    # edge_id). Peers then run ``compute_entity_crdt_state`` /
    # ``compute_edge_crdt_state`` locally to project the ops into
    # the kg_entities / kg_edges tables.

    def _handle_kg_changes(self, query: dict) -> None:
        """GET /crdt/kg/changes — return recent KG CRDT ops.

        Query params (all optional):
          ``since``  — Unix epoch. Only return ops with timestamp > since.
          ``limit``  — Max ops to return (default 500, capped at 5000).

        Response:
          ``{"entity_ops": [...], "edge_ops": [...], "ts": <server_ts>}``

        Filters by tenant_id for tenant isolation.
        """
        parsed = self._authorize_changes_request(query, default_limit=500, max_limit=5000)
        if parsed is None:
            return
        since, limit = parsed

        try:
            from knowledge_graph.kg_crdt import ensure_kg_crdt_schema

            db_path = self.db_path
            conn = _open_server_db(db_path, tenant_id=self.server_tenant_id)
            try:
                ensure_kg_crdt_schema(conn)
                conditions = ["tenant_id = ?"]
                query_params: list[object] = [self.server_tenant_id]
                if since is not None:
                    conditions.append("timestamp > ?")
                    query_params.append(since)
                where_clause = "WHERE " + " AND ".join(conditions)
                query_params.append(limit)
                entity_rows = conn.execute(
                    f"""
                    SELECT entity_id, agent_id, op, version_vector, name,
                           entity_type, description, timestamp
                    FROM kg_entity_crdt
                    {where_clause}
                    ORDER BY timestamp ASC
                    LIMIT ?
                    """,
                    tuple(query_params),
                ).fetchall()
                edge_rows = conn.execute(
                    f"""
                    SELECT edge_id, source_id, target_id, relation, weight,
                           valid_at, agent_id, version_vector, timestamp
                    FROM kg_edge_crdt
                    {where_clause}
                    ORDER BY timestamp ASC
                    LIMIT ?
                    """,
                    tuple(query_params),
                ).fetchall()
                entity_ops = [
                    {
                        "entity_id": r[0],
                        "agent_id": r[1],
                        "op": r[2],
                        "version_vector": json.loads(r[3]) if r[3] else {},
                        "name": r[4] or "",
                        "entity_type": r[5] or "",
                        "description": r[6] or "",
                        "timestamp": r[7] or 0.0,
                    }
                    for r in entity_rows
                ]
                edge_ops = [
                    {
                        "edge_id": r[0],
                        "source_id": r[1],
                        "target_id": r[2],
                        "relation": r[3] or "related_to",
                        "weight": r[4] or 1.0,
                        "valid_at": r[5],
                        "agent_id": r[6] or "",
                        "version_vector": json.loads(r[7]) if r[7] else {},
                        "timestamp": r[8] or 0.0,
                    }
                    for r in edge_rows
                ]
                self._json_response(
                    {
                        "entity_ops": entity_ops,
                        "edge_ops": edge_ops,
                        "ts": time.time(),
                    }
                )
            finally:
                try:
                    conn.close()
                except Exception as _wp_exc:
                    logger.warning("_handle_kg_changes close failed: %s", _wp_exc)
        except Exception as e:
            logger.error("sync_server: kg changes failed: %s", e)
            self._error("Failed to fetch KG changes", 500)

    def _handle_kg_push(self) -> None:
        """POST /crdt/kg/push — receive KG CRDT ops from a peer.

        Body: ``{"entity_ops": [...], "edge_ops": [...]}``

        Injects self.server_tenant_id into each CRDT row and rejects
        cross-tenant claims or PK collisions with 403.
        """
        data = self._authorize_push_request()
        if data is None:
            return

        entity_ops = data.get("entity_ops", [])
        edge_ops = data.get("edge_ops", [])
        kg_facts_ops = data.get("kg_facts", [])
        if (
            not isinstance(entity_ops, list)
            or not isinstance(edge_ops, list)
            or not isinstance(kg_facts_ops, list)
        ):
            self._error("'entity_ops', 'edge_ops', and 'kg_facts' must be lists", 400)
            return
        if not self._validate_tenant_claims((*entity_ops, *edge_ops, *kg_facts_ops), "KG op entries"):
            return

        try:
            from knowledge_graph.kg_crdt import ensure_kg_crdt_schema

            db_path = self.db_path
            conn = _open_server_db(db_path, tenant_id=self.server_tenant_id)
            try:
                ensure_kg_crdt_schema(conn)
                # Filter incoming kg_facts/ops against gdpr_erasure_tombstones.note_id.
                tombstoned_sources: set[str] = set()
                has_tomb_tbl = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='gdpr_erasure_tombstones'"
                ).fetchone()
                if has_tomb_tbl:
                    src_candidates = {
                        str(op.get("source_memory")).strip()
                        for op in (*entity_ops, *edge_ops, *kg_facts_ops)
                        if isinstance(op, dict) and isinstance(op.get("source_memory"), str) and op.get("source_memory").strip()
                    }
                    src_list = sorted(src_candidates)
                    for i in range(0, len(src_list), 900):
                        chunk = src_list[i : i + 900]
                        ph = ",".join("?" for _ in chunk)
                        rows = conn.execute(
                            f"SELECT note_id FROM gdpr_erasure_tombstones "
                            f"WHERE tenant_id = ? AND note_id IN ({ph})",
                            (self.server_tenant_id, *chunk),
                        ).fetchall()
                        tombstoned_sources.update(str(r[0]) for r in rows if r[0])

                rejected_tombstones = 0
                if tombstoned_sources:
                    entity_kept = []
                    for op in entity_ops:
                        sm = op.get("source_memory") if isinstance(op, dict) else None
                        if isinstance(sm, str) and sm.strip() in tombstoned_sources:
                            rejected_tombstones += 1
                            continue
                        entity_kept.append(op)
                    entity_ops = entity_kept

                    edge_kept = []
                    for op in edge_ops:
                        sm = op.get("source_memory") if isinstance(op, dict) else None
                        if isinstance(sm, str) and sm.strip() in tombstoned_sources:
                            rejected_tombstones += 1
                            continue
                        edge_kept.append(op)
                    edge_ops = edge_kept

                    facts_kept = []
                    for op in kg_facts_ops:
                        sm = op.get("source_memory") if isinstance(op, dict) else None
                        if isinstance(sm, str) and sm.strip() in tombstoned_sources:
                            rejected_tombstones += 1
                            continue
                        facts_kept.append(op)
                    kg_facts_ops = facts_kept

                # SEC-010: reject PK collisions with another tenant before any write.
                entity_ids = [
                    op.get("entity_id") for op in entity_ops if op.get("entity_id") is not None
                ]
                if self._has_tenant_pk_collision(conn, "kg_entity_crdt", "entity_id", entity_ids):
                    return
                edge_ids = [
                    op.get("edge_id") for op in edge_ops if op.get("edge_id") is not None
                ]
                if self._has_tenant_pk_collision(conn, "kg_edge_crdt", "edge_id", edge_ids):
                    return

                n_entities = 0
                n_edges = 0
                for op in entity_ops:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO kg_entity_crdt
                            (entity_id, agent_id, op, version_vector, name,
                             entity_type, description, timestamp, tenant_id)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            op.get("entity_id"),
                            op.get("agent_id", ""),
                            op.get("op", "add"),
                            json.dumps(op.get("version_vector", {})),
                            op.get("name", ""),
                            op.get("entity_type", ""),
                            op.get("description", ""),
                            op.get("timestamp", 0.0),
                            self.server_tenant_id,
                        ),
                    )
                    n_entities += 1
                for op in edge_ops:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO kg_edge_crdt
                            (edge_id, source_id, target_id, relation, weight,
                             valid_at, agent_id, version_vector, timestamp, tenant_id)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            op.get("edge_id"),
                            op.get("source_id"),
                            op.get("target_id"),
                            op.get("relation", "related_to"),
                            op.get("weight", 1.0),
                            op.get("valid_at"),
                            op.get("agent_id", ""),
                            json.dumps(op.get("version_vector", {})),
                            op.get("timestamp", 0.0),
                            self.server_tenant_id,
                        ),
                    )
                    n_edges += 1
                conn.commit()
                projected = {}
                try:
                    from knowledge_graph.kg_crdt import project_crdt_to_entities

                    n_e, n_g, _ = project_crdt_to_entities(
                        conn, tenant_id=self.server_tenant_id
                    )
                    projected = {"entities": n_e, "edges": n_g}
                except Exception as proj_exc:
                    logger.warning("sync_server: kg push projection failed: %s", proj_exc)
                self._json_response(
                    {
                        "applied": n_entities + n_edges,
                        "entity_ops": n_entities,
                        "edge_ops": n_edges,
                        "rejected_tombstones": rejected_tombstones,
                        "projected": projected,
                    }
                )
            finally:
                try:
                    conn.close()
                except Exception as _wp_exc:
                    logger.warning("_handle_kg_push close failed: %s", _wp_exc)
        except Exception as e:
            logger.error("sync_server: kg push failed: %s", e)
            self._error("KG push failed", 500)

    @staticmethod
    def _normalize_notes(raw: dict) -> tuple[dict, dict]:
        """Normalize incoming note data into crdt_sync_all's expected format.

        Sprint 1.4: Returns (notes, field_crdt_map) where field_crdt_map
        contains per-note field_crdt data for separate application.
        """
        notes: dict = {}
        field_crdt_map: dict = {}
        for note_id, data_list in raw.items():
            if isinstance(data_list, dict):
                notes[note_id] = (
                    data_list.get("content", ""),
                    data_list.get("source_file", note_id),
                    int(data_list.get("logical_clock", 0)),
                    data_list.get("version_vector", "{}"),
                    int(data_list.get("sender_clock", 0)),
                )
                # Sprint 1.4: Preserve field_crdt for separate application
                if "field_crdt" in data_list:
                    # Normalize each entry so it carries the field discriminator
                    # under a single stable key ("field_name") before hand-off
                    # to the field-CRDT apply path. The wire format uses "field".
                    norm_entries = []
                    for _fe in data_list["field_crdt"]:
                        _fe = dict(_fe)
                        if "field_name" not in _fe and "field" in _fe:
                            _fe["field_name"] = _fe["field"]
                        norm_entries.append(_fe)
                    field_crdt_map[note_id] = norm_entries
            elif isinstance(data_list, (list, tuple)) and len(data_list) >= 5:
                notes[note_id] = (
                    str(data_list[0]),
                    str(data_list[1]),
                    int(data_list[2]),
                    str(data_list[3]),
                    int(data_list[4]),
                )
        return notes, field_crdt_map

    def _handle_skill_changes(self, query: dict) -> None:
        """GET /skills/changes — return skills updated since a given timestamp.

        Query params:
          ``since``  — Optional ISO-8601 or unix epoch.
          ``agent``  — Agent id for context (unused in filter, reserved for future use).
          ``limit``  — Max skills to return (default 500, capped at 5000).

        Filters by tenant_id for tenant isolation.
        """
        parsed = self._authorize_changes_request(
            query,
            default_limit=500,
            max_limit=5000,
            allow_float_since=True,
        )
        if parsed is None:
            return
        since, limit = parsed
        agent = (query.get("agent", [""])[0] or "").strip()

        try:
            conn = _open_server_db(self.db_path, tenant_id=self.server_tenant_id)
            try:
                from skill_extractor import ensure_skill_schema
                ensure_skill_schema(conn)
                conditions = ["tenant_id = ?"]
                query_params: list[object] = [self.server_tenant_id]
                if since is not None:
                    conditions.append("updated_at > ?")
                    query_params.append(since)
                where = "WHERE " + " AND ".join(conditions)
                query_params.append(limit)
                rows = conn.execute(
                    f"""SELECT id, name, source_memory_id, topic, description,
                               triggers, steps, content_hash, hit_count,
                               last_used_at, hit_vector, last_used_vector,
                               logical_clock, created_at, updated_at, tenant_id
                        FROM memory_skills
                        {where}
                        ORDER BY updated_at ASC
                        LIMIT ?""",
                    tuple(query_params),
                ).fetchall()
                skill_cols = [
                    "id", "name", "source_memory_id", "topic", "description",
                    "triggers", "steps", "content_hash", "hit_count",
                    "last_used_at", "hit_vector", "last_used_vector",
                    "logical_clock", "created_at", "updated_at", "tenant_id",
                ]
                skills = []
                for row in rows:
                    skill: dict = {}
                    for col_name, raw_val in zip(skill_cols, row):
                        if col_name in ("hit_vector", "last_used_vector") and raw_val is not None:
                            try:
                                skill[col_name] = json.loads(raw_val)
                            except (json.JSONDecodeError, TypeError):
                                skill[col_name] = {}
                        elif col_name == "triggers" and raw_val is not None:
                            try:
                                skill[col_name] = json.loads(raw_val)
                            except (json.JSONDecodeError, TypeError):
                                skill[col_name] = []
                        elif col_name == "steps" and raw_val is not None:
                            try:
                                skill[col_name] = json.loads(raw_val)
                            except (json.JSONDecodeError, TypeError):
                                skill[col_name] = []
                        else:
                            skill[col_name] = raw_val
                    raw_tid = skill.get("tenant_id")
                    if not isinstance(raw_tid, str) or not raw_tid.strip():
                        skill["tenant_id"] = self.server_tenant_id
                    skills.append(skill)
                self._json_response({"skills": skills, "agent": agent, "ts": time.time()})
            finally:
                try:
                    conn.close()
                except Exception as _wp_exc:
                    logger.warning("_handle_skill_changes close failed: %s", _wp_exc)
        except Exception as e:
            logger.error("sync_server: skill changes failed: %s", e)
            self._error("Failed to fetch skill changes", 500)

    def _handle_skill_push(self) -> None:
        """POST /skills/push — receive skill CRDT updates from a peer.

        Body: ``{"skills": [{...skill dict...}, ...]}``

        Injects self.server_tenant_id into each skill dict and rejects
        cross-tenant claims or UNIQUE-name collisions with 403.
        """
        data = self._authorize_push_request()
        if data is None:
            return

        raw_skills = data.get("skills", [])
        if not isinstance(raw_skills, list):
            self._error("'skills' must be a list", 400)
            return
        if not self._validate_tenant_claims(raw_skills, "Skill entries"):
            return

        try:
            from skill_extractor import ensure_skill_schema, merge_and_save_skill
            db_path = self.db_path
            conn = _open_server_db(db_path, tenant_id=self.server_tenant_id)
            try:
                ensure_skill_schema(conn)
                skill_names = [
                    str(s["name"]) for s in raw_skills if s.get("name")
                ]
                if self._has_tenant_pk_collision(conn, "memory_skills", "name", skill_names):
                    return

                applied = 0
                skipped = 0
                for skill in raw_skills:
                    if not skill.get("name"):
                        skipped += 1
                        continue
                    skill["tenant_id"] = self.server_tenant_id
                    try:
                        merge_and_save_skill(conn, skill)
                        applied += 1
                    except Exception as merge_err:
                        logger.warning("sync_server: skill merge skip %s: %s", skill.get("name"), merge_err)
                        skipped += 1
                conn.commit()
                self._json_response({"applied": applied, "skipped": skipped})
            finally:
                try:
                    conn.close()
                except Exception as _wp_exc:
                    logger.warning("_handle_skill_push close failed: %s", _wp_exc)
        except Exception as e:
            logger.error("sync_server: skill push failed: %s", e)
            self._error("Skill push failed", 500)


    def _handle_agent_changes(self, query: dict) -> None:
        """GET /agents/changes — return agent registry entries updated since a timestamp.

        Query params:
          ``since``  — Optional ISO-8601 or unix epoch.
          ``agent``  — Agent id for context (unused in filter).
          ``limit``  — Max entries to return (default 200, capped at 1000).

        Tenant-scoped for isolation.
        """
        parsed = self._authorize_changes_request(query, default_limit=200, max_limit=1000)
        if parsed is None:
            return
        since, limit = parsed

        try:
            conn = _open_server_db(self.db_path, tenant_id=self.server_tenant_id)
            try:
                conditions = ["tenant_id = ?"]
                query_params: list[object] = [self.server_tenant_id]
                if since is not None:
                    conditions.append("last_seen > ?")
                    query_params.append(since)
                where = "WHERE " + " AND ".join(conditions)
                query_params.append(limit)
                rows = conn.execute(
                    f"""SELECT agent_id, display_name, parent_agent, namespace,
                               logical_clock, version_vector, last_seen, is_deleted
                        FROM agent_registry_crdt
                        {where}
                        ORDER BY last_seen ASC
                        LIMIT ?""",
                    tuple(query_params),
                ).fetchall()
                agents = []
                for row in rows:
                    agents.append({
                        "agent_id": row[0],
                        "display_name": row[1],
                        "parent_agent": row[2],
                        "namespace": row[3],
                        "logical_clock": row[4],
                        "version_vector": row[5],
                        "last_seen": row[6],
                        "is_deleted": row[7],
                    })
                self._json_response({"agents": agents, "ts": time.time()})
            finally:
                try:
                    conn.close()
                except Exception as close_exc:
                    logger.debug("sync_server: agent changes close failed: %s", close_exc)
        except Exception as e:
            logger.error("sync_server: agent changes failed: %s", e)
            self._error("Failed to fetch agent changes", 500)

    def _handle_agent_push(self) -> None:
        """POST /agents/push — receive agent registry entries from a peer.

        Body: ``{"agents": [{...agent entry...}, ...]}``

        Each entry is upserted into the local ``agent_registry_crdt``
        table with LWW conflict resolution via version_vector comparison.
        """
        data = self._authorize_push_request()
        if data is None:
            return

        raw_agents = data.get("agents", [])
        if not isinstance(raw_agents, list):
            self._error("'agents' must be a list", 400)
            return
        if not self._validate_tenant_claims(raw_agents, "Agent entries"):
            return

        try:
            from crdt.crdt_merge import parse_version_vector, dominates, merge_vectors

            conn = _open_server_db(self.db_path, tenant_id=self.server_tenant_id)
            try:
                # SEC-010: reject PK collisions with another tenant before any write.
                agent_ids = [
                    entry.get("agent_id", "")
                    for entry in raw_agents
                    if entry.get("agent_id", "")
                ]
                if self._has_tenant_pk_collision(conn, "agent_registry_crdt", "agent_id", agent_ids):
                    return

                applied = 0
                skipped = 0
                for entry in raw_agents:
                    agent_id = entry.get("agent_id", "")
                    if not agent_id:
                        skipped += 1
                        continue

                    remote_vv = parse_version_vector(entry.get("version_vector", "{}"))
                    remote_clock = int(entry.get("logical_clock", 0))
                    remote_agent = entry.get("display_name", agent_id)

                    existing = conn.execute(
                        "SELECT version_vector, logical_clock FROM agent_registry_crdt WHERE agent_id = ? AND tenant_id = ?",
                        (agent_id, self.server_tenant_id),
                    ).fetchone()

                    if existing:
                        existing_vv = parse_version_vector(existing[0])
                        existing_clock = existing[1]
                        if dominates(remote_vv, existing_vv):
                            pass
                        elif dominates(existing_vv, remote_vv):
                            skipped += 1
                            continue
                        else:
                            remote_wins = (remote_clock, remote_agent) > (existing_clock, agent_id)
                            if not remote_wins:
                                skipped += 1
                                continue
                    else:
                        existing_vv = {}

                    merged_vv = merge_vectors(self.server_agent_id, existing_vv, remote_vv)
                    new_clock = max(remote_clock, existing[1] if existing else 0) + 1

                    conn.execute(
                        """INSERT OR REPLACE INTO agent_registry_crdt
                           (agent_id, display_name, parent_agent, namespace,
                            logical_clock, version_vector, last_seen, is_deleted, tenant_id)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            agent_id,
                            entry.get("display_name", agent_id),
                            entry.get("parent_agent", ""),
                            entry.get("namespace", agent_id),
                            new_clock,
                            json.dumps(merged_vv),
                            entry.get("last_seen", time.time()),
                            entry.get("is_deleted", 0),
                            self.server_tenant_id,
                        ),
                    )
                    applied += 1
                conn.commit()
                self._json_response({"applied": applied, "skipped": skipped})
            finally:
                try:
                    conn.close()
                except Exception as close_exc:
                    logger.debug("sync_server: agent push close failed: %s", close_exc)
        except Exception as e:
            logger.error("sync_server: agent push failed: %s", e)
            self._error("Agent push failed", 500)


# ---------------------------------------------------------------------------
# Server lifecycle
# ---------------------------------------------------------------------------


# Environment variables for native TLS support (2026-06-20 addition).
SYNC_TLS_CERT_ENV = "MEMORY_SYNC_TLS_CERT"
SYNC_TLS_KEY_ENV = "MEMORY_SYNC_TLS_KEY"
SYNC_TLS_CLIENT_CA_ENV = "MEMORY_SYNC_TLS_CLIENT_CA"


def _is_loopback(host: str) -> bool:
    """True if the given host is a loopback address.

    Used by the SEC-1 and SEC-4 fixes to decide whether an empty
    CORS allowlist or a plaintext bind deserves a startup warning
    (only when bound to a non-loopback address — loopback-only is
    the safe default).

    Note: ``0.0.0.0`` is NOT considered loopback here.  It means
    "all interfaces" — the server listens on every network
    interface, including non-loopback ones.  Binding to ``0.0.0.0``
    on a public-facing machine is the same as binding to a public
    IP for security purposes.
    """
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False
    for info in infos:
        sockaddr = info[4]
        if sockaddr:
            addr = sockaddr[0]
            if isinstance(addr, str) and addr.startswith("127."):
                return True
    return False


def _build_tls_context() -> Optional[ssl.SSLContext]:
    """Build an ``ssl.SSLContext`` for the sync server if TLS is configured.

    Reads three env vars:

    * ``MEMORY_SYNC_TLS_CERT`` — path to PEM-encoded server cert (required for TLS)
    * ``MEMORY_SYNC_TLS_KEY`` — path to PEM-encoded server key (required for TLS)
    * ``MEMORY_SYNC_TLS_CLIENT_CA`` — path to PEM-encoded CA bundle (optional,
      enables mTLS: clients must present a cert signed by this CA)

    Returns ``None`` if neither cert nor key is set (plaintext mode).
    Raises ``ValueError`` if only one of cert/key is set.
    Raises ``FileNotFoundError`` if cert/key/CA files don't exist.
    """
    cert = os.environ.get(SYNC_TLS_CERT_ENV, "").strip()
    key = os.environ.get(SYNC_TLS_KEY_ENV, "").strip()
    client_ca = os.environ.get(SYNC_TLS_CLIENT_CA_ENV, "").strip()

    if not cert and not key:
        return None  # plaintext mode

    if not cert or not key:
        raise ValueError(
            f"{SYNC_TLS_CERT_ENV} and {SYNC_TLS_KEY_ENV} must both be set to "
            "enable TLS (got cert={!r}, key={!r})".format(bool(cert), bool(key))
        )

    if not Path(cert).exists():
        raise FileNotFoundError(f"TLS cert not found: {cert}")
    if not Path(key).exists():
        raise FileNotFoundError(f"TLS key not found: {key}")

    # Use PROTOCOL_TLS_SERVER which is the recommended modern alias and
    # auto-selects the highest mutually-supported TLS version.
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=cert, keyfile=key)

    if client_ca:
        if not Path(client_ca).exists():
            raise FileNotFoundError(f"TLS client CA not found: {client_ca}")
        ctx.load_verify_locations(cafile=client_ca)
        # CERT_REQUIRED means clients MUST present a cert signed by
        # one of the CAs in the bundle. Without this, mTLS is opt-in
        # on the server side which defeats the purpose.
        ctx.verify_mode = ssl.CERT_REQUIRED
        logger.info("sync_server: TLS + mTLS enabled (client CA: %s)", client_ca)
    else:
        logger.info("sync_server: TLS enabled (server-only, no client cert)")

    return ctx


class SyncServer:
    """Threaded HTTP sync server for auto multi-agent memory sync.

    Usage::

        server = SyncServer(db_path="/path/to/memory.db", agent_id="agent-1")
        server.start()   # daemon thread, non-blocking
        ...
        server.stop()    # graceful shutdown

    Thread safety
    -------------
    The server runs a new thread per request (via ``ThreadingHTTPServer``).
    All CRDT merge operations use ``crdt_sync_all``, which opens its own
    connection to the SQLite DB — so there are no shared-connection races.

    Security
    --------
    The server defaults to **plaintext HTTP** if no TLS env vars are set.
    When binding to a non-loopback address (e.g.
    ``MEMORY_SYNC_LISTEN_HOST=0.0.0.0``), the bearer token and HMAC
    signature are sent in cleartext and can be intercepted by a LAN
    peer.  For any untrusted-network deployment:

    1. **Native TLS** (recommended, 2026-06-20): set
       ``MEMORY_SYNC_TLS_CERT=/path/to/server.crt`` and
       ``MEMORY_SYNC_TLS_KEY=/path/to/server.key``. The server will
       accept HTTPS on the configured port. For mTLS (clients must
       present a cert signed by your CA), additionally set
       ``MEMORY_SYNC_TLS_CLIENT_CA=/path/to/ca-bundle.crt``. mTLS
       protects against credential theft even if the bearer token
       and HMAC secret are compromised.
    2. **Reverse proxy**: put the server behind a TLS-terminating
       proxy (nginx, caddy, stunnel) and bind ``host=127.0.0.1``.
    3. Set ``MEMORY_SYNC_TOKEN`` to a strong random value (32+ bytes).
    4. Set ``MEMORY_SYNC_HMAC_SECRET`` to a different strong random value.
    5. Set ``MEMORY_SYNC_CORS_ORIGINS`` to your trusted client origins
       (default = no CORS).
    6. Set ``MEMORY_SYNC_MAX_AGE=60`` or lower for tight replay windows.

    The server supports both native TLS (preferred) and reverse-proxy
    TLS (legacy). When ``MEMORY_SYNC_TLS_CERT`` is set, no plaintext
    listener is exposed — the socket is wrapped in TLS before
    ``serve_forever`` starts. The ``sync_client`` auto-detects https://
    in the peer URL and uses HTTPS; no client changes are needed.
    """

    def __init__(
        self,
        db_path: str,
        agent_id: str,
        host: str = "127.0.0.1",
        port: int = 9877,
        discover: bool = False,
        tenant_id: str = "default",
    ):
        self.db_path = str(db_path)
        self.agent_id = agent_id
        self.tenant_id = tenant_id
        self.host = host
        self.port = port
        self.discover = discover
        self._server: Optional[NoFQDNThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self.advertiser: Optional[MDNSAdvertiser] = None
        self.browser: Optional[MDNSBrowser] = None
        self.gossip_thread: Optional[threading.Thread] = None
        self.gossip_stop_event: Optional[threading.Event] = None

    def start(self) -> bool:
        """Start the sync server in a daemon thread. Returns True on success."""
        if self._server is not None:
            logger.warning(
                "sync_server: already running on %s:%d", self.host, self.port
            )
            return True

        # Gate 3 = Option A: validate TLS and auth requirements BEFORE
        # binding a socket or starting serve_forever().
        try:
            tls_context = _build_tls_context()
        except (FileNotFoundError, ValueError) as e:
            logger.error("sync_server: TLS configuration error: %s", e)
            return False

        if tls_context is None and not _is_loopback(self.host):
            logger.warning(
                "sync_server: bound to %s WITHOUT TLS. Bearer tokens "
                "and HMAC bodies will be sent in clear text.  Set "
                "MEMORY_SYNC_TLS_CERT and MEMORY_SYNC_TLS_KEY to enable "
                "HTTPS.",
                self.host,
            )

        effective_token = _effective_sync_token()
        token_required = _token_required_for_host(self.host)

        if not effective_token and not _is_loopback(self.host):
            logger.error(
                "sync_server: MEMORY_SYNC_TOKEN is required when bound to "
                "non-loopback %s. Refusing to start without authentication.",
                self.host,
            )
            return False

        # SEC-1 / A9 hardening: token is required by default across all interfaces.
        if token_required and not effective_token:
            logger.error(
                "sync_server: Authentication token is required. Refusing to start "
                "without authentication. Set MEMORY_SYNC_TOKEN or MEMORY_API_TOKEN, "
                "or set MEMORY_SYNC_ALLOW_UNAUTHENTICATED_LOOPBACK=1 to explicitly "
                "allow unauthenticated loopback operation.",
            )
            return False

        class _Handler(_SyncHandler):
            pass

        _Handler.db_path = self.db_path
        _Handler.server_agent_id = self.agent_id
        _Handler.server_tenant_id = self.tenant_id

        self._server = NoFQDNThreadingHTTPServer((self.host, self.port), _Handler)
        self._server.timeout = 1.0  # allow clean shutdown within 1s

        if tls_context is not None:
            self._server.socket = tls_context.wrap_socket(
                self._server.socket, server_side=True
            )

        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            name="sync-server",
            daemon=True,
        )
        self._thread.start()

        scheme = "https" if tls_context is not None else "http"
        logger.info(
            "sync_server: listening on %s://%s:%d (agent=%s)",
            scheme,
            self.host,
            self.port,
            self.agent_id,
        )
        if not _configured_cors_origins() and not _is_loopback(self.host):
            logger.warning(
                "sync_server: bound to %s with empty CORS allowlist. "
                "Browser-based cross-origin clients will be blocked. "
                "Set MEMORY_SYNC_CORS_ORIGINS=https://your-frontend to allow them.",
                self.host,
            )

        # Bootstrap mDNS advertiser/browser and gossip client if discovery is enabled
        enable_discovery = self.discover or os.environ.get(
            "MEMORY_SYNC_DISCOVER", ""
        ).strip().lower() in ("1", "true", "yes")
        self._discover_enabled = enable_discovery
        if enable_discovery:
            from infra.mdns_discovery import MDNSAdvertiser, MDNSBrowser

            # Start mDNS advertiser
            self.advertiser = MDNSAdvertiser(self.agent_id, self.port)
            self.advertiser.start()

            # Start mDNS browser
            self.browser = MDNSBrowser()
            self.browser.start()

            # Periodically register dynamically discovered peers and run gossip
            self.gossip_stop_event = threading.Event()
            self.gossip_thread = threading.Thread(
                target=self._gossip_loop, name="sync-gossip", daemon=True
            )
            self.gossip_thread.start()

        return True

    def _gossip_loop(self) -> None:
        from infra.pex_protocol import peer_directory, send_gossip

        assert self.gossip_stop_event is not None
        while not self.gossip_stop_event.is_set():
            if self.gossip_stop_event.wait(5.0):
                break

            # 1. Update peer_directory from mDNS browser
            if self.browser:
                discovered = self.browser.get_peers()
                for dp in discovered:
                    peer_directory.register_peer(
                        agent_id=dp["agent_id"],
                        url=dp["url"],
                        ip=dp["ip"],
                        port=dp["port"],
                        source="mdns",
                    )

            # 2. Gossip with one random active peer
            import random

            active_peers = peer_directory.get_active_peers(max_age_s=60.0)
            active_peers = [p for p in active_peers if p["agent_id"] != self.agent_id]
            if not active_peers:
                continue

            target = random.choice(active_peers)
            send_gossip(
                target_url=target["url"],
                local_agent_id=self.agent_id,
                peers=active_peers,
            )

    def stop(self) -> None:
        """Shut down the sync server gracefully."""
        if getattr(self, "_discover_enabled", False):
            if self.gossip_stop_event:
                self.gossip_stop_event.set()
            if self.advertiser:
                self.advertiser.stop()
            if self.browser:
                self.browser.stop()
            if self.gossip_thread:
                self.gossip_thread.join(timeout=2.0)

        if self._server is None:
            return
        try:
            self._server.shutdown()
        except Exception as e:
            logger.debug("sync_server: shutdown error: %s", e)
        self._server = None
        self._thread = None
        logger.info("sync_server: stopped")

    @property
    def is_running(self) -> bool:
        return self._server is not None


# ---------------------------------------------------------------------------
# Convenience: start from env / config
# ---------------------------------------------------------------------------


def _resolve_agent_sync_port(cfg, agent_id: str) -> int:
    """Resolve the sync listen port for this agent from its peer entry.

    Looks up the current agent's entry in ``[[sync.peers]]`` by matching
    ``agent_id`` (case-insensitive). If found, extracts the port from the
    peer's URL. Falls back to ``cfg.sync_listen_port`` (global default).

    Priority: MEMORY_SYNC_LISTEN_PORT env var > peer entry > global default.
    (The env var override is already handled by the config loader, so
    ``cfg.sync_listen_port`` reflects it when set.)
    """
    import os
    from urllib.parse import urlparse

    # If env var is explicitly set, it takes highest priority (already in cfg)
    if os.environ.get("MEMORY_SYNC_LISTEN_PORT"):
        return cfg.sync_listen_port

    # Look up this agent's peer entry to find its designated port
    for peer in cfg.sync_peers:
        peer_agent_id = ""
        if isinstance(peer, dict):
            peer_agent_id = peer.get("agent_id", "")
        elif hasattr(peer, "agent_id"):
            peer_agent_id = getattr(peer, "agent_id", "")
        if peer_agent_id.upper() == agent_id.upper():
            url = peer.get("url", "") if isinstance(peer, dict) else getattr(peer, "url", "")
            parsed = urlparse(url)
            if parsed.port:
                return parsed.port
            break

    return cfg.sync_listen_port


def start_server_from_config(db_path: str | Path) -> Optional[SyncServer]:
    """Create and start a SyncServer based on memory config.

    Reads ``sync_enable_server``, ``sync_listen_host``, and resolves the
    listen port per-agent from ``[[sync.peers]]`` entries (matched by
    MEMORY_AGENT_ID). Falls back to ``sync_listen_port`` for agents
    without a peer entry. Returns ``None`` if sync is disabled.
    """
    from infra._lazy_imports import get_config

    cfg = get_config()
    if not cfg.sync_enable_server:
        return None

    from save_pipeline import _crdt_agent_id

    agent_id = _crdt_agent_id()
    port = _resolve_agent_sync_port(cfg, agent_id)
    effective_token = _effective_sync_token()
    if _token_required_for_host(cfg.sync_listen_host) and not effective_token:
        if _is_loopback(cfg.sync_listen_host):
            logger.debug(
                "sync_server: skipping startup on loopback %s:%d (no sync token configured)",
                cfg.sync_listen_host,
                port,
            )
        else:
            logger.error(
                "sync_server: MEMORY_SYNC_TOKEN is required when bound to "
                "non-loopback %s. Refusing to start without authentication.",
                cfg.sync_listen_host,
            )
        return None

    server = SyncServer(
        db_path=str(db_path),
        agent_id=agent_id,
        host=cfg.sync_listen_host,
        port=port,
    )
    started = server.start()
    if started is False:
        return None
    logger.info(
        "sync server started: agent=%s port=%d", agent_id, port
    )
    return server


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _main(argv: list) -> int:
    """Run the sync server standalone. For testing / debugging.

    Usage::
        python sync_server.py <db_path> [--port N] [--host HOST] [--agent-id ID]
    """
    import argparse

    parser = argparse.ArgumentParser(description="CRDT sync server")
    parser.add_argument("db_path", help="Path to memory.db")
    parser.add_argument("--port", type=int, default=9877)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--agent-id", default="sync-server")
    parser.add_argument(
        "--discover", action="store_true", help="Enable dynamic mDNS/PEX discovery"
    )
    args = parser.parse_args(argv[1:])

    server = SyncServer(
        db_path=args.db_path,
        agent_id=args.agent_id,
        host=args.host,
        port=args.port,
        discover=args.discover,
    )
    server.start()
    print(f"Sync server running on http://{args.host}:{args.port}")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        server.stop()
    return 0


if __name__ == "__main__":
    import sys

    sys.exit(_main(sys.argv))
