"""Tests for Tier 4 / W16 shared Unix-socket MCP embedding inference daemon proxy."""

from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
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


_TEMPLATE_DB_LOCK = threading.Lock()
_TEMPLATE_DB_PATH: Path | None = None
_TEMPLATE_DB_DIR: tempfile.TemporaryDirectory[str] | None = None


def _build_template_db(tpl_path: Path) -> Path:
    """Create a cleanly checkpointed rollback-journal template DB once."""
    tpl_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(tpl_path))
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        run_schema_setup(conn)
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.commit()
    finally:
        conn.close()
    for suffix in ("-wal", "-shm"):
        Path(f"{tpl_path}{suffix}").unlink(missing_ok=True)
    return tpl_path


def _get_template_db() -> Path:
    """Return the module-cached pre-migrated template SQLite DB path."""
    global _TEMPLATE_DB_PATH, _TEMPLATE_DB_DIR
    if _TEMPLATE_DB_PATH is not None and _TEMPLATE_DB_PATH.exists():
        return _TEMPLATE_DB_PATH
    with _TEMPLATE_DB_LOCK:
        if _TEMPLATE_DB_PATH is not None and _TEMPLATE_DB_PATH.exists():
            return _TEMPLATE_DB_PATH
        if _TEMPLATE_DB_DIR is None:
            _TEMPLATE_DB_DIR = tempfile.TemporaryDirectory(prefix="w16_tpl_")
        tpl_path = Path(_TEMPLATE_DB_DIR.name) / "template.db"
        _build_template_db(tpl_path)
        _TEMPLATE_DB_PATH = tpl_path
        return tpl_path


