-- Migration 005: Billing constraints, webhook idempotency, and per-tenant sync watermarks

CREATE TABLE IF NOT EXISTS sync_watermarks (
    source TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    last_ts REAL NOT NULL DEFAULT 0,
    last_event_id INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL,
    PRIMARY KEY (source, tenant_id)
);

CREATE TABLE IF NOT EXISTS stripe_webhook_events (
    event_id TEXT PRIMARY KEY,
    event_type TEXT NOT NULL,
    deployment_id TEXT,
    processed_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_stripe_webhook_events_dep
    ON stripe_webhook_events(deployment_id);

ALTER TABLE subscriptions ADD COLUMN tenant_id TEXT;
ALTER TABLE invoices ADD COLUMN tenant_id TEXT;

UPDATE subscriptions
SET tenant_id = (
    SELECT d.tenant_id FROM deployments d WHERE d.deployment_id = subscriptions.deployment_id
)
WHERE tenant_id IS NULL;

UPDATE invoices
SET tenant_id = (
    SELECT d.tenant_id
    FROM subscriptions s
    JOIN deployments d ON d.deployment_id = s.deployment_id
    WHERE s.subscription_id = invoices.subscription_id
    LIMIT 1
)
WHERE tenant_id IS NULL AND subscription_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_subscriptions_tenant ON subscriptions(tenant_id);
CREATE INDEX IF NOT EXISTS idx_invoices_tenant ON invoices(tenant_id);
