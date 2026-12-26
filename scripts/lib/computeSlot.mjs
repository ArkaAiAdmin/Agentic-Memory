import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

export const COMPUTE_SLOT_TOKEN_ENV = "AMI_COMPUTE_SLOT_TOKEN";
export const COMPUTE_SLOT_MAX_ENV = "AMI_COMPUTE_SLOTS";
export const COMPUTE_SLOT_DIR_ENV = "AMI_COMPUTE_SLOT_DIR";
export const COMPUTE_SLOT_WAIT_TIMEOUT_ENV = "AMI_COMPUTE_SLOT_WAIT_MS";

export const DEFAULT_MAX_COMPUTE_SLOTS = 2;
export const DEFAULT_STALE_CORRUPT_MS = 5_000;
export const DEFAULT_POLL_INTERVAL_MS = 150;
export const DEFAULT_WAIT_TIMEOUT_MS = 15 * 60 * 1000;

const SAFE_TOKEN_RE = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/;
const SLOT_FILE_RE = /^slot-(\d+)\.lock$/;
const MAX_PID = 0xffffffff;
const OPEN_NOFOLLOW = fs.constants.O_NOFOLLOW ?? 0;

function isTruthyCiFlag(value) {
  if (value == null) return false;
  const normalized = String(value).trim().toLowerCase();
  return normalized !== "" && normalized !== "0" && normalized !== "false";
}

/**
 * Return true when running inside a CI environment where host-level compute
 * slot throttling must be disabled.
 */
export function isCiEnv(env = process.env) {
  if (!env || typeof env !== "object") return false;
  return (
    isTruthyCiFlag(env.CI) ||
    String(env.GITHUB_ACTIONS || "").toLowerCase() === "true" ||
    String(env.GITLAB_CI || "").toLowerCase() === "true" ||
    String(env.BUILDKITE || "").toLowerCase() === "true" ||
    String(env.CIRCLECI || "").toLowerCase() === "true" ||
    String(env.TF_BUILD || "").toLowerCase() === "true" ||
    Boolean(env.JENKINS_URL && String(env.JENKINS_URL).trim())
  );
}

function getPosixUidSuffix() {
  return typeof process.getuid === "function" ? `-${process.getuid()}` : "";
}

/**
 * Resolve the cross-OS host-wide compute slot lock directory.
 * Mirrors agentic-memory-ide/scripts/lib/verify/computeSlot.mjs exactly.
 */
export function resolveComputeSlotDir(env = process.env, platform = process.platform) {
  const override = env?.[COMPUTE_SLOT_DIR_ENV]?.trim();
  if (override) {
    return path.resolve(override);
  }
  const homeDir =
    platform === "win32"
      ? env?.USERPROFILE || env?.HOME || os.homedir()
      : env?.HOME || env?.USERPROFILE || os.homedir();
  if (platform === "win32") {
    const localAppData = env?.LOCALAPPDATA?.trim();
    if (localAppData) {
      return path.win32.join(localAppData, "ami-compute-slots");
    }
    if (homeDir) {
      return path.win32.join(homeDir, ".cache", "ami-compute-slots");
    }
    return path.win32.join(os.tmpdir(), "ami-compute-slots");
  }
  if (homeDir) {
    return path.join(homeDir, ".cache", "ami-compute-slots");
  }
  return path.join(os.tmpdir(), `ami-compute-slots${getPosixUidSuffix()}`);
}

/**
 * Resolve the configured maximum number of concurrent host compute slots.
 */
export function resolveMaxComputeSlots(env = process.env) {
  const raw = env?.[COMPUTE_SLOT_MAX_ENV]?.trim();
  if (!raw) return DEFAULT_MAX_COMPUTE_SLOTS;
  const parsed = Number(raw);
  if (!Number.isInteger(parsed) || parsed < 1) {
    throw new Error(`Invalid ${COMPUTE_SLOT_MAX_ENV}="${raw}" (expected positive integer)`);
  }
  return parsed;
}

function resolveWaitTimeoutMs(env = process.env, explicitTimeoutMs) {
  if (explicitTimeoutMs != null) {
    const val = Number(explicitTimeoutMs);
    return Number.isFinite(val) && val >= 0 ? val : DEFAULT_WAIT_TIMEOUT_MS;
  }
  const raw = env?.[COMPUTE_SLOT_WAIT_TIMEOUT_ENV]?.trim();
  if (!raw) return DEFAULT_WAIT_TIMEOUT_MS;
  const parsed = Number(raw);
  if (!Number.isFinite(parsed) || parsed < 0) {
    throw new Error(`Invalid ${COMPUTE_SLOT_WAIT_TIMEOUT_ENV}="${raw}" (expected non-negative number)`);
  }
  return parsed;
}

