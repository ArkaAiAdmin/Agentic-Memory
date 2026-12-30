"""Test WS auth loopback parity with REST."""

import socket
import tempfile
import unittest
from pathlib import Path

from infra.api_server import APIServer
from eval._fixtures import bootstrap_temp_db


class TestWSLoopbackParity(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db_path = Path(self.tmpdir) / "memory.db"
        bootstrap_temp_db(self.db_path)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_ws_loopback_allowed_with_insecure_loopback(self):
        import secrets
        port = 19876
        server = APIServer(
            db_path=str(self.db_path),
            agent_id="test",
            host="127.0.0.1",
            port=port,
            token=secrets.token_urlsafe(32),
            insecure_loopback=True,
        )
        server.start()
        try:
            # Connect via raw socket to send HTTP GET upgrade
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.connect(("127.0.0.1", port))
            handshake = (
                f"GET /ws HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\n"
                f"Upgrade: websocket\r\n"
                f"Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                f"Sec-WebSocket-Version: 13\r\n\r\n"
            )
            sock.sendall(handshake.encode("utf-8"))
            resp = sock.recv(1024).decode("utf-8")
            self.assertIn("101 Switching Protocols", resp)
            sock.close()
        finally:
            server.stop()


if __name__ == "__main__":
    unittest.main()
