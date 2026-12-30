#!/usr/bin/env python3
"""Contract & byte-budget regression tests for the 19 CORE_TOOLS MCP schemas.

CW-R1-K2 compressed redundant prose in CORE_TOOLS docstrings while keeping
every tool name and inputSchema contract identical. This test verifies:
  1. Exact count (19) and exact tool names matching tool_registry.CORE_TOOLS.
  2. Exact structural equality of every inputSchema (property keys, required
     fields, additionalProperties, and canonical full-JSON SHA-256 covering
     every nested type, enum, default, and anyOf).
  3. Non-empty descriptions retaining critical operational/security caveats.
  4. Serialized byte budgets stay below tight regression ceilings:
       - Baseline before CW-R1-K2: compact=22203 B, desc=10843 B, max_desc=1530 B
       - After CW-R1-K2:           compact=14958 B, desc=3905 B,  max_desc=646 B
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

_WORKTREE = Path(__file__).resolve().parent.parent

# Tight regression ceilings (leaves modest wording headroom, catches prose bloat)
MAX_TOTAL_COMPACT_BYTES = 15500
MAX_TOTAL_DESC_BYTES = 4500
MAX_PER_TOOL_DESC_BYTES = 750

# Canonical inputSchema contract snapshot captured pre-CW-R1-K2.
EXPECTED_SCHEMAS: dict[str, dict] = {
    "memory_advanced": {
        "required": ["kwargs", "operation"],
        "additionalProperties": "__UNSET__",
        "properties": ["kwargs", "operation", "tenant_id"],
        "schema_sha256": "ada48f0bfaf6f6dc70e066ae4bd03c8a07a047741f19ec65b0c085a82ecfd5ae",
    },
    "memory_audit": {
        "required": [],
        "additionalProperties": "__UNSET__",
        "properties": ["hours", "include_errors", "limit"],
        "schema_sha256": "226c18dc8cd35cc6b388107cd237b2a386a76528de3b8e1033d6d675272a4761",
    },
    "memory_coordinate": {
        "required": [],
        "additionalProperties": "__UNSET__",
        "properties": [
            "action", "assigned_to", "description", "file_path", "key",
            "message_type", "payload", "project_id", "status", "task_id",
            "task_type", "to_agent", "value",
        ],
        "schema_sha256": "920f9cf3ca0040680bc1e319ccf52363a961b9e2d8432927716548085b0d6c80",
    },
    "memory_curate_autosave": {
        "required": [],
        "additionalProperties": "__UNSET__",
        "properties": ["action", "category", "end_date", "note_ids", "start_date"],
        "schema_sha256": "e48e68f909351778f26f5929b216dbf2568453bfa8531a8714b94808f218b045",
    },
    "memory_graph": {
        "required": ["kwargs"],
        "additionalProperties": "__UNSET__",
        "properties": ["action", "edge_patterns", "kwargs", "max_depth", "query", "start", "tenant_id"],
        "schema_sha256": "f26ab6774eb9b304eeeed11c7acddb79ca098c6a002d26c80885c350dd0b70a4",
    },
    "memory_health_check": {
        "required": [],
        "additionalProperties": "__UNSET__",
        "properties": ["format"],
        "schema_sha256": "880d3b2b1c0c61f027328bbaabc14fb13fcd89081fdbad1f06139e3c650ba726",
    },
    "memory_list_revisions": {
        "required": [],
        "additionalProperties": "__UNSET__",
        "properties": ["limit", "memory_id", "revision_type"],
        "schema_sha256": "682d0ecb07b576ac8deea5eb1c51a3839b3cac8606f2daf8e43ba32f82328e97",
    },
    "memory_note": {
        "required": ["kwargs", "note_id"],
        "additionalProperties": "__UNSET__",
        "properties": [
            "action", "additions", "category", "content", "deletions",
            "importance", "kwargs", "note_id", "rationale", "tags",
            "tenant_id", "title_slug",
        ],
        "schema_sha256": "fac28c1688dbdd5128bdb7a60ae47dc3fe953c5d307a035fd2ef9b159e04a8b4",
    },
    "memory_organize": {
        "required": [],
        "additionalProperties": "__UNSET__",
        "properties": ["confirm", "dry_run", "target"],
        "schema_sha256": "1c7abe21f5c70477ee1343cb39813730186ebc5b114425f2dc41b7cad76f8382",
    },
    "memory_profile": {
        "required": [],
        "additionalProperties": "__UNSET__",
        "properties": ["action", "agent_id"],
        "schema_sha256": "f9dceefa9867467aba8ea81da7d70a736a96cf7e8229cbeeb42215e7fa4539b7",
    },
    "memory_recall_context": {
        "required": ["kwargs"],
        "additionalProperties": "__UNSET__",
        "properties": [
            "action", "days_recent", "deep_rerank", "include_global",
            "include_high_importance", "include_pinned", "include_recent_digests",
            "include_user_profile", "kwargs", "limit", "query", "session_id",
        ],
        "schema_sha256": "c1384d1bbb7f66bd1e4ec4f5cfd4a8424686112f69765709b169dce5513cb825",
    },
    "memory_record_ctr_feedback": {
        "required": ["id", "query_id"],
        "additionalProperties": "__UNSET__",
        "properties": ["action", "id", "query_id", "ranking_params", "returned_at", "source"],
        "schema_sha256": "f40a03fdb7d01a2fc570b86bfae7c47fc3cf52fc236a93c5e715bcea2c77b438",
    },
    "memory_review_beliefs": {
        "required": ["kwargs"],
        "additionalProperties": "__UNSET__",
        "properties": ["belief_status", "kwargs", "limit", "min_confidence", "older_than_days", "tenant_id"],
        "schema_sha256": "64552ba45da8600c9e8eb23894d558d2a15f6ed3067eee9f481ac15fb9c0ac0a",
    },
    "memory_save": {
        "required": ["content", "kwargs"],
        "additionalProperties": "__UNSET__",
        "properties": [
            "category", "content", "idempotency_key", "importance",
            "is_global", "kwargs", "pinned", "safety_wiring", "tags", "title_slug",
        ],
        "schema_sha256": "0c2f55094ec423d68df5d8a4dbf6872cf2d2bbb802fe6526b6dbdd586a569734",
    },
    "memory_search": {
        "required": ["query"],
        "additionalProperties": "__UNSET__",
        "properties": [
            "belief_status", "category", "epistemic_source", "fact_type",
            "include_global", "light", "limit", "memory_source", "mode",
            "project", "query", "rerank", "shared_with_me", "tags", "tenant_id",
        ],
        "schema_sha256": "d230d0695a013b11a1137b99a5e391486bac235419b106759106f625069fa2e7",
    },
    "memory_session_end": {
        "required": [],
        "additionalProperties": "__UNSET__",
        "properties": ["session_id", "summary"],
        "schema_sha256": "b05928931ffc47531bc02d7c8bb6867dd6f8ab875c09e23295b2c74df967db43",
    },
    "memory_session_start": {
        "required": [],
        "additionalProperties": "__UNSET__",
        "properties": ["query"],
        "schema_sha256": "7583797af5e152b59f89f758340b8b1afcc27dd00402d2a2481dd1581c4458b1",
    },
    "memory_share": {
        "required": [],
        "additionalProperties": "__UNSET__",
        "properties": ["action", "note_id", "share_with"],
        "schema_sha256": "20a5d6f666461896322f6cd9495a6d0a17397529e08f8d9add1d18717c45be4c",
    },
    "memory_skills": {
        "required": ["kwargs"],
        "additionalProperties": "__UNSET__",
        "properties": [
            "action", "dry_run", "kwargs", "lesson_slug", "limit",
            "memory_id", "primary_triggers", "secondary_triggers",
            "since", "skill_name",
        ],
        "schema_sha256": "2e2ce807e850f013825704ab2cb207f1d49dafa9738891f26a0e433263875da9",
    },
}

# Critical operational and security caveats that must survive description trimming.
REQUIRED_CAVEAT_MARKERS: dict[str, tuple[str, ...]] = {
    "memory_advanced": ("confirm=True", "purge_expired", "okf_export", "crdt_sync"),
    "memory_coordinate": ("create_task", "update_task_status", "lock_file", "get_project_state", "ack"),
    "memory_note": ("supersede", "patch", "revert_supersede", "rationale"),
    "memory_organize": ("safe_default", "full", "confirm", "dry_run"),
    "memory_recall_context": ("MPS", "MEMORY_RERANKER_MPS_ENABLED=1", "MEMORY_RERANKER_DISABLED"),
    "memory_record_ctr_feedback": ("ctr_feedback", "memory_reinforce"),
    "memory_save": ("SEC-015", "UUIDv4"),
    "memory_search": ("CQRS", "fts|hybrid|semantic|facts|graph"),
}


def _collect_core_tools(tmp_path: Path) -> tuple[list[str], dict[str, dict]]:
    """Reflect CORE_TOOLS from this exact worktree inside an isolated subprocess."""
    script = r"""