/**
 * Cross-OS PID liveness check using signal 0.
 */
export function isPidAlive(pid) {
  if (!Number.isInteger(pid) || pid <= 0 || pid > MAX_PID) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (err) {
    return err?.code === "EPERM";
  }
}

function parseSlotMetadata(lockPath) {
  let st;
  try {
    st = fs.lstatSync(lockPath);
  } catch {
    return { stat: null, meta: null };
  }
  if (st.isSymbolicLink() || !st.isFile()) return { stat: st, meta: null };
  try {
    const raw = fs.readFileSync(lockPath, "utf8");
    if (!raw.trim()) return { stat: st, meta: null };
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      return { stat: st, meta: null };
    }
    return { stat: st, meta: parsed };
  } catch {
    return { stat: st, meta: null };
  }
}

function isSlotLockStale(
  lockPath,
  {
    nowMs = Date.now(),
    corruptGraceMs = DEFAULT_STALE_CORRUPT_MS,
    isPidAliveFn = isPidAlive,
  } = {},
) {
  const { stat, meta } = parseSlotMetadata(lockPath);
  if (!stat) return false;
  if (stat.isSymbolicLink() || !stat.isFile()) return true;
  const ageMs = nowMs - stat.mtimeMs;
  if (meta && Number.isInteger(meta.pid) && meta.pid > 0 && meta.pid <= MAX_PID) {
    if (meta.pid === process.pid) return false;
    if (!isPidAliveFn(meta.pid)) return true;
    return false;
  }
  return ageMs >= corruptGraceMs;
}

function findActiveLockForToken(slotDir, token, isPidAliveFn = isPidAlive) {
  if (typeof token !== "string" || !SAFE_TOKEN_RE.test(token)) return null;
  let entries;
  try {
    entries = fs.readdirSync(slotDir);
  } catch {
    return null;
  }
  for (const name of entries) {
    const match = SLOT_FILE_RE.exec(name);
    if (!match) continue;
    const lockPath = path.join(slotDir, name);
    const { meta } = parseSlotMetadata(lockPath);
    if (!meta || meta.token !== token) continue;
    if (
      Number.isInteger(meta.pid) &&
      meta.pid > 0 &&
      meta.pid <= MAX_PID &&
      isPidAliveFn(meta.pid)
    ) {
      return { slotIndex: Number(match[1]), lockPath, meta };
    }
  }
  return null;
}

function releaseLockByToken(lockPath, token) {
  try {
    const { stat, meta } = parseSlotMetadata(lockPath);
    if (stat && !stat.isSymbolicLink() && stat.isFile() && meta && meta.token === token) {
      fs.rmSync(lockPath, { force: true });
      return true;
    }
  } catch {
    // Ignore cleanup errors during release/exit
  }
  return false;
}

function tryAcquireReapLock(reapLockPath, { nowMs, corruptGraceMs, isPidAliveFn }) {
  const token = `${process.pid}-${nowMs}-${crypto.randomBytes(6).toString("hex")}`;
  const flags =
    fs.constants.O_CREAT | fs.constants.O_EXCL | fs.constants.O_WRONLY | OPEN_NOFOLLOW;
  for (let attempt = 0; attempt < 2; attempt += 1) {
    let fd;
    let created = false;
    try {
      fd = fs.openSync(reapLockPath, flags, 0o600);
      created = true;
      fs.writeFileSync(fd, JSON.stringify({ pid: process.pid, token, startedAtMs: nowMs }), "utf8");
      fs.closeSync(fd);
      fd = undefined;
      return () => releaseLockByToken(reapLockPath, token);
    } catch (err) {
      if (fd !== undefined) {
        try {
          fs.closeSync(fd);
        } catch {
          // Ignore close failure
        }
      }
      if (created && err?.code !== "EEXIST") {
        try {
          fs.rmSync(reapLockPath, { force: true });
        } catch {
          // Ignore cleanup failure
        }
      }
      if (err?.code !== "EEXIST") return null;
      if (attempt === 0 && isSlotLockStale(reapLockPath, { nowMs, corruptGraceMs, isPidAliveFn })) {
        try {
          const { stat, meta } = parseSlotMetadata(reapLockPath);
          const hasValidPid =
            meta !== null &&
            Number.isInteger(meta.pid) &&
            meta.pid > 0 &&
            meta.pid <= MAX_PID;
          if (
            stat &&
            (stat.isSymbolicLink() ||
              !stat.isFile() ||
              !meta ||
              !hasValidPid ||
              !isPidAliveFn(meta.pid))
          ) {
            fs.rmSync(reapLockPath, { force: true });
            continue;
          }
        } catch {
          // Concurrent cleanup
        }
      }
      return null;
    }
  }
  return null;
}

