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
    """Return canonical realpath for an existing non-empty path, or None on error."""
    if not isinstance(raw_path, (str, os.PathLike)):
        return None
    try:
        path_str = os.fspath(raw_path)
    except (TypeError, ValueError):
        return None
    if not isinstance(path_str, str) or not path_str.strip() or "\x00" in path_str:
        return None
    try:
        return os.path.realpath(path_str, strict=True)
    except (OSError, ValueError, TypeError):
        return None


def _resolve_same_file(path_a: object, path_b: object) -> bool | None:
    """Compare two paths by strict realpath and os.path.samefile.

    Returns None when identity cannot be determined safely (fail-closed).
    """
    real_a = _canonical_realpath(path_a)
    real_b = _canonical_realpath(path_b)
    if real_a is None or real_b is None:
        return None
    try:
        return os.path.samefile(real_a, real_b)
    except OSError:
        return None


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


def _resolve_loopback_ips(host: str, port: int) -> frozenset[str] | None:
    """Return normalized loopback IP set iff host resolves exclusively to loopback."""
    if host in ("127.0.0.1", "::1"):
        return frozenset({host})
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return None
    if not infos:
        return None
    ips: set[str] = set()
    for info in infos:
        sockaddr = info[4]
        if not sockaddr or not isinstance(sockaddr[0], str):
            return None
        addr_str = sockaddr[0].split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(addr_str)
        except ValueError:
            return None
        if not ip_obj.is_loopback:
            return None
        ips.add(str(ip_obj))
    return frozenset(ips) if ips else None


def _parse_loopback_endpoint(raw_url: object) -> tuple[str, int, frozenset[str]] | None:
    """Parse peer HTTP(S) URL iff it targets a loopback host with no extra components."""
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
        if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            return None
        hostport = parsed.netloc
        if hostport.startswith("["):
            close_idx = hostport.find("]")
            if close_idx == -1:
                return None
            if hostport[close_idx + 1 :] == ":":
                return None
        elif hostport.endswith(":"):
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
    ips = _resolve_loopback_ips(host, port)
    if not ips:
        return None
    return host, port, ips


def _parse_loopback_host_port(raw_url: object) -> tuple[str, int] | None:
    """Parse peer HTTP(S) URL if and only if it targets a loopback host."""
    endpoint = _parse_loopback_endpoint(raw_url)
    if endpoint is None:
        return None
    return endpoint[0], endpoint[1]


def _parse_listen_target(cfg) -> tuple[str, int, frozenset[str]] | None:
    """Parse cfg's sync listen host/port and loopback IPs if valid and loopback-only."""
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
    ips = _resolve_loopback_ips(host, port)
    if not ips:
        return None
    return host, port, ips


def _parse_listen_endpoint(cfg) -> tuple[str, int] | None:
    """Parse cfg's sync listen host/port if valid and loopback-only."""
    target = _parse_listen_target(cfg)
    if target is None:
        return None
    return target[0], target[1]


def _probe_any_listening(
    ips: frozenset[str],
    port: int,
    listening_cache: dict[tuple[str, int], bool] | None = None,
) -> bool:
    """Return True if any (ip, port) accepts TCP connections."""
    for ip in sorted(ips):
        key = (ip, port)
        if listening_cache is not None and key in listening_cache:
            if listening_cache[key]:
                return True
            continue
        is_up = _server_is_listening(ip, port)
        if listening_cache is not None:
            listening_cache[key] = is_up
        if is_up:
            return True
    return False


