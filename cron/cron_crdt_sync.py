#!/usr/bin/env python3
"""Cron wrapper: auto multi-agent CRDT sync.

Reads configured peers from ``memory.toml`` and runs a two-way sync
(push local changes, pull remote changes) with each peer.

Designed to be scheduled via cron every N minutes (set via
``sync.schedule.interval_minutes`` in memory.toml, but the cron
entry itself must be set up separately — this script runs one
cycle and exits).
"""

from __future__ import annotations

from _flock import acquire_lock_or_exit
import ipaddress
import os
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

os.environ.setdefault("MEMORY_MULTI_AGENT", "1")
os.environ.setdefault("MEMORY_CRDT_ENABLED", "1")

# Anchor at the package root so imports work regardless of cwd.
_PACKAGE_ROOT = Path(__file__).resolve().parent
if _PACKAGE_ROOT.name == "cron":
    _PACKAGE_ROOT = _PACKAGE_ROOT.parent
sys.path.insert(0, str(_PACKAGE_ROOT))
os.chdir(str(_PACKAGE_ROOT))

from config import get_config
from infra.log import setup_logging

logger = setup_logging(__name__)

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _canonical_realpath(raw_path: object) -> str | None:
    """Return canonical realpath for a non-empty path, or None on error."""
    if not isinstance(raw_path, (str, os.PathLike)):
        return None
    try:
        path_str = os.fspath(raw_path)
    except (TypeError, ValueError):
        return None
    if not isinstance(path_str, str) or not path_str.strip() or "\x00" in path_str:
        return None
    try:
        return os.path.realpath(path_str)
    except (OSError, ValueError, TypeError):
        return None


def _resolve_same_file(path_a: object, path_b: object) -> bool | None:
    """Compare two paths by realpath (and samefile when both exist).

    Returns None when identity cannot be determined safely (fail-closed).
    """
    real_a = _canonical_realpath(path_a)
    real_b = _canonical_realpath(path_b)
    if real_a is None or real_b is None:
        return None
    if real_a != real_b:
        try:
            exists_a = os.path.exists(real_a)
            exists_b = os.path.exists(real_b)
            if exists_a and exists_b:
                return os.path.samefile(real_a, real_b)
        except OSError:
            return None
        return False
    try:
        if os.path.exists(real_a) and os.path.exists(real_b):
            return os.path.samefile(real_a, real_b)
    except OSError:
        return None
    return True


def _check_db_readable(db_path: str) -> bool:
    """Verify db_path can be opened read-only via SQLite URI."""
    real_db = _canonical_realpath(db_path)
    if real_db is None or not os.path.isfile(real_db):
        return False
    uri = f"file:{quote(real_db, safe='/')}?mode=ro"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        conn.execute("PRAGMA schema_version").fetchone()
        return True
    except (sqlite3.Error, OSError):
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _verify_resolves_loopback_only(host: str, port: int) -> bool:
    """Return True iff host resolves exclusively to loopback IP addresses."""
    if host in ("127.0.0.1", "::1"):
        return True
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return False
    if not infos:
        return False
    for info in infos:
        sockaddr = info[4]
        if not sockaddr or not isinstance(sockaddr[0], str):
            return False
        addr_str = sockaddr[0].split("%", 1)[0]
        try:
            if not ipaddress.ip_address(addr_str).is_loopback:
                return False
        except ValueError:
            return False
    return True


def _parse_loopback_host_port(raw_url: object) -> tuple[str, int] | None:
    """Parse peer HTTP(S) URL if and only if it targets a loopback host."""
    if not isinstance(raw_url, str) or not raw_url.strip():
        return None
    if any(ch in raw_url for ch in ("\x00", "\r", "\n", "\t")):
        return None
    try:
        parsed = urlsplit(raw_url.strip())
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https"):
            return None
        if not parsed.netloc:
            return None
        if parsed.username is not None or parsed.password is not None:
            return None
        host = parsed.hostname
        if not host:
            return None
        host = host.lower()
        if host not in _LOOPBACK_HOSTS:
            return None
        port = parsed.port
        if port is None:
            port = 80 if scheme == "http" else 443
        if not (1 <= port <= 65535):
            return None
    except ValueError:
        return None
    if not _verify_resolves_loopback_only(host, port):
        return None
    return host, port