@pytest.fixture(scope="module", autouse=True)
def _module_template_db(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """Build a module-scoped pre-migrated template DB once and clean it up on exit."""
    global _TEMPLATE_DB_PATH
    tpl_dir = tmp_path_factory.mktemp("w16_tpl")
    tpl_path = _build_template_db(tpl_dir / "template.db")
    with _TEMPLATE_DB_LOCK:
        prev = _TEMPLATE_DB_PATH
        _TEMPLATE_DB_PATH = tpl_path
    try:
        yield tpl_path
    finally:
        with _TEMPLATE_DB_LOCK:
            _TEMPLATE_DB_PATH = prev


def _init_db(db_path: Path) -> None:
    """Clone the pre-migrated template SQLite DB into *db_path* (cleanly, no WAL/SHM)."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("-wal", "-shm"):
        Path(f"{db_path}{suffix}").unlink(missing_ok=True)
    shutil.copyfile(_get_template_db(), db_path)


@pytest.fixture(autouse=True)
def _reset_daemon_client_state(monkeypatch: pytest.MonkeyPatch) -> None:
    edc.reset_circuit_breaker()
    prev = edc.mark_daemon_server_process(False)
    es = get_embedding_search()
    orig_model = es.model
    orig_np = es.np
    orig_loaded = es._model_loaded
    orig_rev = es._model_revision
    orig_mid = getattr(es, "_model_id", None)
    orig_is_mock = getattr(es, "_is_mock_model", None)
    monkeypatch.delenv("MEMORY_EMBEDDING_DAEMON_SERVER", raising=False)
    monkeypatch.delenv("MEMORY_SHARED_EMBEDDING_COOLDOWN_S", raising=False)
    monkeypatch.delenv("MEMORY_SHARED_EMBEDDING_TIMEOUT_MS", raising=False)
    monkeypatch.delenv("MEMORY_SHARED_EMBEDDING_READ_TIMEOUT_MS", raising=False)
    yield
    es.model = orig_model
    es.np = orig_np
    es._model_loaded = orig_loaded
    es._model_revision = orig_rev
    es._model_id = orig_mid
    es._is_mock_model = orig_is_mock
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
            monkeypatch.setattr(edc, "is_daemon_server_process", lambda: False)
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
            monkeypatch.setattr(edc, "is_daemon_server_process", lambda: False)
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
        accept_count = 0
        accept_lock = threading.Lock()

        def _stall() -> None:
            nonlocal accept_count
            while not stop_evt.is_set():
                try:
                    conn, _ = srv_sock.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                with accept_lock:
                    accept_count += 1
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
            monkeypatch.setenv("MEMORY_SHARED_EMBEDDING_READ_TIMEOUT_MS", "80")

            t0 = time.monotonic()
            res1 = edc.embed_texts(["slow"], socket_path=sock_path, token=TEST_TOKEN)
            dt1 = time.monotonic() - t0
            assert res1 is None
            assert dt1 >= 0.05
            with accept_lock:
                accepts_after_first = accept_count
            assert accepts_after_first == 1

            # Second call hits open circuit breaker without touching the stall socket.
            t1 = time.monotonic()
            res2 = edc.embed_texts(["slow"], socket_path=sock_path, token=TEST_TOKEN)
            dt2 = time.monotonic() - t1
            assert res2 is None
            with accept_lock:
                assert accept_count == accepts_after_first
            assert dt2 < 0.1, f"Expected fast circuit-open return, took {dt2:.3f}s"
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
            monkeypatch.setattr(edc, "is_daemon_server_process", lambda: False)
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
            monkeypatch.setattr(edc, "is_daemon_server_process", lambda: False)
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


# ---------------------------------------------------------------------------
# W16 R1 review regression tests (P0 / P1 / P2 / NIT)
# ---------------------------------------------------------------------------


def test_p0_af_unix_bound_client_path_cannot_spoof_loopback_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Binding an AF_UNIX client socket to '127.0.0.1' must NEVER bypass Bearer auth."""
    if not hasattr(socket, "AF_UNIX"):
        pytest.skip("AF_UNIX unavailable on this platform")
    from infra import api_server as api_srv_mod

    # _is_loopback("unix") must short-circuit without calling socket.getaddrinfo.
    def _fail_getaddrinfo(*_a, **_kw):
        raise AssertionError("socket.getaddrinfo must not be called for 'unix' sentinel")

    monkeypatch.setattr(socket, "getaddrinfo", _fail_getaddrinfo)
    assert api_srv_mod._is_loopback("unix") is False
    assert api_srv_mod._is_loopback("") is False
    assert api_srv_mod._is_loopback("127.0.0.1") is True

    with _make_short_sock_dir() as d:
        tmp = Path(d)
        db_path = tmp / "memory.db"
        sock_path = tmp / "kernel.sock"
        _init_db(db_path)

        srv = _start_api_server(db_path, sock_path, insecure_loopback=True)
        orig_cwd = os.getcwd()
        try:
            os.chdir(tmp)
            for spoof_name in ("127.0.0.1", "localhost"):
                # HTTP POST without token must return 401.
                cli_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    cli_sock.settimeout(2.0)
                    cli_sock.bind(spoof_name)
                    cli_sock.connect(str(sock_path))
                    body = json.dumps({"texts": ["hi"]}).encode("utf-8")
                    req = (
                        f"POST {edc.EMBED_ENDPOINT} HTTP/1.1\r\n"
                        f"Host: localhost\r\n"
                        f"Content-Type: application/json\r\n"
                        f"Content-Length: {len(body)}\r\n"
                        f"Connection: close\r\n\r\n"
                    ).encode("ascii") + body
                    cli_sock.sendall(req)
                    raw = cli_sock.recv(4096)
                    assert b"401" in raw.splitlines()[0], f"Spoofed {spoof_name!r} bypassed HTTP auth: {raw!r}"
                finally:
                    cli_sock.close()
                    Path(spoof_name).unlink(missing_ok=True)

                # WebSocket upgrade without token must return 401.
                ws_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    ws_sock.settimeout(2.0)
                    ws_sock.bind(spoof_name)
                    ws_sock.connect(str(sock_path))
                    ws_req = (
                        "GET /ws HTTP/1.1\r\n"
                        "Host: localhost\r\n"
                        "Upgrade: websocket\r\n"
                        "Connection: Upgrade\r\n"
                        "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                        "Sec-WebSocket-Version: 13\r\n\r\n"
                    ).encode("ascii")
                    ws_sock.sendall(ws_req)
                    raw = ws_sock.recv(4096)
                    assert b"401" in raw.splitlines()[0], f"Spoofed {spoof_name!r} bypassed WS auth: {raw!r}"
                finally:
                    ws_sock.close()
                    Path(spoof_name).unlink(missing_ok=True)
        finally:
            os.chdir(orig_cwd)
            srv.stop()


def test_p1_internal_embed_rejects_tcp_with_403() -> None:
    """TCP callers must receive 403 on POST /api/v1/internal/embed even with valid Bearer token."""
    import http.client

    with _make_short_sock_dir() as d:
        tmp = Path(d)
        db_path = tmp / "memory.db"
        sock_path = tmp / "kernel.sock"
        _init_db(db_path)

        srv = _start_api_server(db_path, sock_path)
        try:
            body = json.dumps({"texts": ["remote attempt"]}).encode("utf-8")
            # Unauthenticated TCP -> 401
            conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=2.0)
            try:
                conn.request(
                    "POST",
                    edc.EMBED_ENDPOINT,
                    body=body,
                    headers={"Content-Type": "application/json", "Content-Length": str(len(body))},
                )
                resp = conn.getresponse()
                resp.read()
                assert resp.status == 401
            finally:
                conn.close()

            # Authenticated TCP -> 403
            conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=2.0)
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
                assert resp.status == 403
            finally:
                conn.close()
        finally:
            srv.stop()


