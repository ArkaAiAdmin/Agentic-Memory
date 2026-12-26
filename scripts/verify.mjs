#!/usr/bin/env node

/**
 * Unified Verification Gate for Agentic Memory (Parallel DAG)
 *
 * Runs kernel lint, typecheck, rule guards, read-only doc checks, tests,
 * and (when affected or requested) IDE checks as a dependency-aware parallel DAG.
 *
 * Usage:
 *   node scripts/verify.mjs              # Full DAG (kernel + IDE)
 *   node scripts/verify.mjs --fast       # Fast verification (skips coverage)
 *   node scripts/verify.mjs --affected   # Skip ide/ when only kernel files changed
 *   node scripts/verify.mjs --dry-run    # Print resolved DAG without running steps
 */

import { execFileSync, spawn } from "node:child_process";
import os from "node:os";
import { performance } from "node:perf_hooks";

const args = process.argv.slice(2);
const isFast = args.includes("--fast");
const isAffected = args.includes("--affected");
const isDryRun = args.includes("--dry-run");

const colors = {
  reset: "\x1b[0m",
  bold: "\x1b[1m",
  green: "\x1b[32m",
  red: "\x1b[31m",
  yellow: "\x1b[33m",
  cyan: "\x1b[36m",
  dim: "\x1b[2m",
};

const MAX_CONCURRENCY = Math.max(2, Math.min(4, os.cpus().length || 2));

const VERIFY_ENV = {
  ...process.env,
  KMP_DUPLICATE_LIB_OK: process.env.KMP_DUPLICATE_LIB_OK ?? "TRUE",
  RAYON_NUM_THREADS: process.env.RAYON_NUM_THREADS ?? "1",
  OMP_NUM_THREADS: process.env.OMP_NUM_THREADS ?? "1",
  OPENBLAS_NUM_THREADS: process.env.OPENBLAS_NUM_THREADS ?? "1",
  MKL_NUM_THREADS: process.env.MKL_NUM_THREADS ?? "1",
  VECLIB_MAXIMUM_THREADS: process.env.VECLIB_MAXIMUM_THREADS ?? "1",
  NUMEXPR_NUM_THREADS: process.env.NUMEXPR_NUM_THREADS ?? "1",
  TOKENIZERS_PARALLELISM: process.env.TOKENIZERS_PARALLELISM ?? "false",
  OBJC_DISABLE_INITIALIZE_FORK_SAFETY:
    process.env.OBJC_DISABLE_INITIALIZE_FORK_SAFETY ?? "YES",
  HF_HUB_OFFLINE: process.env.HF_HUB_OFFLINE ?? "1",
};

/**
 * @returns {string[] | null} Changed repo-relative paths, or null if git fails.
 */
function detectChangedFiles() {
  try {
    const out = execFileSync("git", ["status", "--porcelain", "-uall"], {
      encoding: "utf8",
      stdio: ["ignore", "pipe", "ignore"],
    });
    const diffOut = execFileSync("git", ["diff", "--name-only", "HEAD"], {
      encoding: "utf8",
      stdio: ["ignore", "pipe", "ignore"],
    });
    const files = new Set();
    for (const line of out.split("\n")) {
      if (!line.trim()) continue;
      const entry = line.slice(3).trim();
      const target = entry.includes(" -> ") ? entry.split(" -> ").pop() : entry;
      if (target) files.add(target);
    }
    for (const line of diffOut.split("\n")) {
      if (line.trim()) files.add(line.trim());
    }
    return [...files];
  } catch {
    return null;
  }
}

/**
 * @typedef {{
 *   id: string,
 *   name: string,
 *   group: "kernel" | "ide",
 *   cmd: string,
 *   args: string[],
 *   cwd?: string,
 *   deps?: string[],
 * }} DagNode
 */

