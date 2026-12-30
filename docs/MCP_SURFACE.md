<!-- MCP_TRUTH_SOURCE: docs/_meta.json -->
<!-- Last verified by gen_doc_meta.py — check provenance.last_meta_regenerated for freshness -->
<!-- Truth ranking: _meta.json > AGENTS.md AUTO-GEN > this file. See _meta.json["provenance"]. -->
# Agentic Memory — MCP Surface Reference

> **One-stop quick reference for any agent that uses the agentic-memory MCP tools.**
<!--AUTO-GEN:START key="mcp_surface_schema_header"-->
> Last updated: 2026-12-31. Schema v94. Multi-tenant isolation enforced.
<!--AUTO-GEN:END key="mcp_surface_schema_header"-->

---

## Mandatory Workflow

> **All agents must follow this workflow. Do not improvise your own save/search flow.**

### Every session MUST do this:

```
1. memory_session_start(query="<current subsystem or task>")
   ↓ Gets context from previous sessions

2. [Do your work]

3. memory_save(category="sessions|lessons|decisions", ...)
   ↓ Save what you learned BEFORE ending the session
```

### The only save tool

**There is exactly one `memory_save` MCP tool.** It is registered as a CORE verb.
Always call it by name from the MCP surface. Do not call `save_pipeline.save_memory` directly.

### Default search behavior

- `memory_search(query="...")` is the **default for ALL memory lookups**.
- Do NOT call `memory_maintenance` for search. It is admin-only.
- Default mode is `fts` (SQLite FTS5 keyword search). Use `mode="hybrid"` for FTS5 + vector + KG fusion, or `mode="semantic"` when keywords miss.

### When to use memory_advanced

**Never call memory_advanced as a default post-task ritual.** The system maintains itself via cron.
Only call it when:
- You need a specific admin operation NOT available as a CORE verb
- You are debugging and need diagnostics
- You need an immediate result that cron hasn't produced yet

### When to save

| Trigger | Tool to call | Category |
|---------|-------------|----------|
| Learned a lesson / fixed a bug | `memory_save` | `lessons` |
| Made an architecture decision | `memory_save` | `decisions` |
| Completed a project milestone | `memory_save` | `projects` |
| User stated a preference | `memory_save` | `preferences` |
| End of session | `memory_save` | `sessions` |
| Flaky test found | `memory_save` | `lessons` (pinned=True) |
| Significant milestone | `memory_save` | `projects` (importance=4) |

### When to search

| Trigger | Tool to call |
|---------|-------------|
| Starting any task | `memory_search(query="<topic>")` |
| Before making a decision | `memory_search(query="<feature> decisions")` |
| Before pushing write-path code | `memory_search(query="save_pipeline saga safety")` |
| Debugging | `memory_search(query="<error> <subsystem>")` |

### When NOT to call a tool

- Do NOT call `memory_organize` unless cron is **not running** or you need an immediate result.
- Do NOT call `memory_advanced` for routine cleanup (cron owns it).
- Do NOT call `save_pipeline.save_memory` directly — use the MCP verb.
- Do NOT call Python hooks directly — use the MCP surface.

---

## What This System Is

Local-first, MCP-server-shaped memory layer for AI agents. All data lives at
`~/.config/agentic-memory/memory/` (SQLite + markdown files + vector index).

**Subsystem status (2026-07-11):**
- **Belief layer:** LIVE — `belief_assertions` populated on every save (G1, flag-gated via `feature_belief_layer`).
- **Temporal queries:** LIVE — `query_facts_at_time` supports `time_axis="valid"|"transaction"` (G2).
- **Contradiction merge:** LIVE — `memory_resolve_contradiction(strategy="merge")` delegates to resolver (G3).
- **Belief review:** LIVE — `cron_review_beliefs` queues stale beliefs; `memory_review_beliefs` reads queue (G4).

**Surface: 19 CORE tools + `memory_advanced` escape hatch**

- CORE tools: visible directly — call them by name.
- `memory_advanced(operation="...", **kwargs)`: agent-facing escape hatch for all ADMIN/diagnostic tools (passes through to the `memory_maintenance` router).
- `memory_maintenance`: admin router — CLI-only, not on the agent MCP surface.

