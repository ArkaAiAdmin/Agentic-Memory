"""Threaded REST and WebSocket server for Agentic Memory System.

Provides zero-dependency REST endpoints for MemoryClient operations and a
real-time WebSocket event streaming interface using the database Outbox pattern.
"""

from __future__ import annotations

import atexit
import gzip
import json
import logging
import os
import re
import socket
import socketserver
import sys
import threading
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlparse, parse_qs

from agentic_memory.client import MemoryClient as MemoryClient
from agentic_memory.exceptions import ValidationError as ValidationError
from infra.api_token import validate_api_token
from infra.db_migrations import SCHEMA_VERSION as SCHEMA_VERSION

logger = logging.getLogger(__name__)

try:
    from importlib.metadata import version as _get_version
    PACKAGE_VERSION = _get_version("agentic-memory")
except Exception:
    PACKAGE_VERSION = "1.2.0"

# Config variables (from env with fallback to empty/defaults)
DEFAULT_NETWORK_AUTH_MODE = "closed"
API_AUTH_TOKEN = os.environ.get("MEMORY_API_TOKEN", "")
API_CORS_ORIGINS = frozenset(
    o.strip()
    for o in os.environ.get("MEMORY_API_CORS_ORIGINS", "").split(",")
    if o.strip() and o.strip() not in ("*", "null")
)
_ALLOWED_LOCAL_CORS_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "tauri.localhost"})
_TENANT_ID_RE = re.compile(r"\A[a-zA-Z0-9_\-]+\Z")
_IDE_ADMIN_TOOL_ALLOWLIST = frozenset({
    "memory_graph_traverse",
    "memory_compact",
    "memory_check_contradictions",
    "memory_maintenance",
})



def _is_allowed_cors_origin(origin: str) -> bool:
    """Validate CORS origin with exact scheme/hostname boundaries (no prefix bypass)."""
    if not origin or origin in ("*", "null"):
        return False
    if any(ch in origin for ch in ("\r", "\n", " ", "\t", "@")):
        return False
    if API_CORS_ORIGINS and origin in API_CORS_ORIGINS:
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
    host = (parsed.hostname or "").lower()
    if parsed.scheme in ("http", "https") and host in _ALLOWED_LOCAL_CORS_HOSTS:
        return True
    if parsed.scheme in ("tauri", "asset") and host == "localhost":
        return True
    return False



# ── Known MCP memory fields (used for update validation) ─────────────────
_MEMORY_UPDATE_FIELDS = frozenset({
    "content", "category", "tags", "pinned", "is_global",
    "importance", "title_slug", "tier",
})

_MAX_REQUEST_BODY_BYTES = 10 * 1024 * 1024  # 10 MiB cap for HTTP request bodies
_WS_MAX_PAYLOAD_BYTES = 4 * 1024 * 1024     # 4 MiB cap for WS frames / inflated msgs
_WS_OUTBOX_REPLAY_CAP = 200
_GZIP_MIN_BYTES = 512
_WS_DEFLATE_MIN_BYTES = 128

_OUTBOX_EVENT_TYPE_MAP = {
    "memory_added": "memory.saved",
    "memory_updated": "memory.saved",
    "memory_deleted": "memory.deleted",
}

_BREACH_SENSITIVE_PATH_PARTS = (
    "/api/v1/auth",
    "/auth",
    "/token",
    "/secret",
    "/credential",
    "/sso",
    "/rbac",
    "/acl",
    "/cookie",
    "/session",
    "/cloud/checkout",
    "/cloud/signup",
    "/cloud/webhooks",
)






from infra.ws_transport import (
    WebSocketHandlerMixin as WebSocketHandlerMixin,
    WebSocketServerMixin as WebSocketServerMixin,
    _client_requests_permessage_deflate as _client_requests_permessage_deflate,
    _negotiate_permessage_deflate as _negotiate_permessage_deflate,
    _recv_exact as _recv_exact,
)
from infra.api_cloud_auth import AuthCloudMixin as AuthCloudMixin
from infra.api_kg_beliefs import KGBeliefsMixin as KGBeliefsMixin


def _is_loopback(host: str) -> bool:
    """Check if host resolves to loopback (never resolves 'unix' sentinel)."""
    if not host or host == "unix":
        return False
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        infos = socket.getaddrinfo(host, None)
        for info in infos:
            sockaddr = info[4]
            if sockaddr:
                addr = sockaddr[0]
                if isinstance(addr, str) and (addr.startswith("127.") or addr == "::1"):
                    return True
    except socket.gaierror:
        pass
    return False


from infra.api_compliance import ComplianceMixin
from infra.api_memories import (
    MemoriesMixin as MemoriesMixin,
    _MAX_CURSOR_OFFSET as _MAX_CURSOR_OFFSET,
    _accepts_gzip as _accepts_gzip,
    _atomic_write_private as _atomic_write_private,
    _decode_and_validate_note_id as _decode_and_validate_note_id,
    _decode_cursor as _decode_cursor,
    _encode_cursor as _encode_cursor,
    _if_none_match_matches as _if_none_match_matches,
    _mask_secret_patterns as _mask_secret_patterns,
    _parse_fields_param as _parse_fields_param,
    _project_items as _project_items,
    _remove_kernel_discovery as _remove_kernel_discovery,
    _write_kernel_discovery as _write_kernel_discovery,
)