def _peer_targets_self_loopback(
    peer: object,
    local_db_path: object,
    cfg,
    local_agent_id: str | None = None,
    *,
    external_server_listening: bool | None = None,
    listening_cache: dict[tuple[str, int], bool] | None = None,
    listen_target: tuple[str, int, frozenset[str]] | None = None,
) -> bool:
    """Return True iff peer provably targets loopback bound to local_db_path.

    Fail-closed: returns False on any malformed URL, non-loopback host,
    DNS failure, cross-family loopback mismatch, disabled server,
    ambiguous/distinct DB path, realpath error, or uncertainty.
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

    peer_ep = _parse_loopback_endpoint(peer_url)
    if peer_ep is None:
        return False
    _peer_host, peer_port, peer_ips = peer_ep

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

    # Implicit listen-endpoint match requires this config to enable the local
    # sync server; client-only nodes must not skip a peer on default port.
    if not bool(getattr(cfg, "sync_enable_server", False)):
        return False

    # Caller explicitly disallowed implicit listen-endpoint skips (e.g.
    # main()'s sync loop when server_proc is None).
    if external_server_listening is True:
        return False

    resolved_listen = (
        listen_target if listen_target is not None else _parse_listen_target(cfg)
    )
    if resolved_listen is None:
        return False
    _listen_host, listen_port, listen_ips = resolved_listen
    if peer_port != listen_port:
        return False

    # IPv4 127.0.0.1 and IPv6 ::1 are distinct sockets; require overlap.
    if not (peer_ips & listen_ips):
        return False

    # When server_proc bound listen_ips (external_server_listening=False),
    # still probe peer_ips - listen_ips so a live peer on the other loopback
    # family (e.g. ::1 for localhost when server bound 127.0.0.1) is synced.
    probe_ips = (
        (peer_ips - listen_ips)
        if external_server_listening is False
        else (peer_ips | listen_ips)
    )
    if probe_ips and _probe_any_listening(probe_ips, peer_port, listening_cache):
        return False
    return True


def _should_skip_self_loopback_sync(
    peers,
    db_path: object,
    cfg,
    local_agent_id: str | None = None,
    *,
    db_readable_verified: bool = False,
) -> bool:
    """Return True iff EVERY configured peer is verified self-loopback.

    Fail-closed on empty peer list, unreadable local DB, or any error.
    """
    try:
        peer_list = list(peers) if peers else []
        if not peer_list:
            return False
        local_db_real = _canonical_realpath(db_path)
        if local_db_real is None:
            return False
        if not db_readable_verified and not _check_db_readable(local_db_real):
            return False

        listening_cache: dict[tuple[str, int], bool] = {}
        listen_target = (
            _parse_listen_target(cfg)
            if bool(getattr(cfg, "sync_enable_server", False))
            else None
        )

        for peer in peer_list:
            if not _peer_targets_self_loopback(
                peer,
                local_db_real,
                cfg,
                local_agent_id=local_agent_id,
                listening_cache=listening_cache,
                listen_target=listen_target,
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


def _start_local_sync_server(
    cfg,
    db_path: object = None,
    *,
    db_readable_verified: bool | None = None,
) -> subprocess.Popen | None:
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
    if (
        peers
        and db_readable_verified is not False
        and _should_skip_self_loopback_sync(
            peers=peers,
            db_path=effective_db_path,
            cfg=cfg,
            local_agent_id=None,
            db_readable_verified=bool(db_readable_verified),
        )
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
        db_path=local_db_real,
        cfg=cfg,
        local_agent_id=local_agent_id,
        db_readable_verified=True,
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
    server_proc = _start_local_sync_server(
        cfg,
        db_path=local_db_real or db_path,
        db_readable_verified=local_db_readable,
    )
    if server_proc is not None:
        # Give the server a moment to fully warm up the schema/migrations.
        time.sleep(0.5)

    loop_listening_cache: dict[tuple[str, int], bool] = {}
    loop_listen_target = (
        _parse_listen_target(cfg)
        if server_proc is not None and bool(getattr(cfg, "sync_enable_server", False))
        else None
    )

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
                local_db_real,
                cfg,
                local_agent_id=local_agent_id,
                external_server_listening=(False if server_proc is not None else True),
                listening_cache=loop_listening_cache,
                listen_target=loop_listen_target,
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