> **Important:** 92 ADMIN (3 DEPRECATED subset of ADMIN; 111 unique total) are not removed — agents reach them via `memory_advanced`,
> which routes to the `memory_maintenance` router. The 3 DEPRECATED tools
> remain accessible via their replacement operations and are also tracked for audit.
>
> **Self-editing is wired-and-visible.** The consolidated skill tool `memory_skills` (actions: `list`, `extract`, `compile`)
> is CORE. Auto skill extraction also runs on every `memory_save` with procedural content; verify with `memory_skills(action="list")`.

> **There is exactly one `memory_save` MCP tool.** It is registered as a CORE verb in
> `mcp_verbs.py` and exported through `memory_mcp.py`. Do not call `save_pipeline.save_memory`
> directly from agent code — always use the MCP verb so deferred indexing, audit logging,
> and circuit-breaking are applied.

---

## Quick-Start Decision Tree

```
What do you want to do?
│
├─ Save a memory?            → memory_save(content, category, ...)
├─ Search memories?          → memory_search(query, limit, mode, ...)
├─ Read one memory?          → memory_note(note_id, action="read")
├─ Update/delete a memory?   → memory_note(note_id, action="update|delete|patch|supersede|revert_supersede", ...)
├─ List revisions?           → memory_list_revisions(note_id)
├─ Recall recent context?    → memory_recall_context(query, session_id)
├─ Review beliefs?           → memory_review_beliefs(...)
├─ Record CTR feedback?      → memory_record_ctr_feedback(id, query_id, action="clicked|dismissed|returned", ...)
├─ Curate auto-saves?        → memory_curate_autosave(action="list|promote|discard", ...)
├─ Manage/extract skills?    → memory_skills(action="list|extract|compile", ...)
├─ Coordinate agents?        → memory_coordinate(action="...", ...)
├─ Audit recent activity?    → memory_audit(hours, limit, ...)
├─ Run maintenance batch?    → memory_organize(target="safe_default|full|compact|dedup", dry_run)
├─ Share between agents?     → memory_share(note_id, action="list|share|import|stats", share_with)
├─ Explore knowledge graph?  → memory_graph(query, action="explore|traverse|shortest_path|stats", ...)
├─ View profile/stats?       → memory_profile(action="stats|user|agents|skills|arc")
├─ Start/end a session?      → memory_session_start(query) / memory_session_end(summary)
├─ Check system health?      → memory_health_check
└─ Advanced / power user?    → memory_advanced(operation="any_admin_operation", **kwargs)
                              (passes through to the memory_maintenance router, CLI-only)
```

---

## CORE Verbs — Full Reference

### memory_search
Search memories by semantic + FTS5 hybrid search.

**Args:**
| Param | Type | Required | Default | Notes |
|-------|------|----------|---------|-------|
| query | str | Yes | — | Natural-language search query |
| limit | int | No | 5 | Max results |
| category | str | No | "" | Filter to category: lessons, decisions, projects, preferences, sessions |
| include_global | bool | No | True | Include global memories |
| mode | str | No | "fts" | fts (default), hybrid, semantic, facts, graph |
| belief_status | str | No | null | For facts mode: active, retracted, deprecated, unconfirmed |
| epistemic_source | str | No | null | For facts mode: agent, auto_save, hook, import, cron |
| fact_type | str | No | null | For facts mode: observation, agent_inference, external_stated, hypothesis, derived |
| memory_source | str | No | null | Filter by source: agent, auto_save, import |
| shared_with_me | bool | No | False | Also include shared memories from other agents |
| tenant_id | str | No | "default" | Tenant ID |

**When to use:** This is the primary recall tool. Default for any memory lookup.

---

### memory_save
Save a memory note with sensible defaults.

**Args:**
| Param | Type | Required | Default | Notes |
|-------|------|----------|---------|-------|
| content | str | Yes | — | Memory content (markdown) |
| category | str | No | "lessons" | lessons, decisions, projects, preferences, sessions |
| title_slug | str | No | "" | Auto-generated if empty |
| tags | list[str] | No | null | Keyword tags |
| pinned | bool | No | False | Pin to hot tier |
| importance | int | No | 3 | 1-5 |
| is_global | bool | No | False | Save to global memory |
| safety_wiring | bool | No | True | Skip prompt-injection scanning when False |

