"""WebSocket transport, framing, permessage-deflate, and outbox broadcast mixins.

Extracted from ``infra/api_server.py`` (SIMP-007). Contains zero raw
content-table SQL writes.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import socket
import sqlite3
import struct
import zlib
from typing import TYPE_CHECKING, Any, Optional
from urllib.parse import parse_qs, urlparse

logger = logging.getLogger(__name__)


def _srv():
    from infra import api_server as _mod
    return _mod


def _negotiate_permessage_deflate(header_val: str) -> tuple[bool, int, str]:
    """Negotiate RFC 7692 permessage-deflate offer, returning (enabled, server_bits, ext_header)."""
    if not header_val:
        return False, 15, ""
    allowed_params = frozenset({
        "server_no_context_takeover",
        "client_no_context_takeover",
        "server_max_window_bits",
        "client_max_window_bits",
    })
    for ext in header_val.split(","):
        parts = [p.strip() for p in ext.split(";") if p.strip()]
        if not parts or parts[0].lower() != "permessage-deflate":
            continue
        server_bits = 15
        has_server_max = False
        valid = True
        for param in parts[1:]:
            if "=" in param:
                k, v = param.split("=", 1)
                k = k.strip().lower()
                v = v.strip().strip('"')
            else:
                k = param.lower()
                v = None
            if k not in allowed_params:
                valid = False
                break
            if k == "server_max_window_bits":
                if v is None:
                    valid = False
                    break
                try:
                    bits = int(v)
                except ValueError:
                    valid = False
                    break
                if bits < 9 or bits > 15:
                    valid = False
                    break
                server_bits = bits
                has_server_max = True
            elif k == "client_max_window_bits" and v is not None:
                try:
                    cbits = int(v)
                except ValueError:
                    valid = False
                    break
                if cbits < 8 or cbits > 15:
                    valid = False
                    break
            elif k in ("server_no_context_takeover", "client_no_context_takeover") and v is not None:
                valid = False
                break
        if valid:
            resp = "permessage-deflate; server_no_context_takeover; client_no_context_takeover"
            if has_server_max:
                resp += f"; server_max_window_bits={server_bits}"
            return True, server_bits, resp
    return False, 15, ""


def _client_requests_permessage_deflate(header_val: str) -> bool:
    """Return True if Sec-WebSocket-Extensions advertises a valid permessage-deflate offer."""
    return _negotiate_permessage_deflate(header_val)[0]


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    """Read exactly n bytes from a socket, returning short bytes only on EOF."""
    chunks: list[bytes] = []
    remaining = n
    while remaining > 0:
        chunk = sock.recv(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


class WebSocketHandlerMixin:
    """WebSocket handshake, authentication, and close-frame handling."""

    if TYPE_CHECKING:
        server: Any
        headers: Any
        path: str
        client_address: Any
        connection: Any
        wfile: Any
        _ws_subprotocol: Optional[str]
        _principal: Any
        _principal_id: Optional[str]
        _tenant_id: Optional[str]
        _bind_and_validate_tenant_header: Any
        _error: Any
        _resolve_tenant_id: Any
        _verify_jwt_principal: Any
        end_headers: Any
        send_header: Any
        send_response: Any

    def _require_auth_ws(self) -> bool:
        """Auth check for WebSocket upgrades (fail-closed, pooled, tenant-bound)."""
        self._principal = None
        self._principal_id = None
        self._tenant_id = None
        from infra.api_unix_daemon import is_unix_connection

        is_unix = is_unix_connection(self)
        if is_unix:
            peer = "unix"
        elif hasattr(self, "_client_ip"):
            peer = self._client_ip()
        elif isinstance(self.client_address, tuple) and self.client_address:
            peer = str(self.client_address[0])
        else:
            peer = "unix"
        if (
            not is_unix
            and peer != "unix"
            and getattr(self.server, "insecure_loopback", False)
            and _srv()._is_loopback(peer)
        ):
            self._principal_id = getattr(self.server, "agent_id", "") or os.environ.get("MEMORY_AGENT_ID", "ami")
            return self._bind_and_validate_tenant_header(
                "default",
                allow_cross_tenant_admin=False,
                principal_id=self._principal_id,
            )

        from infra.authorizer import timing_safe_compare

        static_token = getattr(self.server, "token", "") or os.environ.get("MEMORY_API_TOKEN", "")
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            bearer = auth[7:].strip()
            if static_token and timing_safe_compare(bearer, static_token):
                self._resolve_ws_principal(bearer)
                return self._bind_and_validate_tenant_header(
                    getattr(self, "_tenant_id", None) or "default",
                    allow_cross_tenant_admin=self._principal is not None,
                    principal_id=self._principal_id,
                )
            if bearer.count(".") == 2:
                status, allow_cross, pid, principal, bound_tenant = self._verify_jwt_principal(bearer)
                if status == "ok" and pid is not None:
                    self._principal_id = pid
                    self._principal = principal
                    return self._bind_and_validate_tenant_header(
                        bound_tenant,
                        allow_cross_tenant_admin=allow_cross,
                        principal_id=pid,
                    )
                if status == "unresolved":
                    self._send_ws_auth_error("Unauthorized: principal not resolved")
                    return False
                self._send_ws_auth_error("Invalid token")
                return False

        ws_protocols = self.headers.get("Sec-WebSocket-Protocol", "")
        if ws_protocols:
            for candidate in (p.strip() for p in ws_protocols.split(",")):
                if static_token and timing_safe_compare(candidate, static_token):
                    self._resolve_ws_principal(candidate)
                    self._ws_subprotocol = candidate
                    return self._bind_and_validate_tenant_header(
                        getattr(self, "_tenant_id", None) or "default",
                        allow_cross_tenant_admin=self._principal is not None,
                        principal_id=self._principal_id,
                    )
                if candidate.count(".") == 2:
                    status, allow_cross, pid, principal, bound_tenant = self._verify_jwt_principal(candidate)
                    if status == "ok" and pid is not None:
                        self._principal_id = pid
                        self._principal = principal
                        self._ws_subprotocol = candidate
                        return self._bind_and_validate_tenant_header(
                            bound_tenant,
                            allow_cross_tenant_admin=allow_cross,
                            principal_id=pid,
                        )
                    if status == "unresolved":
                        self._send_ws_auth_error("Unauthorized: principal not resolved")
                        return False
            self._send_ws_auth_error("Unauthorized: Sec-WebSocket-Protocol token mismatch")
            return False

        if not static_token:
            self._send_ws_auth_error(
                "Auth required: set MEMORY_API_TOKEN or start the server with "
                "insecure_loopback=True for local dev only",
            )
            return False
        self._send_ws_auth_error(
            "Unauthorized: provide token via Sec-WebSocket-Protocol or Authorization header",
        )
        return False

    def _send_ws_auth_error(self, message: str) -> None:
        """Emit HTTP 401 with explicit WS close code 4401 metadata."""
        body = json.dumps({"error": message, "ws_close_code": 4401}, separators=(",", ":")).encode("utf-8")
        try:
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-WS-Close-Code", "4401")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Vary", "Origin")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except Exception:
            self._error(message, 401)

    def _resolve_ws_principal(self, raw_token: str) -> None:
        """Resolve principal from a WS bearer token and store on self."""
        from infra.authorizer import resolve_principal, timing_safe_compare
        try:
            principal = resolve_principal(
                db_path=str(self.server.db_path), token=raw_token,
            )
            if principal is not None:
                self._principal_id = principal.id
                self._principal = principal
                self._tenant_id = getattr(principal, "tenant_id", None) or "default"
                return
        except Exception as exc:
            logger.debug("_resolve_ws_principal failed: %s", exc)
        server_token = getattr(self.server, "token", "") or os.environ.get("MEMORY_API_TOKEN", "")
        if server_token and timing_safe_compare(raw_token, server_token):
            self._principal_id = getattr(self.server, "agent_id", "") or os.environ.get("MEMORY_AGENT_ID", "ami")
            self._principal = None
            self._tenant_id = "default"

    def _send_ws_close(self, sock: socket.socket, payload: bytes = b"") -> None:
        """Send a WebSocket Close frame while holding _ws_send_lock."""
        frame = bytearray([0x88, len(payload)]) + payload
        try:
            with self.server._ws_send_lock:
                sock.sendall(bytes(frame))
        except Exception:
            pass

    def _send_ws_close_code(self, sock: socket.socket, code: int, reason: str = "") -> None:
        """Send an RFC 6455 close frame carrying an explicit numeric status code."""
        payload = struct.pack("!H", int(code)) + reason.encode("utf-8")[:123]
        self._send_ws_close(sock, payload)

    def _handle_ws_handshake(self) -> None:
        """RFC 6455 WebSocket Handshake and protocol upgrade."""
        origin = self.headers.get("Origin", "")
        if origin and not _srv()._is_allowed_cors_origin(origin):
            self._error("Cross-origin WebSocket connections rejected", 403)
            return
        if not self._require_auth_ws():
            return
        key = self.headers.get("Sec-WebSocket-Key")
        if not key:
            self._error("Sec-WebSocket-Key required", 400)
            return

        parsed_ws = urlparse(self.path)
        ws_qs = parse_qs(parsed_ws.query)
        ws_batch = ws_qs.get("batch", ["0"])[0].strip().lower() in ("1", "true", "yes")
        since_event_id: int | None = None
        raw_since = ws_qs.get("since_event_id", [None])[0]
        if raw_since is not None:
            try:
                parsed_since = int(raw_since)
                if parsed_since > 0:
                    since_event_id = parsed_since
            except (ValueError, TypeError):
                since_event_id = None

        ws_deflate, ws_server_bits, ws_ext_header = _negotiate_permessage_deflate(
            self.headers.get("Sec-WebSocket-Extensions", "")
        )

        guid = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
        accept = base64.b64encode(hashlib.sha1((key + guid).encode("utf-8")).digest()).decode("utf-8")

        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        # RFC 6455 §4.2.2: when the client offered subprotocols, the server
        # MUST select one and echo it, or the browser fails the handshake.
        # The subprotocol carries the auth token, so this is also the point
        # at which the authenticated channel is established.
        ws_subprotocol = getattr(self, "_ws_subprotocol", None)
        if ws_subprotocol:
            self.send_header("Sec-WebSocket-Protocol", ws_subprotocol)
        if ws_deflate:
            self.send_header("Sec-WebSocket-Extensions", ws_ext_header)
        self.end_headers()
        try:
            self.wfile.flush()
        except Exception:
            pass

        sock = self.connection
        sock.settimeout(None)
        self.close_connection = True

        if isinstance(self.client_address, tuple) and len(self.client_address) >= 2:
            client_id = f"{self.client_address[0]}:{self.client_address[1]}"
        else:
            client_id = f"unix:{id(self.connection)}"
        ws_tenant_id = self._resolve_tenant_id()
        ws_allow_all = False
        if getattr(self, "_principal_id", None) and hasattr(self, "_is_global_rbac_admin"):
            try:
                from infra._lazy_imports import connection_pool, safe_close_db
                _conn = connection_pool.get(str(self.server.db_path), timeout=2.0)
                try:
                    ws_allow_all = bool(self._is_global_rbac_admin(_conn, self._principal_id))
                finally:
                    safe_close_db(_conn)
            except Exception:
                ws_allow_all = False
        logger.info(f"WebSocket connected: {client_id}")
        with self.server._outbox_sync_lock:
            self.server.register_ws_client(
                client_id,
                sock,
                deflate=ws_deflate,
                batch=ws_batch,
                server_bits=ws_server_bits,
                tenant_id=ws_tenant_id,
                allow_all_tenants=ws_allow_all,
            )
            if since_event_id is not None:
                replayed_max = self.server.replay_ws_outbox(
                    sock,
                    since_event_id=since_event_id,
                    batch=ws_batch,
                    tenant_id=ws_tenant_id,
                    allow_all_tenants=ws_allow_all,
                )
                if replayed_max is not None:
                    self.server.set_ws_client_min_live_event_id(client_id, replayed_max)

        frag_chunks: list[bytes] = []
        frag_opcode: int | None = None
        frag_rsv1 = False
        frag_total_len = 0

        try:
            # WebSocket framing loop
            while True:
                header = _recv_exact(sock, 2)
                if len(header) < 2:
                    break

                byte1, byte2 = header[0], header[1]
                fin = (byte1 & 0x80) != 0
                rsv1 = (byte1 & 0x40) != 0
                rsv23 = (byte1 & 0x30) != 0
                opcode = byte1 & 0x0F
                masked = (byte2 & 0x80) != 0
                payload_len = byte2 & 0x7F

                if rsv23:
                    self._send_ws_close(sock, b"\x03\xea")  # Close 1002 protocol error
                    break

                # RFC 6455 §5.5: control frames MUST have FIN=1, RSV1=0, len<=125.
                if opcode in (0x8, 0x9, 0xA):
                    if not fin or rsv1 or payload_len > 125:
                        self._send_ws_close(sock, b"\x03\xea")  # Close 1002
                        break
                elif opcode == 0x0:
                    if frag_opcode is None or rsv1:
                        self._send_ws_close(sock, b"\x03\xea")  # Close 1002
                        break
                elif opcode in (0x1, 0x2):
                    if frag_opcode is not None or (rsv1 and not ws_deflate):
                        self._send_ws_close(sock, b"\x03\xea")  # Close 1002
                        break
                else:
                    self._send_ws_close(sock, b"\x03\xea")  # Close 1002
                    break

                if opcode == 8:  # Close
                    logger.info(f"WebSocket closed by client: {client_id}")
                    self._send_ws_close(sock, b"")
                    break

                if payload_len == 126:
                    ext_len = _recv_exact(sock, 2)
                    if len(ext_len) < 2:
                        break
                    payload_len = int.from_bytes(ext_len, byteorder="big")
                elif payload_len == 127:
                    ext_len = _recv_exact(sock, 8)
                    if len(ext_len) < 8:
                        break
                    payload_len = int.from_bytes(ext_len, byteorder="big")

                if payload_len > _srv()._WS_MAX_PAYLOAD_BYTES or (
                    opcode in (0x0, 0x1, 0x2) and frag_total_len + payload_len > _srv()._WS_MAX_PAYLOAD_BYTES
                ):
                    self._send_ws_close(sock, b"\x03\xf1")  # Close 1009 message too big
                    break

                if masked:
                    masking_key = _recv_exact(sock, 4)
                    if len(masking_key) < 4:
                        break
                else:
                    masking_key = b""

                payload_data = _recv_exact(sock, payload_len)
                if len(payload_data) < payload_len:
                    break

                if masked:
                    payload = bytearray(payload_data[i] ^ masking_key[i % 4] for i in range(len(payload_data)))
                else:
                    payload = bytearray(payload_data)

                if opcode == 9:  # Ping, reply with Pong
                    pong_frame = bytearray([0x8A, len(payload)])
                    with self.server._ws_send_lock:
                        sock.sendall(bytes(pong_frame) + bytes(payload))
                    continue

                if opcode == 10:  # Pong
                    continue

                if not fin:
                    if frag_opcode is None:
                        frag_opcode = opcode
                        frag_rsv1 = rsv1
                    frag_chunks.append(bytes(payload))
                    frag_total_len += len(payload)
                    continue

                if frag_opcode is not None:
                    frag_chunks.append(bytes(payload))
                    full_payload = b"".join(frag_chunks)
                    msg_opcode = frag_opcode
                    msg_rsv1 = frag_rsv1
                    frag_chunks.clear()
                    frag_opcode = None
                    frag_rsv1 = False
                    frag_total_len = 0
                else:
                    full_payload = bytes(payload)
                    msg_opcode = opcode
                    msg_rsv1 = rsv1

                if msg_opcode == 1:  # Text frame
                    if msg_rsv1:
                        try:
                            decomp = zlib.decompressobj(wbits=-15)
                            decompressed = decomp.decompress(
                                full_payload + b"\x00\x00\xff\xff",
                                _srv()._WS_MAX_PAYLOAD_BYTES + 1,
                            )
                            if len(decompressed) > _srv()._WS_MAX_PAYLOAD_BYTES or decomp.unconsumed_tail:
                                self._send_ws_close(sock, b"\x03\xf1")  # Close 1009
                                break
                            tail = decomp.flush()
                            if len(decompressed) + len(tail) > _srv()._WS_MAX_PAYLOAD_BYTES:
                                self._send_ws_close(sock, b"\x03\xf1")  # Close 1009
                                break
                            raw_text_bytes = decompressed + tail
                        except zlib.error as z_exc:
                            logger.warning(f"WebSocket deflate error on {client_id}: {z_exc}")
                            self._send_ws_close(sock, b"\x03\xef")  # Close 1007
                            break
                    else:
                        raw_text_bytes = full_payload

                    try:
                        text = raw_text_bytes.decode("utf-8")
                        req = json.loads(text)
                        action = req.get("action")
                        req_id = req.get("id")
                        if action == "ping":
                            resp: dict[str, Any] = {"event": "pong"}
                            if req_id is not None:
                                resp["id"] = req_id
                            self.server.send_ws_message(sock, json.dumps(resp, separators=(",", ":")))
                        elif action == "search":
                            query = req.get("query", "")
                            limit = req.get("limit", 10)
                            ws_tenant = self._resolve_tenant_id()
                            client = _srv().MemoryClient(db_path=self.server.db_path)
                            res = client.search(query, limit=limit, tenant_id=ws_tenant)

                            # Serialize results
                            results_list = [
                                {
                                    "id": r.id,
                                    "note_id": r.id,
                                    "content": r.content,
                                    "score": r.score,
                                    "tags": r.tags,
                                    "category": r.category,
                                    "created_at": r.created_at,
                                }
                                for r in res.results
                            ]
                            resp = {
                                "event": "search_result",
                                "query": query,
                                "results": results_list,
                            }
                            if req_id is not None:
                                resp["id"] = req_id
                            self.server.send_ws_message(sock, json.dumps(resp, separators=(",", ":")))
                        else:
                            resp = {
                                "event": "error",
                                "error": f"Unknown action: {action}",
                            }
                            if req_id is not None:
                                resp["id"] = req_id
                            self.server.send_ws_message(sock, json.dumps(resp, separators=(",", ":")))
                    except Exception as e:
                        logger.warning(f"Error processing WS text message: {e}")

        except ConnectionResetError:
            pass
        except Exception as e:
            logger.warning(f"WebSocket read error on {client_id}: {e}")
        finally:
            self.server.unregister_ws_client(client_id)
            logger.info(f"WebSocket disconnected: {client_id}")


class WebSocketServerMixin:
    """WebSocket client registry, outbox replay, and broadcast loop."""

    if TYPE_CHECKING:
        _outbox_sync_lock: Any
        _stop_event: Any
        _ws_client_meta: Any
        _ws_clients: Any
        _ws_lock: Any
        _ws_send_lock: Any
        _ws_sock_bits: Any
        _ws_sock_deflate: Any
        db_path: Any

    def register_ws_client(
        self,
        client_id: str,
        sock: socket.socket,
        *,
        deflate: bool = False,
        batch: bool = False,
        server_bits: int = 15,
        tenant_id: str = "default",
        allow_all_tenants: bool = False,
    ) -> None:
        with self._ws_lock:
            self._ws_clients[client_id] = sock
            self._ws_client_meta[client_id] = {
                "deflate": deflate,
                "batch": batch,
                "min_live_event_id": None,
                "tenant_id": str(tenant_id or "default"),
                "allow_all_tenants": bool(allow_all_tenants),
            }
            self._ws_sock_deflate[id(sock)] = deflate
            self._ws_sock_bits[id(sock)] = server_bits

    def set_ws_client_min_live_event_id(self, client_id: str, event_id: int) -> None:
        with self._ws_lock:
            meta = self._ws_client_meta.get(client_id)
            if meta is not None:
                meta["min_live_event_id"] = int(event_id)

    def unregister_ws_client(self, client_id: str) -> None:
        with self._ws_lock:
            sock = self._ws_clients.pop(client_id, None)
            self._ws_client_meta.pop(client_id, None)
            if sock is not None:
                self._ws_sock_deflate.pop(id(sock), None)
                self._ws_sock_bits.pop(id(sock), None)

    @staticmethod
    def _build_outbox_event_data(row: tuple[Any, ...]) -> tuple[int, dict[str, Any]]:
        if len(row) >= 6:
            event_id, event_type, note_id, payload_str, created_at, row_tenant = row[:6]
        else:
            event_id, event_type, note_id, payload_str, created_at = row[:5]
            row_tenant = None
        try:
            payload = json.loads(payload_str)
        except Exception as _wp_exc:
            logger.warning("_build_outbox_event_data: broad except swallowed: %s", _wp_exc)
            payload = payload_str
        tenant_id = row_tenant
        if not tenant_id and isinstance(payload, dict):
            tenant_id = payload.get("tenant_id")
        tenant_id = str(tenant_id or "default")
        return int(event_id), {
            "id": event_id,
            "event_id": event_id,
            "event_type": event_type,
            "type": _srv()._OUTBOX_EVENT_TYPE_MAP.get(event_type, event_type),
            "note_id": note_id,
            "tenant_id": tenant_id,
            "payload": payload,
            "created_at": created_at,
        }

    @staticmethod
    def _event_visible_to_client(event_data: dict[str, Any], meta: dict[str, Any]) -> bool:
        """Strictly scope outbox events to the WS client's bound tenant."""
        if meta.get("allow_all_tenants"):
            return True
        client_tenant = str(meta.get("tenant_id") or "")
        event_tenant = str(event_data.get("tenant_id") or "")
        if not client_tenant or not event_tenant:
            return False
        return client_tenant == event_tenant

    def send_ws_message(self, sock: socket.socket, message: str) -> bool:
        """Thread-safe WebSocket text frame transmission (RFC 7692 deflate-aware)."""
        try:
            raw = message.encode("utf-8")
            with self._ws_lock:
                use_deflate = self._ws_sock_deflate.get(id(sock), False)
                server_bits = self._ws_sock_bits.get(id(sock), 15)

            first_byte = 0x81  # FIN=1, Opcode=1 (Text)
            payload = raw
            if use_deflate and len(raw) >= _srv()._WS_DEFLATE_MIN_BYTES:
                comp = zlib.compressobj(level=5, method=zlib.DEFLATED, wbits=-server_bits)
                compressed = comp.compress(raw) + comp.flush(zlib.Z_SYNC_FLUSH)
                if compressed.endswith(b"\x00\x00\xff\xff"):
                    compressed = compressed[:-4]
                if len(compressed) < len(raw):
                    first_byte = 0xC1  # FIN=1, RSV1=1, Opcode=1
                    payload = compressed

            length = len(payload)
            header = bytearray([first_byte])
            if length <= 125:
                header.append(length)
            elif length <= 65535:
                header.append(126)
                header.extend(length.to_bytes(2, byteorder="big"))
            else:
                header.append(127)
                header.extend(length.to_bytes(8, byteorder="big"))

            with self._ws_send_lock:
                sock.sendall(bytes(header) + payload)
            return True
        except Exception as _wp_exc:
            logger.warning("send_ws_message: broad except swallowed: %s", _wp_exc)
            return False

    def broadcast(self, message: str, *, include_batch_clients: bool = True) -> None:
        """Sends frame message to active WebSocket clients."""
        with self._ws_lock:
            targets = [
                (client_id, sock)
                for client_id, sock in self._ws_clients.items()
                if include_batch_clients or not self._ws_client_meta.get(client_id, {}).get("batch", False)
            ]
        dead_clients = []
        for client_id, sock in targets:
            ok = self.send_ws_message(sock, message)
            if not ok:
                dead_clients.append(client_id)
        if dead_clients:
            with self._ws_lock:
                for c in dead_clients:
                    removed_sock = self._ws_clients.pop(c, None)
                    self._ws_client_meta.pop(c, None)
                    if removed_sock is not None:
                        self._ws_sock_deflate.pop(id(removed_sock), None)

    def _broadcast_batch_clients(self, message: str) -> None:
        """Send a batched outbox message only to clients registered with batch=1."""
        with self._ws_lock:
            targets = [
                (client_id, sock)
                for client_id, sock in self._ws_clients.items()
                if self._ws_client_meta.get(client_id, {}).get("batch", False)
            ]
        dead_clients = []
        for client_id, sock in targets:
            ok = self.send_ws_message(sock, message)
            if not ok:
                dead_clients.append(client_id)
        if dead_clients:
            with self._ws_lock:
                for c in dead_clients:
                    removed_sock = self._ws_clients.pop(c, None)
                    self._ws_client_meta.pop(c, None)
                    if removed_sock is not None:
                        self._ws_sock_deflate.pop(id(removed_sock), None)

    def replay_ws_outbox(
        self,
        sock: socket.socket,
        *,
        since_event_id: int,
        batch: bool,
        tenant_id: str = "default",
        allow_all_tenants: bool = False,
    ) -> int | None:
        """Replay missed memory_events rows after since_event_id on WS connect (tenant-scoped)."""
        if not self.db_path.exists():
            return None
        try:
            conn = sqlite3.connect(str(self.db_path), timeout=2.0)
            try:
                conn.execute("PRAGMA query_only = ON")
                bounds = conn.execute("SELECT MIN(id), MAX(id) FROM memory_events").fetchone()
                if not bounds or bounds[1] is None:
                    if since_event_id > 0:
                        self.send_ws_message(
                            sock,
                            json.dumps({"type": "resync_overflow", "latest_event_id": 0}, separators=(",", ":")),
                        )
                    return 0
                table_min, table_max = int(bounds[0]), int(bounds[1])
                if table_max == since_event_id:
                    return table_max
                if table_max < since_event_id:
                    self.send_ws_message(
                        sock,
                        json.dumps({"type": "resync_overflow", "latest_event_id": table_max}, separators=(",", ":")),
                    )
                    return table_max
                if table_min > since_event_id + 1:
                    self.send_ws_message(
                        sock,
                        json.dumps({"type": "resync_overflow", "latest_event_id": table_max}, separators=(",", ":")),
                    )
                    return table_max
                rows = conn.execute(
                    "SELECT e.id, e.event_type, e.note_id, e.payload, e.created_at, "
                    "COALESCE(NULLIF(json_extract(e.payload, '$.tenant_id'), ''), m.tenant_id, 'default') "
                    "FROM memory_events e "
                    "LEFT JOIN memories m ON m.id = e.note_id "
                    "WHERE e.id > ? ORDER BY e.id ASC LIMIT ?",
                    (since_event_id, _srv()._WS_OUTBOX_REPLAY_CAP + 1),
                ).fetchall()
            finally:
                conn.close()
        except Exception as exc:
            logger.debug("replay_ws_outbox failed: %s", exc)
            return None

        if not rows:
            return table_max
        if len(rows) > _srv()._WS_OUTBOX_REPLAY_CAP:
            latest_id = max(table_max, int(rows[-1][0]))
            self.send_ws_message(
                sock,
                json.dumps({"type": "resync_overflow", "latest_event_id": latest_id}, separators=(",", ":")),
            )
            return latest_id

        built = [self._build_outbox_event_data(r) for r in rows]
        replayed_max = built[-1][0]
        client_meta = {"tenant_id": str(tenant_id or "default"), "allow_all_tenants": bool(allow_all_tenants)}
        visible = [(eid, d) for eid, d in built if self._event_visible_to_client(d, client_meta)]
        if not visible:
            return replayed_max
        if batch:
            self.send_ws_message(
                sock,
                json.dumps(
                    {
                        "type": "events_batch",
                        "events": [d for _, d in visible],
                        "last_event_id": replayed_max,
                    },
                    separators=(",", ":"),
                ),
            )
        else:
            for eid, d in visible:
                self.send_ws_message(
                    sock,
                    json.dumps({"event": "memory_event", "event_id": eid, "data": d}, separators=(",", ":")),
                )
        return replayed_max

    def _outbox_loop(self) -> None:
        """Polls SQLite memory_events outbox via a persistent read-only connection."""
        last_seen_id = 0
        outbox_conn: Optional[sqlite3.Connection] = None

        def _open_conn() -> Optional[sqlite3.Connection]:
            if not self.db_path.exists():
                return None
            conn = sqlite3.connect(str(self.db_path), timeout=2.0)
            conn.execute("PRAGMA query_only = ON")
            return conn

        try:
            outbox_conn = _open_conn()
            if outbox_conn is not None:
                row = outbox_conn.execute("SELECT MAX(id) FROM memory_events").fetchone()
                if row and row[0] is not None:
                    last_seen_id = int(row[0])
        except Exception as e:
            logger.warning(f"Failed to query max event id: {e}")
            if outbox_conn is not None:
                try:
                    outbox_conn.close()
                except Exception:
                    pass
                outbox_conn = None

        try:
            drain_immediately = False
            while not self._stop_event.is_set():
                if not drain_immediately:
                    if self._stop_event.wait(0.2):
                        break
                drain_immediately = False
                try:
                    if not self.db_path.exists():
                        continue
                    if outbox_conn is None:
                        outbox_conn = _open_conn()
                    if outbox_conn is None:
                        continue

                    with self._outbox_sync_lock:
                        rows = outbox_conn.execute(
                            "SELECT e.id, e.event_type, e.note_id, e.payload, e.created_at, "
                            "COALESCE(NULLIF(json_extract(e.payload, '$.tenant_id'), ''), m.tenant_id, 'default') "
                            "FROM memory_events e "
                            "LEFT JOIN memories m ON m.id = e.note_id "
                            "WHERE e.id > ? ORDER BY e.id ASC LIMIT ?",
                            (last_seen_id, _srv()._WS_OUTBOX_REPLAY_CAP),
                        ).fetchall()
                        if not rows:
                            continue

                        drain_immediately = len(rows) == _srv()._WS_OUTBOX_REPLAY_CAP
                        with self._ws_lock:
                            client_snapshot = [
                                (cid, sock, dict(self._ws_client_meta.get(cid, {})))
                                for cid, sock in self._ws_clients.items()
                            ]

                        if not client_snapshot and getattr(self.broadcast, "__func__", None) is _srv().APIServer.broadcast:
                            last_seen_id = int(rows[-1][0])
                            continue

                        built = [self._build_outbox_event_data(r) for r in rows]
                        last_seen_id = built[-1][0]

                        if not client_snapshot:
                            for eid, d in built:
                                msg = json.dumps(
                                    {"event": "memory_event", "event_id": eid, "data": d},
                                    separators=(",", ":"),
                                )
                                self.broadcast(msg)
                            continue

                        batch_clients = [
                            (cid, sock, meta)
                            for cid, sock, meta in client_snapshot
                            if meta.get("batch", False)
                        ]
                        legacy_clients = [
                            (cid, sock, meta)
                            for cid, sock, meta in client_snapshot
                            if not meta.get("batch", False)
                        ]

                        dead_clients: list[str] = []
                        if len(built) > 1 and batch_clients:
                            for cid, sock, meta in batch_clients:
                                min_eid = meta.get("min_live_event_id")
                                filtered = [
                                    (eid, d)
                                    for eid, d in built
                                    if (min_eid is None or eid > min_eid)
                                    and self._event_visible_to_client(d, meta)
                                ]
                                if not filtered:
                                    continue
                                msg = json.dumps(
                                    {
                                        "type": "events_batch",
                                        "events": [d for _, d in filtered],
                                        "last_event_id": filtered[-1][0],
                                    },
                                    separators=(",", ":"),
                                )
                                if not self.send_ws_message(sock, msg):
                                    dead_clients.append(cid)
                        else:
                            for cid, sock, meta in batch_clients:
                                min_eid = meta.get("min_live_event_id")
                                for eid, d in built:
                                    if min_eid is not None and eid <= min_eid:
                                        continue
                                    if not self._event_visible_to_client(d, meta):
                                        continue
                                    msg = json.dumps(
                                        {"event": "memory_event", "event_id": eid, "data": d},
                                        separators=(",", ":"),
                                    )
                                    if not self.send_ws_message(sock, msg):
                                        dead_clients.append(cid)
                                        break

                        for cid, sock, meta in legacy_clients:
                            min_eid = meta.get("min_live_event_id")
                            for eid, d in built:
                                if min_eid is not None and eid <= min_eid:
                                    continue
                                if not self._event_visible_to_client(d, meta):
                                    continue
                                msg = json.dumps(
                                    {"event": "memory_event", "event_id": eid, "data": d},
                                    separators=(",", ":"),
                                )
                                if not self.send_ws_message(sock, msg):
                                    dead_clients.append(cid)
                                    break

                        if dead_clients:
                            with self._ws_lock:
                                for c in dead_clients:
                                    removed_sock = self._ws_clients.pop(c, None)
                                    self._ws_client_meta.pop(c, None)
                                    if removed_sock is not None:
                                        self._ws_sock_deflate.pop(id(removed_sock), None)
                                        self._ws_sock_bits.pop(id(removed_sock), None)
                except sqlite3.Error as e:
                    logger.debug(f"Outbox SQLite error (reconnecting): {e}")
                    if outbox_conn is not None:
                        try:
                            outbox_conn.close()
                        except Exception:
                            pass
                        outbox_conn = None
                except Exception as e:
                    logger.debug(f"Outbox polling error: {e}")
        finally:
            if outbox_conn is not None:
                try:
                    outbox_conn.close()
                except Exception:
                    pass
