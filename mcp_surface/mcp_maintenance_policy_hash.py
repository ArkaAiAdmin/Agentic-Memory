"""Peer-facing admin endpoints for drift-policy hash — MCP tool + router handler."""
from __future__ import annotations

import json
import logging
import math
import os
import socket
import time

from mcp_surface.mcp_instance import mcp  # noqa: F401
from infra.memory_common import configure_logging  # noqa: F401
from infra.infrastructure import (  # noqa: F401
    resolve_active_memory_dir,
)
from mcp_surface.mcp_common import with_audit
from infra.config_drift_policy import resolve_policy
from infra.policy_hash_fetcher import fetch_all_peer_hashes
from infra.policy_hash_cache import (
    load_peer_cache, persist_peer_cache, filter_stale_entries,
)
from infra.policy_hash_diff import dict_diff

logger = logging.getLogger(__name__)


def _resolve_agent_id(policy: object) -> str:
    agent_id = (
        str(getattr(policy, "agent_id", "") or "").strip()
        or os.environ.get("MEMORY_AGENT_ID", "").strip()
    )
    return agent_id or "system"


def _peer_key(peer: dict) -> str:
    return str(peer.get("name") or peer.get("agent_id") or "?")


def _lookup_cached_peer(peer: dict, cache_map: dict) -> dict | None:
    key = _peer_key(peer)
    if key in cache_map:
        return cache_map[key]
    agent_id = peer.get("agent_id")
    if agent_id and agent_id in cache_map:
        return cache_map[agent_id]
    return None


