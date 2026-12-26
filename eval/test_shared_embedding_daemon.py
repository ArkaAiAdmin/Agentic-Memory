"""Tests for Tier 4 / W16 shared Unix-socket MCP embedding inference daemon proxy."""

from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import numpy as np
import pytest

from infra import embedding_daemon_client as edc
from infra.api_server import APIServer
from infra.db_migrations import run_schema_setup
from infra.embedding_search import EmbeddingSearch, _MockEmbeddingModel, get_embedding_search

REPO_ROOT = Path(__file__).resolve().parent.parent
TEST_TOKEN = "w16_test_token_0123456789abcdef0123456789abcdef"


def _make_short_sock_dir() -> tempfile.TemporaryDirectory[str]:
    """Create a short /tmp directory so AF_UNIX paths stay well below macOS 104-byte limit."""
    return tempfile.TemporaryDirectory(prefix="w16_", dir="/tmp")


def _init_db(db_path: Path) -> None:
    import sqlite3

    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys=ON")
    run_schema_setup(conn)
    conn.close()


@pytest.fixture(autouse=True)
def _reset_daemon_client_state(monkeypatch: pytest.MonkeyPatch) -> None:
    edc.reset_circuit_breaker()
    prev = edc.mark_daemon_server_process(False)
    es = get_embedding_search()
    orig_model = es.model
    orig_np = es.np
    orig_loaded = es._model_loaded
    orig_rev = es._model_revision
    monkeypatch.delenv("MEMORY_EMBEDDING_DAEMON_SERVER", raising=False)
    monkeypatch.delenv("MEMORY_SHARED_EMBEDDING_COOLDOWN_S", raising=False)
    monkeypatch.delenv("MEMORY_SHARED_EMBEDDING_TIMEOUT_MS", raising=False)
    yield
    es.model = orig_model
    es.np = orig_np
    es._model_loaded = orig_loaded
    es._model_revision = orig_rev
    edc.reset_circuit_breaker()
    edc.mark_daemon_server_process(prev)


def _start_api_server(
    db_path: Path,
    sock_path: Path | None,
    *,
    token: str = TEST_TOKEN,
    insecure_loopback: bool = False,
) -> APIServer:
    srv = APIServer(
        db_path=db_path,
        agent_id="ami-test",
        host="127.0.0.1",
        port=0,
        token=token,
        insecure_loopback=insecure_loopback,
        auth_mode="token",
        unix_socket_path=sock_path if sock_path is not None else "",
    )
    srv.start()
    return srv


def test_daemon_client_imports_stdlib_only() -> None:
    """infra.embedding_daemon_client must never eagerly import numpy/httpx/requests/model2vec."""
    code = (
        "import json, sys, infra.embedding_daemon_client; "
        "forbidden = ('numpy', 'httpx', 'requests', 'model2vec', 'torch', 'transformers'); "
        "loaded = [m for m in forbidden if m in sys.modules]; "
        "print(json.dumps({'loaded': loaded}))"
    )
    out = subprocess.check_output(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        text=True,
        timeout=15,
    )
    data = json.loads(out.strip().splitlines()[-1])
    assert data["loaded"] == [], f"Unexpected non-stdlib imports: {data['loaded']}"


def test_is_shared_embedding_daemon_enabled_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    """Opt-in flag respects truthy values, daemon server env/flag, and AF_UNIX presence."""
    monkeypatch.delenv("MEMORY_SHARED_EMBEDDING_DAEMON", raising=False)
    assert edc.is_shared_embedding_daemon_enabled() is False

    for val in ("1", "true", "TRUE", "yes", "on"):
        monkeypatch.setenv("MEMORY_SHARED_EMBEDDING_DAEMON", val)
        assert edc.is_shared_embedding_daemon_enabled() is True

    monkeypatch.setenv("MEMORY_SHARED_EMBEDDING_DAEMON", "0")
    assert edc.is_shared_embedding_daemon_enabled() is False

    monkeypatch.setenv("MEMORY_SHARED_EMBEDDING_DAEMON", "1")
    monkeypatch.setenv("MEMORY_EMBEDDING_DAEMON_SERVER", "1")
    assert edc.is_shared_embedding_daemon_enabled() is False

    monkeypatch.delenv("MEMORY_EMBEDDING_DAEMON_SERVER", raising=False)
    edc.mark_daemon_server_process(True)
    assert edc.is_shared_embedding_daemon_enabled() is False
    edc.mark_daemon_server_process(False)

    with edc.disable_proxy_for_current_thread():
        assert edc.is_shared_embedding_daemon_enabled() is False
    assert edc.is_shared_embedding_daemon_enabled() is True