function reclaimStaleLock(lockPath, staleOpts) {
  const reapLockPath = `${lockPath}.reap.lock`;
  const releaseReap = tryAcquireReapLock(reapLockPath, staleOpts);
  if (!releaseReap) return false;
  try {
    // Re-verify staleness AFTER holding the per-lock reaper mutex to prevent stealing live locks.
    if (!isSlotLockStale(lockPath, staleOpts)) {
      return false;
    }
    const reclaimPath = `${lockPath}.reclaim-${process.pid}-${crypto.randomBytes(6).toString("hex")}`;
    fs.renameSync(lockPath, reclaimPath);
    fs.rmSync(reclaimPath, { force: true });
    return true;
  } catch {
    return false;
  } finally {
    releaseReap();
  }
}

function tryAcquireSlotOnce({
  slotDir,
  maxSlots,
  label,
  repoRoot,
  nowMs,
  corruptGraceMs,
  isPidAliveFn,
}) {
  fs.mkdirSync(slotDir, { recursive: true, mode: 0o700 });
  const token = `${process.pid}-${nowMs}-${crypto.randomBytes(8).toString("hex")}`;
  const flags =
    fs.constants.O_CREAT | fs.constants.O_EXCL | fs.constants.O_WRONLY | OPEN_NOFOLLOW;

  for (let slotIndex = 0; slotIndex < maxSlots; slotIndex += 1) {
    const lockPath = path.join(slotDir, `slot-${slotIndex}.lock`);
    for (let attempt = 0; attempt < 2; attempt += 1) {
      let fd;
      let created = false;
      try {
        fd = fs.openSync(lockPath, flags, 0o600);
        created = true;
        const payload = {
          pid: process.pid,
          token,
          slotIndex,
          label: String(label || "verify"),
          repoRoot: repoRoot ? path.resolve(repoRoot) : process.cwd(),
          startedAtMs: nowMs,
          startedAt: new Date(nowMs).toISOString(),
        };
        fs.writeFileSync(fd, JSON.stringify(payload), "utf8");
        fs.closeSync(fd);
        fd = undefined;

        let released = false;
        const onExit = () => {
          if (!released) {
            released = true;
            releaseLockByToken(lockPath, token);
          }
        };
        process.once("exit", onExit);

        return {
          acquired: true,
          reentrant: false,
          bypassed: false,
          reason: null,
          slotIndex,
          slotDir,
          lockPath,
          token,
          release() {
            if (released) return;
            released = true;
            process.off("exit", onExit);
            releaseLockByToken(lockPath, token);
          },
        };
      } catch (err) {
        if (fd !== undefined) {
          try {
            fs.closeSync(fd);
          } catch {
            // Ignore close failure
          }
        }
        if (created && err?.code !== "EEXIST") {
          try {
            fs.rmSync(lockPath, { force: true });
          } catch {
            // Ignore cleanup failure
          }
        }
        if (err?.code !== "EEXIST") {
          throw err;
        }
        const staleOpts = { nowMs, corruptGraceMs, isPidAliveFn };
        if (
          attempt === 0 &&
          isSlotLockStale(lockPath, staleOpts) &&
          reclaimStaleLock(lockPath, staleOpts)
        ) {
          continue;
        }
        break;
      }
    }
  }

  return null;
}

function sleepAbortable(ms, signal) {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      const err = new Error("Compute slot wait aborted");
      err.aborted = true;
      reject(err);
      return;
    }
    const timer = setTimeout(() => {
      if (signal) signal.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    const onAbort = () => {
      clearTimeout(timer);
      const err = new Error("Compute slot wait aborted");
      err.aborted = true;
      reject(err);
    };
    if (signal) {
      signal.addEventListener("abort", onAbort, { once: true });
    }
  });
}