def test_p1_client_rejects_symlink_and_regular_file_before_sending_token() -> None:
    """Client validates lstat(S_ISSOCK & uid) before connecting or transmitting Bearer token."""
    if not hasattr(socket, "AF_UNIX"):
        pytest.skip("AF_UNIX unavailable on this platform")
    with _make_short_sock_dir() as d:
        tmp = Path(d)
        real_sock = tmp / "real.sock"
        sym_sock = tmp / "sym.sock"
        reg_file = tmp / "reg.sock"
        reg_file.write_text("not a socket", encoding="utf-8")

        received: list[bytes] = []
        stop_evt = threading.Event()
        srv_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv_sock.bind(str(real_sock))
        srv_sock.listen(2)
        srv_sock.settimeout(0.1)

        def _capture() -> None:
            while not stop_evt.is_set():
                try:
                    c, _ = srv_sock.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                received.append(c.recv(4096))
                c.close()

        t = threading.Thread(target=_capture, daemon=True)
        t.start()
        try:
            sym_sock.symlink_to(real_sock)
            assert edc.health_check(socket_path=sym_sock, token="secret_tok") is False
            assert edc.embed_texts(["x"], socket_path=sym_sock, token="secret_tok") is None
            assert edc.health_check(socket_path=reg_file, token="secret_tok") is False
            assert edc.embed_texts(["x"], socket_path=reg_file, token="secret_tok") is None
            assert received == [], f"Client transmitted data over symlink: {received!r}"
        finally:
            stop_evt.set()
            srv_sock.close()
            t.join(timeout=2.0)


