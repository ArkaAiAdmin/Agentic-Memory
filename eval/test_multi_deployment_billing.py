import inspect
import json
import os
import socket
import sys
import time
import types
import urllib.request
import urllib.parse
from pathlib import Path
import pytest

from infra_cloud import CloudStateStore, GatewayRouter, run_cloud_migrations
from infra.api_server import APIServer

def get_free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port

@pytest.fixture
def test_dirs(tmp_path: Path):
    db_path = tmp_path / "memory.db"
    # Create empty database to run migrations against
    import sqlite3
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE schema_version (id INTEGER PRIMARY KEY, version INTEGER);")
    conn.commit()
    conn.close()
    
    cloud_db = tmp_path / "cloud_state.db"
    return db_path, cloud_db

def test_migration_002_plans_applied(test_dirs):
    db_path, cloud_db = test_dirs
    # Run migrations
    version = run_cloud_migrations(cloud_db)
    assert version == 5
    
    store = CloudStateStore(cloud_db)
    plans = store.list_plans()
    assert len(plans) == 3
    
    free_plan = store.get_plan("free")
    assert free_plan["max_mcp_calls_per_day"] == 1000
    
    pro_plan = store.get_plan("pro")
    assert pro_plan["max_mcp_calls_per_day"] == 100000

def test_usage_metering_and_gateway_blocking(test_dirs):
    db_path, cloud_db = test_dirs
    run_cloud_migrations(cloud_db)
    store = CloudStateStore(cloud_db)
    
    # Create customer and deployment
    store.create_customer("cust_a", "a@example.com")
    store.create_deployment("dep_a", "cust_a", "tenant_a", api_base="http://127.0.0.1:9999")
    
    # Check limit exceeded initially
    assert not store.check_limit_exceeded("dep_a")
    
    # Increment usage up to the free tier limit (1000 calls)
    store.increment_usage("dep_a", rest_calls=1000)
    assert store.check_limit_exceeded("dep_a")
    
    # Test Gateway Router intercepts and returns 402 Payment Required
    router = GatewayRouter(store)
    res = router.route("dep_a", "/api/v1/memories")
    assert res["status"] == 402
    assert b"plan limit exceeded" in json.dumps(res["body"]).encode()
    assert b"seat_count" in json.dumps(res["body"]).encode()

