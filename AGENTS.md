# AGENTS.md — agentic-memory (Maintainer Edition)

You maintain **agentic-memory**. Run commands from repo root. Users (not maintainers): read `AGENT_CONTRACT.md` (5 rules) + [AGENT_QUICKSTART.md](file:///Users/arka/.config/agentic-memory/docs/AGENT_QUICKSTART.md) and stop. Live counts: `docs/_meta.json` (`verify_doc_meta.py`). Architecture: `docs/architecture.md`. MCP surface: `docs/MCP_SURFACE.md`.

## Session Protocol & Self-Editing

| # | When | Action |
|---|---|---|
| 1 | Session start | `agentic-memory_memory_session_start(query="<subsystem>")` — writes `.current_session.json` + returns briefing (hook runs automatically when wired; verb is fallback). |
| 2 | Before task | `agentic-memory_memory_search(query="<topic>")` |
| 3 | After fix/decision | `agentic-memory_memory_save(category="lessons" or "decisions")`; if contradicting an existing note, search first and call `memory_note(note_id, action="supersede", rationale="...")` instead. |
| 4 | After test/index/cron op | `agentic-memory_memory_advanced(operation="auto_save_status")` — only when cron is down or immediate results are needed (Rule 21) |
| 5 | Session end | `agentic-memory_memory_save(category="sessions")`, then `memory_session_end(summary=...)` (no handle needed; falls back to state file / active session / no-op). |

Minimum every session: #1 + #5. Save context-rich `projects` notes (`importance=4`) at milestones. `[session_memory] enabled = true` required; skill extraction vetoes eval residue (`skill_extractor.is_junk_memory_id`) & strips frontmatter (sweep: `scripts/purge_junk_skills.py`).
**Self-editing (ON by default):** procedural `memory_save` auto-extracts skills into `memory_skills`. Explicit CORE paths: `memory_learn(content=..., as_skill=True, skill_name=...)`, `memory_list_skills`, `memory_extract_skills`.

## Hard Rules

Markers: 🔍 CI test (`eval/test_rule_enforcement.py`) · ⚙️ pre-commit hook · 🔧 code guard.

1. **All writes go through `save_memory` or `save_memory_journal`.** 🔍 (`test_rule1_core_writes_route_through_saga`) Hooks, auto-save, MCP verbs, CLI all use the saga; saga internals & coordination/audit tables (`agent_messages`, `shared_tasks`, `coordination_audit`, `agent_heartbeats`, `memory_audit_log`) exempt. Operational KG endpoints in `infra/api_server.py` (delete/dedup/merge/prune/archive) are exempt only when paired with `repair_kg_orphans` / `cleanup_memory_relations` (`test_rule1_operational_kg_uses_saga_cleanup`).
2. **Per-DB-path connection pool.** 🔍 `connection_pool.get(str(db_path))` evicts stale FDs on deleted/missing paths and reopens (`test_rule2_pool_get_evicts_stale_on_missing_path`).
3. **Vec rebuild after warm-up, never before.** 🔍 Run `venv/bin/python rebuild_vec_index.py` after embeddings/chunks (`test_rule3_backfill_rebuilds_last`, `backfill/orchestrator.py`).
4. **Schema changes: numbered migrations only.** 🔍 `migrations/NNN_name.sql` + `NNN_name.down.sql`, bump `SCHEMA_VERSION` (current: <!--AUTO-GEN:START key="hard_rule_4"-->
83
<!--AUTO-GEN:END key="hard_rule_4"-->). Never `ALTER TABLE` in Python (`test_rule4_no_raw_alter_table_in_python`).
5. **Default search: `include_global=True`** 🔍 with blended RRF (`test_rule5_search_default_includes_global`). Pass `include_global=False` only when caller explicitly scopes locally.
6. **<!--AUTO-GEN:START key="hard_rule_6"-->
**19 CORE tools are user-facing**; 92 ADMIN (3 DEPRECATED subset of ADMIN; 111 unique total) are operations behind the `memory_maintenance` router (agent-facing entry: `memory_advanced`). Don't add CORE tools without checking `docs/MCP_SURFACE.md` first.
<!--AUTO-GEN:END key="hard_rule_6"--> 🔍 (`test_rule6_mcp_tool_surface_contract`)
7. **Backfill requires explicit mode.** 🔍🔧 Use `venv/bin/python backfill_all.py` with `--incremental`, `--full`, `--health`, `--auto`, or `--db <path>`. Bare args exit 2 (`backfill/orchestrator.py::main`, `test_rule7_backfill_*`).
8. **Prod DB tests must use `_ProdDBGuarded`.** 🔍 (`eval/test_safety_wiring.py:60-109`, `test_rule8_proddb_safety_in_eval_tests`).
9. **Lock order: file lock first, then conn.** 🔍 `save_memory` + `_update_memory_index_incremental` (`test_rule9_save_lock_order_flock_first`).
10. **Concurrent `.md` writes preserve losers.** 🔍 `safe_atomic_write(..., expected_existing=...)` writes `<path>.conflict-<pid>-<ts>` (`test_rule10_conflict_file_preserves_loser`).
11. **CRDT merges write to `.md` files.** 🔍 Markdown is source of truth; no db/crdt/`.md` drift (`test_rule11_*`).
12. **Signal handlers installed BEFORE flock check** in `auto_save.py`. 🔍 (`test_rule12_auto_save_signals_before_flock`).
13. **Cross-process writes: single-writer main DB.** 🔍 `background_worker.py` drains `journal.db` sequentially via `save_memory_journal`; agents enqueue lock-free (`flock` only on long-lived journal writers; `test_rule13_journal_drain_and_lock_free_enqueue`).
14. **Saga rollback cleans dependent rows.** 🔍 `infra.saga` delegates to `save.cleanup.cleanup_memory_relations()` for `kg_facts`, orphan `kg_edges`, backlinks (`test_rule14_saga_rollback_cleans_relations`).
15. **Update docs in the same commit as code.** ⚙️ (`update-docs-fresh`, same guard as Rule 24).
16. **One persistent worktree for active dev.** ⚙️ Reuse, verify security + suite before merging, remove when done (`check-worktrees` fails if >1).
17. **Fix pre-existing bugs on contact.** ⚙️ Fix broken behavior/dead code in-batch (sub-agents: fix obvious one-liners, escalate >10 lines / 2 files). `no-todo-markers` rejects added TODO/FIXME/HACK.
18. **Security by default.** ⚙️ Treat external input as hostile; strip/mask secrets, internal paths, schema details from user output (`secret-scan` rejects `sk-`, `AKIA`, `api[_-]?key`, `password`, `token`).
19. **Data preservation mandatory.** 🔍 Additive migrations by default; test zero data loss up & down (`eval/test_migrations_forward_rollback.py`). `DROP` allowed only in CREATE + `INSERT INTO ... SELECT` rebuilds (`test_rule19_migrations_additive`).
20. **Full-suite runs: backgrounded & polled.** 🔧 Prefer `venv/bin/python eval/run_full_suite.py` (e.g. `SUITE_WORKERS=6`; handles macOS fork-safety, OpenMP, thread clamp, watchdog). Poll full runs every 60–120s (or use completion wakeups; triage `eval/results/full_suite_results.txt`); scoped (<20 files) every 15–30s. Bare pytest on macOS needs `OBJC_DISABLE_INITIALIZE_FORK_SAFETY=YES`.
21. **Don't run maintenance as a post-task ritual.** 🔍 Cron & background worker handle indexing/compaction/dedup/contradictions. Call `memory_advanced` / `memory_organize` only when cron is down or immediate results are required (`test_rule21_no_ritual_maintenance`).
22. **Ask with named options, not open questions.** 🔍 Give 2–4 concrete alternatives with tradeoffs; if already decided/documented, act (`test_rule22_23_workflow_contract_presence` + `agents-md-contract`).
23. **Do not overanalyze — act.** 🔍 Execute clear tasks and verify normally; don't enumerate every failure mode, re-derive git state, or re-verify already-verified work. If the user says "you are overthinking," stop immediately and perform the requested action (`test_rule22_23_workflow_contract_presence` + `agents-md-contract`).
24. **Run autogen docs before every commit.** ⚙️ Run `make update-docs` (`update-agents-md` → `update-architecture` → `update-mcp-tools` → `update-readme` → `update-mcp-surface`) before committing code; `update-docs-fresh` fails on drift.
25. **Benchmark execution & multi-index coverage.** 🔍 For eval benchmarks (`adversarial_memory_eval.py`, `locomo_eval.py`, `longmemeval_s/run_eval_main_pipeline.py`, `beam/run_beam_real.py`, `retrieval_benchmark.py`), set `KMP_DUPLICATE_LIB_OK=TRUE OMP_NUM_THREADS=1 OBJC_DISABLE_INITIALIZE_FORK_SAFETY=YES` and invoke `set_benchmark_env()` + `populate_eval_memory_indexes` (`test_rule25_benchmark_env_and_indexing`).

**Priority on conflict (higher wins):** (1) Data safety/preservation (1, 8, 13, 14, 19) > (2) Security (18) > (3) Read/write contract (5, 7, 11) > (4) Operability/hygiene (3, 9, 10, 12, 15, 20, 21, 24) > (5) Workflow/judgment (16, 17, 22, 23). Rule 17 bug fixes still require Rule 24 `make update-docs`.
**Message contract:** CORE tools return user-facing JSON. Writes use `save_memory` (direct) or `save_memory_journal` (CQRS, `MEMORY_WRITE_JOURNAL_ENABLED`), crash-safe via saga; `defer_expensive=True` (<200ms).

## Workflow & Sub-Agents

**Branch-first (non-negotiable):** Significant changes (schema, migration, write-path, search pipeline, 3+ source files) start with `git checkout -b feat/<name>` off clean pulled `main` **before** planning reads or sub-agent dispatch (read-only pure analysis is exempt). Flow: branch → dispatch 2+ independent streams (don't hold >10 file contexts inline) → validate affected → `make test` (`0 failures`) → merge to `main`, push, delete branch.
**Ask vs Act:** **Act** on unambiguous bug fixes, behavior-matching docs, behavior-preserving refactors, listed commands, reverting your own break. **Stop and ask (with 2–4 named options):** behavior/default/output changes, architecture, adding/removing features/hooks/cron/MCP tools, irreversible user data ops, spend/external sends, tied valid choices.

**Sub-Agents (`.opencode/agents/<name>.md`, dispatch via `Task` when scoped to 1 domain / >10 files; don't call Python hooks directly):**
- `drift-investigator`: config/vec/doc/KG drift, integrity, escape-hatch triage
- `kg-engineer`: KG entity/fact extraction, contradiction, temporal KG, graph analytics, dedup
- `migration-builder`: migrations, schema checksums, migration test gaps
- `search-optimizer`: hybrid search, reranker, quality stats, phase errors, FTS5
- `security-auditor`: OWASP, injection, permissions, drift enforcement, config integrity
- `test-writer`: `eval/` tests, patterns, flaky triage, safety wiring

Sub-agents fix obvious one-liners (escalate >10L/2 files) and return structured reports (changed, tested, next).

## Pointers & Emergency

- **Tool registry:** `tool_registry.py` (`CORE_TOOLS`/`ADMIN_TOOLS`/`DEPRECATED`) is SSOT; `memory_mcp.py` strips ADMIN from MCP (reachable only via `memory_advanced` / CLI `memory_maintenance`). Runbook: `docs/runbooks/maintenance-operations.md`.
- **Hooks:** `opencode.jsonc` wires `plugin/index.ts` + `plugin/agentic-memory-hooks.ts` → Python subprocesses (don't call `hooks/*.py` directly). Map: `docs/MCP_SURFACE.md`.
- **Flags (`memory.toml`, 52+ toggles):** key ones `MEMORY_WRITE_JOURNAL_ENABLED` (ON; needs `background_worker`), `MEMORY_TEMPORAL_KG` (ON), `MEMORY_TOML_HOT_RELOAD` (OFF).
- **Entry points:** Start via `memory_mcp.py` or `cli.py` (never `mcp_tools.py`).
- **Emergency:** (1) `.rebuild.lock`/`.vec_rebuild.lock` use `fcntl.flock` (auto-release on death; verify via `ps aux | grep python` / `lsof | grep rebuild.lock`, never `rm` live locks). (2) Logs: `memory/{worker,heartbeat,integrity}.log`. (3) `venv/bin/python memory_integrity.py memory/memory.db` (0 critical = OK). (4) Regression net: `eval/test_*.py`.

> Authoritative counts: `docs/_meta.json` (machine-enforced). Contract must not drift or quote live counts in prose.

<!-- CODEGRAPH_START -->
## CodeGraph

When `.codegraph/` exists at repo root, use it BEFORE grep/find or reading files: MCP `codegraph_explore` (symbols + verbatim source + call paths) or shell `codegraph explore "<symbols or question>"`. Skip if no `.codegraph/`.
<!-- CODEGRAPH_END -->