import json, os, sys
wt = os.path.realpath(sys.argv[1])
sys.path.insert(0, wt)
import memory_mcp
# memory_mcp inserts ~/.config/agentic-memory at sys.path[0]; keep this worktree first.
main_dir = os.path.realpath(os.path.expanduser("~/.config/agentic-memory"))
if main_dir != wt:
    sys.path[:] = [wt] + [p for p in sys.path if os.path.realpath(p or ".") not in (main_dir, wt)]
import tool_registry
import mcp_surface.mcp_instance as mi
assert os.path.realpath(mi.__file__).startswith(wt), f"Loaded wrong checkout: {mi.__file__}"
core = list(tool_registry.CORE_TOOLS)
core_set = set(core)
tools = {}
for t in memory_mcp.mcp._tool_manager.list_tools():
    if t.name in core_set:
        tools[t.name] = {
            "name": t.name,
            "description": t.description,
            "inputSchema": t.parameters,
        }
print("__JSON_START__")
print(json.dumps({"core": core, "tools": tools}, sort_keys=True, ensure_ascii=False))
"""
    env = os.environ.copy()
    env["MEMORY_DATA_DIR"] = str(tmp_path)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [sys.executable, "-c", script, str(_WORKTREE)],
        cwd=str(_WORKTREE),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    marker = "__JSON_START__\n"
    idx = proc.stdout.find(marker)
    assert idx != -1, f"Missing output marker. stderr:\n{proc.stderr}"
    payload = json.loads(proc.stdout[idx + len(marker):])
    return payload["core"], payload["tools"]


def test_core_tools_schema_contract_and_byte_budget(tmp_path: Path):
    core, tools = _collect_core_tools(tmp_path)

    assert len(core) == 19, f"Expected 19 CORE_TOOLS, got {len(core)}"
    assert set(tools) == set(core), (
        f"Mismatch between registered tools and CORE_TOOLS: "
        f"missing={sorted(set(core) - set(tools))} extra={sorted(set(tools) - set(core))}"
    )
    assert set(tools) == set(EXPECTED_SCHEMAS)

    total_compact_bytes = 0
    total_desc_bytes = 0

    for name in sorted(core):
        entry = tools[name]
        assert entry["name"] == name

        desc = entry["description"]
        assert isinstance(desc, str) and desc.strip(), f"Empty description for {name}"
        desc_bytes = len(desc.encode("utf-8"))
        assert desc_bytes <= MAX_PER_TOOL_DESC_BYTES, (
            f"{name} description {desc_bytes} B exceeds per-tool ceiling {MAX_PER_TOOL_DESC_BYTES} B"
        )
        total_desc_bytes += desc_bytes

        schema = entry["inputSchema"]
        assert isinstance(schema, dict) and schema.get("type") == "object"
        expected = EXPECTED_SCHEMAS[name]
        assert sorted(schema.get("properties", {}).keys()) == expected["properties"], (
            f"{name} properties changed"
        )
        assert sorted(schema.get("required", [])) == expected["required"], (
            f"{name} required fields changed"
        )
        assert schema.get("additionalProperties", "__UNSET__") == expected["additionalProperties"], (
            f"{name} additionalProperties changed"
        )
        canon = json.dumps(schema, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        digest = hashlib.sha256(canon.encode("utf-8")).hexdigest()
        assert digest == expected["schema_sha256"], (
            f"{name} inputSchema canonical hash changed ({digest} != {expected['schema_sha256']})"
        )

        for marker in REQUIRED_CAVEAT_MARKERS.get(name, ()):
            assert marker in desc, f"{name} description lost required caveat '{marker}'"

        compact = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
        total_compact_bytes += len(compact.encode("utf-8"))

    assert total_desc_bytes <= MAX_TOTAL_DESC_BYTES, (
        f"Total CORE_TOOLS description bytes {total_desc_bytes} > {MAX_TOTAL_DESC_BYTES}"
    )
    assert total_compact_bytes <= MAX_TOTAL_COMPACT_BYTES, (
        f"Total CORE_TOOLS compact JSON bytes {total_compact_bytes} > {MAX_TOTAL_COMPACT_BYTES}"
    )