**When to use:** After any learning, decision, or event worth remembering. Use `pinned=True` for high-importance permanent notes. Set `safety_wiring=False` for structured content with section headers that may trigger false positives.

---

### memory_recall_context
Recall context for the current session or a named thread. *(Supersedes removed `memory_recall`.)*

**Args:**
| Param | Type | Required | Default |
|-------|------|----------|---------|
| query | str | No | "" |
| session_id | str | No | "" |
| tenant_id | str | No | "default" |

*(Note: `memory_delete` was consolidated into `memory_note(note_id, action="delete", ...)`.)*

---

### memory_note
CRUD operations on a specific memory note.

**Args:**
| Param | Type | Required | Default | Notes |
|-------|------|----------|---------|-------|
| note_id | str | Yes | — | e.g. "lessons/my-note" |
| action | str | No | "read" | read, update, delete, restore, supersede, patch, revert_supersede |
| content | str | No | "" | Required for update |
| category | str | No | "" | For update |
| title_slug | str | No | "" | For update/supersede target |
| tags | list[str] | No | null | For update |
| rationale | str | No | "" | Required for supersede, patch, revert_supersede |
| additions | list[str] | No | null | For patch |
| deletions | list[str] | No | null | For patch |

---

### memory_review_beliefs
Review beliefs that may need agent attention — low confidence, old, or stale.
Reads from `belief_review_queue` (populated by cron_review_beliefs).
Falls back to direct `belief_assertions` query when queue is empty.

**Args:**
| Param | Type | Required | Default |
|-------|------|----------|---------|
| min_confidence | float | No | 0.5 |
| belief_status | str | No | "active" |
| older_than_days | float | No | 30.0 |
| limit | int | No | 20 |

---

### memory_curate_autosave
Review auto-saved tool invocations and promote or discard them.

**Args:**
| Param | Type | Required | Default | Notes |
|-------|------|----------|---------|-------|
| start_date | str | No | "" | ISO date e.g. "2026-06-01" |
| end_date | str | No | "" | ISO date e.g. "2026-07-01" |
| action | str | No | "list" | list, promote, discard |
| note_ids | list[str] | No | null | Required for promote/discard |
| category | str | No | "lessons" | Target category for promotion |

---

### memory_skills
List, extract, or compile procedural skills from memories. *(Supersedes removed `memory_learn`.)*

**Args:**
| Param | Type | Required | Default | Notes |
|-------|------|----------|---------|-------|
| action | str | No | "list" | list, extract, compile |
| content | str | No | "" | Content to compile/extract |
| skill_name | str | No | "" | Target skill name when compiling |
| category | str | No | "lessons" | |
| tags | list[str] | No | null | |

---

### memory_audit
Review recent memory activity, errors, and system health.

**Args:**
| Param | Type | Required | Default |
|-------|------|----------|---------|
| hours | int | No | 24 |
| limit | int | No | 20 |
| include_errors | bool | No | True |

---

### memory_organize
Run safe memory maintenance batch.

**Args:**
| Param | Type | Required | Default | Notes |
|-------|------|----------|---------|-------|
| target | str | No | "safe_default" | safe_default, full, compact, dedup |
| dry_run | bool | No | False | |

 Targets:
  - **safe_default**: compact + consolidate + rewrite_links
  - **full**: safe_default + backfill + dedup + purge_expired
  - **compact**: FTS5 compact only
  - **dedup**: KG entity dedup only

> ⚠️ **Automated maintenance:** Most maintenance is already automated via cron (see below).
> Use `memory_organize` only for ad-hoc runs or when cron is not running.

---

### memory_share
Share memories with other agents or view shared pool.

**Args:**
| Param | Type | Required | Default | Notes |
|-------|------|----------|---------|-------|
| note_id | str | Yes | — | Memory ID to share |
| action | str | No | "list" | list, share, import, stats |
| share_with | str | No | "" | Target agent ID (for action=share) |

---

### memory_graph
Explore the knowledge graph.

**Args:**
| Param | Type | Required | Default | Notes |
|-------|------|----------|---------|-------|
| query | str | No | "" | For action=explore |
| start | str | No | "" | Starting node (for action=traverse) |
| edge_patterns | str | No | "" | Edge type filter (for action=traverse) |
| max_depth | int | No | 2 | |
| action | str | No | "explore" | explore, traverse, shortest_path, stats |