def test_p1_client_bounded_read_and_protocol_validation() -> None:
    """Client rejects oversized responses, dim>16384, bad b64 length, and NaN/Inf vectors."""
    import base64

    if not hasattr(socket, "AF_UNIX"):
        pytest.skip("AF_UNIX unavailable on this platform")

    nan_b64 = base64.b64encode(np.array([[float("nan"), 1.0]], dtype="<f4").tobytes()).decode("ascii")
    inf_b64 = base64.b64encode(np.array([[float("inf"), 1.0]], dtype="<f4").tobytes()).decode("ascii")
    huge_dim_payload = json.dumps(
        {"dtype": "float32", "shape": [1, 16385], "data_b64": "AAAA", "model_revision": "r"}
    ).encode("utf-8")
    bad_b64_payload = json.dumps(
        {"dtype": "float32", "shape": [1, 2], "data_b64": "AAAA", "model_revision": "r"}
    ).encode("utf-8")
    nan_payload = json.dumps(
        {"dtype": "float32", "shape": [1, 2], "data_b64": nan_b64, "model_revision": "r"}
    ).encode("utf-8")
    inf_payload = json.dumps(
        {"dtype": "float32", "shape": [1, 2], "data_b64": inf_b64, "model_revision": "r"}
    ).encode("utf-8")
    oversized_body = b"x" * (8 * 1024 * 1024 + 128)

    for label, resp_body in (
        ("huge_dim", huge_dim_payload),
        ("bad_b64", bad_b64_payload),
        ("nan", nan_payload),
        ("inf", inf_payload),
        ("oversized", oversized_body),
    ):
        with _make_short_sock_dir() as d:
            sock_path = Path(d) / "bad.sock"
            srv_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv_sock.bind(str(sock_path))
            srv_sock.listen(1)

            def _serve(payload: bytes = resp_body) -> None:
                c, _ = srv_sock.accept()
                try:
                    c.recv(4096)
                    hdr = (
                        f"HTTP/1.1 200 OK\r\n"
                        f"Content-Type: application/json\r\n"
                        f"Content-Length: {len(payload)}\r\n"
                        f"Connection: close\r\n\r\n"
                    ).encode("ascii")
                    c.sendall(hdr + payload)
                except OSError:
                    pass
                finally:
                    c.close()

            t = threading.Thread(target=_serve, daemon=True)
            t.start()
            try:
                edc.reset_circuit_breaker(sock_path)
                res = edc.embed_texts(["test"], socket_path=sock_path, token=TEST_TOKEN, timeout_s=2.0)
                assert res is None, f"Expected None for malformed daemon response ({label})"
            finally:
                srv_sock.close()
                t.join(timeout=2.0)

    # Server also rejects NaN vectors with HTTP 500.
    with _make_short_sock_dir() as d:
        tmp = Path(d)
        db_path = tmp / "memory.db"
        sock_path = tmp / "nan_srv.sock"
        _init_db(db_path)

        class _NanMockModel(_MockEmbeddingModel):
            def encode(self, texts):
                arr = np.full((len(texts), self.dim), np.nan, dtype=np.float32)
                return arr

        daemon_es = get_embedding_search()
        daemon_es.model = _NanMockModel(dim=8)
        daemon_es.np = np
        daemon_es._model_loaded = True
        srv = _start_api_server(db_path, sock_path)
        try:
            conn = edc.UnixHTTPConnection(sock_path, timeout=2.0)
            try:
                body = json.dumps({"texts": ["nan check"]}).encode("utf-8")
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
                assert resp.status == 500
            finally:
                conn.close()
        finally:
            srv.stop()


def test_p1_socket_identity_cleanup_and_private_parent_dir() -> None:
    """cleanup_unix_socket_path verifies (st_dev, st_ino) and parent dir is secured to 0o700."""
    if not hasattr(socket, "AF_UNIX"):
        pytest.skip("AF_UNIX unavailable on this platform")
    from infra.api_unix_daemon import cleanup_unix_socket_path

    with _make_short_sock_dir() as d:
        tmp = Path(d)
        parent = tmp / "run"
        parent.mkdir(mode=0o755)
        os.chmod(parent, 0o755)
        sock_path = parent / "kernel.sock"
        db_path = tmp / "memory.db"
        _init_db(db_path)

        srv = _start_api_server(db_path, sock_path)
        try:
            assert stat.S_IMODE(os.lstat(parent).st_mode) == 0o700
            # Wrong inode must NOT unlink the live socket.
            cleanup_unix_socket_path(sock_path, expected_id=(0, 0, os.getuid()))
            assert sock_path.exists()
        finally:
            srv.stop()
        assert not sock_path.exists()


