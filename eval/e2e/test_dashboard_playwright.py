"""Rendered Playwright E2E suite (E2E-01..10) against live APIServer + compiled /ui SPA."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Callable

import pytest
from playwright.sync_api import BrowserContext, Page, expect

from eval.e2e.conftest import ALICE_SUB, BOB_SUB, E2EStack, PageGuard, XSS_CANARY

PageFactory = Callable[..., tuple[BrowserContext, Page, PageGuard]]


def _login_ui(page: Page, guard: PageGuard, base_url: str, token: str, expected_tenant: str) -> None:
    """Navigate to /ui, verify unauthenticated gate, sign in via UI form, and wait for tenant pill."""
    with guard.allow_http_status(401):
        page.goto(f"{base_url}/ui/", wait_until="domcontentloaded")
        expect(page.get_by_role("heading", name="Sign in to Operator Console")).to_be_visible()
    page.locator("#operator-token-input").fill(token)
    page.get_by_role("button", name="Sign In").click()
    expect(page.get_by_test_id("active-tenant-pill")).to_have_text(expected_tenant, timeout=10_000)


def _navigate_workspace(page: Page, label: str) -> None:
    page.locator('nav[aria-label="Primary workspaces"] button.rail-link', has_text=label).click()


def _confirm_modal(page: Page, phrase: str) -> None:
    dialog = page.locator("dialog.modal-dialog[open]")
    expect(dialog).to_be_visible()
    dialog.locator(f'input[placeholder="{phrase}"]').fill(phrase)
    dialog.locator('input[type="checkbox"]').check()
    btn = dialog.locator("button.btn-danger")
    expect(btn).to_be_enabled()
    btn.click()
    expect(dialog).not_to_be_visible(timeout=10_000)


@pytest.mark.e2e
def test_e2e_01_auth_lifecycle_and_workspace_navigation(
    e2e_stack: E2EStack,
    make_guarded_page: PageFactory,
) -> None:
    ctx, page, guard = make_guarded_page()

    # Unauthenticated visit: 401 on /api/v1/auth/me, Sign In screen, 0 memory/audit rows in DOM.
    with guard.allow_http_status(401):
        with page.expect_response(lambda r: "/api/v1/auth/me" in r.url) as me_info:
            page.goto(f"{e2e_stack.base_url}/ui/", wait_until="domcontentloaded")
        assert me_info.value.status == 401
    expect(page.get_by_role("heading", name="Sign in to Operator Console")).to_be_visible()
    assert page.locator("table.data-table tbody tr").count() == 0
    assert "Acme operational note" not in page.content()

    # Bad token login rejected fail-closed (no session cookie set, error alert displayed).
    with guard.allow_http_status(403):
        with page.expect_response(lambda r: "/api/v1/auth/login" in r.url) as bad_login:
            page.locator("#operator-token-input").fill("bad-token-definitely-invalid")
            page.get_by_role("button", name="Sign In").click()
        assert bad_login.value.status == 403
    expect(page.locator('[role="alert"]')).to_be_visible()
    bad_cookies = ctx.cookies(e2e_stack.base_url)
    assert all(c["name"] != "am_token" for c in bad_cookies), f"am_token leaked on bad login: {bad_cookies}"

    # Valid login sets HttpOnly am_token cookie and binds tenant.
    page.locator("#operator-token-input").fill(e2e_stack.tokens["admin@acme"])
    page.get_by_role("button", name="Sign In").click()
    expect(page.get_by_test_id("active-tenant-pill")).to_have_text("acme", timeout=10_000)

    cookies = ctx.cookies(e2e_stack.base_url)
    am_token = next((c for c in cookies if c["name"] == "am_token"), None)
    assert am_token is not None, f"Missing am_token cookie: {cookies}"
    assert am_token["httpOnly"] is True

    # Survives full page reload and navigates across all 7 workspaces.
    page.reload(wait_until="domcontentloaded")
    expect(page.get_by_test_id("active-tenant-pill")).to_have_text("acme", timeout=10_000)

    for label, expected_h1 in (
        ("Overview", "Overview"),
        ("Memories", "Memories"),
        ("Knowledge", "Knowledge"),
        ("Compliance", "Compliance"),
        ("Audit & SIEM", "Audit & SIEM"),
        ("Operations", "Operations"),
    ):
        _navigate_workspace(page, label)
        expect(page.get_by_role("heading", level=1, name=expected_h1)).to_be_visible(timeout=10_000)

    # Create an authenticated history entry (/ui/?ws=memories -> /ui/?ws=system) so
    # post-logout page.go_back() genuinely revisits a prior authenticated URL instead of about:blank.
    page.goto(f"{e2e_stack.base_url}/ui/?ws=memories", wait_until="domcontentloaded")
    expect(page.get_by_role("heading", level=1, name="Memories")).to_be_visible(timeout=10_000)

    # Tenant-scoped admin@acme accessing global-admin /api/v1/config fails closed with 403.
    with guard.allow_http_status(403):
        with page.expect_response(lambda r: "/api/v1/config" in r.url) as cfg_resp:
            page.goto(f"{e2e_stack.base_url}/ui/?ws=system", wait_until="domcontentloaded")
        assert cfg_resp.value.status == 403
        expect(page.get_by_role("heading", level=1, name="System")).to_be_visible(timeout=10_000)

    # Sign out clears session cookie, returns to Sign In, and blocks back-navigation.
    with guard.allow_http_status(401):
        page.locator('button[aria-label="Sign out"]').click()
        expect(page.get_by_role("heading", name="Sign in to Operator Console")).to_be_visible(timeout=10_000)
        out_cookies = ctx.cookies(e2e_stack.base_url)
        assert all(c["name"] != "am_token" for c in out_cookies), f"am_token persisted after sign out: {out_cookies}"
        page.reload(wait_until="domcontentloaded")
        expect(page.get_by_role("heading", name="Sign in to Operator Console")).to_be_visible(timeout=10_000)
        with page.expect_response(lambda r: "/api/v1/auth/me" in r.url) as back_me:
            page.go_back(wait_until="domcontentloaded")
        assert back_me.value.status == 401
        assert "/ui/" in page.url
        expect(page.get_by_role("heading", name="Sign in to Operator Console")).to_be_visible(timeout=10_000)
        assert page.locator("table.data-table tbody tr").count() == 0

    guard.assert_clean()


@pytest.mark.e2e
def test_e2e_02_rbac_403_fail_closed_ui(
    e2e_stack: E2EStack,
    make_guarded_page: PageFactory,
) -> None:
    _ctx, page, guard = make_guarded_page()

    # reader@acme lacks ops:read, so initial Overview fetches fail closed with 403 as well.
    with guard.allow_http_status(403):
        _login_ui(page, guard, e2e_stack.base_url, e2e_stack.tokens["reader@acme"], "acme")
        _navigate_workspace(page, "Compliance")
        expect(page.get_by_role("heading", level=1, name="Compliance")).to_be_visible(timeout=10_000)
        banner = page.locator("main").get_by_test_id("permission-denied-banner").first
        expect(banner).to_be_visible(timeout=10_000)
        expect(banner).to_contain_text("Permission Denied (403)")
        expect(banner).to_contain_text("Required permission:")
        assert page.locator("table.data-table tbody tr").count() == 0

        _navigate_workspace(page, "Audit & SIEM")
        expect(page.get_by_role("heading", level=1, name="Audit & SIEM")).to_be_visible(timeout=10_000)
        audit_banner = page.locator("main").get_by_test_id("permission-denied-banner").first
        expect(audit_banner).to_be_visible(timeout=10_000)
        expect(audit_banner).to_contain_text("Permission Denied (403)")
        expect(audit_banner).to_contain_text("audit:read")
        assert page.locator("table.data-table tbody tr").count() == 0

    guard.assert_clean()


@pytest.mark.e2e
def test_e2e_03_memories_explorer_crud_sort_paginate_search(
    e2e_stack: E2EStack,
    make_guarded_page: PageFactory,
) -> None:
    _ctx, page, guard = make_guarded_page()
    _login_ui(page, guard, e2e_stack.base_url, e2e_stack.tokens["admin@acme"], "acme")
    _navigate_workspace(page, "Memories")
    expect(page.get_by_role("heading", level=1, name="Memories")).to_be_visible()

    # Select 25 rows per page and verify disjoint pagination across 65+ seeded records.
    rows_select = page.locator('select[aria-label="Rows per page"]')
    with page.expect_response(lambda r: "/api/v1/memories?" in r.url and "limit=25" in r.url and "offset=0" in r.url) as p1_resp:
        rows_select.select_option("25")
    assert p1_resp.value.status == 200
    expect(page.locator("table.data-table tbody tr")).to_have_count(25, timeout=10_000)
    expect(page.locator(".pagination-bar")).to_contain_text("1–25", timeout=10_000)
    page1_ids = {
        t.strip() for t in page.locator("table.data-table tbody tr td:first-child").all_inner_texts()
    }
    with page.expect_response(lambda r: "/api/v1/memories?" in r.url and "limit=25" in r.url and "offset=25" in r.url) as p2_resp:
        page.get_by_role("button", name="Next").click()
    assert p2_resp.value.status == 200
    expect(page.locator(".pagination-bar")).to_contain_text("26–50", timeout=10_000)
    expect(page.locator("table.data-table tbody tr")).to_have_count(25, timeout=10_000)
    # Wait for table body to reflect page 2 response before sampling IDs.
    first_p2_id = p2_resp.value.json()["items"][0]["id"][:12]
    expect(page.locator("table.data-table tbody tr td:first-child").first).to_have_text(first_p2_id, timeout=10_000)
    page2_ids = {
        t.strip() for t in page.locator("table.data-table tbody tr td:first-child").all_inner_texts()
    }
    assert len(page1_ids) == 25
    assert len(page2_ids) == 25
    assert page1_ids.isdisjoint(page2_ids), "Page 1 and Page 2 IDs must be disjoint"

    # Multi-column sort: click Imp, Shift+click Created.
    page.get_by_role("button", name="Imp").click()
    expect(page.get_by_test_id("sort-pill-importance")).to_be_visible()
    page.get_by_role("button", name="Created").click(modifiers=["Shift"])
    expect(page.get_by_test_id("sort-pill-created_at")).to_be_visible()

    # Table filter search.
    page.locator('input[aria-label="Search table"]').fill("searchable-tag-decisions")
    expect(page.locator("table.data-table tbody tr").first).to_contain_text("decisions", timeout=10_000)
    page.get_by_role("button", name="Reset filters").click()

    # Create memory via UI form (importance=5, tier="hot").
    marker = "E2E03_CREATED_UNIQUE_MARKER_7741"
    page.get_by_role("button", name="New Memory").click()
    page.locator("#new-memory-content").fill(marker)
    form = page.locator("form.panel")
    form.locator("select").select_option("hot")
    form.locator('input[type="number"]').fill("5")
    form.get_by_role("button", name="Save Memory").click()
    expect(page.get_by_text("Memory created.")).to_be_visible(timeout=10_000)

    # Filter to newly created record, open detail drawer, edit, and soft-delete with typed ConfirmModal.
    page.locator('input[aria-label="Search table"]').fill(marker)
    expect(page.locator("table.data-table tbody tr")).to_have_count(1, timeout=10_000)
    page.locator("table.data-table tbody tr").first.click()
    drawer = page.locator('aside[aria-label="Record details"]')
    expect(drawer).to_be_visible()
    created_id = drawer.locator("dl.kv-list dd").first.inner_text().strip()

    edited_marker = "E2E03_EDITED_UNIQUE_MARKER_7742"
    drawer.get_by_role("button", name="Edit").click()
    drawer.locator("textarea").fill(edited_marker)
    drawer.get_by_role("button", name="Save").click()
    expect(page.get_by_text(f"Updated memory {created_id}.")).to_be_visible(timeout=10_000)

    page.locator('input[aria-label="Search table"]').fill(edited_marker)
    expect(page.locator("table.data-table tbody tr")).to_have_count(1, timeout=10_000)
    page.locator("table.data-table tbody tr").first.click()
    drawer = page.locator('aside[aria-label="Record details"]')
    expect(drawer).to_be_visible()
    drawer.get_by_role("button", name="Soft Delete").click()
    _confirm_modal(page, f"DELETE {created_id}")
    expect(page.get_by_text(f"Soft-deleted memory {created_id}.")).to_be_visible(timeout=10_000)
    expect(page.locator(".drawer-backdrop")).to_have_count(0)

    # Search Workbench tab executes POST /api/v1/memories/search.
    page.get_by_role("tab", name="Search Workbench").click()
    page.locator('input[aria-label="Search query"]').fill("Alice GDPR canary")
    page.locator('select[aria-label="Search mode"]').select_option("fts")
    with page.expect_response(lambda r: "/api/v1/memories/search" in r.url) as sr:
        page.get_by_role("button", name="Search").click()
    assert sr.value.status == 200
    expect(page.locator("table.data-table tbody")).to_contain_text("Alice GDPR canary", timeout=10_000)

    guard.assert_clean()


@pytest.mark.e2e
def test_e2e_04_gdpr_dsar_legal_hold_confirm_reset_and_erase_cert(
    e2e_stack: E2EStack,
    make_guarded_page: PageFactory,
) -> None:
    _ctx, page, guard = make_guarded_page()
    _login_ui(page, guard, e2e_stack.base_url, e2e_stack.tokens["admin@acme"], "acme")
    _navigate_workspace(page, "Compliance")
    page.get_by_role("tab", name="GDPR Hub").click()
    expect(page.get_by_text(ALICE_SUB)).to_be_visible(timeout=10_000)
    expect(page.get_by_text(BOB_SUB)).to_be_visible(timeout=10_000)

    # DSAR Export for Alice contains Alice rows and zero Bob/Beta records.
    alice_row = page.locator("tr", has_text=ALICE_SUB).first
    with page.expect_download() as dl_info:
        alice_row.get_by_role("button", name="DSAR Export").click()
    dl_path = Path(dl_info.value.path())
    dsar_text = dl_path.read_text(encoding="utf-8")
    dsar = json.loads(dsar_text)
    assert dsar is not None
    assert "Alice GDPR canary omega" in dsar_text
    assert "Bob Survivor sigma" not in dsar_text
    assert "BETA_ONLY_SECRET_9911" not in dsar_text

    # Place Art. 18 legal hold on Alice.
    page.locator('input[aria-label="Legal hold subject"]').fill(ALICE_SUB)
    page.locator('input[aria-label="Legal hold reason"]').fill("litigation_e2e")
    page.get_by_role("button", name="Place Hold").click()
    expect(page.get_by_text("Legal hold placed.")).to_be_visible(timeout=10_000)
    hold_row = page.locator("section", has_text="Legal Holds").locator("tbody tr", has_text="litigation_e2e").first
    expect(hold_row).to_be_visible(timeout=10_000)
    hold_id = hold_row.locator("td").first.inner_text().strip()

    # Confirmation reset trap: type into Alice modal, cancel, open Bob modal -> input must be empty!
    alice_row = page.locator("section", has_text="Data Subjects").locator("tbody tr", has_text=ALICE_SUB).first
    alice_row.get_by_role("button", name="Art. 17 Erase").click()
    dialog = page.locator("dialog.modal-dialog[open]")
    dialog.locator(f'input[placeholder="ERASE {ALICE_SUB}"]').fill(f"ERASE {ALICE_SUB}")
    dialog.get_by_role("button", name="Cancel").click()

    bob_row = page.locator("section", has_text="Data Subjects").locator("tbody tr", has_text=BOB_SUB).first
    bob_row.get_by_role("button", name="Art. 17 Erase").click()
    dialog = page.locator("dialog.modal-dialog[open]")
    expect(dialog.locator(f'input[placeholder="ERASE {BOB_SUB}"]')).to_have_value("")
    dialog.get_by_role("button", name="Cancel").click()

    # Active hold must block Art. 17 erasure (exact 409 held_legal_hold, 0 Alice rows deleted).
    with guard.allow_http_status(409):
        alice_row.get_by_role("button", name="Art. 17 Erase").click()
        dialog = page.locator("dialog.modal-dialog[open]")
        dialog.locator(f'input[placeholder="ERASE {ALICE_SUB}"]').fill(f"ERASE {ALICE_SUB}")
        dialog.locator('input[type="checkbox"]').check()
        with page.expect_response(lambda r: "/api/v1/compliance/gdpr/erase" in r.url) as hold_resp:
            dialog.locator("button.btn-danger").click()
        assert hold_resp.value.status == 409, f"Expected 409, got {hold_resp.value.status}"
        assert hold_resp.value.json().get("status") == "held_legal_hold", hold_resp.value.text()
        expect(page.locator('[role="alert"]')).to_be_visible(timeout=10_000)
        dialog.get_by_role("button", name="Cancel").click()

    conn = sqlite3.connect(str(e2e_stack.db_path))
    try:
        alice_remaining = conn.execute(
            "SELECT COUNT(*) FROM memories WHERE tenant_id='acme' AND data_subject_sub=?",
            (ALICE_SUB,),
        ).fetchone()[0]
    finally:
        conn.close()
    assert alice_remaining == 5, f"Hold failed to block erase; remaining={alice_remaining}"

    # Release legal hold via ConfirmModal, then erase Alice and verify signed certificate receipt.
    hold_row = page.locator("section", has_text="Legal Holds").locator("tbody tr", has_text=hold_id).first
    hold_row.get_by_role("button", name="Release").click()
    _confirm_modal(page, f"RELEASE {hold_id}")
    expect(page.get_by_text(f"Released legal hold {hold_id}.")).to_be_visible(timeout=10_000)

    alice_row = page.locator("section", has_text="Data Subjects").locator("tbody tr", has_text=ALICE_SUB).first
    alice_row.get_by_role("button", name="Art. 17 Erase").click()
    _confirm_modal(page, f"ERASE {ALICE_SUB}")

    receipt = page.locator('section[aria-label="Signed deletion certificate receipt"]')
    expect(receipt).to_be_visible(timeout=10_000)
    receipt.get_by_role("button", name="Verify Signature").click()
    expect(receipt).to_contain_text("Signature Valid", timeout=10_000)

    # Confirm Alice's memories are erased and Bob's memories survive in DB.
    conn = sqlite3.connect(str(e2e_stack.db_path))
    try:
        alice_post = conn.execute(
            "SELECT COUNT(*) FROM memories WHERE tenant_id='acme' AND data_subject_sub=?",
            (ALICE_SUB,),
        ).fetchone()[0]
        bob_remaining = conn.execute(
            "SELECT COUNT(*) FROM memories WHERE tenant_id='acme' AND data_subject_sub=?",
            (BOB_SUB,),
        ).fetchone()[0]
    finally:
        conn.close()
    assert alice_post == 0, f"Expected 0 Alice memories after erase, got {alice_post}"
    assert bob_remaining == 5

    guard.assert_clean()


@pytest.mark.e2e
def test_e2e_05_rbac_role_grant_revoke_matrix_and_tenant_audit(
    e2e_stack: E2EStack,
    make_guarded_page: PageFactory,
) -> None:
    _ctx, page, guard = make_guarded_page()
    _login_ui(page, guard, e2e_stack.base_url, e2e_stack.tokens["admin@acme"], "acme")

    # Open Compliance -> Access Control and create role + grant binding via real UI forms.
    _navigate_workspace(page, "Compliance")
    page.get_by_role("tab", name="Access Control").click()
    expect(page.get_by_text("Effective Policy Matrix")).to_be_visible(timeout=10_000)

    page.locator('input[aria-label="New role ID"]').fill("role_e2e_auditor_acme")
    page.locator('input[aria-label="New role name"]').fill("e2e:auditor")
    page.locator('input[aria-label="New role description"]').fill("E2E audit role")
    with page.expect_response(lambda r: "/api/v1/rbac/roles" in r.url and r.request.method == "POST") as create_resp:
        page.get_by_role("button", name="Create Role").click()
    assert create_resp.value.status == 200, create_resp.value.text()
    expect(page.get_by_text("Created role role_e2e_auditor_acme.")).to_be_visible(timeout=10_000)

    page.locator('select[aria-label="Grant principal"]').select_option("reader@acme")
    page.locator('select[aria-label="Grant role"]').select_option("role_e2e_auditor_acme")
    with page.expect_response(lambda r: "/api/v1/rbac/bindings" in r.url and r.request.method == "POST") as grant_resp:
        page.get_by_role("button", name="Grant Binding").click()
    assert grant_resp.value.status == 200, grant_resp.value.text()
    expect(page.get_by_text("Granted role_e2e_auditor_acme to reader@acme.")).to_be_visible(timeout=10_000)
    expect(page.get_by_text("role_e2e_auditor_acme").first).to_be_visible(timeout=10_000)

    # Exercise UI Revoke ConfirmModal against the live backend (verifies query-param contract).
    binding_row = page.locator("section", has_text="Role Bindings").locator("tbody tr", has_text="role_e2e_auditor_acme").first
    binding_row.get_by_role("button", name="Revoke").click()
    with page.expect_response(lambda r: "/api/v1/rbac/bindings" in r.url and r.request.method == "DELETE") as rev_resp:
        dialog = page.locator("dialog.modal-dialog[open]")
        dialog.locator('input[placeholder="REVOKE reader@acme:role_e2e_auditor_acme"]').fill(
            "REVOKE reader@acme:role_e2e_auditor_acme"
        )
        dialog.locator('input[type="checkbox"]').check()
        dialog.locator("button.btn-danger").click()
    assert "principal_id=reader%40acme" in rev_resp.value.url or "principal_id=reader@acme" in rev_resp.value.url
    assert "role_id=role_e2e_auditor_acme" in rev_resp.value.url
    assert rev_resp.value.status == 200, rev_resp.value.text()
    expect(page.get_by_text("Revoked role_e2e_auditor_acme from reader@acme.")).to_be_visible(timeout=10_000)

    # Verify Audit Explorer shows rbac.* entries scoped to acme.
    _navigate_workspace(page, "Audit & SIEM")
    expect(page.get_by_role("heading", level=1, name="Audit & SIEM")).to_be_visible(timeout=10_000)
    expect(page.locator("table.data-table tbody")).to_contain_text("rbac", timeout=10_000)

    guard.assert_clean()


@pytest.mark.e2e
def test_e2e_06_audit_explorer_filters_chain_verify_and_siem_export(
    e2e_stack: E2EStack,
    make_guarded_page: PageFactory,
) -> None:
    _ctx, page, guard = make_guarded_page()
    _login_ui(page, guard, e2e_stack.base_url, e2e_stack.tokens["admin@acme"], "acme")
    _navigate_workspace(page, "Audit & SIEM")
    expect(page.get_by_role("heading", level=1, name="Audit & SIEM")).to_be_visible()

    # Verify time range filter forwards query param verbatim.
    with page.expect_response(lambda r: "/api/v1/audit/logs" in r.url and "since=" in r.url) as rng_resp:
        page.locator('div[aria-label="Time range"]').get_by_role("button", name="24h").click()
    assert rng_resp.value.status == 200

    # Custom timestamps forward since/until params.
    page.locator('div[aria-label="Time range"]').get_by_role("button", name="Custom").click()
    page.locator('input[aria-label="Since timestamp"]').fill("2026-01-01T00:00")
    with page.expect_response(lambda r: "/api/v1/audit/logs" in r.url and "until=" in r.url) as cust_resp:
        page.locator('input[aria-label="Until timestamp"]').fill("2027-01-01T00:00")
    assert cust_resp.value.status == 200
    page.get_by_role("button", name="Reset filters").click()

    # Verify hash chain integrity.
    with page.expect_response(lambda r: "/api/v1/audit/verify-chain" in r.url) as ch_resp:
        page.get_by_role("button", name="Verify Chain").click()
    assert ch_resp.value.status == 200
    assert ch_resp.value.json().get("valid") is True
    expect(page.get_by_text("Chain Intact")).to_be_visible(timeout=10_000)

    # 1-click JSON export is non-empty and redacted (raw secret absent).
    page.get_by_role("button", name="Export").click()
    with page.expect_download() as dl_info:
        page.get_by_role("menuitem", name="Download JSON").click()
    export_text = Path(dl_info.value.path()).read_text(encoding="utf-8")
    assert len(export_text) > 10
    assert ("sk-" + "test-secret-should-be-redacted-123456") not in export_text

    # Switch to SIEM & Dead-Letter tab.
    page.get_by_role("tab", name="SIEM & Dead-Letter").click()
    expect(page.get_by_role("heading", name="SIEM Sinks")).to_be_visible(timeout=10_000)
    expect(page.get_by_role("heading", name="Dead-Letter Queue")).to_be_visible(timeout=10_000)

    guard.assert_clean()


@pytest.mark.e2e
def test_e2e_07_compliance_posture_drift_and_evidence_pack(
    e2e_stack: E2EStack,
    make_guarded_page: PageFactory,
) -> None:
    _ctx, page, guard = make_guarded_page()
    _login_ui(page, guard, e2e_stack.base_url, e2e_stack.tokens["admin@acme"], "acme")

    # ComplianceWorkspace defaults tab to 'posture', so wrap workspace navigation itself.
    with page.expect_response(lambda r: "/api/v1/compliance/posture" in r.url) as p_resp:
        _navigate_workspace(page, "Compliance")
    assert p_resp.value.status == 200
    posture_json = p_resp.value.json()
    assert posture_json, "Posture response must be non-empty"
    expect(page.get_by_text("SOC 2 & Security Controls")).to_be_visible(timeout=10_000)

    # Drift & Policy Hash tab renders both backend JSON reports.
    page.get_by_role("tab", name="Drift & Policy Hash").click()
    expect(page.get_by_text("Config Drift Report")).to_be_visible(timeout=10_000)
    expect(page.get_by_text("Fleet Policy Hash")).to_be_visible(timeout=10_000)

    # Evidence Pack tab downloads signed bundle (live backend/UI emits signed JSON evidence-pack.json).
    page.get_by_role("tab", name="Evidence Pack").click()
    with page.expect_download() as dl_info:
        page.get_by_role("button", name="Download Signed Evidence Bundle").click()
    bundle_path = Path(dl_info.value.path())
    raw = bundle_path.read_bytes()
    assert len(raw) > 50
    bundle = json.loads(raw.decode("utf-8"))
    for key in (
        "version",
        "tenant_id",
        "generated_at",
        "manifest_sha256",
        "payload",
        "signature",
        "signature_algorithm",
        "key_id",
    ):
        assert key in bundle, f"Missing expected key {key!r} in {sorted(bundle.keys())}"
    assert bundle["tenant_id"] == "acme"
    assert len(str(bundle["manifest_sha256"])) == 64
    assert bool(bundle["signature"])

    guard.assert_clean()


@pytest.mark.e2e
def test_e2e_08_operations_metrics_batched_jobs_and_backups_modal(
    e2e_stack: E2EStack,
    make_guarded_page: PageFactory,
) -> None:
    _ctx, page, guard = make_guarded_page()
    # Backup creation is host-global and requires global ops:admin.
    _login_ui(page, guard, e2e_stack.base_url, e2e_stack.tokens["global_admin"], "default")
    _navigate_workspace(page, "Operations")

    # Live Metrics & SLIs.
    expect(page.get_by_text("Active Memories")).to_be_visible(timeout=10_000)
    expect(page.locator(".kpi-value").first).not_to_have_text("—", timeout=10_000)

    # Jobs & Queue fires exactly 1 batched GET /api/v1/operations/jobs?limit=250 request.
    job_requests: list[str] = []
    page.on("request", lambda req: job_requests.append(req.url) if "/api/v1/operations/jobs" in req.url else None)
    with page.expect_response(lambda r: "/api/v1/operations/jobs" in r.url) as j_resp:
        page.get_by_role("tab", name="Jobs & Queue").click()
    assert j_resp.value.status == 200
    assert len(job_requests) == 1, f"Expected 1 batched jobs request, got {len(job_requests)}: {job_requests}"
    expect(page.get_by_text("Jobs & Queue (")).to_be_visible(timeout=10_000)

    # Backups & Restore: create backup and confirm Restore opens typed ConfirmModal.
    page.get_by_role("tab", name="Backups & Restore").click()
    with page.expect_response(lambda r: "/api/v1/operations/backups" in r.url and r.request.method == "POST") as b_resp:
        page.get_by_role("button", name="Create Backup").click()
    assert b_resp.value.status in (200, 201), b_resp.value.text()
    expect(page.get_by_text("Encrypted backup created.")).to_be_visible(timeout=10_000)
    restore_btn = page.get_by_role("button", name="Restore").first
    expect(restore_btn).to_be_visible(timeout=10_000)
    restore_btn.click()
    dialog = page.locator("dialog.modal-dialog[open]")
    expect(dialog).to_be_visible()
    expect(dialog).to_contain_text("Restore Database Backup")
    dialog.get_by_role("button", name="Cancel").click()

    # Coordination subtab renders cleanly.
    page.get_by_role("tab", name="Coordination").click()
    expect(page.locator('div[aria-label="Coordination tables"]')).to_be_visible(timeout=10_000)

    guard.assert_clean()


@pytest.mark.e2e
def test_e2e_09_stored_xss_canary_and_multi_tenant_context_isolation(
    e2e_stack: E2EStack,
    make_guarded_page: PageFactory,
) -> None:
    # Context A: admin@acme
    _ctx_a, page_a, guard_a = make_guarded_page()
    _login_ui(page_a, guard_a, e2e_stack.base_url, e2e_stack.tokens["admin@acme"], "acme")

    # Memories renders XSS canary as literal text; JS never executes.
    _navigate_workspace(page_a, "Memories")
    page_a.locator('input[aria-label="Search table"]').fill("XSS memory canary")
    expect(page_a.locator("table.data-table tbody")).to_contain_text(XSS_CANARY, timeout=10_000)
    assert page_a.evaluate("window.__xss_fired") is None
    assert "BETA_ONLY_SECRET_9911" not in page_a.locator("main").inner_text()

    # Knowledge renders XSS canary entity literally; zero Beta entities.
    _navigate_workspace(page_a, "Knowledge")
    expect(page_a.locator("main")).to_contain_text("Alice", timeout=10_000)
    expect(page_a.locator("main")).to_contain_text(XSS_CANARY, timeout=10_000)
    assert page_a.evaluate("window.__xss_fired") is None
    assert "BETA_ENTITY_SECRET_9911" not in page_a.locator("main").inner_text()

    # Audit renders XSS canary audit error literally; zero Beta audit rows.
    _navigate_workspace(page_a, "Audit & SIEM")
    expect(page_a.locator("table.data-table tbody")).to_contain_text("XSS audit canary", timeout=10_000)
    assert page_a.evaluate("window.__xss_fired") is None
    assert "BETA_AUDIT_SECRET_9911" not in page_a.locator("main").inner_text()

    # Context B: admin@beta (completely isolated browser context) sees zero Acme rows.
    _ctx_b, page_b, guard_b = make_guarded_page()
    _login_ui(page_b, guard_b, e2e_stack.base_url, e2e_stack.tokens["admin@beta"], "beta")

    _navigate_workspace(page_b, "Memories")
    expect(page_b.locator("table.data-table tbody")).to_contain_text("BETA_ONLY_SECRET_9911", timeout=10_000)
    body_b_mem = page_b.locator("main").inner_text()
    assert "Acme operational note" not in body_b_mem
    assert "Alice GDPR canary omega" not in body_b_mem

    _navigate_workspace(page_b, "Audit & SIEM")
    expect(page_b.locator("table.data-table tbody")).to_contain_text("memory_search", timeout=10_000)
    assert "e2e-audit-probe-" not in page_b.locator("main").inner_text()

    _navigate_workspace(page_b, "Compliance")
    with (
        page_b.expect_response(lambda r: "/api/v1/compliance/gdpr/subjects" in r.url) as subj_resp,
        page_b.expect_response(lambda r: "/api/v1/compliance/gdpr/requests" in r.url) as req_resp,
    ):
        page_b.get_by_role("tab", name="GDPR Hub").click()
    assert subj_resp.value.status == 200
    assert req_resp.value.status == 200
    expect(page_b.get_by_text("No tracked data subjects.")).to_be_visible(timeout=10_000)
    expect(page_b.get_by_text("No GDPR requests recorded.")).to_be_visible(timeout=10_000)
    expect(page_b.locator("main")).not_to_contain_text(ALICE_SUB, timeout=10_000)
    expect(page_b.locator("main")).not_to_contain_text(BOB_SUB, timeout=10_000)

    guard_a.assert_clean()
    guard_b.assert_clean()


@pytest.mark.e2e
def test_e2e_10_responsive_viewports_theme_toggle_and_keyboard_shortcuts(
    e2e_stack: E2EStack,
    make_guarded_page: PageFactory,
) -> None:
    _ctx, page, guard = make_guarded_page(viewport={"width": 1440, "height": 900})
    _login_ui(page, guard, e2e_stack.base_url, e2e_stack.tokens["admin@acme"], "acme")

    # 1440x900 zero horizontal overflow.
    overflow_1440 = page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")
    assert overflow_1440, "Horizontal overflow detected at 1440x900"

    # Toggle theme cycle (system -> light -> dark -> system) and confirm data-theme attribute updates.
    theme_btn = page.locator('button[aria-label^="Theme:"]')
    theme_btn.click()
    expect(page.locator("html")).to_have_attribute("data-theme", "light")
    theme_btn.click()
    expect(page.locator("html")).to_have_attribute("data-theme", "dark")

    # 1024x768 zero horizontal overflow in dark theme.
    page.set_viewport_size({"width": 1024, "height": 768})
    overflow_1024 = page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")
    assert overflow_1024, "Horizontal overflow detected at 1024x768"

    # Keyboard shortcuts: 2 -> Memories, / -> focus search, 5 -> Audit, ? -> help modal, Esc -> close.
    page.keyboard.press("2")
    expect(page.get_by_role("heading", level=1, name="Memories")).to_be_visible(timeout=10_000)
    page.keyboard.press("/")
    expect(page.locator('input[aria-label="Search table"]')).to_be_focused()
    page.locator("h1").click()  # leave input focus

    page.keyboard.press("5")
    expect(page.get_by_role("heading", level=1, name="Audit & SIEM")).to_be_visible(timeout=10_000)

    page.keyboard.press("?")
    help_dialog = page.locator('dialog[aria-label="Keyboard shortcuts"][open]')
    expect(help_dialog).to_be_visible()
    page.keyboard.press("Escape")
    expect(help_dialog).not_to_be_visible()

    # Check help button also opens shortcuts modal.
    page.locator('button[aria-label="Keyboard shortcuts"]').click()
    expect(help_dialog).to_be_visible()
    page.locator('button[aria-label="Close shortcuts dialog"]').click()
    expect(help_dialog).not_to_be_visible()

    guard.assert_clean()
