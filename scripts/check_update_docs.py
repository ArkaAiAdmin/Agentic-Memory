"""Pre-commit guard: Rule 24 — generated kernel docs and IDE tool contract match live code.

Runs the kernel-only doc generation targets explicitly (skipping mutating
`update-ide-tools` so `ide/` is never written during kernel checks), then runs
`scripts/gen_ide_memory_tools.py --check` read-only to verify IDE toolNames.ts
parity with `tool_registry.py`.

Fails if regeneration modified any tracked kernel file relative to the staged
tree. Purely staged changes (`M ` / `A ` / `D `) are the user's intended commit
and are not drift — only worktree-vs-index deltas (` M`, `MM`, `AM`, ...) count.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

KERNEL_DOC_TARGETS = (
    "update-agents-md",
    "update-architecture",
    "update-mcp-tools",
    "update-readme",
    "update-mcp-surface",
    "update-schema",
    "update-config",
    "update-repowiki",
)


def main() -> int:
    repo = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
    )
    if repo.returncode != 0:
        # Not in a git repo — nothing to guard.
        return 0
    top = repo.stdout.strip()
    top_path = Path(top)

    make = shutil.which("make") or "make"
    regen = subprocess.run(
        [make, *KERNEL_DOC_TARGETS],
        cwd=top,
        capture_output=True,
        text=True,
    )
    if regen.returncode != 0:
        print(
            "ERROR: kernel doc regeneration failed.\n" + (regen.stderr or regen.stdout),
            file=sys.stderr,
        )
        return 1

    # Read-only IDE parity guard (replaces mutating `update-ide-tools` target).
    ide_guard = subprocess.run(
        [sys.executable, str(top_path / "scripts" / "gen_ide_memory_tools.py"), "--check"],
        cwd=top,
        capture_output=True,
        text=True,
    )
    if ide_guard.returncode != 0:
        print(ide_guard.stderr or ide_guard.stdout, file=sys.stderr)
        return 1

    # Did regeneration change any tracked kernel file? Untracked (`??`) and ignored
    # (`!!`) files are noise; `ide` is verified read-only by gen_ide_memory_tools.py --check;
    # dirty working trees inside external submodules (e.g. eval/longmemeval_v2) are unrelated
    # to kernel doc generation.
    status = subprocess.run(
        ["git", "status", "--porcelain", "--ignore-submodules=dirty"],
        cwd=top,
        capture_output=True,
        text=True,
    )
    if status.returncode != 0:
        print(
            "ERROR: git status failed during Rule 24 doc drift check.\n"
            + (status.stderr or status.stdout),
            file=sys.stderr,
        )
        return 1

    def _porcelain_path(line: str) -> str:
        raw = line[3:].strip()
        if " -> " in raw:
            raw = raw.split(" -> ", 1)[1].strip()
        return raw.strip('"').rstrip("/")

    changed = [
        ln for ln in status.stdout.splitlines()
        if len(ln) > 3
        and ln[1] != " "
        and not ln.startswith(("??", "!!"))
        and _porcelain_path(ln) != "ide"
    ]
    if not changed:
        return 0

    print(
        "ERROR: Generated docs drifted from code (Rule 24).\n"
        "  Run `make update-docs`, then `git add` the refreshed doc files "
        "and re-stage your commit.\n"
        "  Changed files:\n"
        + "\n".join(f"    {ln}" for ln in changed),
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
