"""Targeted unit tests for Kernel Compute Wins Wave 3:
- Host compute slot semaphore (eval/_compute_slot.py & scripts/lib/computeSlot.mjs interop)
- Rule 16 active T3 Code worktree hygiene (scripts/check_worktrees.py)
- Wave 2 R2 nit: _ce_chunk_predict routing in search/rerankers.py
- scripts/setup-worktree.sh dry-run & env contract
"""

from __future__ import annotations

import ast
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


# ---------------------------------------------------------------------------
# 1. Host compute slot semaphore (Python)
# ---------------------------------------------------------------------------


def test_compute_slot_ci_bypass(tmp_path: Path) -> None:
    from eval import _compute_slot as cs

    for ci_env in (
        {"CI": "true"},
        {"CI": "1"},
        {"GITHUB_ACTIONS": "true"},
        {"GITLAB_CI": "true"},
        {"BUILDKITE": "true"},
        {"CIRCLECI": "true"},
        {"TF_BUILD": "true"},
        {"JENKINS_URL": "https://ci.example"},
    ):
        assert cs.is_ci_env(ci_env) is True
        h = cs.acquire_compute_slot(env=ci_env, slot_dir=tmp_path)
        assert h.bypassed is True
        assert h.acquired is False
        assert h.token is None
        h.release()

    for local_env in ({}, {"CI": "0"}, {"CI": "false"}, {"GITHUB_ACTIONS": "false"}):
        assert cs.is_ci_env(local_env) is False


def test_compute_slot_acquire_exclusion_and_release(tmp_path: Path) -> None:
    from eval import _compute_slot as cs

    env = {"AMI_COMPUTE_SLOT_DIR": str(tmp_path), "AMI_COMPUTE_SLOTS": "2"}
    h0 = cs.acquire_compute_slot(env=env, label="job-a", repo_root=REPO_ROOT)
    assert h0.acquired is True and h0.reentrant is False and h0.slot_index == 0
    assert h0.lock_path is not None and h0.lock_path.exists()

    h1 = cs.acquire_compute_slot(env=env, label="job-b", repo_root=REPO_ROOT)
    assert h1.acquired is True and h1.reentrant is False and h1.slot_index == 1

    with pytest.raises(TimeoutError):
        cs.acquire_compute_slot(
            env=env,
            label="job-c",
            wait_timeout_ms=60,
            poll_interval_ms=20,
        )

    h0.release()
    h0.release()  # idempotent
    assert not h0.lock_path.exists()

    h2 = cs.acquire_compute_slot(env=env, label="job-c", wait_timeout_ms=200)
    assert h2.acquired is True and h2.slot_index == 0
    h2.release()
    h1.release()


def test_compute_slot_reentrancy_and_env_restore(tmp_path: Path) -> None:
    from eval import _compute_slot as cs

    env: dict[str, str] = {"AMI_COMPUTE_SLOT_DIR": str(tmp_path), "AMI_COMPUTE_SLOTS": "1"}
    with cs.compute_slot(env=env, label="outer", install_signal_handlers=False) as outer:
        assert outer.acquired is True and outer.reentrant is False
        assert env[cs.COMPUTE_SLOT_TOKEN_ENV] == outer.token

        with cs.compute_slot(env=env, label="inner", install_signal_handlers=False) as inner:
            assert inner.acquired is True and inner.reentrant is True
            assert inner.slot_index == outer.slot_index
            assert inner.token == outer.token

        # Inner release must NOT delete outer lockfile
        assert outer.lock_path is not None and outer.lock_path.exists()

    assert cs.COMPUTE_SLOT_TOKEN_ENV not in env
    assert outer.lock_path is not None and not outer.lock_path.exists()

    # Exception inside context manager still cleans up lockfile and env
    with pytest.raises(RuntimeError, match="boom"):
        with cs.compute_slot(env=env, label="err-job", install_signal_handlers=False):
            assert list(tmp_path.glob("slot-*.lock"))
            raise RuntimeError("boom")
    assert cs.COMPUTE_SLOT_TOKEN_ENV not in env
    assert not list(tmp_path.glob("slot-*.lock"))