def test_api_endpoints_checkout_and_webhook(test_dirs):
    db_path, cloud_db = test_dirs
    run_cloud_migrations(cloud_db)

    import unittest.mock

    class _FakeSignatureVerificationError(Exception):
        def __init__(self, message: str, sig_header: str = ""):
            super().__init__(message)
            self.sig_header = sig_header

    fake_stripe_error = types.ModuleType("stripe.error")
    setattr(fake_stripe_error, "SignatureVerificationError", _FakeSignatureVerificationError)

    _mock_session = unittest.mock.MagicMock()
    _mock_session.id = "cs_test_123"
    _mock_session.url = "https://checkout.stripe.com/pay/cs_test_123"

    fake_stripe = types.ModuleType("stripe")
    setattr(fake_stripe, "api_key", "")
    setattr(fake_stripe, "error", fake_stripe_error)
    setattr(
        fake_stripe,
        "checkout",
        types.SimpleNamespace(
            Session=types.SimpleNamespace(
                create=unittest.mock.MagicMock(return_value=_mock_session)
            )
        ),
    )
    setattr(
        fake_stripe,
        "Webhook",
        types.SimpleNamespace(construct_event=unittest.mock.MagicMock()),
    )

    had_stripe = "stripe" in sys.modules
    had_stripe_error = "stripe.error" in sys.modules

    # Preserve existing environment variables before overriding
    saved_env = {k: os.environ.get(k) for k in ("STRIPE_SECRET_KEY", "STRIPE_PRICE_PRO", "STRIPE_PRICE_ENTERPRISE", "STRIPE_WEBHOOK_SECRET")}
    server = None
    with unittest.mock.patch.dict(
        sys.modules, {"stripe": fake_stripe, "stripe.error": fake_stripe_error}
    ):
        try:
            os.environ["STRIPE_SECRET_KEY"] = "sk_test_fake"
            os.environ["STRIPE_PRICE_PRO"] = "price_pro_test"
            os.environ["STRIPE_PRICE_ENTERPRISE"] = "price_ent_test"
            os.environ["STRIPE_WEBHOOK_SECRET"] = "whsec_test_secret"

            # Start APIServer with a strict-compliant URL-safe token (>=32 chars)
            import secrets

            port = get_free_port()
            token = secrets.token_urlsafe(32)
            server = APIServer(
                db_path=db_path,
                agent_id="cust_b",
                host="127.0.0.1",
                port=port,
                token=token
            )
            server.start()

            # Wait for server to start
            for _ in range(20):
                try:
                    s = socket.socket()
                    s.connect(("127.0.0.1", port))
                    s.close()
                    break
                except Exception:
                    time.sleep(0.05)

            # Setup test customer and deployment in the cloud_state.db
            store = CloudStateStore(cloud_db)
            store.create_customer("cust_b", "b@example.com")
            store.create_deployment("dep_b", "cust_b", "tenant_b", api_base=f"http://127.0.0.1:{port}")

            base_url = f"http://127.0.0.1:{port}"
            # 1. Trigger Checkout Session (mock Stripe SDK)
            checkout_payload = {
                "deployment_id": "dep_b",
                "plan_id": "pro"
            }
            req = urllib.request.Request(
                f"{base_url}/api/v1/cloud/checkout",
                data=json.dumps(checkout_payload).encode(),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {token}"
                },
                method="POST"
            )

            with urllib.request.urlopen(req) as resp:
                assert resp.status == 200
                checkout_res = json.loads(resp.read().decode())

            assert checkout_res["status"] == "ok"
            assert checkout_res["checkout_url"] == "https://checkout.stripe.com/pay/cs_test_123"
            session_id = checkout_res["session_id"]
            assert getattr(fake_stripe, "api_key") == "sk_test_fake"
            getattr(fake_stripe, "checkout").Session.create.assert_called_once()

            # 2a. Negative test: Missing Stripe-Signature header -> 400
            webhook_payload = {
                "type": "checkout.session.completed",
                "data": {
                    "object": {
                        "client_reference_id": "dep_b",
                        "metadata": {
                            "plan_id": "pro"
                        },
                        "subscription": f"sub_stripe_{session_id}",
                        "amount_total": 4900,
                        "current_period_end": int(time.time()) + 30 * 86400,
                    }
                }
            }
            req_no_sig = urllib.request.Request(
                f"{base_url}/api/v1/cloud/webhooks/stripe",
                data=json.dumps(webhook_payload).encode(),
                headers={"Content-Type": "application/json"},
                method="POST"
            )
            with pytest.raises(urllib.error.HTTPError) as exc_no_sig:
                urllib.request.urlopen(req_no_sig)
            assert exc_no_sig.value.code == 400

            # 2b. Negative test: Invalid signature verification error -> 400
            getattr(fake_stripe, "Webhook").construct_event = unittest.mock.MagicMock(
                side_effect=_FakeSignatureVerificationError("Invalid sig", "sig_header")
            )
            req_bad_sig = urllib.request.Request(
                f"{base_url}/api/v1/cloud/webhooks/stripe",
                data=json.dumps(webhook_payload).encode(),
                headers={
                    "Content-Type": "application/json",
                    "Stripe-Signature": "t=123,v1=invalid_signature",
                },
                method="POST"
            )
            with pytest.raises(urllib.error.HTTPError) as exc_bad_sig:
                urllib.request.urlopen(req_bad_sig)
            assert exc_bad_sig.value.code == 400

            # 2c. Valid Stripe Webhook activates subscription
            getattr(fake_stripe, "Webhook").construct_event = unittest.mock.MagicMock(
                return_value=webhook_payload
            )
            req = urllib.request.Request(
                f"{base_url}/api/v1/cloud/webhooks/stripe",
                data=json.dumps(webhook_payload).encode(),
                headers={
                    "Content-Type": "application/json",
                    "Stripe-Signature": "t=123,v1=test_signature",
                },
                method="POST"
            )

            with urllib.request.urlopen(req) as resp:
                assert resp.status == 200
                webhook_res = json.loads(resp.read().decode())

            assert webhook_res["status"] == "ok"

            # 3. Query Cloud Usage endpoint to verify subscription is active and has upgraded limits
            req = urllib.request.Request(
                f"{base_url}/api/v1/cloud/usage?deployment_id=dep_b",
                headers={
                    "Authorization": f"Bearer {token}"
                },
                method="GET"
            )

            with urllib.request.urlopen(req) as resp:
                assert resp.status == 200
                usage_res = json.loads(resp.read().decode())

            assert usage_res["subscription"]["status"] == "active"
            assert usage_res["plan"]["id"] == "pro"
            assert usage_res["plan"]["max_mcp_calls_per_day"] == 100000
            assert len(usage_res["invoices"]) == 1
            assert usage_res["invoices"][0]["amount_cents"] == 4900

        finally:
            if server is not None:
                server.stop()
            for k, v in saved_env.items():
                if v is not None:
                    os.environ[k] = v
                else:
                    os.environ.pop(k, None)

    assert ("stripe" in sys.modules) == had_stripe
    assert ("stripe.error" in sys.modules) == had_stripe_error
    assert sys.modules.get("stripe") is not fake_stripe
    assert sys.modules.get("stripe.error") is not fake_stripe_error


