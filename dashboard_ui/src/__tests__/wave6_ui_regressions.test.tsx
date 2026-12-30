import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import App from '../App';
import { DataExplorer, sanitizeSortSpecs } from '../components/DataExplorer';
import { AuthGate } from '../state/auth';
import ComplianceWorkspace from '../workspaces/ComplianceWorkspace';
import MemoriesWorkspace from '../workspaces/MemoriesWorkspace';

function jsonRes(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

describe('Wave 6 UI regression tests', () => {
  it('sanitizes URL ?sort params against allowed columns and clears stale params on workspace navigate', async () => {
    const allowed = new Set(['ts', 'tool', 'latency_ms']);
    expect(
      sanitizeSortSpecs(
        [
          { field: 'importance', dir: 'desc' },
          { field: 'ts', dir: 'asc' },
          { field: 'ts', dir: 'desc' },
          { field: 'unknown_col', dir: 'desc' },
          { field: '  latency_ms ', dir: 'desc' },
        ],
        allowed,
      ),
    ).toEqual([
      { field: 'ts', dir: 'asc' },
      { field: 'latency_ms', dir: 'desc' },
    ]);

    window.history.replaceState({}, '', '/ui/?ws=audit&sort=-importance,-created_at');
    const seenUrls: string[] = [];

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      seenUrls.push(url);
      if (url.includes('/api/v1/auth/me')) {
        return jsonRes({
          principal_id: 'admin@acme',
          tenant_id: 'acme',
          roles: ['admin'],
          is_global_admin: false,
          csrf_token: 'csrf-sort',
        });
      }
      if (url.includes('/readyz')) return jsonRes({ status: 'alive' });
      if (url.includes('/api/v1/audit/logs')) {
        return jsonRes({ items: [], total: 0, limit: 50, offset: 0 });
      }
      return jsonRes({ items: [], total: 0, limit: 50, offset: 0 });
    });

    render(
      <AuthGate>
        <DataExplorer
          endpoint="/api/v1/audit/logs"
          cacheKeyPrefix="audit-sort-test"
          defaultSort={[{ field: 'ts', dir: 'desc' }]}
          rowKey={(r, i) => String(r.id ?? i)}
          columns={[
            { key: 'ts', label: 'Timestamp', sortable: true },
            { key: 'tool', label: 'Tool', sortable: true },
            { key: 'status', label: 'Status' },
          ]}
        />
      </AuthGate>,
    );

    await waitFor(() => {
      const auditCalls = seenUrls.filter((u) => u.includes('/api/v1/audit/logs'));
      expect(auditCalls.length).toBeGreaterThan(0);
      expect(auditCalls.some((u) => u.includes('importance') || u.includes('created_at'))).toBe(false);
      expect(auditCalls.some((u) => u.includes('sort=-ts'))).toBe(true);
    });

    // Also verify App navigate() strips stale query params when switching workspaces.
    window.history.replaceState({}, '', '/ui/?ws=memories&sort=-importance,-created_at&category=decisions');
    render(<App />);
    const nav = await screen.findByRole('navigation', { name: 'Primary workspaces' });
    await userEvent.setup().click(within(nav).getByRole('button', { name: /Audit & SIEM/i }));
    await waitFor(() => {
      const sp = new URLSearchParams(window.location.search);
      expect(sp.get('ws')).toBe('audit');
      expect(sp.get('sort')).not.toContain('importance');
      expect(sp.get('category')).toBeNull();
    });
  });

  it('closes the detail drawer cleanly after confirming soft-delete in MemoriesWorkspace', async () => {
    const user = userEvent.setup();
    const record = {
      id: 'mem-del-001',
      content: 'Memory to soft-delete cleanly',
      category: 'decisions',
      tier: 'warm',
      importance: 4,
      created_at: '2026-12-30T00:00:00Z',
    };

    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      const method = (init?.method || 'GET').toUpperCase();
      if (url.includes('/api/v1/auth/me')) {
        return jsonRes({
          principal_id: 'admin@acme',
          tenant_id: 'acme',
          roles: ['admin'],
          is_global_admin: false,
          csrf_token: 'csrf-del',
        });
      }
      if (url.includes('/api/v1/memories/mem-del-001') && method === 'DELETE') {
        return jsonRes({ status: 'deleted', id: 'mem-del-001' });
      }
      if (url.includes('/api/v1/memories')) {
        return jsonRes({ items: [record], total: 1, limit: 50, offset: 0 });
      }
      return jsonRes({});
    });

    render(
      <AuthGate>
        <MemoriesWorkspace refreshToken={0} />
      </AuthGate>,
    );

    const rowCell = await screen.findByText('Memory to soft-delete cleanly');
    await user.click(rowCell);

    const drawer = await screen.findByRole('dialog', { name: 'Record details' });
    expect(document.querySelector('.drawer-backdrop')).not.toBeNull();

    await user.click(within(drawer).getByRole('button', { name: 'Soft Delete' }));

    const confirmDialog = document.querySelector('dialog.modal-dialog[open]') as HTMLDialogElement;
    expect(confirmDialog).not.toBeNull();
    fireEvent.change(within(confirmDialog).getByPlaceholderText('DELETE mem-del-001'), {
      target: { value: 'DELETE mem-del-001' },
    });
    await user.click(within(confirmDialog).getByRole('checkbox'));
    await user.click(within(confirmDialog).getByRole('button', { name: 'Soft Delete' }));

    await waitFor(() => expect(screen.getByText('Soft-deleted memory mem-del-001.')).toBeInTheDocument());
    await waitFor(() => expect(document.querySelector('.drawer-backdrop')).toBeNull());
    expect(screen.queryByRole('dialog', { name: 'Record details' })).not.toBeInTheDocument();
    expect(
      fetchSpy.mock.calls.some(
        ([u, init]) => String(u).includes('/api/v1/memories/mem-del-001') && init?.method === 'DELETE',
      ),
    ).toBe(true);
  });

  it('sends query params for DELETE /api/v1/rbac/bindings and supports Create Role + Grant Binding forms', async () => {
    const user = userEvent.setup();
    document.cookie = 'am_csrf=csrf-rbac; path=/';

    const calls: Array<{ url: string; method: string; body: unknown; csrf: string | null }> = [];
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      const method = (init?.method || 'GET').toUpperCase();
      const hdrs = new Headers(init?.headers);
      calls.push({
        url,
        method,
        body: init?.body ?? null,
        csrf: hdrs.get('X-CSRF-Token'),
      });
      if (url.includes('/api/v1/auth/me')) {
        return jsonRes({
          principal_id: 'admin@acme',
          tenant_id: 'acme',
          roles: ['role_ops_admin_acme'],
          is_global_admin: false,
          csrf_token: 'csrf-rbac',
        });
      }
      if (url.includes('/api/v1/compliance/posture')) {
        return jsonRes({ overall_status: 'healthy', controls: [] });
      }
      if (url.includes('/api/v1/rbac/principals')) {
        return jsonRes({
          items: [
            { id: 'reader@acme', principal_id: 'reader@acme', tenant_id: 'acme' },
            { tenant_id: 'acme' },
          ],
          total: 2,
        });
      }
      if (url.includes('/api/v1/rbac/roles') && method === 'GET') {
        return jsonRes({
          items: [
            { id: 'role_auditor_acme', name: 'e2e:auditor', description: 'Audit role', tenant_id: 'acme' },
            { description: 'Malformed role without ID', tenant_id: 'acme' },
          ],
          total: 2,
        });
      }
      if (url.includes('/api/v1/rbac/roles') && method === 'POST') {
        return jsonRes({ status: 'created', id: 'role_custom_acme' });
      }
      if (url.includes('/api/v1/rbac/bindings') && method === 'GET') {
        return jsonRes({
          items: [
            {
              principal_id: 'reader@acme',
              role_id: 'role_auditor_acme',
              tenant_id: 'acme',
              granted_at: '2026-12-30T00:00:00Z',
            },
          ],
          total: 1,
        });
      }
      if (url.includes('/api/v1/rbac/bindings') && method === 'POST') {
        return jsonRes({ status: 'granted' });
      }
      if (url.includes('/api/v1/rbac/bindings') && method === 'DELETE') {
        return jsonRes({ status: 'revoked' });
      }
      if (url.includes('/api/v1/rbac/matrix')) {
        return jsonRes({ roles: ['role_auditor_acme'] });
      }
      if (url.includes('/api/v1/acl/rules')) {
        return jsonRes({ items: [], total: 0 });
      }
      return jsonRes({});
    });

    render(
      <AuthGate>
        <ComplianceWorkspace refreshToken={0} />
      </AuthGate>,
    );

    await user.click(await screen.findByRole('tab', { name: 'Access Control' }));
    await waitFor(() => expect(screen.getByText('Effective Policy Matrix')).toBeInTheDocument());

    // Create Role form
    await user.type(screen.getByLabelText('New role ID'), 'role_custom_acme');
    await user.type(screen.getByLabelText('New role name'), 'custom:viewer');
    await user.type(screen.getByLabelText('New role description'), 'Custom viewer');
    await user.click(screen.getByRole('button', { name: 'Create Role' }));
    await waitFor(() => expect(screen.getByText('Created role role_custom_acme.')).toBeInTheDocument());

    const createCall = calls.find((c) => c.url.includes('/api/v1/rbac/roles') && c.method === 'POST');
    expect(createCall).toBeDefined();
    expect(createCall?.csrf).toBe('csrf-rbac');
    expect(JSON.parse(String(createCall?.body))).toMatchObject({
      id: 'role_custom_acme',
      name: 'custom:viewer',
      description: 'Custom viewer',
      tenant_id: 'acme',
    });

    // Grant Binding form: malformed rows without IDs must be omitted; role displays name (id).
    const principalSelect = screen.getByLabelText('Grant principal') as HTMLSelectElement;
    const roleSelect = screen.getByLabelText('Grant role') as HTMLSelectElement;
    expect(Array.from(principalSelect.options).map((o) => o.value)).toEqual(['', 'reader@acme']);
    expect(Array.from(roleSelect.options).map((o) => o.value)).toEqual(['', 'role_auditor_acme']);
    expect(roleSelect.options[1].textContent).toBe('e2e:auditor (role_auditor_acme)');
    await user.selectOptions(principalSelect, 'reader@acme');
    await user.selectOptions(roleSelect, 'role_auditor_acme');
    await user.click(screen.getByRole('button', { name: 'Grant Binding' }));
    await waitFor(() => expect(screen.getByText('Granted role_auditor_acme to reader@acme.')).toBeInTheDocument());

    const grantCall = calls.find((c) => c.url.includes('/api/v1/rbac/bindings') && c.method === 'POST');
    expect(grantCall).toBeDefined();
    expect(grantCall?.csrf).toBe('csrf-rbac');
    expect(JSON.parse(String(grantCall?.body))).toEqual({
      principal_id: 'reader@acme',
      role_id: 'role_auditor_acme',
    });

    // Revoke Binding via ConfirmModal sends query params and no JSON body
    await user.click(screen.getByRole('button', { name: 'Revoke' }));
    const confirmDialog = document.querySelector('dialog.modal-dialog[open]') as HTMLDialogElement;
    expect(confirmDialog).not.toBeNull();
    fireEvent.change(
      within(confirmDialog).getByPlaceholderText('REVOKE reader@acme:role_auditor_acme'),
      { target: { value: 'REVOKE reader@acme:role_auditor_acme' } },
    );
    await user.click(within(confirmDialog).getByRole('checkbox'));
    await user.click(within(confirmDialog).getByRole('button', { name: 'Revoke Binding' }));

    await waitFor(() =>
      expect(screen.getByText('Revoked role_auditor_acme from reader@acme.')).toBeInTheDocument(),
    );
    const revokeCall = calls.find((c) => c.url.includes('/api/v1/rbac/bindings') && c.method === 'DELETE');
    expect(revokeCall).toBeDefined();
    expect(revokeCall?.csrf).toBe('csrf-rbac');
    expect(revokeCall?.body).toBeNull();
    const revokeUrl = new URL(revokeCall!.url, 'http://127.0.0.1');
    expect(revokeUrl.pathname).toBe('/api/v1/rbac/bindings');
    expect(revokeUrl.searchParams.get('principal_id')).toBe('reader@acme');
    expect(revokeUrl.searchParams.get('role_id')).toBe('role_auditor_acme');
  });
});