---

### memory_profile
View user profile, agent scopes, ARC stats, and cached skills.

**Args:**
| Param | Type | Required | Default | Notes |
|-------|------|----------|---------|-------|
| action | str | No | "stats" | stats, user, agents, skills, arc |
| agent_id | str | No | "" | For action=agents |

---

### memory_session_start
Retrieve the session startup briefing.

**Args:**
| Param | Type | Required | Default |
|-------|------|----------|---------|
| query | str | No | "" | Optional topic filter |

---

### memory_health_check
Unified health-check: returns a JSON dict summarising subsystem state.

Checks DB availability, row counts, vec-index drift, FTS sync status,
connection-pool depth, background-worker liveness, disk space, and
schema version.

**Args:** None.

### memory_record_ctr_feedback
Record click-through rate feedback for a search result.

When an agent cites a memory in a response, the system automatically
stamps `clicked_at` on the matching CTR impression.  Use this tool
explicitly when the user or agent wants to record a click or dismissal
that wasn't captured automatically.

**Args:**
| Param | Type | Required | Default | Notes |
|-------|------|----------|---------|-------|
| id | str | Yes | — | Memory id (the impression to stamp) |
| query_id | str | Yes | — | The query_id from the search that returned this result |
| action | str | No | "returned" | "clicked", "dismissed", or "returned" |

### memory_advanced (escape hatch)
Power user escape hatch — pass through to any memory_maintenance operation.

**Args:**
| Param | Type | Required | Default |
|-------|------|----------|---------|
| operation | str | Yes | — | Any memory_maintenance operation name |
| kwargs | str | Yes | — | JSON-encoded operation-specific params |

> ⚠️ Prefer a specific verb when one exists (see decision tree above). Use
> `memory_advanced` only when no verb covers your use case.

---

## Admin Tools — Via memory_maintenance Router

All legacy/diagnostic tools are accessible via `memory_maintenance(operation="...", **kwargs)`.

**Common admin operations:**

| Operation | Purpose | Key kwargs |
|-----------|---------|------------|
| `tier_stats` | Hot/warm/cold tier breakdown | — |
| `audit` | Recent activity log | hours, limit |
| `consolidate` | Dedup + contradiction detection | — |
| `rewrite_links` | Fix broken wiki links | — |
| `arc_stats` | ARC stats | — |
| `arc_reset` | Reset ARC (destructive) | conn |
| `review_schedule` | Review due beliefs | — |
| `pinned_decay_check` | Auto-unpin stale notes | dry_run |
| `quality_stats` | Quality gate stats | — |
| `facts_stats` | KG facts stats | — |
| `facts_list` | List KG facts | facts_limit, facts_min_confidence |
| `graph_stats` | KG graph stats | — |
| `profile_stats` | Memory profile stats | — |
| `retention_stats` | Retention stats | — |
| `dedup` | Find near-duplicates or suggest merges | action, threshold |
| `backfill_all` | Rebuild indexes | backfill_mode, source |
| `check_integrity` | DB integrity check | deep |
| `compact` | FTS5 compact | dry_run |
| `detect_contradictions` | Find contradictions | min_confidence, contradiction_mode |
| `auto_summarize` | Summarize long notes | min_length, dry_run |
| `daily_digest` | Daily auto-save digest | date |
| `purge_expired` | Purge soft-deleted notes | — |
| `purge_auto_saves` | Purge stale auto-saves | — |
| `reinforce` | Reinforce beliefs | memory_ids, success |
| `compile_skill` | Compile a skill from memory | lesson_slug, skill_name |
| `ingest` | Ingest a file or web page URL | file_path, url, category, tags |
| `check_concept_drift` | Detect embedding drift | threshold |
| `flags_status` | Feature flags status | — |
| `config_drift` | Config drift across all flags | severity_floor, persist, compare_to_last |
| `phase_errors` | Search phase errors | — |
| `circuit_breaker_status` | Circuit breaker health | limit, since_ts |
| `compliance_check` | Compliance audit | session_id |
| `crdt_sync` | CRDT sync | agent_id, remote_notes_json |
| `crdt_status` | CRDT sync status | — |
| `list_drift_alarms` | List concept drift alarms | acknowledged, alarm_level, limit |
| `temporal_contradictions` | Temporal contradictions | since_ts, until_ts, limit |
| `temporal_query` | Query KG as of a time | as_of, fact_id, query, limit |
| `session_admin_stats` | Database stats for sessions/threads/compactions | type |
| `recall_stats` | Retrieve recall context, trace, or status | action, query, limit |
| `background_task_status` | Status of deferred background tasks | memory_id |
| `pipeline_coverage` | Cron pipeline e2e health — sentinel enqueue + poll, 24h failures, pending depth | json_output |
| `policy_hash_status` | Fleet posture diff — local policy hash vs peers | peer_timeout_s, max_concurrent, cache_ttl_s, force_refresh, include_full_policy, since_ts |

