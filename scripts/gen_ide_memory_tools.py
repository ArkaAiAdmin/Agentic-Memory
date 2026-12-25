#!/usr/bin/env python3
"""Generate or verify TypeScript toolNames definitions from tool_registry.py.

Usage:
    venv/bin/python scripts/gen_ide_memory_tools.py          # write toolNames.ts
    venv/bin/python scripts/gen_ide_memory_tools.py --check  # read-only parity check
"""

from __future__ import annotations

import argparse
import difflib
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

IDE_TOOL_NAMES_PATH = (
    REPO_ROOT
    / "ide"
    / "packages"
    / "memory-bridge"
    / "src"
    / "__generated__"
    / "toolNames.ts"
)

# Core tools invoked directly by ide/packages/memory-bridge/src/*.ts
IDE_BRIDGE_CORE_TOOLS = frozenset({
    "memory_search",
    "memory_save",
    "memory_note",
    "memory_audit",
    "memory_share",
    "memory_graph",
    "memory_session_start",
    "memory_session_end",
    "memory_review_beliefs",
    "memory_recall_context",
    "memory_coordinate",
    "memory_skills",
})

# FP-015: 4 ADMIN tools currently invoked by ide/packages/memory-bridge/src/*.ts
# via POST /api/v1/tools/call (must match infra/api_server.py:_IDE_ADMIN_TOOL_ALLOWLIST).
IDE_BRIDGE_ADMIN_ALLOWLIST = frozenset({
    "memory_graph_traverse",
    "memory_compact",
    "memory_check_contradictions",
    "memory_maintenance",
})


def _load_tool_registry():
    import tool_registry

    return tool_registry


def render_ts() -> str:
    tool_registry = _load_tool_registry()
    core_list_json = json.dumps(tool_registry.CORE_TOOLS, indent=2)
    admin_list_json = json.dumps(tool_registry.ADMIN_TOOLS, indent=2)
    deprecated_list_json = json.dumps(tool_registry.DEPRECATED, indent=2)

    return f"""/**
 * AUTO-GENERATED from tool_registry.py by scripts/gen_ide_memory_tools.py
 * DO NOT EDIT MANUALLY.
 */

export const CORE_TOOL_NAMES = {core_list_json} as const;

export type CoreToolName = typeof CORE_TOOL_NAMES[number];

export const ADMIN_TOOL_NAMES = {admin_list_json} as const;

export type AdminToolName = typeof ADMIN_TOOL_NAMES[number];

export const DEPRECATED_TOOL_NAMES = {deprecated_list_json} as const;

export type DeprecatedToolName = typeof DEPRECATED_TOOL_NAMES[number];
"""


def generate_ts(out_file: Path | None = None) -> Path:
    target = out_file or IDE_TOOL_NAMES_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_ts(), encoding="utf-8")
    return target


def verify_ide_contract() -> None:
    tool_registry = _load_tool_registry()
    core = set(tool_registry.CORE_TOOLS)
    admin = set(tool_registry.ADMIN_TOOLS)
    deprecated = set(tool_registry.DEPRECATED)

    missing_core = sorted(IDE_BRIDGE_CORE_TOOLS - core)
    if missing_core:
        raise RuntimeError(
            f"IDE contract violation: memory-bridge core tools not in CORE_TOOLS: {missing_core}"
        )

    missing_admin = sorted(IDE_BRIDGE_ADMIN_ALLOWLIST - admin)
    if missing_admin:
        raise RuntimeError(
            f"IDE contract violation: FP-015 allowlisted tools not in ADMIN_TOOLS: {missing_admin}"
        )

    misplaced_core = sorted(IDE_BRIDGE_ADMIN_ALLOWLIST & core)
    if misplaced_core:
        raise RuntimeError(
            f"IDE contract violation: FP-015 allowlisted tools unexpectedly in CORE_TOOLS: {misplaced_core}"
        )

    deprecated_overlap = sorted((IDE_BRIDGE_CORE_TOOLS | IDE_BRIDGE_ADMIN_ALLOWLIST) & deprecated)
    if deprecated_overlap:
        raise RuntimeError(
            f"IDE contract violation: memory-bridge invokes DEPRECATED tools: {deprecated_overlap}"
        )

    from infra.api_server import _IDE_ADMIN_TOOL_ALLOWLIST

    if IDE_BRIDGE_ADMIN_ALLOWLIST != _IDE_ADMIN_TOOL_ALLOWLIST:
        raise RuntimeError(
            "IDE contract violation: IDE_BRIDGE_ADMIN_ALLOWLIST "
            f"{sorted(IDE_BRIDGE_ADMIN_ALLOWLIST)} != infra.api_server._IDE_ADMIN_TOOL_ALLOWLIST "
            f"{sorted(_IDE_ADMIN_TOOL_ALLOWLIST)}"
        )


def check_ide_parity(ts_path: Path | None = None) -> tuple[bool, str]:
    """Read-only parity check against IDE toolNames.ts and tool_registry.py."""
    verify_ide_contract()
    target = ts_path or IDE_TOOL_NAMES_PATH
    if not target.is_file():
        if ts_path is None and (REPO_ROOT / "ide" / "packages").is_dir():
            return (
                False,
                f"ERROR: ide/packages exists but {target} is missing (fail-closed IDE parity check).",
            )
        return (
            True,
            f"IDE tool contract verified; {target.name} absent (skipped file parity check).",
        )

    expected = render_ts()
    actual = target.read_text(encoding="utf-8")
    if actual != expected:
        diff = "".join(
            difflib.unified_diff(
                actual.splitlines(keepends=True),
                expected.splitlines(keepends=True),
                fromfile=f"{target} (disk)",
                tofile="tool_registry.py (generated)",
                n=3,
            )
        )
        return (
            False,
            "ERROR: IDE toolNames.ts drifted from tool_registry.py "
            "(read-only check; do not mutate ide/ from kernel-only runs).\n"
            + diff,
        )

    return (
        True,
        f"IDE toolNames.ts parity verified (read-only: {len(IDE_BRIDGE_CORE_TOOLS)} core + "
        f"{len(IDE_BRIDGE_ADMIN_ALLOWLIST)} FP-015 admin allowlisted).",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate or read-only verify IDE TypeScript toolNames.ts from tool_registry.py."
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Validate parity read-only without writing to ide/.",
    )
    args = parser.parse_args(argv)

    if args.check:
        try:
            ok, msg = check_ide_parity()
        except RuntimeError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        stream = sys.stdout if ok else sys.stderr
        print(msg, file=stream)
        return 0 if ok else 1

    verify_ide_contract()
    ts_path = generate_ts()
    try:
        rel = ts_path.relative_to(REPO_ROOT)
    except ValueError:
        rel = ts_path
    print(f"Generated {rel} and verified IDE tool contract.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
