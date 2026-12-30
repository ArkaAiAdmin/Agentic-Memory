"""HTTPServer subclasses that avoid blocking reverse-DNS lookups on bind.

Python's stdlib ``http.server.HTTPServer.server_bind()`` calls
``socket.getfqdn()``, which can stall on macOS when resolving loopback
addresses (causing shard timeouts on ``macos-latest`` CI runners).
"""

from __future__ import annotations

import socketserver
from http.server import HTTPServer


class NoFQDNHTTPServer(HTTPServer):
    """HTTPServer subclass skipping ``socket.getfqdn()`` during bind."""

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)


class NoFQDNThreadingHTTPServer(socketserver.ThreadingMixIn, NoFQDNHTTPServer):
    """Threaded HTTPServer subclass skipping ``socket.getfqdn()`` during bind."""

    allow_reuse_address = True
    daemon_threads = True