def policy_hash_status(
    *,
    peer_timeout_s: float = 5.0,
    max_concurrent: int = 4,
    cache_ttl_s: float = 60.0,
    force_refresh: bool = False,
    include_full_policy: bool = False,
    since_ts: float | None = None,
) -> str:
    try:
        if isinstance(max_concurrent, bool) or not isinstance(max_concurrent, int) or max_concurrent < 1:
            raise ValueError(f"max_concurrent must be a positive integer, got {max_concurrent!r}")
        if (
            isinstance(peer_timeout_s, bool)
            or not isinstance(peer_timeout_s, (int, float))
            or not math.isfinite(float(peer_timeout_s))
            or peer_timeout_s <= 0
        ):
            raise ValueError(f"peer_timeout_s must be a finite positive number, got {peer_timeout_s!r}")
        if (
            isinstance(cache_ttl_s, bool)
            or not isinstance(cache_ttl_s, (int, float))
            or not math.isfinite(float(cache_ttl_s))
            or cache_ttl_s < 0
        ):
            raise ValueError(f"cache_ttl_s must be a finite non-negative number, got {cache_ttl_s!r}")

        local_policy = resolve_policy()
        local_hash = local_policy.policy_hash()

        try:
            from sync import SyncManager
            sync_status = SyncManager().status()
            peers = sync_status.get("peers", [])
        except Exception:
            peers = []

        now = time.time()
        cache = ({} if force_refresh else load_peer_cache())

        if force_refresh:
            peers_to_query = peers
            cached_for_peers = {}
        else:
            fresh, _stale = filter_stale_entries(cache, cache_ttl_s)
            # Cold-cache fix: query every peer NOT present in fresh cache entries
            # (previously only queried peers in `stale`, which is empty on cold cache).
            peers_to_query = [
                p for p in peers
                if _lookup_cached_peer(p, fresh) is None
            ]
            cached_for_peers = fresh

        sync_token = os.environ.get("MEMORY_SYNC_TOKEN", "")
        fresh_results = (
            fetch_all_peer_hashes(
                peers_to_query,
                timeout_s=peer_timeout_s,
                max_concurrent=max_concurrent,
                sync_token=sync_token,
            )
            if peers_to_query
            else {}
        )

        merged = {}
        for p in peers:
            name = _peer_key(p)
            if name in fresh_results:
                status, latency, body = fresh_results[name]
                body = body if isinstance(body, dict) else {}
                entry = {
                    "status": status,
                    "fetched_at": now,
                    "fetched_via": "live",
                    "latency_s": round(latency, 4),
                    "peer_url": p.get("url", ""),
                    "agent_id": p.get("agent_id", ""),
                    **(
                        {k: v for k, v in body.items() if k != "full_policy"}
                        if not include_full_policy
                        else body
                    ),
                }
                if not include_full_policy and isinstance(body.get("full_policy"), dict):
                    entry["_peer_full_policy"] = body["full_policy"]
            elif (cached_entry := _lookup_cached_peer(p, cached_for_peers)) is not None:
                entry = dict(cached_entry, fetched_via="cache")
            else:
                entry = {
                    "status": "pending",
                    "peer_url": p.get("url", ""),
                    "agent_id": p.get("agent_id", ""),
                }
            merged[name] = entry

        # Persist cache without private scratch key.
        persist_peer_cache({
            name: {k: v for k, v in entry.items() if k != "_peer_full_policy"}
            for name, entry in merged.items()
        })

        aligned, divergent, unreachable, pending = [], [], [], []
        auth_failed, bad_response = [], []
        local_dict = local_policy.to_dict()
        for name, entry in merged.items():
            st = str(entry.get("status", "")).strip().lower()
            peer_hash = entry.get("policy_hash", "")
            if st == "unreachable":
                unreachable.append(name)
            elif st == "auth_failed":
                auth_failed.append(name)
            elif st == "bad_response":
                bad_response.append(name)
            elif st == "pending":
                pending.append(name)
            elif peer_hash and peer_hash == local_hash:
                aligned.append(name)
            elif peer_hash:
                peer_full = entry.get("full_policy") or entry.get("_peer_full_policy")
                if isinstance(peer_full, dict):
                    delta_keys = dict_diff(local_dict, peer_full) or ["policy_hash"]
                else:
                    comparable_peer = {k: entry[k] for k in local_dict if k in entry}
                    comparable_local = {k: local_dict[k] for k in comparable_peer}
                    delta_keys = (
                        dict_diff(comparable_local, comparable_peer)
                        if comparable_peer
                        else ["policy_hash"]
                    ) or ["policy_hash"]
                divergent.append({
                    "name": name,
                    "peer_policy_hash": peer_hash,
                    "local_policy_hash": local_hash,
                    "delta_keys": delta_keys[:20],
                })
            else:
                bad_response.append(name)

        public_peers = [
            {k: v for k, v in entry.items() if k != "_peer_full_policy"}
            for entry in merged.values()
        ]
        out = {
            "schema_version": 1,
            "generated_at": now,
            "local": {
                "host": socket.gethostname(),
                "agent_id": _resolve_agent_id(local_policy),
                "policy_hash": local_hash,
                "scope": local_policy.scope,
            },
            "peers": public_peers,
            "summary": {
                "total_peers": len(merged),
                "aligned": len(aligned),
                "divergent": len(divergent),
                "unreachable": len(unreachable),
                "pending": len(pending),
                "auth_failed": len(auth_failed),
                "bad_response": len(bad_response),
            },
            "divergent_peers": divergent,
            "cache_ttl_s": cache_ttl_s,
        }
        return json.dumps(out, indent=2, default=str)
    except Exception as e:
        logger.warning("Unhandled exception in policy_hash_status: %s", e)
        from mcp_surface.mcp_common import _err, classify_exception
        return _err(classify_exception(e), str(e))


@mcp.tool()
@with_audit("memory_admin_policy_hash")
def memory_admin_policy_hash(*, include_full: bool = False) -> str:
    """Return the local process's drift-policy hash. Used by fleet drift diff."""
    p = resolve_policy()
    body = {
        "policy_hash": p.policy_hash(),
        "scope": p.scope,
        "agent_id": _resolve_agent_id(p),
        "schema_version": 1,
    }
    if include_full:
        body["full_policy"] = p.to_dict()
    return json.dumps(body, indent=2)