def test_compute_slot_reaps_dead_pid_corrupt_and_symlink(tmp_path: Path) -> None:
    from eval import _compute_slot as cs

    # 1. Dead PID lockfile
    dead_lock = tmp_path / "slot-0.lock"
    dead_lock.write_text(
        json.dumps({"pid": 999999, "token": "dead-1", "slotIndex": 0}),
        encoding="utf-8",
    )
    h = cs.acquire_compute_slot(
        env={},
        slot_dir=tmp_path,
        max_slots=1,
        is_pid_alive_fn=lambda pid: pid == os.getpid(),
    )
    assert h.acquired is True and h.slot_index == 0
    h.release()

    # 2. Corrupt lockfile past grace period
    corrupt_lock = tmp_path / "slot-0.lock"
    corrupt_lock.write_text("{truncated", encoding="utf-8")
    old_ts = time.time() - 30.0
    os.utime(corrupt_lock, (old_ts, old_ts))
    h2 = cs.acquire_compute_slot(env={}, slot_dir=tmp_path, max_slots=1, corrupt_grace_ms=5000)
    assert h2.acquired is True and h2.slot_index == 0
    h2.release()

    # 3. Symlink lockfile must be reclaimed without touching target
    target = tmp_path / "victim.txt"
    target.write_text("do-not-delete", encoding="utf-8")
    sym_lock = tmp_path / "slot-0.lock"
    sym_lock.symlink_to(target)
    h3 = cs.acquire_compute_slot(env={}, slot_dir=tmp_path, max_slots=1)
    assert h3.acquired is True and h3.slot_index == 0
    h3.release()
    assert target.read_text(encoding="utf-8") == "do-not-delete"


def test_compute_slot_validation_bounds(tmp_path: Path) -> None:
    from eval import _compute_slot as cs

    assert cs.is_pid_alive(0) is False
    assert cs.is_pid_alive(-1) is False
    assert cs.is_pid_alive(True) is False
    assert cs.is_pid_alive(0xFFFFFFFF + 1) is False

    with pytest.raises(ValueError):
        cs.resolve_max_compute_slots({"AMI_COMPUTE_SLOTS": "0"})
    with pytest.raises(ValueError):
        cs.resolve_max_compute_slots({"AMI_COMPUTE_SLOTS": "abc"})
    with pytest.raises(ValueError):
        cs.acquire_compute_slot(env={"AMI_COMPUTE_SLOT_WAIT_MS": "-5"}, slot_dir=tmp_path)

    # Malicious token rejected by re-entrancy scan
    assert cs._find_active_lock_for_token(tmp_path, "../escape") is None


