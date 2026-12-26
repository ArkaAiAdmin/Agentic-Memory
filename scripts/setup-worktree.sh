#!/usr/bin/env bash
# Fast, low-disk, low-CPU worktree bootstrap for agentic-memory (Python kernel).
#
# Uses uv with APFS/CoW cloning (UV_LINK_MODE=clone) and a shared cache
# (UV_CACHE_DIR=~/.cache/uv) when available, falling back to stdlib python venv.
# Always exports GIT_LFS_SKIP_SMUDGE=1 so linked worktrees do not duplicate
# 1.4+ GiB of LFS blobs on checkout.
#
# Usage:
#   scripts/setup-worktree.sh [--dry-run] [--force] [--no-dev]

set -euo pipefail

export GIT_LFS_SKIP_SMUDGE=1
export UV_CACHE_DIR="${UV_CACHE_DIR:-$HOME/.cache/uv}"
export UV_LINK_MODE="${UV_LINK_MODE:-clone}"
export RAYON_NUM_THREADS="${RAYON_NUM_THREADS:-1}"
export OMP_NUM_THREADS="${OMP_NUM_THREADS:-1}"

DRY_RUN=0
FORCE=0
INSTALL_DEV=1

for arg in "$@"; do
  case "$arg" in
    --dry-run)
      DRY_RUN=1
      ;;
    --force)
      FORCE=1
      ;;
    --no-dev)
      INSTALL_DEV=0
      ;;
    -h|--help)
      cat <<'EOF'
Usage: scripts/setup-worktree.sh [--dry-run] [--force] [--no-dev]

Bootstrap a Python venv for an agentic-memory worktree using uv clone caching
when available (fallback: python3 -m venv) with GIT_LFS_SKIP_SMUDGE=1.
EOF
      exit 0
      ;;
    *)
      echo "ERROR: unknown argument: $arg" >&2
      exit 2
      ;;
  esac
done

WORKTREE_ROOT="$(git rev-parse --show-toplevel)"
VENV_DIR="$WORKTREE_ROOT/venv"
TARGET_SPEC="$WORKTREE_ROOT"
if [[ "$INSTALL_DEV" -eq 1 ]]; then
  TARGET_SPEC="${WORKTREE_ROOT}[dev]"
fi

if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "DRY RUN: worktree=$WORKTREE_ROOT"
  echo "  GIT_LFS_SKIP_SMUDGE=$GIT_LFS_SKIP_SMUDGE"
  echo "  UV_CACHE_DIR=$UV_CACHE_DIR"
  echo "  UV_LINK_MODE=$UV_LINK_MODE"
  if command -v uv >/dev/null 2>&1; then
    echo "  installer=uv ($(command -v uv))"
    echo "  would run: uv venv --python \"${AMI_PYTHON:->=3.11}\" \"$VENV_DIR\""
    echo "  would run: uv pip install --python \"$VENV_DIR/bin/python\" -e \"$TARGET_SPEC\""
  else
    PY_BIN="${AMI_PYTHON:-python3}"
    echo "  installer=venv fallback (uv not found)"
    echo "  would run: $PY_BIN -m venv \"$VENV_DIR\""
    echo "  would run: \"$VENV_DIR/bin/python\" -m pip install -e \"$TARGET_SPEC\""
  fi
  exit 0
fi

# Skip work if an existing healthy venv (>=3.11) is already present unless --force.
if [[ "$FORCE" -eq 0 && -x "$VENV_DIR/bin/python" ]]; then
  if "$VENV_DIR/bin/python" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" 2>/dev/null; then
    echo "OK: reusing existing venv at $VENV_DIR (GIT_LFS_SKIP_SMUDGE=1)."
    exit 0
  fi
  echo "WARN: existing venv at $VENV_DIR is unhealthy or <3.11; rebuilding." >&2
  FORCE=1
fi

if [[ "$FORCE" -eq 1 && ( -e "$VENV_DIR" || -L "$VENV_DIR" ) ]]; then
  rm -rf "$VENV_DIR"
fi

if command -v uv >/dev/null 2>&1; then
  echo "Bootstrapping $VENV_DIR with uv (cache=$UV_CACHE_DIR, link-mode=$UV_LINK_MODE)..."
  mkdir -p "$UV_CACHE_DIR"
  if [[ -n "${AMI_PYTHON:-}" ]]; then
    uv venv --python "$AMI_PYTHON" "$VENV_DIR"
  else
    uv venv --python ">=3.11" "$VENV_DIR"
  fi
  uv pip install --python "$VENV_DIR/bin/python" -e "$TARGET_SPEC"
else
  PY_BIN="${AMI_PYTHON:-python3}"
  if ! command -v "$PY_BIN" >/dev/null 2>&1; then
    echo "ERROR: neither uv nor $PY_BIN found on PATH." >&2
    exit 1
  fi
  echo "uv not found; falling back to $PY_BIN -m venv at $VENV_DIR..."
  "$PY_BIN" -m venv "$VENV_DIR"
  "$VENV_DIR/bin/python" -m pip install --upgrade pip
  "$VENV_DIR/bin/python" -m pip install -e "$TARGET_SPEC"
fi

"$VENV_DIR/bin/python" -c "import sys; assert sys.version_info >= (3, 11), sys.version; print(f'OK: worktree venv ready ({sys.version.split()[0]})')"
echo "Note: GIT_LFS_SKIP_SMUDGE=1 was set. Run 'pnpm install --frozen-lockfile --prefer-offline' only if editing ide/."
