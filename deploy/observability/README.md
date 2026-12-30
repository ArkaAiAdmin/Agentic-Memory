# Agentic Memory Observability Stack

This directory ships starter configurations for scraping Agentic Memory metrics, alerting on compliance and availability failures, and visualizing operator health in Grafana.

## Files

- [prometheus-scrape.yml](prometheus-scrape.yml): Scrapes `127.0.0.1:9876/metrics` using `bearer_token_file` (with an optional commented job for the standalone metrics server on `127.0.0.1:9464/metrics`).
- [prometheus-alerts.yml](prometheus-alerts.yml): Evaluates critical and warning alert rules for availability, HTTP 5xx/latency, audit drops/DLQ/hash chain, GDPR overdue SLA, config drift, escape hatches, auth denials, rate-limit rejects, worker heartbeat staleness, CQRS journal lag, and backup validation/RPO.
- [grafana-dashboard.json](grafana-dashboard.json): Imports a schema v39 Grafana dashboard covering those same subsystems.

## Quick Setup

1. Point `bearer_token_file` in `prometheus-scrape.yml` to your `0600` `.api_token` file (never inline raw tokens).
2. Run Prometheus with `--config.file=deploy/observability/prometheus-scrape.yml`.
3. Import `deploy/observability/grafana-dashboard.json` in Grafana and select your Prometheus datasource.
4. Keep metric names and label selectors aligned with `infra/observability/metrics_registry.py`; `eval/test_wave5_ui_security.py` fails if any expression drifts.
