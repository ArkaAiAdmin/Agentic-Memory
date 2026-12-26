#!/usr/bin/env python3
"""Regenerate docs/_meta.json from the single canonical live-code gatherer.

Reads all live meta from agents_md_generator.get_meta_for_json() (which
itself calls gather()), overlays onto existing _meta.json preserving
non-computed fields (provenance block, timestamps), and writes back only when
computed fields change, required timestamps are missing, or --touch-dates is set.

Usage:
    python scripts/gen_doc_meta.py [--touch-dates] [--meta-path PATH]
"""

from __future__ import annotations

import argparse
import copy
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
for _p in (str(REPO_ROOT / "scripts"), str(REPO_ROOT / "infra")):
    if _p not in sys.path:
        sys.path.append(_p)

from agents_md_generator import get_meta_for_json  # sole source of truth
from scripts._repo_walk import get_pytest_test_count  # noqa: E402
from verify_doc_meta import _parse_iso_date

META_PATH = REPO_ROOT / "docs" / "_meta.json"

# Canonical live fields — must match keys returned by get_meta_for_json()
# plus pytest-collected num_tests.
KNOWN_META_FIELDS = [
    "schema_version",
    "num_migrations",
    "num_mcp_modules",
    "num_core_tools",
    "num_admin_tools",
    "num_deprecated_tools",
    "num_total_tools",
    "num_cron_scripts",
    "num_hooks",
    "num_tests",
    "num_test_files",
    "num_test_functions",
    "num_tables_visible",
    "loc_production",
    "loc_test",
    "loc_total",
]

PROVENANCE_BLOCK = {
    "hard_rule_4_auto_gen_key": "hard_rule_4",
    "hard_rule_6_auto_gen_key": "hard_rule_6",
    "schema_doc": "docs/architecture.md",
    "mcp_doc": "docs/MCP_SURFACE.md",
    "truth_rank_1": "_meta.json (machine-enforced)",
    "truth_rank_2": "AGENTS.md hard-rule spans (via agents_md_generator.py -> gen_doc_meta.py)",
    "truth_rank_3": "docs/MCP_SURFACE.md + docs/architecture.md (manual, cross-check via gen_schema_doc.py)",
    "num_total_tools_note": "111 unique = len(set(CORE_TOOLS) | set(ADMIN_TOOLS) | set(DEPRECATED)) = 19 CORE + 92 ADMIN (3 DEPRECATED are a subset of ADMIN).",
}


def _utc_today() -> str:
    """Return today's date in UTC as an ISO YYYY-MM-DD string."""
    return datetime.now(timezone.utc).date().isoformat()


def _build_num_total_tools_note(meta: dict) -> str:
    """Build the canonical provenance note for tool counts."""
    total = meta.get("num_total_tools")
    core = meta.get("num_core_tools")
    admin = meta.get("num_admin_tools")
    deprecated = meta.get("num_deprecated_tools")
    if all(v is not None for v in (total, core, admin, deprecated)):
        return (
            f"{total} unique = len(set(CORE_TOOLS) | set(ADMIN_TOOLS) | set(DEPRECATED)) = "
            f"{core} CORE + {admin} ADMIN ({deprecated} DEPRECATED are a subset of ADMIN)."
        )
    return PROVENANCE_BLOCK["num_total_tools_note"]


def _collect_pytest_count(no_cache: bool = False) -> int | None:
    """Return total collected pytest tests under eval/ using fail-closed SHA-256 cache."""
    count, _err = get_pytest_test_count(REPO_ROOT, no_cache=no_cache)
    return count


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Regenerate docs/_meta.json deterministically from live code."
    )
    parser.add_argument(
        "--touch-dates",
        action="store_true",
        default=False,
        help="Refresh last_verified and provenance.last_meta_regenerated even if metrics are unchanged.",
    )
    parser.add_argument(
        "--meta-path",
        type=Path,
        default=None,
        help="Target _meta.json path (defaults to docs/_meta.json).",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        default=False,
        help="Bypass the SHA-256 eval test-count cache.",
    )
    return parser.parse_args(argv)


def main(
    argv: list[str] | None = None,
    *,
    gather_data: dict | None = None,
    test_count_override: int | None = None,
    test_count_result: tuple[int | None, str] | None = None,
) -> int:
    args = _parse_args(argv)
    meta_path = args.meta_path if args.meta_path is not None else META_PATH

    live = (
        get_meta_for_json()
        if gather_data is None
        else get_meta_for_json(gather_data=gather_data)
    )
    if test_count_result is not None:
        collected, _err = test_count_result
    elif test_count_override is not None:
        collected = test_count_override
    elif args.no_cache:
        collected = _collect_pytest_count(no_cache=True)
    else:
        collected = _collect_pytest_count()
    if collected is not None:
        live["num_tests"] = collected

    existing_text: str | None = None
    existing_meta: dict | None = None
    if meta_path.exists():
        existing_text = meta_path.read_text(encoding="utf-8")
        existing_meta = json.loads(existing_text)

    meta: dict = copy.deepcopy(existing_meta) if existing_meta is not None else {}

    for field in KNOWN_META_FIELDS:
        if live.get(field) is not None:
            meta[field] = live[field]

    existing_prov_raw = (
        existing_meta.get("provenance") if existing_meta is not None else None
    )
    existing_prov: dict = (
        existing_prov_raw if isinstance(existing_prov_raw, dict) else {}
    )
    existing_last_verified = (
        existing_meta.get("last_verified") if existing_meta is not None else None
    )
    existing_last_regen = existing_prov.get("last_meta_regenerated")

    if "provenance" not in meta or not isinstance(meta["provenance"], dict):
        meta["provenance"] = {}
    for k, v in PROVENANCE_BLOCK.items():
        if k == "num_total_tools_note":
            meta["provenance"][k] = _build_num_total_tools_note(meta)
        else:
            meta["provenance"].setdefault(k, v)

    metrics_changed = existing_meta is None or any(
        meta.get(field) != existing_meta.get(field) for field in KNOWN_META_FIELDS
    )
    non_ts_existing_prov = {
        k: v for k, v in existing_prov.items() if k != "last_meta_regenerated"
    }
    non_ts_new_prov = {
        k: v for k, v in meta["provenance"].items() if k != "last_meta_regenerated"
    }
    provenance_changed = non_ts_new_prov != non_ts_existing_prov
    dates_missing = (
        _parse_iso_date(existing_last_verified) is None
        or _parse_iso_date(existing_last_regen) is None
    )

    should_stamp_dates = (
        args.touch_dates
        or existing_meta is None
        or metrics_changed
        or provenance_changed
        or dates_missing
    )
    if should_stamp_dates:
        today_utc = _utc_today()
        meta["last_verified"] = today_utc
        meta["provenance"]["last_meta_regenerated"] = today_utc
    else:
        meta["last_verified"] = existing_last_verified
        meta["provenance"]["last_meta_regenerated"] = existing_last_regen

    rendered = json.dumps(meta, indent=2) + "\n"
    if existing_text is not None and existing_text == rendered:
        print(
            f"Unchanged {meta_path} (preserved last_verified={meta['last_verified']})"
        )
        return 0

    meta_path.parent.mkdir(parents=True, exist_ok=True)
    meta_path.write_text(rendered, encoding="utf-8")
    print(f"Updated {meta_path} (last_verified={meta['last_verified']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