**Full list with all parameters:** Call `memory_maintenance(operation="help")` to get a
parameter reference for any admin operation.

> **Fleet policy-hash diffusion:** `policy_hash_status` (Plan 1) returns a
> unified fleet posture diff so an operator can confirm every node runs the
> same drift policy. It computes the local policy hash and then classifies
> each peer as **aligned** (same hash), **divergent** (different hash — with
> `delta_keys`), **unreachable** (HTTP/timeout error), or **pending** (no hash
> yet).
>
> - **Parameters:** `peer_timeout_s=5` (per-peer fetch timeout), `max_concurrent=4`
>   (parallel fetch fan-out), `cache_ttl_s=60` (peer-hash cache TTL),
>   `force_refresh=False` (bypass cache), `include_full_policy=False` (include
>   each peer's full policy dict in the diff), `since_ts=None` (audit filter).
> - **Peers:** read from `SyncManager().status()["peers"]`.
> - **Peer fetch:** the hash for each peer is fetched over HTTP from that
>   peer's sync-server route `GET /crdt/policy_hash` (served by
>   `infra/sync_server.py`; requires sync auth). Optional `?include_full=1`
>   returns the full policy, mirroring the peer-facing admin tool
>   `memory_admin_policy_hash`.
> - **`memory_admin_policy_hash`:** the hidden admin tool (reachable only via
>   the sync-server HTTP route or this `policy_hash_status` op — it is NOT on
>   the direct MCP surface). Returns `{"policy_hash", "scope",
>   "schema_version", ("full_policy")}`.
>
> This is the operator-facing counterpart to the `MEMORY_TOML_HOT_RELOAD`
> opt-in (documented in `docs/reference/configuration.md`): if hot-reload is
> OFF somewhere, that node can silently diverge from the fleet until restart —
> `policy_hash_status` is how you detect it.

---

## Automated Maintenance

> **This system maintains itself. You should not need to call maintenance tools manually.**

The following cron jobs run automatically (installed via `bash cron/install_crontab.sh`):

| Schedule | Cron Job | What it does |
|----------|----------|--------------|
| Every 15 min | `background_worker.py` | Process task queue (backfill, embedding, etc.) |
| Every 15 min | `cron_health_check.py` | FTS drift, KG orphans, circuit breaker |
| Daily 00:00 | `cron_daily_digest` | Roll auto-saves into daily note |
| Daily 00:30 | `cron_purge_auto_saves` | Purge stale inbox items |
| Daily 01:00 Sun | `cron_integrity_check` | DB health + FTS consistency |
| Daily 01:30 | `cron_backfill_all` | Incremental index rebuild |
| Daily 02:00 | `cron_backup` | SQLite backup (7-day retention) |
| Daily 02:15 | `cron_backup_validate` | Verify backup integrity |
| Daily 03:00 | `cron_heartbeat` | Decay, tier assignment, archive |
| Daily 04:00 Sun | `cron_consolidate` | Dedup + contradiction detection |
| Daily 04:30 | `cron_rewrite_links` | Fix broken wiki links |
| Sun 05:00 | `cron_pinned_decay` | Auto-unpin stale notes |
| Sun 06:00 | `cron_concept_drift` | Embedding drift detection |
| Mon 07:00 | `cron_quality_filter` | Quality gate stats |
| Mon 07:30 | `cron_auto_summarize` | Summarize long notes |
| Mon 08:00 | `cron_retention_stats` | Adaptive retention stats |
| Daily 09:00 | `cron_auto_share` | Share opt-in memories |
| Every hour :05 | `cron_sync` | Two-way sync |
| Every hour :15 | `cron_crdt_sync` | Multi-peer CRDT sync |
| Every 5 min | `cron_daemon_watchdog` | Restart crashed daemons |

