"""Hot-patch the tier table at runtime.

Provides apply_tier_overrides_from_toml() as a callable function
that diffs [drift_tiers] from TOML data against the live _FLAG_TIERS,
applies additive changes, optionally removes overrides, and audits.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Optional

from infra.config_drift import (
    DriftSeverity,
    _FLAG_TIERS,
    _HARDCODE_DEFAULTS,
    _drift_cache_lock,
    clear_drift_report_cache,
)
from infra.config_drift_audit import append_audit_event, AuditEvent
from infra.config_drift_policy import resolve_policy

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TierPatch:
    env_key: str
    new_tier: Optional[DriftSeverity]
    source: str = "toml"


@dataclass(frozen=True)
class TierPatchResult:
    patched: list[TierPatch]
    rejected: list[tuple[str, str, str]]
    timestamped_at: float


def apply_tier_overrides_from_toml(
    toml_data: dict,
    *,
    audit_path: str | None = None,
    audit_enabled: bool = True,
    strict: bool = False,
) -> TierPatchResult:
    overrides = toml_data.get("drift_tiers") or {}
    candidate_overrides: dict[str, Optional[DriftSeverity]] = {}
    rejected: list[tuple[str, str, str]] = []

    # 1. Validate all overrides locally BEFORE mutating global state or auditing.
    for key, value in overrides.items():
        env_key = key.strip().upper()
        if not env_key:
            rejected.append((key, str(value), "empty key"))
            if not strict:
                logger.warning("tier_patch: rejected %r", (key, str(value), "empty key"))
            continue

        if str(value).strip() == "":
            # Empty-string override = "remove the override for this flag".
            candidate_overrides[env_key] = None
            continue

        value_lower = str(value).strip().lower()
        tier = None
        for s in DriftSeverity:
            if s.value == value_lower:
                tier = s
                break
        if tier is None:
            rejected.append((env_key, str(value), f"unknown tier {value!r}"))
            if not strict:
                logger.warning(
                    "tier_patch: rejected %r",
                    (env_key, str(value), f"unknown tier {value!r}"),
                )
            continue

        candidate_overrides[env_key] = tier

    # Fail closed with ZERO mutation and ZERO audit events in strict mode.
    if strict and rejected:
        raise ValueError(f"tier override(s) rejected: {rejected}")

    # 2. Build the target tier table from hardcoded defaults + validated overrides.
    target_tiers: dict[str, DriftSeverity] = dict(_HARDCODE_DEFAULTS)
    for env_key, maybe_tier in candidate_overrides.items():
        if maybe_tier is None:
            if env_key in _HARDCODE_DEFAULTS:
                target_tiers[env_key] = _HARDCODE_DEFAULTS[env_key]
            else:
                target_tiers.pop(env_key, None)
        else:
            target_tiers[env_key] = maybe_tier

    # 3. Swap _FLAG_TIERS atomically under _drift_cache_lock and compute exact diff.
    with _drift_cache_lock:
        prev_tiers = dict(_FLAG_TIERS)
        _FLAG_TIERS.clear()
        _FLAG_TIERS.update(target_tiers)
        clear_drift_report_cache()

    patched: list[TierPatch] = []
    for env_key in sorted(set(prev_tiers) | set(target_tiers)):
        prev_val = prev_tiers.get(env_key)
        new_val = target_tiers.get(env_key)
        if prev_val == new_val:
            continue
        is_removal = (
            new_val is None
            or candidate_overrides.get(env_key, DriftSeverity.NEUTRAL) is None
            or (env_key in _HARDCODE_DEFAULTS and new_val == _HARDCODE_DEFAULTS[env_key] and env_key not in candidate_overrides)
        )
        patched.append(
            TierPatch(
                env_key=env_key,
                new_tier=None if is_removal else new_val,
                source="toml",
            )
        )

    if audit_enabled and patched:
        try:
            policy = resolve_policy()
            append_audit_event(AuditEvent(
                timestamp=time.time(),
                scope=policy.scope,
                decision="tier_patch_applied",
                tier="",
                flag="policy_global",
                mode="",
                policy_hash=policy.policy_hash(),
                extra={
                    "patched_count": len(patched),
                    "rejected_count": len(rejected),
                    "patched": [(p.env_key, (p.new_tier.value if p.new_tier else None)) for p in patched],
                    "rejected": rejected,
                },
            ), audit_path=audit_path)
        except Exception as e:
            logger.warning("tier_patch: audit emit failed: %s", e)

    return TierPatchResult(patched=patched, rejected=rejected, timestamped_at=time.time())