/** @returns {DagNode[]} */
function buildDag(includeIde) {
  /** @type {DagNode[]} */
  const nodes = [
    {
      id: "py-ruff",
      name: "Python Ruff Lint",
      group: "kernel",
      cmd: "./venv/bin/python",
      args: ["-m", "ruff", "check", ".", "--config", "pyproject.toml"],
    },
    {
      id: "py-mypy",
      name: "Python Mypy Typecheck",
      group: "kernel",
      cmd: "./venv/bin/python",
      args: ["-m", "mypy", "--config-file", "pyproject.toml"],
    },
    {
      id: "verify-rules",
      name: "Verify Rules & Read-Only Doc Drift",
      group: "kernel",
      cmd: "make",
      args: ["verify-rules"],
    },
    {
      id: "ide-contract-ro",
      name: "IDE Tool Contract Check (read-only)",
      group: "kernel",
      cmd: "./venv/bin/python",
      args: ["scripts/gen_ide_memory_tools.py", "--check"],
    },
    {
      id: "py-tests",
      name: isFast ? "Python Fast Tests (eval/ + tests/)" : "Python Tests (eval/ + tests/)",
      group: "kernel",
      cmd: "./venv/bin/python",
      args: isFast
        ? ["eval/run_full_suite.py", "--fast"]
        : ["eval/run_full_suite.py"],
      deps: ["py-ruff", "py-mypy", "verify-rules"],
    },
  ];

  if (includeIde) {
    nodes.push(
      {
        id: "ide-lint",
        name: "TypeScript ESLint (IDE)",
        group: "ide",
        cmd: "pnpm",
        args: ["--dir", "ide", "lint"],
      },
      {
        id: "ide-typecheck",
        name: "TypeScript Typecheck (IDE)",
        group: "ide",
        cmd: "pnpm",
        args: ["--dir", "ide", "typecheck"],
      },
      {
        id: "ide-rust-fmt",
        name: "Rust Formatting Check (IDE)",
        group: "ide",
        cmd: "cargo",
        args: ["fmt", "--all", "--check"],
        cwd: "ide",
      },
      {
        id: "ide-rust-clippy",
        name: "Rust Clippy -D warnings (IDE)",
        group: "ide",
        cmd: "cargo",
        args: ["clippy", "--workspace", "--all-targets", "--", "-D", "warnings"],
        cwd: "ide",
      },
      {
        id: "ide-ui-gov",
        name: "UI Governance & Contrast Audit (IDE)",
        group: "ide",
        cmd: "pnpm",
        args: ["--dir", "ide", "audit:ui-governance"],
        deps: ["ide-lint"],
      },
      {
        id: "ide-bundle",
        name: "Bundle Budget Check (IDE)",
        group: "ide",
        cmd: "pnpm",
        args: ["--dir", "ide", "check:bundle"],
        deps: ["ide-typecheck"],
      },
      {
        id: "ide-tests",
        name: isFast ? "IDE Workspace Tests" : "IDE Coverage Tests",
        group: "ide",
        cmd: "pnpm",
        args: ["--dir", "ide", isFast ? "test" : "test:coverage"],
        deps: ["ide-lint", "ide-typecheck"],
      },
    );
  }

  return nodes;
}

/**
 * @param {DagNode} node
 * @returns {Promise<{ id: string, name: string, durationMs: number, status: "pass" | "fail", error?: string }>}
 */
function runNode(node) {
  return new Promise((resolve) => {
    const start = performance.now();
    console.log(`  ${colors.cyan}▶${colors.reset} [${node.id}] ${node.name}`);

    const proc = spawn(node.cmd, node.args, {
      cwd: node.cwd || process.cwd(),
      stdio: ["ignore", "pipe", "pipe"],
      env: VERIFY_ENV,
    });

    let stderr = "";
    let stdout = "";

    proc.stdout.on("data", (data) => {
      stdout += data.toString();
    });

    proc.stderr.on("data", (data) => {
      stderr += data.toString();
    });

    proc.on("close", (code) => {
      const durationMs = Math.round(performance.now() - start);
      if (code === 0) {
        console.log(`  ${colors.green}✔${colors.reset} [${node.id}] ${node.name} ${colors.dim}(${durationMs}ms)${colors.reset}`);
        resolve({ id: node.id, name: node.name, durationMs, status: "pass" });
      } else {
        console.log(`  ${colors.red}✖${colors.reset} [${node.id}] ${node.name} ${colors.dim}(${durationMs}ms)${colors.reset}`);
        const output = (stderr + "\n" + stdout).trim();
        console.error(`\n${colors.dim}--- Output for ${node.id} (${node.name}) ---${colors.reset}`);
        console.error(output);
        console.error(`${colors.dim}----------------------------------------${colors.reset}\n`);
        resolve({ id: node.id, name: node.name, durationMs, status: "fail", error: output });
      }
    });

    proc.on("error", (err) => {
      const durationMs = Math.round(performance.now() - start);
      console.log(`  ${colors.red}✖${colors.reset} [${node.id}] ${node.name} ${colors.dim}(${durationMs}ms)${colors.reset}`);
      console.error(`\n${colors.red}${err.message}${colors.reset}\n`);
      resolve({ id: node.id, name: node.name, durationMs, status: "fail", error: err.message });
    });
  });
}

/**
 * Execute DAG nodes respecting `deps` and `MAX_CONCURRENCY`.
 * Independent nodes still run to completion so all errors surface in one pass.
 *
 * @param {DagNode[]} nodes
 */