def test_token_resolution_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Token resolution checks explicit -> env -> db_dir/.api_token -> memory.toml."""
    db_path = tmp_path / "db" / "memory.db"
    db_path.parent.mkdir(parents=True)
    (db_path.parent / ".api_token").write_text("file_token_value\n", encoding="utf-8")

    monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
    monkeypatch.setenv("MEMORY_API_TOKEN", "env_token_value")
    assert edc.resolve_api_token("explicit_tok") == "explicit_tok"
    assert edc.resolve_api_token() == "env_token_value"

    monkeypatch.delenv("MEMORY_API_TOKEN", raising=False)
    assert edc.resolve_api_token() == "file_token_value"

    toml_path = tmp_path / "memory.toml"
    toml_path.write_text('[other]\ntoken = "wrong"\n\n[api]\ntoken = "toml_tok_123"\n', encoding="utf-8")
    assert edc._read_toml_api_token(toml_path) == "toml_tok_123"


def test_unix_socket_permissions_health_and_embed_roundtrip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real APIServer binds 0o600 Unix socket, answers /health, and returns exact vectors."""
    if not hasattr(socket, "AF_UNIX"):
        pytest.skip("AF_UNIX unavailable on this platform")
    with _make_short_sock_dir() as d:
        tmp = Path(d)
        db_path = tmp / "memory.db"
        sock_path = tmp / "kernel.sock"
        _init_db(db_path)

        daemon_es = get_embedding_search()
        daemon_es.model = _MockEmbeddingModel(dim=128)
        daemon_es.model.model_revision = "mock-daemon-rev"
        daemon_es.np = np
        daemon_es._model_loaded = True
        daemon_es._model_revision = "mock-daemon-rev"
        expected = np.asarray(daemon_es.model.encode(["hello unix daemon", "second text"]), dtype=np.float32)

        srv = _start_api_server(db_path, sock_path)
        try:
            mode = stat.S_IMODE(os.lstat(sock_path).st_mode)
            assert mode == 0o600, f"Expected 0o600 socket perms, got {oct(mode)}"

            assert edc.health_check(socket_path=sock_path, token=TEST_TOKEN) is True

            res = edc.embed_texts(
                ["hello unix daemon", "second text"],
                socket_path=sock_path,
                token=TEST_TOKEN,
            )
            assert res is not None
            assert res.rows == 2
            assert res.dim == 128
            assert res.dtype == "float32"
            assert res.model_revision == "mock-daemon-rev"
            actual = np.frombuffer(res.data, dtype=np.float32).reshape(res.rows, res.dim)
            np.testing.assert_allclose(actual, expected, atol=1e-6)

            # Confirm daemon process flag prevents self-proxy even with env enabled.
            monkeypatch.setenv("MEMORY_SHARED_EMBEDDING_DAEMON", "1")
            monkeypatch.setenv("MEMORY_KERNEL_SOCKET", str(sock_path))
            monkeypatch.setenv("MEMORY_API_TOKEN", TEST_TOKEN)
            assert edc.is_daemon_server_process() is True
            assert edc.is_shared_embedding_daemon_enabled() is False

            # Simulate separate client process inside same test: EmbeddingSearch must NOT load local model.
            edc.mark_daemon_server_process(False)
            client_es = EmbeddingSearch()
            assert client_es.model is None
            qvec = client_es._embed_query("hello unix daemon")
            assert qvec is not None
            assert client_es.model is None, "Client loaded local model instead of proxying!"
            assert qvec.shape == (128,)
            np.testing.assert_allclose(qvec, expected[0], atol=1e-6)
            assert client_es._model_revision == "mock-daemon-rev"

            # Verify batch encode() also proxies without loading local model.
            batch = client_es.encode(["hello unix daemon", "second text"])
            assert batch is not None
            assert client_es.model is None
            assert batch.shape == (2, 128)
            np.testing.assert_allclose(batch, expected, atol=1e-6)

            # Verify injected mock model is ALWAYS used instead of proxying.
            local_mock = _MockEmbeddingModel(dim=64)
            client_es.model = local_mock
            client_es.np = np
            local_vec = client_es._embed_query("local mock only query")
            assert local_vec.shape == (64,)
        finally:
            srv.stop()

        assert not sock_path.exists(), "APIServer.stop() should unlink the socket it bound"


