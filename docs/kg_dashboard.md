# Operator Control-Plane Dashboard (`/ui`)

The Agentic Memory operator dashboard is a **React + TypeScript + Vite SPA**
(`dashboard_ui/`) served **same-origin** by `APIServer` (`infra/api_ui.py`) at:

```
http://127.0.0.1:<port>/ui
```

Default port is `9876` (`api.listen_port` / `MEMORY_API_LISTEN_PORT`).
The legacy Streamlit prototype (`dashboard.py`) is superseded by `/ui`.

## Quick Start

```bash
# Build the SPA bundle (outputs dashboard_ui/dist/)
make build-dashboard

# Run frontend unit tests (Vitest)
make test-dashboard-ui

# Run dashboard SQLite-access boundary lint
make lint-dashboard

# Start the API server (serves /ui same-origin with closed auth)
./venv/bin/python cli.py up --port 9876
```

Set `MEMORY_UI_DIST_DIR` to serve a bundle from an alternate directory.
Every `/ui` response includes strict `Content-Security-Policy`,
`Cross-Origin-Opener-Policy: same-origin`, `X-Content-Type-Options: nosniff`,
`X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, and `O_NOFOLLOW`
path-traversal containment.

## Authentication & Session Security

- Server defaults to fail-closed authentication (`DEFAULT_NETWORK_AUTH_MODE = "closed"`, `insecure_loopback = False`).
- `POST /api/v1/auth/login` sets an `HttpOnly; SameSite=Strict` session cookie (`am_token`) plus a `SameSite=Strict` CSRF cookie (`am_csrf`).
- Mutating requests send `X-CSRF-Token` automatically from `dashboard_ui/src/api/client.ts`.
- `GET /api/v1/auth/me` validates the active session and role set; `POST /api/v1/auth/logout` clears both cookies.
- Unauthorized requests (`403`) render a structured Permission Denied banner naming the required permission with zero local SQLite fallbacks.

## Workspaces (7 Lazy Routes)

| Key | Workspace | Primary Capabilities |
|-----|-----------|----------------------|
| `1` | **Overview** | Live KPIs, readiness, SLI summary |
| `2` | **Memories** | Explorer, search (`fts` / `hybrid` / `semantic`), create/edit/soft-delete, Quality & merge |
| `3` | **Knowledge** | KG entities, edges, facts, 2D embeddings |
| `4` | **Compliance** | Posture & SOC 2, GDPR Hub (DSAR export, Art. 18 holds, Art. 17 erase + Ed25519 cert verify), Access Control (RBAC/ACL matrix), Drift & Policy Hash, Evidence Pack (signed JSON) |
| `5` | **Audit & SIEM** | Explorer, hash-chain verification (`verify-chain`), redacted CSV/JSON export, sink health & dead-letter replay |
| `6` | **Operations** | Live metrics & SLIs, Jobs & Queue, Backups & Restore (`.db.gz.enc`), Coordination |
| `7` | **System** | Config viewer, audited feature-flag toggles (`PATCH /api/v1/config/flags`), schema tables |

## Keyboard Shortcuts & Themes

| Shortcut | Action |
|----------|--------|
| `1`–`7` | Switch workspace |
| `Cmd/Ctrl+K` | Open command palette |
| `/` | Focus table search |
| `j` / `k` | Navigate table rows |
| `Enter` | Open selected row drawer |
| `r` | Refresh active view |
| `Esc` | Close drawer or modal |
| `?` | Toggle keyboard shortcuts dialog |

The header toggle cycles **Dark / Light** theme tokens (`aria-label="Theme: ..."`).

## MCP Quick Access (No Browser)

| Operation | Description |
|-----------|-------------|
| `graph_stats` | Entity/edge/fact counts, density |
| `facts_stats` | Fact extraction stats (total, avg confidence, per-source) |
| `temporal_contradictions` | Active contradictions between facts |
| `temporal_query` | Query KG state as-of a point in time |
| `graph_traverse` | Walk the graph from a starting entity |
| `graph_shortest_path` | Shortest path between two entities |

```python
memory_maintenance(operation="graph_stats")
memory_maintenance(operation="facts_stats")
memory_maintenance(operation="temporal_contradictions")
```

See [docs/MCP_SURFACE.md](MCP_SURFACE.md) and [docs/api/rest-api.md](api/rest-api.md) for full details.