def test_compute_slot_sigterm_releases_lock(tmp_path: Path) -> None:
    ready_file = tmp_path / "ready"
    script = (
        "import sys, time\n"
        f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
        "from pathlib import Path\n"
        "from eval._compute_slot import compute_slot\n"
        f"with compute_slot(env={{'AMI_COMPUTE_SLOT_DIR': {str(tmp_path)!r}, 'AMI_COMPUTE_SLOTS': '1'}}, label='sig-test'):\n"
        f"    Path({str(ready_file)!r}).write_text('ok', encoding='utf-8')\n"
        "    time.sleep(30)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.time() + 10.0
        while not ready_file.exists() and time.time() < deadline:
            time.sleep(0.05)
        assert ready_file.exists()
        assert len(list(tmp_path.glob("slot-*.lock"))) == 1
        proc.terminate()
        rc = proc.wait(timeout=10)
        assert rc == 128 + signal.SIGTERM
        assert not list(tmp_path.glob("slot-*.lock"))
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_compute_slot_reaps_invalid_pid_reap_lock_py_and_node(tmp_path: Path) -> None:
    from eval import _compute_slot as cs

    # Python: aged .reap.lock containing {} or {"pid": null} or out-of-range pid gets reaped
    old_ts = time.time() - 30.0
    for idx, payload in enumerate(({}, {"pid": None}, {"pid": 0xFFFFFFFF + 1}, {"pid": True})):
        slot_lock = tmp_path / "slot-0.lock"
        reap_lock = tmp_path / "slot-0.lock.reap.lock"
        slot_lock.write_text(
            json.dumps({"pid": 999999, "token": f"dead-{idx}", "slotIndex": 0}),
            encoding="utf-8",
        )
        reap_lock.write_text(json.dumps(payload), encoding="utf-8")
        os.utime(reap_lock, (old_ts, old_ts))

        h = cs.acquire_compute_slot(
            env={},
            slot_dir=tmp_path,
            max_slots=1,
            corrupt_grace_ms=5000,
            is_pid_alive_fn=lambda pid: pid == os.getpid(),
        )
        assert h.acquired is True and h.slot_index == 0
        assert not reap_lock.exists()
        h.release()

    # Node: aged .reap.lock containing {} / {"pid": null} / out-of-range pid gets reaped
    mjs_path = REPO_ROOT / "scripts" / "lib" / "computeSlot.mjs"
    for idx, payload in enumerate(({}, {"pid": None}, {"pid": 0xFFFFFFFF + 1})):
        slot_lock = tmp_path / "slot-0.lock"
        reap_lock = tmp_path / "slot-0.lock.reap.lock"
        slot_lock.write_text(
            json.dumps({"pid": 999999, "token": f"dead-node-{idx}", "slotIndex": 0}),
            encoding="utf-8",
        )
        reap_lock.write_text(json.dumps(payload), encoding="utf-8")
        os.utime(reap_lock, (old_ts, old_ts))

        node_code = (
            f"import {{ acquireComputeSlot }} from {json.dumps(mjs_path.as_uri())};"
            "const s = await acquireComputeSlot({"
            " env: { AMI_COMPUTE_SLOT_DIR: process.env.AMI_COMPUTE_SLOT_DIR },"
            " maxSlots: 1, corruptGraceMs: 5000, waitTimeoutMs: 200 });"
            "console.log(JSON.stringify({ acquired: s.acquired, slotIndex: s.slotIndex }));"
            "s.release();"
        )
        out = subprocess.check_output(
            ["node", "--input-type=module", "-e", node_code],
            env={**os.environ, "AMI_COMPUTE_SLOT_DIR": str(tmp_path), "CI": ""},
            text=True,
            timeout=15,
        )
        assert json.loads(out.strip()) == {"acquired": True, "slotIndex": 0}
        assert not reap_lock.exists()


def test_compute_slot_signal_does_not_release_before_finally(tmp_path: Path) -> None:
    ready_file = tmp_path / "ready"
    probe_file = tmp_path / "probe.json"
    script = (
        "import json, sys, time\n"
        f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
        "from pathlib import Path\n"
        "from eval._compute_slot import compute_slot\n"
        f"slot_dir = Path({str(tmp_path)!r})\n"
        "probe = {'on_signal_lock_present': None, 'caller_finally_lock_present': None}\n"
        "def _on_sig(_sig):\n"
        "    probe['on_signal_lock_present'] = bool(list(slot_dir.glob('slot-*.lock')))\n"
        "try:\n"
        "    with compute_slot(env={'AMI_COMPUTE_SLOT_DIR': str(slot_dir), 'AMI_COMPUTE_SLOTS': '1'}, label='sig-defer', on_signal=_on_sig):\n"
        f"        Path({str(ready_file)!r}).write_text('ok', encoding='utf-8')\n"
        "        try:\n"
        "            time.sleep(30)\n"
        "        finally:\n"
        "            probe['caller_finally_lock_present'] = bool(list(slot_dir.glob('slot-*.lock')))\n"
        "finally:\n"
        f"    Path({str(probe_file)!r}).write_text(json.dumps(probe), encoding='utf-8')\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.time() + 10.0
        while not ready_file.exists() and time.time() < deadline:
            time.sleep(0.05)
        assert ready_file.exists()
        proc.terminate()
        rc = proc.wait(timeout=10)
        assert rc == 128 + signal.SIGTERM
        assert not list(tmp_path.glob("slot-*.lock"))
        probe = json.loads(probe_file.read_text(encoding="utf-8"))
        assert probe == {
            "on_signal_lock_present": True,
            "caller_finally_lock_present": True,
        }
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_run_full_suite_shutting_down_blocks_spawn(tmp_path: Path) -> None:
    from eval import run_full_suite as rfs

    test_file = tmp_path / "test_dummy.py"
    test_file.write_text("def test_ok(): pass\n", encoding="utf-8")
    rfs._shutting_down.set()
    try:
        with patch.object(rfs.subprocess, "Popen") as popen_mock:
            res = rfs._run_pytest_batch([test_file], dict(os.environ), False, 10)
            popen_mock.assert_not_called()
            assert "shutting down" in res["output"]
            assert res["rc"] == -1
    finally:
        rfs._shutting_down.clear()


def test_compute_slot_node_python_interop(tmp_path: Path) -> None:
    from eval import _compute_slot as cs

    mjs_path = REPO_ROOT / "scripts" / "lib" / "computeSlot.mjs"
    ci_clear = {
        "CI": "",
        "GITHUB_ACTIONS": "",
        "GITLAB_CI": "",
        "BUILDKITE": "",
        "CIRCLECI": "",
        "TF_BUILD": "",
        "JENKINS_URL": "",
    }
    # Python acquires slot -> Node recognizes token as re-entrant
    env: dict[str, str] = {"AMI_COMPUTE_SLOT_DIR": str(tmp_path), "AMI_COMPUTE_SLOTS": "1"}
    with cs.compute_slot(env=env, label="py-parent", install_signal_handlers=False) as py_slot:
        node_code = (
            f"import {{ acquireComputeSlot }} from {json.dumps(mjs_path.as_uri())};"
            "const s = await acquireComputeSlot({ env: process.env, maxSlots: 1, waitTimeoutMs: 100 });"
            "console.log(JSON.stringify({ acquired: s.acquired, reentrant: s.reentrant, slotIndex: s.slotIndex }));"
            "s.release();"
        )
        out = subprocess.check_output(
            ["node", "--input-type=module", "-e", node_code],
            env={**os.environ, **ci_clear, **env},
            text=True,
            timeout=15,
        )
        res = json.loads(out.strip())
        assert res == {"acquired": True, "reentrant": True, "slotIndex": py_slot.slot_index}
        # Lock still intact after Node's re-entrant release
        assert py_slot.lock_path is not None and py_slot.lock_path.exists()

    # Node verifies CI bypass and dead-PID reaping
    dead_lock = tmp_path / "slot-0.lock"
    dead_lock.write_text(
        json.dumps({"pid": 999998, "token": "dead-py", "slotIndex": 0}),
        encoding="utf-8",
    )
    node_ci_reap = (
        f"import {{ acquireComputeSlot }} from {json.dumps(mjs_path.as_uri())};"
        "const ci = await acquireComputeSlot({ env: { CI: 'true' }, slotDir: process.env.AMI_COMPUTE_SLOT_DIR });"
        "const r = await acquireComputeSlot({ env: { AMI_COMPUTE_SLOT_DIR: process.env.AMI_COMPUTE_SLOT_DIR }, maxSlots: 1, waitTimeoutMs: 200 });"
        "const out = { ciBypassed: ci.bypassed, reaped: r.acquired && r.slotIndex === 0 };"
        "r.release();"
        "console.log(JSON.stringify(out));"
    )
    out2 = subprocess.check_output(
        ["node", "--input-type=module", "-e", node_ci_reap],
        env={**os.environ, "AMI_COMPUTE_SLOT_DIR": str(tmp_path)},
        text=True,
        timeout=15,
    )
    assert json.loads(out2.strip()) == {"ciBypassed": True, "reaped": True}


# ---------------------------------------------------------------------------
# 2. Rule 16: scripts/check_worktrees.py
# ---------------------------------------------------------------------------


def test_check_worktrees_rule16_active_t3_and_violations(tmp_path: Path) -> None:
    from scripts import check_worktrees as cw

    primary = tmp_path / "repo"
    t3_root = tmp_path / "t3" / "worktrees"
    spoof_root = tmp_path / "t3" / "worktrees-evil"
    active_t3 = t3_root / "agentic-memory" / "active-wt"
    stale_t3 = t3_root / "agentic-memory" / "stale-wt"
    non_t3 = tmp_path / "parallel-wt"
    spoof_wt = spoof_root / "spoof"
    missing_t3 = t3_root / "agentic-memory" / "missing-wt"

    for d in (primary, active_t3, stale_t3, non_t3, spoof_wt):
        d.mkdir(parents=True)
    for d in (active_t3, stale_t3):
        (d / ".git").write_text("gitdir: /nonexistent\n", encoding="utf-8")

    now = time.time()
    old = now - 72 * 3600.0
    os.utime(stale_t3, (old, old))
    os.utime(stale_t3 / ".git", (old, old))

    porcelain = "\n\n".join(
        [
            f"worktree {primary}\nHEAD 000000\nbranch refs/heads/main",
            f"worktree {active_t3}\nHEAD 111111\nbranch refs/heads/t3-active",
            f"worktree {stale_t3}\nHEAD 222222\nbranch refs/heads/t3-stale",
            f"worktree {non_t3}\nHEAD 333333\nbranch refs/heads/other",
            f"worktree {spoof_wt}\nHEAD 444444\nbranch refs/heads/spoof",
            f"worktree {missing_t3}\nHEAD 555555\ndetached",
            f"worktree {t3_root / 'prunable-wt'}\nHEAD 666666\nprunable gitdir file points to non-existent location",
        ]
    )
    entries = cw.parse_worktree_porcelain(porcelain)
    assert len(entries) == 7

    with patch.object(cw, "_is_worktree_dirty", side_effect=lambda p: p == stale_t3):
        active, violations = cw.classify_worktrees(
            entries,
            t3_root=t3_root,
            ttl_seconds=48 * 3600.0,
            now=now,
            cwd=primary,
        )

    assert [e.path for e in active] == [active_t3]
    reasons = {e.path: reason for e, reason in violations}
    assert "stale T3 worktree" in reasons[stale_t3] and "dirty" in reasons[stale_t3]
    assert "non-T3 parallel worktree" in reasons[non_t3]
    assert "non-T3 parallel worktree" in reasons[spoof_wt]
    assert "missing on disk" in reasons[missing_t3]
    assert "prunable" in reasons[t3_root / "prunable-wt"]

    # Current cwd inside an otherwise-old T3 worktree counts as active
    active_cwd, viol_cwd = cw.classify_worktrees(
        [entries[0], entries[2]],
        t3_root=t3_root,
        ttl_seconds=48 * 3600.0,
        now=now,
        cwd=stale_t3,
    )
    assert [e.path for e in active_cwd] == [stale_t3]
    assert viol_cwd == []


# ---------------------------------------------------------------------------
# 3. Wave 2 R2 nit: search/rerankers.py routes all CE predict calls via helper
# ---------------------------------------------------------------------------


def test_rerankers_all_predict_calls_route_through_ce_chunk_predict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import search.rerankers as rr

    monkeypatch.delenv("MEMORY_RERANKER_DISABLED", raising=False)

    src_path = REPO_ROOT / "search" / "rerankers.py"
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    raw_predict_lines: list[int] = []

    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "_ce_chunk_predict":
            continue
        for sub in ast.walk(node):
            if (
                isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Attribute)
                and sub.func.attr == "predict"
            ):
                raw_predict_lines.append(sub.lineno)

    assert raw_predict_lines == [], (
        f"Direct .predict() calls bypass _ce_chunk_predict at lines: {raw_predict_lines}"
    )

    class _FakeModel:
        def predict(self, pairs, show_progress_bar=False, batch_size=16):
            return [float((i % 5) - 2) for i, _ in enumerate(pairs)]

    rows = [
        (f"id-{i}", f"doc text {i} alpha beta", "f.md", "[]", "2026-01-01", i + 1, 0.1 + 0.05 * i, 0.5, 3, 0, None, None)
        for i in range(8)
    ]
    calls: list[int] = []
    real_helper = rr._ce_chunk_predict

    def _spy(model, pairs, *, show_progress_bar=False, batch_size=16):
        calls.append(len(pairs))
        return real_helper(model, pairs, show_progress_bar=show_progress_bar, batch_size=batch_size)

    with (
        patch.object(rr, "_get_ce_chunk_model", return_value=_FakeModel()),
        patch.object(rr, "_ce_chunk_predict", side_effect=_spy),
    ):
        rr._apply_weak_ce_rerank("alpha beta", rows, top_k=8)
        assert len(calls) == 1
        assert rr._CE_CHUNK_IN_FLIGHT == 0

        calls.clear()
        rr._apply_combined_ce_rerank("alpha beta", rows, weak_k=8, chunk_k=8)
        assert len(calls) == 2
        assert rr._CE_CHUNK_IN_FLIGHT == 0


# ---------------------------------------------------------------------------
# 4. scripts/setup-worktree.sh contract
# ---------------------------------------------------------------------------


def test_check_worktrees_rejects_bad_ttl_and_degenerate_roots(tmp_path: Path) -> None:
    from scripts import check_worktrees as cw

    default_ttl = cw.DEFAULT_T3_WORKTREE_TTL_HOURS * 3600.0
    for bad_ttl in ("inf", "-inf", "nan", "0", "-5", "721", "10000", "abc"):
        assert cw._resolve_ttl_seconds({"AMI_T3_WORKTREE_TTL_HOURS": bad_ttl}) == default_ttl
    assert cw._resolve_ttl_seconds({"AMI_T3_WORKTREE_TTL_HOURS": "720"}) == 720.0 * 3600.0
    assert cw._resolve_ttl_seconds({"AMI_T3_WORKTREE_TTL_HOURS": "24"}) == 24.0 * 3600.0

    fake_home = tmp_path / "home"
    primary = tmp_path / "workspace" / "repo"
    default_root = (fake_home / ".t3" / "worktrees").resolve()
    base_env = {"HOME": str(fake_home)}

    # Filesystem root rejected
    assert (
        cw._resolve_t3_worktrees_root({**base_env, "AMI_T3_WORKTREES_DIR": "/"}, primary_repo=primary)
        == default_root
    )
    # Ancestor of primary repo rejected
    assert (
        cw._resolve_t3_worktrees_root(
            {**base_env, "AMI_T3_WORKTREES_DIR": str(primary.parent)},
            primary_repo=primary,
        )
        == default_root
    )
    # Primary repo itself rejected
    assert (
        cw._resolve_t3_worktrees_root(
            {**base_env, "AMI_T3_WORKTREES_DIR": str(primary)},
            primary_repo=primary,
        )
        == default_root
    )
    # Valid sibling directory accepted
    valid_dir = tmp_path / "t3-worktrees"
    assert (
        cw._resolve_t3_worktrees_root(
            {**base_env, "AMI_T3_WORKTREES_DIR": str(valid_dir)},
            primary_repo=primary,
        )
        == valid_dir.resolve()
    )


def test_setup_worktree_script_dry_run() -> None:
    script = REPO_ROOT / "scripts" / "setup-worktree.sh"
    assert script.exists()
    assert os.access(script, os.X_OK)
    res = subprocess.run(
        [str(script), "--dry-run"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res.returncode == 0, res.stderr
    assert "GIT_LFS_SKIP_SMUDGE=1" in res.stdout
    assert "UV_LINK_MODE=clone" in res.stdout