/**
 * Acquire a host-wide compute slot semaphore.
 *
 * - Disabled in CI (`isCiEnv(env)`).
 * - Re-entrant when `AMI_COMPUTE_SLOT_TOKEN` matches an active live slot lock.
 * - Reaps stale lockfiles left behind by dead PIDs, symlinks, or truncated writes.
 */
export async function acquireComputeSlot({
  env = process.env,
  slotDir,
  maxSlots,
  label = "verify",
  repoRoot = process.cwd(),
  pollIntervalMs = DEFAULT_POLL_INTERVAL_MS,
  waitTimeoutMs,
  corruptGraceMs = DEFAULT_STALE_CORRUPT_MS,
  signal,
  isPidAliveFn = isPidAlive,
  onWait,
} = {}) {
  if (isCiEnv(env)) {
    return {
      acquired: false,
      reentrant: false,
      bypassed: true,
      reason: "ci-disabled",
      slotIndex: null,
      slotDir: null,
      lockPath: null,
      token: null,
      release() {},
    };
  }

  const resolvedSlotDir = slotDir ? path.resolve(slotDir) : resolveComputeSlotDir(env);
  const resolvedMaxSlots = maxSlots ?? resolveMaxComputeSlots(env);
  if (!Number.isInteger(resolvedMaxSlots) || resolvedMaxSlots < 1) {
    throw new Error(`Invalid maxSlots=${String(resolvedMaxSlots)} (expected positive integer)`);
  }

  const inheritedToken = env?.[COMPUTE_SLOT_TOKEN_ENV]?.trim();
  if (inheritedToken) {
    const active = findActiveLockForToken(resolvedSlotDir, inheritedToken, isPidAliveFn);
    if (active) {
      return {
        acquired: true,
        reentrant: true,
        bypassed: false,
        reason: "reentrant-token",
        slotIndex: active.slotIndex,
        slotDir: resolvedSlotDir,
        lockPath: active.lockPath,
        token: inheritedToken,
        release() {},
      };
    }
  }

  const timeoutMs = resolveWaitTimeoutMs(env, waitTimeoutMs);
  const startMs = Date.now();
  let notifiedWait = false;

  for (;;) {
    if (signal?.aborted) {
      const err = new Error("Compute slot acquisition aborted");
      err.aborted = true;
      throw err;
    }

    const nowMs = Date.now();
    const acquired = tryAcquireSlotOnce({
      slotDir: resolvedSlotDir,
      maxSlots: resolvedMaxSlots,
      label,
      repoRoot,
      nowMs,
      corruptGraceMs,
      isPidAliveFn,
    });
    if (acquired) {
      return acquired;
    }

    const elapsedMs = nowMs - startMs;
    if (elapsedMs >= timeoutMs) {
      throw new Error(
        `Timed out after ${timeoutMs}ms waiting for a host compute slot (${resolvedMaxSlots} max in ${resolvedSlotDir})`,
      );
    }

    if (!notifiedWait) {
      notifiedWait = true;
      if (typeof onWait === "function") {
        onWait({ slotDir: resolvedSlotDir, maxSlots: resolvedMaxSlots, elapsedMs });
      }
    }

    const remainingMs = timeoutMs - elapsedMs;
    await sleepAbortable(Math.max(10, Math.min(pollIntervalMs, remainingMs)), signal);
  }
}

/**
 * Run `fn` while holding a host compute slot, exporting `AMI_COMPUTE_SLOT_TOKEN`
 * into `env` for nested re-entrant invocations and restoring it in `finally`.
 */
export async function withComputeSlot(fn, options = {}) {
  const env = options.env ?? process.env;
  const slot = await acquireComputeSlot({ ...options, env });
  const prevToken = env[COMPUTE_SLOT_TOKEN_ENV];
  const hadPrevToken = Object.prototype.hasOwnProperty.call(env, COMPUTE_SLOT_TOKEN_ENV);
  const didSetToken = !slot.bypassed && !slot.reentrant && Boolean(slot.token);
  if (didSetToken) {
    env[COMPUTE_SLOT_TOKEN_ENV] = slot.token;
  }
  try {
    return await fn(slot);
  } finally {
    if (didSetToken) {
      if (hadPrevToken) {
        env[COMPUTE_SLOT_TOKEN_ENV] = prevToken;
      } else {
        delete env[COMPUTE_SLOT_TOKEN_ENV];
      }
    }
    slot.release();
  }
}