**Logs:** `memory/worker.log`, `memory/health-check.log`, `memory/heartbeat.log`,
`memory/integrity.log`, `memory/watchdog.log`, `memory/watchdog-daemon.log`

**Check cron status:**
```bash
crontab -l | grep agentic-memory
# or
bash cron/install_crontab.sh --show
```

**Lock-free mode (Step 8 of the cron-pipeline plan):** the scheduler
(`cron_pipeline_scheduler`) and background worker (`background_worker`)
process-singleton flocks are on by default. Set `MEMORY_CRON_NO_FLOCK=1`
(or pass `cron/scheduler.py --no-flock`) to skip them. Overlapping runs
then become **observable + recoverable** via the `pipeline_coverage`
health check (`cron_pipeline_health.py` + `memory_advanced(operation="pipeline_coverage")`)
instead of being hard-gated by `fcntl.flock`. Only enable after the
pipeline-coverage check is live; leave off in production unless you have
confirmed the health check catches overlaps.

**Persistent worker via launchd (recommended for always-on liveness):**
the background worker is best run as a `launchd` LaunchAgent so it is
auto-restarted on crash and started at boot. Install with:

```bash
bash cron/install_launchagent.sh          # install + load (idempotent)
bash cron/install_launchagent.sh --show   # print the resolved plist
bash cron/install_launchagent.sh --uninstall
bash cron/install_launchagent.sh --dry-run  # print resolved paths, no install
```

The plist (`cron/com.agentic-memory.background-worker.plist.in`) runs
`background_worker.py --interval=5` (poll mode, **not** `--drain` — drain
exits after one batch and would defeat persistence), with
`KeepAlive/SuccessfulExit=false` + `ThrottleInterval=10` so launchd
restarts it on any exit. The worker opens a **fresh `sqlite3` connection
per task** (wrapped in the per-DB-path `db_path_flock`), so it never
holds the RESERVED write lock or the flock between tasks, and there is no
singleton writer thread to wedge — a persistent worker therefore stays
alive indefinitely (the old `sqlite_write_queue.start_session` design
force-rolled-back after 300s and silently killed it). `cron_pipeline_health.py`
verifies the worker by enqueuing a high-priority (`priority=1000`)
`cron_pipeline_sentinel` task and waiting for completion; if the queue is
backed up it self-extends the wait while the worker is alive rather than
falsely failing, and attempts `launchctl load` recovery if the worker is
down.

**Manual maintenance (rare):**
- Only call `memory_advanced` directly if cron is **not running** or you need
  an immediate result.
- For scheduled cleanup, use `memory_organize(target="safe_default")` as a one-off.
- For full rebuild, use `memory_organize(target="full")`.

---

## Search Modes

| mode | When to use | How it works |
|------|-------------|--------------|
| `fts` (default) | Exact keyword/value search | SQLite FTS5 |
| `hybrid` | General-purpose search | FTS5 keyword + semantic vector fusion (RRF) |
| `semantic` | Conceptual/meaning search | Vector-only (usearch) |
| `facts` | Knowledge graph queries | KG facts with belief/type filters |
| `graph` | Graph exploration | Graph RAG expansion |

**Late interaction (always-on when `MEMORY_LATE_INTERACTION=1`):**
- Character 3-gram overlap + positional proximity — lightweight ColBERT approximation
- No neural model needed
- Returns `avg_dist` per result (mean token-positional distance of best matches)
  — lower values indicate tighter topical coherence

---

## Categories Reference

| Category | Use for |
|----------|---------|
| `lessons` | Learned patterns, gotchas, best practices |
| `decisions` | Architectural or product decisions with rationale |
| `projects` | Periodic project notes (goal, approach, outcome) |
| `preferences` | User/agent preferences that should persist |
| `sessions` | Session-specific context (auto-cleaned) |

---

## Memory ID Format

