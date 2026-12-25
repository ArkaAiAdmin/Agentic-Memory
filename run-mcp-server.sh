#!/usr/bin/env bash
# Local MCP server runner for the agentic-memory live config.
# Independent of the shippable package at ~/Desktop/agentic-memory-shippable/.
#
# Routes:
#  * cli.py:               local server entry point
#  * mcp_instance/mcp_tools/memory_mcp:  all loaded from CWD (root-level files, bare imports)
set -euo pipefail

CONFIG_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_PY="${CONFIG_ROOT}/venv/bin/python"

if [[ ! -x "${VENV_PY}" ]]; then
    echo "FATAL: live-config venv python not found at ${VENV_PY}" >&2
    exit 1
fi

export MEMORY_DB_PATH="${MEMORY_DB_PATH:-${CONFIG_ROOT}/memory/memory.db}"
export MEMORY_LOCAL_DIR="${MEMORY_LOCAL_DIR:-${CONFIG_ROOT}/memory}"
export PYTHONPATH="${CONFIG_ROOT}:${PYTHONPATH:-}"

# Multiple IDE/agent clients may run separate stdio MCP servers concurrently;
# SQLite WAL + write_journal CQRS keep multi-client access safe.
# Set MEMORY_MCP_SINGLETON=1 to enforce the opt-in single-instance lock.
if [[ $# -gt 0 ]]; then
    exec "${VENV_PY}" "${CONFIG_ROOT}/cli.py" "server" "$@"
else
    exec "${VENV_PY}" "${CONFIG_ROOT}/cli.py" "server"
fi
