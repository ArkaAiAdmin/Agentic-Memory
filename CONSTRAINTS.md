# Constraints

Last reviewed: 2026-12-25 by Phase 0 Wave 0A (Lane 0A-1)

Every change to `agentic-memory` must satisfy this file. Do not weaken any rule or threshold to make a change pass.

## Floor (always enforced, no exemptions)

- No new suppression comments: `# noqa`, `# type: ignore`, `@ts-ignore`, `eslint-disable`, `nosemgrep`, `gitleaks:allow`, `istanbul ignore`, `Stryker disable`.
- No unimplemented stubs or swallowed errors: bare `except: pass`, empty `catch {}`, `throw new Error("Not implemented")`, or added `TODO` / `FIXME` / `HACK` markers (`AGENTS.md` Rule 17).
- No skipped, `xfail`ed, or deleted tests without a documented reason and owner.
- No secrets in source (`AGENTS.md` Rule 18; `scripts/check_secrets.py`).
- No escape hatches on gates: never append `|| true`, swallow install/test exit codes, or set `MEMORY_FAIL_ON_INTEGRITY_DRIFT=0` to turn a check green.
- This file does not get weakened in the same change as the code it checks.
- **External & independent oracles required:** pair self-authored tests with independent checkers (`mypy`, `ruff`, SQLite `EXPLAIN QUERY PLAN`, `?mode=ro` DB integrity checks, and independent review).

## Boundaries

- **IDE isolation boundary (read-only):** perform ZERO writes, edits, builds, tests, or git mutations inside `ide/` or `/Users/arka/.config/agentic-memory-ide` during kernel-only remediation. Validate parity read-only with `./venv/bin/python scripts/gen_ide_memory_tools.py --check`.
- **Single-worktree rule (`AGENTS.md` Rule 16):** maintain at most 1 persistent primary git worktree (active T3 Code worktrees under `~/.t3/worktrees` within the active TTL are allowed; orphaned, stale, or non-T3 parallel worktrees fail `./venv/bin/python scripts/check_worktrees.py`).
- **Dirty-file preservation:** leave unrelated dirty files untouched.
- **macOS test & benchmark environment (`AGENTS.md` Rules 20 & 25):** export `KMP_DUPLICATE_LIB_OK=TRUE OMP_NUM_THREADS=1 OBJC_DISABLE_INITIALIZE_FORK_SAFETY=YES HF_HUB_OFFLINE=1` before pytest or benchmark runs.

## Mandatory `AGENTS.md` Rules 1–25 Checkpoints

| Priority Tier | Rules | Requirement |
|---|---|---|
| Data Safety | R1, R8, R13, R14, R19 | Route all content writes through `save_memory` / `save_memory_journal`; guard prod-DB tests with `_ProdDBGuarded`; keep single-writer `background_worker` draining `journal.db`; clean dependent rows on saga rollback via `cleanup_memory_relations()`; write numbered migrations with `.down.sql` pairs, bump `SCHEMA_VERSION`, and test zero data loss on populated rows. |
| Security | R18 | Default fail-closed; parameterize SQL; contain paths; mask secrets and internal paths (`scripts/check_secrets.py`). |
| Contracts & Hygiene | R2, R3, R5, R6, R7, R9–R12, R15, R20, R21, R24, R25 | Refresh autogen docs and run `make update-docs && make verify-rules` before committing; avoid post-task ritual maintenance calls; keep `include_global=True` as default search contract; keep `tool_registry.py` as SSOT for MCP tools. |

## Enforced with numbers

Every row names the command that produces the verdict. Run times refer to local developer loops vs CI.