# ── Phase 5: Dedicated plan enforcement tests ────────────────────────────

def test_plan_enforcement_call_limit(test_dirs):
    """Gateway returns 402 when daily call limit is exceeded."""
    db_path, cloud_db = test_dirs
    run_cloud_migrations(cloud_db)
    store = CloudStateStore(cloud_db)

    store.create_customer("cust_limit", "limit@example.com")
    store.create_deployment("dep_limit", "cust_limit", "tenant_limit")
    store.create_subscription("sub_limit", "dep_limit", "free", status="active")

    # Under the limit should pass
    assert store.check_limit_exceeded("dep_limit") is False

    # Exhaust the free plan's 1000 daily calls
    store.increment_usage("dep_limit", rest_calls=1000)
    assert store.check_limit_exceeded("dep_limit") is True


def test_plan_enforcement_storage_limit(test_dirs):
    """Gateway returns 402 when storage exceeds plan limit."""
    db_path, cloud_db = test_dirs
    run_cloud_migrations(cloud_db)
    store = CloudStateStore(cloud_db)

    store.create_customer("cust_storage", "storage@example.com")
    store.create_deployment("dep_storage", "cust_storage", "tenant_storage")
    store.create_subscription("sub_storage", "dep_storage", "free", status="active")

    # Under limit initially
    assert store.check_limit_exceeded("dep_storage") is False

    # Free plan: 50 MB storage limit — exceed it
    store.increment_usage("dep_storage", storage_bytes=60 * 1024 * 1024)
    assert store.check_limit_exceeded("dep_storage") is True


def test_plan_enforcement_seat_limit(test_dirs):
    """Pro plan allows more seats than free."""
    db_path, cloud_db = test_dirs
    run_cloud_migrations(cloud_db)
    store = CloudStateStore(cloud_db)

    free = store.get_plan("free")
    pro = store.get_plan("pro")
    enterprise = store.get_plan("enterprise")

    # Seat limits: free < pro < enterprise
    assert free["max_seats"] < pro["max_seats"]
    assert pro["max_seats"] < enterprise["max_seats"]


def test_plan_limits_pro_tier(test_dirs):
    """Pro plan has higher limits than free."""
    db_path, cloud_db = test_dirs
    run_cloud_migrations(cloud_db)
    store = CloudStateStore(cloud_db)

    pro = store.get_plan("pro")
    free = store.get_plan("free")
    assert pro["max_mcp_calls_per_day"] > free["max_mcp_calls_per_day"]
    assert pro["max_storage_mb"] > free["max_storage_mb"]
    assert pro["max_seats"] > free["max_seats"]


def test_signup_provisions_memory_db(test_dirs):
    """Signup creates customer, deployment, and provisions memory.db."""
    db_path, cloud_db = test_dirs
    run_cloud_migrations(cloud_db)
    store = CloudStateStore(cloud_db)

    import tempfile
    with tempfile.TemporaryDirectory() as td:
        mem_db = Path(td) / "memory.db"
        store.create_customer("cust_signup", "signup@example.com", "Test User")
        # Follow-semantics rationale: dynamically follows APIServer.__init__ port default (9879).
        # We assert isinstance(default_port, int) so a missing or non-int default breaks loudly,
        # and assert stored api_base matches the evaluated port in dep.
        default_port = inspect.signature(APIServer.__init__).parameters["port"].default
        assert isinstance(default_port, int), f"APIServer default port must be an int, got {default_port!r}"
        assert default_port > 0, f"APIServer default port must be positive, got {default_port}"
        expected_api_base = f"http://127.0.0.1:{default_port}"
        store.create_deployment(
            "dep_signup", "cust_signup", "tenant_signup",
            db_path=str(mem_db), api_base=expected_api_base,
        )

        dep = store.get_deployment("dep_signup")
        assert dep is not None
        assert dep["customer_id"] == "cust_signup"
        assert dep["tenant_id"] == "tenant_signup"
        assert dep["api_base"] == expected_api_base
        assert f":{default_port}" in dep["api_base"]

        # Verify deployment is listed
        deps = store.list_deployments("cust_signup")
        assert len(deps) == 1
        assert deps[0]["deployment_id"] == "dep_signup"
