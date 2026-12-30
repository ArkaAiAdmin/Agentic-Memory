"""Pytest fixtures for rendered Playwright E2E tests against live APIServer + /ui SPA."""

from __future__ import annotations

import contextlib
import glob
import os
import secrets
import shutil
import socket
import sqlite3
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

import pytest
from playwright.sync_api import Browser, BrowserContext, ConsoleMessage, Page, Response, sync_playwright

from eval._fixtures import bootstrap_temp_db
from infra import audit_sink as _audit_sink
from infra.api_server import APIServer
from infra.audit import enqueue_audit, flush_audit
from infra.audit_sink_file import FileAuditSink
from infra.audit_sink_prom import PrometheusAuditSink
from infra._lazy_imports import connection_pool

REPO_ROOT = Path(__file__).resolve().parents[2]
UI_DIST_DIR = REPO_ROOT / "dashboard_ui" / "dist"
XSS_CANARY = '<img src=x onerror="window.__xss_fired=1">'
ALICE_SUB = "alice@acme.example"
BOB_SUB = "bob@acme.example"


@dataclass(frozen=True)
class SeedResult:
    tokens: dict[str, str]
    alice_ids: list[str]
    bob_ids: list[str]
    beta_ids: list[str]


def discover_chromium_executable() -> str | None:
    """Locate a cached Playwright Chromium binary on macOS/Linux without downloading."""
    home = Path.home()
    candidates: list[str] = []
    for root in (
        home / "Library" / "Caches" / "ms-playwright",
        home / ".cache" / "ms-playwright",
    ):
        if not root.is_dir():
            continue
        candidates.extend(
            sorted(
                glob.glob(str(root / "chromium_headless_shell-*" / "*" / "chrome-headless-shell")),
                reverse=True,
            )
        )
        candidates.extend(
            sorted(
                glob.glob(
                    str(
                        root
                        / "chromium-*"
                        / "chrome-mac-arm64"
                        / "Google Chrome for Testing.app"
                        / "Contents"
                        / "MacOS"
                        / "Google Chrome for Testing"
                    )
                ),
                reverse=True,
            )
        )
        candidates.extend(
            sorted(
                glob.glob(str(root / "chromium-*" / "chrome-linux" / "chrome")),
                reverse=True,
            )
        )
    for path in candidates:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_for_server(host: str, port: int, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.05)
    raise RuntimeError(f"APIServer did not become ready on {host}:{port} within {timeout}s")


def _evict_pool_for_db(db_path: Path) -> None:
    """Close/evict pooled connections referencing *db_path* (cross-version safe)."""
    target = str(db_path)
    for method_name in ("evict", "close", "invalidate", "close_all"):
        fn = getattr(connection_pool, method_name, None)
        if callable(fn):
            try:
                if method_name == "close_all":
                    fn()
                else:
                    fn(target)
                return
            except TypeError:
                try:
                    fn()
                    return
                except Exception:
                    pass
            except Exception:
                pass