All memory IDs follow the pattern: `<category>/<title-slug>`
- Auto-generated from content if not specified
- Title slug: lowercase, hyphens, no special chars
- Example: `lessons/path-traversal-fix-2026-06-30`

---

## Auto-Save

- Auto-save is **on by default** since 2026-06-22.
- Auto-saved notes go to `auto_saves/` and are promoted to main categories manually or via `memory_curate_autosave`.
- Daily digest rolls auto-saves into a single note.

**Check auto-save health:**
- `memory_audit(hours=1)` — recent activity including auto-saves
- `memory_curate_autosave(action="list")` — list pending auto-saves

---

## Common Workflows

### After a session:
```
memory_session_start(query="<subsystem>")  # get briefing
memory_organize(target="safe_default")      # run maintenance (usually not needed — cron handles it)
memory_save(category="sessions", importance=3)  # save session summary
```

### After a bug fix:
```
memory_save(category="lessons", tags=["debugging"], importance=4)
memory_skills(action="extract")
```

### After making a decision:
```
memory_save(category="decisions", importance=4, tags=[...])
```

### After finding a flaky test:
```
memory_save(category="lessons", tags=["flaky"], pinned=True)
```

### Periodic checkpoint (weekly):
```
memory_organize(target="safe_default")   # if cron isn't running
memory_advanced(operation="duplicates", threshold=0.85)
```

---

## Troubleshooting

**"Tool not found" / "Invalid" errors:**
- The tool might be an ADMIN tool. Use `memory_advanced(operation="...")` instead.
- Check available tools: call `memory_advanced(operation="help")` for the admin surface.
- Verify the server is running: check `memory/worker.log` and `memory/health-check.log`.

**Empty search results:**
- Try `mode="semantic"` if FTS5 isn't matching
- Check if `include_global=False` is set and you need global results
- Run `memory_advanced(operation="rebuild", scope="fts")` to rebuild FTS5 index

**Slow searches:**
- Check `memory_advanced(operation="tier_stats")` — hot tier may be full
- Run `memory_advanced(operation="pinned_decay_check", dry_run=True)` to see stale pins

**Auto-save not working:**
- Check `memory_audit(hours=1, include_errors=True)` for errors
- Check `memory/worker.log` for daemon status

---

## Schema Version

<!--AUTO-GEN:START key="mcp_surface_schema_version"-->
Current: **v94** (95 migrations, 100% down-migration coverage)
<!--AUTO-GEN:END key="mcp_surface_schema_version"-->

- `memory_ctr_feedback` composite primary key `(query_id, id)` (migration 061): one row per returned result so CTR click/dismiss signals correlate onto the originating impression. Previously a single `id TEXT PRIMARY KEY` sentinel row (`id='__search__'`) meant only one impression ever existed and `compute_channel_weights` never accumulated signal.
- KG CRDT op log now append-only with auto-increment `op_id` (migration 065): `kg_entity_crdt` and `kg_edge_crdt` tables replaced with `kg_entity_crdt_append` / `kg_edge_crdt_append` using `INSERT` instead of `INSERT OR REPLACE`. Added `fingerprint` column for inception-based dedup, `applied` column to track projection state.

### Multi-Tenant Isolation (Phase 0)

- `tenant_id TEXT NOT NULL DEFAULT 'default'` on `memories` table (migration 042)
- `tenant_memories` TEMP VIEW filters by `tenant_id()` per connection
- `tenant_id()` SQLite function returns agent context's tenant_id
- `principal_identities` table for SSO round-tripping (migration 043)
- `tenant_id` + `principal_id` on `memory_audit_log` (migration 044)
- REST API `is_global` default changed from `True` to `False`
- Delete operations (`soft_delete_note`, `hard_delete_note`, `restore_note`, `purge_expired`) accept `tenant_id` parameter for explicit tenant checks
- FTS search joins via `tenant_memories` view for tenant isolation
- `MemoryClient.list()` queries `tenant_memories` view

### RBAC Authorization (Phase 1, Hardened in Migration 092)

