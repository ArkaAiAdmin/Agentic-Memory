"""Pre-commit guard: enforce git worktree hygiene (Rule 16).

Rule 16: one persistent primary worktree for active development. Extra
registered worktrees are rejected unless they are active T3 Code session
worktrees located inside the T3 worktrees directory (default:
``~/.t3/worktrees``, overridable via ``AMI_T3_WORKTREES_DIR``) that exist
on disk, are not prunable, and have been touched within the active TTL
(default: 48 hours, overridable via ``AMI_T3_WORKTREE_TTL_HOURS``).

Orphaned, prunable, stale/abandoned (clean or dirty), and non-T3 parallel
worktrees continue to fail the guard.

Exit 0 = OK, 1 = violation.
Run from repo root: venv/bin/python scripts/check_worktrees.py
"""

from __future__ import annotations

import math
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

DEFAULT_T3_WORKTREE_TTL_HOURS = 48.0
MAX_T3_WORKTREE_TTL_HOURS = 720.0


@dataclass(frozen=True)
class WorktreeEntry:
    path: Path
    prunable: bool = False
    locked: bool = False
    bare: bool = False


def parse_worktree_porcelain(stdout: str) -> list[WorktreeEntry]:
    """Parse ``git worktree list --porcelain`` output into structured entries."""
    entries: list[WorktreeEntry] = []
    current_path: Path | None = None
    prunable = False
    locked = False
    bare = False

    def _flush() -> None:
        nonlocal current_path, prunable, locked, bare
        if current_path is not None:
            entries.append(
                WorktreeEntry(
                    path=current_path,
                    prunable=prunable,
                    locked=locked,
                    bare=bare,
                )
            )
        current_path = None
        prunable = False
        locked = False
        bare = False

    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            _flush()
            continue
        if line.startswith("worktree "):
            _flush()
            current_path = Path(line[len("worktree ") :].strip())
        elif line == "prunable" or line.startswith("prunable "):
            prunable = True
        elif line == "locked" or line.startswith("locked "):
            locked = True
        elif line == "bare":
            bare = True

    _flush()
    return entries


def _resolve_t3_worktrees_root(
    env: dict[str, str] | None = None,
    *,
    primary_repo: Path | None = None,
) -> Path:
    environ = os.environ if env is None else env
    home = environ.get("HOME") or environ.get("USERPROFILE")
    base = Path(home) if home else Path.home()
    default_root = (base / ".t3" / "worktrees").resolve()

    override = (environ.get("AMI_T3_WORKTREES_DIR") or "").strip()
    if not override:
        return default_root

    candidate = Path(override).expanduser().resolve()
    if candidate == candidate.parent:
        return default_root

    repo_ref = (Path.cwd() if primary_repo is None else primary_repo).resolve()
    if repo_ref == candidate or repo_ref.is_relative_to(candidate):
        return default_root

    return candidate


def _resolve_ttl_seconds(env: dict[str, str] | None = None) -> float:
    environ = os.environ if env is None else env
    raw = (environ.get("AMI_T3_WORKTREE_TTL_HOURS") or "").strip()
    if not raw:
        return DEFAULT_T3_WORKTREE_TTL_HOURS * 3600.0
    try:
        hours = float(raw)
        if math.isfinite(hours) and 0 < hours <= MAX_T3_WORKTREE_TTL_HOURS:
            return hours * 3600.0
    except ValueError:
        pass
    return DEFAULT_T3_WORKTREE_TTL_HOURS * 3600.0


def _is_under_root(candidate: Path, root: Path) -> bool:
    try:
        resolved_candidate = candidate.resolve()
        resolved_root = root.resolve()
    except OSError:
        return False
    return resolved_candidate != resolved_root and resolved_candidate.is_relative_to(resolved_root)


