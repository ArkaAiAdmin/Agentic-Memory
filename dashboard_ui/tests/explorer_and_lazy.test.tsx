import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import App from '../src/App';
import { DataExplorer } from '../src/components/DataExplorer';
import { AuthGate } from '../src/state/auth';
import SystemWorkspace from '../src/workspaces/SystemWorkspace';

function jsonRes(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

describe('DataExplorer multi-column sort, URL sync, lazy loading, and Billing gate', () => {
  it('supports Shift+Click multi-column sorting and syncs query params to URL and API call', async () => {
    const user = userEvent.setup();
    const seenUrls: string[] = [];

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      seenUrls.push(url);
      if (url.includes('/api/v1/auth/me')) {
        return jsonRes({
          principal_id: 'op@acme',
          tenant_id: 'acme',
          roles: ['admin'],
          is_global_admin: false,
          csrf_token: 'csrf-1',
        });
      }
      return jsonRes({
        items: [{ id: '1', created_at: '2026-01-01', importance: 5, category: 'decisions' }],
        total: 100,
        limit: 50,
        offset: 0,
      });
    });

    render(
      <AuthGate>
        <DataExplorer
          endpoint="/api/v1/memories"
          cacheKeyPrefix="test-exp"
          defaultSort={[]}
          rowKey={(r) => String(r.id)}
          columns={[
            { key: 'importance', label: 'Importance', sortable: true },
            { key: 'created_at', label: 'Created', sortable: true },
            { key: 'category', label: 'Category' },
          ]}
          filters={[
            {
              key: 'category',
              label: 'Category',
              type: 'select',
              options: [{ value: 'decisions', label: 'decisions' }],
            },
          ]}
        />
      </AuthGate>,
    );

    await waitFor(() => expect(screen.getByText('Showing 1–1 of 100')).toBeInTheDocument());

    await user.click(screen.getByRole('button', { name: /Importance/ }));
    await waitFor(() => expect(screen.getByTestId('sort-pill-importance')).toHaveTextContent('1 ↓'));

    fireEvent.click(screen.getByRole('button', { name: /Created/ }), { shiftKey: true });
    await waitFor(() => expect(screen.getByTestId('sort-pill-created_at')).toHaveTextContent('2 ↓'));

    await user.selectOptions(screen.getByLabelText('Category'), 'decisions');
    await user.click(screen.getByRole('button', { name: 'Next' }));

    await waitFor(() => {
      const sp = new URLSearchParams(window.location.search);
      expect(sp.get('sort')).toBe('-importance,-created_at');
      expect(sp.get('category')).toBe('decisions');
      expect(sp.get('offset')).toBe('50');
    });
    expect(seenUrls.some((u) => u.includes('sort=-importance%2C-created_at'))).toBe(true);
  });

  it('strictly lazy-loads only Overview endpoints on initial boot', async () => {
    const requested: string[] = [];
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      requested.push(url);
      if (url.includes('/api/v1/auth/me')) {
        return jsonRes({
          principal_id: 'op@acme',
          tenant_id: 'acme',
          roles: ['admin'],
          is_global_admin: false,
        });
      }
      if (url.includes('/readyz')) return jsonRes({ status: 'alive' });
      if (url.includes('/api/v1/observability/summary')) {
        return jsonRes({
          corpus: { memories_active: 3, memories_deleted: 0, kg_facts: 1, kg_entities: 1, beliefs: 0 },
          journal: { enabled: true },
          worker: { task_queue: null },
          siem: { drop_counters: {} },
          backups: null,
          db_size_bytes: 512,
          drift: { available: false, critical_count: 0, total_flags: 0 },
          errors_24h: 0,
        });
      }
      if (url.includes('/api/v1/compliance/posture')) return jsonRes({ overall_status: 'healthy', controls: [] });
      return jsonRes({ items: [], total: 0 });
    });

    render(<App />);
    await waitFor(() => expect(screen.getByRole('heading', { name: 'Overview' })).toBeInTheDocument());

    expect(requested.some((u) => u.includes('/api/v1/audit/'))).toBe(false);
    expect(requested.some((u) => u.includes('/api/v1/compliance/gdpr/'))).toBe(false);
    expect(requested.some((u) => u.includes('/api/v1/memories'))).toBe(false);
    expect(requested.some((u) => u.includes('/api/v1/kg/'))).toBe(false);
    expect(requested.some((u) => u.includes('/api/v1/operations/'))).toBe(false);
  });

  it('shows Billing & Quotas tab only when /api/v1/cloud/deployments reports active cloud config', async () => {
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes('/api/v1/auth/me')) {
        return jsonRes({ principal_id: 'op@acme', tenant_id: 'acme', roles: ['admin'], is_global_admin: true });
      }
      if (url.includes('/api/v1/cloud/deployments')) {
        return jsonRes({ active: false, deployments: [] });
      }
      if (url.includes('/api/v1/config')) {
        return jsonRes({ config: {}, flags: {} });
      }
      return jsonRes({});
    });

    const { unmount } = render(
      <AuthGate>
        <SystemWorkspace refreshToken={0} />
      </AuthGate>,
    );
    await waitFor(() => expect(screen.getByRole('tab', { name: 'Configuration' })).toBeInTheDocument());
    expect(screen.queryByRole('tab', { name: 'Billing & Quotas' })).not.toBeInTheDocument();
    unmount();

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes('/api/v1/auth/me')) {
        return jsonRes({ principal_id: 'op@acme', tenant_id: 'acme', roles: ['admin'], is_global_admin: true });
      }
      if (url.includes('/api/v1/cloud/deployments')) {
        return jsonRes({ active: true, deployments: [{ id: 'dep-1', plan: 'pro' }] });
      }
      if (url.includes('/api/v1/config')) {
        return jsonRes({ config: {}, flags: {} });
      }
      return jsonRes({});
    });

    render(
      <AuthGate>
        <SystemWorkspace refreshToken={0} />
      </AuthGate>,
    );
    await waitFor(() => expect(screen.getByRole('tab', { name: 'Billing & Quotas' })).toBeInTheDocument());
  });
});