def test_cross_process_client_never_loads_local_model() -> None:
    """Real cross-process E2E: client subprocess proxies over AF_UNIX with client.model is None."""
    if not hasattr(socket, "AF_UNIX"):
        pytest.skip("AF_UNIX unavailable on this platform")
    with _make_short_sock_dir() as d:
        tmp = Path(d)
        db_path = tmp / "memory.db"
        sock_path = tmp / "kernel.sock"
        _init_db(db_path)

        daemon_es = get_embedding_search()
        daemon_es.model = _MockEmbeddingModel(dim=128)
        daemon_es.model.model_revision = "mock-crossproc-rev"
        daemon_es.np = np
        daemon_es._model_loaded = True
        daemon_es._model_revision = "mock-crossproc-rev"
        expected = np.asarray(daemon_es.model.encode(["cross process query"]), dtype=np.float32)[0]

        srv = _start_api_server(db_path, sock_path)
        try:
            env = os.environ.copy()
            env["MEMORY_SHARED_EMBEDDING_DAEMON"] = "1"
            env["MEMORY_KERNEL_SOCKET"] = str(sock_path)
            env["MEMORY_API_TOKEN"] = TEST_TOKEN
            env["MEMORY_EMBEDDING_DAEMON_SERVER"] = "0"
            code = (
                "import json, sys\n"
                "from infra.embedding_search import EmbeddingSearch\n"
                "es = EmbeddingSearch()\n"
                "vec = es._embed_query('cross process query')\n"
                "print(json.dumps({\n"
                "    'model_is_none': es.model is None,\n"
                "    'rev': es._model_revision,\n"
                "    'shape': list(vec.shape) if vec is not None else None,\n"
                "    'vec': vec.tolist() if vec is not None else None,\n"
                "    'model2vec_loaded': 'model2vec' in sys.modules,\n"
                "}))\n"
            )
            out = subprocess.check_output(
                [sys.executable, "-c", code],
                cwd=str(REPO_ROOT),
                env=env,
                text=True,
                timeout=30,
            )
            payload = json.loads(out.strip().splitlines()[-1])
            assert payload["model_is_none"] is True
            assert payload["model2vec_loaded"] is False
            assert payload["rev"] == "mock-crossproc-rev"
            assert payload["shape"] == [128]
            np.testing.assert_allclose(np.asarray(payload["vec"], dtype=np.float32), expected, atol=1e-6)
        finally:
            srv.stop()


