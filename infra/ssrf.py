"""Shared SSRF guard utilities for agentic-memory (OWASP A10-001).

Extracted from multi_modal.py so authlib_sso.py, alert.py, and any future
outbound-request path can validate URLs and hosts before fetching.
"""

from __future__ import annotations

import http.client
import io
import ipaddress
import socket
import ssl
import urllib.error
import urllib.request
from urllib.parse import urljoin, urlparse


class SSRFBlocked(ValueError):
    """Raised when an outbound URL, IP, or redirect hop violates SSRF policy."""


# Ranges that must never be fetched (metadata services, internal networks).
_BLOCKED_NETWORKS = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("198.18.0.0/15"),
    ipaddress.ip_network("240.0.0.0/4"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("::ffff:0:0/96"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)

_LOOPBACK_IPS = frozenset({"127.0.0.1", "::1"})
_MAX_REDIRECTS = 5


def _try_parse_obfuscated_ipv4(hostname: str) -> str | None:
    """Normalize hex/octal/decimal IPv4 literals like 0x7f000001 or 2130706433."""
    if not hostname or ":" in hostname:
        return None
    try:
        packed = socket.inet_aton(hostname)
        return socket.inet_ntoa(packed)
    except OSError:
        return None


def _resolve_ip(hostname: str) -> list[str]:
    """Resolve a hostname to its IP addresses via socket.getaddrinfo."""
    ips: list[str] = []
    # Normalize literal obfuscated IPv4 encodings first so they cannot slip past mocks/resolvers.
    obfuscated = _try_parse_obfuscated_ipv4(hostname)
    if obfuscated is not None:
        ips.append(obfuscated)
    try:
        infos = socket.getaddrinfo(hostname, None)
    except socket.gaierror as exc:
        if ips:
            return ips
        raise SSRFBlocked(f"SSRF guard: could not resolve host {hostname!r}: {exc}") from exc
    for info in infos:
        addr = str(info[4][0])
        if "%" in addr:  # strip IPv6 scope id
            addr = addr.split("%", 1)[0]
        if addr not in ips:
            ips.append(addr)
    if not ips:
        raise SSRFBlocked(f"SSRF guard: no addresses resolved for {hostname!r}")
    return ips


def _ssrf_block_private(ip: str) -> None:
    """Reject loopback, link-local, private, reserved, metadata, and IPv4-mapped addresses."""
    if ip == "169.254.169.254":
        raise SSRFBlocked("SSRF guard: cloud metadata endpoint 169.254.169.254 is blocked")
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError as exc:
        raise SSRFBlocked(f"SSRF guard: invalid resolved IP {ip!r}") from exc
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        raise SSRFBlocked(f"SSRF guard: blocked IPv4-mapped IPv6 address {ip}")
    if (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_reserved
        or addr.is_multicast
        or addr.is_unspecified
    ):
        raise SSRFBlocked(f"SSRF guard: blocked address {ip} (private/loopback/link-local/reserved)")
    for net in _BLOCKED_NETWORKS:
        if addr in net:
            raise SSRFBlocked(f"SSRF guard: blocked network address {ip} ({net})")


def _ssrf_resolve_and_validate_host(
    hostname: str,
    allowed_hosts: frozenset[str] | None = None,
    allow_local: bool = False,
) -> list[str]:
    """Check allowlist (when set), resolve DNS, validate every IP, and return pinned IPs."""
    if not hostname:
        raise SSRFBlocked("SSRF guard: missing host")
    norm_host = hostname.strip().lower().rstrip(".")
    if not norm_host:
        raise SSRFBlocked("SSRF guard: missing host")
    if allowed_hosts:
        norm_allowed = {h.strip().lower().rstrip(".") for h in allowed_hosts if h}
        if norm_host not in norm_allowed:
            raise SSRFBlocked(f"SSRF guard: host {hostname!r} not in allowlist {sorted(norm_allowed)}")

    ips = _resolve_ip(norm_host)
    for ip in ips:
        if allow_local and norm_host in ("localhost", "127.0.0.1", "::1") and ip in _LOOPBACK_IPS:
            continue
        _ssrf_block_private(ip)
    return ips


def _ssrf_validate_host(
    hostname: str,
    allowed_hosts: frozenset[str] | None = None,
    allow_local: bool = False,
) -> None:
    """Validate a host: optional allowlist, then resolve + reject private IPs."""
    _ssrf_resolve_and_validate_host(hostname, allowed_hosts=allowed_hosts, allow_local=allow_local)


def _ssrf_resolve_and_validate_url(
    target_url: str,
    allowed_hosts: frozenset[str] | None = None,
    allow_local: bool = False,
) -> list[str]:
    """Validate scheme + host + resolved IPs of a URL and return validated IPs."""
    if not isinstance(target_url, str) or not target_url.strip():
        raise SSRFBlocked("SSRF guard: empty URL")
    if any(ch in target_url for ch in ("\x00", "\r", "\n")):
        raise SSRFBlocked("SSRF guard: control character in URL")
    parsed = urlparse(target_url)
    if parsed.scheme.lower() not in ("http", "https"):
        raise SSRFBlocked(f"SSRF guard: only http/https allowed, got {parsed.scheme!r}")
    if parsed.username is not None or parsed.password is not None:
        raise SSRFBlocked("SSRF guard: URL userinfo is not allowed")
    if not parsed.hostname:
        raise SSRFBlocked("SSRF guard: URL has no host")
    return _ssrf_resolve_and_validate_host(
        parsed.hostname,
        allowed_hosts=allowed_hosts,
        allow_local=allow_local,
    )


def _ssrf_validate_url(
    target_url: str,
    allowed_hosts: frozenset[str] | None = None,
    allow_local: bool = False,
) -> None:
    """Validate scheme + host of a URL before fetching (and on each redirect)."""
    _ssrf_resolve_and_validate_url(target_url, allowed_hosts=allowed_hosts, allow_local=allow_local)


validate_outbound_url = _ssrf_validate_url


def validate_redirect_url(url: str, *, allowed_hosts: frozenset[str]) -> str:
    """Validate a user-supplied redirect URL (checkout success/cancel).

    Requires https, rejects protocol-relative (//evil.com), userinfo, control
    chars, and off-allowlist hostnames.
    """
    if not isinstance(url, str):
        raise SSRFBlocked("Invalid redirect URL")
    cleaned = url.strip()
    if not cleaned:
        raise SSRFBlocked("Redirect URL is empty")
    if any(ch in cleaned for ch in ("\x00", "\r", "\n", "\\", " ", "\t")):
        raise SSRFBlocked("Redirect URL contains disallowed characters")
    if cleaned.startswith("//"):
        raise SSRFBlocked("Protocol-relative redirect URL is forbidden")
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() != "https":
        raise SSRFBlocked(f"Redirect URL must use https, got {parsed.scheme!r}")
    if parsed.username is not None or parsed.password is not None:
        raise SSRFBlocked("Redirect URL must not contain userinfo")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise SSRFBlocked("Redirect URL has no host")
    norm_allowed = {h.strip().lower().rstrip(".") for h in allowed_hosts if h}
    if host not in norm_allowed:
        raise SSRFBlocked(f"Redirect host {host!r} is not in allowlist")
    return cleaned


class _SSRFRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Re-validate the host on every redirect hop before following it."""

    def __init__(
        self,
        allowed_hosts: frozenset[str] | None = None,
        allow_local: bool = False,
    ) -> None:
        super().__init__()
        self._allowed_hosts = allowed_hosts
        self._allow_local = allow_local

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urljoin(req.full_url, newurl)
        _ssrf_validate_url(resolved, allowed_hosts=self._allowed_hosts, allow_local=self._allow_local)
        return super().redirect_request(req, fp, code, msg, headers, resolved)


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection that dials a pre-validated IP literal (prevents DNS rebinding)."""

    def __init__(self, pinned_ip: str, port: int, timeout: float = 10.0) -> None:
        super().__init__(pinned_ip, port=port, timeout=timeout)
        self._pinned_ip = pinned_ip

    def connect(self) -> None:
        self.sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection that dials a pre-validated IP while verifying TLS for the hostname."""

    def __init__(
        self,
        pinned_ip: str,
        server_hostname: str,
        port: int,
        timeout: float = 10.0,
        context: ssl.SSLContext | None = None,
    ) -> None:
        self._ssl_ctx = context or ssl.create_default_context()
        super().__init__(pinned_ip, port=port, timeout=timeout, context=self._ssl_ctx)
        self._pinned_ip = pinned_ip
        self._server_hostname = server_hostname

    def connect(self) -> None:
        raw_sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        try:
            self.sock = self._ssl_ctx.wrap_socket(raw_sock, server_hostname=self._server_hostname)
        except Exception:
            raw_sock.close()
            raise


class _SSRFSafeResponse:
    """Minimal urllib-compatible response wrapper with optional max_bytes cap."""

    def __init__(
        self,
        status: int,
        reason: str,
        headers: http.client.HTTPMessage,
        body: bytes,
        url: str,
    ) -> None:
        self.status = status
        self.code = status
        self.reason = reason
        self.headers = headers
        self._body = body
        self._url = url
        self._pos = 0
        self.closed = False

    def read(self, amt: int | None = None) -> bytes:
        if amt is None or amt < 0:
            data = self._body[self._pos:]
            self._pos = len(self._body)
            return data
        data = self._body[self._pos:self._pos + amt]
        self._pos += len(data)
        return data

    def geturl(self) -> str:
        return self._url

    def getcode(self) -> int:
        return self.status

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> "_SSRFSafeResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


def _read_capped(resp: http.client.HTTPResponse, max_bytes: int | None) -> bytes:
    if max_bytes is None:
        return resp.read()
    if max_bytes < 0:
        return b""
    chunks: list[bytes] = []
    remaining = max_bytes
    while remaining > 0:
        chunk = resp.read(min(remaining, 65536))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def ssrf_safe_urlopen(
    req: str | urllib.request.Request,
    *,
    timeout: float = 10.0,
    allowed_hosts: frozenset[str] | None = None,
    allow_local: bool = False,
    max_bytes: int | None = None,
    max_redirects: int = _MAX_REDIRECTS,
) -> _SSRFSafeResponse:
    """Open an HTTP(S) URL with pinned IP dialing and per-hop redirect validation.

    Never reads HTTP_PROXY/HTTPS_PROXY environment variables, never connects to
    blocked internal/metadata/IPv4-mapped IPs, and raises ``SSRFBlocked`` if the
    initial URL or any redirect hop fails validation.
    """
    if isinstance(req, str):
        url = req
        method = "GET"
        body: bytes | None = None
        headers: dict[str, str] = {}
    else:
        url = req.full_url
        method = req.get_method()
        body = req.data if isinstance(req.data, (bytes, bytearray)) or req.data is None else bytes(req.data)
        headers = {k: v for k, v in req.header_items()}

    current_url = url
    current_method = method
    current_body = body
    current_headers = dict(headers)

    pinned_ips: list[str] | None = None
    for _hop in range(max_redirects + 1):
        if pinned_ips is None:
            pinned_ips = _ssrf_resolve_and_validate_url(
                current_url,
                allowed_hosts=allowed_hosts,
                allow_local=allow_local,
            )
        parsed = urlparse(current_url)
        scheme = parsed.scheme.lower()
        hostname = (parsed.hostname or "").strip()
        port = parsed.port or (443 if scheme == "https" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        # Set Host header explicitly when dialing a pinned IP literal.
        req_headers = {k: v for k, v in current_headers.items() if k.lower() != "host"}
        default_port = 443 if scheme == "https" else 80
        host_header = hostname if port == default_port else f"{hostname}:{port}"
        if ":" in hostname and not hostname.startswith("["):
            host_header = f"[{hostname}]" if port == default_port else f"[{hostname}]:{port}"
        req_headers["Host"] = host_header

        pinned_ip = pinned_ips[0]
        if scheme == "https":
            conn: http.client.HTTPConnection = _PinnedHTTPSConnection(
                pinned_ip, hostname, port=port, timeout=timeout,
            )
        else:
            conn = _PinnedHTTPConnection(pinned_ip, port=port, timeout=timeout)

        try:
            conn.request(current_method, path, body=current_body, headers=req_headers)
            resp = conn.getresponse()
            status = resp.status
            reason = resp.reason
            resp_headers = resp.headers

            if status in (301, 302, 303, 307, 308):
                if _hop >= max_redirects:
                    raise SSRFBlocked(f"SSRF guard: exceeded maximum redirects ({max_redirects})")
                location = resp_headers.get("Location")
                if not location:
                    raise SSRFBlocked(f"SSRF guard: redirect response ({status}) missing Location header")
                next_url = urljoin(current_url, location)
                # Validate next hop immediately and reuse its pinned IPs.
                next_ips = _ssrf_resolve_and_validate_url(
                    next_url,
                    allowed_hosts=allowed_hosts,
                    allow_local=allow_local,
                )
                next_parsed = urlparse(next_url)
                next_scheme = next_parsed.scheme.lower()
                next_hostname = (next_parsed.hostname or "").strip().lower()
                next_port = next_parsed.port or (443 if next_scheme == "https" else 80)
                if (next_scheme, next_hostname, next_port) != (scheme, hostname.lower(), port):
                    current_headers = {
                        k: v for k, v in current_headers.items()
                        if k.lower() not in ("authorization", "proxy-authorization", "cookie")
                    }
                if status in (301, 302, 303) and current_method not in ("GET", "HEAD"):
                    current_method = "GET"
                    current_body = None
                    current_headers = {
                        k: v for k, v in current_headers.items()
                        if k.lower() not in ("content-length", "content-type")
                    }
                current_url = next_url
                pinned_ips = next_ips
                continue

            data = _read_capped(resp, max_bytes)
            if status >= 400:
                raise urllib.error.HTTPError(
                    current_url,
                    status,
                    reason,
                    resp_headers,
                    io.BytesIO(data),
                )
            return _SSRFSafeResponse(status, reason, resp_headers, data, current_url)
        finally:
            try:
                conn.close()
            except Exception:
                pass

    raise SSRFBlocked(f"SSRF guard: exceeded maximum redirects ({max_redirects})")


_opener = urllib.request.build_opener(_SSRFRedirectHandler())