def test_p1_encode_single_str_empty_and_chunking_over_256(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """encode('hello') returns (1, dim), encode([]) avoids local model, encode(300 texts) chunks."""
    if not hasattr(socket, "AF_UNIX"):
        pytest.skip("AF_UNIX unavailable on this platform")
    with _make_short_sock_dir() as d:
        tmp = Path(d)
        db_path = tmp / "memory.db"
        sock_path = tmp / "chunk.sock"
        _init_db(db_path)

        daemon_es = get_embedding_search()
        daemon_es.model = _MockEmbeddingModel(dim=32)
        daemon_es.model.model_revision = "mock-chunk-rev"
        daemon_es.np = np
        daemon_es._model_loaded = True
        daemon_es._model_revision = "mock-chunk-rev"

        srv = _start_api_server(db_path, sock_path)
        try:
            monkeypatch.setattr(edc, "is_daemon_server_process", lambda: False)
            monkeypatch.setenv("MEMORY_SHARED_EMBEDDING_DAEMON", "1")
            monkeypatch.setenv("MEMORY_KERNEL_SOCKET", str(sock_path))
            monkeypatch.setenv("MEMORY_API_TOKEN", TEST_TOKEN)

            client_es = EmbeddingSearch()
            # Empty input does not load local model.
            empty = client_es.encode([])
            assert empty is not None and empty.shape[0] == 0
            assert client_es.model is None

            # Single str is NOT split into characters.
            single = client_es.encode("hello")
            assert single is not None and single.shape == (1, 32)
            assert client_es.model is None

            # >256 texts chunked across daemon requests without loading local model.
            many = [f"item {i}" for i in range(300)]
            batch = client_es.encode(many)
            assert batch is not None and batch.shape == (300, 32)
            assert client_es.model is None
        finally:
            srv.stop()


def test_p1_write_paths_full_scan_and_backlinks_proxy_without_local_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """index_embedding*, _search_full_scan*, and backlinks never load local model when proxying."""
    if not hasattr(socket, "AF_UNIX"):
        pytest.skip("AF_UNIX unavailable on this platform")
    import sqlite3
    from datetime import datetime, timezone

    from save import backlinks as backlinks_mod

    with _make_short_sock_dir() as d:
        tmp = Path(d)
        db_path = tmp / "memory.db"
        sock_path = tmp / "write_proxy.sock"
        _init_db(db_path)

        daemon_es = get_embedding_search()
        daemon_es.model = _MockEmbeddingModel(dim=32)
        daemon_es.model.model_revision = "mock-write-rev"
        daemon_es.np = np
        daemon_es._model_loaded = True
        daemon_es._model_revision = "mock-write-rev"

        srv = _start_api_server(db_path, sock_path)
        try:
            monkeypatch.setattr(edc, "is_daemon_server_process", lambda: False)
            monkeypatch.setenv("MEMORY_SHARED_EMBEDDING_DAEMON", "1")
            monkeypatch.setenv("MEMORY_KERNEL_SOCKET", str(sock_path))
            monkeypatch.setenv("MEMORY_API_TOKEN", TEST_TOKEN)

            client_es = EmbeddingSearch()
            now = datetime.now(timezone.utc).isoformat()
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "INSERT INTO memories (id, content, source_file, tags, created_at, updated_at, observed_at, pinned) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 0)",
                ("lessons/w1", "proxy index embedding one", "memory/w1.md", "[]", now, now, now),
            )
            conn.execute(
                "INSERT INTO memories (id, content, source_file, tags, created_at, updated_at, observed_at, pinned) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 0)",
                ("lessons/w2", "proxy index embedding two", "memory/w2.md", "[]", now, now, now),
            )
            cur = conn.execute(
                "INSERT INTO memory_chunks (parent_id, chunk_idx, start_offset, end_offset, content, created_at) "
                "VALUES (?, 0, 0, 17, ?, ?)",
                ("lessons/w1", "chunk content one", now),
            )
            chk_id = cur.lastrowid
            conn.commit()

            client_es.index_embedding(conn, "lessons/w1", "proxy index embedding one")
            assert client_es.model is None
            written = client_es.index_embeddings_batch(conn, [("lessons/w2", "proxy index embedding two")])
            assert written == 1 and client_es.model is None
            c_written = client_es.index_chunk_embeddings_batch(
                conn, [{"chunk_id": chk_id, "parent_id": "lessons/w1", "content": "chunk content one"}]
            )
            assert c_written == 1 and client_es.model is None

            scan_res = client_es._search_full_scan(conn, "proxy index embedding one", limit=2)
            assert isinstance(scan_res, list) and len(scan_res) >= 1
            assert client_es.model is None

            c_scan = client_es._search_chunks_full_scan(conn, "chunk content one", limit=2)
            assert isinstance(c_scan, list) and len(c_scan) >= 1
            assert client_es.model is None

            # Contextual _embed_query parity with direct daemon encode.
            from infra.embedding_search import _embed_text_with_context

            ctx_vec = client_es._embed_query("alpha", category="lessons", tags=["perf"], source_file="a.md")
            raw_ctx = _embed_text_with_context("alpha", category="lessons", tags=["perf"], source_file="a.md")
            direct_vec = client_es.encode([raw_ctx])[0]
            np.testing.assert_allclose(ctx_vec, direct_vec, atol=1e-6)
            assert client_es.model is None

            # save/backlinks._auto_semantic_backlinks skips wait_for_model() when proxying.
            import infra._lazy_imports as lazy_imp

            def _forbid_wait_for_model(*_a, **_kw):
                raise AssertionError("wait_for_model must not be called when proxying via daemon")

            monkeypatch.setattr(client_es, "wait_for_model", _forbid_wait_for_model)
            orig_get_es = lazy_imp.get_embedding_search
            monkeypatch.setattr(lazy_imp, "get_embedding_search", lambda: client_es)
            try:
                backlinks_mod._auto_semantic_backlinks(
                    conn,
                    "lessons/w1",
                    "proxy index embedding one",
                    top_k=3,
                    db_path=str(db_path),
                )
            finally:
                monkeypatch.setattr(lazy_imp, "get_embedding_search", orig_get_es)
            assert client_es.model is None
            conn.close()
        finally:
            srv.stop()