def test_auth_enforced_and_fail_open_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Missing/wrong Bearer token returns 401 (even with insecure_loopback=True) and client fails open."""
    if not hasattr(socket, "AF_UNIX"):
        pytest.skip("AF_UNIX unavailable on this platform")
    with _make_short_sock_dir() as d:
        tmp = Path(d)
        db_path = tmp / "memory.db"
        sock_path = tmp / "kernel.sock"
        _init_db(db_path)

        srv = _start_api_server(db_path, sock_path, insecure_loopback=True)
        try:
            # Direct HTTP calls without token or with wrong token must return 401.
            for hdrs in ({}, {"Authorization": "Bearer wrong_token"}):
                conn = edc.UnixHTTPConnection(sock_path, timeout=2.0)
                try:
                    body = json.dumps({"texts": ["hi"]}).encode("utf-8")
                    req_hdrs = {"Content-Type": "application/json", "Content-Length": str(len(body)), **hdrs}
                    conn.request("POST", edc.EMBED_ENDPOINT, body=body, headers=req_hdrs)
                    resp = conn.getresponse()
                    resp.read()
                    assert resp.status == 401
                finally:
                    conn.close()

            # Oversized batch rejected with 400.
            conn = edc.UnixHTTPConnection(sock_path, timeout=2.0)
            try:
                body = json.dumps({"texts": ["x"] * 257}).encode("utf-8")
                conn.request(
                    "POST",
                    edc.EMBED_ENDPOINT,
                    body=body,
                    headers={
                        "Content-Type": "application/json",
                        "Content-Length": str(len(body)),
                        "Authorization": f"Bearer {TEST_TOKEN}",
                    },
                )
                resp = conn.getresponse()
                resp.read()
                assert resp.status == 400
            finally:
                conn.close()

            # Client with wrong token fails open seamlessly to local model.
            edc.mark_daemon_server_process(False)
            monkeypatch.setenv("MEMORY_SHARED_EMBEDDING_DAEMON", "1")
            monkeypatch.setenv("MEMORY_KERNEL_SOCKET", str(sock_path))
            monkeypatch.setenv("MEMORY_API_TOKEN", "wrong_token")
            es = EmbeddingSearch()
            vec = es._embed_query("fallback after 401")
            assert vec is not None
            assert es.model is not None, "Expected fail-open local model fallback after 401"
        finally:
            srv.stop()


def test_timeout_and_circuit_breaker_recovery(monkeypatch: pytest.MonkeyPatch) -> None:
    """Timeout fails open cleanly, trips cooldown circuit breaker, and recovers when daemon returns."""
    if not hasattr(socket, "AF_UNIX"):
        pytest.skip("AF_UNIX unavailable on this platform")
    with _make_short_sock_dir() as d:
        tmp = Path(d)
        sock_path = tmp / "slow.sock"
        stop_evt = threading.Event()

        srv_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv_sock.bind(str(sock_path))
        srv_sock.listen(4)
        srv_sock.settimeout(0.1)

        def _stall() -> None:
            while not stop_evt.is_set():
                try:
                    conn, _ = srv_sock.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                time.sleep(0.35)
                try:
                    conn.close()
                except OSError:
                    pass

        t = threading.Thread(target=_stall, daemon=True)
        t.start()
        try:
            monkeypatch.setenv("MEMORY_SHARED_EMBEDDING_COOLDOWN_S", "0.4")
            monkeypatch.setenv("MEMORY_SHARED_EMBEDDING_TIMEOUT_MS", "80")

            t0 = time.monotonic()
            res1 = edc.embed_texts(["slow"], socket_path=sock_path, token=TEST_TOKEN)
            dt1 = time.monotonic() - t0
            assert res1 is None
            assert dt1 >= 0.05

            # Second call hits open circuit breaker immediately without waiting 80ms.
            t1 = time.monotonic()
            res2 = edc.embed_texts(["slow"], socket_path=sock_path, token=TEST_TOKEN)
            dt2 = time.monotonic() - t1
            assert res2 is None
            assert dt2 < 0.03, f"Expected fast circuit-open return, took {dt2:.3f}s"
        finally:
            stop_evt.set()
            srv_sock.close()
            t.join(timeout=2.0)

        sock_path.unlink(missing_ok=True)
        # Wait past cooldown and bring up a healthy daemon -> recovers automatically.
        time.sleep(0.45)
        db_path = tmp / "memory.db"
        _init_db(db_path)
        daemon_es = get_embedding_search()
        daemon_es.model = _MockEmbeddingModel(dim=128)
        daemon_es.np = np
        daemon_es._model_loaded = True
        srv = _start_api_server(db_path, sock_path)
        try:
            edc.mark_daemon_server_process(False)
            res3 = edc.embed_texts(["recovered"], socket_path=sock_path, token=TEST_TOKEN)
            assert res3 is not None
            assert res3.rows == 1 and res3.dim == 128
        finally:
            srv.stop()


def test_missing_socket_fails_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """Missing socket returns None quickly and EmbeddingSearch falls back locally."""
    with _make_short_sock_dir() as d:
        missing = Path(d) / "does_not_exist.sock"
        monkeypatch.setenv("MEMORY_SHARED_EMBEDDING_DAEMON", "1")
        monkeypatch.setenv("MEMORY_KERNEL_SOCKET", str(missing))
        monkeypatch.setenv("MEMORY_API_TOKEN", TEST_TOKEN)

        assert edc.health_check(socket_path=missing, token=TEST_TOKEN) is False
        assert edc.embed_texts(["hi"], socket_path=missing, token=TEST_TOKEN) is None

        es = EmbeddingSearch()
        vec = es._embed_query("missing socket fallback")
        assert vec is not None
        assert es.model is not None


def test_stale_socket_cleaned_and_regular_file_or_live_socket_preserved() -> None:
    """Stale socket is unlinked; regular files, symlinks, and live sockets are never clobbered."""
    if not hasattr(socket, "AF_UNIX"):
        pytest.skip("AF_UNIX unavailable on this platform")
    with _make_short_sock_dir() as d:
        tmp = Path(d)
        db_path = tmp / "memory.db"
        _init_db(db_path)

        # 1. Regular file must NOT be unlinked.
        reg_file = tmp / "regular.sock"
        reg_file.write_text("do not touch", encoding="utf-8")
        srv1 = _start_api_server(db_path, reg_file)
        try:
            assert reg_file.exists()
            assert reg_file.read_text(encoding="utf-8") == "do not touch"
            assert srv1._unix_server is None
        finally:
            srv1.stop()
        assert reg_file.exists()

        # 2. Symlink must NOT be unlinked.
        link_file = tmp / "sym.sock"
        link_file.symlink_to(reg_file)
        srv2 = _start_api_server(db_path, link_file)
        try:
            assert link_file.is_symlink()
            assert srv2._unix_server is None
        finally:
            srv2.stop()
        assert link_file.is_symlink()

        # 3. Stale socket (bound then closed without unlink) IS cleaned and reused.
        stale_sock = tmp / "stale.sock"
        raw = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        raw.bind(str(stale_sock))
        raw.close()
        assert stale_sock.exists()

        srv3 = _start_api_server(db_path, stale_sock)
        try:
            assert srv3._unix_server is not None
            assert edc.health_check(socket_path=stale_sock, token=TEST_TOKEN) is True

            # 4. Second APIServer targeting the live socket skips binding without clobbering owner.
            srv4 = _start_api_server(db_path, stale_sock)
            try:
                assert srv4._unix_server is None
                assert edc.health_check(socket_path=stale_sock, token=TEST_TOKEN) is True
            finally:
                srv4.stop()
            assert stale_sock.exists()
            assert edc.health_check(socket_path=stale_sock, token=TEST_TOKEN) is True
        finally:
            srv3.stop()
        assert not stale_sock.exists()


def test_internal_embed_rejects_invalid_payloads() -> None:
    """POST /api/v1/internal/embed validates JSON, non-empty string list, and size limits."""
    if not hasattr(socket, "AF_UNIX"):
        pytest.skip("AF_UNIX unavailable on this platform")
    with _make_short_sock_dir() as d:
        tmp = Path(d)
        db_path = tmp / "memory.db"
        sock_path = tmp / "validate.sock"
        _init_db(db_path)

        srv = _start_api_server(db_path, sock_path)
        try:
            cases = [
                (b"not-json", 400),
                (json.dumps([]).encode("utf-8"), 400),
                (json.dumps({"texts": []}).encode("utf-8"), 400),
                (json.dumps({"texts": [123]}).encode("utf-8"), 400),
                (json.dumps({"texts": ["a" * 512_001]}).encode("utf-8"), 413),
            ]
            for body, expected_status in cases:
                conn = edc.UnixHTTPConnection(sock_path, timeout=0.5)
                try:
                    conn.request(
                        "POST",
                        edc.EMBED_ENDPOINT,
                        body=body,
                        headers={
                            "Content-Type": "application/json",
                            "Content-Length": str(len(body)),
                            "Authorization": f"Bearer {TEST_TOKEN}",
                        },
                    )
                    resp = conn.getresponse()
                    resp.read()
                    assert resp.status == expected_status, (
                        f"Payload {body[:40]!r} got {resp.status}, expected {expected_status}"
                    )
                finally:
                    conn.close()
        finally:
            srv.stop()


def test_search_via_index_without_loading_local_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """EmbeddingSearch.search() queries the local usearch index with client.model is None."""
    if not hasattr(socket, "AF_UNIX"):
        pytest.skip("AF_UNIX unavailable on this platform")
    import sqlite3
    from datetime import datetime, timezone

    import rebuild_vec_index

    with _make_short_sock_dir() as d:
        tmp = Path(d)
        db_path = tmp / "memory.db"
        sock_path = tmp / "search.sock"
        _init_db(db_path)

        now = datetime.now(timezone.utc).isoformat()
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "INSERT INTO memories (id, content, source_file, tags, created_at, updated_at, observed_at, pinned) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 0)",
            ("lessons/unix-daemon", "shared unix socket embedding daemon architecture", "memory/unix-daemon.md", json.dumps(["perf"]), now, now, now),
        )
        conn.commit()
        conn.close()

        daemon_es = get_embedding_search()
        daemon_es.model = _MockEmbeddingModel(dim=128)
        daemon_es.model.model_revision = "mock-index-rev"
        daemon_es.np = np
        daemon_es._model_loaded = True
        daemon_es._model_revision = "mock-index-rev"

        stats = rebuild_vec_index.rebuild_vec_index(db_path, force=True, allow_mock=True)
        assert stats.get("n_indexed", 0) >= 1

        srv = _start_api_server(db_path, sock_path)
        try:
            edc.mark_daemon_server_process(False)
            monkeypatch.setenv("MEMORY_SHARED_EMBEDDING_DAEMON", "1")
            monkeypatch.setenv("MEMORY_KERNEL_SOCKET", str(sock_path))
            monkeypatch.setenv("MEMORY_API_TOKEN", TEST_TOKEN)

            client_es = EmbeddingSearch()
            assert client_es.model is None
            results = client_es.search("shared unix socket embedding daemon architecture", db_path, limit=5)
            assert isinstance(results, list) and len(results) >= 1
            assert results[0]["id"] == "lessons/unix-daemon"
            assert client_es.model is None, "search() loaded local model instead of proxying!"
            assert client_es._model_revision == "mock-index-rev"
        finally:
            srv.stop()