def _parse_listen_endpoint(cfg) -> tuple[str, int] | None:
    """Parse cfg's sync listen host/port if valid and loopback-only."""
    raw_host = getattr(cfg, "sync_listen_host", "127.0.0.1")
    raw_port = getattr(cfg, "sync_listen_port", 9877)
    if not isinstance(raw_host, str) or not raw_host.strip() or "\x00" in raw_host:
        return None
    host = raw_host.strip().lower()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if host not in _LOOPBACK_HOSTS:
        return None
    if isinstance(raw_port, bool):
        return None
    try:
        port = int(raw_port)
    except (TypeError, ValueError):
        return None
    if not (1 <= port <= 65535):
        return None
    if not _verify_resolves_loopback_only(host, port):
        return None
    return host, port


def _peer_targets_self_loopback(
    peer: object,
    local_db_path: object,
    cfg,
    local_agent_id: str | None = None,
    *,
    external_server_listening: bool | None = None,
) -> bool:
    """Return True iff peer provably targets loopback bound to local_db_path.

    Fail-closed: returns False on any malformed URL, non-loopback host,
    DNS failure, ambiguous/distinct DB path, realpath error, or uncertainty.
    """
    if not isinstance(peer, dict):
        return False
    peer_url = peer.get("url")
    peer_agent_id = peer.get("agent_id")
    if not isinstance(peer_url, str) or not peer_url.strip() or "\x00" in peer_url:
        return False
    if (
        not isinstance(peer_agent_id, str)
        or not peer_agent_id.strip()
        or "\x00" in peer_agent_id
    ):
        return False

    peer_parsed = _parse_loopback_host_port(peer_url)
    if peer_parsed is None:
        return False
    _peer_host, peer_port = peer_parsed

    local_db_real = _canonical_realpath(local_db_path)
    if local_db_real is None:
        return False

    if "db_path" in peer and peer.get("db_path") is not None:
        same_peer_db = _resolve_same_file(local_db_real, peer.get("db_path"))
        return same_peer_db is True

    same_cfg_db = _resolve_same_file(local_db_real, getattr(cfg, "db_path", None))
    if same_cfg_db is not True:
        return False

    # Same agent_id is already skipped unconditionally in the sync loop;
    # here we also proved loopback URL and matching canonical local/cfg DB.
    if local_agent_id and peer_agent_id == local_agent_id:
        return True

    listen_ep = _parse_listen_endpoint(cfg)
    if listen_ep is None:
        return False
    listen_host, listen_port = listen_ep
    if peer_port != listen_port:
        return False

    # If an external server is already listening on listen_host:listen_port
    # and the peer did not declare db_path, we cannot prove it serves our DB.
    if external_server_listening is None:
        external_server_listening = _server_is_listening(listen_host, listen_port)
    if external_server_listening:
        return False
    return True


def _should_skip_self_loopback_sync(
    peers,
    db_path: object,
    cfg,
    local_agent_id: str | None = None,
) -> bool:
    """Return True iff EVERY configured peer is verified self-loopback.

    Fail-closed on empty peer list, unreadable local DB, or any error.
    """
    try:
        peer_list = list(peers) if peers else []
        if not peer_list:
            return False
        local_db_real = _canonical_realpath(db_path)
        if local_db_real is None or not _check_db_readable(local_db_real):
            return False

        # Probe listener at most once when any peer lacks an explicit db_path
        # and does not match local_agent_id.
        cached_listening: bool | None = None
        listen_ep = _parse_listen_endpoint(cfg)

        for peer in peer_list:
            needs_probe = (
                isinstance(peer, dict)
                and ("db_path" not in peer or peer.get("db_path") is None)
                and not (local_agent_id and peer.get("agent_id") == local_agent_id)
                and listen_ep is not None
            )
            if needs_probe and cached_listening is None and listen_ep is not None:
                cached_listening = _server_is_listening(listen_ep[0], listen_ep[1])
            if not _peer_targets_self_loopback(
                peer,
                local_db_real,
                cfg,
                local_agent_id=local_agent_id,
                external_server_listening=cached_listening,
            ):
                return False
        return True
    except Exception as exc:
        logger.warning("cron_crdt_sync: self-loopback check failed open-to-sync: %s", exc)
        return False