def _latest_activity_mtime(wt_path: Path) -> float | None:
    """Return latest mtime across worktree root, .git pointer, and git index."""
    mtimes: list[float] = []
    for candidate in (wt_path, wt_path / ".git"):
        try:
            mtimes.append(candidate.lstat().st_mtime)
        except OSError:
            pass
    try:
        idx_res = subprocess.run(
            ["git", "-C", str(wt_path), "rev-parse", "--git-path", "index"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if idx_res.returncode == 0:
            raw_idx = idx_res.stdout.strip()
            if raw_idx:
                idx_path = Path(raw_idx)
                if not idx_path.is_absolute():
                    idx_path = wt_path / idx_path
                mtimes.append(idx_path.lstat().st_mtime)
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        pass
    return max(mtimes) if mtimes else None


def _is_worktree_dirty(wt_path: Path) -> bool:
    """Return True if the worktree has uncommitted or untracked changes."""
    try:
        res = subprocess.run(
            ["git", "-C", str(wt_path), "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode == 0:
            return bool(res.stdout.strip())
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        pass
    return False


def classify_worktrees(
    entries: list[WorktreeEntry],
    *,
    t3_root: Path | None = None,
    ttl_seconds: float | None = None,
    now: float | None = None,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> tuple[list[WorktreeEntry], list[tuple[WorktreeEntry, str]]]:
    """Classify extra worktrees into (active_t3, violations).

    The first entry (primary worktree) is always allowed.
    """
    primary_repo = entries[0].path if entries else None
    resolved_t3_root = (
        _resolve_t3_worktrees_root(env, primary_repo=primary_repo)
        if t3_root is None
        else t3_root.resolve()
    )
    resolved_ttl = _resolve_ttl_seconds(env) if ttl_seconds is None else ttl_seconds
    current_time = time.time() if now is None else now
    current_cwd = Path.cwd().resolve() if cwd is None else cwd.resolve()

    active_t3: list[WorktreeEntry] = []
    violations: list[tuple[WorktreeEntry, str]] = []

    for entry in entries[1:]:
        wt_path = entry.path
        if entry.prunable:
            violations.append((entry, "prunable/orphaned"))
            continue
        if not wt_path.exists():
            violations.append((entry, "missing on disk (orphaned)"))
            continue
        if not _is_under_root(wt_path, resolved_t3_root):
            dirty_note = ", dirty" if _is_worktree_dirty(wt_path) else ""
            violations.append((entry, f"non-T3 parallel worktree{dirty_note}"))
            continue

        # Worktree is under the T3 worktrees directory; verify it is active.
        try:
            in_current_cwd = current_cwd.is_relative_to(wt_path.resolve())
        except OSError:
            in_current_cwd = False

        if in_current_cwd:
            active_t3.append(entry)
            continue

        last_mtime = _latest_activity_mtime(wt_path)
        if last_mtime is None:
            dirty_note = ", dirty" if _is_worktree_dirty(wt_path) else ""
            violations.append((entry, f"unreadable T3 worktree{dirty_note}"))
            continue

        age_s = current_time - last_mtime
        if age_s > resolved_ttl:
            age_h = age_s / 3600.0
            dirty_note = ", dirty" if _is_worktree_dirty(wt_path) else ""
            violations.append(
                (entry, f"stale T3 worktree ({age_h:.1f}h idle > {resolved_ttl / 3600.0:.0f}h TTL{dirty_note})")
            )
            continue

        active_t3.append(entry)

    return active_t3, violations


def main() -> int:
    # Prune stale metadata first: a removed worktree leaves a prunable
    # registration behind (harmless), so only real parallel worktrees
    # should fail the hook.
    try:
        subprocess.run(
            ["git", "worktree", "prune"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        pass

    try:
        result = subprocess.run(
            ["git", "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return 0

    if result.returncode != 0:
        return 0

    entries = parse_worktree_porcelain(result.stdout)
    if len(entries) <= 1:
        print("OK: single git worktree.")
        return 0

    active_t3, violations = classify_worktrees(entries)
    if violations:
        details = "\n".join(f"  - {entry.path} ({reason})" for entry, reason in violations)
        print(
            f"ERROR: {len(violations)} disallowed git worktree(s) registered (Rule 16).\n"
            f"Keep at most 1 persistent primary worktree; only active T3 Code worktrees\n"
            f"under ~/.t3/worktrees within the active TTL are allowed.\n"
            f"Remove stale/extra worktrees with `git worktree remove <path>` "
            f"(inspect dirty worktrees before removing).\n"
            f"Violations:\n{details}",
            file=sys.stderr,
        )
        return 1

    print(
        f"OK: 1 primary worktree + {len(active_t3)} active T3 Code worktree(s)."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