class APIRequestHandler(
    WebSocketHandlerMixin, AuthCloudMixin, KGBeliefsMixin, ComplianceMixin, MemoriesMixin, BaseHTTPRequestHandler
):
    """Handles REST HTTP routes and upgrades to WebSockets."""

    protocol_version = "HTTP/1.1"
    timeout = 30
    server: APIServer

    def handle_one_request(self) -> None:
        self._body_consumed = False
        self._principal: Any = None
        self._principal_id: Optional[str] = None
        self._tenant_id: Optional[str] = None
        self._ws_subprotocol: Optional[str] = None
        self._pending_cookies: list[str] = []
        super().handle_one_request()
        if not getattr(self, "_body_consumed", False):
            self._drain_unread_request_body()

    def _finalize_connection_policy(self, status_code: int = 200) -> None:
        """Set close_connection before sending headers on framing anomalies or unread error bodies."""
        hdrs = getattr(self, "headers", None)
        if hdrs is None:
            return
        if hdrs.get("Transfer-Encoding"):
            self.close_connection = True
            return
        if not getattr(self, "_body_consumed", False):
            if hdrs.get("Expect"):
                self.close_connection = True
                return
            raw_cl = hdrs.get("Content-Length")
            if raw_cl is not None:
                try:
                    cl = int(raw_cl)
                except (ValueError, TypeError):
                    self.close_connection = True
                    return
                if cl < 0 or cl > 65536 or (status_code >= 400 and cl > 0):
                    self.close_connection = True

    def _client_ip(self) -> str:
        """Return peer IP string, or 'unix' for AF_UNIX sockets (ignoring bound path)."""
        from infra.api_unix_daemon import is_unix_connection
        if is_unix_connection(self):
            return "unix"
        addr = getattr(self, "client_address", None)
        if isinstance(addr, tuple) and addr:
            return str(addr[0])
        if isinstance(addr, (str, bytes)) and addr:
            return addr.decode("utf-8", errors="replace") if isinstance(addr, bytes) else addr
        return "unix"

    def address_string(self) -> str:
        """Guard BaseHTTPRequestHandler.address_string for empty AF_UNIX client_address."""
        addr = getattr(self, "client_address", None)
        if isinstance(addr, tuple) and addr:
            return str(addr[0])
        return "unix"

    def log_message(self, format: str, *args) -> None:
        logger.debug("api_server: " + format, *args)



    # ── Auth cookie + rate-limit helpers (Phase 2) ──────────────────────────

    _AUTH_COOKIE = "am_token"

    def do_OPTIONS(self) -> None:
        """CORS preflight handling."""
        self._finalize_connection_policy(204)
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.send_header("Vary", "Origin")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        origin = self.headers.get("Origin", "")
        for hdr, val in self._cors_headers(origin):
            self.send_header(hdr, val)
        if getattr(self, "close_connection", False):
            self.send_header("Connection", "close")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")

        # WebSocket Upgrade Check
        is_ws = (self.headers.get("Upgrade", "").lower() == "websocket" and 
                 "upgrade" in self.headers.get("Connection", "").lower())
        
        if is_ws and (path == "/ws" or path == "/api/v1/streaming"):
            if self._rate_limited():
                self._error("Rate limit exceeded", 429)
                return
            self._handle_ws_handshake()
            return

        # Regular REST API Routes
        if self._try_dispatch_observability("GET", path, parsed.query):
            return
        elif path.startswith("/gateway/"):
            if not self._require_auth():
                return
            if self._rate_limited(key=getattr(self, "_principal_id", None)):
                self._error("Rate limit exceeded", 429)
                return
            self._handle_gateway_proxy(path[len("/gateway/"):], "GET", parsed.query)
        elif path == "/api/v1/memories":
            if not self._require_auth():
                return
            if self._rate_limited(key=getattr(self, "_principal_id", None)):
                self._error("Rate limit exceeded", 429)
                return
            self._handle_list_memories(parse_qs(parsed.query))
        elif path == "/api/v1/memories/stats":
            if not self._require_auth():
                return
            if self._rate_limited(key=getattr(self, "_principal_id", None)):
                self._error("Rate limit exceeded", 429)
                return
            self._handle_stats()
        elif path == "/api/v1/memories/search":
            if not self._require_auth():
                return
            if self._rate_limited(key=getattr(self, "_principal_id", None)):
                self._error("Rate limit exceeded", 429)
                return
            self._handle_search_memories(parse_qs(parsed.query))
        elif path == "/api/v1/memories/categories":
            if not self._require_auth():
                return
            if self._rate_limited(key=getattr(self, "_principal_id", None)):
                self._error("Rate limit exceeded", 429)
                return
            self._handle_categories()
        elif path.startswith("/api/v1/memories/"):
            if not self._require_auth():
                return
            if self._rate_limited(key=getattr(self, "_principal_id", None)):
                self._error("Rate limit exceeded", 429)
                return
            note_id = _decode_and_validate_note_id(path[len("/api/v1/memories/"):])
            if note_id is None:
                self._error("Invalid memory id", 400)
                return
            self._handle_get_memory(note_id)
        elif path == "/api/v1/beliefs":
            if not self._require_auth():
                return
            if self._rate_limited(key=getattr(self, "_principal_id", None)):
                self._error("Rate limit exceeded", 429)
                return
            self._handle_get_beliefs(parse_qs(parsed.query))
        elif path == "/api/v1/beliefs/conflicts":
            if not self._require_auth():
                return
            if self._rate_limited(key=getattr(self, "_principal_id", None)):
                self._error("Rate limit exceeded", 429)
                return
            self._handle_belief_conflicts(parse_qs(parsed.query))
        elif path == "/api/v1/kg/nodes":
            if not self._require_auth():
                return
            if self._rate_limited(key=getattr(self, "_principal_id", None)):
                self._error("Rate limit exceeded", 429)
                return
            self._handle_kg_nodes(parse_qs(parsed.query))
        elif path == "/api/v1/kg/edges":
            if not self._require_auth():
                return
            if self._rate_limited(key=getattr(self, "_principal_id", None)):
                self._error("Rate limit exceeded", 429)
                return
            self._handle_kg_edges(parse_qs(parsed.query))
        elif path == "/api/v1/kg/explore":
            if not self._require_auth():
                return
            if self._rate_limited(key=getattr(self, "_principal_id", None)):
                self._error("Rate limit exceeded", 429)
                return
            self._handle_kg_explore(parse_qs(parsed.query))
        elif path == "/api/v1/cloud/deployments":
            if not self._require_auth():
                return
            if self._rate_limited(key=getattr(self, "_principal_id", None)):
                self._error("Rate limit exceeded", 429)
                return
            self._handle_cloud_list_deployments(parse_qs(parsed.query))
        elif path == "/api/v1/cloud/usage":
            if not self._require_auth():
                return
            if self._rate_limited(key=getattr(self, "_principal_id", None)):
                self._error("Rate limit exceeded", 429)
                return
            self._handle_cloud_get_usage(parse_qs(parsed.query))
        elif path == "/api/v1/audit/logs":
            if not self._require_auth():
                return
            if self._rate_limited(key=getattr(self, "_principal_id", None)):
                self._error("Rate limit exceeded", 429)
                return
            self._handle_audit_logs(parse_qs(parsed.query))
        elif path.startswith("/api/v1/compliance/"):
            self._dispatch_compliance_request("GET", path, parsed.query)
        else:
            self._dispatch_control_plane("GET", path, parsed.query)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")

        # Auth endpoints are public — rate limit by IP before auth.
        if path == "/api/v1/auth/login":
            if self._rate_limited():
                self._error("Rate limit exceeded", 429)
                return
            self._handle_login()
            return
        if path == "/api/v1/auth/logout":
            if self._rate_limited():
                self._error("Rate limit exceeded", 429)
                return
            self._handle_logout()
            return
        if path.startswith("/gateway/"):
            if not self._require_auth():
                return
            if self._rate_limited(key=getattr(self, "_principal_id", None)):
                self._error("Rate limit exceeded", 429)
                return
            try:
                body = self._read_raw_body()
            except ValueError as e:
                self._error(str(e), 413 if "exceeds" in str(e) else 400)
                return
            self._handle_gateway_proxy(path[len("/gateway/"):], "POST", parsed.query, body)
            return
        if path == "/api/v1/cloud/webhooks/stripe":
            self._handle_cloud_stripe_webhook()
            return

        if not self._require_auth():
            return

        if path == "/api/v1/internal/embed":
            from infra.api_unix_daemon import is_unix_connection
            if is_unix_connection(self):
                self._handle_internal_embed()
                return
        # Authenticated routes — rate limit by principal ID (per-user).
        if self._rate_limited(key=getattr(self, "_principal_id", None)):
            self._error("Rate limit exceeded", 429)
            return

        if path == "/api/v1/memories":
            self._handle_add_memory()
        elif path == "/api/v1/memories/batch":
            self._handle_batch_memories()
        elif path == "/api/v1/memories/search":
            self._handle_search_memories_post()
        elif path == "/api/v1/memories/clear":
            self._handle_clear_memories()
        elif path == "/api/v1/query":
            self._handle_query()
        elif path == "/api/v1/maintenance/rebuild":
            self._handle_rebuild()
        elif path == "/api/v1/maintenance/compact":
            self._handle_compact()
        elif path == "/api/v1/maintenance/integrity":
            self._handle_integrity()
        elif path.startswith("/api/v1/compliance/"):
            self._dispatch_compliance_request("POST", path, parsed.query)
        elif path == "/api/v1/rbac/init":
            self._handle_rbac_init()
        elif path == "/api/v1/rbac/principals":
            self._handle_rbac_create_principal()
        elif path == "/api/v1/rbac/roles":
            self._handle_rbac_create_role()
        elif path == "/api/v1/rbac/bindings":
            self._handle_rbac_grant()
        elif path == "/api/v1/acl/rules":
            self._handle_acl_add_rule()
        elif path == "/api/v1/kg/dedup":
            self._handle_kg_dedup()
        elif path == "/api/v1/kg/edges":
            self._handle_kg_create_edge()
        elif path == "/api/v1/kg/entities":
            self._handle_typed_entity_create("kg_entity")
        elif path == "/api/v1/kg/facts":
            self._handle_typed_entity_create("kg_fact")
        elif path == "/api/v1/beliefs":
            self._handle_typed_entity_create("belief")
        elif path == "/api/v1/skills":
            self._handle_typed_entity_create("skill")
        elif path == "/api/v1/kg/prune":
            self._handle_kg_prune()
        elif path == "/api/v1/kg/merge":
            self._handle_kg_merge()
        elif path == "/api/v1/memories/archive-stale":
            self._handle_archive_stale()
        elif path == "/api/v1/coordination/tasks":
            self._handle_create_task()
        elif path == "/api/v1/coordination/locks":
            self._handle_acquire_lock()
        elif path == "/api/v1/coordination/messages":
            self._handle_send_message()
        elif path == "/api/v1/coordination/state":
            self._handle_update_project_state()
        elif path == "/api/v1/cloud/checkout":
            self._handle_cloud_checkout()
        elif path == "/api/v1/cloud/signup":
            self._handle_cloud_signup()
        elif path == "/api/v1/tools/call":
            self._handle_tool_call()
        elif path == "/api/v1/internal/embed":
            self._handle_internal_embed()
        elif path == "/api/v1/memories/session/start":
            self._handle_session_start()
        elif path == "/api/v1/memories/session/end":
            self._handle_session_end()
        elif path.startswith("/api/v1/memories/") and path.endswith("/supersede"):
            note_id = _decode_and_validate_note_id(path[len("/api/v1/memories/"):-len("/supersede")])
            if note_id is None:
                self._error("Invalid memory id", 400)
                return
            self._handle_supersede_memory(note_id)
        elif path.startswith("/api/v1/memories/") and path.endswith("/restore"):
            note_id = _decode_and_validate_note_id(path[len("/api/v1/memories/"):-len("/restore")])
            if note_id is None:
                self._error("Invalid memory id", 400)
                return
            self._handle_restore_memory(note_id)
        elif path.startswith("/api/v1/memories/") and path.endswith("/outdated"):
            note_id = _decode_and_validate_note_id(path[len("/api/v1/memories/"):-len("/outdated")])
            if note_id is None:
                self._error("Invalid memory id", 400)
                return
            self._handle_mark_outdated(note_id)
        elif path.startswith("/api/v1/beliefs/"):
            rest = path[len("/api/v1/beliefs/"):]
            if "/" in rest:
                raw_id, action = rest.rsplit("/", 1)
                belief_id = _decode_and_validate_note_id(raw_id)
                if belief_id is None:
                    self._error("Invalid belief id", 400)
                elif action == "confirm":
                    self._handle_confirm_belief(belief_id)
                elif action == "pin":
                    self._handle_pin_belief(belief_id)
                elif action == "supersede":
                    self._handle_supersede_belief(belief_id)
                elif action == "retract":
                    self._handle_retract_belief(belief_id)
                else:
                    self._error("Not found", 404)
            else:
                self._error("Not found", 404)
        else:
            self._dispatch_control_plane("POST", path, parsed.query)

    def do_PUT(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")

        if not self._require_auth():
            return

        if self._rate_limited(key=getattr(self, "_principal_id", None)):
            self._error("Rate limit exceeded", 429)
            return

        if path.startswith("/gateway/"):
            try:
                body = self._read_raw_body()
            except ValueError as e:
                self._error(str(e), 413 if "exceeds" in str(e) else 400)
                return
            self._handle_gateway_proxy(path[len("/gateway/"):], "PUT", parsed.query, body)
            return

        if path.startswith("/api/v1/memories/"):
            note_id = _decode_and_validate_note_id(path[len("/api/v1/memories/"):])
            if note_id is None:
                self._error("Invalid memory id", 400)
                return
            self._handle_update_memory(note_id)
        elif path.startswith("/api/v1/kg/entities/"):
            entity_id = path[len("/api/v1/kg/entities/"):]
            self._handle_update_kg_entity(entity_id)
        elif path.startswith("/api/v1/coordination/tasks/"):
            try:
                task_id = int(path[len("/api/v1/coordination/tasks/"):])
            except (ValueError, TypeError):
                self._error("Invalid task_id", 400)
                return
            self._handle_update_task(task_id)
        else:
            self._dispatch_control_plane("PUT", path, parsed.query)

    def do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")

        if not self._require_auth():
            return

        if self._rate_limited(key=getattr(self, "_principal_id", None)):
            self._error("Rate limit exceeded", 429)
            return

        if path.startswith("/gateway/"):
            self._handle_gateway_proxy(path[len("/gateway/"):], "DELETE", parsed.query)
            return

        if path.startswith("/api/v1/memories/"):
            note_id = _decode_and_validate_note_id(path[len("/api/v1/memories/"):])
            if note_id is None:
                self._error("Invalid memory id", 400)
                return
            self._handle_delete_memory(note_id)
        elif path.startswith("/api/v1/kg/entities/"):
            entity_id = path[len("/api/v1/kg/entities/"):]
            self._handle_delete_kg_entity(entity_id)
        elif path.startswith("/api/v1/kg/edges/"):
            edge_id = path[len("/api/v1/kg/edges/"):]
            self._handle_delete_kg_edge(edge_id)
        elif path == "/api/v1/rbac/bindings":
            self._handle_rbac_revoke()
        elif path == "/api/v1/acl/rules":
            self._handle_acl_delete_rule()
        elif path.startswith("/api/v1/coordination/locks"):
            self._handle_release_lock(parse_qs(parsed.query))
        elif path.startswith("/api/v1/compliance/"):
            self._dispatch_compliance_request("DELETE", path, parsed.query)
        else:
            self._dispatch_control_plane("DELETE", path, parsed.query)

    def do_PATCH(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")

        if not self._require_auth():
            return

        if self._rate_limited(key=getattr(self, "_principal_id", None)):
            self._error("Rate limit exceeded", 429)
            return

        if path.startswith("/api/v1/memories/"):
            note_id = _decode_and_validate_note_id(path[len("/api/v1/memories/"):])
            if note_id is None:
                self._error("Invalid memory id", 400)
                return
            self._handle_update_memory(note_id)
        else:
            self._dispatch_control_plane("PATCH", path, parsed.query)

    # Handlers


    # ── Phase 2: auth endpoints ─────────────────────────────────────────────


    # ── Operational KG mutation endpoints (Rule 1 AST ratchet locality) ──

    def _handle_kg_create_edge(self) -> None:
        """Create a KG edge via the authenticated API (dashboard gap-detector)."""
        try:
            body = self._read_json_body() or {}
            source_id = body.get("source_id")
            target_id = body.get("target_id")
            relation = body.get("relation") or "related"
            weight = float(body.get("weight", 1.0))
            if not isinstance(source_id, int) or not isinstance(target_id, int):
                self._error("source_id and target_id (int) required", 400)
                return
            from infra.db import open_db
            with open_db(Path(str(self.server.db_path)), write=True) as conn:
                cur = conn.execute(
                    "INSERT INTO kg_edges (source_id, target_id, relation, weight) "
                    "VALUES (?, ?, ?, ?)",
                    (source_id, target_id, relation, weight),
                )
                conn.commit()
                edge_id = cur.lastrowid
                self.server.bump_write_epoch()
                self._write_json({"id": edge_id, "status": "ok"})
        except Exception as e:
            logger.warning("_handle_kg_create_edge: %s", e)
            self._error("Failed to create KG edge", 500)

    def _handle_update_kg_entity(self, entity_id: str) -> None:
        """Update a KG entity's entity_type via the authenticated API."""
        try:
            eid = int(entity_id)
            body = self._read_json_body() or {}
            entity_type = body.get("entity_type")
            if entity_type is None:
                self._error("entity_type required", 400)
                return
            from infra.db import open_db
            with open_db(Path(str(self.server.db_path)), write=True) as conn:
                existing = conn.execute(
                    "SELECT id FROM kg_entities WHERE id=?", (eid,)
                ).fetchone()
                if not existing:
                    self._error(f"KG entity not found: {eid}", 404)
                    return
                conn.execute(
                    "UPDATE kg_entities SET entity_type=? WHERE id=?",
                    (entity_type, eid),
                )
                conn.commit()
                self.server.bump_write_epoch()
                self._write_json({"id": eid, "status": "ok"})
        except ValueError:
            self._error("entity_id must be an int", 400)
        except Exception as e:
            logger.warning("_handle_update_kg_entity: %s", e)
            self._error("Failed to update KG entity", 500)

    def _handle_delete_kg_entity(self, entity_id: str) -> None:
        """Delete a KG entity by id.

        Coordinated write through ``open_db`` (file lock first, then conn —
        Hard Rule 9). After the raw delete we run ``repair_kg_orphans`` so the
        dependent ``kg_edges`` / ``kg_entities`` / ``backlinks`` rows left
        behind are removed — the same cleanup the saga rollback path performs
        (memory_integrity.repair_kg_orphans). repair runs after the write
        connection is released to avoid a nested open.
        """
        if not entity_id:
            self._error("entity id required", 400)
            return
        try:
            from infra.db import open_db
            from memory_integrity import repair_kg_orphans
            db_path = Path(str(self.server.db_path))
            with open_db(db_path, write=True) as conn:
                conn.execute(
                    "DELETE FROM kg_edges WHERE source_id=? OR target_id=?",
                    (entity_id, entity_id),
                )
                cur = conn.execute(
                    "DELETE FROM kg_entities WHERE id=?", (entity_id,)
                )
                conn.commit()
                if cur.rowcount == 0:
                    self._error(f"KG entity not found: {entity_id}", 404)
                    return
            # Drop orphaned dependent rows so the KG stays consistent.
            repair_kg_orphans(db_path)
            self.server.bump_write_epoch()
            self._write_json({"status": "deleted", "id": entity_id})
        except Exception as e:
            logger.warning("_handle_delete_kg_entity: %s", e)
            self._error("Failed to delete KG entity", 500)

    def _handle_delete_kg_edge(self, edge_id: str) -> None:
        if not edge_id:
            self._error("edge id required", 400)
            return
        try:
            from infra.db import open_db
            from memory_integrity import repair_kg_orphans
            db_path = Path(str(self.server.db_path))
            with open_db(db_path, write=True) as conn:
                cur = conn.execute("DELETE FROM kg_edges WHERE id=?", (edge_id,))
                conn.commit()
                if cur.rowcount == 0:
                    self._error(f"KG edge not found: {edge_id}", 404)
                    return
            repair_kg_orphans(db_path)
            self.server.bump_write_epoch()
            self._write_json({"status": "deleted", "id": edge_id})
        except Exception as e:
            logger.warning("_handle_delete_kg_edge: %s", e)
            self._error("Failed to delete KG edge", 500)

    def _handle_kg_dedup(self) -> None:
        try:
            from infra.db import open_db
            from memory_integrity import repair_kg_orphans
            db_path = Path(str(self.server.db_path))
            with open_db(db_path, write=True) as conn:
                merged = 0
                dupes = conn.execute(
                    "SELECT name, COUNT(*) cnt, GROUP_CONCAT(id) ids "
                    "FROM kg_entities GROUP BY LOWER(name) HAVING cnt > 1"
                ).fetchall()
                for name, cnt, ids_str in dupes:
                    ids = [int(x) for x in ids_str.split(",")]
                    keep = ids[0]
                    for remove_id in ids[1:]:
                        conn.execute("UPDATE kg_edges SET source_id=? WHERE source_id=?", (keep, remove_id))
                        conn.execute("UPDATE kg_edges SET target_id=? WHERE target_id=?", (keep, remove_id))
                        conn.execute("DELETE FROM kg_entities WHERE id=?", (remove_id,))
                        merged += 1
                conn.execute(
                    "DELETE FROM kg_edges WHERE id NOT IN ("
                    "SELECT MAX(id) FROM kg_edges GROUP BY source_id, target_id, relation)"
                )
                conn.commit()
            # Drop any rows orphaned by the dedup (Rule 1: saga-equivalent cleanup).
            repair_kg_orphans(db_path)
            self.server.bump_write_epoch()
            self._write_json({"merged": merged, "status": "ok"})
        except Exception as e:
            logger.warning("_handle_kg_dedup: broad except swallowed: %s", e)
            self._error("Failed to dedup KG", 500)

    def _handle_kg_prune(self) -> None:
        """Prune (delete) a set of KG entities and their incident edges in one txn."""
        try:
            body = self._read_json_body() or {}
            entity_ids = body.get("entity_ids")
            if not isinstance(entity_ids, list):
                self._error("entity_ids (list[int]) required", 400)
                return
            entity_ids = [int(x) for x in entity_ids]
            if not entity_ids:
                self._write_json({"pruned": 0})
                return
            from infra.db import open_db
            from memory_integrity import repair_kg_orphans
            db_path = Path(str(self.server.db_path))
            with open_db(db_path, write=True) as conn:
                ph = ",".join("?" for _ in entity_ids)
                conn.execute(f"DELETE FROM kg_entities WHERE id IN ({ph})", entity_ids)
                conn.execute(
                    f"DELETE FROM kg_edges WHERE source_id IN ({ph}) OR target_id IN ({ph})",
                    entity_ids + entity_ids,
                )
                conn.commit()
            # Drop any dependent rows left orphaned by the prune.
            repair_kg_orphans(db_path)
            self.server.bump_write_epoch()
            self._write_json({"pruned": len(entity_ids)})
        except Exception as e:
            logger.warning("_handle_kg_prune: %s", e)
            self._error("Failed to prune KG entities", 500)

    def _handle_kg_merge(self) -> None:
        """Merge remove_id into keep_id: reassign edges, sum mentions, delete remove_id.

        Ports the exact SQL semantics from dashboard/tab_knowledge.py _merge_entities.
        KG mutations use ``open_db`` (file lock first, then conn — Hard Rule 9) and
        run ``repair_kg_orphans`` afterward so the single-writer invariant and
        orphan cleanup hold (the same cleanup the saga rollback path performs).
        """
        try:
            body = self._read_json_body() or {}
            keep_id = body.get("keep_id")
            remove_id = body.get("remove_id")
            if keep_id is None or remove_id is None:
                self._error("keep_id and remove_id (int) required", 400)
                return
            keep_id = int(keep_id)
            remove_id = int(remove_id)
            from infra.db import open_db
            from memory_integrity import repair_kg_orphans
            db_path = Path(str(self.server.db_path))
            with open_db(db_path, write=True) as conn:
                keep = conn.execute(
                    "SELECT id FROM kg_entities WHERE id=?", (keep_id,)
                ).fetchone()
                rem = conn.execute(
                    "SELECT id FROM kg_entities WHERE id=?", (remove_id,)
                ).fetchone()
                if keep is None or rem is None:
                    self._error(
                        f"KG entity not found: keep_id={keep_id} remove_id={remove_id}", 404
                    )
                    return

                # Step 1: conflicts — reassigning remove edges duplicates a keep edge
                conflicts = conn.execute(
                    """
                    SELECT r.id, r.source_id, r.target_id, r.relation, r.weight,
                           k.weight as keep_weight
                    FROM kg_edges r
                    JOIN kg_edges k ON (
                        (CASE WHEN r.source_id = ? THEN ? ELSE r.source_id END) = k.source_id
                        AND (CASE WHEN r.target_id = ? THEN ? ELSE r.target_id END) = k.target_id
                        AND r.relation = k.relation
                        AND k.id != r.id
                    )
                    WHERE r.source_id = ? OR r.target_id = ?
                    """,
                    (remove_id, keep_id, remove_id, keep_id, remove_id, remove_id),
                ).fetchall()

                # Delete conflicting remove-edges, summing weights onto the keep edge
                for row in conflicts:
                    remove_edge_id, _, _, _, remove_w, keep_w = row
                    new_weight = (keep_w or 0) + (remove_w or 0)
                    keep_row = conn.execute(
                        "SELECT id FROM kg_edges WHERE source_id=? AND target_id=? AND relation=? AND id!=?",
                        (
                            keep_id if row[1] == remove_id else row[1],
                            keep_id if row[2] == remove_id else row[2],
                            row[3],
                            remove_edge_id,
                        ),
                    ).fetchone()
                    if keep_row is None:
                        # Keep edge vanished concurrently; skip the weight merge.
                        conn.execute("DELETE FROM kg_edges WHERE id=?", (remove_edge_id,))
                        continue
                    keep_edge_id = keep_row[0]
                    conn.execute(
                        "UPDATE kg_edges SET weight=? WHERE id=?", (new_weight, keep_edge_id)
                    )
                    conn.execute("DELETE FROM kg_edges WHERE id=?", (remove_edge_id,))

                # Step 2: reassign remaining edges
                conn.execute(
                    "UPDATE kg_edges SET source_id=? WHERE source_id=?", (keep_id, remove_id)
                )
                conn.execute(
                    "UPDATE kg_edges SET target_id=? WHERE target_id=?", (keep_id, remove_id)
                )

                # Step 3: sum mentions
                conn.execute(
                    "UPDATE kg_entities SET mentions = mentions + "
                    "(SELECT COALESCE(mentions, 0) FROM kg_entities WHERE id=?) WHERE id=?",
                    (remove_id, keep_id),
                )

                # Step 4: delete removed entity
                conn.execute("DELETE FROM kg_entities WHERE id=?", (remove_id,))

                # Step 5: final dedup (keep heavier edge)
                conn.execute(
                    "DELETE FROM kg_edges WHERE id NOT IN ("
                    "  SELECT MAX(id) FROM kg_edges "
                    "  GROUP BY source_id, target_id, relation"
                    ")"
                )

                conn.commit()
                self.server.bump_write_epoch()
                self._write_json(
                    {"merged": True, "keep_id": keep_id, "remove_id": remove_id}
                )
            # Drop orphaned rows left by the merge (Rule 1: saga-equivalent cleanup).
            repair_kg_orphans(db_path)
        except Exception as e:
            logger.warning("_handle_kg_merge: %s", e)
            self._error("Failed to merge KG entities", 500)


    # ── Tool call dispatch (FP-015 4-tool allowlist + RBAC) ──


    _EXPLICIT_READ_TOOLS = frozenset({
        "memory_search", "memory_semantic_search", "search_memories",
        "memory_recall_context", "memory_recall_stats",
        "memory_facts_list", "memory_facts_search", "memory_facts_stats",
        "memory_graph_search", "memory_graph_shortest_path", "memory_graph_stats",
        "memory_graph_traverse", "memory_graph_insights", "memory_graph_evolution",
        "memory_audit", "memory_audit_query",
        "memory_list_skills", "memory_list_federated_skills", "memory_list_revisions",
        "memory_list_threads", "memory_list_drift_alarms",
        "memory_profile_stats", "memory_profile_access", "memory_user_profile",
        "memory_shared_list", "memory_shared_stats",
        "memory_arc_stats", "memory_crdt_status",
        "memory_auto_save_status", "memory_auto_save_daemon_metrics",
        "memory_background_task_status", "memory_circuit_breaker_status",
        "memory_health_check", "memory_system_health", "memory_heartbeat",
        "memory_check_concept_drift", "memory_check_contradictions",
        "memory_check_embedding_model", "memory_check_integrity",
        "memory_compliance_check", "memory_pinned_decay_check",
        "memory_detect_contradictions", "memory_temporal_contradictions",
        "memory_daily_digest", "memory_dashboard",
        "memory_okf_export", "memory_quality_stats", "memory_quality_filter",
        "memory_retention_stats", "memory_review_schedule", "memory_review_beliefs",
        "memory_scan_injection", "memory_sdk_demo",
        "memory_session_admin_stats", "memory_summarization_stats", "memory_summarize",
        "memory_temporal_query", "memory_thread_context", "memory_tier_stats",
        "memory_whoami", "memory_admin_policy_hash", "memory_login_url",
        "memory_sso_idp_list", "memory_agent_list", "memory_pipeline_coverage",
    })

    @classmethod
    def _classify_tool_action(cls, tool_name: str, args: dict | None = None) -> str:
        """Classify tool execution as 'read' or 'write' for RBAC authorization."""
        args = args or {}
        if tool_name in cls._EXPLICIT_READ_TOOLS:
            return "read"
        if tool_name in ("memory_graph", "memory_share", "memory_profile", "memory_skills",
                         "memory_note", "memory_coordinate", "memory_curate_autosave",
                         "memory_metrics_server"):
            raw_act = args.get("action")
            act = str(raw_act).strip().lower() if raw_act is not None else ""
            if not act:
                # Canonical parameter defaults from MCP tool signatures
                _defaults = {
                    "memory_graph": "explore",
                    "memory_share": "list",
                    "memory_profile": "stats",
                    "memory_skills": "list",
                    "memory_note": "read",
                    "memory_coordinate": "get_project_state",
                    "memory_curate_autosave": "list",
                    "memory_metrics_server": "status",
                }
                act = _defaults.get(tool_name, "")

            if tool_name == "memory_graph" and act in ("explore", "search", "traverse", "shortest_path", "insights", "stats", "evolution"):
                return "read"
            if tool_name == "memory_share" and act in ("list", "status", "stats"):
                return "read"
            if tool_name == "memory_profile" and act in ("stats", "user", "agents", "skills", "arc", "get", "read", "view"):
                return "read"
            if tool_name == "memory_skills" and act in ("list", "get", "view", "search"):
                return "read"
            if tool_name == "memory_note" and act in ("read", "get", "view"):
                return "read"
            if tool_name == "memory_coordinate" and act in ("get_project_state", "list_tasks", "check_lock", "read_messages"):
                return "read"
            if tool_name == "memory_curate_autosave" and act in ("list", "read", "view"):
                return "read"
            if tool_name == "memory_metrics_server" and act in ("status", "check", "get"):
                return "read"
            return "write"
        if tool_name in ("memory_adaptive_retention", "memory_auto_summarize"):
            # Strict boolean check — "true"/1/[1] must not escalate to reader
            if args.get("dry_run") is True:
                return "read"
            return "write"
        _write_patterns = (
            "save", "update", "delete", "organize", "drop", "rollback",
            "edit", "record", "create", "note", "supersede", "restore",
            "share", "coordinate", "curate", "profile", "skills",
            "crdt", "rotate", "purge", "trash", "compact", "rebuild",
            "backfill", "consolidate", "dedup", "maintenance", "advanced",
            "init", "clear", "reset", "hook", "compile", "ingest",
            "reinforce", "resolve", "rewrite", "sync", "import", "add",
            "strip", "migration", "adaptive",
        )
        if any(w in tool_name for w in _write_patterns):
            return "write"
        return "write"

    def _handle_tool_call(self) -> None:
        """POST /api/v1/tools/call — gated dispatch (CORE_TOOLS + 4 IDE admin tools)."""
        try:
            req = self._read_json_body()
        except ValueError as e:
            self._error(str(e), 400)
            return
        try:
            tool_name = req.get("tool") or req.get("name") or ""
            args = req.get("arguments") or req.get("args") or {}
            if not tool_name or not tool_name.startswith("memory_"):
                self._error("Invalid or missing tool name", 400)
                return
            if not isinstance(args, dict):
                self._error("args must be a dict", 400)
                return

            import inspect
            import tool_registry
            import mcp_surface.mcp_tools as tools

            core_set = frozenset(tool_registry.CORE_TOOLS)
            is_core = tool_name in core_set
            is_ide_admin = tool_name in _IDE_ADMIN_TOOL_ALLOWLIST
            if not is_core and not is_ide_admin:
                if (
                    tool_name in tool_registry.ADMIN_TOOLS
                    or tool_name in tool_registry.DEPRECATED
                    or getattr(tools, tool_name, None) is not None
                ):
                    self._error("Tool is not permitted via /api/v1/tools/call", 403)
                    return
                self._error(f"Unknown tool: {tool_name}", 404)
                return

            from infra.authorizer import DISALLOWED_TOOL_OVERRIDE_KEYS as _disallowed_override_keys, log_authorization_decision
            from infra.authorizer import check_nested_override_kwargs, extract_override_forbidden_error
            if "kwargs" in args and (ovr_err := check_nested_override_kwargs(args.get("kwargs"))):
                self._write_json({"error": ovr_err, "code": "override_forbidden"}, 400)
                return

            tool_fn = getattr(tools, tool_name, None)
            if tool_fn is None and is_ide_admin and hasattr(tools, "get_admin_tool"):
                tool_fn = tools.get_admin_tool(tool_name)
            if tool_fn is None:
                self._error(f"Unknown tool: {tool_name}", 404)
                return
            sig = inspect.signature(tool_fn)
            has_var_keyword = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            if has_var_keyword:
                valid_args = {
                    k: v for k, v in args.items() if k not in _disallowed_override_keys
                }
            else:
                valid_args = {
                    k: v
                    for k, v in args.items()
                    if k in sig.parameters and k not in _disallowed_override_keys
                }

            principal_id = getattr(self, "_principal_id", None)
            tenant_id = self._resolve_tenant_id()
            if "tenant_id" in sig.parameters:
                valid_args["tenant_id"] = tenant_id

            if tool_name in ("memory_maintenance", "memory_compact", "memory_advanced"):
                action = "admin"
                resource = "ops"
                allowed = self._authorize(
                    principal_id=principal_id,
                    action="admin",
                    resource="ops",
                    db_path=str(self.server.db_path),
                    tenant_id=tenant_id,
                )
            elif is_ide_admin:
                action = "admin"
                resource = "ops"
                allowed = self._authorize(
                    principal_id=principal_id,
                    action="admin",
                    resource="ops",
                    db_path=str(self.server.db_path),
                    tenant_id=tenant_id,
                ) or self._authorize(
                    principal_id=principal_id,
                    action="admin",
                    resource="memory",
                    db_path=str(self.server.db_path),
                    tenant_id=tenant_id,
                )
            else:
                action = self._classify_tool_action(tool_name, valid_args)
                resource = "memory"
                allowed = self._authorize(
                    principal_id=principal_id,
                    action=action,
                    resource="memory",
                    db_path=str(self.server.db_path),
                    tenant_id=tenant_id,
                )
            if not allowed:
                log_authorization_decision(
                    principal_id=principal_id,
                    action=action,
                    resource=resource,
                    allowed=False,
                    db_path=str(self.server.db_path),
                )
                self._error(f"Principal '{principal_id or 'anonymous'}' not authorized for '{action}' on '{resource}'", 403)
                return

            from agent_context import temporary_agent_context
            effective_agent_id = principal_id or os.environ.get("MEMORY_AGENT_ID") or "ami"
            with temporary_agent_context(effective_agent_id, principal_id=principal_id, tenant_id=tenant_id):
                result = tool_fn(**valid_args)
            if isinstance(result, str):
                if result.startswith("Error [AUTHORIZATION_DENIED]"):
                    self._error(_mask_secret_patterns(result), 403)
                    return
                elif result.startswith("Error ["):
                    self._error(_mask_secret_patterns(result), 400)
                    return
            try:
                parsed = json.loads(result) if isinstance(result, str) else result
            except (json.JSONDecodeError, TypeError):
                parsed = {"result": str(result)}

            if (ovr_err := extract_override_forbidden_error(parsed)) is not None:
                self._write_json({"error": _mask_secret_patterns(ovr_err), "code": "override_forbidden"}, 400)
                return

            if action != "read":
                self.server.bump_write_epoch()
            breach_sensitive_tool = any(
                kw in tool_name.lower()
                for kw in ("login", "sso", "whoami", "session_start", "token", "secret", "auth", "credential")
            )
            self._write_json({"tool": tool_name, "result": parsed}, allow_gzip=not breach_sensitive_tool)
        except (TypeError, ValueError) as e:
            logger.warning("_handle_tool_call arg error: %s", e)
            self._error("Tool argument error", 400)
        except PermissionError as e:
            logger.warning("_handle_tool_call denied: %s", e)
            self._error("Access denied", 403)
        except Exception as e:
            logger.warning("_handle_tool_call: %s", e)
            self._error("Tool call failed", 500)

    def _handle_internal_embed(self) -> None:
        """Serve float32 embeddings locally to authenticated MCP daemon clients."""
        from infra.api_unix_daemon import handle_internal_embed

        handle_internal_embed(self)


class APIServer(WebSocketServerMixin, ThreadingHTTPServer):
    """REST and WebSocket server wrapper."""

    def __init__(
        self,
        db_path: str | Path,
        agent_id: str,
        host: str = "127.0.0.1",
        port: int = 9876,
        token: str = "",
        insecure_loopback: bool = False,
        auth_mode: str | None = None,
        trust_proxy: bool | None = None,
        unix_socket_path: str | Path | None = None,
    ):
        self.db_path = Path(db_path)
        self.agent_id = agent_id
        self.host = host
        self.port = port
        self.token = token
        self.insecure_loopback = insecure_loopback
        self.auth_mode = (
            auth_mode or os.environ.get("MEMORY_AUTH_MODE") or DEFAULT_NETWORK_AUTH_MODE
        ).strip().lower()
        if trust_proxy is None:
            self.trust_proxy = os.environ.get("MEMORY_API_TRUST_PROXY", "").strip().lower() in (
                "1", "true", "yes", "on"
            )
        else:
            self.trust_proxy = bool(trust_proxy)
        self._discovery_file: Optional[Path] = None
        self._ba_schema_cache: dict[tuple[str, int], tuple[bool, bool]] = {}

        cfg_api = None
        try:
            from infra.config import get_config
            cfg_api = get_config().api
        except Exception:
            pass

        if self.token and not validate_api_token(self.token):
            strict_token_default = cfg_api.strict_token if cfg_api is not None else False
            strict_token_env = os.environ.get("MEMORY_API_STRICT_TOKEN")
            if strict_token_env is not None and strict_token_env.strip():
                strict_token = strict_token_env.lower() in ("1", "true", "yes", "on")
            else:
                strict_token = strict_token_default
            if strict_token:
                raise ValueError(
                    "api_server: API token does not meet minimum security requirements "
                    "(length >= 32, URL-safe chars) and MEMORY_API_STRICT_TOKEN=1 is set. "
                    "Refusing to start."
                )
            logger.warning(
                "api_server: API token does not meet minimum security requirements "
                "(length >= 32, URL-safe chars). Replace MEMORY_API_TOKEN with a "
                "strong random value for production."
            )

        # Phase 2: per-IP sliding-window rate limit. Disabled when <= 0.
        # Configured via MEMORY_API_RATE_LIMIT (requests) and
        # MEMORY_API_RATE_WINDOW (seconds, default 60). Defaults to 600 req/min (10 req/s).
        default_rate_limit = cfg_api.rate_limit if cfg_api is not None else 600
        env_rate_limit = os.environ.get("MEMORY_API_RATE_LIMIT")
        if env_rate_limit is not None and env_rate_limit.strip():
            try:
                self.rate_limit = int(env_rate_limit.strip())
            except ValueError:
                logger.warning("Invalid MEMORY_API_RATE_LIMIT=%r; falling back to %s", env_rate_limit, default_rate_limit)
                self.rate_limit = default_rate_limit
        else:
            self.rate_limit = default_rate_limit

        env_rate_window = os.environ.get("MEMORY_API_RATE_WINDOW")
        if env_rate_window is not None and env_rate_window.strip():
            try:
                self.rate_window = int(env_rate_window.strip())
            except ValueError:
                logger.warning("Invalid MEMORY_API_RATE_WINDOW=%r; falling back to 60", env_rate_window)
                self.rate_window = 60
        else:
            self.rate_window = 60
        self._rate_buckets: Dict[str, list[float]] = {}
        self._rate_lock = threading.Lock()

        self._ws_clients: Dict[str, socket.socket] = {}
        self._ws_client_meta: Dict[str, dict[str, Any]] = {}
        self._ws_sock_deflate: Dict[int, bool] = {}
        self._ws_sock_bits: Dict[int, int] = {}

        # Monotonic write-epoch counter for linearizable strong ETags
        self._write_epoch_lock = threading.Lock()
        self._write_epoch: int = 0

        # Lazily-initialized cloud state store (see the cloud_store property
        # on the request handler). Declared here for type-checking.
        self._cloud_store: Any = None

        # Phase 3: eagerly create cloud_state.db so the dashboard sidebar
        # and billing tab are available from first boot (not lazily on first
        # cloud API hit).
        try:
            from infra_cloud.store import CloudStateStore
            _cloud_db = Path(db_path).parent / "cloud_state.db"
            CloudStateStore(_cloud_db)
        except Exception as _cloud_exc:
            logger.debug("cloud_state.db init skipped: %s", _cloud_exc)

        # Persist the API token atomically with 0o600 mode so sync_client can
        # resolve it without a world-readable TOCTOU window.
        if self.token:
            try:
                _token_file = Path(db_path).parent / ".api_token"
                _atomic_write_private(_token_file, self.token)
            except Exception as _tok_exc:
                logger.warning("Failed to persist .api_token securely: %s", _tok_exc)

        self._ws_lock = threading.Lock()
        self._ws_send_lock = threading.Lock()
        self._outbox_sync_lock = threading.Lock()
        self._db_lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        
        self._thread: Optional[threading.Thread] = None
        self._outbox_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._bound_unix_socket: Optional[Path] = None
        self._bound_unix_socket_id: Optional[tuple[int, int, int]] = None
        self._unix_server: Any = None
        self._unix_thread: Optional[threading.Thread] = None
        from infra.api_unix_daemon import init_unix_listener_state
        init_unix_listener_state(self, unix_socket_path)
        self.allow_reuse_address = True
        super().__init__((host, port), APIRequestHandler)
        # Update self.port with actual assigned port (in case port was 0 / ephemeral)
        self.port = self.server_address[1]

    def server_bind(self) -> None:
        """Bind socket without reverse-DNS lookup (socket.getfqdn can hang on macOS)."""
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)

    def _cleanup_unix_socket(self) -> None:
        from infra.api_unix_daemon import cleanup_unix_socket_path

        bound, expected_id = self._bound_unix_socket, self._bound_unix_socket_id
        self._bound_unix_socket = self._bound_unix_socket_id = None
        cleanup_unix_socket_path(bound, expected_id=expected_id)

    def get_write_epoch(self) -> int:
        with self._write_epoch_lock:
            return self._write_epoch

    def bump_write_epoch(self) -> int:
        with self._write_epoch_lock:
            self._write_epoch += 1
            return self._write_epoch

    def start(self) -> None:
        """Launch server in background thread."""
        with self._lifecycle_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            # Write runtime discovery file for dynamic port allocation
            self._discovery_file = _write_kernel_discovery(self.port, self.token, os.getpid())

            import signal

            atexit.register(_remove_kernel_discovery, os.getpid())

            def _sig_cleanup(signum: int, frame: Any) -> None:
                self._cleanup_unix_socket()
                _remove_kernel_discovery(os.getpid())
                sys.exit(0)

            try:
                signal.signal(signal.SIGTERM, _sig_cleanup)
                signal.signal(signal.SIGINT, _sig_cleanup)
            except (ValueError, RuntimeError):
                # Signal handling may only work in the main thread
                pass

            from infra.api_unix_daemon import resolve_serve_poll_interval, start_unix_listener

            start_unix_listener(self, APIRequestHandler)
            self._outbox_thread = threading.Thread(target=self._outbox_loop, daemon=True)
            self._outbox_thread.start()
            self._thread = threading.Thread(
                target=self.serve_forever,
                kwargs={"poll_interval": resolve_serve_poll_interval()},
                daemon=True,
            )
            self._thread.start()
        logger.info(f"API Server running on http://{self.host}:{self.port}")

    def stop(self) -> None:
        """Gracefully shut down TCP and AF_UNIX listeners concurrently."""
        with self._lifecycle_lock:
            self._stop_event.set()
            from infra.api_unix_daemon import shutdown_server_listeners

            tcp_thread = self._thread
            self._thread = None
            try:
                shutdown_server_listeners(self, tcp_thread)
            finally:
                _remove_kernel_discovery(pid=os.getpid())
                with self._ws_lock:
                    for sock in self._ws_clients.values():
                        try:
                            sock.close()
                        except Exception as _wp_exc:
                            logger.warning("stop: broad except swallowed: %s", _wp_exc)
                    self._ws_clients.clear()
                    self._ws_client_meta.clear()
                    self._ws_sock_deflate.clear()
                    self._ws_sock_bits.clear()
                if tcp_thread is not None:
                    tcp_thread.join(timeout=5.0)
                outbox_thread = self._outbox_thread
                self._outbox_thread = None
                if outbox_thread is not None:
                    outbox_thread.join(timeout=5.0)
        logger.info("API Server stopped")

    def handle_request_direct(
        self,
        method: str,
        path: str,
        body: dict | list | None = None,
        headers: dict | None = None,
    ) -> tuple[int, Any]:
        """In-memory direct HTTP execution without TCP sockets or network delays."""
        import io

        body_bytes = json.dumps(body).encode("utf-8") if body is not None else b""
        rfile = io.BytesIO()
        wfile = io.BytesIO()

        class _MockSocket:
            def makefile(self, mode, *a, **kw):
                if "r" in mode:
                    return rfile
                return wfile

            def getsockname(self):
                return ("127.0.0.1", 0)

            def getpeername(self):
                return ("127.0.0.1", 50000)

            def sendall(self, data):
                wfile.write(data)

            def close(self):
                pass

            def settimeout(self, t):
                pass

            def shutdown(self, how):
                pass

        req_headers = dict(headers or {})
        if self.token and "Authorization" not in req_headers:
            req_headers["Authorization"] = f"Bearer {self.token}"
        if body is not None:
            req_headers["Content-Type"] = "application/json"
            req_headers["Content-Length"] = str(len(body_bytes))

        header_lines = "".join(f"{k}: {v}\r\n" for k, v in req_headers.items())
        raw_request = f"{method.upper()} {path} HTTP/1.1\r\n{header_lines}\r\n".encode("utf-8") + body_bytes
        rfile.write(raw_request)
        rfile.seek(0)

        try:
            APIRequestHandler(_MockSocket(), ("127.0.0.1", 50000), self)  # type: ignore[arg-type]
        except Exception as e:
            logger.warning("handle_request_direct exception: %s", e)

        output_bytes = wfile.getvalue()
        if not output_bytes:
            return 500, {"error": "empty response"}

        lines = output_bytes.split(b"\r\n\r\n", 1)
        header_part = lines[0].decode("utf-8", errors="replace")
        body_part = lines[1] if len(lines) > 1 else b""

        status_line = header_part.split("\r\n")[0]
        status_code = int(status_line.split(" ")[1]) if " " in status_line else 200
        if "content-encoding: gzip" in header_part.lower() and body_part:
            try:
                body_part = gzip.decompress(body_part)
            except Exception:
                pass
        try:
            res_data = json.loads(body_part.decode("utf-8"))
        except Exception:
            res_data = body_part.decode("utf-8", errors="replace")
        return status_code, res_data


def start_server_from_config(db_path: str | Path) -> Optional[APIServer]:
    """Create and start APIServer based on configuration settings."""
    os.environ.setdefault("MEMORY_AUTH_MODE", DEFAULT_NETWORK_AUTH_MODE)
    from infra._lazy_imports import get_config
    cfg = get_config()
    if not getattr(cfg, "api_enable_server", False):
        return None

    from save_pipeline import _crdt_agent_id
    agent_id = _crdt_agent_id()
    server = APIServer(
        db_path=db_path,
        agent_id=agent_id,
        host=getattr(cfg, "api_listen_host", "127.0.0.1"),
        port=getattr(cfg, "api_listen_port", 9876),
        token=getattr(cfg, "api_token", ""),
        insecure_loopback=getattr(cfg, "api_insecure_loopback", False),
    )
    server.start()
    return server