def _server_is_listening(host: str, port: int, timeout: float = 1.0) -> bool:
    """Return True if a TCP server accepts connections on host:port."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _start_local_sync_server(cfg, db_path: object = None) -> subprocess.Popen | None:
    """Start the local CRDT sync server as a child process if configured.

    The sync server (``SyncServer``) is the peer endpoint configured in
    ``memory.toml`` (``sync.peers[].url`` typically points at the local
    ``listen_host:listen_port``). Previously nothing started this server, so
    every sync cycle failed with "Failed to push to <url>" — the peer was
    never listening. We start it here (when ``sync.enable_server`` is on) so
    the loopback peer actually converges.

    Returns the Popen if we started it (caller must terminate it), else None.
    """
    if not getattr(cfg, "sync_enable_server", False):
        return None
    effective_db_path = (
        db_path
        if db_path is not None
        else (os.environ.get("MEMORY_DB_PATH") or getattr(cfg, "db_path", ""))
    )
    peers = getattr(cfg, "sync_peers", None)
    if peers and _should_skip_self_loopback_sync(
        peers=peers,
        db_path=effective_db_path,
        cfg=cfg,
        local_agent_id=None,
    ):
        logger.info("cron_crdt_sync: skipping local sync server spawn (self-loopback)")
        return None
    host = getattr(cfg, "sync_listen_host", "127.0.0.1")
    port = int(getattr(cfg, "sync_listen_port", 9877))
    if _server_is_listening(host, port):
        # Already running (e.g. launched by a separate daemon) — don't manage it.
        return None
    try:
        proc = subprocess.Popen(
            [sys.executable, "-m", "infra.sync_server_daemon",
             "--host", host, "--port", str(port),
             "--db-path", str(cfg.db_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("cron_crdt_sync: could not start local sync server: %s", exc)
        return None
    # Wait briefly for it to bind.
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if _server_is_listening(host, port):
            logger.info("cron_crdt_sync: started local sync server on %s:%d", host, port)
            return proc
        time.sleep(0.2)
    logger.warning("cron_crdt_sync: local sync server did not start in time")
    try:
        proc.terminate()
    except Exception:
        pass
    return None


def main() -> int:
    # argparse handles --help and exits cleanly. The pipeline itself
    # takes no flags.
    if "--help" in sys.argv[1:] or "-h" in sys.argv[1:]:
        print("usage: %s [-h|--help]" % sys.argv[0], file=sys.stderr)
        print("Cron job — runs the scheduled operation; no flags required.", file=sys.stderr)
        sys.exit(0)

    cfg = get_config()
    acquire_lock_or_exit('cron_crdt_sync')

    # Resolve DB path.
    env_path = os.environ.get("MEMORY_DB_PATH")
    if env_path:
        db_path = Path(env_path)
    else:
        db_path = Path(cfg.db_path)

    if not db_path.exists():
        logger.error("ERROR: memory.db not found at %s", db_path)
        return 1

    peers = cfg.sync_peers
    if not peers:
        logger.info("No sync peers configured. Add [[sync.peers]] to memory.toml.")
        return 0

    from infra.sync_client import sync_with_peer
    from save.crdt_helpers import _crdt_agent_id

    local_agent_id = _crdt_agent_id()
    results = []

    local_db_real = _canonical_realpath(db_path)
    local_db_readable = (
        local_db_real is not None and _check_db_readable(local_db_real)
    )

    if local_db_readable and _should_skip_self_loopback_sync(
        peers=peers,
        db_path=db_path,
        cfg=cfg,
        local_agent_id=local_agent_id,
    ):
        logger.info(
            "cron_crdt_sync: skipping self-loopback sync (%d peer(s) target local DB %s)",
            len(peers),
            db_path,
        )
        return 0

    # Sprint 2.4 fix: the configured peer is typically the local sync server
    # (loopback). Nothing else starts it, so ensure it is listening before we
    # try to push/pull — otherwise every cycle fails with "Failed to push".
    server_proc = _start_local_sync_server(cfg, db_path=db_path)
    if server_proc is not None:
        # Give the server a moment to fully warm up the schema/migrations.
        time.sleep(0.5)

    try:
        for peer in peers:
            peer_name = peer.get("name", peer.get("agent_id", "unknown"))
            peer_url = peer.get("url", "")
            peer_agent_id = peer.get("agent_id", "")

            if not peer_url or not peer_agent_id:
                logger.warning("cron_crdt_sync: skipping incomplete peer config: %s", peer)
                continue

            # Skip self — don't sync with ourselves
            if peer_agent_id == local_agent_id:
                logger.debug("cron_crdt_sync: skipping self (%s)", peer_agent_id)
                continue

            if local_db_readable and _peer_targets_self_loopback(
                peer,
                db_path,
                cfg,
                local_agent_id=local_agent_id,
                external_server_listening=(False if server_proc is not None else None),
            ):
                logger.info(
                    "cron_crdt_sync: skipping self-loopback peer %s (%s)",
                    peer_name,
                    peer_url,
                )
                continue

            logger.info("Syncing with %s (%s)...", peer_name, peer_url)
            try:
                result = sync_with_peer(
                    db_path=str(db_path),
                    peer_url=peer_url,
                    peer_name=peer_name,
                    peer_agent_id=peer_agent_id,
                    local_agent_id=local_agent_id,
                )
                results.append((peer_name, result))
                if result.get("success"):
                    push = result.get("push", {})
                    pull = result.get("pull", {})
                    logger.info(
                        "  OK: pushed %d, pulled %d (%dms)",
                        push.get('total', 0),
                        pull.get('total', 0),
                        result.get('duration_ms', 0),
                    )
                else:
                    err = result.get("push", {}).get("error", "") or result.get(
                        "pull", {}
                    ).get("error", "")
                    logger.warning("  FAILED: %s", err)

                # Sprint 2.4: Also sync KG with this peer
                try:
                    from infra.sync_client import sync_kg_with_peer
                    kg_result = sync_kg_with_peer(
                        db_path=str(db_path),
                        peer_url=peer_url,
                        peer_name=peer_name,
                        local_agent_id=local_agent_id,
                    )
                    if kg_result.get("pulled", 0) > 0 or kg_result.get("pushed", 0) > 0:
                        logger.info(
                            "  KG: pulled %d, pushed %d",
                            kg_result.get('pulled', 0),
                            kg_result.get('pushed', 0),
                        )
                    if kg_result.get("errors"):
                        logger.warning("  KG errors: %s", kg_result['errors'])
                except Exception as kg_exc:
                    logger.debug("cron_crdt_sync: KG sync with %s failed: %s", peer_name, kg_exc)

                # Agent registry sync (cross-agent discovery)
                try:
                    from infra.sync_client import sync_agents_with_peer
                    agent_result = sync_agents_with_peer(
                        db_path=str(db_path),
                        peer_url=peer_url,
                        peer_name=peer_name,
                        local_agent_id=local_agent_id,
                    )
                    if agent_result.get("pulled", 0) > 0 or agent_result.get("pushed", 0) > 0:
                        logger.info(
                            "  Agents: pulled %d, pushed %d",
                            agent_result.get('pulled', 0),
                            agent_result.get('pushed', 0),
                        )
                    if agent_result.get("errors"):
                        logger.warning("  Agent errors: %s", agent_result['errors'])
                except Exception as agent_exc:
                    logger.debug("cron_crdt_sync: agent sync with %s failed: %s", peer_name, agent_exc)
            except Exception as e:
                logger.error("cron_crdt_sync: sync with %s failed: %s", peer_name, e)
                logger.error("  ERROR: %s", e)
    finally:
        # Stop the local sync server we started for this cycle (if any).
        if server_proc is not None:
            try:
                server_proc.terminate()
                server_proc.wait(timeout=5)
            except Exception as sp_exc:
                logger.warning("cron_crdt_sync: stop local sync server: %s", sp_exc)

    logger.info("Sync cycle complete: %d/%d peers synced.", len(results), len(peers))
    return 0


if __name__ == "__main__":
    sys.exit(main())