| Dimension | Rule | Checked by | Runs at | Rationale |
|---|---|---|---|---|
| Types | 0 mypy errors across configured modules | `./venv/bin/python -m mypy --config-file pyproject.toml` | task end, verify, CI | Catches missing imports, bad signatures, and broken refactors independently of tests. |
| Lint | 0 ruff errors on configured selector (`E722`, `F821`, `F401`, `F841`, `B006`) | `./venv/bin/python -m ruff check . --config pyproject.toml` | every edit, verify, CI | Prevents silent exception swallowing, undefined names, unused imports/locals, and mutable default arguments. |
| Rule guards | Exit 0 (worktrees, TODOs, secrets, `AGENTS.md` contract, read-only doc drift, `_meta.json`, `ts-sdk` drift) | `make verify-rules` | task end, pre-commit, verify, CI | Enforces `AGENTS.md` invariants mechanically before merge. |
| Rule enforcement (AST) | Exit 0; 0 failures across Rules 1–25 (including AST Rule 1/4 detectors) | `./venv/bin/python -m pytest eval/test_rule_enforcement.py -q --tb=short -p no:cacheprovider --timeout=60` | task end, verify, CI | Blocks raw content-table writes, raw `ALTER TABLE`, and contract regressions. |
| Doc drift (read-only) | Exit 0 without mutating tracked docs | `./venv/bin/python scripts/doc_drift_check.py` | pre-commit, verify, CI | Compares generated output in a temp dir against tracked docs so drift cannot hide behind self-overwrite. |
| Tests (`eval/` + `tests/`) | Exit 0; 0 failures, 0 errors; `pytest-timeout` enforced | `./venv/bin/python -m pytest eval/ tests/ -q -m "not slow" --tb=line -p no:cacheprovider --timeout=60` | task end, verify, CI | Exercises both `eval/` and `tests/` suites with hang protection; full crash-safe run uses `./venv/bin/python eval/run_full_suite.py`. |
| Coverage | ≥ 70% on measured package source | `./venv/bin/python -m pytest eval/ tests/ --cov=. --cov-report=term` (`pyproject.toml` `[tool.coverage.report] fail_under = 70`) | CI / release | Matches existing repository coverage threshold without weakening it. |
| Packaging (wheel) | Exit 0; zero site-packages pollution; includes all runtime subpackages + `migrations/*.sql` | `./venv/bin/python scripts/build_wheel.py --check` | verify, CI, release | Guarantees `pip install` ships a runnable kernel with migrations intact. |
| Performance | Keep/revert changes only on `>3× σ` delta; `save_memory(..., defer_expensive=True)` `<200 ms` | `./venv/bin/python scripts/perf_bench.py --probe all` (active ledger: `docs/PERF_LEDGER.md`) | perf waves, Phase gates | Separates real wins from noise and prevents latency regressions (`AGENTS.md` write contract). |
| IDE contract (read-only) | Exit 0 | `./venv/bin/python scripts/gen_ide_memory_tools.py --check` | verify, Phase gates | Detects kernel/IDE tool-surface drift without modifying `ide/`. |
| Default embeddings | Lightweight `model2vec` (256-dim, no `torch`); heavy ML stays in `[ml]` extra | `./venv/bin/python -c "import tomllib, pathlib; p=tomllib.loads(pathlib.Path('pyproject.toml').read_text())['project']; assert any(d.startswith('model2vec') for d in p['dependencies']); assert not any(d.startswith('torch') for d in p['dependencies']); assert any(d.startswith('torch') for d in p['optional-dependencies']['ml'])"` | CI / packaging | Gate 6=A decision keeps default installs fast and small while preserving optional `[ml]` extras. |

## Measured, not yet enforced (ratchets — must not worsen)

Phase 0 Wave 0A-3 / 0B-1 / 0B-2 targets (`mypy`, `F821`, `eval/test_rule_enforcement.py`, and `docs/PERF_LEDGER.md`) have closed and moved into "Enforced with numbers" above. Remaining tracked ratchets:

| Metric | Baseline (2026-12-25) | Direction | Closure Target |
|---|---|---|---|
| `docs/_meta.json` LOC drift fields | 3 (`loc_production`, `loc_test`, `loc_total`) | must stay 0 after `make update-docs` | Wave closeout |

## Exceptions

Every exception requires an ID, rule, path, rationale, owner, and expiry date **≤ 90 days** from creation. Expired exceptions block merges until removed or re-approved.

| ID | Rule | Path | Reason | Owner | Expires |
|---|---|---|---|---|---|
| *(none)* | — | — | — | — | — |
