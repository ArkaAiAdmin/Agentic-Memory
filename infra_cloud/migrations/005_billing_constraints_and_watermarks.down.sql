-- Rollback Migration 005: Remove billing constraints, webhook dedup, and sync watermarks

DROP INDEX IF EXISTS idx_invoices_tenant;
DROP INDEX IF EXISTS idx_subscriptions_tenant;
DROP INDEX IF EXISTS idx_stripe_webhook_events_dep;
DROP TABLE IF EXISTS stripe_webhook_events;
DROP TABLE IF EXISTS sync_watermarks;

CREATE TABLE subscriptions_old (
    subscription_id TEXT PRIMARY KEY,
    deployment_id TEXT NOT NULL,
    plan_id TEXT NOT NULL,
    stripe_sub_id TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    current_period_end REAL,
    created_at REAL NOT NULL,
    FOREIGN KEY (deployment_id) REFERENCES deployments(deployment_id)
);
INSERT INTO subscriptions_old (
    subscription_id, deployment_id, plan_id, stripe_sub_id, status, current_period_end, created_at
)
SELECT
    subscription_id, deployment_id, plan_id, stripe_sub_id, status, current_period_end, created_at
FROM subscriptions;
DROP TABLE subscriptions;
ALTER TABLE subscriptions_old RENAME TO subscriptions;
CREATE INDEX IF NOT EXISTS idx_subscriptions_deployment ON subscriptions(deployment_id);

CREATE TABLE invoices_old (
    invoice_id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL,
    subscription_id TEXT,
    amount_cents INTEGER NOT NULL,
    currency TEXT NOT NULL DEFAULT 'usd',
    status TEXT NOT NULL DEFAULT 'open',
    created_at REAL NOT NULL,
    FOREIGN KEY (customer_id) REFERENCES customers(customer_id)
);
INSERT INTO invoices_old (
    invoice_id, customer_id, subscription_id, amount_cents, currency, status, created_at
)
SELECT
    invoice_id, customer_id, subscription_id, amount_cents, currency, status, created_at
FROM invoices;
DROP TABLE invoices;
ALTER TABLE invoices_old RENAME TO invoices;
CREATE INDEX IF NOT EXISTS idx_invoices_customer ON invoices(customer_id);
