.PHONY: verify verify-fast lint lint-dashboard typecheck verify-rules doc-drift
.PHONY: test test-safe test-quick test-affected test-file test-results test-clean
.PHONY: update-docs update-agents-md update-ide-tools update-architecture update-mcp-tools update-schema update-config update-readme update-mcp-surface update-repowiki
.PHONY: precommit help

PYTHON := ./venv/bin/python
MACOS_TEST_ENV := KMP_DUPLICATE_LIB_OK=TRUE RAYON_NUM_THREADS=1 OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 VECLIB_MAXIMUM_THREADS=1 NUMEXPR_NUM_THREADS=1 TOKENIZERS_PARALLELISM=false OBJC_DISABLE_INITIALIZE_FORK_SAFETY=YES HF_HUB_OFFLINE=1

verify: ## Run full unified verification gate (parallel DAG, read-only docs)
	node scripts/verify.mjs

verify-fast: ## Run fast unified verification gate for developer workflow
	node scripts/verify.mjs --fast

doc-drift: ## Check docs against live code without mutating tracked files
	$(PYTHON) scripts/doc_drift_check.py

verify-rules: ## Rule 16/17/18/22/23/24 guards: worktrees, TODO/secret scan, AGENTS.md contract, doc drift, benchmark literals
	$(PYTHON) scripts/check_worktrees.py
	$(PYTHON) scripts/check_todo_markers.py
	$(PYTHON) scripts/check_secrets.py
	$(PYTHON) scripts/check_agents_md.py
	$(PYTHON) scripts/check_benchmark_literals.py
	$(PYTHON) scripts/doc_drift_check.py
	$(PYTHON) scripts/verify_doc_meta.py
	$(PYTHON) scripts/check_ts_sdk_drift.py
	@echo "All rule guards pass (16, 17, 18, 22, 23, 24, benchmark-literals, ts-sdk)."

lint: ## Ruff lint check over entire codebase
	$(PYTHON) -m ruff check . --config pyproject.toml

lint-dashboard: ## Phase 1.6 gate: dashboard tabs must route DB via API
	$(PYTHON) eval/lint_dashboard_db_access.py

typecheck: ## Mypy type check over configured codebase
	$(PYTHON) -m mypy --config-file pyproject.toml

help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-15s\033[0m %s\n", $$1, "$$2"}'

test: ## Run the full eval/ and tests/ suites in-process with timeout guard
	$(MACOS_TEST_ENV) $(PYTHON) -m pytest eval/ tests/ --timeout=15 -q

test-safe: ## Run the full test suite subprocess-per-file (MPS/OpenMP crash-safe)
	$(MACOS_TEST_ENV) $(PYTHON) eval/run_full_suite.py

test-quick: ## Run only fast unit tests across eval/ and tests/ (skips slow-marked)
	$(MACOS_TEST_ENV) $(PYTHON) eval/run_full_suite.py --fast

test-affected: ## Run tests affected by local changes (fail-closed AST selector)
	$(MACOS_TEST_ENV) $(PYTHON) eval/run_full_suite.py --affected

test-file: ## Run a single test file: make test-file FILE=eval/test_foo.py
	@test -n "$(FILE)" || (echo "Usage: make test-file FILE=eval/test_foo.py" && exit 1)
	$(MACOS_TEST_ENV) $(PYTHON) -m pytest "$(FILE)" -q --tb=short --timeout=60

test-results: ## Show last full-suite results
	@cat eval/results/full_suite_results.txt 2>/dev/null || echo "No results yet — run 'make test'"

update-agents-md: ## Regenerate AUTO-GEN sections in AGENTS.md + docs/_meta.json + verify from live codebase
	$(PYTHON) scripts/gen_doc_meta.py
	$(PYTHON) infra/agents_md_generator.py
	$(PYTHON) scripts/verify_doc_meta.py

# ── Doc generation targets ──────────────────────────────────────────
# Run these when the relevant source of truth changes.
# Always run `make update-docs` after significant code changes.

update-docs: update-agents-md update-architecture update-mcp-tools update-readme update-mcp-surface update-schema update-config update-repowiki ## Regenerate all kernel docs and verify IDE contract read-only (run before every commit)
	$(PYTHON) scripts/gen_ide_memory_tools.py --check
	@echo "All kernel docs regenerated and IDE contract verified read-only."

update-ide-tools: ## Regenerate TypeScript tool definitions for IDE bridge
	$(PYTHON) scripts/gen_ide_memory_tools.py

update-repowiki: ## Verify and sync RepoWiki catalog & knowledge maps
	$(PYTHON) scripts/verify_repowiki.py

update-mcp-surface: ## Regenerate AUTO-GEN spans in docs/MCP_SURFACE.md (schema version) — run after any migration
	$(PYTHON) scripts/doc_drift_check.py --fix
	@echo "MCP_SURFACE.md synced."

update-architecture: ## Regenerate docs/architecture.md — run when adding/removing modules or changing LOC significantly
	$(PYTHON) scripts/generate_architecture_md.py

update-mcp-tools: ## Regenerate docs/reference/mcp-tools.md — run when adding/removing MCP tools or changing CORE/ADMIN split
	$(PYTHON) scripts/gen_mcp_tools_doc.py

update-schema: ## Regenerate schema docs — run after any migration (adds/alters tables)
	$(PYTHON) scripts/gen_schema_doc.py

update-config: ## Regenerate config docs — run after changing memory.toml or infra/config.py flags
	$(PYTHON) scripts/gen_config_doc.py

update-readme: ## Update README badges from live code — run after schema/tool/test count changes
	$(PYTHON) scripts/gen_readme_badges.py
test-clean: ## Clear pytest cache + temp junit XML
	rm -rf eval/.pytest_cache eval/__pycache__ /tmp/junit_*.xml /tmp/full_suite*.log

precommit: ## Run pre-commit hooks (install first: pre-commit install)
	pre-commit run --all-files

.PHONY: precommit