def test_p1_api_server_ignores_env_socket_and_out_of_order_stop_refcount(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """APIServer(unix_socket_path=None) ignores env; out-of-order stop preserves daemon flag."""
    if not hasattr(socket, "AF_UNIX"):
        pytest.skip("AF_UNIX unavailable on this platform")
    with _make_short_sock_dir() as d:
        tmp = Path(d)
        db_path = tmp / "memory.db"
        env_sock = tmp / "env.sock"
        sock1 = tmp / "s1.sock"
        sock2 = tmp / "s2.sock"
        _init_db(db_path)

        monkeypatch.setenv("MEMORY_KERNEL_SOCKET", str(env_sock))
        srv_no_sock = APIServer(
            db_path=db_path,
            agent_id="ami-env-test",
            host="127.0.0.1",
            port=0,
            token=TEST_TOKEN,
            auth_mode="token",
        )
        srv_no_sock.start()
        try:
            assert srv_no_sock.unix_socket_path is None
            assert not env_sock.exists()
        finally:
            srv_no_sock.stop()

        srv1 = _start_api_server(db_path, sock1)
        srv2 = _start_api_server(db_path, sock2)
        try:
            assert edc.is_daemon_server_process() is True
            srv1.stop()
            assert edc.is_daemon_server_process() is True, "Out-of-order stop cleared active daemon flag!"
        finally:
            srv2.stop()
        assert edc.is_daemon_server_process() is False


def test_p2_model_id_drift_and_is_mock_propagation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Daemon propagates model_id/is_mock; _search_via_index catches drift even with model is None."""
    if not hasattr(socket, "AF_UNIX"):
        pytest.skip("AF_UNIX unavailable on this platform")
    import sqlite3
    from datetime import datetime, timezone

    import rebuild_vec_index

    with _make_short_sock_dir() as d:
        tmp = Path(d)
        db_path = tmp / "memory.db"
        sock_path = tmp / "drift.sock"
        _init_db(db_path)

        now = datetime.now(timezone.utc).isoformat()
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "INSERT INTO memories (id, content, source_file, tags, created_at, updated_at, observed_at, pinned) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 0)",
            ("lessons/d1", "model drift detection test", "memory/d1.md", "[]", now, now, now),
        )
        conn.commit()
        conn.close()

        daemon_es = get_embedding_search()
        daemon_es.model = _MockEmbeddingModel(dim=32)
        daemon_es.model.model_id = "model-a"
        daemon_es.model.model_revision = "rev-a"
        daemon_es.np = np
        daemon_es._model_loaded = True
        daemon_es._model_revision = "rev-a"
        rebuild_vec_index.rebuild_vec_index(db_path, force=True, allow_mock=True)

        # Now daemon runs a DIFFERENT model_id with identical dim.
        daemon_es.model.model_id = "model-b"
        daemon_es.model.model_revision = "rev-b"

        srv = _start_api_server(db_path, sock_path)
        try:
            monkeypatch.setattr(edc, "is_daemon_server_process", lambda: False)
            monkeypatch.setenv("MEMORY_SHARED_EMBEDDING_DAEMON", "1")
            monkeypatch.setenv("MEMORY_KERNEL_SOCKET", str(sock_path))
            monkeypatch.setenv("MEMORY_API_TOKEN", TEST_TOKEN)

            res = edc.embed_texts(["probe"], socket_path=sock_path, token=TEST_TOKEN)
            assert res is not None
            assert res.model_id == "model-b"
            assert res.is_mock is True

            # Set index model_id explicitly to "model-a" so drift triggers cleanly.
            conn = sqlite3.connect(str(db_path))
            conn.execute("UPDATE memory_vec_idx SET model_id = 'model-a' WHERE id = 1")
            conn.commit()
            client_es = EmbeddingSearch()
            client_es.clear_vec_index_cache()
            # First call via _load_vec_index loads index, then _search_via_index detects drift after daemon query.
            idx, meta = client_es._load_vec_index(db_path, conn)
            assert idx is not None and meta is not None
            assert client_es._search_via_index(idx, meta, conn, "model drift detection test", 5) is None
            assert client_es._model_id == "model-b"
            assert client_es._is_mock_model is True
            # Subsequent _load_vec_index rejects cached index immediately even with model is None.
            assert client_es._load_vec_index(db_path, conn) == (None, None)

            # Mock writeback guard uses explicit is_mock flag even when model_revision lacks 'mock' prefix.
            import infra.embedding_search as es_mod

            client_es._model_revision = "rev-b"
            monkeypatch.delenv("MEMORY_ALLOW_MOCK_EMBEDDING_WRITE", raising=False)
            monkeypatch.setattr(es_mod, "_db_file_path", lambda _db: "/opt/prod/memory.db")
            assert client_es._can_write_embeddings(conn) is False
            conn.close()
        finally:
            srv.stop()


def test_p2_toml_single_quotes_and_auth_circuit_not_reset_by_health(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """tomllib parses single-quoted TOML tokens; /health never clears an auth-tripped circuit."""
    toml_path = tmp_path / "memory.toml"
    toml_path.write_text("[api]\ntoken = 'single_quoted_tok'\n", encoding="utf-8")
    assert edc._read_toml_api_token(toml_path) == "single_quoted_tok"

    if not hasattr(socket, "AF_UNIX"):
        pytest.skip("AF_UNIX unavailable on this platform")
    with _make_short_sock_dir() as d:
        tmp = Path(d)
        db_path = tmp / "memory.db"
        sock_path = tmp / "auth_cb.sock"
        _init_db(db_path)

        srv = _start_api_server(db_path, sock_path)
        try:
            assert edc.embed_texts(["hi"], socket_path=sock_path, token="bad_tok") is None
            assert edc._is_circuit_open(str(sock_path)) is True
            assert edc._cb_state[str(sock_path)][1] is True
            # Unauthenticated /health returns True, but must NOT clear auth-tripped circuit.
            assert edc.health_check(socket_path=sock_path, token="bad_tok") is True
            assert edc._is_circuit_open(str(sock_path)) is True
            assert edc._cb_state[str(sock_path)][1] is True

            # Even if request() raises BrokenPipeError on an AF_UNIX 401 close race,
            # client reads the HTTP 401 status and still sets auth_tripped=True.
            edc.reset_circuit_breaker()
            orig_request = edc.UnixHTTPConnection.request

            def _racy_request(self, method, url, body=None, headers=None, **kw):
                orig_request(self, method, url, body=body, headers=headers, **kw)
                if url == edc.EMBED_ENDPOINT:
                    raise BrokenPipeError("simulated early server close on 401")

            monkeypatch.setattr(edc.UnixHTTPConnection, "request", _racy_request)
            assert edc.embed_texts(["hi"], socket_path=sock_path, token="bad_tok") is None
            assert edc._is_circuit_open(str(sock_path)) is True
            assert edc._cb_state[str(sock_path)][1] is True
            assert edc.health_check(socket_path=sock_path, token="bad_tok") is True
            assert edc._is_circuit_open(str(sock_path)) is True
            assert edc._cb_state[str(sock_path)][1] is True
        finally:
            srv.stop()


def test_p2_daemon_idle_eviction_skipped_and_unix_rate_limit_exempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Daemon keeps weights loaded on automatic idle check; AF_UNIX internal embed bypasses REST 429."""
    if not hasattr(socket, "AF_UNIX"):
        pytest.skip("AF_UNIX unavailable on this platform")
    es = EmbeddingSearch()
    es.model = _MockEmbeddingModel(dim=8)
    es.np = np
    es._last_used_at = 1.0
    edc.mark_daemon_server_process(True)
    try:
        assert es.unload_if_idle(idle_seconds=None, now=1e9) is False
        assert es.model is not None
        # Explicit idle_seconds still honored (for tests).
        assert es.unload_if_idle(idle_seconds=1.0, now=1e9) is True
        assert es.model is None
    finally:
        edc.mark_daemon_server_process(False)

    with _make_short_sock_dir() as d:
        tmp = Path(d)
        db_path = tmp / "memory.db"
        sock_path = tmp / "rl.sock"
        _init_db(db_path)

        daemon_es = get_embedding_search()
        daemon_es.model = _MockEmbeddingModel(dim=8)
        daemon_es.np = np
        daemon_es._model_loaded = True
        srv = _start_api_server(db_path, sock_path)
        srv.rate_limit = 2
        try:
            monkeypatch.setattr(edc, "is_daemon_server_process", lambda: False)
            for i in range(5):
                res = edc.embed_texts([f"req-{i}"], socket_path=sock_path, token=TEST_TOKEN)
                assert res is not None, f"AF_UNIX internal embed was rate-limited on call {i}"
        finally:
            srv.stop()


def test_p2_default_socket_path_under_memory_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default socket path uses memory/run/kernel.sock across Python, shell script, and plist."""
    monkeypatch.delenv("MEMORY_KERNEL_SOCKET", raising=False)
    resolved = edc.resolve_socket_path()
    assert resolved.parts[-3:] == ("memory", "run", "kernel.sock")

    sh_text = (REPO_ROOT / "scripts" / "kernel_api_server.sh").read_text(encoding="utf-8")
    assert "$REPO_DIR/memory/run/kernel.sock" in sh_text

    plist_text = (
        REPO_ROOT / "scripts" / "launchd" / "com.agentic-memory.kernel-api.plist"
    ).read_text(encoding="utf-8")
    assert "__SOCKET_PATH__" in plist_text
    rendered = subprocess.run(
        ["bash", str(REPO_ROOT / "scripts" / "install_launchagents.sh"), "--dry-run"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert str(REPO_ROOT / "memory" / "run" / "kernel.sock") in rendered


def test_nit_read_raw_body_error_reports_actual_max_bytes() -> None:
    """_read_raw_body formats the actual max_bytes limit instead of hardcoding 10 MiB."""
    from infra.api_server import APIRequestHandler

    handler = object.__new__(APIRequestHandler)
    handler.headers = {"Content-Length": str(3 * 1024 * 1024)}
    handler.close_connection = False
    with pytest.raises(ValueError, match="2 MiB"):
        handler._read_raw_body(max_bytes=2 * 1024 * 1024)


def test_p1_stop_cleans_up_unix_listener_when_tcp_shutdown_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TCP shutdown/close exceptions must still stop Unix listener, unlink sock, and unregister token."""
    with _make_short_sock_dir() as d:
        tmp = Path(d)
        db_path = tmp / "memory.db"
        sock_path = tmp / "err_cleanup.sock"
        _init_db(db_path)

        srv = _start_api_server(db_path, sock_path)
        assert sock_path.exists()
        assert edc.is_daemon_server_process() is True

        monkeypatch.setattr(
            srv, "shutdown", lambda: (_ for _ in ()).throw(OSError("tcp shutdown boom"))
        )
        monkeypatch.setattr(
            srv, "server_close", lambda: (_ for _ in ()).throw(OSError("tcp close boom"))
        )
        srv.stop()

        assert not sock_path.exists()
        assert srv._unix_server is None
        assert srv._unix_thread is None
        assert getattr(srv, "_daemon_server_token", None) is None
        assert edc.is_daemon_server_process() is False
        assert srv._thread is None
        assert srv._outbox_thread is None


def test_p2_resolve_serve_poll_interval_env_gating(monkeypatch: pytest.MonkeyPatch) -> None:
    """Production defaults to 0.25s; pytest uses 0.02s; explicit env var overrides both."""
    from infra.api_unix_daemon import resolve_serve_poll_interval

    monkeypatch.delenv("MEMORY_API_POLL_INTERVAL", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    assert resolve_serve_poll_interval() == 0.25

    monkeypatch.setenv("PYTEST_CURRENT_TEST", "eval/test_shared_embedding_daemon.py::x")
    assert resolve_serve_poll_interval() == 0.02

    monkeypatch.setenv("MEMORY_API_POLL_INTERVAL", "0.5")
    assert resolve_serve_poll_interval() == 0.5

    monkeypatch.setenv("MEMORY_API_POLL_INTERVAL", "invalid")
    assert resolve_serve_poll_interval() == 0.02