- `infra/rbac.py` — engine: `Principal`, `Role`, `check_permission(principal, resource, action)`. Evaluation order: ACL overrides (deny > allow) → role-binding policies → default **deny**.
- `infra/authorizer.py` — `mcp_authorize(principal_id, action, resource, db_path)`. Network listeners default to **fail-closed** (`DEFAULT_NETWORK_AUTH_MODE = "closed"`, `insecure_loopback = False`), returning `401` when unauthenticated and `403` when unauthorized.
- Schema (migrations `045`, `046`, `054`, `092`): `roles`, `role_bindings`, `policies` (with `effect` allow/deny and `'compliance'` action), `acl_overrides`, `principal_roles_audit`. Built-in roles include `memory:{read,write,delete,admin,export}`, `ops:{read,delete,admin}`, and `compliance:gdpr-erase-admin` (`role_gdpr_erase`, granting `('gdpr-erase', 'compliance')` — re-pointed from `memory:admin` by migration `092`).
- Denied calls return `ErrorCode.AUTHORIZATION_DENIED` (HTTP `403`).

### SSO / OIDC / SAML (Phase 2)

- `infra/authlib_sso.py` — `SsoSession`, `SsoIdentity`, OIDC callback parsing (`sso_oidc_states` state/nonce replay protection), SAML 2.0 assertion parsing (`signing_cert_pem`, XXE via `defusedxml`, XSW checks), SSRF-safe JWKS/metadata fetching, and JWT validation via `joserfc`.
- `mcp_auth.py` — `login_url`, `callback`, `whoami`, `rotate_key`, `sso_sync_metadata` verbs.
- Schema (migrations `047`, `048`, `092`): `idem_token_key` (`private_jwk` encrypted at rest with AES-256-GCM via `infra/crypto.py`), `sso_idp_cache`, `sso_oidc_states`.
- Auth in `api_server.py`: JWT verification (or `HttpOnly` `am_token` cookie + `X-CSRF-Token` for `/ui`), static bearer token fallback, and fail-closed rejection (`401`) on invalid/unmapped tokens.

### Pluggable Audit Sink (Phase 3, Hardened in Migration 094)

- `infra/audit_sink.py` — `AuditSink` protocol: `emit(event)`, `flush()`, expanded secret redaction (`sk-proj-`, `sk-ant-`, JWT, `AKIA`, `private_jwk`, cookies), circuit breaker, and `audit_sink_drops_total`.
- Reference implementations: `audit_sink_file.py` (hash-chained JSONL), `audit_sink_http.py` (SSRF-safe SIEM HTTP intake, 4xx dead-lettering), `audit_sink_prom.py` (`PROM_AUDIT_SINK_TEXT` wired into `/metrics`).
- Redacted dead-letter log: `audit_sink_dead_letter.jsonl` (replayable via `POST /api/v1/audit/dead-letter/replay`).
- Append-only SHA-256 hash chain + SQLite triggers on `memory_audit_log` (migration `094`).

### GDPR Right-to-Be-Forgotten (Phase 4, Hardened in Migration 093)

- `infra/gdpr.py` — `gdpr_erase(...)` multi-store cascade (scrubs `memory_events`, CRDT, `journal.db`, USearch, and `.md`+`.conflict-*`; **anonymizes** `memory_audit_log` in place to preserve the `094` hash chain).
- Schema (migrations `049`, `092`, `093`): `gdpr_requests`, `gdpr_legal_holds` (Art. 18), `gdpr_erasure_tombstones` (CRDT anti-resurrection & restore replay).
- REST endpoints: `POST /api/v1/compliance/gdpr/{erase,verify}`, `GET/POST /api/v1/compliance/gdpr/export`, `GET /api/v1/compliance/gdpr/requests`, `GET/POST/DELETE /api/v1/compliance/gdpr/holds[/<id>]`.
- Returns an Ed25519-signed `DeletionCertificate` verifiable via `verify_certificate()`.

### KG + CRDT Tenant Isolation

- `tenant_id` column on `kg_entities`, `kg_facts` (migration 050).
- `tenant_id` column on `memory_field_crdt` (migration 051).
- Backfill: `kg_facts`/`kg_entities` tenant_id from parent memory (migration 052).
- Sync server: tenant_id filtering on `/crdt/changes` and `/health` endpoints.

### Default Principal Seeding

- Migration 054 seeds `default` principal with `memory:admin` + `ops:admin` roles for local single-user mode.
- Required for MCP flow in closed auth mode without SSO.