def _seed_rbac_and_data(db_path: Path) -> SeedResult:
    """Seed multi-tenant principals, roles, 65+ memories, KG records, and chained audit rows."""
    tokens: dict[str, str] = {
        "admin@acme": secrets.token_urlsafe(32),
        "dpo@acme": secrets.token_urlsafe(32),
        "reader@acme": secrets.token_urlsafe(32),
        "admin@beta": secrets.token_urlsafe(32),
        "global_admin": secrets.token_urlsafe(32),
        "operator": secrets.token_urlsafe(32),
    }

    now = datetime.now(timezone.utc)
    alice_ids: list[str] = []
    bob_ids: list[str] = []
    beta_ids: list[str] = []

    conn = sqlite3.connect(str(db_path), timeout=30.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")

        # Tenant-scoped admin roles so admin@acme and admin@beta cannot cross tenants.
        for tenant in ("acme", "beta"):
            role_id = f"role_ops_admin_{tenant}"
            conn.execute(
                "INSERT OR IGNORE INTO roles (id, name, tenant_id, description) VALUES (?, ?, ?, ?)",
                (role_id, "ops:admin", tenant, f"Tenant-scoped full admin for {tenant}"),
            )
            for resource, action in (
                ("ops", "read"),
                ("ops", "write"),
                ("ops", "delete"),
                ("ops", "admin"),
                ("memory", "read"),
                ("memory", "write"),
                ("memory", "delete"),
                ("memory", "admin"),
                ("memory", "export"),
                ("audit", "read"),
                ("gdpr-erase", "compliance"),
            ):
                conn.execute(
                    "INSERT INTO policies (role_id, resource, action, effect) VALUES (?, ?, ?, 'allow')",
                    (role_id, resource, action),
                )

        # Principals + API tokens (principal_identities.external_sub).
        principals = [
            ("admin@acme", "user", "acme", "Acme Admin", ["role_ops_admin_acme"]),
            ("dpo@acme", "user", "acme", "Acme DPO", ["role_gdpr_erase", "role_ops_read", "role_memory_read"]),
            ("reader@acme", "user", "acme", "Acme Reader", ["role_memory_read"]),
            ("admin@beta", "user", "beta", "Beta Admin", ["role_ops_admin_beta"]),
            ("global_admin", "user", "default", "Platform Admin", ["role_ops_admin"]),
        ]
        for pid, kind, tenant, display_name, role_ids in principals:
            conn.execute(
                "INSERT INTO principals (id, kind, display_name, tenant_id) VALUES (?, ?, ?, ?)",
                (pid, kind, display_name, tenant),
            )
            conn.execute(
                "INSERT INTO principal_identities (principal_id, provider, external_sub, tenant_id) "
                "VALUES (?, 'api_token', ?, ?)",
                (pid, tokens[pid], tenant),
            )
            for rid in role_ids:
                conn.execute(
                    "INSERT OR IGNORE INTO role_bindings (principal_id, role_id, granted_by) VALUES (?, ?, 'seed')",
                    (pid, rid),
                )

        # 55 general Acme memories across categories/tiers/importance/dates.
        categories = ("decisions", "lessons", "projects", "preferences", "sessions")
        tiers = ("hot", "warm", "cold")
        for idx in range(55):
            mid = f"mem-acme-{idx:03d}"
            created = (now - timedelta(days=idx, minutes=idx * 7)).strftime("%Y-%m-%d %H:%M:%S")
            cat = categories[idx % len(categories)]
            tier = tiers[idx % len(tiers)]
            imp = (idx % 5) + 1
            fitness = round(0.25 + (idx % 10) * 0.07, 2)
            pinned = 1 if idx < 3 else 0
            content = (
                f"Acme operational note {idx:03d} [{cat}] tier={tier} "
                f"searchable-tag-{cat} resilience-check"
            )
            conn.execute(
                "INSERT INTO memories "
                "(id, content, source_file, tags, created_at, updated_at, pinned, importance, "
                " fitness_score, tenant_id, category, tier) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'acme', ?, ?)",
                (mid, content, f"{mid}.md", f'["{cat}","e2e"]', created, created, pinned, imp, fitness, cat, tier),
            )

        # 5 Alice memories (GDPR subject).
        for idx in range(5):
            mid = f"mem-alice-{idx:02d}"
            alice_ids.append(mid)
            created = (now - timedelta(days=idx + 1)).strftime("%Y-%m-%d %H:%M:%S")
            conn.execute(
                "INSERT INTO memories "
                "(id, content, source_file, tags, created_at, updated_at, pinned, importance, "
                " fitness_score, tenant_id, category, tier, data_subject_sub) "
                "VALUES (?, ?, ?, '[\"gdpr\",\"alice\"]', ?, ?, 0, 4, 0.88, 'acme', 'sessions', 'hot', ?)",
                (mid, f"Alice GDPR canary omega record {idx} personal preference", f"{mid}.md", created, created, ALICE_SUB),
            )

        # 5 Bob memories (must survive Alice erasure).
        for idx in range(5):
            mid = f"mem-bob-{idx:02d}"
            bob_ids.append(mid)
            created = (now - timedelta(days=idx + 2)).strftime("%Y-%m-%d %H:%M:%S")
            conn.execute(
                "INSERT INTO memories "
                "(id, content, source_file, tags, created_at, updated_at, pinned, importance, "
                " fitness_score, tenant_id, category, tier, data_subject_sub) "
                "VALUES (?, ?, ?, '[\"gdpr\",\"bob\"]', ?, ?, 0, 3, 0.72, 'acme', 'sessions', 'warm', ?)",
                (mid, f"Bob Survivor sigma record {idx} retained data", f"{mid}.md", created, created, BOB_SUB),
            )

        # 1 XSS canary memory in Acme.
        created_xss = (now - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute(
            "INSERT INTO memories "
            "(id, content, source_file, tags, created_at, updated_at, pinned, importance, "
            " fitness_score, tenant_id, category, tier) "
            "VALUES ('mem-acme-xss-001', ?, 'mem-acme-xss-001.md', '[\"xss\"]', ?, ?, 0, 5, 0.99, 'acme', 'lessons', 'hot')",
            (f"XSS memory canary: {XSS_CANARY}", created_xss, created_xss),
        )

        # 3 Beta-only memories (must never leak to Acme).
        for idx in range(3):
            mid = f"mem-beta-{idx:02d}"
            beta_ids.append(mid)
            created = (now - timedelta(hours=idx + 1)).strftime("%Y-%m-%d %H:%M:%S")
            conn.execute(
                "INSERT INTO memories "
                "(id, content, source_file, tags, created_at, updated_at, pinned, importance, "
                " fitness_score, tenant_id, category, tier) "
                "VALUES (?, ?, ?, '[\"beta\"]', ?, ?, 0, 4, 0.85, 'beta', 'decisions', 'hot')",
                (mid, f"BETA_ONLY_SECRET_9911 record {idx} confidential", f"{mid}.md", created, created),
            )

        # KG entities, edges, and facts (including XSS canary entity in Acme and BetaCorp in Beta).
        entity_ids: dict[str, int] = {}
        kg_entities = [
            ("acme_alice", "Alice", "person", 5, "acme"),
            ("acme_bob", "Bob", "person", 5, "acme"),
            ("acme_xss", f"Entity {XSS_CANARY}", "concept", 2, "acme"),
            ("beta_corp", "BETA_ENTITY_SECRET_9911", "org", 3, "beta"),
        ]
        for key, name, etype, mentions, tenant in kg_entities:
            cur = conn.execute(
                "INSERT INTO kg_entities (name, entity_type, mentions, fingerprint, tenant_id) "
                "VALUES (?, ?, ?, ?, ?)",
                (name, etype, mentions, f"fp-{key}", tenant),
            )
            assert cur.lastrowid is not None
            entity_ids[key] = int(cur.lastrowid)
        conn.execute(
            "INSERT INTO kg_edges (source_id, target_id, relation, weight, tenant_id) "
            "VALUES (?, ?, 'collaborates_with', 1.0, 'acme')",
            (entity_ids["acme_alice"], entity_ids["acme_bob"]),
        )
        conn.execute(
            "INSERT INTO kg_facts "
            "(subject, predicate, object, confidence, source_memory, subject_entity_id, object_entity_id, tenant_id) "
            "VALUES (?, ?, ?, 0.95, ?, ?, ?, 'acme')",
            ("Alice", "owns_project", "Project Aurora", alice_ids[0], entity_ids["acme_alice"], entity_ids["acme_bob"]),
        )
        conn.execute(
            "INSERT INTO kg_facts "
            "(subject, predicate, object, confidence, source_memory, subject_entity_id, object_entity_id, tenant_id) "
            "VALUES (?, ?, ?, 0.95, ?, ?, ?, 'beta')",
            ("BETA_ENTITY_SECRET_9911", "stores", "Beta confidential key", beta_ids[0], entity_ids["beta_corp"], entity_ids["beta_corp"]),
        )

        # Ensure FTS index matches seeded memories when triggers did not run or FTS exists.
        try:
            conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('rebuild')")
        except sqlite3.OperationalError:
            pass

        conn.commit()
    finally:
        conn.close()

    # Seed hash-chained audit log rows via real audit writer so verify-chain passes cleanly.
    for i in range(6):
        enqueue_audit(
            str(db_path),
            "memory_search" if i % 2 == 0 else "memory_save",
            {"query": f"e2e-audit-probe-{i}", "api_key": "sk-" + "test-secret-should-be-redacted-123456"},
            results_count=i + 1,
            latency_ms=12.5 + i * 3.0,
            error=f"XSS audit canary: {XSS_CANARY}" if i == 5 else None,
            principal_id="admin@acme",
            tenant_id="acme",
        )
    enqueue_audit(
        str(db_path),
        "memory_search",
        {"query": "BETA_AUDIT_SECRET_9911"},
        results_count=2,
        latency_ms=8.0,
        principal_id="admin@beta",
        tenant_id="beta",
    )
    flush_audit(timeout=5.0)

    return SeedResult(
        tokens=tokens,
        alice_ids=alice_ids,
        bob_ids=bob_ids,
        beta_ids=beta_ids,
    )


@dataclass
class E2EStack:
    base_url: str
    host: str
    port: int
    db_path: Path
    server: APIServer
    tokens: dict[str, str]
    alice_ids: list[str]
    bob_ids: list[str]
    beta_ids: list[str]
    xss_canary: str = XSS_CANARY


@dataclass
class PageGuard:
    """Tracks console errors, page errors, 5xx responses, and forbidden /api/v1/query calls."""

    console_errors: list[str] = field(default_factory=list)
    page_errors: list[str] = field(default_factory=list)
    server_5xx: list[str] = field(default_factory=list)
    legacy_query_calls: list[str] = field(default_factory=list)
    _allowed_http_statuses: dict[int, int] = field(default_factory=dict)
    _expected_http_error_counts: dict[int, int] = field(default_factory=dict)

    @contextlib.contextmanager
    def allow_http_status(self, *statuses: int) -> Iterator[None]:
        for st in statuses:
            self._allowed_http_statuses[st] = self._allowed_http_statuses.get(st, 0) + 1
        try:
            yield
        finally:
            for st in statuses:
                nxt = self._allowed_http_statuses.get(st, 1) - 1
                if nxt <= 0:
                    self._allowed_http_statuses.pop(st, None)
                    # Drop non-positive balance so an early console error (before
                    # its matching response callback) never poisons later blocks.
                    if self._expected_http_error_counts.get(st, 0) <= 0:
                        self._expected_http_error_counts.pop(st, None)
                else:
                    self._allowed_http_statuses[st] = nxt

    def attach(self, page: Page) -> None:
        def _on_console(msg: ConsoleMessage) -> None:
            if msg.type != "error":
                return
            text = msg.text or ""
            # Browsers emit a network console error asynchronously for intentional
            # 401/403/409 probes; track a signed net credit so console-before-response
            # ordering never leaves a leaked +1 credit after exiting allow_http_status.
            prefix = "Failed to load resource: the server responded with a status of "
            if prefix in text:
                rest = text.split(prefix, 1)[1].strip()
                digits = ""
                for ch in rest:
                    if ch.isdigit():
                        digits += ch
                    else:
                        break
                if digits:
                    st = int(digits)
                    if self._allowed_http_statuses.get(st, 0) > 0:
                        nxt = self._expected_http_error_counts.get(st, 0) - 1
                        if nxt == 0:
                            self._expected_http_error_counts.pop(st, None)
                        else:
                            self._expected_http_error_counts[st] = nxt
                        return
                    remaining = self._expected_http_error_counts.get(st, 0)
                    if remaining > 0:
                        nxt = remaining - 1
                        if nxt == 0:
                            self._expected_http_error_counts.pop(st, None)
                        else:
                            self._expected_http_error_counts[st] = nxt
                        return
            self.console_errors.append(text)

        def _on_pageerror(exc: Exception) -> None:
            self.page_errors.append(str(exc))

        def _on_response(resp: Response) -> None:
            url = resp.url
            if "/api/v1/query" in url:
                self.legacy_query_calls.append(f"{resp.request.method} {url} -> {resp.status}")
            if resp.status >= 500:
                self.server_5xx.append(f"{resp.request.method} {url} -> {resp.status}")
            if resp.status >= 400 and self._allowed_http_statuses.get(resp.status, 0) > 0:
                nxt = self._expected_http_error_counts.get(resp.status, 0) + 1
                if nxt == 0:
                    self._expected_http_error_counts.pop(resp.status, None)
                else:
                    self._expected_http_error_counts[resp.status] = nxt

        page.on("console", _on_console)
        page.on("pageerror", _on_pageerror)
        page.on("response", _on_response)

    def assert_clean(self) -> None:
        assert self.legacy_query_calls == [], f"Forbidden /api/v1/query calls: {self.legacy_query_calls}"
        assert self.server_5xx == [], f"Unexpected 5xx responses: {self.server_5xx}"
        assert self.page_errors == [], f"Uncaught page errors: {self.page_errors}"
        assert self.console_errors == [], f"Console errors: {self.console_errors}"


@pytest.fixture(scope="session")
def playwright_browser() -> Iterator[Browser]:
    """Launch a single headless Chromium browser for the E2E session."""
    executable = discover_chromium_executable()
    with sync_playwright() as pw:
        launch_kwargs: dict[str, object] = {"headless": True}
        if executable is not None:
            launch_kwargs["executable_path"] = executable
        browser = pw.chromium.launch(**launch_kwargs)
        try:
            yield browser
        finally:
            browser.close()


@pytest.fixture()
def e2e_stack(monkeypatch: pytest.MonkeyPatch) -> Iterator[E2EStack]:
    """Spin up an isolated migrated temp DB and live closed-auth APIServer serving dashboard_ui/dist."""
    index_html = UI_DIST_DIR / "index.html"
    assert index_html.is_file(), (
        f"Compiled dashboard SPA missing at {index_html}. Run `make build-dashboard` first."
    )

    tmp_dir = Path(tempfile.mkdtemp(prefix="am_e2e_"))
    db_path = tmp_dir / "memory.db"
    isolated_audit_sink = tmp_dir / "audit_sink.jsonl"
    isolated_dead_letter = tmp_dir / "audit_sink_dead_letter.jsonl"

    prod_audit_sink = (REPO_ROOT / "memory" / "audit_sink.jsonl").resolve()
    def _prod_probe_count() -> int:
        if not prod_audit_sink.exists():
            return 0
        try:
            text = prod_audit_sink.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return 0
        return text.count("e2e-audit-probe-") + text.count("BETA_AUDIT_SECRET_9911") + text.count(str(tmp_dir))

    before_prod_probes = _prod_probe_count()

    # Bind ALL env vars and audit sink singletons strictly to tmp_dir BEFORE
    # bootstrap_temp_db / _seed_rbac_and_data so zero E2E events touch prod files.
    monkeypatch.setenv("MEMORY_AUTH_MODE", "closed")
    monkeypatch.setenv("MEMORY_UI_DIST_DIR", str(UI_DIST_DIR))
    monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))
    monkeypatch.setenv("MEMORY_DATA_DIR", str(tmp_dir))
    monkeypatch.setenv("MEMORY_AUDIT_DEAD_LETTER_PATH", str(isolated_dead_letter))
    monkeypatch.setenv("MEMORY_API_RATE_LIMIT", "0")
    monkeypatch.setenv("MEMORY_AUTO_SAVE_DISABLED", "1")
    monkeypatch.setenv("MEMORY_DB_FLOCK", "0")
    monkeypatch.setenv("MEMORY_ALLOW_INSECURE_LOOPBACK", "0")
    monkeypatch.delenv("MEMORY_API_TOKEN", raising=False)

    monkeypatch.setattr(_audit_sink, "_DEAD_LETTER_PATH", isolated_dead_letter)
    _audit_sink.reload_sinks()
    monkeypatch.setattr(
        _audit_sink,
        "_SINKS",
        [FileAuditSink(path=str(isolated_audit_sink)), PrometheusAuditSink()],
    )
    assert all(
        Path(s.path).resolve() == isolated_audit_sink.resolve()
        for s in _audit_sink._get_sinks()
        if isinstance(s, FileAuditSink)
    ), "E2E FileAuditSink must be isolated to tmp_dir"

    bootstrap_temp_db(db_path)
    seeded = _seed_rbac_and_data(db_path)

    host = "127.0.0.1"
    port = _free_port()

    server = APIServer(
        db_path=db_path,
        agent_id="e2e-host",
        host=host,
        port=port,
        token=seeded.tokens["operator"],
        insecure_loopback=False,
        auth_mode="closed",
    )
    setattr(server, "ui_dist_dir", str(UI_DIST_DIR))
    server.start()
    try:
        _wait_for_server(host, port, timeout=10.0)
        yield E2EStack(
            base_url=f"http://{host}:{port}",
            host=host,
            port=port,
            db_path=db_path,
            server=server,
            tokens=seeded.tokens,
            alice_ids=seeded.alice_ids,
            bob_ids=seeded.bob_ids,
            beta_ids=seeded.beta_ids,
        )
    finally:
        try:
            flush_audit(timeout=5.0)
        except Exception:
            pass
        try:
            _audit_sink.flush_sinks(timeout=5.0)
        except Exception:
            pass
        try:
            server.stop()
        finally:
            try:
                _audit_sink.reload_sinks()
            except Exception:
                pass
            _evict_pool_for_db(db_path)
            t = getattr(server, "_thread", None)
            if isinstance(t, threading.Thread) and t.is_alive():
                t.join(timeout=2.0)
            after_prod_probes = _prod_probe_count()
            shutil.rmtree(tmp_dir, ignore_errors=True)
            assert after_prod_probes == before_prod_probes, (
                f"E2E leaked audit probes into prod sink {prod_audit_sink}: "
                f"{before_prod_probes} -> {after_prod_probes}"
            )


@pytest.fixture()
def make_guarded_page(playwright_browser: Browser) -> Iterator[object]:
    """Factory creating isolated BrowserContext + guarded Page, closed cleanly on teardown."""
    opened: list[tuple[BrowserContext, PageGuard]] = []

    def _factory(
        *,
        viewport: dict[str, int] | None = None,
        accept_downloads: bool = True,
    ) -> tuple[BrowserContext, Page, PageGuard]:
        ctx = playwright_browser.new_context(
            viewport=viewport or {"width": 1440, "height": 900},
            accept_downloads=accept_downloads,
        )
        page = ctx.new_page()
        guard = PageGuard()
        guard.attach(page)
        opened.append((ctx, guard))
        return ctx, page, guard

    try:
        yield _factory
    finally:
        for ctx, _guard in opened:
            try:
                ctx.close()
            except Exception:
                pass