async function executeDag(nodes) {
  const byId = new Map(nodes.map((n) => [n.id, n]));
  const status = new Map(); // id -> "pass" | "fail" | "skip"
  const running = new Map(); // id -> Promise
  const results = [];

  for (const node of nodes) {
    for (const dep of node.deps || []) {
      if (!byId.has(dep)) {
        throw new Error(`DAG node "${node.id}" references unknown dependency "${dep}"`);
      }
    }
  }

  while (status.size < nodes.length) {
    // Mark nodes whose dependency failed or was skipped
    let skippedAny = false;
    for (const node of nodes) {
      if (status.has(node.id) || running.has(node.id)) continue;
      const deps = node.deps || [];
      if (deps.some((d) => status.get(d) === "fail" || status.get(d) === "skip")) {
        status.set(node.id, "skip");
        results.push({ id: node.id, name: node.name, durationMs: 0, status: "skip" });
        console.log(`  ${colors.yellow}⊘${colors.reset} [${node.id}] ${node.name} ${colors.dim}(skipped: upstream failed)${colors.reset}`);
        skippedAny = true;
      }
    }

    // Launch all ready nodes up to MAX_CONCURRENCY
    for (const node of nodes) {
      if (running.size >= MAX_CONCURRENCY) break;
      if (status.has(node.id) || running.has(node.id)) continue;
      const deps = node.deps || [];
      if (deps.every((d) => status.get(d) === "pass")) {
        const p = runNode(node).then((res) => {
          running.delete(node.id);
          status.set(node.id, res.status);
          results.push(res);
          return res;
        });
        running.set(node.id, p);
      }
    }

    if (running.size > 0) {
      await Promise.race(running.values());
    } else if (!skippedAny && status.size < nodes.length) {
      const stuck = nodes.filter((n) => !status.has(n.id)).map((n) => n.id);
      throw new Error(`DAG cycle or deadlock detected involving: ${stuck.join(", ")}`);
    }
  }

  return results;
}

async function main() {
  const changed = isAffected ? detectChangedFiles() : null;
  const ideChanged =
    changed === null ? true : changed.some((f) => f === "ide" || f.startsWith("ide/"));
  const includeIde = !isAffected || ideChanged;

  const nodes = buildDag(includeIde);

  console.log(`\n${colors.bold}====================================================${colors.reset}`);
  console.log(`${colors.bold}   Unified Verification Gate — Agentic Memory   ${colors.reset}`);
  console.log(`   Mode: ${isFast ? colors.yellow + "FAST" : colors.green + "FULL"}${isAffected ? " + AFFECTED" : ""}${isDryRun ? " (DRY RUN)" : ""}${colors.reset}`);
  console.log(`   Concurrency: ${MAX_CONCURRENCY} · IDE checks: ${includeIde ? "INCLUDED" : "SKIPPED (kernel-only diff)"}`);
  console.log(`${colors.bold}====================================================${colors.reset}\n`);

  if (isDryRun) {
    for (const node of nodes) {
      const deps = node.deps && node.deps.length > 0 ? ` (after: ${node.deps.join(", ")})` : "";
      console.log(`  - [${node.id}] ${node.name}${deps}`);
      console.log(`    ${colors.dim}${node.cmd} ${node.args.join(" ")}${node.cwd ? ` (cwd=${node.cwd})` : ""}${colors.reset}`);
    }
    console.log();
    process.exit(0);
  }

  const globalStart = performance.now();
  const results = await executeDag(nodes);
  const totalDuration = ((performance.now() - globalStart) / 1000).toFixed(2);

  const failed = results.filter((r) => r.status === "fail");
  const skipped = results.filter((r) => r.status === "skip");
  const passed = results.filter((r) => r.status === "pass");

  console.log(`\n${colors.bold}----------------------------------------------------${colors.reset}`);
  if (failed.length > 0) {
    console.log(`${colors.red}${colors.bold}✖ VERIFICATION GATE FAILED${colors.reset} in ${totalDuration}s (${passed.length} pass, ${failed.length} fail, ${skipped.length} skip)`);
    console.log(`${colors.red}Failed: ${failed.map((r) => r.id).join(", ")}${colors.reset}\n`);
    process.exit(1);
  }
  console.log(`${colors.green}${colors.bold}✔ ALL ${passed.length} GATES PASSED${colors.reset} in ${totalDuration}s`);
  console.log(`${colors.green}Read-only doc checks, rule guards, types, lint, and tests verified.${colors.reset}\n`);
  process.exit(0);
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
